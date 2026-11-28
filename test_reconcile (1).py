"""
Tests for reconcile.py.  Run:  pytest -v

Unit tests build tiny hand-made frames (one planted gap each, so a failure points at one rule).
The integration test runs generate_ledger_data.py and checks the engine finds exactly the
records listed in the generator's answer key.
"""
import subprocess
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

from reconcile import (CATEGORIES, DUPLICATE, ORPHANED_REFUND, ROUNDING, TIMING_LAG, UNEXPLAINED,
                       load_bank, load_ledger, reconcile)

ROOT = Path(__file__).parent
PERIOD_END = date(2026, 10, 31)


# ----------------------------------------------------------------------------- builders
def ledger(*rows):
    cols = ["transaction_id", "timestamp", "customer_id", "amount", "currency", "status",
            "transaction_type", "original_transaction_id"]
    return pd.DataFrame(rows, columns=cols)


def pay(tid, amount, ts="2026-10-10T10:00:00Z", status="SUCCESS"):
    return (tid, ts, "C1", amount, "INR", status, "PAYMENT", None)


def refund_l(tid, amount, orig, ts="2026-10-12T10:00:00Z"):
    return (tid, ts, "C1", amount, "INR", "SUCCESS", "REFUND", orig)


def bank(*rows):
    cols = ["settlement_id", "batch_id", "settlement_date", "transaction_reference", "amount",
            "currency", "transaction_type", "original_transaction_id"]
    df = pd.DataFrame(rows, columns=cols)
    return df


def settle(n, ref, amount, sdate="2026-10-12", ttype="PAYMENT", orig=None, batch="A"):
    return (f"STL-{n:03d}", f"BATCH-{batch}", sdate, ref, amount, "INR", ttype, orig)


def run(led, bk):
    return reconcile(led, bk, period_end=PERIOD_END)


# ----------------------------------------------------------------------------- baseline
def test_clean_data_has_no_findings_and_zero_variance():
    res = run(ledger(pay("T1", "100.00"), pay("T2", "250.50")),
              bank(settle(1, "T1", "100.00"), settle(2, "T2", "250.50")))
    assert res.findings.empty
    assert res.stats["variance"] == 0
    assert res.stats["residual"] == 0
    assert res.stats["matched_clean_count"] == 2


def test_failed_ledger_payment_is_not_flagged_as_missing():
    res = run(ledger(pay("T1", "100.00"), pay("T2", "75.00", status="FAILED")),
              bank(settle(1, "T1", "100.00")))
    assert res.findings.empty


def test_legit_refund_present_in_both_is_not_flagged():
    res = run(ledger(pay("T1", "100.00"), refund_l("R1", "-100.00", "T1")),
              bank(settle(1, "T1", "100.00"), settle(2, "R1", "-100.00", ttype="REFUND", orig="T1")))
    assert res.findings.empty


# ----------------------------------------------------------------------------- gap 1: timing lag
def test_timing_lag_detected_when_bank_settles_after_period_end():
    res = run(ledger(pay("T1", "100.00"), pay("T2", "500.00", ts="2026-10-30T10:00:00Z")),
              bank(settle(1, "T1", "100.00"), settle(2, "T2", "500.00", sdate="2026-11-02")))
    assert res.ids(TIMING_LAG) == ["T2"]
    assert res.impact_paise(TIMING_LAG) == -50000        # bank is short by the lagged amount
    assert res.stats["variance"] == -50000 and res.stats["residual"] == 0


def test_settlement_exactly_on_period_end_is_not_lag():
    res = run(ledger(pay("T1", "100.00")), bank(settle(1, "T1", "100.00", sdate="2026-10-31")))
    assert res.findings.empty


def test_lagged_refund_is_timing_lag_with_positive_impact():
    res = run(ledger(pay("T1", "100.00"), refund_l("R1", "-40.00", "T1", ts="2026-10-30T09:00:00Z")),
              bank(settle(1, "T1", "100.00"),
                   settle(2, "R1", "-40.00", sdate="2026-11-03", ttype="REFUND", orig="T1")))
    assert res.ids(TIMING_LAG) == ["R1"]
    assert res.impact_paise(TIMING_LAG) == 4000


# ----------------------------------------------------------------------------- gap 2: rounding
def test_rounding_difference_detected_and_accumulates():
    led = ledger(*[pay(f"T{i}", "10.01") for i in range(1, 6)])
    bk = bank(*[settle(i, f"T{i}", "10.00") for i in range(1, 6)])
    res = run(led, bk)
    assert res.ids(ROUNDING) == [f"T{i}" for i in range(1, 6)]
    assert res.impact_paise(ROUNDING) == -5            # five 1-paisa differences -> -0.05
    assert res.stats["variance"] == -5 and res.stats["residual"] == 0


def test_large_amount_mismatch_is_unexplained_not_rounding():
    res = run(ledger(pay("T1", "100.00")), bank(settle(1, "T1", "90.00")))
    assert res.ids(ROUNDING) == []
    assert res.ids(UNEXPLAINED) == ["T1"]


def test_rounding_tolerance_is_configurable():
    led, bk = ledger(pay("T1", "100.00")), bank(settle(1, "T1", "99.90"))
    assert reconcile(led, bk, PERIOD_END, rounding_tolerance_paise=10).ids(ROUNDING) == ["T1"]
    assert reconcile(led, bk, PERIOD_END, rounding_tolerance_paise=5).ids(UNEXPLAINED) == ["T1"]


# ----------------------------------------------------------------------------- gap 3: duplicates
def test_duplicate_bank_settlement_detected_once_and_not_double_matched():
    res = run(ledger(pay("T1", "300.00")),
              bank(settle(1, "T1", "300.00", sdate="2026-10-12"),
                   settle(2, "T1", "300.00", sdate="2026-10-13", batch="RETRY")))
    assert res.ids(DUPLICATE) == ["T1"]
    assert res.by_category(DUPLICATE).iloc[0]["dataset"] == "bank"
    assert res.impact_paise(DUPLICATE) == 30000        # bank over-reports by one extra copy
    assert res.ids(UNEXPLAINED) == [] and res.stats["matched_clean_count"] == 1
    assert res.stats["residual"] == 0


def test_duplicate_in_ledger_is_detected_too():
    res = run(ledger(pay("T1", "80.00"), pay("T1", "80.00")), bank(settle(1, "T1", "80.00")))
    assert res.ids(DUPLICATE) == ["T1"]
    assert res.by_category(DUPLICATE).iloc[0]["dataset"] == "ledger"
    assert res.impact_paise(DUPLICATE) == -8000
    assert res.stats["residual"] == 0


# ----------------------------------------------------------------------------- gap 4: orphaned refund
def test_orphaned_refund_detected():
    res = run(ledger(pay("T1", "100.00")),
              bank(settle(1, "T1", "100.00"),
                   settle(2, "R9", "-1499.00", ttype="REFUND", orig="TXN-SEP-000917")))
    assert res.ids(ORPHANED_REFUND) == ["R9"]
    assert res.impact_paise(ORPHANED_REFUND) == -149900
    assert "TXN-SEP-000917" in res.by_category(ORPHANED_REFUND).iloc[0]["note"]
    assert res.ids(UNEXPLAINED) == [] and res.stats["residual"] == 0


def test_refund_with_no_original_reference_is_orphaned():
    res = run(ledger(pay("T1", "100.00")),
              bank(settle(1, "T1", "100.00"), settle(2, "R9", "-20.00", ttype="REFUND", orig=None)))
    assert res.ids(ORPHANED_REFUND) == ["R9"]


# ----------------------------------------------------------------------------- unexplained + combined
def test_missing_from_bank_and_bank_only_are_unexplained():
    res = run(ledger(pay("T1", "100.00"), pay("T2", "50.00")),
              bank(settle(1, "T1", "100.00"), settle(2, "T9", "42.00")))
    assert sorted(res.ids(UNEXPLAINED)) == ["T2", "T9"]
    assert res.stats["residual"] == 0


def test_all_four_gaps_together_bridge_exactly():
    led = ledger(pay("OK", "100.00"),
                 pay("LAG", "500.00", ts="2026-10-30T10:00:00Z"),
                 pay("RND", "20.01"),
                 pay("DUP", "300.00"))
    bk = bank(settle(1, "OK", "100.00"),
              settle(2, "LAG", "500.00", sdate="2026-11-02"),
              settle(3, "RND", "20.00"),
              settle(4, "DUP", "300.00"),
              settle(5, "DUP", "300.00", sdate="2026-10-13", batch="RETRY"),
              settle(6, "RFD-X", "-15.00", ttype="REFUND", orig="GHOST"))
    res = run(led, bk)
    assert res.ids(TIMING_LAG) == ["LAG"]
    assert res.ids(ROUNDING) == ["RND"]
    assert res.ids(DUPLICATE) == ["DUP"]
    assert res.ids(ORPHANED_REFUND) == ["RFD-X"]
    assert res.ids(UNEXPLAINED) == []
    # variance = -500.00 (lag) -0.01 (rounding) +300.00 (dup) -15.00 (orphan) = -215.01
    assert res.stats["variance"] == -21501
    assert res.stats["explained"] == -21501 and res.stats["residual"] == 0


# ----------------------------------------------------------------------------- integration
@pytest.fixture(scope="module")
def generated(tmp_path_factory):
    d = tmp_path_factory.mktemp("generated")
    subprocess.run([sys.executable, str(ROOT / "generate_ledger_data.py")], cwd=d, check=True,
                   capture_output=True)
    return d


def test_engine_finds_exactly_the_gaps_planted_by_the_generator(generated):
    res = reconcile(load_ledger(generated / "internal_ledger.csv"),
                    load_bank(generated / "bank_statement.csv"))
    key = pd.read_csv(generated / "planted_gaps_answer_key.csv", dtype=str)

    assert res.period_end == PERIOD_END
    for cat in (TIMING_LAG, ROUNDING, DUPLICATE, ORPHANED_REFUND):
        expected = set(key.loc[key["gap_type"] == cat, "transaction_id"])
        assert expected, f"answer key has no {cat} rows"
        assert set(res.ids(cat)) == expected, cat
        expected_impact = sum(Decimal(v) for v in key.loc[key["gap_type"] == cat, "october_variance_impact"])
        assert Decimal(res.impact_paise(cat)).scaleb(-2) == expected_impact, cat

    assert res.ids(UNEXPLAINED) == []                   # distractors (FAILED, legit refunds) not flagged
    assert res.stats["residual"] == 0
    assert len(res.findings) == len(key)


def test_category_list_is_complete():
    assert set(CATEGORIES) == {TIMING_LAG, ROUNDING, DUPLICATE, ORPHANED_REFUND, UNEXPLAINED}
