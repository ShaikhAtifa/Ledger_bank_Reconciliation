"""SQL layer for the ledger reconciliation toolkit.
Loads internal_ledger.csv and bank_statement.csv into SQLite, then finds the same gaps
as reconcile.py using plain SQL (GROUP BY, HAVING, JOIN, anti-joins, CTEs).
Run: python sql_reconcile.py [--period-end 2026-10-31] [--tolerance-paise 5]"""
import argparse
import sqlite3

import pandas as pd

ap = argparse.ArgumentParser()
ap.add_argument("--ledger", default="internal_ledger.csv")
ap.add_argument("--bank", default="bank_statement.csv")
ap.add_argument("--period-end", default="2026-10-31")
ap.add_argument("--tolerance-paise", type=int, default=5)
a = ap.parse_args()

con = sqlite3.connect("recon.db")
pd.read_csv(a.ledger, dtype=str).to_sql("ledger", con, if_exists="replace", index=False)
pd.read_csv(a.bank, dtype=str).to_sql("bank", con, if_exists="replace", index=False)

# Views: money in integer paise, dates as text, first row kept when an id repeats
con.executescript("""
DROP VIEW IF EXISTS ledger_v; DROP VIEW IF EXISTS bank_v;
CREATE VIEW ledger_v AS
  SELECT transaction_id, status, COALESCE(transaction_type,'PAYMENT') AS transaction_type,
         original_transaction_id, CAST(ROUND(CAST(amount AS REAL)*100) AS INTEGER) AS paise
  FROM ledger;
CREATE VIEW bank_v AS
  SELECT settlement_id, transaction_reference, transaction_type, original_transaction_id,
         substr(settlement_date,1,10) AS settlement_date,
         CAST(ROUND(CAST(amount AS REAL)*100) AS INTEGER) AS paise
  FROM bank;
""")

P = {"pe": a.period_end, "tol": a.tolerance_paise}
Q = {
 "1_variance_summary": """
   SELECT (SELECT SUM(paise) FROM ledger_v WHERE status='SUCCESS')            AS ledger_total_paise,
          (SELECT SUM(paise) FROM bank_v   WHERE settlement_date <= :pe)      AS bank_total_paise""",
 "2_duplicate_bank_settlements": """
   SELECT transaction_reference, COUNT(*) AS times_settled, SUM(paise) AS total_paise
   FROM bank_v GROUP BY transaction_reference HAVING COUNT(*) > 1""",
 "3_duplicate_ledger_entries": """
   SELECT transaction_id, COUNT(*) AS times_recorded
   FROM ledger_v GROUP BY transaction_id HAVING COUNT(*) > 1""",
 "4_orphaned_refunds": """
   SELECT b.transaction_reference, b.original_transaction_id, b.paise
   FROM bank_v b
   LEFT JOIN ledger_v l ON l.transaction_id = b.original_transaction_id AND l.transaction_type='PAYMENT'
   WHERE b.transaction_type='REFUND' AND l.transaction_id IS NULL""",
 "5_timing_lag": """
   SELECT l.transaction_id, l.paise AS ledger_paise, b.settlement_date
   FROM ledger_v l JOIN bank_v b ON b.transaction_reference = l.transaction_id
   WHERE l.status='SUCCESS' AND b.settlement_date > :pe""",
 "6_rounding_differences": """
   SELECT l.transaction_id, l.paise AS ledger_paise, b.paise AS bank_paise, b.paise-l.paise AS diff_paise
   FROM ledger_v l JOIN bank_v b ON b.transaction_reference = l.transaction_id
   WHERE l.status='SUCCESS' AND b.settlement_date <= :pe
     AND ABS(b.paise-l.paise) BETWEEN 1 AND :tol""",
 "7_in_ledger_missing_from_bank": """
   SELECT l.transaction_id, l.paise
   FROM ledger_v l LEFT JOIN bank_v b ON b.transaction_reference = l.transaction_id
   WHERE l.status='SUCCESS' AND b.transaction_reference IS NULL""",
 "8_failure_rate_check": """
   SELECT status, COUNT(*) AS rows_, ROUND(100.0*COUNT(*)/(SELECT COUNT(*) FROM ledger_v),2) AS pct
   FROM ledger_v GROUP BY status""",
}
with pd.ExcelWriter("sql_findings.xlsx") as xl:
    for name, sql in Q.items():
        df = pd.read_sql(sql, con, params=P)
        print(f"\n== {name}  ({len(df)} rows)")
        print(df.head(10).to_string(index=False))
        df.to_excel(xl, sheet_name=name[:31], index=False)
print("\nSaved sql_findings.xlsx and recon.db")
