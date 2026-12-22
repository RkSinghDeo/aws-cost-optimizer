"""
Lambda Power Tuning orchestrator.

Fans out Lambda invocations at each memory configuration (128 MB → 3008 MB),
collects duration and billed-duration metrics, then computes cost per invocation
at each memory level.  The output is fed to the Step Functions analyzer task.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from typing import Any

import boto3

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

lambda_client = boto3.client("lambda")
sfn_client = boto3.client("stepfunctions")

MEMORY_CONFIGS = [128, 256, 512, 1024, 1769, 2048, 3008]
INVOCATIONS_PER_CONFIG = int(os.environ.get("INVOCATIONS_PER_CONFIG", "5"))


def _set_memory(function_name: str, memory_mb: int) -> None:
    """Change the memory and wait until the function really runs with it.

    Until the update is done, invokes still run at the old size and a second
    update is refused.
    """
    lambda_client.update_function_configuration(
        FunctionName=function_name,
        MemorySize=memory_mb,
    )
    lambda_client.get_waiter("function_updated").wait(
        FunctionName=function_name,
        WaiterConfig={"Delay": 2, "MaxAttempts": 60},
    )


def _invoke_at_memory(
    function_name: str,
    memory_mb: int,
    payload: dict[str, Any],
    invocations: int,
) -> dict[str, Any]:
    """Update memory, invoke N times, measure billed duration."""
    _set_memory(function_name, memory_mb)

    durations: list[float] = []
    for _ in range(invocations):
        resp = lambda_client.invoke(
            FunctionName=function_name,
            InvocationType="RequestResponse",
            Payload=json.dumps(payload).encode(),
            LogType="Tail",
        )
        if resp.get("FunctionError"):
            # A run that crashes early looks fast and cheap, so don't rank it
            raise RuntimeError(f"{function_name} failed at {memory_mb} MB with this payload")

        log_tail = base64.b64decode(resp.get("LogResult", "")).decode("utf-8", errors="replace")
        for line in log_tail.splitlines():
            if "Billed Duration" in line:
                # REPORT RequestId: ... Billed Duration: 123 ms
                parts = line.split("Billed Duration:")
                if len(parts) > 1:
                    ms = float(parts[1].strip().split()[0])
                    durations.append(ms)
                    break

    avg_duration_ms = sum(durations) / len(durations) if durations else 0
    # Lambda pricing: $0.0000166667 per GB-second
    cost_per_invocation = (memory_mb / 1024) * (avg_duration_ms / 1000) * 0.0000166667

    return {
        "memory_mb": memory_mb,
        "avg_duration_ms": round(avg_duration_ms, 2),
        "cost_per_invocation_usd": round(cost_per_invocation, 8),
        "invocations": invocations,
    }


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    action = event.get("action", "tune")

    if action == "analyze":
        results = event.get("results", {}).get("Payload", [])
        if not results:
            return {"recommendation": "no data", "results": []}

        # Find cost-optimal and speed-optimal configs
        cost_optimal = min(results, key=lambda r: r["cost_per_invocation_usd"])
        speed_optimal = min(results, key=lambda r: r["avg_duration_ms"])

        return {
            "recommendation": {
                "cost_optimal_memory_mb": cost_optimal["memory_mb"],
                "cost_per_invocation_usd": cost_optimal["cost_per_invocation_usd"],
                "speed_optimal_memory_mb": speed_optimal["memory_mb"],
                "avg_duration_ms": speed_optimal["avg_duration_ms"],
            },
            "all_results": results,
        }

    # Default: fan-out tuning
    function_name = event.get("functionName")
    payload = event.get("payload", {})
    memory_configs = event.get("memoryConfigs", MEMORY_CONFIGS)
    invocations = event.get("invocations", INVOCATIONS_PER_CONFIG)

    if not function_name:
        raise ValueError("functionName is required")

    logger.info("Tuning %s across %d memory configs", function_name, len(memory_configs))

    # Capture original memory to restore after tuning
    original_config = lambda_client.get_function_configuration(FunctionName=function_name)
    original_memory = original_config["MemorySize"]

    results = []
    try:
        for mem in memory_configs:
            result = _invoke_at_memory(function_name, mem, payload, invocations)
            results.append(result)
            logger.info("Memory %d MB → avg %.1f ms, cost $%.8f", mem, result["avg_duration_ms"], result["cost_per_invocation_usd"])
    finally:
        # Always restore original memory
        _set_memory(function_name, original_memory)
        logger.info("Restored %s to original %d MB", function_name, original_memory)

    return results
