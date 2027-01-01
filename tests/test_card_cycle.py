"""Tests for credit card billing cycle resolution, overrides, API, CLI, and alerts."""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import fin_query
from app.api import create_app
from app.card_cycle import resolve_card_cycle
from app.db import get_connection, init_db, upsert_account
from app.config import Settings
from app.telegram_alerts import evaluate_and_send_alerts
from app.tz import APP_TZ


def test_resolve_card_cycle_projection_manual_and_open_finance() -> None:
    # Case 1: Stale past Open Finance date on open balance -> projected to next cycle
    stale = {
        "balance": 89.0,
        "balance_close_date": None,
        "balance_due_date": "2026-12-15",
        "custom_close_day": None,
        "custom_due_day": None,
    }
    res = resolve_card_cycle(stale, today=date(2027, 1, 1))
    assert res["effective_due_date"] == "2027-01-15"
    assert res["raw_due_date"] == "2026-12-15"
    assert res["dates_source"] == "projected"
    assert res["due_date_estimated"] is True

    # Case 2: Manual override with short-month clamp (non-leap Feb 2027 & leap Feb 2028)
    manual = {
        "balance": 150.0,
        "balance_close_date": None,
        "balance_due_date": "2026-12-15",
        "custom_close_day": 31,
        "custom_due_day": 31,
    }
    res_feb27 = resolve_card_cycle(manual, today=date(2027, 2, 1))
    assert res_feb27["effective_close_date"] == "2027-02-28"
    assert res_feb27["effective_due_date"] == "2027-02-28"
    assert res_feb27["dates_source"] == "manual"
    assert res_feb27["due_date_estimated"] is False

    res_feb28 = resolve_card_cycle(manual, today=date(2028, 2, 1))
    assert res_feb28["effective_due_date"] == "2028-02-29"

    # Case 3: Valid future Open Finance date
    fresh = {
        "balance": 41.61,
        "balance_close_date": "2027-01-03",
        "balance_due_date": "2027-01-10",
        "custom_close_day": None,
        "custom_due_day": None,
    }
    res_of = resolve_card_cycle(fresh, today=date(2027, 1, 1))
    assert res_of["effective_due_date"] == "2027-01-10"
    assert res_of["dates_source"] == "open_finance"
    assert res_of["due_date_estimated"] is False


def test_upsert_account_preserves_custom_cycle_days() -> None:
    conn = get_connection(":memory:")
    try:
        init_db(conn)
        acc_id = upsert_account(
            conn,
            {
                "external_id": "card-1",
                "source": "pluggy",
                "institution_name": "PicPay",
                "name": "Platinum",
                "account_type": "CREDIT",
                "balance": 89.0,
                "balance_due_date": "2026-12-15",
            },
        )
        conn.execute(
            "UPDATE accounts SET custom_close_day = 8, custom_due_day = 15 WHERE id = ?",
            (acc_id,),
        )
        conn.commit()

        # Simulate subsequent Pluggy re-sync
        upsert_account(
            conn,
            {
                "external_id": "card-1",
                "source": "pluggy",
                "institution_name": "PicPay",
                "name": "Platinum",
                "account_type": "CREDIT",
                "balance": 120.0,
                "balance_due_date": "2026-12-15",
            },
        )
        conn.commit()
        row = conn.execute(
            "SELECT balance, custom_close_day, custom_due_day FROM accounts WHERE id = ?",
            (acc_id,),
        ).fetchone()
        assert row["balance"] == 120.0
        assert row["custom_close_day"] == 8
        assert row["custom_due_day"] == 15
    finally:
        conn.close()


def test_patch_card_dates_api_and_fin_query_output(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_file = tmp_path / "cycle.db"
    conn = get_connection(db_file)
    init_db(conn)
    bank_id = upsert_account(
        conn,
        {
            "external_id": "chk-1",
            "source": "pluggy",
            "institution_name": "Inter",
            "name": "Checking",
            "account_type": "BANK",
            "balance": 500.0,
        },
    )
    card_id = upsert_account(
        conn,
        {
            "external_id": "cc-1",
            "source": "pluggy",
            "institution_name": "PicPay",
            "name": "Platinum",
            "account_type": "CREDIT",
            "balance": 89.0,
            "credit_limit": 2000.0,
            "available_credit_limit": 1911.0,
            "balance_due_date": "2026-12-15",
        },
    )
    conn.commit()
    conn.close()

    client = TestClient(create_app(db_path=db_file, mount_frontend=False))

    # Validation errors
    assert client.patch(f"/api/cards/{bank_id}/dates", json={"due_day": 15}).status_code == 404
    assert client.patch(f"/api/cards/{card_id}/dates", json={"due_day": 0}).status_code == 422
    assert client.patch(f"/api/cards/{card_id}/dates", json={"close_day": 32}).status_code == 422

    # Initially projected (est.) in fin_query cards
    assert fin_query.main(["cards", "--db-path", str(db_file)]) == 0
    md_proj = capsys.readouterr().out
    assert "(est.)" in md_proj

    # Save manual override
    rp = client.patch(f"/api/cards/{card_id}/dates", json={"close_day": 7, "due_day": 14})
    assert rp.status_code == 200
    body = rp.json()
    assert body["custom_close_day"] == 7
    assert body["custom_due_day"] == 14
    assert body["dates_source"] == "manual"
    assert body["due_date_estimated"] is False

    # Clear back to automatic
    rc = client.patch(f"/api/cards/{card_id}/dates", json={"close_day": None, "due_day": None})
    assert rc.status_code == 200
    assert rc.json()["dates_source"] == "projected"
    assert rc.json()["due_date_estimated"] is True


def test_kura_uses_effective_card_dates() -> None:
    conn = get_connection(":memory:")
    init_db(conn)
    try:
        card_id = upsert_account(
            conn,
            {
                "external_id": "cc-kura",
                "source": "pluggy",
                "institution_name": "PicPay",
                "name": "Platinum",
                "account_type": "CREDIT",
                "balance": 89.0,
                "balance_due_date": "2026-12-15",  # stale -> projects to 2027-01-15
            },
        )
        # Override to close on day 12, due on day 15 -> test on 2027-01-12 triggers card_close + card_due_3d!
        conn.execute(
            "UPDATE accounts SET custom_close_day = 12, custom_due_day = 15 WHERE id = ?",
            (card_id,),
        )
        conn.commit()

        settings = Settings(
            alerts_enabled=True,
            telegram_bot_token="123:FAKE",
            telegram_chat_id="999",
        )
        captured: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(json.loads(request.content.decode("utf-8"))["text"])
            return httpx.Response(
                status_code=200,
                headers={"content-type": "application/json"},
                content=json.dumps({"ok": True, "result": {"message_id": len(captured)}}).encode("utf-8"),
            )

        now_close = datetime(2027, 1, 12, 10, 0, tzinfo=APP_TZ)
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            res = evaluate_and_send_alerts(conn, settings, now=now_close, client=client)

        assert f"card_close:{card_id}:2027-01-12" in res.sent
        assert f"card_due_3d:{card_id}:2027-01-15" in res.sent
    finally:
        conn.close()
