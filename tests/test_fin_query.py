"""Unit and integration tests for fin_query.py CLI tool."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

import fin_query
from app.db import (
    finish_sync_log,
    get_connection,
    init_db,
    start_sync_log,
    upsert_account,
    upsert_fx_rate,
    upsert_investment,
    upsert_transaction,
)


@pytest.fixture()
def seeded_db(tmp_path: Path) -> Path:
    db_file = tmp_path / "cli_test.db"
    conn = get_connection(db_file)
    init_db(conn)
    upsert_fx_rate(conn, "USD-BRL", 5.50)

    acc_bank = upsert_account(
        conn,
        {
            "external_id": "chk-1",
            "source": "pluggy",
            "institution_name": "Inter",
            "name": "Conta Corrente",
            "account_type": "BANK",
            "currency_code": "BRL",
            "balance": 1000.0,
        },
    )
    acc_card = upsert_account(
        conn,
        {
            "external_id": "cc-1",
            "source": "pluggy",
            "institution_name": "PicPay",
            "name": "Platinum",
            "account_type": "CREDIT",
            "currency_code": "BRL",
            "balance": 200.0,
            "credit_limit": 2000.0,
            "available_credit_limit": 1800.0,
            "balance_due_date": "2027-01-15",
        },
    )
    upsert_account(
        conn,
        {
            "external_id": "w-usd",
            "source": "wise",
            "institution_name": "Wise",
            "name": "Wise USD",
            "account_type": "MULTI_CURRENCY",
            "currency_code": "USD",
            "balance": 10.0,  # BRL 55.00
        },
    )
    upsert_investment(
        conn,
        {
            "external_id": "inv-1",
            "source": "pluggy",
            "institution_name": "Inter",
            "name": "Cofrinho Reserva",
            "investment_type": "FIXED_INCOME",
            "subtype": "CDB",
            "balance": 500.0,
        },
    )

    # November txs
    upsert_transaction(
        conn,
        {
            "external_id": "t-nov-inc",
            "account_id": acc_bank,
            "source": "pluggy",
            "date": "2026-11-05",
            "description": "SALARIO NOV",
            "amount": 3000.0,
            "tx_type": "CREDIT",
            "category": "Salário",
        },
    )
    upsert_transaction(
        conn,
        {
            "external_id": "t-nov-exp",
            "account_id": acc_card,
            "source": "pluggy",
            "date": "2026-11-12",
            "description": "IFOOD *PIZZA",
            "amount": -80.0,
            "tx_type": "DEBIT",
            "category": "Delivery",
        },
    )
    # December txs + internal move (must be excluded from spending/compare)
    upsert_transaction(
        conn,
        {
            "external_id": "t-dec-inc",
            "account_id": acc_bank,
            "source": "pluggy",
            "date": "2026-12-05",
            "description": "SALARIO DEZ",
            "amount": 3200.0,
            "tx_type": "CREDIT",
            "category": "Salário",
        },
    )
    upsert_transaction(
        conn,
        {
            "external_id": "t-dec-exp",
            "account_id": acc_card,
            "source": "pluggy",
            "date": "2026-12-10",
            "description": "NUUVEM GAMES",
            "amount": -120.0,
            "tx_type": "DEBIT",
        },
    )
    upsert_transaction(
        conn,
        {
            "external_id": "t-dec-manual",
            "account_id": acc_card,
            "source": "pluggy",
            "date": "2026-12-11",
            "description": "GREENMANGAMING STORE",
            "amount": -90.0,
            "tx_type": "DEBIT",
            "category": "Lazer Manual",
            "category_manual": 1,
        },
    )
    upsert_transaction(
        conn,
        {
            "external_id": "t-dec-int",
            "account_id": acc_bank,
            "source": "pluggy",
            "date": "2026-12-15",
            "description": "Aplicação - CDB",
            "amount": -400.0,
            "tx_type": "DEBIT",
            "category": "Investimento",
            "is_internal_transfer": 1,
        },
    )
    upsert_transaction(
        conn,
        {
            "external_id": "t-dec-inst",
            "account_id": acc_card,
            "source": "pluggy",
            "date": "2026-12-20",
            "description": "LOJA TECH PARC01/04",
            "amount": -100.0,
            "tx_type": "DEBIT",
            "installment_number": 1,
            "total_installments": 4,
        },
    )

    conn.execute(
        "INSERT INTO budgets (category, monthly_limit, currency_code, is_active) VALUES ('Delivery', 200.0, 'BRL', 1)"
    )
    conn.execute(
        "INSERT INTO goals (name, target_amount, current_amount, target_date, linked_investment_filter, status) "
        "VALUES ('Reserva', 1000.0, 0.0, '2027-12-31', 'Reserva', 'active')"
    )
    lid = start_sync_log(conn, "pluggy")
    finish_sync_log(conn, lid, "ok", 2, 1, 7, 0, "Synced cleanly.")
    conn.commit()
    conn.close()
    return db_file


def test_read_subcommands_markdown_and_json(seeded_db: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = str(seeded_db)

    # overview (--json before subcommand)
    assert fin_query.main(["--json", "--db-path", db, "overview", "--month", "2026-12"]) == 0
    ov = json.loads(capsys.readouterr().out)
    assert ov["totals"]["patrimonio_liquido_brl"] == 1355.0  # 1000 + 500 + 55 - 200
    assert ov["cashflow"]["expenses"] == 310.0  # 120 + 90 + 100 (CDB -400 excluded)

    # overview markdown
    assert fin_query.main(["overview", "--db-path", db, "--month", "2026-12"]) == 0
    ov_md = capsys.readouterr().out
    assert "R$ 1.355,00" in ov_md
    assert "PicPay" in ov_md

    # cards (--json after subcommand)
    assert fin_query.main(["cards", "--db-path", db, "--json"]) == 0
    cards = json.loads(capsys.readouterr().out)
    assert len(cards["active_installments"]) == 1
    assert cards["active_installments"][0]["remaining_installments"] == 3

    # spending
    assert fin_query.main(["spending", "--month", "2026-12", "--top", "5", "--db-path", db, "--json"]) == 0
    sp = json.loads(capsys.readouterr().out)
    assert sp["total_expenses_brl"] == 310.0

    # search
    assert fin_query.main(["search", "NUUVEM", "--db-path", db, "--json"]) == 0
    sr = json.loads(capsys.readouterr().out)
    assert sr["total_matches"] == 1
    assert "NUUVEM GAMES" in sr["items"][0]["description"]

    # compare
    assert fin_query.main(["compare", "2026-11", "2026-12", "--db-path", db, "--json"]) == 0
    cmp_data = json.loads(capsys.readouterr().out)
    assert cmp_data["totals"]["expenses"]["a"] == 80.0
    assert cmp_data["totals"]["expenses"]["b"] == 310.0
    assert cmp_data["totals"]["expenses"]["delta_brl"] == 230.0

    # budgets
    assert fin_query.main(["budgets", "--month", "2026-11", "--db-path", db, "--json"]) == 0
    bud = json.loads(capsys.readouterr().out)
    assert bud["items"][0]["spent"] == 80.0

    # goals
    assert fin_query.main(["goals", "--db-path", db, "--json"]) == 0
    gl = json.loads(capsys.readouterr().out)
    assert gl["items"][0]["effective_current_amount"] == 500.0
    assert gl["items"][0]["progress_pct"] == 50.0

    # sync-status
    assert fin_query.main(["sync-status", "--db-path", db, "--json"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert len(st["items"]) == 1
    assert st["items"][0]["source"] == "pluggy"


def test_write_subcommands_and_mocked_sync(seeded_db: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = str(seeded_db)

    # add-tx with negative float amount
    assert (
        fin_query.main(
            [
                "add-tx",
                "--db-path",
                db,
                "--account",
                "PayPal",
                "--amount",
                "-45.00",
                "--description",
                "Spotify",
                "--category",
                "Assinaturas",
                "--date",
                "2026-12-28",
                "--json",
            ]
        )
        == 0
    )
    created = json.loads(capsys.readouterr().out)
    assert created["account_name"] == "PayPal"
    assert created["amount"] == -45.0
    assert created["tx_type"] == "DEBIT"
    assert created["category_manual"] is True

    # add-rule --reapply categorizes NUUVEM but respects manual category on GREENMANGAMING
    assert (
        fin_query.main(
            [
                "add-rule",
                "--db-path",
                db,
                "--category",
                "Games Promo",
                "--pattern",
                "nuuvem|greenmangaming",
                "--priority",
                "65",
                "--reapply",
                "--json",
            ]
        )
        == 0
    )
    rule_res = json.loads(capsys.readouterr().out)
    assert rule_res["reapply"]["updated_count"] >= 1

    conn = get_connection(seeded_db)
    try:
        nuuvem_cat = conn.execute(
            "SELECT category FROM transactions WHERE external_id = 't-dec-exp'"
        ).fetchone()[0]
        gmg_cat = conn.execute(
            "SELECT category FROM transactions WHERE external_id = 't-dec-manual'"
        ).fetchone()[0]
        assert nuuvem_cat == "Games Promo"
        assert gmg_cat == "Lazer Manual"  # manual protected!
        tx_id = conn.execute(
            "SELECT id FROM transactions WHERE external_id = 't-dec-inst'"
        ).fetchone()[0]
    finally:
        conn.close()

    # set-category marks manual
    assert (
        fin_query.main(
            ["set-category", "--db-path", db, "--tx-id", str(tx_id), "--category", "Hardware & Tech", "--json"]
        )
        == 0
    )
    set_res = json.loads(capsys.readouterr().out)
    assert set_res["category"] == "Hardware & Tech"
    assert set_res["category_manual"] is True

    # mocked sync command
    fake_proc = subprocess.CompletedProcess(
        args=["python", "sync_all.py"],
        returncode=0,
        stdout="[pluggy] status=ok accounts=2 investments=1 tx_new=0 tx_updated=7\n",
        stderr="",
    )
    with patch("fin_query.subprocess.run", return_value=fake_proc) as mock_run:
        assert fin_query.main(["sync", "--db-path", db, "--only", "pluggy", "--no-alerts", "--json"]) == 0
        sync_res = json.loads(capsys.readouterr().out)
        assert sync_res["ok"] is True
        called_cmd = mock_run.call_args.args[0]
        assert "--only" in called_cmd and "pluggy" in called_cmd
        assert "--no-alerts" in called_cmd


def test_no_secret_leak_from_env_file(
    tmp_path: Path,
    seeded_db: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DB_PATH", raising=False)
    monkeypatch.delenv("PLUGGY_KEY_EXPIRES_AT", raising=False)
    fake_env = tmp_path / ".env"
    fake_env.write_text(
        "DB_PATH=" + str(seeded_db) + "\n"
        "PLUGGY_CLIENT_ID=SECRET-CID-123\n"
        "PLUGGY_CLIENT_SECRET=SECRET-CS-456\n"
        "PLUGGY_KEY_EXPIRES_AT=2027-06-30\n"
        "WISE_API_TOKEN=SECRET-WISE-789\n"
        "TELEGRAM_BOT_TOKEN=SECRET-TG-BOT\n"
        "TELEGRAM_CHAT_ID=SECRET-TG-CHAT\n",
        encoding="utf-8",
    )

    cfg = fin_query._load_safe_cli_config(env_file=fake_env)
    assert cfg.db_path == seeded_db
    assert cfg.pluggy_key_expires_at == "2027-06-30"
    cfg_repr = repr(cfg)
    for secret in ("SECRET-CID-123", "SECRET-CS-456", "SECRET-WISE-789", "SECRET-TG-BOT", "SECRET-TG-CHAT"):
        assert secret not in cfg_repr

    assert fin_query.main(["sync-status", "--db-path", str(seeded_db), "--json"]) == 0
    out = capsys.readouterr().out
    for secret in ("SECRET-CID-123", "SECRET-CS-456", "SECRET-WISE-789", "SECRET-TG-BOT", "SECRET-TG-CHAT"):
        assert secret not in out
