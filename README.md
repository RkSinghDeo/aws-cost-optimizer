# aws-cost-optimizer

[![CI](https://github.com/RkSinghDeo/aws-cost-optimizer/actions/workflows/ci.yml/badge.svg)](https://github.com/RkSinghDeo/aws-cost-optimizer/actions/workflows/ci.yml)

> **Cost work I've done:** At Ameriprise I built a Lambda auto-scaling framework that cut Informatica compute use by 30% and saves about $50,000 a year. This repo is my own build, separate from that work.

Most teams find AWS waste when the invoice lands, a month after the money is gone. The usual culprits are boring: a Lambda function given 1024 MB that never uses 200, or a Glue job on G.2X workers that would run fine on G.1X at half the price per worker. This repo is the small, nightly version of the audit I would do by hand. It pulls 30 days of cost from Cost Explorer into S3 and Athena, checks every Lambda function's peak memory against what it is given, flags Glue jobs worth a second look, and asks Claude on Bedrock to write the findings up in plain English. A separate Step Functions tuner measures one function at several memory sizes when you want a real answer instead of a guess.

## How it fits together

```mermaid
flowchart LR
    subgraph nightly["EventBridge, 02:00 UTC"]
        CEX[cost_explorer_export Lambda]
        RS[RightSizingFn<br/>lambdas/right_sizing]
        GA[GlueAuditFn<br/>same code as RightSizingFn]
    end

    CE[(Cost Explorer API)] --> CEX
    CW[(CloudWatch<br/>LambdaInsights + AWS/Lambda)] --> RS
    CW --> GA
    GLUE[(Glue GetJobs)] --> RS
    GLUE --> GA

    CEX -->|cost-explorer/daily/start/*.jsonl| S3[(finops-cur bucket<br/>90 day expiry)]
    CEX -->|CREATE EXTERNAL TABLE| ATH[Athena workgroup<br/>finops-audit, 10 GB cutoff]
    RS -->|right-sizing/date/report.json| S3
    GA -->|glue-utilization/date/report.json| S3

    S3 --> BI[bedrock_insights Lambda<br/>EventBridge, 03:00 UTC]
    BI -->|finished totals only| CL[Claude on Bedrock]
    CL --> BI
    BI -->|bedrock-insights/date/finops_report.json| S3

    ATH --> DASH[Streamlit dashboard<br/>run locally]

    YOU([you, by hand]) --> SFN[Step Functions<br/>power tuner]
    SFN -->|set memory, invoke, read billed ms| TGT[functions tagged<br/>power-tuning=allowed]
```

What each piece really does:

- **Cost export** (`lambdas/cost_explorer_export`). One `GetCostAndUsage` call for the last 30 days, daily, grouped by service and usage type, following `NextPageToken`. Rows go to S3 as JSON Lines under a folder named for the window's start date, and the Lambda creates the Athena table if it is missing.
- **Right-sizing** (`lambdas/right_sizing`). Lists every function, reads `used_memory_max` from the `LambdaInsights` namespace over 14 days, and flags any function peaking under 40% of its memory. The suggested size is the smallest standard tier at least 20% above the peak. Savings come from the function's real `Duration` sum over the same 14 days, scaled to 30 days, at $0.0000166667 per GB-second. Functions with no Insights data are listed by name instead of being skipped silently, because the plain `AWS/Lambda` namespace has no memory metric at all.
- **Glue check**. Part of the same handler. It flags jobs on G.2X with more than two workers. It reads job config only, not run metrics, so it says "evaluate" and puts no dollar figure on it.
- **AI summary** (`lambdas/bedrock_insights`). Totals each service for the whole window, the last 7 days and the 7 before, in Python, then hands Claude those finished numbers plus the top 10 findings. The prompt tells it not to estimate anything else. A reply cut off at `max_tokens` is treated as a failure rather than saved half written.
- **Power tuner** (`infrastructure/constructs/lambda_power_tuner.py`, `lambdas/audit_runner`). Runs a function 5 times at each of 128, 256, 512, 1024, 1769, 2048 and 3008 MB, reads billed duration from the log tail, and returns the cheapest and the fastest size. It waits for each memory update to finish before invoking, refuses to rank a size where the function errored, and always puts the original memory back. It has its own role, and that role can only update or invoke functions tagged `power-tuning=allowed`.

## Running it

The checks CI runs, locally:

```bash
python -m venv .venv && source .venv/bin/activate
pip install "aws-cdk-lib>=2.170,<3" "constructs>=10,<11" boto3 pandas pytest moto
pytest -q                          # 16 tests, no AWS needed
CDK_OUTDIR=cdk.out python app.py   # synth only, nothing is deployed
```

To deploy into your own account (CI never deploys and holds no AWS credentials):

```bash
npm install -g aws-cdk
cdk bootstrap aws://ACCOUNT_ID/us-east-1
cdk deploy --context account=ACCOUNT_ID --context region=us-east-1
```

Before the first nightly run, turn on [Lambda Insights](https://docs.aws.amazon.com/lambda/latest/dg/monitoring-insights.html) for the functions you want checked. Read the cost section first, because Insights is the expensive part.

The dashboard runs on your machine against the deployed Athena workgroup:

```bash
pip install streamlit
export AWS_PROFILE=your-profile
export ATHENA_WORKGROUP=finops-audit
export ATHENA_RESULTS_BUCKET=finops-athena-results-ACCOUNT_ID-us-east-1
streamlit run dashboard/app.py
```

To tune one function, tag it and start the state machine. It changes the function's memory while it runs, so use a copy or a quiet function:

```bash
aws lambda tag-resource \
  --resource arn:aws:lambda:us-east-1:ACCOUNT_ID:function:my-function \
  --tags power-tuning=allowed

aws stepfunctions start-execution \
  --state-machine-arn <PowerTunerStateMachine ARN from the stack outputs or console> \
  --input '{"functionName": "my-function", "invocations": 5, "payload": {}}'
```

## What it costs to run

This is an estimate, not a bill. I have not run it in an account. Assumptions: us-east-1, 20 functions with Lambda Insights on and invoked at least once an hour, the cost export taking 3 pages a night, and the nightly Claude call using about 1,500 input and 3,000 output tokens (8,000 is the cap). Prices are from the AWS Cost Explorer and CloudWatch pricing pages read on 31 Dec 2026. The Sonnet 5.5 US profile price ($2.20 in, $11.00 out per 1M tokens) is from a third-party price list, because the Bedrock model card only points at the pricing page.

| Item | How it is priced | Per month |
|---|---|---|
| Lambda Insights metrics | 8 metrics per function at $0.30 each | $48.00 |
| Cost Explorer API | $0.01 per request, each page counts | $0.90 |
| Claude on Bedrock | 30 calls | $1.09 ($2.74 if every call hits the cap) |
| CloudWatch metric reads | about $0.01 per 1,000 requests past the free tier | under $0.03 |
| Lambda, S3, Athena, EventBridge | a few short runs and kilobytes of data | under $0.10 |
| **Total** | | **about $50** |

The tool itself is close to free. Watching memory is not. Insights costs up to $2.40 a month per function, so for a function that would only save $1 a month by shrinking, the measurement costs more than the fix. That is the main reason for the first point below.

## What I would do differently

- **Start from Compute Optimizer.** AWS Compute Optimizer already gives Lambda memory recommendations from 14 days of history, refreshed daily. I would read those first and only turn Insights on for the functions it cannot judge, instead of paying to measure everything.
- **The Athena table double counts.** Every night writes a new 30-day file under a new folder, and the table's location is the parent folder, which Athena reads in full. After a week, most days appear 7 times, so any sum over the table is too high. The fix is one partition per run date and queries that pick the latest, or one file per day overwritten in place. The AI summary is not affected because it reads only the newest file.
- **The dashboard queries compare a string to a date.** `date` is declared `string` and the SQL compares it to `date_add('day', -N, current_date)`. Athena's engine does not cast strings to dates on its own, so I expect those queries to fail until the column is a `date` or the SQL casts it. I have not run it against Athena to confirm. The header docstring also promises a recommendations table and a Glue heatmap that are not there.
- **The Glue audit is the right-sizing Lambda twice.** `GlueAudit` packages `lambdas/right_sizing`, so the whole Lambda memory scan runs two times a night into two prefixes. The Glue check itself only reads job config, and `get_jobs` is not paginated, so accounts with many jobs see only the first page. A real Glue check would read `glue.driver.jvm.heap.usage` and DPU-hours from job runs.
- **One broad role for four Lambdas.** The shared role has Cost Explorer, Athena, Glue, CloudWatch and `bedrock:InvokeModel` on `*`, plus a few Cost Explorer actions nothing calls. Each function should get only what it uses, and the model ARN should be named.
- **Some tests check arithmetic, not code.** `test_audit_logic.py` recomputes the 40% threshold inline instead of calling the handler. The handler, power tuner and AI summary tests do exercise real code; the audit ones should too.
- **Use the CUR 2.0 data export for anything bigger.** The Cost Explorer API is fine for one account and 30 days. For an organization, a CUR 2.0 feed from Data Exports into S3 gives resource-level line items without paging an API.

## If you want this done on your account

I run this as a fixed-price **FinOps Audit**: a 3-week engagement covering the cost report, power tuning runs, Glue right-sizing, S3 storage-class review and Savings Plan modelling. Entry audits are $2,500 to $5,000 and mid-market accounts $8K to $15K, and I can also price it as a share of savings you have validated. Details are on [my site](https://rksinghdeo.github.io/finops.html).
