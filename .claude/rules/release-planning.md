# Release Planning

## Milestone Assignment

- **A spec and its tickets** go in their effort's milestone.
- **A version milestone** (`v1.0.0`) is one release's home: its release issue, its blockers and, at release, every merged pull request of its range. Work that already has a milestone stays in it.
- **An issue that belongs to no effort** may have no milestone. The release that ships it places it.

## ADR Acceptance

ADRs are accepted **at release time**, not at design time (see `.claude/rules/adr-rules.md`). Every ADR describing work in the release being shipped must be transitioned from Proposed to Accepted before the release tag is pushed:

```bash
gh api repos/zeroae/zae-limiter/milestones --jq '.[] | select(.title == "v<version>")'
rg -l '^\*\*Status:\*\* Proposed' docs/adr/
```

For each Proposed ADR whose work ships in this release, run `/adr accept <number>`. A release that leaves a Proposed ADR describing shipped code is not ready: the design record stays advisory and `/adr audit` keeps skipping it.

## AWS End-to-End Run

**A release is not ready until the AWS e2e suite passes on the exact commit being tagged.**
LocalStack and moto emulate DynamoDB, Lambda and CloudFormation; they do not prove IAM
boundaries, real transaction semantics, stream timing or deploy behaviour.

The `AWS E2E` workflow (`.github/workflows/aws-e2e.yml`, #189) runs the suite through GitHub
OIDC on every push to `main` and to a `release/*` branch, so the release branch's push gives the
run. For any other commit, dispatch the workflow on it, or label its PR `aws-e2e`. The local run
still works:

```bash
aws sso login --profile zeroae-code/AWSPowerUserAccess   # if the session expired
AWS_PROFILE=zeroae-code/AWSPowerUserAccess uv run pytest -m aws --run-aws -v
```

- Run it on the release commit (the SHA to be tagged), never on a branch that will be merged or
  rebased afterwards. A run on `main` does not count for a release commit that is not `main`.
- Record the result in the release PR body: commit SHA, date, pass/fail counts, and the run link.
- A failure blocks the tag. An infrastructure blip (throttling, a stack timeout) may be re-run
  once; a second failure is investigated, not retried.
- It costs real money and takes ~20 minutes, which is why it runs on merges and release pushes
  but not on every PR push (label the PR to opt in).
  See `aws-testing.md` for the profile and IAM flags.

## Project Scopes

The `area` of a title is one of these scopes. Those in the table have an `area:` label. A new label goes in `docs/agents/labels.json` too, where zae's labels script reads it, and in the bug, feature and task forms (`.github/ISSUE_TEMPLATE/`):

| Scope | Area Label | Description |
|-------|------------|-------------|
| `limiter` | `area:limiter` | Core rate limiting logic |
| `cli` | `area:cli` | Command line interface |
| `infra` | `area:infra` | CloudFormation, IAM, infrastructure |
| `aggregator` | `area:aggregator` | Lambda aggregator function |
| `ci` | `area:ci` | CI/CD workflows |
| `examples` | `area:examples` | Example code and demos |
| `local` | `area:local` | LocalStack local development commands |
| `loadtest` | `area:loadtest` | Load testing infrastructure and tooling |

**Scopes with no label:** `bucket`, `models`, `schema`, `repository`, `lease`, `exceptions`, `cache`, `provisioner`, `test`, `benchmark`, `adr` (`docs/adr/`), `plans` (`docs/plans/`), `claude` (`CLAUDE.md`, `.claude/`, `docs/agents/`)
