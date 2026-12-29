-- Local SQLite parity schema mirroring sql/02_target_dw_star_tsql.sql
-- Enables deterministic end-to-end local runs and automated pytest verification without Azure credentials.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS etl_watermark (
    entity_name       TEXT PRIMARY KEY,
    last_watermark_ts TEXT NOT NULL,
    last_batch_id     TEXT NOT NULL,
    rows_loaded       INTEGER NOT NULL DEFAULT 0,
    rows_quarantined  INTEGER NOT NULL DEFAULT 0,
    updated_utc       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quarantine_rejections (
    rejection_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id          TEXT NOT NULL,
    entity_name       TEXT NOT NULL,
    natural_key       TEXT,
    rejection_reason  TEXT NOT NULL,
    raw_payload       TEXT NOT NULL,
    rejected_utc      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dim_customer (
    customer_sk       INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id       TEXT NOT NULL,
    legal_name        TEXT NOT NULL,
    region_code       TEXT NOT NULL,
    credit_tier       TEXT NOT NULL,
    credit_limit      REAL NOT NULL,
    email             TEXT,
    record_hash       TEXT NOT NULL,
    valid_from        TEXT NOT NULL,
    valid_to          TEXT,
    is_current        INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS ix_dim_customer_natkey ON dim_customer (customer_id, is_current);

CREATE TABLE IF NOT EXISTS dim_product (
    product_sk        INTEGER PRIMARY KEY AUTOINCREMENT,
    sku_code          TEXT NOT NULL UNIQUE,
    product_name      TEXT NOT NULL,
    product_line      TEXT NOT NULL,
    unit_cost         REAL NOT NULL,
    list_price        REAL NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fct_orders (
    order_id          TEXT PRIMARY KEY,
    customer_sk       INTEGER NOT NULL REFERENCES dim_customer (customer_sk),
    product_sk        INTEGER NOT NULL REFERENCES dim_product  (product_sk),
    order_date        TEXT NOT NULL,
    order_status      TEXT NOT NULL,
    quantity          INTEGER NOT NULL,
    unit_price        REAL NOT NULL,
    discount_pct      REAL NOT NULL,
    net_order_amount  REAL NOT NULL,
    currency_code     TEXT NOT NULL,
    source_updated_at TEXT NOT NULL,
    batch_id          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_fct_orders_date ON fct_orders (order_date);

CREATE TABLE IF NOT EXISTS fct_invoices (
    invoice_id        TEXT PRIMARY KEY,
    order_id          TEXT NOT NULL REFERENCES fct_orders (order_id),
    invoice_date      TEXT NOT NULL,
    due_date          TEXT NOT NULL,
    gross_amount      REAL NOT NULL,
    tax_amount        REAL NOT NULL,
    net_amount        REAL NOT NULL,
    payment_status    TEXT NOT NULL,
    source_updated_at TEXT NOT NULL,
    batch_id          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_fct_invoices_order ON fct_invoices (order_id);

CREATE TABLE IF NOT EXISTS batch_audit_log (
    batch_id          TEXT NOT NULL,
    entity_name       TEXT NOT NULL,
    raw_rows          INTEGER NOT NULL,
    deduped_rows      INTEGER NOT NULL,
    loaded_rows       INTEGER NOT NULL,
    quarantined_rows  INTEGER NOT NULL,
    duration_sec      REAL NOT NULL,
    run_utc           TEXT NOT NULL,
    PRIMARY KEY (batch_id, entity_name)
);
