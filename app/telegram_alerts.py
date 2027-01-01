"""Telegram alert engine ("Kura") for zT Finanças.

Sends minimalist HTML HUD notifications via the Telegram Bot API with strict
SQLite deduplication (`alert_history`) and America/Sao_Paulo time semantics.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import re
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

import httpx

from app.card_cycle import resolve_card_cycle
from app.config import Settings, load_settings
from app.db import (
    get_connection,
    get_fx_rates,
    get_last_alert_by_prefix,
    has_alert_been_sent,
    init_db,
    record_alert_sent,
)
from app.tz import month_bounds, now_brt, to_brt

TELEGRAM_API_BASE = "https://api.telegram.org"
_PARC_TAG_RE = re.compile(
    r"\s*(?:parc(?:ela)?\s*\d+\s*/\s*\d+|\d{1,2}\s*/\s*\d{1,2})\s*$",
    re.IGNORECASE,
)


@dataclass
class AlertRunResult:
    """Outcome summary returned by evaluate_and_send_alerts."""

    sent: list[str] = field(default_factory=list)
    skipped: int = 0
    errors: list[str] = field(default_factory=list)
    enabled: bool = False


def _fmt_brl(value: float) -> str:
    formatted = f"{value:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"R$ {formatted}"


def _fmt_date_br(iso_date: str | None) -> str:
    if not iso_date:
        return "—"
    raw = str(iso_date)[:10]
    try:
        d = date.fromisoformat(raw)
        return d.strftime("%d/%m/%Y")
    except ValueError:
        return raw


def _to_brl(amount: float, currency: str, fx_rates: dict[str, float]) -> float:
    curr = (currency or "BRL").upper()
    if curr == "BRL":
        return float(amount)
    rate = fx_rates.get(f"{curr}-BRL")
    return float(amount) * float(rate) if rate is not None else float(amount)


def _normalize_desc(description: str | None) -> str:
    if not description:
        return "Sem descrição"
    text = _PARC_TAG_RE.sub("", str(description).strip())
    return re.sub(r"\s+", " ", text).strip() or "Sem descrição"


def _add_months(ym: str, delta: int) -> str:
    year = int(ym[:4])
    month = int(ym[5:7])
    total = (year * 12 + (month - 1)) + delta
    ny, nm0 = divmod(total, 12)
    return f"{ny:04d}-{nm0 + 1:02d}"


def _is_public_button_url(url: str | None) -> bool:
    if not url:
        return False
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
        return False
    if host.endswith(".local"):
        return False
    return True


def _build_hud(
    tag: str,
    title: str,
    lines: list[str],
    now: datetime,
) -> str:
    """Format a clean, minimalist HTML HUD message for Telegram."""
    stamp = now.strftime("%d/%m/%Y · %H:%M BRT")
    safe_tag = html.escape(tag.upper())
    safe_title = html.escape(title)
    body = "\n".join(lines)
    return (
        f"<b>KURA · zT FINANÇAS</b>  <code>[ {safe_tag} ]</code>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>{safe_title}</b>\n\n"
        f"{body}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<i>{stamp}</i>"
    )


def _compute_net_worth_snapshot(
    conn: sqlite3.Connection,
    fx_rates: dict[str, float],
) -> dict[str, float]:
    accounts = conn.execute(
        "SELECT source, account_type, currency_code, balance FROM accounts"
    ).fetchall()
    investments = conn.execute(
        "SELECT currency_code, balance FROM investments WHERE balance > 0"
    ).fetchall()

    liquid = 0.0
    wise = 0.0
    credit = 0.0
    for acc in accounts:
        val = _to_brl(float(acc["balance"]), str(acc["currency_code"]), fx_rates)
        if acc["account_type"] == "CREDIT":
            credit += val
        elif acc["source"] == "wise":
            wise += val
        else:
            liquid += val

    invest = sum(
        _to_brl(float(inv["balance"]), str(inv["currency_code"]), fx_rates)
        for inv in investments
    )
    gross = liquid + invest + wise
    return {
        "liquid_brl": round(liquid, 2),
        "investments_brl": round(invest, 2),
        "wise_brl": round(wise, 2),
        "credit_open_brl": round(credit, 2),
        "gross_brl": round(gross, 2),
        "net_worth_brl": round(gross - credit, 2),
    }


def _period_summary(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    fx_rates: dict[str, float],
) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT amount, currency_code, COALESCE(NULLIF(TRIM(category), ''), 'Sem categoria') AS cat
        FROM transactions
        WHERE date >= ? AND date <= ?
          AND is_internal_transfer = 0
        """,
        (start_date, end_date),
    ).fetchall()
    income = 0.0
    expenses = 0.0
    cat_totals: dict[str, float] = {}
    for r in rows:
        val = _to_brl(float(r["amount"]), str(r["currency_code"]), fx_rates)
        if val >= 0:
            income += val
        else:
            abs_val = abs(val)
            expenses += abs_val
            cat = str(r["cat"])
            cat_totals[cat] = cat_totals.get(cat, 0.0) + abs_val
    net = income - expenses
    savings_rate = round((net / income) * 100.0, 1) if income > 0 else 0.0
    top3 = sorted(cat_totals.items(), key=lambda kv: kv[1], reverse=True)[:3]
    return {
        "count": len(rows),
        "income": round(income, 2),
        "expenses": round(expenses, 2),
        "net": round(net, 2),
        "savings_rate": savings_rate,
        "top_categories": [(cat, round(amt, 2)) for cat, amt in top3],
    }


def _sanitize_error(exc: Exception, token: str | None) -> str:
    msg = str(exc)
    if token:
        msg = msg.replace(token, "[REDACTED]")
    return msg


def _build_client(settings: Settings, client: httpx.Client | None) -> tuple[httpx.Client, bool]:
    if client is not None:
        return client, False
    return httpx.Client(timeout=settings.http_timeout), True


def send_telegram_message(
    settings: Settings,
    html_text: str,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Send an HTML message via Telegram Bot API without leaking bot credentials."""
    token = settings.telegram_bot_token
    chat_id = settings.telegram_chat_id
    if not token or not chat_id:
        raise ValueError("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID.")

    url = f"{TELEGRAM_API_BASE}/bot{token}/sendMessage"
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": html_text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if _is_public_button_url(settings.app_public_url):
        payload["reply_markup"] = {
            "inline_keyboard": [
                [{"text": "Abrir zT Finanças", "url": str(settings.app_public_url)}]
            ]
        }

    http_client, should_close = _build_client(settings, client)
    try:
        resp = http_client.post(url, json=payload)
        if resp.status_code == 400 and "reply_markup" in payload:
            try:
                err_desc = str(resp.json().get("description") or "")
            except Exception:  # noqa: BLE001
                err_desc = ""
            if "BUTTON_URL_INVALID" in err_desc.upper():
                payload.pop("reply_markup", None)
                resp = http_client.post(url, json=payload)

        if resp.status_code >= 400:
            try:
                err_desc = str(resp.json().get("description") or f"HTTP {resp.status_code}")
            except Exception:  # noqa: BLE001
                err_desc = f"HTTP {resp.status_code}"
            raise RuntimeError(f"Telegram API error ({resp.status_code}): {err_desc}")

        data = resp.json()
        if not isinstance(data, dict) or not data.get("ok"):
            raise RuntimeError("Telegram API returned ok=false.")
        result = data.get("result") or {}
        return {
            "ok": True,
            "status_code": resp.status_code,
            "message_id": result.get("message_id"),
        }
    except Exception as exc:
        if isinstance(exc, (RuntimeError, ValueError)):
            raise
        raise RuntimeError(_sanitize_error(exc, token)) from None
    finally:
        if should_close:
            http_client.close()


def send_test_alert(
    conn: sqlite3.Connection,
    settings: Settings,
    now: datetime | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Send a live HUD test alert with current net worth snapshot."""
    local_now = to_brt(now) if now is not None else now_brt()
    fx_rates = get_fx_rates(conn)
    nw = _compute_net_worth_snapshot(conn, fx_rates)

    lines = [
        "Conexão com o Telegram validada com sucesso.",
        "",
        f"Patrimônio líquido  <code>{_fmt_brl(nw['net_worth_brl'])}</code>",
        f"Saldo livre         <code>{_fmt_brl(nw['liquid_brl'])}</code>",
        f"Cofrinhos / CDBs    <code>{_fmt_brl(nw['investments_brl'])}</code>",
        f"Wise (BRL)          <code>{_fmt_brl(nw['wise_brl'])}</code>",
        f"Faturas abertas     <code>{_fmt_brl(nw['credit_open_brl'])}</code>",
        "",
        f"Gatilho gasto alto  <code>{_fmt_brl(settings.alert_high_spend_brl)}</code>",
    ]
    text = _build_hud("TESTE", "Kura online e pronto para monitorar", lines, local_now)
    send_res = send_telegram_message(settings, text, client=client)
    sent_at = local_now.isoformat()
    alert_key = f"test:{int(local_now.timestamp() * 1000)}"
    record_alert_sent(
        conn,
        alert_key=alert_key,
        alert_type="test",
        payload_summary=f"Teste HUD enviado ({_fmt_brl(nw['net_worth_brl'])})",
        sent_at=sent_at,
    )
    return {
        "ok": True,
        "status_code": send_res["status_code"],
        "message_id": send_res.get("message_id"),
        "sent_at": sent_at,
    }


def _expiry_bucket(days_remaining: int) -> str | None:
    if days_remaining <= 1:
        return "1d"
    if days_remaining <= 7:
        return "7d"
    if days_remaining <= 15:
        return "15d"
    if days_remaining <= 30:
        return "30d"
    return None


def _parse_iso_dt_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = str(raw).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def evaluate_and_send_alerts(
    conn: sqlite3.Connection,
    settings: Settings,
    now: datetime | None = None,
    client: httpx.Client | None = None,
) -> AlertRunResult:
    """Evaluate all 6 Kura alert triggers and dispatch deduplicated Telegram HUD alerts."""
    result = AlertRunResult(enabled=settings.alerts_enabled)
    if not settings.alerts_enabled:
        return result
    if not settings.telegram_bot_token or not settings.telegram_chat_id:
        result.errors.append("Telegram credentials missing (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID).")
        return result

    local_now = to_brt(now) if now is not None else now_brt()
    today = local_now.date()
    today_iso = today.isoformat()
    recent_start_iso = (today - timedelta(days=3)).isoformat()
    current_ym = f"{today.year:04d}-{today.month:02d}"
    fx_rates = get_fx_rates(conn)

    http_client, should_close = _build_client(settings, client)

    def dispatch(alert_key: str, alert_type: str, summary: str, html_text: str) -> None:
        if has_alert_been_sent(conn, alert_key):
            result.skipped += 1
            return
        try:
            send_telegram_message(settings, html_text, client=http_client)
            record_alert_sent(
                conn,
                alert_key=alert_key,
                alert_type=alert_type,
                payload_summary=summary,
                sent_at=local_now.isoformat(),
            )
            result.sent.append(alert_key)
        except Exception as exc:  # noqa: BLE001
            result.errors.append(f"{alert_key}: {_sanitize_error(exc, settings.telegram_bot_token)}")

    try:
        # Recent non-internal debit transactions (last 3 days) for triggers 1 & 2.
        recent_debits = conn.execute(
            """
            SELECT t.id, t.account_id, t.date, t.description, t.amount, t.currency_code,
                   t.category, a.institution_name, a.name AS account_name
            FROM transactions t
            JOIN accounts a ON a.id = t.account_id
            WHERE t.date >= ? AND t.date <= ?
              AND t.is_internal_transfer = 0
              AND t.amount < 0
            ORDER BY t.date DESC, t.id DESC
            """,
            (recent_start_iso, today_iso),
        ).fetchall()

        # 1. High spend trigger
        threshold = float(settings.alert_high_spend_brl)
        for tx in recent_debits:
            val_brl = abs(_to_brl(float(tx["amount"]), str(tx["currency_code"]), fx_rates))
            if val_brl < threshold:
                continue
            tx_id = int(tx["id"])
            desc = _normalize_desc(tx["description"])
            cat = str(tx["category"] or "Sem categoria")
            inst = str(tx["institution_name"])
            lines = [
                f"Estabelecimento     <b>{html.escape(desc)}</b>",
                f"Valor               <code>{_fmt_brl(val_brl)}</code>",
                f"Limite configurado  <code>{_fmt_brl(threshold)}</code>",
                f"Conta               {html.escape(inst)} · {html.escape(str(tx['account_name']))}",
                f"Categoria           {html.escape(cat)}",
                f"Data                {_fmt_date_br(tx['date'])}",
            ]
            msg = _build_hud("GASTO ALTO", "Despesa acima do limite detectada", lines, local_now)
            dispatch(
                alert_key=f"high_spend:tx:{tx_id}",
                alert_type="high_spend",
                summary=f"Gasto alto: {desc} ({_fmt_brl(val_brl)})",
                html_text=msg,
            )

        # 2. Duplicate charge trigger
        dup_groups: dict[tuple[int, str, float, str], list[sqlite3.Row]] = {}
        for tx in recent_debits:
            desc_norm = _normalize_desc(tx["description"])
            amt_abs = round(abs(float(tx["amount"])), 2)
            key = (int(tx["account_id"]), str(tx["date"])[:10], amt_abs, desc_norm.lower())
            dup_groups.setdefault(key, []).append(tx)

        for (acc_id, tx_date, amt_abs, desc_lower), rows in dup_groups.items():
            if len(rows) < 2:
                continue
            sample = rows[0]
            desc = _normalize_desc(sample["description"])
            val_brl = abs(_to_brl(amt_abs, str(sample["currency_code"]), fx_rates))
            desc_hash = hashlib.sha1(desc_lower.encode("utf-8")).hexdigest()[:10]
            alert_key = f"dup_charge:{acc_id}:{tx_date}:{amt_abs:.2f}:{desc_hash}"
            lines = [
                f"Estabelecimento     <b>{html.escape(desc)}</b>",
                f"Ocorrências         <code>{len(rows)}x</code> no mesmo dia",
                f"Valor unitário      <code>{_fmt_brl(val_brl)}</code>",
                f"Conta               {html.escape(str(sample['institution_name']))} · {html.escape(str(sample['account_name']))}",
                f"Data                {_fmt_date_br(tx_date)}",
                "",
                "Vale conferir no extrato se não foi cobrança repetida.",
            ]
            msg = _build_hud("DUPLICIDADE", "Possível cobrança duplicada", lines, local_now)
            dispatch(
                alert_key=alert_key,
                alert_type="duplicate_charge",
                summary=f"Possível duplicidade: {len(rows)}x {desc} ({_fmt_brl(val_brl)})",
                html_text=msg,
            )

        # 3. Credit card billing cycle trigger (uses effective close/due dates)
        cards = conn.execute(
            """
            SELECT id, institution_name, name, currency_code, balance,
                   balance_close_date, balance_due_date,
                   custom_close_day, custom_due_day
            FROM accounts
            WHERE account_type = 'CREDIT'
              AND balance > 0
            ORDER BY institution_name, name
            """
        ).fetchall()
        for card in cards:
            card_id = int(card["id"])
            card_label = f"{card['institution_name']} · {card['name']}"
            bal_brl = _to_brl(float(card["balance"]), str(card["currency_code"]), fx_rates)
            cycle = resolve_card_cycle(card, today=today)
            close_raw = str(cycle["effective_close_date"] or "")[:10]
            due_raw = str(cycle["effective_due_date"] or "")[:10]
            due_suffix = " (est.)" if cycle["due_date_estimated"] else ""

            if close_raw == today_iso:
                lines = [
                    f"Cartão              <b>{html.escape(card_label)}</b>",
                    f"Fatura atual        <code>{_fmt_brl(bal_brl)}</code>",
                    f"Vencimento          {_fmt_date_br(due_raw)}{due_suffix}",
                ]
                msg = _build_hud("FATURA", "Fechamento da fatura hoje", lines, local_now)
                dispatch(
                    alert_key=f"card_close:{card_id}:{close_raw}",
                    alert_type="card_cycle",
                    summary=f"Fechamento {card_label}: {_fmt_brl(bal_brl)}",
                    html_text=msg,
                )

            if due_raw:
                try:
                    due_date = date.fromisoformat(due_raw)
                    days_to_due = (due_date - today).days
                except ValueError:
                    days_to_due = -999

                if 1 <= days_to_due <= 3:
                    lines = [
                        f"Cartão              <b>{html.escape(card_label)}</b>",
                        f"Valor da fatura     <code>{_fmt_brl(bal_brl)}</code>",
                        f"Vencimento          {_fmt_date_br(due_raw)}{due_suffix} (em <code>{days_to_due}d</code>)",
                    ]
                    msg = _build_hud("FATURA", "Vencimento próximo", lines, local_now)
                    dispatch(
                        alert_key=f"card_due_3d:{card_id}:{due_raw}",
                        alert_type="card_cycle",
                        summary=f"Vence em {days_to_due}d: {card_label} ({_fmt_brl(bal_brl)})",
                        html_text=msg,
                    )
                elif days_to_due == 0:
                    lines = [
                        f"Cartão              <b>{html.escape(card_label)}</b>",
                        f"Valor da fatura     <code>{_fmt_brl(bal_brl)}</code>",
                        f"Vencimento          <b>HOJE</b> ({_fmt_date_br(due_raw)}){due_suffix}",
                    ]
                    msg = _build_hud("FATURA", "Fatura vence hoje", lines, local_now)
                    dispatch(
                        alert_key=f"card_due_0d:{card_id}:{due_raw}",
                        alert_type="card_cycle",
                        summary=f"Vence hoje: {card_label} ({_fmt_brl(bal_brl)})",
                        html_text=msg,
                    )

        # 4. Budget radar (80% & 100%)
        m_start, m_end = month_bounds(current_ym)
        budgets = conn.execute(
            """
            SELECT id, category, monthly_limit, currency_code
            FROM budgets
            WHERE is_active = 1
            ORDER BY category
            """
        ).fetchall()
        if budgets:
            spend_rows = conn.execute(
                """
                SELECT category, amount, currency_code
                FROM transactions
                WHERE date >= ? AND date <= ?
                  AND is_internal_transfer = 0
                  AND amount < 0
                  AND category IS NOT NULL
                """,
                (m_start, m_end),
            ).fetchall()
            spent_by_cat: dict[str, float] = {}
            for r in spend_rows:
                cat = str(r["category"])
                spent_by_cat[cat] = spent_by_cat.get(cat, 0.0) + abs(
                    _to_brl(float(r["amount"]), str(r["currency_code"]), fx_rates)
                )

            for b in budgets:
                b_id = int(b["id"])
                cat = str(b["category"])
                limit_brl = _to_brl(float(b["monthly_limit"]), str(b["currency_code"]), fx_rates)
                if limit_brl <= 0:
                    continue
                spent = spent_by_cat.get(cat, 0.0)
                pct = round((spent / limit_brl) * 100.0, 1)
                if pct >= 100.0:
                    lines = [
                        f"Categoria           <b>{html.escape(cat)}</b>",
                        f"Gasto atual         <code>{_fmt_brl(spent)}</code>",
                        f"Limite mensal       <code>{_fmt_brl(limit_brl)}</code>",
                        f"Consumo             <code>{pct:.1f}%</code>",
                    ]
                    msg = _build_hud("ORÇAMENTO", "Limite mensal atingido", lines, local_now)
                    dispatch(
                        alert_key=f"budget_100:{b_id}:{current_ym}",
                        alert_type="budget_alert",
                        summary=f"Orçamento 100%: {cat} ({pct:.1f}%)",
                        html_text=msg,
                    )
                elif pct >= 80.0:
                    lines = [
                        f"Categoria           <b>{html.escape(cat)}</b>",
                        f"Gasto atual         <code>{_fmt_brl(spent)}</code>",
                        f"Limite mensal       <code>{_fmt_brl(limit_brl)}</code>",
                        f"Consumo             <code>{pct:.1f}%</code>",
                    ]
                    msg = _build_hud("ORÇAMENTO", "Orçamento acima de 80%", lines, local_now)
                    dispatch(
                        alert_key=f"budget_80:{b_id}:{current_ym}",
                        alert_type="budget_alert",
                        summary=f"Orçamento 80%: {cat} ({pct:.1f}%)",
                        html_text=msg,
                    )

        # 5a. Weekly summary (Sunday >= 19:00 BRT)
        if local_now.weekday() == 6 and local_now.hour >= 19:
            iso_year, iso_week, _ = today.isocalendar()
            wk_key = f"weekly_summary:{iso_year}-W{iso_week:02d}"
            if not has_alert_been_sent(conn, wk_key):
                wk_start = (today - timedelta(days=6)).isoformat()
                ps = _period_summary(conn, wk_start, today_iso, fx_rates)
                nw = _compute_net_worth_snapshot(conn, fx_rates)
                top_lines = (
                    [f"  • {html.escape(c)}: <code>{_fmt_brl(v)}</code>" for c, v in ps["top_categories"]]
                    if ps["top_categories"]
                    else ["  • Sem despesas no período"]
                )
                lines = [
                    f"Período             {_fmt_date_br(wk_start)} a {_fmt_date_br(today_iso)}",
                    f"Entradas            <code>{_fmt_brl(ps['income'])}</code>",
                    f"Saídas              <code>{_fmt_brl(ps['expenses'])}</code>",
                    f"Saldo (7 dias)      <code>{_fmt_brl(ps['net'])}</code>",
                    f"Patrimônio líquido  <code>{_fmt_brl(nw['net_worth_brl'])}</code>",
                    "",
                    "<b>Top 3 categorias</b>",
                    *top_lines,
                ]
                msg = _build_hud("RESUMO SEMANAL", "Fechamento dos últimos 7 dias", lines, local_now)
                dispatch(
                    alert_key=wk_key,
                    alert_type="weekly_summary",
                    summary=f"Resumo {iso_year}-W{iso_week:02d}: líquido {_fmt_brl(ps['net'])}",
                    html_text=msg,
                )
            else:
                result.skipped += 1

        # 5b. Monthly summary (fires once per new month for previous month)
        prev_ym = _add_months(current_ym, -1)
        m_key = f"monthly_summary:{prev_ym}"
        if not has_alert_been_sent(conn, m_key):
            pm_start, pm_end = month_bounds(prev_ym)
            ps = _period_summary(conn, pm_start, pm_end, fx_rates)
            if ps["count"] > 0:
                nw = _compute_net_worth_snapshot(conn, fx_rates)
                top_lines = (
                    [f"  • {html.escape(c)}: <code>{_fmt_brl(v)}</code>" for c, v in ps["top_categories"]]
                    if ps["top_categories"]
                    else ["  • Sem despesas no mês"]
                )
                lines = [
                    f"Competência         <code>{prev_ym}</code>",
                    f"Entradas            <code>{_fmt_brl(ps['income'])}</code>",
                    f"Saídas              <code>{_fmt_brl(ps['expenses'])}</code>",
                    f"Saldo do mês        <code>{_fmt_brl(ps['net'])}</code>",
                    f"Taxa de poupança    <code>{ps['savings_rate']:.1f}%</code>",
                    f"Patrimônio líquido  <code>{_fmt_brl(nw['net_worth_brl'])}</code>",
                    "",
                    "<b>Top 3 categorias</b>",
                    *top_lines,
                ]
                msg = _build_hud("FECHAMENTO MENSAL", f"Resumo de {prev_ym}", lines, local_now)
                dispatch(
                    alert_key=m_key,
                    alert_type="monthly_summary",
                    summary=f"Fechamento {prev_ym}: poupança {ps['savings_rate']:.1f}%",
                    html_text=msg,
                )
        else:
            result.skipped += 1

        # 6a. Sync health (latest log per source == 'error', 12h cooldown)
        now_utc = local_now.astimezone(timezone.utc)
        for src in ("pluggy", "wise"):
            latest_log = conn.execute(
                """
                SELECT id, status, message, started_at
                FROM sync_logs
                WHERE source = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (src,),
            ).fetchone()
            if latest_log is None or str(latest_log["status"]) != "error":
                continue

            prefix = f"sync_error:{src}:"
            prev_alert = get_last_alert_by_prefix(conn, "sync_error", prefix)
            if prev_alert is not None:
                prev_dt = _parse_iso_dt_utc(prev_alert.get("sent_at"))
                if prev_dt is not None and (now_utc - prev_dt) < timedelta(hours=12):
                    result.skipped += 1
                    continue

            err_msg = str(latest_log["message"] or "Erro desconhecido").strip()
            if len(err_msg) > 220:
                err_msg = err_msg[:217] + "..."
            lines = [
                f"Conector            <b>{html.escape(src.upper())}</b>",
                f"Status              <code>ERROR</code>",
                f"Detalhe             {html.escape(err_msg)}",
            ]
            msg = _build_hud("SYNC", f"Falha na sincronização ({src})", lines, local_now)
            alert_key = f"{prefix}{latest_log['id']}:{today_iso}-{local_now.hour // 12}"
            dispatch(
                alert_key=alert_key,
                alert_type="sync_error",
                summary=f"Falha sync {src} (log #{latest_log['id']})",
                html_text=msg,
            )

        # 6b. Pluggy key expiry reminder (1x per threshold bucket)
        if settings.pluggy_key_expires_at:
            exp_raw = settings.pluggy_key_expires_at.strip()[:10]
            try:
                exp_date = date.fromisoformat(exp_raw)
                days_left = (exp_date - today).days
            except ValueError:
                days_left = 999
            bucket = _expiry_bucket(days_left)
            if bucket is not None:
                status_text = (
                    "Chave EXPIRADA"
                    if days_left <= 0
                    else f"Vence em <code>{days_left} dia(s)</code>"
                )
                lines = [
                    f"Situação            {status_text}",
                    f"Validade            <code>{_fmt_date_br(exp_raw)}</code>",
                    "",
                    "Renove credenciais e atualize PLUGGY_KEY_EXPIRES_AT no .env.",
                ]
                msg = _build_hud("SEGURANÇA", "Validade da chave Pluggy", lines, local_now)
                dispatch(
                    alert_key=f"pluggy_expiry:{exp_raw}:{bucket}",
                    alert_type="pluggy_expiry",
                    summary=f"Chave Pluggy ({bucket}): {days_left} dia(s)",
                    html_text=msg,
                )
    finally:
        if should_close:
            http_client.close()

    return result


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    parser = argparse.ArgumentParser(description="Kura — Bot de Alertas Telegram do zT Finanças")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--test",
        action="store_true",
        help="Envia um alerta HUD de teste real para o Telegram configurado.",
    )
    group.add_argument(
        "--check",
        action="store_true",
        help="Avalia os gatilhos de alerta e envia os pendentes.",
    )
    args = parser.parse_args(argv)

    settings = load_settings()
    conn = get_connection(settings.db_path)
    try:
        init_db(conn)
        if args.test:
            res = send_test_alert(conn, settings)
            print(
                f"[Kura] Alerta de teste enviado com sucesso. "
                f"HTTP {res['status_code']} | message_id={res['message_id']}"
            )
            return 0

        res = evaluate_and_send_alerts(conn, settings)
        if not res.enabled:
            print("[Kura] Alertas desativados (ALERTS_ENABLED=false).")
            return 0
        print(
            f"[Kura] Check concluído: enviados={len(res.sent)}, "
            f"ignorados(dedup)={res.skipped}, erros={len(res.errors)}"
        )
        for err in res.errors:
            print(f"  ! {err}")
        return 1 if res.errors and not res.sent else 0
    except Exception as exc:  # noqa: BLE001
        print(f"[Kura] ERRO: {_sanitize_error(exc, settings.telegram_bot_token)}")
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
