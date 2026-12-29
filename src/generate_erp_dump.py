"""Generates realistic messy legacy ERP dumps (Day 1 initial + Day 2 incremental delta).

Intentionally injects common production migration defects:
  - Windows-1252 encoded smart quotes / accented supplier names in customers.csv
  - Duplicate natural keys with differing updated_at timestamps
  - Orphan foreign keys (orders referencing deleted/missing customer_id)
  - Invalid quantities (<= 0), negative unit prices, and malformed dates
  - Day-2 customer credit_tier/region changes to exercise SCD Type 2 history
  - Day-2 late-arriving order status/discount updates to test idempotent MERGE
"""

from __future__ import annotations

import argparse
import csv
import random
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from src.config import RAW_DIR


def _q2(val: Decimal) -> str:
    return str(val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _q4(val: Decimal) -> str:
    return str(val.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def generate_batches(
    out_root: Path = RAW_DIR,
    num_customers: int = 1200,
    num_products: int = 180,
    num_orders: int = 24000,
    seed: int = 42,
) -> dict[str, dict[str, int]]:
    rng = random.Random(seed)
    day1_dir = out_root / "day1_initial"
    day2_dir = out_root / "day2_delta"
    day1_dir.mkdir(parents=True, exist_ok=True)
    day2_dir.mkdir(parents=True, exist_ok=True)

    regions = ["EMEA", "NA-EAST", "NA-WEST", "APAC", "INDIA"]
    tiers = ["STANDARD", "SILVER", "GOLD", "PLATINUM"]
    product_lines = ["Industrial Valves", "Switchgear", "Sensors", "Automation PLC", "Cables"]
    currencies = ["USD", "EUR", "GBP", "INR"]

    base_ts = datetime(2026, 1, 1, 8, 0, 0)
    day1_end = datetime(2026, 11, 30, 23, 0, 0)

    # --- 1. Customers (Day 1) ---
    customers = []
    for i in range(1, num_customers + 1):
        cid = f"CUST-{i:05d}"
        # Inject accented / cp1252-prone characters on a subset of real-looking vendor names
        suffix = "M\u00fcller & S\u00f6hne" if i % 29 == 0 else f"Industries {i}"
        name = f"Apex {suffix}" if i % 2 == 0 else f"Vanguard {suffix}"
        tier = rng.choice(tiers)
        limit_val = Decimal(rng.choice([25000, 50000, 120000, 250000, 500000]))
        ts = base_ts + timedelta(minutes=rng.randint(0, 400000))
        customers.append(
            {
                "customer_id": cid,
                "legal_name": name,
                "region_code": rng.choice(regions),
                "credit_tier": tier,
                "credit_limit": _q2(limit_val),
                "email": f"ap.team{i}@corp{i}.example.com",
                "is_active": "1",
                "updated_at": ts.strftime("%Y-%m-%d %H:%M:%S"),
            }
        )

    # Inject 18 duplicate customer records (older timestamp) + 7 missing legal_name records
    day1_customer_rows = list(customers)
    for row in customers[:18]:
        stale = dict(row)
        stale_ts = datetime.strptime(row["updated_at"], "%Y-%m-%d %H:%M:%S") - timedelta(days=5)
        stale["updated_at"] = stale_ts.strftime("%Y-%m-%d %H:%M:%S")
        stale["credit_tier"] = "STANDARD"
        day1_customer_rows.append(stale)

    for bad_idx in range(1, 8):
        day1_customer_rows.append(
            {
                "customer_id": f"CUST-BAD{bad_idx:02d}",
                "legal_name": "",
                "region_code": "EMEA",
                "credit_tier": "STANDARD",
                "credit_limit": "10000.00",
                "email": "",
                "is_active": "1",
                "updated_at": "2026-06-15 10:00:00",
            }
        )

    # Write customers.csv using cp1252 intentionally so migrate.py must recover encoding cleanly
    with (day1_dir / "customers.csv").open("w", newline="", encoding="cp1252") as f:
        writer = csv.DictWriter(f, fieldnames=list(customers[0].keys()))
        writer.writeheader()
        writer.writerows(day1_customer_rows)

    # --- 2. Products (Day 1) ---
    products = []
    for i in range(1, num_products + 1):
        sku = f"SKU-{i:04d}"
        cost = Decimal(rng.uniform(12.0, 850.0))
        price = cost * Decimal(rng.uniform(1.22, 1.85))
        products.append(
            {
                "sku_code": sku,
                "product_name": f"{rng.choice(product_lines)} Unit {i}",
                "product_line": rng.choice(product_lines),
                "unit_cost": _q4(cost),
                "list_price": _q4(price),
                "updated_at": "2026-01-10 09:00:00",
            }
        )
    sku_price_map = {p["sku_code"]: Decimal(p["list_price"]) for p in products}

    with (day1_dir / "products.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(products[0].keys()))
        writer.writeheader()
        writer.writerows(products)

    # --- 3. Orders & Invoices (Day 1) ---
    orders = []
    invoices = []
    valid_cids = [c["customer_id"] for c in customers]
    valid_skus = [p["sku_code"] for p in products]

    for i in range(1, num_orders + 1):
        oid = f"ORD-{i:06d}"
        cid = rng.choice(valid_cids)
        sku = rng.choice(valid_skus)
        order_dt = base_ts + timedelta(days=rng.randint(0, 320))
        qty = rng.randint(1, 35)
        unit_price = sku_price_map[sku]
        disc = Decimal(rng.choice(["0.0000", "0.0250", "0.0500", "0.1000"]))
        status = rng.choices(["COMPLETED", "SHIPPED", "OPEN", "CANCELLED"], weights=[62, 22, 11, 5])[0]
        upd_ts = min(order_dt + timedelta(hours=rng.randint(1, 72)), day1_end)

        orders.append(
            {
                "order_id": oid,
                "customer_id": cid,
                "sku_code": sku,
                "order_date": order_dt.strftime("%Y-%m-%d"),
                "order_status": status,
                "quantity": str(qty),
                "unit_price": _q4(unit_price),
                "discount_pct": str(disc),
                "currency_code": rng.choice(currencies),
                "updated_at": upd_ts.strftime("%Y-%m-%d %H:%M:%S"),
            }
        )

        # Create invoices for non-cancelled orders (85% billed)
        if status != "CANCELLED" and i % 7 != 0:
            gross = (Decimal(qty) * unit_price * (Decimal("1") - disc)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            tax = (gross * Decimal("0.10")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            net = gross + tax
            inv_dt = order_dt + timedelta(days=rng.randint(1, 5))
            due_dt = inv_dt + timedelta(days=30)
            invoices.append(
                {
                    "invoice_id": f"INV-{i:06d}",
                    "order_id": oid,
                    "invoice_date": inv_dt.strftime("%Y-%m-%d"),
                    "due_date": due_dt.strftime("%Y-%m-%d"),
                    "gross_amount": _q2(gross),
                    "tax_amount": _q2(tax),
                    "net_amount": _q2(net),
                    "payment_status": rng.choices(["PAID", "PENDING", "PARTIAL"], weights=[72, 20, 8])[0],
                    "updated_at": (inv_dt + timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S"),
                }
            )

    # Inject realistic messy ERP order defects (orphan FKs, bad qty, bad date, duplicate replay)
    day1_order_rows = list(orders)
    # 45 duplicate replay rows (older timestamps)
    for row in orders[:45]:
        dup = dict(row)
        dup_ts = datetime.strptime(row["updated_at"], "%Y-%m-%d %H:%M:%S") - timedelta(hours=2)
        dup["updated_at"] = dup_ts.strftime("%Y-%m-%d %H:%M:%S")
        day1_order_rows.append(dup)

    # 35 orphan customer_id orders
    for j in range(1, 36):
        day1_order_rows.append(
            {
                "order_id": f"ORD-ORPH{j:03d}",
                "customer_id": f"CUST-99{j:03d}",
                "sku_code": valid_skus[0],
                "order_date": "2026-07-12",
                "order_status": "OPEN",
                "quantity": "4",
                "unit_price": "120.0000",
                "discount_pct": "0.0000",
                "currency_code": "USD",
                "updated_at": "2026-07-12 11:15:00",
            }
        )

    # 28 invalid quantity / negative price / bad date orders
    for j in range(1, 29):
        day1_order_rows.append(
            {
                "order_id": f"ORD-ERR{j:04d}",
                "customer_id": valid_cids[j],
                "sku_code": valid_skus[j % len(valid_skus)],
                "order_date": "2026-02-30" if j % 3 == 0 else "2026-08-19",
                "order_status": "OPEN",
                "quantity": "-3" if j % 3 == 1 else "5",
                "unit_price": "-50.0000" if j % 3 == 2 else "80.0000",
                "discount_pct": "0.0000",
                "currency_code": "USD",
                "updated_at": "2026-08-19 14:20:00",
            }
        )

    # Inject 16 orphan invoices (pointing to non-existent/quarantined orders) + 9 math mismatch invoices
    day1_invoice_rows = list(invoices)
    for j in range(1, 17):
        day1_invoice_rows.append(
            {
                "invoice_id": f"INV-ORPH{j:03d}",
                "order_id": f"ORD-ORPH{j:03d}",
                "invoice_date": "2026-07-14",
                "due_date": "2026-08-13",
                "gross_amount": "480.00",
                "tax_amount": "48.00",
                "net_amount": "528.00",
                "payment_status": "PENDING",
                "updated_at": "2026-07-14 09:00:00",
            }
        )
    for j in range(1, 10):
        day1_invoice_rows.append(
            {
                "invoice_id": f"INV-MATH{j:03d}",
                "order_id": orders[j]["order_id"],
                "invoice_date": "2026-09-01",
                "due_date": "2026-10-01",
                "gross_amount": "1000.00",
                "tax_amount": "100.00",
                "net_amount": "1250.00",  # intentional net != gross + tax
                "payment_status": "PENDING",
                "updated_at": "2026-09-01 10:00:00",
            }
        )

    with (day1_dir / "orders.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(orders[0].keys()))
        writer.writeheader()
        writer.writerows(day1_order_rows)

    with (day1_dir / "invoices.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(invoices[0].keys()))
        writer.writeheader()
        writer.writerows(day1_invoice_rows)

    # --- 4. Day 2 Incremental Delta (SCD Type 2 changes + late-arriving order updates + new records) ---
    day2_ts = "2026-12-05 16:30:00"

    # 25 existing customers change credit_tier / credit_limit (SCD Type 2) + 10 brand new customers
    day2_customers = []
    for row in customers[:25]:
        changed = dict(row)
        changed["credit_tier"] = "PLATINUM" if row["credit_tier"] != "PLATINUM" else "GOLD"
        changed["credit_limit"] = _q2(Decimal(row["credit_limit"]) + Decimal("50000.00"))
        changed["updated_at"] = day2_ts
        day2_customers.append(changed)

    for k in range(1, 11):
        nid = num_customers + k
        day2_customers.append(
            {
                "customer_id": f"CUST-{nid:05d}",
                "legal_name": f"Meridian Systems {nid}",
                "region_code": rng.choice(regions),
                "credit_tier": "GOLD",
                "credit_limit": "150000.00",
                "email": f"billing{nid}@meridian.example.com",
                "is_active": "1",
                "updated_at": day2_ts,
            }
        )

    # 5 updated products (price adjustments)
    day2_products = []
    for row in products[:5]:
        upd = dict(row)
        upd["list_price"] = _q4(Decimal(row["list_price"]) * Decimal("1.05"))
        upd["updated_at"] = day2_ts
        day2_products.append(upd)

    # 30 late-arriving order updates (OPEN -> SHIPPED/COMPLETED) + 250 new orders + 5 orphan rejects
    day2_orders = []
    for row in orders[:30]:
        upd = dict(row)
        upd["order_status"] = "COMPLETED"
        upd["updated_at"] = day2_ts
        day2_orders.append(upd)

    day2_invoices = []
    for k in range(1, 251):
        oid = f"ORD-{num_orders + k:06d}"
        cid = rng.choice(valid_cids[:25] + [f"CUST-{num_customers + 1:05d}"])
        sku = rng.choice(valid_skus)
        qty = rng.randint(1, 20)
        unit_price = sku_price_map[sku]
        disc = Decimal("0.0500")
        day2_orders.append(
            {
                "order_id": oid,
                "customer_id": cid,
                "sku_code": sku,
                "order_date": "2026-12-05",
                "order_status": "SHIPPED",
                "quantity": str(qty),
                "unit_price": _q4(unit_price),
                "discount_pct": str(disc),
                "currency_code": "USD",
                "updated_at": day2_ts,
            }
        )
        gross = (Decimal(qty) * unit_price * (Decimal("1") - disc)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        tax = (gross * Decimal("0.10")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        day2_invoices.append(
            {
                "invoice_id": f"INV-{num_orders + k:06d}",
                "order_id": oid,
                "invoice_date": "2026-12-05",
                "due_date": "2027-01-04",
                "gross_amount": _q2(gross),
                "tax_amount": _q2(tax),
                "net_amount": _q2(gross + tax),
                "payment_status": "PENDING",
                "updated_at": day2_ts,
            }
        )

    for j in range(1, 6):
        day2_orders.append(
            {
                "order_id": f"ORD-D2BAD{j:02d}",
                "customer_id": "CUST-MISSING",
                "sku_code": valid_skus[0],
                "order_date": "2026-12-05",
                "order_status": "OPEN",
                "quantity": "2",
                "unit_price": "99.0000",
                "discount_pct": "0.0000",
                "currency_code": "USD",
                "updated_at": day2_ts,
            }
        )

    for fname, rows in [
        ("customers.csv", day2_customers),
        ("products.csv", day2_products),
        ("orders.csv", day2_orders),
        ("invoices.csv", day2_invoices),
    ]:
        with (day2_dir / fname).open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)

    return {
        "day1_initial": {
            "customers": len(day1_customer_rows),
            "products": len(products),
            "orders": len(day1_order_rows),
            "invoices": len(day1_invoice_rows),
        },
        "day2_delta": {
            "customers": len(day2_customers),
            "products": len(day2_products),
            "orders": len(day2_orders),
            "invoices": len(day2_invoices),
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate legacy ERP migration source dumps.")
    parser.add_argument("--out", type=Path, default=RAW_DIR, help="Output directory for raw CSV drops.")
    parser.add_argument("--orders", type=int, default=24000, help="Base Day-1 order count.")
    args = parser.parse_args()

    counts = generate_batches(out_root=args.out, num_orders=args.orders)
    for batch, stats in counts.items():
        print(f"[{batch}] generated rows: {stats}")


if __name__ == "__main__":
    main()
