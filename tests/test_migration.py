"""End-to-end migration verification suite.

Tests real failure modes encountered during legacy ERP -> Azure SQL migrations:
  1. Legacy Windows-1252 encoding recovery without mojibake
  2. Count conservation (raw == deduped + loaded + quarantined)
  3. Quarantine routing (orphan FKs, bad quantities, invoice total mismatches)
  4. SCD Type 2 version history on Day-2 customer credit tier changes
  5. Strict idempotency (re-running Day-2 delta creates zero duplicate facts/versions)
  6. Financial balance parity ($0.00 variance) & Excel sign-off export
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from src.generate_erp_dump import generate_batches
from src.migrate import migrate_batch
from src.reconcile import reconcile_batch


@pytest.fixture(scope="module")
def migrated_env(tmp_path_factory: pytest.TempPathFactory) -> dict:
    root = tmp_path_factory.mktemp("erp_mig")
    raw_dir = root / "raw"
    db_path = root / "erp_dw.sqlite"
    reports_dir = root / "reports"

    counts = generate_batches(out_root=raw_dir, num_customers=200, num_products=40, num_orders=2000, seed=7)
    day1_res = migrate_batch("day1_initial", raw_root=raw_dir, db_path=db_path)
    day1_recon = reconcile_batch("day1_initial", raw_root=raw_dir, db_path=db_path, reports_dir=reports_dir)

    day2_res = migrate_batch("day2_delta", raw_root=raw_dir, db_path=db_path)
    day2_recon = reconcile_batch("day2_delta", raw_root=raw_dir, db_path=db_path, reports_dir=reports_dir)

    return {
        "raw_dir": raw_dir,
        "db_path": db_path,
        "reports_dir": reports_dir,
        "counts": counts,
        "day1_res": day1_res,
        "day1_recon": day1_recon,
        "day2_res": day2_res,
        "day2_recon": day2_recon,
    }


def test_cp1252_encoding_recovered(migrated_env: dict) -> None:
    assert migrated_env["day1_res"]["erp_customers"]["encoding"] == "cp1252"
    conn = sqlite3.connect(migrated_env["db_path"])
    try:
        names = [r[0] for r in conn.execute("SELECT legal_name FROM dim_customer WHERE legal_name LIKE '%M%ller%'").fetchall()]
        assert len(names) > 0
        assert all("Müller & Söhne" in n for n in names)
    finally:
        conn.close()


def test_day1_and_day2_reconciliation_pass(migrated_env: dict) -> None:
    for key in ("day1_recon", "day2_recon"):
        rec = migrated_env[key]
        assert rec["overall_status"] == "PASS"
        assert rec["financial_reconciliation"]["order_variance"] == 0.0
        assert rec["financial_reconciliation"]["invoice_variance"] == 0.0
        assert rec["financial_reconciliation"]["orphan_order_fks"] == 0
        assert rec["financial_reconciliation"]["orphan_invoice_fks"] == 0
        assert Path(rec["excel_report"]).exists()


def test_quarantine_captures_injected_defects(migrated_env: dict) -> None:
    conn = sqlite3.connect(migrated_env["db_path"])
    try:
        reasons = dict(
            conn.execute(
                "SELECT rejection_reason, COUNT(*) FROM quarantine_rejections WHERE batch_id = 'day1_initial' GROUP BY rejection_reason"
            ).fetchall()
        )
        assert reasons.get("ORPHAN_CUSTOMER_FK", 0) == 35
        assert reasons.get("ORPHAN_ORDER_FK", 0) == 16
        assert reasons.get("INVOICE_TOTAL_MISMATCH", 0) == 9
        assert reasons.get("MISSING_REQUIRED_FIELD", 0) == 7
        assert (
            reasons.get("INVALID_QUANTITY", 0)
            + reasons.get("INVALID_UNIT_PRICE", 0)
            + reasons.get("INVALID_ORDER_DATE", 0)
            == 28
        )
    finally:
        conn.close()


def test_scd_type2_tracks_customer_tier_history(migrated_env: dict) -> None:
    conn = sqlite3.connect(migrated_env["db_path"])
    try:
        # Day-2 mutates 25 existing customers -> each must have 1 closed row + 1 active row
        closed_rows = conn.execute("SELECT COUNT(*) FROM dim_customer WHERE is_current = 0 AND valid_to IS NOT NULL").fetchone()[0]
        active_rows = conn.execute("SELECT COUNT(*) FROM dim_customer WHERE is_current = 1 AND valid_to IS NULL").fetchone()[0]
        assert closed_rows == 25
        assert active_rows == 210  # 200 day-1 + 10 new day-2 customers
    finally:
        conn.close()


def test_replay_idempotency_produces_zero_duplicates(migrated_env: dict) -> None:
    db_path = migrated_env["db_path"]
    raw_dir = migrated_env["raw_dir"]

    conn = sqlite3.connect(db_path)
    before_orders = conn.execute("SELECT COUNT(*), ROUND(SUM(net_order_amount), 2) FROM fct_orders").fetchone()
    before_custs = conn.execute("SELECT COUNT(*) FROM dim_customer").fetchone()[0]
    before_quar = conn.execute("SELECT COUNT(*) FROM quarantine_rejections WHERE batch_id = 'day2_delta'").fetchone()[0]
    conn.close()

    # Re-run day2_delta a second time to simulate ADF retry / replay
    migrate_batch("day2_delta", raw_root=raw_dir, db_path=db_path)

    conn = sqlite3.connect(db_path)
    after_orders = conn.execute("SELECT COUNT(*), ROUND(SUM(net_order_amount), 2) FROM fct_orders").fetchone()
    after_custs = conn.execute("SELECT COUNT(*) FROM dim_customer").fetchone()[0]
    after_quar = conn.execute("SELECT COUNT(*) FROM quarantine_rejections WHERE batch_id = 'day2_delta'").fetchone()[0]
    conn.close()

    assert after_orders == before_orders
    assert after_custs == before_custs
    assert after_quar == before_quar
