"""The AI summary has to see what the other Lambdas really write.

The exporter, the audit and the summary run for real against a fake S3. Only
the AWS cost, metric and model answers are made up.
"""

import importlib.util
import io
import json
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import boto3
import pytest
from moto import mock_aws

LAMBDAS = Path(__file__).resolve().parents[2] / "lambdas"
BUCKET = "cost-bucket"


def load(name):
    spec = importlib.util.spec_from_file_location(f"{name}_handler", LAMBDAS / name / "handler.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def nightly(monkeypatch):
    for key, value in {
        "AWS_DEFAULT_REGION": "us-east-1",
        "AWS_REGION": "us-east-1",
        "AWS_ACCESS_KEY_ID": "test",
        "AWS_SECRET_ACCESS_KEY": "test",
        "CUR_BUCKET": BUCKET,
        "ATHENA_RESULTS_BUCKET": BUCKET,
        "REPORT_BUCKET": BUCKET,
        "REPORT_PREFIX": "right-sizing/",
    }.items():
        monkeypatch.setenv(key, value)

    with mock_aws():
        s3 = boto3.client("s3")
        s3.create_bucket(Bucket=BUCKET)

        export = load("cost_explorer_export")
        yesterday = date.today() - timedelta(days=1)
        # EC2 costs 10 a day, then 20 a day in the last week. S3 stays at 1.
        days = [
            {
                "TimePeriod": {"Start": (yesterday - timedelta(days=n)).isoformat()},
                "Groups": [
                    {
                        "Keys": [service, "usage"],
                        "Metrics": {
                            "UnblendedCost": {"Amount": str(cost)},
                            "UsageQuantity": {"Amount": "1"},
                        },
                    }
                    for service, cost in (("Amazon EC2", 20 if n < 7 else 10), ("Amazon S3", 1))
                ],
            }
            for n in range(30)
        ]
        export.ce_client = MagicMock()
        export.ce_client.get_cost_and_usage.return_value = {"ResultsByTime": days}
        export.athena_client = MagicMock()

        audit = load("right_sizing")
        audit._get_lambda_functions = lambda: [
            {"FunctionName": "api", "MemorySize": 1024},
            {"FunctionName": "no-insights", "MemorySize": 512},
        ]
        audit._get_max_memory_used = lambda name, days=14: 180.0 if name == "api" else None
        audit._estimate_lambda_savings = lambda *a, **k: 42.5
        audit.glue_client = MagicMock()
        audit.glue_client.get_jobs.return_value = {
            "Jobs": [{"Name": "nightly-load", "WorkerType": "G.2X", "NumberOfWorkers": 10}]
        }

        summary = load("bedrock_insights")
        reply = {
            "stop_reason": "end_turn",
            "content": [
                {"type": "thinking", "thinking": "hmm"},
                {"type": "text", "text": "EC2 went up."},
            ],
        }
        summary.bedrock = MagicMock()
        summary.bedrock.invoke_model.side_effect = lambda **k: {
            "body": io.BytesIO(json.dumps(reply).encode())
        }
        summary.reply = reply
        yield export, audit, summary, s3


def prompt_sent(summary):
    body = summary.bedrock.invoke_model.call_args.kwargs["body"]
    return json.loads(body)["messages"][0]["content"]


def test_claude_gets_the_real_costs_and_findings(nightly):
    export, audit, summary, s3 = nightly
    export.handler({}, None)
    audit.handler({}, None)
    result = summary.handler({}, None)

    prompt = prompt_sent(summary)
    assert "Amazon EC2: $370.00 total, $140.00 in the last 7 days, $70.00 in the 7 days before" in prompt
    assert "All services: $400.00 total" in prompt
    assert "Lambda api: uses 180.0 MB of 1024 MB, try 256 MB, saves about $42.50 a month" in prompt
    assert "Glue job nightly-load: 10 G.2X workers" in prompt
    assert "Functions with no memory data to check: 1." in prompt

    saved = json.loads(s3.get_object(Bucket=BUCKET, Key=result["report_s3_key"])["Body"].read())
    assert saved["executive_summary"] == "EC2 went up."
    assert saved["estimated_monthly_savings_usd"] == 42.5


def test_no_cost_data_means_no_made_up_summary(nightly):
    _, _, summary, _ = nightly
    with pytest.raises(RuntimeError, match="No cost export"):
        summary.handler({}, None)
    summary.bedrock.invoke_model.assert_not_called()


def test_cut_off_summary_is_not_saved(nightly):
    export, _, summary, s3 = nightly
    export.handler({}, None)
    summary.reply["stop_reason"] = "max_tokens"
    with pytest.raises(RuntimeError, match="No complete summary"):
        summary.handler({}, None)
    assert "Contents" not in s3.list_objects_v2(Bucket=BUCKET, Prefix="bedrock-insights/")


def test_stack_points_the_audit_and_the_summary_at_the_same_folder():
    import aws_cdk as cdk
    from aws_cdk.assertions import Template

    from infrastructure.stacks import finops_stack

    stack_class = next(
        c
        for c in vars(finops_stack).values()
        if isinstance(c, type) and issubclass(c, cdk.Stack) and c is not cdk.Stack
    )
    template = Template.from_stack(stack_class(cdk.App(), "TestStack"))
    envs = [
        f["Properties"].get("Environment", {}).get("Variables", {})
        for f in template.find_resources("AWS::Lambda::Function").values()
    ]
    written = {e["REPORT_PREFIX"] for e in envs if "REPORT_BUCKET" in e}
    read = {e["RIGHT_SIZING_PREFIX"] for e in envs if "RIGHT_SIZING_PREFIX" in e}
    assert read and read <= written
