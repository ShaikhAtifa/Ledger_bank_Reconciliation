#!/usr/bin/env python3
"""
Ledger vs bank-statement reconciliation engine.

Inputs : internal_ledger.csv, bank_statement.csv (schema produced by generate_ledger_data.py)
Output : categorised findings, a variance bridge, and a CLI report.

It uses ONLY the two input files (never the answer key) and works in integer paise so
there is no floating-point noise in the money maths.

How each finding is classified (checked in this order):
  DUPLICATE        a transaction_id / transaction_reference appears more than once in one file
                   (first row is kept for matching; every extra row is the finding)
  ORPHANED_REFUND  a REFUND whose original_transaction_id is not a PAYMENT in the ledger
  TIMING_LAG       matched on id, but the bank settled AFTER the period end
  ROUNDING         matched on id, settled in period, amounts differ by <= tolerance (default 5 paise)
  UNEXPLAINED      anything else: missing from bank, bank-only rows, larger amount mismatches

Sign convention: impact = (bank contribution to the period total) - (ledger contribution),
so the impacts of all findings sum exactly to  bank_total - ledger_total.
"""
from __future__ import annotations

import argparse
import sys
import textwrap
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import pandas as pd

TIMING_LAG = "TIMING_LAG"
ROUNDING = "ROUNDING"
DUPLICATE = "DUPLICATE"
ORPHANED_REFUND = "ORPHANED_REFUND"
UNEXPLAINED = "UNEXPLAINED"
CATEGORIES = [TIMING_LAG, ROUNDING, DUPLICATE, ORPHANED_REFUND, UNEXPLAINED]
CATEGORY_LABELS = {
    TIMING_LAG: "Timing / settlement lag",
    ROUNDING: "Rounding sum discrepancies",
    DUPLICATE: "Duplicate entries",
    ORPHANED_REFUND: "Orphaned refunds",
    UNEXPLAINED: "Unexplained (needs investigation)",
}
DEFAULT_ROUNDING_TOLERANCE_PAISE = 5

LEDGER_COLS = {"transaction_id", "timestamp", "amount", "status"}
BANK_COLS = {"transaction_reference", "settlement_date", "amount", "transaction_type"}
FINDING_COLS = ["category", "dataset", "transaction_id", "ledger_amount", "bank_amount",
                "settlement_date", "impact", "impact_paise", "note"]


# --------------------------------------------------------------------------- helpers
def to_paise(series: pd.Series) -> pd.Series:
    """'1234.56' -> 123456 (exact, via Decimal)."""
    return series.map(lambda s: int((Decimal(str(s).strip()) * 100).to_integral_value()))


def money(paise) -> Decimal | None:
    if paise is None or (isinstance(paise, float) and pd.isna(paise)):
        return None
    return Decimal(int(paise)).scaleb(-2)


def fmt(paise: int) -> str:
    return f"{money(paise):,.2f}"


def _require(df: pd.DataFrame, cols: set[str], name: str) -> None:
    missing = cols - set(df.columns)
    if missing:
        raise ValueError(f"{name} is missing required column(s): {sorted(missing)}")


def prepare_ledger(df: pd.DataFrame) -> pd.DataFrame:
    _require(df, LEDGER_COLS, "ledger")
    out = df.copy()
    for col, default in (("transaction_type", "PAYMENT"), ("original_transaction_id", None)):
        if col not in out:
            out[col] = default
    out["amount_paise"] = to_paise(out["amount"])
    out["ts"] = pd.to_datetime(out["timestamp"], utc=True)
    return out


def prepare_bank(df: pd.DataFrame) -> pd.DataFrame:
    _require(df, BANK_COLS, "bank statement")
    out = df.copy()
    if "original_transaction_id" not in out:
        out["original_transaction_id"] = None
    if "settlement_id" not in out:
        out["settlement_id"] = range(len(out))
    out["amount_paise"] = to_paise(out["amount"])
    out["settlement_date"] = pd.to_datetime(out["settlement_date"]).dt.date
    return out.sort_values(["settlement_date", "settlement_id"], kind="stable").reset_index(drop=True)


def load_ledger(path_or_buf) -> pd.DataFrame:
    return prepare_ledger(pd.read_csv(path_or_buf, dtype=str))


def load_bank(path_or_buf) -> pd.DataFrame:
    return prepare_bank(pd.read_csv(path_or_buf, dtype=str))


def infer_period_end(ledger: pd.DataFrame) -> date:
    """Last calendar day of the month of the latest ledger timestamp."""
    return (ledger["ts"].max() + pd.offsets.MonthEnd(0)).date()


# --------------------------------------------------------------------------- result
@dataclass
class ReconResult:
    period_end: date
    findings: pd.DataFrame
    stats: dict

    def by_category(self, cat: str) -> pd.DataFrame:
        return self.findings[self.findings["category"] == cat]

    def ids(self, cat: str) -> list[str]:
        return self.by_category(cat)["transaction_id"].tolist()

    def impact_paise(self, cat: str) -> int:
        return int(self.by_category(cat)["impact_paise"].sum())

    def bridge(self) -> pd.DataFrame:
        rows = [{"category": c, "label": CATEGORY_LABELS[c], "records": len(self.by_category(c)),
                 "impact_paise": self.impact_paise(c)} for c in CATEGORIES]
        return pd.DataFrame(rows)


# --------------------------------------------------------------------------- engine
def reconcile(ledger: pd.DataFrame, bank: pd.DataFrame, period_end: date | None = None,
              rounding_tolerance_paise: int = DEFAULT_ROUNDING_TOLERANCE_PAISE) -> ReconResult:
    led = prepare_ledger(ledger) if "amount_paise" not in ledger else ledger.copy()
    bk = prepare_bank(bank) if "amount_paise" not in bank else bank.copy()
    period_end = period_end or infer_period_end(led)

    findings: list[dict] = []

    def add(cat, dataset, txn, l_p, b_p, sdate, impact, note):
        findings.append({
            "category": cat, "dataset": dataset, "transaction_id": txn,
            "ledger_amount": money(l_p), "bank_amount": money(b_p),
            "settlement_date": sdate.isoformat() if sdate else None,
            "impact": money(impact), "impact_paise": int(impact), "note": note,
        })

    in_period = lambda d: d <= period_end

    # Control totals (taken from the raw files, before any de-duplication)
    ledger_success = led[led["status"] == "SUCCESS"]
    ledger_total = int(ledger_success["amount_paise"].sum())
    bank_total = int(bk.loc[bk["settlement_date"].map(in_period), "amount_paise"].sum())

    # 1. DUPLICATES -------------------------------------------------------------
    led_dup = led.duplicated("transaction_id", keep="first")
    for r in led[led_dup & (led["status"] == "SUCCESS")].itertuples():
        add(DUPLICATE, "ledger", r.transaction_id, r.amount_paise, None, None, -r.amount_paise,
            "Transaction recorded more than once in the ledger")
    led_u = led[~led_dup]

    bank_dup = bk.duplicated("transaction_reference", keep="first")
    for r in bk[bank_dup].itertuples():
        add(DUPLICATE, "bank", r.transaction_reference, None, r.amount_paise, r.settlement_date,
            r.amount_paise if in_period(r.settlement_date) else 0,
            "Same transaction_reference settled more than once in the bank statement")
    bk_u = bk[~bank_dup]

    # 2. ORPHANED REFUNDS -------------------------------------------------------
    payment_ids = set(led_u.loc[led_u["transaction_type"] == "PAYMENT", "transaction_id"])

    def is_orphan(df):
        return (df["transaction_type"] == "REFUND") & ~df["original_transaction_id"].isin(payment_ids)

    l_orph = led_u[is_orphan(led_u) & (led_u["status"] == "SUCCESS")].set_index("transaction_id")
    b_orph = bk_u[is_orphan(bk_u)].set_index("transaction_reference")
    orphan_ids = sorted(set(l_orph.index) | set(b_orph.index))
    for tid in orphan_ids:
        l_p = int(l_orph.at[tid, "amount_paise"]) if tid in l_orph.index else None
        b_row = b_orph.loc[tid] if tid in b_orph.index else None
        b_p = int(b_row["amount_paise"]) if b_row is not None else None
        sdate = b_row["settlement_date"] if b_row is not None else None
        orig = (b_row["original_transaction_id"] if b_row is not None
                else l_orph.at[tid, "original_transaction_id"])
        impact = (b_p if (b_p is not None and in_period(sdate)) else 0) - (l_p or 0)
        where = "both" if (l_p is not None and b_p is not None) else ("bank" if b_p is not None else "ledger")
        add(ORPHANED_REFUND, where, tid, l_p, b_p, sdate, impact,
            f"Refund references original '{orig}', which is not a payment in the ledger")

    # 3. MATCH remaining records on transaction id -------------------------------
    l2 = (led_u[(led_u["status"] == "SUCCESS") & ~led_u["transaction_id"].isin(orphan_ids)]
          [["transaction_id", "amount_paise"]].rename(columns={"amount_paise": "ledger_paise"}))
    b2 = (bk_u[~bk_u["transaction_reference"].isin(orphan_ids)]
          [["transaction_reference", "amount_paise", "settlement_date"]]
          .rename(columns={"transaction_reference": "transaction_id", "amount_paise": "bank_paise"}))
    merged = l2.merge(b2, on="transaction_id", how="outer", indicator="src")

    clean_n = clean_paise = round_n = round_paise = 0
    for r in merged.itertuples():
        tid = r.transaction_id
        if r.src == "left_only":
            add(UNEXPLAINED, "ledger", tid, r.ledger_paise, None, None, -r.ledger_paise,
                "Successful in ledger but absent from bank statement")
        elif r.src == "right_only":
            add(UNEXPLAINED, "bank", tid, None, r.bank_paise, r.settlement_date,
                r.bank_paise if in_period(r.settlement_date) else 0,
                "In bank statement but not a successful ledger transaction")
        else:
            l_p, b_p, sdate = int(r.ledger_paise), int(r.bank_paise), r.settlement_date
            diff = b_p - l_p
            if not in_period(sdate):
                note = f"Settled {sdate.isoformat()}, after period end {period_end.isoformat()}"
                if diff:
                    note += f" (amounts also differ by {fmt(diff)})"
                add(TIMING_LAG, "both", tid, l_p, b_p, sdate, -l_p, note)
            elif diff == 0:
                clean_n += 1
                clean_paise += l_p
            elif abs(diff) <= rounding_tolerance_paise:
                round_n += 1
                round_paise += l_p
                add(ROUNDING, "both", tid, l_p, b_p, sdate, diff,
                    f"Amount differs by {fmt(diff)} (<= {rounding_tolerance_paise} paise tolerance)")
            else:
                add(UNEXPLAINED, "both", tid, l_p, b_p, sdate, diff,
                    f"Amount mismatch of {fmt(diff)} exceeds rounding tolerance")

    # 4. Assemble ----------------------------------------------------------------
    order = {c: i for i, c in enumerate(CATEGORIES)}
    df = pd.DataFrame(findings, columns=FINDING_COLS)
    if len(df):
        df = (df.assign(_o=df["category"].map(order))
                .sort_values(["_o", "transaction_id", "dataset"]).drop(columns="_o")
                .reset_index(drop=True))

    payments_ok = ledger_success[ledger_success["transaction_type"] == "PAYMENT"]
    refunds_ok = ledger_success[ledger_success["transaction_type"] == "REFUND"]
    variance = bank_total - ledger_total
    stats = {
        "period_end": period_end,
        "ledger_rows": len(led),
        "ledger_failed": int((led["status"] != "SUCCESS").sum()),
        "ledger_payment_count": len(payments_ok),
        "ledger_payment_volume": int(payments_ok["amount_paise"].sum()),
        "ledger_refund_count": len(refunds_ok),
        "ledger_refund_volume": int(refunds_ok["amount_paise"].sum()),
        "bank_rows": len(bk),
        "bank_rows_in_period": int(bk["settlement_date"].map(in_period).sum()),
        "ledger_total": ledger_total,
        "bank_total": bank_total,
        "variance": variance,
        "matched_clean_count": clean_n, "matched_clean_paise": clean_paise,
        "matched_rounding_count": round_n, "matched_rounding_paise": round_paise,
        "explained": int(df["impact_paise"].sum()) if len(df) else 0,
    }
    stats["residual"] = variance - stats["explained"]
    return ReconResult(period_end, df, stats)


# --------------------------------------------------------------------------- report
def format_report(res: ReconResult, width: int = 100) -> str:
    s, out = res.stats, []
    bar = "=" * width
    out += [bar, f"RECONCILIATION REPORT - period ending {res.period_end.isoformat()} (all figures INR)", bar, ""]

    out += ["TRANSACTION VOLUME",
            f"  Ledger rows ............. {s['ledger_rows']:>8}   (failed, not expected to settle: {s['ledger_failed']})",
            f"  Successful payments ..... {s['ledger_payment_count']:>8}   {fmt(s['ledger_payment_volume']):>16}",
            f"  Successful refunds ...... {s['ledger_refund_count']:>8}   {fmt(s['ledger_refund_volume']):>16}",
            f"  Bank rows ............... {s['bank_rows']:>8}   (settled within period: {s['bank_rows_in_period']})",
            "",
            "MATCHED",
            f"  Exact match (id + amount, settled in period) .. {s['matched_clean_count']:>6}   {fmt(s['matched_clean_paise']):>16}",
            f"  Matched with rounding difference .............. {s['matched_rounding_count']:>6}   {fmt(s['matched_rounding_paise']):>16}",
            ""]

    out += ["VARIANCE BRIDGE  (bank - ledger)",
            f"  Ledger net total (SUCCESS) .............. {fmt(s['ledger_total']):>16}",
            f"  Bank settled on/before period end ....... {fmt(s['bank_total']):>16}",
            f"  Variance ................................ {fmt(s['variance']):>16}",
            "  " + "-" * 62]
    for row in res.bridge().itertuples():
        out.append(f"  {row.label:<38} {row.records:>4} rec {fmt(row.impact_paise):>16}")
    out += ["  " + "-" * 62,
            f"  Explained ............................... {fmt(s['explained']):>16}",
            f"  Residual (should be 0.00) ............... {fmt(s['residual']):>16}",
            ""]

    out += ["FINDINGS BY CATEGORY", ""]
    for cat in CATEGORIES:
        sub = res.by_category(cat)
        out.append(f"[{cat}] {CATEGORY_LABELS[cat]} - {len(sub)} record(s), impact {fmt(res.impact_paise(cat))}")
        if sub.empty:
            out.append("  none")
        elif len(sub) <= 5:
            for r in sub.itertuples():
                out.append(f"  {r.transaction_id}  ledger={r.ledger_amount}  bank={r.bank_amount}  "
                           f"settled={r.settlement_date}  impact={r.impact}")
                out.append(f"      {r.note}")
        else:
            out.append(f"  e.g. {sub.iloc[0]['note']}")
            out += textwrap.wrap(", ".join(sub["transaction_id"]), width - 4,
                                 initial_indent="  ", subsequent_indent="  ")
        out.append("")
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Reconcile an internal ledger against a bank statement.")
    ap.add_argument("--ledger", default="internal_ledger.csv")
    ap.add_argument("--bank", default="bank_statement.csv")
    ap.add_argument("--period-end", type=date.fromisoformat, default=None,
                    help="YYYY-MM-DD; default = last day of the month of the latest ledger timestamp")
    ap.add_argument("--tolerance-paise", type=int, default=DEFAULT_ROUNDING_TOLERANCE_PAISE)
    ap.add_argument("--out", help="write all findings to this CSV")
    args = ap.parse_args(argv)

    res = reconcile(load_ledger(args.ledger), load_bank(args.bank), args.period_end, args.tolerance_paise)
    print(format_report(res))
    if args.out:
        res.findings.drop(columns="impact_paise").to_csv(args.out, index=False)
        print(f"Findings written to {args.out}")
    return 0 if res.stats["residual"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
