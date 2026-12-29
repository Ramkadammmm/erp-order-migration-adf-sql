from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
RAW_DIR = DATA_DIR / "raw"
WAREHOUSE_DIR = DATA_DIR / "warehouse"
REPORTS_DIR = ROOT_DIR / "reports"
SQL_DIR = ROOT_DIR / "sql"

DEFAULT_DB_PATH = WAREHOUSE_DIR / "erp_dw.sqlite"
LOCAL_SCHEMA_SQL = SQL_DIR / "03_local_sqlite_schema.sql"

# Acceptable maximum quarantine share before triggering a non-zero reconciliation alert
MAX_REJECTION_RATE = 0.05
BALANCE_TOLERANCE = 0.005

VALID_ORDER_STATUSES = {"OPEN", "SHIPPED", "COMPLETED", "CANCELLED"}
VALID_PAYMENT_STATUSES = {"PENDING", "PAID", "PARTIAL", "VOID"}
VALID_CURRENCIES = {"USD", "EUR", "GBP", "INR"}
