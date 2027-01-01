"""End-to-end QA tests: fresh empty install, partial connector configs, and full CRUD flows."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import fin_query
import sync_all
from app.api import create_app
from app.config import Settings
from app.db import get_connection, init_db, upsert_fx_rate
from app.sync_pluggy import SyncResult


def _make_empty_client(db_file: Path, settings: Settings | None = None) -> TestClient:
    cfg = settings or Settings(db_path=db_file)
    app = create_app(db_path=db_file, settings=cfg, mount_frontend=False)
    return TestClient(app)


def test_fresh_empty_db_api_and_fin_query_no_errors(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_file = tmp_path / "qa_empty.db"
    client = _make_empty_client(db_file)

    endpoints = [
        "/api/overview",
        "/api/accounts",
        "/api/cards",
        "/api/investments",
        "/api/investments?include_zero=true",
        "/api/transactions",
        "/api/transactions/export",
        "/api/rules",
        "/api/analytics?months=6",
        "/api/budgets",
        "/api/goals",
        "/api/sync/logs",
        "/api/alerts/status",
    ]
    for ep in endpoints:
        resp = client.get(ep)
        assert resp.status_code == 200, f"{ep} returned {resp.status_code}: {resp.text}"

    # Sync with no configured credentials skips cleanly (no error logs created).
    rs = client.post("/api/sync", json={"only": "all"})
    assert rs.status_code == 200
    assert rs.json()["status"] == "skipped"
    assert rs.json()["results"] == []

    # Every read subcommand of fin_query works cleanly in Markdown and JSON on empty DB.
    db_arg = str(db_file)
    read_cmds = [
        ["overview"],
        ["cards"],
        ["spending", "--top", "5"],
        ["search", "qualquer"],
        ["compare", "2026-11", "2026-12"],
        ["budgets"],
        ["goals"],
        ["sync-status"],
    ]
    for cmd in read_cmds:
        assert fin_query.main([*cmd, "--db-path", db_arg]) == 0, f"MD failed: {cmd}"
        capsys.readouterr()
        assert fin_query.main([*cmd, "--db-path", db_arg, "--json"]) == 0, f"JSON failed: {cmd}"
        payload = json.loads(capsys.readouterr().out)
        assert isinstance(payload, dict)


def test_sync_all_graceful_skip_partial_and_unconfigured(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_file = tmp_path / "sync_skip.db"

    # Case 1: Neither configured + --only all -> exit 0, graceful message
    empty_settings = Settings(db_path=db_file)
    with patch("sync_all.load_settings", return_value=empty_settings):
        assert sync_all.main(["--only", "all", "--no-alerts"]) == 0
        out = capsys.readouterr().out
        assert "pluggy" in out.lower() and "wise" in out.lower()
        assert "ignorado" in out.lower()

        # Explicit unconfigured single source -> exit 1
        assert sync_all.main(["--only", "wise", "--no-alerts"]) == 1
        assert "WISE_API_TOKEN" in capsys.readouterr().out
        assert sync_all.main(["--only", "pluggy", "--no-alerts"]) == 1
        assert "PLUGGY" in capsys.readouterr().out

        # Dry run with neither configured -> exit 0
        assert sync_all.main(["--dry-run"]) == 0
        capsys.readouterr()

    # Case 2: Only Wise configured + --only all -> Pluggy skipped, Wise runs
    wise_only = Settings(db_path=db_file, wise_api_token="fake-wise")
    fake_wise_res = SyncResult(source="wise", status="ok", accounts_synced=2)
    with (
        patch("sync_all.load_settings", return_value=wise_only),
        patch("sync_all.sync_wise", return_value=fake_wise_res) as mock_wise,
        patch("sync_all.sync_pluggy") as mock_pluggy,
    ):
        assert sync_all.main(["--only", "all", "--no-alerts"]) == 0
        mock_wise.assert_called_once()
        mock_pluggy.assert_not_called()
        out = capsys.readouterr().out
        assert "[wise] status=ok" in out
        assert "[pluggy] ignorado" in out

    # Case 3: Only Pluggy configured + --only all -> Wise skipped, Pluggy runs
    pluggy_only = Settings(
        db_path=db_file,
        pluggy_client_id="cid",
        pluggy_client_secret="csec",
        pluggy_items={"BANK_A": "uuid-a"},
    )
    fake_pluggy_res = SyncResult(source="pluggy", status="ok", accounts_synced=1)
    with (
        patch("sync_all.load_settings", return_value=pluggy_only),
        patch("sync_all.sync_pluggy", return_value=fake_pluggy_res) as mock_pluggy,
        patch("sync_all.sync_wise") as mock_wise,
    ):
        assert sync_all.main(["--only", "all", "--no-alerts"]) == 0
        mock_pluggy.assert_called_once()
        mock_wise.assert_not_called()
        out = capsys.readouterr().out
        assert "[pluggy] status=ok" in out
        assert "[wise] ignorado" in out


def test_full_interactive_crud_and_csv_lifecycles(tmp_path: Path) -> None:
    db_file = tmp_path / "qa_flow.db"
    conn = get_connection(db_file)
    init_db(conn)
    upsert_fx_rate(conn, "USD-BRL", 5.50)
    conn.commit()
    conn.close()

    client = _make_empty_client(db_file)

    # 1. Manual PayPal transactions (BRL + USD) reflect immediately in Extrato & Overview
    rm_brl = client.post(
        "/api/transactions/manual",
        json={
            "date": "2026-12-10",
            "description": "Cloud Server Mensal",
            "amount": 100.0,
            "tx_type": "DEBIT",
            "currency_code": "BRL",
            "account_name": "PayPal",
            "category": "Infraestrutura",
        },
    )
    assert rm_brl.status_code == 201
    manual_tx_id = rm_brl.json()["id"]

    rm_usd = client.post(
        "/api/transactions/manual",
        json={
            "date": "2026-12-12",
            "description": "Recebimento Freelance",
            "amount": 50.0,
            "tx_type": "CREDIT",
            "currency_code": "USD",
            "account_name": "PayPal",
            "category": "Renda Extra",
        },
    )
    assert rm_usd.status_code == 201

    ov = client.get("/api/overview?month=2026-12").json()
    # Income: 50 USD * 5.5 = 275.00; Expenses: 100.00 BRL
    assert ov["cashflow"]["income"] == 275.0
    assert ov["cashflow"]["expenses"] == 100.0

    # 2. Budget CRUD + recalculation after PATCH
    rb = client.post("/api/budgets", json={"category": "Infraestrutura", "monthly_limit": 120.0})
    assert rb.status_code == 201
    bid = rb.json()["id"]

    b_before = client.get("/api/budgets?month=2026-12").json()["items"][0]
    assert b_before["spent"] == 100.0
    assert b_before["pct_used"] == pytest.approx(83.3, abs=0.2)
    assert b_before["pace_status"] == "warning"

    rb_patch = client.patch(f"/api/budgets/{bid}", json={"monthly_limit": 80.0})
    assert rb_patch.status_code == 200
    b_after = client.get("/api/budgets?month=2026-12").json()["items"][0]
    assert b_after["pct_used"] == 125.0
    assert b_after["pace_status"] == "exceeded"

    assert client.delete(f"/api/budgets/{bid}").status_code == 200
    assert client.get("/api/budgets?month=2026-12").json()["items"] == []

    # 3. Goal CRUD + progress update
    rg = client.post(
        "/api/goals",
        json={
            "name": "Reserva Teste",
            "target_amount": 1000.0,
            "current_amount": 250.0,
            "target_date": "2027-12-31",
        },
    )
    assert rg.status_code == 201
    gid = rg.json()["id"]

    rg_upd = client.patch(f"/api/goals/{gid}", json={"current_amount": 1000.0, "status": "completed"})
    assert rg_upd.status_code == 200
    g_item = client.get("/api/goals").json()["items"][0]
    assert g_item["progress_pct"] == 100.0
    assert g_item["status"] == "completed"

    assert client.delete(f"/api/goals/{gid}").status_code == 200
    assert client.get("/api/goals").json()["items"] == []

    # 4. CSV import: preview -> import -> re-import dedup
    csv_sample = (
        "Date,Name,Gross,Currency,Transaction ID\n"
        "14/12/2026,Loja Exemplo Alpha,-75.00,BRL,QA-001\n"
        "15/12/2026,Transferencia Interna Teste,-30.00,BRL,QA-002\n"
    )
    prev1 = client.post(
        "/api/transactions/import-csv",
        json={"csv_content": csv_sample, "account_name": "PayPal", "preview": True},
    ).json()
    assert prev1["new_count"] == 2
    assert prev1["duplicate_count"] == 0

    imp1 = client.post(
        "/api/transactions/import-csv",
        json={"csv_content": csv_sample, "account_name": "PayPal", "preview": False},
    ).json()
    assert imp1["imported_count"] == 2

    prev2 = client.post(
        "/api/transactions/import-csv",
        json={"csv_content": csv_sample, "account_name": "PayPal", "preview": True},
    ).json()
    assert prev2["new_count"] == 0
    assert prev2["duplicate_count"] == 2

    imp2 = client.post(
        "/api/transactions/import-csv",
        json={"csv_content": csv_sample, "account_name": "PayPal", "preview": False},
    ).json()
    assert imp2["imported_count"] == 0
    assert imp2["duplicate_count"] == 2

    # 5. CSV export reflects filters & UTF-8 BOM
    exp = client.get("/api/transactions/export?month=2026-12&search=Alpha")
    assert exp.status_code == 200
    raw_text = exp.content.decode("utf-8-sig")
    assert raw_text.startswith("Data;Descrição;Instituição;Conta;")
    assert "Loja Exemplo Alpha" in raw_text
    assert "Cloud Server Mensal" not in raw_text

    # 6. Rules lifecycle: create -> edit -> pause -> reapply (no effect) -> activate -> reapply -> delete
    rr_create = client.post(
        "/api/rules",
        json={"category": "Compras QA", "pattern": r"\balpha\b", "priority": 20},
    )
    assert rr_create.status_code == 201
    rid = rr_create.json()["id"]

    assert client.patch(f"/api/rules/{rid}", json={"priority": 18, "is_active": False}).status_code == 200
    client.post("/api/rules/reapply")
    txs_paused = client.get("/api/transactions?search=Alpha").json()["items"]
    assert txs_paused[0]["category"] is None

    assert client.patch(f"/api/rules/{rid}", json={"is_active": True}).status_code == 200
    client.post("/api/rules/reapply")
    txs_active = client.get("/api/transactions?search=Alpha").json()["items"]
    assert txs_active[0]["category"] == "Compras QA"

    # Manual category on Cloud Server Mensal stays untouched
    manual_after = client.get("/api/transactions?search=Cloud").json()["items"][0]
    assert manual_after["id"] == manual_tx_id
    assert manual_after["category"] == "Infraestrutura"
    assert manual_after["category_manual"] is True

    assert client.delete(f"/api/rules/{rid}").status_code == 200
