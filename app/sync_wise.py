"""Wise API synchronization connector and FX rate fetcher."""

from __future__ import annotations

import sqlite3
from typing import Any

import httpx

from app.config import Settings
from app.db import (
    finish_sync_log,
    start_sync_log,
    upsert_account,
    upsert_fx_rate,
    upsert_transaction,
    utc_now_iso,
)
from app.sync_pluggy import SyncResult

AWESOME_API_URL = "https://economia.awesomeapi.com.br/json/last"
ER_API_FALLBACK_URL = "https://open.er-api.com/v6/latest/BRL"


def _build_client(settings: Settings, client: httpx.Client | None) -> tuple[httpx.Client, bool]:
    if client is not None:
        return client, False
    return httpx.Client(timeout=settings.http_timeout), True


def _select_personal_profile(profiles: list[dict[str, Any]]) -> dict[str, Any]:
    if not profiles:
        raise ValueError("Wise /v1/profiles returned no profiles.")
    for profile in profiles:
        if str(profile.get("type") or "").lower() == "personal":
            return profile
    return profiles[0]


def _extract_balance_amount(raw_balance: dict[str, Any]) -> float:
    total = raw_balance.get("totalAmount")
    amount = raw_balance.get("amount")
    if isinstance(total, dict) and total.get("value") is not None:
        return float(total["value"])
    if isinstance(amount, dict) and amount.get("value") is not None:
        return float(amount["value"])
    return 0.0


def fetch_fx_rates(
    currencies: set[str],
    client: httpx.Client,
) -> tuple[dict[str, float], list[str]]:
    """Fetch FX rates to BRL using AwesomeAPI with open.er-api.com fallback."""
    target_currencies = sorted(({c.upper() for c in currencies} | {"USD", "EUR"}) - {"BRL"})
    rates: dict[str, float] = {}
    warnings: list[str] = []

    if not target_currencies:
        return rates, warnings

    pairs_param = ",".join(f"{curr}-BRL" for curr in target_currencies)
    try:
        resp = client.get(f"{AWESOME_API_URL}/{pairs_param}")
        resp.raise_for_status()
        payload = resp.json()
        if isinstance(payload, dict):
            for curr in target_currencies:
                entry = payload.get(f"{curr}BRL")
                if isinstance(entry, dict) and entry.get("bid") is not None:
                    rates[f"{curr}-BRL"] = float(entry["bid"])
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"AwesomeAPI FX fetch failed ({exc}); attempting fallback.")

    missing = [curr for curr in target_currencies if f"{curr}-BRL" not in rates]
    if missing:
        try:
            fb_resp = client.get(ER_API_FALLBACK_URL)
            fb_resp.raise_for_status()
            fb_payload = fb_resp.json()
            fb_rates = fb_payload.get("rates") if isinstance(fb_payload, dict) else None
            if isinstance(fb_rates, dict):
                for curr in missing:
                    inverse = fb_rates.get(curr)
                    if inverse is not None and float(inverse) > 0:
                        rates[f"{curr}-BRL"] = 1.0 / float(inverse)
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"Fallback FX fetch failed ({exc}).")

    still_missing = [curr for curr in target_currencies if f"{curr}-BRL" not in rates]
    if still_missing:
        warnings.append(
            f"Missing FX rates for: {', '.join(f'{c}-BRL' for c in still_missing)}."
        )

    return rates, warnings


def _parse_activity_amount(activity: dict[str, Any]) -> tuple[float, str, str] | None:
    """Best-effort extraction of (amount, currency_code, tx_type) from a Wise activity."""
    raw_primary = activity.get("primaryAmount")
    raw_currency = None
    numeric: float | None = None

    if isinstance(raw_primary, dict):
        if raw_primary.get("value") is not None:
            numeric = float(raw_primary["value"])
        raw_currency = raw_primary.get("currency")
    elif isinstance(raw_primary, str):
        # Wise often formats primaryAmount as "<tag>123.45 USD</tag>" or "123.45 USD".
        import re

        cleaned = re.sub(r"<[^>]+>", "", raw_primary).replace(",", "").strip()
        match = re.search(r"([+-]?\d+(?:\.\d+)?)\s*([A-Z]{3})", cleaned)
        if match:
            numeric = float(match.group(1))
            raw_currency = match.group(2)

    if numeric is None or not raw_currency:
        return None

    currency = str(raw_currency).upper()
    tx_type = "CREDIT" if numeric >= 0 else "DEBIT"
    return (numeric, currency, tx_type)


def _sync_activities(
    conn: sqlite3.Connection,
    client: httpx.Client,
    settings: Settings,
    headers: dict[str, str],
    profile_id: int | str,
    account_id_by_currency: dict[str, int],
) -> tuple[int, int, list[str]]:
    tx_new = 0
    tx_updated = 0
    warnings: list[str] = []

    try:
        resp = client.get(
            f"{settings.wise_base_url}/v1/profiles/{profile_id}/activities",
            headers=headers,
            params={"size": 100},
        )
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"Wise activities request failed ({exc}); balances synced.")
        return 0, 0, warnings

    if resp.status_code == 403:
        warnings.append(
            "Wise statements/activities skipped (HTTP 403 - SCA required); "
            "balances synced successfully."
        )
        return 0, 0, warnings

    if resp.status_code >= 400:
        warnings.append(
            f"Wise statements/activities skipped (HTTP {resp.status_code}); "
            "balances synced successfully."
        )
        return 0, 0, warnings

    payload = resp.json()
    activities = payload.get("activities") if isinstance(payload, dict) else None
    if not isinstance(activities, list):
        return 0, 0, warnings

    for act in activities:
        if not isinstance(act, dict):
            continue
        parsed = _parse_activity_amount(act)
        if parsed is None:
            continue
        amount, currency, tx_type = parsed
        internal_account_id = account_id_by_currency.get(currency)
        if internal_account_id is None:
            continue

        resource = act.get("resource") or {}
        ext_id = str(act.get("id") or resource.get("id") or "")
        if not ext_id:
            continue

        created_on = str(act.get("createdOn") or utc_now_iso())[:10]
        title = act.get("title") or act.get("type") or "Wise activity"
        import re

        clean_title = re.sub(r"<[^>]+>", "", str(title)).strip()

        _, is_new = upsert_transaction(
            conn,
            {
                "external_id": ext_id,
                "account_id": internal_account_id,
                "source": "wise",
                "date": created_on,
                "description": clean_title,
                "description_raw": str(title),
                "amount": amount,
                "currency_code": currency,
                "tx_type": tx_type,
                "status": act.get("status"),
                "category_raw": act.get("type"),
                "raw_json": act,
            },
        )
        if is_new:
            tx_new += 1
        else:
            tx_updated += 1

    return tx_new, tx_updated, warnings


def validate_wise_credentials(
    settings: Settings,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Validate Wise token against /v1/profiles without writing to DB."""
    if not settings.wise_api_token:
        raise ValueError("Missing WISE_API_TOKEN.")

    http_client, should_close = _build_client(settings, client)
    try:
        headers = {"Authorization": f"Bearer {settings.wise_api_token}"}
        resp = http_client.get(f"{settings.wise_base_url}/v1/profiles", headers=headers)
        resp.raise_for_status()
        profile = _select_personal_profile(resp.json())
        return {
            "ok": True,
            "profile_id": profile.get("id"),
            "profile_type": profile.get("type"),
        }
    finally:
        if should_close:
            http_client.close()


def sync_wise(
    conn: sqlite3.Connection,
    settings: Settings,
    client: httpx.Client | None = None,
) -> SyncResult:
    """Sync multi-currency balances, optional activities, and FX rates from Wise."""
    log_id = start_sync_log(conn, "wise")
    accounts_synced = 0
    tx_new = 0
    tx_updated = 0
    warnings: list[str] = []

    if not settings.wise_api_token:
        msg = "Wise credentials missing (WISE_API_TOKEN)."
        finish_sync_log(conn, log_id, "error", 0, 0, 0, 0, msg)
        return SyncResult(source="wise", status="error", message=msg)

    http_client, should_close = _build_client(settings, client)
    try:
        headers = {"Authorization": f"Bearer {settings.wise_api_token}"}
        try:
            profiles_resp = http_client.get(
                f"{settings.wise_base_url}/v1/profiles",
                headers=headers,
            )
            profiles_resp.raise_for_status()
            profile = _select_personal_profile(profiles_resp.json())
            profile_id = profile["id"]

            balances_resp = http_client.get(
                f"{settings.wise_base_url}/v4/profiles/{profile_id}/balances",
                headers=headers,
                params={"types": "STANDARD,SAVINGS"},
            )
            balances_resp.raise_for_status()
            balances = balances_resp.json()
            if not isinstance(balances, list):
                raise ValueError("Unexpected Wise balances response format.")
        except Exception as exc:  # noqa: BLE001
            msg = f"Wise balance sync failed: {exc}"
            finish_sync_log(conn, log_id, "error", 0, 0, 0, 0, msg)
            return SyncResult(source="wise", status="error", message=msg)

        sync_ts = utc_now_iso()
        seen_currencies: set[str] = set()
        standard_account_by_currency: dict[str, int] = {}

        for raw_bal in balances:
            currency = str(raw_bal.get("currency") or "").upper()
            if not currency:
                continue
            b_type = str(raw_bal.get("type") or "STANDARD").upper()
            account_type = "SAVINGS" if b_type == "SAVINGS" else "MULTI_CURRENCY"
            balance_val = _extract_balance_amount(raw_bal)
            name = str(raw_bal.get("name") or f"Wise {currency}")

            internal_id = upsert_account(
                conn,
                {
                    "external_id": str(raw_bal["id"]),
                    "source": "wise",
                    "institution_name": "Wise",
                    "name": name,
                    "account_type": account_type,
                    "subtype": b_type,
                    "currency_code": currency,
                    "balance": balance_val,
                    "last_sync_at": sync_ts,
                    "raw_json": raw_bal,
                },
            )
            accounts_synced += 1
            seen_currencies.add(currency)
            if b_type == "STANDARD" or currency not in standard_account_by_currency:
                standard_account_by_currency[currency] = internal_id

        tx_new, tx_updated, activity_warnings = _sync_activities(
            conn,
            http_client,
            settings,
            headers,
            profile_id,
            standard_account_by_currency,
        )
        warnings.extend(activity_warnings)

        fx_rates, fx_warnings = fetch_fx_rates(seen_currencies, http_client)
        warnings.extend(fx_warnings)
        fetched_at = utc_now_iso()
        for pair, rate in fx_rates.items():
            upsert_fx_rate(conn, pair, rate, fetched_at=fetched_at)

        conn.commit()
        status = "partial" if warnings else "ok"
        message = (
            "; ".join(warnings)
            if warnings
            else f"Synced {accounts_synced} balance(s) and {len(fx_rates)} FX rate(s)."
        )
        finish_sync_log(
            conn,
            log_id,
            status,
            accounts_synced,
            0,
            tx_new,
            tx_updated,
            message,
        )
        return SyncResult(
            source="wise",
            status=status,
            accounts_synced=accounts_synced,
            investments_synced=0,
            transactions_new=tx_new,
            transactions_updated=tx_updated,
            message=message,
            warnings=warnings,
        )
    finally:
        if should_close:
            http_client.close()
