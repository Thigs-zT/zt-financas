"""FastAPI backend for zT Finanças Phase 3 web dashboard & PWA."""

from __future__ import annotations

import calendar
import csv
import hashlib
import io
import json
import re
import sqlite3
import threading
from datetime import date
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, FastAPI, HTTPException, Query, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.card_cycle import resolve_card_cycle
from app.categorizer import (
    apply_category_rules,
    detect_internal_movements,
    detect_internal_transfers,
    run_post_processing,
)
from app.config import Settings, load_settings
from app.db import (
    get_connection,
    get_fx_rates,
    get_recent_alerts,
    init_db,
    upsert_account,
    upsert_transaction,
    utc_now_iso,
)
from app.sync_pluggy import sync_pluggy
from app.sync_wise import sync_wise
from app.telegram_alerts import send_test_alert
from app.tz import current_month_brt, month_bounds, now_brt, today_brt

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"

_PARC_TAG_RE = re.compile(
    r"\s*(?:parc(?:ela)?\s*\d+\s*/\s*\d+|\d{1,2}\s*/\s*\d{1,2})\s*$",
    re.IGNORECASE,
)
_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


# ---------------------------------------------------------------------------
# Pydantic request schemas
# ---------------------------------------------------------------------------


class TransactionPatch(BaseModel):
    category: str | None = None
    tags: list[str] | None = None
    description: str | None = None
    is_internal_transfer: bool | None = None


class ManualTransactionCreate(BaseModel):
    date: str = Field(min_length=10, max_length=10)
    description: str = Field(min_length=1, max_length=300)
    amount: float
    tx_type: Literal["CREDIT", "DEBIT"]
    currency_code: str = Field(default="BRL", min_length=3, max_length=3)
    account_id: int | None = None
    account_name: str = Field(default="PayPal", min_length=1, max_length=100)
    institution_name: str | None = None
    category: str | None = None
    tags: list[str] = Field(default_factory=list)
    is_internal_transfer: bool = False


class CsvImportRequest(BaseModel):
    csv_content: str = Field(min_length=1)
    account_name: str = Field(default="PayPal", min_length=1, max_length=100)
    currency_code: str = Field(default="BRL", min_length=3, max_length=3)
    preview: bool = False


class RuleCreate(BaseModel):
    pattern: str = Field(min_length=1, max_length=500)
    category: str = Field(min_length=1, max_length=100)
    priority: int = Field(default=50, ge=1, le=9999)
    is_active: bool = True


class RulePatch(BaseModel):
    pattern: str | None = Field(default=None, min_length=1, max_length=500)
    category: str | None = Field(default=None, min_length=1, max_length=100)
    priority: int | None = Field(default=None, ge=1, le=9999)
    is_active: bool | None = None


class BudgetCreate(BaseModel):
    category: str = Field(min_length=1, max_length=100)
    monthly_limit: float = Field(gt=0)
    currency_code: str = Field(default="BRL", min_length=3, max_length=3)
    is_active: bool = True


class BudgetPatch(BaseModel):
    category: str | None = Field(default=None, min_length=1, max_length=100)
    monthly_limit: float | None = Field(default=None, gt=0)
    currency_code: str | None = Field(default=None, min_length=3, max_length=3)
    is_active: bool | None = None


class GoalCreate(BaseModel):
    name: str = Field(min_length=1, max_length=150)
    target_amount: float = Field(gt=0)
    current_amount: float = Field(default=0.0, ge=0)
    target_date: str | None = None
    linked_investment_filter: str | None = None
    status: Literal["active", "completed", "paused"] = "active"


class GoalPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=150)
    target_amount: float | None = Field(default=None, gt=0)
    current_amount: float | None = Field(default=None, ge=0)
    target_date: str | None = None
    linked_investment_filter: str | None = None
    status: Literal["active", "completed", "paused"] | None = None


class SyncRequest(BaseModel):
    only: Literal["all", "pluggy", "wise"] = "all"


class IgnoreRecurringCreate(BaseModel):
    pattern_key: str = Field(min_length=1, max_length=250)
    label: str = Field(min_length=1, max_length=250)


class CardDatesPatch(BaseModel):
    close_day: int | None = Field(default=None, ge=1, le=31)
    due_day: int | None = Field(default=None, ge=1, le=31)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _round2(value: float) -> float:
    return round(float(value), 2)


def _to_brl(amount: float, currency: str, fx_rates: dict[str, float]) -> float:
    curr = (currency or "BRL").upper()
    if curr == "BRL":
        return float(amount)
    rate = fx_rates.get(f"{curr}-BRL")
    if rate is None:
        return float(amount)
    return float(amount) * float(rate)


def _add_months(ym: str, delta: int) -> str:
    year = int(ym[:4])
    month = int(ym[5:7])
    total = (year * 12 + (month - 1)) + delta
    new_year, new_month0 = divmod(total, 12)
    return f"{new_year:04d}-{new_month0 + 1:02d}"


def _resolve_default_month(conn: sqlite3.Connection) -> str:
    row = conn.execute(
        "SELECT MAX(substr(date, 1, 7)) AS max_m FROM transactions WHERE length(date) >= 7"
    ).fetchone()
    max_m = row["max_m"] if row else None
    if max_m and _MONTH_RE.match(str(max_m)):
        return str(max_m)
    return current_month_brt()


def _validate_month_param(month: str | None, conn: sqlite3.Connection) -> str:
    if not month:
        return _resolve_default_month(conn)
    cleaned = month.strip()
    if not _MONTH_RE.match(cleaned):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid month format. Expected YYYY-MM.",
        )
    return cleaned


def _available_months(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT substr(date, 1, 7) AS ym FROM transactions WHERE length(date) >= 7"
    ).fetchall()
    months = {str(r["ym"]) for r in rows if r["ym"] and _MONTH_RE.match(str(r["ym"]))}
    months.add(current_month_brt())
    return sorted(months, reverse=True)


def _pct_delta(current: float, previous: float) -> float | None:
    if abs(previous) < 1e-9:
        return None
    return round(((current - previous) / abs(previous)) * 100.0, 1)


def _pluggy_expiry_info(expires_at: str | None) -> dict[str, Any]:
    if not expires_at:
        return {"expires_at": None, "days_remaining": None, "status": "unconfigured"}
    raw = expires_at.strip()[:10]
    try:
        exp_date = date.fromisoformat(raw)
    except ValueError:
        return {"expires_at": expires_at, "days_remaining": None, "status": "unconfigured"}
    today = today_brt()
    days_remaining = (exp_date - today).days
    if days_remaining <= 0:
        state = "expired"
    elif days_remaining <= 30:
        state = "warning"
    else:
        state = "ok"
    return {
        "expires_at": raw,
        "days_remaining": days_remaining,
        "status": state,
    }


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "manual"


def _ensure_manual_account(
    conn: sqlite3.Connection,
    account_name: str,
    institution_name: str | None = None,
    currency_code: str = "BRL",
) -> int:
    clean_name = account_name.strip()
    inst = (institution_name or clean_name).strip()
    curr = currency_code.upper()
    ext_id = f"manual:{_slugify(clean_name)}:{curr.lower()}"
    existing = conn.execute(
        "SELECT id FROM accounts WHERE source = 'manual' AND external_id = ?",
        (ext_id,),
    ).fetchone()
    if existing is not None:
        return int(existing["id"])
    return upsert_account(
        conn,
        {
            "external_id": ext_id,
            "source": "manual",
            "institution_name": inst,
            "name": clean_name,
            "account_type": "BANK",
            "subtype": "MANUAL_ACCOUNT",
            "currency_code": curr,
            "balance": 0.0,
            "last_sync_at": utc_now_iso(),
        },
    )


def _normalize_institution_display(name: str | None) -> str:
    if not name:
        return ""
    cleaned = str(name).strip()
    if cleaned.lower() == "picpay":
        return "PicPay"
    if cleaned.lower() in ("mercadopago", "mercado pago"):
        return "Mercado Pago"
    return cleaned


def _normalize_merchant(description: str | None) -> str:
    if not description:
        return "Sem descrição"
    text = str(description).strip()
    text = _PARC_TAG_RE.sub("", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return "Sem descrição"
    return text


def _serialize_tx_row(row: sqlite3.Row) -> dict[str, Any]:
    tags_raw = row["tags_json"]
    try:
        tags = json.loads(tags_raw) if tags_raw else []
        if not isinstance(tags, list):
            tags = []
    except (TypeError, ValueError):
        tags = []

    return {
        "id": int(row["id"]),
        "external_id": row["external_id"],
        "account_id": int(row["account_id"]),
        "account_name": row["account_name"],
        "institution_name": _normalize_institution_display(row["institution_name"]),
        "account_type": row["account_type"],
        "source": row["source"],
        "date": row["date"],
        "description": row["description"],
        "description_raw": row["description_raw"],
        "amount": _round2(row["amount"]),
        "currency_code": row["currency_code"],
        "tx_type": row["tx_type"],
        "status": row["status"],
        "category_raw": row["category_raw"],
        "category": row["category"],
        "category_manual": bool(row["category_manual"]),
        "tags": tags,
        "is_internal_transfer": bool(row["is_internal_transfer"]),
        "transfer_manual": bool(row["transfer_manual"]) if "transfer_manual" in row.keys() else False,
        "transfer_pair_id": row["transfer_pair_id"],
        "installment_number": row["installment_number"],
        "total_installments": row["total_installments"],
    }


def _fetch_tx_by_id(conn: sqlite3.Connection, tx_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT t.*, a.name AS account_name, a.institution_name, a.account_type
        FROM transactions t
        JOIN accounts a ON a.id = t.account_id
        WHERE t.id = ?
        """,
        (tx_id,),
    ).fetchone()
    if row is None:
        return None
    return _serialize_tx_row(row)


def _batch_monthly_cashflow(
    conn: sqlite3.Connection,
    months_list: list[str],
    fx_rates: dict[str, float],
) -> dict[str, tuple[float, float]]:
    """Aggregate income and expenses for multiple months in a single indexed range scan."""
    buckets: dict[str, list[float]] = {ym: [0.0, 0.0] for ym in months_list}
    if not months_list:
        return {}
    start_date, _ = month_bounds(min(months_list))
    _, end_date = month_bounds(max(months_list))
    rows = conn.execute(
        """
        SELECT date, amount, currency_code
        FROM transactions
        WHERE is_internal_transfer = 0
          AND date >= ? AND date <= ?
        """,
        (start_date, end_date),
    ).fetchall()
    for r in rows:
        ym = str(r["date"])[:7]
        acc = buckets.get(ym)
        if acc is None:
            continue
        val_brl = _to_brl(float(r["amount"]), str(r["currency_code"]), fx_rates)
        if val_brl >= 0:
            acc[0] += val_brl
        else:
            acc[1] += abs(val_brl)
    return {ym: (_round2(vals[0]), _round2(vals[1])) for ym, vals in buckets.items()}


def _build_transaction_filters(
    search: str | None,
    month: str | None,
    account_id: int | None,
    category: str | None,
    tx_type: str | None,
    include_transfers: bool,
    uncategorized_only: bool,
) -> tuple[str, list[Any]]:
    where: list[str] = ["1=1"]
    params: list[Any] = []

    if search and search.strip():
        like = f"%{search.strip()}%"
        where.append(
            "(t.description LIKE ? OR t.description_raw LIKE ? "
            "OR COALESCE(t.category, '') LIKE ? OR a.institution_name LIKE ?)"
        )
        params.extend([like, like, like, like])

    if month and month.strip():
        if not _MONTH_RE.match(month.strip()):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Invalid month format. Expected YYYY-MM.",
            )
        m_start, m_end = month_bounds(month.strip())
        where.append("t.date >= ? AND t.date <= ?")
        params.extend([m_start, m_end])

    if account_id is not None:
        where.append("t.account_id = ?")
        params.append(account_id)

    if uncategorized_only:
        where.append("(t.category IS NULL OR TRIM(t.category) = '')")
    elif category and category.strip():
        if category.strip() == "__uncategorized__":
            where.append("(t.category IS NULL OR TRIM(t.category) = '')")
        else:
            where.append("t.category = ?")
            params.append(category.strip())

    if tx_type and tx_type.strip().upper() in ("CREDIT", "DEBIT"):
        where.append("t.tx_type = ?")
        params.append(tx_type.strip().upper())

    if not include_transfers:
        where.append("t.is_internal_transfer = 0")

    return " AND ".join(where), params


def _parse_locale_number(raw: str) -> float | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    text = re.sub(r"[R$€£\s]", "", text)
    text = re.sub(r"[^0-9,.\-+]", "", text)
    if not text or text in ("+", "-", ".", ","):
        return None

    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        parts = text.split(",")
        if len(parts[-1]) in (1, 2):
            text = "".join(parts[:-1]) + "." + parts[-1]
        else:
            text = "".join(parts)

    try:
        return float(text)
    except ValueError:
        return None


def _parse_flexible_date(raw: str) -> str | None:
    if not raw:
        return None
    text = str(raw).strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}", text):
        return text[:10]
    match_br = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", text)
    if match_br:
        a, b, year = int(match_br.group(1)), int(match_br.group(2)), int(match_br.group(3))
        if a > 12:
            day, month = a, b
        elif b > 12:
            month, day = a, b
        else:
            # Default to DD/MM/YYYY for BR extracts.
            day, month = a, b
        try:
            return date(year, month, day).isoformat()
        except ValueError:
            return None
    return None


def _norm_header(header: str) -> str:
    return re.sub(r"\s+", " ", header.replace("\ufeff", "").strip().lower())


def _parse_csv_rows(
    csv_content: str,
    default_currency: str,
) -> tuple[list[dict[str, Any]], int]:
    """Parse PayPal BR/US or generic bank CSV into normalized transaction dicts."""
    sample = csv_content[:4096]
    delimiter = ";" if sample.count(";") > sample.count(",") else ","
    reader = csv.DictReader(io.StringIO(csv_content.strip()), delimiter=delimiter)
    if not reader.fieldnames:
        return [], 0

    header_map = {_norm_header(h): h for h in reader.fieldnames if h}

    def pick(row: dict[str, Any], candidates: tuple[str, ...]) -> str:
        for cand in candidates:
            orig_key = header_map.get(cand)
            if orig_key is not None and row.get(orig_key) is not None:
                val = str(row[orig_key]).strip()
                if val:
                    return val
        return ""

    parsed: list[dict[str, Any]] = []
    skipped = 0

    for row in reader:
        raw_date = pick(row, ("date", "data", "transaction date", "data da transação"))
        iso_date = _parse_flexible_date(raw_date)
        raw_amount = pick(
            row,
            ("gross", "bruto", "amount", "valor", "net", "líquido", "liquido", "value"),
        )
        num_amount = _parse_locale_number(raw_amount)
        if not iso_date or num_amount is None or abs(num_amount) < 1e-9:
            skipped += 1
            continue

        desc = pick(
            row,
            ("name", "nome", "description", "descrição", "descricao", "title", "título", "memo"),
        )
        tx_kind = pick(row, ("type", "tipo"))
        if not desc:
            desc = tx_kind or "Lançamento CSV"

        currency = pick(row, ("currency", "moeda")).upper() or default_currency.upper()
        if len(currency) != 3:
            currency = default_currency.upper()

        tx_id_raw = pick(
            row,
            ("transaction id", "código da transação", "codigo da transacao", "id"),
        )
        status_val = pick(row, ("status", "situação", "situacao")) or "POSTED"

        if tx_id_raw:
            external_id = f"csv:{tx_id_raw}"
        else:
            digest = hashlib.sha256(
                f"{iso_date}|{desc}|{num_amount:.2f}|{currency}|{tx_kind}".encode("utf-8")
            ).hexdigest()[:24]
            external_id = f"csv:{digest}"

        parsed.append(
            {
                "external_id": external_id,
                "date": iso_date,
                "description": desc,
                "description_raw": f"{desc} ({tx_kind})" if tx_kind and tx_kind not in desc else desc,
                "amount": _round2(num_amount),
                "currency_code": currency,
                "tx_type": "CREDIT" if num_amount >= 0 else "DEBIT",
                "status": status_val,
                "category_raw": tx_kind or None,
            }
        )

    return parsed, skipped


# ---------------------------------------------------------------------------
# Reusable Query Functions (shared by FastAPI routes and fin_query.py CLI)
# ---------------------------------------------------------------------------


def query_overview(
    conn: sqlite3.Connection,
    month: str | None = None,
    pluggy_key_expires_at: str | None = None,
) -> dict[str, Any]:
    """Compute consolidated net worth, per-institution summary, and cashflow."""
    selected_month = _validate_month_param(month, conn)
    prev_month = _add_months(selected_month, -1)
    fx_rates = get_fx_rates(conn)

    accounts = conn.execute(
        "SELECT * FROM accounts ORDER BY source, institution_name, name"
    ).fetchall()
    investments = conn.execute("SELECT * FROM investments WHERE balance > 0").fetchall()

    saldo_livre_brl = 0.0
    wise_brl = 0.0
    faturas_abertas_brl = 0.0
    institutions_map: dict[str, dict[str, Any]] = {}

    def get_inst(name: str) -> dict[str, Any]:
        if name not in institutions_map:
            institutions_map[name] = {
                "institution_name": name,
                "liquid_brl": 0.0,
                "investments_brl": 0.0,
                "credit_open_brl": 0.0,
                "net_brl": 0.0,
                "accounts_count": 0,
                "active_investments_count": 0,
            }
        return institutions_map[name]

    for acc in accounts:
        bal_brl = _to_brl(float(acc["balance"]), str(acc["currency_code"]), fx_rates)
        inst = get_inst(_normalize_institution_display(acc["institution_name"]))
        inst["accounts_count"] += 1
        if acc["account_type"] == "CREDIT":
            faturas_abertas_brl += bal_brl
            inst["credit_open_brl"] += bal_brl
        elif acc["source"] == "wise":
            wise_brl += bal_brl
            inst["liquid_brl"] += bal_brl
        else:
            saldo_livre_brl += bal_brl
            inst["liquid_brl"] += bal_brl

    cofrinhos_brl = 0.0
    for inv in investments:
        bal_brl = _to_brl(float(inv["balance"]), str(inv["currency_code"]), fx_rates)
        cofrinhos_brl += bal_brl
        inst = get_inst(_normalize_institution_display(inv["institution_name"]))
        inst["investments_brl"] += bal_brl
        inst["active_investments_count"] += 1

    institutions = []
    for inst in institutions_map.values():
        inst["liquid_brl"] = _round2(inst["liquid_brl"])
        inst["investments_brl"] = _round2(inst["investments_brl"])
        inst["credit_open_brl"] = _round2(inst["credit_open_brl"])
        inst["net_brl"] = _round2(
            inst["liquid_brl"] + inst["investments_brl"] - inst["credit_open_brl"]
        )
        institutions.append(inst)
    institutions.sort(key=lambda x: x["net_brl"], reverse=True)

    ativos_brutos_brl = saldo_livre_brl + cofrinhos_brl + wise_brl
    patrimonio_liquido_brl = ativos_brutos_brl - faturas_abertas_brl

    month_window = [_add_months(selected_month, offset) for offset in range(-5, 1)]
    cf_map = _batch_monthly_cashflow(conn, month_window, fx_rates)

    income, expenses = cf_map.get(selected_month, (0.0, 0.0))
    net = _round2(income - expenses)
    savings_rate = round((net / income) * 100.0, 1) if income > 0 else 0.0

    prev_income, prev_expenses = cf_map.get(prev_month, (0.0, 0.0))
    prev_net = _round2(prev_income - prev_expenses)

    recent_cashflow = [
        {
            "month": ym,
            "income": cf_map[ym][0],
            "expenses": cf_map[ym][1],
            "net": _round2(cf_map[ym][0] - cf_map[ym][1]),
        }
        for ym in month_window
    ]

    sel_start, sel_end = month_bounds(selected_month)
    cat_rows = conn.execute(
        """
        SELECT COALESCE(NULLIF(TRIM(category), ''), 'Sem categoria') AS cat,
               amount, currency_code
        FROM transactions
        WHERE is_internal_transfer = 0
          AND date >= ? AND date <= ?
          AND amount < 0
        """,
        (sel_start, sel_end),
    ).fetchall()
    cat_totals: dict[str, float] = {}
    for r in cat_rows:
        val = abs(_to_brl(float(r["amount"]), str(r["currency_code"]), fx_rates))
        cat_totals[str(r["cat"])] = cat_totals.get(str(r["cat"]), 0.0) + val

    top_categories = [
        {
            "category": cat,
            "amount": _round2(amt),
            "pct": round((amt / expenses) * 100.0, 1) if expenses > 0 else 0.0,
        }
        for cat, amt in sorted(cat_totals.items(), key=lambda kv: kv[1], reverse=True)
    ]

    uncategorized_count = int(
        conn.execute(
            """
            SELECT COUNT(*) FROM transactions
            WHERE category IS NULL OR TRIM(category) = ''
            """
        ).fetchone()[0]
    )

    last_sync_row = conn.execute(
        """
        SELECT id, source, status, started_at, finished_at,
               accounts_synced, investments_synced, transactions_new,
               transactions_updated, message
        FROM sync_logs
        ORDER BY id DESC
        LIMIT 1
        """
    ).fetchone()
    last_sync = dict(last_sync_row) if last_sync_row else None

    return {
        "selected_month": selected_month,
        "available_months": _available_months(conn),
        "totals": {
            "patrimonio_liquido_brl": _round2(patrimonio_liquido_brl),
            "ativos_brutos_brl": _round2(ativos_brutos_brl),
            "saldo_livre_brl": _round2(saldo_livre_brl),
            "cofrinhos_brl": _round2(cofrinhos_brl),
            "wise_brl": _round2(wise_brl),
            "faturas_abertas_brl": _round2(faturas_abertas_brl),
        },
        "institutions": institutions,
        "cashflow": {
            "income": income,
            "expenses": expenses,
            "net": net,
            "savings_rate": savings_rate,
            "prev_month": prev_month,
            "prev_income": prev_income,
            "prev_expenses": prev_expenses,
            "prev_net": prev_net,
            "income_delta_pct": _pct_delta(income, prev_income),
            "expenses_delta_pct": _pct_delta(expenses, prev_expenses),
            "net_delta_pct": _pct_delta(net, prev_net),
        },
        "recent_cashflow": recent_cashflow,
        "top_categories": top_categories,
        "uncategorized_count": uncategorized_count,
        "fx_rates": fx_rates,
        "last_sync": last_sync,
        "pluggy_key_expiry": _pluggy_expiry_info(pluggy_key_expires_at),
    }


def query_cards(
    conn: sqlite3.Connection,
    projection_months: int = 12,
) -> dict[str, Any]:
    """List credit cards, utilization, recent transactions, and installment projection."""
    fx_rates = get_fx_rates(conn)
    card_rows = conn.execute(
        """
        SELECT id, institution_name, name, currency_code, balance,
               credit_limit, available_credit_limit, balance_close_date,
               balance_due_date, custom_close_day, custom_due_day, last_sync_at
        FROM accounts
        WHERE account_type = 'CREDIT'
        ORDER BY institution_name, name
        """
    ).fetchall()

    cards: list[dict[str, Any]] = []
    for c in card_rows:
        card_id = int(c["id"])
        bal = float(c["balance"])
        limit = float(c["credit_limit"]) if c["credit_limit"] is not None else None
        avail = (
            float(c["available_credit_limit"])
            if c["available_credit_limit"] is not None
            else None
        )
        util_pct = round((bal / limit) * 100.0, 1) if limit and limit > 0 else 0.0

        tx_rows = conn.execute(
            """
            SELECT t.*, a.name AS account_name, a.institution_name, a.account_type
            FROM transactions t
            JOIN accounts a ON a.id = t.account_id
            WHERE t.account_id = ?
            ORDER BY t.date DESC, t.id DESC
            LIMIT 100
            """,
            (card_id,),
        ).fetchall()

        cycle = resolve_card_cycle(c)
        cards.append(
            {
                "id": card_id,
                "institution_name": _normalize_institution_display(c["institution_name"]),
                "name": c["name"],
                "currency_code": c["currency_code"],
                "balance": _round2(bal),
                "balance_brl": _round2(_to_brl(bal, str(c["currency_code"]), fx_rates)),
                "credit_limit": _round2(limit) if limit is not None else None,
                "available_credit_limit": _round2(avail) if avail is not None else None,
                "utilization_pct": util_pct,
                "balance_close_date": c["balance_close_date"],
                "balance_due_date": c["balance_due_date"],
                **cycle,
                "last_sync_at": c["last_sync_at"],
                "transactions": [_serialize_tx_row(r) for r in tx_rows],
            }
        )

    inst_rows = conn.execute(
        """
        SELECT t.account_id, t.date, t.description, t.amount, t.currency_code,
               t.installment_number, t.total_installments,
               a.institution_name, a.name AS account_name
        FROM transactions t
        JOIN accounts a ON a.id = t.account_id
        WHERE a.account_type = 'CREDIT'
          AND t.tx_type = 'DEBIT'
          AND t.installment_number IS NOT NULL
          AND t.total_installments IS NOT NULL
          AND t.total_installments > 1
        ORDER BY t.date ASC, t.installment_number ASC
        """
    ).fetchall()

    series_buckets: dict[tuple[int, str, int], list[dict[str, Any]]] = {}
    for r in inst_rows:
        inst_num = int(r["installment_number"])
        total_inst = int(r["total_installments"])
        abs_amt_brl = _round2(
            abs(_to_brl(float(r["amount"]), str(r["currency_code"]), fx_rates))
        )
        norm_desc = _normalize_merchant(r["description"])
        base_key = (int(r["account_id"]), norm_desc.lower(), total_inst)
        clusters = series_buckets.setdefault(base_key, [])
        matched_plan = None
        for plan in clusters:
            tol = max(1.0, plan["installment_amount"] * 0.05)
            if abs(abs_amt_brl - plan["installment_amount"]) <= tol:
                matched_plan = plan
                break
        if matched_plan is None:
            clusters.append(
                {
                    "account_id": int(r["account_id"]),
                    "card_label": f"{_normalize_institution_display(r['institution_name'])} {r['account_name']}",
                    "description": norm_desc,
                    "max_inst": inst_num,
                    "total_installments": total_inst,
                    "latest_date": str(r["date"])[:10],
                    "installment_amount": abs_amt_brl,
                }
            )
        elif inst_num >= matched_plan["max_inst"] or (
            inst_num == matched_plan["max_inst"]
            and str(r["date"])[:10] > matched_plan["latest_date"]
        ):
            matched_plan["max_inst"] = inst_num
            matched_plan["latest_date"] = str(r["date"])[:10]
            matched_plan["installment_amount"] = abs_amt_brl

    all_series = [plan for clusters in series_buckets.values() for plan in clusters]

    ref_month = _resolve_default_month(conn)
    buckets: dict[str, dict[str, Any]] = {}
    for offset in range(1, projection_months + 1):
        ym = _add_months(ref_month, offset)
        buckets[ym] = {"month": ym, "total": 0.0, "by_card": {}, "items": []}

    active_installments: list[dict[str, Any]] = []
    for plan in all_series:
        remaining = plan["total_installments"] - plan["max_inst"]
        if remaining <= 0:
            continue
        latest_ym = plan["latest_date"][:7]
        active_installments.append(
            {
                "account_id": plan["account_id"],
                "card_label": plan["card_label"],
                "description": plan["description"],
                "current_installment": plan["max_inst"],
                "total_installments": plan["total_installments"],
                "remaining_installments": remaining,
                "installment_amount": _round2(plan["installment_amount"]),
                "remaining_total": _round2(remaining * plan["installment_amount"]),
                "last_posted_date": plan["latest_date"],
            }
        )
        for k in range(1, remaining + 1):
            target_ym = _add_months(latest_ym, k)
            if target_ym in buckets:
                b = buckets[target_ym]
                amt = plan["installment_amount"]
                b["total"] = _round2(b["total"] + amt)
                lbl = plan["card_label"]
                b["by_card"][lbl] = _round2(b["by_card"].get(lbl, 0.0) + amt)
                b["items"].append(
                    {
                        "card_label": lbl,
                        "description": plan["description"],
                        "installment": f"{plan['max_inst'] + k}/{plan['total_installments']}",
                        "amount": _round2(amt),
                    }
                )

    projection = [buckets[k] for k in sorted(buckets.keys())]
    total_limit = sum(c["credit_limit"] or 0.0 for c in cards)
    total_balance = sum(c["balance_brl"] for c in cards)

    return {
        "cards": cards,
        "reference_month": ref_month,
        "totals": {
            "balance_brl": _round2(total_balance),
            "credit_limit_brl": _round2(total_limit),
            "utilization_pct": round((total_balance / total_limit) * 100.0, 1)
            if total_limit > 0
            else 0.0,
            "active_installments_remaining_brl": _round2(
                sum(i["remaining_total"] for i in active_installments)
            ),
        },
        "active_installments": sorted(
            active_installments, key=lambda x: x["remaining_total"], reverse=True
        ),
        "projection": projection,
    }


def query_budgets(
    conn: sqlite3.Connection,
    month: str | None = None,
) -> dict[str, Any]:
    """Compute monthly budget consumption and pace projection."""
    selected_month = _validate_month_param(month, conn)
    fx_rates = get_fx_rates(conn)
    y = int(selected_month[:4])
    m = int(selected_month[5:7])
    _, days_in_month = calendar.monthrange(y, m)
    today = today_brt()
    if y == today.year and m == today.month:
        elapsed_days = max(1, today.day)
    elif (y, m) < (today.year, today.month):
        elapsed_days = days_in_month
    else:
        elapsed_days = 1

    b_start, b_end = month_bounds(selected_month)
    spend_rows = conn.execute(
        """
        SELECT category, amount, currency_code
        FROM transactions
        WHERE is_internal_transfer = 0
          AND date >= ? AND date <= ?
          AND amount < 0
          AND category IS NOT NULL
        """,
        (b_start, b_end),
    ).fetchall()
    spent_by_cat: dict[str, float] = {}
    for r in spend_rows:
        cat = str(r["category"])
        val = abs(_to_brl(float(r["amount"]), str(r["currency_code"]), fx_rates))
        spent_by_cat[cat] = spent_by_cat.get(cat, 0.0) + val

    rows = conn.execute(
        "SELECT id, category, monthly_limit, currency_code, is_active FROM budgets ORDER BY category"
    ).fetchall()
    items = []
    for r in rows:
        limit = float(r["monthly_limit"])
        limit_brl = _to_brl(limit, str(r["currency_code"]), fx_rates)
        spent = spent_by_cat.get(str(r["category"]), 0.0)
        pct_used = round((spent / limit_brl) * 100.0, 1) if limit_brl > 0 else 0.0
        projected = (spent / elapsed_days) * days_in_month
        projected_pct = round((projected / limit_brl) * 100.0, 1) if limit_brl > 0 else 0.0
        if spent > limit_brl or pct_used >= 100:
            pace_status = "exceeded"
        elif projected > limit_brl or pct_used >= 80:
            pace_status = "warning"
        else:
            pace_status = "ok"

        items.append(
            {
                "id": int(r["id"]),
                "category": r["category"],
                "monthly_limit": _round2(limit),
                "currency_code": r["currency_code"],
                "is_active": bool(r["is_active"]),
                "spent": _round2(spent),
                "remaining": _round2(limit_brl - spent),
                "pct_used": pct_used,
                "projected_spent": _round2(projected),
                "projected_pct": projected_pct,
                "pace_status": pace_status,
            }
        )

    return {
        "month": selected_month,
        "elapsed_days": elapsed_days,
        "days_in_month": days_in_month,
        "items": items,
    }


def query_goals(conn: sqlite3.Connection) -> dict[str, Any]:
    """Compute progress of financial goals including optional investment links."""
    fx_rates = get_fx_rates(conn)
    inv_rows = conn.execute(
        "SELECT institution_name, name, subtype, balance, currency_code FROM investments WHERE balance > 0"
    ).fetchall()
    rows = conn.execute("SELECT * FROM goals ORDER BY status, target_date, id").fetchall()
    today = today_brt()

    items = []
    for r in rows:
        target = float(r["target_amount"])
        manual_current = float(r["current_amount"])
        flt = (r["linked_investment_filter"] or "").strip()
        linked_amt = 0.0
        if flt:
            flt_lower = flt.lower()
            for inv in inv_rows:
                hay = f"{inv['institution_name']} {inv['name']} {inv['subtype'] or ''}".lower()
                if flt_lower in hay:
                    linked_amt += _to_brl(
                        float(inv["balance"]), str(inv["currency_code"]), fx_rates
                    )
        effective_current = manual_current + linked_amt if flt else manual_current
        progress_pct = (
            min(100.0, round((effective_current / target) * 100.0, 1))
            if target > 0
            else 0.0
        )
        days_to_target = None
        if r["target_date"]:
            parsed_target = _parse_flexible_date(str(r["target_date"]))
            if parsed_target:
                days_to_target = (date.fromisoformat(parsed_target) - today).days

        items.append(
            {
                "id": int(r["id"]),
                "name": r["name"],
                "target_amount": _round2(target),
                "current_amount": _round2(manual_current),
                "linked_investment_filter": r["linked_investment_filter"],
                "linked_amount": _round2(linked_amt),
                "effective_current_amount": _round2(effective_current),
                "remaining_amount": _round2(max(0.0, target - effective_current)),
                "progress_pct": progress_pct,
                "target_date": r["target_date"],
                "days_to_target": days_to_target,
                "status": r["status"],
            }
        )
    return {"items": items}


def query_sync_logs(
    conn: sqlite3.Connection,
    limit: int = 20,
    pluggy_key_expires_at: str | None = None,
    sync_in_progress: bool = False,
) -> dict[str, Any]:
    """Return recent synchronization logs and Pluggy key expiry metadata."""
    rows = conn.execute(
        """
        SELECT id, started_at, finished_at, source, status,
               accounts_synced, investments_synced, transactions_new,
               transactions_updated, message
        FROM sync_logs
        ORDER BY id DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return {
        "items": [dict(r) for r in rows],
        "sync_in_progress": sync_in_progress,
        "pluggy_key_expiry": _pluggy_expiry_info(pluggy_key_expires_at),
    }


# ---------------------------------------------------------------------------
# App Factory
# ---------------------------------------------------------------------------


def create_app(
    db_path: Path | str | None = None,
    settings: Settings | None = None,
    mount_frontend: bool = True,
) -> FastAPI:
    """Create and configure the FastAPI application instance."""
    resolved_settings = settings or load_settings()
    resolved_db_path = Path(db_path) if db_path is not None else resolved_settings.db_path
    sync_lock = threading.Lock()

    # Ensure schema and seed rules exist on startup.
    startup_conn = get_connection(resolved_db_path)
    try:
        init_db(startup_conn)
    finally:
        startup_conn.close()

    app = FastAPI(
        title="zT Finanças API",
        version="3.0.0",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
    )
    app.state.db_path = resolved_db_path
    app.state.settings = resolved_settings
    app.state.sync_lock = sync_lock

    api = APIRouter(prefix="/api")

    def open_db() -> sqlite3.Connection:
        return get_connection(resolved_db_path)

    # ------------------------------------------------------------------
    # Overview
    # ------------------------------------------------------------------

    @api.get("/overview")
    def get_overview(month: str | None = None) -> dict[str, Any]:
        conn = open_db()
        try:
            return query_overview(
                conn,
                month=month,
                pluggy_key_expires_at=resolved_settings.pluggy_key_expires_at,
            )
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Accounts
    # ------------------------------------------------------------------

    @api.get("/accounts")
    def get_accounts() -> dict[str, Any]:
        conn = open_db()
        try:
            fx_rates = get_fx_rates(conn)
            rows = conn.execute(
                """
                SELECT id, external_id, source, institution_name, name, account_type,
                       subtype, currency_code, balance, credit_limit,
                       available_credit_limit, balance_close_date, balance_due_date,
                       last_sync_at
                FROM accounts
                ORDER BY source, institution_name, name
                """
            ).fetchall()

            liquid_accounts: list[dict[str, Any]] = []
            wise_accounts: list[dict[str, Any]] = []
            credit_accounts: list[dict[str, Any]] = []
            manual_accounts: list[dict[str, Any]] = []

            for r in rows:
                curr = str(r["currency_code"]).upper()
                bal = float(r["balance"])
                rate = 1.0 if curr == "BRL" else fx_rates.get(f"{curr}-BRL")
                bal_brl = _round2(bal * rate) if rate is not None else _round2(bal)
                item = {
                    "id": int(r["id"]),
                    "external_id": r["external_id"],
                    "source": r["source"],
                    "institution_name": r["institution_name"],
                    "name": r["name"],
                    "account_type": r["account_type"],
                    "subtype": r["subtype"],
                    "currency_code": curr,
                    "balance": _round2(bal),
                    "fx_rate": rate,
                    "balance_brl": bal_brl,
                    "credit_limit": _round2(r["credit_limit"]) if r["credit_limit"] is not None else None,
                    "available_credit_limit": (
                        _round2(r["available_credit_limit"])
                        if r["available_credit_limit"] is not None
                        else None
                    ),
                    "balance_close_date": r["balance_close_date"],
                    "balance_due_date": r["balance_due_date"],
                    "last_sync_at": r["last_sync_at"],
                }
                if r["account_type"] == "CREDIT":
                    credit_accounts.append(item)
                elif r["source"] == "wise":
                    wise_accounts.append(item)
                elif r["source"] == "manual":
                    manual_accounts.append(item)
                else:
                    liquid_accounts.append(item)

            return {
                "liquid_accounts": liquid_accounts,
                "wise_accounts": wise_accounts,
                "credit_accounts": credit_accounts,
                "manual_accounts": manual_accounts,
                "fx_rates": fx_rates,
                "totals": {
                    "liquid_brl": _round2(sum(a["balance_brl"] for a in liquid_accounts)),
                    "manual_brl": _round2(sum(a["balance_brl"] for a in manual_accounts)),
                    "wise_brl": _round2(sum(a["balance_brl"] for a in wise_accounts)),
                    "credit_open_brl": _round2(sum(a["balance_brl"] for a in credit_accounts)),
                },
            }
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Credit Cards & Installment Projection
    # ------------------------------------------------------------------

    @api.get("/cards")
    def get_cards(
        projection_months: int = Query(default=12, ge=1, le=24),
    ) -> dict[str, Any]:
        conn = open_db()
        try:
            return query_cards(conn, projection_months=projection_months)
        finally:
            conn.close()

    @api.patch("/cards/{account_id}/dates")
    def patch_card_dates(account_id: int, payload: CardDatesPatch) -> dict[str, Any]:
        conn = open_db()
        try:
            existing = conn.execute(
                """
                SELECT id, account_type, institution_name, name, balance,
                       balance_close_date, balance_due_date,
                       custom_close_day, custom_due_day
                FROM accounts
                WHERE id = ?
                """,
                (account_id,),
            ).fetchone()
            if existing is None or str(existing["account_type"]) != "CREDIT":
                raise HTTPException(status_code=404, detail="Credit card account not found.")

            fields = payload.model_fields_set
            new_close = payload.close_day if "close_day" in fields else existing["custom_close_day"]
            new_due = payload.due_day if "due_day" in fields else existing["custom_due_day"]

            conn.execute(
                """
                UPDATE accounts
                SET custom_close_day = ?, custom_due_day = ?
                WHERE id = ?
                """,
                (new_close, new_due, account_id),
            )
            conn.commit()

            updated = conn.execute(
                """
                SELECT id, institution_name, name, balance,
                       balance_close_date, balance_due_date,
                       custom_close_day, custom_due_day
                FROM accounts
                WHERE id = ?
                """,
                (account_id,),
            ).fetchone()
            cycle = resolve_card_cycle(updated)
            return {
                "id": int(updated["id"]),
                "institution_name": _normalize_institution_display(updated["institution_name"]),
                "name": updated["name"],
                **cycle,
            }
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Investments / Cofrinhos
    # ------------------------------------------------------------------

    @api.get("/investments")
    def get_investments(include_zero: bool = False) -> dict[str, Any]:
        conn = open_db()
        try:
            fx_rates = get_fx_rates(conn)
            all_rows = conn.execute(
                """
                SELECT id, external_id, source, institution_name, name, investment_type,
                       subtype, currency_code, balance, amount_original, annual_rate,
                       due_date, last_sync_at
                FROM investments
                ORDER BY institution_name, balance DESC, name
                """
            ).fetchall()

            total_count = len(all_rows)
            hidden_zero_count = sum(1 for r in all_rows if float(r["balance"]) <= 0)
            active_count = total_count - hidden_zero_count

            groups_map: dict[str, dict[str, Any]] = {}
            total_brl = 0.0

            for r in all_rows:
                bal = float(r["balance"])
                if not include_zero and bal <= 0:
                    continue
                curr = str(r["currency_code"]).upper()
                bal_brl = _to_brl(bal, curr, fx_rates)
                total_brl += bal_brl
                raw_rate = r["annual_rate"]
                clean_rate = (
                    float(raw_rate)
                    if raw_rate is not None and float(raw_rate) > 0
                    else None
                )
                inst = _normalize_institution_display(r["institution_name"])
                if inst not in groups_map:
                    groups_map[inst] = {
                        "institution_name": inst,
                        "total_brl": 0.0,
                        "count": 0,
                        "items": [],
                    }
                g = groups_map[inst]
                g["total_brl"] += bal_brl
                g["count"] += 1
                g["items"].append(
                    {
                        "id": int(r["id"]),
                        "name": r["name"],
                        "investment_type": r["investment_type"],
                        "subtype": r["subtype"],
                        "currency_code": curr,
                        "balance": _round2(bal),
                        "balance_brl": _round2(bal_brl),
                        "amount_original": (
                            _round2(r["amount_original"])
                            if r["amount_original"] is not None
                            else None
                        ),
                        "annual_rate": clean_rate,
                        "due_date": r["due_date"],
                        "last_sync_at": r["last_sync_at"],
                    }
                )

            groups = []
            for g in groups_map.values():
                g["total_brl"] = _round2(g["total_brl"])
                groups.append(g)
            groups.sort(key=lambda x: x["total_brl"], reverse=True)

            return {
                "include_zero": include_zero,
                "hidden_zero_count": hidden_zero_count,
                "active_count": active_count,
                "total_count": total_count,
                "total_brl": _round2(total_brl),
                "groups": groups,
            }
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Transactions
    # ------------------------------------------------------------------

    @api.get("/transactions")
    def list_transactions(
        search: str | None = None,
        month: str | None = None,
        account_id: int | None = None,
        category: str | None = None,
        tx_type: str | None = None,
        include_transfers: bool = True,
        uncategorized_only: bool = False,
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        conn = open_db()
        try:
            fx_rates = get_fx_rates(conn)
            where_sql, params = _build_transaction_filters(
                search=search,
                month=month,
                account_id=account_id,
                category=category,
                tx_type=tx_type,
                include_transfers=include_transfers,
                uncategorized_only=uncategorized_only,
            )

            summary_rows = conn.execute(
                f"""
                SELECT t.amount, t.currency_code
                FROM transactions t
                JOIN accounts a ON a.id = t.account_id
                WHERE {where_sql}
                """,
                params,
            ).fetchall()

            total = len(summary_rows)
            income_brl = 0.0
            expenses_brl = 0.0
            for r in summary_rows:
                val = _to_brl(float(r["amount"]), str(r["currency_code"]), fx_rates)
                if val >= 0:
                    income_brl += val
                else:
                    expenses_brl += abs(val)

            offset = (page - 1) * page_size
            rows = conn.execute(
                f"""
                SELECT t.*, a.name AS account_name, a.institution_name, a.account_type
                FROM transactions t
                JOIN accounts a ON a.id = t.account_id
                WHERE {where_sql}
                ORDER BY t.date DESC, t.id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, page_size, offset],
            ).fetchall()

            uncategorized_global = int(
                conn.execute(
                    "SELECT COUNT(*) FROM transactions WHERE category IS NULL OR TRIM(category) = ''"
                ).fetchone()[0]
            )

            cat_tx = {
                str(r[0])
                for r in conn.execute(
                    "SELECT DISTINCT category FROM transactions "
                    "WHERE category IS NOT NULL AND TRIM(category) != ''"
                ).fetchall()
            }
            cat_rules = {
                str(r[0])
                for r in conn.execute("SELECT DISTINCT category FROM category_rules").fetchall()
            }
            categories = sorted(cat_tx | cat_rules)

            total_pages = max(1, (total + page_size - 1) // page_size)
            return {
                "items": [_serialize_tx_row(r) for r in rows],
                "total": total,
                "page": page,
                "page_size": page_size,
                "total_pages": total_pages,
                "summary": {
                    "count": total,
                    "income_brl": _round2(income_brl),
                    "expenses_brl": _round2(expenses_brl),
                    "net_brl": _round2(income_brl - expenses_brl),
                },
                "uncategorized_count": uncategorized_global,
                "categories": categories,
            }
        finally:
            conn.close()

    @api.get("/transactions/export")
    def export_transactions_csv(
        search: str | None = None,
        month: str | None = None,
        account_id: int | None = None,
        category: str | None = None,
        tx_type: str | None = None,
        include_transfers: bool = True,
        uncategorized_only: bool = False,
    ) -> Response:
        conn = open_db()
        try:
            where_sql, params = _build_transaction_filters(
                search=search,
                month=month,
                account_id=account_id,
                category=category,
                tx_type=tx_type,
                include_transfers=include_transfers,
                uncategorized_only=uncategorized_only,
            )
            rows = conn.execute(
                f"""
                SELECT t.*, a.name AS account_name, a.institution_name, a.account_type
                FROM transactions t
                JOIN accounts a ON a.id = t.account_id
                WHERE {where_sql}
                ORDER BY t.date DESC, t.id DESC
                """,
                params,
            ).fetchall()

            buf = io.StringIO()
            writer = csv.writer(buf, delimiter=";")
            writer.writerow(
                [
                    "Data",
                    "Descrição",
                    "Instituição",
                    "Conta",
                    "Tipo",
                    "Categoria",
                    "Valor",
                    "Moeda",
                    "Movimentação Interna",
                    "Parcela",
                    "Tags",
                ]
            )
            for r in rows:
                tx = _serialize_tx_row(r)
                inst_str = (
                    f"{tx['installment_number']}/{tx['total_installments']}"
                    if tx["installment_number"] and tx["total_installments"]
                    else ""
                )
                writer.writerow(
                    [
                        tx["date"],
                        tx["description"] or "",
                        tx["institution_name"],
                        tx["account_name"],
                        tx["tx_type"],
                        tx["category"] or "",
                        f"{tx['amount']:.2f}".replace(".", ","),
                        tx["currency_code"],
                        "Sim" if tx["is_internal_transfer"] else "Não",
                        inst_str,
                        ", ".join(tx["tags"]),
                    ]
                )

            csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
            suffix = f"-{month.strip()}" if month and month.strip() else ""
            return Response(
                content=csv_bytes,
                media_type="text/csv; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="zt-financas-extrato{suffix}.csv"'
                },
            )
        finally:
            conn.close()

    @api.patch("/transactions/{tx_id}")
    def patch_transaction(tx_id: int, payload: TransactionPatch) -> dict[str, Any]:
        conn = open_db()
        try:
            existing = conn.execute(
                "SELECT id, transfer_pair_id FROM transactions WHERE id = ?",
                (tx_id,),
            ).fetchone()
            if existing is None:
                raise HTTPException(status_code=404, detail="Transaction not found.")

            fields = payload.model_fields_set
            updates: list[str] = []
            params: list[Any] = []

            if "category" in fields:
                cat_val = payload.category.strip() if payload.category else ""
                if cat_val:
                    updates.extend(["category = ?", "category_manual = 1"])
                    params.append(cat_val)
                else:
                    updates.extend(["category = NULL", "category_manual = 0"])

            if "tags" in fields and payload.tags is not None:
                clean_tags = [t.strip() for t in payload.tags if t and t.strip()]
                updates.append("tags_json = ?")
                params.append(json.dumps(clean_tags, ensure_ascii=False))

            if "description" in fields and payload.description is not None:
                updates.append("description = ?")
                params.append(payload.description.strip())

            if "is_internal_transfer" in fields and payload.is_internal_transfer is not None:
                flag = 1 if payload.is_internal_transfer else 0
                updates.extend(["is_internal_transfer = ?", "transfer_manual = 1"])
                params.append(flag)
                if flag == 0:
                    updates.append("transfer_pair_id = NULL")
                    pair_id = existing["transfer_pair_id"]
                    if pair_id is not None:
                        conn.execute(
                            "UPDATE transactions SET is_internal_transfer = 0, transfer_pair_id = NULL, "
                            "transfer_manual = 1 WHERE id = ?",
                            (int(pair_id),),
                        )

            if updates:
                params.append(tx_id)
                conn.execute(
                    f"UPDATE transactions SET {', '.join(updates)} WHERE id = ?",
                    params,
                )
                conn.commit()

            updated = _fetch_tx_by_id(conn, tx_id)
            assert updated is not None
            return updated
        finally:
            conn.close()

    @api.post("/transactions/manual", status_code=status.HTTP_201_CREATED)
    def create_manual_transaction(payload: ManualTransactionCreate) -> dict[str, Any]:
        iso_date = _parse_flexible_date(payload.date)
        if not iso_date:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Invalid date format. Expected YYYY-MM-DD.",
            )
        if abs(payload.amount) < 1e-9:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Amount must be non-zero.",
            )

        conn = open_db()
        try:
            curr = payload.currency_code.upper()
            if payload.account_id is not None:
                acc_row = conn.execute(
                    "SELECT id, source FROM accounts WHERE id = ?",
                    (payload.account_id,),
                ).fetchone()
                if acc_row is None:
                    raise HTTPException(status_code=404, detail="Account not found.")
                acc_id = int(acc_row["id"])
                acc_source = str(acc_row["source"])
            else:
                acc_id = _ensure_manual_account(
                    conn,
                    account_name=payload.account_name,
                    institution_name=payload.institution_name,
                    currency_code=curr,
                )
                acc_source = "manual"

            signed_amount = (
                abs(payload.amount) if payload.tx_type == "CREDIT" else -abs(payload.amount)
            )
            cat_val = payload.category.strip() if payload.category else None
            digest = hashlib.sha256(
                f"{acc_id}|{iso_date}|{payload.description}|{signed_amount:.2f}|{utc_now_iso()}".encode(
                    "utf-8"
                )
            ).hexdigest()[:24]
            ext_id = f"manual:{digest}"

            tx_id, _ = upsert_transaction(
                conn,
                {
                    "external_id": ext_id,
                    "account_id": acc_id,
                    "source": "manual",
                    "date": iso_date,
                    "description": payload.description.strip(),
                    "description_raw": payload.description.strip(),
                    "amount": _round2(signed_amount),
                    "currency_code": curr,
                    "tx_type": payload.tx_type,
                    "status": "POSTED",
                    "category": cat_val,
                    "category_manual": 1 if cat_val else 0,
                    "tags_json": json.dumps([t.strip() for t in payload.tags if t.strip()]),
                    "is_internal_transfer": 1 if payload.is_internal_transfer else 0,
                },
            )

            if not cat_val:
                apply_category_rules(conn)
            if acc_source == "manual":
                conn.execute(
                    "UPDATE accounts SET balance = balance + ?, last_sync_at = ? WHERE id = ?",
                    (_round2(signed_amount), utc_now_iso(), acc_id),
                )
            conn.commit()
            created = _fetch_tx_by_id(conn, tx_id)
            assert created is not None
            return created
        finally:
            conn.close()

    @api.post("/transactions/import-csv")
    def import_csv_transactions(payload: CsvImportRequest) -> dict[str, Any]:
        parsed_rows, skipped = _parse_csv_rows(payload.csv_content, payload.currency_code)
        if not parsed_rows and skipped == 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="CSV appears empty or missing header row.",
            )

        conn = open_db()
        try:
            existing_ext = {
                str(r[0])
                for r in conn.execute(
                    "SELECT external_id FROM transactions WHERE source = 'manual'"
                ).fetchall()
            }

            preview_rows: list[dict[str, Any]] = []
            new_rows: list[dict[str, Any]] = []
            duplicate_count = 0

            for item in parsed_rows:
                is_dup = item["external_id"] in existing_ext
                if is_dup:
                    duplicate_count += 1
                else:
                    existing_ext.add(item["external_id"])
                    new_rows.append(item)
                preview_rows.append({**item, "is_duplicate": is_dup})

            if payload.preview:
                return {
                    "preview": True,
                    "account_name": payload.account_name,
                    "total_rows": len(parsed_rows),
                    "new_count": len(new_rows),
                    "duplicate_count": duplicate_count,
                    "skipped_count": skipped,
                    "rows": preview_rows[:100],
                }

            acc_id = _ensure_manual_account(
                conn,
                account_name=payload.account_name,
                institution_name=payload.account_name,
                currency_code=payload.currency_code,
            )

            imported_count = 0
            balance_delta = 0.0
            for item in new_rows:
                _, is_new = upsert_transaction(
                    conn,
                    {
                        **item,
                        "account_id": acc_id,
                        "source": "manual",
                    },
                )
                if is_new:
                    imported_count += 1
                    balance_delta += float(item["amount"])

            if imported_count:
                conn.execute(
                    "UPDATE accounts SET balance = balance + ?, last_sync_at = ? WHERE id = ?",
                    (_round2(balance_delta), utc_now_iso(), acc_id),
                )

            cat_res = run_post_processing(conn)
            return {
                "preview": False,
                "account_id": acc_id,
                "account_name": payload.account_name,
                "imported_count": imported_count,
                "duplicate_count": duplicate_count,
                "skipped_count": skipped,
                "categorized_count": cat_res.categorized_count,
                "transfer_pairs_detected": cat_res.transfer_pairs_detected,
            }
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Rules CRUD & Reapply
    # ------------------------------------------------------------------

    @api.get("/rules")
    def list_rules() -> dict[str, Any]:
        conn = open_db()
        try:
            rows = conn.execute(
                """
                SELECT id, pattern, category, priority, is_active
                FROM category_rules
                ORDER BY priority ASC, id ASC
                """
            ).fetchall()
            return {
                "items": [
                    {
                        "id": int(r["id"]),
                        "pattern": r["pattern"],
                        "category": r["category"],
                        "priority": int(r["priority"]),
                        "is_active": bool(r["is_active"]),
                    }
                    for r in rows
                ]
            }
        finally:
            conn.close()

    @api.post("/rules", status_code=status.HTTP_201_CREATED)
    def create_rule(payload: RuleCreate) -> dict[str, Any]:
        try:
            re.compile(payload.pattern, re.IGNORECASE)
        except re.error as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Invalid regex pattern: {exc}",
            ) from exc

        conn = open_db()
        try:
            try:
                cur = conn.execute(
                    """
                    INSERT INTO category_rules (pattern, category, priority, is_active)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        payload.pattern.strip(),
                        payload.category.strip(),
                        payload.priority,
                        1 if payload.is_active else 0,
                    ),
                )
                conn.commit()
            except sqlite3.IntegrityError as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="A rule with this pattern already exists.",
                ) from exc

            return {
                "id": int(cur.lastrowid),
                "pattern": payload.pattern.strip(),
                "category": payload.category.strip(),
                "priority": payload.priority,
                "is_active": payload.is_active,
            }
        finally:
            conn.close()

    @api.patch("/rules/{rule_id}")
    def patch_rule(rule_id: int, payload: RulePatch) -> dict[str, Any]:
        if payload.pattern is not None:
            try:
                re.compile(payload.pattern, re.IGNORECASE)
            except re.error as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Invalid regex pattern: {exc}",
                ) from exc

        conn = open_db()
        try:
            existing = conn.execute(
                "SELECT * FROM category_rules WHERE id = ?", (rule_id,)
            ).fetchone()
            if existing is None:
                raise HTTPException(status_code=404, detail="Rule not found.")

            fields = payload.model_fields_set
            new_pattern = (
                payload.pattern.strip()
                if "pattern" in fields and payload.pattern is not None
                else str(existing["pattern"])
            )
            new_category = (
                payload.category.strip()
                if "category" in fields and payload.category is not None
                else str(existing["category"])
            )
            new_priority = (
                int(payload.priority)
                if "priority" in fields and payload.priority is not None
                else int(existing["priority"])
            )
            new_active = (
                (1 if payload.is_active else 0)
                if "is_active" in fields and payload.is_active is not None
                else int(existing["is_active"])
            )

            try:
                conn.execute(
                    """
                    UPDATE category_rules
                    SET pattern = ?, category = ?, priority = ?, is_active = ?
                    WHERE id = ?
                    """,
                    (new_pattern, new_category, new_priority, new_active, rule_id),
                )
                conn.commit()
            except sqlite3.IntegrityError as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="A rule with this pattern already exists.",
                ) from exc

            return {
                "id": rule_id,
                "pattern": new_pattern,
                "category": new_category,
                "priority": new_priority,
                "is_active": bool(new_active),
            }
        finally:
            conn.close()

    @api.delete("/rules/{rule_id}")
    def delete_rule(rule_id: int) -> dict[str, Any]:
        conn = open_db()
        try:
            cur = conn.execute("DELETE FROM category_rules WHERE id = ?", (rule_id,))
            conn.commit()
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="Rule not found.")
            return {"deleted": True, "id": rule_id}
        finally:
            conn.close()

    @api.post("/rules/reapply")
    def reapply_rules() -> dict[str, Any]:
        conn = open_db()
        try:
            updated_count = apply_category_rules(conn, recategorize_auto=True)
            transfer_pairs = detect_internal_transfers(conn)
            internal_movements = detect_internal_movements(conn)
            conn.commit()
            uncategorized_remaining = int(
                conn.execute(
                    "SELECT COUNT(*) FROM transactions WHERE category IS NULL OR TRIM(category) = ''"
                ).fetchone()[0]
            )
            return {
                "updated_count": updated_count,
                "transfer_pairs_detected": transfer_pairs,
                "internal_movements_marked": internal_movements,
                "uncategorized_remaining": uncategorized_remaining,
            }
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Analytics
    # ------------------------------------------------------------------

    @api.get("/analytics")
    def get_analytics(
        months: int = Query(default=6, ge=2, le=24),
        month: str | None = None,
    ) -> dict[str, Any]:
        conn = open_db()
        try:
            selected_month = _validate_month_param(month, conn)
            fx_rates = get_fx_rates(conn)

            month_list = [_add_months(selected_month, offset) for offset in range(-(months - 1), 1)]
            cf_map = _batch_monthly_cashflow(conn, month_list, fx_rates)
            monthly_series = []
            for ym in month_list:
                inc, exp = cf_map.get(ym, (0.0, 0.0))
                net = _round2(inc - exp)
                monthly_series.append(
                    {
                        "month": ym,
                        "income": inc,
                        "expenses": exp,
                        "net": net,
                        "savings_rate": round((net / inc) * 100.0, 1) if inc > 0 else 0.0,
                    }
                )

            # Single indexed range query for category distribution + daily heatmap.
            sel_start, sel_end = month_bounds(selected_month)
            month_exp_rows = conn.execute(
                """
                SELECT date, COALESCE(NULLIF(TRIM(category), ''), 'Sem categoria') AS cat,
                       amount, currency_code
                FROM transactions
                WHERE is_internal_transfer = 0
                  AND date >= ? AND date <= ?
                  AND amount < 0
                """,
                (sel_start, sel_end),
            ).fetchall()

            cat_map: dict[str, dict[str, Any]] = {}
            day_totals: dict[str, dict[str, Any]] = {}
            total_month_exp = 0.0
            for r in month_exp_rows:
                val = abs(_to_brl(float(r["amount"]), str(r["currency_code"]), fx_rates))
                total_month_exp += val
                cat_name = str(r["cat"])
                if cat_name not in cat_map:
                    cat_map[cat_name] = {"category": cat_name, "amount": 0.0, "count": 0}
                cat_map[cat_name]["amount"] += val
                cat_map[cat_name]["count"] += 1

                d_str = str(r["date"])[:10]
                if d_str not in day_totals:
                    day_totals[d_str] = {"amount": 0.0, "count": 0}
                day_totals[d_str]["amount"] += val
                day_totals[d_str]["count"] += 1

            category_distribution = [
                {
                    "category": v["category"],
                    "amount": _round2(v["amount"]),
                    "pct": round((v["amount"] / total_month_exp) * 100.0, 1)
                    if total_month_exp > 0
                    else 0.0,
                    "count": v["count"],
                }
                for v in sorted(cat_map.values(), key=lambda x: x["amount"], reverse=True)
            ]

            # Daily heatmap for selected_month.
            y = int(selected_month[:4])
            m = int(selected_month[5:7])
            _, days_in_month = calendar.monthrange(y, m)
            first_weekday = date(y, m, 1).weekday()  # 0=Mon..6=Sun

            daily_heatmap = []
            for d in range(1, days_in_month + 1):
                d_obj = date(y, m, d)
                d_str = d_obj.isoformat()
                info = day_totals.get(d_str, {"amount": 0.0, "count": 0})
                daily_heatmap.append(
                    {
                        "day": d,
                        "date": d_str,
                        "weekday": d_obj.weekday(),
                        "week_index": (first_weekday + (d - 1)) // 7,
                        "amount": _round2(info["amount"]),
                        "count": int(info["count"]),
                    }
                )

            # Top 10 merchants & recurring expense detection over the window.
            win_start, _ = month_bounds(month_list[0])
            _, win_end = month_bounds(month_list[-1])
            window_rows = conn.execute(
                """
                SELECT date, description, amount, currency_code, category
                FROM transactions
                WHERE is_internal_transfer = 0
                  AND date >= ? AND date <= ?
                  AND amount < 0
                ORDER BY date ASC
                """,
                (win_start, win_end),
            ).fetchall()

            merchants: dict[str, dict[str, Any]] = {}
            total_window_exp = 0.0
            for r in window_rows:
                amt = abs(_to_brl(float(r["amount"]), str(r["currency_code"]), fx_rates))
                total_window_exp += amt
                label = _normalize_merchant(r["description"])
                key = label.lower()
                if key not in merchants:
                    merchants[key] = {
                        "merchant": label,
                        "total_amount": 0.0,
                        "count": 0,
                        "amounts": [],
                        "months": set(),
                        "last_date": str(r["date"])[:10],
                        "category": r["category"] or "Sem categoria",
                    }
                entry = merchants[key]
                entry["total_amount"] += amt
                entry["count"] += 1
                entry["amounts"].append(amt)
                entry["months"].add(str(r["date"])[:7])
                if str(r["date"])[:10] >= entry["last_date"]:
                    entry["last_date"] = str(r["date"])[:10]
                    if r["category"]:
                        entry["category"] = str(r["category"])

            top_merchants = [
                {
                    "merchant": v["merchant"],
                    "total_amount": _round2(v["total_amount"]),
                    "count": v["count"],
                    "avg_amount": _round2(v["total_amount"] / v["count"]),
                    "category": v["category"],
                    "share_pct": round((v["total_amount"] / total_window_exp) * 100.0, 1)
                    if total_window_exp > 0
                    else 0.0,
                }
                for v in sorted(
                    merchants.values(), key=lambda x: x["total_amount"], reverse=True
                )[:10]
            ]

            ignored_rows = conn.execute(
                "SELECT pattern_key, label, created_at FROM ignored_recurring ORDER BY created_at DESC"
            ).fetchall()
            ignored_keys = {str(r["pattern_key"]) for r in ignored_rows}
            ignored_list = [dict(r) for r in ignored_rows]

            recurring_expenses = []
            for key, v in merchants.items():
                if key in ignored_keys:
                    continue
                distinct_months = len(v["months"])
                if distinct_months < 2:
                    continue
                amounts = v["amounts"]
                mean_amt = sum(amounts) / len(amounts)
                spread = max(amounts) - min(amounts)
                if spread <= max(10.0, mean_amt * 0.25):
                    recurring_expenses.append(
                        {
                            "pattern_key": key,
                            "merchant": v["merchant"],
                            "category": v["category"],
                            "months_count": distinct_months,
                            "avg_amount": _round2(mean_amt),
                            "last_date": v["last_date"],
                            "estimated_annual": _round2(mean_amt * 12),
                        }
                    )
            recurring_expenses.sort(
                key=lambda x: (x["months_count"], x["avg_amount"]), reverse=True
            )

            return {
                "selected_month": selected_month,
                "months": months,
                "monthly_series": monthly_series,
                "category_distribution": category_distribution,
                "daily_heatmap": daily_heatmap,
                "top_merchants": top_merchants,
                "recurring_expenses": recurring_expenses[:20],
                "ignored_recurring": ignored_list,
                "ignored_recurring_count": len(ignored_list),
            }
        finally:
            conn.close()

    @api.post("/analytics/recurring/ignore", status_code=status.HTTP_201_CREATED)
    def ignore_recurring(payload: IgnoreRecurringCreate) -> dict[str, Any]:
        conn = open_db()
        try:
            key = payload.pattern_key.strip().lower()
            label = payload.label.strip()
            created_at = now_brt().isoformat()
            conn.execute(
                """
                INSERT INTO ignored_recurring (pattern_key, label, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(pattern_key) DO UPDATE SET
                    label = excluded.label
                """,
                (key, label, created_at),
            )
            conn.commit()
            return {"pattern_key": key, "label": label, "created_at": created_at}
        finally:
            conn.close()

    @api.delete("/analytics/recurring/ignore/{pattern_key:path}")
    def restore_recurring(pattern_key: str) -> dict[str, Any]:
        conn = open_db()
        try:
            key = pattern_key.strip().lower()
            cur = conn.execute(
                "DELETE FROM ignored_recurring WHERE pattern_key = ?",
                (key,),
            )
            conn.commit()
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="Ignored recurring item not found.")
            return {"restored": True, "pattern_key": key}
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Budgets CRUD
    # ------------------------------------------------------------------

    @api.get("/budgets")
    def list_budgets(month: str | None = None) -> dict[str, Any]:
        conn = open_db()
        try:
            return query_budgets(conn, month=month)
        finally:
            conn.close()

    @api.post("/budgets", status_code=status.HTTP_201_CREATED)
    def create_budget(payload: BudgetCreate) -> dict[str, Any]:
        conn = open_db()
        try:
            try:
                cur = conn.execute(
                    """
                    INSERT INTO budgets (category, monthly_limit, currency_code, is_active)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        payload.category.strip(),
                        _round2(payload.monthly_limit),
                        payload.currency_code.upper(),
                        1 if payload.is_active else 0,
                    ),
                )
                conn.commit()
            except sqlite3.IntegrityError as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Budget for this category and currency already exists.",
                ) from exc

            return {
                "id": int(cur.lastrowid),
                "category": payload.category.strip(),
                "monthly_limit": _round2(payload.monthly_limit),
                "currency_code": payload.currency_code.upper(),
                "is_active": payload.is_active,
            }
        finally:
            conn.close()

    @api.patch("/budgets/{budget_id}")
    def patch_budget(budget_id: int, payload: BudgetPatch) -> dict[str, Any]:
        conn = open_db()
        try:
            existing = conn.execute("SELECT * FROM budgets WHERE id = ?", (budget_id,)).fetchone()
            if existing is None:
                raise HTTPException(status_code=404, detail="Budget not found.")

            fields = payload.model_fields_set
            new_cat = (
                payload.category.strip()
                if "category" in fields and payload.category is not None
                else str(existing["category"])
            )
            new_limit = (
                _round2(payload.monthly_limit)
                if "monthly_limit" in fields and payload.monthly_limit is not None
                else float(existing["monthly_limit"])
            )
            new_curr = (
                payload.currency_code.upper()
                if "currency_code" in fields and payload.currency_code is not None
                else str(existing["currency_code"])
            )
            new_active = (
                (1 if payload.is_active else 0)
                if "is_active" in fields and payload.is_active is not None
                else int(existing["is_active"])
            )

            try:
                conn.execute(
                    """
                    UPDATE budgets
                    SET category = ?, monthly_limit = ?, currency_code = ?, is_active = ?
                    WHERE id = ?
                    """,
                    (new_cat, new_limit, new_curr, new_active, budget_id),
                )
                conn.commit()
            except sqlite3.IntegrityError as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Budget for this category and currency already exists.",
                ) from exc

            return {
                "id": budget_id,
                "category": new_cat,
                "monthly_limit": _round2(new_limit),
                "currency_code": new_curr,
                "is_active": bool(new_active),
            }
        finally:
            conn.close()

    @api.delete("/budgets/{budget_id}")
    def delete_budget(budget_id: int) -> dict[str, Any]:
        conn = open_db()
        try:
            cur = conn.execute("DELETE FROM budgets WHERE id = ?", (budget_id,))
            conn.commit()
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="Budget not found.")
            return {"deleted": True, "id": budget_id}
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Goals CRUD
    # ------------------------------------------------------------------

    @api.get("/goals")
    def list_goals() -> dict[str, Any]:
        conn = open_db()
        try:
            return query_goals(conn)
        finally:
            conn.close()

    @api.post("/goals", status_code=status.HTTP_201_CREATED)
    def create_goal(payload: GoalCreate) -> dict[str, Any]:
        conn = open_db()
        try:
            cur = conn.execute(
                """
                INSERT INTO goals (
                    name, target_amount, current_amount, target_date,
                    linked_investment_filter, status
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    payload.name.strip(),
                    _round2(payload.target_amount),
                    _round2(payload.current_amount),
                    payload.target_date,
                    payload.linked_investment_filter.strip()
                    if payload.linked_investment_filter
                    else None,
                    payload.status,
                ),
            )
            conn.commit()
            return {
                "id": int(cur.lastrowid),
                "name": payload.name.strip(),
                "target_amount": _round2(payload.target_amount),
                "current_amount": _round2(payload.current_amount),
                "target_date": payload.target_date,
                "linked_investment_filter": payload.linked_investment_filter,
                "status": payload.status,
            }
        finally:
            conn.close()

    @api.patch("/goals/{goal_id}")
    def patch_goal(goal_id: int, payload: GoalPatch) -> dict[str, Any]:
        conn = open_db()
        try:
            existing = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
            if existing is None:
                raise HTTPException(status_code=404, detail="Goal not found.")

            fields = payload.model_fields_set
            new_name = (
                payload.name.strip()
                if "name" in fields and payload.name is not None
                else str(existing["name"])
            )
            new_target = (
                _round2(payload.target_amount)
                if "target_amount" in fields and payload.target_amount is not None
                else float(existing["target_amount"])
            )
            new_current = (
                _round2(payload.current_amount)
                if "current_amount" in fields and payload.current_amount is not None
                else float(existing["current_amount"])
            )
            new_date = payload.target_date if "target_date" in fields else existing["target_date"]
            new_filter = (
                (payload.linked_investment_filter.strip() or None)
                if "linked_investment_filter" in fields and payload.linked_investment_filter is not None
                else (None if "linked_investment_filter" in fields else existing["linked_investment_filter"])
            )
            new_status = (
                payload.status
                if "status" in fields and payload.status is not None
                else str(existing["status"])
            )

            conn.execute(
                """
                UPDATE goals
                SET name = ?, target_amount = ?, current_amount = ?,
                    target_date = ?, linked_investment_filter = ?, status = ?
                WHERE id = ?
                """,
                (new_name, new_target, new_current, new_date, new_filter, new_status, goal_id),
            )
            conn.commit()
            return {
                "id": goal_id,
                "name": new_name,
                "target_amount": _round2(new_target),
                "current_amount": _round2(new_current),
                "target_date": new_date,
                "linked_investment_filter": new_filter,
                "status": new_status,
            }
        finally:
            conn.close()

    @api.delete("/goals/{goal_id}")
    def delete_goal(goal_id: int) -> dict[str, Any]:
        conn = open_db()
        try:
            cur = conn.execute("DELETE FROM goals WHERE id = ?", (goal_id,))
            conn.commit()
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="Goal not found.")
            return {"deleted": True, "id": goal_id}
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Sync orchestration & logs (no secrets exposed!)
    # ------------------------------------------------------------------

    def _run_sync_blocking(only: str) -> dict[str, Any]:
        pluggy_ready = bool(
            resolved_settings.pluggy_client_id
            and resolved_settings.pluggy_client_secret
            and resolved_settings.pluggy_items
        )
        wise_ready = bool(resolved_settings.wise_api_token)

        conn = open_db()
        try:
            results = []
            if only in ("pluggy", "all") and (pluggy_ready or only == "pluggy"):
                res_p = sync_pluggy(conn, resolved_settings)
                results.append(
                    {
                        "source": res_p.source,
                        "status": res_p.status,
                        "accounts_synced": res_p.accounts_synced,
                        "investments_synced": res_p.investments_synced,
                        "transactions_new": res_p.transactions_new,
                        "transactions_updated": res_p.transactions_updated,
                        "message": res_p.message,
                        "warnings": res_p.warnings,
                    }
                )
            if only in ("wise", "all") and (wise_ready or only == "wise"):
                res_w = sync_wise(conn, resolved_settings)
                results.append(
                    {
                        "source": res_w.source,
                        "status": res_w.status,
                        "accounts_synced": res_w.accounts_synced,
                        "investments_synced": res_w.investments_synced,
                        "transactions_new": res_w.transactions_new,
                        "transactions_updated": res_w.transactions_updated,
                        "message": res_w.message,
                        "warnings": res_w.warnings,
                    }
                )
            if not results:
                return {
                    "status": "skipped",
                    "results": [],
                    "categorized_count": 0,
                    "transfer_pairs_detected": 0,
                    "message": "Nenhuma fonte configurada no .env.",
                    "synced_at": utc_now_iso(),
                }
            cat_res = run_post_processing(conn)
            overall = (
                "error"
                if results and all(r["status"] == "error" for r in results)
                else ("partial" if any(r["status"] in ("partial", "error") for r in results) else "ok")
            )
            return {
                "status": overall,
                "results": results,
                "categorized_count": cat_res.categorized_count,
                "transfer_pairs_detected": cat_res.transfer_pairs_detected,
                "synced_at": utc_now_iso(),
            }
        finally:
            conn.close()

    @api.post("/sync")
    async def trigger_sync(payload: SyncRequest | None = None) -> dict[str, Any]:
        target = payload.only if payload else "all"
        if not sync_lock.acquire(blocking=False):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A synchronization is already in progress.",
            )
        try:
            return await run_in_threadpool(_run_sync_blocking, target)
        finally:
            sync_lock.release()

    @api.get("/sync/logs")
    def get_sync_logs(limit: int = Query(default=20, ge=1, le=100)) -> dict[str, Any]:
        conn = open_db()
        try:
            return query_sync_logs(
                conn,
                limit=limit,
                pluggy_key_expires_at=resolved_settings.pluggy_key_expires_at,
                sync_in_progress=sync_lock.locked(),
            )
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Telegram Alerts (Kura) — zero secrets exposed!
    # ------------------------------------------------------------------

    @api.get("/alerts/status")
    def get_alerts_status() -> dict[str, Any]:
        conn = open_db()
        try:
            configured = bool(
                resolved_settings.telegram_bot_token and resolved_settings.telegram_chat_id
            )
            total_sent = int(
                conn.execute("SELECT COUNT(*) FROM alert_history").fetchone()[0]
            )
            recent = get_recent_alerts(conn, limit=10)
            last_alert = recent[0] if recent else None
            return {
                "enabled": resolved_settings.alerts_enabled,
                "configured": configured,
                "has_public_url": bool(resolved_settings.app_public_url),
                "high_spend_threshold_brl": _round2(resolved_settings.alert_high_spend_brl),
                "total_sent": total_sent,
                "last_alert": last_alert,
                "recent_alerts": recent,
            }
        finally:
            conn.close()

    def _send_test_alert_blocking() -> dict[str, Any]:
        conn = open_db()
        try:
            return send_test_alert(conn, resolved_settings)
        finally:
            conn.close()

    @api.post("/alerts/test")
    async def trigger_test_alert() -> dict[str, Any]:
        if not resolved_settings.telegram_bot_token or not resolved_settings.telegram_chat_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Telegram bot is not configured (missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID).",
            )
        try:
            return await run_in_threadpool(_send_test_alert_blocking)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=str(exc),
            ) from None

    app.include_router(api)

    if mount_frontend and FRONTEND_DIR.exists():
        app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")

    return app
