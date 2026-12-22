"""Tests that run the right-sizing handler itself against a fake CloudWatch."""

import importlib.util
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

HANDLER = Path(__file__).resolve().parents[2] / "lambdas" / "right_sizing" / "handler.py"


@pytest.fixture
def handler():
    with patch("boto3.client", side_effect=lambda *a, **k: MagicMock()):
        spec = importlib.util.spec_from_file_location("right_sizing_handler", HANDLER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


def fake_cloudwatch(memory_by_function):
    """Answer the way CloudWatch does: memory exists only in LambdaInsights."""

    def get_metric_statistics(**kw):
        dims = {d["Name"]: d["Value"] for d in kw["Dimensions"]}
        if kw["Namespace"] == "LambdaInsights" and kw["MetricName"] == "used_memory_max":
            used = memory_by_function.get(dims.get("function_name"))
            return {"Datapoints": [{"Maximum": used}] if used else []}
        if kw["Namespace"] == "AWS/Lambda" and kw["MetricName"] == "Duration":
            return {"Datapoints": [{"Sum": 50_000_000.0}]}
        return {"Datapoints": []}

    return get_metric_statistics


def test_oversized_function_is_flagged(handler):
    handler.cw_client.get_metric_statistics = fake_cloudwatch({"api": 180.0, "busy": 450.0})
    recs, missing = handler._analyze_lambda_functions(
        [
            {"FunctionName": "api", "MemorySize": 1024},
            {"FunctionName": "busy", "MemorySize": 512},
        ]
    )
    assert [r["resource_name"] for r in recs] == ["api"]
    assert recs[0]["recommended_memory_mb"] == 256
    assert recs[0]["estimated_monthly_savings_usd"] > 0
    assert missing == []


def test_function_without_insights_is_reported_not_skipped(handler):
    handler.cw_client.get_metric_statistics = fake_cloudwatch({})
    handler.lambda_client.get_paginator.return_value.paginate.return_value = [
        {"Functions": [{"FunctionName": "no-insights", "MemorySize": 1024}]}
    ]
    handler.glue_client.get_jobs.return_value = {"Jobs": []}
    recs, missing = handler._analyze_lambda_functions([{"FunctionName": "no-insights", "MemorySize": 1024}])
    assert recs == []
    assert missing == ["no-insights"]
    handler.handler({}, None)  # the full run copes with it too
