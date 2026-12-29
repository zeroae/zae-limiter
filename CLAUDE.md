# CLAUDE.md - Instructions for AI Assistants

This file provides context for AI assistants working on the zae-limiter codebase.

## Project Overview

zae-limiter is a rate limiting library backed by DynamoDB using the token bucket algorithm. It excels at scenarios where:
- Multiple limits are tracked per call (rpm, tpm)
- Consumption is unknown upfront (adjust after the operation completes)
- Hierarchical limits exist (API key → project, tenant → user)
- Cost matters (~$0.75/1M requests)

## Agent skills

Plan, build and review with the skills of the `zae` plugin, which `.claude/settings.json` turns on. Follow [zae's conventions](https://github.com/zeroae/skills/blob/main/plugins/zae/references/conventions.md), except where this repo differs:

- **Titles**: `type` may also be `ci`, `style` or `revert`.
- **Areas**: `area` is one of the scopes `.claude/rules/release-planning.md` lists under "Project Scopes".
- **Branches**: bring a branch that is behind `main` up to date by merging `origin/main` into it, not by rebasing. The one exception is a pull request stacked on another: once the one below it is squash-merged, rebase its own commits onto `main` (`git rebase --onto origin/main <head of the one below>`).
- **Milestones**: version milestones (`v1.0.0`) stay beside effort milestones.
- **Worktrees**: a worktree needs its own environment. See [Worktrees need their own venv](#worktrees-need-their-own-venv).
- **Old bugs**: a fix to a bug that was already on `main` gets its own pull request, including the one-shot fixes `zae:review` makes. See `.claude/rules/commits.md`.

The coding rules are the files in `.claude/rules/` and this file.

The plugin has to be installed once in each clone, which covers the clone's worktrees too. A session start hook (`scripts/install_zae.py`) does it when zae is missing, and tells the person to start a new session. If a session still lists no `zae:` skills, and no `.claude/settings.local.json` of the clone or worktree turns zae off, ask the person to run `claude plugin marketplace add zeroae/skills --scope project; claude plugin install zae@zeroae --scope project` in their clone, and to start a new session.

## Build & Development

### Using uv (preferred)

```bash
# Setup (one-time)
uv sync --all-extras
uv tool install hatch  # Install hatch for sync code generation
pre-commit install  # Install git hooks for linting

# Deploy infrastructure (CloudFormation)
uv run zae-limiter deploy --name limiter --region us-east-1

# Run tests
uv run pytest

# Type check
uv run mypy

# Lint (or let pre-commit run automatically on commit)
uv run ruff check --fix .
uv run ruff format .

# Run all pre-commit hooks manually
pre-commit run --all-files

# Lint CloudFormation template (after modifying cfn_template.yaml)
uv run cfn-lint src/zae_limiter/infra/cfn_template.yaml
```

**Run the lint commands bare — `.` is the whole tree, and that is correct (#486).** Ruff is
pinned to one exact version in five places (`[build-system] requires`, the `[dev]` extra, the
hatch default env, `.pre-commit-config.yaml`'s `rev`, and `ci-lint.yml`'s `pip install`), so
`uv run ruff format .` and the commit hook produce byte-identical output. On a clean tree the
bare command reformats nothing — the standing "never run bare `uv run ruff format .`"
workaround is retired.

Two ruff versions do not agree, and the damage is not limited to churn:
`scripts/generate_sync.py` formats its output with whatever `ruff` is on `PATH` while the
`verify-sync-generated` hook regenerates and checks with the pinned one, so a construct the two
disagree on leaves a generated sync twin reported permanently out of date with nothing in the
output naming the cause (observed on #513: a multi-line `lambda` with a conditional body). The
`check-ruff-pin` hook (`scripts/check_ruff_pin.py`) fails the commit if any of the five drifts —
including a dependabot bump that moves `pyproject.toml` without the hook `rev`, which is the
expected way it fires.

### Sync Code Generation

Native sync code is generated from async source via AST transformation (see ADR-121). The transformer handles `asyncio.gather(a, b)` by converting it to `self._run_in_executor(lambda: a, lambda: b)`, with a configurable `parallel_mode` parameter on `SyncRepository` that controls the execution strategy:

| Mode | Behavior |
|------|----------|
| `"auto"` (default) | Silently picks the best strategy: gevent (if monkey-patched) -> serial (if single-CPU) -> threadpool (multi-CPU) |
| `"gevent"` | Forces gevent greenlets; **warns** if monkey-patching is not active (proceeds running like serial) |
| `"threadpool"` | Lazy `ThreadPoolExecutor(max_workers=2)`, created on first cascade request; **warns** on single-CPU hosts about GIL contention |
| `"serial"` | Sequential execution (no parallelism) |

All explicit modes warn (not error) when conditions are suboptimal. Auto mode silently selects the best strategy without warnings. Resolution happens once at `SyncRepository.__init__` time (not per-call). Usage:

A sync lease's exit writes (`_write_credits_independently`) run on the orchestration pool in `"threadpool"` / `"auto"` mode, single-resource cascade leases included (ADR-148); nested gathers run in place, so this cannot deadlock.

**`asyncio.gather` takes no keywords in generator-covered source (#491).** `_run_in_executor(*funcs)` accepts positional callables only, so a keyword would be dropped and the sync twin would silently diverge — `return_exceptions=True` would generate a twin that raises on the first sibling failure and abandons the rest. Generation now **aborts** (`UnsupportedAsyncConstructError`, exit 1) naming the file, line and keyword. Use the portable rewrite instead, which is faithful under all four strategies (a translated keyword would not be — serial abandons siblings):

```python
async def _safe(item):
    try:
        return await work(item)
    except Exception as exc:
        return exc


results = await asyncio.gather(*[_safe(i) for i in items])
```

**A starred `asyncio.gather` argument must be a list comprehension or generator expression (#666).** The generator defers each element into a `lambda <names>=<names>: <expr>` capturing every name the `for` targets bind — plain names, tuples/lists of names (nested) and starred names, across every `for` clause — so `gather(*[f(a, b) for a, b in pairs])` is fine. Anything else aborts generation with `UnsupportedAsyncConstructError`: a pre-built `*tasks`, `*[self._a(), self._b()]`, `*map(...)` or a set comprehension (their calls have already run, so a translation would call each result), and inside a comprehension an attribute/subscript target, `async for`, or `:=`.

`asyncio.wait_for` is guarded the same way: its `timeout` is discarded by design (sync has no cancellation), any other keyword aborts generation.

```python
repo = SyncRepository.open(parallel_mode="gevent")
limiter = SyncRateLimiter(repository=repo)
```

```bash
# Generate sync code after modifying async source
hatch run generate-sync

# Or directly
python scripts/generate_sync.py
```

**Generated source files (DO NOT EDIT):**
- `sync_repository_protocol.py` ← `repository_protocol.py`
- `sync_repository.py` ← `repository.py`
- `sync_repository_builder.py` ← `repository_builder.py`
- `sync_limiter.py` ← `limiter.py`
- `sync_lease.py` ← `lease.py`
- `sync_config_cache.py` ← `config_cache.py`
- `infra/sync_stack_manager.py` ← `infra/stack_manager.py`
- `infra/sync_discovery.py` ← `infra/discovery.py`

**Generated test files (DO NOT EDIT):**
- `tests/unit/test_sync_limiter.py` ← `tests/unit/test_limiter.py`
- `tests/unit/test_sync_repository.py` ← `tests/unit/test_repository.py`
- `tests/unit/test_sync_stack_manager.py` ← `tests/unit/test_stack_manager.py`
- `tests/unit/test_sync_discovery.py` ← `tests/unit/test_discovery.py`
- `tests/unit/test_sync_config_cache.py` ← `tests/unit/test_config_cache.py`
- `tests/unit/test_sync_zero_estimate_lease.py` ← `tests/unit/test_zero_estimate_lease.py`
- `tests/unit/test_sync_multi_resource_acquire.py` ← `tests/unit/test_multi_resource_acquire.py`

Pre-commit hook verifies generated code is up-to-date. CI also verifies before running tests.

### Worktrees need their own venv

`git worktree add` alone produces a checkout that cannot run the tests or the git hooks. `uv run`
does not rescue it: `pytest-asyncio` and the rest of the test stack live in the `dev` **extra**,
not a dependency group, so a plain `uv run pytest` installs neither. The failure lands at push
time as `ModuleNotFoundError: No module named 'pytest_asyncio'` out of the pre-push hook, which
reads like a broken branch rather than a missing environment.

```bash
scripts/new-worktree.sh <branch> [base]      # base defaults to origin/main
```

It creates the worktree under `.claude/worktrees/<branch-with-slashes-as-dashes>` and runs
`uv sync --all-extras` in it.

**Each worktree gets its own venv — do not share or symlink the main checkout's.** The editable
install must resolve `zae_limiter` to *that worktree's* `src/`. Share one venv and every
measurement taken in a worktree silently describes `main` instead of the branch under test: a
session lost a day to this, reporting a docs page green while its own branch was red, because the
run resolved `conftest.py` and `src/` from `main`. uv hardlinks from a shared cache, so a
per-worktree venv costs seconds and little disk.

### Using conda

```bash
# Setup (one-time)
conda create -n zae-limiter python=3.12
conda activate zae-limiter
pip install -e ".[dev]"
pytest
```

## Infrastructure Deployment

### CloudFormation Stack

The library uses CloudFormation for infrastructure deployment. The `deploy` command automatically:
1. Creates CloudFormation stack with DynamoDB table, streams, and Lambda function
2. Packages and deploys the Lambda aggregator code from the installed package
3. Initializes the version record and registers the "default" namespace

```bash
# Basic deployment
zae-limiter deploy --name my-app --region us-east-1

# Deploy to LocalStack
zae-limiter deploy --name my-app --endpoint-url http://localhost:4566 --region us-east-1

# Deploy without aggregator Lambda
zae-limiter deploy --name my-app --no-aggregator

# Enterprise deployment (permission boundary + custom role naming)
zae-limiter deploy --name my-app \
  --permission-boundary arn:aws:iam::aws:policy/PowerUserAccess \
  --role-name-format "pb-{}-PowerUser"

# Other deploy flags: --lambda-timeout, --lambda-memory, --log-retention-days,
# --alarm-sns-topic, --no-alarms, --no-audit-archival, --enable-tracing,
# --create-iam-roles, --role-name-format, --policy-name-format,
# --iam/--no-iam, --aggregator-role-arn, --enable-provisioner/--no-provisioner

# Stack management
zae-limiter status --name my-app --region us-east-1
zae-limiter delete --name my-app --yes

# Export for custom deployment
zae-limiter cfn-template > template.yaml
zae-limiter lambda-export --output lambda.zip
```

**Stack delete retries once (#812).** `StackManager.delete_stack` (CLI `delete --wait`, `Repository.delete_stack()`, the sync twin) re-issues the delete when the wait ends in `DELETE_FAILED`: DynamoDB `DeleteTable` intermittently returns HTTP 500 and a second delete clears it. A wait that times out is not retried; a delete that fails both times raises `StackOperationError` with the stack events (never botocore's `WaiterError`). Every AWS test teardown goes through it.

**Lambda Deployment Details:**
- The CLI automatically builds a deployment package using `aws-lambda-builders` for cross-platform compatibility
- Only `[lambda]` extra dependencies (aws-lambda-powertools) are pip-installed; `boto3` is provided by the Lambda runtime
- The `zae_limiter_aggregator` package and a minimal `zae_limiter` stub are copied into the zip: `schema.py`, `bucket.py` (refill math for aggregator-assisted refill), `models.py` (dataclasses used by bucket.py), `exceptions.py` (exceptions used by models.py), `schedule.py` (cron evaluation for scheduled limits, #222), `fill_instant.py` (fill-instant arithmetic `bucket.py` imports, #818), `fill_sync.py` with `shard_raise.py` (the dripping-bucket raise, #821), and `write_errors.py` (how a failed write is classified and logged, shared with the client's raise, #866). The provisioner package vendors the same stub minus `bucket.py`, plus `fill_sync.py` (the parameter sync's re-expression of fill instants, #820). An unvendored module is an `ImportError` at cold start that no test importing the *installed* package can see, so both builder test modules assert the import closure of the built zip
- Every zip entry is stored world-readable (`0644`, `0755` if executable) by `infra.lambda_builder.write_lambda_zip`, whatever the host's umask: Lambda runs the handler as a non-root user, and `ZipFile.write` copies on-disk modes, so a `umask 077` host built `0600` entries that failed at cold start with `PermissionError: [Errno 13]`. All three builders (aggregator, provisioner, loadtest) go through it
- Lambda code is updated via AWS Lambda API after stack creation
- No S3 bucket required - deployment package is uploaded directly
- No Docker required - `aws-lambda-builders` handles platform-specific wheels

### Declarative Infrastructure

Use `Repository.open()` for application code (auto-provisions if needed), or `Repository.builder()` / CLI for enterprise deployments:

```python
from zae_limiter import RateLimiter, Repository

# Application code — open handles everything (auto-provisions if needed)
repo = await Repository.open("my-app")
limiter = RateLimiter(repository=repo)

# Enterprise deployment — builder for permission boundaries and custom config
repo = await (
    Repository.builder()
    .permission_boundary("arn:aws:iam::aws:policy/PowerUserAccess")
    .role_name_format("pb-{}-PowerUser")
    .policy_name_format("pb-{}-PowerUser")
    .build()
)
```

Other builder methods: `.stack()`, `.region()`, `.endpoint_url()`, `.namespace()`, `.lambda_memory()`, `.enable_provisioner()`, `.usage_retention_days()`, `.audit_retention_days()`, `.enable_alarms()`, `.alarm_sns_topic()`, `.enable_audit_archival()`, `.audit_archive_glacier_days()`, `.enable_tracing()`, `.create_iam_roles()`, `.create_iam()`, `.aggregator_role_arn()`, `.enable_deletion_protection()`, `.tags()`, `.rejection_cache_ttl()`, `.rejection_cache_size()`, `.stamp_ttl()`.

**IAM Resource Defaults (ADR-117):**
- **Managed policies** are **created by default** — both table-level (`acq`, `full`, `read`) and namespace-scoped (`ns-acq`, `ns-full`, `ns-read`)
- **IAM roles** are **opt-in** (set `create_iam_roles=True` to create them)
- Users can attach managed policies to their own roles, users, or federated identities
- **Skip all IAM** with `create_iam=False` or `--no-iam` for restricted IAM environments
- **External Lambda role** with `aggregator_role_arn` or `--aggregator-role-arn` to use pre-existing role

**When to use `open()` vs `connect()` vs `builder()` vs CLI:**
- **`open()`**: 90% of users. Application code, prototyping, LocalStack dev. Auto-provisions infrastructure if missing
- **`connect()`**: Infrastructure managed externally (packaged CloudFormation, Terraform, CDK). Reads only — never provisions, registers, or updates anything. Also the entry point for an application role holding **only an acquire policy** (#756): `open()`'s first-time setup (namespace registration, version record) and its Lambda auto-update write items outside `*/BUCKET#*` and are refused under `acq` / `ns-acq`; setup and upgrades run under `full` / `ns-full`
- **`builder().build()`**: Enterprise deployments needing permission boundaries, custom Lambda config, IAM role naming
- **CLI**: Strict infra/app separation, audit requirements, Terraform/CDK integration

### Declarative Limits Management (Issue #405)

Define rate limits as YAML manifests and apply them via a Lambda provisioner. The provisioner tracks managed state in a `#PROVISIONER` record and computes diffs to create, update, or delete limit configs.

```bash
# Preview changes (like terraform plan)
zae-limiter limits plan -n my-app -f limits.yaml

# Apply limits from YAML file
zae-limiter limits apply -n my-app -f limits.yaml

# Show drift between YAML and live DynamoDB state
zae-limiter limits diff -n my-app -f limits.yaml

# Generate CloudFormation template for a Custom::ZaeLimiterLimits resource
zae-limiter limits cfn-template -n my-app -f limits.yaml
```

**YAML manifest format:**

```yaml
namespace: default
system:
  on_unavailable: block
  limits:
    rpm:
      capacity: 1000
    tpm:
      capacity: 100000
resources:
  gpt-4:
    limits:
      rpm:
        capacity: 500
      tpm:
        capacity: 50000
  legacy-model:
    disabled: true
    limits:
      rpm:
        capacity: 500
entities:
  user-premium:
    resources:
      gpt-4:
        limits:
          rpm:
            capacity: 1000
      legacy-model:
        disabled: false   # carve-out: re-admit this entity to a disabled resource
        limits:
          rpm:
            capacity: 100
```

**Limit shorthand defaults:** Only `capacity` is required. When omitted: `burst` defaults to `capacity`, `refill_amount` defaults to `capacity`, `refill_period` defaults to `60` (seconds).

**`schedule` / `reset_schedule` (#222, ADR-135):** Optional lists of entries on any
`limits.<name>` mapping, at every level. `schedule` entries carry `cron`, `tz` and exactly one
of `scale` or the absolute fields (`capacity`, `refill_amount`, `refill_period_seconds`);
`reset_schedule` entries carry `cron` and `tz` only. Standard 5-field cron at the manifest
boundary — the compact form is storage only. A `reset_schedule` flips the `refill_amount`
shorthand default from `capacity` to **0** (`manifest.LimitDecl.from_dict`), so the natural
manifest is the ADR-137-valid one and a positive rate beside a reset is rejected with a message
about the pairing rather than about a field the author never wrote. Both round-trip through the
CloudFormation `Custom::ZaeLimiterLimits` resource as `Schedule` and `ResetSchedule`
properties; `limits_cli._SCHEDULE_KEYS` and `handler._CFN_SCHEDULE_KEYS` are exact inverses,
pinned by a unit test, and cannot share a module because the provisioner zip carries only the
four-file `zae_limiter` stub.

**`reset_after_seconds` (ADR-139):** A third recovery spelling on any `limits.<name>` mapping,
at every level — a window anchored to the entity's own **first use** rather than to fixed
calendar instants. Mutually exclusive with `reset_schedule` (a limit has one recovery
mechanism); like `reset_schedule`, it flips the `refill_amount` shorthand default from
`capacity` to **0**, so the natural manifest names only the allowance and the window:

```yaml
resources:
  claude-sonnet:
    limits:
      session:
        capacity: 10000
        reset_after_seconds: 18000   # 5h, from each entity's own first use
```

Round-trips through the CloudFormation `Custom::ZaeLimiterLimits` resource as a
`ResetAfterSeconds` property (`handler._CFN_LIMIT_OPTIONAL_KEYS`); `limits_cli._limits_to_cfn`
emits it from the same key. Spelled `..._seconds` and typed `int` in the manifest and in
CloudFormation because neither carries a type, matching `Limit.reset_after_seconds` rather than
the Python API's `Limit.reset_after: timedelta`.

**`disabled` (ADR-125):** Optional tri-state boolean on `resources.<name>` and
`entities.<id>.resources.<name>` entries (omit to inherit; `true`/`false` to set explicitly).
On `system` it is an **error** (`SystemDecl.from_dict`, #693), not silently dropped, exactly
like `cascade`. Round-trips through the generated CloudFormation `Custom::ZaeLimiterLimits`
resource as a `Disabled` property; `System.Disabled` is passed through and rejected by the
manifest parser.

**`cascade` (ADR-146):** Optional tri-state boolean on the same two entries as `disabled`
(`manifest._parse_cascade` rejects anything but `true`/`false`). On `system` it is an **error**
(`SystemDecl.from_dict`), not silently dropped. The manifest **owns** the policy for every item
it declares: config items are full-replace `PutItem`s, so omitting `cascade` clears a stored
policy on the next apply, exactly as for `disabled` (`applier._add_flags`). Unlike `disabled`,
the bucket restamp is **change-only**: each config `PutItem`/`DeleteItem` asks for `ALL_OLD`,
`applier._note_cascade_change` compares the old image's policy with the new one, and only
levels that actually changed land in `ApplyResult.cascade_changed`, which
`handler._fanout_cascade_changes` fans out — a routine apply writes no buckets and costs no
extra read. Round-trips through `Custom::ZaeLimiterLimits` as a `Cascade` property on
`Resources` and `Entities`; `System.Cascade` is passed through and rejected by the manifest
parser. `limits plan` warns (stderr, `limits_cli._cascade_warnings`) when a resource sets
`cascade: true` and no entity in the manifest has its own limits for it — parents would be
limited by the per-user resource defaults. Version gate: `applier.require_cascade_policy_readers`
runs before any write and refuses unless the Lambdas are `>= 0.16.0` (or this build), then
ratchets `client_min_version` — free when no change declares `cascade`. A cascade fan-out that
has not landed stays a pending item (`pending.py`, below) and is retried by the next apply once
its lease runs out (with that apply's own changes): being change-only, a re-run would otherwise
see no change and never reconcile. A v0.16 record's `cascade_pending` list is still read and retried once.

**`soft` (#467, ADR-151):** Optional boolean on any `limits.<name>` mapping, at every level
(`LimitDecl.from_dict` rejects a non-boolean). Omitting it makes the limit hard. Stored as
`l_{name}_soft` (`applier._build_limit_item`); round-trips through `Custom::ZaeLimiterLimits` as
a per-limit `Soft` property (`handler._CFN_LIMIT_OPTIONAL_KEYS`, `limits_cli._limits_to_cfn`).
Entity levels are restamped by the param sync (`bucket_sync.build_bucket_param_update`);
system- and resource-level changes are **change-only**: a `soft` fan-out is owed when the
pre-read predicts the level's soft-ness changes (`applier.fanouts_needed`) or the write's
`ALL_OLD` image shows it did (`applier._note_soft_change`), and like every owed fan-out it is a
pending item run from the live config (`handler._fanout_soft_changes` → `fanout.fanout_soft`,
GSI2 / GSI4, strongly consistent resolution, entity overrides left alone). **`disabled: bypass` (#311):** the third value of `disabled`
(`manifest._parse_disabled`), CloudFormation `Disabled: bypass` (`handler._coerce_disabled`).
Version gate for both: `applier.require_non_enforcing_readers`, at 0.17.0, free when neither is
declared.

**Provisioner Lambda:**
- Function name: `{stack}-limits-provisioner`
- Deployed by default; disable with `--no-provisioner` (CLI) or `.enable_provisioner(False)` (builder). `--no-iam` also disables it (it needs an IAM role, and unlike the aggregator it has no external-role escape hatch)
- When it is not deployed, `zae-limiter limits plan|apply|diff` exits 1 with an explanation, and a `limits cfn-template` stack fails to resolve the `{stack}-ProvisionerArn` export
- Handles CLI invocations (action + manifest payload) and CloudFormation custom resource events (`Custom::ZaeLimiterLimits`)
- Tracks managed items in `PK={ns}/SYSTEM#, SK=#PROVISIONER` with `managed_system`, `managed_resources`, `managed_entities` fields
- Computes diff between manifest and previous state, then applies create/update/delete via PutItem/DeleteItem
- **An apply costs what changed, not what the manifest declares.** `compute_diff` still lists every declared level (the record holds only *which* levels are managed), so `applier.drop_unchanged` reads each one's live config item first — creates, updates and deletes, strongly consistent `GetItem`s on a small thread pool, not `BatchGetItem`, which the provisioner role does not grant (a code-only upgrade must not need a stack update) — and drops any create or update whose stored item is identical to the one it would write (numbers compare as numbers, `applier._normalized`: `1000.0` is stored as `1000`). Comparing against the live item, not the last manifest, keeps drift reconciliation: a level edited out of band differs and is rewritten, and so is a pre-#778 item lacking only its GSI4SK. **Owed fan-outs** are what that pre-read predicts each write needs (`applier.fanouts_needed`: `disabled`, `cascade`, `soft` for system and resource levels, `sync` for every level, a default level's change-only on anything but soft-ness (`applier._param_attrs`, #823); every kind the level can have when the read failed), plus what each write's `ALL_OLD` image shows (`ApplyResult.disabled_changed` / `cascade_changed` / `soft_changed` / `limits_changed`), plus leftovers. The prediction stands even when the image disagrees: botocore re-sends a write whose response was lost, and the re-send's image already shows the new state (#739 review finding 2). A fan-out only the image shows (a level changed out of band after the pre-read) is written ahead too, after the writes and before any fan-out runs (#739 re-review 3 #1). **Every owed fan-out is its own pending item** (`zae_limiter_provisioner/pending.py`): `PK={ns}/SYSTEM#`, `SK=#PROVISIONER#PENDING#{kind}#{level}#{target}`, **shared by every apply that owes it** (#739 re-review 2 #1): `owners` maps each apply's token to its `lease` and `full` mark, and the item carries `GSI4PK` / `GSI4SK` (= PK) so `purge_namespace` removes it. An item an earlier build of this branch wrote (`token` / `lease_until_ms` / `full`) is read as one owner. **The lease** (#739 re-review #2) is the instant by which the owner is certainly gone: the invocation's remaining time at its start (the deployed function's timeout) plus a 60 s skew margin, or the 15-minute Lambda limit when that is unknown (`pending.deadline_for`). Before the first config write an apply adds its share to one item per owed fan-out (`pending.write_ahead`, `UpdateItem`s on a small thread pool; another owner never refuses it). As soon as its own fan-out lands it removes only its share, and deletes the item only when no share is left, conditioned on that (`pending.release`). So an obligation lives until every apply that took it on has finished, or its lease has run out (two applies changing one level: A releasing could otherwise drop what B, which then wrote and died, still owed). An apply starts with one strongly consistent `Query` of the prefix (`pending.read_pending`) and claims only the shares whose lease has run out (`pending.claim`, one `UpdateItem` replacing each expired share with its own, conditioned on each still being there and expired; live shares stay). A re-sent claim whose first send landed fails its condition, so a failed claim asks for `ALL_OLD` and counts as claimed when the item already names this apply (#739 re-review 2 #3). **Every owed fan-out, the apply's own included, runs from the level's live config item, never from the manifest** (`handler._retry_from_table`, #739 re-review #1): one strongly consistent `GetItem` before the fan-out and one after; if the item changed in between the fan-out runs again from the new read, up to `_RETRY_ROUNDS` (3), and the item is released only once two reads agree. A missing item is fanned out as a delete. Without it: a stale re-apply re-synced a bucket another apply had moved 10 → 20 back to 10; A writing 10 and B writing 20 ended with A's late sync stamping 10 under a config of 20; a level the manifest no longer declared was fanned out as a delete stamping `disabled=False`; a predicted sync ran from the manifest after its config write had failed. An apply that finishes ends the lease on the shares it still holds (`pending.expire`: fan-outs that failed, or whose config kept moving) and clears their `full` mark (#739 re-review 2 #2), so the next apply retries them at once and only an apply killed mid-run leaves a share a full apply resumes. So a Lambda killed at any point leaves exactly the fan-outs not yet done, the next apply after the lease resumes them, and no apply can release work another has taken on. This replaced `fanout_pending` / `full_pending` and the 100-level cap on the record; a v0.16 record's `cascade_pending` is still read, owed and dropped. **Full apply:** `limits apply --full` (event `full: true`), or `FullApply: true` on `Custom::ZaeLimiterLimits` (`limits cfn-template --full` emits it; coerced by `_coerce_bool`, ignored on Delete), rewrites and owes every fan-out of every declared level, as every apply did before, a resource level's `sync` included (#823), except the system level's `sync` (it pages the namespace's whole GSI4 partition) and its soft restamp, owed only when soft-ness is in play there (`applier.full_system_fanouts`, one consistent read; #739 re-review 2 #5); its shares are marked `full`. A full apply that finds a claimable `full` item — an interrupted full apply — **resumes** instead (`handler._resumes`, `pending.any_full_claimable`): change-only, owing those items plus what this manifest changed, and responds `resumed: true` (`limits apply` prints a note). Any other item — a change-only apply's, a live apply's, a stuck one — never makes it change-only (#739 re-review #3); claimable ones are retried with it. The walks that decide what a fan-out stamps (`fanout.resolve_disabled`, `bucket_sync.resolve_effective_limits` / `resolve_bucket_limits`) read strongly consistently (#739 re-review 3 #2). An entity level's sync strips the limits the level held before the apply (named by the pre-read) and no longer gives its buckets: a delete, an update to no limits (reconciled like a delete, to the fallback with its TTL), or an update that drops a limit (#739 re-review 2 #6, re-review 3 (a)/(b), all also on main). Without a pre-read (a full apply, or a fan-out retried from an earlier apply) it strips nothing. Cost: +2 `Query` per apply (the pending items before, and the count after: 1 RCU each while the set fits in 4 KB), and per owed fan-out +2 `UpdateItem` and +1 `DeleteItem` (1 WCU each: add the share, remove it, delete the empty item) and +2 strongly consistent `GetItem`s (1 RCU each); +1 `UpdateItem` per share claimed and per failed fan-out (its lease ended). Nothing on the acquire path reads these items, and the provisioner role already grants every call. Every declared level with an explicit `disabled` is **re-asserted** on each apply (`handler._reasserted_disabled`), which keeps repairing a bucket an earlier fan-out's discovery query missed (the ADR-125 race); a resource-level re-assert passes `fanout_resource(skip_matching=True)`, skipping buckets whose GSI2-projected stamp already matches, so it writes nothing when nothing was missed; it still pages the resource's whole GSI2 partition (every bucket of the resource, two passes) on every apply, the same read cost main paid to re-run the fan-out. A resource-level re-assert of `disabled: bypass` counts a bucket carrying any `bypass` stamp (expired too: the next slow pass renews it) as already stamped. The version gates read the **declared** set, not only the changed one. **Residual:** the bucket param sync has the same discovery race and is not re-asserted, so a bucket created mid-sync from stale config — or one whose params drifted out of band while its config item still matches (`b_rpm_cp` left at 999000) — keeps its params until that level changes again or a full apply runs. A **plan** reports the pending items it finds as `pending` (a count), and so does an **apply**, counted after it (#739 re-review 2 #4): with no config changes `limits plan` and `limits apply` print "No config changes; N bucket fan-out(s) an earlier apply did not finish will be retried by the next apply.", and `limits diff` adds it as a note. An apply with no config changes whose retried fan-outs failed prints "No config changes; retried fan-outs did not finish (see errors)." and exits 1. Responses carry an `unchanged` count; `limits plan|apply|diff --quiet` prints only the summary
- **Keeps the list-command registries like the `Repository` setters do:** a resource write ADDs the resource to `#RESOURCES` (before the `PutItem`; a delete DELETEs it after the `DeleteItem`, so a stopped run over-lists rather than hides), and an entity config item carries `GSI3PK`/`GSI3SK` and is counted in `#ENTITY_CONFIG_RESOURCES`. **An entity config item is counted exactly when it carries `GSI3PK`**, on both sides: the write that gives an item `GSI3PK` takes +1 in the same `TransactWriteItems` under `attribute_not_exists(GSI3PK)` (`applier._apply_entity_set`), one already carrying it is replaced under `attribute_exists(GSI3PK)`, a delete takes −1 only when the item carried it (`_apply_entity_delete`); `Repository.set_limits`, the entity disable/cascade stub and `delete_limits` key their create/delete on `GSI3PK` rather than `PK` for the same reason. Earlier provisioners wrote neither, so their entity items (lacking only GSI3) differ and are rewritten, and counted, by the next apply; their resource items are identical and are re-registered only by a full apply. Cost: +1 WCU per resource write or delete; an entity create or delete is a 2-item transaction (4 WCU instead of 1; an update stays one `PutItem`), and with no `drop_unchanged` pre-read (every entity level of a full apply) the plain conditional `PutItem` / `DeleteItem` goes first, so an update costs what it did; only a lost condition (a create, or a delete of a counted item) adds a failed write (1 WCU) and a strongly consistent read (1 RCU) before the transaction. Transactions are authorised by the per-item actions, so no IAM change. Tests: `tests/unit/test_provisioner_registries.py`
- On delete (CFN Delete), uses an empty manifest to remove all managed items
- **Throughput:** one DynamoDB client per invocation (`handler._new_client`), shared by every step and thread; each owed fan-out used to build its own client and TLS connection. One setting, `workers.WORKERS` (8; `ZAEL_PROVISIONER_WORKERS` 1-64 on the function), sizes every thread pool of an apply: the pre-read (`applier._READ_WORKERS`), config writes (`applier._WRITE_WORKERS`, recorded in change order), pending-item writes (`pending._WRITE_WORKERS`) and owed fan-outs (`handler._APPLY_WORKERS`). No pool runs inside another, so `_new_client`'s connection pool is the largest of them + 2. Owed fan-outs run **within** each phase of the order they always ran in (`handler._run_fanouts` / `_fanout_phase`: by `pending.KINDS`, resource levels before entity levels), a phase finishing before the next starts. Two fan-outs in one phase are different levels resolved from the live table, which two concurrent applies already had to tolerate (#739). moto is not thread-safe (#656), so `tests/fixtures/moto.py`'s `mock_dynamodb` serializes moto's dispatch (`_serialize_moto_requests`)
- **Debug metrics** (`zae_limiter_provisioner/metrics.py`): `limits plan|apply|diff --debug` (event `debug: true`), `limits cfn-template --debug` (`Debug: true`), or `ZAEL_PROVISIONER_DEBUG=1` on the function. Per-phase wall time, per-operation DynamoDB latency percentiles / retries / error codes (botocore `before-parameter-build` / `after-call` events on the shared client), per-kind fan-out timings and work counts — never entity ids, resource names or limit values. Returned under `debug` (the CLI prints the JSON alone to stderr) and logged as one `ZAEL_PROVISIONER_METRICS {json}` stdout line, plus a `ZAEL_PROVISIONER_METRICS_PARTIAL` snapshot every 30 s so a run killed by the timeout still reports how far it got. `cold_start` counts every invocation (`metrics.count_invocation`, called by `on_event`), not only debug ones. Off, every hook is a no-op (`NULL_METRICS`)

**Two config writers, one table (`tests/unit/test_config_writer_parity.py`).** The `Repository` setters and the provisioner's `applier` both write config items, and the applier re-implements the setters (the Lambda zip vendors only a stub of `zae_limiter`). Every side effect the applier lacked was found one bug at a time: `bx`, schedules (#549), GSI4SK (#777), the three list registries (#797). The parity test writes each step of a create/update/delete sequence through both, one namespace each, and compares every item and attribute, plus the three `list_*` results; `EXEMPT_ITEMS` / `EXEMPT_ATTRIBUTES` name the intended differences (provisioner state, audit events, `config_version`) with a reason. A second test fails until every field of `SystemDecl` / `ResourceDecl` / `EntityResourceDecl` / `LimitDecl` takes a non-default value in some step, so a new manifest feature needs a parity step before it lands.

**CloudFormation integration:** The `cfn-template` subcommand generates a CFN template with a `Custom::ZaeLimiterLimits` resource that uses `Fn::ImportValue` to reference the provisioner Lambda ARN from the main stack. A stack update is change-only like `limits apply`; `FullApply: true` (`cfn-template --full`) makes it full. CloudFormation invokes the resource only when a property changes, so adding the property is what triggers the full apply. **The response body is capped at 4096 bytes (#798)** — the whole body, not just `Data` — so `handler._cfn_data` sends counts (`changed`, never the per-level `changes` list) plus `errors`, and `_fit_cfn_response` keeps the errors that fit (`errors_omitted` counts the rest) and cuts a FAILED `Reason`; the full result is printed to stdout as one `ZAEL_PROVISIONER_CFN_RESULT {json}` line (printed, not logged: Lambda leaves the root logger at WARNING, so a `logger.info` never reaches CloudWatch). Nothing reads `Data` (no `Fn::GetAtt`), so add a field to it only if it is bounded. A 661-level result was ~48 KB.

### Local Development with LocalStack

LocalStack provides full AWS service emulation (CloudFormation, DynamoDB, Streams, Lambda). Use the `zae-limiter local` CLI commands (preferred) or `docker-compose.yml`:

```bash
# Start LocalStack with CLI (preferred — source of truth for container config)
zae-limiter local up

# Start and deploy a stack in one step
zae-limiter local up --name my-app

# Check status / stream logs / stop
zae-limiter local status
zae-limiter local logs --follow
zae-limiter local down
```

**Important:** The Docker socket mount is required for LocalStack to spawn Lambda functions as Docker containers. Without it, CloudFormation stack creation will fail when the aggregator Lambda is enabled.

**Note:** CloudFormation is used for all deployments, including LocalStack. The `endpoint_url` parameter configures the AWS endpoint for all services. See `localstack-parity.md` for keeping CLI, `docker-compose.yml`, and CI in sync.

### Load Testing

The `zae-limiter loadtest` commands deploy a distributed Locust cluster using ECS Fargate (master) + Lambda (workers). See `examples/locust/` for locustfile scenarios.

```bash
# Deploy load test infrastructure
zae-limiter loadtest deploy -n my-app -C examples/locust

# Push updated locustfiles and Lambda code
zae-limiter loadtest push -n my-app -C examples/locust

# Open Locust web UI via SSM tunnel (auto-opens browser when ready)
zae-limiter loadtest ui -n my-app -f locustfiles/simple.py

# Run a headless load test (Lambda mode, default)
zae-limiter loadtest run -n my-app -f locustfiles/max_rps.py --users 20 --duration 60

# Run specific user classes (positional args, Locust native style)
zae-limiter loadtest run -n my-app -f locustfiles/max_rps.py MaxRpsCascadeUser

# Run distributed (Fargate master + Lambda workers)
zae-limiter loadtest run -n my-app -f locustfiles/max_rps.py --workers 10 --users 100

# Calibrate optimal per-worker concurrency
zae-limiter loadtest tune -n my-app -f locustfiles/max_rps.py
zae-limiter loadtest tune -n my-app -f locustfiles/max_rps.py MaxRpsCascadeUser

# List / delete
zae-limiter loadtest list
zae-limiter loadtest delete -n my-app --yes
```

**User class selection:** The `loadtest run` and `loadtest tune` commands accept user class names as positional arguments to select which Locust user classes to run. When omitted, all classes in the locustfile are used.

**Locustfile user classes:**

| File | Class | Description |
|------|-------|-------------|
| `simple.py` | `SimpleUser` | Standalone entities, no cascade |
| `simple.py` | `SimpleCascadeUser` | Child entities with `cascade=True` to shared parent |
| `max_rps.py` | `MaxRpsUser` | Zero-wait standalone, max throughput |
| `max_rps.py` | `MaxRpsCascadeUser` | Zero-wait cascade, measures cascade overhead |
| `multi_resource.py` | `MultiResourceAlsoUser` | Cascading `search` + per-user `budget` in one `acquire(..., also=...)` (ADR-148) |
| `multi_resource.py` | `MultiResourceNestedUser` | Same setup as two nested acquires (`search`, then `budget`), for comparison |

Cascade classes create child entities under a shared parent and set `cascade=True`, so every `acquire()` writes to both child and parent buckets. This is used to benchmark cascade overhead against standalone operation.

## Project Structure

```
src/zae_limiter/
├── __init__.py        # Public API exports
├── models.py          # Limit, Entity, LimitStatus, Availability, BucketOperationResult, BucketState, StackOptions, AuditEvent, AuditAction, UsageSnapshot, UsageSummary, LimiterInfo, BackendCapabilities, Status, LimitName, ResourceCapacity, EntityCapacity
├── exceptions.py      # RateLimitExceeded, LeaseExpiredError, RateLimiterUnavailable, PermissionDenied, StackOperationError, StackAlreadyExistsError, InfrastructureNotFoundError, NamespaceNotFoundError, NamespaceStateError, EntityNotFoundError, EntityExistsError, VersionError, ValidationError, ResourceDisabled
├── naming.py          # Resource name validation (ZAEL- prefix retained for legacy discovery)
├── bucket.py          # Token bucket math (integer arithmetic)
├── fill_instant.py    # Fill-instant arithmetic for dripping limits (ADR-154, #817); pure, vendored by the aggregator
├── fill_images.py     # Each shard's last image and utilisation estimates, for the fill-instant fast path (#819)
├── fill_sync.py       # The parameter sync's re-expression of fill instants, shared with the provisioner (#820)
├── shard_raise.py     # ADR-156's raise of a dripping bucket, shared with the aggregator (#821); pure
├── shard_lower.py     # ADR-157's collapse planner: the close, the fences, the flip that takes every balance in, the drain's Delete (#747, #859); pure
├── shard_return.py    # Where a refund goes once its shard was split: the shards it spans and what each takes (#857); pure
├── write_errors.py    # What a failed write was (lost race, throttle, other) and what a log line may say of it (#860, #866, #893); pure, vendored by the aggregator
├── schema.py          # DynamoDB key builders (namespace-prefixed)
├── repository_protocol.py  # RepositoryProtocol for backend abstraction
├── repository.py      # DynamoDB operations (namespace-aware)
├── repository_builder.py   # RepositoryBuilder (fluent async construction)
├── lease.py           # Lease context manager (+ LeaseResource handle, ADR-148)
├── _parallel.py       # run_parallel: the sync limiter's and lease's gather executor (ADR-148), and how every sync pool, SyncRepository's included, raises a worker's error (#891); hand-written
├── limiter.py         # RateLimiter (async)
├── config_cache.py    # Client-side config caching with TTL (CacheStats)
├── rejection_cache.py # Last bucket state seen per shard; rejects without a DynamoDB call (ADR-147)
├── bucket_ops.py      # Pure planner for Repository.reset_bucket / top_up (ADR-149); not generated
├── sync_repository_protocol.py  # Generated: SyncRepositoryProtocol
├── sync_repository.py           # Generated: SyncRepository
├── sync_repository_builder.py   # Generated: SyncRepositoryBuilder
├── sync_limiter.py              # Generated: SyncRateLimiter
├── sync_lease.py                # Generated: SyncLease
├── sync_config_cache.py         # Generated: SyncConfigCache
├── locust.py          # Locust load testing integration (RateLimiterUser, RateLimiterSession)
├── cli.py             # CLI commands (deploy, delete, status, list, cfn-template, lambda-export, version, upgrade, check, audit, usage, entity, resource, system, namespace, limits, local, loadtest)
├── limits_cli.py      # CLI commands for declarative limits (plan, apply, diff, cfn-template)
├── version.py         # Version tracking and compatibility
├── loadtest/          # Load testing infrastructure (deploy, push, ui, run, tune, delete, list)
│   ├── __init__.py
│   ├── cli.py             # CLI commands for load test lifecycle
│   ├── builder.py         # Docker image builder for Locust master
│   ├── lambda_builder.py  # Lambda deployment package for load workers
│   ├── orchestrator.py    # ECS orchestrator for auto-scaling Lambda workers
│   ├── lambda/
│   │   ├── __init__.py
│   │   └── worker.py      # Lambda worker handler (headless and distributed modes)
│   └── cfn_template.yaml  # CloudFormation template for load test stack
├── migrations/        # Schema migration framework
│   └── __init__.py    # Migration registry and runner
├── visualization/     # Usage snapshot formatting and display
│   ├── __init__.py    # UsageFormatter enum, format_usage_snapshots()
│   ├── factory.py     # Formatter factory
│   ├── formatters.py  # PlotFormatter (ASCII charts)
│   └── table.py       # TableFormatter for tabular output
└── infra/
    ├── stack_manager.py         # CloudFormation stack operations
    ├── sync_stack_manager.py    # Generated: SyncStackManager
    ├── discovery.py             # Multi-stack discovery and listing
    ├── sync_discovery.py        # Generated: SyncInfrastructureDiscovery
    ├── lambda_builder.py        # Lambda deployment package builder
    └── cfn_template.yaml        # CloudFormation template

src/zae_limiter_aggregator/   # Lambda aggregator (top-level package)
├── __init__.py               # Re-exports handler, processor types (ProcessResult, ConsumptionDelta, BucketRefillState, LimitRefillInfo, ParsedBucketRecord, ParsedBucketLimit)
├── handler.py                # Lambda entry point (returns refills_written count)
├── processor.py              # Stream processing: usage snapshots + quota resets and rolls (Issue #317; no dripping refill since #821) + proactive sharding / ADR-156 raises + shard propagation (GHSA-76rv)
└── archiver.py               # S3 audit archival (gzip JSONL)

src/zae_limiter_provisioner/   # Lambda provisioner for declarative limits (#405)
├── __init__.py               # Re-exports (ApplyResult, Change, LimitsManifest, compute_diff, on_event)
├── handler.py                # Lambda entry point (CLI + CFN custom resource events)
├── manifest.py               # LimitsManifest YAML parsing (LimitDecl, SystemDecl, ResourceDecl, EntityDecl)
├── differ.py                 # Diff engine (manifest vs #PROVISIONER state → list of Change)
├── applier.py                # Applies changes via boto3 DynamoDB (PutItem/DeleteItem)
├── fanout.py                 # Sync boto3 mirror of Repository._fanout_resource/_fanout_entity for disable/enable (ADR-125)
├── metrics.py                # Opt-in debug metrics (--debug / ZAEL_PROVISIONER_DEBUG): phase, DynamoDB call and fan-out timings
├── workers.py                # ZAEL_PROVISIONER_WORKERS: the one concurrency setting for every apply pool
└── bucket_sync.py            # Sync boto3 mirror of Repository._sync_bucket_params (#481, #487)
```

### Repository Pattern (v0.5.0+)

The `Repository` class owns data access and infrastructure management. `RateLimiter` owns business logic.

#### Repository.open() (Recommended)

Use `Repository.open()` for application code. It auto-provisions infrastructure and registers namespaces as needed:

```python
from zae_limiter import RateLimiter, Repository

# Basic usage — namespace defaults via ZAEL_NAMESPACE env var or "default"
# Stack defaults via ZAEL_STACK env var or "zae-limiter"
repo = await Repository.open()
limiter = RateLimiter(repository=repo)

# Explicit namespace (positional arg)
repo = await Repository.open("my-app")
limiter = RateLimiter(repository=repo)

# Multi-tenant — each tenant gets an isolated namespace
repo_alpha = await Repository.open("tenant-alpha")
limiter_alpha = RateLimiter(repository=repo_alpha)

# With custom config cache TTL
repo = await Repository.open(config_cache_ttl=120)

# LocalStack development
repo = await Repository.open(endpoint_url="http://localhost:4566")
```

**`open()` signature:** `Repository.open(namespace, *, stack=..., region=..., endpoint_url=..., config_cache_ttl=...)`
- `namespace`: positional arg, defaults via `ZAEL_NAMESPACE` env var or `"default"`
- `stack`: defaults via `ZAEL_STACK` env var or `"zae-limiter"`

**`open()` steps:**
1. Try to resolve namespace name to opaque ID
2. If table is missing, deploy stack with defaults
3. If namespace is missing, register it (always registers "default" on new stack)
4. Reinitialize config cache with resolved namespace ID
5. Version check and Lambda auto-update

#### Repository.connect() (Externally Managed Infrastructure)

Use `Repository.connect()` when the stack, table, and namespace registry are
deployed by your own CloudFormation, Terraform, or CDK. It issues reads only —
it never creates infrastructure, registers namespaces, writes the version
record, or updates the Lambda:

```python
from zae_limiter import RateLimiter, Repository

repo = await Repository.connect("my-app")
limiter = RateLimiter(repository=repo)
```

**`connect()` signature:** `Repository.connect(namespace, *, stack=..., region=..., endpoint_url=..., config_cache_ttl=...)`
- Same `ZAEL_NAMESPACE` / `ZAEL_STACK` resolution as `open()`
- No `auto_update` parameter — Lambda updates are always off

**`connect()` steps:**
1. Resolve namespace name to opaque ID (`InfrastructureNotFoundError` if the table is missing)
2. Raise `NamespaceNotFoundError` if the namespace is not registered
3. Reinitialize config cache with resolved namespace ID
4. Strict version check with `initialize_if_missing=False`

**`connect()` vs `open()` on missing state:**

| Situation | `open()` | `connect()` |
|-----------|----------|-------------|
| Table missing | Deploys stack | `InfrastructureNotFoundError` |
| Namespace unregistered | Registers it | `NamespaceNotFoundError` |
| Version record missing | Writes it | `InfrastructureNotFoundError` |
| Lambda version behind client | Updates Lambda | `VersionMismatchError` |

`SyncRepository.connect()` is generated from the async source with the same signature.

**The CLI splits the same way (#648).** Every command that only reads connects through
`cli._connect_read_only()` — `connect()` semantics built on `_open_read_only()` (#646), with
one difference: a Lambda behind the client is **not** an error for a plain read (`entity
get-limits`, `audit list`, `namespace list`, …), which does not use the Lambdas and leaves them
alone. `limits plan` / `limits diff` pass `require_current_lambdas=` and refuse it (also an
unknown `lambda_version`), because the provisioner does the planning. A missing stack or
namespace exits 1 naming `deploy` / `namespace register`; a client below `client_min_version`
or a schema needing migration is refused as everywhere else — and **nothing else about the
versions is**. This now includes a tagless checkout (`git clone --no-tags`, or CI without
`fetch-depth: 0`, #655): its build reads as `0.1.devN+g…`, which `parse_version` parses as the
real version `0.1.0-dev` — not "unparseable" — so a stack whose `client_min_version` was
ratcheted (the `reset_after` gate, #638) refuses it exactly as it refuses an old tagged client.
The fix is `git fetch --tags` or a tagged build, not a code change; a default stack
(`client_min_version="0.0.0"`) is unaffected. Only a client or schema version that genuinely
cannot be parsed (garbage, not the tagless form) passes unconditionally, exactly as it does
through `connect()`. Only commands that intend to write keep `cli._connect()` →
`open()`, so `rg "Repository.open\(" src/zae_limiter/cli.py src/zae_limiter/limits_cli.py`
matches write paths only — keep it that way when adding a command. `upgrade` is the one writer
that does not: it must not auto-update on connect (#752), and writes only the version record.

#### RepositoryBuilder (Infrastructure Provisioning)

Use `Repository.builder()` for enterprise infrastructure provisioning (like `terraform deploy`):

```python
from zae_limiter import RateLimiter, Repository

# Provision infrastructure + register namespace
repo = await (
    Repository.builder()
    .namespace("default")  # Resolve namespace (default: "default")
    .config_cache_ttl(120)  # Config cache TTL in seconds
    .build()  # Async: creates infra, registers default ns, resolves namespace
)
limiter = RateLimiter(repository=repo)

# With infrastructure options
repo = await (
    Repository.builder()
    .lambda_memory(512)
    .enable_alarms(False)
    .permission_boundary("arn:aws:iam::aws:policy/PowerUserAccess")
    .role_name_format("PowerUserPB-{}")
    .policy_name_format("PowerUserPB-{}")
    .build()
)

# LocalStack development
repo = await Repository.builder().endpoint_url("http://localhost:4566").build()
```

**Builder `build()` steps:**
1. Construct Repository with materialized StackOptions (if any infra options set)
2. Ensure infrastructure exists (no-op if no infra options)
3. Register the "default" namespace (conditional PutItem, no-op if exists)
4. Resolve the requested namespace name to an opaque ID
5. Reinitialize config cache with resolved namespace ID
6. Version check and Lambda auto-update

**When to use `open()` vs `connect()` vs `builder()`:**
- **`open()`**: 90% of users. Application code, prototyping, LocalStack dev. Auto-provisions infrastructure
- **`connect()`**: Infrastructure managed by your own CloudFormation/Terraform/CDK. Reads only, raises on anything missing
- **`builder().build()`**: Enterprise deployments needing permission boundaries, custom Lambda config, IAM role naming

**Config ownership (open/builder vs deprecated RateLimiter params):**

| Parameter | `open()` / `builder()` | RateLimiter (deprecated) |
|-----------|------------------------|--------------------------|
| `namespace` | `open("tenant-a")` or `ZAEL_NAMESPACE` env var / `.namespace("tenant-a")` | N/A |
| `stack` | `open(stack=...)` or `ZAEL_STACK` env var / `.stack("my-app")` | N/A |
| `config_cache_ttl` | `open(config_cache_ttl=...)` / `.config_cache_ttl(120)` | N/A (was on Repository constructor) |
| `auto_update` | `open(auto_update=...)` / `.auto_update(True)` | `auto_update=True` (deprecated) |
| `bucket_ttl_multiplier` | `.bucket_ttl_multiplier(7)` | `bucket_ttl_refill_multiplier=7` (deprecated) |
| `on_unavailable` | `.on_unavailable("allow")` | `on_unavailable="allow"` (deprecated) |
| `region/endpoint_url` | `open(region=..., endpoint_url=...)` / `.region()`, `.endpoint_url()` | `RateLimiter(name=..., region=...)` (deprecated) |
| `stack_options` | Individual builder methods | `RateLimiter(stack_options=...)` (deprecated) |
| Infrastructure options | `.lambda_memory()`, `.enable_alarms()`, etc. | Via `StackOptions` dataclass |

#### Scoped Repositories (Namespace Switching)

After opening or building, use `repo.namespace()` to get a scoped Repository for a different namespace:

```python
# Register additional namespaces (requires builder or admin access)
await repo.register_namespace("tenant-beta")

# Get scoped repo (shares client, entity cache, namespace cache)
repo_beta = await repo.namespace("tenant-beta")
limiter_beta = RateLimiter(repository=repo_beta)
```

#### Legacy API (Deprecated)

```python
# Old pattern (deprecated, emits DeprecationWarning):
repo = Repository(
    name="my-app",
    region="us-east-1",
    stack_options=StackOptions(lambda_memory=512),
)
await repo.ensure_infrastructure()
limiter = RateLimiter(repository=repo)
```

See [ADR-108](docs/adr/108-repository-protocol.md) and [ADR-110](docs/adr/110-deprecation-constructor.md) for details.

## Public API

`src/zae_limiter/__init__.py`'s `__all__` **is** the public contract — the set frozen at
v1.0.0. A module's own `__all__` governs `from .module import *`, not what the package
promises: a name is public only if `__init__.py` re-exports it.

The test for admitting a name: **would a user writing application code ever type it?** If it
only appears inside the limiter's own machinery, it stays module-scoped and reachable as
`zae_limiter.<module>.<name>` for tests and internal callers. `tests/unit/test_public_api.py`
pins both directions.

### `schedule.py` (#222, #534)

Exported: **`ScheduleEntry`** only — it is the argument to `Limit.with_schedule()` and
`Limit.reset_schedule`, so every scheduled-limits example begins with
`from zae_limiter import Limit, ScheduleEntry`.

Deliberately not exported, and why:

| Name | Why it stays in `zae_limiter.schedule` |
|------|----------------------------------------|
| `parse_cron`, `ParsedCron` | Parse artifact. `ScheduleEntry.__post_init__` already parses and raises `ValueError`, so a user never needs to validate a cron string separately. |
| `matches` | Takes a `ParsedCron`, so it is unusable without exporting the parse artifact too. Evaluation internal. |
| `effective_params` | The evaluation engine, in milli-units. Its result is what `acquire()` enforces; callers read limits through `LimitStatus`, not by re-running it. |
| `entry_params` | `effective_params` with the matching taken out: the §1.1/§1.2 override arithmetic for **one** entry, in milli-units. Split out so `schema._recovery_seconds` can price every window without a clock (#557) instead of restating the scale floor and the three absolute overrides. Internal to the same engine. |
| `next_boundary` | Computes a bucket's `vu` (valid-until) as the earlier of the next parameter change and the next reset edge. Purely a materialisation concern. |
| `prev_reset_edge` | The reset half of the same concern, scanning *backwards*: "was an edge missed since `rf`?" (§3.6). Only the materialising pass asks. |
| `next_reset_edge` | The forward twin, used to answer "when does this quota come back?" in a `retry_after_seconds` and serialised as `resets_at_ms` (#545). Shares one scanner with the internal `_next_reset_edge` (`_forward_reset_scan`); they differ only in how they report "nothing in reach" — `None` for a wait, `now + cap` for a `vu` stamp. **Both scan to the entry's own cycle, not to its probe step's cap (#574)** — see `_reset_scan` below. Callers read the answer off `LimitStatus`, not by re-scanning. |
| `cycle_seconds` | How long until a cron pattern's firing set repeats, read off the **coarsest** field it constrains: 31 days for `0 0 1 * *`, 366 for `0 0 1 1 *`, rounding up at every branch. Two unrelated callers ask it — `schedule._reset_scan` for a scan horizon, `schema._reset_cycle_seconds` for a quota bucket's TTL recovery horizon (#532) — and #574 is what letting the two answers drift looks like, so it lives here and `schema` delegates. Not exported for the same reason `entry_params` is not: it is engine-internal, and a caller wanting a limit's reset instant reads `LimitStatus` or `next_reset_edge`. |
| `_reset_scan` | Step **and** horizon for one reset entry, read off opposite ends of the expression (#574): the step from `_granularity` and the finest constrained field, so the match state is constant across it; the horizon from `cycle_seconds` and the coarsest, so it can actually reach the next edge. The `max` of the two, so the horizon can only grow — `* * * * *` constrains nothing and must keep its day-step 366-day cap. Not applied to `_next_param_change`, whose cap is a re-materialisation interval rather than a search horizon: a coarse *parameter* window is honoured exactly either way, because `effective_params` is evaluated at read time. Only an **edge** can be missed by being out of reach. |
| `retry_after_with_schedule` | The boundary-aware retry estimate (§7). Takes milli-units and a raw `shard_count`; every user-facing consumer reaches it through `LimitStatus.retry_after_seconds`. |
| `encode`, `decode` | The compact storage encoding (§4.1). Repository-internal; exporting it would freeze the on-item format as public API. |
| `to_cron` | Renders a *compact entry string* back to cron — and that string only comes from `encode()` or a raw DynamoDB attribute, neither of which is public. A user holding a `ScheduleEntry` reads `entry.cron`. Display helper for tooling that reads stored items. |

`schedule.py` imports nothing from `models.py`, and that one-way dependency is load-bearing:
it is what lets `schedule.py` be vendored into both Lambda packages. Re-exporting from
`__init__.py` does not disturb it — do not "tidy" the direction.

## Naming Convention

### Resource Naming

Users provide a short identifier (e.g., `my-app`), and the system uses it directly as the stack and resource name:

| User Provides | AWS Resources |
|---------------|---------------|
| `limiter` | `limiter` (stack, table, Lambda, etc.) |
| `my-app` | `my-app` (stack, table, Lambda, etc.) |

**Key points:**
- Stack name = user-provided name directly
- Table name = stack name
- Lambda function name (aggregator): `{name}-aggregator`
- Lambda function name (provisioner): `{name}-limits-provisioner`
- DLQ name: `{name}-aggregator-dlq`
- IAM roles: `{name}-aggr`, `{name}-app`, `{name}-admin`, `{name}-read` (ADR-116)
- Log group: `/aws/lambda/{name}-aggregator`
- S3 audit archive bucket name is auto-generated by CloudFormation
- The `name` parameter is cloud-agnostic (not tied to CloudFormation terminology)
- Names must use **hyphens** (not underscores) due to CloudFormation rules
- Names must start with a letter and contain only alphanumeric characters and hyphens
- Maximum identifier length: 55 characters (IAM role name constraints)

**IAM Role Naming (ADR-116):**
- Pattern: `{role_name_format}.replace("{}", f"{stack_name}-{component}")`
- Components: `aggr` (Lambda aggregator), `prov` (Lambda provisioner), `app`, `admin`, `read`
- All components ≤ 8 characters (invariant for upgrade safety)
- Default names: `{stack}-aggr`, `{stack}-prov`, `{stack}-app`, `{stack}-admin`, `{stack}-read`
- Roles are **opt-in** (set `create_iam_roles=True`)

**IAM Managed Policy Naming (ADR-117):**
- Pattern: `{policy_name_format}.replace("{}", f"{stack_name}-{component}")`
- **Table-level components:** `acq` (AcquireOnlyPolicy), `full` (FullAccessPolicy), `read` (ReadOnlyPolicy)
- **Namespace-scoped components:** `ns-acq` (NamespaceAcquirePolicy), `ns-full` (NamespaceFullAccessPolicy), `ns-read` (NamespaceReadOnlyPolicy)
- Default names: `{stack}-acq`, `{stack}-full`, `{stack}-read`, `{stack}-ns-acq`, `{stack}-ns-full`, `{stack}-ns-read`
- Maximum policy name length: 120 characters (`policy_name_format` max length)
- Policies are **always created** regardless of `create_iam_roles` setting

**Two-tier IAM Policy Model:**

| Tier | Policies | Scope | Use Case |
|------|----------|-------|----------|
| **Table-level** (admin) | `acq`, `full`, `read` | Full table access | Platform admins, cross-namespace operations |
| **Namespace-scoped** (tenant) | `ns-acq`, `ns-full`, `ns-read` | Single namespace via TBAC | Tenant applications, isolated access |

**Namespace-scoped policies** use Tag-Based Access Control (TBAC) with `dynamodb:LeadingKeys` condition:
- Restrict DynamoDB access to items prefixed with the caller's `zael_namespace_id` principal tag
- Also grant read access to the reserved namespace `_/*` (namespace registry, shared config)
- `ns-full` also matches the bare namespace id, the namespace's GSI4 partition key: a
  system-level soft change discovers its buckets there (`Repository._fanout_soft`), and with
  only `{id}/*` its config write landed and the fan-out was denied (review D4). No table item
  has it as its PK
- `ns-full` grants `BatchWriteItem` (#742): `delete_entity` deletes with it, and without it a
  principal holding only `ns-full` was refused. `LeadingKeys` is checked per item of a
  `BatchWriteItem`, so in the same statement it reaches exactly the keys `PutItem` /
  `DeleteItem` already reach: `{id}/*`, the bare id and the shared `_/*` prefix. No new reach,
  but not "namespace only" either
- **The acquire policies write bucket items only (#756, ADR-152):** `acq` grants `PutItem` /
  `UpdateItem` where `LeadingKeys` is `*/BUCKET#*`, `ns-acq` where it is `{id}/BUCKET#*`, each
  with `Null` false on the key; reads and `ConditionCheckItem` stay namespace-wide. Every
  `acquire()` write is a bucket item, so an application role keeps working, but
  `create_entity`, `set_limits`, `reset_bucket` / `top_up` and a first-time `Repository.open()`
  need `full` / `ns-full`. `TestE2EAWSResetAndTopUp`'s `acq` case pins the refusal on real AWS
- Attach the `zael_namespace_id` tag to IAM roles/users to scope their access

```bash
# Tag an IAM role for namespace access
aws iam tag-role --role-name my-app-role \
  --tags Key=zael_namespace_id,Value=<opaque-namespace-id>
```

**Invalid names (rejected by validation):**
- `rate_limits` (underscores not allowed)
- `my.app` (periods not allowed)
- `123app` (must start with letter)

### Rate Limiting Resource Names

Resource names (used in `acquire()`, `set_resource_defaults()`, etc.) have different rules than stack names:

| Character | Allowed |
|-----------|---------|
| Letters | ✅ |
| Numbers | ✅ (not first char) |
| Underscore `_` | ✅ |
| Hyphen `-` | ✅ |
| Dot `.` | ✅ |
| Slash `/` | ✅ (for provider/model grouping) |
| Colon `:` | ✅ (for tag/version suffixes) |
| Hash `#` | ❌ (DynamoDB delimiter) |

**Valid resource names:**
- `api`, `gpt-4`, `gpt-3.5-turbo`
- `openai/gpt-4`, `anthropic/claude-3` (provider/model grouping)
- `anthropic/claude-3/opus` (nested paths)
- `llama3:8b`, `anthropic.claude-v2:1` (colon-separated tags, e.g. Ollama/Bedrock model IDs)

**Note:** Limit names (e.g., `rpm`, `tpm`) do NOT allow slashes or colons.

### Hot Partition Risk Mitigation (Issue #116)

Cascade (`cascade=True`) causes parent entities to receive traffic proportional to child count. High-fanout parents (1000+ children) risk exceeding per-partition throughput (~3,000 RCU / 1,000 WCU).

**Decision tree:**
- 0-500 children with cascade: Safe, no action needed
- 500-1000 children with cascade: Monitor with Contributor Insights
- 1000+ children with cascade: Implement write sharding (see [Performance Guide](docs/performance.md#write-sharding-automatic-pre-shard-buckets)) or disable cascade

Primary mitigation: cascade defaults to `False`.

### Pre-Shard Buckets (GHSA-76rv-2r9v-c5m6, v0.9.0+)

Bucket items use per-(entity, resource, shard) partition keys: `PK={ns}/BUCKET#{id}#{resource}#{shard}, SK=#STATE`. This distributes write traffic across DynamoDB partitions.

**Write sharding mechanism:**
- A reserved `wcu` (write capacity unit) infrastructure limit is auto-injected on every bucket (capacity=1000, 1 per write = 1000 milli consumed)
- When `wcu` is exhausted on a shard, the client doubles `shard_count` (a bucket holding a dripping limit is raised instead, ADR-156 below) and retries on a new shard, chosen at random from the shards it has not yet tried (`random.choice(untried)`, up to `_MAX_SHARD_RETRIES = 2` retries in `limiter.py`)
- **A lagging clock reading is not a hot partition (#848).** A `wcu` fill instant runs 1 ms past the clock of whoever wrote last and its whole range is one second, so a request whose clock reading lags the last write by about a second (another host's clock, or a request that read the clock and stalled while a concurrent one landed) read it spent: one request a minute split a bucket to 8 shards at 1.2 s of skew, 32 at 3 s, and the swept shards then came back empty (ADR-156), a 429 after every idle period. No reading of the fill instant tells that from a hot shard (the fast path's writes are bounded, so a hot shard's also sits a second past its writers' clocks), so a split now also needs the admitted-write counter `b_wcu_tc`, which moves with no clock: the client splits only when this process measured the shard's writes at `WCU_HOT_WRITES_PER_SECOND` (500/s) or more, over 0.25-2 s of its own monotonic clock (`FillImageCache.is_wcu_hot`, anchors kept per shard beside the images, `RateLimiter._wcu_shard_is_hot`); until it can, the request takes the slow path on its shard, which neither debits nor rejects on `wcu` but counts its write in `b_wcu_tc` (`build_composite_normal(count_write=True)`, a `RepositoryProtocol` keyword from v0.18.1), so a host whose lagging clock sends every request down the slow path is still in the rate (#849 review). The aggregator raises a fill-instant `wcu` only when the batch shows at least `WCU_PROACTIVE_MIN_WRITES_PER_SECOND` (50) `wcu` writes a second on shard 0, timed on the stream's own stamps (`ApproximateCreationDateTime`, whole seconds, DynamoDB's clock): writes over (last − first + 1) s (`processor.wcu_write_rate_floor`), never a client clock, and no rate when a record is unstamped. A count was not a rate: the event source collects a batch for up to 5 s, so ten writes a second passed a count of 50. Its own raise, which moves no counter, no longer feeds the next one. A `wcu` stored as `tk` keeps the balance's verdict. **Residuals:** a hot shard is split up to ~2.25 s later than before (an anchor needs 0.25 s and resets every 2 s; each new shard starts with none), and meanwhile each `wcu`-short request pays a failed write plus a slow pass on the hot partition; a process that sees a shard less than once per 2 s never measures it (very many short-lived processes sharing one hot shard), and the aggregator backstop can show at most a batch (`BatchSize` 100) a second, so it misses a hot shard 0 unless about 50 of its records land in one batch within one or two stamped seconds (a busy stream shard shared with other items rarely gives it that); a stream record's stamp is when DynamoDB wrote the record, so after a stream-side stall a longer real period can share a few stamped seconds and overstate the rate; it can still raise a partition at 50-100 writes a second whose writer's clock runs ahead of the Lambda's by more than the delivery lag (about a second plus the batching delay); the consumption-only retry and a create count no write. A host whose clock stays about a second or more behind the last writer's reads `wcu` short on **every** request, so below the hot rate it pays a failed write plus a slow pass per request for as long as the skew lasts: bounded per request, not in time, and never a split. The client's rate is timed when it handled each response, not when the write landed, so a stalled event loop or a queued thread stretches or compresses the span (the 0.25 s minimum limits it; a stall longer than that between two images of a hot shard under-reads the rate). Tests: `tests/unit/test_wcu_clock_lag.py`, `tests/unit/test_wcu_rate_gaps.py`; test helpers that drain `wcu` without real writes record the rate a real drain leaves (`tests/fixtures/sharding.mark_wcu_hot`, or `treat_wcu_as_hot` for a whole test)
- Shard selection: `Repository.select_shard()` — `random.randrange(shard_count)` when `shard_count > 1`, else shard 0 — **random, not a hash of the entity id**. Every call re-picks, so one hot entity's writes spread across all of its shards; which shard holds which portion of its tokens is not predictable from the entity id. See [ADR-134](docs/adr/134-random-shard-selection.md) for why a hash (as GHSA-w6c2-33wf-qfwf suggested) would leave the hot entity on one shard
- Tests that need a bucket on a specific shard must pass an explicit `shard_id` to `speculative_consume()` (the parameter exists to skip random selection). Assuming a given `acquire()` lands on a particular shard is flaky by construction
- Effective per-shard limits: `capacity_milli // shard_count`, `refill_amount_milli // shard_count`. `BucketState.shard_count` is read from the item and `bucket.py` refills through `ceiling_milli` / `effective_refill_amount_milli` (`reset_target_milli` for a reset or roll; they differ only for a quota, ADR-145), so the client slow path caps each shard at its share; `wcu` is never divided. A fill instant divides nothing (ADR-154): its span and slack are scaled by `S` (`c·S·rp`, `(C_b − c·S)·rp`), so its share cannot floor
- **Every shard must agree on `shard_count`**, because each refills toward its own `cp // shard_count`: a shard left on a stale lower count claims a *larger* share and the shares sum to more than the configured limit. A client that wins a bump propagates it (`Repository._propagate_shard_count()`, mirroring the aggregator's Path 1) with concurrent conditional `UpdateItem`s to shards `1..old_count-1`: `shard_count < :new`, and the generation pin for the bucket generation shard 0 doubled in, read off the doubling's `ALL_NEW` (#876; one condition term, no read). Monotonic and idempotent, so racing the aggregator or another client is a no-op, and a stamp sent after a collapse cannot land on a shard of the bucket that replaced it (it left a sibling of the new bucket storing a higher count than its shard 0). Every sibling is tried: a stamp IAM denies is raised once the rest were tried, so `acquire()` raises `PermissionDenied` (#888; it was a warning), and any other failed stamp is logged and left to the next propagation. **A doubling whose write to shard 0 ends with its outcome unknown is settled at once (#888):** no reply, a 5xx or 408, or any error after the SDK sent it twice (a conflict or throttle included, `repository._outcome_unknown`) costs one strongly consistent projected read of shard 0 (`Repository._doubling_landed`, 1 RCU); when it stores the new count the doubling is done, the siblings are stamped and the new count is returned. The error used to be raised before any sibling was stamped: shard 0 on the new count, the rest on the old one, 1250 admitted against 1000 the next day. A shard 0 that does not store the new count, or cannot be read, leaves the error as it was; a read IAM denies is raised instead (#751). Shards `old_count..new_count-1` are not written: they do not exist yet and are created with the current count by whoever draws them. This is a quota-only bucket's path; a raise (ADR-156, below) writes every shard's count in its one transaction
- **Statuses report the share, not the config (#475):** `Limit.per_shard(shard_count, now_ms)` is the **single** place a reported `Limit` is narrowed, and it narrows on both axes at once — the schedule in force at `now_ms` scales the undivided base (#222 §3.5), then the shard takes `capacity // shard_count` and `refill_amount // shard_count`. It is applied wherever a `LimitStatus` is built: `bucket.declared_statuses()` on the fast path, `RateLimiter._admit_limit()` and the lease statuses on the slow path — so `RateLimitExceeded` never promises a capacity no shard can serve, nor a base capacity a `0.5x` window has already halved. It is identity only for an unscheduled limit at `shard_count == 1`, the result carries no schedule (it is a point-in-time value), and `refill_period_seconds` follows the window but is **never** divided — shards split the numerator and all refill on the same clock. `Limit.from_bucket_state(state)` deliberately does **not** narrow: it returns the item's undivided base plus its `sched`, which is what `LeaseEntry.limit` carries on both paths, so the lease's own `per_shard` call divides exactly once. Pre-dividing there made a 4-shard fast-path lease report `capacity // 16`. Sub-token shares clamp to 1 (`Limit` validates `capacity > 0`). Retry estimates use `BucketState.retry_refill_amount_milli`, which falls back to the **undivided** rate when the share floors to 0 (1 token/min at `shard_count=1024`), and `calculate_retry_after` guards a stored rate of 0 instead of raising `ZeroDivisionError`
- **A limit change fans out to every shard (#468):** stored `cp`/`ra`/`rp` are **undivided** on each shard item, so `Repository._sync_bucket_params()` — reached by `set_limits()` and by `delete_limits()`'s `reconcile_bucket_to_defaults()` — discovers all shards via GSI3 (`GSI3PK={ns}/ENTITY#{id}`, `GSI3SK begins_with BUCKET#{resource}#`) and writes the new params to each concurrently, two discovery passes like the ADR-125 disable fan-out. Keying only shard 0 left shards 1..N-1 enforcing the limits they were born with forever, and nothing detects the drift: `SpeculativeFailureReason` has no `CONFIG_CHANGED`, the speculative success branch never compares the item's `cp`/`ra` against config, and the slow path refills from the stored values. Cost is O(shards) WCU + the KEYS_ONLY queries, on an admin path. The same write also re-stamps `sched`/`sched_tz` and the per-limit `b_{name}_sched` overrides (SET where a limit differs from the item default, REMOVE everywhere else — absence means "inherit the default", so a superseded override left behind keeps that limit on the old schedule forever; a limit with **no** schedule is SET to `BUCKET_SCHED_NONE` rather than REMOVEd, see #541 below), and SETs **`vu = 0` unconditionally, scheduled or not** (#222 Task 13). That last one is what lets #222 subsume #469: since #496 `refill_bucket` clamps on every path, but the speculative fast path is a pure `ADD` with no cap maths, so after a capacity shrink nothing else trims the surplus before it is spent. `vu = 0` forces exactly one materialising pass, which clamps and then clears the stamp again (`build_composite_normal(clear_vu=True)`) so the fast path is restored after one demoted acquire rather than lost permanently. Mirrored in `zae_limiter_provisioner/bucket_sync.py`, which has the identical exposure on every manifest apply. Named residual of GHSA-w6c2-33wf-qfwf. On a shard storing fill instants the same write re-expresses them from the parameters read to the ones written, pinned on the read (ADR-155, `fill_sync`), so a shrink is trimmed in the write itself
- **A resource- or system-level change fans out too (ADR-153, #823).** It used to rely on the bucket TTL (#271, #296), and every acquire re-stamps the TTL, so lowering a resource-level limit left every active entity on the old one for good. `set_resource_defaults()` / `set_system_defaults()` and their deletes now run `Repository._fanout_params`, change-only: a limit added, removed or changed in anything but soft-ness (`_limits_changed`; `_fanout_soft` owns that), as shown by a strongly consistent read of the level taken before the config write or by the write's `ALL_OLD` (`Repository._read_config_level`, `_owed_fanouts`, #872). **The read's prediction stands whatever the image shows:** a config write keeps the SDK's retries (#731 guards bucket writes only), and one whose first send landed and whose reply was lost is sent again, so the caller sees the second reply: a re-sent `PutItem` returns the item the first send wrote ("nothing changed"), a re-sent `DeleteItem` returns nothing ("the level did not exist"). Decided from the image alone, the call returned normally and no bucket in use was touched: lowered limits not applied, and after a delete the level's `disabled` and cascade stamps left on every bucket. The image only adds (a level another writer changed between the read and the write), as in the provisioner (#739 review finding 2). The same read decides the soft fan-out of the four setters (`set_` / `delete_resource_defaults`, `set_` / `delete_system_defaults`) and, for `delete_resource_defaults`, whether the deleted level carried a `disabled` or cascade value; the entity-level `delete_limits` already read first, and now reads strongly consistently and deletes an item with no `GSI3PK` (its fallback) in a `TransactWriteItems` of one `Delete`, under `attribute_exists(PK) AND attribute_not_exists(GSI3PK)`, where it sent a plain `DeleteItem`: a re-sent `DeleteItem` whose first send landed found nothing and the call returned before its fan-outs, while a re-sent transaction is answered from its `ClientRequestToken` (for ten minutes; a re-send that arrives later is a new request), so success means this call deleted the item, also when a `set_limits` landed between the two sends. A fallback whose condition fails deleted nothing (the item is absent, another caller's delete won, or a counted item appeared): it returns early with no fan-out and no second audit event, after evicting the entity's config cache entry, which `RateLimiter.delete_limits` then resolves the fallback limits from (returning before the eviction reconciled the bucket to the limits just deleted). **Residuals:** a config read already in flight when the entry is evicted, on this path or after any `set_limits` / `delete_limits`, puts the old limits back in the cache (#931); a call that raised after its config write landed (`FanoutIncomplete`, or an error on a later step) is not reconciled by running it again, since the second run reads the level as already changed (#917). Discovery is GSI2 for a resource, the namespace's GSI4 partition for the system, two passes. Each bucket is resolved strongly consistent for its own entity and resource: an entity level, or under a system change a resource level, owns it and it is left alone. It is read strongly consistent (1 RCU) and written once through `_sync_one_bucket_shard(image=)`, its fill instants re-expressed in the pinned write (ADR-155). Only limits the item carries are written: one it lacks is seeded by its next slow pass (#633), since parameters beside an older client's stray `tk = 0` would read as spent. A limit the change dropped is removed. A partial failure raises `FanoutIncomplete`. Quotas join it, as they join the entity-level sync. **Residuals:** a bucket created from config cached before the change and missed by both discovery passes keeps the old parameters until the level changes again or its TTL runs out (accepted in ADR-153: the slow path does not take capacity and refill from config, because from a cached config it reverted newer changes); two concurrent changes to one level can land out of order, as for the entity-level sync. Mirrored by the provisioner (`fanout.fanout_params`, an owed `sync` fan-out)
- **An entity-wide change fans out across every resource (#487):** `_default_` is the entity-WIDE config scope, not a resource, so `_sync_bucket_params()` translates it to an **unscoped** GSI3 discovery (`BUCKET#` prefix) exactly as the ADR-125 disable fan-out does. Forwarding the sentinel built `BUCKET#_default_#`, which no bucket item can carry, so `set_limits(entity_id, limits)` (the no-resource default) and `delete_limits(entity_id)` matched zero items and wrote nothing, silently, forever — entity configs carry no TTL, so nothing recreated the drifted buckets. Because Entity(resource) outranks Entity(`_default_`), each discovered bucket is then stamped from the limits **resolved for its own resource** (`_resolved_bucket_param_update()`, memoized per distinct resource), never from the caller's — stamping the caller's would clobber a resource that has its own entity config. Two consequences: the **TTL multiplier is decided per bucket** from the resolved level (entity/entity_default ⇒ REMOVE `ttl`, resource/system ⇒ SET it), not fixed at the call site; and the caller's `stale_limit_names` are **intersected** with each bucket's resolution, since a name still declared by that bucket's own level would otherwise be SET and REMOVEd in one expression (a DynamoDB `ValidationException`), while a directive limit absent from that resolution is stale there. `set_limits()` evicts the config cache **before** the sync so the per-resource resolution cannot read the level it just replaced. Mirrored on the Lambda side by `zae_limiter_provisioner/bucket_sync.py` (`resolve_bucket_limits()`, `_resolved_plan()`). Cost is O(distinct resources) config walks + O(buckets) WCU, on an admin path. Third instance of the #468 / #481 class
- **The param sync is serial and reports partial progress:** unscoped, the write set is O(resources × shards) rather than the ≤ `MAX_SHARD_COUNT` of one resource, so `_sync_bucket_params()` writes **serially** like `_fanout_entity` instead of one unbounded `asyncio.gather`. A write that fails part-way raises **`FanoutIncomplete`** (not the raw `ClientError`) carrying the exact number of bucket items already written — the config item is committed before the fan-out runs, so a half-applied table needs a progress count, and every write is idempotent so re-running the same call reconciles the rest. Same contract the ADR-125 disable fan-out already used on this same method. Stale-limit `REMOVE` aliases use monotonic counters (`#stale{i}_{j}`), never the limit name: `NAME_PATTERN` allows `-` and `.`, neither legal in an `ExpressionAttributeNames` alias (`.` is a document-path separator), and the resulting `ValidationException` would land *after* the config write. The same rule governs **every** bucket write, not just this one — see **Expression tokens are positional (#634)** under DynamoDB Access Patterns
- **Known limitation:** a single request above `capacity // shard_count` is unadmittable on *every* shard while the entity is under its configured limit; `MAX_SHARD_COUNT = 32` bounds how small a share gets. Surfacing an occurrence as an event/metric is #475
- **A bucket generation lets a `shard_count` go down (ADR-157, #747).** Every client caches the count monotonically, so a lower count written to the table was undone by the next running client. Shard 0 now carries **`sgen`** (epoch ms, absent = 0, monotonic), and a client replaces its cached count only on a **newer** generation (`Repository._learn_shard_count(sgen=)`, `_bucket_generations`, shared with every `namespace()` scope); an older one is ignored and an equal one is `max`, as before. Every bucket item carries it (`build_composite_create(sgen=)`, the raise's `Put`s, the shard 0 a top-up creates). A shard N>0 create is guarded: a `ConditionCheck` on shard 0 (it exists, `shard_count > N`, `sgen` equal to the generation the planner read, no live `rx`; `schema.shard_guard_condition`, `Repository.build_shard_guard`) rides in the create's transaction, merged into the donor's `Update` when the donor is shard 0 — so a client holding the old count cannot recreate a collapsed shard (`lease.ShardGuardLostError`: the acquire re-plans once from a strongly consistent read). The aggregator's Path 2 clone and ADR-156's raise carry the same guard (`processor._clone_shard_guard`; `shard_raise.plan_raise` pins `sgen` and requires shard 0 to store the count it raises from). **`Repository.collapse_shards(entity_id, resource)`** (CLI `entity collapse-shards`, `entity list-over-sharded` for discovery; `shard_lower.py` is the pure planner) closes the bucket, flips shard 0 with every balance taken in, then deletes the closed shards (#859). Two earlier shapes failed: a flip, per-shard `DeleteItem`s and a separate fold lost the balance when killed between a delete and the fold or when a delete's reply was lost (#874; 500 + 499 left 500), and let shards not yet deleted admit beside shard 0's full rate (1500 against 1000); flipping first and moving each balance in the transaction that deleted its shard counted a balance twice whenever shard 0 had refilled, or taken a refund, a reset, a top-up or a limit change, between the flip and the move (1300 to 1499 against 1000 in review). **Before its first write** a collapse plans the flip from its first read of shard 0 and refuses a bucket whose flip does not fit one expression (`Repository._planned_flip`, `shard_lower.oversized`: `RateLimiterUnavailable`, "the bucket carries more limits than one collapse write can pin"), untouched; the flip's expression does not depend on the siblings, and found out after the close the bucket would stay closed for good. (1) **Close** (`Repository._fence_and_flip` → `_close_and_flip`): `shard_lower.close_root` stamps the **fence** on shard 0 (`SET rx = schema.COLLAPSE_FENCE`, a raise marker that never lapses, so every write carrying `schema.raise_guard` refuses the shard for good; pinned on the count and generation read, `ALL_NEW`), so shard 0 admits nothing and no shard is created behind the walk (the shard guard refuses a live marker). Slots `1..count − 1` are read strongly consistently; each sibling of shard 0's generation, or an earlier one, with no fence is fenced, `shard_lower.FENCE_BATCH` (64) per transaction behind a `ConditionCheck` that shard 0 is still closed at the count and generation read (`shard_lower.fence_batch`: each fence pinned on the sibling's own generation and on no live raise marker, which is waited out first; `Repository._fence` re-sends a batch that met only a transaction conflict, a request in flight on one of the shards, with full jitter up to `_FLIP_ATTEMPTS` = 8 times, without spending an attempt), and the slots are read again, until one read shows every one of them fenced (`_COLLAPSE_PASSES` = 3 rounds end the attempt, `_COLLAPSE_ATTEMPTS` = 3 attempts end the call: `RateLimiterUnavailable`, "run it again"). No request debits or credits a fenced shard N>0, so that read stays what the shard holds (each balance floored to a millitoken); only a limit change can still write one (d). A sibling of an earlier generation is a stray: closed with the rest, so a client still on that generation stops spending on it (1500 admitted against 1000 while it stayed open), but not taken in, and removed by the drain as a stray. A sibling of a later generation is not this bucket's: it is neither fenced nor taken in. **A closed shard answers the contended 429: shard 0 from the first write, each sibling as the walk reaches it, the whole bucket from the end of the walk until the flip.** (2) **Flip** (`_flip_closed`, `shard_lower.plan_flip`): a one-item `TransactWriteItems` on shard 0, planned from a fresh strongly consistent read of it and the fenced images: `t_flip` is the latest of now and the instant any of them was expressed; `shard_count = 1`, `sgen = max(now, stored + 1)`, `collapsed_from`, `drain_count` = the count replaced, `xi = t_flip`; every dripping limit re-expressed at `t_flip` at one shard **with the sum of what the closed shards hold or owe taken in** (`fold_amounts`, signed; `shard_lower._folded_in`: a net balance as a credit capped at the capacity, a net debt as owed from `max(z, t_flip)`, held to `MAX_STORED_MILLI`); a quota reset like `reset_bucket` (calendar: fresh share, `gc = 1`, `rn + 1`; session: window ended); `wcu` full; `REMOVE rx`; pinned on shard 0's fence and on what it read there: the count, the generation, `xi`, each limit's balance and its `cp`/`ra`/`rp`/`sched`, `rf` with a quota (not the item's hoisted `sched` / `sched_tz`, #895). A flip that loses to a write on the closed shard 0 (a refund or a debit passing the fence) is re-read and re-planned with full jitter, up to `_FLIP_ATTEMPTS` = 8, without walking again; a shard 0 found gone, open, or at another count or generation is sent nothing and the call reads again. (3) **Drain**, one transaction per `_DRAIN_CHUNK` (16) shards (`_drain_shards`): slots `1..drain_count − 1` by key on the first pass plus whatever GSI3 lists, read strongly consistently. A shard the flip took in (`shard_lower.folded_by`: fenced, and its generation is shard 0's `collapsed_from`) is a `Delete` pinned on the fence and a generation before the new one (`shard_lower.drain_delete(folded=True)`, one size), behind a `ConditionCheck` that shard 0 is still the one-shard bucket of the new generation. Any other retired shard is a **stray** the flip never counted (no fence: an older process recreated it; or closed under another generation): its balance is dropped (its tokens were granted beside a bucket already holding the whole limit), and what its dripping limits owe **when the drain reads it** is debited from shard 0 in the same transaction (`shard_lower.stray_debit`: ADR-155's unbounded debit pair, not held to one request's `MAX_TOKENS`; `tc` never touched) as a `Delete` pinned on the image read (`drain_delete(folded=False)`: the marker, `xi`, `shard_count`, `sgen`, the schedules, each limit's fill instant, or `tk` with `rf`, and `cp`/`ra`/`rp`/`sched`); a stray write that does not fit one expression raises. A cancellation where only shard 0 refused is retried from a fresh read of it (3 times; a schedule boundary since `xi` is re-expressed first); any other leaves the chunk `busy` for the next pass (three passes, then `remaining`). A shard this call had sent to a transaction that a later read finds gone, or replaced at its key by the current generation's own shard, is counted `drained` (the transaction landed and its reply was lost, or another run deleted it), and the shards still busy after the last pass are read once more for the same reason; a slot that never existed is skipped. When nothing is busy, `_finish_drain` removes `drain_count` (a stamp), then the audit event is written. A call that finds no shard 0 deletes the fenced shards the index still lists, each transaction behind a `ConditionCheck` that shard 0 is absent (`_drop_closed_shards`, which reports those it could not delete as `remaining`: shard 0 was deleted or swept under a stopped collapse, and nothing else would ever remove them; what they held or owed goes with them, and the next request creates the bucket full); a shard 0 that appears between the call's two reads raises "run it again". **Nothing the flip counted moves after it** (a stray's debt is debited as its drain deletes it): no write to shard 0 between the flip and the drain can count a balance twice, a run killed after the flip has lost nothing, and a drain whose reply was lost has nothing left to apply. **A re-run resumes from shard 0:** fenced with a count above 1, the walk; count 1 with `drain_count`, the drain; count 1 without it, only strays the index lists. `ShardCollapseResult.from_count` is the count shard 0 stored when this call found it (1 on a resume). **What the fence means for every other writer:** a fenced shard N>0 takes no write that moves a balance, so (a) the fast path treats it as a stale sibling (`_stale_sibling`): `_recover_sibling` re-reads shard 0 and serves the request there once the flip landed, the contended 429 before; the slow path's commit checks the siblings it read (`lease._check_fenced_siblings`) and re-plans; (b) a refund or a debit for a lease on a closed or collapse-deleted sibling is written to **shard 0** (`Repository._collapse_root`: a shard 0 whose `collapsed_from` is the lease's generation, or, for a closed one, a shard 0 still at it), in `return_fill_instants` and `debit_fill_instants(generation=)`, since that is where the balance ends up; for a stray the walk closed (a generation before shard 0's, which the flip does not count) the debit is charged to shard 0 and the refund is dropped, as the drain charges what a stray owes and drops what it holds (`_collapse_root(owed=)`; skipped, the debit left 500 where 200 should be), while a best-effort debit for one (a soft limit's, after admission) is given up, since its refund would be dropped; a closed shard of another generation at the key is not the lease's own, which is gone (`_collapse_root(gone=)`: read as the lease's own, a refund was dropped past a second collapse's close, 399 where 699 should be, and a soft debit was charged to a bucket that had replaced its own), except for a debit that must be kept (a positive adjustment): it lands on whatever bucket is at the key (#858), so behind a closed shard of another generation it is charged to shard 0 (skipped, 899 where 599 should be); a soft limit's debit that follows a collapse to shard 0 leaves the lease on the image of the shard that admitted it, with the debit applied to that image (`_debit_fill_pair` says it followed), so its refund follows the collapse too and `overdrawn` and a hard `limits=` override read the debt; a return whose key now holds a shard of another generation (a raise after the collapse created it again) goes to that shard 0 too; a sibling simply gone (swept, deleted) still writes nothing; (c) a lease's writes that admit nothing pass a fence **on shard 0 only** (`schema.raise_guard(now, through_fence=True)`: the exact return, the unbounded debit pair, `_reexpress_item`), so the walk does not strand them, and `_wait_out_raise` never sleeps on a fence; (d) the parameter sync, client and provisioner, passes the fence on every shard, a closed shard N>0 included (`fill_sync.reexpression`; its plain write for an item with no `xi` carries no marker guard, as before): a limit change must reach a closed shard when it is made, or the shard keeps refilling at the rate it was closed at until the flip (253 against 4 a minute after a collapse stopped for a minute); it moves no balance, so the closed shards still sum to what they held; (e) `reset_bucket` / `top_up` leave out siblings of an older generation than shard 0 and raise `RateLimiterUnavailable` ("a shard collapse of this bucket has not finished") while a shard they would write is fenced; (f) a raise or doubling is refused while shard 0 carries `drain_count` or a fence (`shard_raise.marker_write`, `bump_shard_count`, the aggregator's proactive doubling), and `plan_raise` plans nothing across two generations, so a raise never splits a sibling an unfinished collapse left. Gated at 0.19.0 (`version.MIN_READER_VERSION_FOR_COLLAPSE`, ratchets `client_min_version`). A quota is reset, not conserved (owner decision): up to one allowance is granted again, and a quota's balance on a drained shard is dropped. Orphan shards (a shard storing a higher count than shard 0) are ignored by readers that take their probe ceiling from shard 0 (`_read_shard_items`) and by the aggregator (`propagate_shard_count` ignores a lowered count). **Residuals:** a collapse that stops before its flip leaves shard 0 and the shards it closed (the whole bucket, once its walk is done) answering contended 429s until it is run again (the fence never lapses; a timed marker would reopen shard 0 at the old count beside closed siblings, rejected in ADR-157); a refund redirected to the closed shard 0 before the flip is capped at shard 0's share, and so is one whose shard a raise split before the collapse closed the bucket: a return is never spread over closed shards (`_return_after_raise` hands it back, and it is sent whole to its shard, or to shard 0 when the collapse closed or deleted that); once the collapse has finished, a raise after it spreads the return over shard 0 and the shards split from it (#857); a lease on a pre-v0.18 `tk` item is not redirected (a credit or debit it lands on a closed shard after the flip's read goes with the shard: a refund lost under-admits, a positive adjustment lost over-admits by its amount; #896); a positive adjustment for a stray the drain has already deleted is skipped like one for any shard that is gone (#906); a refund whose image of its own closed shard predates its collapse finishing, a raise and a second collapse closing shard 0 is dropped (#907); a limit change that lands on a closed shard between the walk's last read and the flip is not seen by the flip, which takes that shard in as it read it (the sum is still capped at the capacity shard 0 then holds, so off by at most what the change would have trimmed from the shard or refilled it by); a limit change on a closed shard still stored as `tk` applies the new rate back to its `rf`, as on any such item (#905); the walk closes only the slots below the count, so a stray of an earlier generation at or above it stays open until the drain deletes it, admitting beside the bucket as it did before the collapse; a shard a process on an older build recreated that a concurrent run fenced before the flip is taken in and deleted like any closed shard; a dripping limit a closed shard carries and shard 0 does not is not taken in, and shard 0 later seeds it full (#900); a debt the flip takes in is held to what an item can store (refusing it would leave the bucket closed); a stray's balance is dropped (under-admission); a process on a build without the guarded create can recreate a drained shard, which a re-run removes as a stray. Limits: no transaction exceeds 100 items (65 at most) and the flip is checked against 4 KB of expression before the first write; a 2048-shard bucket is the stamp closing shard 0, 32 fence transactions, the flip and 128 drain transactions (`TestALargeBucket`). Cost under DynamoDB Pricing Reference; `list-over-sharded` is a namespace-filtered table scan, and lists a shard 0 carrying `drain_count` or the fence whatever its count, with the count it had. Tests: `tests/unit/test_collapse_shards.py`. **Writes check the generation (#858).** Each write an acquire or its lease makes to an existing item carries `schema.generation_pin` (`#sg = :sg`; generation 0 also matches an item with no `sgen`, written before v0.19.0) for the generation of the item it was planned against (`BucketState.stored_generation`, `CreditCeiling.generation`): both fill-instant writes and the debit pair (`build_fill_write(sgen=)`), the re-expression, the exact return, every `tk` credit including a bypassed lease's `tc`-only one (`build_composite_adjust`), the slow path's `Update`s and its consumption-only retry (`lease._pin_admission_generations`), and an ADR-145 donor's debit, on the generation the plan read the donor at (`QuotaDonorDebit.generation`). Today's speculative write is pinned on a sibling only, on the generation this process knows: shard 0 is the one item that says which generation a bucket is in. A process that knows none (unknown is not generation 0) reads shard 0 before it writes a sibling. A create that loses its race adopts the generation of the item that won, from the `Put`'s `ALL_OLD` (`lease._adopt_winner`), for its retry and every refund. A refund that finds another generation is dropped (the item replaced the bucket its debit was made on: after `delete_entity` and a re-create inside an open lease, the rollback credited the new bucket, 1400 spendable against 1000), except a fill-instant return on shard 0 whose image shows `collapsed_from` equal to the lease's generation: the flip records the generation it replaced, and shard 0 still holds the debit (`repository._follows_collapse`). A sibling whose image carries another generation than the one known (`Repository._stale_sibling`) is never written and teaches nothing; `_recover_sibling` re-reads shard 0 (`refresh_bucket_generation`, 1 RCU), re-sends to that shard when the two now agree, to shard 0 when the bucket is down to one shard, and otherwise answers `UNDECIDED`, the contended 429, marked `SpeculativeResult.stale`: a probe for another shard (`_retry_on_other_shard`) that gets it keeps the first shard's answer, since a real "no" outranks a shard that is not this bucket's. The slow path settles each sibling it read against shard 0 before it builds any item (`lease._check_sibling_generations`: a count at or below the shard, or a shard 0 at another generation than this process knew, is a lost shard guard and re-plans, and so is a quota plan made on another generation (`LeaseEntry._plan_generation`) than the one known at commit or the one shard 0 was read at; every bucket of the commit is settled before it raises, so one re-plan serves all of them, and every plan's generation is compared once more after the loop's last read, with no await before the items are built (#881: another task could learn a newer generation for a bucket the loop had passed); the read must not sit between a create's `Put` and its shard-0 guard), and a commit whose image shows another generation than its pin is the contended 429 (`lease._generation_moved`), a bypassed one included: it is a replaced bucket, not a cleared bypass. **A quota shard is planned only on the bucket shard 0 describes (#880, #877, #878).** `plan_quota_shard` leaves a sibling N>0 of another generation out of the plan (it neither covers a slot nor donates). A **move** is planned from the view the index gives, eventually consistent, once shard 0 has named the generation (cached, or its image in that view; siblings that agree only with each other may be an orphan's, and one alone in the listing funded a shard of the bucket that replaced its own): the donor's debit is pinned on the grant, balance, period and generation read, and only moves tokens. A **fresh grant** creates allowance, so before one, and whenever the images and the generation this process knows do not all agree (or the plan's count is above the one that view of shard 0 stores), the bucket is read again strongly consistently, by key (`_settled_quota_shards`): every shard the index listed and every slot below the larger of the caller's count and shard 0's, shard 0 included (1 RCU per 4 KB of each, 1 RCU for a slot that does not exist), and the plan is made from that read alone. A live donor the index had not listed yet, or whose image a replica served late, was read as absent and its slot granted again (#878; reading by key only when the listing is shorter than the count does not cover a listed shard whose image is stale). Shard 0's answer is settled into the cache by one rule (`_settle_bucket_generation`, #882), which `refresh_bucket_generation` shares: nothing changes when the cache no longer holds the generation and count it held when the read was sent (another task learned a collapse or a doubling meanwhile, so the answer is the one out of date); otherwise the answer replaces both, a missing shard 0 included for a refresh (one shard, generation 0). Within one generation the count can so come down: no shard is created above the count shard 0 stores, so a higher one kept from an image, or from the pre-v0.19 bucket an unstamped shard 0 replaced (both read as generation 0), made every draw above it the contended 429 until the process restarted. A process that knows no generation takes shard 0's count with its first answer (`learn_bucket_generation`). A doubling that keeps its count with no answer from shard 0 (throttled, contended through its retries, or refused at `MAX_SHARD_COUNT`) learns nothing when this process knows the bucket's generation, and returns the cached count: the count it was handed was read off an image a collapse may have overtaken, before the call or while its write was in flight, and learned again with no generation it put a collapsed bucket's count back; one that loses its condition takes the count of shard 0's image, never the larger of it and the count handed in (by the settle rule when the cache has not moved since the call started, or still knows no generation, since a count learned meanwhile with none came from no answer of shard 0; learned like any image otherwise). A denied re-send of a doubling whose first send landed is raised once the siblings were stamped (#751), also when a client wrapper's own error holds it. A plan during which another task learned a generation (while the settled read or the count raise was in flight), or a count while the settled read was (shard 0's answer is then not taken, and a process that knew no generation planned across every generation it read), is made again, up to `_QUOTA_PLAN_ATTEMPTS` (3), then answered the contended 429 (`QuotaPlanLostError(contended=True)`, #880): planned from, that read granted a share beside a live donor. **Shard 0 owns the count (#877):** a plan whose count, the caller's or a sibling's, is above the one shard 0 stores is a lost shard guard (`repository_protocol.QuotaPlanLostError`, raised to the acquire as `ShardGuardLostError`): nothing is written, and the acquire plans again once from the cache, which now holds shard 0's answer. The R5 count raise never writes shard 0; raising it to a count held from before a collapse undid the collapse and granted a share nobody was owed. A swept shard 0 leaves the known generation standing. **Every write of a shard count to a sibling is pinned on the generation it was computed in (#876, #863)**, with `schema.generation_pin`: a doubling's stamps (above), the R5 count raise and the D7 raise before a reset or top-up (the generation each sibling was read at), the created-shard repair (shard 0's, from the read it already makes), and in the aggregator Path 1's stamp and freeze, a clone's donor debit and the clone repair (the generation of shard 0's `NewImage`; `processor._generation_pin`). The aggregator also leaves a sibling of another generation than the record's out of what it read (not stamped, covers no slot, donates nothing), and ends the propagation when the shard 0 it reads strongly consistently has left the record's generation: a stream record can be handled after its bucket was collapsed. **A rejected slow pass settles its siblings before it answers (#863):** a rejection is quoted from the balance read, and a rejected pass never reaches the commit's check, so `lease.settle_rejected_siblings` runs that check first, on the buckets of the entities with an exceeded status only (reads only for a sibling whose generation is not the one known, or when none is known): a short sibling of another generation is a lost shard guard or the contended 429, never the ordinary 429 from a balance that is not this bucket's. One bucket short on a shard of its own generation settles it: a real "no" outranks a shard that is not this bucket's, so a child out of its own allowance beside a stray parent shard keeps the ordinary 429, and the statuses of an entity whose shard is not its bucket's are left out of it (the wait quoted was the stray shard's: 173 s where the child needed 12), and out of the contended 429 for a slot zeroed after lost moves. A shard the check refused only because this process knew an earlier generation of its bucket is the bucket's own once shard 0 has answered: its rejection stands (left out, the 429 quoted the child's 12 s where the parent's 173 s was right). A backend error in that check is logged and the rejection stands, except an IAM denial, which is raised (#751). The stamp correction (ADR-151) is not sent to a sibling N>0 read at another generation than the one known (`lease.read_off_another_generation`). A soft debit after admission is given up when its bucket was replaced. The one sibling a generation is learned from is the highest one `sibling_shard_count` finds when shard 0 does not exist: there is no shard 0 to ask, and the shard 0 about to be created must join its siblings. **Residuals:** a sibling a collapse closed still carries the generation a client with the old count knows (the fence, not this check, keeps writes off it); a positive lease adjustment still lands on whatever bucket is at the key (under-admission only), also when the credit of the same adjustment was dropped (`lease._write_debits_alone`, one more write); two buckets created at one key in the same millisecond share a generation; a quota refund after a collapse is dropped (the quota was reset); `collapsed_from` holds one generation, so a bucket collapsed twice inside one open lease drops that lease's refund, and skips its positive adjustment once the second collapse has deleted the shard at its key (#915); a shard 0 storing a lower count than siblings of its own generation is no longer raised by a quota plan (#877): a quota create or seed on that bucket answers the contended 429 until `collapse_shards` repairs it or a reset or top-up raises it (D7), and no writer of this build leaves a bucket that way; a short sibling a collapse fenced still answers the ordinary 429 on the slow path's rejection until this process learns the flip's generation or the drain deletes the shard (the fence carries the generation the client knows, so the #863 check passes it). Tests: `tests/unit/test_shard_generation.py`.
- `wcu` is filtered from user-facing output (`get_buckets`, `RateLimitExceeded`, usage snapshots)

**Client-side shard creation (ADR-133, issue #439) — no aggregator dependency:**
- The slow path targets the **same shard** the speculative attempt selected, sized by the `shard_count` on its failure image: `_try_speculative_acquire()` hands both to `_do_acquire(shard_id=..., shard_count=...)`, which passes them through `Repository.select_shard()`, `batch_get_entity_and_buckets` / `batch_get_buckets` (keys are `(entity_id, resource, shard_id)`) and into `LeaseEntry._shard_id` / `_shard_count` for `_commit_initial()`. A failed speculative write never updates the entity cache, so the cache is not consulted for a shard the fast path already observed
- **A bucket holding a dripping limit is raised whole (ADR-156, #821).** ADR-133's doubling let every shard keep its balance and created each new shard at a full share: up to 1.5x the limit across a doubling (1252, 1402 and 1902 admitted against 1000 in the 2026-11-06 review). At `wcu` exhaustion `_shard_after_wcu_exhaustion` sends a bucket whose failure image holds a dripping user limit to `Repository.raise_shards` (a backend without it doubles), the aggregator's proactive sharding to `processor.raise_bucket_shards`; a quota-only bucket keeps `bump_shard_count` and the lazy creation below. The raise, one pure planner both share (`zae_limiter/shard_raise.py`, vendored into the aggregator's zip with `fill_sync.py`): (1) a **raise marker** `rx` (a deadline `schema.RAISE_MARKER_MS` = 2 s out) on every shard below the count, `SET rx` under `attribute_exists(PK)` and no live marker, whose `ALL_NEW` is the strongly consistent read; (2) `shard_raise.plan_raise` builds **one `TransactWriteItems`**: per existing shard an `Update` re-expressing every dripping limit (a `tk` one converted exactly) at the instant it is split at and splitting it (`fill_instant.split`: keeps `min(b, C/2S)`), `shard_count = 2S`, `xi`, each legacy quota's grant size frozen, `REMOVE rx`, pinned on the marker, each fill instant (or `tk`), `cp`/`ra`/`rp`/`b_{n}_sched`/`b_{n}_soft`, `xi`, `shard_count` and the item stamps a writer it does not hold off can change (`disabled`, `bypass`, `cascade`, `parent_id`, `pgen`, `pinc`, `sched`, `sched_tz`); per new shard `i + S` a `Put` copying its parent (owner, cascade, `disabled`, schedules, `ttl`, stamp deadlines) holding `max(0, b − C/2S)` of each dripping limit, `tc = 0`, a **full** `wcu`, **no quota** (its first slow pass seeds it, funded by a move off the sibling covering its slot, ADR-145); a slot missing below `S` and its split created **empty** from the lowest existing shard; one `ConditionCheck` pins the owner's META on the shards' `pgen`/`pinc` (ADR-150; shards that disagree mean a move's fan-out is in progress, and nothing is raised). (3) It gives up, removing its own markers (best effort: one that cannot be removed lapses at its deadline), when another raise holds a shard, a shard stores a larger count (that count is returned and learned), the plan is empty, the transaction loses a race, or a marker write or the transaction is throttled. **Only a lost condition or a conflict is a lost race (#860):** a cancellation whose every reason is `ConditionalCheckFailed` or `TransactionConflict` (or a `TransactionConflictException` on the call) keeps the count at debug level. A throttle, of a marker write or of the transaction, as a `ThrottlingError` / `ProvisionedThroughputExceeded` reason beside nothing worse or as `ThrottlingException` / `ProvisionedThroughputExceededException` / `RequestLimitExceeded` on the call, keeps the count and logs a warning without the entity id: the raise runs inside `acquire()`, where a propagated throttle would read as an outage (ALLOW admits with no limit, BLOCK refuses a bucket that still works), so the slow path decides the request on the shard it has. Anything else is raised once the markers are removed (`repository._is_lost_race` / `_is_throttled`): a `ValidationError`, `ItemCollectionSizeLimitExceeded`, an unknown reason, a cancellation that gives none, or any other error on a marker write or the transaction. Read as a lost race, such a raise failed on every attempt with nothing above debug in the log and the hot shard was never split. **Inside `acquire()` a failed raise does not decide the request (#868):** `RateLimiter._shard_after_wcu_exhaustion`, which raises the acquiring entity's own shard and a cascade parent's, catches the failure of a raise or of a quota-only bucket's doubling, logs it as an error (`shard split for resource=… failed (…)`: the resource and DynamoDB's codes, `limiter._failure_codes`; never the entity id, the error's message or a traceback) and hands the slow path the shard it has. A throttled doubling never gets there: like a throttled raise, `bump_shard_count` keeps the count and logs a warning. Propagated, the error read as an outage: ALLOW admitted on a degraded lease, which debits nothing, for as long as the failure lasted, and BLOCK refused a bucket that still works. Two failures still propagate, because `acquire()` refuses them under every mode and neither heals: an IAM denial (#751; a marker write or an item of the transaction can be denied) and a fill-instant overflow (#824; the planner re-expresses and splits fill instants). Neither is lost behind another error (#887): among several failed marker writes the denial or overflow (`repository._refusal_in`) is the one raised (`repository._marker_failure_rank`), beside one that got no reply at all (a connection error) and also when it sits behind another error, as its cause or as the error it was raised while handling (a client wrapper's own error, a throttled or lost-race reply; `_refusal_in` is asked before a reply is classified, in a marker write, the transaction and `bump_shard_count`), where the denial or overflow itself is raised, since an error raised again under another handler loses its implicit context, a marker removal that fails never replaces it, `_overflow_in` and `_access_denied_in` walk `__cause__` and `__context__` both, the cause first (`repository._error_chain`), and a multi-resource acquire ranks an overflow with a denial and raises that error itself (`_combined_error`). Only the request's own errors are read (#891, under Exception Design): `raise_shards` and `bump_shard_count` set aside what their caller was handling when a backend calls them outside `acquire()`. **Residuals:** the error is logged once per request that finds the shard hot, with no rate limit, and the shard is not split while the failure lasts; a marker write that gets no reply (a connection error, no `ClientError`) is raised once the markers the other shards took are removed, but its own marker may have landed, and a connection error on the transaction or an error out of the planner still skips the removal (#889): the markers still set lapse at their deadline, so that request and every write that meets one meanwhile get the contended 429 (a transaction that landed before its reply was lost has already removed them). **The aggregator classifies a failed raise the same way (#866):** `processor.raise_bucket_shards` decides with the client's functions (`zae_limiter/write_errors.py`: `is_lost_race`, `is_throttled`, `failure_codes`, vendored into its zip) and logs a lost race at debug, a throttle as a warning and anything else as an error (`_log_failed_raise`: the resource and DynamoDB's codes, never the entity id, the message or a traceback), for a marker write, the planner and the transaction alike, a write that got no reply included. It never raises, so one bucket's failed raise puts no error on the batch, and it removes its markers in every case: the shard whose marker write failed is released too, since a write that got no reply or a 5xx may have landed, and a failed condition on a re-sent marker write that finds this raise's own deadline is that raise's marker (the SDK's first send landed), not another raise's, as in `Repository.raise_shards`. A removal is conditioned on the raise's own deadline and best effort: one that fails leaves the marker to lapse. Before, every `ClientError` from the transaction was the debug line "Shard raise cancelled", a failed marker write logged nothing, and a connection error left the markers set. The total balance is conserved exactly (`tests/unit/test_shard_raise.py`, the walk 1→32 included; `test_quota_conservation_fuzz.py` doubles through it). **The marker** is refused by every write that moves a fill instant, `xi` or the shard count (`schema.raise_guard`, `(attribute_not_exists(#rx) OR #rx <= :rxt)`): the fast path (both writes) answers the contended 429 (`UNDECIDED`) from a write's `ALL_OLD` or a cached image; the slow path answers contended from its read (`Lease._commit_initial`) or a retry's failure image; a debit, a return, a parameter sync (client and provisioner) and a reset or top-up wait it out (`Repository._wait_out_raise`, at most the deadline) and re-read (a return is spread over its shard and the shards split from it, which is where the raise left the room its debit made, #857); the aggregator's refill is skipped. A stamp fan-out (`disabled`, bypass, soft, cascade, owner) is not held off: the raise is pinned on what it copies and cancels. `tests/unit/test_bucket_writer_registry.py` (`RAISE_MARKER`) makes every bucket writer declare which. **A dripping shard the slow path creates while others of its bucket exist starts empty** (`bucket.express_created(empty=True)`: shard N>0, or shard 0 when the known count is above 1). A client that knows of no other shard asks before creating shard 0 full (`Repository.sibling_shard_count`: one GSI3 KEYS_ONLY query of the resource's shards, 0.5 RCU, plus a consistent projected read of the highest one's `shard_count`, 1 RCU, when one exists): a shard 0 swept by its TTL while a sibling lived came back full at a count of 1, 1496 admitted against 1000. A rejected pass still writes that create with nothing consumed (`limiter._commits_when_rejected`), or the shard would never exist to refill; under-admission up to one share, once
- **A quota's new shard is funded by a move, never minted (#587, ADR-145).** A quota has no drip at all (ADR-137), so for it the paragraph above does not hold: a fresh `capacity // shard_count` is net-new allowance that nothing reclaims before the next reset edge (#587 measured a `wcu` walk 1→32 admitting **3496 against a configured 1000**). The #587 fix — clamp every sibling holding more than the new share and give the new shard what the clamp took — then erred both ways: it discarded everything beyond one share (#637: a full, unspent 1000 fell to **187** spendable after the walk), and it granted a full share whenever no sibling *visibly* held a surplus, so a share granted at a lower count earlier in the period and already spent was granted again (#642: **1250** from an aggregator clone of an unseeded shard 0, **1300** from a shard idle across the reset edge). Both came from one gap — nothing recorded how much of the period's allowance each shard was handed — so every quota shard now records it: **`b_{q}_gc`**, the shard count its current-period grant was sized at (quotas only, calendar and session, ~15 B; a rate limit never carries it). Shard `i` with grant count `g` **covers** every slot `j` with `j % g == i % g` — its own and every slot later split off it. A reset or roll sets `tk = cp // shard_count` and `gc = shard_count`. Creating or seeding slot `j` at count `S` asks one pure function, `models.plan_quota_grant` (shared by the client and the aggregator, in the vendored stub): among current-period siblings carrying the quota, the one covering `j` with the largest `gc` (lowest id on a tie, which I2 makes unreachable) **donates** `min(C // S, its tk)`, floored at 0; if none covers it, nobody was handed that slot this period and it gets a **fresh** `C // S`. The recipient records `gc = S`. "Current period" is the exact negation of a pending reset, one rule for both sides (`models.quota_period_is_current`): calendar `prev_reset_edge(now) <= rf` or no edge in reach; session window live and applied (`wa >= ws`; unmarked, `ws <= rf`). A quota's **ceiling** is `C // gc`, not `C // shard_count` (`BucketState.ceiling_milli`, beside `reset_target_milli` for a reset; `report_shard_count` sizes every `LimitStatus`), so a donor keeps the surplus it has not moved instead of being trimmed. Client side, `Repository.plan_quota_shard` reads the siblings once (1 GSI3 KEYS_ONLY Query + 1 `BatchGetItem`), plans at the largest of the caller's and every sibling's stored count, and returns `QuotaGrant`s and `QuotaDonorDebit`s; `build_quota_donor_debits` turns the debits into `Update`s (one per donor shard, however many quotas move off it) that **ride in the acquire's own `_commit_initial` transaction** — debit and credit are one write (I5). Before a fresh grant, a sibling whose stored count lags `S` is raised (`_freeze_and_raise_shard_counts`, design §8 R5), freezing the grant size of **every** legacy quota it carries — not only the ones being planned (`Repository._legacy_quota_sizes`, read off the stored shape) — in the same write (`gc = if_not_exists(gc, :g)`, `_build_quota_count_freeze`). A **legacy item** — the quota but no `gc` (v0.14, or not reset since ADR-145) — reads as `gc = its shard_count` (design §9), unless it holds more than one share at that count: then the count is halved until the share covers the balance (R7, the smallest-count grant the balance implies; broader coverage only ever turns a mint into a move). A move whose conditions fail — the donor spent, reset or regranted since the read, or the recipient raced — rolls back whole with the donor untouched (`lease.QuotaMoveLostError`), and the acquire **re-plans once** from a fresh read; `TransactionConflict` on a busy donor first retries with full jitter. A second loss grants the slot **0** this time (`_do_acquire(disable_moves=True)`): an under-admission, never `RateLimiterUnavailable`, which under ALLOW would admit without limit. When that second loss was to write conflicts (`QuotaMoveLostError.contended`) — or to another item's lock in the same commit, a cascade parent or another part of a multi-resource acquire, rather than to the donor or the bucket receiving the move (`lease._move_items_failed`, review M2) —, a rejection whose every violation is a slot zeroed this way is the **contended** 429 (`moves_contended`, #724): the donor was busy, not spent, so the caller retries in ~0.1 s rather than at the next reset edge. A donor that really holds nothing still gets the ordinary exhausted 429. A **rejected** acquire holding a move is committed with nothing consumed (`RateLimiter._commit_rejected_moves`), so a move is never lost; if that commit fails, nothing was written, and it is logged at WARNING without the entity id. Keyed on `Limit.is_quota`, the **structural** predicate, never `BucketState.accrues`, which is also true of a dripping limit whose share has floored to zero (#475). The invariants are I1–I8 under [Important Invariants](#important-invariants); `tests/unit/test_quota_conservation_fuzz.py` checks I8 against the real repository after every step of seeded random sequences, and `tests/unit/test_bucket_writer_registry.py` makes every bucket writer declare whether it writes a quota's `tk` or `gc`
  - **Rejected on the way** (ADR-145, design §2). Zero-filling a new shard never over-admits but runs away: every write piles onto the one shard with tokens, the count walks to `MAX_SHARD_COUNT`, ~91% spurious rejections. Blindly deducting `old_share / 2` from each shard lands as unrepayable debt on a spent quota while the new share is spendable — arithmetically the bug. The #587 clamp destroys allowance (#637). A grant amount with no holding item lets two concurrent creators claim the same remainder; one per-entity allowance item puts a write per creation on one hot item; full capacity per shard bursts to `S × C`; borrowing on reject costs the fast rejection's read-free answer (#477's `pooled` regime). **Accepted costs:** shards can be uneven until the next reset — a donor can hold several slots' tokens while a late shard gets 0, so a draw on an empty shard rejects while the entity holds tokens elsewhere; a 429's per-shard capacity varies (`C // gc`: 250 on one shard, 500 on another); a move can conflict on the busiest shard; a quota request above `C // S` can be admitted by a shard holding enough (#475 stays open).
  - **Known residuals.** (a) **One period after upgrade (design §9, ruling R6).** A *generic* count raise — the client's `bump_shard_count` → `_propagate_shard_count`, the aggregator's Path 1 when it did not read the siblings (an undecodable stored schedule, or a sibling read that failed — Path 1 still runs, without the freeze, and no quota clone is pre-created), or any v0.14 writer — raises a legacy item's `shard_count` without freezing its grant size, so the item then reads as granted at the raised count, its coverage shrinks, and a later plan mints a slot it still holds tokens for: up to **one old share, once**, in the first period after upgrade, on a quota sharded and spent across a doubling. The next reset writes `gc` and ends it. Every other v0.14 writer can only under-admit (its trim to `C // S`, its reset without `gc`, its #587 clamp). (b) **Aggregator clones left to the client** (R13, R15): see Path 2 below — fewer pre-created shards, never over-admission. (c) A rejected acquire holding a move can **anchor a session window** — see [Session Quotas](#session-quotas-597-adr-139). (d) **A create overtaken by a doubling (design §8 R7).** A create `Put` is guarded only by `attribute_not_exists(PK)`, not by the count it planned at: client A plans shard 3 at 4, client B doubles shard 0 to 8 and creates shard 7, the doubling's propagation finds no shard 3, and A's `Put` lands at 4. Left alone, shard 3 would reset at 4 every period beside shard 7 — both covering slot 7, one new share over per period (+125 at C = 1000). So after a quota shard N>0 create lands, `Lease._repair_created_quota_shards` → `Repository.repair_created_quota_shard` reads shard 0's `shard_count` (strongly consistent, projected, 1 RCU) and, when it is higher, raises the created item with its current grant frozen (`_build_quota_count_freeze`, `gc = if_not_exists(gc, :created)`); the aggregator does the same for its Path 2 clones (`processor._repair_quota_clones`, one read per record against the old items it read plus shard 0). Shard 0 is never written; a failure is logged without the entity id and never fails the acquire. What remains is the race's own period: one new share (`C // S′`) can be granted twice, **once**.
- After wcu-driven doubling the slow path draws from the **newly added** shards (`random.randrange(old_count, new_count)`); `bump_shard_count()` returns the count shard 0 stores (via `ReturnValuesOnConditionCheckFailure=ALL_OLD`) when another writer changed it first, so a client that loses to a doubling still draws from the new range, and one that loses to a collapse takes the lower count (shard 0 owns the count, #877; the image is taken by the settle rule, #882). A non-cascade shard-retry that hits `BUCKET_MISSING` stops probing and sends the slow path to create that shard instead of fast-rejecting
- **A doubling is gated on the acquire proceeding, on the child path too (#480).** `_try_speculative_acquire` runs `_check_speculative_failure` *before* `_shard_after_wcu_exhaustion`, the same ordering #474 established for the cascade parent. A `BOTH_EXHAUSTED` failure — reserved `wcu` drained **and** a declared limit drained — is on its way to a `RateLimitExceeded`, and doubling there is a pure side effect: `_learn_shard_count` is monotonic, so one doubling per rejection walks an entity at its limit to `MAX_SHARD_COUNT` and pins every shard at `capacity // 32` forever (#475). Worse before the gate: the doubling handed the slow path a shard it then *created* holding `capacity // 2`, so the rejection became an admission. A plain `WCU_EXHAUSTED` passes the gate by construction — `consume` never names `wcu`, so every declared limit is satisfiable — which is what keeps the GHSA-76rv mitigation and ADR-133's wcu-refill route (slow path on the same shard) intact
- Cascade: a cascading child never accepts a child-only retry lease (it would bypass the parent); on `APP_LIMIT_EXHAUSTED` it hands an untried shard to the slow path, which commits child + parent in one transaction. Speculative compensation credits the shard that was debited (`result.shard_id` / `parent_result.shard_id`), and the parent-only slow path reuses `parent_result.shard_id`
- Race with the aggregator: both create under `attribute_not_exists(PK)`; a lost race routes `_commit_initial()` to the consumption-only retry (`tk >= consumed`) on that same shard — one extra WCU, no over-admission. The aggregator clones no dripping bucket (#821), and a lost create whose fill instants it debits re-plans once instead (`FillInstantLostError`; the retry writes `tk`). If a *sibling* item cancelled the transaction instead (parent rf lock), the innocent Put is re-issued from its per-index `CancellationReasons` entry
- Write sharding therefore engages with `--no-aggregator`; the aggregator's proactive sharding and propagation below are an optimization, not a requirement

**Aggregator proactive sharding (optional backstop):** the client's own doubling on `wcu` exhaustion is what protects a hot shard; the aggregator rarely doubles before the client has.
- Reads shard 0's stored `wcu` balance from the batch's last image and projects it from `rf` to now (`wcu` refills 1000/s), as the client does before doubling; the stored value alone only counts writes since the last materialising pass (#745). A `wcu` fill instant is read exactly, never before the item's `xi`, and only when the batch shows at least `WCU_PROACTIVE_MIN_WRITES_PER_SECOND` (50) `wcu` writes a second on shard 0, timed on the stream's own stamps (#848)
- When the projected balance is below 20% of capacity (`WCU_PROACTIVE_THRESHOLD_LOW = 0.2`), raises a bucket holding a dripping limit through ADR-156's raise (`raise_bucket_shards`, a low-level client from the table's region and endpoint) and doubles `shard_count` on shard 0 of any other, capped at `MAX_SHARD_COUNT` (32); at or past the cap it never doubles
- `propagate_shard_count` returns 0 for shard 0's image holding a dripping limit (`shard_raise.holds_dripping`): the raise wrote every shard, so there is nothing to propagate or clone. Path 1 and Path 2 below apply to quota-only buckets
- `propagate_shard_count` refuses a count above `MAX_SHARD_COUNT` (a runaway from an older aggregator), since Path 1 and Path 2 write once per shard
- Propagates `shard_count` changes from shard 0 to all other shards via conditional writes, pre-creating new shard items so clients skip the one-time create slow path. Every write is pinned on the generation of shard 0's `NewImage` (#876): a sibling of another generation is not stamped, covers no slot and donates nothing, and a record whose shard 0, read strongly consistently, has left that generation propagates nothing
- Path 2 pre-creates **all** the new shards in one pass, and funds a quota on each clone exactly like a client create (ADR-145): the old shards are read once — a strongly consistent `GetItem` each, before Path 1 raises them, so a legacy sibling's grant size is inferred from the count it stores (R7) — `models.plan_quota_grant` picks the covering current-period sibling (the parent `target % old_count` whenever the parent's grant covers it), and the clone's `Put` and the donor's `Update` (`processor._donor_update_items`) go in **one `TransactWriteItems` per clone**, through `table.meta.client` with native values (authorised by `PutItem` / `UpdateItem`, no IAM change). No covering sibling means a fresh share; the clone records `gc = new_count`. A cancelled transaction (the donor moved, or the client created the shard first) undoes both halves and leaves the shard to the client. Path 1 freezes the grant size of every legacy quota a sibling carries as it raises it (`processor._quota_count_freeze`, `_legacy_quota_sizes` for a quota shard 0's image lacks); a sibling read that fails leaves Path 1 running without the freeze and pre-creates no quota clone. After the clones land, `_repair_quota_clones` raises any a later doubling overtook (residual (d) above). **Clones deliberately skipped:** one whose quota would be moved while shard 0's image carries a pending reset or roll for it (R13 — the clone copies `rf`/`ws`/`wa`, would later reset over what it was moved, and the donor's grant still covers the slot), and every quota clone from a record a later doubling overtook (R15 — any old item storing `shard_count > new_count`: planned at the stale count, a clone could cover a slot a client already granted at the newer one). The client creates those lazily

**GSI3 bucket discovery:**
- Bucket items set `GSI3PK={ns}/ENTITY#{id}, GSI3SK=BUCKET#{resource}#{shard}`
- `get_buckets(entity_id)` uses GSI3 (KEYS_ONLY) to discover all bucket PKs, then `BatchGetItem` to fetch full items

## Key Design Decisions

### Integer Arithmetic for Precision
- All token values stored as **millitokens** (x1000)
- Refill rates stored as fraction: `refill_amount / refill_period_seconds`
- Avoids floating point precision issues in distributed systems

### Token Bucket Algorithm
- Buckets can go **negative** for post-hoc reconciliation
- Refill is calculated lazily on each access; a dripping limit stores its fill instant instead of `tk` (below), whose balance is exact at any instant, so nothing writes refill into it
- Bursts are strict: ADR-153's bound, Important Invariants 11
- `capacity` is the bucket ceiling; factory methods accept `burst` to set `capacity > refill_amount`
- A **quota** (`Limit.quota()`, ADR-137) does not drip at all: `refill_amount` is 0 and the balance is set to the effective capacity at each `reset_schedule` edge. It takes no `burst` — `capacity` *is* the allowance, so headroom above a sustained rate is meaningless. A limit drips or resets, never both and never neither

### Fill instants (ADR-154, #818)

A dripping limit's state is its **fill instant** `z`, the instant its share is back at capacity: the balance at `t` is `C − r × max(0, z − t)`. It is stored scaled by the limit's undivided refill amount in force, `b_{name}_fi = z_ms × ra`, so every quantity is an exact integer (`zae_limiter/fill_instant.py`, #817; proofs in `docs/contributing/fill-instant-proofs.md`).

- **Attributes.** `b_{name}_fi` in place of `b_{name}_tk` for every dripping limit, the reserved `wcu` included (undivided, shard count 1). `xi` (item level, epoch ms): the instant the item's fill instants were last expressed against their parameters and schedule, stamped by every write that writes one. A quota keeps `tk`, `rf` and `gc`, so one item can carry both forms. `rf` is not a fill instant's baseline. A `tk` beside an `fi` for one limit is ignored by the reader. Schema version 0.11.0; no migration and no table scan.
- **Readers.** `_deserialize_composite_bucket` discovers a limit by `b_{name}_tk` or `b_{name}_fi` (beside `cp`) and sets `BucketState.fill_instant` / `expressed_ms`, plus `stored_fill_instant` / `stored_expressed_ms` (the values read, for the write's pins); `tokens_milli` is then a snapshot of the balance at `rf`. Every projection in `bucket.py` (`try_consume`, `force_consume`, `calculate_available`, `calculate_time_until_available`) goes through `_refilled`, which reads a fill instant exactly, re-expressed across every schedule boundary since `xi` (`bucket.fill_instant_at`). A clock before `xi` reads it with the parameters in force at `xi` (`max(now, xi)`), in `bucket.py` and in every writer that plans from it (the fast path, the debit pair, a reset): read at its own clock across a boundary, the value is scaled by another window's refill amount and a 0.25x window read as a full bucket at the unscaled ceiling (the #825 fuzz). In-memory debits keep it exact: `bucket.settle` and `bucket.apply_consume` record `max(z, t) + c / r` (a credit moves it back, capped for free), `bucket.credit_back` undoes a rejected pass's debit. A `fi` on a limit that does not drip is ignored, never a reason to fail every read of the item (its quota balance is `tk`, absent reads as 0); a non-integral one is `RateLimiterUnavailable`. The aggregator reads `b_{name}_fi` and `xi` too (`ParsedBucketLimit.fill_instant`, `ParsedBucketRecord.xi_ms`), still counts usage from `tc`, and reads a soft limit's overdraw through `bucket.balance_milli_at`. A fill instant is scaled by the refill amount its schedule put in force, so it is only ever read, debited and written under the schedule stored on its item, the one every reader reads it under (#841): the slow path (`_do_acquire`, the `acquire(limits=...)` carriers, `_try_parent_only_acquire`), the reset and top-up planner and the conversion of a pre-v0.18 `tk` all keep the item's schedule for a dripping limit (`bucket.under_item_schedule`), never the resolved config's. A config cached before a change (60 s TTL), or a bucket a change's fan-out missed, expressed it under another schedule and wrote it without that schedule: read as full (1x → 2x: 2501 admitted against ADR-153's ~1001) or as a debt of ~2.5e8 tokens (the entity locked out). A schedule change reaches the item only through its fan-out (#468, #823), which re-expresses the fill instants and rewrites the schedule strings in one write, exactly as capacity and refill do (ADR-153); a bucket it missed keeps the old schedule, read consistently. A quota keeps config's schedule (`bucket.adopt_schedule`): its `tk` is an amount, scaled by nothing. Every write expresses all its fill instants at the one `xi` it stamps (`bucket.express_at`) so none skips a boundary.
- **No switch.** #818's internal `schema.WRITE_FILL_INSTANTS` was removed by #821 once every writer understood the form: every bucket created stores its dripping limits, `wcu` included, as fill instants (`bucket.express_created`; `build_composite_create` converts exactly any dripping state still holding `tk`, at the item's count, and always stamps `xi` and a `wcu` fill instant). Only an item written before v0.18 holds a dripping `tk`, or one whose limit was a quota until a change made it a rate limit of the same name (#867), until its next slow pass.
- **Conversion.** On the slow path a dripping state still holding `tk` is converted in memory before anything moves it, `Z = rf × ra + (C_b − tk × S) × rp` (`fill_instant.from_tokens`: a surplus reads as full, a debt as a fill instant past `rf`); the pass's rf-locked write then stores it (below). Lazy: an item is converted on its next slow pass.
- **The slow-path write** (`build_composite_normal(fill_instants=, expressed=, pin_shard_count_equal=)`, `repository_protocol.FillInstantWrite`): per fill instant, `SET b_{n}_fi` to the value the pass computed exactly from its read and `ADD b_{n}_tc`, pinned on the `fi` read or, for a conversion, on `attribute_not_exists(b_{n}_fi) AND b_{n}_tk = :read` (and `REMOVE b_{n}_tk`), and on the stored `cp` / `ra` / `rp`; `SET xi`, pinned on the `xi` read (`attribute_not_exists` when none); `shard_count` pinned equal when a user limit is on the write (missing accepted for a count of 1). A create writes `fi` (and `xi`) through `_limit_item_attrs`, shared with the seed, whose guard becomes `attribute_not_exists(cp) OR (attribute_not_exists(tk) AND attribute_not_exists(fi))`.
- **The fast path (#819, ADR-154).** Today's speculative write refuses an item storing fill instants (`attribute_not_exists(xi)`, so a stray `tk` beside one never admits); its `ALL_OLD` is the free image the fill-instant fast path (`Repository._speculative_consume_fill`) starts from, and every later request on that shard starts from this process's cached image (`fill_images.FillImageCache`, `Repository._fill_images`, shared with every scope, bounded at `rejection_cache_size`, cleared by every `@clears_rejection_cache` admin write). Per hard limit, `wcu` included, it sends ADR-154's not-full write (`ADD fi :span` under `fi BETWEEN :stamp AND :upper`) or full write (`SET fi = :stamp + :span` under `fi < :stamp`), chosen by `fill_instant.plan_first` from a cached image and a per-limit utilisation estimate (EWMA from 0, 1/8 per finding; image full and estimate above 0.5 → not-full first), or by `plan_retry` from a failed write's `ALL_OLD`, always with the request's one stamp (Theorem 3(b)). Each write is pinned on every moved limit's stored `cp`/`ra`/`rp` and `b_{n}_sched`, the item's `xi`, `shard_count`, `sched` and `sched_tz` (ADR-155), and keeps today's guards (exists, `ttl`, `disabled`, `vu`, and no `bypass` stamp, or a live one for the bypass shape, which counts `tc` and debits only `wcu`). A quota on the item keeps its `tk` terms. A limit past its slack in the truth rejects (`APP`/`WCU`/`BOTH_EXHAUSTED`, so `wcu` still doubles); a hard request above a shard's share rejects with **no write** when the image is fresh or younger than the config cache TTL. A request still undecided when its write budget runs out (`fill_instant.WriteBudget`: `FILL_INSTANT_EXTRA_WRITES` = 2 plus each item's hard limits, one budget per acquire carried in a `ContextVar`, shared by a cascade's child and parent (the warm pair only: the sync twin's threadpool and gevent modes hand it to the pair's workers, which do not inherit the caller's context; the cold sequential parent write and a probed shard still start a budget of their own, #930) and, via `speculative_consume(write_budget=)`, by every resource of a multi-resource acquire) is `SpeculativeFailureReason.UNDECIDED`: the contended 429 (`limiter._undecided_rejection`), and an undecided parent refunds the child. A soft fill instant takes no part in the admission and is debited afterwards by the unbounded pair with a fresh stamp per attempt (`_debit_soft_fill`, up to `_SOFT_DEBIT_ATTEMPTS` = 4, then given up: its reporting is lost, and under an `acquire(limits=...)` override that declares the limit hard, that request's debit, #871). Anything the two writes cannot express goes to the slow path as `SCHEDULE_BOUNDARY`: a boundary since `xi`, a closed `vu` window, an expired stamp, a limit missing from the item, an expired `ttl`, and a requested limit that drips but still holds `tk` (#867): a limit change that turns a quota into a rate limit of the same name rewrites its parameters and leaves the balance as the quota's `tk`, which only a slow pass converts. One its refill cannot cover is `APP_LIMIT_EXHAUSTED` instead, as on any `tk` item, so the limiter rejects at once or tries another shard: a slow pass that only rejects writes nothing, and sent there the shard stayed unconverted, paid the slow path's reads on every rejection and never let a sibling serve the request. That is judged from a fresh image as the slow pass would judge it (`Repository._short_once_converted`): each dripping `tk` converted first, exactly, since a `tk` projection floors a shard's rate (992 for 1000 millitokens at 16 shards) and would refuse what the slow pass admits. The rejection returns the converted states, and the rejection cache stores each image it keeps of an item storing fill instants with its dripping `tk` converted the same way (`Repository._remember_bucket_image`), so the 429's figures and a later local rejection read the balance the slow pass reads. With the item's `vu` closed (another limit's quota or schedule on the item, or the window start a former session quota left behind) a reset or boundary may be pending, so the answer is exhausted only when every requested limit drips with no schedule, which nothing pending can raise; any other request goes to the slow path. Debited as a quota's `tk`, its write carried the `vu` guard, which the change's `vu = 0` failed on every send (an item with nothing else scheduled reads that stamp as one that only trims, so it was not routed): every request spent its write budget and got the contended 429, for good. A former session quota whose window had opened never got that 429 (its leftover `b_{n}_ws` keeps `vu` closed, which already sent the request to the slow path), but a short shard of one was sent there on every rejection too; one whose window never opened (a bucket created under bypass) leaves no `b_{n}_ws` and got the 429 like a calendar quota. **Residual (Refs #844):** a process whose cached config still declares the quota (up to the config cache TTL) plans that slow pass with the quota's reset schedule on the item's new parameters, and at a reset edge grants the new capacity whole (a spent quota of 500 a day replaced by 1000 a minute half a second before midnight: 910 admitted in the next second, where about 25 had refilled); `speculative_writes=False` already did.
- **Exact returns (#819, ADR-155).** A refund of a fill instant is `ADD b_{n}_fi -c·S·rp` (and `tc` back) with no balance condition (`Repository.return_fill_instants` / `build_fill_return`, on `RepositoryProtocol`), pinned on the fill instant existing, the stored `cp`/`ra`/`rp`, `shard_count` and the item's `xi`; a lost pin is rebuilt from the failure's `ALL_OLD` image (its `xi`, parameters and shard count) and re-sent, up to `_RETURN_ATTEMPTS` (4), and dropped only after that or when the item or limit is gone (under-admission). A return never lifts a balance above capacity, so a re-send cannot over-admit. Used by speculative compensation (a soft fill instant is left, except for the child of a cascade request carrying an override, #890) and by a lease's rollback, release and negative adjustment (`Lease._fill_returns`, pinned on the `xi` the item held once the lease's commit landed, `LeaseEntry._fill_xi`; a soft debit not known to have landed, `LeaseEntry._debit_lost`, is never returned: returned when it was never made, it minted the request's tokens, #871; a lease holding one of a limit, its own or a `consume()` call's, returns at most the debits of that limit that did land, so a release takes back a landed debit and nothing for the other). **A return whose shard was raised since its debit follows the split (#857, `Repository._return_after_raise`).** A raise leaves the shard at most one new share and moves the rest of its balance to the shard it splits off, so a return sent to that shard alone was capped away (1000/min, 1 spent, a lease of 400, a raise 1→2, a rollback: [500, 99], 599 where 999 is right). When a refused return finds a higher `shard_count` than the debit's, it is planned over the shard and the shards split from it (`shard_return.py`), from the refused write's image and a strongly consistent read of the others: the shard takes what its room holds, and the rest follows the raises' own order (`fill_order`, bit-reversed offsets: 0,4,2,6,1,5,3,7 from one shard to eight), which leaves every shard as the raises would have left it had the debit never been made; what no shard has room for stays on its own shard, capped. Each part is an exact return with every pin above, the generation and the raise guard, plus a floor, `b_{n}_fi >= :zl{i}` (`build_fill_return(portions=)`): the room the plan counted on must still be there, so room another refund took is planned again, while a concurrent debit, which only raises `fi`, never refuses it. `xi` is not moved; a schedule boundary since a shard's `xi` is applied first (`_reexpress_item`). `tc` goes back whole on the debit's shard only, and `wcu` never follows to another shard. One shard is one `UpdateItem`, several one `TransactWriteItems`, whole or not at all, whose SDK re-send carries its `ClientRequestToken`. A plan that loses to another writer (a failed condition, a transaction conflict) or meets a live raise marker or a boundary is made again from a fresh read, up to `_SPLIT_RETURN_ATTEMPTS` (8), then dropped; any other error, a throttle included, is raised and never planned again (the outcome may be unknown, #731): a rollback or compensation logs it, a lease's exit raises it. `return_fill_instants(reserved=)` is the caller's own debit per limit in millitokens (`Lease._fill_returns` passes what the lease debited on that item, `_initial_consumed × 1000`, its `consume()` calls on the same shard included, except in a rollback, which refunds each call on its own with its own debit, the one that landed at the highest shard count first (`lease._refund_order`: by bucket generation, then shard count, of the item each call wrote for the entities every call wrote a bucket of, the newest on a tie; the order two overlapping calls finished in is not the order their debits landed in), so a call made after a raise takes back the room it made on its shard before the refund of a call from before it is spread into it; a `consume()` the raises since the return's own debit did not all split is left out (`lease._split_as`: one made at a higher shard count in the same bucket generation, or, after a collapse of the bucket, anywhere but on the one shard it left), and so is a soft debit not known to have landed, `LeaseEntry._debit_lost` from `SpeculativeResult.soft_debits_lost`): at most that much lands on another shard, so a `release()` above the debit hands no other shard tokens nobody took; a limit it does not name follows whole (compensation, the collapse fold). After a return follows a collapse of its own bucket (`_follows_collapse`), a later raise is followed from one shard; a collapse landing while the return is being planned is followed too, and a live raise marker on the debit's shard is waited out before a boundary is applied (a re-expression under it is refused). **Residuals (under-admission):** a refund still pending after 8 plans is dropped, and a split-off shard that was swept, holds the limit as `tk`, or stores another count, generation or parameters is passed over; a refund cannot tell room its own debit made from room another open lease's debit made on the shards split from its shard, so with several leases open across a raise it can fill that room first, and the other lease's refund, an ordinary return on its own shard, is then capped (up to that refund lost; #913; with one lease open a rollback avoids it by the order above for calls made one after another, and for overlapping calls unless the child's and the parent's buckets of a cascade were both raised between them in opposite orders); `consume()` calls that landed on another shard than the lease's own do not count toward `reserved`, nor do ones made after a raise, or after a collapse of the bucket and a raise, so a release of those after a further raise stays on its shard. Tests: `TestAReturnFollowsTheRaise`, `TestThePlanOfAReturn` in `tests/unit/test_shard_raise.py`.
- **Every other writer is exact (#820, ADR-155).** The slow path's plain debit of a fill instant read as one is ADR-154's pair, chosen from the read (`FillInstantWrite.pair`, `lease._pair_for`), so an admission landing in between keeps it valid; a conversion, a re-expression or a seed is the pinned `SET`; a carrier nothing moved is not written; a lost write never takes the consumption-only retry (`FillInstantLostError`): it is retried through ADR-154's pair from a fresh image (`RateLimiter._redo_lost_fill_instants`; not with `speculative_writes=False`, whose caller asked the slow path to check the owner stamps those writes trust), and re-planned once only when the pair cannot decide. The slow pass's write is pinned on what it read, so concurrent passes on one bucket (a new bucket, a schedule boundary) serialise and a loser's re-plan lost again: 8 of 10 got the contended 429 (the LocalStack e2e). The pair commutes with concurrent debits. A positive lease adjustment is the debit pair, unbounded, a fresh stamp per attempt (`Repository.debit_fill_instants`, `Lease._fill_debits`), never dropped while the item holds the limit: after `_DEBIT_ATTEMPTS` (16) it raises `RateLimiterUnavailable`, as a persistent backend error does (#682). A debit whose item is gone (deleted, TTL-swept) or no longer holds the limit as a fill instant has no debt to keep and is skipped, logged at debug with the resource and shard, never the entity id, as #721 skips an adjustment; the limits still held are debited (#839). Only the item decides that: a cached image that lacks the limit is read again first. A soft limit's debit after admission goes the same way but is given up after `_SOFT_DEBIT_ATTEMPTS` (4). A debit that finds a schedule boundary since `xi` first re-expresses the item in one pinned write (`Repository._reexpress_item`). `reset_bucket` sets `Z = t·ra` (debt forgiven) and `top_up` returns the portion (capped for free), each fill instant on the shard re-expressed at the operation's instant and `SET` in the ADR-149 transaction pinned on its read, its parameters and `xi` (`ShardWrite.fill_sets` / `expressed`, `#of{k}`… in `build_bucket_operation`); a fast write in between cancels the transaction and the operation re-plans; the operation record stores each named limit's per-shard split (`splits`). A top-up that creates the bucket (D5) creates it as fill instants. The entity-level param sync, the client's (`_sync_one_bucket_shard`) and the provisioner's (`bucket_sync._update_one_shard`), refuses a shard carrying `xi` with the plain write and, from its `ALL_OLD`, writes the plan plus each fill instant re-expressed from the parameters read to the ones written (`fill_sync.reexpression`, one pure module both import; the provisioner zip vendors it with `fill_instant.py`), pinned on the read and retried up to `_SYNC_ATTEMPTS` (8). A fill-instant write never carries a `vu` term unless it also debits a quota's `tk` (`build_fill_write`, the slow path's `pin_vu`): a fill instant is pinned on `xi`, never on `vu`, which quota writers also stamp. A re-planned lost write reads META strongly consistently (`_slow_acquire`'s `fill_reread`, ADR-150: a fill instant has no consumption-only retry, which stamps no owner), and only a fill instant the write **debits** forces it: a quota-only item, its `wcu` carrier untouched, keeps the consumption-only retry. A route the fast path decides from this process's **cached** image (a closed window, a stamp, a missing limit, `disabled`, a live raise marker) sends no write and forgets the image: today's write then asks the item (+1 WCU), since only a fast-path write refreshes the cache and a stale image would otherwise keep the shard off the fast path, or answer 403 after another process lifted a disable. A bypass refund is owed only on a legacy item: a write to one carrying `xi` debits nothing under a live stamp (`_refund_bypassed_debit`). **#821:** shard raises are ADR-156's (Pre-Shard Buckets), and the aggregator writes no dripping limit (Aggregator-Assisted Bucket Refill).

### DynamoDB Single Table Design
- All entities, buckets, limits, usage in one table
- All PK and GSI PK values are namespace-prefixed: `{namespace_id}/PREFIX#value`
- GSI1: Parent -> Children lookups
- GSI2: Resource aggregation (capacity tracking)
- GSI3: Entity config queries (sparse - only entity configs indexed)
- GSI4: Namespace-scoped item discovery (KEYS_ONLY projection, used by `purge_namespace()`)
- Uses TransactWriteItems for atomic multi-entity writes (initial consumption)
- Uses independent single-item writes (`write_each`) for adjustments and rollbacks (1 WCU each)

### Speculative Writes (Issue #315)
- Enabled by default (`speculative_writes=True`); disable with `speculative_writes=False`
- Skips the read round trip (BatchGetItem) by issuing a conditional UpdateItem directly
- Uses `ReturnValuesOnConditionCheckFailure=ALL_OLD` to inspect bucket state on failure
- Falls back to the normal read-write path when the bucket is missing, config changed, or refill would help
- Fast rejection: if refill would not help, raises `RateLimitExceeded` immediately (0 RCU, 1 WCU: a failed conditional write still consumes write capacity)
- **On an item storing fill instants** (every bucket created since v0.18.0) the bullets above describe only the first write a process sends to a shard it has no image of, refused on `xi`; the admission is ADR-154's pair ([Fill instants](#fill-instants-adr-154-818)). A failed pair write is retried from its own `ALL_OLD` with the same stamp until admitted, rejected (a limit past its slack) or `UNDECIDED` (the contended 429); there is no "refill would help" fallback, and only what the pair cannot express (`SCHEDULE_BOUNDARY`, a missing bucket) takes the slow path
- Cascade/parent_id denormalized into bucket items to avoid entity metadata lookup on the fast path
- **Parallel cascade writes (Issue #318):** After the first acquire populates the entity cache, subsequent cascade acquires issue child + parent speculative writes concurrently via `asyncio.gather` (async) or `SyncRepository._run_in_executor` (sync, strategy controlled by `parallel_mode` parameter), reducing cascade latency from 2 sequential round trips to 1 parallel round trip
- **A transaction conflict is contention, not an outage (#724).** A single-item write to an item an in-flight `TransactWriteItems` is writing (a cascade slow-path commit, an ADR-145 quota move, a reset) fails with `TransactionConflictException` — on `UpdateItem` it is that **error code**; a `TransactWriteItems` reports the same collision as `TransactionCanceledException` with a `TransactionConflict` cancellation reason. `Repository._update_item_retrying_conflict` retries it with full jitter (3 retries, cap 25 ms doubling) on the speculative write (child, cascade parent on the parallel and the sequential path, shard probes), on `write_each` (compensation, refunds, adjustments, rollbacks) and on `bump_shard_count`. Still contended after that, the speculative write returns `SpeculativeFailureReason.CONTENTION` (no image, nothing written), which the limiter routes to the slow path exactly like `BUCKET_MISSING`: never a fast rejection, never `on_unavailable`. A cascade child debited before its parent conflicted is refunded first, as for any other parent failure; a conflict on shard 0's doubling skips it (the slow path stays on its shard); once shard 0 has doubled the doubling stands, and each sibling stamp retries on its own — one still contended after its retries is logged and left behind while the rest are still stamped (a raise there skipped every later sibling in sync serial mode). **Known residual:** a sibling left behind keeps the old count and so a share too large by `C // old − C // new` (measured 1125 against 1000 at 4→8) until the aggregator's Path 1 restamps it or the next doubling — with `--no-aggregator`, until the next doubling. It needs one stamp to stay contended through all four attempts. `lease._is_transaction_conflict` recognises the single-item code too, so a one-item slow-path commit (sent as a plain `UpdateItem` by `transact_write`) gets `_commit_initial`'s existing conflict retry, and the consumption-only retry has its own (`lease._transact_retrying_conflict`). Before this, under `on_unavailable=ALLOW` a conflicted fast-path write yielded a degraded lease — no limiting at all — and under BLOCK raised `RateLimiterUnavailable`. A speculative refund (`RateLimiter._compensate_speculative`) is **best-effort** like `Lease._rollback`: one that still fails is logged at WARNING without the entity id and the caller continues to its 429 or slow path, so a lost refund costs one request's tokens and never turns a rejection into an admission. `Lease._rollback` writes each bucket item's refund on its own: one that fails after its retries is logged (resource and shard, no entity id) and the rest are still written, so a stuck child refund cannot leave the parent debited for work that never happened. A slow-path commit still contended after its retries is a short contended 429 (see Exception Design). A clean `TransactionConflictException` means the write was not applied ([AWS](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/transaction-apis.html#transaction-conflict-handling)), so re-sending is safe. Tests: `TestTransactionConflictIsContention` in `tests/unit/test_limiter.py` (moto never raises the error; it is injected)
- **A single-item bucket write that moves a balance is sent once when its outcome is unknown (#731).** Debits, refunds and adjustments are `ADD`s, and botocore re-sends a request whose reply never arrived or came back as a 5xx: one that had landed was applied twice (measured on v0.18.1: a speculative debit of 10 counted 20, a rollback of 10 returned 20, which over-admits). The client now carries two handlers (`repository._guard_bucket_writes`, registered in `_get_client` before the client is published, the sync twin included): `before-parameter-build` marks an `UpdateItem` / `PutItem` whose key is a bucket item, and `needs-retry` (`_stop_ambiguous_resend`) raises the SDK's own error at once when such a write got no reply, a 408 or a 5xx, or a reply whose body fails its `x-amz-crc32` check (the SDK re-sends on that too, though a 200 says the write landed). It raises, never returns `False`: botocore honours `False` from that event only in recent releases, and older ones inside our dependency range read it as "retry after 0 seconds". A reply that settles the outcome (a throttle, a failed condition, a transaction conflict) keeps the SDK's retries, as do reads, `DeleteItem`, config writes and transactions. **A stamp keeps them too** (`repository._resendable`, a one-use pass in a `ContextVar` that the marking handler uses up on the first request built, so a write started while the stamp is in flight stays guarded; `Repository._update_stamp`, or `_update_item_retrying_conflict(stamp=True)`): a write that only SETs or REMOVEs values under a condition a second send passes with the same result or fails as a no-op (shard-count stamps and the grant-size freeze, raise markers, the disable / bypass / soft / cascade stamps, the stamp correction, the window rollover fan-out, the parameter sync). Its callers were written against those retries: unguarded, one transient 5xx on a sibling's shard-count stamp left that shard on its old count (1250 admitted against 1000 the next day, review round 1). A caller that acts on a stamp's failed condition must tell its own first send from another writer's, with `repository._was_resent` (the reply's `RetryAttempts`): `bump_shard_count` updates the siblings when the re-send fails on the count it wrote itself (read as another client's doubling, nobody did: the same 1250), and `raise_shards` keeps a marker its own first send left instead of abandoning the raise with the marker live for 2 s. `_update_item_retrying_conflict` carries a re-send seen on one attempt onto the error it finally raises, since the SDK's second send can meet a transaction conflict and our retry of that is a new call counting from zero. When that conflict also outlasts every retry, a doubling reads shard 0 once and stamps the siblings when it holds the new count (#888). **Residual:** a raise in the same position leaves its marker to lapse at its deadline. A re-send that lands after a newer change to the same values can undo it, as two concurrent changes to one level already could. **A new bucket writer is guarded by default; mark it a stamp only when sending it twice cannot change the item or what its caller does next.** A `TransactWriteItems` needs no hook: botocore fills in a `ClientRequestToken` for every call that omits one and re-sends under it, so DynamoDB answers the re-send without applying it again; that covers a lease commit of more than one item, while a one-item commit goes out as a plain `UpdateItem` / `PutItem` (`transact_write`) and falls under the hook. **Accepted costs (owner decision, recorded on #731):** a debit whose reply is lost raises `RateLimiterUnavailable` under BLOCK and is not refunded (refunding a debit that may not have landed would mint tokens), and under ALLOW the request is admitted on a degraded lease; a refund whose reply is lost is logged and not re-sent (at most one refund lost), and the shard's cached state is forgotten since it may have landed; a genuine 5xx or a connection reset that wrote nothing is no longer retried for these writes either, so under ALLOW that request is admitted uncounted and a positive adjustment is not recorded. Timeouts, retry mode and pool size are #800. Tests: `tests/unit/test_ambiguous_writes.py` (`tests/fixtures/lost_reply.py` loses or corrupts a reply below the SDK's retry loop, which moto's own stubbing bypasses)
- **A cascade write that raises refunds the write that landed (#870).** The child's and the parent's fast-path writes are two requests. When one raised (a lost reply, a 5xx, an IAM denial) the other's debit had landed and nothing returned it: the entity lost the request's tokens until refill (42 counted where 2 were). The parallel pair now reports both outcomes (`Repository._speculative_consume_scoped`, the `_safe` shape the generator needs, so the sync twin does the same under all four strategies), and each write whose reply came back as a success is listed in `repository.landed_debits()`, a `ContextVar` ledger `RateLimiter._speculative_write` opens around every fast-path call and reads only when the call raised: it refunds each listed debit (`_refund_fast_debit`, best effort like every compensation) and re-raises. The cold-cache sequential parent write refunds the child the same way. The write that raised is never refunded: its own outcome is unknown (#731). **When both raise, a denial or an overflow is the one raised** (`repository._first_refused`): `acquire()` refuses those under every mode (#751, #824) but looks only in the chain of the error it catches, and a denial raised behind the other write's 5xx was admitted under ALLOW on a degraded lease. A ledger and not a keyword: about twenty test doubles replace `speculative_consume` with a fixed signature. Tests: `TestACascadeWriteThatRaises` in `tests/unit/test_limiter.py`
- **An acquire cancelled before its lease is yielded refunds what landed (#869).** A request cancelled there was never admitted, but the single-resource path refunded under `except Exception`, and `asyncio.CancelledError` is a `BaseException` (as are `KeyboardInterrupt` and gevent's `Timeout` / `GreenletExit` in the sync twin): the child of a cascade kept its debit (7 counted where 2 were). Every place that holds a landed debit while it awaits now refunds on `BaseException` and re-raises it unchanged: the warm parallel pair (the #870 ledger, which a cancelled gather still fills as each write returns), the cold sequential parent write, the refund of a parent the child's item overruled, the parent's raise or doubling, the parent-only acquire, and `Lease._commit_initial`, which rolls its own lease back when it is cancelled in the repair or window fan-out that follow a commit that landed (the slow path, `consume()` and the multi-resource slow commit all go through it). The refunds are the best-effort ones those paths already used, so a refund that fails is logged and the cancellation still propagates. A write in flight when the cancellation arrives is never refunded: its outcome is unknown (#731). **A cancellation inside the lease body keeps its consumption (owner decision on #869):** after the lease was yielded, `acquire()` rolls back on `Exception` only, so a `CancelledError` (in the sync twin `KeyboardInterrupt`, gevent's `Timeout` / `GreenletExit`) leaves the initial consumption and every landed `consume()` call in place and writes nothing at the exit: an `adjust()` or `release()` made before it is not sent. The lease is closed all the same (`Lease._close_keeping_consumption`, called from a `BaseException` handler beside the rollback one): left open, a lease kept past its block still admitted `consume()` calls and queued adjustments nothing would write. A timeout placed inside the block (`asyncio.timeout`, `wait_for`) ends it on `TimeoutError`, an `Exception`, and rolls back; one around the `acquire()` is a cancellation. Work cancelled midway, such as a model call, has probably used its tokens upstream already, and a refund would undercount real usage. Pinned by `TestACancellationInsideTheLeaseBody`. **A soft limit's debit is a second write**, sent after the one that admitted the request: cancelled there, the fast-path call never returns the write that landed, so the repository lists it in the #870 ledger itself (`Repository._speculative_consume_fill`, `_list_landed_debit`) with every soft limit in `soft_debits_lost`, and it is refunded like the rest; the soft debit was the write in flight and is left as it is. This holds for the child, the cascade parent on the warm and the cold path, and a probed shard. The warm pair's writes can run on a pool thread or greenlet of the sync twin, which does not inherit the caller's context, so each is handed the ledger and the acquire's write budget (`one()` in `_speculative_consume_scoped` sets both for its own run; `tests/unit/test_cascade_ledger_workers.py`). **Residuals (under-admission by one request's debit, until refill):** a cancellation that arrives while a bypass refund is in flight (a pre-v0.18 item only: an enforce-shaped write that landed on a bypassed bucket) keeps the request's `tc` count: the call has not reported it; a cancelled `asyncio.gather` raises as soon as its first child finishes unwinding, so a write of the pair whose own unwinding is slower lists its debit after the ledger was read (seen only with an artificial delay); in the sync twin's threadpool and gevent modes the caller does not wait for a worker still running when it is interrupted (`KeyboardInterrupt`, gevent's `Timeout`), so that worker's debit is listed too late or not at all (#927). Tests: `TestAnAcquireCancelledBeforeItsLease` in `tests/unit/test_limiter.py`, async only (`TEST_SKIP_FUNCTIONS`)

### Rejection cache (ADR-147)
- **Store:** `Repository._rejection_cache` (`rejection_cache.RejectionCache`) keeps the last bucket state seen per (namespace, entity, resource, shard) from every speculative response (`ALL_NEW` on success, `ALL_OLD` on failure; `Repository._remember_bucket_image`), with the item's `vu`, `ttl` and `disabled` stamp. Shared across `namespace()` scopes; at most `rejection_cache_size` entries, oldest first out
- **Rejects, never admits:** before the speculative write, `RateLimiter._known_short_shards` projects each cached shard to now with `would_refill_satisfy` (the fast rejection's own arithmetic). Every shard known short ⇒ `RateLimitExceeded` from the shard that fits soonest, **no DynamoDB call**; some short ⇒ `speculative_consume(avoid_shards=...)` draws among the rest. A shard with no entry is unknown and is written to. Admission always needs a successful conditional write, so the cache cannot over-admit
- **Not used:** an entry older than `rejection_cache_ttl`, past its `vu` (unless it is a `vu = 0` that can only trim, `vu_only_trims`), past its bucket `ttl`, stamped `disabled`; any `acquire(limits=...)` override; a cached state missing a declared limit; a `wcu`-only shortfall; a cascading child is rejected on its own shortfall only while a trusted parent state shows the parent is not disabled and no cached parent shard is stamped `disabled` (a disabled parent's 403 outranks the child's 429). A backend without `_rejection_cache` never rejects locally (`getattr`)
- **Invalidation:** a refund, release, rollback or compensation forgets that shard when it is built (`build_composite_adjust`) and again once it lands (`write_each` → `_forget_written_bucket`), so a state stored in between cannot hide the returned tokens. `@clears_rejection_cache` clears the whole cache **before and after** every admin write (`set_*`, `delete_*`, disable/enable, cascade policy); `invalidate_config_cache()` clears it too
- **The slow path records what it wrote:** once its rf-locked write lands, `Lease._record_written_states` stores the state that write computed (plain shape only: no create, seed, window, quota, schedule or reset edge; owner stamps and TTL known), replacing the failed speculative image with its pre-write `rf`. Without it local rejection caught almost nothing between admissions at ~2x over-demand. A bucket forgotten between the read and the write (`RejectionCache.mark()` / `forgotten_since`: a refund in this process, an admin clear) is forgotten again rather than recorded; the consumption-only retry, which moves no `rf`, always forgets
- **No phase 3:** admitting through a write built from a cached state was merged (#700) and **withdrawn before v0.16.0** after ten reproduced over-admissions. Do not reintroduce it without a new ADR; the record and the bar it must clear are in `docs/plans/2026-10-07-adr147-phase3-withdrawn.md`
- **Cascade parent pre-check (phase 2):** when the child's **own trusted** cached state shows it cascades on the resource (never `_entity_cache`'s guess or `_cascade_cache`, neither of which expires), the parent's cached shards are projected by the same rule; every parent shard short ⇒ `RateLimitExceeded` with the child's statuses then the parent's, 0 writes instead of 3. A child known disabled never gets a parent-driven 429 (`RejectionCache.known_disabled`). The parallel write draws the parent's shard around known-short ones (`speculative_consume(avoid_parent_shards=)`, passed only when non-empty). The cold-cache path is unchanged
- **Options:** `rejection_cache_ttl` (seconds, default `1.0`, `0` disables) and `rejection_cache_size` (default `10_000`) on `Repository.open()` / `connect()` / the constructor and `builder().rejection_cache_ttl()` / `.rejection_cache_size()`
- **Stat:** `get_cache_stats().local_rejections` (also in `CacheStats.as_dict()`)
- **Trade-off:** up to `rejection_cache_ttl` of under-admission per process when tokens return by a route it cannot see — another process's refund, an admin change made elsewhere, another process doubling the shard count after every cached state was taken
- **Sync / threads:** `SyncRepository` shares the same plain-sync class and takes no lock; every operation tolerates a key a concurrent caller removed, so a race under the thread pool only loses an entry (one extra DynamoDB call, never a wrong admit)

### Aggregator-Assisted Bucket Refill (Issue #317)
- **Since #821 (ADR-156) it never refills, trims or clones a dripping limit**, in either storage form, `wcu` included (`processor._drips`): every write of one is exact (ADR-155), and the fast path reads a fill instant's balance at any instant without one. It still counts usage from `tc`, and applies a quota's reset edge or session-window roll (below). When that write re-stamps `vu` past a schedule boundary of a fill instant since `xi`, it re-expresses the item's scheduled fill instants at `now` in the same write, pinned on each and on `cp`/`ra`/`rp`/`xi` as read (`#xf*`, `#xxi`). Residual: a reset on an item still stored as `tk` moves `rf` past refill its dripping `tk` never received, an under-admission until its next slow pass converts it
- Uses `aggregate_bucket_states()` to accumulate `tc` deltas and last NewImage per (entity_id, resource) across stream records in a batch
- `try_refill_bucket()` writes only when a quota needs a reset or roll delta
- Uses `ADD` for token deltas (commutative with concurrent speculative writes) and an optimistic lock on the shared `rf` timestamp (`ConditionExpression: rf = :expected_rf`) to prevent double-refill with the client slow path
- `ConditionalCheckFailedException` is silently skipped (another writer updated `rf` first)
- New types: `ParsedBucketRecord`, `ParsedBucketLimit` (shared stream record parsing), `BucketRefillState`, `LimitRefillInfo` (per-bucket aggregated state for refill decisions)
- `ProcessResult` includes `refills_written` field; handler response body includes the count

### Scheduled Limits (#222, ADR-135)

A `Limit` carries two independent tuples of `ScheduleEntry`. `schedule` is **level**-triggered
and answers "what is the limit right now?" — an entry is active while `now` matches all five
cron fields as sets, first match wins, no match means the base. `reset_schedule` is
**edge**-triggered and answers "when does the balance go back to full, in one lump?" — it fires
on the transition *into* matching, which is why `0 0 * * *` is correct there and would be a
one-minute window in `schedule`. `Limit.quota()` is the only constructor for the second
(ADR-137: a limit drips or resets, never both, so the allowance and the reset must arrive
together); `reset_schedule` windows are fixed calendar windows (ADR-138), and the one
first-use-anchored form is the separate `Limit.reset_after` duration window (ADR-139).

Both ride on the `Limit` through the existing four-level resolution, so no setter signature
changed and inheritance is **override, not merge** — an entity-level limit with no schedule
removes the resource-level schedule for that entity exactly as it already replaces the numbers.

The mechanism is read-time resolution: `cp`/`ra`/`rp` on the item stay the undivided **base**
forever, every refiller computes `effective = f(base, sched, now)` as local variables, and the
only materialised quantity is `tk`. The fast path evaluates nothing and is gated by `vu` alone.
The pieces are documented where they live — `vu` and `SCHEDULE_BOUNDARY` under the speculative
write pattern, `sched`/`rsched`/`sched_tz` under the config attribute format and the writer
table, the quota TTL horizon under ADR-136, and the boundary walk under Exception Design.

**The compact encoding is versioned (#515).** Every stored `sched` / `rsched` /
`b_{name}_sched` / `l_{name}_sched` value opens with its encoding version as decimal digits —
`1h9-17w1-5s500;h0-6c2000`, `1m0h0` — emitted once per attribute by `schedule.encode` /
`encode_reset` and checked first by `decode` / `decode_reset` / `to_cron`. **One byte**: no
legal entry can begin with a digit (`_encode_cron` always emits `tag + spec`, every tag a
letter), so no delimiter is needed, and the 1 KB WCU boundary §4.2 defends is shared with
everything else on the item.

**An unversioned string is rejected, not read as v1.** The usual tolerant-reader concession
would serve an empty population: the encoding is unreleased, so no unmarked item exists.
Rejecting keeps the invariant checkable and is what lets a newer-client value be diagnosed at
offset 0. Three distinct greppable messages — `carries no version marker`, `is encoding version
N; this build reads up to version M`, and the pre-existing `cannot parse from offset N` /
`invalid cron expression` — all still plain `ValueError` (§6.1), so the aggregator's
`except ValueError` still catches them and `_decode_stored_schedule` still converts to
`RateLimiterUnavailable`.

What this buys is a **log line, not behaviour**, which is why it was deferrable at all: design
§6.5's table had a newer client's appended modifier tag (`h9-17s500q42`) failing as
`invalid literal for int()`, indistinguishable from corruption, because `_tokenise`'s value
pattern absorbs an unknown tag that does not sit at an entry boundary. The version is now read
before the body, so that diagnosis no longer depends on where the unknown token sits. The
tokeniser heuristic survives as a statement about corruption *within* a version.

Measured: the §4.2 worst shared case (6 limits x 4 entries, one shared schedule) is **846 B**,
**178 B** under the boundary, pinned exactly by
`TestSizeBudget.test_the_worst_shared_case_stays_under_one_kb`. That headroom is shared with
unlanded work — see the design doc's headroom note.

**Magnitude bounds on every numeric modifier (#570).** `schedule.py` names three ceilings —
`MAX_TOKENS = 10**15`, `MAX_PERIOD_SECONDS = 10**9`, `MAX_SCALE = 10**6` — enforced by
`ScheduleEntry.__post_init__` on `scale` / `capacity` / `refill_amount` /
`refill_period_seconds` and by `Limit.__post_init__` on the base `capacity` /
`refill_amount` / `refill_period_seconds`. Each raises a plain `ValueError` naming the field,
the value and the bound, so `manifest._parse_entries` reports it as `schedule[i]: …` and
`zae-limiter limits plan` fails before anything is written.

Only one number here is derived: `MAX_STORED_MILLI = 10**38 - 1`, DynamoDB's largest exactly
storable integer (38 significant digits — boto3's serializer raises `decimal.Rounded` at
`10**38`, before the request is sent). The three ceilings are judgement calls chosen so that no
product of them can reach it: `10**15 × 1000 × 10**6 = 10**24`, fourteen orders inside.
**Bounding `scale` alone would not have worked**, which is why `Limit` is narrowed too: the
quantity that must stay storable is the product `capacity × 1000 × scale`, so with an unbounded
base the overflow threshold stays data-dependent — the same `ScheduleEntry` raising
`OverflowError` on a `tpm` of 10,000,000 and returning cleanly on an `rpm` of 10, on the acquire
slow path, as a 500. The check is ordered **after** #564's finiteness and #569's integrality
guards (so a NaN or a `1.5` still reports its own message) and after the positivity test, whose
upper half it is.

See [ADR-135](docs/adr/135-scheduled-limits.md) for the decision and the alternatives
considered, and `docs/plans/2026-09-13-scheduled-limits-design.md` for the full design.

### Session Quotas (#597, ADR-139)

`Limit.quota(name, capacity, reset_after=timedelta(...))` is the second spelling of a quota's
reset: the allowance returns `reset_after` after the entity's **own** first admitted use, not at
a calendar instant. `quota()` takes exactly one of `cron` / `reset_after`, and
`Limit.__post_init__` rejects both together — a limit has one recovery mechanism (ADR-137), so
these are alternatives, not companions. `Limit.is_quota` is true for either, and stays the
structural predicate. `reset_after` is a `timedelta` (positive, whole seconds, at most
`MAX_PERIOD_SECONDS`); everywhere the type cannot carry the unit it is spelled
`reset_after_seconds` and is an `int` — `Limit.reset_after_seconds`, `to_dict()`, the manifest,
`BucketState`, and CFN's `ResetAfterSeconds`. **The unit lives in the name wherever the type
cannot carry it**; a new serialization boundary that takes a bare `reset_after` int is wrong by
the unit it forgot. User guide: `docs/guide/session-quotas.md`. Design records: ADR-139 (the
window itself), ADR-140 (how an entity's shards share one window, including the `wa` marker
and the `wtc` snapshot), ADR-141 (the version gate), ADR-142 (the hidden `w_` config prefix).

**Idle-restarting, not tiling.** A window that ends while the entity is quiet is over; the next
admitted request opens a fresh one at its own `now` (`RateLimiter._open_window_if_elapsed`,
half-open `[ws, ws + rsa)`). Only an admitted, committed pass anchors — an exhausted quota's
rejection writes nothing (fast rejection, or `RateLimitExceeded` before any write), so hammering
does not restart the clock. **One accepted exception (ADR-145):** a rejected pass that holds a
quota move — a shard being created or seeded whose slot a sibling covers — is committed with
nothing consumed so the move is not lost (`RateLimiter._commit_rejected_moves`), and a window that
pass opened is anchored with it. It needs a move on the same pass, so it cannot repeat on a
hammered, exhausted shard.

**Storage.** Config carries `rsa` (seconds) beside the limit's other fields, all under the
**`w_` prefix** (`w_{name}_cp/ra/rp/rsa[/sched]`, #640; see [Hidden config](#hidden-config-640)
below). The bucket item carries **`b_{name}_ws`**
(window start, epoch ms, per limit, per shard) and **`b_{name}_rsa`** (seconds, denormalised from
config so the aggregator and the shard-create read need no config). The window **end** is
derived (`BucketState.window_end_ms = ws + rsa × 1000`) and never stored, so the pair cannot
disagree after a partial write. The acquire path stamps `rsa` beside every `ws` it writes and
re-stamps `rsa` on the locked write when the config length changed; the limit-change sync SETs /
REMOVEs `rsa` and **never writes `ws`**. The anchor is **not** `vu` — `vu = 0` is the param
sync's marker and the aggregator's #508 pin, so reading a window end off it would turn every
`set_limits()` into an elapsed window. `vu` gains `ws + rsa` as a third voting member of its
minimum (`_materialisation_stamps`, aggregator `_item_next_boundary`), which is all it needs.

**The roll rule is `ws > wa`** (ADR-140; `BucketState.window_rolled`, `RateLimiter._apply_window_roll`,
aggregator `processor._window_applied`): `_apply_reset_edge` with the backwards cron scan
replaced by an attribute read — a set to the shard's effective share, idempotent, one reset
however many windows an idle shard slept through, `tc` untouched. The **opener** resets
unconditionally (`opened=True`) under its own `rf` lock and stamps `ws = wa = now`; `ws > wa` is
the rule for a shard that *sees* a window someone else opened.

**`b_{name}_wa`, the window-applied marker (ADR-140, #640)** — the `ws` this shard's balance reflects,
per limit, per shard, `wa <= ws`. It replaces the shared `ws > rf` comparison because a client
predating ADR-139 can now write a bucket carrying a window (hidden config, ADR-142, below) and stamps
`rf` from its own clock: backward rolled a window twice (one share over-admitted), forward past
a fanned-out `ws` hid it (a burnt shard for the whole window). An item with no `wa` falls back to
`ws > rf` — the whole migration; the next v0.15 write marks it. Stamped, always as the `ws`
**value** read or opened (never `SET wa = ws` as a path — a fan-out moves `ws` without `rf`,
and that window must stay unapplied), by every writer that brings a window's balance into being:
create and join (`_limit_item_attrs`), the rf-locked normal path for **every** window limit on
the write (`lease._applied_windows`, `build_composite_normal(applied_windows=...)`), the seed
persist, and the aggregator refill for every window in force; the Path 2 clone copies it
verbatim. Never by the fast path, the retry, adjust/rollback, the fan-out or the param sync. No
new condition term anywhere: `wa` only moves under the `rf` lock, at creation, or under the seed
persist's `attribute_not_exists(tk)`. The fast path reads a live but unapplied window as
restored (`bucket._restored_if_window_ended`): an old writer REMOVEs `vu`, and judging that
image as it stood fast-rejected the shard for the whole window.

**A pending roll charges what was spent meanwhile (`b_{name}_wtc`, ADR-140, #640 review).** With `vu`
REMOVEd by an old writer, a fanned-out shard (`ws > wa`) spends the ended window's leftover
inside the new window — on the fast path, or in a consumption-only retry whose `rf` lock an old
write took — and a roll that SETs the share forgave all of it (13 admitted against 10). The
fan-out now also SETs `b_{n}_wtc = if_not_exists(b_{n}_tc, 0)`, a path copy of the consumption
counter, and a pending roll targets **`eff_cp − max(0, tc − wtc)`**
(`BucketState.window_roll_target_milli`; the aggregator's roll likewise). Exact because every
debit path ADDs `tc` (fast, normal, retry, adjust, rollback — on v0.14 too), so it is an
immediate roll at the snapshot instant; independent of `tk`, so adjust debt after a
zero-estimate lease is charged too (why zeroing the leftover in the fan-out was rejected);
`max(0, …)` keeps a net credit from lifting it above the share. The opener and every create or
seed apply their window in the same write and restore the full share. The Path 2 clone resets
`wtc = 0` beside `tc = 0`. The fast-path rejection check and `check_availability` report the
same target for a pending roll. No `wtc` on the item → the share, as before.

**`rf` is monotonic on every item, windowed or not (ADR-140).** Still load-bearing for an item without the
`wa` marker, and for refill timing. Every materialising write — client create
and normal path (`lease._monotonic_rf`), aggregator refill — stamps `rf = max(now, stored rf,
every applied ws on the item)`, never `rf = now`. A slow-clock writer moving `rf` back past `ws`
would make the next pass read `ws > rf` and reset again, refunding the window's spend on every
request from that clock (#635). On an item with no window it reduces to `max(now, stored rf)`,
free because `refill_bucket` treats non-positive elapsed time as zero.

**Rollover fan-out** (ADR-140; `Repository._propagate_window_start`, called from
`Lease._fan_out_windows` after the rf-locked write landed — never after the consumption-only
retry, which stamps no `ws`). **One `UpdateItem` per (sibling shard, window limit)**:
`SET b_{n}_ws = :new, b_{n}_rsa = :rsa, vu = :zero` under
`attribute_exists(PK) AND (attribute_exists(b_{n}_wa) OR rf < :new) AND (attribute_not_exists(b_{n}_ws) OR b_{n}_ws <= :open_floor)`,
`:open_floor = new_ws − rsa × 1000` — a sibling moves only if its own window had already ended by
`new_ws`, the opener's own half-open rule. It moves `ws` and **never `tk`** (and never `wa`): a
fan-out cannot `ADD` (it does not know the sibling's balance) and a blind `SET` races the
sibling's own slow path in both orderings; each sibling resets itself on its next pass by
reading `ws > wa`. The `rf < :new` term applies only to an **unmarked** sibling, which reads
`ws > rf` and would take a new `ws` below its `rf` as already applied; a marked one moves
whatever its `rf` (#640). Cost **(S − 1) × L** WCU per rollover (L = window limits on the item),
**zero requests at S = 1**; non-condition failures are logged and counted, the caller is never
failed, and a shortfall is logged at debug. **Shards can be staggered by milliseconds**: two
openers crossing the boundary together each open on their own shard and each fan-out no-ops on
the other's (the floor is what stops them resetting each other — a plain `ws < :new` admitted 15
against a quota of 10). A lost write leaves one shard staggered until the next rollover, never
over-admitting. A lengthened `rsa` can likewise no-op on a sibling still inside the longer
window; that sibling opens its own when it ends. Do not claim every shard carries the identical `ws`.

**New shard N > 0** (ADR-140; `RateLimiter._sibling_window_starts` → `Repository.get_shard_window_starts`):
one **strongly consistent**, projected `GetItem` of shard 0's `b_{n}_ws` (1 RCU, once per shard
creation; separate from the create path's `BatchGetItem`, whose keys carry no shard). Live window
⇒ the new shard joins it (inherits `ws` and stamps `wa = ws`, so it is not rolled) and is funded by
the ADR-145 move. Ended or absent ⇒ it opens its own window at a full share and fans that out
like any rollover. Consistency is load-bearing: a stale pre-roll `ws` looks ended and the new
shard would mint a full share on top of the window shard 0 just opened (measured 15 vs 10). A
cascade creating a **parent** shard reads the parent's own window — parent and child anchor
independently.

**Aggregator** (`processor._window_in_force`): applies client-anchored rolls (`ws > wa`,
`processor._window_applied`, falling back to `rf`), stamps `wa` for every window in force it
writes, and
never anchors or fans out; `rsa` present is what says a window is in force. Its refill
stamps `rf` by the same `max(...)` rule and pins each rolled limit's `ws` in the condition
(`#wws{i} = :ews{i}`) beside the `rf` and `vu` pins, because two fan-outs are indistinguishable
to those two. `processor._is_quota_limit` counts a window as a quota, so a clone is funded by the
ADR-145 move rather than a minted share, and its reset or roll stamps `gc`.

**Readers.** `LimitStatus.resets_at_ms` is the live window end from the bucket
(`bucket.window_end_in_force`, never an instant at or before `now`), set at all four status
sites; `None` for rate limits and calendar quotas. `check_availability` reports the **latest**
live window end across shards (`None` if none). The TTL horizon is `reset_after` exactly
(`schema._recovery_seconds`). The CLI renders `session: 10,000 quota (resets 5h after first
use)` (`cli._format_duration`); `-l` cannot express it.

**Known limitations:** #475 (a single request above `capacity // shard_count` is unadmittable
on every shard); millisecond stagger across shards (above); a client predating ADR-139 does not
see a `reset_after` limit at all (hidden config, below) — it enforces the level's other limits and
not the session limit; an aggregator predating it treats the quota as a dripping limit and its
proactive-sharding clone mints `cp // new_count` per new shard (#587 again), which the version
gate keeps away.

<a id="hidden-config-640"></a>**Hidden config (ADR-142, #640, option B of #638).** A limit carrying
`reset_after` stores its **config** as `w_{name}_{field}` instead of `l_{name}_{field}`
(`schema.limit_attr(..., windowed=True)`, chosen by `limit.reset_after is not None` in
`Repository._serialize_composite_limits` and the provisioner's `applier._build_limit_item`). Both
v0.14 discovery rules key on `l_` — the client's `startswith("l_") and endswith("_cp")` and the
provisioner's `parse_limit_attr` — so a v0.14 client keeps enforcing every other limit on the
level instead of failing it (block: outage; allow: no limiting). Verified against v0.14.0 from
PyPI. Every v0.15 reader goes through **`schema.config_limit_names(item)`** (name → windowed),
shared by `Repository._deserialize_composite_limits` and `bucket_sync._decode_limits`; a name
under both prefixes, or a `w_` limit with no `rsa`, is corrupt and takes the whole item
(`RateLimiterUnavailable` / `ValueError`). `l_{name}_rsa` items from unreleased v0.15 builds are
read forever and move to `w_` on the level's next (full-replace) write. **Bucket attributes stay
`b_*`**: v0.14 already reads and rewrites them without error. Accepted risks (ADR-142,
session-quotas guide): an old client's shorter `ttl` can sweep an item mid-window (≤ one extra
allowance); an old admin's full-replace write silently drops the hidden limit; an old client's
`vu` re-stamp/REMOVE stretches an ended window; an old param sync can change the item-level
`sched`/`rsched` a session limit without its own override inherits; and an old client's shard
creation (it cannot see the session limit) is seeded by the next v0.15 pass through the ADR-145
move, which can only under-admit.

**Version gate (#638, ADR-141).** The aggregator half is enforced; the client half is not.
- **Writer gate (A).** `Repository.set_limits` / `set_resource_defaults` /
  `set_system_defaults` (`_require_reset_after_readers`) and the provisioner
  (`applier.require_reset_after_readers`, run by `handler._apply_and_record` **before** any
  write) refuse a `reset_after` limit with `VersionMismatchError` unless the version record's
  `lambda_version` is `>= version.MIN_READER_VERSION_FOR_RESET_AFTER` (`0.15.0`, release part
  only — `parse_version` reads PEP 440 `aN`/`bN`/`rcN`, so `0.15.0rc1` counts) **or equals the
  writer's own `__version__`** — the only way a dev build (`0.14.1.devN`, numbered below the
  release) can prove it. Cost: nothing unless a limit carries `reset_after`, then one **strongly
  consistent** `GetItem` (1 RCU). Message and `can_auto_update` come from
  `version.reset_after_refusal()` (shared with the provisioner): True only for a known, old
  version; the message names `zae-limiter upgrade`, which works on every stack shape since #644
  (it skips a Lambda the stack lacks). `VersionMismatchError` is a `VersionError`,
  not `RateLimiterUnavailable`, and admin paths do not consult `on_unavailable`, so it is never
  swallowed; out of the provisioner it is a CloudFormation FAILED or a `limits apply` error.
- **`acquire(limits=[...])` override (A).** The slow path writes an override onto the bucket
  (`b_{name}_rsa`, `ra = 0`), exactly the item an old aggregator's clone over-admits, so
  `RateLimiter.acquire` calls `RepositoryProtocol.require_reset_after_readers` — only when an
  override actually carries `reset_after` (the pre-check is in the limiter, via `getattr`, so a
  third-party backend without the method still serves every other override). It runs inside
  the `on_unavailable` try, so a failed version read is a backend error like any other
  (`RateLimiterUnavailable`, or a degraded lease that writes nothing under ALLOW), while a
  refusal (`VersionMismatchError`) is re-raised and never degraded. Free when it passes: it trusts
  `Repository._lambda_version`, cached by `_check_*`, `_initialize_version_record`,
  `_perform_lambda_update` and every gate read, and carried into `namespace()` scopes. Only a
  refusal re-reads (consistent, no ratchet). A deprecated-constructor repo, which never read
  the record, reads it once and then caches — one RCU per repository against failing every such
  caller closed with no remedy on the same object.
- **The stamp must be earned.** One predicate, `infra.stack_manager.stack_lambdas_current`,
  decides whether a writer may stamp `lambda_version` with this build: only if the stack was
  created in this call, **or** both:
  - the aggregator is current: its code was pushed in this run, or it probes absent; **and**
  - the provisioner is current: its code was pushed in this run, or it probes absent.

  If either probe cannot tell, the stored stamp is kept (a new record is left **unknown**,
  `NULL`). Probes (`StackManager.aggregator_exists` / `provisioner_exists`, both backed by
  module-level `lambda_function_exists`, a `GetFunctionConfiguration` call: True / False /
  None = cannot tell) run only for a function whose code was not pushed. Writers: CLI `deploy`
  (keeps the stored value otherwise), `_ensure_infrastructure_internal` (sets
  `_deployed_lambda_version`), `_initialize_version_record`, which probes without constructing a
  `StackManager`, so an application role without Lambda permissions gets None, and
  `_perform_lambda_update` / CLI `upgrade`, which feed it what their `skip_absent` pushes proved
  (below). `create_stack` returns `created: True` only when it created the stack (an existing
  stack also reports `CREATE_COMPLETE`) and never updates an existing one: `--no-provisioner` /
  `--no-iam` leave a live pre-v0.15 provisioner, which would store a `reset_after` manifest limit
  as a dripping one. An unknown stamp asks for no Lambda update, so `open(auto_update=True)`
  neither loops nor pushes code; CLI `upgrade` treats unknown as out of date (no `--force`
  needed); the gate refuses it naming `upgrade`. The init write is a conditional `PutItem`
  (`attribute_not_exists(PK)`): it follows an eventually consistent miss, and a stale miss must
  not clobber a record or its ratcheted minimum; on losing it reads the winner back. Test
  fixtures that need a writable stack stamp `lambda_version=__version__` explicitly.
- **The Lambda update skips functions the stack lacks (#644).** `_perform_lambda_update`
  (`open(auto_update=True)`) and CLI `upgrade` call `deploy_lambda_code` /
  `deploy_provisioner_code` with `skip_absent=True`: the function is probed first
  (`aggregator_exists` / `provisioner_exists`), one that probes absent returns
  `{"status": "absent"}` unbuilt, and a probe that **cannot tell** does not skip — the push is
  attempted, and only its own `ResourceNotFoundException` counts as absent (any other error
  raises, and nothing is stamped). The stamp then goes through `stack_lambdas_current` fed by
  `pushed_or_absent(result)`, which answers the existence probe with the push's own proof rather
  than asking Lambda again (a throttled re-probe would turn a proven absence into "cannot
  tell"). The stack's `EnableAggregator` / `EnableProvisioner` parameters are not consulted:
  the template also gates each function on a role (`--no-iam` creates no provisioner, and no
  aggregator unless `--aggregator-role-arn` is given), and a stack from an older `cfn-template`
  may carry different parameters — what matters is whether the function exists. `deploy` is
  unchanged: it pushes only what its flags enable and stamps by the rule above. `_connect` turns
  a failed auto-update's `StackOperationError` into an exit-1 message; only write commands
  reach it, since read-only commands never auto-update (#648).
- **CLI `upgrade` applies the template before the code (#752).** Nothing else updates an
  existing stack's template — `create_stack` returns early and `ensure_tags` reuses the previous
  one — so without it a stack keeps the IAM of the release that created it (v0.17.0 clients need
  `ConditionCheckItem`, and `PutItem` / `UpdateItem` on `acq`). `StackManager.apply_template()`
  builds a **change set** from `_load_template()`: `UsePreviousValue` for every parameter the
  stack has and the template still declares (`template_parameter_names`; a new one takes its
  default, a dropped one is not passed), the stack's own tags, `CAPABILITY_NAMED_IAM`. No changes
  (a FAILED "didn't contain changes" set, or a `CreateChangeSet` refusal saying so) is
  `no_changes`; no stack is `absent`. Any `ResourceChange` with `Action` `Remove` or
  `Replacement` `True` / `Conditional` is **refused**: the change set is deleted, nothing is
  applied, and `StackOperationError` names each resource. `upgrade` connects through
  `_connect_read_only(namespace=None)`, **not** `open()`: `open(auto_update=True)` pushed the
  code before upgrade's own steps ran (code before IAM), and left them nothing to do. The
  read-only connect still refuses a client below `client_min_version` or a schema needing
  migration, and never provisions (a missing stack exits 1). The steps, in order: template →
  aggregator push → provisioner push (`skip_absent`) → version record (`stack_lambdas_current`)
  → tags. "Already up to date" means the template had no changes **and** the record names this
  build: nothing is pushed or stamped (tags still refreshed). An older or tagless client that
  reads as current changes nothing — not even the template, which would take actions away from
  newer code. `--lambda-only` skips the template; a refusal exits 1 and pushes no code.
  `open(auto_update=True)` and `deploy` on an existing stack still never touch the template.
- **Missing version record fails closed** — nothing proves the readers (`can_auto_update=False`,
  remedy `zae-limiter deploy`).
- **`--no-aggregator` gets no exemption in the gate** — the record cannot say the aggregator
  is absent. A v0.15-deployed no-aggregator stack passes naturally; a v0.14-deployed one is
  refused until `upgrade` (or `open(auto_update=True)`) pushes the provisioner, skips the
  missing aggregator and stamps, or until a v0.15 `deploy` earns the stamp under the rule above.
- **Ratchet (C).** A write the gate admits raises `client_min_version` to
  `ratcheted_client_min_version()` — `0.15.0`, capped at the writer's own version for a dev
  build — with a conditional `UpdateItem` on the value just read, **never lowering it**; a
  lost race re-reads (and re-checks the gate), up to three times.
- **`client_min_version` is a real gate (C).** `check_compatibility` sets
  `requires_client_upgrade`, and both `_check_and_update_version_auto` and
  `_check_version_strict` raise `VersionMismatchError(can_auto_update=False)` on it (they fell
  off the end before). The CLI's `_connect` turns it into an exit-1 message, so a too-old v0.15
  `upgrade` cannot downgrade the Lambdas (`check` and `version` pass `report_too_old=True` and
  print their report with the incompatibility instead; `check` still exits 1); `limits_cli._invoke_provisioner` exits 1 on it (and,
  for `apply`, on a failed auto-update's `StackOperationError`; `plan`/`diff` never
  auto-update, #648) instead of invoking an unchecked provisioner. `deploy` does no minimum check. `set_version_record(client_min_version=None)` — the
  new default, used by `_perform_lambda_update` and CLI `deploy` / `upgrade` — keeps the stored
  minimum via `if_not_exists`; only `_initialize_version_record` writes `"0.0.0"`.
- **Holes (documented, not fixable from v0.15):** the gate runs at write time only, so a v0.14
  CLI `deploy` / `upgrade --force` can put the v0.14 Lambdas back afterwards; a v0.14 `upgrade`
  reads the raised minimum as "not up to date", downgrades the Lambdas **and** resets the
  minimum to `0.0.0`; v0.14 clients ignore the minimum; the minimum (and the override gate's
  cached version) is checked only when a repository is opened; a refused CloudFormation update
  whose previous properties also carried `reset_after` ends in `UPDATE_ROLLBACK_FAILED`
  (`upgrade`, then `continue-update-rollback`, or skip the resource). Option B (hide the config from v0.14 readers) shipped in #640 — see Hidden config above.

### Multi-resource acquire (#675, ADR-148)

`acquire(entity_id, resource, consume, also={"budget": {...}})` debits the primary resource and
every resource in `also` for one entity and yields **one** lease — **all or none**: any
rejection, disable or backend error refunds every debit the acquire wrote before it propagates.
Each resource resolves its own limits, `disabled`, cascade policy, shards and quota grants
exactly as a single-resource acquire. `RepositoryProtocol` is unchanged; no new bucket writer,
no schema change. ADR-148 is **Accepted** (2026-10-26); the design's decisions D1–D8 were
**ratified as built** on 2026-10-26 (see `docs/plans/2026-10-09-multi-resource-acquire-design.md`).

- **Boundary** (`RateLimiter._acquire_parts`, before any I/O): `validate_resource` on every
  name; the primary in `also`, more than `MAX_ACQUIRE_RESOURCES = 16` resources, or `limits=`
  with a non-empty `also` (D8) is a `ValidationError`. An empty `also` takes today's path. So is
  a negative amount in `consume` or any `also` entry, on every acquire, single-resource included:
  it is an `ADD +x` whose `tk >= -x` condition always holds, so it minted tokens (review M1;
  returning capacity is `release()`).
- **Fast path** (`_acquire_resources`): `_rejection_precheck` for **every** resource before
  any write (a known-short one raises with 0 calls), then `_try_speculative_acquire` for all
  of them through one `asyncio.gather` with the `_attempt` wrapper (D4), its `prechecked=`
  argument carrying the cache answer. Wins are kept (D3); `None` outcomes, with their shard
  hints, go to the slow path.
- **Slow path** (`_slow_acquire_resources`): every part planned by `_do_acquire` concurrently,
  then **one** merged `Lease._commit_initial()` — one `TransactWriteItems` with every part's
  ADR-145 donor debits. `QuotaMoveLostError` re-plans every part once, then once more with
  `disable_moves=True` (as `_slow_acquire`); a plan over `_MAX_TRANSACT_ITEMS` (bucket items + one per donor shard,
  `_transaction_items`) is re-planned without moves (D6). When a part is rejected, the other
  parts' planned moves are committed with nothing consumed (`_commit_rejected_moves`, ADR-145
  I5) — the combined error is built **before** that, since the commit zeroes `consumed`.
- **Errors** (`_combined_error`): `ResourceDisabled` > `RateLimitExceeded` > anything else.
  A rejection carries every rejected resource's statuses plus the passed statuses of the
  resources admitted meanwhile (`_admitted_statuses`: the `ALL_NEW` image or the planned
  state) — evaluated resources only (D5).
  When the fast path ends in a 429, the landed parts are refunded first, then each part left
  for the slow path is checked for `ResourceDisabled` (`_find_disabled`) — its own level and,
  when it cascades on that resource, its parent's — so a 403 outranks the 429 even for a
  resource with no bucket yet. Paid only on that path: up to one uncached `resolve_access`
  (≤ 1.5 RCU) per slow part, plus the META read and the parent's `resolve_access` for a
  cascading one. A failed read keeps the 429. A cancelled acquire refunds every part that had
  landed.
  A local rejection (ADR-147) answers from the first resource the cache knows is short, before
  any other resource is read, so for up to `rejection_cache_ttl` a disabled resource later in
  the request can be reported as a 429 instead of `ResourceDisabled`. It never admits; the 403
  appears once the cached state expires.
- **Refunds** (`_refund`): the landed fast-path leases merged into one and rolled back.
- **Lease** (D2): `lease.adjust/consume/release/consumed`, and `lease.bypassed` / `overdrawn`
  (ADR-151, review D10), are scoped to the primary resource (`Lease._bind_resources`,
  `_primary`); a lease never bound keeps the old all-entries meaning.
  `lease.resource(name)` → `LeaseResource` (`SyncLeaseResource`, not exported) with the same
  methods and properties per resource; `ValidationError` for a name not in the lease, a no-op handle on the
  degraded lease. `lease.resources` lists them, primary first. The #455 warning names the
  handle's resource (`_unknown_keys_by_resource`).
- **Independent writes are concurrent** (D7, applies to every lease): `_commit_adjustments`
  and `_rollback` send each item as its own `write_credit(...)` through one gather
  (`Lease._write_credits_independently`), tracking which landed — #682 needs *which*, not the order.
- **Sync twin:** `SyncRateLimiter` and `SyncLease` gather too; the generator injects a
  `_run_in_executor` into both (`_ORCHESTRATOR_REPOSITORY_ATTR`) that delegates to
  `zae_limiter._parallel.run_parallel` (hand-written). It honours the repository's
  `parallel_mode`, but in threadpool mode runs on its **own** pool (`ORCHESTRATION_WORKERS`),
  never the repository's two workers — a part's own cascade gather would otherwise wait on a
  worker its caller holds — and runs a nested gather in place.
- **Write-on-enter:** a fast-path debit can be visible for up to two round trips before its
  refund — under-admission only, the same accepted cost as the cascade fast rejection.

Tests: `tests/unit/test_multi_resource_acquire.py` (sync twin generated), the mixed-lease
spends in `test_quota_conservation_fuzz.py`, `test_capacity.py::TestMultiResourceCapacity`.
CLI: none (runtime limiting). `check_availability` and Locust are unchanged.

### Combined Capacity Check (Issue #472)

`RateLimiter.check_availability(entity_id, resource, needed=None, limits=None) -> Availability`
is the **one** non-consuming read path. `available()` and `time_until_available()` are thin
wrappers over it (both keep their signatures, return types and the deprecated
`use_stored_limits`), so there is one implementation rather than three.

**Why a combined call, and why it is not "convenience".** The driving consumer is a UI that
displays "47 remaining · resets in 3m 12s", per limit. Calling the two methods separately is
two reads at two *instants*: tokens refill in between and each discovers the entity's shards
independently, so the pair can render "0 remaining · available now" or "47 remaining · 0s".
Everything on `Availability` is derived from one snapshot stamped `checked_at_ms`, so the
numbers cannot contradict each other.

`Availability` is a frozen dataclass carrying `entity_id`, `resource`, `checked_at_ms`, and
`statuses: list[LimitStatus]` — one per resolved limit, reusing the model
`RateLimitExceeded` already carries. `limits`, `available`, `needed`, `retry_after_seconds`
(max over statuses), `allowed`, `exceeded` and `deficit` are **derived** properties, plus
`status(limit_name)`. A `needed` key naming no resolved limit is ignored.

**`config_source` (#853)** is the `ConfigSource` level the limits were resolved from
(`"entity"`, `"entity_default"`, `"resource"`, `"system"`), taken from the same
`_resolve_limits` call as the numbers, so a dashboard's "set for this user" label cannot
disagree with them. Levels do not merge, so one value covers every status. It is `None` when
the caller passes `limits=`: the override wins outright (`_resolve_limits` returns
`"override"` without reading stored config), and no `ConfigSource` value is invented for it.
Defaults to `None`, so constructing `Availability` stays backward compatible. `ConfigSource` is
defined in `models.py` (re-exported by `config_cache`, where it was before) because
`models.py` is vendored into both Lambdas and may not import `config_cache`.

**Two bugs this fixed on main, which is most of its value:**
- `time_until_available()` issued one `get_bucket()` **per limit** against a single ADR-114
  composite item — a pure N+1.
- `get_bucket()` defaults to `shard_id=0`, so that wait estimate was computed from one
  shard's balance *and* one shard's share of the refill, while `available()` summed across
  shards (#466). On a 2-shard entity holding 40 tokens at 100/min the pair reported "40
  available" and "47.97s until 60" where the truth is ~12s.

**Sharding:** sums across every shard (GSI3), matching `available()` and
`get_resource_capacity()`, and computes the wait from the **summed** refill rate against the
same `available` it reports. Shares that floor to 0 fall back to the undivided rate, as
`BucketState.retry_refill_amount_milli` does. The reported `limit` is therefore the
**undivided** config, unlike the per-shard statuses in `RateLimitExceeded` (`Limit.per_shard()`,
#475). Known limitation inherited from #475: a single request above `capacity // shard_count`
is unadmittable on every shard, so `acquire()` can reject an amount this reports as available.

**Schedule-aware (#222 §7).** Everything reported is the value in force at `checked_at_ms`,
not the stored base. The ceiling comes from `effective_params`, so a `scale: 0.5` window reports
500 rather than 1000 — this covers *both* base-capacity sites, the `min(total, capacity)` clamp
and the missing-bucket branch, neither of which any `BucketState` conversion reaches because
both work from the config-resolved `Limit`. The wait walks forward across boundaries
(`schedule.retry_after_with_schedule`) instead of dividing by the rate that happens to apply
right now, and a limit with a `reset_schedule` reports the wait to its next edge — for a daily
quota, whose `refill_amount` is 0 by ADR-137, the only finite answer there is. A bucket that
crossed a reset edge and has not been written to since reports the balance the next `acquire()`
will restore (`RateLimiter._readable_balance`), decided **per shard** rather than per limit
name, so one stale shard cannot report the whole entity restored. Without that, the display
reads "0 remaining, resets at midnight tomorrow" while the very next `acquire()` restores the
quota immediately. A **session** quota (ADR-139) reports the wait to, and `resets_at_ms` of, the
**latest** live window end across shards — `max` is the conservative "whole quota back" instant
when shards are staggered — and `None` when no shard has a live window.

Non-consuming and write-free, and **not** a pre-flight gate for `acquire()`: check-then-acquire
is TOCTOU and costs an extra read, where `acquire()` answers the same question in 1 WCU (0 RCU +
1 WCU on a fast rejection too) via `RateLimitExceeded.retry_after_seconds`. It is for *display*.

**A just-created bucket is seen (#791).** Discovery is `Repository.get_bucket_shards(entity_id,
resource)`: a GSI3 KEYS_ONLY query scoped to the resource (`GSI3SK begins_with
BUCKET#{resource}#`), plus shard 0's key added to the `BatchGetItem` (deduplicated), read
**strongly consistent**. GSI3 is eventually consistent, so the entity-wide index scan it replaced
could miss the bucket an `acquire()` created milliseconds earlier and report full capacity (seen
on real AWS). Shares `Repository._read_shard_items` with `reset_bucket` / `top_up` (ADR-149), but
does **not** probe slots below shard 0's stored `shard_count` by key: shards are created lazily,
so a sharded entity usually has slots that do not exist yet, and every display read would pay a
second round trip and 1 RCU per absent slot. Residual: a just-created shard N>0 the index has not
listed is left out of the sum — under-reporting by that shard's balance, never more than the
entity holds. `get_bucket_shards` is an **optional** `RepositoryProtocol` member (the limiter uses
`getattr`); a backend without it is read through `get_buckets(entity_id)` filtered to the
resource, the pre-#791 discovery.

Cost: 1 GSI3 KEYS_ONLY query (scoped to the resource) + 1 strongly consistent `BatchGetItem` of
the resource's listed shards plus shard 0 (**1 RCU per shard**, shard 0 charged even when absent)
+ 1 config resolution, regardless of limit count. Before #791: the query spanned every resource
of the entity and the `BatchGetItem` read all of them eventually consistent (0.5 RCU each), with
no `BatchGetItem` at all when the index listed nothing. So a single-shard bucket costs +0.5 RCU;
a GSI3 miss costs +1 RCU and reports the real balance; an entity that never used the resource
pays +1 RCU for the absent shard 0 and reports full capacity; an entity with buckets on other
resources no longer reads them.

### Exception Design
- **An IAM denial is never admitted (#751).** `acquire()` raises `PermissionDenied` (a `RateLimiterUnavailable` subclass, so BLOCK handlers still catch it) whenever a botocore `ClientError` with code `AccessDeniedException` sits anywhere in the caught error's `__cause__` / `__context__` chain (`repository._access_denied_in`, which the limiter imports), **whatever `on_unavailable` says** — the check runs in the outer `except Exception` before the ALLOW branch, the only degradation site. ALLOW covers an outage, which heals; a missing permission does not, and the denied write is the one that would create the bucket, so before this every later call took the same path and was admitted unlimited, silently (50 of 50 against 2/day). On real AWS a denied single-item write and a denied item inside `TransactWriteItems` both arrive as `AccessDeniedException`, never `TransactionCanceledException` (the #750 red run). The message is AWS's own text, which names the action, plus `exceptions.IAM_DOCS_URL`. Breaking in v0.17.0. Out of scope: other permanent errors such as `ResourceNotFoundException`
- **Only an error raised inside the request counts (#891).** Python sets the error a caller is handling as the `__context__` of whatever is raised next, so an `acquire()` called from an `except` block that was handling an `AccessDeniedException` of the application's own (an S3 call, say) read that denial behind a throttle: `PermissionDenied` under ALLOW for a table whose IAM was fine, and the same for an overflow. `acquire()` and `lease.consume()` record the error being handled when they are called, every error behind it, and the `__context__` and traceback each had then (`repository._handled_errors`, `_Aside`), and hold them in a `ContextVar` for the admission only, never across the caller's block (`repository._callers_errors_set_aside`, `_OUTSIDE`); `_error_chain`, which `_access_denied_in` and `_overflow_in` walk (`repository._refusal_in` asks both), does not follow an implicit `__context__` that Python hung there only because the caller was handling it (`repository._hung_by_python`, `_own_context`). That is one of the caller's errors that was not raised since the request began (its traceback has no new entry, so the request cannot have been handling it), or, for the error the caller was handling as it called in only, was raised again through frames the error at hand never came out of (another waiter of the same failed task raised it meanwhile). Any other of the caller's errors raised again at all is read as the request's: a helper called from the handler raises in frames of its own, and `Future.result()` starts the traceback again for each waiter, so there the frames prove nothing. It covers the error the caller was handling as it called in and, in a task the request started, the one being handled behind the event loop (a loop started inside an `except` block, with `acquire()` called from another handler inside it), when the error handled inside the loop chains to it. Every other link is the request's own. A `__cause__`, since only `raise ... from` sets one. A context that is an error of the caller's the request raised again and caught (for the one the caller was handling, in a frame the error at hand came out of too, `repository._raised_through`). And an error of the caller's that the request raises again is read with the context it came in with, since Python puts the caller's handled error in its place. So a backend that raises the denial it kept (`from` it, or wrapped without `from`), the error it built around that denial (raised again, or `from` it), or the very error the caller is handling wrapped without `from` (a failed task both await, or a raw denial it kept), is refused again when the caller retries inside the handler of the first refusal. Three earlier rules failed: one took any moved traceback for "raised again" and read the caller's own denial as the request's whenever another waiter of the same failed task raised it meanwhile; one read no traceback and set aside only the error the caller was handling, so it read the error behind the loop as the request's and admitted a refusal the backend raised again and wrapped; one asked every error of the caller's for a shared frame, and admitted the denial behind the caller's refusal when a cleanup failed in between or another waiter took it. They are held as objects only while the admission runs (`repository._SetAside`; `acquire()` empties its own record before it yields the lease, and yields a degraded lease outside its own `except` block, since a lease can outlive the caller's `except` block), so no `id()` can be reused meanwhile, and dropped when it ends, in every copy of its context too: a context copied during the admission (a connection opened then keeps one for its life, a task started then runs on) neither keeps the caller's error, its traceback and its frames' locals alive, nor sets anything aside for code that runs in it later. **Residuals.** Each but the last needs a backend that raises an error object it kept: the very error the caller is handling, raised again by the backend and wrapped without `from`, is still dropped, and admitted under ALLOW, when no frame is shared (a cleanup failed in between, or another waiter of the task took it meanwhile; #937); a stored error raised in an earlier call made from a handler came in with that caller's error as its context, and raised again it is read with it, so a stored throttle raised twice reads the unrelated denial the caller was handling the first time (`PermissionDenied`, fails closed; #933); a kept wrapper raised a third time, in a retry nested inside the second refusal's handler, has lost its denial to Python's own rewrite of its context and is admitted under ALLOW (#934); code in the request that raises the caller's error again, swallows it and then fails in that same frame has the failure read as the request's (fails closed); and an error a thread delivered (`asyncio.to_thread`), handled inside a loop that itself runs in an `except` block, does not chain to the error behind the loop, so a write the request gathers reads that one as its own (`PermissionDenied`, fails closed; #938). `raise_shards` and `bump_shard_count` do the same on entry when no request has (a backend or a tool calling them directly), and the sync twin generates the same code. With the boundary in place the walk reads `__context__` behind every error again, a `ClientError` of another code included, so a denial raised inside the request is found wherever it sits; the cause is read before the context. **The sync twin's pools keep an error's context:** a pooled future's `result()` and gevent's `joinall(raise_error=True)` raise the worker's error again on the caller's thread, and inside the caller's `except` block that replaced the error it was raised while handling with the caller's, so a denial or overflow held only as implicit `__context__` (a third-party client wrapper raising without `from`; nothing in the library does) was lost and ALLOW degraded. `_parallel.raise_as_raised` raises it with the context it had (`pooled_results` for the orchestration pool and `SyncRepository`'s own, `greenlet_results` for gevent); an error raised while handling nothing takes the caller's, as before. An error a task or `asyncio.gather` delivers is thrown into the coroutines awaiting it, and each one it passes through that is handling an error at that `await` puts its own in the error's context: `acquire()` and `lease.consume()` catch it in their own frame, before it reaches the caller's, and no gather in the library is awaited inside a handler; a caller awaiting `Repository.speculative_consume()` directly from an `except` block does lose it, where nothing decides an admission. Tests: `TestAPooledErrorKeepsItsContext` in `tests/unit/test_parallel_orchestration.py`, `TestTheCallersOwnErrorIsNotTheLimiters` in `tests/unit/test_limiter.py`, `TestOnlyARaisesOwnErrorsDecideIt` and `TestTheSyncTwinSetsTheCallersErrorsAside` in `tests/unit/test_shard_raise.py`
- **An overflow is never admitted either (ADR-154, #824).** A computed fill instant outside DynamoDB's exact integer range (`schedule.MAX_STORED_MILLI`) raises `fill_instant.FillInstantOverflowError` (a `ValueError`), and `acquire()` and `lease.consume()` raise it as `RateLimiterUnavailable` under **every** mode (`repository._overflow_in`, in the shared `_raise_unless_allowed`, beside the #751 check): it never heals, and ALLOW would admit without limit. Amounts are bounded before any I/O so a caller cannot reach it: `acquire()` (`consume` and every `also` entry), `lease.consume()`, `adjust()` and `release()` and their `LeaseResource` twins raise `ValidationError` for an amount above `MAX_TOKENS` (10**15) in magnitude (`lease.check_amounts`), and `adjust()` / `release()` also for a call that would take the lease's net adjustment of a limit (`consumed − _initial_consumed`, what the exit writes) past it (`Lease._apply_adjust`); exactly `MAX_TOKENS` is accepted
- **A log line never carries an error's text or a traceback (#893).** The entity id is routinely an API key and is never logged, and leaving it out of the format string is not enough: DynamoDB's messages quote the item, whose key is `{ns}/BUCKET#{entity_id}#{resource}#{shard}`, and both `exc_info=True` and an exception passed to `%s` / `%r` write that message. Every log line in `repository.py`, `lease.py` and `limiter.py` (reachable from `acquire()`, a lease's exit and `delete_entity`) says what failed with `write_errors.failure_codes(exc)`: the error's type and DynamoDB's codes (`ClientError ValidationException`, `ClientError TransactionCanceledException [ConditionalCheckFailed]`), or `type(exc).__name__`. Ten lines leaked before: eight logged a traceback (the soft debit, the bypass refund, the window fan-out and its write, the incomplete-delete audit, the credit ceiling check, the quota shard repair, the predecessor's bucket claim) and two formatted the exception (a rejected pass's quota move and stamp correction). `tests/unit/test_log_hygiene.py` reads the three modules and their sync twins and fails on `exc_info`, `logger.exception`, `traceback.format_exc()`, an `entity_id` / `parent_id` passed to a log call, or a handler's exception, named by the handler or read through `sys.exception()` / `traceback.format_exc()` (or a name bound from it inside the handler: assigned, unpacked, added to, looped over), reaching a log call other than through `type()`, `.__class__` or `failure_codes`. A guard, not a proof: it does not see an error kept and logged after its handler or passed through a helper, so a new log line is still reviewed against this rule. **Cost:** a failure's log line no longer shows where it was raised; the message names the operation, the resource and the shard. The aggregator's structured logger is out of scope: `entity_id` is one of its documented log fields (`docs/monitoring.md`, Entity Usage Analysis)
- `RateLimitExceeded` includes a status for **every limit declared in `consume`** — both the ones that were exceeded and the ones that passed. Limits the caller did not name (and the reserved `wcu`) never appear (Issue #455), on the fast path, the slow path, and the consumption-only retry path alike
- Each status reports the **effective per-shard, in-window** capacity and refill, not the undivided config (`Limit.per_shard(shard_count, now_ms)`, #475 / #222 §3.5) — see [Pre-Shard Buckets](#pre-shard-buckets-ghsa-76rv-2r9v-c5m6-v090)
- `retry_after_seconds` **walks schedule boundaries** rather than dividing by the rate in force now (`schedule.retry_after_with_schedule`, #222 §7). The flat estimate over-reports when a boundary raises the limit and under-reports when one lowers it, which is the headline use case: empty bucket, 500 needed, 1000/min now, a boundary in 10 s dropping to 500/min is **50 s**, not 30. A `reset_schedule` edge landing before the deficit clears **is** the answer — a quota has no drip at all under ADR-137, so "at midnight" is the only finite answer. Capped at eight windows, then the flat estimate (which still carries #530's reset branch). Wired at all **four** `LimitStatus` sites, not the three the plan named: `bucket.try_consume` covers the speculative fast rejection (`declared_statuses` / `would_refill_satisfy`) and slow-path admission (`_admit_limit`) at once, and `lease._build_retry_failure_statuses` and `RateLimiter.check_availability` convert individually
- `Limit.from_bucket_state()` reconstructs a **quota** as a quota: the `max(1, …)` rate floor and `reset_schedule` move together (a floored `refill_amount=1` beside a reset is what ADR-137 rejects), keyed on the stored shape `refill_amount_milli == 0 and reset_sched`. A corrupt item carrying a reset beside a positive rate keeps the floor and drops the tuple rather than raising from inside a rejection path
- `bucket.calculate_retry_after` and `BucketState.retry_refill_amount_milli` have **no production callers** since #222 §7; both remain as the definitions the walk is pinned against. The walk cannot call either — `bucket` imports `models` imports `schedule`, and `schedule` may import neither (that one-way dependency is what lets both Lambdas vendor it), so the arithmetic and the #475 floored-share rule are re-derived there and held identical by test
- **`as_dict()` shapes each limit by how it recovers (#545).** Every entry carries a `kind`, and the recovery fields follow it: `"rate"` keeps `refill_amount` / `refill_period_seconds`, `"quota"` **omits both** and carries `resets_at_ms` instead — the absolute epoch-ms instant the allowance returns. `_limit_shape` takes the `LimitStatus`, not the `Limit`: a **session** quota's instant is `LimitStatus.resets_at_ms`, the window end read off the bucket (ADR-139; never a past instant, `null` when no window is live); a **calendar** quota's `LimitStatus.resets_at_ms` is `None` and falls back to the next reset edge (`schedule.next_reset_edge`), `null` when no edge is inside the forward-scan horizon. Dropping that fallback silently nulls every calendar quota's `resets_at_ms`. A quota's `refill_amount` is 0 by ADR-137 and its `refill_period_seconds` is the inert `_QUOTA_REFILL_PERIOD_SECONDS`, so serializing them put "refills 0 tokens every 1 second" into 429 bodies — false about a limit that returns whole at a calendar instant, and acted on programmatically rather than merely squinted at. `kind` is on **both** shapes so no consumer infers a quota from `refill_amount == 0`, which is unsafe in both directions (a dripping limit's share can floor to zero, #475; #556 gives a scaled quota a phantom 1-milli drip). Derived from `Limit.is_quota`, the structural predicate. `as_dict()` reads the clock **once** for the whole body, so two quotas on one rejection cannot report edges scanned from different instants. An absolute instant rather than the cron string the CLI shows (`cli._format_limit`): an operator reading a terminal wants the recurrence, an HTTP client wants a timestamp it can schedule against without a cron parser — and being absolute it needs no companion `checked_at_ms`. `resets_at_ms: null` is genuinely rare since #574 — see below
- **The reset scan reaches the reset's own cycle (#574).** `schedule._reset_scan` takes the probe *step* from the finest constrained cron field and the *horizon* from the coarsest (`cycle_seconds`); conflating the two gave every reset a 7-day horizon, because every practical reset pattern pins the minute. Both forward surfaces were wrong past that: `next_reset_edge` returned `None` for a monthly `0 0 1 * *` for ~24 days out of every 30 (so `resets_at_ms` was `null` exactly where a client most needs it), and an **annual quota's `retry_after_seconds` was `0.0`** — "retry immediately" against a limit that could not admit anything for months, i.e. a hot retry loop driven by the 429 itself. The old reach on that surface was 56 days, the product of the 7-day cap and `retry_after_with_schedule`'s `max_windows = 8`; `max_windows` is **unchanged** and was never the fix, because a quota's rate is zero in every window and the zero-rate branch returns the edge on iteration *one* as soon as the scan can see it. The backwards twin `prev_reset_edge` is widened by the same change, which is what stops a bucket idle across a monthly edge from never resetting at all. Cost went **down**: skipping whole local days and hours that the date and hour fields rule out (`_unreachable_block`) bounds a search at (days in horizon) + 24 + 60 ≈ 450 probes, against the 10,080 a flat 7-day minute walk cost — an annual quota's rejection path measured 171,377 `matches` calls and 413 ms before, 222 calls and 1.8 ms after. Residual: a pattern that skips whole years (`0 0 29 2 *`) is still out of reach three years in four, and still reports `None`, which is the documented reading
- **A rejection from the consumption-only retry is reported from the item, not from memory (#633).** That retry runs because the rf lock was lost — the in-memory state is exactly what just proved stale — so `build_composite_retry` asks for `ReturnValuesOnConditionCheckFailure=ALL_OLD` and `lease._build_retry_failure_statuses` builds each declared status from the failed item's real `tk` and `rf` (`exceeded` = the condition that failed, `tk < consumed`; `retry_after_seconds` = `try_consume` on the real balance, floored at 1 ms for an exceeded status so it is never a literal `0.0`). From memory the deficit was always 0, so every such rejection quoted `retry_after_seconds = 0.0` — a hot retry loop driven by the 429. Free: the image rides on the failure response. Falls back to the in-memory statuses when no image matches what failed
- **A 429 can mean "contended, retry shortly" (#724).** When the slow path's commit (`_commit_initial`, or its consumption-only retry) runs out of `TransactionConflict` retries, it raises `RateLimitExceeded(..., contended=True)` (`lease._contention_rejection`) instead of letting the conflict reach `acquire()`'s generic handler, which admitted without limit under ALLOW and raised `RateLimiterUnavailable` under BLOCK. The transaction did not apply, so nothing was debited; one status per declared limit, none marked exceeded, each with `retry_after_seconds = 0.1` (`_CONTENTION_RETRY_AFTER_S`). `violations` may therefore be empty — the constructor accepts that only with `contended=True` — and `primary_violation` is then the declared limit with the longest wait. `as_dict()` carries `"contended"`. The same contended 429 answers a quota slot granted 0 because its ADR-145 move kept conflicting (see Pre-Shard Buckets). So does a conflict that outlasts the retries on the grant-size freeze (`_freeze_and_raise_shard_counts`) or elsewhere in quota planning. When the child's statuses already show a real violation, the ordinary 429 is raised instead (a real "no" outranks "busy"); otherwise the child's statuses are reported beside the parent's. The exception is a child slot granted 0 because its quota moves lost to conflicts: that is itself contention, so with a busy parent the 429 stays contended. The status list is never empty — a level with no limit named in `consume` reports every resolved limit — and each status is narrowed with `Limit.per_shard` like every other 429.
- Both `violations` (exceeded) and `passed` (ok) are available
- `retry_after_seconds` calculated from primary bottleneck

## Common Tasks

### Adding a New Limit Type
1. No code changes needed for any **dripping** shape - `Limit.custom()` covers it. A calendar allowance needs `Limit.quota(..., cron=...)` and a first-use-anchored one `Limit.quota(..., reset_after=timedelta(...))` (exactly one of the two; `refill_amount=0` without a reset is rejected by `__post_init__` under ADR-137); a cron-varied limit needs `.with_schedule()`
2. For convenience, add factory method to `Limit` class in `models.py`

### Modifying the Schema
1. Update key builders in `schema.py`
2. Update serialization in `repository.py`
3. Update CloudFormation template in `infra/cfn_template.yaml`
4. Be careful with backwards compatibility

### Adding New Exception Fields
1. Update `LimitStatus` in `models.py`
2. Update `RateLimitExceeded.as_dict()` in `exceptions.py`
3. Update tests in `test_limiter.py`

## Documentation

### Docs Framework

The project uses **MkDocs Material** for documentation. Configuration is in `mkdocs.yml`.

```bash
# Preview docs locally (--livereload required due to Click 8.3.x bug)
uv run mkdocs serve --livereload --dirty
```

Use **Mermaid** for all diagrams (MkDocs Material has built-in support).

### Planning Notes

Save planning notes under `docs/plans/`, named `<YYYY-MM-DD>-<topic>-design.md` for a design, `<YYYY-MM-DD>-<topic>-plan.md` for an implementation plan and `<YYYY-MM-DD>-<topic>-analysis.md` for research.

### Docs Structure

Documentation is organized by **audience** with 4 top-level sections:

```
docs/
├── index.md                 # Landing page
├── getting-started.md       # Installation, first deployment
│
├── guide/                   # User Guide (library users)
│   ├── basic-usage.md       # Rate limiting patterns, error handling
│   ├── hierarchical.md      # Parent/child entities, cascade mode
│   ├── llm-integration.md   # Token estimation and reconciliation
│   └── unavailability.md    # Error handling strategies
│
├── infra/                   # Operator Guide (ops/platform teams)
│   ├── deployment.md        # CLI deployment, declarative infrastructure
│   ├── production.md        # Security, multi-region, cost
│   ├── cloudformation.md    # Template customization
│   └── auditing.md          # Audit logging and compliance
├── operations/              # Troubleshooting runbooks
├── monitoring.md            # Dashboards, alerts, Logs Insights
├── performance.md           # Capacity planning, optimization
├── migrations.md            # Schema migrations
│
├── cli.md                   # Reference: CLI commands
├── api/                     # Reference: API documentation
│
└── contributing/            # Contributors (developers)
    ├── index.md             # Quick start, links to CLAUDE.md
    ├── development.md       # Environment setup, code quality
    ├── localstack.md        # Local AWS development (developer-only)
    ├── testing.md           # Test organization, pytest fixtures
    └── architecture.md      # DynamoDB schema, token bucket
```

**Key organization decisions:**
- **LocalStack is developer-only** - lives in `contributing/`, not `infra/`
- **User Guide** = how to use the library (rate limiting, hierarchies, LLM integration)
- **Operator Guide** = how to run in production (deployment, monitoring, performance)
- **Contributing** = how to develop the library (setup, testing, architecture)
- **CLAUDE.md remains the authoritative dev reference** - Contributing docs are lightweight entry points

## Important Invariants

1. **Write-on-enter**: `acquire()` writes initial consumption to DynamoDB before yielding the lease, making tokens immediately visible to concurrent callers. On exception, a compensating write restores the consumed tokens (see `.claude/rules/write-on-enter.md`). A multi-resource acquire (ADR-148) holds this at the end of the acquire, not at every instant: a fast-path debit refunded because another resource rejected is visible for up to two round trips (under-admission only)
2. **Bucket can go negative (adjust only)**: `lease.adjust()` never throws, allows debt. The initial admission path (`try_consume` + `_commit_initial`) is a gate that MUST NOT over-admit — do not use "bucket can go negative" to justify skipping admission checks
   - **`lease.consume()` is a request, not an adjustment (ADR-153, #822)**: each call is admitted through `acquire()`'s own path (`RateLimiter._admit_one`, handed to the lease as `Lease._admit`) and committed before it returns, so it can raise `RateLimitExceeded` (contended included), `ResourceDisabled` or, under BLOCK, `RateLimiterUnavailable` inside the block; under ALLOW an outage lets it through unwritten (`_raise_unless_allowed`). A landed call is a lease of its own kept in `Lease._consumes`: rolled back with the lease, marked committed when `_commit_adjustments()` starts (#682), reported in `consumed` / `overdrawn`. A call that took the slow path moved its item's `xi`; the earlier leases' exact returns follow it when that write read their pin (`Lease._follow_fill_pins`), or a later `release()` would be dropped. Only positive amounts of declared limits are requested; a rejection reports only the limits named in the call
   - **`consume` is the declared scope of a lease (Issue #455)**: only limits named in `acquire(consume=...)` are adjustable through `adjust()`/`release()`, or can be requested again through `consume()` (an admission of its own, above) and reported by `lease.consumed`, on both the fast and slow paths. The slow path still builds a `LeaseEntry` for every resolved limit because `_commit_initial()` needs them (`build_composite_create` writes only the states it is handed; `build_composite_normal` advances the shared `rf` and credits refill only to the limits it is handed), but those carry `_declared=False` and are write-only. An `acquire(limits=...)` override resolves only its own limits, so every other configured limit on an existing item is carried through the same rf-locked write (`RateLimiter._item_limit_carriers`, #744): elapsed window opened, pending reset or roll applied (`gc` stamped, ADR-145 I3/I4), refill credited, next boundary voted into `vu`. Without that the write advanced `rf` past a quota's reset edge and REMOVEd `vu`, losing the reset for a period. A carrier is the **configured** `Limit` — schedule, reset schedule and window length from the entity's resolved config (a dripping limit's schedule excepted: it keeps its item's, #841), read through the config cache only when an override pass writes an existing item carrying a limit the override does not name (0 RCU warm; one `BatchGetItem` on a miss, ≈1.5 RCU, up to 2 when no level is cached — on **every** such pass with `config_cache_ttl=0`; a rejected pass with no move writes nothing and reads nothing) — on the item's state, exactly as a pass without the override materialises an undeclared limit. Never the item's own schedule strings: a bucket a resource- or system-level change's fan-out missed (#823) keeps the old strings, and every override pass re-stamps `ttl`, so it would keep the old schedule for good (31 admitted in three days against a monthly 10). A limit config no longer has is not carried, as such a pass leaves it alone; it stays on the item until an entity-level change REMOVEs it or the bucket is swept, which never happens while the entity stays active. On a rejected pass (its only write an ADR-145 move, `_commit_rejected_moves`) a carrier opens no window: an ended one is opened by the next admitted pass, since it is decided by `ws + rsa`, not `rf`, and the carrier votes `vu <= now` so that pass is a slow one. A configured limit the item does not carry yet is not seeded by an override pass (it has no soft authority, quota plan or window read for it); the next pass without the override seeds it (#633). Meanwhile neither the fast path nor the consumption-only retry can debit it: a soft stamp admits only beside the limit's `cp` **and** `tk` on both (#771 for the retry, which re-plans once instead). A carrier that opens a session window fans it out like any rollover, (S − 1) × L WCU once per window. A key that names no declared limit (a typo, or the reserved `wcu`) is ignored with a `FutureWarning` (not `DeprecationWarning`, which Python hides by default outside `__main__` and so would never surface from application code) naming the keys and the declared limits; it becomes a `ValidationError` at v1.0.0. The `on_unavailable=ALLOW` no-op lease is constructed with `degraded=True` and is exempt — never infer degradation from `entries == []`
3. **Cascade is decided per (entity, resource)** (ADR-146): `create_entity(cascade=True)` sets the entity's default; a tri-state cascade policy on resource or entity config overrides it per resource (see [Per-resource cascade policy](#per-resource-cascade-policy-adr-146)). With no policy set anywhere, every resource follows the entity's flag, as before
4. **Stored limits are the default (v0.5.0+)**: Limits resolved from System/Resource/Entity config automatically. Pass `limits` parameter to override.
5. **Initial writes are atomic + optimistic lock on refill**: `_commit_initial` uses `transact_write` for cross-item atomicity. `build_composite_normal` locks on `last_refill_ms` (`ConditionExpression: #rf = :expected_rf`) to prevent stale refill overwrites. On lock failure, `build_composite_retry` skips refill and uses `tk >= consumed` condition to prevent over-admission. A fill instant is not locked on `rf`: it is pinned on the `fi`, parameters, `shard_count` and `xi` it read (ADR-155), and a lost pin on one the write debits re-plans once (`FillInstantLostError`), never the retry, which writes `tk`
6. **Adjustments and rollbacks use independent writes**: `_commit_adjustments()` and `_rollback()` use `write_each()` (1 WCU each) since they produce ADD operations that do not require cross-item atomicity. **A fill instant's return is exact** (`ADD b_{n}_fi -c·S·rp`, `build_fill_return`): it cannot lift a balance above capacity, so it needs no ceiling; a lost pin is re-sent from the failure's image, up to `_RETURN_ATTEMPTS` (4), and only then dropped (under-admission); one whose shard was raised since its debit is spread over that shard and the shards split from it, as one transaction when it reaches more than one, the exception to independent writes (#857, `Repository._return_after_raise`); a positive adjustment of one is the unbounded debit pair, never dropped while the item holds the limit (ADR-155), and skipped like any adjustment once the item or the limit is gone (#839). The rest of this entry is a `tk` credit, i.e. a quota or a pre-v0.18 item. **A credit trims itself (#721)**: every credit — rollback, release, negative adjust, speculative compensation — goes through `lease.write_credit`, conditioned per credited limit on landing at or below `BucketState.ceiling_milli` — and, because that ceiling is computed from the lease's possibly stale state, on the stored `cp` / `gc` / schedule strings and the item's `shard_count` / `vu` it was computed from (the lease's `CreditImage` of **the state the ceiling was computed from**: the item as read, the create's `Put`, or the rf-locked write's own stamps — after the consumption-only retry still the read, since the ceiling is the read's; a pin from a newer image matched while the ceiling was stale, and a refund landed 60 on a share of 50); when it would not, or a pin moved (a reset edge or a refill to capacity landed after the debit), it is re-issued with `SET vu = 0` in the same write. A separate trim write one round trip later let another process's fast path spend the excess first (a daily quota of 10 admitted 15). Usual credit 1 WCU; an overflowing one 1 failed write + 1 write. **A quota credit stays in its debit's period**: both writes require the calendar quota's `rf` to be before the next reset edge after the one the lease saw and its operator reset count `b_{n}_rn` to be unchanged (an operator reset, ADR-149, starts a period without crossing an edge), or the session quota's `b_{n}_ws` / `b_{n}_wa` to be unchanged; when they are not, the quota credit is **dropped** (debug log) — a refund of yesterday's debit landing in today's allowance was spent twice. The period comes from the newest view of the item (`LeaseEntry._period_image`): the retry's `ALL_NEW` for a single-item retry, otherwise the read's — a multi-item retry (a cascade) or a backend whose `transact_write` returns `None`; the read's view can only drop a credit, never land it in the wrong period. When the guarded trimmed write fails, the rest of the adjustment is written alone and then each quota credit on its own guard, so only the quotas whose period moved lose their credit. **A lease that read nothing of its limits still knows the item (#862).** An acquire that seeds every user limit on an item (#633: `set_limits()` replaced the entity's limits with differently named ones) reads only `wcu` off it, and a create that loses its `Put` race reads nothing. Both left the lease with no image and no return `xi`, so every rollback, `release()` and negative `adjust()` was dropped without a word (600 held where 1000 was right; a lost create, 497 where 499). The rf-locked write now records the `xi` it stamps whenever it writes a fill instant, a seed's included, and `_fill_returns` takes the item's `xi` from any entry that knows it, not only the first; `lease._written_image` builds the image from the `wcu` carrier's item-level facts (generation, schedule strings, `vu`) and the shard count the seeds were sized at (`lease._carrier_image`); a lost create takes the winner's item, as its `Put`'s `ALL_OLD` returned it, as its image and period view (`lease._adopt_winner`), but only when that item agrees with the planned one on the shard count, the schedule strings and each planned limit's `cp` and `gc`: the ceiling was computed from the planned item, and pins from another would hold while it is wrong. **Residuals (under-admission):** a winner created from other limits or at another count still drops a calendar quota's refund (a session quota's is written trimmed, with `vu = 0`, under its window pins); a seeds' shard count the item does not hold fails the credit's pin and costs the trimmed write. Tests: `TestARefundAfterSeedingEveryLimit` in `tests/unit/test_limiter.py`, `test_a_quota_create_that_lost_its_race_is_refunded` in `tests/unit/test_shard_generation.py`. **Residual (session window fan-out):** a rollover fan-out that moves `ws` between the read and the rf-locked write leaves the lease's image at the window it charged; a refund in that window is then dropped as if the window had rolled — one refund lost, the safe direction. **Every credit is pinned on its bucket's generation (ADR-157, #858)**: the generation the lease's state was read at (`CreditCeiling.generation`; a create's, the one its `Put` stamped), in the first write, the trimmed one and a bypassed lease's `tc`-only one, and likewise a fill instant's return; a refund that finds another generation is dropped like one whose item is gone (the item replaced the debit's bucket), except a return on shard 0 that follows a collapse of its own bucket (`collapsed_from`). **Every adjust requires `attribute_exists(PK)`**: an `ADD` onto a swept or deleted item created a stub that rejected the entity forever; a failed condition on a write with no other term means the item is gone, and the adjustment is skipped (debug log). **Known residual:** a resource- or system-level change that lowers a schedule's ceiling reaches the bucket through its fan-out (#823); on a bucket that fan-out missed, a refund's pins all match and it can land above the config ceiling. The next slow pass clamps it; until then the fast path can spend it, as it can any balance on such a bucket. **The same gap for a reset schedule:** a calendar quota's guard edge comes from the cron the lease held, and pins the item's `rsched` / `sched_tz` / `b_{n}_rsched`, so an entity-level change (fanned out) drops the credit; a resource- or system-level reset-schedule change leaves the item's strings alone, so the period guard follows the lease's cron — a reset under the new cron before the old edge lets the old period's refund land (closing it needs a period marker on the item). **Every reset-schedule change on the item drops in-flight quota refunds**, including one that moves the reset later and leaves the debit's period open: bounded to one refund per open lease per change, the safe direction. Because they are independent, an adjustment commit can fail part-way, so it marks the lease committed before its first write and a failure never triggers `_rollback()` (#682): the caller's code has finished, the work happened, and rolling back refunded the initial consumption on top of an adjustment that had already landed
7. **Transaction item limit**: DynamoDB `TransactWriteItems` supports max 100 items per transaction. Cascade operations with many buckets (entity + parent, multiple resources x limits) must stay within this limit
8. **Speculative writes are pre-committed**: When the speculative path succeeds, `_commit_initial()` is a no-op because the UpdateItem already persisted the consumption. Rollback compensates with `build_composite_adjust` + `write_each` (a fill instant with `build_fill_return`)
9. **Entity metadata cache has no expiry; the item overrules it**: `Repository._entity_cache` stores `{entity_id: (cascade, parent_id, shard_counts)}` where `shard_counts` is `dict[str, int]` mapping resource to shard_count. META `cascade` is set once at `create_entity()`; `parent_id` changes only through `set_parent()` (ADR-150, #677), which bumps the entity's parent generation `pgen` and restamps its buckets. A process whose cache predates a move learns it from the child's returned item on its next warm-path call (refunding the cached parent and debiting the item's), never from a cache TTL. Every writer of a bucket's `parent_id` carries the `pgen` it read and must not lower the stored one, so a writer that read META before a move can lose but never undo it. A bucket create (the client's, and the aggregator's shard clone) is one transaction with a `ConditionCheck` on the owner's META, `pgen` and `pinc` equal to what it read, so a move cannot land between the read and the create: the client re-reads META strongly consistently and retries once; the aggregator skips the clone and leaves it to the client. This needs `dynamodb:ConditionCheckItem` (v0.17.0, breaking for custom IAM). `pgen` starts at the creation instant (epoch ms), and META also carries an **incarnation** `pinc` (a random token from `create_entity`, its `created_at` for an entity created before v0.17 (`-` only if that is missing too; `schema.entity_incarnation`)) that every owner stamp copies: a generation compares only within one incarnation, so a bucket a deleted predecessor left behind never outranks the recreated entity whatever the clocks said. Writers that read META strongly consistently (fan-outs) overwrite another incarnation's stamp; the slow path, whose read may be a stale predecessor's, overwrites only its own and claims a leftover after one consistent read. A trimming `vu = 0` on one shard of a sharded bucket sends the slow path to that same shard. A move counts only buckets it actually stamped. A stamp of the same incarnation and a lower generation than the newest this process has seen (`Repository._owner_stamp_cache`, a side cache shared with every `namespace()` scope) is older: it neither moves the cached owner nor teaches `_cascade_cache`, so a move's fan-out in progress causes no refund churn. The same rule covers META reads: `get_entity`, `batch_get_entity_and_buckets` and `set_parent` write the cache only through `Repository._cache_owner_from_meta`, so an eventually consistent read of a pre-move replica cannot put the old parent back (it keeps the cached owner and records nothing; any other read becomes the newest stamp). shard_counts are updated when shard doubling occurs, and **go down only on a newer bucket generation `sgen` (ADR-157)**: an item or write-failure image carrying an older generation than the one cached is ignored, an equal one is `max`. Only shard 0's image changes the cached generation: a sibling carrying another one is not written and teaches nothing (`Repository._stale_sibling`, #858). Populated from speculative result (ALL_NEW) or slow path (entity META record)
10. **A sharded quota conserves its allowance (ADR-145).** Every change to how a quota's `tk` or `gc` is written must keep all eight; I8 is the one observable check, asserted by `tests/unit/test_quota_conservation_fuzz.py`, and every bucket writer is declared in `tests/unit/test_bucket_writer_registry.py`. Run the `design-validator` agent on any change to grant logic.
    - **I1** Within a period quota tokens only **move** between shards; they are created only by a reset or roll (one slot's `C // S`) or a grant for a slot no current sibling covers
    - **I2** Current-period grants cover **disjoint** slot classes, so `Σ 1/gc_i ≤ 1`
    - **I3** Only a reset, roll, create or seed writes `gc`, and only as the count that grant was sized at (plus the R5 freeze, which preserves an existing grant's size); the fast path never writes it
    - **I4** Every write that sets `gc` on an existing item is pinned on `shard_count <= gc` — on the normal path the pin is the **minimum** count any grant on that write was sized at (`:pinsc`), on the aggregator refill the item's count (`:gqpin`). The one exception is the R5/R6 grant-size **freeze** (`_build_quota_count_freeze`, aggregator `_quota_count_freeze`): it only ever writes `gc = if_not_exists(gc, :g)`, preserving a legacy grant's existing size rather than granting, and is conditioned on `shard_count < :new` instead
    - **I5** A move is atomic: donor debit and recipient credit in one transaction
    - **I6** Only a sibling whose grant belongs to the current period may donate or cover
    - **I7** A quota's ceiling is `C // gc`, never `C // shard_count`
    - **I8** Per period: `admitted + held + still-grantable = C` — apart from the two bounded residuals (one share, once) under Pre-Shard Buckets' **Known residuals** (a) and (d)
11. **A dripping limit admits within ADR-153's bound.** For every dripping limit outside the exclusions (soft and bypassed limits, ADR-151; `on_unavailable=ALLOW` and degraded leases; the reserved `wcu`, which is each partition's own budget), tokens debited (`acquire()`, `lease.consume()`, positive adjustments) minus tokens returned (release, negative adjustment, rollback) on one (entity, resource), summed over its shards, from the start of any window `w` to its last admission, is at most `C + R(w) + 2·r·s` plus what operator resets and top-ups grant in `w` (ADR-149), plus the debt positive adjustments leave on shards other than the one the last admission lands on (each shard is its own bucket, so that debt holds back only its shard; zero with one shard). `C` is the largest ceiling in force from `s` before the window's start to its start (a write stamped before a lowering boundary can land after it), `R(w)` the refill the configured schedule grants across `w`, `r` the largest rate in force across it, and `s` the largest gap between a writer's clock reading and the instant its write lands (skew plus flight; an admission's retries keep its stamp, so their time counts, while a debit re-stamps each retry). A bucket that idles to full admits one burst of at most `C`, not two (#808). Held by ADR-154 (the fast path's two writes), ADR-155 (every other writer takes one of three exact forms, pinned on what it was computed against) and ADR-156 (a raise conserves the total balance; a shard created beside others starts empty); proven in `docs/contributing/fill-instant-proofs.md` (Theorems 1 and 5) and checked by `tests/unit/test_admission_bound.py`. No version gate: it assumes every client and Lambda sharing the table runs v0.18.0+. Quotas keep I8 (invariant 10). A new writer of a fill instant must take one of ADR-155's forms and declare itself in `tests/unit/test_bucket_writer_registry.py`; run the `design-validator` agent on any change to one

## DynamoDB Pricing Reference

On-demand pricing (us-east-1, post-Nov 2023 50% reduction):
- Write Request Units: **$0.625/M** ($1.25/M for transactional writes)
- Read Request Units: **$0.125/M** ($0.25/M for transactional reads)

Non-cascade `acquire()` = 1 RCU + 1 WCU = $0.125 + $0.625 = **$0.75/M** (the project's advertised cost).

Speculative non-cascade `acquire()` (success) = 0 RCU + 1 WCU = **$0.625/M** (~17% savings).
Speculative fast rejection (exhausted) = 0 RCU + 1 WCU = **$0.625/M**: a failed conditional write consumes 1 WCU ([AWS](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/WorkingWithItems.html#WorkingWithItems.ConditionalWrites.ReturnConsumedCapacity), measured on DynamoDB 2026-10-06, #695). What is free is the returned `ALL_OLD` image (0 RCU).
Repeat rejection inside the rejection-cache TTL (ADR-147) = 0 RCU + 0 WCU = **$0/M**, no round trip: every shard's cached state already shows the request cannot fit.
Fill-instant fast path (ADR-154, #819): every side predicted = 0 RCU + 1 WCU, **unchanged**; each misprediction +1 WCU and +1 round trip, no RCU (the failed write applies nothing and drains no `wcu`); the first request per process on a shard it has not yet seen +1 WCU (today's write, refused on `xi`, returns the image; a shard this process created or wrote on the slow path is seen: the commit keeps the item it wrote, `lease._remember_fill_images`, #821); a request naming a soft dripping limit +1 WCU (its debit after admission); a hard request above a shard's share 0 RCU + 0 WCU from a trusted image. A failed fast-path write on an item storing fill instants never falls back to the 3-round-trip slow path.
`lease.consume()` (#822) = one more admission, **0 RCU + 1 WCU** when predicted, written when called and never again at exit; a positive `adjust()` of a fill instant = **+1 WCU** at exit, ADR-155's unbounded debit pair planned from the cached image, no read (+1 WCU per retry; a return or negative adjustment likewise 1 WCU). Both pinned by `tests/benchmark/test_capacity.py::TestFillInstantCapacity`.
Speculative fallback (refill helps) = 2.5 RCU + 2 WCU = $0.3125 + $1.25 = **$1.5625/M** (worse than normal): the failed write, the META and bucket read (1 RCU), the uncached disabled walk over up to 3 config items (1.5 RCU), and the write. Measured on moto for v0.16.0; the earlier figure left out the disabled walk. Only an item written before v0.18 (no `xi`) takes it: an item storing fill instants, which every bucket created since is (`wcu` included), has no "refill helps" route (the fill-instant line above).
Resource- or system-level limit change (ADR-153, #823), change-only, an admin path: one strongly consistent `GetItem` of the level before the config write, which the fan-outs are predicted from (#872; 1 RCU, paid whether or not anything changed: **+0.5 RCU** on `set_resource_defaults` and `delete_system_defaults`, which already read the level eventually consistent, **+1 RCU** on `set_system_defaults` and `delete_resource_defaults`, which did not read it; the entity-level `delete_limits`'s projected read is strongly consistent too, +0.5 RCU, and its delete of an item with no `GSI3PK` is a one-item transaction, 2 WCU where the `DeleteItem` was 1; a call that finds nothing to delete sends that transaction too), then, only when something changed, two discovery passes (GSI2 for a resource, which projects ALL; the namespace's GSI4 partition, KEYS_ONLY, for the system), one strongly consistent resolution per (entity, resource) bucket key (up to 4 config keys, up to 2 RCU), then per bucket the changed level decides a strongly consistent `GetItem` (1 RCU) and one `UpdateItem` (1 WCU), retried only when a write lands in between. O(buckets of the resource), or O(buckets of the namespace) for a system-level change. A bucket on entity config costs its resolution and nothing more. A provisioner apply pays the same per owed `sync` fan-out.
Shard raise (ADR-156, a bucket holding a dripping limit, from S to 2S shards) = S marker writes (1 WCU each, their `ALL_NEW` the read, 0 RCU) + one transaction of S `Update`s, S `Put`s and one owner `ConditionCheck` (2 WCU each) = **5S + 2 WCU**, at most five times per bucket (16 → 32: 82 WCU; the whole walk 1 → 32: 7 + 12 + 22 + 42 + 82 = 165 WCU, pinned by `tests/benchmark/test_capacity.py::TestFillInstantCapacity`); a raise that gives up adds up to S marker removals. Every write that moves a fill instant gains one condition term, no capacity.
Return after a raise (#857), a refund whose shard was split since its debit: the refused return (1 WCU, its `ALL_OLD` the read), then one `UpdateItem` when the refund fits on its own shard = **0 RCU + 2 WCU**; otherwise one strongly consistent `BatchGetItem` of the shards split from it (1 RCU each, at most 31) and one transaction with an `Update` per shard the refund reaches (2 WCU each): **1 RCU + 5 WCU** at two shards, **7 RCU + 17 WCU** at eight when it reaches them all. Paid once per such refund, more only when a plan is lost; a rollback with no raise in between stays 0 RCU + 1 WCU, and nothing changes on the fast path (`TestFillInstantCapacity::test_a_rollback_after_a_raise_follows_the_split`).
Generation check (ADR-157, #858): a condition term on writes already sent, so a warm acquire and a rollback stay **0 RCU + 1 WCU** each, on shard 0 and on a sibling (`TestFillInstantCapacity::test_an_admission_and_its_rollback_are_one_write_each`). A request whose sibling disagrees with the generation this process knows adds one strongly consistent projected `GetItem` of shard 0 (**+1 RCU**) and, when the two then agree, one more write on that shard. The same read is paid once per process and bucket before the first write to a sibling when no generation is known yet. A quota plan that grants a fresh share, or whose images and known generation disagree, reads every shard the index listed and every slot below the count strongly consistently by key (1 RCU per 4 KB of each, 1 RCU per slot that does not exist; #878), once per shard creation or seed: at most 32 RCU at `MAX_SHARD_COUNT`; a move is unchanged. A shard-count stamp, the grant-size freeze and the created-shard repair gain one condition term (#876), no capacity. A doubling whose write to shard 0 ends with its outcome unknown adds one strongly consistent `GetItem` of shard 0 (**+1 RCU**, #888), only then.
Collapse (ADR-157, #747, #859), a bucket from `S` shards to one (`S` ≤ 65) = 4 strongly consistent `GetItem`s (the gate, shard 0 before the close, for the flip and after it) + 2 strongly consistent `BatchGetItem`s of the `S − 1` siblings (the walk's read and the one showing every one closed, 1 RCU a shard each) + the stamp closing shard 0 (1 WCU) + one transaction of `S` items (a `ConditionCheck` on shard 0 and a fence per sibling, 2 WCU each) + the flip, a one-item transaction (2 WCU) + 2 GSI3 discovery `Query`s + per 16 shards drained a strongly consistent `GetItem` of shard 0, a `BatchGetItem` of the chunk and one transaction (a `ConditionCheck` on shard 0 and a `Delete` per shard) + 2 more `UpdateItem`s (the `client_min_version` ratchet and the write clearing shard 0's drain record) + 1 audit `Put` = **`4S + 4 + 2·⌈(S − 1) / 16⌉` WCU** (14 at 2 shards, 38 at 8, 136 at 32), **~`3S + 1 + ⌈(S − 1) / 16⌉` RCU + 2 Queries**, once, an admin path (`TestFillInstantCapacity`); it was `S + 3` WCU before #859, when a balance could be deleted without being moved. Each batch of 64 siblings after the first adds its `ConditionCheck` on shard 0 (2 WCU): about 8,500 WCU at 2048 shards. A client's fast path is unchanged; a request drawn to a closed shard pays the stale-sibling read of shard 0 (1 RCU) and, once the flip has landed, one more write. Discovery (`entity list-over-sharded`) is a table scan filtered to the namespace: every item is read, ~0.5 RCU per 4 KB.
Client shard create (`BUCKET_MISSING` on shard N, ADR-133, warm config cache) = 2.5 RCU + 5 WCU (1 failed conditional + disable-walk BatchGet 1.5 RCU + META/bucket BatchGet 1 RCU + a 2-item `TransactWriteItems`: the `Put` and the ADR-150 `ConditionCheck` on the owner's META, 2 WCU each) = $0.3125 + $3.125 = **$3.44/M**, paid **once per shard** (+1 WCU when a wcu bump precedes it); the previous broken fallback paid a create on every acquire that drew a missing shard. A **shard N>0** create also carries ADR-157's guard, a `ConditionCheck` on shard 0 (count above N, bucket generation as known, no live raise marker): **+2 WCU** (a 3-item transaction, 6 WCU; merged into the donor's `Update` when the donor is shard 0, so a quota create with a shard-0 donor stays at 6), once per shard, nothing on the hot path; an aggregator Path 2 clone pays the same. Creating shard 0 of a bucket holding a dripping limit, by a client that knows of no other shard (every bucket's first create, and a shard 0 swept by its TTL), adds the sibling check: **+0.5 RCU** and one round trip, +1 RCU when a sibling exists (ADR-156). Every bucket a slow pass creates, a shard or an entity's first bucket on a resource, is such a transaction: **4 WCU** where it used to be a single-item `PutItem` (1 WCU); an aggregator shard clone likewise (+2 WCU for the check on its transaction). A `ConditionCheck` bills as write capacity, 2 WCU like the `Put` (measured on DynamoDB 2026-10-21 with `ReturnConsumedCapacity`: `Put` alone in a transaction 2 WCU, `Put` + check 4 WCU whether the check reads a META item or asserts one absent, plain `PutItem` 1 WCU, 0 RCU in every case; a cancelled transaction returns no `ConsumedCapacity`). AWS bills a transaction [2 units per item](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/transaction-apis.html#transaction-capacity-handling). This includes an entity with no META (the check asserts it is absent) and every TTL recreation of a resource- or system-default bucket, which pays it again each time the bucket expires and is recreated.
Quota shard creation or seed on a sharded entity (ADR-145): adds the sibling read (1 GSI3 KEYS_ONLY Query + 1 `BatchGetItem`, one key per existing sibling); when a sibling covers the slot the donor's `Update` joins the write: a create is a **3-item transaction** (the `Put`, the ADR-150 owner check and the donor's `Update`), **6 WCU** instead of 4; a seed, which creates no bucket and so carries no owner check, is a **2-item transaction**, **4 WCU** instead of 1, once per shard, at most 31 per entity per period. No clamp writes. A quota shard N>0 create then reads shard 0's count once (**+1 RCU**, strongly consistent) to repair a create a doubling overtook, writing only when it did. The fast path is unchanged, 0 RCU + 1 WCU, and never reads or writes `gc` (`tests/benchmark/test_capacity.py::TestQuotaGrantCapacity`).
Soft limit (#467): an admission that drives a soft limit into debt is the ordinary success path, **0 RCU + 1 WCU**. Bypass (#311): a warm bypassed acquire is **0 RCU + 1 WCU** and leaves `tk` untouched; the first request per process after a bypass is set costs +1 WCU (refund), the first after it is cleared +1 failed WCU. A resource-/system-level soft change is O(buckets) restamps, only when soft-ness actually changed. A bypassed or soft bucket renews its stamp once per shard per `stamp_ttl` (ADR-151 decision 8): one failed fast-path write plus one slow pass, ≈ 2.5 RCU + 2 WCU — at the default 60 s ≈ +$0.016/M at 1 req/s, ≈ +0.15% at 100-1,000 req/s. A slow pass that rejects while a stamp disagrees with config adds **+1 WCU** once (the stamp correction); later rejections are fast again.
Session quota (ADR-139, ADR-140): an acquire inside a window costs exactly what any acquire does (fast path unchanged). A rollover adds **(S − 1) × L** WCU once per window (S = `shard_count`, L = window limits on the item; 0 at S = 1, 31 at `MAX_SHARD_COUNT` with one limit = ~$19/M rollovers). Creating shard N>0 of a windowed bucket adds **1 RCU** (strongly consistent projected `GetItem` of shard 0), once per shard, and once per parent shard on a cascade.
Reset / top-up (ADR-149), on a bucket with S shards = 1 RCU (strongly consistent META read) + the config read (one 4-key `BatchGetItem` — entity, entity `_default_`, resource, system — up to 2 RCU) + one GSI3 KEYS_ONLY Query + a strongly consistent `BatchGetItem` of every shard (S RCU), then **one transaction of S + 2 items** (each shard's `Update`, the operation record, the audit event) = **2S + 4 WCU**. A top-up that creates the bucket is a 4-item transaction (create, record, audit, ADR-150 owner check) = **8 WCU**, and its access read covers the system item too (+0.5 RCU) for the soft stamps. A call with an idempotency key adds 1 RCU to read its record; the first top-up per repository that raises a ceiling adds the 0.17.0 version-gate read (1 RCU). An admin path: nothing here touches `acquire()`'s fast path. Because of those records, `delete_entity` issues **one extra Query per resource the entity has a bucket on** (≥ 0.5 RCU each, charged even when empty), all at once, so one more round trip rather than R (`tests/benchmark/test_capacity.py`: 2 + R queries). Indexing the records in GSI3 would remove those reads but add 1 WCU to every reset and top-up; that trade-off is to be measured before 1.0.0.
Speculative cascade (both succeed, sequential) = 0 RCU + 2 WCU = **$1.25/M** (vs $1.75/M normal cascade).
Speculative cascade (both succeed, parallel, issue #318) = 0 RCU + 2 WCU = **$1.25/M** (same cost, lower latency).
Speculative cascade fallback (parent refill helps, a parent item written before v0.18) = 1 RCU + 3 WCU = **$2.00/M** (deferred compensation; the parent's META rides in its bucket read since #684, +0.5 RCU). Every cascade slow path pays the same +0.5 RCU (~$0.06/M) for the parent's META.
Speculative cascade fast rejection (parent exhausted) = 0 RCU + 3 WCU = **$1.875/M** (child consumed, failed parent write, compensation).
Multi-resource acquire (ADR-148), `search` cascading + `budget` per user, all admitted on the fast path = 0 RCU + 3 WCU = **$1.88/M** in **1** round trip (two acquires: the same WCU in 2). A cold-cache rejection adds a refund per landed debit (`budget` rejected: 3 + 2 = 5 WCU, $3.13/M); a rejection the cache already knows is $0. All on the slow path (first acquire) is one 5-item transaction (3 `Put`s plus an ADR-150 owner check for the user and one for the organisation) and 2 failed fast-path writes = 12 WCU; two acquires pay 15 (a 4-item and a 2-item transaction, 3 failed writes), because the user's owner check is shared and one fewer fast-path write fails (measured on moto 2026-10-21).

`resolve_disabled()` (ADR-125) is deliberately uncached and only runs on the slow path — never
on the speculative fast path — but when it does run it costs an extra up-to-3-key
`BatchGetItem` (entity(resource), entity(`_default_`), resource), and a second one for the
parent on a cascade slow path (`limiter.py` resolves child and parent independently).

## DynamoDB Access Patterns

All PK and GSI PK values are prefixed with `{ns}/` where `{ns}` is the opaque namespace ID (e.g., `a7x3kq`). The reserved namespace `_` is used for namespace registry records.

| Pattern | Query |
|---------|-------|
| Get entity | `PK={ns}/ENTITY#{id}, SK=#META` |
| Get bucket (single shard) | `PK={ns}/BUCKET#{id}#{resource}#{shard}, SK=#STATE` |
| Read shard 0's session-window starts (ADR-140, shard create) | `GetItem PK={ns}/BUCKET#{id}#{resource}#0, SK=#STATE`, `ProjectionExpression` = the `b_{n}_ws` attributes, `ConsistentRead=True` |
| Get buckets (all for entity) | GSI3: `GSI3PK={ns}/ENTITY#{id}` → BatchGetItem (GHSA-76rv) |
| Batch get buckets | `BatchGetItem` with `PK={ns}/BUCKET#{id}#{resource}#{shard}, SK=#STATE` pairs |
| Batch get configs | `BatchGetItem` with entity/resource/system config keys (issue #298) |
| Get children | GSI1: `GSI1PK={ns}/PARENT#{id}` |
| Resource capacity | GSI2: `GSI2PK={ns}/RESOURCE#{name}, SK begins_with BUCKET#` |
| List resources with defaults | `PK={ns}/SYSTEM#, SK=#RESOURCES` (single GetItem: 1 RCU, issue #233) |
| Get version | `PK={ns}/SYSTEM#, SK=#VERSION` |
| Get audit events | `PK={ns}/AUDIT#{entity_id}, SK begins_with #AUDIT#` |
| Get usage snapshots (by entity) | `PK={ns}/ENTITY#{id}, SK begins_with #USAGE#` |
| Get usage snapshots (by resource) | GSI2: `GSI2PK={ns}/RESOURCE#{name}, GSI2SK begins_with USAGE#` |
| Get system config (limits + on_unavailable) | `PK={ns}/SYSTEM#, SK=#CONFIG` |
| Get resource config (limits) | `PK={ns}/RESOURCE#{resource}, SK=#CONFIG` |
| Get entity config (limits) | `PK={ns}/ENTITY#{id}, SK=#CONFIG#{resource}` |
| List entities with custom limits | GSI3: `GSI3PK={ns}/ENTITY_CONFIG#{resource}` |
| Discover buckets for entity | GSI3: `GSI3PK={ns}/ENTITY#{id}` (KEYS_ONLY, GHSA-76rv) |
| Every shard of one (entity, resource) (`get_bucket_shards`, #791) | GSI3: `GSI3PK={ns}/ENTITY#{id}, GSI3SK begins_with BUCKET#{resource}#` → strongly consistent `BatchGetItem` of those keys plus shard 0's |
| List resources with entity configs | `PK={ns}/SYSTEM#, SK=#ENTITY_CONFIG_RESOURCES` (wide column, issue #288) |
| Namespace forward lookup | `PK=_/SYSTEM#, SK=#NAMESPACE#{name}` |
| Namespace reverse lookup | `PK=_/SYSTEM#, SK=#NSID#{id}` |
| List all items in namespace | GSI4: `GSI4PK={ns}` |
| Get provisioner state | `PK={ns}/SYSTEM#, SK=#PROVISIONER` |
| Provisioner pending fan-outs | `PK={ns}/SYSTEM#, SK begins_with #PROVISIONER#PENDING#` (strongly consistent `Query`) |
| Reset / top-up operation record (ADR-149) | `PK={ns}/BUCKET#{id}#{resource}#0, SK=#OP#{operation_id}` (shard 0's partition; `ttl` 3 days) |

**Optimized read patterns (issue #133):**
- `acquire()` uses `BatchGetItem` to fetch all buckets for entity + parent in a single round trip
- This reduces cascade scenarios from N sequential GetItem calls to 1 BatchGetItem call

**Speculative write pattern (issue #315, GHSA-76rv):**
- `speculative_consume()` targets `PK={ns}/BUCKET#{id}#{resource}#{shard}, SK=#STATE`
- Issues a conditional `UpdateItem` with `ADD -consumed` for all user limits + wcu, condition `attribute_exists(PK) AND tk >= consumed`
- Uses `ReturnValuesOnConditionCheckFailure=ALL_OLD` to return bucket state on failure without a separate read
- Uses `ReturnValues=ALL_NEW` on success to reconstruct `BucketState`, `cascade`, `parent_id`, and `shard_count` from the response
- Cascade, parent_id, and shard_count are denormalized into bucket items (via `build_composite_create`) to avoid entity metadata lookup
- On `wcu` exhaustion, doubles `shard_count` on the current shard and retries on a new shard
- Condition includes `attribute_not_exists(#disabled)` alongside the TTL guard (ADR-125), rejecting buckets stamped disabled without any config read
- Condition also includes `(attribute_not_exists(#vu) OR #vu > :vu_now)` (#222 §2.1). `vu` (valid-until, epoch ms) is the earliest instant at which any limit on the item changes effective params, precomputed by whoever last materialised `tk`; past it the fast path must not spend tokens that were minted under parameters no longer in force. Absent means "no schedule, never expires", so every unscheduled bucket — which is every bucket written before scheduling existed — passes unchanged. `:vu_now` is the **bound** `now_ms` (#430), the same instant the `ttl` stamp and the TTL guard use: the fast path still reads the clock exactly once and still evaluates no schedule and reads no config
- A failure tripping `vu` classifies as `SpeculativeFailureReason.SCHEDULE_BOUNDARY`, **ahead of `DISABLED`'s successor checks and every exhausted reason** — a closed window is not a rejection, and reading it as one would raise `RateLimitExceeded` against limits the new window may have just raised, or (worse) read as `WCU_EXHAUSTED` and double `shard_count` at every boundary. `DISABLED` still outranks it: no re-materialisation admits a disabled bucket. The limiter routes `SCHEDULE_BOUNDARY` to the slow path — the only place that re-materialises — never to a fast rejection and never to a shard retry, since every shard crosses the same boundary. A *probed* shard that reports it (the transient where shards re-materialise one at a time) is handed to the slow path exactly as a `BUCKET_MISSING` probe is. On the cascade path a boundary-expired **parent** refunds the child's speculative debit and falls back to the full slow path rather than the parent-only one, costing one extra compensating write per crossing
- **Except a `vu = 0` that can only trim** (`rejection_cache.vu_only_trims`): on an item with no schedule, reset, quota or session window, `vu = 0` is the stamp of a credit above the ceiling (#680) or of a limit change whose settings the param sync already wrote. The pass it forces only lowers balances, so the failure is classified as exhausted like any other: a request that cannot fit is rejected at once (1 failed write, as in v0.15.1), and only one refill would cover takes the slow pass that trims and clears the stamp. The rejection cache trusts such a state too. Before this every rejection on the stamped item paid the slow path (+2 reads) until something was admitted (pre-release review). A real timestamp, or any schedule, reset or window — a session-window fan-out also stamps `vu = 0`, and a roll raises the balance — still goes to the slow path
- **The slow path is the only client that writes `vu` (#222 §2.1).** `_commit_initial()` takes the minimum `next_boundary()` across **every** limit sharing the bucket item — including the ones the caller did not name in `consume`, since the same write materialises them and `vu` is one item-level attribute — and passes it to `build_composite_normal(vu=...)` / `build_composite_create(vu=...)`. `None` (the unscheduled majority) omits the attribute on a create and leaves an existing one untouched on an update — **except** when the group resolved no boundary at all, where it is `REMOVE`d (`clear_vu`): that group covers every limit sharing the item, so no boundary means nothing on the item is scheduled, and leaving the `vu = 0` the fan-out stamps on every call would fail the fast-path guard forever rather than once; `vu` is only ever `SET`, never `REMOVE`d in the same expression (#488). Each boundary is computed by the acquire path at the **same clock reading that drove `effective_params` for that entry's refill**, not at `_commit_initial()`'s own later reading: the two are a round trip apart, and a boundary crossed in between must land `vu` at or before `rf` so the next acquire re-materialises — deriving it from the commit instant would skip the boundary just crossed and leave the fast path spending pre-boundary tokens for a whole window
- **A bucket created by the slow path carries its schedules** (`sched` / `rsched` / `sched_tz` / `b_{name}_sched` / `b_{name}_rsched`, design §2.2, §3.6), and its balance starts at the *scheduled* per-shard share rather than the base ceiling. The aggregator reads the item and nothing else, so an item with `vu` but no `sched` would be refilled toward the base ceiling — the schedule silently unenforced until the next admin fan-out. All scheduled limits on one item must agree on a timezone (`sched_tz` is one attribute per item), the same rule `set_limits()` enforces at config-write time
- **An unscheduled limit is recorded as unscheduled, not left to inherit (#541).** A bucket item carries one hoisted `sched` / `rsched` pair plus the per-limit `b_{name}_*` overrides, and absence of an override means "inherit the item default" — which is what keeps a shared schedule down to one attribute. It cannot *also* mean "this limit has none", so every unscheduled limit on an item that carries a default is stamped with the reserved marker `schema.BUCKET_SCHED_NONE` (`"-"`, not a legal compact encoding: it carries no version marker, so the decoders reject it before the tokeniser, #515). Without it the contamination ran **both** ways on a mixed item — a `0.5x` rate limit took the quota's midnight reset (its balance hard-`SET` at the edge, its drip skipped that pass) and the quota took the rate limit's `0.5x` window (half its allowance, silently) — and it reached the aggregator's refill and shard clone, the slow path's `BucketState`, and every fast-path `RateLimitExceeded` status through `Limit.per_shard`. One encoder (`Repository._encode_one_tuple`) serves both writers, mirrored in `zae_limiter_provisioner/bucket_sync.py`; the readers are `Repository._deserialize_composite_bucket`, `processor._parse_bucket_record` and `processor.propagate_shard_count`. The reserved `wcu` limit never carries either tuple and so is never marked
- **A limit configured after its bucket item existed is seeded, per limit (#633).** The resource- and system-level fan-out (#823) writes no limit the item lacks, and the entity-level sync writes `cp`/`ra`/`rp` but never `tk`, so the new limit is simply absent from the item — and every write guarded on it (`tk >= c` on a missing attribute is false) failed forever, with `retry_after_seconds = 0.0`. `_do_acquire` therefore decides newness **per limit**: `_is_new` stays the item-level create flag (whole-item `Put`), and a limit missing from an item that exists — "exists" read off every limit on it, `wcu` and no-longer-configured ones included — is flagged `_seed` and **SET in full on the same rf-locked write** by `build_composite_normal(seeds=...)`: `tk` at its per-shard, schedule-effective starting share less this acquire's consumption, `tc`, `cp`/`ra`/`rp`, and **explicit** `b_{n}_sched`/`b_{n}_rsched` (compact or `BUCKET_SCHED_NONE`, so the item default cannot leak onto it, #541). The per-limit attributes come from `Repository._limit_item_attrs`, shared with `build_composite_create`. Each seed is guarded by `attribute_not_exists(b_{n}_cp) OR attribute_not_exists(b_{n}_tk)`; the `rf` lock serialises seeders, the guard covers two landing in one millisecond (when `rf` does not move). The lock value is the item's `rf`, never the seed's synthetic `now` — with the new limit resolved first, `group_entries[0]` used to be the seed and the lock never matched, so refill was never credited again. The consumption-only retry seeds too (`if_not_exists`), since the lock can be lost to a writer that does not seed (the aggregator) — but only a limit it **debits** (`c > 0`) and only an **unscheduled** one: the retry stamps no `vu`, so a quota, session window or schedule seeded there could be spent by the fast path past its first boundary, and seeding a limit it does not debit would write `cp` beside a stray old-client `tk = 0`, making a repairable item read as spent. Anything else waits for the next rf-locked pass (at most one extra rejection). A **quota** seed on a sharded entity is funded exactly like a created shard (ADR-145, [above](#pre-shard-buckets-ghsa-76rv-2r9v-c5m6-v090)): `plan_quota_shard` moves `min(C // S, donor tk)` off the current-period sibling whose grant covers the slot, or grants a fresh share when none does; the seed records `gc = S`, and the donor's `Update` rides in the same transaction as the seed's rf-locked write. That replaces #633's `reclaim_quota_seed` / `persist_seed` pair and the `C · (1/S′ − 1/S)` residual it documented (#642): a sibling granted at a lower count that has already spent into its grant still **covers** the slot through its `gc`, so the slot gets what that sibling holds — possibly 0 — instead of a second share. A rejected pass holding a move is committed with nothing consumed, and its rf-locked write also applies any pending reset and advances `rf`, which the old standalone persist could not (the 1300 case). **A doubling racing the seed** — the aggregator's proactive doubling lands between the read and the rf-locked write without moving `rf`, and its Path 2 clone of the pre-seed image lacks the quota — is closed by pinning every write that sets `gc` on an existing item on `attribute_not_exists(shard_count) OR shard_count <= :pinsc` (I4; the smallest count any grant on the write was sized at); a lost pin falls to the retry (which never seeds a quota), costing one rejection. Measured before the pin: 1500 admitted against 1000. The refill clamp does **not** protect a quota here: it never drips, and the fast path's pure `ADD` spends an oversized share before any materialising pass trims it. A **session** quota seed on a sharded entity joins shard 0's live window (one strongly consistent `get_shard_window_starts` read) or opens and fans out its own, exactly like a created shard N>0. `_deserialize_composite_bucket` ignores a `b_{n}_tk` with no `b_{n}_cp` (what the pre-fix slow path created for an undeclared new limit), so such an item reads as missing the limit and self-repairs on the next slow pass; an entity-level item an old client seeded `tk = 0` *with* `cp` cannot be told from a spent balance and is left alone (one period of under-admission). Cost: the seed rides the slow pass the failed fast-path condition already routes to — same reads, same one write (larger by ~60–150 B, so 1 WCU unless the item crosses 1 KB) — once per (bucket, new limit); afterwards the fast path is 0 RCU + 1 WCU again. A quota seed on a sharded entity adds 1 GSI3 Query + 1 `BatchGetItem` on each slow pass until the seed lands, and its write becomes a 2-item transaction when a sibling covers the slot; a session-quota seed on a sharded entity adds 1 strongly consistent `GetItem`. Known cost wart: the fast path misclassifies a missing limit as `APP_LIMIT_EXHAUSTED`, so on a sharded entity the first acquire after the change can burn a failed probe of another shard (1 WCU) before the slow pass
- **The slow path's `BucketState.sched` is the item's for a dripping limit, the resolved config's for a quota (#841).** `_deserialize_composite_bucket()` decodes both schedule tuples off the item. For a dripping limit (a fill instant, or a pre-v0.18 `tk` about to be converted to one) `_do_acquire()`, the `acquire(limits=...)` carriers, `_try_parent_only_acquire()` and the reset / top-up planner keep it, and carry it on the `Limit` too (`bucket.under_item_schedule`), so the refill, the ceiling, the `vu` vote, the `Limit.per_shard()` and `retry_after_seconds` of any rejection and the lease's statuses all follow the schedule the write is computed under. A fill instant is scaled by its schedule's refill amount and every other reader reads it under the item's schedule; a pass that adopted config's (cached before a change, or on a bucket the fan-out missed) wrote one read as full or as a debt of ~2.5e8 tokens. Since #823 every level's change fans out and rewrites the item's schedule, so the item is no longer the staler source. A quota's `tk` is an amount no schedule misreads: it still takes `limit.schedule` / `limit.reset_schedule` from config

**Entity metadata cache (issue #318, GHSA-76rv):**
- `Repository._entity_cache` stores `{entity_id: (cascade, parent_id, shard_counts)}` where `shard_counts` is `dict[str, int]` (resource → shard_count)
- Populated from speculative result (ALL_NEW on success) or slow path (entity META record)
- `shard_counts` updated when shard doubling occurs (wcu exhaustion triggers `shard_count *= 2`)
- Shard selection: `random.randrange(shard_count)` using the cached `shard_count`, re-picked on every call (not derived from the entity id)
- On cache hit with `cascade=True`, `speculative_consume()` issues child + parent speculative writes concurrently via `asyncio.gather` (async) or `self._run_in_executor` (sync, strategy controlled by `parallel_mode`)
- **The parent shards independently of the child (#474):** its shard is drawn from the **parent's own** cached `shard_count` (`select_shard(parent_id, resource)`), never hardcoded to 0 — that left the one partition every cascading child writes to as an unmitigated hot partition. Compensation and the parent-only fallback reuse `parent_result.shard_id` (the shard whose image the decision was made on), but the slow path is handed a parent shard only when it *needs that shard*: `BUCKET_MISSING` (create it where the fast path looked) or the brand-new shard a `wcu` doubling added. An **exhausted** parent shard is never handed over — every shard holds its own share and ADR-134 re-picks on every call, so `_do_acquire` re-drawing can admit where the drawn shard could not
- **Parent `wcu` exhaustion doubles the parent's count** via `_shard_after_wcu_exhaustion` (shared with the child path), but **only after** the `would_refill_satisfy` gate: doubling on the way to a `RateLimitExceeded` never creates or reads the shard it picks, and one doubling per rejection walks a parent sitting at its limit to `MAX_SHARD_COUNT`, shrinking every shard's share permanently. The shard a doubling adds skips the parent-only attempt (it cannot exist yet) and goes straight to the full slow path. The warm parallel path and the cold-cache sequential path share this handling (`_handle_nested_parent_failure`). The child's fast-path write has landed by then, so a raise or doubling that throws refunds the child before the error propagates (#865); since #868 that is an IAM denial or an overflow only, and any other failure is logged and leaves the request to the parent-only slow path on the shard it has. **A request carrying `acquire(limits=...)` never takes the parent-only slow path (#886):** it resolves the parent's stored config, so a limit only the override declares was not debited on the parent (the request admitted all the same), and a parent with no stored config failed the request with a `ValidationError`. The child is refunded and the full slow path plans child and parent from the override; `overridden` is a required keyword of `_try_speculative_acquire` and `_handle_nested_parent_failure`, so the redo of a lost slow-path commit (`_redo_lost_fill_instants`) passes it too. Cost, only for an override whose cascade parent's fast-path write failed with refill still able to help: about +4 WCU (the child's refund, and a 2-item transaction where the parent-only path sent one write) plus the child's read. **A refund of such a request's child returns a soft-stamped limit's debit too (#890):** an override that declares hard a limit config stamps soft enforces that balance, so the debit a refund left (a soft fill instant is debited after admission, and `_compensate_speculative` leaves it) was a second charge once the slow path debited the child again (917 against 957), or a charge for a rejected request (397 against 997). The repository names the soft limits whose debit it does not know to have landed (`SpeculativeResult.soft_debits_lost`: given up, failed, or skipped because the item no longer held the limit, #839; the write's image cannot say which were debited, so `Repository._debit_fill_pair` does), and this refund leaves those out whole, balance and `tc`, with or without an override: returned, a debit never made minted the request's tokens (997 to 1000). **Residual (#890, #864):** the other fast-path refunds (the parent's when the child's write failed, a parent a move replaced, a probed shard) still leave a soft debit and do not read `soft_debits_lost`; a refund with no override still takes a soft limit's `tc` back while leaving its debit, and writes a stray `tk` and `vu = 0` (#864); a soft debit whose reply was lost counts as not landed, so one that did land stays (under-admission by one request)
- A *successful* parent write grows the parent's cached `shard_count` but deliberately passes no `meta`: the parent write is the *child's* acquire, and the parent's own metadata is learned from its own acquires. The consequence is that a parent with no cache entry learns its count lazily, from the first failure image (`_speculative_consume_single`), rather than on success
- **Every bucket item carries its owner's `cascade` / `parent_id` (#684).** The slow path reads the parent's META in the same `BatchGetItem` as its bucket (+0.5 RCU on a cascade slow path, in both `_do_acquire` and `_try_parent_only_acquire`) and stamps the parent's item with the **parent's own** values; `LeaseEntry._stamp_owner` marks the entries whose stamps came from META, so a `wcu` carrier never supplies them. The rf-locked normal write re-stamps both (`build_composite_normal(owner=...)`, `#ocs` / `#opid`), which repairs items an older version stamped `cascade=False` / no `parent_id` for a parent a child created — those stopped a middle entity's own acquires from debiting its parent. An item that only ever takes the fast path keeps a wrong stamp until its next slow pass. The same read also fills the **parent's** entity-cache entry from its META (`batch_get_entity_and_buckets`), so the parent's cache can say it cascades while a child's lease is being built
- **A child's lease never reaches the grandparent (#686).** The cold-cache sequential parent write passes the parent's own shard (`select_shard(parent_id, resource)`), which routes to `_speculative_consume_single` and never cascades; without it the call ran its own cascade check on the parent's cache entry and debited the grandparent outside the lease — never reconciled, never refunded
- Reduces cascade latency from 2 sequential round trips to 1 parallel round trip (same WCU cost)
- First acquire for an entity always uses sequential path (populates cache); subsequent acquires use parallel path
- **Sync parallel modes:** `"auto"` (default: gevent if patched, serial if single-CPU, threadpool otherwise), `"gevent"` (greenlets, warns if unpatched), `"threadpool"` (lazy ThreadPoolExecutor, warns on single-CPU), `"serial"` (sequential). Explicit modes warn on suboptimal conditions. Resolved once at `SyncRepository.__init__`

**Aggregator refill write pattern (issue #317, GHSA-76rv):**
- `try_refill_bucket()` targets `PK={ns}/BUCKET#{id}#{resource}#{shard}, SK=#STATE`, and since #821 writes only a quota's reset or roll: a dripping limit, `wcu` included, is never refilled or trimmed (see Aggregator-Assisted Bucket Refill)
- Issues `UpdateItem` with `ADD #rt{i} :rd{i}` (`#rt{i}` → `b_{limit}_tk`, one pair per refilled or reset limit) `SET rf = :new_rf` and condition `rf = :expected_rf`. The attribute is always aliased, never written inline: an inline `b_rpm.v2_tk` parses as a nested path (#634)
- Uses effective per-shard limits: `capacity_milli // shard_count`, `refill_amount_milli // shard_count`
- Uses `ADD` for token deltas so it commutes with concurrent speculative writes (no read required)
- Optimistic lock on `rf` prevents double-refill with the client slow path or another aggregator invocation
- **`vu` is pinned in the same condition (#508).** The `rf` lock alone cannot see a `_sync_bucket_params` fan-out, which rewrites `cp`/`ra`/`rp`/`sched` on every shard and never touches `rf` — so a stream image captured before it passes the lock and refills toward the **old, larger** capacity. Since Task 13 the fan-out SETs `vu = 0` on every call, making `vu` the marker for "the operator changed something here": pinning it costs one condition term, covers every attribute that write touches (present and future), and forfeits none of the refill accrued since the last stamp the way bumping `rf` in the fan-out would. PR #506's `#sched` pin is kept, and still rides only with the `vu` re-stamp — it makes the *boundary* trustworthy, a different claim from "the item has not moved"
- On `ConditionalCheckFailedException`, the refill is silently skipped (another writer updated `rf` first)
- **Proactive sharding:** When the stored `wcu` balance, projected from `rf` to now (a `wcu` fill instant read exactly, and only beside 50 `wcu` writes a second timed on the stream's stamps, #848), is below 20% of capacity, raises a bucket holding a dripping limit (ADR-156, `raise_bucket_shards`) and doubles `shard_count` on shard 0 of a quota-only one via conditional write (`shard_count = :old`), never past `MAX_SHARD_COUNT`
- **Shard propagation (quota-only buckets):** On `MODIFY` records showing `shard_count` change on shard 0, propagates new count to shards 1..N via conditional writes (`shard_count < :new` — never `attribute_not_exists(shard_count)`, which would create a keyless stub for a shard that does not exist yet; the grant-size freeze uses the same condition), each also pinned on the generation of shard 0's `NewImage` (#876)

**DynamoDB writer table:**

Every writer that moves a fill instant, `xi` or the shard count also carries the raise guard `(attribute_not_exists(#rx) OR #rx <= :rxt)` (ADR-156, `schema.raise_guard`): today's speculative write, both fill-instant writes and the debit pair, the return, the re-expression, the normal path and its retry, a reset or top-up, the fill-instant param sync and the aggregator refill. The param sync on every shard, and a lease's writes that admit nothing on shard 0, pass a collapse's fence (`raise_guard(through_fence=True)`, ADR-157). The rows below leave it out.

Every write an acquire or its lease makes to an existing item also carries the generation pin `#sg = :sg` (`(attribute_not_exists(#sg) OR #sg = :sg)` for generation 0; ADR-157, #858, `schema.generation_pin`): both fill-instant writes, the debit pair, the re-expression, the return, the normal path and its retry, the bypassed slow path, the quota donor debit, every adjustment / rollback / compensation credit, and today's speculative write on a shard N>0. The rows below leave it out too. A write of a shard count to a sibling names its pin in its row (#876, #863).

| Writer | UpdateExpression | Condition | Touches `rf`? |
|--------|-----------------|-----------|---------------|
| Raise marker, per shard below the count (ADR-156, #821) | `SET rx = :deadline` (`ALL_NEW` is the raise's read); a raise that gives up `REMOVE rx` under `rx = :deadline` | `attribute_exists(PK) AND attribute_not_exists(drain_count) AND (attribute_not_exists(rx) OR rx <= :now)` (a collapse's fence never lapses, and a shard 0 with shards still to drain is refused, ADR-157) | No |
| Raise transaction (ADR-156): per existing shard an `Update`, per new shard a `Put`, one owner `ConditionCheck` | `Update`: `SET b_{n}_fi` (re-expressed and split; a `tk` one converted, `REMOVE b_{n}_tk`), `shard_count = 2S`, `xi`, `b_{q}_gc = if_not_exists(b_{q}_gc, :g)` per legacy quota, `REMOVE rx`; `Put`: the parent copied with the moved balances, `tc = 0`, a full `wcu`, no quota | `Update`: `rx = :deadline`, each `b_{n}_fi` (or `attribute_not_exists(b_{n}_fi) AND b_{n}_tk`) and `cp`/`ra`/`rp`/`b_{n}_sched`/`b_{n}_soft`, `xi`, `shard_count`, `disabled`/`bypass`/`cascade`/`parent_id`/`pgen`/`pinc`/`sched`/`sched_tz` as read; `Put`: `attribute_not_exists(PK)`; check: META `pgen`/`pinc` | No |
| Speculative consume | `ADD tk -consumed` | `attribute_exists(PK) AND tk >= consumed AND (attribute_not_exists(vu) OR vu > :now) AND attribute_not_exists(xi)` (#818: never on an item storing fill instants) | No |
| Fill-instant fast path (#819, ADR-154), per hard limit incl. `wcu`, one `UpdateItem` | not-full: `ADD b_{n}_fi :span`; full: `SET b_{n}_fi = :stamp + :span`; `ADD b_{n}_tc`; a quota on the item `ADD tk -c` as today; `SET ttl` | not-full `b_{n}_fi BETWEEN :stamp AND :upper`, full `b_{n}_fi < :stamp`; `b_{n}_cp/ra/rp`, `b_{n}_sched` (or absent), `xi`, `shard_count`, `sched`, `sched_tz` as read; each moved limit's `b_{n}_soft` absent or live (an expired one goes to the slow path); a soft limit left out pinned on its `b_{n}_soft` as read; exists, `ttl`, `attribute_not_exists(disabled)`, `attribute_not_exists(bypass)` + `vu` window (bypass shape: `bypass > :now`, `tc` and `wcu` only); a quota's `tk >= c` (soft waiver) | No |
| Fill-instant debit pair (#819, #820): a soft limit after admission, a positive lease adjustment (`debit_fill_instants`) | the pair with no upper bound, fresh stamp per attempt; `ADD b_{n}_tc` | the side, and the same pins; no guards. Never dropped for an adjustment while the item holds the limit (raises after 16), given up after 4 for a soft limit; skipped (debug log) when the item is gone or no longer holds the limit (#839) | No |
| Fill-instant re-expression (#820): a debit that finds a boundary since `xi` (`_reexpress_item`) | `SET b_{n}_fi` for every fill instant on the item, `SET xi = :now` | each `b_{n}_fi`, `b_{n}_cp/ra/rp` and `xi` as read | No |
| Fill-instant return (#819, ADR-155): compensation, rollback, release, negative adjust | `ADD b_{n}_fi -c·S·rp, b_{n}_tc -c` | `attribute_exists(b_{n}_fi)`, `b_{n}_cp/ra/rp`, `shard_count`, `xi` as the debit saw them; a lost pin is re-sent from the failure's image (4 attempts), then dropped | No |
| Fill-instant return after a raise (#857), over the debit's shard and the shards split from it: one `UpdateItem`, or one `TransactWriteItems` of `Update`s when it reaches several | `ADD b_{n}_fi -units` per shard (its part of the return); the debit's shard also `ADD b_{n}_tc -c`, the whole return; `wcu` on the debit's shard only; never `xi` | per shard, the row above's pins as this plan read them, plus `b_{n}_fi >= :zl{i}` per fill instant moved into room (the room must still be there); a lost plan is made again from a fresh read (8 attempts), then dropped; any other error is raised, never re-planned | No |
| Normal path, fill instants (#818, #820) | per dripping limit stored or converted as a fill instant, in the same write as the row below and in place of its `ADD tk`: a plain debit read as one is ADR-154's pair (`ADD b_{n}_fi :span` under `BETWEEN :stamp AND :upper`, or `SET = :stamp + :span` under `< :stamp`); otherwise `SET b_{n}_fi = :exact`, a conversion `REMOVE b_{n}_tk`; `ADD b_{n}_tc :c`; `SET xi = :t` | `b_{n}_fi = :read` (a conversion: `attribute_not_exists(b_{n}_fi) AND b_{n}_tk = :read`) `AND b_{n}_cp/ra/rp = :read`; `xi = :read` (or `attribute_not_exists(xi)`); `shard_count = :read` with a user limit on it. A lost pin re-plans (`FillInstantLostError`), never the retry | Same write |
| Normal path (initial) | `SET rf = :new_rf (+ vu) ADD tk -consumed` (`REMOVE vu` when nothing on the item is scheduled); on an `acquire(limits=...)` override pass every other configured limit on the item rides the same write as a consumption-0 carrier, its schedules from config (a dripping limit's from the item, #841) and its state from the item (refill, reset or roll, `gc`, `vu` vote; no window opened on a rejected pass; #744); `:new_rf = max(now, stored rf, applied ws)` (ADR-140, #635); `+ b_{n}_ws, b_{n}_rsa` when this pass opened a window, `+ b_{n}_rsa` when the config length changed; `+ b_{n}_wa = :ws` for every window limit on the write (#640); `+ b_{q}_gc = :gc` for every quota this pass reset or rolled (ADR-145 I3); `+ cascade = :ocs, parent_id = :opid` (or `REMOVE parent_id`) from the owner's META read this pass (#684), `+ pgen = :opg, pinc = :opi`, the owner's parent generation and incarnation read with them (ADR-150) | `rf = :expected_rf`; with the owner stamp `+ (attribute_not_exists(pinc) OR (pinc = :opi AND (attribute_not_exists(pgen) OR pgen <= :opg)))` and `ReturnValuesOnConditionCheckFailure=ALL_OLD` (ADR-150: same incarnation only, since this pass read META eventually consistently; a lost pin takes the retry, which stamps no owner — unless the image shows another `pinc`, when `Repository.restamp_owner_if_current` claims a predecessor's leftover for a current incarnation, 1 RCU, +up to 3 RCU when it claims, and the write is re-sent once; or the same `pinc` at a higher `pgen`, when the pass read META before a move and the acquire re-plans once from a strongly consistent read (`OwnerStampLostError`, +1 RCU, review P1: the retry debited the old parent and never the new one); with a `gc` stamp `+ (attribute_not_exists(shard_count) OR shard_count <= :pinsc)` (I4); when it SETs or REMOVEs `vu`, `+ vu = :evu` (or `attribute_not_exists(vu)`), the `vu` it read (#701: the rf lock cannot see a param-sync fan-out, which stamped `vu = 0` the write then erased). A second change landing during the forced pass itself re-stamps the same `0` and is not seen — two limit changes within one round trip; per limit whose refill delta is positive (a drip, a reset, a roll, a window opened), `+ b_{n}_tk <= :bk{i}`, the `tk` it read (`read_tokens=`, #730: a refund landing between the read and the write moves neither `rf` nor `vu`, and the raise would stack on it — 13 admitted against 10). A trim (delta <= 0) is not pinned. Any failure falls to the retry below | Yes (optimistic lock) |
| Normal path, seeding a limit missing from the item (#633) | `SET b_{n}_tk = :share − consumed, b_{n}_tc, cp/ra/rp, b_{n}_sched/rsched` (explicit, or `"-"`) `(+ sched_tz)` in the same write as the row above; `ws`/`rsa` ride its window argument | `+ (attribute_not_exists(b_{n}_cp) OR attribute_not_exists(b_{n}_tk))` per seed; a quota seed also stamps `b_{q}_gc = S` and `+ (attribute_not_exists(shard_count) OR shard_count <= :pinsc)` (ADR-145); its donor's debit rides in the same transaction | Same write |
| Normal path (retry) | `ADD tk -consumed`; a still-missing limit it debits and that carries no schedule or window: `SET tk = if_not_exists(tk, :share) − :c`, params `if_not_exists` (#633). `ReturnValuesOnConditionCheckFailure=ALL_OLD` | `tk >= consumed` (a seed: `attribute_not_exists(tk) OR tk >= :c`); per quota it debits whose pass applied a reset, roll or window open, the period guard (`period_guards=`, #743): calendar `rf >= :pe{i}` (the latest edge at or before the commit), session `b_{q}_wa = :pw{i}` (the window opened or rolled to); a soft quota's guard is waived like its floor — none for a trusted soft one, `(b_{q}_soft > :now OR …)` otherwise — so a soft quota is never rejected on its period (ADR-151, review D7). When the failure image shows the guard tripped, nobody has applied that period: the acquire re-plans **once** from a fresh read (`lease.PeriodNotAppliedError`, a `RateLimitExceeded`), and a second loss is a rejection with the quota marked exceeded and a non-zero wait — it never debits the previous period's balance (that left the reset pending, and the next pass granted a full allowance again: 15 against 10). A soft limit's stamp waives its balance only beside its `cp` and `tk`: `(tk >= :c OR (b_{n}_soft > :now AND attribute_exists(b_{n}_cp) AND attribute_exists(tk)))` (#771); a trusted soft limit, which has no balance condition, still needs `attribute_exists(b_{n}_cp) AND attribute_exists(tk)`, and a limit being seeded is never trusted soft (`lease._soft_trusted`). So every limit the retry debits without seeding it fails the write, soft or hard, when the item does not carry it — a limit the retry **cannot** seed (a quota, session window or schedule: it stamps no `vu`), any limit of a create `Put` that lost its race to a winner lacking it (a stale config, an aggregator clone of a pre-seed image), or one removed since the read — instead of being ADDed onto nothing (a soft one wrote `tk = -3000` with no `gc`, then seeded at the full share: 13 admitted against 10; a hard one was a 429 marking it exceeded). When a failure image lacks such a limit's `cp` or `tk` (or there is no image at all) and no enforced, declared limit the item carries is genuinely short (`lease._genuinely_short`, which then gives the ordinary 429), the acquire re-plans **once** from a fresh read (`lease.SeedNotAppliedError`, sharing the #743 redo), whose rf-locked write seeds it; a second loss is the contended 429 (#724: nothing written, none exceeded, 0.1 s), never a rejection on a soft limit's balance. Cost only then: the failed retry (1 WCU) + one more slow pass | No (skips refill) |
| Client shard create (ADR-133) | `Put` full item (`+ pgen, pinc` beside the owner's `cascade` / `parent_id`, ADR-150), a dripping limit as a fill instant, full only when no other shard exists (the known count is 1 and `sibling_shard_count` finds none), else empty at the siblings' count (ADR-156; a rejected pass still writes it, nothing consumed), `xi` (a quota: the ADR-145 move or fresh grant, `b_{q}_gc = shard_count`; with a donor, the debit below joins its transaction), `wcu` undivided and full, `sched`/`rsched`/`sched_tz`/`vu` when scheduled, `b_{n}_ws`/`b_{n}_rsa`/`b_{n}_wa = ws` for a session quota — shard N>0 first reads shard 0's `ws` (strongly consistent `GetItem`, 1 RCU) and joins a live window or opens its own (ADR-140) | `attribute_not_exists(PK)`; always in a transaction with a `ConditionCheck` on the owner's META, `pgen` / `pinc` equal to what the pass read, or `attribute_not_exists(PK)` when it read none (ADR-150, one per distinct owner); a cancelled check re-plans once from a strongly consistent META read | Sets `rf = max(now, ws)` |
| Quota donor debit, per donor shard (ADR-145), in the create's or seed's transaction | `ADD b_{q}_tk -x` per quota moving off it | `attribute_exists(PK) AND b_{q}_tk >= :x AND (b_{q}_gc = :gc OR (attribute_not_exists(b_{q}_gc) AND shard_count = :ql))` — `:ql` is the legacy donor's **stored** count, which differs from `:gc` when R7 inferred a smaller grant from its balance (`:gc` itself when not) — + the period guard (calendar `rf >= :edge`; session `b_{q}_wa = :wa`); the generation pin is the one the plan read the donor at (the aggregator's: shard 0's `NewImage`, #863) | No |
| Quota grant-size freeze, per lagging sibling (ADR-145 R5; aggregator Path 1 likewise) — every legacy quota the sibling carries, not only the planned ones | `SET shard_count = :new, b_{q}_gc = if_not_exists(b_{q}_gc, :g)` | `shard_count < :new` and the generation pin for the generation the sibling was read at (the aggregator: shard 0's `NewImage`); never sent to shard 0 by a plan (#877) | No |
| Created-shard repair (ADR-145, design §8 R7), after a quota shard N>0 create or Path 2 clone lands and shard 0's count (one consistent read) is higher | the same freeze, `:g` = the created count | `shard_count < :new` and the generation pin for shard 0's generation, from the same read (the aggregator: nothing when that shard 0 has left the record's generation) | No |
| Adjustment / rollback / speculative compensation (`lease.write_credit`) | `ADD tk +/-delta` | always `attribute_exists(PK)` (#721: a stub on a swept item rejected the entity forever; a failure there means gone, skipped); a quota credit also requires its period (`rf < :edge`, the next reset edge after the `rf` the lease saw, and `b_{n}_rn` unchanged; or `b_{n}_ws` / `b_{n}_wa` unchanged); a debit: nothing more; each credited limit: `#bt{i} <= :bm{i}` (`:bm = ceiling_milli − credit`; debt takes any credit that satisfies it) AND its stored `b_{n}_cp` / `b_{n}_gc` / `b_{n}_sched` / `b_{n}_rsched` (and a quota's top-up `b_{q}_tu`, ADR-149) unchanged, plus the item's `shard_count`, `vu`, `sched`, `rsched` and `sched_tz` as the lease last wrote or read them (each `= :value` or `attribute_not_exists`) (#721: the ceiling is from memory, and a limit change, re-grant, doubling, schedule change — including a window's capacity changed under the same cron, which keeps `vu` — or reset since may have lowered it). Pinned on `vu`, not `rf`: `rf` moves on every refill and stays put for a writer whose clock lags. A compensation reads its pin off a user limit in the debit's image, never `wcu` (which always reads `shard_count = 1`). Unknown image (no read, or a multi-item retry whose items the lease did not read): straight to the trimmed write. **`build_composite_adjust(ceilings=, trim=, pin=)`, `build_composite_normal(read_tokens=)` and `build_composite_retry(period_guards=)` are part of `RepositoryProtocol` from v0.17.0: a custom backend must accept these keywords** | No |
| Trimmed credit (#721, replaces #679's separate `vu = 0` write), only after the ceiling condition above failed | the same `ADD` plus `SET vu = :vuz` (`build_composite_adjust(trim=True)`), one write: the fast path cannot spend the excess, and the next slow pass clamps it and clears `vu`. When its quota period guard fails, the rest is re-issued the same way, then each quota credit on its own guard; only those whose period moved are dropped | `attribute_exists(PK)` + each quota credit's period guard | No |
| Window rollover fan-out, per (sibling shard, window limit) (ADR-140) | `SET b_{n}_ws = :new, b_{n}_rsa = :rsa, vu = :zero, b_{n}_wtc = if_not_exists(b_{n}_tc, :zero)` (never `wa`, never `tk`) | `attribute_exists(PK) AND (attribute_exists(b_{n}_wa) OR rf < :new) AND (attribute_not_exists(b_{n}_ws) OR b_{n}_ws <= :open_floor)`, `:open_floor = :new − rsa × 1000` (ADR-140, #640) | No |
| Aggregator refill: a quota's reset or roll only, never a dripping limit (#821); each positive reset or roll delta also pinned on the image's `tk`: `#rt{i} <= :rk{i}` / `#wtk{i} <= :wk{i}`, #730; a lost pin is skipped like a lost lock. A `vu` re-stamp past a fill instant's boundary since `xi` also `SET b_{n}_fi`, `xi` pinned on them as read | `ADD tk +reset SET rf = :new_rf`, `:new_rf = max(now, stored rf, ws in force)` (ADR-140), `+ b_{n}_wa = :ws` per window in force (#640), `+ b_{q}_gc = shard_count` per quota reset or rolled (ADR-145) | `rf = :expected_rf AND vu = :expected_vu` (#508) `AND b_{n}_ws = :expected_ws` per rolled window (ADR-140); with a `gc` stamp `AND (attribute_not_exists(shard_count) OR shard_count <= :gqpin)` | Yes (optimistic lock) |
| Aggregator proactive shard (a quota-only bucket; one holding a dripping limit takes the raise), and the client's `bump_shard_count` | `SET shard_count = :new` | `shard_count = :old AND attribute_not_exists(drain_count) AND (attribute_not_exists(rx) OR rx < :fence)`: never a shard 0 a collapse closed or has not finished draining (ADR-157, #859) | No |
| Aggregator shard propagation (quota-only buckets) | `SET shard_count = :new` (+ the grant-size freeze for a sibling carrying a quota) | `shard_count < :new` and the generation pin for the generation of shard 0's `NewImage` (#876); nothing is sent once the shard 0 read strongly consistently has left it | No |
| Aggregator Path 2 clone | `Put` cloned item, a quota's `tk` = the ADR-145 move or fresh grant, `b_{q}_gc = new_count`; always one `TransactWriteItems` with any donor's debit and a `ConditionCheck` on the owner's META (ADR-150) | `attribute_not_exists(PK)`; the check asserts the stream image's `pgen` / `pinc` (none when the image has none), and a clone it cancels is skipped, left to the client | Copies shard 0's |
| Client shard propagation (#439) | `SET shard_count = :new` | `shard_count < :new` and the generation pin for the generation shard 0 doubled in (its `ALL_NEW`, #876) | No |
| Limit-change sync, per shard (#468), per resource under `_default_` (#487), per bucket of a resource- or system-level change (#823: read first, only the limits the item carries); a shard storing fill instants also `SET b_{n}_fi` re-expressed and `xi = :now`, pinned on each `b_{n}_fi`, `b_{n}_cp/ra/rp` and `xi` as read (#820, `fill_sync`) | `SET cp/ra/rp, sched/rsched/sched_tz, per-limit sched/rsched (compact, or "-" for unscheduled), b_{n}_rsa for a session quota, vu = 0 (+ ttl) REMOVE stale (their b_{n}_fi included, #818), per-limit overrides that now match the item default, b_{n}_rsa for a limit without a window, b_{q}_fi for every quota (#818)` (never writes `ws`, ADR-139) | `attribute_exists(PK)`; the re-expression passes a collapse's fence on every shard (`raise_guard(through_fence=True)`, #859) | No |
| Disable / bypass stamp (ADR-125, #311) | `SET disabled = :true REMOVE bypass` / `SET bypass = :deadline REMOVE disabled` / `REMOVE disabled, bypass` (deadline = resolution time + `stamp_ttl × U(0.8, 1.0)`, ADR-151 decision 8) | `attribute_exists(PK)` | No |
| Speculative consume, bypass shape (#311) | `ADD tc +c, wcu_tk -1000, wcu_tc +1000` (no `tk`, no `vu` guard) | `attribute_exists(PK) AND bypass > :now AND wcu_tk >= 1000 AND ttl-guard AND attribute_not_exists(disabled)` (a stamp at or past its deadline: `SCHEDULE_BOUNDARY`, the slow path renews or removes it) | No |
| Bypass refund (#311), once per process per pair | `ADD tk +c` (`lease.write_credit(counter=False)`: no `tc`) | a self-trimming credit like every other (#721, review D6): `attribute_exists(PK)`, each limit's ceiling and pins from the debit's `ALL_NEW` image, a quota's period guard; an overflowing one is re-issued with `SET vu = 0` | No |
| Bypassed slow path (#311) | `ADD tc +c`, `SET bypass = :deadline` (`build_bypass_consume`: the renewal, from config read uncached) | `attribute_exists(PK) AND attribute_exists(bypass)` (any deadline) | No |
| Soft restamp, resource/system change (#467) | `SET b_{n}_soft = :deadline` / `REMOVE` (`_stamp_bucket_soft`) | `attribute_exists(PK)` | No |
| Speculative consume, enforce shape: stamp terms (ADR-151 decision 8) | unchanged `ADD` | per declared limit `(bypass > :now OR (b_{n}_soft > :now AND attribute_exists(b_{n}_cp) AND attribute_exists(b_{n}_tk)) OR tk >= c) AND (attribute_not_exists(b_{n}_soft) OR b_{n}_soft > :now)`; once `(attribute_not_exists(bypass) OR bypass > :now)` and `(bypass > :now OR attribute_not_exists(vu) OR vu > :now)`; `:now` is the bound `:vu_now`. An expired stamp fails the write: `SCHEDULE_BOUNDARY`, never a 429 | No |
| Normal path, stamps (ADR-151 decisions 4, 8) | `SET b_{n}_soft = :deadline` / `REMOVE` per limit whenever the pass read its limits uncached; `SET bypass = :deadline` (config bypass, no stamp: the request is enforced) / `REMOVE bypass` (config enforce, a stamp); each balance floor `(b_{n}_soft > :now OR tk >= floor)` | each stamp written pinned on its value as read (`attribute_not_exists` or `= :read`); a lost pin takes the retry, which renews or removes no stamp (a limit it seeds gets its soft stamp `if_not_exists`) and whose floor is `(b_{n}_soft > :now OR tk >= c)` | Same write |
| Stamp correction before a rejection (ADR-151 decisions 4, 8; review E1) | `SET bypass = :deadline` / `REMOVE bypass`, `SET b_{n}_soft = :deadline` / `REMOVE` per limit, nothing else (`build_stamp_fix`, via `Repository.fix_bucket_stamps`), only for stamps that disagree with the config the rejected pass read uncached: removed, set, or renewed once expired | `attribute_exists(PK)` and each stamp pinned on its value as read; a lost pin is a no-op; skipped when a rejected quota move commit carries the stamps, and for a shard N>0 read at another generation than the one known (#863) | No |
| Cascade / owner stamp fan-out, per bucket (ADR-146; a move, ADR-150; provisioner mirror) | `SET cascade = :c, parent_id = :p, pgen = :pg, pinc = :inc` (or `REMOVE parent_id`) | `attribute_exists(PK) AND (attribute_not_exists(pinc) OR pinc <> :inc OR attribute_not_exists(pgen) OR pgen <= :pg)`; a lost pin means a newer move of this incarnation stamped it: skipped, and not counted | No |
| Entity META move (`set_parent`, ADR-150; not a bucket) | `SET parent_id, GSI1PK, GSI1SK, pgen = if_not_exists(pgen, 0) + 1` (to no parent: `parent_id = NULL`, `REMOVE GSI1PK, GSI1SK`), `ALL_OLD` | `attribute_exists(PK)` | — |
| Reset / top-up, every shard in one transaction (ADR-149) | a fill instant (#820): `SET b_{n}_fi` to its reset (`t·ra`) or returned value, every other fill instant on the shard re-expressed, `SET xi`, pinned on each `b_{n}_fi`, `b_{n}_cp/ra/rp` and `xi` as read; `ADD b_{n}_tk :delta` per other limit, `SET rf = max(now, rf + 1, ws), vu = 0` (+ `gc`, `ws`/`rsa`, `wa`, `b_{q}_tu`, `ttl` on a default bucket; a calendar quota's reset also `ADD b_{q}_rn 1`) `REMOVE b_{q}_tu, b_{n}_wtc` | `rf = :read AND shard_count = :read`; the call's operation record (`SK = #OP#{id}`) and its audit event are `Put`s in the same transaction, the record under `attribute_not_exists(PK) OR (:ent <> :legacy AND ent <> :ent AND ent <> :legacy)` | Yes (optimistic lock) |
| Collapse close, shard 0 (ADR-157, #859) | `SET rx = COLLAPSE_FENCE` (`shard_lower.close_root`, a stamp, `ALL_NEW`) | `attribute_exists(PK)`, `shard_count` and `sgen` as read, no live raise marker (the collapse's own fence accepted, so a re-run resumes) | No |
| Collapse fences, 64 siblings per transaction (ADR-157, #859) | a `ConditionCheck` on shard 0, then per sibling of its generation or an earlier one `SET rx = COLLAPSE_FENCE` (`shard_lower.fence_batch`) | check: `shard_count` and `sgen` as read and `rx = COLLAPSE_FENCE`; fence: `attribute_exists(PK)`, the generation pin for the sibling's own generation, no live raise marker. A batch that met only a transaction conflict is re-sent (`_fence`, 8 times); a lost condition ends the attempt and the call reads shard 0 again (3 attempts) | No |
| Collapse flip, shard 0, a one-item transaction (ADR-157, #859) | `SET shard_count = 1, sgen = max(now, stored + 1), collapsed_from = :stored, drain_count = :count, xi = :t_flip`; every dripping limit's `b_{n}_fi` re-expressed at `t_flip` with what the closed shards of its generation hold or owe taken in (a `tk` one converted, `REMOVE tk`); `wcu` full; a calendar quota `SET tk = :share, gc = 1 ADD rn 1 REMOVE tu`, a session quota `SET ws = wa = :t_flip − rsa·1000 REMOVE wtc, tu`; `SET rf, vu = 0` when a quota is on the item; `REMOVE rx` | `rx = COLLAPSE_FENCE`, `shard_count`, `sgen`, `xi`, each `b_{n}_fi` (or `tk`) and `cp`/`ra`/`rp`/`sched` as read, `rf` (with a quota). A lost condition is re-read and re-planned alone (`_flip_closed`, 8 attempts); a shard 0 gone, open, or at another count or generation is sent nothing | Yes with a quota |
| Collapse drain, one transaction per 16 shards (ADR-157, #859, #874) | each shard a `Delete`; shard 0 a `ConditionCheck`, or, when a stray (a shard the flip did not take in) owes, ADR-155's unbounded debit pair stamped at now (`ADD b_{n}_fi :span` or `SET b_{n}_fi = :stamp + :span`), never `tc` | `Delete`: exists, `sgen` absent or `< :dg`, `rx = COLLAPSE_FENCE` (an unfenced stray: no live marker); a stray's also `xi`, `shard_count`, `sgen`, `sched`, `sched_tz`, each dripping limit's `b_{n}_fi` (or `tk` with `rf`) and `cp`/`ra`/`rp`/`sched` as read; shard 0: `shard_count = 1` and its generation, and with a debit `xi`, `sched`/`sched_tz`, each debited limit's `cp`/`ra`/`rp`/`sched` as read, the debit's side, no live raise marker. Only shard 0 refusing is retried from a fresh read (3); anything else leaves the chunk for the next pass | No |
| Collapse finish, shard 0 (ADR-157, #859) | `REMOVE drain_count` (a stamp) | `attribute_exists(PK) AND sgen = :g AND shard_count = :one`; a failed condition is a no-op | No |

**Expression tokens are positional (#634).** Every `#…` alias and `:…` placeholder in a bucket
write is built from a loop index, never from a limit name, and the alias *value* carries the real
attribute name. `NAME_PATTERN` accepts `.` and `-`; a token may hold only letters, digits and `_`
(the AWS docs allow `_` in names but state only alphanumerics for values, so new tokens use
`[A-Za-z0-9]` only), and `.` in expression text is a document-path separator. Building tokens from
the name made `rpm.v2` / `req-min` fail every write but the create `Put`, on DynamoDB, LocalStack
**and moto** alike. The schemes: `#t{i}`/`#c{i}`/`:n{i}`/`:p{i}`/`:h{i}` (fast path),
`#bt{i}`/`#bc{i}`/`:bd{i}`/`:bcd{i}`/`:bf{i}` (`build_composite_normal` / `_retry` / `_adjust`),
`#rt{i}`/`:rd{i}` (aggregator refill and reset), `#wa{i}`/`:wa{i}` (the #640 window-applied
marker, normal path and aggregator refill), `#gc{i}`/`:gc{i}` + `#pinsc`/`:pinsc` (the ADR-145 grant
count a reset or roll stamps, and its count pin), `#gq{i}`/`:gq{i}` + `#gqsc`/`:gqpin` (the same, aggregator
refill), `#qt{i}`/`#qg{i}`/`#qw{i}`/`:qx{i}`/`:qn{i}`/`:qg{i}`/`:ql{i}`/`:qe{i}`/`:qw{i}` + `#qsc`/`#qrf`
(an ADR-145 donor debit, client and aggregator), `#qf{i}`/`:qo{i}` + `#qsc`/`:qnew` (the grant-size
freeze), `:bk{i}` (the normal path's raise pin, #730), `#prf`/`:pe{i}` + `#pw{i}`/`:pw{i}` (the retry's period guard, #743), `#be{i}` (the retry's soft waiver `cp` check, #771), `:rk{i}`/`:wk{i}` (the aggregator refill's raise pin, #730), `#bp{i}`/`#bg{i}`/`#bxs{i}`/`#bxr{i}`/`:bm{i}`/`:bp{i}`/`:bg{i}`/`:bxs{i}`/`:bxr{i}` + `#bsc`/`#bvu`/`#bis`/`#bir`/`#biz` + `#bu{i}`/`:bu{i}` (a self-trimming credit's ceiling and pins, #721; `bu` a quota's top-up, ADR-149), `#bqrf`/`:bq{i}`/`#bqw{i}`/`#bqa{i}`/`:bqw{i}`/`:bqa{i}` + `#bqis`/`#bqiz`/`#bqo{i}`/`:bqis`/`:bqiz`/`:bqo{i}` + `#bqn{i}`/`:bqn{i}` (its quota period guard; `bqn` the operator reset count, ADR-149), `#zf{i}`/`#zc{i}`/`#zt{i}`/`#zp{i}`/`#za{i}`/`#zr{i}`/`:zf{i}`/`:zfr{i}`/`:ztr{i}`/`:zc{i}`/`:zp{i}`/`:za{i}`/`:zr{i}` + `#zxi`/`:zxi`/`:zxir` + `#zsc`/`:zsc` (#818's fill-instant write and its pins), `#zq{i}` (the param sync's quota `fi` REMOVE), `#xi` (the fast path's guard), and in the fill-instant fast path, soft debit and return (#819) `#zf{i}`/`:zs{i}`/`:zu{i}`/`:zd{i}`/`:zv{i}`/`:zl{i}` (the floor of a return's part, #857) + `#zp{i}`/`#za{i}`/`#zr{i}`/`#zh{i}`/`#zg{i}` and their values + `#zc{j}`/`:zc{j}` + `#zo{m}`/`:zo{m}` + `#zis`/`#zit` beside `#zxi`/`#zsc`; for #820 `#of{k}`/`:of{k}`/`:ob{k}` + `#oc{k}`/`#oe{k}`/`#oh{k}` + `#oxi`/`:oxi`/`:oxir` (operations), `#yf{k}`/`:yf{k}`/`:yb{k}` + `#yc{k}`/`#ya{k}`/`#yr{k}` + `#yxi`/`:yxi`/`:yxir` and `#zsxi` (the param sync's re-expression and guard), `#sg`/`:sg` (the generation pin, #858; one per write) and `#sgo`/`:sgo` (the flip's `collapsed_from`), for the collapse (#859) `#dg`/`:dg` + `#p{i}`/`:p{i}` + `:hold` (the drain's `Delete` and its pins), `#fz{i}`/`:fd{i}`/`:fs{i}`/`:fv{i}` + `#fc{i}`/`#fa{i}`/`#fr{i}`/`#fh{i}` and their values + `#fxi`/`:fxi` + `#fsc`/`:fsc` + `#fis`/`#fit` (a stray's debit on shard 0), `:now` + `:hold` (a fence, beside the generation pin), `#sc`/`:scr`/`:sgr` (the pin on a closed shard 0), `:rxh` (`raise_guard(through_fence=True)`), `#rdc` (the raise marker's `drain_count` refusal), `#s{code}{j}`/`:s{code}{j}` (the #633 seed
of a limit missing from the item, `code` per field from `repository._SEED_TOKEN`, plus `#stz` and
`:sq{j}`), plus the pre-existing `#cp{i}`…`#stale{i}_{j}`
(param sync), `#ws{i}`/`#rsa{i}`/`#wl{i}`, `#wtk{i}`/`:wd{i}`. The #634 schemes carry no `_`, so
they cannot collide with the fixed `#wcu_tk` / `:neg_wcu` family on the same expression. `tests/unit/test_expression_tokens.py`
checks every write builder against the token grammar **and** that every token used is declared
and every token declared is used — DynamoDB rejects both an undeclared and an unused one. A new
bucket write belongs in that file.

**Hot partition risk with cascade (issue #116):** See [Hot Partition Risk Mitigation](#hot-partition-risk-mitigation-issue-116) above.

**Key builders for bucket records (v0.9.0+, GHSA-76rv):**
- `pk_bucket(namespace_id, entity_id, resource, shard_id)` - Returns `{ns}/BUCKET#{id}#{resource}#{shard}`
- `sk_state()` - Returns `#STATE`
- `parse_bucket_pk(pk)` - Returns `(namespace_id, entity_id, resource, shard_id)`
- `gsi3_pk_entity(namespace_id, entity_id)` - Returns `{ns}/ENTITY#{entity_id}` (bucket discovery)
- `gsi3_sk_bucket(resource, shard_id)` - Returns `BUCKET#{resource}#{shard}`

**Key builders for config records:**
- `pk_system(namespace_id)` - Returns `{ns}/SYSTEM#`
- `pk_resource(namespace_id, resource)` - Returns `{ns}/RESOURCE#{resource}`
- `pk_entity(namespace_id, entity_id)` - Returns `{ns}/ENTITY#{entity_id}`
- `sk_config()` - Returns `#CONFIG` (for system/resource level)
- `sk_config(resource)` - Returns `#CONFIG#{resource}` (for entity level)
- `sk_entity_config_resources()` - Returns `#ENTITY_CONFIG_RESOURCES` (registry with ref counts)
- `sk_namespace(name)` - Returns `#NAMESPACE#{name}` (forward lookup)
- `sk_nsid(id)` - Returns `#NSID#{id}` (reverse lookup)
- `sk_provisioner()` - Returns `#PROVISIONER` (declarative limits managed state)

**Audit entity IDs for config levels** (ADR-106):
- System config: Audit events use `$SYSTEM` as entity_id
- Resource config: Audit events use `$RESOURCE:{resource_name}` (e.g., `$RESOURCE:gpt-4`)

### Centralized Configuration (v0.5.0+)

Limit configs use a four-level hierarchy with precedence: **Entity (resource-specific) > Entity (_default_) > Resource > System > Constructor defaults**.

**API methods for managing stored limits:**

| Level | Set | Get | Delete | List |
|-------|-----|-----|--------|------|
| System | `set_system_defaults(limits, on_unavailable)` | `get_system_defaults()` | `delete_system_defaults()` | - |
| Resource | `set_resource_defaults(resource, limits)` | `get_resource_defaults(resource)` | `delete_resource_defaults(resource)` | `list_resources_with_defaults()` |
| Entity | `set_limits(entity_id, limits, resource)` | `get_limits(entity_id, resource)` | `delete_limits(entity_id, resource)` | `list_entities_with_custom_limits(resource)` |

**Cross-level queries:**
- `list_resources_with_entity_configs()` - Returns which resources have entity-level custom limits (useful for discovery and cleanup)

**CLI commands for managing stored limits:**

```bash
# System-level defaults
zae-limiter system set-defaults -l tpm:100000 -l rpm:1000 --on-unavailable allow

# Resource-level limits
zae-limiter resource set-defaults gpt-4 -l tpm:50000 -l rpm:500

# Entity-level limits (highest precedence)
zae-limiter entity set-limits user-123 --resource gpt-4 -l rpm:1000
```

**`-l` flag format:** `name:rate[/period][:burst]` where `period` defaults to `/min`. Supported periods: `/sec`, `/min`, `/hour`, `/day`.

**`-l` cannot express a schedule or a session window, and a set is a full replace.** `cli._parse_limit()` builds a `Limit` with `schedule=()` / `reset_schedule=()` / `reset_after=None`, and every config level is written with a full-replace `PutItem`, so `entity set-limits user-123 -r gpt-4 -l rpm:1000` against a level whose stored `rpm` is scheduled silently drops the schedule — and turns a stored quota, calendar or session, into a dripping limit. Nothing in the output signals it: `_echo_limit` renders the *new* limit. Deliberate per #222 §1.5 (the flag was not grown a cron mini-syntax; `limits apply` is the CLI path), but the erasure is the sharp edge, not the absence.

```bash
# Equivalent: 1000 per minute
-l rpm:1000
-l rpm:1000/min

# Other periods
-l rps:10/sec
-l rph:5000/hour
-l rpd:100000/day

# With burst
-l rpm:1000:1500
```

Each level also has `get-*` and `delete-*` subcommands. Use `zae-limiter resource list` to list resources with defaults. Use `zae-limiter entity list-resources` to list all resources with entity-level configs. Use `zae-limiter entity list --with-custom-limits <resource>` to list entities with custom limits for a specific resource.

**Namespace CLI commands:**

```bash
# Register namespaces
zae-limiter namespace register tenant-alpha tenant-beta

# List active namespaces
zae-limiter namespace list

# Show namespace details
zae-limiter namespace show tenant-alpha

# Soft delete a namespace
zae-limiter namespace delete tenant-alpha

# Recover a deleted namespace (by ID)
zae-limiter namespace recover <namespace-id>

# List deleted namespaces (candidates for purge)
zae-limiter namespace orphans

# Hard delete all data in a namespace (irreversible)
zae-limiter namespace purge <namespace-id> --yes
```

**`--namespace` / `-N` flag on data-access commands:**

Most data-access commands accept `--namespace` to scope operations to a specific namespace:

```bash
# Entity operations in a specific namespace
zae-limiter entity set-limits user-123 --namespace tenant-alpha -l rpm:1000

# Audit events for a namespace
zae-limiter audit list --namespace tenant-alpha

# Usage snapshots for a namespace
zae-limiter usage list --namespace tenant-alpha

# System defaults for a namespace
zae-limiter system set-defaults --namespace tenant-alpha -l rpm:5000
```

Limit configs use composite items (v0.8.0+, ADR-114 for configs). All limits for a config level are stored in a single item:

| Level | PK | SK | Attributes |
|-------|----|----|------------|
| System | `{ns}/SYSTEM#` | `#CONFIG` | `on_unavailable`, `l_rpm_cp`, `l_rpm_ra`, `l_rpm_rp`, ... |
| Resource | `{ns}/RESOURCE#{res}` | `#CONFIG` | `resource`, `l_rpm_cp`, ... |
| Entity | `{ns}/ENTITY#{id}` | `#CONFIG#{resource}` | `entity_id`, `resource`, `l_rpm_cp`, ... |

**Limit attribute format:** `l_{limit_name}_{field}` — or `w_{limit_name}_{field}` for a limit
carrying `reset_after`, every field of it (ADR-142, #640: the prefix pre-v0.15 readers do not scan; read
through `schema.config_limit_names`) — where field is one of:
- `cp` (capacity), `ra` (refill_amount), `rp` (refill_period_seconds)
- `sched` (string, #222): the limit's schedule in the compact storage encoding (`schedule.encode()`), written only when that limit has one. `cp`/`ra`/`rp` stay the **base** parameters; the schedule is applied on top of them at read time, never materialised onto the item.
- `rsched` (string, #222 §3.6): the limit's **reset** schedule in the compact storage encoding (`schedule.encode_reset()`), written only when that limit has one. Same grammar as `sched` minus the modifier tokens, because a reset overrides no parameters — `0 0 * * *` is `m0h0`, four bytes. A separate attribute rather than a tag inside `sched`, mirroring the separate tuple on `Limit` and keeping the decoder from partitioning one list into two meanings (§4.1). `decode_reset` **rejects** a modifier token found here rather than ignoring it: it means corruption, or a parameter schedule stored under the wrong key, and an entry that silently reset a balance on a schedule meant only to scale it is the worst available reading. Without this attribute a quota (`refill_amount = 0`, ADR-137) does not merely lose its reset — it fails to reconstruct at all, and the read raises (#538).
- `rsa` (number, ADR-139): a session quota's `reset_after` window length in **seconds**, written only when that limit has one, always as `w_{name}_rsa` (ADR-142). The alternative to `rsched`, never beside it. Decoded as an integer; a non-integral value is corruption and becomes `RateLimiterUnavailable`. Bucket items carry the per-shard pair `b_{name}_ws` (window start, epoch ms) and `b_{name}_rsa` (copied from here) — see [Session Quotas](#session-quotas-597-adr-139).

**Config fields:**
- `config_version` (int): Atomic counter for cache invalidation
- `on_unavailable` (string): "allow" or "block" (system level only)
- `sched_tz` (string, #222): the IANA timezone shared by every schedule on the item, hoisted out of the individual entries — **one attribute per item, not per limit** (§4.1), which is why all scheduled limits written to one config item must agree on a zone (`models.hoisted_schedule_timezone()` raises otherwise). Absent when nothing on the item is scheduled; a `sched` with no `sched_tz` decodes as UTC. It covers **both** tuples: `hoisted_schedule_timezone()` and `Limit.__post_init__` both vote over `schedule` *and* `reset_schedule`, because a quota carries no parameter schedule unless one is chained on — a `schedule[0].tz`-only vote would leave `sched_tz` unwritten and decode a New York daily quota as UTC, resetting at 19:00 local forever with no error anywhere.

Config items are written with full-replace `PutItem` at every level, so storage is override-not-merge: a limit re-written without a schedule loses the stored one, no explicit REMOVE needed.

**Caching:** 60s TTL in-memory cache per Repository instance (configurable via `config_cache_ttl` parameter on Repository constructor, 0 to disable). Use `repo.invalidate_config_cache()` for immediate refresh. Use `repo.get_cache_stats()` for monitoring. `set_limits()` and `delete_limits()` auto-evict relevant cache entries. Negative caching for entities without custom config. Config resolution is handled by `repo.resolve_limits()` (ADR-122).

**A change reaches buckets already in use.** An entity-level `set_limits()` / `delete_limits()` re-stamps every shard of the entity's buckets (#468, #487). Since #823 (ADR-153) a resource- or system-level change does too: `set_resource_defaults()` / `set_system_defaults()` and their deletes fan the change out (`Repository._fanout_params`, change-only, from a read of the level before the config write plus the write's `ALL_OLD`, #872) to every active bucket the level decides, leaving one on entity config alone; a manifest apply owes the same as a `sync` fan-out. The bucket TTL is no longer the only way a resource or system default reaches an active entity. Details, cost and residuals: [Pre-Shard Buckets](#pre-shard-buckets-ghsa-76rv-2r9v-c5m6-v090).

**Cost impact:** 1.5 RCU per cache miss (one GetItem per level, reduced from 2 RCU with per-limit items). With caching, `acquire()` costs 1-2 RCU per request regardless of limit count (O(1) via composite items, ADR-114/115).

### Disabling Resources and Entities (ADR-125)

`disabled` is a **tri-state** flag stored beside `limits` on resource and entity config items:
`true`, `false`, or absent meaning "inherit from the level above". It resolves by an
**independent** walk over entity(resource) → entity(`_default_`) → resource, where the first
level with an explicit value wins, regardless of which level supplies the limits. That
independence is what lets an entity-level `disabled: false` re-admit one entity to a resource
disabled for everyone else. **System-level disable is not supported** (ADR-125 scopes it out).

Disabling is **eager**: the call writes config, then stamps every existing bucket item with a
`disabled` attribute. This matters because `acquire()`'s default fast path
(`speculative_writes=True`) is a conditional `UpdateItem` that never reads config —
enforcement is `attribute_not_exists(disabled)` in that condition, alongside the pre-existing
TTL guard. `acquire()` raises `ResourceDisabled`, a direct `ZAELimiterError` subclass and
deliberately **not** a `RateLimitError`, carrying no retry hint: map it to 403, not 429.
`ResourceDisabled` always propagates regardless of `on_unavailable` mode, same as
`RateLimitExceeded` and `ValidationError`.

`Repository.resolve_disabled(entity_id, resource) -> tuple[bool, str | None]` performs the
walk directly and is deliberately **uncached**: it is called only on the slow path and by the
eager fan-out, never on the speculative fast path.

**API (each returns an `int` count of bucket items written), on `Repository` (not `RateLimiter`):**

| Level | Disable / Enable | Clear |
|-------|------------------|-------|
| Resource | `disable_resource(resource)` / `enable_resource(resource)` | `clear_resource_disabled(resource)` |
| Entity | `disable_entity(entity_id, resource=...)` / `enable_entity(entity_id, resource=...)` | `clear_entity_disabled(entity_id, resource=...)` |

`resource=None` on the entity-level methods means "all resources for that entity" (targets the
entity's `_default_` config). `set_resource_defaults()` and `set_limits()` also accept a
`disabled` keyword; passing it **explicitly** (not the default "preserve stored value"
sentinel) fans out immediately, exactly like `disable_resource()`/`disable_entity()` — a setter
call is not just a config write. `delete_limits()` and `delete_resource_defaults()` delete the
config item that was holding `disabled`, which can change what `resolve_disabled()` returns in
either direction, so both re-run the fan-out against the newly resolved value rather than
leaving the deleted level's stamp in place.

Cascade is out of scope for entity-level `disabled`: an entity-level `disabled: false` carve-out
on a cascading **child** does not extend to its **parent**. `acquire()` checks the child's own
bucket stamp only; if the parent's bucket is separately stamped disabled, the cascade still
raises `ResourceDisabled` with `entity_id` set to the **parent**, not the child.

**CLI:**

```bash
zae-limiter resource disable|enable|clear-disabled RESOURCE_NAME
zae-limiter entity disable|enable|clear-disabled ENTITY_ID [--resource R]
```

`resource get-defaults` and `entity get-limits` show `Status: DISABLED` or
`Status: enabled (explicit override)` when the level has an explicit value.

**Declarative limits (Issue #405):** `disabled` is supported on `resources.<name>` and
`entities.<id>.resources.<name>` in the YAML manifest (on `system` it fails the parse, #693),
and carried through the CloudFormation `Custom::ZaeLimiterLimits` round trip in both directions
via a `Disabled` property. The Lambda-side provisioner fan-out (`src/zae_limiter_provisioner/fanout.py`) mirrors
the async `Repository` fan-out and consults per-entity overrides the same way, so a manifest
apply that changes a resource-level `disabled` never clobbers a carve-out made out of band
directly against the table. An apply that leaves a level's `disabled` unchanged does not fan it
out at all (`applier.drop_unchanged`, `ApplyResult.disabled_changed`).

**Known limitations:**
- Disabling is O(buckets for the resource) writes, not O(1).
- A narrow race exists between the config write and the fan-out query: an in-flight
  `acquire()` can create a bucket the fan-out's GSI query misses. Mitigated by a two-pass
  discovery pass, not eliminated. Through the provisioner, every declared `disabled` level is
  re-asserted on each apply, which repairs such a bucket on the next apply.

See [ADR-125](docs/adr/125-resource-disable.md) for the full design and alternatives considered.

### Per-resource cascade policy (ADR-146)

`cascade` is a **tri-state** policy on resource and entity config items, beside `disabled`
(`schema.CONFIG_FIELD_CASCADE`): `true`, `false`, or absent = inherit. It resolves by the
**ADR-125 walk** — entity(resource) → entity(`_default_`) → resource — and, when no level sets
it, falls back to the entity's META `cascade` (`models.effective_cascade`), so a deployment that
never sets a policy behaves exactly as before. An entity with no `parent_id` never cascades. Not
supported on system config.

- **No extra reads.** The slow path records the policy from the config fetch it already makes
  (`resolve_limits(cascade_out=...)` → `resolve_cascade_from_fetched`), or answers it with
  `disabled` from one uncached read (`resolve_access`, which `resolve_disabled` now delegates
  to). Never from the config cache, for the reason `disabled` is not: a bucket created from a
  stale cached policy and then only ever hit on the fast path would keep it.
- **The bucket item's `cascade` is the effective policy** for its (entity, resource), written by
  every slow-path create and rf-locked write (the #684 owner stamp), so stamps self-heal. The
  parent-only fallback stamps only when its config fetch read fresh.
- **Warm path:** `Repository._cascade_cache[(ns, entity, resource)]`, learned from the entity's
  own item stamp, decides; the entity-wide flag in `_entity_cache` is the guess for a resource
  not yet seen. The item the write returns overrules: a parent debited on a stale guess is
  refunded (1 WCU, once per process, entity and resource). Only a stamp carrying `parent_id` is
  a policy — `cascade=False` with no `parent_id` is a pre-#684 parent bucket and is ignored.
- **A change fans out** (`_fanout_cascade`: GSI2 for a resource, GSI3 for an entity, two
  passes), stamping each bucket with the policy resolved for its own entity and resource plus
  the owner's `parent_id` (`_stamp_bucket_cascade`). Its config and META reads are **strongly
  consistent** (`resolve_access(consistent_read=True)`, `get_entity(consistent_read=True)`, and
  `ConsistentRead=True` in the provisioner's `resolve_cascade` / `_owner`): it resolves the level
  it was just handed, and a stale replica answering "no policy" stamped every bucket with the old
  one, which the fast path then trusted (pre-release review). `delete_limits` / `delete_resource_defaults`
  fan out when the deleted item carried a policy. `FanoutIncomplete` on a partial failure.
- **Provisioner mirror:** `zae_limiter_provisioner/fanout.py` `fanout_cascade` (same discovery
  and per-bucket resolution), driven by `handler._fanout_cascade_changes` for only the levels
  whose stored policy a manifest apply changed (`ApplyResult.cascade_changed`, from the write's
  `ALL_OLD` image). Failures go to the apply's `errors`, like the disable fan-out. See
  [Declarative Limits Management](#declarative-limits-management-issue-405).
- **Version gate** (ADR-141 machinery, `_require_readers`): setting or clearing a policy needs
  `lambda_version >= 0.16.0` (`version.MIN_READER_VERSION_FOR_CASCADE_POLICY`) or this build, and
  ratchets `client_min_version` to 0.16.0. A pre-0.16 provisioner would erase the policy on its
  next apply; a pre-0.16 client stamps META cascade on the buckets it creates.
- **API** (on `Repository` and `RepositoryProtocol`): `set_resource_defaults(..., cascade=)` /
  `set_limits(..., cascade=)` with the `PRESERVE_CASCADE` sentinel; `set_resource_cascade` /
  `clear_resource_cascade`; `set_entity_cascade` / `clear_entity_cascade` (`resource=None` =
  the entity's `_default_`); `get_resource_cascade` / `get_entity_cascade`.
- **CLI:** `resource set-cascade NAME on|off` / `resource clear-cascade NAME`, `entity
  set-cascade ID on|off [--resource R]` / `entity clear-cascade ID [--resource R]`;
  `resource get-defaults` / `entity get-limits` print `Cascade: on|off (explicit)` for a level
  that sets one.

### Soft limits and bypass (ADR-151, #467, #311)

Two ways to run a limit without enforcing it; both keep counting `tc`, so usage snapshots stay
exact. User guide: `docs/guide/soft-limits-and-bypass.md`. Design:
`docs/plans/2026-10-09-non-enforcing-limits-design.md`. ADR-151 Accepted (2026-10-26).

- **Soft** is a property of one limit (`Limit.soft`, every factory takes `soft=`), resolved with
  the limit (override, not merge). Config `l_{name}_soft` (`w_…` for `reset_after`), bucket
  `b_{name}_soft`. The fast path decides it **on the server**: each declared limit's condition
  is `(#byp > :now OR (#o{i} > :now AND attribute_exists(#oc{i}) AND attribute_exists(#t{i})) OR #t{i} >= :h{i})`, the
  `ADD` set unchanged, so a soft limit is debited into debt at 0 RCU + 1 WCU with no client
  knowledge. The stamp admits only beside the limit's `cp` (`#oc{i}`) and `tk`: a soft fan-out stamps
  buckets created before the limit existed, and those must reach the #633 seed (review D3); the
  entity-level param sync writes `cp` and the stamp but never `tk`, and beside `cp` alone a fast
  path that found the sync's `vu = 0` cleared created a balance nothing granted (#744 review).
  `try_consume` admits a soft (or bypassed) state, which covers slow-path admission,
  `Lease.consume`, failure classification and the rejection cache at once. An `acquire(limits=
  ...)` override is not config and stamps no bucket, so one that declares a soft limit the
  request consumes skips the fast path (which would read that limit hard and reject on it,
  child or cascade parent) and is decided by the slow path (review D11). The other way round —
  the override declares a limit hard on a bucket config stamped soft — a fast-path write that
  leaves that limit below zero (possible only through the stamp's waiver) is rolled back and the
  slow path decides (`limiter._waived_against_override`, review F1). Slow-path authority
  (`RateLimiter._soft_authority`): an override, config read fresh (`limits_read_fresh`), or —
  when the config cache served — config read uncached whenever the item carries a soft stamp
  (never the item's stamp itself); a create or seed takes soft-ness from
  the gate's uncached `resolve_access(include_limits=..., include_system=...)` read (+0.5 RCU
  only when the limits came from the system level) or `resolve_soft_limits`. A fresh pass
  re-stamps every limit (`build_composite_normal(soft_stamps=...)`, deadline or REMOVE, pinned
  on the stamp as read); every balance floor (normal and retry writes) admits on a live stamp
  (`b_{n}_soft > :now`), and a trusted soft limit carries none (`soft_trusted`). Propagation: entity level by the param sync (SET/REMOVE `b_{n}_soft`,
  stale names lose it); resource/system level by `Repository._fanout_soft` (change-only, driven
  by a read of the level before the config write plus the write's `ALL_OLD` (#872), GSI2 / GSI4, strongly consistent per-bucket resolution,
  entity overrides left alone, `FanoutIncomplete`); `RateLimiter.delete_limits` reads soft-ness
  uncached before reconciling. Reporting: `LimitStatus.soft` / `overdrawn`, soft limits in
  `passed`, `as_dict()` `"soft"`, `Lease.overdrawn`, `UsageSnapshot.overdrawn` from the
  aggregator's `{limit}#od` counter (same snapshot `UpdateItem`). A soft quota's reset forgives
  its debt (D12).
- **Bypass** is the fourth value of the ADR-125 `disabled` attribute (`S "bypass"`,
  `schema.DISABLED_BYPASS`), resolved by the same walk (`ConfigAccess.bypass`,
  `resolve_bypass_from_fetched`); `"bypass"` is truthy, so every reader tests `disabled is
  True`, never truthiness. Buckets carry a separate `bypass` stamp (old clients ignore it and
  enforce). The fast path learns the mode per process (`Repository._bypass_cache`, positive
  entries only, the returned image always overrules it): a known pair is written bypass-shaped
  (`ADD tc` + `wcu`, condition `#byp > :now`, no `vu` guard); an enforce-shaped write
  on a bypassed item is admitted by the `#byp > :now` OR terms and refunded (a self-trimming
  `tk`-only credit, `lease.write_credit(counter=False)`, once per process per pair; a bypassed
  lease's own `tc`-only adjustments carry no ceiling, since a counter credit admits nothing;
  **residual:** the `#byp` term does not test `tk`, so on an item holding a limit's `cp` but no
  `tk` (the entity-level param sync's shape, #633) that write and its refund leave `tk = 0`
  with no `gc`, and once bypass clears the limit reads as spent rather than seeded — a quota
  under-admits until its next reset, never over);
  a cleared bypass fails the bypass shape and is
  re-written enforced. `wcu` is never bypassed (`_deserialize_composite_bucket` keeps it hard),
  so shard doubling works unchanged. Slow path: bypass needs uncached config **and** the item's
  stamp; existing items get `build_bypass_consume` (`tc` only plus the renewed deadline,
  conditioned on a stamp being present — a failure raises `lease.BypassLostError` and
  `_slow_acquire` re-plans enforced); config bypass with no stamp is enforced and the rf-locked
  write SETs the stamp, config enforce with a stamp REMOVEs it (`build_composite_normal(
  bypass_stamp=...)`, pinned on the stamp as read); a create is
  funded like any other (ADR-145 grants intact), nothing debited, no window opened (`vu = 0`
  for a session quota so the first enforced pass opens it); a limit missing from a bypassed item
  is not seeded until enforcement. Leases adjust/release/roll back `tc` only
  (`build_composite_adjust(tokens=False)`). The rejection cache never stores a bypassed image.
  Cascade: each entity resolves its own mode. API: `bypass_resource()`, `bypass_entity()`,
  `disabled="bypass"` on the setters, `clear_*_disabled()` lifts it; one fan-out write moves a
  bucket between disabled and bypass (`_stamp_bucket_disabled(pk, True | False | "bypass")`,
  mirrored by `zae_limiter_provisioner/fanout.stamp_bucket`). `Lease.bypassed`,
  `Availability.bypassed` (a live stamp on a bucket read; then no status is exceeded and
  `allowed` is True, as `acquire()` admits, review D12).
- **Stamps expire (ADR-151 decision 8).** `bypass` and `b_{name}_soft` hold a deadline (`N`,
  epoch ms), never a boolean: at most `stamp_ttl` (T, 60 s) after the config read that justified
  it. Only a write built from a fresh config read sets or extends one (slow-path create, seed,
  rf-locked write, `build_bypass_consume`, every fan-out, which draws `T × U(0.8, 1.0)`); the
  aggregator never writes either, and its Path 2 clone copies them verbatim. Past the deadline the
  fast path fails (`SCHEDULE_BOUNDARY`) and the slow path renews or removes the stamp from config
  read uncached — a pass that ends in a 429 too: it writes the stamps alone first
  (`RateLimiter._fix_rejected_stamps`, review E1), or every rejection on an exhausted bucket
  would pay the slow path until refill. `BucketState.bypass` / `soft` mean "stamp present", `bypass_until_ms` /
  `soft_until_ms` hold the deadline; `Repository._bypass_cache` means present, `_learn_bypass`
  returns live. A `BOOL true` stamp from a pre-release build reads as present and expired. Cost:
  one renewal per shard per T (≈ 2.5 RCU + 2 WCU). Residuals: a missed stamp keeps its meaning
  for at most T plus clock skew; a missing one under-admits until a slow pass or fan-out. Design
  §6.3. **Option:** `stamp_ttl` (seconds, default 60, `ValueError` below 10,
  `schema.validate_stamp_ttl`) on `Repository.open()` / `connect()` / the constructor and
  `builder().stamp_ttl()`; `Repository._stamp_deadline(now_ms)` draws every deadline
  (`schema.stamp_deadline`). The provisioner uses `bucket_sync.STAMP_TTL_SECONDS` (60).
- **Version gate:** storing a soft limit or a bypass value needs `lambda_version >= 0.17.0`
  (`version.MIN_READER_VERSION_FOR_NON_ENFORCING`) or this build, and ratchets
  `client_min_version` (`_require_non_enforcing_readers`).
- **`RepositoryProtocol` (breaking for a custom backend, v0.17.0):** new members
  `build_bypass_consume`, `resolve_bypass_from_fetched`, `resolve_soft_limits`,
  `limits_read_fresh`, `_stamp_deadline`, `bypass_resource`, `bypass_entity` (and the optional
  `fix_bucket_stamps`), and new keywords on `build_composite_create` / `_normal` / `_retry` /
  `_adjust` and `resolve_access`; the contract is in `docs/api/repository.md` (review D13).
- **CLI:** repeatable `--soft NAME` on `system set-defaults`, `resource set-defaults`,
  `entity set-limits` (must name a `-l` limit; a set without it makes the limit hard again);
  `resource bypass NAME`, `entity bypass ID [--resource R]`; `get-*` print `(soft)` and
  `Status: BYPASSED`.

### Reset and Top-Up (ADR-149, #470)

`Repository.reset_bucket(entity_id, resource, limits=None, principal=None, idempotency_key=None)`
and `Repository.top_up(entity_id, resource, amounts, principal=None, idempotency_key=None)` (both on
`RepositoryProtocol`, generated sync twins; CLI `entity reset ID -r R [-l L ...]` /
`entity top-up ID -r R --add L:N ...`) change one (entity, resource)'s balance **now**, on every
shard. Both return `BucketOperationResult(entity_id, resource, shards, amounts)` (exported) and write `bucket_reset` / `bucket_topped_up` audit events. ADR-149 Accepted (2026-10-26).

- **In place, never delete** (#471's delete lost `tc`, `disabled`, `shard_count`, `gc`). Each
  shard gets one rf-locked, zero-consumption pass; every shard of the pair goes in **one
  transaction** (`build_bucket_operation`, positional `#ot/#og/#ow/#or/#oa/#ou/#ox/#oy/#on` tokens).
  Planning is pure, in `bucket_ops.plan_operation`: each shard is **materialised** first with the
  `RateLimiter` helpers (`_apply_reset_edge`, `_apply_window_roll`, then `force_consume(0)`),
  then the op lands as a token **delta** (`ADD`, never `SET`, so a fast-path debit in between is
  kept). Every write: `rf = max(now, stored rf + 1, applied ws)`, `vu = 0`, condition
  `rf = :read AND shard_count = :read`; never `tc`, `disabled`, owner stamps, config, the
  parent. A bucket on resource or system defaults also gets `SET ttl` (`#ottl`), the later of
  the acquire path's rule and every quota's current period end (`_operation_ttl`; D5's create
  too); an entity-level bucket gets none, and a stale one is `REMOVE`d, as acquire does (ADR-136). A conflict re-reads and re-plans (3 retries, full jitter, then `RateLimiterUnavailable`).
- **Shards** are read strongly consistent: GSI3 discovery plus shard 0 and every slot below the
  stored count **by key** (GSI3 can miss a just-created shard). Lagging counts are raised first
  with the R5 freeze, then re-read (D7).
- **Reset:** dripping → ceiling; calendar quota → share, `gc = S`, `tu` removed; session quota →
  window ended **and applied** (`ws = wa = now − rsa·1000`, so a pre-reset fan-out's
  `ws <= :open_floor` fails), `wtc` removed, and **`tk`, `gc`, `tu` left alone** — the next
  opener restores the share (writing it here let lost-lock retries spend it twice, PR #720
  review). Not gated. Missing bucket → no-op.
- **Exactly once — one operation record per call:** `PK` = shard 0's bucket `PK`,
  `SK = #OP#{id}` (`schema.sk_operation`), `Put` under `attribute_not_exists(PK)` in the same
  transaction as the shard writes (`build_operation_record`), holding the result, `ttl` three
  days out (`OPERATION_RECORD_TTL_SECONDS`), GSI4 keys for `purge_namespace`, no GSI1-3 keys.
  At most one transaction per id commits; after any unclear failure (`_OPERATION_RETRY_CODES`,
  including `TransactionInProgressException`) one consistent `GetItem` of the record decides.
  The audit event's `Put` rides in the same transaction (`_operation_audit`, built by
  `_build_audit_item`, the item `_log_audit_event` writes), so a grant and its audit commit
  together. So every operation is a transaction — a one-shard one is 3 items, 6 WRU, at most
  32 + 2 = 34 items. A keyed call that writes no bucket still writes its record and audit
  (result 0, zero amounts); an unkeyed one writes nothing. A per-bucket `op`
  marker was tried first and lost to a concurrent operation overwriting it. `idempotency_key`
  (API and CLI `--idempotency-key`, 1-64 of `[A-Za-z0-9._:-]`) is the id when given: the record
  is read first (+1 RCU) and a hit returns its result; reused for the other operation kind it
  is a `ValidationError`. Without a key an error leaves the outcome unknown. The
  `ClientRequestToken` is a random per-call nonce plus the attempt, **never** derived from the
  key (DynamoDB answers a reused token with a new payload with
  `IdempotentParameterMismatchException`, itself an unclear outcome resolved by the record).
  The record stores its `writer` (that nonce); any other error after the write (timeout, 5xx)
  returns the result only if this call's own record is there, else re-raises. A record belongs to one **incarnation** of its entity:
  `schema.entity_incarnation(meta)` (shared with #716: `pinc` -> `created_at` ->
  `LEGACY_INCARNATION = "-"`, also for no META); each call reads META once (consistent,
  +1 RCU, reused for a create's cascade stamps) and stores it as `ent`; a record of another
  incarnation reads as absent and is replaced
  (`attribute_not_exists(PK) OR (:ent <> :legacy AND ent <> :ent AND ent <> :legacy)`). `"-"`
  matches every incarnation **both ways**: a record written before META existed is never
  replaced, and a call with no META takes any record for its key — so a reused key around a
  delete or a create returns the old result and grants nothing (under-grant, never
  over-grant). Residual: an entity deleted and
  recreated *during* one call can see a key retry applied once more (closing it needs a META
  `ConditionCheck` in every reset and top-up, +2 WCU a call; the permission ships in v0.17.0,
  but ADR-150's check also pins `pgen`, so it is left open). `delete_entity` deletes the entity's
  records too (one Query per shard-0 partition, all issued at once), best effort only. It
  deletes them **before** any bucket (#742): a record is found only through its shard-0
  bucket, so a delete that stops part-way must leave the bucket for the next call to find. The principal and key are validated before any I/O.
- **`delete_entity` completes or raises (#742):** every query page is read; deletes go out in
  the order operation records → buckets → entity-PK items with `#META` last, each phase only
  after the previous one fully landed, so what a stopped delete leaves is still found by the
  next call. Unprocessed deletes are resent with full jitter (`_BATCH_WRITE_MAX_RETRIES = 5`);
  past that it raises `RateLimiterUnavailable`. Every call that deleted anything audits
  `entity_deleted` with `records_deleted` (this call's count) and `complete`, so the events of
  a stopped delete and the call that finishes it sum to the whole.
- **Top-up:** a quota gains exactly N, split by coverage `S // gc` (`split_weighted`, remainder
  to the lowest shard, D1), and **`tu += portion`** — the whole portion, not only what lands
  above the ceiling, or a refund of spent room is clamped away (design-validator). A dripping
  limit gains at most its headroom (`split_by_headroom`). A session quota with no live window
  opens one (D4). No bucket → shard 0 created holding share + N, `tu = N` (D5;
  `ResourceDisabled` if disabled; a dripping-only top-up writes nothing), stamped `bypass` and
  each soft limit's `b_{n}_soft` with a deadline from its uncached `resolve_access(
  include_limits=True, include_system=True)` read (ADR-151 decision 4; +0.5 RCU for the system
  item; review D9: it stamped neither). Like every bucket
  create, it stamps the owner's `pgen` / `pinc` and carries ADR-150's `ConditionCheck` on the
  META it read (a 4-item transaction: create, operation record, audit event, check; +2 WCU), so
  a `set_parent` landing in between cancels it; the retry re-reads META (1 RCU) and stamps the
  new parent. A limit not yet on any
  shard (configured after the bucket existed) raises `ValidationError` naming it. `tu` takes the
  whole portion even on a plan upgrade (`set_limits` then `top_up`), so the upgrade is gated too
  and the ceiling is up to one top-up wider than the plan until the next reset — under-clamping
  refunds only, never minting (design-validator).
- **`b_{name}_tu`** (`schema.BUCKET_FIELD_TU`, millitokens, quotas only): the quota's ceiling is
  **`C // gc + tu`** (`BucketState.ceiling_milli`, aggregator clamp, `Limit.per_shard(...,
  topped_up_milli)` in every 429, `check_availability` clamp). Removed by every reset, roll and
  opener — client (`LeaseEntry._stored_top_up` → `build_composite_normal(cleared_top_ups=)`) and
  aggregator (`#tq{i}`) — and never copied by a Path 2 clone. The fast path never reads it.
  A lease's refund is a self-trimming credit (#721) whose ceiling includes the `tu` the lease
  read; `tu` itself is not pinned (see the open question on the merge of `main`).
- **Gate (D6):** a write that sets `tu` needs `lambda_version >= 0.17.0`
  (`version.MIN_READER_VERSION_FOR_TOP_UP`, `top_up_refusal`) and ratchets `client_min_version`;
  checked once per repository (`_top_up_readers_proven`). An older client or aggregator would
  clamp the purchase away (under-admission only).
- **ADR-145:** I1 gains a source (an operator top-up, exactly N); **I7** becomes `C // gc + tu`;
  **I8** becomes `admitted + held + still-grantable = C + Σ top-ups this period` (the fuzz test
  drives `top_up` and `reset_bucket`). Both methods are `@clears_rejection_cache`; another
  process may refuse for up to its TTL (under-admission only).

### Namespace Registry

The namespace registry stores bidirectional records under the reserved namespace `_` (constant: `RESERVED_NAMESPACE`):

| Record | PK | SK | Key Attributes |
|--------|----|----|----------------|
| Forward (name→ID) | `_/SYSTEM#` | `#NAMESPACE#{name}` | `namespace_id`, `status`, `created_at` |
| Reverse (ID→name) | `_/SYSTEM#` | `#NSID#{id}` | `namespace`, `status`, `created_at`, `deleted_at` |

**Status lifecycle:** `active` → `deleted` (soft delete, forward record removed) → `purging` (hard delete in progress) → removed

**Namespace ID format:** 11-character opaque string generated via `secrets.token_urlsafe(8)`, never starts with `-` (regenerated if so, to avoid CLI argument parsing issues)

**API methods:**

| Method | Description |
|--------|-------------|
| `register_namespace(name)` | Register a new namespace (idempotent, returns ID) |
| `register_namespaces(names)` | Bulk register multiple namespaces |
| `list_namespaces()` | List active namespaces (excludes deleted) |
| `get_namespace(name)` | Get namespace details |
| `delete_namespace(name)` | Soft delete (removes forward record, marks reverse as deleted) |
| `recover_namespace(id)` | Restore a soft-deleted namespace |
| `list_orphan_namespaces()` | List deleted namespaces (candidates for purge) |
| `purge_namespace(id)` | Hard delete all data items + reverse record (uses GSI4) |

### Schema Design Notes

All records use flat schema (v0.6.0+, top-level attributes, no nested `data.M`). See `dynamodb-patterns.md` rules and [ADR-111](docs/adr/111-flatten-all-records.md).

See [ADR-100](docs/adr/100-centralized-config.md) for full config design details.

### Bucket TTL for Default Limits (Issue #271, #296, ADR-136)

Buckets using system/resource default limits have TTL for auto-expiration:

| Config Source (`ConfigSource`) | TTL Behavior |
|--------------------------------|--------------|
| Entity limits, resource-specific (`entity`) | No TTL (persist indefinitely) |
| Entity limits, entity-wide `_default_` (`entity_default`) | No TTL (persist indefinitely) |
| Resource defaults (`resource`) | TTL = now + max_recovery × multiplier |
| System defaults (`system`) | TTL = now + max_recovery × multiplier |
| Override parameter | TTL = now + max_recovery × multiplier |

**[ADR-136](docs/adr/136-entity-config-bucket-ttl.md):** entity configuration is custom at **either** entity level, so an entity-wide `_default_` bucket persists like a resource-specific one. The test lives in `limiter.py`'s `_is_custom_config()` — a single helper, because the three call sites that consume it (`_try_parent_only_acquire`, `_do_acquire`'s per-entity entries, and the `_wcu_carrier` argument) had drifted to a two-way `== "entity"` test that silently excluded `entity_default` (#489). TTL was also the **propagation mechanism** for resource/system buckets, which an active bucket never reached: since #823 a change to those levels fans out to active buckets (see Pre-Shard Buckets), and the TTL is what reaches a bucket that fan-out missed.

**Recovery horizon, per limit shape (#532).** `max_recovery` is a single `max` across every limit on the composite item, and the horizon each one contributes depends on how it recovers:

| Limit shape | Recovery horizon |
|-------------|------------------|
| Drips (`refill_amount > 0`) | `time_to_fill = (capacity / refill_amount) × refill_period_seconds`, at its **slowest** over the base parameters and every `schedule` window (#557) |
| Quota, calendar (`reset_schedule`, ADR-137) | the **reset period** — the cycle over which its `reset_schedule` cron repeats |
| Quota, session (`reset_after`, ADR-139) | `reset_after` **exactly** — no rounding and no clock. A swept item means the entity was idle ~`reset_after × multiplier`, and a fresh window on the next request is exactly what idle-restarting specifies |

The dripping formula is unchanged, and still ensures slow-refill limits (where `capacity >> refill_amount`) have time to fully refill before expiring. A quota needs its own horizon because ADR-137 fixes `refill_amount = 0` for every one of them, and time-to-fill divides by exactly that field — the `ZeroDivisionError` of #532. "No TTL for a quota" is not available as an answer: TTL still reaches a resource- or system-level bucket the #823 fan-out missed, and a quota with no TTL there would enforce its original allowance forever.

**A swept shard of a sharded dripping bucket comes back empty (ADR-156).** Each shard carries its own TTL, so one can be swept while its siblings live. The slow path creates a dripping shard **empty** whenever others of its bucket exist (shard N>0, or shard 0 when the known count is above 1; `bucket.express_created(empty=True)`), since a full one would mint a share every sweep: under-admission of up to one share, once per sweep. Only a bucket's first shard (known count 1) is created full, which is the "recreated at full capacity" this section guards against for a single-shard bucket.

**A dripping limit is priced in every window, not just at its base (#557).** An *absolute* `ScheduleEntry` — one overriding `capacity`, `refill_amount` or `refill_period_seconds` rather than scaling — changes time-to-fill inside its window, so `_recovery_seconds` takes the `max` over the base parameters **and** each entry's `schedule.entry_params()`. `per_minute("rpm", 60).with_schedule((ScheduleEntry(cron="0 0-6 * * *", refill_amount=1),))` needs 3600 s overnight against the base's 60 s; reading the base alone gave it a 420 s TTL, so a bucket idle seven minutes overnight was swept while still in debt and recreated at full capacity — the over-admission ADR-136 exempts custom-configured buckets from TTL to avoid. `scale` entries come out unchanged by construction (§1.1 moves capacity and refill together). The base is always in the set: it applies outside every window, and including it rounds up. Worst case rather than the current window because the function holds no clock and cannot know which window the expiry lands in. A **quota** never reaches the walk — `is_quota` is structural, so the reset period governs however its parameter schedule moves the ceiling, and the walk never divides by the zero rate ADR-137 gives it (that would be #532 again).

The reset *period* rather than the wait to the next edge, because `schema.calculate_bucket_ttl_seconds(limits, multiplier)` holds no clock and none of its three production callers (`lease._commit_initial`, `Repository._sync_bucket_params`, `zae_limiter_provisioner.bucket_sync`) has one to pass — the period bounds that wait from above at every instant. The period is read off the **coarsest** cron field the reset pattern constrains (`schedule.cycle_seconds`, which `schema._reset_cycle_seconds` delegates to; the opposite end from `schedule._granularity`, which picks a scan step from the finest), and every approximation rounds **up**: 31 days for a monthly pattern, 366 for an annual one, the tightest cycle where several reset entries share a limit. The ladder lives in `schedule.py` since #574, where a second caller — `_reset_scan`, sizing a reset edge's *scan* horizon — needs the identical answer; keeping two copies is exactly what #574 was. Too long only delays propagation; too short expires a bucket still carrying debt, and a bucket recreated in debt comes back at full capacity — for a quota, an unscheduled reset.

A limit that neither drips nor resets is unconstructible (`Limit.__post_init__`, ADR-137); `schema._recovery_seconds` raises a `ValueError` naming the limit rather than dividing, so a future validation bypass surfaces as that sentence and not as #532 again.

`schema.py` therefore imports `schedule.py` (for `parse_cron`). Both Lambda stubs already vendor `schedule.py` and both install `cronsim`, so the import closure is unchanged.

Configure via `bucket_ttl_refill_multiplier` parameter (default: 7). Set to 0 to disable.

**Example:**
```python
# Custom multiplier (14 days for a limit that takes 24h to refill)
limiter = RateLimiter(
    name="my-app",
    bucket_ttl_refill_multiplier=14,
)

# Disable TTL (all buckets persist indefinitely)
limiter = RateLimiter(
    name="my-app",
    bucket_ttl_refill_multiplier=0,
)
```

**TTL calculation examples:**
- `Limit.per_minute("rpm", 100)`: time_to_fill = (100/100)×60 = 60s, TTL = 60×7 = 420s (7 min)
- Slow refill: capacity=1000, refill_amount=10, period=60s → time_to_fill = 6000s, TTL = 42000s (11.7 hours)
- `Limit.quota("rpd", 10000, cron="0 0 * * *")`: reset period = 86400s, TTL = 86400×7 = 604800s (7 days)
- `Limit.quota("rpmo", 10000, cron="0 0 1 * *")`: reset period = 31 days, TTL = 217 days
- `Limit.quota("session", 10000, reset_after=timedelta(hours=5))`: horizon = 18000s, TTL = 126000s (35 hours) — resource/system level only; entity-level configs carry no TTL (ADR-136)
- Mixed item, slow refill (42000s) beside an hourly quota (3600×7 = 25200s): TTL = 42000s — the `max` spans both shapes

**TTL behavior on upgrade/downgrade:**
- Entity with custom limits → TTL removed on next acquire
- Entity downgrades to defaults → TTL set on next acquire

## Dependencies

**Required:**
- `aioboto3`: Async DynamoDB client
- `aws-lambda-builders`: Cross-platform Lambda packaging (see ADR-113)
- `boto3`: Sync DynamoDB (for Lambda aggregator)
- `cronsim`: Cron parsing for scheduled limits (#222). Parsing only — matching, boundary scanning and the compact encoding are ours (`schedule.py`), because no cron library computes when a *window* closes
- `pip`: Required by `aws-lambda-builders` for dependency resolution
- `questionary`: Interactive prompts for CLI workflows
- `tzdata`: IANA timezone database for `zoneinfo`. A runtime dependency, not a platform assumption — the Lambda runtime image is not guaranteed to ship `/usr/share/zoneinfo`

**Optional extras:**
- `[plot]`: `asciichartpy` for ASCII chart visualization of usage snapshots
- `[dev]`: Testing and development tools (pytest, moto, ruff, mypy, pre-commit, types-gevent) plus `croniter`, the **test-only** oracle the cron matcher is pinned against (#222 §3.1) — never a runtime dependency
- `[docs]`: MkDocs documentation generation
- `[cdk]`: AWS CDK constructs
- `[lambda]`: Lambda Powertools (aws-lambda-powertools), plus `cronsim` and `tzdata` — both Lambda packages vendor `schedule.py` and evaluate schedules from the item
- `[local]`: `docker` for LocalStack container management
- `[bench]`: `docker`, `locust`, `gevent` for load testing and benchmarks

## Releasing

A release is an annotated tag `v<major>.<minor>.<patch>` on a commit of `main` that has a green `AWS E2E` run of the whole suite. The `Release` workflow (`release.yml`) refuses a tag that is not annotated, is not on `main` or has no such run, before it builds anything. Then it builds the package, uploads it to PyPI and opens the GitHub release with its notes.

The `release` skill prepares a release and publishes it. Only a person can start it: when you are asked for a release, tell them to type `/release`. [`docs/agents/release.md`](docs/agents/release.md) says how this repo releases: its versions, notes, gates and checks.

### Replying to PR Review Comments

```bash
gh api repos/{owner}/{repo}/pulls/{pr}/comments \
  -X POST \
  -f body="Your reply" \
  -F in_reply_to={comment_id}
```

- Field is `in_reply_to` (not `in_reply_to_id`)
- Use `-F` for numeric fields, `-f` for strings
- Do NOT pass `commit_id`, `path`, or `position` when replying
