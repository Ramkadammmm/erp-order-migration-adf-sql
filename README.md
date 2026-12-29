# ERP Order-to-Cash Migration Pipeline (Azure Data Factory, SQL Server, Python & Bash)

A practical migration and reconciliation workflow for moving legacy 3NF ERP order-to-cash tables (`erp_customers`, `erp_products`, `erp_orders`, `erp_invoices`) into a dimensional Star Schema on Microsoft SQL Server / Azure SQL Database.

I built this repository to cover the failure modes that routinely break real database migrations—character encoding mismatches (`cp1252` vs. UTF-8), duplicate replay drops, orphan foreign keys, arithmetic mismatches on invoice totals, and non-idempotent reruns—while keeping the entire pipeline runnable and testable locally without needing live Azure credentials.

## Architecture & Repository Layout

```text
erp-order-migration-adf-sql/
├── adf/
│   ├── linked_services/
│   │   ├── ls_legacy_erp_mysql.json         # SHIR connection to on-prem MySQL ERP
│   │   └── ls_azure_sql_dw.json             # Managed Identity sink to Azure SQL DW
│   └── pipelines/
│       └── pl_erp_incremental_load.json     # Watermark Lookup -> Copy -> MERGE proc -> Watermark update
├── sql/
│   ├── 01_source_erp_3nf.sql                # Legacy 3NF OLTP source schema (MySQL/Oracle compatible)
│   ├── 02_target_dw_star_tsql.sql           # Target SQL Server / Azure SQL Star Schema, SCD2, MERGE proc
│   └── 03_local_sqlite_schema.sql           # Local SQLite parity schema for offline execution & CI tests
├── scripts/
│   └── run_migration.sh                     # Linux/WSL cron wrapper (pre-flight checks, exit codes, log rotation)
├── src/
│   ├── config.py                            # Thresholds, valid enums, and default paths
│   ├── generate_erp_dump.py                 # Generates messy Day-1 initial + Day-2 incremental drops
│   ├── migrate.py                           # Encoding recovery, dedup, quarantine, SCD2, idempotent UPSERT
│   └── reconcile.py                         # Count conservation, $0.00 balance checks, openpyxl sign-off report
├── tests/
│   └── test_migration.py                    # 5 pytest integration tests (encoding, quarantine, SCD2, idempotency)
└── docs/
    └── source_to_target_mapping.md          # Field mappings, business rules, and rejection codes
```

## Key Engineering Decisions

- **Quarantine instead of silent drops:** Any row failing referential integrity (`ORPHAN_CUSTOMER_FK`, `ORPHAN_ORDER_FK`), domain rules (`INVALID_QUANTITY`, `INVALID_ORDER_DATE`), or invoice arithmetic (`INVOICE_TOTAL_MISMATCH`) is written with its raw JSON payload into `quarantine_rejections` rather than discarded.
- **SCD Type 2 via SHA-256 attribute hashing:** `dim_customer` hashes tracked business columns (`legal_name`, `region_code`, `credit_tier`, `credit_limit`, `email`). On change, the active row is closed (`valid_to = updated_at, is_current = 0`) and a new surrogate key row is inserted.
- **Idempotent batch replays:** Re-running a failed or retried incremental drop (`day2_delta`) updates only when `incoming.updated_at >= existing.source_updated_at` and resets batch quarantine rows before re-inserting, preventing duplicate facts or double-counted balances.
- **Fixed-point financial math:** All monetary calculations use Python `Decimal` (`ROUND_HALF_UP`) and SQL `DECIMAL(18,2)` / `DECIMAL(18,4)` to avoid binary floating-point drift during balance reconciliation.

## Observed Local Run Results (Python 3.11.9)

Total raw records processed across `day1_initial` + `day2_delta`: **45,671 rows** (~0.95s local SQLite runtime).

| Batch | Entity | Raw | Deduped | Loaded | Quarantined | Rejection % | Balance Variance | Status |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | :---: |
| `day1_initial` | `erp_customers` (`cp1252`) | 1,225 | 18 | 1,200 | 7 | 0.571% | N/A | PASS |
| `day1_initial` | `erp_products` | 180 | 0 | 180 | 0 | 0.000% | N/A | PASS |
| `day1_initial` | `erp_orders` | 24,108 | 45 | 24,000 | 63 | 0.261% | 0.00 | PASS |
| `day1_initial` | `erp_invoices` | 19,583 | 0 | 19,558 | 25 | 0.128% | 0.00 | PASS |
| `day2_delta` | `erp_customers` (25 SCD2) | 35 | 0 | 35 | 0 | 0.000% | N/A | PASS |
| `day2_delta` | `erp_products` | 5 | 0 | 5 | 0 | 0.000% | N/A | PASS |
| `day2_delta` | `erp_orders` | 285 | 0 | 280 | 5 | 1.754% | 0.00 | PASS |
| `day2_delta` | `erp_invoices` | 250 | 0 | 250 | 0 | 0.000% | 0.00 | PASS |

Reconciliation exports a 3-tab Excel sign-off workbook (`Reconciliation_Summary`, `Quarantine_Breakdown`, `Exception_Samples`) under `reports/`.

## How to Run Locally

```bash
pip install -r requirements.txt

# 1. Generate Day-1 initial dump (includes cp1252 encoding & injected defects) and Day-2 delta
python -m src.generate_erp_dump

# 2. Run Day-1 migration and reconciliation
python -m src.migrate --batch day1_initial
python -m src.reconcile --batch day1_initial

# 3. Run Day-2 incremental delta (SCD Type 2 + late-arriving order updates)
python -m src.migrate --batch day2_delta
python -m src.reconcile --batch day2_delta

# 4. Run automated verification tests (5 passed in ~0.7s)
python -m pytest tests/ -v
```

On Linux/WSL, the end-to-end batch wrapper can be invoked directly (returns exit code `0` on pass, `1` on missing input, `2` on reconciliation failure):

```bash
chmod +x scripts/run_migration.sh
./scripts/run_migration.sh day1_initial
```

## Known Limitations & Trade-Offs

- **Local execution uses SQLite for portability:** The target production DDL and `MERGE` stored procedure in `sql/02_target_dw_star_tsql.sql` are written for Microsoft SQL Server / Azure SQL Database, while `src/migrate.py` runs against `sql/03_local_sqlite_schema.sql` so anyone can clone and verify the full workflow offline without provisioning paid Azure resources.
- **ADF templates are deployment artifacts:** The JSON definitions under `adf/` are structured for Azure Data Factory Git integration / ARM deployment; local runs simulate the same watermark + staging + idempotent merge sequence via `src/migrate.py` and `scripts/run_migration.sh`.
- **Single-currency aggregation check:** Balance reconciliation verifies exact numeric parity per batch; multi-currency FX conversion (`currency_code` → reporting USD via a daily FX rate table) is intentionally left out of scope for this migration validator.
