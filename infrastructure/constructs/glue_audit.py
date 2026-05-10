from aws_cdk import (
    Duration,
    aws_iam as iam,
    aws_lambda as lambda_,
    aws_s3 as s3,
)
from constructs import Construct


class GlueAudit(Construct):
    """
    Audits AWS Glue job worker utilization.

    Queries CloudWatch metrics for every Glue job in the account,
    computes actual vs. allocated DPU hours, and writes a utilization
    report to S3 with right-sizing recommendations (e.g., switch from
    G.2X to G.1X workers where memory headroom > 50%).
    """

    audit_fn: lambda_.Function

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        cur_bucket: s3.Bucket,
        lambda_role: iam.Role,
    ) -> None:
        super().__init__(scope, construct_id)

        self.audit_fn = lambda_.Function(
            self,
            "GlueAuditFn",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="handler.handler",
            code=lambda_.Code.from_asset("lambdas/right_sizing"),
            role=lambda_role,
            timeout=Duration.minutes(10),
            memory_size=256,
            environment={
                "REPORT_BUCKET": cur_bucket.bucket_name,
                "REPORT_PREFIX": "glue-utilization/",
            },
            description="Audits Glue DPU utilization and generates right-sizing recommendations",
        )
