"""
AI cost summary: reads the nightly cost export and the right-sizing report from
S3, asks Claude on Amazon Bedrock for a short write-up and saves it back to S3.

The totals are worked out here, not by the model. Claude only gets finished
figures to write about.
"""

import json
import os
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

import boto3

s3 = boto3.client("s3")
bedrock = boto3.client("bedrock-runtime", region_name=os.environ.get("AWS_REGION", "us-east-1"))

CUR_BUCKET = os.environ["CUR_BUCKET"]
COST_PREFIX = "cost-explorer/"
RIGHT_SIZING_PREFIX = os.environ.get("RIGHT_SIZING_PREFIX", "right-sizing/")
# A US inference profile. Outside the US regions, set MODEL_ID to a local one.
MODEL_ID = os.environ.get("MODEL_ID", "us.anthropic.claude-sonnet-5-5")
# Covers the model's thinking as well as the summary itself
MAX_TOKENS = 8000
TOP_SERVICES = 10


def _load_latest(prefix: str) -> str | None:
    """Return the text of the newest object under *prefix*, or None."""
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=CUR_BUCKET, Prefix=prefix)
    objects = [o for page in pages for o in page.get("Contents", [])]
    if not objects:
        return None
    latest = max(objects, key=lambda o: o["LastModified"])
    return s3.get_object(Bucket=CUR_BUCKET, Key=latest["Key"])["Body"].read().decode()


def _summarise_costs(jsonl: str) -> str:
    """Total the export per service, with the last 7 days against the 7 before."""
    rows = [json.loads(line) for line in jsonl.splitlines() if line.strip()]
    if not rows:
        raise RuntimeError("The cost export is empty")
    last_day = max(date.fromisoformat(r["date"]) for r in rows)
    week, two_weeks = last_day - timedelta(days=7), last_day - timedelta(days=14)

    total: dict[str, float] = defaultdict(float)
    recent: dict[str, float] = defaultdict(float)
    before: dict[str, float] = defaultdict(float)
    for r in rows:
        day, cost = date.fromisoformat(r["date"]), r["unblended_cost_usd"]
        total[r["service"]] += cost
        if day > week:
            recent[r["service"]] += cost
        elif day > two_weeks:
            before[r["service"]] += cost

    def line(name: str, services: list[str]) -> str:
        t, now, prev = (sum(d[s] for s in services) for d in (total, recent, before))
        return f"  - {name}: ${t:,.2f} total, ${now:,.2f} in the last 7 days, ${prev:,.2f} in the 7 days before"

    ranked = sorted(total, key=total.__getitem__, reverse=True)
    lines = [line("All services", ranked)]
    lines += [line(s, [s]) for s in ranked[:TOP_SERVICES]]
    if ranked[TOP_SERVICES:]:
        lines.append(line("Everything else", ranked[TOP_SERVICES:]))
    first_day = min(r["date"] for r in rows)
    return f"Costs from {first_day} to {last_day}:\n" + "\n".join(lines)


def _summarise_findings(report: dict | None) -> str:
    if report is None:
        return "The right-sizing report is missing."
    lines = []
    for r in report["recommendations"][:10]:
        if r["resource_type"] == "Lambda":
            lines.append(
                f"  - Lambda {r['resource_name']}: uses {r['max_memory_used_mb']} MB of "
                f"{r['current_memory_mb']} MB, try {r['recommended_memory_mb']} MB, "
                f"saves about ${r['estimated_monthly_savings_usd']:,.2f} a month"
            )
        else:
            lines.append(
                f"  - Glue job {r['resource_name']}: {r['current_workers']} "
                f"{r['current_worker_type']} workers, check if {r['recommended_worker_type']} is enough"
            )
    summary = report["summary"]
    lines.append(
        f"Estimated Lambda savings: ${summary['estimated_monthly_savings_usd']:,.2f} a month. "
        f"Functions with no memory data to check: {summary['lambda_without_memory_data']}."
    )
    return "Audit findings:\n" + "\n".join(lines)


def _build_prompt(costs: str, findings: str) -> str:
    return f"""Write a summary of this AWS account's costs for an engineering lead, in plain English and at most 400 words.

Use these four headings:
1. Biggest costs and trends
2. Quick wins for this week
3. Bigger changes for the next few months
4. What this could save

Use only the figures below. Do not estimate any others. If the data does not cover something, say so.

{costs}

{findings}"""


def _invoke_claude(prompt: str) -> str:
    response = bedrock.invoke_model(
        modelId=MODEL_ID,
        body=json.dumps(
            {
                "anthropic_version": "bedrock-2023-05-31",
                "max_tokens": MAX_TOKENS,
                "messages": [{"role": "user", "content": prompt}],
            }
        ),
        contentType="application/json",
        accept="application/json",
    )
    result = json.loads(response["body"].read())
    # The reply can start with thinking blocks, so pick out the text
    text = "".join(b["text"] for b in result["content"] if b["type"] == "text").strip()
    if not text or result.get("stop_reason") == "max_tokens":
        raise RuntimeError(f"No complete summary came back ({result.get('stop_reason')})")
    return text


def _save_report(summary: str, right_sizing: dict | None) -> str:
    now = datetime.now(timezone.utc)
    savings = right_sizing["summary"]["estimated_monthly_savings_usd"] if right_sizing else None
    report = {
        "generated_at": now.isoformat(),
        "model": MODEL_ID,
        "executive_summary": summary,
        "estimated_monthly_savings_usd": savings,
    }
    key = f"bedrock-insights/{now:%Y-%m-%d}/finops_report.json"
    s3.put_object(
        Bucket=CUR_BUCKET,
        Key=key,
        Body=json.dumps(report, indent=2),
        ContentType="application/json",
    )
    return key


def handler(event: dict, context: object) -> dict:
    costs = _load_latest(COST_PREFIX)
    if costs is None:
        raise RuntimeError(f"No cost export under s3://{CUR_BUCKET}/{COST_PREFIX}")
    report = _load_latest(RIGHT_SIZING_PREFIX)
    right_sizing = json.loads(report) if report else None

    prompt = _build_prompt(_summarise_costs(costs), _summarise_findings(right_sizing))
    summary = _invoke_claude(prompt)
    key = _save_report(summary, right_sizing)
    print(f"Summary saved to s3://{CUR_BUCKET}/{key}")

    return {"statusCode": 200, "report_s3_key": key, "summary_preview": summary[:500]}
