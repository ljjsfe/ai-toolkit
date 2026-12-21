---
paths:
  - "**/*.tf"
  - "**/*.tfvars"
  - "**/cdk.json"
  - "**/serverless.yml"
  - "**/*cloudbuild*.yaml"
  - "**/Pulumi*.yaml"
---
# Cloud & IaC traps

- Terraform / OpenTofu: configure remote state with locking (S3 lockfile/DynamoDB or GCS) and
  never commit `.tfstate` or plaintext secrets in `.tfvars`. Protect stateful resources
  (databases, object buckets, KMS keys) with `lifecycle { prevent_destroy = true }`. Use
  `moved {}` blocks when refactoring resource addresses so state moves instead of destroying
  and recreating live data; inspect `terraform plan` before every `apply`.
- AWS bill and IAM traps: set an AWS Budgets alert on day one; attach free VPC Gateway
  Endpoints for S3 and DynamoDB in private subnets so traffic does not bleed through NAT
  Gateway per-GB charges; require IMDSv2 (`http_tokens = "required"`); authenticate CI with
  OIDC (`AssumeRoleWithWebIdentity`) instead of static IAM keys; never let a Lambda write back
  to the same S3 bucket/prefix that triggers it (infinite recursive loop).
- GCP bill and IAM traps: authenticate CI with Workload Identity Federation instead of exported
  JSON service-account keys; revoke `roles/editor` from default Compute/App Engine service
  accounts; cap Cloud Run `--max-instances` to bound runaway spend; set BigQuery
  `maximum_bytes_billed` on automated and ad-hoc queries.
- Multi-cloud billing attribution (AWS CUR 2.0, GCP BigQuery billing export, FOCUS): separate
  amortized vs unblended cost (Savings Plans, RIs, CUDs), audit untagged/unallocated share
  before showback, and isolate calendar-day effects and expired commitments before claiming
  real usage growth.
