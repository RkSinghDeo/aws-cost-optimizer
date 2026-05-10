"""
Exports AWS Cost & Usage data to S3 via the Cost Explorer API.

Pulls the last 30 days of daily costs grouped by service and resource,
writes a JSON Lines file to S3, then creates (or repairs) an Athena table
so the data is immediately queryable via SQL.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import date, timedelta
from typing import Any

import boto3

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

ce_client = boto3.client("ce")
s3_client = boto3.client("s3")
athena_client = boto3.client("athena")

CUR_BUCKET = os.environ["CUR_BUCKET"]
ATHENA_RESULTS_BUCKET = os.environ["ATHENA_RESULTS_BUCKET"]
ATHENA_WORKGROUP = os.environ.get("ATHENA_WORKGROUP", "finops-audit")


def _date_range(days: int = 30) -> tuple[str, str]:
    end = date.today()
    start = end - timedelta(days=days)
    return start.isoformat(), end.isoformat()


def _fetch_cost_by_service(start: str, end: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    paginator = ce_client.get_paginator("get_cost_and_usage") if hasattr(ce_client, "get_paginator") else None

    kwargs: dict[str, Any] = {
        "TimePeriod": {"Start": start, "End": end},
        "Granularity": "DAILY",
        "Metrics": ["UnblendedCost", "UsageQuantity"],
        "GroupBy": [
            {"Type": "DIMENSION", "Key": "SERVICE"},
            {"Type": "DIMENSION", "Key": "USAGE_TYPE"},
        ],
    }

    response = ce_client.get_cost_and_usage(**kwargs)
    for period in response.get("ResultsByTime", []):
        period_start = period["TimePeriod"]["Start"]
        for group in period.get("Groups", []):
            service, usage_type = group["Keys"]
            cost = float(group["Metrics"]["UnblendedCost"]["Amount"])
            usage = float(group["Metrics"]["UsageQuantity"]["Amount"])
            rows.append(
                {
                    "date": period_start,
                    "service": service,
                    "usage_type": usage_type,
                    "unblended_cost_usd": round(cost, 6),
                    "usage_quantity": round(usage, 4),
                }
            )

    while response.get("NextPageToken"):
        response = ce_client.get_cost_and_usage(
            **kwargs, NextPageToken=response["NextPageToken"]
        )
        for period in response.get("ResultsByTime", []):
            period_start = period["TimePeriod"]["Start"]
            for group in period.get("Groups", []):
                service, usage_type = group["Keys"]
                cost = float(group["Metrics"]["UnblendedCost"]["Amount"])
                usage = float(group["Metrics"]["UsageQuantity"]["Amount"])
                rows.append(
                    {
                        "date": period_start,
                        "service": service,
                        "usage_type": usage_type,
                        "unblended_cost_usd": round(cost, 6),
                        "usage_quantity": round(usage, 4),
                    }
                )

    return rows


def _write_to_s3(rows: list[dict[str, Any]], start: str) -> str:
    key = f"cost-explorer/daily/{start}/cost_by_service.jsonl"
    body = "\n".join(json.dumps(r) for r in rows)
    s3_client.put_object(
        Bucket=CUR_BUCKET,
        Key=key,
        Body=body.encode(),
        ContentType="application/x-ndjson",
    )
    s3_uri = f"s3://{CUR_BUCKET}/cost-explorer/daily/{start}/"
    logger.info("Wrote %d rows to %s", len(rows), s3_uri)
    return s3_uri


def _ensure_athena_table(s3_prefix: str) -> None:
    ddl = f"""
    CREATE EXTERNAL TABLE IF NOT EXISTS finops_cost_by_service (
        `date`               string,
        service              string,
        usage_type           string,
        unblended_cost_usd   double,
        usage_quantity       double
    )
    ROW FORMAT SERDE 'org.openx.data.jsonserde.JsonSerDe'
    LOCATION 's3://{CUR_BUCKET}/cost-explorer/daily/'
    TBLPROPERTIES ('has_encrypted_data'='false')
    """
    response = athena_client.start_query_execution(
        QueryString=ddl,
        ResultConfiguration={
            "OutputLocation": f"s3://{ATHENA_RESULTS_BUCKET}/ddl-results/"
        },
        WorkGroup=ATHENA_WORKGROUP,
    )
    logger.info("DDL query submitted: %s", response["QueryExecutionId"])


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    start, end = _date_range(days=30)
    logger.info("Exporting Cost Explorer data %s → %s", start, end)

    rows = _fetch_cost_by_service(start, end)
    s3_prefix = _write_to_s3(rows, start)
    _ensure_athena_table(s3_prefix)

    total_cost = sum(r["unblended_cost_usd"] for r in rows)
    by_service: dict[str, float] = {}
    for r in rows:
        by_service[r["service"]] = by_service.get(r["service"], 0) + r["unblended_cost_usd"]

    top_services = sorted(by_service.items(), key=lambda x: x[1], reverse=True)[:10]

    logger.info("Total cost last 30 days: $%.2f", total_cost)
    for svc, cost in top_services:
        logger.info("  %s: $%.2f", svc, cost)

    return {
        "statusCode": 200,
        "rows_exported": len(rows),
        "total_cost_usd": round(total_cost, 2),
        "top_services": [{"service": s, "cost_usd": round(c, 2)} for s, c in top_services],
        "s3_prefix": s3_prefix,
    }
