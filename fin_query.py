"""Token-efficient, secret-safe CLI interface for AI agents (OpenBot) and humans.

Reads ONLY `DB_PATH` and `PLUGGY_KEY_EXPIRES_AT` — never loads or exposes
Pluggy, Wise, or Telegram credentials.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sqlite3
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

from app.api import (
    _MONTH_RE,
    _batch_monthly_cashflow,
    _build_transaction_filters,
    _ensure_manual_account,
    _fetch_tx_by_id,
    _normalize_merchant,
    _parse_flexible_date,
    _pct_delta,
    _round2,
    _serialize_tx_row,
    _to_brl,
    _validate_month_param,
    query_budgets,
    query_cards,
    query_goals,
    query_overview,
    query_sync_logs,
)
from app.categorizer import (
    apply_category_rules,
    detect_internal_movements,
    detect_internal_transfers,
)
from app.db import (
    get_connection,
    get_fx_rates,
    init_db,
    set_transaction_category,
    upsert_transaction,
    utc_now_iso,
)
from app.tz import month_bounds, today_brt

SYNC_ALL_PATH = Path(__file__).resolve().with_name("sync_all.py")


@dataclass(frozen=True)
class SafeCliConfig:
    """Minimal non-secret runtime configuration for fin_query."""

    db_path: Path
    pluggy_key_expires_at: str | None = None


def _load_safe_cli_config(
    db_path_override: str | None = None,
    env_file: Path | str | None = ".env",
) -> SafeCliConfig:
    """Load strictly DB_PATH and PLUGGY_KEY_EXPIRES_AT without reading secrets."""
    raw_db = db_path_override.strip() if db_path_override else None
    raw_exp = os.environ.get("PLUGGY_KEY_EXPIRES_AT")
    if raw_exp:
        raw_exp = raw_exp.strip() or None

    if not raw_db:
        env_db = os.environ.get("DB_PATH")
        if env_db and env_db.strip():
            raw_db = env_db.strip()

    if env_file is not None and (not raw_db or not raw_exp):
        env_path = Path(env_file)
        if env_path.exists():
            # Only read the two safe keys; discard everything else immediately.
            parsed = dotenv_values(env_path)
            if not raw_db:
                val = parsed.get("DB_PATH")
                if val and val.strip():
                    raw_db = val.strip()
            if not raw_exp:
                val = parsed.get("PLUGGY_KEY_EXPIRES_AT")
                if val and val.strip():
                    raw_exp = val.strip()

    return SafeCliConfig(
        db_path=Path(raw_db or "./data/financas.db"),
        pluggy_key_expires_at=raw_exp,
    )


# ---------------------------------------------------------------------------
# Formatting Helpers
# ---------------------------------------------------------------------------


def _fmt_money(amount: float, currency: str = "BRL") -> str:
    val = float(amount)
    sign = "-" if val < 0 else ""
    formatted = f"{abs(val):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    curr = (currency or "BRL").upper()
    if curr == "BRL":
        return f"{sign}R$ {formatted}"
    return f"{sign}{curr} {formatted}"


def _fmt_date_br(raw: str | None) -> str:
    if not raw:
        return "—"
    s = str(raw).strip()[:10]
    try:
        return date.fromisoformat(s).strftime("%d/%m/%Y")
    except ValueError:
        return s


def _fmt_delta(delta_pct: float | None) -> str:
    if delta_pct is None:
        return "n/d"
    sign = "+" if delta_pct > 0 else ""
    return f"{sign}{delta_pct:.1f}%"


def _truncate(text: str | None, limit: int = 72) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if not s:
        return "—"
    if len(s) <= limit:
        return s
    return s[: limit - 3] + "..."


def _print_output(data: Any, markdown: str, as_json: bool) -> None:
    if as_json:
        import json

        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(markdown)


def _open_read_db(db_path: Path) -> sqlite3.Connection:
    if not db_path.exists():
        raise FileNotFoundError(f"Database not found at: {db_path}")
    conn = get_connection(db_path)
    # Ensure tables exist only if missing; never seed or modify rows during read queries.
    has_tables = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='transactions' LIMIT 1"
    ).fetchone()
    if not has_tables:
        conn.close()
        raise RuntimeError(f"Database at {db_path} is not initialized.")
    return conn


def _open_write_db(db_path: Path) -> sqlite3.Connection:
    conn = get_connection(db_path)
    init_db(conn)
    return conn


# ---------------------------------------------------------------------------
# Read-only Queries (reusing app/api.py helpers)
# ---------------------------------------------------------------------------


def _month_category_expenses(
    conn: sqlite3.Connection,
    ym: str,
    fx_rates: dict[str, float],
) -> tuple[dict[str, float], float]:
    m_start, m_end = month_bounds(ym)
    rows = conn.execute(
        """
        SELECT COALESCE(NULLIF(TRIM(category), ''), 'Sem categoria') AS cat,
               amount, currency_code
        FROM transactions
        WHERE is_internal_transfer = 0
          AND date >= ? AND date <= ?
          AND amount < 0
        """,
        (m_start, m_end),
    ).fetchall()
    totals: dict[str, float] = {}
    grand = 0.0
    for r in rows:
        val = abs(_to_brl(float(r["amount"]), str(r["currency_code"]), fx_rates))
        grand += val
        cat = str(r["cat"])
        totals[cat] = totals.get(cat, 0.0) + val
    return totals, _round2(grand)


def _query_spending(
    conn: sqlite3.Connection,
    month: str | None,
    top_n: int,
) -> dict[str, Any]:
    selected_month = _validate_month_param(month, conn)
    fx_rates = get_fx_rates(conn)
    m_start, m_end = month_bounds(selected_month)
    rows = conn.execute(
        """
        SELECT description, COALESCE(NULLIF(TRIM(category), ''), 'Sem categoria') AS cat,
               amount, currency_code
        FROM transactions
        WHERE is_internal_transfer = 0
          AND date >= ? AND date <= ?
          AND amount < 0
        """,
        (m_start, m_end),
    ).fetchall()

    cat_map: dict[str, dict[str, Any]] = {}
    merch_map: dict[str, dict[str, Any]] = {}
    total_exp = 0.0

    for r in rows:
        val = abs(_to_brl(float(r["amount"]), str(r["currency_code"]), fx_rates))
        total_exp += val
        cat = str(r["cat"])
        c_entry = cat_map.setdefault(cat, {"category": cat, "amount": 0.0, "count": 0})
        c_entry["amount"] += val
        c_entry["count"] += 1

        label = _normalize_merchant(r["description"])
        m_key = label.lower()
        m_entry = merch_map.setdefault(
            m_key, {"merchant": label, "category": cat, "amount": 0.0, "count": 0}
        )
        m_entry["amount"] += val
        m_entry["count"] += 1

    categories = [
        {
            "category": v["category"],
            "amount": _round2(v["amount"]),
            "pct": round((v["amount"] / total_exp) * 100.0, 1) if total_exp > 0 else 0.0,
            "count": v["count"],
        }
        for v in sorted(cat_map.values(), key=lambda x: x["amount"], reverse=True)
    ]
    top_merchants = [
        {
            "merchant": v["merchant"],
            "category": v["category"],
            "amount": _round2(v["amount"]),
            "count": v["count"],
        }
        for v in sorted(merch_map.values(), key=lambda x: x["amount"], reverse=True)[:top_n]
    ]
    return {
        "month": selected_month,
        "total_expenses_brl": _round2(total_exp),
        "categories": categories,
        "top_merchants": top_merchants,
    }


def _query_compare(
    conn: sqlite3.Connection,
    month_a: str,
    month_b: str,
) -> dict[str, Any]:
    if not _MONTH_RE.match(month_a) or not _MONTH_RE.match(month_b):
        raise ValueError("Invalid month format. Expected YYYY-MM YYYY-MM.")
    fx_rates = get_fx_rates(conn)
    cf = _batch_monthly_cashflow(conn, [month_a, month_b], fx_rates)
    inc_a, exp_a = cf.get(month_a, (0.0, 0.0))
    inc_b, exp_b = cf.get(month_b, (0.0, 0.0))
    net_a = _round2(inc_a - exp_a)
    net_b = _round2(inc_b - exp_b)
    sr_a = round((net_a / inc_a) * 100.0, 1) if inc_a > 0 else 0.0
    sr_b = round((net_b / inc_b) * 100.0, 1) if inc_b > 0 else 0.0

    cats_a, _ = _month_category_expenses(conn, month_a, fx_rates)
    cats_b, _ = _month_category_expenses(conn, month_b, fx_rates)
    all_cats = set(cats_a.keys()) | set(cats_b.keys())
    deltas = []
    for cat in all_cats:
        va = _round2(cats_a.get(cat, 0.0))
        vb = _round2(cats_b.get(cat, 0.0))
        diff = _round2(vb - va)
        deltas.append(
            {
                "category": cat,
                "month_a": va,
                "month_b": vb,
                "delta_brl": diff,
                "delta_pct": _pct_delta(vb, va),
            }
        )
    deltas.sort(key=lambda x: abs(x["delta_brl"]), reverse=True)

    return {
        "month_a": month_a,
        "month_b": month_b,
        "totals": {
            "income": {"a": inc_a, "b": inc_b, "delta_brl": _round2(inc_b - inc_a), "delta_pct": _pct_delta(inc_b, inc_a)},
            "expenses": {"a": exp_a, "b": exp_b, "delta_brl": _round2(exp_b - exp_a), "delta_pct": _pct_delta(exp_b, exp_a)},
            "net": {"a": net_a, "b": net_b, "delta_brl": _round2(net_b - net_a), "delta_pct": _pct_delta(net_b, net_a)},
            "savings_rate": {"a": sr_a, "b": sr_b},
        },
        "category_deltas": deltas,
    }


def _query_search(
    conn: sqlite3.Connection,
    term: str,
    month: str | None,
    category: str | None,
    limit: int,
) -> dict[str, Any]:
    where_sql, params = _build_transaction_filters(
        search=term,
        month=month,
        account_id=None,
        category=category,
        tx_type=None,
        include_transfers=True,
        uncategorized_only=False,
    )
    total = int(
        conn.execute(
            f"""
            SELECT COUNT(*)
            FROM transactions t
            JOIN accounts a ON a.id = t.account_id
            WHERE {where_sql}
            """,
            params,
        ).fetchone()[0]
    )
    rows = conn.execute(
        f"""
        SELECT t.*, a.name AS account_name, a.institution_name, a.account_type
        FROM transactions t
        JOIN accounts a ON a.id = t.account_id
        WHERE {where_sql}
        ORDER BY t.date DESC, t.id DESC
        LIMIT ?
        """,
        [*params, limit],
    ).fetchall()
    return {
        "query": term,
        "total_matches": total,
        "shown": len(rows),
        "items": [_serialize_tx_row(r) for r in rows],
    }


# ---------------------------------------------------------------------------
# Subcommand Handlers
# ---------------------------------------------------------------------------


def _handle_overview(args: argparse.Namespace, cfg: SafeCliConfig) -> int:
    conn = _open_read_db(cfg.db_path)
    try:
        data = query_overview(
            conn,
            month=args.month,
            pluggy_key_expires_at=cfg.pluggy_key_expires_at,
        )
    finally:
        conn.close()

    t = data["totals"]
    cf = data["cashflow"]
    lines = [
        f"## Visão Geral — {data['selected_month']}",
        f"- **Patrimônio Líquido:** {_fmt_money(t['patrimonio_liquido_brl'])} (bruto {_fmt_money(t['ativos_brutos_brl'])})",
        f"- **Saldo Livre:** {_fmt_money(t['saldo_livre_brl'])} | **Cofrinhos:** {_fmt_money(t['cofrinhos_brl'])} | **Wise:** {_fmt_money(t['wise_brl'])} | **Faturas:** {_fmt_money(t['faturas_abertas_brl'])}",
        f"- **Fluxo ({data['selected_month']}):** +{_fmt_money(cf['income'])} / {_fmt_money(-cf['expenses'])} → **{_fmt_money(cf['net'])}** (poupança {cf['savings_rate']:.1f}% | despesas {_fmt_delta(cf['expenses_delta_pct'])} vs {cf['prev_month']})",
    ]
    if data["institutions"]:
        lines.append("")
        lines.append("| Instituição | Livre | Cofrinhos | Faturas | Líquido |")
        lines.append("|---|---:|---:|---:|---:|")
        for inst in data["institutions"]:
            lines.append(
                f"| {inst['institution_name']} | {_fmt_money(inst['liquid_brl'])} | "
                f"{_fmt_money(inst['investments_brl'])} | {_fmt_money(inst['credit_open_brl'])} | "
                f"{_fmt_money(inst['net_brl'])} |"
            )
    if data["last_sync"]:
        ls = data["last_sync"]
        lines.append(
            f"\n_Sem categoria: {data['uncategorized_count']} | Último sync: {ls['source']} ({ls['status']}) em {_fmt_date_br(ls['finished_at'] or ls['started_at'])}_"
        )
    _print_output(data, "\n".join(lines), args.json)
    return 0


def _handle_cards(args: argparse.Namespace, cfg: SafeCliConfig) -> int:
    conn = _open_read_db(cfg.db_path)
    try:
        data = query_cards(conn, projection_months=args.projection_months)
    finally:
        conn.close()

    lines = [
        f"## Cartões de Crédito (ref. {data['reference_month']})",
        f"- **Faturas Abertas:** {_fmt_money(data['totals']['balance_brl'])} / Limite {_fmt_money(data['totals']['credit_limit_brl'])} ({data['totals']['utilization_pct']:.1f}%)",
    ]
    if data["cards"]:
        lines.extend(
            [
                "",
                "| Cartão | Fatura | Limite | Disponível | Uso | Fechamento | Vencimento |",
                "|---|---:|---:|---:|---:|---|---|",
            ]
        )
        for c in data["cards"]:
            lim = _fmt_money(c["credit_limit"]) if c["credit_limit"] is not None else "—"
            avail = (
                _fmt_money(c["available_credit_limit"])
                if c["available_credit_limit"] is not None
                else "—"
            )
            close_str = _fmt_date_br(c.get("effective_close_date") or c["balance_close_date"])
            if close_str != "—" and c.get("custom_close_day") is not None:
                close_str = f"{close_str} (manual)"

            due_str = _fmt_date_br(c.get("effective_due_date") or c["balance_due_date"])
            if due_str != "—":
                if c.get("due_date_estimated"):
                    due_str = f"{due_str} (est.)"
                elif c.get("custom_due_day") is not None:
                    due_str = f"{due_str} (manual)"

            lines.append(
                f"| {c['institution_name']} {c['name']} | {_fmt_money(c['balance_brl'])} | "
                f"{lim} | {avail} | {c['utilization_pct']:.1f}% | {close_str} | {due_str} |"
            )

    if data["active_installments"]:
        lines.append("")
        lines.append(
            f"**Parcelamentos ativos:** {len(data['active_installments'])} (restante {_fmt_money(data['totals']['active_installments_remaining_brl'])})"
        )
        for p in data["active_installments"][:10]:
            lines.append(
                f"- {p['description']} ({p['card_label']}): {p['current_installment']}/{p['total_installments']} · {_fmt_money(p['installment_amount'])}/mês · resta {_fmt_money(p['remaining_total'])}"
            )
        nonzero_proj = [b for b in data["projection"] if b["total"] > 0]
        if nonzero_proj:
            lines.append(
                "**Projeção:** "
                + " · ".join(f"{b['month']}: {_fmt_money(b['total'])}" for b in nonzero_proj[:6])
            )
    else:
        lines.append("\n_Sem parcelamentos ativos projetados para os próximos meses._")

    _print_output(data, "\n".join(lines), args.json)
    return 0


def _handle_spending(args: argparse.Namespace, cfg: SafeCliConfig) -> int:
    conn = _open_read_db(cfg.db_path)
    try:
        data = _query_spending(conn, month=args.month, top_n=args.top)
    finally:
        conn.close()

    lines = [
        f"## Gastos — {data['month']} (sem mov. internas)",
        f"- **Total de saídas:** {_fmt_money(data['total_expenses_brl'])}",
    ]
    if data["categories"]:
        lines.extend(["", "| Categoria | Qtd | Valor | % |", "|---|---:|---:|---:|"])
        for c in data["categories"]:
            lines.append(
                f"| {c['category']} | {c['count']} | {_fmt_money(c['amount'])} | {c['pct']:.1f}% |"
            )
    if data["top_merchants"]:
        lines.extend(["", f"### Top {args.top} Estabelecimentos", "| Estabelecimento | Categoria | Qtd | Valor |", "|---|---|---:|---:|"])
        for m in data["top_merchants"]:
            lines.append(
                f"| {_truncate(m['merchant'], 40)} | {m['category']} | {m['count']} | {_fmt_money(m['amount'])} |"
            )
    _print_output(data, "\n".join(lines), args.json)
    return 0


def _handle_search(args: argparse.Namespace, cfg: SafeCliConfig) -> int:
    conn = _open_read_db(cfg.db_path)
    try:
        data = _query_search(conn, term=args.term, month=args.month, category=args.category, limit=args.limit)
    finally:
        conn.close()

    lines = [
        f"## Busca: \"{data['query']}\" ({data['shown']}/{data['total_matches']} resultado(s))"
    ]
    if data["items"]:
        lines.extend(["| ID | Data | Descrição | Conta | Categoria | Valor |", "|---:|---|---|---|---|---:|"])
        for tx in data["items"]:
            cat = tx["category"] or "Sem cat."
            if tx["is_internal_transfer"]:
                cat = f"{cat} (interna)"
            lines.append(
                f"| {tx['id']} | {_fmt_date_br(tx['date'])} | {_truncate(tx['description'], 36)} | "
                f"{tx['institution_name']} | {cat} | {_fmt_money(tx['amount'], tx['currency_code'])} |"
            )
    else:
        lines.append("_Nenhuma transação encontrada._")
    _print_output(data, "\n".join(lines), args.json)
    return 0


def _handle_compare(args: argparse.Namespace, cfg: SafeCliConfig) -> int:
    conn = _open_read_db(cfg.db_path)
    try:
        data = _query_compare(conn, args.month_a, args.month_b)
    finally:
        conn.close()

    t = data["totals"]
    ma, mb = data["month_a"], data["month_b"]
    lines = [
        f"## Comparativo: {ma} vs {mb}",
        f"| Métrica | {ma} | {mb} | Delta |",
        "|---|---:|---:|---:|",
        f"| Entradas | {_fmt_money(t['income']['a'])} | {_fmt_money(t['income']['b'])} | {_fmt_money(t['income']['delta_brl'])} ({_fmt_delta(t['income']['delta_pct'])}) |",
        f"| Saídas | {_fmt_money(t['expenses']['a'])} | {_fmt_money(t['expenses']['b'])} | {_fmt_money(t['expenses']['delta_brl'])} ({_fmt_delta(t['expenses']['delta_pct'])}) |",
        f"| Saldo Líquido | {_fmt_money(t['net']['a'])} | {_fmt_money(t['net']['b'])} | {_fmt_money(t['net']['delta_brl'])} |",
        f"| Poupança | {t['savings_rate']['a']:.1f}% | {t['savings_rate']['b']:.1f}% | {t['savings_rate']['b'] - t['savings_rate']['a']:+.1f} pp |",
    ]
    if data["category_deltas"]:
        lines.extend(["", f"### Variação por Categoria", f"| Categoria | {ma} | {mb} | Delta |", "|---|---:|---:|---:|"])
        for d in data["category_deltas"][:10]:
            lines.append(
                f"| {d['category']} | {_fmt_money(d['month_a'])} | {_fmt_money(d['month_b'])} | {_fmt_money(d['delta_brl'])} ({_fmt_delta(d['delta_pct'])}) |"
            )
    _print_output(data, "\n".join(lines), args.json)
    return 0


def _handle_budgets(args: argparse.Namespace, cfg: SafeCliConfig) -> int:
    conn = _open_read_db(cfg.db_path)
    try:
        data = query_budgets(conn, month=args.month)
    finally:
        conn.close()

    lines = [f"## Orçamentos — {data['month']} (dia {data['elapsed_days']}/{data['days_in_month']})"]
    if data["items"]:
        lines.extend(["| Categoria | Gasto | Limite | % | Restante | Projeção | Status |", "|---|---:|---:|---:|---:|---:|---|"])
        for b in data["items"]:
            lines.append(
                f"| {b['category']} | {_fmt_money(b['spent'])} | {_fmt_money(b['monthly_limit'], b['currency_code'])} | "
                f"{b['pct_used']:.1f}% | {_fmt_money(b['remaining'])} | {_fmt_money(b['projected_spent'])} | {b['pace_status']} |"
            )
    else:
        lines.append("_Nenhum orçamento cadastrado._")
    _print_output(data, "\n".join(lines), args.json)
    return 0


def _handle_goals(args: argparse.Namespace, cfg: SafeCliConfig) -> int:
    conn = _open_read_db(cfg.db_path)
    try:
        data = query_goals(conn)
    finally:
        conn.close()

    lines = ["## Metas Financeiras"]
    if data["items"]:
        lines.extend(["| Meta | Atual | Alvo | % | Restante | Prazo |", "|---|---:|---:|---:|---:|---|"])
        for g in data["items"]:
            lines.append(
                f"| {g['name']} | {_fmt_money(g['effective_current_amount'])} | {_fmt_money(g['target_amount'])} | "
                f"{g['progress_pct']:.1f}% | {_fmt_money(g['remaining_amount'])} | {_fmt_date_br(g['target_date'])} |"
            )
    else:
        lines.append("_Nenhuma meta cadastrada._")
    _print_output(data, "\n".join(lines), args.json)
    return 0


def _handle_sync_status(args: argparse.Namespace, cfg: SafeCliConfig) -> int:
    conn = _open_read_db(cfg.db_path)
    try:
        data = query_sync_logs(
            conn,
            limit=args.limit,
            pluggy_key_expires_at=cfg.pluggy_key_expires_at,
        )
    finally:
        conn.close()

    exp = data["pluggy_key_expiry"]
    exp_str = (
        f"{_fmt_date_br(exp['expires_at'])} ({exp['days_remaining']} dia(s), {exp['status']})"
        if exp["expires_at"]
        else "não configurada"
    )
    lines = [
        "## Status de Sincronização",
        f"- **Chave Pluggy:** {exp_str}",
    ]
    if data["items"]:
        lines.extend(["", "| Data | Fonte | Status | Contas | Inv. | Novas | Mensagem |", "|---|---|---|---:|---:|---:|---|"])
        for row in data["items"]:
            lines.append(
                f"| {_fmt_date_br(row['started_at'])} | {row['source']} | {row['status']} | "
                f"{row['accounts_synced']} | {row['investments_synced']} | {row['transactions_new']} | "
                f"{_truncate(row['message'], 50)} |"
            )
    else:
        lines.append("_Nenhum log encontrado._")
    _print_output(data, "\n".join(lines), args.json)
    return 0


# ---------------------------------------------------------------------------
# Controlled Write Subcommands
# ---------------------------------------------------------------------------


def _handle_add_tx(args: argparse.Namespace, cfg: SafeCliConfig) -> int:
    iso_date = _parse_flexible_date(args.date) if args.date else today_brt().isoformat()
    if not iso_date:
        raise ValueError("Invalid --date format. Expected YYYY-MM-DD.")
    amount = float(args.amount)
    if abs(amount) < 1e-9:
        raise ValueError("--amount must be non-zero.")

    curr = args.currency.upper()
    tx_type = "CREDIT" if amount > 0 else "DEBIT"
    desc = args.description.strip()
    cat = args.category.strip() if args.category else None

    conn = _open_write_db(cfg.db_path)
    try:
        acc_id = _ensure_manual_account(
            conn,
            account_name=args.account,
            institution_name=args.account,
            currency_code=curr,
        )
        digest = hashlib.sha256(
            f"{acc_id}|{iso_date}|{desc}|{amount:.2f}|{utc_now_iso()}".encode("utf-8")
        ).hexdigest()[:24]
        tx_id, _ = upsert_transaction(
            conn,
            {
                "external_id": f"manual:{digest}",
                "account_id": acc_id,
                "source": "manual",
                "date": iso_date,
                "description": desc,
                "description_raw": desc,
                "amount": _round2(amount),
                "currency_code": curr,
                "tx_type": tx_type,
                "status": "POSTED",
                "category": cat,
                "category_manual": 1 if cat else 0,
            },
        )
        if not cat:
            apply_category_rules(conn)
        conn.execute(
            "UPDATE accounts SET balance = balance + ?, last_sync_at = ? WHERE id = ?",
            (_round2(amount), utc_now_iso(), acc_id),
        )
        conn.commit()
        created = _fetch_tx_by_id(conn, tx_id)
    finally:
        conn.close()

    assert created is not None
    md = (
        f"## Lançamento criado (#{created['id']})\n"
        f"- **Data:** {_fmt_date_br(created['date'])} | **Conta:** {created['account_name']}\n"
        f"- **Descrição:** {created['description']}\n"
        f"- **Valor:** {_fmt_money(created['amount'], created['currency_code'])} | **Categoria:** {created['category'] or 'Sem categoria'}"
    )
    _print_output(created, md, args.json)
    return 0


def _handle_add_rule(args: argparse.Namespace, cfg: SafeCliConfig) -> int:
    pattern = args.pattern.strip()
    category = args.category.strip()
    try:
        re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        raise ValueError(f"Invalid regex pattern: {exc}") from exc

    conn = _open_write_db(cfg.db_path)
    try:
        try:
            cur = conn.execute(
                """
                INSERT INTO category_rules (pattern, category, priority, is_active)
                VALUES (?, ?, ?, 1)
                """,
                (pattern, category, int(args.priority)),
            )
            rule_id = int(cur.lastrowid)
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"Rule pattern already exists: {pattern}") from exc

        reapply_info = None
        if args.reapply:
            updated = apply_category_rules(conn, recategorize_auto=True)
            pairs = detect_internal_transfers(conn)
            moves = detect_internal_movements(conn)
            uncat = int(
                conn.execute(
                    "SELECT COUNT(*) FROM transactions WHERE category IS NULL OR TRIM(category) = ''"
                ).fetchone()[0]
            )
            reapply_info = {
                "updated_count": updated,
                "transfer_pairs_detected": pairs,
                "internal_movements_marked": moves,
                "uncategorized_remaining": uncat,
            }
        conn.commit()
    finally:
        conn.close()

    data = {
        "id": rule_id,
        "category": category,
        "pattern": pattern,
        "priority": int(args.priority),
        "is_active": True,
        "reapply": reapply_info,
    }
    lines = [
        f"## Regra criada (#{rule_id})",
        f"- **Categoria:** {category} | **Prioridade:** {args.priority}",
        f"- **Regex:** `{pattern}`",
    ]
    if reapply_info:
        lines.append(
            f"- **Reaplicação:** {reapply_info['updated_count']} categorizada(s), "
            f"{reapply_info['internal_movements_marked']} mov. interna(s), "
            f"{reapply_info['uncategorized_remaining']} sem categoria."
        )
    _print_output(data, "\n".join(lines), args.json)
    return 0


def _handle_set_category(args: argparse.Namespace, cfg: SafeCliConfig) -> int:
    category = args.category.strip()
    if not category:
        raise ValueError("--category cannot be empty.")

    conn = _open_write_db(cfg.db_path)
    try:
        exists = conn.execute(
            "SELECT id FROM transactions WHERE id = ?", (args.tx_id,)
        ).fetchone()
        if exists is None:
            raise ValueError(f"Transaction #{args.tx_id} not found.")
        set_transaction_category(conn, args.tx_id, category, manual=True)
        conn.commit()
        updated = _fetch_tx_by_id(conn, args.tx_id)
    finally:
        conn.close()

    assert updated is not None
    md = (
        f"## Categoria atualizada (#{updated['id']})\n"
        f"- **Descrição:** {updated['description']}\n"
        f"- **Categoria:** {updated['category']} _(manual)_ | **Valor:** {_fmt_money(updated['amount'], updated['currency_code'])}"
    )
    _print_output(updated, md, args.json)
    return 0


def _handle_sync(args: argparse.Namespace, cfg: SafeCliConfig) -> int:
    cmd = [sys.executable, str(SYNC_ALL_PATH), "--only", args.only]
    if args.no_alerts:
        cmd.append("--no-alerts")

    env = os.environ.copy()
    env["DB_PATH"] = str(cfg.db_path)

    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    lines_out = [l.strip() for l in proc.stdout.splitlines() if l.strip()]

    logs: list[dict[str, Any]] = []
    if cfg.db_path.exists():
        conn = _open_read_db(cfg.db_path)
        try:
            log_data = query_sync_logs(
                conn,
                limit=2 if args.only == "all" else 1,
                pluggy_key_expires_at=cfg.pluggy_key_expires_at,
            )
            logs = log_data["items"]
        finally:
            conn.close()

    data = {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "only": args.only,
        "summary_lines": lines_out,
        "latest_logs": logs,
    }
    md_lines = [f"## Sync ({args.only}) — {'OK' if proc.returncode == 0 else 'ERRO'}"]
    for line in lines_out[-5:]:
        md_lines.append(f"- {line}")
    if proc.returncode != 0 and proc.stderr.strip():
        md_lines.append(f"- _stderr:_ {_truncate(proc.stderr.strip(), 140)}")
    _print_output(data, "\n".join(md_lines), args.json)
    return proc.returncode


# ---------------------------------------------------------------------------
# Parser & Entrypoint
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Output structured JSON instead of compact Markdown.",
    )
    common.add_argument(
        "--db-path",
        default=argparse.SUPPRESS,
        help="Optional SQLite database path override (defaults to DB_PATH).",
    )

    parser = argparse.ArgumentParser(
        description="zT Finanças — Safe CLI query & control tool for AI agents.",
        parents=[common],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_ov = sub.add_parser("overview", parents=[common], help="Consolidated net worth and monthly cashflow.")
    p_ov.add_argument("--month", default=None, help="Month in YYYY-MM format.")

    p_cards = sub.add_parser("cards", parents=[common], help="Credit cards and installment projection.")
    p_cards.add_argument("--projection-months", type=int, default=12, help="Months to project (default: 12).")

    p_spend = sub.add_parser("spending", parents=[common], help="Expenses by category and top merchants.")
    p_spend.add_argument("--month", default=None, help="Month in YYYY-MM format.")
    p_spend.add_argument("--top", type=int, default=10, help="Top N merchants (default: 10).")

    p_search = sub.add_parser("search", parents=[common], help="Search transactions by text.")
    p_search.add_argument("term", help="Search query (description, category, or institution).")
    p_search.add_argument("--month", default=None, help="Filter by YYYY-MM.")
    p_search.add_argument("--category", default=None, help="Filter by category.")
    p_search.add_argument("--limit", type=int, default=20, help="Max results (default: 20).")

    p_cmp = sub.add_parser("compare", parents=[common], help="Compare two months side by side.")
    p_cmp.add_argument("month_a", help="First month (YYYY-MM).")
    p_cmp.add_argument("month_b", help="Second month (YYYY-MM).")

    p_bud = sub.add_parser("budgets", parents=[common], help="Monthly budgets status.")
    p_bud.add_argument("--month", default=None, help="Month in YYYY-MM format.")

    sub.add_parser("goals", parents=[common], help="Financial goals progress.")

    p_sync_st = sub.add_parser("sync-status", parents=[common], help="Recent sync logs and key expiry.")
    p_sync_st.add_argument("--limit", type=int, default=10, help="Max log rows (default: 10).")

    p_add_tx = sub.add_parser("add-tx", parents=[common], help="Add a manual transaction.")
    p_add_tx.add_argument("--account", required=True, help="Manual account name (created if missing).")
    p_add_tx.add_argument("--amount", required=True, type=float, help="Signed amount (- expense, + income).")
    p_add_tx.add_argument("--description", required=True, help="Transaction description.")
    p_add_tx.add_argument("--category", default=None, help="Category (marks manual).")
    p_add_tx.add_argument("--date", default=None, help="Date YYYY-MM-DD (default: today BRT).")
    p_add_tx.add_argument("--currency", default="BRL", help="ISO currency code (default: BRL).")

    p_add_rule = sub.add_parser("add-rule", parents=[common], help="Add a regex categorization rule.")
    p_add_rule.add_argument("--category", required=True, help="Target category.")
    p_add_rule.add_argument("--pattern", required=True, help="Case-insensitive regex pattern.")
    p_add_rule.add_argument("--priority", type=int, default=65, help="Rule priority (default: 65).")
    p_add_rule.add_argument("--reapply", action="store_true", help="Reapply rules immediately.")

    p_set_cat = sub.add_parser("set-category", parents=[common], help="Manually categorize a transaction.")
    p_set_cat.add_argument("--tx-id", required=True, type=int, help="Transaction internal ID.")
    p_set_cat.add_argument("--category", required=True, help="Category name.")

    p_sync = sub.add_parser("sync", parents=[common], help="Trigger sync_all.py on demand.")
    p_sync.add_argument("--only", choices=("pluggy", "wise", "all"), default="all")
    p_sync.add_argument("--no-alerts", action="store_true", help="Skip Telegram alerts.")

    return parser


_HANDLERS = {
    "overview": _handle_overview,
    "cards": _handle_cards,
    "spending": _handle_spending,
    "search": _handle_search,
    "compare": _handle_compare,
    "budgets": _handle_budgets,
    "goals": _handle_goals,
    "sync-status": _handle_sync_status,
    "add-tx": _handle_add_tx,
    "add-rule": _handle_add_rule,
    "set-category": _handle_set_category,
    "sync": _handle_sync,
}


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "json"):
        args.json = False
    if not hasattr(args, "db_path"):
        args.db_path = None

    cfg = _load_safe_cli_config(db_path_override=args.db_path)
    handler = _HANDLERS[args.command]
    try:
        return handler(args, cfg)
    except Exception as exc:  # noqa: BLE001
        if args.json:
            import json

            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"Erro: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
