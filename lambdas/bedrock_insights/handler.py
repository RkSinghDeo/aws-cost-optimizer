"""
Bedrock FinOps Analyst — reads Cost Explorer + right-sizing data from S3,
calls Claude 3.5 Sonnet to generate an executive FinOps summary, and
saves the report back to S3.
"""

import json
import os
from datetime import datetime, timezone

import boto3

s3 = boto3.client("s3")
bedrock = boto3.client("bedrock-runtime", region_name=os.environ.get("AWS_REGION", "us-east-1"))

CUR_BUCKET = os.environ["CUR_BUCKET"]
MODEL_ID = "anthropic.claude-3-5-sonnet-20241022-v2:0"
MAX_TOKENS = 2048


def _load_latest_report(prefix: str) -> dict | None:
    """Return the most recently written JSON report under *prefix* in CUR_BUCKET."""
    resp = s3.list_objects_v2(Bucket=CUR_BUCKET, Prefix=prefix)
    objects = resp.get("Contents", [])
    if not objects:
        return None
    latest = max(objects, key=lambda o: o["LastModified"])
    body = s3.get_object(Bucket=CUR_BUCKET, Key=latest["Key"])["Body"].read()
    return json.loads(body)


def _load_cost_summary() -> str:
    """Load last 30-day cost summary lines from S3 (JSON Lines format)."""
    prefix = "cost-explorer/"
    resp = s3.list_objects_v2(Bucket=CUR_BUCKET, Prefix=prefix)
    objects = sorted(resp.get("Contents", []), key=lambda o: o["LastModified"], reverse=True)
    if not objects:
        return "No cost data available."

    lines = []
    body = s3.get_object(Bucket=CUR_BUCKET, Key=objects[0]["Key"])["Body"].read().decode()
    for line in body.strip().splitlines()[:30]:  # cap at 30 days
        try:
            record = json.loads(line)
            date = record.get("date", "?")
            service = record.get("service", "?")
            amount = record.get("amount_usd", 0)
            lines.append(f"  {date} | {service}: ${amount:.2f}")
        except json.JSONDecodeError:
            continue
    return "\n".join(lines) if lines else "No cost records parsed."


def _build_prompt(cost_summary: str, right_sizing: dict | None, glue_report: dict | None) -> str:
    sections = [
        "You are an expert AWS FinOps analyst. Analyze the following AWS cost and utilization data "
        "and produce a concise executive summary (≤400 words) with:\n"
        "1. Top cost drivers and trends\n"
        "2. Immediate quick wins (actionable this week)\n"
        "3. Strategic optimizations (1–3 month horizon)\n"
        "4. Estimated monthly savings potential\n\n"
        "Format the output in clear sections with bullet points. Be specific with dollar amounts.\n\n"
        "--- COST EXPLORER DATA (last 30 days) ---\n" + cost_summary,
    ]

    if right_sizing:
        flagged = right_sizing.get("flagged_functions", [])[:10]
        total_savings = right_sizing.get("estimated_monthly_savings_usd", 0)
        fn_lines = "\n".join(
            f"  - {f['function_name']}: {f['max_memory_used_mb']}MB used / {f['configured_memory_mb']}MB configured"
            for f in flagged
        )
        sections.append(
            f"\n--- LAMBDA RIGHT-SIZING (top 10 over-provisioned) ---\n"
            f"Estimated monthly savings: ${total_savings:.2f}\n{fn_lines}"
        )

    if glue_report:
        jobs = glue_report.get("audit_results", [])[:5]
        job_lines = "\n".join(
            f"  - {j['job_name']}: avg DPU={j.get('avg_dpu_used', '?')}, "
            f"avg duration={j.get('avg_duration_seconds', '?')}s"
            for j in jobs
        )
        sections.append(f"\n--- GLUE JOB UTILIZATION (top 5 jobs) ---\n{job_lines}")

    sections.append(
        "\n--- END OF DATA ---\n\nProvide your executive FinOps summary now:"
    )
    return "\n".join(sections)


def _invoke_claude(prompt: str) -> str:
    body = {
        "anthropic_version": "bedrock-2023-05-31",
        "max_tokens": MAX_TOKENS,
        "messages": [{"role": "user", "content": prompt}],
    }
    response = bedrock.invoke_model(
        modelId=MODEL_ID,
        body=json.dumps(body),
        contentType="application/json",
        accept="application/json",
    )
    result = json.loads(response["body"].read())
    return result["content"][0]["text"]


def _save_report(summary: str, right_sizing: dict | None) -> str:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "model": MODEL_ID,
        "executive_summary": summary,
        "estimated_monthly_savings_usd": (
            right_sizing.get("estimated_monthly_savings_usd", 0) if right_sizing else 0
        ),
    }
    key = f"bedrock-insights/{today}/finops_report.json"
    s3.put_object(
        Bucket=CUR_BUCKET,
        Key=key,
        Body=json.dumps(report, indent=2),
        ContentType="application/json",
    )
    return key


def handler(event: dict, context: object) -> dict:
    print("Bedrock FinOps Analyst — loading cost data")

    cost_summary = _load_cost_summary()
    right_sizing = _load_latest_report("right-sizing-reports/")
    glue_report = _load_latest_report("glue-audit-reports/")

    prompt = _build_prompt(cost_summary, right_sizing, glue_report)
    print(f"Invoking {MODEL_ID} — prompt length: {len(prompt)} chars")

    summary = _invoke_claude(prompt)
    saved_key = _save_report(summary, right_sizing)

    print(f"Report saved to s3://{CUR_BUCKET}/{saved_key}")
    print("--- Executive Summary ---")
    print(summary)

    return {
        "statusCode": 200,
        "report_s3_key": saved_key,
        "summary_preview": summary[:500],
    }
