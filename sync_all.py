"""CLI orchestrator for zT Finanças Phase 2 synchronization."""

from __future__ import annotations

import argparse
import sqlite3
import sys
from collections.abc import Sequence

from app.categorizer import CategorizerResult, run_post_processing
from app.config import Settings, load_settings
from app.db import get_connection, get_fx_rates, init_db
from app.sync_pluggy import SyncResult, sync_pluggy, validate_pluggy_credentials
from app.sync_wise import sync_wise, validate_wise_credentials
from app.telegram_alerts import evaluate_and_send_alerts


def _fmt_money(amount: float, currency: str = "BRL") -> str:
    formatted = f"{amount:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    if currency == "BRL":
        return f"R$ {formatted}"
    return f"{currency} {formatted}"


def _convert_to_brl(amount: float, currency: str, fx_rates: dict[str, float]) -> float | None:
    curr = currency.upper()
    if curr == "BRL":
        return amount
    rate = fx_rates.get(f"{curr}-BRL")
    if rate is None:
        return None
    return amount * rate


def _is_pluggy_configured(settings: Settings) -> bool:
    return bool(settings.pluggy_client_id and settings.pluggy_client_secret and settings.pluggy_items)


def _is_wise_configured(settings: Settings) -> bool:
    return bool(settings.wise_api_token)


def _run_dry_run(settings: Settings, target: str) -> int:
    print("=== zT Finanças — Dry Run (nenhum dado será gravado) ===")
    exit_code = 0
    ran_any = False

    if target in ("pluggy", "all"):
        if not _is_pluggy_configured(settings):
            print("[Pluggy] Ignorado (credenciais ou PLUGGY_ITEM_* não configurados).")
            if target == "pluggy":
                exit_code = 1
        else:
            ran_any = True
            try:
                info = validate_pluggy_credentials(settings)
                print("[Pluggy] Credenciais válidas.")
                for item in info["items"]:
                    print(
                        f"  - {item['institution']} ({item['label']}): "
                        f"status={item['status']}, last_updated={item['last_updated_at']}"
                    )
            except Exception as exc:  # noqa: BLE001
                print(f"[Pluggy] ERRO: {exc}")
                exit_code = 1

    if target in ("wise", "all"):
        if not _is_wise_configured(settings):
            print("[Wise] Ignorado (WISE_API_TOKEN não configurado).")
            if target == "wise":
                exit_code = 1
        else:
            ran_any = True
            try:
                info = validate_wise_credentials(settings)
                print(
                    f"[Wise] Credenciais válidas. "
                    f"profile_id={info['profile_id']} ({info['profile_type']})"
                )
            except Exception as exc:  # noqa: BLE001
                print(f"[Wise] ERRO: {exc}")
                exit_code = 1

    if target == "all" and not ran_any:
        print("Nenhuma fonte configurada. Copie .env.example para .env e preencha ao menos uma integração.")

    return exit_code


def print_summary(
    conn: sqlite3.Connection,
    sync_results: list[SyncResult],
    cat_result: CategorizerResult | None = None,
) -> None:
    """Print a clean consolidated financial summary without exposing any secrets."""
    fx_rates = get_fx_rates(conn)

    accounts = conn.execute(
        """
        SELECT institution_name, name, source, account_type, subtype, currency_code,
               balance, credit_limit, available_credit_limit, balance_due_date
        FROM accounts
        ORDER BY source, institution_name, account_type, name
        """
    ).fetchall()

    investments = conn.execute(
        """
        SELECT institution_name, name, investment_type, subtype, currency_code,
               balance, annual_rate, due_date
        FROM investments
        ORDER BY institution_name, name
        """
    ).fetchall()

    domestic_liquid = [
        a for a in accounts if a["source"] != "wise" and a["account_type"] in ("BANK", "SAVINGS")
    ]
    credit_cards = [a for a in accounts if a["account_type"] == "CREDIT"]
    wise_accounts = [a for a in accounts if a["source"] == "wise"]

    print("")
    print("=" * 68)
    print("zT FINANÇAS — RESUMO CONSOLIDADO")
    print("=" * 68)

    # 1. Saldo Livre
    print("\n1. Saldo Livre (Contas Bancárias)")
    liquid_total_brl = 0.0
    if not domestic_liquid:
        print("   (nenhuma conta encontrada)")
    for acc in domestic_liquid:
        curr = str(acc["currency_code"]).upper()
        bal = float(acc["balance"])
        brl_val = _convert_to_brl(bal, curr, fx_rates)
        if brl_val is not None:
            liquid_total_brl += brl_val
        print(f"   - {acc['institution_name']} | {acc['name']}: {_fmt_money(bal, curr)}")
    print(f"   Subtotal Saldo Livre: {_fmt_money(liquid_total_brl)}")

    # 2. Cofrinhos / Investimentos
    print("\n2. Cofrinhos / Investimentos")
    invest_total_brl = 0.0
    if not investments:
        print("   (nenhum investimento/cofrinho encontrado)")
    for inv in investments:
        curr = str(inv["currency_code"]).upper()
        bal = float(inv["balance"])
        brl_val = _convert_to_brl(bal, curr, fx_rates)
        if brl_val is not None:
            invest_total_brl += brl_val
        label_type = "/".join(p for p in (inv["investment_type"], inv["subtype"]) if p) or "N/A"
        print(
            f"   - {inv['institution_name']} | {inv['name']} "
            f"[{label_type}]: {_fmt_money(bal, curr)}"
        )
    print(f"   Subtotal Cofrinhos/Investimentos: {_fmt_money(invest_total_brl)}")

    # 3. Faturas Abertas
    print("\n3. Faturas Abertas (Cartões de Crédito)")
    invoices_total_brl = 0.0
    if not credit_cards:
        print("   (nenhum cartão encontrado)")
    for card in credit_cards:
        curr = str(card["currency_code"]).upper()
        bal = float(card["balance"])
        brl_val = _convert_to_brl(bal, curr, fx_rates)
        if brl_val is not None:
            invoices_total_brl += brl_val
        extras: list[str] = []
        if card["credit_limit"] is not None:
            extras.append(f"limite {_fmt_money(float(card['credit_limit']), curr)}")
        if card["balance_due_date"]:
            extras.append(f"venc. {card['balance_due_date']}")
        extra_str = f" ({', '.join(extras)})" if extras else ""
        print(
            f"   - {card['institution_name']} | {card['name']}: "
            f"{_fmt_money(bal, curr)}{extra_str}"
        )
    print(f"   Subtotal Faturas Abertas: {_fmt_money(invoices_total_brl)}")

    # 4. Wise Multi-moeda
    print("\n4. Wise (Saldos por Moeda)")
    wise_total_brl = 0.0
    wise_missing_fx: list[str] = []
    if not wise_accounts:
        print("   (nenhum saldo Wise encontrado)")
    for w_acc in wise_accounts:
        curr = str(w_acc["currency_code"]).upper()
        bal = float(w_acc["balance"])
        brl_val = _convert_to_brl(bal, curr, fx_rates)
        if brl_val is not None:
            wise_total_brl += brl_val
            if curr == "BRL":
                fx_info = "BRL"
            else:
                rate = fx_rates[f"{curr}-BRL"]
                fx_info = f"câmbio {rate:.4f} → {_fmt_money(brl_val)}"
        else:
            wise_missing_fx.append(curr)
            fx_info = "sem cotação BRL"
        print(f"   - {w_acc['name']} [{w_acc['subtype']}]: {_fmt_money(bal, curr)} ({fx_info})")
    print(f"   Subtotal Wise (em BRL): {_fmt_money(wise_total_brl)}")
    if wise_missing_fx:
        print(f"   (Aviso: moedas sem conversão BRL: {', '.join(sorted(set(wise_missing_fx)))})")

    # 5. Patrimônio Consolidado
    gross_assets_brl = liquid_total_brl + invest_total_brl + wise_total_brl
    net_worth_brl = gross_assets_brl - invoices_total_brl
    print("\n5. Patrimônio Consolidado (BRL)")
    print(f"   Ativos Brutos (Livre + Investimentos + Wise): {_fmt_money(gross_assets_brl)}")
    print(f"   (-) Faturas Abertas:                          {_fmt_money(invoices_total_brl)}")
    print(f"   Patrimônio Líquido Estimado:                  {_fmt_money(net_worth_brl)}")

    # 6. Transações & Inteligência
    tx_stats = conn.execute(
        """
        SELECT
            COUNT(*) AS total,
            SUM(CASE WHEN category IS NOT NULL AND TRIM(category) != '' THEN 1 ELSE 0 END) AS categorized,
            SUM(CASE WHEN is_internal_transfer = 1 THEN 1 ELSE 0 END) AS transfer_rows
        FROM transactions
        """
    ).fetchone()
    total_tx = int(tx_stats["total"] or 0)
    categorized_tx = int(tx_stats["categorized"] or 0)
    uncategorized_tx = total_tx - categorized_tx
    transfer_pairs = int(tx_stats["transfer_rows"] or 0) // 2

    print("\n6. Transações & Inteligência")
    print(f"   Total de transações no banco:    {total_tx}")
    print(f"   Categorizadas:                   {categorized_tx}")
    print(f"   Sem categoria:                   {uncategorized_tx}")
    print(f"   Pares de transferência interna:  {transfer_pairs}")
    if cat_result is not None:
        print(
            f"   (Nesta execução: {cat_result.categorized_count} categorizadas, "
            f"{cat_result.transfer_pairs_detected} novos pares detectados)"
        )

    # 7. Status da Sincronização
    if sync_results:
        print("\n7. Status da Sincronização")
        for res in sync_results:
            print(
                f"   - [{res.source}] status={res.status} | "
                f"contas={res.accounts_synced}, inv={res.investments_synced}, "
                f"tx_novas={res.transactions_new}, tx_atual={res.transactions_updated}"
            )
            for warn in res.warnings:
                print(f"     ! {warn}")

    print("=" * 68)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="zT Finanças — Sync CLI (Pluggy + Wise + Categorizer)"
    )
    parser.add_argument(
        "--only",
        choices=("pluggy", "wise", "all"),
        default="all",
        help="Seleciona qual fonte sincronizar (padrão: all).",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Exibe resumo patrimonial consolidado ao final.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Valida credenciais e conexões sem gravar no banco de dados.",
    )
    parser.add_argument(
        "--no-alerts",
        action="store_true",
        help="Não dispara alertas do Telegram (Kura) após sincronizar.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    # Ensure UTF-8 output on Windows consoles when supported.
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    args = build_parser().parse_args(argv)
    settings = load_settings()

    if args.dry_run:
        return _run_dry_run(settings, args.only)

    conn = get_connection(settings.db_path)
    try:
        init_db(conn)
        results: list[SyncResult] = []
        skipped_msgs: list[str] = []

        if args.only in ("pluggy", "all"):
            if _is_pluggy_configured(settings):
                results.append(sync_pluggy(conn, settings))
            elif args.only == "pluggy":
                print("[pluggy] ERRO: credenciais PLUGGY_CLIENT_ID / PLUGGY_CLIENT_SECRET / PLUGGY_ITEM_* não configuradas.")
                return 1
            else:
                skipped_msgs.append("[pluggy] ignorado (credenciais/itens não configurados)")

        if args.only in ("wise", "all"):
            if _is_wise_configured(settings):
                results.append(sync_wise(conn, settings))
            elif args.only == "wise":
                print("[wise] ERRO: WISE_API_TOKEN não configurado.")
                return 1
            else:
                skipped_msgs.append("[wise] ignorado (WISE_API_TOKEN não configurado)")

        if not results:
            for msg in skipped_msgs:
                print(msg)
            print("Nenhuma fonte configurada. Copie .env.example para .env ou use seed_demo.py para modo demo.")
            return 0

        cat_result = run_post_processing(conn)

        alert_line: str | None = None
        if not args.no_alerts and settings.alerts_enabled:
            try:
                alert_res = evaluate_and_send_alerts(conn, settings)
                alert_line = (
                    f"[kura] sent={len(alert_res.sent)} "
                    f"skipped={alert_res.skipped} errors={len(alert_res.errors)}"
                )
            except Exception as exc:  # noqa: BLE001
                alert_line = f"[kura] warning: {exc}"

        if args.summary:
            print_summary(conn, results, cat_result)
            for msg in skipped_msgs:
                print(msg)
            if alert_line:
                print(alert_line)
        else:
            for res in results:
                print(
                    f"[{res.source}] status={res.status} "
                    f"accounts={res.accounts_synced} investments={res.investments_synced} "
                    f"tx_new={res.transactions_new} tx_updated={res.transactions_updated}"
                )
                for warn in res.warnings:
                    print(f"  warning: {warn}")
            for msg in skipped_msgs:
                print(msg)
            print(
                f"[categorizer] categorized={cat_result.categorized_count} "
                f"internal_transfer_pairs={cat_result.transfer_pairs_detected} "
                f"internal_movements={cat_result.internal_movements_marked}"
            )
            if alert_line:
                print(alert_line)

        if results and all(r.status == "error" for r in results):
            return 1
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
