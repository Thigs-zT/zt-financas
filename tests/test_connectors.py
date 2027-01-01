"""Unit tests for Pluggy and Wise connectors using mocked HTTP transport."""

from __future__ import annotations

import json

import httpx

from app.config import Settings
from app.db import get_connection, get_fx_rates, init_db
from app.sync_pluggy import sync_pluggy
from app.sync_wise import sync_wise


def _json_response(payload: object, status_code: int = 200) -> httpx.Response:
    return httpx.Response(
        status_code=status_code,
        headers={"content-type": "application/json"},
        content=json.dumps(payload).encode("utf-8"),
    )


def test_sync_pluggy_pagination_installments_investments_and_idempotency() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = dict(request.url.params)

        if path == "/auth" and request.method == "POST":
            return _json_response({"apiKey": "fake-api-key"})

        assert request.headers.get("X-API-KEY") == "fake-api-key"

        if path == "/items/item-1":
            return _json_response(
                {
                    "id": "item-1",
                    "status": "UPDATED",
                    "lastUpdatedAt": "2026-12-31T10:00:00Z",
                    "connector": {"name": "MeuPluggy"},
                }
            )

        if path == "/accounts":
            return _json_response(
                {
                    "totalPages": 1,
                    "results": [
                        {
                            "id": "acc-chk",
                            "type": "BANK",
                            "subtype": "CHECKING_ACCOUNT",
                            "name": "Conta Corrente",
                            "balance": 1500.0,
                            "currencyCode": "BRL",
                        },
                        {
                            "id": "acc-cc",
                            "type": "CREDIT",
                            "subtype": "CREDIT_CARD",
                            "name": "Cartão Black",
                            "balance": 850.0,
                            "currencyCode": "BRL",
                            "creditData": {
                                "creditLimit": 10000.0,
                                "availableCreditLimit": 9150.0,
                                "balanceCloseDate": "2027-01-05T00:00:00Z",
                                "balanceDueDate": "2027-01-12T00:00:00Z",
                            },
                        },
                    ],
                }
            )

        if path == "/v2/transactions" and params.get("accountId") == "acc-chk":
            assert "page" not in params
            assert "pageSize" not in params
            after = params.get("after")
            if after is None:
                return _json_response(
                    {
                        "next": "?accountId=acc-chk&after=cursor-page-2",
                        "results": [
                            {
                                "id": "tx-chk-1",
                                "date": "2026-12-10T12:00:00Z",
                                "description": "SALARIO",
                                "amount": 5000.0,
                                "type": "CREDIT",
                                "status": "POSTED",
                            }
                        ],
                    }
                )
            assert after == "cursor-page-2"
            return _json_response(
                {
                    "next": None,
                    "results": [
                        {
                            "id": "tx-chk-2",
                            "date": "2026-12-11T15:00:00Z",
                            "description": "PIX ENVIADO IFOOD",
                            "amount": -80.0,
                            "type": "DEBIT",
                            "status": "POSTED",
                        }
                    ],
                }
            )

        if path == "/v2/transactions" and params.get("accountId") == "acc-cc":
            assert "page" not in params
            assert "pageSize" not in params
            return _json_response(
                {
                    "next": None,
                    "results": [
                        {
                            # Pluggy reports CC purchases as positive DEBIT.
                            "id": "tx-cc-1",
                            "date": "2026-12-12T18:00:00Z",
                            "description": "LOJA TECH",
                            "amount": 250.0,
                            "type": "DEBIT",
                            "status": "POSTED",
                            "creditCardMetadata": {
                                "installmentNumber": 2,
                                "totalInstallments": 10,
                            },
                        },
                        {
                            # Pluggy reports CC bill payments/refunds as negative CREDIT.
                            "id": "tx-cc-2",
                            "date": "2026-12-15T09:00:00Z",
                            "description": "PAGAMENTO FATURA",
                            "amount": -500.0,
                            "type": "CREDIT",
                            "status": "POSTED",
                        },
                    ],
                }
            )

        if path == "/investments":
            return _json_response(
                {
                    "totalPages": 1,
                    "results": [
                        {
                            "id": "inv-1",
                            "name": "Cofrinho CDB Liquidez Diária",
                            "type": "FIXED_INCOME",
                            "subtype": "CDB",
                            "currencyCode": "BRL",
                            "balance": 3200.50,
                            "amountOriginal": 3000.00,
                            "fixedAnnualRate": 11.2,
                            "dueDate": "2028-12-31T00:00:00Z",
                            "institution": {"name": "Mock Bank"},
                        }
                    ],
                }
            )

        return _json_response({"error": f"Unhandled {path}"}, status_code=404)

    settings = Settings(
        pluggy_client_id="cid",
        pluggy_client_secret="csec",
        pluggy_items={"MOCK_BANK": "item-1"},
    )
    conn = get_connection(":memory:")
    init_db(conn)
    try:
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            res1 = sync_pluggy(conn, settings, client=client)
            res2 = sync_pluggy(conn, settings, client=client)

        assert res1.status == "ok"
        assert res1.accounts_synced == 2
        assert res1.investments_synced == 1
        assert res1.transactions_new == 4
        assert res1.transactions_updated == 0

        # Idempotent second run.
        assert res2.status == "ok"
        assert res2.transactions_new == 0
        assert res2.transactions_updated == 4

        cc_purchase = conn.execute(
            "SELECT amount, tx_type, installment_number, total_installments "
            "FROM transactions WHERE external_id = 'tx-cc-1'"
        ).fetchone()
        assert cc_purchase["amount"] == -250.0
        assert cc_purchase["tx_type"] == "DEBIT"
        assert cc_purchase["installment_number"] == 2
        assert cc_purchase["total_installments"] == 10

        cc_payment = conn.execute(
            "SELECT amount, tx_type FROM transactions WHERE external_id = 'tx-cc-2'"
        ).fetchone()
        assert cc_payment["amount"] == 500.0
        assert cc_payment["tx_type"] == "CREDIT"

        inv = conn.execute("SELECT name, balance, due_date FROM investments").fetchone()
        assert inv["name"] == "Cofrinho CDB Liquidez Diária"
        assert inv["balance"] == 3200.50
        assert inv["due_date"] == "2028-12-31"

        inst_names = {
            row["institution_name"]
            for row in conn.execute("SELECT institution_name FROM accounts").fetchall()
        }
        assert inst_names == {"Mock Bank"}
    finally:
        conn.close()


def test_sync_wise_handles_403_sca_and_fx_fallback() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)

        if url.endswith("/v1/profiles"):
            assert request.headers.get("Authorization") == "Bearer fake-wise-token"
            return _json_response(
                [
                    {"id": 111, "type": "business"},
                    {"id": 222, "type": "personal"},
                ]
            )

        if "/v4/profiles/222/balances" in url:
            return _json_response(
                [
                    {
                        "id": 9001,
                        "currency": "USD",
                        "type": "STANDARD",
                        "name": None,
                        "totalAmount": {"value": 100.0, "currency": "USD"},
                    },
                    {
                        "id": 9002,
                        "currency": "EUR",
                        "type": "SAVINGS",
                        "name": "Reserva Viagem",
                        "amount": {"value": 50.0, "currency": "EUR"},
                    },
                ]
            )

        if "/v1/profiles/222/activities" in url:
            return _json_response({"message": "SCA required"}, status_code=403)

        if "economia.awesomeapi.com.br" in url:
            return _json_response({"USDBRL": {"bid": "5.50"}})  # EUR missing -> triggers fallback

        if "open.er-api.com" in url:
            return _json_response({"rates": {"EUR": 0.16}})  # 1/0.16 = 6.25

        return _json_response({"error": f"Unhandled {url}"}, status_code=404)

    settings = Settings(wise_api_token="fake-wise-token")
    conn = get_connection(":memory:")
    init_db(conn)
    try:
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            res = sync_wise(conn, settings, client=client)

        assert res.status == "partial"
        assert res.accounts_synced == 2
        assert any("403" in w and "SCA" in w for w in res.warnings)

        fx = get_fx_rates(conn)
        assert abs(fx["USD-BRL"] - 5.50) < 1e-6
        assert abs(fx["EUR-BRL"] - 6.25) < 1e-6

        accounts = conn.execute(
            "SELECT external_id, account_type, name, balance, currency_code "
            "FROM accounts WHERE source = 'wise' ORDER BY external_id"
        ).fetchall()
        assert len(accounts) == 2
        assert accounts[0]["account_type"] == "MULTI_CURRENCY"
        assert accounts[0]["balance"] == 100.0
        assert accounts[1]["account_type"] == "SAVINGS"
        assert accounts[1]["name"] == "Reserva Viagem"

        log_row = conn.execute(
            "SELECT status, accounts_synced, message FROM sync_logs WHERE source = 'wise'"
        ).fetchone()
        assert log_row["status"] == "partial"
        assert log_row["accounts_synced"] == 2
        assert "403" in log_row["message"]
    finally:
        conn.close()
