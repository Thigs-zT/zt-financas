# zT Finanças

Hub financeiro pessoal self-hosted em Python e SQLite. Consolida contas correntes, cartões de crédito e CDBs/cofrinhos brasileiros via Open Finance gratuito (Pluggy Passport), saldos multi-moeda da Wise e lançamentos manuais/CSV (PayPal), com painel web PWA, alertas no Telegram e CLI enxuta para agentes de IA.

O projeto foi construído para rodar com custo zero de infraestrutura em uma VPS Linux simples, sem depender de Node/npm em build ou bancos de dados externos.

## Capturas de tela

Imagens geradas com o banco fictício do modo demo (`seed_demo.py`).

### Visão Geral (desktop)
![Visão Geral desktop](docs/screenshots/overview.png)

### Cartões, faturas e projeção de parcelas
![Cartões e faturas](docs/screenshots/cards.png)

### Analytics (evolução mensal, categorias e mapa de calor diário)
![Analytics](docs/screenshots/analytics.png)

### Visão Geral (mobile)
<img src="docs/screenshots/mobile.png" alt="Visão Geral mobile" width="320">

## Arquitetura

```mermaid
flowchart LR
    subgraph Fontes
        P["Pluggy API v2<br/>(Open Finance BR)"]
        W["Wise API<br/>(Multi-moeda + FX)"]
        M["CSV / Manual<br/>(PayPal, ajustes)"]
    end

    subgraph Core["Processamento (Python)"]
        S["sync_all.py"]
        C["app/categorizer.py<br/>regras regex + anti-ruído"]
        CC["app/card_cycle.py<br/>ciclo de cartões"]
    end

    DB[("SQLite (WAL)<br/>data/financas.db")]

    subgraph Interfaces
        API["FastAPI (server.py)<br/>+ PWA estático (ECharts)"]
        TG["app/telegram_alerts.py<br/>(alertas deduplicados)"]
        CLI["fin_query.py<br/>(CLI para agentes de IA)"]
    end

    P --> S
    W --> S
    M --> API
    M --> CLI
    S --> C
    C --> DB
    DB --> CC
    CC --> API
    CC --> TG
    CC --> CLI
    DB --> API
    DB --> TG
    DB --> CLI
```

## Principais recursos e decisões técnicas

- **Patrimônio líquido real:** soma saldo livre (contas correntes), CDBs/cofrinhos com saldo positivo e saldos Wise convertidos para BRL (`fx_rates` via AwesomeAPI com fallback para `open.er-api.com`), subtraindo faturas abertas de cartão de crédito.
- **Anti-ruído automático:** pares de transferência entre contas diferentes (mesmo valor absoluto, sinais opostos, até 2 dias), pagamentos/reversões de fatura e aplicações/resgates internos de CDB/cofrinho são marcados como `is_internal_transfer = 1` e ficam fora de receitas e despesas reais. Overrides manuais são protegidos por `transfer_manual = 1`.
- **Regras regex com proteção manual:** regras avaliadas por prioridade crescente (ex.: lojas em `Hardware & Tech` e `Delivery` antes de `Transferência` para compras no Pix). Categorias editadas manualmente marcam `category_manual = 1` e nunca são sobrescritas em syncs ou reaplicações futuras.
- **Ciclo de cartões resiliente ao Open Finance:** como alguns bancos omitem `balanceCloseDate` ou mantêm `balanceDueDate` travado na última fatura paga até o novo fechamento, `app/card_cycle.py` projeta datas defasadas (`Estimado`) e permite definir dias fixos de fechamento/vencimento (`Manual`, preservados em syncs futuros), com ajuste automático para meses curtos e anos bissextos.
- **Projeção de parcelas futuras:** agrupa compras parceladas em aberto nos cartões (com tolerância a arredondamento de centavos entre parcelas) e projeta os próximos 6 a 12 meses.
- **Alertas no Telegram (Kura):** motor com 6 gatilhos (gasto alto nos últimos 3 dias, possível cobrança duplicada, fechamento/vencimento de fatura, orçamento em 80%/100%, resumo semanal aos domingos após 19:00 BRT / fechamento mensal, falha de sync com cooldown de 12h e validade da chave Pluggy). Todos deduplicados via tabela `alert_history`.
- **PWA sem pipeline de build:** HTML, CSS e JS puros com Apache ECharts 5.5.1 vendored localmente em `frontend/vendor/`. Service worker com `network-only` para `/api/*` e `network-first` para arquivos core. Inclui modo privacidade (`P` ou ícone de olho) que borra todos os valores monetários, atalhos de teclado (`/` busca, `1–6` abas), tilt 3D suave restrito a desktop com `pointer: fine`, importação/exportação CSV e gestão de recorrentes ignorados.
- **Fuso horário consistente:** todos os cálculos de dia, semana e mês usam `America/Sao_Paulo` (`app/tz.py` + `tzdata`).
- **SQLite em modo WAL:** concorrência simples entre servidor web, timer de sync e CLI sem precisar de Postgres/Redis.

## Testando rápido (Modo Demo)

Não é necessário criar `.env` nem configurar chaves de API para testar o painel completo:

```bash
git clone https://github.com/<seu-usuario>/zt-financas.git
cd zt-financas

python -m venv .venv
# Linux / macOS
source .venv/bin/activate
# Windows (PowerShell)
# .\.venv\Scripts\Activate.ps1

pip install -r requirements.txt
python seed_demo.py
python server.py --db-path ./data/demo.db --port 8090
```

Acesse `http://127.0.0.1:8090`. O script `seed_demo.py` cria `./data/demo.db` com 6 meses de dados fictícios e se recusa a sobrescrever `financas.db`.

## Configuração com contas reais

1. Copie `.env.example` para `.env`:
   ```bash
   cp .env.example .env
   ```
2. **Pluggy (Open Finance BR):**
   - Crie uma conta no painel da Pluggy e conecte seus bancos via Pluggy Passport.
   - Preencha `PLUGGY_CLIENT_ID`, `PLUGGY_CLIENT_SECRET` e opcionalmente `PLUGGY_KEY_EXPIRES_AT=YYYY-MM-DD` (usado para alertas de expiração).
   - Para cada banco conectado, adicione uma variável com o prefixo `PLUGGY_ITEM_` (descoberta dinâmica):
     ```env
     PLUGGY_ITEM_BANCO_A=seu_item_uuid
     PLUGGY_ITEM_BANCO_B=seu_item_uuid
     ```
   - O conector usa `GET /v2/transactions` com paginação por cursor, `GET /accounts` e `GET /investments` (capturando CDBs/cofrinhos).
3. **Wise (opcional):**
   - Gere um token pessoal somente leitura na Wise e preencha `WISE_API_TOKEN`.
   - Caso a conta exija SCA para histórico de atividades (HTTP 403), os saldos multi-moeda e o câmbio continuam sendo sincronizados normalmente com status `partial` no log.
4. **Telegram Alerts (opcional):**
   - Crie um bot no `@BotFather`, obtenha o `TELEGRAM_BOT_TOKEN` e seu `TELEGRAM_CHAT_ID`.
   - Defina `ALERTS_ENABLED=true`, `ALERT_HIGH_SPEND_BRL` (ex.: `250`) e, se publicar o painel em HTTPS, `APP_PUBLIC_URL` para habilitar o botão inline.
   - Valide a entrega com:
     ```bash
     python -m app.telegram_alerts --test
     ```
5. **Primeira sincronização:**
   ```bash
   python sync_all.py --dry-run
   python sync_all.py --summary
   python server.py --port 8090
   ```
   Se apenas uma fonte estiver configurada (ou nenhuma), `sync_all.py --only all` ignora graciosamente o conector ausente.

## CLI e integração com agentes de IA

`fin_query.py` fornece uma interface compacta e segura para agentes (como OpenBot) consultarem e operarem o banco sem SQL cru. O script lê apenas `DB_PATH` e `PLUGGY_KEY_EXPIRES_AT` — nunca carrega nem expõe tokens de bancos ou Telegram.

```bash
# Leitura (Markdown compacto por padrão; adicione --json para saída estruturada)
python fin_query.py overview
python fin_query.py overview --month 2026-12 --json
python fin_query.py cards
python fin_query.py spending --month 2026-12 --top 5
python fin_query.py search "ifood" --limit 10
python fin_query.py compare 2026-11 2026-12
python fin_query.py budgets
python fin_query.py goals
python fin_query.py sync-status

# Escrita controlada (recomendado exigir confirmação no agente)
python fin_query.py add-tx --account "PayPal" --amount -45.00 --description "Spotify" --category "Assinaturas"
python fin_query.py add-rule --category "Jogos" --pattern "nuuvem|greenmangaming" --priority 65 --reapply
python fin_query.py set-category --tx-id 42 --category "Delivery"
python fin_query.py sync --only all
```

Use [`AGENTS.md.example`](AGENTS.md.example) como base para configurar permissões e regras de segurança no seu agente.

## Deploy em produção (Linux / systemd)

Exemplo genérico assumindo o repositório em `/opt/zt-financas` com um usuário dedicado `financas`:

### `/etc/systemd/system/financas-web.service`
```ini
[Unit]
Description=zT Financas Web & API
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=financas
WorkingDirectory=/opt/zt-financas
ExecStart=/opt/zt-financas/.venv/bin/python server.py --host 127.0.0.1 --port 8090
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

### `/etc/systemd/system/financas-sync.service`
```ini
[Unit]
Description=zT Financas Sync & Alerts
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=financas
WorkingDirectory=/opt/zt-financas
ExecStart=/opt/zt-financas/.venv/bin/python sync_all.py
```

### `/etc/systemd/system/financas-sync.timer`
```ini
[Unit]
Description=Executa sync do zT Financas a cada 4 horas

[Timer]
OnBootSec=2min
OnUnitActiveSec=4h
Persistent=true

[Install]
WantedBy=timers.target
```

Ative os serviços:
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now financas-web.service
sudo systemctl enable --now financas-sync.timer
```

Como o FastAPI escuta apenas em `127.0.0.1:8090`, publique via reverse proxy com HTTPS (Caddy/Nginx) e autenticação, ou em rede privada com Tailscale Serve (`tailscale serve --bg 8090`).

## Estrutura do projeto

```text
app/
  api.py              Rotas FastAPI e funções de consulta compartilhadas
  card_cycle.py       Resolução e projeção de ciclo de faturas
  categorizer.py      Motor de regras regex e detecção anti-ruído
  config.py           Carregamento tipado de variáveis de ambiente
  db.py               Conexão SQLite (WAL), migrações e upserts idempotentes
  schema.sql          Definição das tabelas e índices
  sync_pluggy.py      Conector Pluggy API v2 (contas, cartões, investimentos, tx)
  sync_wise.py        Conector Wise API e cotações FX
  telegram_alerts.py  Motor de alertas HUD e deduplicação (Kura)
  tz.py               Helpers de fuso America/Sao_Paulo
frontend/             PWA estático (HTML/CSS/JS + ECharts vendored)
tests/                Testes unitários e de integração (pytest)
docs/screenshots/     Capturas do modo demo
fin_query.py          CLI segura para consultas e escrita controlada
seed_demo.py          Gerador do banco fictício demo.db
server.py             Entrada Uvicorn/FastAPI
sync_all.py           Orquestrador de sincronização e alertas
AGENTS.md.example     Template de instruções para agentes de IA
```

## Testes

```bash
pytest -v
```

Os testes cobrem banco em modo WAL, deduplicação e proteção de edições manuais, regras e detecção de movimentações internas, paginação por cursor da Pluggy, fallback FX/SCA da Wise, ciclo de cartões, todos os gatilhos do Telegram com mock HTTP, endpoints da API, CLI `fin_query.py` e fluxos de instalação do zero.

## Licença

Distribuído sob a licença [MIT](LICENSE).
