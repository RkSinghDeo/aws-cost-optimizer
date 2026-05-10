#!/usr/bin/env python3
import aws_cdk as cdk
from infrastructure.stacks.finops_stack import FinOpsStack

app = cdk.App()

env = cdk.Environment(
    account=app.node.try_get_context("account"),
    region=app.node.try_get_context("region") or "us-east-1",
)

FinOpsStack(app, "AwsCostOptimizerStack", env=env)

app.synth()
