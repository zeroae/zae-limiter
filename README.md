<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/zeroae/zae-limiter/main/docs/assets/zae-limiter-dark-bg.svg">
    <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/zeroae/zae-limiter/main/docs/assets/zae-limiter-white-bg.svg">
    <img alt="zae-limiter" src="https://raw.githubusercontent.com/zeroae/zae-limiter/main/docs/assets/zae-limiter-white-bg.svg" width="50%">
  </picture>
</p>

[![PyPI version](https://img.shields.io/pypi/v/zae-limiter?style=flat-square)](https://pypi.org/project/zae-limiter/)
[![Conda version](https://img.shields.io/conda/v/conda-forge/zae-limiter?style=flat-square)](https://anaconda.org/conda-forge/zae-limiter)
[![Python versions](https://img.shields.io/pypi/pyversions/zae-limiter?style=flat-square)](https://pypi.org/project/zae-limiter/)
[![License](https://img.shields.io/pypi/l/zae-limiter?style=flat-square)](https://github.com/zeroae/zae-limiter/blob/main/LICENSE)
[![Lint](https://img.shields.io/github/actions/workflow/status/zeroae/zae-limiter/ci-lint.yml?branch=main&style=flat-square&label=lint)](https://github.com/zeroae/zae-limiter/actions/workflows/ci-lint.yml)
[![Tests](https://img.shields.io/github/actions/workflow/status/zeroae/zae-limiter/ci-tests.yml?branch=main&style=flat-square&label=tests)](https://github.com/zeroae/zae-limiter/actions/workflows/ci-tests.yml)
[![codecov](https://img.shields.io/codecov/c/github/zeroae/zae-limiter?style=flat-square)](https://codecov.io/gh/zeroae/zae-limiter)
[![Docs](https://img.shields.io/badge/docs-latest-blue.svg?style=flat-square)](https://zeroae.github.io/zae-limiter/)

A rate limiting library backed by DynamoDB using the token bucket algorithm.

## Installation

```bash
pip install zae-limiter
# or
conda install -c conda-forge zae-limiter
```

## Usage

```python
from zae_limiter import Repository, RateLimiter, SyncRepository, SyncRateLimiter, Limit

# Auto-provisions infrastructure if needed
repo = await Repository.open()
limiter = RateLimiter(repository=repo)

# Sync
sync_repo = SyncRepository.open()
sync_limiter = SyncRateLimiter(repository=sync_repo)

# Define default limits (can be overridden per-entity)
default_limits = [
    Limit.per_minute("rpm", 100),
    Limit.per_minute("tpm", 10_000),
]

async with limiter.acquire(
    entity_id="api-key-123",
    resource="gpt-4",
    limits=default_limits,  # Multiple limits in a single atomic transaction
    consume={"rpm": 1, "tpm": 500},  # Estimate tokens upfront
) as lease:
    response = await call_llm()
    # Reconcile actual usage (can go negative for post-hoc adjustment)
    await lease.adjust(tpm=response.usage.total_tokens - 500)
    # Tokens written to DynamoDB on enter | Rolled back on exception

# Hierarchical entities: create project with stored limits, then API key under it
await limiter.create_entity(entity_id="proj-1", name="Production")
await limiter.set_limits("proj-1", [Limit.per_minute("tpm", 100_000)])  # Project-level
await limiter.create_entity(entity_id="api-key-456", parent_id="proj-1", cascade=True)

# cascade is an entity property — acquire() auto-cascades to parent
with sync_limiter.acquire(
    entity_id="api-key-456",
    resource="gpt-4",
    limits=default_limits,
    consume={"rpm": 1, "tpm": 500},
):
    call_api()

# Multi-tenant: each tenant gets an isolated namespace
tenant_repo = await Repository.open("tenant-alpha")
tenant_limiter = RateLimiter(repository=tenant_repo)

# Cleanup (removes all data)
await repo.delete_stack()
```

## Rust and the native Python wheel (preview)

The [Rust crate](crates/zae-limiter/README.md) implements admission and lease
accounting against the same DynamoDB table. The existing Python API and CLI
are included in the mixed wheel. To try the Rust engine, change the limiter
import to `zae_limiter.native` and pass an existing repository.

```python
from zae_limiter import Limit, SyncRepository
from zae_limiter.native import SyncRateLimiter

repo = SyncRepository.connect("default", stack="zae-limiter")
limiter = SyncRateLimiter(repository=repo)
with limiter.acquire("key-123", "chat", {"rpm": 1}, limits=[Limit.per_minute("rpm", 60)]):
    pass
repo.close()
```

The async equivalent uses `zae_limiter.native.RateLimiter`, `Repository` and
`async with`. Both clients support `also`, `lease.resource(...)`, `consume`,
`adjust`, `release` and `check_availability`. They use the repository's
resolved table, namespace, region and endpoint. The Rust SDK resolves AWS
credentials independently. Both clients support sharded buckets and
time-varying limits using existing `Limit.with_schedule` definitions. The
Rust crate provides async and blocking APIs over the same engine. Keep using
the Python repository for provisioning and configuration changes.

Build from the repository root with a current stable Rust toolchain,
Python 3.11+ and Maturin 1.12 or later.

```bash
cargo test --locked
cargo package --locked -p zae-limiter
maturin build --locked --release
python -m pip install target/wheels/zae_limiter-*.whl
```

The [release workflow](.github/workflows/release.yml) builds CPython 3.11+
stable ABI wheels for Linux (manylinux2014), macOS and Windows on x86-64
and ARM64. A single `pip install zae-limiter` selects a compatible wheel.
Hatch supplies a pure Python wheel and source archive for environments
without a matching native wheel. The default imports still select Python.
The [native CI workflow](.github/workflows/ci-native.yml) tests both clients
against the same DynamoDB Local table.

To rehearse a release, run **Release** manually in GitHub Actions. The
workflow installs each wheel on its target platform and checks all eight
distributions before uploading the `dist` artifact. Only pushing an annotated
Python version tag publishes that artifact to PyPI and GitHub Releases.
Use the Cargo workspace version in Python notation, for example
`v0.19.0a1` for `0.19.0-alpha.1`. The `crate-v*` tags are independent.

To exercise existing integration and end-to-end tests through Rust, load
the opt-in pytest plugin in a development environment with LocalStack
running. Python provisions the tables and configures the limits. Rust handles
admission, availability, leases, direct single-bucket speculative writes,
shard raises and collapses.

```bash
maturin develop --release --locked
AWS_ENDPOINT_URL=http://localhost:4566 AWS_DEFAULT_REGION=us-east-1 \
  AWS_ACCESS_KEY_ID=test AWS_SECRET_ACCESS_KEY=test \
  python -m pytest -o addopts='' -p tests.fixtures.native -q \
    tests/integration/test_repository.py::TestSpeculativeConsume \
    tests/integration/test_fill_instant_fast_path.py \
    tests/integration/test_bucket_sharding.py tests/integration/test_shard_raise.py \
    tests/integration/test_schedule_failure.py tests/integration/test_multi_resource_and_move.py \
    tests/e2e/test_session_quotas.py::TestSessionQuotaWithoutTheAggregator
```

Without the plugin pytest uses the original Python implementation. The Rust
SDK needs a network endpoint, so in-process Moto tests stay on Python.

To measure which AWS tests actually call Rust, use a profile authorized to
create disposable test stacks in `us-east-1`. Clear any local endpoint overrides
first. These tests create billable AWS resources.

```bash
python -m pytest -o addopts='' -p tests.fixtures.native --run-aws -m aws \
  -n 6 --dist loadscope --junitxml=target/aws-native.xml tests/e2e
```

The plugin prints how many tests called the extension. JUnit records JSON
counters for each phase that ran in `rust_setup`, `rust_call` and `rust_teardown`.
For example, `{"acquire.ok": 2, "acquire.exceeded": 1}` records two admissions
and one rejection. Empty counters in all three phases mean no observed Rust
operations. The counts measure calls across the Python/Rust boundary. One
call can make several DynamoDB requests. For a direct speculative attempt,
`speculative_consume.ok` includes both admitted and conditionally rejected
results returned by Rust.

Tests marked with `rust_calls` require the named operations in the test body
when the plugin is enabled. Calls made in fixtures do not count toward these
requirements. The retry test also records the Rust SDK's operations and
error codes to verify the two conditional writes without an intervening read.

## Documentation

**[Full Documentation](https://zeroae.github.io/zae-limiter/)**

| Guide | Description |
|-------|-------------|
| [Getting Started](https://zeroae.github.io/zae-limiter/getting-started/) | Installation, first deployment |
| [Basic Usage](https://zeroae.github.io/zae-limiter/guide/basic-usage/) | Rate limiting patterns, error handling |
| [Hierarchical Limits](https://zeroae.github.io/zae-limiter/guide/hierarchical/) | Parent/child entities, cascade mode |
| [LLM Integration](https://zeroae.github.io/zae-limiter/guide/llm-integration/) | Token estimation and reconciliation |
| [CLI Reference](https://zeroae.github.io/zae-limiter/cli/) | Deploy, status, delete commands |
| [Multi-Tenant Guide](https://zeroae.github.io/zae-limiter/infra/production/#multi-tenant-deployments) | Namespace isolation, per-tenant IAM |
| [Production Guide](https://zeroae.github.io/zae-limiter/infra/production/) | Security, monitoring, cost |

## Production Deployment

The default deployment includes CloudWatch alarms and usage aggregation. For production, add data recovery and alert routing:

```bash
zae-limiter deploy --name my-app --region us-east-1 \
    --pitr-recovery-days 7 \
    --alarm-sns-topic arn:aws:sns:us-east-1:123456789012:alerts
```

For security best practices, multi-region considerations, and cost estimation, see the [Production Guide](https://zeroae.github.io/zae-limiter/infra/production/).

## Contributing

```bash
git clone https://github.com/zeroae/zae-limiter.git && cd zae-limiter
uv sync --all-extras
pytest
```

See the [Contributing Guide](https://zeroae.github.io/zae-limiter/contributing/) for development setup, testing, and architecture details.

## License

MIT
