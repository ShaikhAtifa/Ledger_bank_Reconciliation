# Ledger vs Bank Reconciliation Toolkit

**Business problem:** At month end, the payments team's internal ledger and the bank's settlement statement rarely match. Finance needs to know *why* the totals differ, which differences are harmless (timing, rounding) and which need action (duplicates, orphaned refunds). This toolkit finds every gap, classifies it, and proves the explanation adds up to the exact variance.

> The data is **synthetic**. `generate_ledger_data.py` creates an October 2026 ledger and bank statement with known gaps planted on purpose, so the results can be checked against an answer key.

## Files
```
generate_ledger_data.py   builds internal_ledger.csv, bank_statement.csv, planted_gaps_answer_key.csv
reconcile.py              reconciliation engine + CLI report (pandas)
sql_reconcile.py          SQL layer: loads the CSVs into SQLite and finds the same gaps with SQL
app.py                    Streamlit dashboard on top of reconcile.py
test_reconcile.py         pytest suite (unit test per rule + integration test against the answer key)
requirements.txt
```

## Business rules
Checked in this order. Every finding has an `impact = bank - ledger`, so all categories add up exactly to the month-end variance.

| ID | Category | Business rule | Why it matters | Action |
|----|----------|---------------|----------------|--------|
| B1 | DUPLICATE | A transaction reference appears more than once in one file; extra copies are flagged | Double counting inflates totals and may mean money was paid twice | Ask the bank to reverse the extra settlement |
| B2 | ORPHANED_REFUND | A REFUND whose original transaction is not a PAYMENT in the ledger | Money left the account with no matching sale | Investigate (possible prior-period or fraud case) |
| B3 | TIMING_LAG | Matched on id, but the bank settled after the period end | Not an error; it will clear next month | Carry forward, no action |
| B4 | ROUNDING | Matched on id, settled in period, amounts differ by 5 paise or less (configurable) | Small differences add up over thousands of payments | Accept within tolerance |
| B5 | UNEXPLAINED | Missing from bank, bank-only rows, or larger amount mismatches | Anything not covered above | Manual investigation |

Design choices: money is stored as integer paise (no floating-point errors); FAILED ledger payments are not expected to settle; the period end defaults to the last day of the latest ledger month.

## Setup
```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt openpyxl
```

## Run
```bash
python generate_ledger_data.py          # creates the 3 CSV files
python reconcile.py                     # CLI report with the variance bridge
python reconcile.py --out findings.csv  # also export all findings
python sql_reconcile.py                 # same gaps found using SQL, saved to sql_findings.xlsx
pytest -v                               # 17 tests
streamlit run app.py                    # dashboard (optional)
```

## SQL layer (`sql_reconcile.py`)
Loads both CSVs into SQLite (`recon.db`) and answers the business questions with SQL:

| Query | SQL techniques |
|-------|----------------|
| Ledger total vs bank total (variance) | subqueries, SUM |
| Duplicate bank settlements and ledger entries | GROUP BY, HAVING |
| Orphaned refunds | LEFT JOIN anti-join |
| Timing lag | JOIN with a date filter |
| Rounding differences | JOIN, ABS, BETWEEN |
| In ledger but missing from bank | LEFT JOIN anti-join |
| Status mix of the ledger | GROUP BY, percentage |

## Results on the generated data
Fill this in with your own run. Example from one run:
- 1,604 ledger rows, 1,549 bank rows; variance (bank minus ledger) was -15,192.25 INR
- 6 timing lags, 10 rounding differences, 3 duplicate settlements, 2 orphaned refunds, 0 unexplained
- Residual 0.00 and all 17 tests passed

## Findings and recommendations (write your own)
1. Which category had the largest rupee impact, and is it a real problem or only timing?
2. What would you ask the bank to fix first?
3. What control would prevent duplicates (for example, idempotency keys on retries)?

## Limitations
- Synthetic data, one currency (INR), one month.
- Matching is by transaction id only; a real system would also match on amount and date windows.
- SQLite is used for simplicity; the same queries run on MySQL with small syntax changes.
