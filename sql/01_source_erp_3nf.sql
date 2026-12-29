-- Legacy ERP Source Schema (MySQL / Oracle-compatible 3NF OLTP layout)
-- Represents upstream order-to-cash tables extracted prior to Azure SQL DW migration.

CREATE TABLE erp_customers (
    customer_id      VARCHAR(20)  NOT NULL,
    legal_name       VARCHAR(150) NOT NULL,
    region_code      VARCHAR(16)  NOT NULL,
    credit_tier      VARCHAR(16)  NOT NULL,
    credit_limit     DECIMAL(18,2) NOT NULL,
    email            VARCHAR(120),
    is_active        TINYINT      NOT NULL DEFAULT 1,
    updated_at       TIMESTAMP    NOT NULL,
    PRIMARY KEY (customer_id)
);

CREATE TABLE erp_products (
    sku_code         VARCHAR(24)  NOT NULL,
    product_name     VARCHAR(150) NOT NULL,
    product_line     VARCHAR(60)  NOT NULL,
    unit_cost        DECIMAL(18,4) NOT NULL,
    list_price       DECIMAL(18,4) NOT NULL,
    updated_at       TIMESTAMP    NOT NULL,
    PRIMARY KEY (sku_code)
);

CREATE TABLE erp_orders (
    order_id         VARCHAR(24)  NOT NULL,
    customer_id      VARCHAR(20)  NOT NULL,
    sku_code         VARCHAR(24)  NOT NULL,
    order_date       DATE         NOT NULL,
    order_status     VARCHAR(20)  NOT NULL,
    quantity         INT          NOT NULL,
    unit_price       DECIMAL(18,4) NOT NULL,
    discount_pct     DECIMAL(6,4) NOT NULL DEFAULT 0.0000,
    currency_code    CHAR(3)      NOT NULL DEFAULT 'USD',
    updated_at       TIMESTAMP    NOT NULL,
    PRIMARY KEY (order_id),
    CONSTRAINT fk_orders_customer FOREIGN KEY (customer_id) REFERENCES erp_customers (customer_id),
    CONSTRAINT fk_orders_sku      FOREIGN KEY (sku_code)    REFERENCES erp_products  (sku_code)
);

CREATE TABLE erp_invoices (
    invoice_id       VARCHAR(24)  NOT NULL,
    order_id         VARCHAR(24)  NOT NULL,
    invoice_date     DATE         NOT NULL,
    due_date         DATE         NOT NULL,
    gross_amount     DECIMAL(18,2) NOT NULL,
    tax_amount       DECIMAL(18,2) NOT NULL,
    net_amount       DECIMAL(18,2) NOT NULL,
    payment_status   VARCHAR(20)  NOT NULL,
    updated_at       TIMESTAMP    NOT NULL,
    PRIMARY KEY (invoice_id),
    CONSTRAINT fk_invoices_order FOREIGN KEY (order_id) REFERENCES erp_orders (order_id)
);
