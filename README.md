# TravelNest organization defaults

Shared GitHub organization templates, reusable CI workflows, and Renovate presets.

## Reusable PR security workflow

Call `.github/workflows/security-pr.yml` from any repository pull-request workflow, pinned by commit SHA:

```yaml
name: security

on:
  pull_request:

permissions:
  contents: read

jobs:
  security:
    uses: TravelNest/.github/.github/workflows/security-pr.yml@<40-char-sha>
    with:
      run_python: true
      run_node: false
      run_terraform: true
      fail_on_findings: false
```

Each scanner runs with zero secrets and verifies its release binary against a pinned SHA256 checksum (`gitleaks`, `osv-scanner`, `ruff` `S` rules, `opengrep`, `trivy config`, and `zizmor`). Set `fail_on_findings: true` once observe mode is clean.

## Shared Renovate preset

Add a `renovate.json` file at the root of each repository extending the organization preset:

```json
{
  "$schema": "https://docs.renovatebot.com/renovate-schema.json",
  "extends": [
    "github>TravelNest/.github//renovate-preset.json"
  ]
}
```

The preset enforces a 7-day cooldown (`minimumReleaseAge`) on routine updates, zero cooldown on vulnerability alerts, weekly grouped patch and minor updates, SHA pinning for GitHub Actions, and `automerge: false`.