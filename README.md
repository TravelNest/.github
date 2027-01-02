# TravelNest organization defaults

Shared GitHub organization templates, reusable CI workflows, and Renovate presets.

## Reusable security workflows (`security-pr.yml` and `security-upload.yml`)

Security scanning and S3 report ingestion are split across two reusable workflows:

- `.github/workflows/security-pr.yml` runs six SHA256-verified security scanners (`gitleaks`, `osv-scanner`, `ruff` `S` rules, `opengrep`, `trivy config`, and `zizmor`) using strictly `contents: read` permissions (zero `id-token: write`). On eligible default-branch runs when `upload_artifacts: true`, each scanner uploads a 1-day machine-readable JSON/SARIF workflow artifact.
- `.github/workflows/security-upload.yml` downloads those scan report artifacts, authenticates to AWS via OIDC (`id-token: write`), and writes each non-empty report to the SecOps S3 inbox (`tn-sec-inbox-038233125622`) for automated ingestion into DefectDojo.

### Why two separate reusable workflows?

GitHub Actions statically validates every nested job's `permissions:` against the calling job's `permissions:` **before** evaluating any `if:` condition. If an `id-token: write` upload job were placed inside `security-pr.yml`, every `contents: read`-only caller (including pull-request workflows) would fail immediately at startup with `startup_failure`.

Splitting scanning (`security-pr.yml`, `contents: read` only) from OIDC upload (`security-upload.yml`, `id-token: write` only) guarantees pull requests and forks never hold AWS OIDC permissions, keeps `contents: read`-only callers working cleanly, and lets default-branch and scheduled runs chain `security-upload` directly after `security-pr` without re-running scanners.

### Chained two-job caller pattern

Pin both reusable workflow references to a verified 40-character commit SHA of `TravelNest/.github` (never a mutable branch or tag):

```yaml
name: security

on:
  pull_request:
  push:
    branches:
      - main
  workflow_dispatch:
  schedule:
    - cron: "0 4 * * 1"

permissions: {}

jobs:
  security-pr:
    permissions:
      contents: read
    uses: TravelNest/.github/.github/workflows/security-pr.yml@<40-char-sha>
    with:
      run_python: false
      run_node: true
      run_terraform: false
      fail_on_findings: false
      upload_artifacts: true

  security-upload:
    needs: [security-pr]
    if: ${{ !cancelled() && (github.event_name == 'schedule' || ((github.event_name == 'push' || github.event_name == 'workflow_dispatch') && github.ref == format('refs/heads/{0}', github.event.repository.default_branch))) }}
    permissions:
      id-token: write # Required for AWS OIDC federation to upload scan reports to S3
    uses: TravelNest/.github/.github/workflows/security-upload.yml@<40-char-sha>
    with:
      aws_role_arn: arn:aws:iam::038233125622:role/workloads/secops/production/ci-ingest-<repo>
      s3_inbox_bucket: tn-sec-inbox-038233125622
      tier: non-pci
      aws_account_id: "901809178720"
      environment: production
```

Adjust `push.branches` to match your repository's default branch (`main` or `master`). Even with `upload_artifacts: true`, `security-pr.yml` only uploads 1-day artifacts on `schedule` runs or on `push`/`workflow_dispatch` runs targeting the repository's default branch (never on `pull_request` or `pull_request_target`). Inside `security-upload.yml`, the `upload-reports` job enforces the same default-branch/schedule defense-in-depth gate before requesting AWS OIDC credentials.

If a repository only needs PR scanning without S3 ingestion, omit the `security-upload` job and set `upload_artifacts: false` (the default).

### Inputs

#### `security-pr.yml`

| Input | Type | Default | Description |
| --- | --- | --- | --- |
| `run_python` | boolean | `true` | Run `ruff` `S` security rules (and `opengrep`) when `*.py` files exist. Asserts in test files (`S101`) are ignored. |
| `run_node` | boolean | `false` | Run `opengrep` when JS/TS files exist (`osv-scanner` scans lockfiles automatically). |
| `run_terraform` | boolean | `true` | Run `trivy config` (`HIGH`, `CRITICAL`) on Terraform and Dockerfiles. |
| `fail_on_findings` | boolean | `false` | Observe mode when `false` (`continue-on-error: true`); enforce mode when `true`. |
| `accept_aws_managed_keys` | boolean | `true` | Skip Trivy and opengrep checks that only ask for a customer-managed KMS key (see below). PCI callers must set `false`. |
| `upload_artifacts` | boolean | `false` | Upload 1-day scan report artifacts on eligible default-branch/schedule runs for `security-upload.yml`. |

#### `security-upload.yml`

| Input | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `aws_role_arn` | string | yes | — | Write-only OIDC IAM role ARN in `038233125622` (`ci-ingest-<repo>`). |
| `s3_inbox_bucket` | string | no | `tn-sec-inbox-038233125622` | Target S3 inbox bucket for `s3-importer`. |
| `tier` | string | no | `non-pci` | Data classification tier (`non-pci` or `pci`). |
| `aws_account_id` | string | no | `""` | Optional 12-digit AWS account ID for DefectDojo engagement naming (`<account_id>:<environment>`). |
| `environment` | string | no | `production` | Target environment name for DefectDojo engagement naming. |

### AWS-managed encryption keys

Outside PCI, encryption at rest with an AWS-managed key is enough. TravelNest decided this for the whole estate on 2026-12-17, because a customer-managed key adds cost and key-policy work without a real gain for these resources. So `trivy-config` skips the checks that only ask for a customer-managed key (some are `LOW` and listed so a severity change doesn't bring them back): CloudWatch Logs, DocumentDB, DynamoDB, EBS, ECR, RDS Performance Insights, Neptune, S3, SQS and SNS. `opengrep` skips its three rules of the same kind: `aws-cloudwatch-log-group-unencrypted`, `aws-dynamodb-table-unencrypted` and `aws-lambda-environment-unencrypted`.

These checks are not skipped:

- Secrets Manager (`AWS-0098`), because secrets need a key policy that controls who can decrypt them. It is `LOW`, so this job doesn't report it, but the decision doesn't cover it.
- CloudTrail (`AWS-0015`), because a customer-managed key separates who can read the audit logs.
- Redshift (`AWS-0084`), because the same check also reports a cluster with no encryption.

Checks for missing encryption also still run. PCI repositories must call `security-pr.yml` with `accept_aws_managed_keys: false`.

### Observe mode vs enforce mode

- **Observe mode (`fail_on_findings: false`)**: Scan jobs run with `continue-on-error: true` so existing findings do not block merges while teams baseline and triage issues in DefectDojo.
- **Enforce mode (`fail_on_findings: true`)**: Scan jobs fail the workflow whenever findings are detected. On pull requests, only new findings count (see below).
- In both modes, scan report artifacts are uploaded even when a scanner exits non-zero (findings present), and `security-upload` uses `!cancelled()` so findings are still uploaded to S3 on eligible default-branch and scheduled runs.

### Pull requests fail only on new findings

On `pull_request` events that target the repository's default branch, each scanner job fails only on findings that the pull request adds, counting each instance. A pull request into any other branch gets a full scan, because its author chooses that base and changing the base later does not re-run the checks. So stacked pull requests stay red on findings already in the repository. Callers should add `edited` to their `pull_request` types, so that changing a pull request's base re-runs the scan. `pull_request_target` is not supported and fails every scanner job, because its checkout is the base branch. Findings that are already on the base commit (`github.event.pull_request.base.sha`) do not fail the job. They stay visible in DefectDojo through the default-branch and scheduled runs, which still scan the whole repository.

| Scanner job | How a pull request is compared with its base |
| --- | --- |
| `gitleaks` | Scans only the pull request's commits (`--log-opts=<base>..<head>`), then the lines the pull request adds (`git diff <base> HEAD`), which also covers lines added while resolving a merge commit. |
| `opengrep` | Runs with `--baseline-commit <base>`. |
| `osv-scanner` | Scans the base commit in a separate worktree. A finding is new if its key (ecosystem, package name and vulnerability ID) appears more times than in the base scan. New findings pass with a warning when the pull request lowers the total number of findings and none of the new ones is critical (score 9 or more, or no score). |
| `ruff-security`, `zizmor` | Scans the base commit in a separate worktree. A finding is new if its key (rule ID and file path) appears more times than in the base scan. |
| `trivy-config` | Scans the base commit in a separate worktree. A finding is new if its key (check ID, target file and cause resource) appears more times than in the base scan. |

The job fails closed: it fails if the base commit is missing from the checkout, if a scanner errors on either commit, or if a report is not valid JSON. The log lists each new finding. On pull requests the `gitleaks` and `opengrep` reports in `/tmp/secops-reports/` hold only the new findings. These reports are never uploaded from pull requests. Keys carry no line number or version, so a pull request that removes one finding and adds another with the same key passes.

Pull requests that the `travelnest-secops-agent` App opens from a `secops/revert-*` branch run only `gitleaks`. A rollback brings back the findings that the reverted change fixed, so the other scanners would hold it up. GitHub counts a skipped job as passed. The default-branch scan reports those findings after the merge.

### New services need their full setup

On pull requests, the `service-readiness` job looks for Lambda functions and ECS services that the pull request adds. It warns about each one that misses part of its setup:

- a CloudWatch alarm on its failures or its dead-letter queue
- a log group with an expiry
- its own role, with a permissions boundary
- its own security group, not the shared `development` or `production` group
- for ECS, automatic rollback

It **only warns** and never blocks a merge. Existing services, renames, moves and preview stacks are left alone.

The job reads Terraform source in the service's own folder (`.github/scripts/service_readiness.py`), not a plan. So it warns about an alarm that lives in another folder or in Grafana, and it can't see a role that comes in as a variable. The nightly check in TravelNest/secops reads the same controls from live AWS.

### Report artifacts, S3 keys, and write-only KMS upload

On eligible default-branch and scheduled runs, each scanner emits a validated machine-readable JSON/SARIF report into `/tmp/secops-reports/`, uploads it as a 1-day workflow artifact, and `security-upload.yml` writes each non-empty regular report file to S3 under `<tier>/<repo>/<filename>` using single-part `aws s3api put-object --server-side-encryption aws:kms`:

| Scanner job | Artifact name | S3 key | `scanner` metadata | `test_title` metadata |
| --- | --- | --- | --- | --- |
| `gitleaks` | `secops-report-gitleaks` | `<tier>/<repo>/gitleaks.json` | `gitleaks` | `gitleaks-scan` |
| `osv-scanner` | `secops-report-osv` | `<tier>/<repo>/osv.json` | `osv` | `osv-scanner` |
| `ruff-security` | `secops-report-ruff` | `<tier>/<repo>/ruff.sarif.json` | `ruff` | `ruff-sarif` |
| `opengrep` | `secops-report-opengrep` | `<tier>/<repo>/opengrep.sarif.json` | `opengrep` | `opengrep-sast` |
| `trivy-config` | `secops-report-trivy-config` | `<tier>/<repo>/trivy-config.json` | `trivy` | `trivy-config` |
| `zizmor` | `secops-report-zizmor` | `<tier>/<repo>/zizmor.sarif.json` | `zizmor` | `zizmor-sarif` |

Using single-part `aws s3api put-object` (rather than `aws s3 cp`) enforces a strict write-only IAM boundary: the OIDC ingest role only needs `s3:PutObject` on its `<tier>/<repo>/*` prefix plus `kms:GenerateDataKey` and `kms:Encrypt` on the inbox KMS key, with **zero `kms:Decrypt`** (and zero `s3:GetObject`, `s3:ListBucket`, or `s3:DeleteObject`). High-level `aws s3 cp` automatically switches to multipart uploads on objects of 8 MiB or larger, which requires `kms:Decrypt` on SSE-KMS buckets; `aws s3api put-object` guarantees single-part uploads up to 5 GiB without needing decrypt permissions. All uploads specify `--server-side-encryption aws:kms` to satisfy the bucket's `DenyUnencryptedUploads` policy.

## Reusable Terraform stack workflows

Four workflows run a service's Terraform in CI and give each pull request its own short-lived stack. Each service repo calls them in a few lines. They hold no account IDs or role names: each job assumes the role in its GitHub environment's `AWS_DEPLOY_ROLE_ARN` variable. TravelNest/zero-trust `iam/modules/service-with-previews` makes those roles, and TravelNest/terraform `modules/preview/` holds the pull request stack modules.

| Workflow | Runs on | GitHub environment | What it does |
| --- | --- | --- | --- |
| `stack-deploy.yml` with `workspace` | Push to the default branch | `development`, `production` | Builds and pushes the image (ECS), plans, refuses a plan that deletes anything but `allow_replace` types, applies, and rolls the ECS service onto the revision this apply registered. The first run copies in the state named in `legacy-state.conf`. With `sbom_role_arn` (the repo's `ci-ingest-<repo>` role), it then uploads a CycloneDX SBOM per running image digest or Lambda `CodeSha256`, which `sbom-rescanner` in TravelNest/secops matches to what runs. |
| `stack-deploy.yml` with `pr_number` | `pull_request` | `branch` | The same for the pull request's `pr-<hash>` workspace, where `<hash>` is the first 8 hex digits of the md5 of the PR number |
| `stack-destroy.yml` | `pull_request` `closed` | `branch` | Destroys the pull request's stack, then deletes its workspace |
| `stack-sweep.yml` | A nightly `schedule` | `branch` | Destroys the stacks of pull requests that are no longer open, of bot pull requests (Renovate, @secops) untouched for 3 hours, and ECS stacks idle for 7 days. The next push redeploys a stack. Scales ECS stacks idle for a day to 0. Fails closed |
| `terraform-plan.yml` | `pull_request` | `plan` | Plans `development` or `production` read-only and comments the changed resources on the pull request |

The Terraform root must:

- use the S3 backend in `travelnest-terraform-state` with `key = "<service>"` and `workspace_key_prefix = "<service>/workspaces"`
- for ECS, take `var.image_tag` (a commit SHA, or `pr-<hash>-<sha>`) and output `ecs_cluster`, `ecs_service` and `task_family`
- for Lambda, read its code from `artifact_path`, which a build job in the caller uploads as `artifact_name`

### Callers

Pin each reference to a 40-character commit SHA of this repository. A job that calls a workflow must grant every permission the workflow's jobs ask for.

```yaml
# .github/workflows/deploy.yml
on:
  push:
    branches: [master]
permissions: {}
jobs:
  development:
    name: Deploy - Development
    permissions: { id-token: write, contents: read }
    uses: TravelNest/.github/.github/workflows/stack-deploy.yml@<sha>
    with: { service: <service>, working_directory: infra, workspace: development }
    secrets: { git_credentials: "${{ secrets.TEST_PAT_CREDENTIALS }}" }
  production:
    name: Deploy - Production
    needs: development
    permissions: { id-token: write, contents: read }
    uses: TravelNest/.github/.github/workflows/stack-deploy.yml@<sha>
    with:
      service: <service>
      working_directory: infra
      workspace: production
      sbom_role_arn: arn:aws:iam::038233125622:role/workloads/secops/production/ci-ingest-<repo>
    secrets: { git_credentials: "${{ secrets.TEST_PAT_CREDENTIALS }}" }
```

```yaml
# .github/workflows/pull_request_stack.yml
on:
  pull_request:
    types: [opened, synchronize, reopened, closed]
permissions: {}
jobs:
  deploy:
    if: github.event.action != 'closed' && github.event.pull_request.head.repo.full_name == github.repository
    permissions: { id-token: write, contents: read }
    uses: TravelNest/.github/.github/workflows/stack-deploy.yml@<sha>
    with: { service: <service>, working_directory: infra, pr_number: "${{ github.event.pull_request.number }}" }
  destroy:
    if: github.event.action == 'closed' && github.event.pull_request.head.repo.full_name == github.repository
    permissions: { id-token: write, contents: read }
    uses: TravelNest/.github/.github/workflows/stack-destroy.yml@<sha>
    with: { working_directory: infra, pr_number: "${{ github.event.pull_request.number }}" }
```

```yaml
# .github/workflows/stack_sweep.yml
on:
  schedule:
    - cron: "0 3 * * *"
  workflow_dispatch:
permissions: {}
jobs:
  sweep:
    permissions: { id-token: write, contents: read, pull-requests: read }
    uses: TravelNest/.github/.github/workflows/stack-sweep.yml@<sha>
    with: { service: <service>, working_directory: infra }
```

A repo with several roots calls each workflow once per root, for example in a matrix: the concurrency groups hold the root, so roots deploy in parallel and a destroy still waits for its own root's apply. Pin `stack-deploy.yml`, `stack-destroy.yml` and `stack-sweep.yml` to the same SHA, so their groups match.

For plans on pull requests, call `terraform-plan.yml` once per workspace with `permissions: { id-token: write, contents: read, pull-requests: write }`. Its role can read development's and production's state, so leave it out if that state holds secrets.

Other inputs: `kind: lambda` with `artifact_name` and `artifact_path` (`terraform-plan.yml` takes them too); `build_context`, `dockerfile` and `build_secrets` (one `id=value` per line, for `RUN --mount=type=secret`); `image_repository` when development's and production's images aren't `service/<service>-{workspace}`; `check_running_task_definition` for a service's first move into CI; `allow_replace`; `terraform_version`.

## Pinning by 40-character commit SHA

Every GitHub Action and reusable workflow reference must be pinned to a full 40-character commit SHA (never a tag or branch name). Resolve the current `master` commit SHA of `TravelNest/.github` before adding or updating a caller workflow:

```bash
gh api repos/TravelNest/.github/commits/master --jq '.sha'
```

## Shared Renovate preset

Add a `renovate.json` file at the root of each repository extending the organization preset using the explicit `//` file path syntax:

```json
{
  "$schema": "https://docs.renovatebot.com/renovate-schema.json",
  "extends": [
    "github>TravelNest/.github//renovate-preset.json"
  ]
}
```

The preset enforces a 7-day cooldown (`minimumReleaseAge`) on routine updates, zero cooldown on vulnerability alerts, weekly grouped patch and minor updates, 40-character SHA pinning for GitHub Actions, and `automerge: false`.

Where a rule turns automerge on, Renovate merges the PR itself (`platformAutomerge: false`) once every check on the branch passes. GitHub's own auto-merge would never fire: it doesn't use the Mend Renovate bypass on the `human-review` ruleset, so it waits for an approval that never comes.