"""Pluggy API synchronization connector."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl

import httpx

from app.config import Settings
from app.db import (
    finish_sync_log,
    start_sync_log,
    upsert_account,
    upsert_investment,
    upsert_transaction,
    utc_now_iso,
)

DEFAULT_PAGE_SIZE = 500


@dataclass
class SyncResult:
    """Outcome summary returned by a connector sync."""

    source: str
    status: str  # 'ok' | 'partial' | 'error'
    accounts_synced: int = 0
    investments_synced: int = 0
    transactions_new: int = 0
    transactions_updated: int = 0
    message: str | None = None
    warnings: list[str] = field(default_factory=list)


_BRAND_CASING: dict[str, str] = {
    "picpay": "PicPay",
    "mercadopago": "Mercado Pago",
    "mercado pago": "Mercado Pago",
}


def _resolve_institution_name(connector_name: str | None, label: str) -> str:
    """Resolve a human-readable institution name.

    MeuPluggy Open Finance items return 'MeuPluggy' as connector.name for every
    institution, so fall back to the formatted PLUGGY_ITEM_<LABEL> env suffix.
    """
    if connector_name:
        cleaned = str(connector_name).strip()
        if cleaned and cleaned.lower() != "meupluggy":
            return _BRAND_CASING.get(cleaned.lower(), cleaned)
    formatted = label.replace("_", " ").strip()
    return _BRAND_CASING.get(formatted.lower(), formatted.title())


def _truncate_iso_date(value: Any) -> str | None:
    if not value:
        return None
    text = str(value).strip()
    if len(text) >= 10:
        return text[:10]
    return text or None


def _authenticate(client: httpx.Client, settings: Settings) -> str:
    if not settings.pluggy_client_id or not settings.pluggy_client_secret:
        raise ValueError("Missing PLUGGY_CLIENT_ID or PLUGGY_CLIENT_SECRET.")

    resp = client.post(
        f"{settings.pluggy_base_url}/auth",
        json={
            "clientId": settings.pluggy_client_id,
            "clientSecret": settings.pluggy_client_secret,
        },
    )
    resp.raise_for_status()
    data = resp.json()
    api_key = data.get("apiKey")
    if not api_key:
        raise ValueError("Pluggy /auth response did not include apiKey.")
    return str(api_key)


def _map_account_type(raw_account: dict[str, Any]) -> str:
    raw_type = str(raw_account.get("type") or "").upper()
    raw_subtype = str(raw_account.get("subtype") or "").upper()
    if raw_type == "CREDIT":
        return "CREDIT"
    if raw_type == "BANK" and raw_subtype == "SAVINGS_ACCOUNT":
        return "SAVINGS"
    return "BANK"


def _normalize_tx_amount_and_type(
    raw_tx: dict[str, Any],
    account_type: str,
) -> tuple[float, str]:
    """Standardize transaction sign (+ CREDIT inflow, - DEBIT outflow).

    Pluggy reports credit card purchases (DEBIT) as positive amounts and bill
    payments/refunds (CREDIT) as negative amounts, opposite to bank accounts.
    """
    raw_type = str(raw_tx.get("type") or "").upper()
    raw_amount = float(raw_tx.get("amount") or 0.0)

    if raw_type == "DEBIT":
        return (-abs(raw_amount), "DEBIT")
    if raw_type == "CREDIT":
        return (abs(raw_amount), "CREDIT")

    amount = -raw_amount if account_type == "CREDIT" else raw_amount
    tx_type = "CREDIT" if amount >= 0 else "DEBIT"
    return (amount, tx_type)


def _fetch_paginated(
    client: httpx.Client,
    url: str,
    headers: dict[str, str],
    params: dict[str, Any],
    allow_404: bool = False,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    page = 1

    while True:
        page_params = {**params, "page": page}
        resp = client.get(url, headers=headers, params=page_params)
        if allow_404 and resp.status_code == 404:
            return []
        resp.raise_for_status()
        payload = resp.json()

        batch = payload.get("results") if isinstance(payload, dict) else payload
        if not isinstance(batch, list) or not batch:
            break

        results.extend(batch)

        if not isinstance(payload, dict):
            break
        total_pages = payload.get("totalPages")
        if total_pages is None:
            break
        try:
            total_pages_int = int(total_pages)
        except (TypeError, ValueError):
            break
        if page >= total_pages_int:
            break
        page += 1

    return results


def _fetch_transactions_v2(
    client: httpx.Client,
    base_url: str,
    headers: dict[str, str],
    account_id: str,
) -> list[dict[str, Any]]:
    """Fetch all transactions for an account via Pluggy GET /v2/transactions cursor pagination."""
    results: list[dict[str, Any]] = []
    seen_cursors: set[str] = set()
    url = f"{base_url}/v2/transactions"
    params: dict[str, str] | None = {"accountId": account_id}

    while True:
        resp = client.get(url, headers=headers, params=params)
        resp.raise_for_status()
        payload = resp.json()

        batch = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(batch, list) or not batch:
            break
        results.extend(batch)

        next_val = payload.get("next") if isinstance(payload, dict) else None
        if not next_val:
            break

        next_str = str(next_val).strip()
        if not next_str or next_str in seen_cursors:
            break
        seen_cursors.add(next_str)

        if next_str.startswith(("http://", "https://")):
            url = next_str
            params = None
        elif next_str.startswith("/"):
            url = f"{base_url}{next_str}"
            params = None
        elif next_str.startswith("?"):
            parsed_params = dict(parse_qsl(next_str.lstrip("?"), keep_blank_values=True))
            parsed_params.setdefault("accountId", account_id)
            url = f"{base_url}/v2/transactions"
            params = parsed_params
        else:
            url = f"{base_url}/v2/transactions"
            params = {"accountId": account_id, "after": next_str}

    return results


def _build_client(settings: Settings, client: httpx.Client | None) -> tuple[httpx.Client, bool]:
    if client is not None:
        return client, False
    return httpx.Client(timeout=settings.http_timeout), True


def validate_pluggy_credentials(
    settings: Settings,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Authenticate against Pluggy and inspect configured items without DB writes."""
    if not settings.pluggy_items:
        raise ValueError("No PLUGGY_ITEM_* environment variables configured.")

    http_client, should_close = _build_client(settings, client)
    try:
        api_key = _authenticate(http_client, settings)
        headers = {"X-API-KEY": api_key}
        items_info: list[dict[str, Any]] = []

        for label, item_id in settings.pluggy_items.items():
            resp = http_client.get(
                f"{settings.pluggy_base_url}/items/{item_id}",
                headers=headers,
            )
            resp.raise_for_status()
            item = resp.json()
            connector = item.get("connector") or {}
            items_info.append(
                {
                    "label": label,
                    "institution": _resolve_institution_name(connector.get("name"), label),
                    "status": item.get("status"),
                    "last_updated_at": item.get("lastUpdatedAt"),
                }
            )

        return {"ok": True, "items": items_info}
    finally:
        if should_close:
            http_client.close()


def sync_pluggy(
    conn: sqlite3.Connection,
    settings: Settings,
    client: httpx.Client | None = None,
) -> SyncResult:
    """Sync accounts, investments, and full transaction history from Pluggy."""
    log_id = start_sync_log(conn, "pluggy")
    accounts_synced = 0
    investments_synced = 0
    tx_new = 0
    tx_updated = 0
    warnings: list[str] = []

    if not settings.pluggy_client_id or not settings.pluggy_client_secret:
        msg = "Pluggy credentials missing (PLUGGY_CLIENT_ID / PLUGGY_CLIENT_SECRET)."
        finish_sync_log(conn, log_id, "error", 0, 0, 0, 0, msg)
        return SyncResult(source="pluggy", status="error", message=msg)

    if not settings.pluggy_items:
        msg = "No PLUGGY_ITEM_* environment variables configured."
        finish_sync_log(conn, log_id, "error", 0, 0, 0, 0, msg)
        return SyncResult(source="pluggy", status="error", message=msg)

    http_client, should_close = _build_client(settings, client)
    try:
        try:
            api_key = _authenticate(http_client, settings)
        except Exception as exc:  # noqa: BLE001
            msg = f"Pluggy authentication failed: {exc}"
            finish_sync_log(conn, log_id, "error", 0, 0, 0, 0, msg)
            return SyncResult(source="pluggy", status="error", message=msg)

        headers = {"X-API-KEY": api_key}
        items_failed = 0

        for label, item_id in settings.pluggy_items.items():
            try:
                item_resp = http_client.get(
                    f"{settings.pluggy_base_url}/items/{item_id}",
                    headers=headers,
                )
                item_resp.raise_for_status()
                item_data = item_resp.json()
                connector = item_data.get("connector") or {}
                institution_name = _resolve_institution_name(connector.get("name"), label)
                sync_ts = utc_now_iso()

                item_status = str(item_data.get("status") or "").upper()
                if item_status and item_status not in ("UPDATED", "UPDATING"):
                    warnings.append(
                        f"{institution_name} ({label}): item status is {item_status}."
                    )

                raw_accounts = _fetch_paginated(
                    http_client,
                    f"{settings.pluggy_base_url}/accounts",
                    headers,
                    {"itemId": item_id},
                )

                for raw_acc in raw_accounts:
                    account_type = _map_account_type(raw_acc)
                    credit_data = raw_acc.get("creditData") or {}
                    ext_account_id = str(raw_acc["id"])
                    acc_name = str(
                        raw_acc.get("marketingName")
                        or raw_acc.get("name")
                        or f"{institution_name} {account_type}"
                    )

                    internal_account_id = upsert_account(
                        conn,
                        {
                            "external_id": ext_account_id,
                            "source": "pluggy",
                            "institution_name": institution_name,
                            "name": acc_name,
                            "account_type": account_type,
                            "subtype": raw_acc.get("subtype"),
                            "currency_code": raw_acc.get("currencyCode") or "BRL",
                            "balance": float(raw_acc.get("balance") or 0.0),
                            "credit_limit": credit_data.get("creditLimit"),
                            "available_credit_limit": credit_data.get("availableCreditLimit"),
                            "balance_close_date": _truncate_iso_date(
                                credit_data.get("balanceCloseDate")
                            ),
                            "balance_due_date": _truncate_iso_date(
                                credit_data.get("balanceDueDate")
                            ),
                            "last_sync_at": sync_ts,
                            "raw_json": raw_acc,
                        },
                    )
                    accounts_synced += 1

                    raw_txs = _fetch_transactions_v2(
                        http_client,
                        settings.pluggy_base_url,
                        headers,
                        ext_account_id,
                    )

                    for raw_tx in raw_txs:
                        amount, tx_type = _normalize_tx_amount_and_type(raw_tx, account_type)
                        cc_meta = raw_tx.get("creditCardMetadata") or {}
                        tx_date = _truncate_iso_date(raw_tx.get("date")) or sync_ts[:10]

                        _, is_new = upsert_transaction(
                            conn,
                            {
                                "external_id": str(raw_tx["id"]),
                                "account_id": internal_account_id,
                                "source": "pluggy",
                                "date": tx_date,
                                "description": raw_tx.get("description"),
                                "description_raw": raw_tx.get("descriptionRaw")
                                or raw_tx.get("description"),
                                "amount": amount,
                                "currency_code": raw_tx.get("currencyCode")
                                or raw_acc.get("currencyCode")
                                or "BRL",
                                "tx_type": tx_type,
                                "status": raw_tx.get("status"),
                                "category_raw": raw_tx.get("category"),
                                "installment_number": cc_meta.get("installmentNumber"),
                                "total_installments": cc_meta.get("totalInstallments"),
                                "raw_json": raw_tx,
                            },
                        )
                        if is_new:
                            tx_new += 1
                        else:
                            tx_updated += 1

                raw_investments = _fetch_paginated(
                    http_client,
                    f"{settings.pluggy_base_url}/investments",
                    headers,
                    {"itemId": item_id, "pageSize": DEFAULT_PAGE_SIZE},
                    allow_404=True,
                )

                for raw_inv in raw_investments:
                    inv_inst = raw_inv.get("institution") or {}
                    inv_inst_name = str(inv_inst.get("name") or institution_name)
                    annual_rate = raw_inv.get("annualRate")
                    if annual_rate is None:
                        annual_rate = raw_inv.get("fixedAnnualRate")
                    due_date = _truncate_iso_date(
                        raw_inv.get("dueDate") or raw_inv.get("maturityDate")
                    )

                    upsert_investment(
                        conn,
                        {
                            "external_id": str(raw_inv["id"]),
                            "source": "pluggy",
                            "institution_name": inv_inst_name,
                            "name": str(raw_inv.get("name") or raw_inv.get("code") or "Investimento"),
                            "investment_type": raw_inv.get("type"),
                            "subtype": raw_inv.get("subtype"),
                            "currency_code": raw_inv.get("currencyCode") or "BRL",
                            "balance": float(raw_inv.get("balance") or 0.0),
                            "amount_original": raw_inv.get("amountOriginal"),
                            "annual_rate": annual_rate,
                            "due_date": due_date,
                            "last_sync_at": sync_ts,
                            "raw_json": raw_inv,
                        },
                    )
                    investments_synced += 1

                conn.commit()
            except Exception as exc:  # noqa: BLE001
                conn.rollback()
                items_failed += 1
                warnings.append(f"Item {label} failed: {exc}")

        total_items = len(settings.pluggy_items)
        if items_failed == total_items:
            status = "error"
        elif items_failed > 0 or warnings:
            status = "partial"
        else:
            status = "ok"

        message = "; ".join(warnings) if warnings else f"Synced {total_items} item(s)."
        finish_sync_log(
            conn,
            log_id,
            status,
            accounts_synced,
            investments_synced,
            tx_new,
            tx_updated,
            message,
        )
        return SyncResult(
            source="pluggy",
            status=status,
            accounts_synced=accounts_synced,
            investments_synced=investments_synced,
            transactions_new=tx_new,
            transactions_updated=tx_updated,
            message=message,
            warnings=warnings,
        )
    finally:
        if should_close:
            http_client.close()
