-- Target Physical Star Schema for Microsoft SQL Server / Azure SQL Database
-- Includes staging tables, SCD Type 2 customer dimension, incremental MERGE proc,
-- watermark control table, and dead-letter quarantine table for rejected ERP rows.

IF NOT EXISTS (SELECT 1 FROM sys.schemas WHERE name = 'stg') EXEC('CREATE SCHEMA stg');
IF NOT EXISTS (SELECT 1 FROM sys.schemas WHERE name = 'dw')  EXEC('CREATE SCHEMA dw');
IF NOT EXISTS (SELECT 1 FROM sys.schemas WHERE name = 'ops') EXEC('CREATE SCHEMA ops');
GO

-- Operational watermark table read/updated by Azure Data Factory (pl_erp_incremental_load)
CREATE TABLE ops.etl_watermark (
    entity_name       NVARCHAR(64)  NOT NULL PRIMARY KEY,
    last_watermark_ts DATETIME2(3)  NOT NULL,
    last_batch_id     NVARCHAR(64)  NOT NULL,
    rows_loaded       INT           NOT NULL DEFAULT 0,
    rows_quarantined  INT           NOT NULL DEFAULT 0,
    updated_utc       DATETIME2(3)  NOT NULL DEFAULT SYSUTCDATETIME()
);

-- Dead-letter quarantine: bad rows are never silently dropped during migration
CREATE TABLE ops.quarantine_rejections (
    rejection_id      BIGINT IDENTITY(1,1) PRIMARY KEY,
    batch_id          NVARCHAR(64)  NOT NULL,
    entity_name       NVARCHAR(64)  NOT NULL,
    natural_key       NVARCHAR(64)  NULL,
    rejection_reason  NVARCHAR(255) NOT NULL,
    raw_payload       NVARCHAR(MAX) NOT NULL,
    rejected_utc      DATETIME2(3)  NOT NULL DEFAULT SYSUTCDATETIME()
);

-- SCD Type 2 Customer Dimension (preserves historical credit_tier & region changes)
CREATE TABLE dw.dim_customer (
    customer_sk       INT IDENTITY(1,1) PRIMARY KEY,
    customer_id       NVARCHAR(20)   NOT NULL,
    legal_name        NVARCHAR(150)  NOT NULL,
    region_code       NVARCHAR(16)   NOT NULL,
    credit_tier       NVARCHAR(16)   NOT NULL,
    credit_limit      DECIMAL(18,2)  NOT NULL,
    email             NVARCHAR(120)  NULL,
    record_hash       CHAR(64)       NOT NULL,
    valid_from        DATETIME2(3)   NOT NULL,
    valid_to          DATETIME2(3)   NULL,
    is_current        BIT            NOT NULL DEFAULT 1
);
CREATE INDEX ix_dim_customer_natkey ON dw.dim_customer (customer_id, is_current) INCLUDE (customer_sk, record_hash);

CREATE TABLE dw.dim_product (
    product_sk        INT IDENTITY(1,1) PRIMARY KEY,
    sku_code          NVARCHAR(24)   NOT NULL UNIQUE,
    product_name      NVARCHAR(150)  NOT NULL,
    product_line      NVARCHAR(60)   NOT NULL,
    unit_cost         DECIMAL(18,4)  NOT NULL,
    list_price        DECIMAL(18,4)  NOT NULL,
    updated_at        DATETIME2(3)   NOT NULL
);

CREATE TABLE dw.fct_orders (
    order_id          NVARCHAR(24)   NOT NULL PRIMARY KEY,
    customer_sk       INT            NOT NULL REFERENCES dw.dim_customer (customer_sk),
    product_sk        INT            NOT NULL REFERENCES dw.dim_product  (product_sk),
    order_date        DATE           NOT NULL,
    order_status      NVARCHAR(20)   NOT NULL,
    quantity          INT            NOT NULL,
    unit_price        DECIMAL(18,4)  NOT NULL,
    discount_pct      DECIMAL(6,4)   NOT NULL,
    net_order_amount  DECIMAL(18,2)  NOT NULL,
    currency_code     NCHAR(3)       NOT NULL,
    source_updated_at DATETIME2(3)   NOT NULL,
    batch_id          NVARCHAR(64)   NOT NULL
);
CREATE INDEX ix_fct_orders_date ON dw.fct_orders (order_date) INCLUDE (customer_sk, net_order_amount);

CREATE TABLE dw.fct_invoices (
    invoice_id        NVARCHAR(24)   NOT NULL PRIMARY KEY,
    order_id          NVARCHAR(24)   NOT NULL REFERENCES dw.fct_orders (order_id),
    invoice_date      DATE           NOT NULL,
    due_date          DATE           NOT NULL,
    gross_amount      DECIMAL(18,2)  NOT NULL,
    tax_amount        DECIMAL(18,2)  NOT NULL,
    net_amount        DECIMAL(18,2)  NOT NULL,
    payment_status    NVARCHAR(20)   NOT NULL,
    source_updated_at DATETIME2(3)   NOT NULL,
    batch_id          NVARCHAR(64)   NOT NULL
);
GO

-- Staging table populated by ADF Copy Activity before idempotent MERGE
CREATE TABLE stg.erp_orders_stage (
    order_id          NVARCHAR(24)   NOT NULL,
    customer_id       NVARCHAR(20)   NOT NULL,
    sku_code          NVARCHAR(24)   NOT NULL,
    order_date        DATE           NOT NULL,
    order_status      NVARCHAR(20)   NOT NULL,
    quantity          INT            NOT NULL,
    unit_price        DECIMAL(18,4)  NOT NULL,
    discount_pct      DECIMAL(6,4)   NOT NULL,
    currency_code     NCHAR(3)       NOT NULL,
    updated_at        DATETIME2(3)   NOT NULL
);
GO

-- Idempotent MERGE procedure called by ADF Stored Procedure Activity
CREATE OR ALTER PROCEDURE dw.usp_merge_orders_batch
    @batch_id NVARCHAR(64)
AS
BEGIN
    SET NOCOUNT ON;
    SET XACT_ABORT ON;

    BEGIN TRAN;

    -- Deduplicate staging rows on latest updated_at to guard against replay duplicates
    WITH deduped AS (
        SELECT
            s.order_id,
            dc.customer_sk,
            dp.product_sk,
            s.order_date,
            s.order_status,
            s.quantity,
            s.unit_price,
            s.discount_pct,
            CAST(ROUND(s.quantity * s.unit_price * (1.0 - s.discount_pct), 2) AS DECIMAL(18,2)) AS net_order_amount,
            s.currency_code,
            s.updated_at,
            ROW_NUMBER() OVER (PARTITION BY s.order_id ORDER BY s.updated_at DESC) AS rn
        FROM stg.erp_orders_stage s
        INNER JOIN dw.dim_customer dc ON dc.customer_id = s.customer_id AND dc.is_current = 1
        INNER JOIN dw.dim_product  dp ON dp.sku_code    = s.sku_code
        WHERE s.quantity > 0 AND s.unit_price >= 0
    )
    MERGE dw.fct_orders AS tgt
    USING (SELECT * FROM deduped WHERE rn = 1) AS src
       ON tgt.order_id = src.order_id
    WHEN MATCHED AND src.updated_at >= tgt.source_updated_at THEN
        UPDATE SET
            tgt.customer_sk       = src.customer_sk,
            tgt.product_sk        = src.product_sk,
            tgt.order_status      = src.order_status,
            tgt.quantity          = src.quantity,
            tgt.unit_price        = src.unit_price,
            tgt.discount_pct      = src.discount_pct,
            tgt.net_order_amount  = src.net_order_amount,
            tgt.source_updated_at = src.updated_at,
            tgt.batch_id          = @batch_id
    WHEN NOT MATCHED BY TARGET THEN
        INSERT (order_id, customer_sk, product_sk, order_date, order_status, quantity, unit_price,
                discount_pct, net_order_amount, currency_code, source_updated_at, batch_id)
        VALUES (src.order_id, src.customer_sk, src.product_sk, src.order_date, src.order_status,
                src.quantity, src.unit_price, src.discount_pct, src.net_order_amount,
                src.currency_code, src.updated_at, @batch_id);

    COMMIT TRAN;
END;
GO
