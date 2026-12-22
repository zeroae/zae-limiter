"""A cascade's fast-path pair run on workers shares its caller's state (#869, #870).

The sync twin's unit tests run in serial mode, where both writes share the
caller's context. In threadpool mode each write runs on a pool thread, and in
gevent mode on a greenlet. Neither inherits the caller's context variables,
so the ledger of landed debits and the acquire's write budget have to reach
the worker by another route.
"""

import warnings

import pytest

from tests.unit.test_sync_limiter import (
    _a_cascade,
    _bucket_of,
    _consumed_by_limit,
    _Interrupt,
    _tokens_consumed,
)
from zae_limiter import RateLimiterUnavailable
from zae_limiter.fill_instant import WriteBudget
from zae_limiter.sync_repository import SyncRepository


@pytest.fixture(params=["threadpool", "gevent"])
def on_workers(request, sync_limiter):
    """The sync limiter with its cascade pair on pool threads or greenlets."""
    mode = request.param
    if mode == "gevent":
        pytest.importorskip("gevent")
    repo = sync_limiter._repository
    with warnings.catch_warnings():
        # Greenlets without monkey-patching run one after the other, which is
        # all this needs: each still has a context of its own.
        warnings.simplefilter("ignore")
        repo._executor_fn = SyncRepository._resolve_parallel_mode(mode)
    repo._parallel_mode = mode
    yield sync_limiter
    repo._cleanup_thread_pool()


def test_the_parents_write_raises_and_the_child_is_refunded(on_workers):
    faults = _a_cascade(on_workers)
    before = _tokens_consumed(on_workers, "user")
    faults.lose("UpdateItem", match=_bucket_of("org"), status=500, land=False)

    with pytest.raises(RateLimiterUnavailable):
        with on_workers.acquire("user", "gpt-4", {"rpm": 40}):
            pytest.fail("the parent's write raised: no lease")

    assert _tokens_consumed(on_workers, "user") == before


def test_interrupted_while_the_parents_soft_limit_is_debited(on_workers):
    """The parent's admitting write landed on a worker, which then raised."""
    _a_cascade(on_workers, soft="org")
    repo = on_workers._repository
    before = _consumed_by_limit(on_workers)

    def debit(*args, **kwargs):
        raise _Interrupt

    repo._debit_fill_pair = debit
    with pytest.raises(_Interrupt):
        with on_workers.acquire("user", "gpt-4", {"rpm": 40, "tpm": 40}):
            pytest.fail("an interrupted acquire must not yield a lease")

    assert _consumed_by_limit(on_workers) == before


def test_both_writes_draw_on_the_acquires_write_budget(on_workers):
    """One budget per acquire (ADR-154): the child's write and the parent's
    each spend from the one their caller passed."""
    _a_cascade(on_workers)
    budget = WriteBudget()

    result = on_workers._repository.speculative_consume(
        "user", "gpt-4", {"rpm": 1}, write_budget=budget
    )

    assert result.success
    assert budget.sent == 2
