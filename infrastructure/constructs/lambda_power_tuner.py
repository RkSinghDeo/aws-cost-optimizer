from aws_cdk import (
    ArnFormat,
    Stack,
    aws_iam as iam,
    aws_stepfunctions as sfn,
    aws_stepfunctions_tasks as tasks,
    aws_lambda as lambda_,
    Duration,
)
from constructs import Construct

# Only functions carrying this tag can be tuned. Tuning changes a function's
# memory while it runs, so nobody should be able to do it to any function.
TUNING_TAG = "power-tuning"
TUNING_TAG_VALUE = "allowed"


class LambdaPowerTuner(Construct):
    """
    A small Step Functions version of Lambda Power Tuning.

    Runs a target Lambda at several memory sizes (128 MB to 3008 MB) and
    returns the cheapest and the fastest one. The target needs the tag
    power-tuning=allowed.

    Based on the idea in https://github.com/alexcasalboni/aws-lambda-power-tuning
    """

    state_machine_arn: str

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
    ) -> None:
        super().__init__(scope, construct_id)

        # The tuner gets its own role, so the nightly audit Lambdas stay read-only
        # towards the functions they look at.
        functions_arn = Stack.of(self).format_arn(
            service="lambda",
            resource="function",
            resource_name="*",
            arn_format=ArnFormat.COLON_RESOURCE_NAME,
        )
        tuner_role = iam.Role(
            self,
            "PowerTunerRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaBasicExecutionRole"
                )
            ],
        )
        tuner_role.add_to_policy(
            iam.PolicyStatement(
                actions=["lambda:GetFunctionConfiguration"],
                resources=[functions_arn],
            )
        )
        tuner_role.add_to_policy(
            iam.PolicyStatement(
                actions=["lambda:UpdateFunctionConfiguration", "lambda:InvokeFunction"],
                resources=[functions_arn],
                conditions={
                    "StringEquals": {f"aws:ResourceTag/{TUNING_TAG}": TUNING_TAG_VALUE}
                },
            )
        )

        # Orchestrator Lambda — fans out invocations at each memory level
        orchestrator = lambda_.Function(
            self,
            "PowerTunerOrchestrator",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="handler.handler",
            code=lambda_.Code.from_asset("lambdas/audit_runner"),
            role=tuner_role,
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
