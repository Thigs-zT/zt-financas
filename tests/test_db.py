"""Unit tests for SQLite schema, WAL mode, deduplication, and manual category safety."""

from __future__ import annotations

from pathlib import Path

from app.config import load_settings
from app.db import (
    DEFAULT_CATEGORY_RULES,
    get_connection,
    init_db,
    set_transaction_category,
    upsert_account,
    upsert_transaction,
)


def test_wal_mode_and_foreign_keys_on_file_db(tmp_path: Path) -> None:
    db_file = tmp_path / "test_financas.db"
    conn = get_connection(db_file)
    try:
        init_db(conn)
        journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        foreign_keys = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
        assert str(journal_mode).lower() == "wal"
        assert int(foreign_keys) == 1
    finally:
        conn.close()


def test_init_db_seeds_default_rules_idempotently() -> None:
    conn = get_connection(":memory:")
    try:
        init_db(conn)
        init_db(conn)
        count = conn.execute("SELECT COUNT(*) FROM category_rules;").fetchone()[0]
        assert count == len(DEFAULT_CATEGORY_RULES)
    finally:
        conn.close()


def test_transaction_deduplication_and_manual_category_preservation() -> None:
    conn = get_connection(":memory:")
    try:
        init_db(conn)
        acc_id = upsert_account(
            conn,
            {
                "external_id": "acc-1",
                "source": "pluggy",
                "institution_name": "Bank A",
                "name": "Checking",
                "account_type": "BANK",
                "currency_code": "BRL",
                "balance": 1000.0,
            },
        )

        tx_payload = {
            "external_id": "tx-100",
            "account_id": acc_id,
            "source": "pluggy",
            "date": "2026-12-01",
            "description": "SUPERMERCADO ALPHA",
            "description_raw": "SUPERMERCADO ALPHA",
            "amount": -120.50,
            "currency_code": "BRL",
            "tx_type": "DEBIT",
            "status": "POSTED",
            "category_raw": "Groceries",
        }

        tx_id_1, is_new_1 = upsert_transaction(conn, tx_payload)
        assert is_new_1 is True

        set_transaction_category(conn, tx_id_1, "Compras Casa", manual=True)
        conn.commit()

        updated_payload = {
            **tx_payload,
            "description": "SUPERMERCADO ALPHA LTDA",
            "amount": -125.00,
        }
        tx_id_2, is_new_2 = upsert_transaction(conn, updated_payload)
        conn.commit()

        assert tx_id_2 == tx_id_1
        assert is_new_2 is False

        total_rows = conn.execute("SELECT COUNT(*) FROM transactions;").fetchone()[0]
        assert total_rows == 1

        row = conn.execute(
            "SELECT description, amount, category, category_manual FROM transactions WHERE id = ?",
            (tx_id_1,),
        ).fetchone()
        assert row["description"] == "SUPERMERCADO ALPHA LTDA"
        assert row["amount"] == -125.00
        assert row["category"] == "Compras Casa"
        assert int(row["category_manual"]) == 1
    finally:
        conn.close()


def test_config_discovers_pluggy_items_dynamically_and_ignores_expires_at() -> None:
    settings = load_settings(
        env_file=None,
        environ={
            "DB_PATH": "./data/custom.db",
            "PLUGGY_CLIENT_ID": "cid",
            "PLUGGY_CLIENT_SECRET": "csecret",
            "PLUGGY_KEY_EXPIRES_AT": "2027-01-01T00:00:00Z",
            "PLUGGY_ITEM_BANK_B": "uuid-b",
            "PLUGGY_ITEM_BANK_A": "uuid-a",
            "PLUGGY_ITEM_EMPTY": "   ",
            "WISE_API_TOKEN": "wtoken",
        },
    )
    assert settings.db_path == Path("./data/custom.db")
    assert settings.pluggy_items == {"BANK_A": "uuid-a", "BANK_B": "uuid-b"}
    assert "csecret" not in repr(settings)
    assert "wtoken" not in repr(settings)
