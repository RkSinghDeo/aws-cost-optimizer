"""
FinOps Dashboard — Streamlit app backed by Athena.

Run locally:
    AWS_PROFILE=your-profile streamlit run dashboard/app.py

Shows:
  - total cost, last 7 days and number of services for the lookback window
  - daily cost trend
  - top 10 services by cost

The `date` column is a string in the Athena table, so the date filters below
need a cast before Athena will accept them. See the README.
"""

from __future__ import annotations

import os
import time

import boto3
import pandas as pd
import streamlit as st

st.set_page_config(page_title="AWS FinOps Dashboard", page_icon="💰", layout="wide")

WORKGROUP = os.environ.get("ATHENA_WORKGROUP", "finops-audit")
RESULTS_BUCKET = os.environ.get("ATHENA_RESULTS_BUCKET", "")
DATABASE = os.environ.get("ATHENA_DATABASE", "default")

athena = boto3.client("athena")
s3 = boto3.client("s3")


@st.cache_data(ttl=3600)
def run_query(sql: str) -> pd.DataFrame:
    resp = athena.start_query_execution(
        QueryString=sql,
        QueryExecutionContext={"Database": DATABASE},
        ResultConfiguration={"OutputLocation": f"s3://{RESULTS_BUCKET}/dashboard/"},
        WorkGroup=WORKGROUP,
    )
    qid = resp["QueryExecutionId"]

    for _ in range(60):
        state = athena.get_query_execution(QueryExecutionId=qid)["QueryExecution"]["Status"]["State"]
        if state == "SUCCEEDED":
            break
        if state in ("FAILED", "CANCELLED"):
            raise RuntimeError(f"Query {state}")
        time.sleep(2)

    result = athena.get_query_results(QueryExecutionId=qid)
    columns = [c["Label"] for c in result["ResultSet"]["ResultSetMetadata"]["ColumnInfo"]]
    rows = [[f.get("VarCharValue", "") for f in r["Data"]] for r in result["ResultSet"]["Rows"][1:]]
    return pd.DataFrame(rows, columns=columns)


# ── Sidebar ───────────────────────────────────────────────────────────────────
st.sidebar.title("FinOps Controls")
lookback_days = st.sidebar.slider("Lookback (days)", 7, 90, 30)

# ── Header ────────────────────────────────────────────────────────────────────
st.title("💰 AWS FinOps Dashboard")
st.caption("Real-time cost visibility powered by Cost Explorer → S3 → Athena")

col1, col2, col3 = st.columns(3)

# ── KPI cards ─────────────────────────────────────────────────────────────────
try:
    kpi_sql = f"""
    SELECT
        SUM(unblended_cost_usd)                                   AS total_cost,
        SUM(CASE WHEN date >= date_add('day', -7, current_date)
                 THEN unblended_cost_usd END)                     AS last_7d,
        COUNT(DISTINCT service)                                   AS active_services
    FROM finops_cost_by_service
    WHERE date >= date_add('day', -{lookback_days}, current_date)
    """
    kpi = run_query(kpi_sql)
    if not kpi.empty:
        col1.metric("Total Cost", f"${float(kpi['total_cost'].iloc[0]):,.2f}")
        col2.metric("Last 7 Days", f"${float(kpi['last_7d'].iloc[0]):,.2f}")
        col3.metric("Active Services", kpi["active_services"].iloc[0])
except Exception as e:
    st.warning(f"KPI query failed (is Athena configured?): {e}")

st.divider()

# ── Cost trend chart ──────────────────────────────────────────────────────────
st.subheader("Daily Cost Trend")
try:
    trend_sql = f"""
    SELECT date, SUM(unblended_cost_usd) AS daily_cost
    FROM finops_cost_by_service
    WHERE date >= date_add('day', -{lookback_days}, current_date)
    GROUP BY date
    ORDER BY date
    """
    trend_df = run_query(trend_sql)
    trend_df["daily_cost"] = trend_df["daily_cost"].astype(float)
    st.line_chart(trend_df.set_index("date")["daily_cost"])
except Exception as e:
    st.info(f"Trend data unavailable: {e}")

# ── Top services ──────────────────────────────────────────────────────────────
st.subheader("Top 10 Services by Cost")
try:
    top_sql = f"""
    SELECT service, SUM(unblended_cost_usd) AS total_cost
    FROM finops_cost_by_service
    WHERE date >= date_add('day', -{lookback_days}, current_date)
    GROUP BY service
    ORDER BY total_cost DESC
    LIMIT 10
    """
    top_df = run_query(top_sql)
    top_df["total_cost"] = top_df["total_cost"].astype(float)
    st.bar_chart(top_df.set_index("service")["total_cost"])
except Exception as e:
    st.info(f"Top services unavailable: {e}")

st.divider()
st.caption("Data refreshes every hour. Run the Cost Explorer Lambda to force refresh.")
