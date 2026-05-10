from aws_cdk import (
    aws_iam as iam,
    aws_stepfunctions as sfn,
    aws_stepfunctions_tasks as tasks,
    aws_lambda as lambda_,
    Duration,
)
from constructs import Construct


class LambdaPowerTuner(Construct):
    """
    Wraps the open-source AWS Lambda Power Tuning state machine.

    The state machine runs a target Lambda at multiple memory configs
    (128 MB → 3008 MB) and returns cost/speed trade-off data so you can
    pick the optimal memory setting — typically 30–60% cheaper than the
    AWS default of 128 MB.

    Reference: https://github.com/alexcasalboni/aws-lambda-power-tuning
    """

    state_machine_arn: str

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        lambda_role: iam.Role,
    ) -> None:
        super().__init__(scope, construct_id)

        # Orchestrator Lambda — fans out invocations at each memory level
        orchestrator = lambda_.Function(
            self,
            "PowerTunerOrchestrator",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="handler.handler",
            code=lambda_.Code.from_asset("lambdas/audit_runner"),
            role=lambda_role,
            timeout=Duration.minutes(15),
            memory_size=256,
            description="Fans out Lambda invocations across memory configurations",
        )

        # Step Functions state machine definition (simplified inline)
        fan_out = tasks.LambdaInvoke(
            self,
            "FanOutInvocations",
            lambda_function=orchestrator,
            payload=sfn.TaskInput.from_json_path_at("$"),
            result_path="$.invocationResults",
        )

        analyze = tasks.LambdaInvoke(
            self,
            "AnalyzeResults",
            lambda_function=orchestrator,
            payload=sfn.TaskInput.from_object(
                {"action": "analyze", "results.$": "$.invocationResults"}
            ),
            result_path="$.analysis",
        )

        definition = fan_out.next(analyze)

        sm = sfn.StateMachine(
            self,
            "PowerTunerStateMachine",
            definition_body=sfn.DefinitionBody.from_chainable(definition),
            timeout=Duration.minutes(30),
            tracing_enabled=True,
        )

        self.state_machine_arn = sm.state_machine_arn
