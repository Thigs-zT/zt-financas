"""Unit tests for rule-based categorization and internal transfer detection."""

from __future__ import annotations

import pytest

from app.categorizer import (
    apply_category_rules,
    detect_internal_movements,
    detect_internal_transfers,
)
from app.db import (
    get_connection,
    init_db,
    set_transaction_category,
    upsert_account,
    upsert_transaction,
)


@pytest.fixture()
def db_conn():
    conn = get_connection(":memory:")
    init_db(conn)
    yield conn
    conn.close()


def _make_account(conn, ext_id: str, institution: str) -> int:
    return upsert_account(
        conn,
        {
            "external_id": ext_id,
            "source": "pluggy",
            "institution_name": institution,
            "name": f"{institution} Checking",
            "account_type": "BANK",
            "currency_code": "BRL",
            "balance": 0.0,
        },
    )


def _insert_tx(
    conn,
    ext_id: str,
    account_id: int,
    tx_date: str,
    description: str,
    amount: float,
    currency: str = "BRL",
) -> int:
    tx_id, _ = upsert_transaction(
        conn,
        {
            "external_id": ext_id,
            "account_id": account_id,
            "source": "pluggy",
            "date": tx_date,
            "description": description,
            "description_raw": description,
            "amount": amount,
            "currency_code": currency,
            "tx_type": "CREDIT" if amount >= 0 else "DEBIT",
        },
    )
    return tx_id


def test_br_category_rules_and_priority(db_conn) -> None:
    acc = _make_account(db_conn, "acc-1", "Bank A")

    samples = [
        ("t1", "SUPERMERCADO EXTRA", -150.0, "Mercado"),
        ("t2", "PIX ENVIADO IFOOD RESTAURANTE", -64.90, "Delivery"),
        ("t3", "UBER *TRIP HELP.UBER.COM", -28.00, "Transporte"),
        ("t4", "NETFLIX.COM", -39.90, "Assinaturas"),
        ("t5", "STEAM GAMES PURCHASE", -199.00, "Jogos"),
        ("t6", "DROGA RAIA FILIAL 12", -45.50, "Saúde"),
        ("t7", "PIX ENVIADO JOAO SILVA", -200.00, "Transferência"),
        ("t8", "APLICACAO COFRINHO CDB 100%", -500.00, "Investimento"),
        ("t9", "PADOCA DO BAIRRO XYZ", -12.00, None),
        ("t10", "Pix enviado - Pichau Informatica", -3648.84, "Hardware & Tech"),
        ("t11", "Pix enviado - Magalupay", -218.49, "Hardware & Tech"),
        ("t12", "COMPRA MERCADO LIVRE", -149.90, "Hardware & Tech"),
        ("t13", "Rendimento de Conta de Pagamento", 0.42, "Rendimentos"),
        ("t14", "Aporte na carteira Cofrinho", -50.00, "Investimento"),
        ("t15", "IFD*99887766 RESTAURANTE EXEMPLO .SAO PAULO BRA", -8.89, "Delivery"),
        ("t16", "Pix enviado - Ifoodcom Agencia De Restaurantes", -117.29, "Delivery"),
    ]

    ids = {}
    for ext_id, desc, amt, _ in samples:
        ids[ext_id] = _insert_tx(db_conn, ext_id, acc, "2026-12-01", desc, amt)

    # Mark t1 manually to verify rule engine does not overwrite manual choices.
    set_transaction_category(db_conn, ids["t1"], "Despensa Manual", manual=True)
    db_conn.commit()

    categorized = apply_category_rules(db_conn)
    db_conn.commit()

    assert categorized == 14  # t2..t8, t10..t16 matched; t1 manual skipped; t9 unmatched

    for ext_id, _, _, expected in samples:
        row = db_conn.execute(
            "SELECT category FROM transactions WHERE id = ?", (ids[ext_id],)
        ).fetchone()
        if ext_id == "t1":
            assert row["category"] == "Despensa Manual"
        else:
            assert row["category"] == expected, f"Failed for {ext_id}: got {row['category']}"


def test_detect_internal_transfers_valid_and_invalid_cases(db_conn) -> None:
    acc_a = _make_account(db_conn, "acc-a", "Bank A")
    acc_b = _make_account(db_conn, "acc-b", "Bank B")

    # Valid pair: 2 days apart, different accounts, same currency, opposite signs.
    d_valid = _insert_tx(db_conn, "d1", acc_a, "2026-12-01", "PIX ENVIADO", -300.00)
    c_valid = _insert_tx(db_conn, "c1", acc_b, "2026-12-03", "PIX RECEBIDO", 300.00)

    # Invalid: same account.
    _insert_tx(db_conn, "d2", acc_a, "2026-12-05", "ESTORNO SAIDA", -50.00)
    _insert_tx(db_conn, "c2", acc_a, "2026-12-05", "ESTORNO ENTRADA", 50.00)

    # Invalid: 3 days apart (> max_days=2).
    _insert_tx(db_conn, "d3", acc_a, "2026-12-10", "TED ENVIADA", -400.00)
    _insert_tx(db_conn, "c3", acc_b, "2026-12-13", "TED RECEBIDA", 400.00)

    # Invalid: different currencies.
    _insert_tx(db_conn, "d4", acc_a, "2026-12-15", "SAIDA BRL", -100.00, currency="BRL")
    _insert_tx(db_conn, "c4", acc_b, "2026-12-15", "ENTRADA USD", 100.00, currency="USD")

    # Duplicate exact amount: strict 1-to-1 matching should pair only 1 credit with 1 debit.
    d_dup = _insert_tx(db_conn, "d5", acc_a, "2026-12-20", "PIX OUT", -75.00)
    c_dup_1 = _insert_tx(db_conn, "c5a", acc_b, "2026-12-20", "PIX IN 1", 75.00)
    c_dup_2 = _insert_tx(db_conn, "c5b", acc_b, "2026-12-21", "PIX IN 2", 75.00)

    db_conn.commit()
    pairs = detect_internal_transfers(db_conn, max_days=2)
    db_conn.commit()

    assert pairs == 2

    r_d_valid = db_conn.execute(
        "SELECT is_internal_transfer, transfer_pair_id FROM transactions WHERE id = ?",
        (d_valid,),
    ).fetchone()
    r_c_valid = db_conn.execute(
        "SELECT is_internal_transfer, transfer_pair_id FROM transactions WHERE id = ?",
        (c_valid,),
    ).fetchone()
    assert r_d_valid["is_internal_transfer"] == 1
    assert r_d_valid["transfer_pair_id"] == c_valid
    assert r_c_valid["is_internal_transfer"] == 1
    assert r_c_valid["transfer_pair_id"] == d_valid

    r_dup_d = db_conn.execute(
        "SELECT is_internal_transfer, transfer_pair_id FROM transactions WHERE id = ?",
        (d_dup,),
    ).fetchone()
    assert r_dup_d["is_internal_transfer"] == 1
    assert r_dup_d["transfer_pair_id"] == c_dup_1

    r_dup_c2 = db_conn.execute(
        "SELECT is_internal_transfer, transfer_pair_id FROM transactions WHERE id = ?",
        (c_dup_2,),
    ).fetchone()
    assert r_dup_c2["is_internal_transfer"] == 0
    assert r_dup_c2["transfer_pair_id"] is None


def test_detect_internal_movements_cdb_bill_payments_and_manual_override(db_conn) -> None:
    acc = _make_account(db_conn, "acc-m", "Inter")

    ids = {
        "cdb_in": _insert_tx(db_conn, "m1", acc, "2026-12-11", "Aplicação - Cdb Porq Obj Banco Inter S A", -110.0),
        "cdb_out": _insert_tx(db_conn, "m2", acc, "2026-12-21", "Resgate - Cdb Credito Banco Inter S A", 27.76),
        "cofrinho": _insert_tx(db_conn, "m3", acc, "2026-09-21", "Aporte na carteira Cofrinho", -50.0),
        "porquinho": _insert_tx(db_conn, "m4", acc, "2026-12-22", "Deposito Porquinho", -25.0),
        "bill_pay": _insert_tx(db_conn, "m5", acc, "2026-12-15", "PAGAMENTO DE FATURA", 90.38),
        "bill_rev": _insert_tx(db_conn, "m6", acc, "2026-12-15", "REVERSAO PGTO FATU PICPAY CARD", -90.38),
        "auto_deb": _insert_tx(db_conn, "m7", acc, "2026-12-07", "pagto debito automatico", 41.62),
        "manual_override": _insert_tx(db_conn, "m8", acc, "2026-12-18", "Resgate - Cdb Manual Keep", 100.0),
        "real_spend": _insert_tx(db_conn, "m9", acc, "2026-12-19", "Pix enviado - Pichau Informatica", -250.0),
    }

    # User explicitly marked m8 as NOT an internal movement.
    db_conn.execute(
        "UPDATE transactions SET is_internal_transfer = 0, transfer_manual = 1 WHERE id = ?",
        (ids["manual_override"],),
    )
    db_conn.commit()

    marked = detect_internal_movements(db_conn)
    db_conn.commit()

    assert marked == 7  # m1..m7 marked; m8 manual respected; m9 real spend untouched

    for key in ("cdb_in", "cdb_out", "cofrinho", "porquinho", "bill_pay", "bill_rev", "auto_deb"):
        flag = db_conn.execute(
            "SELECT is_internal_transfer FROM transactions WHERE id = ?", (ids[key],)
        ).fetchone()[0]
        assert flag == 1, f"Expected internal movement for {key}"

    for key in ("manual_override", "real_spend"):
        flag = db_conn.execute(
            "SELECT is_internal_transfer FROM transactions WHERE id = ?", (ids[key],)
        ).fetchone()[0]
        assert flag == 0, f"Expected non-internal for {key}"
