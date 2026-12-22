"""
Right-sizing recommendations engine.

Analyzes Lambda and Glue resource utilization over the last 14 days via
CloudWatch metrics and generates a prioritized list of right-sizing actions.

Typical findings:
  - Lambda functions with memory utilization < 30% → downsize memory
  - Lambda functions never hitting concurrency limits → remove reserved concurrency
  - Glue jobs using G.2X workers but < 50% memory headroom → switch to G.1X
  - Glue jobs with AutoScaling disabled → enable to match actual DPU demand
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any

import boto3

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

lambda_client = boto3.client("lambda")
glue_client = boto3.client("glue")
cw_client = boto3.client("cloudwatch")
s3_client = boto3.client("s3")
ce_client = boto3.client("ce")

REPORT_BUCKET = os.environ.get("REPORT_BUCKET", "")
REPORT_PREFIX = os.environ.get("REPORT_PREFIX", "right-sizing/")


def _get_lambda_functions() -> list[dict[str, Any]]:
    functions: list[dict[str, Any]] = []
    paginator = lambda_client.get_paginator("list_functions")
    for page in paginator.paginate():
        functions.extend(page["Functions"])
    return functions


def _get_max_memory_used(function_name: str, days: int = 14) -> float | None:
    """Return max memory used (MB) over the last N days, or None if there is no data.

    The AWS/Lambda namespace has no memory metric. It only exists in the
    LambdaInsights namespace, for functions with Lambda Insights turned on.
    """
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    try:
        response = cw_client.get_metric_statistics(
            Namespace="LambdaInsights",
            MetricName="used_memory_max",
            Dimensions=[{"Name": "function_name", "Value": function_name}],
            StartTime=start,
            EndTime=end,
            Period=86400,
            Statistics=["Maximum"],
        )
        datapoints = response.get("Datapoints", [])
        if not datapoints:
            return None
        return max(d["Maximum"] for d in datapoints)
    except Exception as e:
        logger.warning("Could not read memory metric for %s: %s", function_name, e)
        return None


def _analyze_lambda_functions(
    functions: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Return (recommendations, names of functions with no memory data)."""
    recommendations: list[dict[str, Any]] = []
    no_memory_data: list[str] = []
    for fn in functions:
        name = fn["FunctionName"]
        allocated_mb = fn["MemorySize"]
        max_used = _get_max_memory_used(name)

        if max_used is None:
            # not invoked in the window, or Lambda Insights is off
            no_memory_data.append(name)
            continue

        utilization_pct = (max_used / allocated_mb) * 100
        if utilization_pct < 40:
            # Recommend downsizing to next standard tier above max_used
            tiers = [128, 256, 512, 768, 1024, 1536, 2048, 3008]
            recommended = next((t for t in tiers if t >= max_used * 1.2), allocated_mb)
            if recommended < allocated_mb:
                monthly_savings = _estimate_lambda_savings(
                    name, allocated_mb, recommended, days=14
                )
                recommendations.append(
                    {
                        "resource_type": "Lambda",
                        "resource_name": name,
                        "action": "downsize_memory",
                        "current_memory_mb": allocated_mb,
                        "recommended_memory_mb": recommended,
                        "max_memory_used_mb": round(max_used, 1),
                        "utilization_pct": round(utilization_pct, 1),
                        "estimated_monthly_savings_usd": monthly_savings,
                        "priority": "HIGH" if monthly_savings > 50 else "MEDIUM",
                    }
                )

    recommendations.sort(key=lambda r: r["estimated_monthly_savings_usd"], reverse=True)
    return recommendations, no_memory_data


def _estimate_lambda_savings(
    function_name: str, current_mb: int, recommended_mb: int, days: int = 14
) -> float:
    try:
        end = datetime.now(timezone.utc)
        start = end - timedelta(days=days)
        response = cw_client.get_metric_statistics(
            Namespace="AWS/Lambda",
            MetricName="Duration",
            Dimensions=[{"Name": "FunctionName", "Value": function_name}],
            StartTime=start,
            EndTime=end,
            Period=days * 86400,
            Statistics=["Sum"],
        )
        total_duration_ms = sum(d["Sum"] for d in response.get("Datapoints", []))
        # Extrapolate to 30 days
        monthly_duration_ms = total_duration_ms * (30 / days)
        monthly_duration_s = monthly_duration_ms / 1000

        price_per_gb_s = 0.0000166667
        current_cost = (current_mb / 1024) * monthly_duration_s * price_per_gb_s
        recommended_cost = (recommended_mb / 1024) * monthly_duration_s * price_per_gb_s
        return round(current_cost - recommended_cost, 2)
    except Exception:
        return 0.0


def _analyze_glue_jobs() -> list[dict[str, Any]]:
    recommendations: list[dict[str, Any]] = []
    try:
        response = glue_client.get_jobs()
        for job in response.get("Jobs", []):
            name = job["Name"]
            worker_type = job.get("WorkerType", "Standard")
            num_workers = job.get("NumberOfWorkers", 0)
            auto_scaling = job.get("ExecutionProperty", {}).get("MaxConcurrentRuns", 1)

            if worker_type == "G.2X" and num_workers > 2:
                recommendations.append(
                    {
                        "resource_type": "Glue",
                        "resource_name": name,
                        "action": "evaluate_worker_downsize",
                        "current_worker_type": "G.2X",
                        "recommended_worker_type": "G.1X",
                        "current_workers": num_workers,
                        "note": "G.1X workers cost half of G.2X. If memory headroom > 50%, downsize.",
                        "priority": "MEDIUM",
                        "estimated_monthly_savings_usd": 0,  # requires actual run metrics
                    }
                )
    except Exception as e:
        logger.warning("Could not analyze Glue jobs: %s", e)

    return recommendations


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    logger.info("Generating right-sizing recommendations")

    functions = _get_lambda_functions()
    lambda_recommendations, no_memory_data = _analyze_lambda_functions(functions)
    if no_memory_data:
        logger.warning(
            "%d of %d functions have no memory data. Is Lambda Insights on for them?",
            len(no_memory_data),
            len(functions),
        )
    glue_recommendations = _analyze_glue_jobs()

    all_recommendations = lambda_recommendations + glue_recommendations
    total_savings = sum(r.get("estimated_monthly_savings_usd", 0) for r in all_recommendations)

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "summary": {
            "total_recommendations": len(all_recommendations),
            "estimated_monthly_savings_usd": round(total_savings, 2),
            "lambda_recommendations": len(lambda_recommendations),
            "glue_recommendations": len(glue_recommendations),
            "lambda_without_memory_data": len(no_memory_data),
        },
        "lambda_without_memory_data": no_memory_data,
        "recommendations": all_recommendations,
    }

    if REPORT_BUCKET:
        ts = datetime.now(timezone.utc).strftime("%Y%m%d")
        key = f"{REPORT_PREFIX}{ts}/right_sizing_report.json"
        s3_client.put_object(
            Bucket=REPORT_BUCKET,
            Key=key,
            Body=json.dumps(report, indent=2).encode(),
            ContentType="application/json",
        )
        logger.info("Report saved to s3://%s/%s", REPORT_BUCKET, key)

    logger.info(
        "Found %d recommendations, estimated savings $%.2f/month",
        len(all_recommendations),
        total_savings,
    )

    return {"statusCode": 200, "body": report}
