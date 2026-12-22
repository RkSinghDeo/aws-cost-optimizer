"""The power tuner: what it is allowed to do, and how it handles updates and errors."""

import base64
import importlib.util
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

from infrastructure.stacks import finops_stack

HANDLER = Path(__file__).resolve().parents[2] / "lambdas" / "audit_runner" / "handler.py"


@pytest.fixture(scope="module")
def policies():
    app = cdk.App()
    stack_class = next(
        c
        for c in vars(finops_stack).values()
        if isinstance(c, type) and issubclass(c, cdk.Stack) and c is not cdk.Stack
    )
    template = Template.from_stack(stack_class(app, "TestStack"))
    return template.find_resources("AWS::IAM::Policy")


def statements_with(policies, action):
    found = []
    for name, policy in policies.items():
        for st in policy["Properties"]["PolicyDocument"]["Statement"]:
            actions = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
            if action in actions:
                found.append((name, st))
    return found


def test_only_the_tuner_can_change_functions_and_only_tagged_ones(policies):
    found = statements_with(policies, "lambda:UpdateFunctionConfiguration")
    assert len(found) == 1
    name, statement = found[0]
    assert "PowerTuner" in name
    assert "lambda:InvokeFunction" in statement["Action"]
    assert statement["Condition"] == {
        "StringEquals": {"aws:ResourceTag/power-tuning": "allowed"}
    }


@pytest.fixture
def tuner():
    """The handler with a fake Lambda API that refuses calls made mid-update."""
    with patch("boto3.client", side_effect=lambda *a, **k: MagicMock()):
        spec = importlib.util.spec_from_file_location("audit_runner_handler", HANDLER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

    fn = {"memory": 512, "updating": False, "crash_at": None}

    def update(FunctionName, MemorySize):
        assert not fn["updating"], "update sent while another one was running"
        fn.update(memory=MemorySize, updating=True)

    def invoke(**kw):
        assert not fn["updating"], "invoked before the new memory was in place"
        billed = 100_000 / fn["memory"]
        log = f"REPORT RequestId: x\tBilled Duration: {billed} ms\t"
        resp = {"LogResult": base64.b64encode(log.encode()).decode()}
        if fn["crash_at"] == fn["memory"]:
            resp["FunctionError"] = "Unhandled"
        return resp

    client = module.lambda_client
    client.update_function_configuration.side_effect = update
    client.invoke.side_effect = invoke
    client.get_function_configuration.return_value = {"MemorySize": 512}
    client.get_waiter.return_value.wait.side_effect = lambda **k: fn.update(updating=False)
    module.fake = fn
    return module


def test_tries_every_size_and_puts_the_old_one_back(tuner):
    results = tuner.handler({"functionName": "api", "invocations": 1}, None)
    assert [r["memory_mb"] for r in results] == tuner.MEMORY_CONFIGS
    assert tuner.fake == {"memory": 512, "updating": False, "crash_at": None}

    report = tuner.handler({"action": "analyze", "results": {"Payload": results}}, None)
    assert report["recommendation"]["speed_optimal_memory_mb"] == 3008
    json.dumps(report)


def test_a_crashing_function_is_not_ranked(tuner):
    tuner.fake["crash_at"] = 128
    with pytest.raises(RuntimeError, match="failed at 128 MB"):
        tuner.handler({"functionName": "api", "invocations": 1}, None)
    assert tuner.fake["memory"] == 512
