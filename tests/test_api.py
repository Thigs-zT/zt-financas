"""API integration tests for zT Finanças Phase 3 FastAPI backend."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api import create_app
from app.config import Settings
from app.db import (
    get_connection,
    init_db,
    upsert_account,
    upsert_fx_rate,
    upsert_investment,
    upsert_transaction,
)


@pytest.fixture()
def api_client(tmp_path: Path):
    db_file = tmp_path / "api_test.db"
    conn = get_connection(db_file)
    init_db(conn)
    upsert_fx_rate(conn, "USD-BRL", 5.50)

    acc_bank = upsert_account(
        conn,
        {
            "external_id": "b1",
            "source": "pluggy",
            "institution_name": "Bank Alpha",
            "name": "Checking",
            "account_type": "BANK",
            "currency_code": "BRL",
            "balance": 1000.0,
        },
    )
    acc_bank_2 = upsert_account(
        conn,
        {
            "external_id": "b2",
            "source": "pluggy",
            "institution_name": "Bank Beta",
            "name": "Digital",
            "account_type": "BANK",
            "currency_code": "BRL",
            "balance": 500.0,
        },
    )
    acc_card = upsert_account(
        conn,
        {
            "external_id": "c1",
            "source": "pluggy",
            "institution_name": "Bank Alpha",
            "name": "Gold Card",
            "account_type": "CREDIT",
            "currency_code": "BRL",
            "balance": 300.0,
            "credit_limit": 1000.0,
            "available_credit_limit": 700.0,
            "balance_due_date": "2027-01-10",
        },
    )
    upsert_account(
        conn,
        {
            "external_id": "w1",
            "source": "wise",
            "institution_name": "Wise",
            "name": "Wise USD",
            "account_type": "MULTI_CURRENCY",
            "currency_code": "USD",
            "balance": 20.0,  # BRL 110.00
        },
    )

    upsert_investment(
        conn,
        {
            "external_id": "i1",
            "source": "pluggy",
            "institution_name": "Bank Alpha",
            "name": "Cofrinho Ativo",
            "investment_type": "FIXED_INCOME",
            "subtype": "CDB",
            "balance": 400.0,
        },
    )
    upsert_investment(
        conn,
        {
            "external_id": "i2",
            "source": "pluggy",
            "institution_name": "Picpay",
            "name": "Cofrinho Zerado",
            "investment_type": "FIXED_INCOME",
            "subtype": "CDB",
            "balance": 0.0,
            "annual_rate": 0.0,
        },
    )

    # Income + expense + internal transfer pair
    upsert_transaction(
        conn,
        {
            "external_id": "t1",
            "account_id": acc_bank,
            "source": "pluggy",
            "date": "2026-12-05",
            "description": "SALARIO",
            "amount": 2000.0,
            "currency_code": "BRL",
            "tx_type": "CREDIT",
            "category": "Salário",
        },
    )
    upsert_transaction(
        conn,
        {
            "external_id": "t2",
            "account_id": acc_bank,
            "source": "pluggy",
            "date": "2026-12-10",
            "description": "PIX SAIDA INTERNA",
            "amount": -250.0,
            "currency_code": "BRL",
            "tx_type": "DEBIT",
            "is_internal_transfer": 1,
        },
    )
    upsert_transaction(
        conn,
        {
            "external_id": "t3",
            "account_id": acc_bank_2,
            "source": "pluggy",
            "date": "2026-12-10",
            "description": "PIX ENTRADA INTERNA",
            "amount": 250.0,
            "currency_code": "BRL",
            "tx_type": "CREDIT",
            "is_internal_transfer": 1,
        },
    )
    # Recurring Netflix across Nov & Dec
    upsert_transaction(
        conn,
        {
            "external_id": "t4",
            "account_id": acc_card,
            "source": "pluggy",
            "date": "2026-11-12",
            "description": "NETFLIX.COM",
            "amount": -39.90,
            "currency_code": "BRL",
            "tx_type": "DEBIT",
            "category": "Assinaturas",
        },
    )
    upsert_transaction(
        conn,
        {
            "external_id": "t5",
            "account_id": acc_card,
            "source": "pluggy",
            "date": "2026-12-12",
            "description": "NETFLIX.COM",
            "amount": -39.90,
            "currency_code": "BRL",
            "tx_type": "DEBIT",
            "category": "Assinaturas",
        },
    )
    # Ongoing installment (2/5 -> projects 3 months) + completed installment (3/3 -> 0)
    upsert_transaction(
        conn,
        {
            "external_id": "t6",
            "account_id": acc_card,
            "source": "pluggy",
            "date": "2026-11-15",
            "description": "LOJA TECH PARC01/05",
            "amount": -100.0,
            "currency_code": "BRL",
            "tx_type": "DEBIT",
            "installment_number": 1,
            "total_installments": 5,
        },
    )
    upsert_transaction(
        conn,
        {
            "external_id": "t7",
            "account_id": acc_card,
            "source": "pluggy",
            "date": "2026-12-15",
            "description": "LOJA TECH PARC02/05",
            "amount": -100.0,
            "currency_code": "BRL",
            "tx_type": "DEBIT",
            "installment_number": 2,
            "total_installments": 5,
        },
    )
    upsert_transaction(
        conn,
        {
            "external_id": "t8",
            "account_id": acc_card,
            "source": "pluggy",
            "date": "2026-12-16",
            "description": "COMPRA ENCERRADA PARC03/03",
            "amount": -50.0,
            "currency_code": "BRL",
            "tx_type": "DEBIT",
            "installment_number": 3,
            "total_installments": 3,
        },
    )
    # Completed plan with 1-cent rounding difference (1/2 = 5.63, 2/2 = 5.62) must NOT project
    upsert_transaction(
        conn,
        {
            "external_id": "t8b",
            "account_id": acc_card,
            "source": "pluggy",
            "date": "2026-10-28",
            "description": "PAG STEAM",
            "amount": -5.63,
            "currency_code": "BRL",
            "tx_type": "DEBIT",
            "installment_number": 1,
            "total_installments": 2,
        },
    )
    upsert_transaction(
        conn,
        {
            "external_id": "t8c",
            "account_id": acc_card,
            "source": "pluggy",
            "date": "2026-11-29",
            "description": "PAG STEAM",
            "amount": -5.62,
            "currency_code": "BRL",
            "tx_type": "DEBIT",
            "installment_number": 2,
            "total_installments": 2,
        },
    )
    # Uncategorized tx
    upsert_transaction(
        conn,
        {
            "external_id": "t9",
            "account_id": acc_bank_2,
            "source": "pluggy",
            "date": "2026-12-18",
            "description": "LOJA ZETA MYSTERY",
            "amount": -60.0,
            "currency_code": "BRL",
            "tx_type": "DEBIT",
        },
    )
    conn.commit()
    conn.close()

    settings = Settings(
        db_path=db_file,
        pluggy_client_id="SUPER-SECRET-CLIENT-ID",
        pluggy_client_secret="SUPER-SECRET-VALUE",
        pluggy_key_expires_at="2027-06-30",
        wise_api_token="SUPER-SECRET-WISE-TOKEN",
    )
    app = create_app(db_path=db_file, settings=settings, mount_frontend=False)
    return TestClient(app)


def test_overview_math_and_no_secret_leak(api_client: TestClient) -> None:
    resp = api_client.get("/api/overview?month=2026-12")
    assert resp.status_code == 200
    body = resp.json()
    raw = resp.text
    assert "SUPER-SECRET-CLIENT-ID" not in raw
    assert "SUPER-SECRET-VALUE" not in raw
    assert "SUPER-SECRET-WISE-TOKEN" not in raw

    totals = body["totals"]
    # Liquid 1000 + 500 = 1500, Inv 400 (0 ignored), Wise 20*5.5 = 110, Credit 300
    assert totals["saldo_livre_brl"] == 1500.0
    assert totals["cofrinhos_brl"] == 400.0
    assert totals["wise_brl"] == 110.0
    assert totals["faturas_abertas_brl"] == 300.0
    assert totals["patrimonio_liquido_brl"] == 1710.0

    # Cashflow excludes internal transfers (±250)
    cf = body["cashflow"]
    assert cf["income"] == 2000.0
    assert cf["expenses"] == 249.90  # 39.90 + 100 + 50 + 60
    assert cf["net"] == 1750.10


def test_cards_projection_ignores_completed_plans(api_client: TestClient) -> None:
    resp = api_client.get("/api/cards?projection_months=6")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["active_installments"]) == 1
    inst = data["active_installments"][0]
    assert inst["current_installment"] == 2
    assert inst["total_installments"] == 5
    assert inst["remaining_installments"] == 3
    assert inst["remaining_total"] == 300.0
    proj_totals = [p["total"] for p in data["projection"]]
    assert proj_totals == [100.0, 100.0, 100.0, 0.0, 0.0, 0.0]


def test_investments_include_zero_toggle(api_client: TestClient) -> None:
    r_hidden = api_client.get("/api/investments?include_zero=false")
    assert r_hidden.status_code == 200
    d_hidden = r_hidden.json()
    assert d_hidden["active_count"] == 1
    assert d_hidden["hidden_zero_count"] == 1
    assert d_hidden["total_brl"] == 400.0

    r_all = api_client.get("/api/investments?include_zero=true")
    assert r_all.status_code == 200
    d_all = r_all.json()
    assert len(d_all["groups"]) == 2
    assert d_all["total_count"] == 2
    picpay_group = next(g for g in d_all["groups"] if g["institution_name"] == "PicPay")
    assert picpay_group["items"][0]["annual_rate"] is None


def test_transactions_filter_patch_manual_and_csv_import(api_client: TestClient) -> None:
    # Filter uncategorized only
    r = api_client.get("/api/transactions?uncategorized_only=true")
    assert r.status_code == 200
    items = r.json()["items"]
    assert any(i["description"] == "LOJA ZETA MYSTERY" for i in items)

    # Exclude transfers
    r_notx = api_client.get("/api/transactions?include_transfers=false&month=2026-12")
    assert r_notx.status_code == 200
    assert all(not i["is_internal_transfer"] for i in r_notx.json()["items"])

    # Patch category -> marks category_manual = True
    tx_id = next(i["id"] for i in items if i["description"] == "LOJA ZETA MYSTERY")
    rp = api_client.patch(
        f"/api/transactions/{tx_id}",
        json={"category": "Presentes", "tags": ["natal"], "description": "Loja Zeta Editada"},
    )
    assert rp.status_code == 200
    patched = rp.json()
    assert patched["category"] == "Presentes"
    assert patched["category_manual"] is True
    assert patched["tags"] == ["natal"]

    # Manual PayPal transaction creates manual account automatically
    rm = api_client.post(
        "/api/transactions/manual",
        json={
            "date": "2026-12-20",
            "description": "Curso Online",
            "amount": 120.0,
            "tx_type": "DEBIT",
            "currency_code": "BRL",
            "account_name": "PayPal",
            "category": "Educação",
        },
    )
    assert rm.status_code == 201
    assert rm.json()["amount"] == -120.0
    assert rm.json()["institution_name"] == "PayPal"

    # CSV preview + import + dedup
    csv_text = (
        "Date,Name,Gross,Currency,Transaction ID\n"
        "21/12/2026,Spotify PayPal,-21.90,BRL,PP-900\n"
        "22/12/2026,Steam Wallet,-50.00,BRL,PP-901\n"
    )
    r_prev = api_client.post(
        "/api/transactions/import-csv",
        json={"csv_content": csv_text, "account_name": "PayPal", "preview": True},
    )
    assert r_prev.status_code == 200
    assert r_prev.json()["new_count"] == 2
    assert r_prev.json()["duplicate_count"] == 0

    r_imp1 = api_client.post(
        "/api/transactions/import-csv",
        json={"csv_content": csv_text, "account_name": "PayPal", "preview": False},
    )
    assert r_imp1.status_code == 200
    assert r_imp1.json()["imported_count"] == 2

    r_imp2 = api_client.post(
        "/api/transactions/import-csv",
        json={"csv_content": csv_text, "account_name": "PayPal", "preview": False},
    )
    assert r_imp2.status_code == 200
    assert r_imp2.json()["imported_count"] == 0
    assert r_imp2.json()["duplicate_count"] == 2


def test_rules_crud_reapply_analytics_budgets_goals_and_sync_logs(api_client: TestClient) -> None:
    # Invalid regex rejected
    bad = api_client.post("/api/rules", json={"pattern": "[unclosed", "category": "Teste", "priority": 10})
    assert bad.status_code == 422

    # Valid rule CRUD
    rc = api_client.post("/api/rules", json={"pattern": r"\bmystery\b", "category": "Outros", "priority": 5})
    assert rc.status_code == 201
    rule_id = rc.json()["id"]

    ru = api_client.patch(f"/api/rules/{rule_id}", json={"priority": 4})
    assert ru.status_code == 200
    assert ru.json()["priority"] == 4

    rr = api_client.post("/api/rules/reapply")
    assert rr.status_code == 200
    assert "updated_count" in rr.json()
    assert "internal_movements_marked" in rr.json()

    rd = api_client.delete(f"/api/rules/{rule_id}")
    assert rd.status_code == 200

    # Analytics & recurring detection (Netflix in Nov + Dec) + ignore/restore
    ra = api_client.get("/api/analytics?months=6&month=2026-12")
    assert ra.status_code == 200
    adata = ra.json()
    assert len(adata["monthly_series"]) == 6
    netflix_item = next(r for r in adata["recurring_expenses"] if "NETFLIX" in r["merchant"].upper())
    assert len(adata["daily_heatmap"]) == 31

    rig = api_client.post(
        "/api/analytics/recurring/ignore",
        json={"pattern_key": netflix_item["pattern_key"], "label": netflix_item["merchant"]},
    )
    assert rig.status_code == 201
    ra2 = api_client.get("/api/analytics?months=6&month=2026-12").json()
    assert ra2["ignored_recurring_count"] == 1
    assert not any("NETFLIX" in r["merchant"].upper() for r in ra2["recurring_expenses"])
    rres = api_client.delete(f"/api/analytics/recurring/ignore/{netflix_item['pattern_key']}")
    assert rres.status_code == 200

    # Extrato CSV export respects filters
    rexp = api_client.get("/api/transactions/export?month=2026-12&include_transfers=false")
    assert rexp.status_code == 200
    assert "text/csv" in rexp.headers["content-type"]
    assert "NETFLIX" in rexp.text

    # Alerts status never leaks secrets
    ralert = api_client.get("/api/alerts/status")
    assert ralert.status_code == 200
    assert "SUPER-SECRET" not in ralert.text
    assert ralert.json()["configured"] is False

    # Budgets CRUD
    rb = api_client.post("/api/budgets", json={"category": "Assinaturas", "monthly_limit": 50.0})
    assert rb.status_code == 201
    bid = rb.json()["id"]
    rb_list = api_client.get("/api/budgets?month=2026-12").json()["items"]
    assert any(b["category"] == "Assinaturas" and b["spent"] == 39.90 for b in rb_list)
    assert api_client.delete(f"/api/budgets/{bid}").status_code == 200

    # Goals CRUD with linked investment filter
    rg = api_client.post(
        "/api/goals",
        json={
            "name": "Reserva",
            "target_amount": 1000.0,
            "current_amount": 100.0,
            "linked_investment_filter": "Ativo",
        },
    )
    assert rg.status_code == 201
    gid = rg.json()["id"]
    g_list = api_client.get("/api/goals").json()["items"]
    goal = next(g for g in g_list if g["id"] == gid)
    assert goal["linked_amount"] == 400.0
    assert goal["effective_current_amount"] == 500.0
    assert goal["progress_pct"] == 50.0
    assert api_client.delete(f"/api/goals/{gid}").status_code == 200

    # Sync logs never expose secrets
    rl = api_client.get("/api/sync/logs")
    assert rl.status_code == 200
    assert rl.json()["pluggy_key_expiry"]["expires_at"] == "2027-06-30"
    assert "SUPER-SECRET" not in rl.text
