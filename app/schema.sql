-- zT Finanças SQLite schema (WAL + foreign keys enabled by app/db.py)

CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    external_id TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('pluggy', 'wise', 'manual')),
    institution_name TEXT NOT NULL,
    name TEXT NOT NULL,
    account_type TEXT NOT NULL CHECK (account_type IN ('BANK', 'CREDIT', 'SAVINGS', 'MULTI_CURRENCY')),
    subtype TEXT,
    currency_code TEXT NOT NULL DEFAULT 'BRL',
    balance REAL NOT NULL DEFAULT 0.0,
    credit_limit REAL,
    available_credit_limit REAL,
    balance_close_date TEXT,
    balance_due_date TEXT,
    custom_close_day INTEGER CHECK (custom_close_day IS NULL OR (custom_close_day >= 1 AND custom_close_day <= 31)),
    custom_due_day INTEGER CHECK (custom_due_day IS NULL OR (custom_due_day >= 1 AND custom_due_day <= 31)),
    last_sync_at TEXT,
    raw_json TEXT,
    UNIQUE (source, external_id)
);

CREATE TABLE IF NOT EXISTS investments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    external_id TEXT NOT NULL,
    source TEXT NOT NULL,
    institution_name TEXT NOT NULL,
    name TEXT NOT NULL,
    investment_type TEXT,
    subtype TEXT,
    currency_code TEXT NOT NULL DEFAULT 'BRL',
    balance REAL NOT NULL DEFAULT 0.0,
    amount_original REAL,
    annual_rate REAL,
    due_date TEXT,
    last_sync_at TEXT,
    raw_json TEXT,
    UNIQUE (source, external_id)
);

CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    external_id TEXT NOT NULL,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    date TEXT NOT NULL,
    description TEXT,
    description_raw TEXT,
    amount REAL NOT NULL,
    currency_code TEXT NOT NULL DEFAULT 'BRL',
    tx_type TEXT NOT NULL CHECK (tx_type IN ('CREDIT', 'DEBIT')),
    status TEXT,
    category_raw TEXT,
    category TEXT,
    category_manual INTEGER NOT NULL DEFAULT 0 CHECK (category_manual IN (0, 1)),
    tags_json TEXT NOT NULL DEFAULT '[]',
    is_internal_transfer INTEGER NOT NULL DEFAULT 0 CHECK (is_internal_transfer IN (0, 1)),
    transfer_manual INTEGER NOT NULL DEFAULT 0 CHECK (transfer_manual IN (0, 1)),
    transfer_pair_id INTEGER REFERENCES transactions(id) ON DELETE SET NULL,
    installment_number INTEGER,
    total_installments INTEGER,
    raw_json TEXT,
    UNIQUE (source, external_id)
);

CREATE TABLE IF NOT EXISTS category_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pattern TEXT NOT NULL UNIQUE,
    category TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 100,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1))
);

CREATE TABLE IF NOT EXISTS budgets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL,
    monthly_limit REAL NOT NULL,
    currency_code TEXT NOT NULL DEFAULT 'BRL',
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    UNIQUE (category, currency_code)
);

CREATE TABLE IF NOT EXISTS goals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    target_amount REAL NOT NULL,
    current_amount REAL NOT NULL DEFAULT 0.0,
    target_date TEXT,
    linked_investment_filter TEXT,
    status TEXT NOT NULL DEFAULT 'active'
);

CREATE TABLE IF NOT EXISTS fx_rates (
    currency_pair TEXT PRIMARY KEY,
    rate REAL NOT NULL,
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    source TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ok', 'partial', 'error')),
    accounts_synced INTEGER NOT NULL DEFAULT 0,
    investments_synced INTEGER NOT NULL DEFAULT 0,
    transactions_new INTEGER NOT NULL DEFAULT 0,
    transactions_updated INTEGER NOT NULL DEFAULT 0,
    message TEXT
);

CREATE TABLE IF NOT EXISTS ignored_recurring (
    pattern_key TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS alert_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_key TEXT NOT NULL UNIQUE,
    alert_type TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    payload_summary TEXT
);

CREATE INDEX IF NOT EXISTS idx_accounts_source ON accounts(source);
CREATE INDEX IF NOT EXISTS idx_investments_source ON investments(source);
CREATE INDEX IF NOT EXISTS idx_transactions_account_date ON transactions(account_id, date);
CREATE INDEX IF NOT EXISTS idx_transactions_date ON transactions(date);
CREATE INDEX IF NOT EXISTS idx_transactions_internal_date
    ON transactions(is_internal_transfer, date);
CREATE INDEX IF NOT EXISTS idx_transactions_category ON transactions(category);
CREATE INDEX IF NOT EXISTS idx_transactions_manual_flags
    ON transactions(category_manual, transfer_manual);
CREATE INDEX IF NOT EXISTS idx_transactions_transfer_lookup
    ON transactions(currency_code, is_internal_transfer, date);
CREATE INDEX IF NOT EXISTS idx_sync_logs_source_id ON sync_logs(source, id DESC);
CREATE INDEX IF NOT EXISTS idx_alert_history_type_sent
    ON alert_history(alert_type, sent_at DESC);
