"""Unit tests for the Kura Telegram alert engine (mocked HTTP, zero real calls)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import httpx

from app.config import Settings
from app.db import (
    get_connection,
    init_db,
    upsert_account,
    upsert_transaction,
)
from app.telegram_alerts import (
    evaluate_and_send_alerts,
    send_test_alert,
)
from app.tz import APP_TZ


def _make_mock_telegram(captured: list[dict[str, object]]):
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        captured.append({"url": str(request.url), "payload": payload})
        return httpx.Response(
            status_code=200,
            headers={"content-type": "application/json"},
            content=json.dumps({"ok": True, "result": {"message_id": len(captured)}}).encode("utf-8"),
        )

    return handler


def test_all_six_triggers_and_deduplication() -> None:
    conn = get_connection(":memory:")
    init_db(conn)
    try:
        # Sunday 2027-01-03 20:00 BRT -> triggers weekly AND monthly (for 2026-12)!
        now_sun = datetime(2027, 1, 3, 20, 0, tzinfo=APP_TZ)

        acc_bank = upsert_account(
            conn,
            {
                "external_id": "a1",
                "source": "pluggy",
                "institution_name": "Inter",
                "name": "Conta Corrente",
                "account_type": "BANK",
                "currency_code": "BRL",
                "balance": 1200.0,
            },
        )
        upsert_account(
            conn,
            {
                "external_id": "c1",
                "source": "pluggy",
                "institution_name": "PicPay",
                "name": "Platinum",
                "account_type": "CREDIT",
                "currency_code": "BRL",
                "balance": 450.0,
                "balance_close_date": "2027-01-03",  # close TODAY
                "balance_due_date": "2027-01-06",  # due in 3 days
            },
        )
        upsert_account(
            conn,
            {
                "external_id": "c2",
                "source": "pluggy",
                "institution_name": "Inter",
                "name": "Gold",
                "account_type": "CREDIT",
                "currency_code": "BRL",
                "balance": 120.0,
                "balance_due_date": "2027-01-03",  # due TODAY
            },
        )

        # Previous month tx so monthly_summary:2026-12 triggers.
        upsert_transaction(
            conn,
            {
                "external_id": "prev-1",
                "account_id": acc_bank,
                "source": "pluggy",
                "date": "2026-12-15",
                "description": "SALARIO",
                "amount": 3000.0,
                "tx_type": "CREDIT",
                "category": "Salário",
            },
        )
        # Recent high spend with HTML chars to verify escaping.
        upsert_transaction(
            conn,
            {
                "external_id": "hs-1",
                "account_id": acc_bank,
                "source": "pluggy",
                "date": "2027-01-02",
                "description": "LOJA <TESTE> & CIA",
                "amount": -380.0,
                "tx_type": "DEBIT",
                "category": "Mercado",
            },
        )
        # Old high spend (> 3 days ago) MUST NOT trigger!
        upsert_transaction(
            conn,
            {
                "external_id": "old-hs",
                "account_id": acc_bank,
                "source": "pluggy",
                "date": "2026-12-20",
                "description": "COMPRA ANTIGA",
                "amount": -900.0,
                "tx_type": "DEBIT",
                "category": "Hardware & Tech",
            },
        )
        # Duplicate charge (2 identical debits same day/account/amount/desc).
        for i in (1, 2):
            upsert_transaction(
                conn,
                {
                    "external_id": f"dup-{i}",
                    "account_id": acc_bank,
                    "source": "pluggy",
                    "date": "2027-01-03",
                    "description": "CAFETERIA DUPLA",
                    "amount": -22.50,
                    "tx_type": "DEBIT",
                    "category": "Delivery",
                },
            )

        # Budgets: Mercado = 380/400 (95% -> 80% alert), Delivery = 45/40 (112.5% -> 100% alert).
        conn.execute(
            "INSERT INTO budgets (category, monthly_limit, currency_code, is_active) VALUES ('Mercado', 400.0, 'BRL', 1)"
        )
        conn.execute(
            "INSERT INTO budgets (category, monthly_limit, currency_code, is_active) VALUES ('Delivery', 40.0, 'BRL', 1)"
        )
        # Sync error log for pluggy
        conn.execute(
            "INSERT INTO sync_logs (started_at, source, status, message) VALUES (?, 'pluggy', 'error', 'Timeout upstream')",
            (now_sun.isoformat(),),
        )
        conn.commit()

        settings = Settings(
            alerts_enabled=True,
            telegram_bot_token="123456:FAKE-TOKEN",
            telegram_chat_id="999999",
            app_public_url="https://financas.example.com",
            alert_high_spend_brl=250.0,
            pluggy_key_expires_at="2027-01-10",  # 7 days remaining -> '7d' bucket
        )

        captured: list[dict[str, object]] = []
        with httpx.Client(transport=httpx.MockTransport(_make_mock_telegram(captured))) as client:
            res1 = evaluate_and_send_alerts(conn, settings, now=now_sun, client=client)
            # Re-run immediately: everything must be deduplicated!
            res2 = evaluate_and_send_alerts(conn, settings, now=now_sun, client=client)
            # Re-run 6h later: sync_error is still within 12h cooldown -> still 0 sent!
            res3 = evaluate_and_send_alerts(
                conn, settings, now=now_sun + timedelta(hours=6), client=client
            )
            # Re-run 13h later: sync_error cooldown expired -> sends 1 sync_error alert.
            res4 = evaluate_and_send_alerts(
                conn, settings, now=now_sun + timedelta(hours=13), client=client
            )

        assert res1.enabled is True
        assert res1.errors == []
        # Expected keys:
        # high_spend(1) + dup_charge(1) + card_close(1) + card_due_3d(1) + card_due_0d(1)
        # + budget_80(1) + budget_100(1) + weekly(1) + monthly(1) + sync_error(1) + pluggy_expiry(1) = 11
        assert len(res1.sent) == 11, f"Sent: {res1.sent}"
        assert any(k.startswith("high_spend:") for k in res1.sent)
        assert any(k.startswith("dup_charge:") for k in res1.sent)
        assert any(k.startswith("card_close:") for k in res1.sent)
        assert any(k.startswith("card_due_3d:") for k in res1.sent)
        assert any(k.startswith("card_due_0d:") for k in res1.sent)
        assert any(k.startswith("budget_80:") for k in res1.sent)
        assert any(k.startswith("budget_100:") for k in res1.sent)
        assert any(k.startswith("weekly_summary:") for k in res1.sent)
        assert any(k.startswith("monthly_summary:2026-12") for k in res1.sent)
        assert any(k.startswith("sync_error:pluggy:") for k in res1.sent)
        assert any(k.endswith(":7d") for k in res1.sent)

        # HTML escaping & inline button present on public URL
        hs_msg = next(c["payload"] for c in captured if "LOJA &lt;TESTE&gt; &amp; CIA" in str(c["payload"]["text"]))
        assert hs_msg["parse_mode"] == "HTML"
        assert hs_msg["reply_markup"]["inline_keyboard"][0][0]["url"] == "https://financas.example.com"

        # Deduplication assertions
        assert res2.sent == []
        assert res3.sent == []
        assert len(res4.sent) == 1
        assert res4.sent[0].startswith("sync_error:pluggy:")
    finally:
        conn.close()


def test_send_test_alert_omits_localhost_button_and_records_history() -> None:
    conn = get_connection(":memory:")
    init_db(conn)
    try:
        settings = Settings(
            alerts_enabled=True,
            telegram_bot_token="123456:FAKE-TOKEN",
            telegram_chat_id="999999",
            app_public_url="http://127.0.0.1:8090",
        )
        captured: list[dict[str, object]] = []
        with httpx.Client(transport=httpx.MockTransport(_make_mock_telegram(captured))) as client:
            res = send_test_alert(conn, settings, client=client)

        assert res["ok"] is True
        assert res["status_code"] == 200
        assert "reply_markup" not in captured[0]["payload"]
        count = conn.execute("SELECT COUNT(*) FROM alert_history WHERE alert_type = 'test'").fetchone()[0]
        assert count == 1
    finally:
        conn.close()
