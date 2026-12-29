"""Post-migration reconciliation auditor & Excel sign-off workbook generator.

Checks:
  1. Count conservation: raw_rows == deduped_rows + loaded_rows + quarantined_rows
  2. Rejection rate guardrail: quarantined_rows / raw_rows <= MAX_REJECTION_RATE
  3. Financial balance parity: loaded order & invoice sums match valid source totals within $0.005
  4. Referential integrity: 0 orphan foreign keys in fct_orders and fct_invoices
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from src.config import BALANCE_TOLERANCE, DEFAULT_DB_PATH, MAX_REJECTION_RATE, RAW_DIR, REPORTS_DIR
from src.migrate import _dedup_latest, _parse_decimal, _read_csv_with_fallback


def _expected_valid_order_sum(drop_dir: Path, quarantined_keys: set[str]) -> Decimal:
    rows, _ = _read_csv_with_fallback(drop_dir / "orders.csv")
    deduped, _ = _dedup_latest(rows, "order_id")
    total = Decimal("0.00")
    for row in deduped:
        oid = (row.get("order_id") or "").strip()
        if not oid or oid in quarantined_keys:
            continue
        qty = int(row["quantity"])
        price = _parse_decimal(row["unit_price"]) or Decimal("0")
        disc = _parse_decimal(row["discount_pct"]) or Decimal("0")
        total += (Decimal(qty) * price * (Decimal("1") - disc)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return total


def _expected_valid_invoice_sum(drop_dir: Path, quarantined_keys: set[str]) -> Decimal:
    rows, _ = _read_csv_with_fallback(drop_dir / "invoices.csv")
    deduped, _ = _dedup_latest(rows, "invoice_id")
    total = Decimal("0.00")
    for row in deduped:
        inv_id = (row.get("invoice_id") or "").strip()
        if not inv_id or inv_id in quarantined_keys:
            continue
        net = _parse_decimal(row["net_amount"]) or Decimal("0")
        total += net.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return total


def reconcile_batch(
    batch_name: str,
    raw_root: Path = RAW_DIR,
    db_path: Path = DEFAULT_DB_PATH,
    reports_dir: Path = REPORTS_DIR,
) -> dict:
    drop_dir = raw_root / batch_name
    conn = sqlite3.connect(db_path)
    try:
        audit_rows = conn.execute(
            """
            SELECT entity_name, raw_rows, deduped_rows, loaded_rows, quarantined_rows, duration_sec
            FROM batch_audit_log
            WHERE batch_id = ?
            ORDER BY entity_name
            """,
            (batch_name,),
        ).fetchall()

        if not audit_rows:
            raise ValueError(f"No batch_audit_log entries found for batch_id={batch_name}")

        entity_checks = []
        all_passed = True

        for entity, raw_r, dedup_r, load_r, quar_r, dur in audit_rows:
            conserved = raw_r == (dedup_r + load_r + quar_r)
            rej_rate = (quar_r / raw_r) if raw_r else 0.0
            within_thresh = rej_rate <= MAX_REJECTION_RATE
            passed = conserved and within_thresh
            if not passed:
                all_passed = False
            entity_checks.append(
                {
                    "entity_name": entity,
                    "raw_rows": raw_r,
                    "deduped_rows": dedup_r,
                    "loaded_rows": load_r,
                    "quarantined_rows": quar_r,
                    "rejection_rate_pct": round(rej_rate * 100, 3),
                    "count_conserved": conserved,
                    "within_threshold": within_thresh,
                    "duration_sec": dur,
                    "status": "PASS" if passed else "FAIL",
                }
            )

        # Financial balance parity for this batch
        quar_orders = {
            r[0]
            for r in conn.execute(
                "SELECT natural_key FROM quarantine_rejections WHERE batch_id = ? AND entity_name = 'erp_orders' AND natural_key IS NOT NULL",
                (batch_name,),
            ).fetchall()
        }
        quar_invs = {
            r[0]
            for r in conn.execute(
                "SELECT natural_key FROM quarantine_rejections WHERE batch_id = ? AND entity_name = 'erp_invoices' AND natural_key IS NOT NULL",
                (batch_name,),
            ).fetchall()
        }

        src_order_sum = _expected_valid_order_sum(drop_dir, quar_orders)
        tgt_order_sum = Decimal(
            str(
                conn.execute(
                    "SELECT COALESCE(SUM(net_order_amount), 0) FROM fct_orders WHERE batch_id = ?",
                    (batch_name,),
                ).fetchone()[0]
            )
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        order_variance = abs(src_order_sum - tgt_order_sum)

        src_inv_sum = _expected_valid_invoice_sum(drop_dir, quar_invs)
        tgt_inv_sum = Decimal(
            str(
                conn.execute(
                    "SELECT COALESCE(SUM(net_amount), 0) FROM fct_invoices WHERE batch_id = ?",
                    (batch_name,),
                ).fetchone()[0]
            )
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        inv_variance = abs(src_inv_sum - tgt_inv_sum)

        # Warehouse-wide referential integrity check
        orphan_orders = conn.execute(
            """
            SELECT COUNT(*) FROM fct_orders o
            LEFT JOIN dim_customer c ON o.customer_sk = c.customer_sk
            LEFT JOIN dim_product  p ON o.product_sk  = p.product_sk
            WHERE c.customer_sk IS NULL OR p.product_sk IS NULL
            """
        ).fetchone()[0]
        orphan_invoices = conn.execute(
            """
            SELECT COUNT(*) FROM fct_invoices i
            LEFT JOIN fct_orders o ON i.order_id = o.order_id
            WHERE o.order_id IS NULL
            """
        ).fetchone()[0]

        finance_passed = (
            float(order_variance) <= BALANCE_TOLERANCE
            and float(inv_variance) <= BALANCE_TOLERANCE
            and orphan_orders == 0
            and orphan_invoices == 0
        )
        if not finance_passed:
            all_passed = False

        rejection_breakdown = conn.execute(
            """
            SELECT entity_name, rejection_reason, COUNT(*) AS cnt
            FROM quarantine_rejections
            WHERE batch_id = ?
            GROUP BY entity_name, rejection_reason
            ORDER BY entity_name, cnt DESC
            """,
            (batch_name,),
        ).fetchall()

        sample_rejects = conn.execute(
            """
            SELECT entity_name, natural_key, rejection_reason, raw_payload
            FROM quarantine_rejections
            WHERE batch_id = ?
            ORDER BY rejection_id
            LIMIT 100
            """,
            (batch_name,),
        ).fetchall()

        report = {
            "batch_id": batch_name,
            "overall_status": "PASS" if all_passed else "FAIL",
            "entity_checks": entity_checks,
            "financial_reconciliation": {
                "source_valid_order_total": float(src_order_sum),
                "target_loaded_order_total": float(tgt_order_sum),
                "order_variance": float(order_variance),
                "source_valid_invoice_total": float(src_inv_sum),
                "target_loaded_invoice_total": float(tgt_inv_sum),
                "invoice_variance": float(inv_variance),
                "orphan_order_fks": orphan_orders,
                "orphan_invoice_fks": orphan_invoices,
            },
            "rejection_breakdown": [
                {"entity": e, "reason": r, "count": c} for e, r, c in rejection_breakdown
            ],
        }

        reports_dir.mkdir(parents=True, exist_ok=True)
        json_out = reports_dir / f"reconciliation_{batch_name}.json"
        json_out.write_text(json.dumps(report, indent=2), encoding="utf-8")

        xlsx_out = reports_dir / f"migration_reconciliation_{batch_name}.xlsx"
        _export_excel_signoff(report, sample_rejects, xlsx_out)
        report["excel_report"] = str(xlsx_out)
        return report
    finally:
        conn.close()


def _export_excel_signoff(report: dict, sample_rejects: list[tuple], xlsx_path: Path) -> None:
    wb = Workbook()
    header_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)
    pass_fill = PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid")
    fail_fill = PatternFill(start_color="FEE2E2", end_color="FEE2E2", fill_type="solid")

    # Sheet 1: Executive Sign-Off Summary
    ws = wb.active
    ws.title = "Reconciliation_Summary"
    ws.append(["Batch ID", report["batch_id"], "Overall Status", report["overall_status"]])
    ws.append([])

    headers = [
        "Entity",
        "Raw Rows",
        "Deduped",
        "Loaded",
        "Quarantined",
        "Rejection %",
        "Count Conserved",
        "Duration (s)",
        "Status",
    ]
    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=3, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center")

    for row in report["entity_checks"]:
        ws.append(
            [
                row["entity_name"],
                row["raw_rows"],
                row["deduped_rows"],
                row["loaded_rows"],
                row["quarantined_rows"],
                row["rejection_rate_pct"],
                str(row["count_conserved"]),
                row["duration_sec"],
                row["status"],
            ]
        )
        status_cell = ws.cell(row=ws.max_row, column=9)
        status_cell.fill = pass_fill if row["status"] == "PASS" else fail_fill

    ws.append([])
    fin = report["financial_reconciliation"]
    ws.append(["Financial & Integrity Check", "Source Valid Total", "Target DW Total", "Variance", "Orphan FKs"])
    for col_idx in range(1, 6):
        cell = ws.cell(row=ws.max_row, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
    ws.append(["Orders (net_order_amount)", fin["source_valid_order_total"], fin["target_loaded_order_total"], fin["order_variance"], fin["orphan_order_fks"]])
    ws.append(["Invoices (net_amount)", fin["source_valid_invoice_total"], fin["target_loaded_invoice_total"], fin["invoice_variance"], fin["orphan_invoice_fks"]])

    for col in ws.columns:
        width = max(len(str(c.value or "")) for c in col) + 3
        ws.column_dimensions[col[0].column_letter].width = min(width, 36)

    # Sheet 2: Rejection Root-Cause Breakdown
    ws2 = wb.create_sheet("Quarantine_Breakdown")
    ws2.append(["Entity", "Rejection Reason", "Rejected Rows"])
    for col_idx in range(1, 4):
        ws2.cell(row=1, column=col_idx).fill = header_fill
        ws2.cell(row=1, column=col_idx).font = header_font
    for item in report["rejection_breakdown"]:
        ws2.append([item["entity"], item["reason"], item["count"]])

    # Sheet 3: Exception Samples (for Data Stewards / IT Triage)
    ws3 = wb.create_sheet("Exception_Samples")
    ws3.append(["Entity", "Natural Key", "Rejection Reason", "Raw Payload"])
    for col_idx in range(1, 5):
        ws3.cell(row=1, column=col_idx).fill = header_fill
        ws3.cell(row=1, column=col_idx).font = header_font
    for rec in sample_rejects:
        ws3.append(list(rec))

    wb.save(xlsx_path)


def main() -> None:
    parser = argparse.ArgumentParser(description="Reconcile a migrated ERP batch and export Excel sign-off.")
    parser.add_argument("--batch", default="day1_initial")
    parser.add_argument("--raw-dir", type=Path, default=RAW_DIR)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--reports-dir", type=Path, default=REPORTS_DIR)
    args = parser.parse_args()

    report = reconcile_batch(args.batch, raw_root=args.raw_dir, db_path=args.db, reports_dir=args.reports_dir)
    print(json.dumps(report, indent=2))
    sys.exit(0 if report["overall_status"] == "PASS" else 2)


if __name__ == "__main__":
    main()
