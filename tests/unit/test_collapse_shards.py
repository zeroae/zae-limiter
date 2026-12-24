"""``Repository.collapse_shards`` collapses an over-sharded bucket to one shard (ADR-157, #747).

Shard 0 and then every other shard are closed with a fence that never lapses.
One write then flips shard 0 to ``shard_count = 1`` under a newer bucket
generation and folds in what every closed shard's dripping limits held, or owe
(#859, #874). Later transactions only delete the closed shards, up to 16 each:
a balance is never lost and never counted twice, wherever the call stops.
"""

import contextlib
import re
from typing import Any
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError

from tests.fixtures.lost_reply import ReplyFaults
from tests.fixtures.sharding import pinned_shard
from tests.unit.test_shard_raise import (
    QUOTA,
    RESOURCE,
    RPM,
    TPM,
    _balances,
    _item,
    _key,
    _spend_on,
    clock,  # noqa: F401  (fixture)
)
from zae_limiter import (
    Limit,
    RateLimiter,
    RateLimiterUnavailable,
    RateLimitExceeded,
    Repository,
    ScheduleEntry,
    ShardCollapseResult,
    fill_instant,
    repository,
    schedule,
    schema,
    shard_lower,
    shard_raise,
)
from zae_limiter.exceptions import VersionMismatchError
from zae_limiter.models import AuditAction


async def _sharded(limiter, clock, count: int, limits=(RPM, TPM)) -> Any:  # noqa: F811
    """A bucket raised to ``count`` shards, each spent on unevenly."""
    repo = limiter._repository
    await repo.set_limits("e1", list(limits), resource=RESOURCE)
    current = 1
    names = {limit.name for limit in limits}

    async def spend(shard: int, **consume: int) -> None:
        named = {name: amount for name, amount in consume.items() if name in names}
        await _spend_on(limiter, "e1", shard, **named)

    await spend(0, rpm=1, tpm=1)
    while current < count:
        current = await repo.raise_shards("e1", RESOURCE, current)
        for shard in range(current):
            await spend(shard, rpm=1 + shard, tpm=37 * (shard + 1))
    clock.now += 1_234
    return repo


async def _emptied(limiter, clock, count: int) -> None:  # noqa: F811
    """An ``rpm``-only bucket of ``count`` shards, every one spent to zero."""
    repo = limiter._repository
    await repo.set_limits("e1", [RPM], resource=RESOURCE)
    await _spend_on(limiter, "e1", 0, rpm=1000 - 1000 // count * (count - 1))
    current = 1
    while current < count:
        current = await repo.raise_shards("e1", RESOURCE, current)
    for shard, balance in enumerate(await _balances(repo, "e1", "rpm", count, clock.now)):
        if balance:
            await _spend_on(limiter, "e1", shard, rpm=balance // 1000)
    assert await _balances(repo, "e1", "rpm", count, clock.now) == [0] * count


WRITES = ("UpdateItem", "PutItem", "DeleteItem", "TransactWriteItems")
# An error no retry policy re-sends: the call ends there, as a killed process does.
KILLED = {"status": 400, "code": "ProcessKilled"}


@pytest.fixture
async def faults(limiter):
    """Every send of the limiter's client, with DynamoDB's answer to a re-sent transaction."""
    faults = ReplyFaults(await limiter._repository._get_client(), idempotent_transactions=True)
    yield faults
    faults.restore()


def _cancelled(*codes: str) -> ClientError:
    """A cancelled transaction, one reason per item."""
    return ClientError(
        {
            "Error": {"Code": "TransactionCanceledException", "Message": "cancelled"},
            "CancellationReasons": [{"Code": code} for code in codes],
        },
        "TransactWriteItems",
    )


def _nth_write(n: int):
    """A matcher accepting only the ``n``-th write it is asked about (0-based)."""
    seen = iter(range(10**9))
    return lambda _body: next(seen) == n


def _kill_write(faults: ReplyFaults, n: int, *, land: bool) -> None:
    """End the call at its ``n``-th write: before it reaches DynamoDB, or after it landed."""
    match = _nth_write(n)
    for operation in WRITES:
        faults.lose(operation, land=land, match=match, **KILLED)


def _writes(faults: ReplyFaults) -> list[tuple[str, dict[str, Any]]]:
    return [(name, body) for name, body in faults.sends if name in WRITES]


async def _total(repo, name: str, count: int, now_ms: int) -> int:
    """Every existing shard's balance of ``name``, summed, in millitokens."""
    return sum(b for b in await _balances(repo, "e1", name, count, now_ms) if b is not None)


async def _two_shards(limiter, clock, limit: Limit = RPM) -> Any:  # noqa: F811
    """``rpm`` 1000/min on two shards holding 500 and 499."""
    repo = limiter._repository
    await repo.set_limits("e1", [limit], resource=RESOURCE)
    await _spend_on(limiter, "e1", 0, rpm=1)
    clock.now += 60  # full again; a collapse's generation is then its own clock reading
    await _spend_on(limiter, "e1", 0, rpm=1)
    assert await repo.raise_shards("e1", RESOURCE, 1) == 2
    assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500_000, 499_000]
    return repo


def _deletes(body: dict[str, Any]) -> bool:
    """A drain: a transaction that deletes closed shards."""
    return any("Delete" in write for write in body["TransactItems"])


def _flips_alone(body: dict[str, Any]) -> bool:
    """The flip of a closed shard 0: a transaction of its own."""
    writes = body["TransactItems"]
    return len(writes) == 1 and "Update" in writes[0]


async def _stop_before_the_flip(repo, faults: ReplyFaults) -> None:
    """Run a collapse killed with every shard closed, before its flip is sent."""
    faults.lose("TransactWriteItems", land=False, match=_flips_alone, **KILLED)
    with pytest.raises(ClientError, match="ProcessKilled"):
        await repo.collapse_shards("e1", RESOURCE)
    faults.clear()


async def _stop_after_the_flip(repo, faults: ReplyFaults) -> None:
    """Run a collapse killed once its flip landed, before any shard is deleted."""
    faults.lose("TransactWriteItems", land=False, match=_deletes, **KILLED)
    with pytest.raises(ClientError, match="ProcessKilled"):
        await repo.collapse_shards("e1", RESOURCE)


STOPS = pytest.mark.parametrize(
    "stop",
    [_stop_before_the_flip, _stop_after_the_flip],
    ids=["before-the-flip", "after-the-flip"],
)


@contextlib.asynccontextmanager
async def _another_process(clock):  # noqa: F811
    """A limiter with its own caches on the same table and clock."""
    repo = await Repository.open(stack="test-rate-limits")
    repo._now_ms = lambda: clock.now
    async with RateLimiter(repository=repo) as other:
        yield other


async def _admitted(limiters, shards) -> int:
    """Tokens of ``rpm`` the limiters admit between them before every one refuses."""
    total = 0
    for step in (50, 1):
        open_ = True
        while open_:
            open_ = False
            for limiter, shard in zip(limiters, shards, strict=True):
                try:
                    with pinned_shard(shard):
                        async with limiter.acquire("e1", RESOURCE, consume={"rpm": step}):
                            total += step
                            open_ = True
                except RateLimitExceeded:
                    pass
    return total


class TestTheTicketsTable:
    """#859's five cases: ``rpm`` 1000/min on two shards, a frozen clock."""

    async def test_spent_shards_admit_one_minute_of_refill_after_a_stopped_collapse(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
    ) -> None:
        """1500 on main: the closed shard kept admitting its own refill."""
        repo = await _two_shards(limiter, clock)
        async with _another_process(clock) as warm, _another_process(clock) as fresh:
            # The warm process saw both shards before the collapse.
            for shard in (0, 1):
                with pinned_shard(shard):
                    async with warm.acquire("e1", RESOURCE, consume={"rpm": 1}):
                        pass
            await _spend_on(limiter, "e1", 0, rpm=499)
            await _spend_on(limiter, "e1", 1, rpm=498)
            assert await _balances(repo, "e1", "rpm", 2, clock.now) == [0, 0]

            await _stop_after_the_flip(repo, faults)
            clock.now += 60_000

            assert await _admitted((fresh, warm), (0, 1)) == 1000

    @STOPS
    async def test_balances_survive_a_collapse_killed_before_its_drain(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
        stop,
    ) -> None:
        """500 on main: the deleted shard's 499 were never moved."""
        repo = await _two_shards(limiter, clock)
        await stop(repo, faults)

        result = await repo.collapse_shards("e1", RESOURCE)

        assert (result.drained, result.remaining) == (1, 0)
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [999_000, None]

    @STOPS
    async def test_a_debt_survives_a_collapse_killed_before_its_drain(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
        stop,
    ) -> None:
        """0.5 on main: the debt went with the deleted shard."""
        repo = await _two_shards(limiter, clock)
        await _spend_on(limiter, "e1", 0, rpm=500)
        with pinned_shard(1):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 499}) as lease:
                await lease.adjust(rpm=300)
        clock.now += 60
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500, -299_500]

        await stop(repo, faults)
        await repo.collapse_shards("e1", RESOURCE)

        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [-299_000, None]

    async def test_a_lease_opened_before_the_collapse_returns_its_tokens(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        """699 on main: the refund found another generation and was dropped."""
        repo = await _two_shards(limiter, clock)
        with pytest.raises(RuntimeError, match="the work failed"):
            with pinned_shard(1):
                async with limiter.acquire("e1", RESOURCE, consume={"rpm": 300}):
                    await repo.collapse_shards("e1", RESOURCE)
                    raise RuntimeError("the work failed")

        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [999_000, None]

    async def test_a_busy_shard_the_index_does_not_list_is_still_drained(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        """drained=0, remaining=0 on main, with the shard still there."""
        repo = await _two_shards(limiter, clock)
        client = await repo._get_client()
        real = client.transact_write_items
        conflicts = [1]

        async def conflicted_once(**kwargs):
            if _deletes(kwargs) and conflicts:
                conflicts.pop()
                raise _cancelled("None", "TransactionConflict")
            return await real(**kwargs)

        async def lists_nothing(_entity_id, _resource):
            return []

        with patch.object(client, "transact_write_items", conflicted_once):
            with patch.object(repo, "_discover_entity_bucket_pks", lists_nothing):
                result = await repo.collapse_shards("e1", RESOURCE)

        assert result == ShardCollapseResult("e1", RESOURCE, 2, 1, 0)
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [999_000, None]


async def _uneven(limiter, clock, entity_id: str) -> int:  # noqa: F811
    """Four shards of ``entity_id`` holding 100, 100, -100 and 100 of ``rpm``; their sum."""
    repo = limiter._repository
    await repo.set_limits(entity_id, [RPM, TPM], resource=RESOURCE)
    await _spend_on(limiter, entity_id, 0, rpm=1, tpm=1)
    clock.now += 60
    count = 1
    while count < 4:
        count = await repo.raise_shards(entity_id, RESOURCE, count)
    for shard, balance in enumerate(await _balances(repo, entity_id, "rpm", 4, clock.now)):
        with pinned_shard(shard):
            async with limiter.acquire(
                entity_id, RESOURCE, consume={"rpm": balance // 1000 - 100, "tpm": 20_000}
            ) as lease:
                if shard == 2:
                    await lease.adjust(rpm=200)
    balances = await _balances(repo, entity_id, "rpm", 4, clock.now)
    assert [b // 1000 for b in balances] == [100, 100, -100, 100]
    return sum(balances)


async def _assert_collapsed(repo, entity_id: str, count: int) -> dict[str, Any]:
    """Shard 0 is the bucket's only item and records no unfinished collapse."""
    for shard in range(1, count):
        assert await _item(repo, entity_id, shard) is None
    shard0 = await _item(repo, entity_id, 0)
    assert shard0 is not None
    assert shard0["shard_count"] == {"N": "1"}
    assert schema.BUCKET_FIELD_RAISE not in shard0
    assert schema.BUCKET_FIELD_DRAIN_COUNT not in shard0
    return shard0


class TestInterrupted:
    """A collapse stopped at any write loses nothing and applies nothing twice (#859)."""

    # Shard 0 closed, the fences, the flip, two drains, the finished stamp, the audit event.
    ONE_BATCH = ["UpdateItem"] + ["TransactWriteItems"] * 4 + ["UpdateItem", "PutItem"]
    TWO_BATCHES = ["UpdateItem"] + ["TransactWriteItems"] * 5 + ["UpdateItem", "PutItem"]

    @pytest.fixture(params=[(64, ONE_BATCH), (2, TWO_BATCHES)], ids=["one-batch", "two-batches"])
    def small_batches(self, request, monkeypatch) -> list[str]:
        """Two drain transactions for three shards, and one or two fence ones."""
        batch, writes = request.param
        monkeypatch.setattr(shard_lower, "FENCE_BATCH", batch)
        monkeypatch.setattr(repository, "_DRAIN_CHUNK", 2)
        return writes

    async def _writes_of_a_collapse(self, limiter, clock, faults, expected) -> int:  # noqa: F811
        await _uneven(limiter, clock, "clean")
        faults.sends.clear()
        await limiter._repository.collapse_shards("clean", RESOURCE)
        assert [name for name, _body in _writes(faults)] == expected
        return len(expected)

    @pytest.mark.parametrize("land", [False, True], ids=["before-the-write", "after-it-landed"])
    async def test_a_rerun_finishes_a_collapse_killed_at_any_write(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
        small_batches,
        land,
    ) -> None:
        repo = limiter._repository
        await repo.collapse_shards("warm-up", RESOURCE)  # the version gate's one-time write
        for kill in range(await self._writes_of_a_collapse(limiter, clock, faults, small_batches)):
            entity_id = f"e{kill}"
            before = await _uneven(limiter, clock, entity_id)
            _kill_write(faults, kill, land=land)
            with contextlib.suppress(ClientError):  # the audit write's failure is not raised
                await repo.collapse_shards(entity_id, RESOURCE)
            faults.clear()
            clock.now += 5_000

            result = await repo.collapse_shards(entity_id, RESOURCE)

            assert result.remaining == 0, kill
            await _assert_collapsed(repo, entity_id, 4)
            (after,) = await _balances(repo, entity_id, "rpm", 1, clock.now)
            # Five seconds at the whole rate, wherever the flip fell in them;
            # each re-expression floors by under one unit per shard.
            refill = 1000 * 1000 * 5_000 // 60_000
            assert before + refill - 8 <= after <= before + refill, kill

    async def test_a_lost_reply_does_not_stop_a_collapse(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
        small_batches,
    ) -> None:
        """The SDK sends the write again: DynamoDB answers a repeated transaction."""
        repo = limiter._repository
        await repo.collapse_shards("warm-up", RESOURCE)
        for lost in range(await self._writes_of_a_collapse(limiter, clock, faults, small_batches)):
            entity_id = f"e{lost}"
            before = await _uneven(limiter, clock, entity_id)
            match = _nth_write(lost)
            for operation in WRITES:
                faults.lose(operation, match=match)

            result = await repo.collapse_shards(entity_id, RESOURCE)

            faults.clear()
            assert (result.from_count, result.drained, result.remaining) == (4, 3, 0), lost
            await _assert_collapsed(repo, entity_id, 4)
            (after,) = await _balances(repo, entity_id, "rpm", 1, clock.now)
            assert before - 8 <= after <= before, lost


class TestALostDrainReply:
    """#874: a drain that landed and whose reply was lost is counted, its balance kept once.

    moto applies a re-sent transaction again where DynamoDB answers its token,
    so here the second send is cancelled on the shard it no longer finds: the
    worst a client can see.
    """

    @pytest.fixture
    async def resending(self, limiter):
        faults = ReplyFaults(await limiter._repository._get_client())
        faults.lose("TransactWriteItems", match=_deletes)
        yield faults
        faults.restore()

    async def test_a_balance_is_folded_once(self, limiter, clock, resending) -> None:  # noqa: F811
        repo = await _two_shards(limiter, clock)

        result = await repo.collapse_shards("e1", RESOURCE)

        assert resending.count("TransactWriteItems", _deletes) == 2
        assert result == ShardCollapseResult("e1", RESOURCE, 2, 1, 0)
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [999_000, None]
        await _assert_collapsed(repo, "e1", 2)

    async def test_a_debt_is_folded_once(self, limiter, clock, resending) -> None:  # noqa: F811
        repo = await _two_shards(limiter, clock)
        with pinned_shard(1):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 499}) as lease:
                await lease.adjust(rpm=300)
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500_000, -300_000]

        result = await repo.collapse_shards("e1", RESOURCE)

        assert result.drained == 1
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [200_000, None]

    async def test_a_shard_never_created_is_absent_and_counts_for_nothing(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        """A doubling writes the count on shard 0 alone: shard 1 is created by whoever draws it."""
        repo = limiter._repository
        await repo.set_limits("e1", [Limit.quota("rpd", 1000, cron="0 0 * * *")], resource=RESOURCE)
        with pinned_shard(0):
            async with limiter.acquire("e1", RESOURCE, consume={"rpd": 1}):
                pass
        assert await repo.bump_shard_count("e1", RESOURCE, 1) == 2
        assert await _item(repo, "e1", 1) is None

        result = await repo.collapse_shards("e1", RESOURCE)

        assert result == ShardCollapseResult("e1", RESOURCE, 2, 0, 0)
        await _assert_collapsed(repo, "e1", 2)


class TestTheCollapse:
    async def test_it_leaves_one_shard_holding_every_balance(self, limiter, clock) -> None:  # noqa: F811
        repo = await _sharded(limiter, clock, 8)
        before = {
            name: sum(b for b in await _balances(repo, "e1", name, 8, clock.now) if b is not None)
            for name in ("rpm", "tpm")
        }

        result = await repo.collapse_shards("e1", RESOURCE, principal="ops")

        assert result == ShardCollapseResult("e1", RESOURCE, 8, 7, 0)
        for shard in range(1, 8):
            assert await _item(repo, "e1", shard) is None
        shard0 = await _item(repo, "e1", 0)
        assert shard0 is not None
        assert shard0["shard_count"] == {"N": "1"}
        assert int(shard0[schema.BUCKET_FIELD_SGEN]["N"]) > 0
        for name in ("rpm", "tpm"):
            (after,) = await _balances(repo, "e1", name, 1, clock.now)
            # Exact, but for the floor each re-expression rounds toward the
            # smaller balance (fewer than one unit per shard).
            assert after is not None
            assert before[name] - 8 <= after <= before[name]
        events = await repo.get_audit_events("e1")
        assert [e.action for e in events][0] == AuditAction.BUCKET_SHARDS_COLLAPSED
        assert events[0].details == {"from_count": 8, "drained": 7, "remaining": 0}
        assert events[0].principal == "ops"

    async def test_wcu_starts_full_and_usage_is_not_rewritten(self, limiter, clock) -> None:  # noqa: F811
        repo = await _sharded(limiter, clock, 4)
        tc = {
            name: int((await _item(repo, "e1", 0))[schema.bucket_attr(name, "tc")]["N"])
            for name in ("rpm", "tpm")
        }
        await repo.collapse_shards("e1", RESOURCE)
        (wcu,) = await _balances(repo, "e1", schema.WCU_LIMIT_NAME, 1, clock.now)
        assert wcu == schema.WCU_LIMIT_CAPACITY * 1000
        shard0 = await _item(repo, "e1", 0)
        for name, before in tc.items():
            assert int(shard0[schema.bucket_attr(name, "tc")]["N"]) == before

    async def test_a_bucket_that_is_one_shard_or_missing_is_left_alone(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        repo = limiter._repository
        assert await repo.collapse_shards("e1", RESOURCE) == ShardCollapseResult(
            "e1", RESOURCE, 0, 0, 0
        )
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        before = await _item(repo, "e1", 0)
        assert await repo.collapse_shards("e1", RESOURCE) == ShardCollapseResult(
            "e1", RESOURCE, 1, 0, 0
        )
        assert await _item(repo, "e1", 0) == before

    async def test_a_client_that_cached_the_old_count_recovers(self, limiter, clock) -> None:  # noqa: F811
        """The gap the 2026-10-24 comment found: a running client undid the repair."""
        repo = await _sharded(limiter, clock, 8)
        key = (repo._namespace_id, "e1", RESOURCE)
        before = repo._bucket_generations[key]
        await repo.collapse_shards("e1", RESOURCE)
        assert repo._bucket_generations[key] > before
        # A process still believing the bucket has 8 shards, in the generation
        # it had them (what it cached before the collapse).
        repo._adopt_bucket_generation("e1", RESOURCE, 8, before)

        with pinned_shard(5):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 1}):
                pass

        for shard in range(1, 8):
            assert await _item(repo, "e1", shard) is None, "the guard stopped the recreate"

    async def test_a_calendar_quota_starts_a_fresh_period(self, limiter, clock) -> None:  # noqa: F811
        repo = await _sharded(limiter, clock, 4, limits=(RPM, QUOTA))
        await repo.collapse_shards("e1", RESOURCE)
        shard0 = await _item(repo, "e1", 0)
        assert shard0[schema.bucket_attr("rpd", "tk")] == {"N": str(500 * 1000)}
        assert shard0[schema.bucket_attr("rpd", "gc")] == {"N": "1"}
        assert shard0[schema.bucket_attr("rpd", "rn")] == {"N": "1"}
        assert schema.bucket_attr("rpd", "tu") not in shard0
        assert shard0[schema.BUCKET_FIELD_VU] == {"N": "0"}

    async def test_a_session_quota_ends_its_window(self, limiter, clock) -> None:  # noqa: F811
        from datetime import timedelta

        session = Limit.quota("sess", 400, reset_after=timedelta(hours=1))
        repo = await _sharded(limiter, clock, 4, limits=(RPM, session))
        await repo.collapse_shards("e1", RESOURCE)
        shard0 = await _item(repo, "e1", 0)
        ws = int(shard0[schema.bucket_attr("sess", "ws")]["N"])
        assert ws <= clock.now - 3_600_000
        assert shard0[schema.bucket_attr("sess", "wa")] == {"N": str(ws)}
        assert schema.bucket_attr("sess", "wtc") not in shard0
        # The next request opens a fresh window at the whole share.
        async with limiter.acquire("e1", RESOURCE, consume={"sess": 400}):
            pass

    async def test_usage_is_not_rewritten_when_a_debt_moves(self, limiter, clock) -> None:  # noqa: F811
        repo = await _sharded(limiter, clock, 4)
        with pinned_shard(2):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 1}) as lease:
                await lease.adjust(rpm=5000)
        before = await _total(repo, "rpm", 4, clock.now)
        assert before < 0
        tc = (await _item(repo, "e1", 0))[schema.bucket_attr("rpm", "tc")]

        await repo.collapse_shards("e1", RESOURCE)

        (after,) = await _balances(repo, "e1", "rpm", 1, clock.now)
        assert before - 8 <= after <= before + 8
        assert (await _item(repo, "e1", 0))[schema.bucket_attr("rpm", "tc")] == tc


async def _closed(limiter, clock, faults) -> Any:  # noqa: F811
    """Two shards of ``rpm``, the collapse stopped after its flip: 999, and shard 1 closed."""
    repo = await _two_shards(limiter, clock)
    await _stop_after_the_flip(repo, faults)
    assert schema.collapse_fenced(await _item(repo, "e1", 1))
    return repo


class TestBetweenTheFlipAndTheDrain:
    """The flip moved every balance: nothing done to shard 0 before the drain counts one twice."""

    async def test_a_minute_of_spending_admits_nothing_twice(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
    ) -> None:
        """1499 admitted against 1000 when the 499 were moved by the drain."""
        repo = await _closed(limiter, clock, faults)
        clock.now += 60_000
        await _spend_on(limiter, "e1", 0, rpm=1000)

        result = await repo.collapse_shards("e1", RESOURCE)

        assert (result.drained, result.remaining) == (1, 0)
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [0, None]

    async def test_a_refund_on_shard_zero_is_not_lifted_again(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
    ) -> None:
        """1300 when the drain moved the 499 after the refund had landed."""
        repo = await _two_shards(limiter, clock)
        with pytest.raises(RuntimeError, match="the work failed"):
            with pinned_shard(0):
                async with limiter.acquire("e1", RESOURCE, consume={"rpm": 300}):
                    await _stop_after_the_flip(repo, faults)
                    await _spend_on(limiter, "e1", 0, rpm=699)
                    raise RuntimeError("the work failed")
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [300_000]

        await repo.collapse_shards("e1", RESOURCE)

        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [300_000, None]

    async def test_a_reset_is_not_topped_by_the_drain(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
    ) -> None:
        """1499: a full bucket and then the closed shard's 499."""
        repo = await _closed(limiter, clock, faults)
        await _spend_on(limiter, "e1", 0, rpm=999)
        await repo.reset_bucket("e1", RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1000)

        await repo.collapse_shards("e1", RESOURCE)

        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [0, None]

    async def test_a_top_up_is_not_topped_by_the_drain(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
    ) -> None:
        repo = await _closed(limiter, clock, faults)
        await _spend_on(limiter, "e1", 0, rpm=999)
        await repo.top_up("e1", RESOURCE, {"rpm": 600})

        await repo.collapse_shards("e1", RESOURCE)

        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [600_000, None]

    async def test_a_limit_raised_and_restored_is_not_topped_by_the_drain(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
    ) -> None:
        """1166: the refill at the doubled rate, and then the closed shard's balance."""
        repo = await _closed(limiter, clock, faults)
        await _spend_on(limiter, "e1", 0, rpm=999)
        await repo.set_limits("e1", [Limit.per_minute("rpm", 2000)], resource=RESOURCE)
        clock.now += 6_000  # 200 tokens at the doubled rate
        await repo.set_limits("e1", [RPM], resource=RESOURCE)

        await repo.collapse_shards("e1", RESOURCE)

        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [200_000, None]


@pytest.fixture
def one_fence_a_transaction(monkeypatch) -> None:
    """One sibling fenced a transaction, so a walk can be stopped between two of them."""
    monkeypatch.setattr(shard_lower, "FENCE_BATCH", 1)


def _fences(body: dict[str, Any]) -> bool:
    """A batch of a walk: sibling fences behind a check of shard 0."""
    return "ConditionCheck" in body["TransactItems"][0] and not _deletes(body)


async def _four_shards(limiter, clock) -> Any:  # noqa: F811
    """``rpm`` 1000/min on four shards of 250."""
    repo = limiter._repository
    await repo.set_limits("e1", [RPM], resource=RESOURCE)
    await _spend_on(limiter, "e1", 0, rpm=1)
    clock.now += 60
    count = 1
    while count < 4:
        count = await repo.raise_shards("e1", RESOURCE, count)
    assert await _balances(repo, "e1", "rpm", 4, clock.now) == [250_000] * 4
    return repo


async def _stop_mid_walk(repo, faults: ReplyFaults) -> None:
    """Run a collapse killed with shards 0 and 1 closed and nothing flipped."""
    seen = iter(range(10**9))
    faults.lose(
        "TransactWriteItems",
        land=False,
        match=lambda body: _fences(body) and next(seen) == 1,
        **KILLED,
    )
    with pytest.raises(ClientError, match="ProcessKilled"):
        await repo.collapse_shards("e1", RESOURCE)
    closed = [schema.collapse_fenced(await _item(repo, "e1", shard)) for shard in range(4)]
    assert closed == [True, True, False, False]


class TestALargeBucket:
    @pytest.fixture
    def cheap_transactions(self, monkeypatch) -> None:
        """moto copies the whole table once per item of a transaction, to undo one that fails.

        At 2048 shards that is half an hour. No transaction of this test fails.
        """
        import copy
        import types

        from moto.dynamodb import models
        from moto.dynamodb.models.table import Table

        def deepcopy(value: Any) -> Any:
            return value if isinstance(value, Table) else copy.deepcopy(value)

        monkeypatch.setattr(models, "copy", types.SimpleNamespace(deepcopy=deepcopy))

    async def test_2048_shards_collapse_to_one(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
        cheap_transactions,
    ) -> None:
        """No transaction above 100 items or a 4 KB expression, and nothing lost (#859)."""
        from zae_limiter.bucket import balance_milli_at

        count = 2048
        repo = await _two_shards(limiter, clock)
        await repo.collapse_shards("warm-up", RESOURCE)  # the version gate's one-time write
        client = await repo._get_client()
        originals = [await _item(repo, "e1", 0), await _item(repo, "e1", 1)]
        before = 0
        puts = []
        for shard in range(count):
            item = dict(originals[min(shard, 1)])
            item["PK"] = {"S": schema.pk_bucket(repo._namespace_id, "e1", RESOURCE, shard)}
            item["GSI2SK"] = {"S": schema.gsi2_sk_bucket("e1", shard)}
            item["GSI3SK"] = {"S": schema.gsi3_sk_bucket(RESOURCE, shard)}
            item["GSI4SK"] = {"S": schema.gsi4_sk_bucket("e1", RESOURCE, shard)}
            item["shard_count"] = {"N": str(count)}
            rpm = next(s for s in repo._deserialize_composite_bucket(item) if s.limit_name == "rpm")
            before += balance_milli_at(rpm, clock.now)
            puts.append({"PutRequest": {"Item": item}})
        for start in range(0, count, 25):
            await client.batch_write_item(RequestItems={repo.table_name: puts[start : start + 25]})
        faults.sends.clear()

        result = await repo.collapse_shards("e1", RESOURCE)

        assert result == ShardCollapseResult("e1", RESOURCE, count, count - 1, 0)
        writes = _writes(faults)
        # Shard 0 closed, 2047 fences 64 at a time, the flip, 2047 shards
        # drained 16 at a time, the finished stamp and the audit event.
        assert [name for name, _body in writes] == (
            ["UpdateItem"] + ["TransactWriteItems"] * (32 + 1 + 128) + ["UpdateItem", "PutItem"]
        )
        for name, body in writes:
            actions = (
                [write for item in body["TransactItems"] for write in item.values()]
                if name == "TransactWriteItems"
                else [body]
            )
            assert len(actions) <= 100
            for field in ("UpdateExpression", "ConditionExpression"):
                assert all(len(action.get(field, "").encode()) <= 4096 for action in actions)
        assert len(await repo._discover_entity_bucket_pks("e1", RESOURCE)) == 1
        await _assert_collapsed(repo, "e1", 2)
        (after,) = await _balances(repo, "e1", "rpm", 1, clock.now)
        assert before - count <= after <= before  # under a millitoken a shard, floored


class TestTheListing:
    """A collapse that stopped part-way is found again, whatever count it left (#859)."""

    async def test_a_collapse_stopped_after_its_flip_is_listed_until_it_finishes(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
    ) -> None:
        repo = await _two_shards(limiter, clock)
        assert await repo.list_over_sharded_buckets() == []
        await _stop_after_the_flip(repo, faults)

        assert await repo.list_over_sharded_buckets() == [("e1", RESOURCE, 2)]

        await repo.collapse_shards("e1", RESOURCE)
        assert await repo.list_over_sharded_buckets() == []

    async def test_a_walk_stopped_before_its_flip_is_listed(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
        one_fence_a_transaction,
    ) -> None:
        repo = await _four_shards(limiter, clock)
        await _stop_mid_walk(repo, faults)

        assert await repo.list_over_sharded_buckets() == [("e1", RESOURCE, 4)]


class TestARaiseDuringACollapse:
    """A raise never splits a shard an unfinished collapse left behind (#859)."""

    async def test_nothing_is_raised_until_the_drain_finishes(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
    ) -> None:
        repo = await _closed(limiter, clock, faults)
        before = [await _item(repo, "e1", shard) for shard in range(2)]

        for count in (1, 2):
            await repo.raise_shards("e1", RESOURCE, count)
            await repo.bump_shard_count("e1", RESOURCE, count)

        assert [await _item(repo, "e1", shard) for shard in range(4)] == [*before, None, None]
        await repo.collapse_shards("e1", RESOURCE)
        assert await repo.raise_shards("e1", RESOURCE, 1) == 2
        assert await _total(repo, "rpm", 2, clock.now) == 999_000

    async def test_nothing_is_raised_during_a_walk(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
        one_fence_a_transaction,
    ) -> None:
        repo = await _four_shards(limiter, clock)
        await _stop_mid_walk(repo, faults)
        before = [await _item(repo, "e1", shard) for shard in range(4)]

        await repo.raise_shards("e1", RESOURCE, 4)
        await repo.bump_shard_count("e1", RESOURCE, 4)

        assert [await _item(repo, "e1", shard) for shard in range(8)] == [*before, *[None] * 4]

    def test_a_raise_plans_nothing_across_two_generations(self) -> None:
        def shard(n: int, sgen: int) -> dict[str, Any]:
            return {
                "PK": {"S": schema.pk_bucket("ns", "e", "r", n)},
                "SK": {"S": schema.sk_state()},
                "shard_count": {"N": "2"},
                "xi": {"N": "1000"},
                "rx": {"N": "3000"},
                schema.BUCKET_FIELD_SGEN: {"N": str(sgen)},
                "b_rpm_cp": {"N": "100000"},
                "b_rpm_ra": {"N": "100000"},
                "b_rpm_rp": {"N": "60000"},
                "b_rpm_fi": {"N": "100000000"},
            }

        def plan(*generations: int):
            images = {n: shard(n, sgen) for n, sgen in enumerate(generations)}
            return shard_raise.plan_raise("t", "ns", "e", "r", images, 2, 1_000, 3_000)

        assert plan(7, 7) is not None
        assert plan(7, 5) is None


class TestAClosedShard:
    """Nothing moves the balance of a shard a collapse closed (#859)."""

    async def test_a_refund_for_a_closed_shard_goes_to_shard_zero(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
    ) -> None:
        repo = await _two_shards(limiter, clock)
        with pytest.raises(RuntimeError, match="the work failed"):
            with pinned_shard(1):
                async with limiter.acquire("e1", RESOURCE, consume={"rpm": 300}):
                    await _stop_after_the_flip(repo, faults)
                    raise RuntimeError("the work failed")
        # The flip took in the 199 the closed shard still shows; the refund follows it.
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [999_000, 199_000]

        await repo.collapse_shards("e1", RESOURCE)

        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [999_000, None]

    async def test_a_refund_after_a_collapse_and_a_raise_goes_to_shard_zero(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        """200 otherwise: the shard raised at the lease's key is another generation's."""
        repo = await _two_shards(limiter, clock)
        await _spend_on(limiter, "e1", 0, rpm=499)
        with pytest.raises(RuntimeError, match="the work failed"):
            with pinned_shard(1):
                async with limiter.acquire("e1", RESOURCE, consume={"rpm": 300}):
                    await repo.collapse_shards("e1", RESOURCE)
                    assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                    assert await _balances(repo, "e1", "rpm", 2, clock.now) == [200_000, 0]
                    raise RuntimeError("the work failed")

        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500_000, 0]

    async def test_a_refund_for_a_shard_of_a_replaced_bucket_is_still_dropped(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        """Shard 0 records no collapse of the lease's generation: nothing to follow."""
        repo = await _two_shards(limiter, clock)
        replaced = await _item(repo, "e1", 1)
        replaced[schema.BUCKET_FIELD_SGEN] = {"N": str(clock.now + 1)}
        with pytest.raises(RuntimeError, match="the work failed"):
            with pinned_shard(1):
                async with limiter.acquire("e1", RESOURCE, consume={"rpm": 300}):
                    await _put(repo, replaced)
                    raise RuntimeError("the work failed")

        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500_000, 499_000]

    @pytest.mark.parametrize("finished", [False, True], ids=["closed", "deleted"])
    async def test_a_lease_s_extra_spend_goes_to_shard_zero(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
        finished,
    ) -> None:
        repo = await _two_shards(limiter, clock)
        with pinned_shard(1):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 100}) as lease:
                await _stop_after_the_flip(repo, faults)
                if finished:
                    await repo.collapse_shards("e1", RESOURCE)
                await lease.adjust(rpm=50)

        await repo.collapse_shards("e1", RESOURCE)

        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [849_000, None]

    async def test_a_lease_on_a_shard_that_is_simply_gone_writes_nothing(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        """Swept or deleted, not collapsed: there is no balance to follow."""
        repo = await _two_shards(limiter, clock)
        client = await repo._get_client()
        for returned, gone in ((50, (1,)), (-50, (1,)), (50, (0, 1))):
            with pinned_shard(1):
                async with limiter.acquire("e1", RESOURCE, consume={"rpm": 100}) as lease:
                    kept = [await _item(repo, "e1", shard) for shard in range(2)]
                    for shard in gone:
                        await client.delete_item(
                            TableName=repo.table_name, Key=_key(repo, "e1", shard)
                        )
                    await lease.adjust(rpm=-returned)
            after = [await _item(repo, "e1", shard) for shard in range(2)]
            assert after == [None if shard in gone else kept[shard] for shard in range(2)]
            for shard in gone:
                await client.put_item(TableName=repo.table_name, Item=kept[shard])

    async def test_a_request_drawn_to_a_closed_shard_is_served_by_shard_zero(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
    ) -> None:
        repo = await _two_shards(limiter, clock)
        async with _another_process(clock) as fast, _another_process(clock) as slow:
            slow._speculative_writes = False
            for other in (fast, slow):  # each saw both shards before the collapse
                other._repository._learn_shard_count("e1", RESOURCE, 2, meta=(False, None))
                with pinned_shard(1):
                    async with other.acquire("e1", RESOURCE, consume={"rpm": 1}):
                        pass
            await _stop_after_the_flip(repo, faults)
            closed = await _item(repo, "e1", 1)

            for other in (fast, slow):
                with pinned_shard(1):
                    async with other.acquire("e1", RESOURCE, consume={"rpm": 100}):
                        pass

            assert await _item(repo, "e1", 1) == closed
            assert await _balances(repo, "e1", "rpm", 1, clock.now) == [797_000]

    async def test_a_limit_change_reaches_a_closed_shard(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
    ) -> None:
        """The flip already took its balance in: the new parameters change nothing it counted."""
        repo = await _closed(limiter, clock, faults)

        await repo.set_limits("e1", [Limit.per_minute("rpm", 2000)], resource=RESOURCE)

        stored = [(await _item(repo, "e1", shard))["b_rpm_cp"] for shard in (0, 1)]
        assert stored == [{"N": "2000000"}] * 2
        assert schema.collapse_fenced(await _item(repo, "e1", 1))
        await repo.collapse_shards("e1", RESOURCE)
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [999_000, None]

    async def test_a_limit_shard_zero_no_longer_holds_is_dropped(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
    ) -> None:
        repo = await _closed(limiter, clock, faults)
        # The entity falls back to a resource default without `rpm`.
        await repo.set_resource_defaults(RESOURCE, [TPM])
        await limiter.delete_limits("e1", RESOURCE)

        result = await repo.collapse_shards("e1", RESOURCE)

        assert (result.drained, result.remaining) == (1, 0)
        shard0 = await _assert_collapsed(repo, "e1", 2)
        assert "b_rpm_fi" not in shard0

    async def test_a_reset_leaves_a_closed_shard_out(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
    ) -> None:
        repo = await _closed(limiter, clock, faults)
        await _spend_on(limiter, "e1", 0, rpm=400)
        closed = await _item(repo, "e1", 1)

        result = await repo.reset_bucket("e1", RESOURCE)

        assert result.shards == 1
        assert await _item(repo, "e1", 1) == closed
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [1_000_000]


class TestAStoppedWalk:
    """A collapse stopped between closing shard 0 and its flip (#859)."""

    async def test_closed_shards_answer_contended_and_open_ones_keep_serving(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
        one_fence_a_transaction,
    ) -> None:
        repo = await _four_shards(limiter, clock)
        async with _another_process(clock) as fast, _another_process(clock) as slow:
            slow._speculative_writes = False
            for other in (fast, slow):  # each knows the bucket has four shards
                other._repository._learn_shard_count("e1", RESOURCE, 4, meta=(False, None))
                await _spend_on(other, "e1", 3, rpm=1)
            await _stop_mid_walk(repo, faults)

            for other in (fast, slow):
                for shard in (0, 1):
                    with pytest.raises(RateLimitExceeded) as rejected:
                        await _spend_on(other, "e1", shard, rpm=1)
                    assert rejected.value.contended
                await _spend_on(other, "e1", 3, rpm=1)

        assert await _balances(repo, "e1", "rpm", 4, clock.now) == [250_000] * 3 + [246_000]

    async def test_a_bucket_written_before_generations_is_walked_too(
        self,
        limiter,
        clock,  # noqa: F811
        one_fence_a_transaction,
    ) -> None:
        """The buckets this repairs predate v0.19.0: no shard carries a generation."""
        repo = await _four_shards(limiter, clock)
        client = await repo._get_client()
        for shard in range(4):
            await client.update_item(
                TableName=repo.table_name,
                Key=_key(repo, "e1", shard),
                UpdateExpression="REMOVE #g",
                ExpressionAttributeNames={"#g": schema.BUCKET_FIELD_SGEN},
            )

        async with _another_process(clock) as other:
            result = await other._repository.collapse_shards("e1", RESOURCE)

        assert (result.from_count, result.drained, result.remaining) == (4, 3, 0)
        await _assert_collapsed(repo, "e1", 4)
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [1_000_000]

    async def test_a_lease_on_a_closed_shard_settles_on_shard_zero(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
        one_fence_a_transaction,
    ) -> None:
        """The walk has not flipped: shard 0 takes the refund and the extra spend closed."""
        repo = await _four_shards(limiter, clock)
        with pytest.raises(RuntimeError, match="the work failed"):
            with pinned_shard(1):
                async with limiter.acquire("e1", RESOURCE, consume={"rpm": 100}):
                    await _spend_on(limiter, "e1", 0, rpm=150)
                    await _stop_mid_walk(repo, faults)
                    raise RuntimeError("the work failed")
        assert (
            await _balances(repo, "e1", "rpm", 4, clock.now) == [200_000, 150_000] + [250_000] * 2
        )

        result = await repo.collapse_shards("e1", RESOURCE)

        assert (result.from_count, result.drained, result.remaining) == (4, 3, 0)
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [850_000]

    async def test_a_limit_change_reaches_every_shard_closed_or_open(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
        one_fence_a_transaction,
    ) -> None:
        repo = await _four_shards(limiter, clock)
        await _stop_mid_walk(repo, faults)

        await repo.set_limits("e1", [Limit.per_minute("rpm", 2000)], resource=RESOURCE)

        stored = [(await _item(repo, "e1", shard))["b_rpm_cp"]["N"] for shard in range(4)]
        assert stored == ["2000000"] * 4
        result = await repo.collapse_shards("e1", RESOURCE)
        assert (result.from_count, result.drained, result.remaining) == (4, 3, 0)
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [1_000_000]

    async def test_a_lowered_limit_holds_while_the_collapse_is_stopped(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
        one_fence_a_transaction,
    ) -> None:
        """253 against 4 a minute when a closed shard kept the rate it was closed at."""
        repo = limiter._repository
        await _emptied(limiter, clock, 4)
        await _stop_mid_walk(repo, faults)
        await repo.set_limits("e1", [Limit.per_minute("rpm", 4, burst=1000)], resource=RESOURCE)
        clock.now += 60_000

        await repo.collapse_shards("e1", RESOURCE)

        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [4_000]

    async def test_the_provisioner_s_limit_change_reaches_them_too(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
        one_fence_a_transaction,
        monkeypatch,
    ) -> None:
        """The Lambda's parameter sync passes the fence as the client's does, and waits for none."""
        import boto3

        from zae_limiter_provisioner import bucket_sync

        repo = await _four_shards(limiter, clock)
        await _stop_mid_walk(repo, faults)
        monkeypatch.setattr(bucket_sync, "read_clock_ms", lambda: clock.now)
        monkeypatch.setattr(bucket_sync.time, "sleep", _never_sleeps)
        client = boto3.client("dynamodb", region_name="us-east-1")
        doubled = {"rpm": {"capacity": 2000, "refill_amount": 2000, "refill_period": 60}}

        written = bucket_sync.sync_bucket_params(
            client, repo.table_name, repo._namespace_id, "e1", RESOURCE, doubled, 0, None, clock.now
        )

        assert written == 4
        stored = [(await _item(repo, "e1", shard))["b_rpm_cp"]["N"] for shard in range(4)]
        assert stored == ["2000000"] * 4

        # A caller that hands over the item it just read (a resource-level change).
        tripled = {"rpm": {"capacity": 3000, "refill_amount": 3000, "refill_period": 60}}
        plan = bucket_sync.build_bucket_param_update(tripled, 0, None, clock.now)
        synced = []
        for shard in (0, 1):
            image = await _item(repo, "e1", shard)
            synced.append(
                bucket_sync._update_one_shard(
                    client, repo.table_name, image["PK"]["S"], *plan, image=image
                )
            )
        assert synced == [True, True]
        stored = [(await _item(repo, "e1", shard))["b_rpm_cp"]["N"] for shard in range(4)]
        assert stored == ["3000000", "3000000", "2000000", "2000000"]

    async def test_a_reset_is_refused_until_the_collapse_is_run_again(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
        one_fence_a_transaction,
    ) -> None:
        repo = await _four_shards(limiter, clock)
        await _stop_mid_walk(repo, faults)

        with pytest.raises(RateLimiterUnavailable, match="has not finished"):
            await repo.reset_bucket("e1", RESOURCE)

        result = await repo.collapse_shards("e1", RESOURCE)
        assert (result.from_count, result.drained, result.remaining) == (4, 3, 0)
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [1_000_000]
        assert (await repo.reset_bucket("e1", RESOURCE)).shards == 1


def _never_sleeps(seconds: float) -> None:
    raise AssertionError(f"slept {seconds} s on a marker that never lapses")


async def _no_sleep(_seconds: float) -> None:
    return None


async def _bump_xi(repo) -> None:
    """A write that moves shard 0's ``xi``, as a slow pass or a limit change does."""
    client = await repo._get_client()
    await client.update_item(
        TableName=repo.table_name,
        Key=_key(repo, "e1", 0),
        UpdateExpression="SET xi = xi + :one",
        ExpressionAttributeValues={":one": {"N": "1"}},
    )


async def _hold(repo, shard: int, until_ms: int) -> None:
    """A raise's marker on ``shard``."""
    client = await repo._get_client()
    await client.update_item(
        TableName=repo.table_name,
        Key=_key(repo, "e1", shard),
        UpdateExpression="SET rx = :d",
        ExpressionAttributeValues={":d": {"N": str(until_ms)}},
    )


def _closes_shard_zero(body: dict[str, Any]) -> bool:
    return body.get("UpdateExpression") == "SET #rx = :hold"


class TestTheFlipRetries:
    async def test_a_write_landing_after_the_first_read_costs_no_attempt(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
    ) -> None:
        """Closing shard 0 is pinned on no balance, and the flip is planned from a fresh read."""
        repo = await _two_shards(limiter, clock)
        real = repo._read_bucket_item
        reads: list[int] = []

        async def racing(entity_id, resource, shard):
            item = await real(entity_id, resource, shard)
            reads.append(shard)
            if len(reads) == 1:
                await _bump_xi(repo)  # a write lands after the read
            return item

        with patch.object(repo, "_read_bucket_item", racing):
            with patch("zae_limiter.repository.asyncio.sleep", _no_sleep):
                result = await repo.collapse_shards("e1", RESOURCE)

        assert result == ShardCollapseResult("e1", RESOURCE, 2, 1, 0)
        assert faults.count("UpdateItem", _closes_shard_zero) == 1
        (after,) = await _balances(repo, "e1", "rpm", 1, clock.now)
        assert 999_000 - 10 <= after <= 999_000  # the millisecond `xi` was moved by

    async def test_a_walk_that_keeps_losing_is_unavailable_and_a_rerun_finishes(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        repo = await _two_shards(limiter, clock)
        client = await repo._get_client()

        lost = _cancelled("ConditionalCheckFailed", "None")
        with patch.object(client, "transact_write_items", side_effect=lost):
            with patch("zae_limiter.repository.asyncio.sleep", _no_sleep):
                with pytest.raises(RateLimiterUnavailable, match="run it again"):
                    await repo.collapse_shards("e1", RESOURCE)
        assert schema.collapse_fenced(await _item(repo, "e1", 0))

        result = await repo.collapse_shards("e1", RESOURCE)

        assert result == ShardCollapseResult("e1", RESOURCE, 2, 1, 0)
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [999_000, None]

    async def test_a_fence_that_meets_a_conflict_is_sent_again(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        """A request in flight on a shard is not the bucket changing: no attempt is spent."""
        repo = await _two_shards(limiter, clock)
        client = await repo._get_client()
        real = client.transact_write_items
        conflicts = [1] * 5  # more than the call has attempts

        async def conflicted(**kwargs):
            if _fences(kwargs) and conflicts:
                conflicts.pop()
                raise _cancelled("None", "TransactionConflict")
            return await real(**kwargs)

        with patch.object(client, "transact_write_items", conflicted):
            with patch("zae_limiter.repository.asyncio.sleep", _no_sleep):
                result = await repo.collapse_shards("e1", RESOURCE)

        assert conflicts == []
        assert result == ShardCollapseResult("e1", RESOURCE, 2, 1, 0)
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [999_000, None]

    async def test_a_closed_shard_zero_that_moves_is_flipped_from_a_fresh_read(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
        one_fence_a_transaction,
    ) -> None:
        """A lease ending on shard 0 between the read and the flip: the walk is not repeated."""
        repo = await _four_shards(limiter, clock)
        client = await repo._get_client()
        real = client.transact_write_items
        landing = [1, 1]

        async def racing(**kwargs):
            if _flips_alone(kwargs) and landing:
                landing.pop()
                await _bump_xi(repo)
            return await real(**kwargs)

        with patch.object(client, "transact_write_items", racing):
            with patch("zae_limiter.repository.asyncio.sleep", _no_sleep):
                result = await repo.collapse_shards("e1", RESOURCE)

        assert result == ShardCollapseResult("e1", RESOURCE, 4, 3, 0)
        assert faults.count("UpdateItem", _closes_shard_zero) == 1
        assert faults.count("TransactWriteItems", _flips_alone) == 3
        (after,) = await _balances(repo, "e1", "rpm", 1, clock.now)
        assert 1_000_000 - 40 <= after <= 1_000_000  # the milliseconds `xi` was moved by

    async def test_a_flip_another_run_landed_first_is_not_sent_again(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
        one_fence_a_transaction,
    ) -> None:
        repo = await _four_shards(limiter, clock)
        client = await repo._get_client()
        real = client.transact_write_items
        others = [1]

        async def beaten(**kwargs):
            if _flips_alone(kwargs) and others:
                others.pop()
                await real(**kwargs)  # the other run's flip
                raise _cancelled("ConditionalCheckFailed")
            return await real(**kwargs)

        with patch.object(client, "transact_write_items", beaten):
            with patch("zae_limiter.repository.asyncio.sleep", _no_sleep):
                result = await repo.collapse_shards("e1", RESOURCE)

        assert result == ShardCollapseResult("e1", RESOURCE, 4, 3, 0)
        assert faults.count("TransactWriteItems", _flips_alone) == 1
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [1_000_000]

    async def test_a_closed_shard_zero_that_never_stops_moving_is_unavailable(
        self,
        limiter,
        clock,  # noqa: F811
        one_fence_a_transaction,
    ) -> None:
        repo = await _four_shards(limiter, clock)
        client = await repo._get_client()
        real = client.transact_write_items
        flips = []

        async def losing(**kwargs):
            if _flips_alone(kwargs):
                flips.append(1)
                raise _cancelled("ConditionalCheckFailed")
            return await real(**kwargs)

        with patch.object(client, "transact_write_items", losing):
            with patch("zae_limiter.repository.asyncio.sleep", _no_sleep):
                with pytest.raises(RateLimiterUnavailable, match="run it again"):
                    await repo.collapse_shards("e1", RESOURCE)
        assert len(flips) == 3 * repository._FLIP_ATTEMPTS

        result = await repo.collapse_shards("e1", RESOURCE)

        assert result == ShardCollapseResult("e1", RESOURCE, 4, 3, 0)
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [1_000_000]

    async def test_a_collapse_whose_flip_cannot_fit_writes_nothing(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
        monkeypatch,
    ) -> None:
        """Refused after shard 0 was closed, the bucket would stay closed for good."""
        repo = await _four_shards(limiter, clock)
        await repo.collapse_shards("warm-up", RESOURCE)  # the version gate's one-time write
        monkeypatch.setattr(shard_lower, "MAX_EXPRESSION_BYTES", 10)
        faults.sends.clear()

        with pytest.raises(RateLimiterUnavailable, match="more limits than one collapse write"):
            await repo.collapse_shards("e1", RESOURCE)

        assert _writes(faults) == []
        assert await _balances(repo, "e1", "rpm", 4, clock.now) == [250_000] * 4

    async def test_shards_that_never_close_end_the_run_before_any_flip(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
        monkeypatch,
    ) -> None:
        """The flip folds only what a read showed closed: it is never sent on a guess."""
        repo = await _two_shards(limiter, clock)
        real = shard_lower.fence_batch

        def only_the_check(table_name, root, images, now_ms):
            return real(table_name, root, images, now_ms)[:1]

        monkeypatch.setattr(shard_lower, "fence_batch", only_the_check)
        with patch("zae_limiter.repository.asyncio.sleep", _no_sleep):
            with pytest.raises(RateLimiterUnavailable, match="run it again"):
                await repo.collapse_shards("e1", RESOURCE)
        assert faults.count("TransactWriteItems", _flips_alone) == 0
        assert shard_raise.stored_count(await _item(repo, "e1", 0)) == 2
        monkeypatch.undo()

        result = await repo.collapse_shards("e1", RESOURCE)

        assert result == ShardCollapseResult("e1", RESOURCE, 2, 1, 0)
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [999_000, None]

    async def test_any_other_error_is_raised(self, limiter, clock) -> None:  # noqa: F811
        repo = await _two_shards(limiter, clock)
        client = await repo._get_client()
        refused = _cancelled("ValidationError", "None")
        with patch.object(client, "transact_write_items", side_effect=refused):
            with pytest.raises(ClientError, match="TransactionCanceledException"):
                await repo.collapse_shards("e1", RESOURCE)

    @pytest.mark.parametrize("shard", [0, 1])
    async def test_a_raise_holding_a_shard_is_waited_out(self, limiter, clock, shard) -> None:  # noqa: F811
        repo = await _two_shards(limiter, clock)
        await _hold(repo, shard, clock.now + 500)

        async def lapse(_seconds: float) -> None:
            clock.now += 501

        with patch("zae_limiter.repository.asyncio.sleep", lapse):
            result = await repo.collapse_shards("e1", RESOURCE)

        assert result == ShardCollapseResult("e1", RESOURCE, 2, 1, 0)


def _at_slot(repo, item: dict[str, Any], shard: int) -> dict[str, Any]:
    """``item`` as it would be stored at slot ``shard`` of ``e1``."""
    moved = dict(item)
    moved["PK"] = {"S": schema.pk_bucket(repo._namespace_id, "e1", RESOURCE, shard)}
    moved["GSI2SK"] = {"S": schema.gsi2_sk_bucket("e1", shard)}
    moved["GSI3SK"] = {"S": schema.gsi3_sk_bucket(RESOURCE, shard)}
    moved["GSI4SK"] = {"S": schema.gsi4_sk_bucket("e1", RESOURCE, shard)}
    return moved


async def _put(repo, item: dict[str, Any]) -> None:
    client = await repo._get_client()
    await client.put_item(TableName=repo.table_name, Item=item)


class TestTheDrain:
    async def test_a_shard_zero_that_keeps_moving_leaves_the_shards_for_the_next_run(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
    ) -> None:
        repo = await _closed(limiter, clock, faults)
        client = await repo._get_client()
        real = client.transact_write_items

        async def always_raced(**kwargs):
            if _deletes(kwargs):
                raise _cancelled("ConditionalCheckFailed", "None")
            return await real(**kwargs)

        with patch.object(client, "transact_write_items", always_raced):
            with patch("zae_limiter.repository.asyncio.sleep", _no_sleep):
                result = await repo.collapse_shards("e1", RESOURCE)

        assert result == ShardCollapseResult("e1", RESOURCE, 1, 0, 1)
        assert schema.BUCKET_FIELD_DRAIN_COUNT in await _item(repo, "e1", 0)
        assert await repo.collapse_shards("e1", RESOURCE) == ShardCollapseResult(
            "e1", RESOURCE, 1, 1, 0
        )
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [999_000, None]

    @pytest.mark.parametrize("replaced", [False, True], ids=["gone", "replaced"])
    @pytest.mark.parametrize("lost_on", [1, repository._COLLAPSE_PASSES], ids=["first", "last"])
    async def test_a_drain_that_landed_unseen_is_counted(
        self,
        limiter,
        clock,  # noqa: F811
        replaced: bool,
        lost_on: int,
    ) -> None:
        """remaining=1 with the shard gone, when nothing read after the last pass.

        Also when the bucket's own shard is at the key again by then (a later
        raise): it is not one left to drain, and the delete that landed is
        counted, on whichever pass it was lost.
        """
        repo = await _two_shards(limiter, clock)
        client = await repo._get_client()
        real = client.transact_write_items
        drains: list[int] = []
        shard1 = await _item(repo, "e1", 1)

        async def conflicted_then_lost(**kwargs):
            if not _deletes(kwargs):
                return await real(**kwargs)
            drains.append(1)
            if len(drains) < lost_on:
                raise _cancelled("None", "TransactionConflict")
            await real(**kwargs)  # it landed, and the client saw a cancellation
            if replaced:
                shard0 = await _item(repo, "e1", 0)
                await _put(repo, shard1 | {schema.BUCKET_FIELD_SGEN: shard0["sgen"]})
            raise _cancelled("None", "ConditionalCheckFailed")

        with patch.object(client, "transact_write_items", conflicted_then_lost):
            result = await repo.collapse_shards("e1", RESOURCE)

        assert result == ShardCollapseResult("e1", RESOURCE, 2, 1, 0)
        assert len(drains) == lost_on
        await _assert_collapsed(repo, "e1", 1)
        assert (await _item(repo, "e1", 1) is not None) is replaced

    async def test_a_shard_zero_deleted_under_the_drain_leaves_the_closed_shards(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
    ) -> None:
        repo = await _closed(limiter, clock, faults)
        client = await repo._get_client()
        closed = await _item(repo, "e1", 1)
        real = repo._discover_entity_bucket_pks

        async def after_a_delete(entity_id, resource):
            await client.delete_item(TableName=repo.table_name, Key=_key(repo, "e1", 0))
            return await real(entity_id, resource)

        with patch.object(repo, "_discover_entity_bucket_pks", after_a_delete):
            result = await repo.collapse_shards("e1", RESOURCE)

        assert (result.drained, result.remaining) == (0, 1)
        assert await _item(repo, "e1", 1) == closed

        # With no shard 0 there is no bucket left to keep it for: the next run removes it.
        result = await repo.collapse_shards("e1", RESOURCE)

        assert result == ShardCollapseResult("e1", RESOURCE, 0, 1, 0)
        assert await _item(repo, "e1", 1) is None

    async def test_closed_shards_are_kept_when_shard_zero_comes_back_under_their_removal(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
    ) -> None:
        repo = await _closed(limiter, clock, faults)
        client = await repo._get_client()
        root = await _item(repo, "e1", 0)
        await client.delete_item(TableName=repo.table_name, Key=_key(repo, "e1", 0))
        real = repo._read_slots

        async def recreated(entity_id, resource, shards):
            images = await real(entity_id, resource, shards)
            await _put(repo, root)
            return images

        with patch.object(repo, "_read_slots", recreated):
            result = await repo.collapse_shards("e1", RESOURCE)

        assert result == ShardCollapseResult("e1", RESOURCE, 0, 0, 1)
        assert schema.collapse_fenced(await _item(repo, "e1", 1))

    async def test_a_removal_that_fails_otherwise_is_raised(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
    ) -> None:
        repo = await _closed(limiter, clock, faults)
        client = await repo._get_client()
        await client.delete_item(TableName=repo.table_name, Key=_key(repo, "e1", 0))

        refused = _cancelled("ValidationError", "None")
        with patch.object(client, "transact_write_items", side_effect=refused):
            with pytest.raises(ClientError, match="TransactionCanceledException"):
                await repo.collapse_shards("e1", RESOURCE)

    async def test_a_shard_zero_created_between_the_reads_is_left_to_the_next_run(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
    ) -> None:
        """Found absent and then present, it was never walked: nothing may be deleted beside it."""
        repo = await _two_shards(limiter, clock)
        await repo.collapse_shards("warm-up", RESOURCE)  # the version gate's one-time write
        faults.sends.clear()

        async def absent(entity_id, resource):
            return None

        with patch.object(repo, "_fence_and_flip", absent):
            with pytest.raises(RateLimiterUnavailable, match="run it again"):
                await repo.collapse_shards("e1", RESOURCE)

        assert _writes(faults) == []

    async def test_a_shard_of_the_current_generation_is_kept(self, limiter, clock) -> None:  # noqa: F811
        repo = await _two_shards(limiter, clock)
        await repo.collapse_shards("e1", RESOURCE)
        own = _at_slot(repo, await _item(repo, "e1", 0), 1)
        await _put(repo, own)

        result = await repo.collapse_shards("e1", RESOURCE)

        assert result == ShardCollapseResult("e1", RESOURCE, 1, 0, 0)
        assert await _item(repo, "e1", 1) == own


class TestAStrayShard:
    """A shard beside a bucket of one shard that no flip counted.

    A process older than v0.19.0 can still recreate a retired shard at the
    count it cached. Its tokens were granted beside a bucket already holding
    its whole limit, so a later collapse drops them; what it owes is real
    spending, and is charged to shard 0.
    """

    async def _collapsed(self, limiter, clock, *, debt: bool = False) -> tuple[Any, dict[str, Any]]:  # noqa: F811
        """A collapsed bucket, and shard 1 as it stood before: 499, or 300 in debt."""
        repo = await _two_shards(limiter, clock)
        if debt:
            with pinned_shard(1):
                async with limiter.acquire("e1", RESOURCE, consume={"rpm": 499}) as lease:
                    await lease.adjust(rpm=300)
        stray = await _item(repo, "e1", 1)
        await repo.collapse_shards("e1", RESOURCE)
        return repo, stray

    async def test_its_balance_is_dropped(self, limiter, clock) -> None:  # noqa: F811
        """Moved, it was 499 on top of the 999 the flip had already counted."""
        repo, stray = await self._collapsed(limiter, clock)
        await _spend_on(limiter, "e1", 0, rpm=600)
        await _put(repo, stray)

        result = await repo.collapse_shards("e1", RESOURCE)

        assert result == ShardCollapseResult("e1", RESOURCE, 1, 1, 0)
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [399_000, None]

    async def test_a_debt_stored_as_tokens_is_charged(self, limiter, clock) -> None:  # noqa: F811
        """An item written before v0.18.0."""
        repo, stray = await self._collapsed(limiter, clock)
        await _spend_on(limiter, "e1", 0, rpm=600)
        for name, tokens in (("rpm", -100_000), ("wcu", 1_000_000)):
            del stray[schema.bucket_attr(name, "fi")]
            stray[schema.bucket_attr(name, "tk")] = {"N": str(tokens)}
        del stray["xi"]
        stray["rf"] = {"N": str(clock.now)}
        await _put(repo, stray)

        result = await repo.collapse_shards("e1", RESOURCE)

        assert result.drained == 1
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [299_000, None]

    async def test_a_write_landing_on_shard_zero_under_the_debit_is_planned_again(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        repo, stray = await self._collapsed(limiter, clock, debt=True)
        await _put(repo, stray)
        client = await repo._get_client()
        real = client.transact_write_items
        drains: list[int] = []

        async def raced_once(**kwargs):
            if _deletes(kwargs):
                drains.append(1)
                if len(drains) == 1:
                    await _bump_xi(repo)
            return await real(**kwargs)

        with patch.object(client, "transact_write_items", raced_once):
            with patch("zae_limiter.repository.asyncio.sleep", _no_sleep):
                result = await repo.collapse_shards("e1", RESOURCE)

        assert len(drains) == 2
        assert (result.drained, result.remaining) == (1, 0)
        (after,) = await _balances(repo, "e1", "rpm", 1, clock.now)
        assert -100_000 - 40 <= after <= -100_000  # the millisecond `xi` was moved by

    async def test_a_schedule_boundary_on_shard_zero_is_crossed_before_the_debit(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        """T0 is 08:00 UTC; from noon the limit is halved."""
        halved = RPM.with_schedule((ScheduleEntry(cron="* 12-23 * * *", tz="UTC", scale=0.5),))
        repo = await _two_shards(limiter, clock, halved)
        stray = await _item(repo, "e1", 1)
        await repo.collapse_shards("e1", RESOURCE)
        # Full ten hours from 08:00: 299,500 owed then, about 164,500 at 13:00
        # (four hours at 500 a minute, one at 250).
        rate = int(stray[schema.bucket_attr("rpm", "ra")]["N"])
        stray[schema.bucket_attr("rpm", "fi")] = {"N": str((clock.now + 10 * 3_600_000) * rate)}
        await _put(repo, stray)
        clock.now += 5 * 3_600_000
        owed = -shard_lower.fold_amounts(stray, clock.now)["rpm"]
        assert 164_000_000 < owed < 165_000_000

        result = await repo.collapse_shards("e1", RESOURCE)

        assert (result.drained, result.remaining) == (1, 0)
        assert (await _item(repo, "e1", 0))["xi"] == {"N": str(clock.now)}
        # Shard 0 sat full at the halved ceiling, and takes on what the stray owes.
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500_000 - owed, None]

    async def test_a_stray_whose_delete_cannot_fit_one_write_is_refused(
        self,
        limiter,
        clock,  # noqa: F811
        monkeypatch,
    ) -> None:
        repo, stray = await self._collapsed(limiter, clock, debt=True)
        await _put(repo, stray)
        monkeypatch.setattr(shard_lower, "MAX_EXPRESSION_BYTES", 10)

        with pytest.raises(RateLimiterUnavailable, match="more limits than one collapse write"):
            await repo.collapse_shards("e1", RESOURCE)

        assert await _item(repo, "e1", 1) == stray
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [200_000]

    async def test_the_debt_it_still_owes_moves_to_a_full_shard_zero(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        repo, stray = await self._collapsed(limiter, clock, debt=True)
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [200_000]
        clock.now += 120_000
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [1_000_000]
        # The stray kept spending its refill: it owes 300 now, as it did then.
        fi_attr = schema.bucket_attr("rpm", "fi")
        rate = int(stray[schema.bucket_attr("rpm", "ra")]["N"])
        stray[fi_attr] = {"N": str(int(stray[fi_attr]["N"]) + 120_000 * rate)}
        await _put(repo, stray)

        result = await repo.collapse_shards("e1", RESOURCE)

        assert result.drained == 1
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [700_000, None]

    async def test_refill_it_spent_since_is_not_charged_as_debt(self, limiter, clock) -> None:  # noqa: F811
        """Read at an earlier instant it would owe an hour of refill; it owes nothing now."""
        await _emptied(limiter, clock, 2)
        stray = await _item(limiter._repository, "e1", 1)
        emptied = clock.now
        fi_attr = schema.bucket_attr("rpm", "fi")
        rate = int(stray[schema.bucket_attr("rpm", "ra")]["N"])
        # What an hour of steady spending leaves: "just emptied" again.
        stray[fi_attr] = {"N": str(int(stray[fi_attr]["N"]) + 3_600_000 * rate)}

        assert shard_lower.fold_amounts(stray, emptied) == {"rpm": -30_000_000}
        assert shard_lower.fold_amounts(stray, emptied + 3_600_000) == {}


SOFT_RPM = Limit.per_minute("rpm", 1000, soft=True)


class TestASoftDebitAcrossACollapse:
    async def test_the_lease_keeps_the_shard_its_request_was_admitted_on(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        """699 where 999 should be: the lease held shard 0's states under shard 1's id.

        The collapse finishes between the admission on shard 1 and the soft
        limit's debit, which follows it to shard 0; the rollback must still
        find its way there.
        """
        repo = await _two_shards(limiter, clock, SOFT_RPM)
        debit = repo._debit_soft_fill

        async def collapse_first(*args):
            await repo.collapse_shards("e1", RESOURCE)
            return await debit(*args)

        with patch.object(repo, "_debit_soft_fill", collapse_first):
            with pinned_shard(1), pytest.raises(RuntimeError):
                async with limiter.acquire("e1", RESOURCE, consume={"rpm": 300}):
                    assert await _balances(repo, "e1", "rpm", 2, clock.now) == [699_000, None]
                    raise RuntimeError("the work failed")

        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [999_000, None]

    @STOPS
    async def test_the_lease_reports_the_debt_of_the_shard_that_admitted_it(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
        stop,
    ) -> None:
        """Nothing overdrawn with the shard 200 in debt: the lease read shard 0's balance."""
        repo = await _two_shards(limiter, clock, SOFT_RPM)
        await _spend_on(limiter, "e1", 1, rpm=399)
        debit = repo._debit_soft_fill

        async def closed_first(*args):
            await stop(repo, faults)
            faults.clear()
            return await debit(*args)

        with patch.object(repo, "_debit_soft_fill", closed_first):
            with pinned_shard(1), pytest.raises(RuntimeError):
                async with limiter.acquire("e1", RESOURCE, consume={"rpm": 300}) as lease:
                    assert lease.overdrawn == ["rpm"]
                    raise RuntimeError("the work failed")

        await repo.collapse_shards("e1", RESOURCE)
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [600_000, None]

    async def test_a_hard_override_refuses_what_the_bucket_cannot_cover(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        """300 admitted against 100 held: the override read the balance before the debit."""
        repo = await _two_shards(limiter, clock, SOFT_RPM)
        await _spend_on(limiter, "e1", 0, rpm=500)
        await _spend_on(limiter, "e1", 1, rpm=399)
        debit = repo._debit_soft_fill

        async def collapse_first(*args):
            await repo.collapse_shards("e1", RESOURCE)
            return await debit(*args)

        with patch.object(repo, "_debit_soft_fill", collapse_first):
            with pinned_shard(1), pytest.raises(RateLimitExceeded):
                async with limiter.acquire("e1", RESOURCE, consume={"rpm": 300}, limits=[RPM]):
                    pass

        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [100_000, None]

    async def test_a_debit_is_not_charged_to_a_bucket_that_replaced_its_own(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
    ) -> None:
        """699 where 999 should be: another bucket's closed shard sent the debit to its shard 0."""
        repo = await _two_shards(limiter, clock, SOFT_RPM)
        debit = repo._debit_soft_fill

        async def replaced_first(*args):
            for shard in (0, 1):  # another bucket at the keys, a generation on
                item = await _item(repo, "e1", shard)
                generation = shard_lower.stored_generation(item)
                await _put(repo, item | {schema.BUCKET_FIELD_SGEN: {"N": str(generation + 1)}})
            await _stop_before_the_flip(repo, faults)
            return await debit(*args)

        with patch.object(repo, "_debit_soft_fill", replaced_first), pinned_shard(1):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 300}):
                pass

        await repo.collapse_shards("e1", RESOURCE)
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [999_000, None]


class TestALeaseAcrossTwoCollapses:
    async def test_a_refund_follows_the_first_past_a_second_one_closing(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
    ) -> None:
        """399 where 699 should be: the closed shard at the key was read as the lease's own."""
        repo = await _two_shards(limiter, clock)
        with pinned_shard(1), pytest.raises(RuntimeError):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 300}):
                await repo.collapse_shards("e1", RESOURCE)
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                await _spend_on(limiter, "e1", 0, rpm=300)  # room for the refund
                assert await _balances(repo, "e1", "rpm", 2, clock.now) == [200_000, 199_000]
                await _stop_before_the_flip(repo, faults)
                raise RuntimeError("the work failed")

        await repo.collapse_shards("e1", RESOURCE)
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [699_000, None]

    async def test_an_adjustment_is_charged_while_the_second_holds_its_key(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
    ) -> None:
        """899 where 599 should be: behind another generation's closed shard it was skipped."""
        repo = await _two_shards(limiter, clock)
        with pinned_shard(1):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 100}) as lease:
                await repo.collapse_shards("e1", RESOURCE)
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                await _stop_after_the_flip(repo, faults)  # shard 1 closed, a generation on
                await lease.adjust(rpm=300)

        await repo.collapse_shards("e1", RESOURCE)
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [599_000, None]


class TestARefundSplitByARaise:
    """A refund whose shard a raise split since its debit (#857) meets a collapse."""

    async def test_a_collapse_closing_under_the_plan_takes_the_refund_on_shard_zero(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
    ) -> None:
        """599 where 799 should be: the refund was planned over closed shards and dropped."""
        repo = await _two_shards(limiter, clock)
        spread = repo._return_after_raise

        async def closed_first(*args, **kwargs):
            await _stop_before_the_flip(repo, faults)
            return await spread(*args, **kwargs)

        with (
            patch.object(repo, "_return_after_raise", closed_first),
            pinned_shard(1),
            pytest.raises(RuntimeError),
        ):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 200}):
                assert await repo.raise_shards("e1", RESOURCE, 2) == 4
                await _spend_on(limiter, "e1", 0, rpm=200)  # room for the refund
                balances = await _balances(repo, "e1", "rpm", 4, clock.now)
                assert balances == [50_000, 250_000, 250_000, 49_000]
                raise RuntimeError("the work failed")

        await repo.collapse_shards("e1", RESOURCE)
        assert await _balances(repo, "e1", "rpm", 4, clock.now) == [799_000, None, None, None]

    async def test_a_collapse_finishing_under_the_plan_takes_the_refund_on_shard_zero(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        """799 where 999 should be: the shard was gone, and the refund with it."""
        repo = await _two_shards(limiter, clock)
        spread = repo._return_after_raise

        async def collapsed_first(*args, **kwargs):
            await repo.collapse_shards("e1", RESOURCE)
            return await spread(*args, **kwargs)

        with (
            patch.object(repo, "_return_after_raise", collapsed_first),
            pinned_shard(1),
            pytest.raises(RuntimeError),
        ):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 200}):
                assert await repo.raise_shards("e1", RESOURCE, 2) == 4
                raise RuntimeError("the work failed")

        assert await _balances(repo, "e1", "rpm", 4, clock.now) == [999_000, None, None, None]

    async def test_a_collapse_and_a_raise_under_the_plan_leave_the_refund_to_shard_zero(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        """799 where 999 should be: the shard at the key was another generation's."""
        repo = await _two_shards(limiter, clock)
        spread = repo._return_after_raise
        calls = 0

        async def replaced_first(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                await repo.collapse_shards("e1", RESOURCE)
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
            return await spread(*args, **kwargs)

        with (
            patch.object(repo, "_return_after_raise", replaced_first),
            pinned_shard(1),
            pytest.raises(RuntimeError),
        ):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 200}):
                assert await repo.raise_shards("e1", RESOURCE, 2) == 4
                raise RuntimeError("the work failed")

        assert await _balances(repo, "e1", "rpm", 4, clock.now) == [500_000, 499_000, None, None]


class TestAShardOfAnEarlierGeneration:
    """A shard left behind under a generation before shard 0's: closed, never counted."""

    async def _left_behind(self, repo) -> None:
        """Shard 0 moves on a generation; shard 1 stays on the one it was raised under."""
        shard0 = await _item(repo, "e1", 0)
        generation = shard_lower.stored_generation(shard0)
        shard0[schema.BUCKET_FIELD_SGEN] = {"N": str(generation + 1)}
        await _put(repo, shard0)

    async def test_a_client_still_on_its_generation_stops_spending_on_it(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
    ) -> None:
        """1500 against 1000 when the walk closed only shards of shard 0's generation."""
        repo = await _two_shards(limiter, clock)
        async with _another_process(clock) as warm, _another_process(clock) as fresh:
            for shard in (0, 1):  # the warm process learns the generation both carry
                with pinned_shard(shard):
                    async with warm.acquire("e1", RESOURCE, consume={"rpm": 1}):
                        pass
            await _spend_on(limiter, "e1", 0, rpm=499)
            await _spend_on(limiter, "e1", 1, rpm=498)
            await self._left_behind(repo)

            await _stop_after_the_flip(repo, faults)
            clock.now += 60_000

            assert await _admitted((fresh, warm), (0, 1)) == 1000

    async def test_what_it_owes_is_charged(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        repo = await _two_shards(limiter, clock)
        with pinned_shard(1):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 499}) as lease:
                await lease.adjust(rpm=300)
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500_000, -300_000]
        await self._left_behind(repo)

        result = await repo.collapse_shards("e1", RESOURCE)

        assert result == ShardCollapseResult("e1", RESOURCE, 2, 1, 0)
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [200_000, None]

    async def test_what_it_holds_is_not_counted(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        repo = await _two_shards(limiter, clock)
        await self._left_behind(repo)

        await repo.collapse_shards("e1", RESOURCE)

        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500_000, None]

    @STOPS
    async def test_a_debt_a_lease_adds_once_it_is_closed_is_charged_to_shard_zero(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
        stop,
    ) -> None:
        """500 left where 200 should be: the debit found the shard closed and was skipped."""
        repo = await _two_shards(limiter, clock)
        with pinned_shard(1):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 499}) as lease:
                await self._left_behind(repo)
                await stop(repo, faults)
                faults.clear()
                await lease.adjust(rpm=300)

        await repo.collapse_shards("e1", RESOURCE)

        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [200_000, None]

    async def test_a_refund_for_it_is_not_given_to_shard_zero(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
    ) -> None:
        """300 on a shard 0 that lent nothing, when its last collapse replaced that generation."""
        repo = await _two_shards(limiter, clock)
        await _spend_on(limiter, "e1", 0, rpm=500)
        with pinned_shard(1), pytest.raises(RuntimeError):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 300}):
                shard0 = await _item(repo, "e1", 0)
                shard0[schema.BUCKET_FIELD_COLLAPSED_FROM] = shard0[schema.BUCKET_FIELD_SGEN]
                await _put(repo, shard0)
                await self._left_behind(repo)
                await _stop_before_the_flip(repo, faults)
                raise RuntimeError("the work failed")

        await repo.collapse_shards("e1", RESOURCE)

        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [0, None]

    @STOPS
    async def test_a_soft_debit_for_it_is_given_up(
        self,
        limiter,
        clock,  # noqa: F811
        faults,
        stop,
    ) -> None:
        """200 where 500 should be: shard 0 was charged a debit whose refund it then refused."""
        repo = await _two_shards(limiter, clock, SOFT_RPM)
        debit = repo._debit_soft_fill

        async def closed_first(*args):
            await self._left_behind(repo)
            await stop(repo, faults)
            faults.clear()
            return await debit(*args)

        with patch.object(repo, "_debit_soft_fill", closed_first):
            with pinned_shard(1), pytest.raises(RuntimeError):
                async with limiter.acquire("e1", RESOURCE, consume={"rpm": 300}):
                    raise RuntimeError("the work failed")

        await repo.collapse_shards("e1", RESOURCE)
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500_000, None]


class TestThePlanner:
    def _item(self, **extra: Any) -> dict[str, Any]:
        def n(value: int) -> dict[str, str]:
            return {"N": str(value)}

        item: dict[str, Any] = {
            "shard_count": n(4),
            "xi": n(1_000),
            "b_rpm_cp": n(100_000),
            "b_rpm_ra": n(100_000),
            "b_rpm_rp": n(60_000),
            "b_rpm_fi": n(6_000_000_000_000),
        }
        item.update(extra)
        return item

    def test_a_dripping_limit_that_cannot_be_expressed_is_left_to_the_next_pass(self) -> None:
        item = self._item(b_rpm_cp={"N": "0"})
        plan = shard_lower.plan_flip("t", "ns", "e", "r", item, [], 2_000)
        assert (
            plan is not None and "b_rpm_fi" not in plan.update["ExpressionAttributeNames"].values()
        )
        assert shard_lower.fold_amounts(item, 2_000) == {}

    def test_a_quota_without_a_refill_stamp_is_pinned_on_its_absence(self) -> None:
        quota = {
            "b_cal_cp": {"N": "50000"},
            "b_cal_ra": {"N": "0"},
            "b_cal_rp": {"N": "1000"},
            "b_cal_tk": {"N": "1"},
            "b_cal_rsched": {"S": "1m0h0"},
        }
        plan = shard_lower.plan_flip("t", "ns", "e", "r", self._item(**quota), [], 2_000)
        assert plan is not None
        assert "attribute_not_exists(#rf)" in plan.update["ConditionExpression"]

    def test_an_undecodable_schedule_resets_the_quota_to_its_base_capacity(self) -> None:
        quota = {
            "b_cal_cp": {"N": "50000"},
            "b_cal_ra": {"N": "0"},
            "b_cal_rp": {"N": "1000"},
            "b_cal_tk": {"N": "1"},
            "b_cal_rsched": {"S": "1m0h0"},
            "b_cal_sched": {"S": "not a schedule"},
        }
        plan = shard_lower.plan_flip("t", "ns", "e", "r", self._item(**quota), [], 2_000)
        assert plan is not None
        assert plan.update["ExpressionAttributeValues"][":qt0"] == {"N": "50000"}

    def test_a_single_shard_is_not_flipped(self) -> None:
        one = {"shard_count": {"N": "1"}}
        assert shard_lower.plan_flip("t", "ns", "e", "r", one, [], 5) is None

    def test_a_debt_above_one_request_s_bound_is_charged(self) -> None:
        """Several leases can leave more debt than one request may ask for."""
        owed = 3 * fill_instant.MAX_AMOUNT_MILLI
        root = self._item(PK={"S": "ns/BUCKET#e#r#0"}, SK={"S": "#STATE"}, shard_count={"N": "1"})

        action = shard_lower.stray_debit("t", root, {"rpm": owed}, 2_000)

        assert action is not None
        update = action["Update"]
        # 100 tokens a minute: a millitoken is 60_000 units of the fill instant.
        assert update["ExpressionAttributeValues"][":fd0"] == {"N": str(owed * 60_000)}
        assert not shard_lower.oversized(action)

    def test_a_debt_shard_zero_cannot_hold_is_not_charged(self) -> None:
        """A shard 0 written before v0.18.0, or one that no longer carries the limit."""
        root = self._item(PK={"S": "ns/BUCKET#e#r#0"}, SK={"S": "#STATE"}, shard_count={"N": "1"})
        legacy = {k: v for k, v in root.items() if k != "xi"}

        for item, debts in ((legacy, {"rpm": 5}), (root, {"gone": 5})):
            action = shard_lower.stray_debit("t", item, debts, 2_000)
            assert action is not None and list(action) == ["ConditionCheck"]

    def test_a_generation_is_newer_than_the_stored_one(self) -> None:
        item = {"shard_count": {"N": "4"}, "sgen": {"N": "9000000000000"}}
        plan = shard_lower.plan_flip("t", "ns", "e", "r", item, [], 5)
        assert plan is not None and plan.sgen == 9000000000001

    def _sibling(self, fi: int, **extra: Any) -> dict[str, Any]:
        """Shard 1 of the four :meth:`_item` is shard 0 of, closed."""
        closed = {schema.BUCKET_FIELD_RAISE: {"N": str(schema.COLLAPSE_FENCE)}}
        return self._item(b_rpm_fi={"N": str(fi)}, **closed, **extra)

    def _flipped(self, item: dict[str, Any], siblings: list[dict[str, Any]]) -> int:
        plan = shard_lower.plan_flip("t", "ns", "e", "r", item, siblings, 2_000)
        assert plan is not None
        update = plan.update
        (token,) = (k for k, v in update["ExpressionAttributeNames"].items() if v == "b_rpm_fi")
        written = re.search(rf"{token} = (:\w+)", update["UpdateExpression"])
        assert written is not None
        return int(update["ExpressionAttributeValues"][written.group(1)]["N"])

    def test_the_flip_takes_in_what_each_closed_shard_holds(self) -> None:
        """100 tokens a minute over four shards: a full sibling holds 25."""
        # Shard 0 spent to zero at 2,000 ms: full again 60 s later, as one shard.
        empty = (2_000 + 60_000) * 100_000
        item = self._item(b_rpm_fi={"N": str(2_000 * 100_000 + 4 * 25_000 * 60_000)})
        assert self._flipped(item, []) == empty

        full = self._sibling(2_000 * 100_000)
        assert self._flipped(item, [full, full]) == empty - 2 * 25_000 * 60_000

    def test_the_flip_takes_on_what_each_closed_shard_owes(self) -> None:
        item = self._item(b_rpm_fi={"N": str(2_000 * 100_000)})  # its share of 25, full
        # A sibling 10 tokens in debt: 35 tokens short of its share.
        owing = self._sibling(2_000 * 100_000 + 4 * 35_000 * 60_000)

        # 15 of the bucket's 100: 85 short.
        assert self._flipped(item, [owing]) == 2_000 * 100_000 + 85_000 * 60_000

    def test_the_flip_is_read_no_earlier_than_any_shard_was_expressed(self) -> None:
        item = self._item(b_rpm_fi={"N": str(2_000 * 100_000)})
        later = self._sibling(9_000 * 100_000, xi={"N": "9000"})

        plan = shard_lower.plan_flip("t", "ns", "e", "r", item, [later], 2_000)

        assert plan is not None and plan.t_flip == 9_000

    def test_a_credit_is_never_more_than_the_capacity(self) -> None:
        params = fill_instant.ShardParams(
            capacity_milli=2 * fill_instant.MAX_AMOUNT_MILLI,
            refill_amount_milli=1_000,
            refill_period_ms=60_000,
            shard_count=1,
        )
        z = 10**30

        # Above one request's bound, where `fill_instant.span` refuses an amount.
        within = fill_instant.MAX_AMOUNT_MILLI + 1
        assert shard_lower._folded_in(z, within, 0, params) == z - within * 60_000
        assert shard_lower._folded_in(z, 10**40, 0, params) == z - params.capacity_milli * 60_000
        assert shard_lower._folded_in(z, 0, 0, params) == z

    def test_a_debt_is_held_to_what_an_item_can_store(self) -> None:
        """Refusing it would leave the bucket closed for good: it is owed in full for longer."""
        params = fill_instant.ShardParams(
            capacity_milli=1_000,
            refill_amount_milli=1_000,
            refill_period_ms=60_000,
            shard_count=1,
        )

        assert shard_lower._folded_in(5, -(10**36), 0, params) == schedule.MAX_STORED_MILLI

    def test_only_a_closed_shard_of_the_replaced_generation_was_folded(self) -> None:
        root = {schema.BUCKET_FIELD_COLLAPSED_FROM: {"N": "7"}}
        closed = {
            schema.BUCKET_FIELD_SGEN: {"N": "7"},
            schema.BUCKET_FIELD_RAISE: {"N": str(schema.COLLAPSE_FENCE)},
        }

        assert shard_lower.folded_by(closed, root)
        assert not shard_lower.folded_by({schema.BUCKET_FIELD_SGEN: {"N": "7"}}, root)
        assert not shard_lower.folded_by({**closed, schema.BUCKET_FIELD_SGEN: {"N": "6"}}, root)
        assert not shard_lower.folded_by(closed, {})


class TestTheGate:
    async def test_it_needs_the_release_s_lambdas(self, limiter, clock) -> None:  # noqa: F811
        repo = limiter._repository
        await repo.set_version_record(schema_version="1.0.0", lambda_version="0.18.0")
        with pytest.raises(VersionMismatchError, match="predate 0.19.0"):
            await repo.collapse_shards("e1", RESOURCE)

    async def test_it_ratchets_client_min_version(self, limiter, clock) -> None:  # noqa: F811
        from zae_limiter import __version__
        from zae_limiter.version import get_schema_version, parse_version

        repo = limiter._repository
        await repo.set_version_record(
            schema_version=get_schema_version(),
            lambda_version=__version__,
            client_min_version="0.0.0",
        )
        await repo.collapse_shards("e1", RESOURCE)
        stored = (await repo.get_version_record())["client_min_version"]
        assert parse_version(stored) > parse_version("0.18.0")


class TestVersionRefusal:
    def test_missing_record(self) -> None:
        from zae_limiter.version import collapse_refusal

        message, auto = collapse_refusal(False, None)
        assert "no version record" in message and "0.19.0" in message and auto is False

    def test_unknown_lambda_version(self) -> None:
        from zae_limiter.version import collapse_refusal

        message, auto = collapse_refusal(True, None)
        assert "Run 'zae-limiter upgrade' to deploy it" in message and auto is False

    def test_old_lambda_version(self) -> None:
        from zae_limiter.version import collapse_refusal

        message, auto = collapse_refusal(True, "0.18.0")
        assert "predate 0.19.0" in message and auto is True
