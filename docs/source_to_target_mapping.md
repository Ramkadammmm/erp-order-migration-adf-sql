# Source-to-Target Mapping & Validation Specification

## 1. Entity Mapping Overview

| Source ERP Table (3NF) | Target DW Table (Star Schema) | Load Strategy | Natural Key | Watermark Column |
| :--- | :--- | :--- | :--- | :--- |
| `erp_customers` | `dw.dim_customer` | SCD Type 2 (SHA-256 hash diff) | `customer_id` | `updated_at` |
| `erp_products` | `dw.dim_product` | SCD Type 1 Upsert (`MERGE`) | `sku_code` | `updated_at` |
| `erp_orders` | `dw.fct_orders` | Incremental `MERGE` (idempotent) | `order_id` | `updated_at` |
| `erp_invoices` | `dw.fct_invoices` | Incremental `MERGE` (idempotent) | `invoice_id` | `updated_at` |

## 2. Transformation & Business Rules

1. **Character Encoding Recovery:** Legacy ERP dumps occasionally export in Windows-1252 (`cp1252`) with accented European vendor names (`Müller & Söhne`). Readers attempt `utf-8-sig` first and fall back to `cp1252`, normalizing all target rows to UTF-8.
2. **Pre-Load Deduplication:** Duplicate natural keys within a batch drop are resolved by retaining the row with the latest `updated_at` timestamp (mirroring `ROW_NUMBER() OVER (PARTITION BY natural_key ORDER BY updated_at DESC) = 1` in T-SQL).
3. **Derived Net Order Amount:** Computed using fixed-point `Decimal` math (`ROUND_HALF_UP` to 2 decimal places) to avoid binary floating-point drift:
   `net_order_amount = ROUND(quantity * unit_price * (1 - discount_pct), 2)`
4. **SCD Type 2 Hash Comparison (`dw.dim_customer`):** Tracked attributes (`legal_name`, `region_code`, `credit_tier`, `credit_limit`, `email`) are hashed with SHA-256. When a changed hash arrives, the active record's `valid_to` is stamped with the incoming `updated_at` and `is_current` flips to `0` before inserting the new active version.

## 3. Quarantine Rejection Codes (`ops.quarantine_rejections`)

| Rejection Code | Entity | Rule Enforced |
| :--- | :--- | :--- |
| `MISSING_REQUIRED_FIELD` | `erp_customers` | `customer_id` and `legal_name` must be non-blank |
| `INVALID_CREDIT_LIMIT` | `erp_customers` | `credit_limit` must parse as numeric `>= 0` |
| `ORPHAN_CUSTOMER_FK` | `erp_orders` | `customer_id` must exist as an active row in `dim_customer` |
| `ORPHAN_PRODUCT_FK` | `erp_orders` | `sku_code` must exist in `dim_product` |
| `INVALID_ORDER_DATE` | `erp_orders` | `order_date` must be a valid ISO calendar date (`YYYY-MM-DD`) |
| `INVALID_QUANTITY` | `erp_orders` | `quantity` must be an integer `> 0` |
| `INVALID_UNIT_PRICE` | `erp_orders` | `unit_price` must be numeric `>= 0` |
| `ORPHAN_ORDER_FK` | `erp_invoices` | `order_id` must already be loaded in `fct_orders` |
| `INVOICE_TOTAL_MISMATCH` | `erp_invoices` | `ABS((gross_amount + tax_amount) - net_amount) <= 0.01` |

## 4. Sign-Off Acceptance Criteria

A batch passes reconciliation (`exit 0`) only if:
- **Count conservation holds** for every entity: `raw_rows = deduped_rows + loaded_rows + quarantined_rows`
- **Rejection rate** per entity stays at or below `5.0%`
- **Order and Invoice balance variance** between valid source rows and target DW rows is `<= $0.005`
- **Zero orphan foreign keys** exist across `fct_orders` and `fct_invoices`
