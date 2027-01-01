"""SQLite database initialization, connections, and idempotent upserts."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

# Ordered by priority ascending (lower number = evaluated first).
DEFAULT_CATEGORY_RULES: tuple[tuple[int, str, str], ...] = (
    (
        10,
        "Investimento",
        r"\b(cofrinho|cdb|rdb|tesouro|lci|lca|aplica[çc][ãa]o|aporte|resgate|investimento|renda\s*fixa|porquinho|caixinha)\b",
    ),
    (
        15,
        "Rendimentos",
        r"\b(rendimento\s+de\s+conta|rendimentos?|juros\s+sobre\s+capital|dividendos?)\b",
    ),
    (
        20,
        "Delivery",
        r"\b(ifood(?:\.?com)?|rappi|uber\s*eats|aiqfome|z[ée]\s*delivery|99food)\b|ifd\*",
    ),
    (
        25,
        "Hardware & Tech",
        r"\b(pichau|terabyte|kabum|aliexpress|mercado\s*livre|mercadolivre|amazon|magalu|magalupay|gkinfostore)\b",
    ),
    (
        30,
        "Transporte",
        r"\b(uber(?!\s*eats)|99app|99pop|99\s*tecnologia|cabify|indrive|estacionamento|estapar|sem\s*parar|veloe|posto|shell|ipiranga|petrobras|combust[íi]vel|metr[ôo]|bilhete\s*[úu]nico)\b",
    ),
    (
        40,
        "Mercado",
        r"\b(supermercado|mercado(?!\s*(?:livre|pago))|atacad[ãa]o|assa[íi]|carrefour|p[ãa]o\s*de\s*a[çc][úu]car|hortifruti|sacol[ãa]o|padaria|a[çc]ougue|zaffari|angeloni|bistek|condor|sam'?s\s*club|makro|oxxo|swift)\b",
    ),
    (
        50,
        "Saúde",
        r"\b(drogaria|droga\s*raia|drogaraia|drogasil|pague\s*menos|panvel|farm[áa]cia|ultrafarma|hospital|cl[íi]nica|laborat[óo]rio|fleury|dasa|unimed|amil|sulam[ée]rica|bradesco\s*sa[úu]de|dentista|odonto|psic[óo]log)\b",
    ),
    (
        60,
        "Assinaturas",
        r"\b(netflix|spotify|disney\+?|hbo|max\s*streaming|amazon\s*prime|prime\s*video|youtube\s*premium|apple\.com/bill|icloud|google\s*one|globoplay|deezer|crunchyroll|chatgpt|openai|claude|github|notion|adobe|microsoft\s*365|paramount)\b",
    ),
    (
        70,
        "Jogos",
        r"\b(steam|steampowered|playstation|psn|xbox|nintendo|epic\s*games|riot\s*games|blizzard|battle\.net|nuuvem|gog\.com|ubisoft|ea\s*play|roblox|twitch)\b",
    ),
    (
        90,
        "Transferência",
        r"\b(pix|ted|doc|transf(?:er[êe]ncia)?|pagamento\s*(?:de\s+|da\s+)?fatura)\b",
    ),
)


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def _to_json_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def get_connection(db_path: Path | str) -> sqlite3.Connection:
    """Open a SQLite connection configured with WAL mode and foreign keys."""
    path_str = str(db_path)
    if path_str != ":memory:":
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path_str = str(path)

    conn = sqlite3.connect(path_str)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def init_db(conn: sqlite3.Connection, seed_rules: bool = True) -> None:
    """Create database schema and optionally seed default BR category rules."""
    schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    conn.executescript(schema_sql)
    # executescript commits and may reset connection pragma state; re-enforce FK.
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA journal_mode=WAL;")

    # Idempotent column migrations for existing databases.
    acc_cols = {
        str(row[1]) for row in conn.execute("PRAGMA table_info(accounts)").fetchall()
    }
    if "custom_close_day" not in acc_cols:
        conn.execute(
            "ALTER TABLE accounts ADD COLUMN custom_close_day INTEGER "
            "CHECK (custom_close_day IS NULL OR (custom_close_day >= 1 AND custom_close_day <= 31))"
        )
    if "custom_due_day" not in acc_cols:
        conn.execute(
            "ALTER TABLE accounts ADD COLUMN custom_due_day INTEGER "
            "CHECK (custom_due_day IS NULL OR (custom_due_day >= 1 AND custom_due_day <= 31))"
        )

    tx_cols = {
        str(row[1]) for row in conn.execute("PRAGMA table_info(transactions)").fetchall()
    }
    if "transfer_manual" not in tx_cols:
        conn.execute(
            "ALTER TABLE transactions ADD COLUMN transfer_manual INTEGER NOT NULL DEFAULT 0 "
            "CHECK (transfer_manual IN (0, 1))"
        )

    # Normalize legacy brand casing idempotently.
    conn.execute(
        "UPDATE accounts SET institution_name = 'PicPay' "
        "WHERE LOWER(institution_name) = 'picpay' AND institution_name != 'PicPay'"
    )
    conn.execute(
        "UPDATE investments SET institution_name = 'PicPay' "
        "WHERE LOWER(institution_name) = 'picpay' AND institution_name != 'PicPay'"
    )

    if seed_rules:
        new_mercado_pat = (
            r"\b(supermercado|mercado(?!\s*(?:livre|pago))|atacad[ãa]o|assa[íi]|carrefour|"
            r"p[ãa]o\s*de\s*a[çc][úu]car|hortifruti|sacol[ãa]o|padaria|a[çc]ougue|"
            r"zaffari|angeloni|bistek|condor|sam'?s\s*club|makro|oxxo|swift)\b"
        )
        new_inv_pat = (
            r"\b(cofrinho|cdb|rdb|tesouro|lci|lca|aplica[çc][ãa]o|aporte|resgate|"
            r"investimento|renda\s*fixa|porquinho|caixinha)\b"
        )
        new_transf_pat = (
            r"\b(pix|ted|doc|transf(?:er[êe]ncia)?|pagamento\s*(?:de\s+|da\s+)?fatura)\b"
        )
        new_delivery_pat = (
            r"\b(ifood(?:\.?com)?|rappi|uber\s*eats|aiqfome|z[ée]\s*delivery|99food)\b|ifd\*"
        )
        old_delivery_pat = r"\b(ifood|rappi|uber\s*eats|aiqfome|z[ée]\s*delivery|99food)\b"
        old_delivery_ifd_pat = r"\b(ifood|rappi|uber\s*eats|aiqfome|z[ée]\s*delivery|99food)\b|ifd\*"
        # Migrate legacy default patterns BEFORE seeding defaults to avoid UNIQUE conflicts.
        if not conn.execute(
            "SELECT 1 FROM category_rules WHERE pattern = ?", (new_delivery_pat,)
        ).fetchone():
            conn.execute(
                "UPDATE category_rules SET pattern = ? "
                "WHERE id = (SELECT MIN(id) FROM category_rules "
                "WHERE category = 'Delivery' AND pattern IN (?, ?))",
                (new_delivery_pat, old_delivery_ifd_pat, old_delivery_pat),
            )
        # Drop duplicate legacy Delivery rows left behind if a user edited Delivery before v4.
        conn.execute(
            "DELETE FROM category_rules WHERE category = 'Delivery' "
            "AND pattern IN (?, ?) "
            "AND EXISTS (SELECT 1 FROM category_rules WHERE category = 'Delivery' AND pattern = ?)",
            (old_delivery_pat, old_delivery_ifd_pat, new_delivery_pat),
        )
        # Migrate legacy default patterns BEFORE seeding defaults to avoid UNIQUE conflicts.
        if not conn.execute(
            "SELECT 1 FROM category_rules WHERE pattern = ?", (new_transf_pat,)
        ).fetchone():
            conn.execute(
                "UPDATE category_rules SET priority = 90, pattern = ? "
                "WHERE category = 'Transferência' AND pattern LIKE '%pagamento\\s*fatura%'",
                (new_transf_pat,),
            )
        conn.execute(
            "UPDATE category_rules SET priority = 90 "
            "WHERE category = 'Transferência' AND priority = 80"
        )
        if not conn.execute(
            "SELECT 1 FROM category_rules WHERE pattern = ?", (new_mercado_pat,)
        ).fetchone():
            conn.execute(
                "UPDATE category_rules SET pattern = ? "
                "WHERE category = 'Mercado' AND pattern LIKE '%|mercado|%'",
                (new_mercado_pat,),
            )
        if not conn.execute(
            "SELECT 1 FROM category_rules WHERE pattern = ?", (new_inv_pat,)
        ).fetchone():
            conn.execute(
                "UPDATE category_rules SET pattern = ? "
                "WHERE category = 'Investimento' AND pattern LIKE '%aplica[çc][ãa]o|resgate%'",
                (new_inv_pat,),
            )
        # Remove any stale duplicate rows created by earlier partial migration attempts.
        conn.execute(
            "DELETE FROM category_rules WHERE category = 'Transferência' "
            "AND pattern != ? AND pattern LIKE '%pagamento\\s*fatura%'",
            (new_transf_pat,),
        )
        # Remove any stale duplicate rows created by earlier partial migration attempts.
        conn.execute(
            "DELETE FROM category_rules WHERE category = 'Mercado' AND pattern LIKE '%|mercado|%'"
        )
        conn.execute(
            "DELETE FROM category_rules WHERE category = 'Investimento' "
            "AND pattern LIKE '%aplica[çc][ãa]o|resgate%' AND pattern NOT LIKE '%aporte%'"
        )

        # Only seed defaults for categories not yet configured, so user regex edits
        # never produce duplicate rules on subsequent restarts/syncs.
        existing_categories = {
            str(r[0]).strip().lower()
            for r in conn.execute("SELECT DISTINCT category FROM category_rules").fetchall()
        }
        missing_defaults = [
            (pattern, category, priority)
            for priority, category, pattern in DEFAULT_CATEGORY_RULES
            if category.strip().lower() not in existing_categories
        ]
        if missing_defaults:
            conn.executemany(
                """
                INSERT OR IGNORE INTO category_rules (pattern, category, priority, is_active)
                VALUES (?, ?, ?, 1)
                """,
                missing_defaults,
            )
    conn.commit()


def upsert_account(conn: sqlite3.Connection, account_data: dict[str, Any]) -> int:
    """Insert or update an account by (source, external_id) and return its internal id."""
    row = conn.execute(
        """
        INSERT INTO accounts (
            external_id,
            source,
            institution_name,
            name,
            account_type,
            subtype,
            currency_code,
            balance,
            credit_limit,
            available_credit_limit,
            balance_close_date,
            balance_due_date,
            last_sync_at,
            raw_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source, external_id) DO UPDATE SET
            institution_name = excluded.institution_name,
            name = excluded.name,
            account_type = excluded.account_type,
            subtype = excluded.subtype,
            currency_code = excluded.currency_code,
            balance = excluded.balance,
            credit_limit = excluded.credit_limit,
            available_credit_limit = excluded.available_credit_limit,
            balance_close_date = excluded.balance_close_date,
            balance_due_date = excluded.balance_due_date,
            last_sync_at = excluded.last_sync_at,
            raw_json = excluded.raw_json
        RETURNING id
        """,
        (
            str(account_data["external_id"]),
            account_data["source"],
            account_data["institution_name"],
            account_data["name"],
            account_data["account_type"],
            account_data.get("subtype"),
            account_data.get("currency_code", "BRL"),
            float(account_data.get("balance", 0.0)),
            account_data.get("credit_limit"),
            account_data.get("available_credit_limit"),
            account_data.get("balance_close_date"),
            account_data.get("balance_due_date"),
            account_data.get("last_sync_at") or utc_now_iso(),
            _to_json_str(account_data.get("raw_json")),
        ),
    ).fetchone()
    return int(row["id"])


def upsert_investment(conn: sqlite3.Connection, investment_data: dict[str, Any]) -> int:
    """Insert or update an investment by (source, external_id) and return its internal id."""
    row = conn.execute(
        """
        INSERT INTO investments (
            external_id,
            source,
            institution_name,
            name,
            investment_type,
            subtype,
            currency_code,
            balance,
            amount_original,
            annual_rate,
            due_date,
            last_sync_at,
            raw_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source, external_id) DO UPDATE SET
            institution_name = excluded.institution_name,
            name = excluded.name,
            investment_type = excluded.investment_type,
            subtype = excluded.subtype,
            currency_code = excluded.currency_code,
            balance = excluded.balance,
            amount_original = excluded.amount_original,
            annual_rate = excluded.annual_rate,
            due_date = excluded.due_date,
            last_sync_at = excluded.last_sync_at,
            raw_json = excluded.raw_json
        RETURNING id
        """,
        (
            str(investment_data["external_id"]),
            investment_data["source"],
            investment_data["institution_name"],
            investment_data["name"],
            investment_data.get("investment_type"),
            investment_data.get("subtype"),
            investment_data.get("currency_code", "BRL"),
            float(investment_data.get("balance", 0.0)),
            investment_data.get("amount_original"),
            investment_data.get("annual_rate"),
            investment_data.get("due_date"),
            investment_data.get("last_sync_at") or utc_now_iso(),
            _to_json_str(investment_data.get("raw_json")),
        ),
    ).fetchone()
    return int(row["id"])


def upsert_transaction(conn: sqlite3.Connection, tx_data: dict[str, Any]) -> tuple[int, bool]:
    """Insert or update a transaction idempotently.

    Never overwrites user-managed fields: category, category_manual, tags_json,
    is_internal_transfer, or transfer_pair_id.
    Returns (internal_id, is_new).
    """
    source = tx_data["source"]
    external_id = str(tx_data["external_id"])

    existing = conn.execute(
        "SELECT id FROM transactions WHERE source = ? AND external_id = ?",
        (source, external_id),
    ).fetchone()

    if existing is None:
        tags_raw = tx_data.get("tags_json", "[]")
        tags_str = _to_json_str(tags_raw) or "[]"
        cursor = conn.execute(
            """
            INSERT INTO transactions (
                external_id,
                account_id,
                source,
                date,
                description,
                description_raw,
                amount,
                currency_code,
                tx_type,
                status,
                category_raw,
                category,
                category_manual,
                tags_json,
                is_internal_transfer,
                transfer_pair_id,
                installment_number,
                total_installments,
                raw_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                external_id,
                int(tx_data["account_id"]),
                source,
                tx_data["date"],
                tx_data.get("description"),
                tx_data.get("description_raw"),
                float(tx_data["amount"]),
                tx_data.get("currency_code", "BRL"),
                tx_data["tx_type"],
                tx_data.get("status"),
                tx_data.get("category_raw"),
                tx_data.get("category"),
                int(bool(tx_data.get("category_manual", 0))),
                tags_str,
                int(bool(tx_data.get("is_internal_transfer", 0))),
                tx_data.get("transfer_pair_id"),
                tx_data.get("installment_number"),
                tx_data.get("total_installments"),
                _to_json_str(tx_data.get("raw_json")),
            ),
        )
        return int(cursor.lastrowid), True

    tx_id = int(existing["id"])
    conn.execute(
        """
        UPDATE transactions SET
            account_id = ?,
            date = ?,
            description = ?,
            description_raw = ?,
            amount = ?,
            currency_code = ?,
            tx_type = ?,
            status = ?,
            category_raw = ?,
            installment_number = ?,
            total_installments = ?,
            raw_json = ?
        WHERE id = ?
        """,
        (
            int(tx_data["account_id"]),
            tx_data["date"],
            tx_data.get("description"),
            tx_data.get("description_raw"),
            float(tx_data["amount"]),
            tx_data.get("currency_code", "BRL"),
            tx_data["tx_type"],
            tx_data.get("status"),
            tx_data.get("category_raw"),
            tx_data.get("installment_number"),
            tx_data.get("total_installments"),
            _to_json_str(tx_data.get("raw_json")),
            tx_id,
        ),
    )
    return tx_id, False


def set_transaction_category(
    conn: sqlite3.Connection,
    tx_id: int,
    category: str,
    manual: bool = True,
) -> None:
    """Update a transaction's category and mark whether it was manually edited."""
    conn.execute(
        "UPDATE transactions SET category = ?, category_manual = ? WHERE id = ?",
        (category, 1 if manual else 0, tx_id),
    )


def upsert_fx_rate(
    conn: sqlite3.Connection,
    currency_pair: str,
    rate: float,
    fetched_at: str | None = None,
) -> None:
    """Insert or update an exchange rate pair (e.g. 'USD-BRL')."""
    conn.execute(
        """
        INSERT INTO fx_rates (currency_pair, rate, fetched_at)
        VALUES (?, ?, ?)
        ON CONFLICT(currency_pair) DO UPDATE SET
            rate = excluded.rate,
            fetched_at = excluded.fetched_at
        """,
        (currency_pair.upper(), float(rate), fetched_at or utc_now_iso()),
    )


def get_fx_rates(conn: sqlite3.Connection) -> dict[str, float]:
    """Return all stored FX rates keyed by currency_pair."""
    rows = conn.execute("SELECT currency_pair, rate FROM fx_rates").fetchall()
    return {str(row["currency_pair"]): float(row["rate"]) for row in rows}


def start_sync_log(conn: sqlite3.Connection, source: str) -> int:
    """Insert a new sync_logs row in progress and return its id."""
    cursor = conn.execute(
        """
        INSERT INTO sync_logs (started_at, source, status)
        VALUES (?, ?, 'partial')
        """,
        (utc_now_iso(), source),
    )
    conn.commit()
    return int(cursor.lastrowid)


def finish_sync_log(
    conn: sqlite3.Connection,
    log_id: int,
    status: str,
    accounts_synced: int,
    investments_synced: int,
    transactions_new: int,
    transactions_updated: int,
    message: str | None = None,
) -> None:
    """Finalize a sync_logs row with counts, status, and optional message."""
    conn.execute(
        """
        UPDATE sync_logs SET
            finished_at = ?,
            status = ?,
            accounts_synced = ?,
            investments_synced = ?,
            transactions_new = ?,
            transactions_updated = ?,
            message = ?
        WHERE id = ?
        """,
        (
            utc_now_iso(),
            status,
            accounts_synced,
            investments_synced,
            transactions_new,
            transactions_updated,
            message,
            log_id,
        ),
    )
    conn.commit()


def has_alert_been_sent(conn: sqlite3.Connection, alert_key: str) -> bool:
    """Return True if an alert with the given unique key was already recorded."""
    row = conn.execute(
        "SELECT 1 FROM alert_history WHERE alert_key = ? LIMIT 1",
        (alert_key,),
    ).fetchone()
    return row is not None


def record_alert_sent(
    conn: sqlite3.Connection,
    alert_key: str,
    alert_type: str,
    payload_summary: str,
    sent_at: str | None = None,
) -> bool:
    """Insert an alert_history record idempotently. Returns True if newly inserted."""
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO alert_history (alert_key, alert_type, sent_at, payload_summary)
        VALUES (?, ?, ?, ?)
        """,
        (alert_key, alert_type, sent_at or utc_now_iso(), payload_summary),
    )
    conn.commit()
    return cur.rowcount > 0


def get_recent_alerts(conn: sqlite3.Connection, limit: int = 20) -> list[dict[str, Any]]:
    """Return most recent alert_history rows ordered newest first."""
    rows = conn.execute(
        """
        SELECT id, alert_key, alert_type, sent_at, payload_summary
        FROM alert_history
        ORDER BY id DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def get_last_alert_by_prefix(
    conn: sqlite3.Connection,
    alert_type: str,
    key_prefix: str,
) -> dict[str, Any] | None:
    """Return the most recent alert matching alert_type and alert_key prefix."""
    row = conn.execute(
        """
        SELECT id, alert_key, alert_type, sent_at, payload_summary
        FROM alert_history
        WHERE alert_type = ?
          AND alert_key LIKE ?
        ORDER BY sent_at DESC, id DESC
        LIMIT 1
        """,
        (alert_type, f"{key_prefix}%"),
    ).fetchone()
    return dict(row) if row is not None else None
