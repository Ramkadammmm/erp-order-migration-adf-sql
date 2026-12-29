#!/usr/bin/env bash
# Nightly ERP migration wrapper for Linux / WSL cron execution.
# Validates incoming flat-file drops, runs Python migration + reconciliation,
# archives processed drops, and returns explicit exit codes for scheduler alerting.
#
# Exit codes:
#   0 = migration + reconciliation passed within quarantine threshold
#   1 = missing input files or runtime failure
#   2 = reconciliation variance or rejection rate breached threshold

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BATCH_NAME="${1:-day1_initial}"
DROP_DIR="${ROOT_DIR}/data/raw/${BATCH_NAME}"
ARCHIVE_DIR="${ROOT_DIR}/data/archive"
LOG_DIR="${ROOT_DIR}/logs"
DB_PATH="${ROOT_DIR}/data/warehouse/erp_dw.sqlite"
PYTHON_BIN="${PYTHON_BIN:-python3}"

mkdir -p "${LOG_DIR}" "${ARCHIVE_DIR}" "$(dirname "${DB_PATH}")"

RUN_TS="$(date -u +%Y%m%dT%H%M%SZ)"
LOG_FILE="${LOG_DIR}/migration_${BATCH_NAME}_${RUN_TS}.log"

log() {
  printf '[%s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" | tee -a "${LOG_FILE}"
}

# Rotate logs older than 14 days
find "${LOG_DIR}" -type f -name 'migration_*.log' -mtime +14 -delete 2>/dev/null || true

log "Starting ERP migration batch=${BATCH_NAME} drop_dir=${DROP_DIR}"

REQUIRED_FILES=(customers.csv products.csv orders.csv invoices.csv)
for fname in "${REQUIRED_FILES[@]}"; do
  fpath="${DROP_DIR}/${fname}"
  if [[ ! -s "${fpath}" ]]; then
    log "ERROR: Required file missing or empty: ${fpath}"
    exit 1
  fi
  line_count=$(wc -l < "${fpath}")
  log "Pre-flight check OK: ${fname} (${line_count} lines)"
done

log "Running ETL migration (SCD Type 2 + idempotent UPSERT + quarantine)..."
"${PYTHON_BIN}" -m src.migrate --batch "${BATCH_NAME}" --db "${DB_PATH}" 2>&1 | tee -a "${LOG_FILE}"

log "Running post-migration reconciliation and Excel sign-off export..."
set +e
"${PYTHON_BIN}" -m src.reconcile --batch "${BATCH_NAME}" --db "${DB_PATH}" 2>&1 | tee -a "${LOG_FILE}"
RECON_RC=$?
set -e

if [[ "${RECON_RC}" -ne 0 ]]; then
  log "ALERT: Reconciliation failed (exit=${RECON_RC}). Skipping archive for manual triage."
  exit 2
fi

if [[ "${ARCHIVE_AFTER_RUN:-false}" == "true" ]]; then
  tar -czf "${ARCHIVE_DIR}/${BATCH_NAME}_${RUN_TS}.tar.gz" -C "${DROP_DIR}" .
  log "Archived processed drop to ${ARCHIVE_DIR}/${BATCH_NAME}_${RUN_TS}.tar.gz"
fi

log "Batch ${BATCH_NAME} completed cleanly."
exit 0
