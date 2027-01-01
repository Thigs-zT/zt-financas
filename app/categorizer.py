"""Rule-based transaction categorization and internal movement/transfer detection."""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import date

_INTERNAL_MOVEMENT_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Credit card bill payments, auto-debit payments, and reversals.
    re.compile(
        r"\b(pagamento\s+(?:de\s+|da\s+)?fatura|pagto\s+debito\s+automatico|"
        r"reversao\s+pgto\s+fatu\w*|pgto\s+fatura)\b",
        re.IGNORECASE,
    ),
    # Internal CDB / Cofrinho / Porquinho allocations and redemptions.
    re.compile(
        r"\b((?:aplicacao|aporte|resgate).*(?:cdb|cofrinho)|porquinho)\b",
        re.IGNORECASE,
    ),
)


@dataclass(frozen=True)
class CategorizerResult:
    """Summary of post-sync categorization and internal transfer matching."""

    categorized_count: int
    transfer_pairs_detected: int
    internal_movements_marked: int = 0


def _strip_accents(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in normalized if not unicodedata.combining(ch))


def _parse_iso_date(raw: str) -> date | None:
    try:
        return date.fromisoformat(raw[:10])
    except (TypeError, ValueError):
        return None


def apply_category_rules(
    conn: sqlite3.Connection,
    recategorize_auto: bool = False,
) -> int:
    """Apply active category_rules by ascending priority.

    Manual categories (category_manual = 1) are never overwritten.
    """
    rule_rows = conn.execute(
        """
        SELECT pattern, category
        FROM category_rules
        WHERE is_active = 1
        ORDER BY priority ASC, id ASC
        """
    ).fetchall()

    compiled_rules: list[tuple[re.Pattern[str], str]] = []
    for row in rule_rows:
        try:
            compiled = re.compile(str(row["pattern"]), re.IGNORECASE)
        except re.error:
            continue
        compiled_rules.append((compiled, str(row["category"])))

    if not compiled_rules:
        return 0

    if recategorize_auto:
        tx_rows = conn.execute(
            """
            SELECT id, description, description_raw
            FROM transactions
            WHERE category_manual = 0
            """
        ).fetchall()
    else:
        tx_rows = conn.execute(
            """
            SELECT id, description, description_raw
            FROM transactions
            WHERE category_manual = 0
              AND (category IS NULL OR TRIM(category) = '')
            """
        ).fetchall()

    updates: list[tuple[str, int]] = []
    for tx in tx_rows:
        haystack = f"{tx['description'] or ''} {tx['description_raw'] or ''}".strip()
        if not haystack:
            continue
        for regex, category in compiled_rules:
            if regex.search(haystack):
                updates.append((category, int(tx["id"])))
                break

    if updates:
        conn.executemany(
            "UPDATE transactions SET category = ? WHERE id = ? AND category_manual = 0",
            updates,
        )
    return len(updates)


def detect_internal_movements(conn: sqlite3.Connection) -> int:
    """Mark card bill payments/reversals and internal CDB/Cofrinho moves.

    Respects manual overrides (transfer_manual = 1).
    """
    rows = conn.execute(
        """
        SELECT id, description, description_raw
        FROM transactions
        WHERE is_internal_transfer = 0
          AND transfer_manual = 0
        """
    ).fetchall()

    matched_ids: list[tuple[int,]] = []
    for row in rows:
        raw_text = f"{row['description'] or ''} {row['description_raw'] or ''}".strip()
        if not raw_text:
            continue
        haystack = _strip_accents(raw_text)
        if any(regex.search(haystack) for regex in _INTERNAL_MOVEMENT_PATTERNS):
            matched_ids.append((int(row["id"]),))

    if matched_ids:
        conn.executemany(
            """
            UPDATE transactions
            SET is_internal_transfer = 1
            WHERE id = ? AND transfer_manual = 0
            """,
            matched_ids,
        )
    return len(matched_ids)


def detect_internal_transfers(
    conn: sqlite3.Connection,
    max_days: int = 2,
    amount_tolerance: float = 0.01,
) -> int:
    """Pair opposite-sign transactions across different accounts as internal transfers.

    Matches strict 1-to-1 pairs with:
      - different account_id
      - same currency_code
      - abs(abs(debit.amount) - abs(credit.amount)) <= amount_tolerance
      - abs(date diff in days) <= max_days
    """
    rows = conn.execute(
        """
        SELECT id, account_id, date, amount, currency_code
        FROM transactions
        WHERE is_internal_transfer = 0
          AND transfer_manual = 0
          AND transfer_pair_id IS NULL
          AND amount != 0
        ORDER BY date ASC, id ASC
        """
    ).fetchall()

    debits: list[tuple[int, int, date, float, str]] = []
    credits: list[tuple[int, int, date, float, str]] = []

    for row in rows:
        parsed_date = _parse_iso_date(str(row["date"]))
        if parsed_date is None:
            continue
        tx_id = int(row["id"])
        account_id = int(row["account_id"])
        amount = float(row["amount"])
        currency = str(row["currency_code"]).upper()
        entry = (tx_id, account_id, parsed_date, amount, currency)
        if amount < 0:
            debits.append(entry)
        elif amount > 0:
            credits.append(entry)

    used_credit_ids: set[int] = set()
    pair_updates: list[tuple[int, int]] = []

    for d_id, d_acc, d_date, d_amt, d_curr in debits:
        d_abs = abs(d_amt)
        best_candidate: tuple[int, int, int] | None = None  # (day_diff, id_diff, credit_id)

        for c_id, c_acc, c_date, c_amt, c_curr in credits:
            if c_id in used_credit_ids:
                continue
            if c_acc == d_acc:
                continue
            if c_curr != d_curr:
                continue
            if abs(c_amt - d_abs) > amount_tolerance:
                continue
            day_diff = abs((d_date - c_date).days)
            if day_diff > max_days:
                continue
            candidate_key = (day_diff, abs(c_id - d_id), c_id)
            if best_candidate is None or candidate_key < best_candidate:
                best_candidate = candidate_key

        if best_candidate is not None:
            matched_credit_id = best_candidate[2]
            used_credit_ids.add(matched_credit_id)
            pair_updates.append((matched_credit_id, d_id))
            pair_updates.append((d_id, matched_credit_id))

    if pair_updates:
        conn.executemany(
            """
            UPDATE transactions
            SET is_internal_transfer = 1, transfer_pair_id = ?
            WHERE id = ? AND transfer_manual = 0
            """,
            pair_updates,
        )

    return len(pair_updates) // 2


def run_post_processing(conn: sqlite3.Connection) -> CategorizerResult:
    """Run categorization rules, transfer pairing, and internal movement detection."""
    categorized = apply_category_rules(conn)
    transfer_pairs = detect_internal_transfers(conn)
    internal_movements = detect_internal_movements(conn)
    conn.commit()
    return CategorizerResult(
        categorized_count=categorized,
        transfer_pairs_detected=transfer_pairs,
        internal_movements_marked=internal_movements,
    )
