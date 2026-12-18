"""Opt in with pytest -p tests.fixtures.native against LocalStack or AWS."""

import asyncio
import json
import os
from collections import Counter
from functools import wraps
from threading import Lock

import pytest

from zae_limiter import RateLimiter, Repository, SyncRateLimiter, SyncRepository, _native, native
from zae_limiter.models import ShardCollapseResult
from zae_limiter.repository_protocol import SpeculativeFailureReason, SpeculativeResult

_CALLS = pytest.StashKey[Counter[str]]()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item):
    """Count actual PyO3 operations, including calls from asyncio worker threads."""
    counts = item.stash[_CALLS] = Counter()
    lock = Lock()

    def instrument(method):
        @wraps(method)
        def call(self, *args, **kwargs):
            operation = method.__name__
            if operation == "finish":
                rollback = args[0] if args else kwargs["rollback"]
                operation = "rollback" if rollback else "commit"
            try:
                result = method(self, *args, **kwargs)
            except _native.NativeError as exc:
                # Only the category is safe to record. Details may contain API keys.
                with lock:
                    counts[f"{operation}.{exc.args[0]}"] += 1
                raise
            with lock:
                counts[f"{operation}.ok"] += 1
            return result

        return call

    with pytest.MonkeyPatch.context() as patch:
        for cls, methods in (
            (
                _native.Engine,
                ("acquire", "check", "speculative_consume", "raise_shards", "collapse_shards"),
            ),
            (
                _native.Reservation,
                ("consume", "adjust", "release", "finish", "consumed", "details"),
            ),
        ):
            for name in methods:
                patch.setattr(cls, name, instrument(getattr(cls, name)))
        return (yield)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    """A fixture calling Rust cannot satisfy a test body's coverage requirement."""
    result = yield
    counts = item.stash[_CALLS]
    for marker in item.iter_markers("rust_calls"):
        for operation, minimum in marker.kwargs.items():
            actual = counts[f"{operation}.ok"]
            assert actual >= minimum, (
                f"expected at least {minimum} Rust {operation} calls, got {actual}"
            )
    return result


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_makereport(item, call):
    """Keep the three phases separate in JUnit, including zero-call tests."""
    counts = item.stash[_CALLS]
    item.user_properties.append((f"rust_{call.when}", json.dumps(counts, sort_keys=True)))
    counts.clear()


def pytest_terminal_summary(terminalreporter):
    """Read the worker reports on the controller so xdist counts each test once."""
    totals = {}
    for reports in terminalreporter.stats.values():
        for report in reports:
            if getattr(report, "when", None) != "teardown":
                continue
            props = dict(report.user_properties)
            totals[report.nodeid] = sum(
                sum(json.loads(props[f"rust_{phase}"]).values())
                for phase in ("setup", "call", "teardown")
                if f"rust_{phase}" in props
            )
    if totals:
        terminalreporter.write_sep(
            "=", f"Rust called by {sum(map(bool, totals.values()))}/{len(totals)} tests"
        )


@pytest.fixture(scope="session", autouse=True)
def _native_admission(pytestconfig):
    """Keep Python provisioning and admin APIs. Route both data paths through Rust."""
    if not os.getenv("AWS_ENDPOINT_URL") and not pytestconfig.getoption("--run-aws"):
        raise pytest.UsageError(
            "Rust needs a DynamoDB endpoint. Set AWS_ENDPOINT_URL or use --run-aws."
        )

    def client(limiter):
        if not hasattr(limiter, "_native_client"):
            cls = native.RateLimiter if isinstance(limiter, RateLimiter) else native.SyncRateLimiter
            limiter._native_client = cls(
                limiter._repository, speculative_writes=limiter._speculative_writes
            )
        return limiter._native_client

    def repository_engine(repo):
        if not hasattr(repo, "_native_client"):
            cls = native.RateLimiter if isinstance(repo, Repository) else native.SyncRateLimiter
            repo._native_client = cls(repo)
        return repo._native_client._engine

    def speculative_consume(repo, entity_id, resource, consume):
        with native._errors(entity_id):
            reason, item = repository_engine(repo).speculative_consume(entity_id, resource, consume)
        failure = SpeculativeFailureReason(reason) if reason else None
        if item is None:
            return SpeculativeResult(success=False, failure_reason=failure)
        return repo._image_result(
            item,
            repo._deserialize_composite_bucket(item),
            0,
            success=reason is None,
            reason=failure,
            bypassed="bypass" in item,
        )

    def raise_shards(repo, entity_id, resource, current_count):
        with native._errors(entity_id):
            return repository_engine(repo).raise_shards(entity_id, resource, current_count)

    def collapse_shards(repo, entity_id, resource, *, principal=None):
        with native._errors(entity_id):
            before, _, drained = repository_engine(repo).collapse_shards(entity_id, resource)
        return ShardCollapseResult(entity_id, resource, before, drained, 0)

    def asynchronous(operation):
        @wraps(operation)
        async def call(*args, **kwargs):
            return await asyncio.to_thread(operation, *args, **kwargs)

        return call

    with pytest.MonkeyPatch.context() as patch:
        for operation in (speculative_consume, raise_shards, collapse_shards):
            patch.setattr(Repository, operation.__name__, asynchronous(operation))
            patch.setattr(SyncRepository, operation.__name__, operation)
        for cls in (RateLimiter, SyncRateLimiter):
            patch.setattr(cls, "acquire", property(lambda self: client(self).acquire))
            patch.setattr(
                cls, "check_availability", property(lambda self: client(self).check_availability)
            )
        yield
