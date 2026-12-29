"""End-to-end ERP migration runner (encoding recovery, dedup, quarantine, SCD Type 2, MERGE)."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sqlite3
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

from src.config import (
    DEFAULT_DB_PATH,
    LOCAL_SCHEMA_SQL,
    RAW_DIR,
    VALID_CURRENCIES,
    VALID_ORDER_STATUSES,
    VALID_PAYMENT_STATUSES,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _read_csv_with_fallback(path: Path) -> tuple[list[dict[str, str]], str]:
    """Read UTF-8 first; gracefully recover legacy Windows-1252 ERP dumps."""
    for enc in ("utf-8-sig", "cp1252"):
        try:
            with path.open("r", newline="", encoding=enc) as f:
                return list(csv.DictReader(f)), enc
        except UnicodeDecodeError:
            continue
    raise UnicodeDecodeError("utf-8/cp1252", b"", 0, 1, f"Unable to decode {path}")


def _valid_date(val: str) -> bool:
    try:
        datetime.strptime(val, "%Y-%m-%d")
        return True
    except (ValueError, TypeError):
        return False


def _parse_decimal(val: str) -> Decimal | None:
    try:
        return Decimal(val.strip())
    except (InvalidOperation, AttributeError):
        return None


def _customer_hash(row: dict[str, str]) -> str:
    payload = "|".join(
        [
            row["legal_name"].strip(),
            row["region_code"].strip(),
            row["credit_tier"].strip(),
            f"{Decimal(row['credit_limit']):.2f}",
            (row.get("email") or "").strip().lower(),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _dedup_latest(rows: list[dict[str, str]], key_col: str) -> tuple[list[dict[str, str]], int]:
    latest: dict[str, dict[str, str]] = {}
    dups = 0
    for row in rows:
        key = (row.get(key_col) or "").strip()
        if not key:
            # Let downstream validator quarantine blank keys rather than collapsing them
            latest[f"__BLANK__{id(row)}"] = row
            continue
        if key in latest:
            dups += 1
            if (row.get("updated_at") or "") >= (latest[key].get("updated_at") or ""):
                latest[key] = row
        else:
            latest[key] = row
    return list(latest.values()), dups


def _record_quarantine(
    conn: sqlite3.Connection,
    batch_id: str,
    entity_name: str,
    natural_key: str | None,
    reason: str,
    row: dict[str, str],
) -> None:
    conn.execute(
        """
        INSERT INTO quarantine_rejections (batch_id, entity_name, natural_key, rejection_reason, raw_payload, rejected_utc)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (batch_id, entity_name, natural_key, reason, json.dumps(row, ensure_ascii=False), _utc_now()),
    )


def _update_watermark_and_audit(
    conn: sqlite3.Connection,
    batch_id: str,
    entity_name: str,
    raw_count: int,
    deduped_count: int,
    loaded_count: int,
    quarantined_count: int,
    max_ts: str,
    duration_sec: float,
) -> None:
    now = _utc_now()
    conn.execute(
        """
        INSERT INTO etl_watermark (entity_name, last_watermark_ts, last_batch_id, rows_loaded, rows_quarantined, updated_utc)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(entity_name) DO UPDATE SET
            last_watermark_ts = CASE WHEN excluded.last_watermark_ts > etl_watermark.last_watermark_ts
                                     THEN excluded.last_watermark_ts ELSE etl_watermark.last_watermark_ts END,
            last_batch_id     = excluded.last_batch_id,
            rows_loaded       = excluded.rows_loaded,
            rows_quarantined  = excluded.rows_quarantined,
            updated_utc       = excluded.updated_utc
        """,
        (entity_name, max_ts, batch_id, loaded_count, quarantined_count, now),
    )
    conn.execute(
        """
        INSERT INTO batch_audit_log
            (batch_id, entity_name, raw_rows, deduped_rows, loaded_rows, quarantined_rows, duration_sec, run_utc)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(batch_id, entity_name) DO UPDATE SET
            raw_rows         = excluded.raw_rows,
            deduped_rows     = excluded.deduped_rows,
            loaded_rows      = excluded.loaded_rows,
            quarantined_rows = excluded.quarantined_rows,
            duration_sec     = excluded.duration_sec,
            run_utc          = excluded.run_utc
        """,
        (batch_id, entity_name, raw_count, deduped_count, loaded_count, quarantined_count, round(duration_sec, 4), now),
    )


def init_warehouse(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.executescript(LOCAL_SCHEMA_SQL.read_text(encoding="utf-8"))
    return conn


def migrate_batch(batch_name: str, raw_root: Path = RAW_DIR, db_path: Path = DEFAULT_DB_PATH) -> dict[str, dict]:
    drop_dir = raw_root / batch_name
    if not drop_dir.exists():
        raise FileNotFoundError(f"Batch directory not found: {drop_dir}")

    conn = init_warehouse(db_path)
    summary: dict[str, dict] = {}

    try:
        # Clear any prior quarantine rows for this exact batch_id so re-runs stay idempotent
        conn.execute("DELETE FROM quarantine_rejections WHERE batch_id = ?", (batch_name,))

        # --- 1. Customers (SCD Type 2) ---
        t0 = time.perf_counter()
        raw_custs, cust_enc = _read_csv_with_fallback(drop_dir / "customers.csv")
        dedup_custs, cust_dups = _dedup_latest(raw_custs, "customer_id")
        loaded = quarantined = scd2_versions = 0
        max_ts = "1900-01-01 00:00:00"

        for row in dedup_custs:
            cid = (row.get("customer_id") or "").strip()
            name = (row.get("legal_name") or "").strip()
            limit_dec = _parse_decimal(row.get("credit_limit", ""))
            if not cid or not name:
                _record_quarantine(conn, batch_name, "erp_customers", cid or None, "MISSING_REQUIRED_FIELD", row)
                quarantined += 1
                continue
            if limit_dec is None or limit_dec < 0:
                _record_quarantine(conn, batch_name, "erp_customers", cid, "INVALID_CREDIT_LIMIT", row)
                quarantined += 1
                continue

            rec_hash = _customer_hash(row)
            upd_ts = row["updated_at"].strip()
            max_ts = max(max_ts, upd_ts)

            existing = conn.execute(
                "SELECT customer_sk, record_hash FROM dim_customer WHERE customer_id = ? AND is_current = 1",
                (cid,),
            ).fetchone()

            if existing is None:
                conn.execute(
                    """
                    INSERT INTO dim_customer
                        (customer_id, legal_name, region_code, credit_tier, credit_limit, email, record_hash, valid_from, valid_to, is_current)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, 1)
                    """,
                    (cid, name, row["region_code"].strip(), row["credit_tier"].strip(), float(limit_dec), row.get("email", "").strip(), rec_hash, upd_ts),
                )
                loaded += 1
            elif existing[1] != rec_hash:
                # Close old version and open new SCD Type 2 version
                conn.execute(
                    "UPDATE dim_customer SET valid_to = ?, is_current = 0 WHERE customer_sk = ?",
                    (upd_ts, existing[0]),
                )
                conn.execute(
                    """
                    INSERT INTO dim_customer
                        (customer_id, legal_name, region_code, credit_tier, credit_limit, email, record_hash, valid_from, valid_to, is_current)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, 1)
                    """,
                    (cid, name, row["region_code"].strip(), row["credit_tier"].strip(), float(limit_dec), row.get("email", "").strip(), rec_hash, upd_ts),
                )
                loaded += 1
                scd2_versions += 1
            else:
                # Unchanged replay row (idempotent no-op, still counts as valid processed record)
                loaded += 1

        dur = time.perf_counter() - t0
        _update_watermark_and_audit(conn, batch_name, "erp_customers", len(raw_custs), cust_dups, loaded, quarantined, max_ts, dur)
        summary["erp_customers"] = {
            "encoding": cust_enc,
            "raw": len(raw_custs),
            "deduped": cust_dups,
            "loaded": loaded,
            "quarantined": quarantined,
            "scd2_new_versions": scd2_versions,
            "duration_sec": round(dur, 3),
        }

        # --- 2. Products (SCD Type 1 Upsert) ---
        t0 = time.perf_counter()
        raw_prods, _ = _read_csv_with_fallback(drop_dir / "products.csv")
        dedup_prods, prod_dups = _dedup_latest(raw_prods, "sku_code")
        loaded = quarantined = 0
        max_ts = "1900-01-01 00:00:00"

        for row in dedup_prods:
            sku = (row.get("sku_code") or "").strip()
            cost = _parse_decimal(row.get("unit_cost", ""))
            price = _parse_decimal(row.get("list_price", ""))
            if not sku or cost is None or price is None or cost < 0 or price < 0:
                _record_quarantine(conn, batch_name, "erp_products", sku or None, "INVALID_PRODUCT_PRICING", row)
                quarantined += 1
                continue
            upd_ts = row["updated_at"].strip()
            max_ts = max(max_ts, upd_ts)
            conn.execute(
                """
                INSERT INTO dim_product (sku_code, product_name, product_line, unit_cost, list_price, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(sku_code) DO UPDATE SET
                    product_name = excluded.product_name,
                    product_line = excluded.product_line,
                    unit_cost    = excluded.unit_cost,
                    list_price   = excluded.list_price,
                    updated_at   = excluded.updated_at
                """,
                (sku, row["product_name"].strip(), row["product_line"].strip(), float(cost), float(price), upd_ts),
            )
            loaded += 1

        dur = time.perf_counter() - t0
        _update_watermark_and_audit(conn, batch_name, "erp_products", len(raw_prods), prod_dups, loaded, quarantined, max_ts, dur)
        summary["erp_products"] = {
            "raw": len(raw_prods),
            "deduped": prod_dups,
            "loaded": loaded,
            "quarantined": quarantined,
            "duration_sec": round(dur, 3),
        }

        # Build fast lookup maps for current surrogate keys
        cust_sk_map = dict(
            conn.execute("SELECT customer_id, customer_sk FROM dim_customer WHERE is_current = 1").fetchall()
        )
        prod_sk_map = dict(conn.execute("SELECT sku_code, product_sk FROM dim_product").fetchall())

        # --- 3. Orders (Idempotent Fact MERGE + Quarantine) ---
        t0 = time.perf_counter()
        raw_orders, _ = _read_csv_with_fallback(drop_dir / "orders.csv")
        dedup_orders, order_dups = _dedup_latest(raw_orders, "order_id")
        loaded = quarantined = 0
        max_ts = "1900-01-01 00:00:00"
        valid_order_tuples = []

        for row in dedup_orders:
            oid = (row.get("order_id") or "").strip()
            cid = (row.get("customer_id") or "").strip()
            sku = (row.get("sku_code") or "").strip()
            status = (row.get("order_status") or "").strip().upper()
            curr = (row.get("currency_code") or "").strip().upper()

            try:
                qty = int(row.get("quantity", ""))
            except ValueError:
                qty = -1
            price = _parse_decimal(row.get("unit_price", ""))
            disc = _parse_decimal(row.get("discount_pct", ""))

            reason = None
            if not oid:
                reason = "MISSING_ORDER_ID"
            elif cid not in cust_sk_map:
                reason = "ORPHAN_CUSTOMER_FK"
            elif sku not in prod_sk_map:
                reason = "ORPHAN_PRODUCT_FK"
            elif not _valid_date(row.get("order_date", "")):
                reason = "INVALID_ORDER_DATE"
            elif qty <= 0:
                reason = "INVALID_QUANTITY"
            elif price is None or price < 0:
                reason = "INVALID_UNIT_PRICE"
            elif disc is None or disc < 0 or disc > Decimal("1"):
                reason = "INVALID_DISCOUNT"
            elif status not in VALID_ORDER_STATUSES or curr not in VALID_CURRENCIES:
                reason = "INVALID_STATUS_OR_CURRENCY"

            if reason:
                _record_quarantine(conn, batch_name, "erp_orders", oid or None, reason, row)
                quarantined += 1
                continue

            net_amt = (Decimal(qty) * price * (Decimal("1") - disc)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            upd_ts = row["updated_at"].strip()
            max_ts = max(max_ts, upd_ts)
            valid_order_tuples.append(
                (
                    oid,
                    cust_sk_map[cid],
                    prod_sk_map[sku],
                    row["order_date"].strip(),
                    status,
                    qty,
                    float(price),
                    float(disc),
                    float(net_amt),
                    curr,
                    upd_ts,
                    batch_name,
                )
            )
            loaded += 1

        conn.executemany(
            """
            INSERT INTO fct_orders
                (order_id, customer_sk, product_sk, order_date, order_status, quantity, unit_price,
                 discount_pct, net_order_amount, currency_code, source_updated_at, batch_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(order_id) DO UPDATE SET
                customer_sk       = excluded.customer_sk,
                product_sk        = excluded.product_sk,
                order_status      = excluded.order_status,
                quantity          = excluded.quantity,
                unit_price        = excluded.unit_price,
                discount_pct      = excluded.discount_pct,
                net_order_amount  = excluded.net_order_amount,
                source_updated_at = excluded.source_updated_at,
                batch_id          = excluded.batch_id
            WHERE excluded.source_updated_at >= fct_orders.source_updated_at
            """,
            valid_order_tuples,
        )
        dur = time.perf_counter() - t0
        _update_watermark_and_audit(conn, batch_name, "erp_orders", len(raw_orders), order_dups, loaded, quarantined, max_ts, dur)
        summary["erp_orders"] = {
            "raw": len(raw_orders),
            "deduped": order_dups,
            "loaded": loaded,
            "quarantined": quarantined,
            "duration_sec": round(dur, 3),
        }

        # --- 4. Invoices (Referential & Financial Math Guardrails) ---
        t0 = time.perf_counter()
        valid_order_ids = {r[0] for r in conn.execute("SELECT order_id FROM fct_orders").fetchall()}
        raw_invs, _ = _read_csv_with_fallback(drop_dir / "invoices.csv")
        dedup_invs, inv_dups = _dedup_latest(raw_invs, "invoice_id")
        loaded = quarantined = 0
        max_ts = "1900-01-01 00:00:00"
        valid_inv_tuples = []

        for row in dedup_invs:
            inv_id = (row.get("invoice_id") or "").strip()
            oid = (row.get("order_id") or "").strip()
            gross = _parse_decimal(row.get("gross_amount", ""))
            tax = _parse_decimal(row.get("tax_amount", ""))
            net = _parse_decimal(row.get("net_amount", ""))
            pstat = (row.get("payment_status") or "").strip().upper()

            reason = None
            if not inv_id:
                reason = "MISSING_INVOICE_ID"
            elif oid not in valid_order_ids:
                reason = "ORPHAN_ORDER_FK"
            elif not _valid_date(row.get("invoice_date", "")) or not _valid_date(row.get("due_date", "")):
                reason = "INVALID_INVOICE_DATE"
            elif gross is None or tax is None or net is None or gross < 0 or tax < 0:
                reason = "INVALID_INVOICE_AMOUNT"
            elif abs((gross + tax) - net) > Decimal("0.01"):
                reason = "INVOICE_TOTAL_MISMATCH"
            elif pstat not in VALID_PAYMENT_STATUSES:
                reason = "INVALID_PAYMENT_STATUS"

            if reason:
                _record_quarantine(conn, batch_name, "erp_invoices", inv_id or None, reason, row)
                quarantined += 1
                continue

            upd_ts = row["updated_at"].strip()
            max_ts = max(max_ts, upd_ts)
            valid_inv_tuples.append(
                (
                    inv_id,
                    oid,
                    row["invoice_date"].strip(),
                    row["due_date"].strip(),
                    float(gross),
                    float(tax),
                    float(net),
                    pstat,
                    upd_ts,
                    batch_name,
                )
            )
            loaded += 1

        conn.executemany(
            """
            INSERT INTO fct_invoices
                (invoice_id, order_id, invoice_date, due_date, gross_amount, tax_amount, net_amount,
                 payment_status, source_updated_at, batch_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(invoice_id) DO UPDATE SET
                gross_amount      = excluded.gross_amount,
                tax_amount        = excluded.tax_amount,
                net_amount        = excluded.net_amount,
                payment_status    = excluded.payment_status,
                source_updated_at = excluded.source_updated_at,
                batch_id          = excluded.batch_id
            WHERE excluded.source_updated_at >= fct_invoices.source_updated_at
            """,
            valid_inv_tuples,
        )
        dur = time.perf_counter() - t0
        _update_watermark_and_audit(conn, batch_name, "erp_invoices", len(raw_invs), inv_dups, loaded, quarantined, max_ts, dur)
        summary["erp_invoices"] = {
            "raw": len(raw_invs),
            "deduped": inv_dups,
            "loaded": loaded,
            "quarantined": quarantined,
            "duration_sec": round(dur, 3),
        }

        conn.commit()
    finally:
        conn.close()

    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Run ERP incremental migration batch.")
    parser.add_argument("--batch", default="day1_initial", help="Raw batch directory name under data/raw/.")
    parser.add_argument("--raw-dir", type=Path, default=RAW_DIR)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    args = parser.parse_args()

    res = migrate_batch(args.batch, raw_root=args.raw_dir, db_path=args.db)
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
