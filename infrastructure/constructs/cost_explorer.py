from aws_cdk import (
    Duration,
    aws_iam as iam,
    aws_lambda as lambda_,
    aws_s3 as s3,
)
from constructs import Construct


class CostExplorerExport(Construct):
    """Exports AWS Cost & Usage data to S3, then creates an Athena table over it."""

    export_fn: lambda_.Function

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        cur_bucket: s3.Bucket,
        athena_results_bucket: s3.Bucket,
        workgroup_name: str,
        lambda_role: iam.Role,
    ) -> None:
        super().__init__(scope, construct_id)

        self.export_fn = lambda_.Function(
            self,
            "ExportFn",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="handler.handler",
            code=lambda_.Code.from_asset("lambdas/cost_explorer_export"),
            role=lambda_role,
            timeout=Duration.minutes(10),
            memory_size=512,
            environment={
                "CUR_BUCKET": cur_bucket.bucket_name,
                "ATHENA_RESULTS_BUCKET": athena_results_bucket.bucket_name,
                "ATHENA_WORKGROUP": workgroup_name,
            },
            description="Exports Cost Explorer data to S3 and surfaces Athena tables",
        )
