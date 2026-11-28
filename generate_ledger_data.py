#!/usr/bin/env python3
"""Creates SYNTHETIC October 2026 data for the reconciliation project.

Outputs (in the current folder):
  internal_ledger.csv          what our system recorded
  bank_statement.csv           what the bank settled
  planted_gaps_answer_key.csv  the gaps planted on purpose (used only by the tests)

Gaps planted: timing lag, rounding, duplicate settlement, orphaned refund.
Distractors that must NOT be flagged: FAILED payments and legitimate refunds.
"""
import csv
import random
from datetime import date, datetime, timedelta
from decimal import Decimal

random.seed(7)
N_NORMAL = 1500

ledger, bank, key = [], [], []
n_settle = 0


def money(x):
    return f"{Decimal(x):.2f}"


def add_ledger(tid, ts, cust, amount, status="SUCCESS", ttype="PAYMENT", orig=""):
    ledger.append([tid, ts.strftime("%Y-%m-%dT%H:%M:%SZ"), cust, money(amount), "INR", status, ttype, orig])


def add_bank(ref, sdate, amount, ttype="PAYMENT", orig="", batch="BATCH-A"):
    global n_settle
    n_settle += 1
    bank.append([f"STL-{n_settle:06d}", batch, sdate.isoformat(), ref, money(amount), "INR", ttype, orig])


def rand_ts(day_lo, day_hi):
    d = date(2026, 10, 1) + timedelta(days=random.randint(day_lo - 1, day_hi - 1))
    return datetime(d.year, d.month, d.day, random.randint(8, 20), random.randint(0, 59), random.randint(0, 59))


def rand_amount():
    return Decimal(random.randint(10000, 900000)) / 100


tid = 0
def new_id():
    global tid
    tid += 1
    return f"TXN-OCT-{tid:06d}"


# ---- normal, clean payments (settle 1-2 days later, always on/before Oct 30)
normal_ids = []
for _ in range(N_NORMAL):
    t, ts, amt = new_id(), rand_ts(1, 28), rand_amount()
    add_ledger(t, ts, f"C{random.randint(1, 400):04d}", amt)
    add_bank(t, ts.date() + timedelta(days=random.randint(1, 2)), amt)
    normal_ids.append((t, ts, amt))

# ---- distractor: FAILED payments (not expected in the bank)
for _ in range(60):
    add_ledger(new_id(), rand_ts(1, 28), f"C{random.randint(1, 400):04d}", rand_amount(), status="FAILED")

# ---- distractor: legitimate refunds present in both files
for t, ts, amt in random.sample(normal_ids, 25):
    r = new_id().replace("TXN", "RFD")
    rts = ts + timedelta(days=2)
    add_ledger(r, rts, "C0001", -amt, ttype="REFUND", orig=t)
    add_bank(r, rts.date() + timedelta(days=1), -amt, ttype="REFUND", orig=t)

# ---- GAP 1: timing lag (ledger Oct 30/31, bank settles in November)
for _ in range(6):
    t, ts, amt = new_id(), rand_ts(30, 31), rand_amount()
    add_ledger(t, ts, f"C{random.randint(1, 400):04d}", amt)
    add_bank(t, date(2026, 11, random.randint(1, 3)), amt)
    key.append(["TIMING_LAG", t, money(-amt)])

# ---- GAP 2: rounding (bank differs by 1-3 paise)
for _ in range(10):
    t, ts, amt = new_id(), rand_ts(1, 27), rand_amount()
    diff = Decimal(random.choice([-3, -2, -1, 1, 2, 3])) / 100
    add_ledger(t, ts, f"C{random.randint(1, 400):04d}", amt)
    add_bank(t, ts.date() + timedelta(days=1), amt + diff)
    key.append(["ROUNDING", t, money(diff)])

# ---- GAP 3: duplicate bank settlement (retry batch settles the same reference twice)
for _ in range(3):
    t, ts, amt = new_id(), rand_ts(1, 27), rand_amount()
    add_ledger(t, ts, f"C{random.randint(1, 400):04d}", amt)
    add_bank(t, ts.date() + timedelta(days=1), amt)
    add_bank(t, ts.date() + timedelta(days=2), amt, batch="BATCH-RETRY")
    key.append(["DUPLICATE", t, money(amt)])

# ---- GAP 4: orphaned refund (bank refund of a September payment that is not in the ledger)
for i, amt in enumerate([Decimal("1499.00"), Decimal("250.00")]):
    r = f"RFD-SEP-{900 + i}"
    add_bank(r, date(2026, 10, 15 + i), -amt, ttype="REFUND", orig=f"TXN-SEP-{917 + i * 40:06d}")
    key.append(["ORPHANED_REFUND", r, money(-amt)])

random.shuffle(ledger)
random.shuffle(bank)

def write(name, header, rows):
    with open(name, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f); w.writerow(header); w.writerows(rows)

write("internal_ledger.csv", ["transaction_id", "timestamp", "customer_id", "amount", "currency",
                              "status", "transaction_type", "original_transaction_id"], ledger)
write("bank_statement.csv", ["settlement_id", "batch_id", "settlement_date", "transaction_reference",
                             "amount", "currency", "transaction_type", "original_transaction_id"], bank)
write("planted_gaps_answer_key.csv", ["gap_type", "transaction_id", "october_variance_impact"], key)
print(f"ledger rows: {len(ledger)}, bank rows: {len(bank)}, planted gaps: {len(key)}")
