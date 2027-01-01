"""Portfolio demo database seeder for zT Finanças.

Generates realistic fictional data in `./data/demo.db` (never overwriting
`./data/financas.db`) for screenshots, demos, and public testing.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from datetime import date, timedelta
from pathlib import Path

from app.categorizer import run_post_processing
from app.db import (
    finish_sync_log,
    get_connection,
    init_db,
    start_sync_log,
    upsert_account,
    upsert_fx_rate,
    upsert_investment,
    upsert_transaction,
    utc_now_iso,
)


def _month_date(year: int, month: int, day: int) -> str:
    return date(year, month, day).isoformat()


def _months_back(ref: date, count: int) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    y, m = ref.year, ref.month
    for i in range(count - 1, -1, -1):
        total = (y * 12 + (m - 1)) - i
        ny, nm0 = divmod(total, 12)
        out.append((ny, nm0 + 1))
    return out


def seed_demo_db(output_path: Path | str = "./data/demo.db") -> Path:
    """Create and populate a fictional SQLite database for portfolio demos."""
    target = Path(output_path)
    if target.name.lower() == "financas.db":
        raise ValueError("Refusing to overwrite financas.db with demo data.")

    if target.exists():
        target.unlink()
    for suffix in ("-wal", "-shm"):
        sidecar = target.with_name(target.name + suffix)
        if sidecar.exists():
            sidecar.unlink()

    conn = get_connection(target)
    try:
        init_db(conn)
        ts = utc_now_iso()

        # FX rates
        upsert_fx_rate(conn, "USD-BRL", 5.68, fetched_at=ts)
        upsert_fx_rate(conn, "EUR-BRL", 6.12, fetched_at=ts)

        # Accounts
        acc_bank_a = upsert_account(
            conn,
            {
                "external_id": "demo-bank-a",
                "source": "pluggy",
                "institution_name": "Banco Horizonte",
                "name": "Conta Corrente",
                "account_type": "BANK",
                "subtype": "CHECKING_ACCOUNT",
                "currency_code": "BRL",
                "balance": 3420.85,
                "last_sync_at": ts,
            },
        )
        acc_bank_b = upsert_account(
            conn,
            {
                "external_id": "demo-bank-b",
                "source": "pluggy",
                "institution_name": "Nexo Digital",
                "name": "Conta Digital",
                "account_type": "BANK",
                "subtype": "CHECKING_ACCOUNT",
                "currency_code": "BRL",
                "balance": 1185.40,
                "last_sync_at": ts,
            },
        )
        acc_card_a = upsert_account(
            conn,
            {
                "external_id": "demo-card-a",
                "source": "pluggy",
                "institution_name": "Banco Horizonte",
                "name": "Black Mastercard",
                "account_type": "CREDIT",
                "subtype": "CREDIT_CARD",
                "currency_code": "BRL",
                "balance": 1642.90,
                "credit_limit": 8500.0,
                "available_credit_limit": 6857.10,
                "balance_close_date": "2027-01-03",
                "balance_due_date": "2027-01-10",
                "last_sync_at": ts,
            },
        )
        acc_card_b = upsert_account(
            conn,
            {
                "external_id": "demo-card-b",
                "source": "pluggy",
                "institution_name": "Nexo Digital",
                "name": "Platinum Visa",
                "account_type": "CREDIT",
                "subtype": "CREDIT_CARD",
                "currency_code": "BRL",
                "balance": 618.50,
                "credit_limit": 4000.0,
                "available_credit_limit": 3381.50,
                "balance_close_date": None,
                "balance_due_date": "2026-12-15",
                "last_sync_at": ts,
            },
        )
        acc_wise_usd = upsert_account(
            conn,
            {
                "external_id": "demo-wise-usd",
                "source": "wise",
                "institution_name": "Wise",
                "name": "Wise USD",
                "account_type": "MULTI_CURRENCY",
                "subtype": "STANDARD",
                "currency_code": "USD",
                "balance": 420.50,
                "last_sync_at": ts,
            },
        )
        upsert_account(
            conn,
            {
                "external_id": "demo-wise-eur",
                "source": "wise",
                "institution_name": "Wise",
                "name": "Wise EUR",
                "account_type": "MULTI_CURRENCY",
                "subtype": "STANDARD",
                "currency_code": "EUR",
                "balance": 185.00,
                "last_sync_at": ts,
            },
        )
        acc_paypal = upsert_account(
            conn,
            {
                "external_id": "manual:paypal:brl",
                "source": "manual",
                "institution_name": "PayPal",
                "name": "PayPal",
                "account_type": "BANK",
                "subtype": "MANUAL_ACCOUNT",
                "currency_code": "BRL",
                "balance": 210.00,
                "last_sync_at": ts,
            },
        )

        # Active + zeroed investments/cofrinhos
        investments = [
            ("inv-1", "Banco Horizonte", "Cofrinho Reserva Emergência", "FIXED_INCOME", "CDB", 12450.30, 11800.0, 11.15, "2028-06-15"),
            ("inv-2", "Banco Horizonte", "CDB Liquidez Diária 102% CDI", "FIXED_INCOME", "CDB", 4320.80, 4000.0, 11.40, "2028-12-01"),
            ("inv-3", "Nexo Digital", "Cofrinho Viagem 2027", "FIXED_INCOME", "CDB", 3180.50, 3000.0, 10.95, "2027-11-20"),
            ("inv-4", "Nexo Digital", "Cofrinho Setup Home Office", "FIXED_INCOME", "CDB", 1450.00, 1400.0, 10.80, "2027-08-30"),
            ("inv-5", "Banco Horizonte", "CDB Resgatado 2025", "FIXED_INCOME", "CDB", 0.0, 500.0, 10.50, "2026-01-15"),
            ("inv-6", "Nexo Digital", "Cofrinho Antigo Zero", "FIXED_INCOME", "CDB", 0.0, 300.0, 10.20, "2025-12-10"),
            ("inv-7", "Nexo Digital", "Cofrinho Meta Concluída", "FIXED_INCOME", "CDB", 0.0, 1200.0, 10.40, "2026-05-01"),
            ("inv-8", "Nexo Digital", "CDB Liquidez Encerrado", "FIXED_INCOME", "CDB", 0.0, 250.0, 10.00, "2026-03-22"),
        ]
        for ext, inst, name, itype, sub, bal, orig, rate, due in investments:
            upsert_investment(
                conn,
                {
                    "external_id": ext,
                    "source": "pluggy",
                    "institution_name": inst,
                    "name": name,
                    "investment_type": itype,
                    "subtype": sub,
                    "currency_code": "BRL",
                    "balance": bal,
                    "amount_original": orig,
                    "annual_rate": rate,
                    "due_date": due,
                    "last_sync_at": ts,
                },
            )

        # 6 months of realistic transactions
        ref_date = date(2026, 12, 28)
        months = _months_back(ref_date, 6)
        tx_seq = 0

        def add_tx(
            acc_id: int,
            tx_date: str,
            desc: str,
            amount: float,
            currency: str = "BRL",
            source: str = "pluggy",
            inst_num: int | None = None,
            total_inst: int | None = None,
            category: str | None = None,
        ) -> None:
            nonlocal tx_seq
            tx_seq += 1
            upsert_transaction(
                conn,
                {
                    "external_id": f"demo-tx-{tx_seq:04d}",
                    "account_id": acc_id,
                    "source": source,
                    "date": tx_date,
                    "description": desc,
                    "description_raw": desc,
                    "amount": round(amount, 2),
                    "currency_code": currency,
                    "tx_type": "CREDIT" if amount >= 0 else "DEBIT",
                    "status": "POSTED",
                    "category": category,
                    "category_manual": 1 if category else 0,
                    "installment_number": inst_num,
                    "total_installments": total_inst,
                },
            )

        for idx, (y, m) in enumerate(months):
            # Salary & freelance
            add_tx(acc_bank_a, _month_date(y, m, 5), "SALARIO EMPRESA DEMO LTDA", 7800.00, category="Salário")
            if idx % 2 == 1:
                add_tx(acc_wise_usd, _month_date(y, m, 14), "FREELANCE DESIGN CLIENT", 180.00, currency="USD", source="wise", category="Renda Extra")

            # Internal transfer pair between Bank A and Bank B
            add_tx(acc_bank_a, _month_date(y, m, 8), "PIX ENVIADO CONTA DIGITAL", -850.00)
            add_tx(acc_bank_b, _month_date(y, m, 8), "PIX RECEBIDO CONTA CORRENTE", 850.00)

            # Recurring expenses & subscriptions
            add_tx(acc_bank_a, _month_date(y, m, 10), "ALUGUEL APARTAMENTO", -1950.00, category="Moradia")
            add_tx(acc_bank_a, _month_date(y, m, 12), "ENERGIA ELETRICA", -185.00 - idx * 6.5, category="Moradia")
            add_tx(acc_card_a, _month_date(y, m, 11), "NETFLIX.COM", -44.90)
            add_tx(acc_card_a, _month_date(y, m, 15), "SPOTIFY BRASIL", -21.90)
            add_tx(acc_card_b, _month_date(y, m, 18), "GITHUB COPILOT", -57.00)
            add_tx(acc_paypal, _month_date(y, m, 20), "ADOBE CREATIVE CLOUD", -49.00, source="manual")

            # Everyday spending
            add_tx(acc_card_a, _month_date(y, m, 3), "SUPERMERCADO CENTRAL", -(520.0 + idx * 24.0))
            add_tx(acc_card_a, _month_date(y, m, 16), "ATACADAO BAIRRO", -(310.0 + (idx % 3) * 35.0))
            add_tx(acc_card_b, _month_date(y, m, 7), "IFOOD *RESTAURANTE", -(68.50 + idx * 4.2))
            add_tx(acc_card_b, _month_date(y, m, 21), "IFOOD *HAMBURGUERIA", -(59.90 + (idx % 2) * 12.0))
            add_tx(acc_bank_b, _month_date(y, m, 9), "UBER *TRIP", -(34.80 + idx * 2.5))
            add_tx(acc_bank_b, _month_date(y, m, 19), "DROGA RAIA", -(76.40 + (idx % 3) * 15.0))
            add_tx(acc_bank_a, _month_date(y, m, 22), "APLICACAO COFRINHO CDB", -600.00)
            add_tx(acc_card_b, _month_date(y, m, 24), "STEAM GAMES", -(99.90 if idx % 2 == 0 else 49.90))

            # Intentionally uncategorized items for the chip demo
            add_tx(acc_bank_b, _month_date(y, m, 13), f"LOJA ARTESANATO LOCAL {idx + 1}", -42.50)

            # Active ongoing installments (ending after ref_date)
            if idx >= 3:
                # 3/10 Notebook on Card A
                add_tx(acc_card_a, _month_date(y, m, 6), "LOJA TECH NOTEBOOK", -499.90, inst_num=idx - 2, total_inst=10)
            if idx >= 4:
                # 2/6 Monitor on Card B
                add_tx(acc_card_b, _month_date(y, m, 12), "MEGA ELETRONICOS MONITOR", -249.50, inst_num=idx - 3, total_inst=6)
            if idx == 5:
                # 1/12 Cadeira Ergonômica on Card A
                add_tx(acc_card_a, _month_date(y, m, 23), "MOVEIS OFFICE CADEIRA", -189.00, inst_num=1, total_inst=12)
                # Extra December entries so the daily spending heatmap looks lively.
                add_tx(acc_card_b, _month_date(y, m, 2), "PADARIA DA ESQUINA", -28.40, category="Mercado")
                add_tx(acc_card_a, _month_date(y, m, 4), "LIVRARIA CULTURA", -89.00, category="Educação")
                add_tx(acc_bank_b, _month_date(y, m, 14), "UBER *TRIP", -46.20)
                add_tx(acc_card_a, _month_date(y, m, 26), "RESTAURANTE BEIRA MAR", -142.00, category="Delivery")
                add_tx(acc_card_b, _month_date(y, m, 27), "DROGASIL FARMACIA", -63.50)

        # Budgets
        budgets = [
            ("Mercado", 1000.0),
            ("Delivery", 200.0),
            ("Assinaturas", 150.0),
            ("Transporte", 250.0),
            ("Jogos", 120.0),
            ("Moradia", 2300.0),
        ]
        conn.executemany(
            "INSERT OR IGNORE INTO budgets (category, monthly_limit, currency_code, is_active) VALUES (?, ?, 'BRL', 1)",
            budgets,
        )

        # Goals
        goals = [
            ("Reserva de Emergência", 20000.0, 0.0, (date(2027, 12, 31)).isoformat(), "Reserva", "active"),
            ("Viagem Europa 2027", 12000.0, 1100.0, (date(2027, 10, 1)).isoformat(), "Viagem", "active"),
            ("Upgrade Home Office", 3500.0, 0.0, (date(2027, 6, 30)).isoformat(), "Setup", "active"),
        ]
        conn.executemany(
            """
            INSERT INTO goals (name, target_amount, current_amount, target_date, linked_investment_filter, status)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            goals,
        )

        run_post_processing(conn)

        log_p = start_sync_log(conn, "pluggy")
        finish_sync_log(conn, log_p, "ok", 4, 8, tx_seq - 9, 0, "Demo dataset loaded.")
        log_w = start_sync_log(conn, "wise")
        finish_sync_log(conn, log_w, "ok", 2, 0, 3, 0, "Demo FX and balances loaded.")
        conn.commit()
    finally:
        conn.close()

    return target


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Seed fictional demo SQLite DB for zT Finanças.")
    parser.add_argument(
        "--output",
        default="./data/demo.db",
        help="Target SQLite path (default: ./data/demo.db; refuses financas.db).",
    )
    args = parser.parse_args(argv)
    created = seed_demo_db(args.output)
    print(f"Demo database created at: {created}")
    print(f"Run with: python server.py --db-path {created}")


if __name__ == "__main__":
    main()
