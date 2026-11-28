"""Streamlit dashboard for the reconciliation engine.   Run: streamlit run app.py"""
from pathlib import Path

import pandas as pd
import streamlit as st

from reconcile import (CATEGORIES, CATEGORY_LABELS, DEFAULT_ROUNDING_TOLERANCE_PAISE, fmt,
                       load_bank, load_ledger, reconcile)

st.set_page_config(page_title="Ledger Reconciliation", layout="wide")
st.title("Ledger vs Bank Reconciliation")

with st.sidebar:
    st.header("Inputs")
    ledger_up = st.file_uploader("internal_ledger.csv", type="csv")
    bank_up = st.file_uploader("bank_statement.csv", type="csv")
    tol = st.number_input("Rounding tolerance (paise)", 0, 100, DEFAULT_ROUNDING_TOLERANCE_PAISE)
    override_end = st.checkbox("Set period end manually")
    manual_end = st.date_input("Period end") if override_end else None

ledger_src = ledger_up or (Path("internal_ledger.csv") if Path("internal_ledger.csv").exists() else None)
bank_src = bank_up or (Path("bank_statement.csv") if Path("bank_statement.csv").exists() else None)
if ledger_src is None or bank_src is None:
    st.info("Upload both CSVs in the sidebar, or place them next to app.py.")
    st.stop()

try:
    res = reconcile(load_ledger(ledger_src), load_bank(bank_src), manual_end, int(tol))
except ValueError as e:
    st.error(str(e))
    st.stop()

s = res.stats
st.caption(f"Period ending {res.period_end.isoformat()} - all amounts INR")

c1, c2, c3, c4 = st.columns(4)
c1.metric("Ledger net total", fmt(s["ledger_total"]))
c2.metric("Bank settled in period", fmt(s["bank_total"]))
c3.metric("Variance (bank - ledger)", fmt(s["variance"]))
c4.metric("Unexplained residual", fmt(s["residual"]))

v1, v2, v3 = st.columns(3)
v1.metric("Successful payments", f"{s['ledger_payment_count']:,}", fmt(s["ledger_payment_volume"]), delta_color="off")
v2.metric("Exact matches", f"{s['matched_clean_count']:,}", fmt(s["matched_clean_paise"]), delta_color="off")
v3.metric("Matched with rounding diff", f"{s['matched_rounding_count']:,}", fmt(s["matched_rounding_paise"]),
          delta_color="off")

st.subheader("Variance bridge")
bridge = res.bridge()
table = pd.DataFrame({"Category": bridge["label"], "Records": bridge["records"],
                      "Impact (INR)": bridge["impact_paise"].map(fmt)})
left, right = st.columns([3, 2])
left.dataframe(table, hide_index=True, width="stretch")
right.bar_chart(pd.DataFrame({"Impact (INR)": bridge["impact_paise"] / 100}, index=bridge["label"]))

st.subheader("Findings")
tabs = st.tabs([f"{CATEGORY_LABELS[c]} ({len(res.by_category(c))})" for c in CATEGORIES])
for tab, cat in zip(tabs, CATEGORIES):
    with tab:
        sub = res.by_category(cat).drop(columns=["category", "impact_paise"])
        if sub.empty:
            st.success("None found.")
        else:
            st.dataframe(sub.astype(str), hide_index=True, width="stretch")

st.download_button("Download all findings (CSV)",
                   res.findings.drop(columns="impact_paise").to_csv(index=False),
                   "reconciliation_findings.csv", "text/csv")
