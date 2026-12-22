from aws_cdk import (
    Duration,
    RemovalPolicy,
    Stack,
    aws_athena as athena,
    aws_events as events,
    aws_events_targets as targets,
    aws_iam as iam,
    aws_lambda as lambda_,
    aws_s3 as s3,
    aws_stepfunctions as sfn,
)
from constructs import Construct

from infrastructure.constructs.cost_explorer import CostExplorerExport
from infrastructure.constructs.glue_audit import GlueAudit
from infrastructure.constructs.lambda_power_tuner import LambdaPowerTuner


class FinOpsStack(Stack):
    """
    AWS FinOps audit stack.

    Deploys:
    - S3 buckets for raw CUR data and Athena results
    - Lambda Power Tuning state machine (Step Functions)
    - Cost Explorer → S3 export Lambda (nightly)
    - Glue worker-utilization audit Lambda
    - Right-sizing recommendations Lambda
    - Athena workgroup for cost queries
    - EventBridge schedule: nightly audit at 02:00 UTC
    """

    def __init__(self, scope: Construct, construct_id: str, **kwargs: object) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # ── S3 buckets ────────────────────────────────────────────────────────
        cur_bucket = s3.Bucket(
            self,
            "CurBucket",
            bucket_name=f"finops-cur-{self.account}-{self.region}",
            versioned=False,
            removal_policy=RemovalPolicy.RETAIN,
            lifecycle_rules=[
                s3.LifecycleRule(
                    id="expire-old-reports",
                    expiration=Duration.days(90),
                    transitions=[
                        s3.Transition(
                            storage_class=s3.StorageClass.INTELLIGENT_TIERING,
                            transition_after=Duration.days(30),
                        )
                    ],
                )
            ],
        )

        athena_results_bucket = s3.Bucket(
            self,
            "AthenaResultsBucket",
            bucket_name=f"finops-athena-results-{self.account}-{self.region}",
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
            lifecycle_rules=[
                s3.LifecycleRule(id="expire-results", expiration=Duration.days(7))
            ],
        )

        # ── Athena workgroup ──────────────────────────────────────────────────
        workgroup = athena.CfnWorkGroup(
            self,
            "FinOpsWorkgroup",
            name="finops-audit",
            work_group_configuration=athena.CfnWorkGroup.WorkGroupConfigurationProperty(
                result_configuration=athena.CfnWorkGroup.ResultConfigurationProperty(
                    output_location=f"s3://{athena_results_bucket.bucket_name}/results/"
                ),
                enforce_work_group_configuration=True,
                publish_cloud_watch_metrics_enabled=True,
                bytes_scanned_cutoff_per_query=10 * 1024**3,  # 10 GB safety limit
            ),
        )

        # ── Shared Lambda execution role ──────────────────────────────────────
        lambda_role = iam.Role(
            self,
            "FinOpsLambdaRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaBasicExecutionRole"
                )
            ],
        )
        cur_bucket.grant_read_write(lambda_role)
        athena_results_bucket.grant_read_write(lambda_role)
        lambda_role.add_to_policy(
            iam.PolicyStatement(
                actions=[
                    "ce:GetCostAndUsage",
                    "ce:GetRightsizingRecommendation",
                    "ce:GetReservationUtilization",
                    "ce:GetSavingsPlansPurchaseRecommendation",
                    "athena:StartQueryExecution",
                    "athena:GetQueryExecution",
                    "athena:GetQueryResults",
                    "glue:GetJobs",
                    "glue:GetJobRuns",
                    "glue:GetJobRun",
                    "lambda:ListFunctions",
                    "lambda:GetFunctionConfiguration",
                    "cloudwatch:GetMetricStatistics",
                    "cloudwatch:GetMetricData",
                    "states:StartExecution",
                    "states:DescribeExecution",
                    "bedrock:InvokeModel",
                ],
                resources=["*"],
            )
        )

        # ── Lambda Power Tuner (Step Functions state machine) ─────────────────
        power_tuner = LambdaPowerTuner(self, "LambdaPowerTuner")

        # ── Cost Explorer export Lambda ───────────────────────────────────────
        cost_explorer = CostExplorerExport(
            self,
            "CostExplorerExport",
            cur_bucket=cur_bucket,
            athena_results_bucket=athena_results_bucket,
            workgroup_name=workgroup.name,
            lambda_role=lambda_role,
        )

        # ── Glue audit Lambda ─────────────────────────────────────────────────
        glue_audit = GlueAudit(
            self,
            "GlueAudit",
            cur_bucket=cur_bucket,
            lambda_role=lambda_role,
        )

        # ── Right-sizing recommendations Lambda ───────────────────────────────
        right_sizing_fn = lambda_.Function(
            self,
            "RightSizingFn",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="handler.handler",
            code=lambda_.Code.from_asset("lambdas/right_sizing"),
            role=lambda_role,
            timeout=Duration.minutes(10),
            memory_size=512,
            environment={
                "REPORT_BUCKET": cur_bucket.bucket_name,
                "REPORT_PREFIX": "right-sizing/",
                "CUR_BUCKET": cur_bucket.bucket_name,
                "ATHENA_RESULTS_BUCKET": athena_results_bucket.bucket_name,
                "ATHENA_WORKGROUP": workgroup.name,
                "POWER_TUNER_ARN": power_tuner.state_machine_arn,
            },
        )

        # ── Bedrock FinOps Analyst Lambda ─────────────────────────────────────
        bedrock_insights_fn = lambda_.Function(
            self,
            "BedrockInsightsFn",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="handler.handler",
            code=lambda_.Code.from_asset("lambdas/bedrock_insights"),
            role=lambda_role,
            timeout=Duration.minutes(5),
            memory_size=512,
            environment={
                "CUR_BUCKET": cur_bucket.bucket_name,
                "RIGHT_SIZING_PREFIX": "right-sizing/",
            },
            description="Asks Claude on Bedrock for a short summary of the nightly cost data",
        )

        # ── Nightly EventBridge schedule ──────────────────────────────────────
        # Cost Explorer + Glue + right-sizing run at 02:00 UTC.
        # Bedrock insights run at 03:00 UTC — after data collection is complete.
        audit_rule = events.Rule(
            self,
            "NightlyAuditRule",
            schedule=events.Schedule.cron(hour="2", minute="0"),
            description="Nightly FinOps audit — Cost Explorer export + Glue + right-sizing",
        )
        audit_rule.add_target(targets.LambdaFunction(cost_explorer.export_fn))
        audit_rule.add_target(targets.LambdaFunction(glue_audit.audit_fn))
        audit_rule.add_target(targets.LambdaFunction(right_sizing_fn))

        insights_rule = events.Rule(
            self,
            "NightlyInsightsRule",
            schedule=events.Schedule.cron(hour="3", minute="0"),
            description="Nightly Bedrock FinOps analysis — runs after data collection",
        )
        insights_rule.add_target(targets.LambdaFunction(bedrock_insights_fn))
