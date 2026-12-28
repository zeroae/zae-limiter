# Development Setup

This guide covers setting up a local development environment for zae-limiter.

## Prerequisites

- Python 3.11 or 3.12
- [uv](https://docs.astral.sh/uv/) (recommended) or conda
- Docker (for LocalStack integration tests)

## Setup

### Using uv (Recommended)

```bash
git clone --recurse-submodules https://github.com/zeroae/zae-limiter.git
cd zae-limiter
uv sync --all-extras
uv tool install hatch  # Required for sync code generation
```

### Using conda

```bash
git clone --recurse-submodules https://github.com/zeroae/zae-limiter.git
cd zae-limiter
conda create -n zae-limiter python=3.12
conda activate zae-limiter
pip install -e ".[dev]"
pip install hatch  # Required for sync code generation
```

!!! tip "Already cloned?"
    If you cloned without `--recurse-submodules`, run:
    ```bash
    git submodule update --init --recursive
    ```

## Claude Code

This repo plans, builds and reviews with the [zae](https://github.com/zeroae/skills) plugin for
Claude Code. The first session you start in a clone installs it for that clone and tells you to
start a new session. To work without it, turn it off in your clone:

```bash
claude plugin disable zae@zeroae --scope local
```

## Running Tests

```bash
# Run all unit tests
pytest tests/unit/ -v

# Run with coverage
pytest --cov --cov-report=html

# Run specific test file
pytest tests/unit/test_limiter.py -v
```

For integration tests with LocalStack, see the [Testing Guide](testing.md).

## Code Quality

```bash
# Format code
ruff format .

# Lint and auto-fix
ruff check --fix .

# Type checking
mypy
```

Ruff is pinned to one exact version across `pyproject.toml` (build requirements, the `dev`
extra, and the hatch default env), `.pre-commit-config.yaml` and the CI lint workflow, so the
formatter you run locally and the one the commit hook runs agree byte for byte. Running
`ruff format .` over the whole tree is therefore safe: on a clean tree it reformats nothing.
The `check-ruff-pin` hook fails the commit if those declarations ever drift apart.

## Pull Request Titles

Pull requests are squash-merged, so a pull request's title becomes the commit subject on `main`
and its line in the release notes. Title it like this:

```text
fix(bucket): A refill never overflows its capacity
```

The format is in [zae's conventions](https://github.com/zeroae/skills/blob/main/plugins/zae/references/conventions.md).
The type may also be `ci`, `style` or `revert`, and the area in brackets is one of the
[project scopes](https://github.com/zeroae/zae-limiter/blob/main/.claude/rules/release-planning.md#project-scopes).

## Documentation

To preview documentation locally:

```bash
uv run mkdocs serve --livereload --dirty
```

Then open <http://localhost:8000/zae-limiter/> in your browser.

!!! note "Live reload requires `--livereload`"
    Due to a [known issue](https://github.com/squidfunk/mkdocs-material/issues/8478) with Click 8.3.x, the `--livereload` flag must be explicitly passed for automatic browser refresh to work.

## Next Steps

- [LocalStack](localstack.md) - Local AWS development
- [Testing](testing.md) - Test organization and fixtures
- [Architecture](architecture.md) - DynamoDB schema and design decisions
