"""Tests for RateLimiter."""

import asyncio
import copy
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from botocore.exceptions import ClientError

from tests.fixtures.balances import balance_milli, empty_fill_instant
from tests.fixtures.lost_reply import ReplyFaults
from tests.fixtures.sharding import drain_wcu, mark_wcu_hot, pinned_shard
from tests.fixtures.windows import FIVE_HOURS_MS, SESSION_10, T0
from zae_limiter import (
    CacheStats,
    Limit,
    LimiterInfo,
    OnUnavailable,
    RateLimiter,
    RateLimiterUnavailable,
    RateLimitExceeded,
    ValidationError,
)
from zae_limiter.bucket import calculate_available
from zae_limiter.exceptions import (
    IAM_DOCS_URL,
    InvalidIdentifierError,
    InvalidNameError,
    LeaseExpiredError,
    PermissionDenied,
    VersionMismatchError,
)
from zae_limiter.infra.discovery import InfrastructureDiscovery
from zae_limiter.lease import Lease
from zae_limiter.models import Availability, BucketState, CreditCeiling
from zae_limiter.repository_protocol import SpeculativeResult
from zae_limiter.schedule import ScheduleEntry, retry_after_with_schedule
from zae_limiter.schema import (
    BUCKET_FIELD_CP,
    BUCKET_FIELD_FI,
    BUCKET_FIELD_GC,
    BUCKET_FIELD_RA,
    BUCKET_FIELD_RF,
    BUCKET_FIELD_RSA,
    BUCKET_FIELD_TK,
    BUCKET_FIELD_VU,
    BUCKET_FIELD_WS,
    GSI3_NAME,
    bucket_attr,
    pk_bucket,
    sk_state,
)


def freeze_clock(repo) -> int:
    """Pin ``repo._now_ms()`` to one instant for the rest of the test (#498).

    ``Repository._now_ms()`` is the single injectable token-bucket clock
    (#430); see :class:`TestClockSeam` for the full contract. Freezing it makes
    every later write and read observe zero elapsed time, so the lazy refill
    credits nothing and a read-back assertion cannot drift upward.

    **Why a read-back assertion drifts.** ``Limit.per_minute("rpm", 100)`` is
    ``capacity=100, refill_amount=100, refill_period_seconds=60`` — one token
    every 600 ms. ``available()`` refills lazily and read-only:
    ``RateLimiter.check_availability()`` reads ``_now_ms()`` once and calls
    ``bucket.calculate_available()``, which runs ``bucket.refill_bucket()`` and
    clamps at ``capacity``. So after an ``acquire(consume={"rpm": 1})`` leaves
    the bucket at 99, ``600 ms`` of wall clock between the write that stamped
    ``rf`` and the read flips ``99`` to ``100`` — exactly the ``assert 100 ==
    99`` that #498 hit in CI. (599 ms still reads 99:
    ``599 * 100_000 // 60_000 == 998`` millitokens, short of the 1_000 needed.)
    600 ms between two moto-backed calls is reachable on a loaded ``-n auto``
    runner, which is why it was intermittent.

    Call this *before* the ``acquire()``, so the ``rf`` stamp and the later
    read share one instant.

    Returns:
        The frozen instant, in epoch milliseconds.
    """
    frozen = repo._now_ms()
    repo._now_ms = lambda: frozen
    return frozen


async def exhaust_wcu(repo, entity_id: str, resource: str, shard_id: int = 0) -> None:
    """Leave a shard exactly as ``WCU_LIMIT_CAPACITY`` fast-path writes of
    ``{"rpm": 1}`` at one instant would, in two writes instead of a thousand.

    The first write is a real ``_speculative_consume_single`` so every side
    effect of the fast path (entity cache, shard-count learning) still happens.
    The rest are folded into one ``ADD`` of the same deltas the fast path
    applies per write, so the item's balances and counters land where the loop
    left them: ``-1000`` on a limit stored as ``tk``, or the debit's span
    ``1000 x S x rp`` on a fill instant (ADR-154), which every bucket created
    since #821 stores. A fill instant is projected exactly, so a drained
    ``wcu`` stays drained only while the clock is frozen.
    """
    from zae_limiter import schema

    await repo._speculative_consume_single(entity_id, resource, {"rpm": 1}, shard_id=shard_id)
    rest_milli = (schema.WCU_LIMIT_CAPACITY - 1) * 1000
    client = await repo._get_client()
    key = {
        "PK": {"S": schema.pk_bucket(repo._namespace_id, entity_id, resource, shard_id)},
        "SK": {"S": schema.sk_state()},
    }
    item = (await client.get_item(TableName=repo.table_name, Key=key, ConsistentRead=True))["Item"]
    names: dict[str, str] = {}
    values = {":pos": {"N": str(rest_milli)}}
    adds: list[str] = []
    for i, name in enumerate(("rpm", schema.WCU_LIMIT_NAME)):
        names[f"#c{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_TC)
        fill = schema.bucket_attr(name, schema.BUCKET_FIELD_FI)
        if fill in item:
            shards = (
                1
                if name == schema.WCU_LIMIT_NAME
                else int(item.get("shard_count", {"N": "1"})["N"])
            )
            period = int(item[schema.bucket_attr(name, schema.BUCKET_FIELD_RP)]["N"])
            names[f"#t{i}"] = fill
            values[f":d{i}"] = {"N": str(rest_milli * shards * period)}
        else:
            names[f"#t{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_TK)
            values[f":d{i}"] = {"N": str(-rest_milli)}
        adds += [f"#t{i} :d{i}", f"#c{i} :pos"]
    await client.update_item(
        TableName=repo.table_name,
        Key=key,
        UpdateExpression="ADD " + ", ".join(adds),
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values,
    )
    mark_wcu_hot(repo, entity_id, resource, shard_id)


async def owner_stamp(repo, entity_id: str) -> dict:
    """The owner generation and incarnation a bucket the limiter creates carries (ADR-150).

    ``build_composite_create`` keywords for a test that builds a bucket itself.
    A raise pins every shard's stamp on the owner's META (ADR-156, #821), so a
    bucket built without them is never raised.
    """
    from zae_limiter import schema

    client = await repo._get_client()
    meta = (
        await client.get_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_entity(repo._namespace_id, entity_id)},
                "SK": {"S": schema.sk_meta()},
            },
            ConsistentRead=True,
        )
    )["Item"]
    return {
        "pgen": int(meta[schema.ENTITY_FIELD_PGEN]["N"]),
        "pinc": schema.entity_incarnation(meta),
    }


async def as_legacy(repo, entity_id: str, resource: str, shard_id: int = 0) -> None:
    """Rewrite a bucket into the shape it had before fill instants (#818).

    Nothing creates one since #821. Every limit stored as a fill instant is
    stored as ``tk`` instead, holding its balance at the item's ``rf``, and
    ``xi`` goes: the legacy speculative write applies to it again, and its next
    slow pass converts it.
    """
    from zae_limiter import schema
    from zae_limiter.bucket import balance_milli_at

    client = await repo._get_client()
    key = {
        "PK": {"S": schema.pk_bucket(repo._namespace_id, entity_id, resource, shard_id)},
        "SK": {"S": schema.sk_state()},
    }
    item = (await client.get_item(TableName=repo.table_name, Key=key, ConsistentRead=True))["Item"]
    rf = int(item[schema.BUCKET_FIELD_RF]["N"])
    names = {"#xi": schema.BUCKET_FIELD_XI}
    values: dict[str, dict[str, str]] = {}
    sets: list[str] = []
    removes = ["#xi"]
    filled = [s for s in repo._deserialize_composite_bucket(item) if s.fill_instant is not None]
    for i, state in enumerate(filled):
        names[f"#t{i}"] = schema.bucket_attr(state.limit_name, schema.BUCKET_FIELD_TK)
        names[f"#f{i}"] = schema.bucket_attr(state.limit_name, schema.BUCKET_FIELD_FI)
        values[f":t{i}"] = {"N": str(balance_milli_at(state, rf))}
        sets.append(f"#t{i} = :t{i}")
        removes.append(f"#f{i}")
    update = f"REMOVE {', '.join(removes)}"
    if sets:
        update = f"SET {', '.join(sets)} {update}"
    await client.update_item(
        TableName=repo.table_name,
        Key=key,
        UpdateExpression=update,
        ExpressionAttributeNames=names,
        **({"ExpressionAttributeValues": values} if values else {}),
    )
    # An image this process kept of the item storing fill instants (the slow
    # path keeps what it wrote) would send the next write down the
    # fill-instant fast path, which its pins now refuse.
    repo._fill_images.forget((repo._namespace_id, entity_id, resource, shard_id))


async def drain_wcu_at(repo, entity_id: str, resource: str, shard_id: int, rf_ms: int) -> None:
    """Zero a shard's ``wcu`` as of ``rf_ms`` and pin the item's shared ``rf`` there.

    A ``wcu`` stored as a fill instant (#821) is set to the one that is empty
    at ``rf_ms`` (ADR-154); one stored as ``tk`` is set to 0. Either refills
    from there, so it stays drained only while the clock stays at ``rf_ms``.

    A drained fill instant is also what a lagging clock reading sees on a quiet
    shard (#848), so the split needs the write rate a real drain leaves
    (``tests.fixtures.sharding.mark_wcu_hot``).
    """
    from zae_limiter import schema

    client = await repo._get_client()
    key = {
        "PK": {"S": schema.pk_bucket(repo._namespace_id, entity_id, resource, shard_id)},
        "SK": {"S": schema.sk_state()},
    }
    item = (await client.get_item(TableName=repo.table_name, Key=key, ConsistentRead=True))["Item"]
    wcu = schema.WCU_LIMIT_NAME
    names = {"#rf": schema.BUCKET_FIELD_RF}
    values = {":rf": {"N": str(rf_ms)}}
    sets = ["#rf = :rf"]
    fill = schema.bucket_attr(wcu, schema.BUCKET_FIELD_FI)
    if fill in item:
        names["#w"] = fill
        values[":w"] = {"N": str(empty_fill_instant(item, wcu, rf_ms))}
    else:
        names["#w"] = schema.bucket_attr(wcu, schema.BUCKET_FIELD_TK)
        values[":w"] = {"N": "0"}
    sets.append("#w = :w")
    await client.update_item(
        TableName=repo.table_name,
        Key=key,
        UpdateExpression=f"SET {', '.join(sets)}",
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values,
    )
    mark_wcu_hot(repo, entity_id, resource, shard_id)


class TestRateLimiterEntities:
    """Tests for entity management."""

    async def test_create_entity(self, limiter):
        """Test creating an entity."""
        entity = await limiter.create_entity(
            entity_id="proj-1",
            name="Test Project",
            metadata={"tier": "premium"},
        )
        assert entity.id == "proj-1"
        assert entity.name == "Test Project"
        assert entity.parent_id is None
        assert entity.metadata == {"tier": "premium"}

    async def test_create_child_entity(self, limiter):
        """Test creating a child entity."""
        await limiter.create_entity(entity_id="proj-1")
        child = await limiter.create_entity(
            entity_id="key-1",
            name="API Key 1",
            parent_id="proj-1",
        )
        assert child.parent_id == "proj-1"

    async def test_get_entity(self, limiter):
        """Test getting an entity."""
        await limiter.create_entity(entity_id="proj-1", name="Test")
        entity = await limiter.get_entity("proj-1")
        assert entity is not None
        assert entity.id == "proj-1"

    async def test_get_nonexistent_entity(self, limiter):
        """Test getting a nonexistent entity."""
        entity = await limiter.get_entity("nonexistent")
        assert entity is None

    async def test_get_children(self, limiter):
        """Test getting children of a parent."""
        await limiter.create_entity(entity_id="proj-1")
        await limiter.create_entity(entity_id="key-1", parent_id="proj-1")
        await limiter.create_entity(entity_id="key-2", parent_id="proj-1")

        children = await limiter.get_children("proj-1")
        assert len(children) == 2
        child_ids = {c.id for c in children}
        assert child_ids == {"key-1", "key-2"}

    async def test_delete_entity(self, limiter):
        """Test deleting an entity."""
        await limiter.create_entity(entity_id="proj-1")
        await limiter.delete_entity("proj-1")
        entity = await limiter.get_entity("proj-1")
        assert entity is None


class TestRateLimiterAcquire:
    """Tests for acquire functionality."""

    async def test_acquire_success(self, limiter):
        """Test successful rate limit acquisition."""
        limits = [Limit.per_minute("rpm", 100)]

        async with limiter.acquire(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
            consume={"rpm": 1},
        ) as lease:
            assert lease.consumed == {"rpm": 1}

    async def test_acquire_multiple_limits(self, limiter):
        """Test acquiring multiple limits at once."""
        limits = [
            Limit.per_minute("rpm", 100),
            Limit.per_minute("tpm", 10_000),
        ]

        async with limiter.acquire(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
            consume={"rpm": 1, "tpm": 500},
        ) as lease:
            assert lease.consumed == {"rpm": 1, "tpm": 500}

    async def test_acquire_exceeds_limit(self, limiter):
        """Test that exceeding limit raises exception."""
        limits = [Limit.per_minute("rpm", 10)]

        with pytest.raises(RateLimitExceeded) as exc_info:
            async with limiter.acquire(
                entity_id="key-1",
                resource="gpt-4",
                limits=limits,
                consume={"rpm": 20},
            ):
                pass

        exc = exc_info.value
        assert len(exc.violations) == 1
        assert exc.violations[0].limit_name == "rpm"
        assert exc.violations[0].requested == 20
        assert exc.violations[0].available == 10
        assert exc.retry_after_seconds > 0

    async def test_acquire_exception_includes_all_limits(self, limiter):
        """Test that exception includes status of all limits."""
        limits = [
            Limit.per_minute("rpm", 100),  # will pass
            Limit.per_minute("tpm", 100),  # will fail
        ]

        with pytest.raises(RateLimitExceeded) as exc_info:
            async with limiter.acquire(
                entity_id="key-1",
                resource="gpt-4",
                limits=limits,
                consume={"rpm": 1, "tpm": 200},
            ):
                pass

        exc = exc_info.value
        assert len(exc.statuses) == 2
        assert len(exc.violations) == 1
        assert len(exc.passed) == 1
        assert exc.passed[0].limit_name == "rpm"
        assert exc.violations[0].limit_name == "tpm"

    async def test_acquire_rollback_on_exception(self, limiter):
        """Test that consumption is rolled back on exception."""
        limits = [Limit.per_minute("rpm", 100)]

        try:
            async with limiter.acquire(
                entity_id="key-1",
                resource="gpt-4",
                limits=limits,
                consume={"rpm": 10},
            ):
                raise ValueError("Simulated error")
        except ValueError:
            pass

        # Check that capacity is still available
        available = await limiter.available(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
        )
        # Bucket should still have full capacity (no commit happened).
        # Immune to clock drift (#503): 100 is the capacity ceiling and
        # `refill_bucket()` clamps there, so this cannot drift upward.
        assert available["rpm"] == 100

    async def test_acquire_fallback_when_batch_not_supported(self, limiter, monkeypatch):
        """Test that acquire falls back to sequential get_buckets when batch not supported."""
        from zae_limiter.models import BackendCapabilities

        limits = [Limit.per_minute("rpm", 100)]

        # First, create a bucket with batch operations enabled
        async with limiter.acquire(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
            consume={"rpm": 1},
        ) as lease:
            assert lease.consumed == {"rpm": 1}

        # Now override capabilities to disable batch operations
        no_batch_capabilities = BackendCapabilities(
            supports_audit_logging=True,
            supports_usage_snapshots=True,
            supports_infrastructure_management=True,
            supports_change_streams=True,
            supports_batch_operations=False,  # Disable batch
        )
        monkeypatch.setattr(limiter._repository, "_capabilities", no_batch_capabilities)

        # Second acquire should use fallback path with existing bucket
        async with limiter.acquire(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
            consume={"rpm": 1},
        ) as lease:
            assert lease.consumed == {"rpm": 1}


class TestRateLimiterRefillRecovery:
    """Wait-then-acquire: an exhausted bucket recovers after enough time passes.

    Regression for the stale slow-path bucket discriminator (buckets moved to
    SK=#STATE in the per-shard migration, but batch_get_entity_and_buckets still
    filtered on the old "#BUCKET#" prefix). With buckets silently dropped, the
    refill-recovery fallback treated existing buckets as new and the conditional
    write failed with a bogus retry_after=0.0 instead of refilling.
    """

    async def test_acquire_succeeds_after_refill_wait(self, limiter):
        """Exhaust a bucket, wait for refill, and acquire again (speculative on)."""
        # 100 tokens, refills the full bucket every second.
        limits = [Limit.custom("rpm", capacity=100, refill_amount=100, refill_period_seconds=1)]

        # Drain the bucket completely.
        async with limiter.acquire("key-1", "gpt-4", limits=limits, consume={"rpm": 100}):
            pass

        # Immediately exhausted: rejection must report a real wait, not 0.0.
        with pytest.raises(RateLimitExceeded) as exc_info:
            async with limiter.acquire("key-1", "gpt-4", limits=limits, consume={"rpm": 100}):
                pass
        assert exc_info.value.retry_after_seconds > 0

        # After refilling, the same acquire must succeed.
        await asyncio.sleep(1.1)
        async with limiter.acquire("key-1", "gpt-4", limits=limits, consume={"rpm": 50}) as lease:
            assert lease.consumed == {"rpm": 50}

    async def test_acquire_succeeds_after_refill_wait_non_speculative(self, limiter):
        """Same recovery on the pure slow path (speculative writes disabled)."""
        slow = RateLimiter(repository=limiter._repository, speculative_writes=False)
        limits = [Limit.custom("rpm", capacity=100, refill_amount=100, refill_period_seconds=1)]

        async with slow.acquire("key-2", "gpt-4", limits=limits, consume={"rpm": 100}):
            pass

        with pytest.raises(RateLimitExceeded) as exc_info:
            async with slow.acquire("key-2", "gpt-4", limits=limits, consume={"rpm": 100}):
                pass
        assert exc_info.value.retry_after_seconds > 0

        await asyncio.sleep(1.1)
        async with slow.acquire("key-2", "gpt-4", limits=limits, consume={"rpm": 50}) as lease:
            assert lease.consumed == {"rpm": 50}


class TestClockSeam:
    """``Repository._now_ms()`` is the injectable token-bucket clock (#430).

    Every clock read that feeds refill math, an ``rf`` stamp or a bucket TTL
    routes through ``_now_ms()``, so a test controls that clock by patching
    one method — no ``sleep``, and no patching of the global ``time``
    module, which would also move moto's and botocore's clocks. It is not
    the library's only clock: ``config_cache`` ages in *seconds* against
    ``time.time()`` and is deliberately out of scope for #430, so advancing
    this seam ages buckets but leaves cached config exactly as it was.

    **One instant per write, not per acquire.** A single speculative
    ``UpdateItem`` derives its ``ttl`` stamp, its TTL-expiry guard and the
    caller's admission decision from one reading. The slow path reads again
    on purpose: it runs after a ``BatchGetItem`` and then commits a
    transaction, and reusing the fast path's instant across those round
    trips would stamp ``rf`` in the past and under-refill. The counts are
    the contract, and each row below is pinned by a test here:

    ===================================== ========
    Path                                  readings
    ===================================== ========
    Warm speculative fast path            1
    ``speculative_writes=False``          2
    Speculative miss, then the slow path  3
    ===================================== ========

    #222 (scheduled limits) is why the speculative write needs its single
    instant: it puts an item-level ``vu`` (valid-until, epoch ms) into that
    ConditionExpression. The slow path always runs *after* the fast path, so
    ``now_slow >= now_fast`` — and with two readings straddling a window
    boundary ``T`` (``now_fast < T <= now_slow``) the fast path evaluates
    ``vu`` while still inside the expiring window and passes, then the slow
    path materialises tokens at ``now_slow``, already past ``T``, minting
    the old window's allowance into the new one. One reading per write
    closes that gap.
    """

    LIMITS = [Limit.custom("rpm", capacity=100, refill_amount=100, refill_period_seconds=60)]

    @staticmethod
    def _counting_clock(repo, step_ms: int = 60_000):
        """Patch ``repo._now_ms`` with a counter; return the list of readings.

        Each reading jumps a full minute, so a surviving second read cannot
        be confused with the first — while staying inside the bucket TTL, so
        the speculative write's expiry guard still passes.
        """
        readings: list[int] = []
        base = repo._now_ms()

        def fake_now_ms() -> int:
            readings.append(base + step_ms * len(readings))
            return readings[-1]

        repo._now_ms = fake_now_ms
        return readings

    async def test_acquire_reads_the_clock_once(self, limiter):
        """One speculative ``acquire()`` observes exactly one ``_now_ms()``."""
        repo = limiter._repository

        # Warm up: create the bucket and the entity cache so the measured
        # acquire is a pure speculative fast path.
        async with limiter.acquire("clock-1", "gpt-4", limits=self.LIMITS, consume={"rpm": 1}):
            pass

        readings = self._counting_clock(repo)
        async with limiter.acquire("clock-1", "gpt-4", limits=self.LIMITS, consume={"rpm": 1}):
            pass

        assert len(readings) == 1, f"acquire() read the clock {len(readings)} times: {readings}"

    async def test_non_speculative_acquire_reads_the_clock_twice(self, limiter):
        """``speculative_writes=False``: the slow path, then the lease commit.

        Pins the second row of the contract. `_do_acquire()` reads to refill
        and admit; `Lease._commit_initial()` reads again to stamp ``rf`` on
        the transaction it is about to send. Reusing the first reading would
        backdate ``rf`` by the BatchGetItem round trip.
        """
        repo = limiter._repository
        slow = RateLimiter(repository=repo, speculative_writes=False)

        # Warm up: create the bucket and the entity, so the measured acquire
        # is a plain slow-path admission rather than a bucket creation.
        async with slow.acquire("clock-4", "gpt-4", limits=self.LIMITS, consume={"rpm": 1}):
            pass

        readings = self._counting_clock(repo)
        async with slow.acquire("clock-4", "gpt-4", limits=self.LIMITS, consume={"rpm": 1}):
            pass

        assert len(readings) == 2, f"acquire() read the clock {len(readings)} times: {readings}"

    async def test_speculative_miss_falls_back_and_reads_three_times(self, limiter):
        """A speculative miss adds the fast path's reading to the slow path's.

        Pins the third row: fast path (1) + ``_do_acquire`` (2) +
        ``Lease._commit_initial`` (3). The bucket does not exist yet, so the
        conditional ``UpdateItem`` fails with ``BUCKET_MISSING`` and the slow
        path creates it.
        """
        repo = limiter._repository

        # Warm up on a *different* entity so `_ensure_initialized()` and the
        # config cache are settled; the measured entity stays untouched, so
        # its first acquire is a genuine speculative miss.
        async with limiter.acquire("clock-5-warm", "gpt-4", limits=self.LIMITS, consume={"rpm": 1}):
            pass

        readings = self._counting_clock(repo)
        async with limiter.acquire("clock-5", "gpt-4", limits=self.LIMITS, consume={"rpm": 1}):
            pass

        assert len(readings) == 3, f"acquire() read the clock {len(readings)} times: {readings}"

    async def test_speculative_consume_stamps_a_single_instant(self, limiter):
        """``ttl`` and the TTL-expiry guard derive from the same reading."""
        repo = limiter._repository

        async with limiter.acquire("clock-2", "gpt-4", limits=self.LIMITS, consume={"rpm": 1}):
            pass

        client = await repo._get_client()
        captured: list[dict] = []
        original_update_item = client.update_item

        async def spy_update_item(**kwargs):
            captured.append(kwargs)
            return await original_update_item(**kwargs)

        client.update_item = spy_update_item
        readings = self._counting_clock(repo)
        try:
            result = await repo.speculative_consume(
                "clock-2", "gpt-4", {"rpm": 1}, ttl_seconds=3600
            )
        finally:
            client.update_item = original_update_item

        assert result.success
        assert len(readings) == 1, (
            f"speculative_consume() read the clock {len(readings)} times: {readings}"
        )
        now_ms = readings[0]
        values = captured[0]["ExpressionAttributeValues"]
        # calculate_ttl(now_ms, 3600) == now_ms // 1000 + 3600
        assert int(values[":ttl"]["N"]) == now_ms // 1000 + 3600
        assert int(values[":now_epoch"]["N"]) == now_ms // 1000

    async def test_now_ms_alone_drives_refill_recovery(self, limiter):
        """Exhaust, advance the clock via ``_now_ms`` only, acquire again.

        No ``sleep``, no patching of the global ``time`` module.
        """
        repo = limiter._repository
        clock = {"now": repo._now_ms()}
        repo._now_ms = lambda: clock["now"]

        # Drain the bucket completely.
        async with limiter.acquire("clock-3", "gpt-4", limits=self.LIMITS, consume={"rpm": 100}):
            pass

        # Frozen clock: no refill has happened, so this must be rejected.
        with pytest.raises(RateLimitExceeded):
            async with limiter.acquire(
                "clock-3", "gpt-4", limits=self.LIMITS, consume={"rpm": 100}
            ):
                pass

        # Advance one full refill period through the seam alone.
        clock["now"] += 60_000

        async with limiter.acquire(
            "clock-3", "gpt-4", limits=self.LIMITS, consume={"rpm": 100}
        ) as lease:
            assert lease.consumed == {"rpm": 100}


class TestRateLimiterLease:
    """Tests for Lease functionality."""

    async def test_lease_consume(self, limiter):
        """Test consuming additional tokens via lease."""
        limits = [Limit.per_minute("tpm", 10_000)]

        async with limiter.acquire(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
            consume={"tpm": 500},
        ) as lease:
            await lease.consume(tpm=500)
            assert lease.consumed == {"tpm": 1000}

    async def test_lease_consume_exceeds_limit(self, limiter):
        """Test that lease.consume raises when exceeding limit."""
        limits = [Limit.per_minute("tpm", 1000)]

        async with limiter.acquire(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
            consume={"tpm": 500},
        ) as lease:
            with pytest.raises(RateLimitExceeded):
                await lease.consume(tpm=600)

    async def test_lease_adjust(self, limiter):
        """Test adjusting consumption (unchecked)."""
        limits = [Limit.per_minute("tpm", 1000)]

        async with limiter.acquire(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
            consume={"tpm": 500},
        ) as lease:
            # Adjust by additional 1000 (goes over limit)
            await lease.adjust(tpm=1000)
            assert lease.consumed == {"tpm": 1500}  # over limit but allowed

    async def test_lease_release(self, limiter):
        """Test releasing tokens back."""
        limits = [Limit.per_minute("tpm", 1000)]

        async with limiter.acquire(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
            consume={"tpm": 500},
        ) as lease:
            await lease.release(tpm=200)
            assert lease.consumed == {"tpm": 300}


class TestLeaseEdgeCases:
    """Tests for Lease edge cases (committed/rolled-back state, zero amounts)."""

    async def test_consume_after_commit_raises(self, limiter):
        """consume() on a committed lease raises LeaseExpiredError."""
        limits = [Limit.per_minute("tpm", 10_000)]

        async with limiter.acquire(
            entity_id="key-edge-1",
            resource="gpt-4",
            limits=limits,
            consume={"tpm": 100},
        ) as lease:
            pass  # commit happens on exit

        with pytest.raises(LeaseExpiredError):
            await lease.consume(tpm=50)

    async def test_adjust_after_commit_raises(self, limiter):
        """adjust() on a committed lease raises LeaseExpiredError."""
        limits = [Limit.per_minute("tpm", 10_000)]

        async with limiter.acquire(
            entity_id="key-edge-2",
            resource="gpt-4",
            limits=limits,
            consume={"tpm": 100},
        ) as lease:
            pass

        with pytest.raises(LeaseExpiredError):
            await lease.adjust(tpm=50)

    async def test_release_after_commit_raises(self, limiter):
        """release() on a committed lease raises LeaseExpiredError.

        release() no longer delegates to adjust() (#455), so it carries its
        own expiry guard and needs its own test.
        """
        limits = [Limit.per_minute("tpm", 10_000)]

        async with limiter.acquire(
            entity_id="key-edge-2b",
            resource="gpt-4",
            limits=limits,
            consume={"tpm": 100},
        ) as lease:
            pass

        with pytest.raises(LeaseExpiredError):
            await lease.release(tpm=50)

    async def test_consume_zero_amount_is_noop(self, limiter):
        """consume() with zero amount skips processing."""
        limits = [Limit.per_minute("rpm", 100), Limit.per_minute("tpm", 10_000)]

        async with limiter.acquire(
            entity_id="key-edge-3",
            resource="gpt-4",
            limits=limits,
            consume={"rpm": 1, "tpm": 100},
        ) as lease:
            # Consume only rpm, tpm=0 should be skipped
            await lease.consume(rpm=1)
            assert lease.consumed == {"rpm": 2, "tpm": 100}

    async def test_adjust_zero_amount_is_noop(self, limiter):
        """adjust() with zero amount skips processing."""
        limits = [Limit.per_minute("rpm", 100), Limit.per_minute("tpm", 10_000)]

        async with limiter.acquire(
            entity_id="key-edge-4",
            resource="gpt-4",
            limits=limits,
            consume={"rpm": 1, "tpm": 100},
        ) as lease:
            await lease.adjust(rpm=5)  # only rpm, tpm=0 skipped
            assert lease.consumed == {"rpm": 6, "tpm": 100}


class TestLeaseRetryPath:
    """Tests for lease _commit retry path and helpers (ADR-115)."""

    @pytest.mark.parametrize("kind", ["read-timeout", "connection-closed"])
    def test_a_transport_error_is_neither_a_lost_condition_nor_a_conflict(self, kind):
        """botocore's HTTP errors carry `response = None`: reading an error
        code off it raised `AttributeError` and hid the real error."""
        from botocore.exceptions import ConnectionClosedError, ReadTimeoutError

        from zae_limiter.lease import _is_condition_check_failure, _is_transaction_conflict

        exc = (
            ReadTimeoutError(endpoint_url="https://dynamodb")
            if kind == "read-timeout"
            else ConnectionClosedError(endpoint_url="https://dynamodb")
        )
        assert exc.response is None
        assert _is_condition_check_failure(exc) is False
        assert _is_transaction_conflict(exc) is False

    def test_is_condition_check_failure_by_class_name(self):
        """Detects ConditionalCheckFailedException by class name."""
        from zae_limiter.lease import _is_condition_check_failure

        # Use type() to create class with AWS name (avoids N818 lint rule)
        exc_cls = type("ConditionalCheckFailedException", (Exception,), {})
        assert _is_condition_check_failure(exc_cls()) is True

    def test_is_condition_check_failure_transaction_canceled_with_condition_reason(self):
        """TransactionCanceledException with ConditionalCheckFailed reason → True."""
        from zae_limiter.lease import _is_condition_check_failure

        exc_cls = type("TransactionCanceledException", (Exception,), {})
        exc = exc_cls()
        exc.response = {  # type: ignore[attr-defined]
            "Error": {"Code": "TransactionCanceledException"},
            "CancellationReasons": [
                {"Code": "ConditionalCheckFailed"},
                {"Code": "None"},
            ],
        }
        assert _is_condition_check_failure(exc) is True

    def test_is_condition_check_failure_transaction_conflict_only(self):
        """TransactionCanceledException with only TransactionConflict → False."""
        from zae_limiter.lease import _is_condition_check_failure

        exc_cls = type("TransactionCanceledException", (Exception,), {})
        exc = exc_cls()
        exc.response = {  # type: ignore[attr-defined]
            "Error": {"Code": "TransactionCanceledException"},
            "CancellationReasons": [
                {"Code": "None"},
                {"Code": "TransactionConflict"},
            ],
        }
        assert _is_condition_check_failure(exc) is False

    def test_is_condition_check_failure_mixed_reasons(self):
        """Mixed ConditionalCheckFailed + TransactionConflict → True."""
        from zae_limiter.lease import _is_condition_check_failure

        exc_cls = type("TransactionCanceledException", (Exception,), {})
        exc = exc_cls()
        exc.response = {  # type: ignore[attr-defined]
            "Error": {"Code": "TransactionCanceledException"},
            "CancellationReasons": [
                {"Code": "ConditionalCheckFailed"},
                {"Code": "TransactionConflict"},
            ],
        }
        assert _is_condition_check_failure(exc) is True

    def test_is_condition_check_failure_transaction_canceled_no_response(self):
        """TransactionCanceledException without response attribute → False."""
        from zae_limiter.lease import _is_condition_check_failure

        exc_cls = type("TransactionCanceledException", (Exception,), {})
        assert _is_condition_check_failure(exc_cls()) is False

    def test_is_condition_check_failure_client_error(self):
        """Detects ConditionalCheckFailedException via botocore ClientError response."""
        from zae_limiter.lease import _is_condition_check_failure

        exc = Exception("test")
        exc.response = {  # type: ignore[attr-defined]
            "Error": {"Code": "ConditionalCheckFailedException"},
        }
        assert _is_condition_check_failure(exc) is True

    def test_is_condition_check_failure_unrelated(self):
        """Returns False for unrelated exceptions."""
        from zae_limiter.lease import _is_condition_check_failure

        assert _is_condition_check_failure(ValueError("test")) is False

    def test_is_transaction_conflict_pure_conflict(self):
        """TransactionCanceledException with TransactionConflict → True."""
        from zae_limiter.lease import _is_transaction_conflict

        exc_cls = type("TransactionCanceledException", (Exception,), {})
        exc = exc_cls()
        exc.response = {  # type: ignore[attr-defined]
            "Error": {"Code": "TransactionCanceledException"},
            "CancellationReasons": [
                {"Code": "None"},
                {"Code": "TransactionConflict"},
            ],
        }
        assert _is_transaction_conflict(exc) is True

    def test_is_transaction_conflict_condition_check_only(self):
        """TransactionCanceledException with only ConditionalCheckFailed → False."""
        from zae_limiter.lease import _is_transaction_conflict

        exc_cls = type("TransactionCanceledException", (Exception,), {})
        exc = exc_cls()
        exc.response = {  # type: ignore[attr-defined]
            "Error": {"Code": "TransactionCanceledException"},
            "CancellationReasons": [
                {"Code": "ConditionalCheckFailed"},
                {"Code": "None"},
            ],
        }
        assert _is_transaction_conflict(exc) is False

    def test_is_transaction_conflict_unrelated(self):
        """Returns False for unrelated exceptions."""
        from zae_limiter.lease import _is_transaction_conflict

        assert _is_transaction_conflict(ValueError("test")) is False

    def test_is_transaction_conflict_client_error(self):
        """TransactionConflict via botocore ClientError response."""
        from zae_limiter.lease import _is_transaction_conflict

        exc = Exception("test")
        exc.response = {  # type: ignore[attr-defined]
            "Error": {"Code": "TransactionCanceledException"},
            "CancellationReasons": [
                {"Code": "TransactionConflict"},
            ],
        }
        assert _is_transaction_conflict(exc) is True

    def test_build_retry_failure_statuses(self):
        """Builds LimitStatus list for retry failure with computed retry_after."""
        from zae_limiter.lease import LeaseEntry, _build_retry_failure_statuses

        limit = Limit.per_minute("rpm", 100)
        state = MagicMock()
        state.tokens_milli = 50_000
        state.retry_refill_amount_milli.return_value = 100_000
        state.effective_refill_period_ms.return_value = 60_000
        # The boundary walk reads the undivided base and both schedule tuples
        # off the state and narrows them itself (#222 §7), so a mock has to
        # supply real integers here rather than MagicMocks.
        state.capacity_milli = 100_000
        state.refill_amount_milli = 100_000
        state.refill_period_ms = 60_000
        state.sched = ()
        state.reset_sched = ()
        state.shard_count = 1
        state.report_shard_count = 1
        state.report_top_up_milli = 0
        state.soft_until_ms = None  # hard: no soft stamp (ADR-151)
        # No duration window (ADR-139): the wait is the schedule walk's, not
        # the time to a window's end.
        state.window_end_ms = None
        entry = LeaseEntry(
            entity_id="e1",
            resource="gpt-4",
            limit=limit,
            state=state,
            consumed=60,
        )
        # An undeclared carrier entry (#455) must not appear in the statuses.
        undeclared_state = MagicMock()
        undeclared_state.tokens_milli = 0
        undeclared_state.shard_count = 1
        undeclared_state.report_shard_count = 1
        undeclared_state.report_top_up_milli = 0
        undeclared = LeaseEntry(
            entity_id="e1",
            resource="gpt-4",
            limit=Limit.per_minute("tpm", 1000),
            state=undeclared_state,
            consumed=0,
            _declared=False,
        )
        statuses = _build_retry_failure_statuses([entry, undeclared], now_ms=1000)
        assert len(statuses) == 1
        assert statuses[0].entity_id == "e1"
        assert statuses[0].limit_name == "rpm"
        assert statuses[0].available == 50
        assert statuses[0].requested == 60
        assert statuses[0].exceeded is True
        # deficit = 60*1000 - 50_000 = 10_000 milli
        # retry_after = (10_000 * 60_000 / 100_000 + 1) / 1000 = 6.001
        assert statuses[0].retry_after_seconds > 0.0

    def test_build_retry_failure_statuses_no_deficit(self):
        """No deficit in memory still reports a wait, never a literal 0 (#633).

        The status is exceeded — the retry's write failed — and a 429 saying
        "retry after 0" is read as "retry now", a hot loop. Floored at 1 ms."""
        from zae_limiter.lease import LeaseEntry, _build_retry_failure_statuses

        limit = Limit.per_minute("rpm", 100)
        state = MagicMock()
        state.tokens_milli = 100_000
        state.retry_refill_amount_milli.return_value = 100_000
        state.effective_refill_period_ms.return_value = 60_000
        state.refill_period_ms = 60_000
        state.shard_count = 1
        state.report_shard_count = 1
        state.report_top_up_milli = 0
        state.soft_until_ms = None  # hard: no soft stamp (ADR-151)
        entry = LeaseEntry(
            entity_id="e1",
            resource="gpt-4",
            limit=limit,
            state=state,
            consumed=10,
        )
        statuses = _build_retry_failure_statuses([entry], now_ms=1000)
        assert statuses[0].retry_after_seconds == 0.001

    async def test_commit_retry_on_condition_failure(self, limiter):
        """Commit retries with consumption-only on optimistic lock failure."""
        limits = [Limit.per_minute("tpm", 10_000)]

        async with limiter.acquire(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
            consume={"tpm": 100},
        ) as lease:
            # Verify the consume happened in the lease
            assert lease.consumed == {"tpm": 100}
        # Commit succeeds via normal path (no actual contention in moto)

    async def test_commit_retry_raises_rate_limit_exceeded(self):
        """When both normal and retry writes fail, raises RateLimitExceeded."""
        from zae_limiter.lease import Lease, LeaseEntry

        limit = Limit.per_minute("rpm", 100)
        state = MagicMock()
        state.tokens_milli = 50_000
        state.last_refill_ms = 1000
        state.total_consumed_milli = None
        state.retry_refill_amount_milli.return_value = 100_000
        state.effective_refill_period_ms.return_value = 60_000
        state.refill_period_ms = 60_000
        state.shard_count = 1
        state.report_shard_count = 1
        state.report_top_up_milli = 0
        state.soft_until_ms = None  # hard: no soft stamp (ADR-151)
        state.fill_instant = None  # stored as `tk` (#818)
        state.raise_until_ms = None  # no raise holds it (ADR-156)
        state.stored_generation = None  # not read off an item (#858)

        entry = LeaseEntry(
            entity_id="e1",
            resource="gpt-4",
            limit=limit,
            state=state,
            consumed=10,
            _original_tokens_milli=100_000,
            _original_rf_ms=1000,
        )

        # Create a mock repo that raises ConditionalCheckFailed
        mock_repo = AsyncMock()
        exc_cls = type("TransactionCanceledException", (Exception,), {})
        condition_exc = exc_cls()
        condition_exc.response = {  # type: ignore[attr-defined]
            "Error": {"Code": "TransactionCanceledException"},
            "CancellationReasons": [{"Code": "ConditionalCheckFailed"}],
        }
        mock_repo.transact_write.side_effect = condition_exc
        mock_repo.build_composite_normal.return_value = {"Update": {}}
        mock_repo.build_composite_retry.return_value = {"Update": {}}
        mock_repo._bucket_ttl_refill_multiplier = 7
        # Sync on the real Repository (issue #430): an AsyncMock attribute
        # would hand the lease an un-awaited coroutine as `now_ms`, which
        # then flows into the mocked builders and leaks a RuntimeWarning.
        mock_repo._now_ms = MagicMock(return_value=1000)

        lease = Lease(repository=mock_repo, entries=[entry])
        with pytest.raises(RateLimitExceeded):
            await lease._commit_initial()


class TestWriteOnEnter:
    """Tests for write-on-enter behavior (Issue #309).

    Verifies _commit_initial(), _commit_adjustments(), and _rollback() paths.
    """

    def _make_entry(self, consumed=10, is_new=False, initial_consumed=0, entity_id="e1"):
        """Create a LeaseEntry with mock state."""
        from zae_limiter.lease import LeaseEntry

        limit = Limit.per_minute("rpm", 100)
        state = MagicMock()
        state.tokens_milli = 90_000
        state.last_refill_ms = 1000
        state.total_consumed_milli = None
        state.retry_refill_amount_milli.return_value = 100_000
        state.effective_refill_period_ms.return_value = 60_000
        state.refill_period_ms = 60_000
        state.shard_count = 1
        state.report_shard_count = 1
        state.report_top_up_milli = 0
        state.soft_until_ms = None  # hard: no soft stamp (ADR-151)
        state.capacity_milli = 100_000
        state.grant_count = None
        state.stored_vu_read = True
        state.stored_vu_ms = None
        state.stored_item_sched_raw = (None, None, None)
        state.stored_sched_raw = (None, None)
        state.fill_instant = None  # stored as `tk` (#818)
        state.raise_until_ms = None  # no raise holds it (ADR-156)
        state.stored_generation = None  # not read off an item (#858)
        state.limit_name = "rpm"
        return LeaseEntry(
            entity_id=entity_id,
            resource="gpt-4",
            limit=limit,
            state=state,
            consumed=consumed,
            _original_tokens_milli=100_000,
            _original_rf_ms=1000,
            _is_new=is_new,
            _initial_consumed=initial_consumed,
        )

    def _make_mock_repo(self):
        """Create a mock repository."""
        repo = AsyncMock()
        repo.build_composite_normal.return_value = {"Update": {}}
        repo.build_composite_create.return_value = {"Put": {}}
        repo.build_composite_retry.return_value = {"Update": {}}
        repo.build_composite_adjust.return_value = {"Update": {}}
        repo._bucket_ttl_refill_multiplier = 7
        # `_now_ms()` is sync on the real Repository (issue #430). Left as an
        # AsyncMock attribute it returns a coroutine nobody awaits, which the
        # lease then passes as `now_ms` into the mocked builders — harmless to
        # the assertions, but it leaks "coroutine was never awaited"
        # RuntimeWarnings and fails under -W error::RuntimeWarning.
        repo._now_ms = MagicMock(return_value=1000)
        # A backend without the optional shard-0 guard (ADR-157): creates go unguarded.
        del repo.build_shard_guard
        return repo

    async def test_commit_initial_empty_entries(self):
        """_commit_initial is no-op with empty entries (lines 259-263)."""
        from zae_limiter.lease import Lease

        mock_repo = self._make_mock_repo()
        lease = Lease(repository=mock_repo, entries=[])
        await lease._commit_initial()

        assert lease._initial_committed is True
        mock_repo.transact_write.assert_not_called()

    async def test_commit_initial_non_condition_check_reraises(self):
        """Non-condition-check exceptions propagate from _commit_initial (line 269)."""
        from zae_limiter.lease import Lease

        entry = self._make_entry()
        mock_repo = self._make_mock_repo()
        mock_repo.transact_write.side_effect = RuntimeError("network error")

        lease = Lease(repository=mock_repo, entries=[entry])
        with pytest.raises(RuntimeError, match="network error"):
            await lease._commit_initial()

    async def test_commit_initial_create_race_retry(self):
        """Create race falls through to retry path (lines 275-278)."""
        from zae_limiter.lease import Lease

        entry = self._make_entry(is_new=True)
        mock_repo = self._make_mock_repo()

        exc_cls = type("TransactionCanceledException", (Exception,), {})
        exc = exc_cls()
        exc.response = {  # type: ignore[attr-defined]
            "Error": {"Code": "TransactionCanceledException"},
            "CancellationReasons": [{"Code": "ConditionalCheckFailed"}],
        }
        mock_repo.transact_write.side_effect = [exc, None]

        lease = Lease(repository=mock_repo, entries=[entry])
        await lease._commit_initial()

        assert lease._initial_committed is True
        assert mock_repo.transact_write.call_count == 2
        # Second call uses retry items
        mock_repo.build_composite_retry.assert_called_once()

    async def test_commit_initial_create_targets_the_entry_shard(self):
        """A new bucket is created on the shard the acquire selected, stamped
        with the cached shard_count (issue #439)."""
        from zae_limiter.lease import Lease

        entry = self._make_entry(is_new=True)
        entry._shard_id = 3
        entry._shard_count = 4
        mock_repo = self._make_mock_repo()

        lease = Lease(repository=mock_repo, entries=[entry])
        await lease._commit_initial()

        kwargs = mock_repo.build_composite_create.call_args.kwargs
        assert kwargs["shard_id"] == 3
        assert kwargs["shard_count"] == 4

    async def test_commit_initial_normal_targets_the_entry_shard(self):
        """An existing sharded bucket is debited on its own shard (issue #439)."""
        from zae_limiter.lease import Lease

        entry = self._make_entry()
        entry._shard_id = 2
        mock_repo = self._make_mock_repo()

        lease = Lease(repository=mock_repo, entries=[entry])
        await lease._commit_initial()

        assert mock_repo.build_composite_normal.call_args.kwargs["shard_id"] == 2

    async def test_commit_initial_reissues_the_put_when_a_sibling_failed(self):
        """A cancelled transaction rolls back every item. If the new-shard Put
        was innocent (reason ``None``) and only the parent's rf lock failed,
        the retry must re-issue the Put and debit the parent consumption-only;
        a consumption-only retry against the still-missing shard would fail
        its ``tk >= consumed`` condition and surface as RateLimitExceeded."""
        from zae_limiter.lease import Lease

        child = self._make_entry(is_new=True, entity_id="e1")
        child._shard_id = 1
        parent = self._make_entry(entity_id="p1")
        mock_repo = self._make_mock_repo()
        # Plain (non-async) builders so the transaction items compare by value
        mock_repo.build_composite_create = MagicMock(return_value={"Put": {"who": "e1"}})
        mock_repo.build_composite_normal = MagicMock(return_value={"Update": {"who": "p1-rf"}})
        mock_repo.build_composite_retry = MagicMock(return_value={"Update": {"who": "p1"}})

        exc_cls = type(
            "TransactionCanceledException",
            (Exception,),
            {
                "response": {
                    "Error": {"Code": "TransactionCanceledException"},
                    "CancellationReasons": [{"Code": "None"}, {"Code": "ConditionalCheckFailed"}],
                }
            },
        )
        mock_repo.transact_write.side_effect = [exc_cls(), None]

        lease = Lease(repository=mock_repo, entries=[child, parent])
        await lease._commit_initial()

        assert lease._initial_committed is True
        retry_items = mock_repo.transact_write.call_args_list[1].args[0]
        assert retry_items == [{"Put": {"who": "e1"}}, {"Update": {"who": "p1"}}]
        mock_repo.build_composite_retry.assert_called_once()
        assert mock_repo.build_composite_retry.call_args.kwargs["entity_id"] == "p1"

    def test_retry_failure_statuses_use_the_effective_refill(self):
        """A sharded bucket refills at refill_amount // shard_count, so the
        retry-path retry_after must use that share, not the undivided rate."""
        from zae_limiter.lease import LeaseEntry, _build_retry_failure_statuses

        limit = Limit.custom("rpm", 1000, refill_amount=1000, refill_period_seconds=60)
        state = BucketState(
            entity_id="e1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=0,
            last_refill_ms=0,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
            shard_count=2,
        )
        entry = LeaseEntry(entity_id="e1", resource="gpt-4", limit=limit, state=state, consumed=500)

        (status,) = _build_retry_failure_statuses([entry], now_ms=1000)
        # 500 tokens at 500 tokens/60 s (the shard's share) = 60 s, not 30 s
        assert status.retry_after_seconds == pytest.approx(60.0, abs=0.01)

    def test_retry_failure_statuses_use_the_clock_they_are_given(self):
        """A scheduled limit's refill rate depends on when you ask (#222 §3.5).

        The status must be built from the commit's single clock reading, so a
        rejection inside a 0.5x window quotes the halved rate and a rejection
        outside it quotes the full one.
        """
        from zae_limiter.lease import LeaseEntry, _build_retry_failure_statuses

        ny = ZoneInfo("America/New_York")
        in_window = int(datetime(2026, 9, 15, 14, 0, tzinfo=ny).timestamp() * 1000)
        out_of_window = int(datetime(2026, 9, 15, 3, 0, tzinfo=ny).timestamp() * 1000)
        limit = Limit.custom("rpm", 1000, refill_amount=1000, refill_period_seconds=60)
        state = BucketState(
            entity_id="e1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=0,
            last_refill_ms=0,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
            sched=(ScheduleEntry(cron="* 9-17 * * MON-FRI", tz="America/New_York", scale=0.5),),
        )
        entry = LeaseEntry(entity_id="e1", resource="gpt-4", limit=limit, state=state, consumed=500)

        # 500 tokens at 500/60 s inside the window; at 1000/60 s outside it.
        (inside,) = _build_retry_failure_statuses([entry], now_ms=in_window)
        assert inside.retry_after_seconds == pytest.approx(60.0, abs=0.01)
        (outside,) = _build_retry_failure_statuses([entry], now_ms=out_of_window)
        assert outside.retry_after_seconds == pytest.approx(30.0, abs=0.01)

    def test_retry_failure_statuses_report_the_effective_limit(self):
        """The reported limit must be the shard's share too (#475): a status
        pairing the undivided capacity with a per-shard wait promises a
        capacity no shard can serve."""
        from zae_limiter.lease import LeaseEntry, _build_retry_failure_statuses

        limit = Limit.custom("rpm", 1000, refill_amount=1000, refill_period_seconds=60)
        state = BucketState(
            entity_id="e1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=0,
            last_refill_ms=0,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
            shard_count=4,
        )
        entry = LeaseEntry(entity_id="e1", resource="gpt-4", limit=limit, state=state, consumed=500)

        (status,) = _build_retry_failure_statuses([entry], now_ms=1000)
        assert (status.limit.capacity, status.limit.refill_amount) == (250, 250)
        assert status.limit_name == "rpm"

    def test_admit_limit_reports_the_effective_limit_on_rejection(self):
        """The slow-path admission gate reports the share the shard actually
        holds, so a request above it is not told to retry against a capacity
        that no shard can serve (#475)."""
        limit = Limit.custom("rpm", 1000, refill_amount=1000, refill_period_seconds=60)
        state = BucketState(
            entity_id="e1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=0,
            last_refill_ms=0,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
            shard_count=4,
        )
        # 600 exceeds this shard's 250-token share on every shard.
        status, consumed = RateLimiter._admit_limit(
            "e1", "gpt-4", limit, state, {"rpm": 600}, now_ms=0
        )
        assert consumed == 0
        assert status is not None and status.exceeded
        assert (status.limit.capacity, status.limit.refill_amount) == (250, 250)

    async def test_commit_initial_lost_lock_with_nothing_consumed_needs_no_retry(self):
        """An rf-lock failure on a group that consumed nothing has nothing to
        debit: no retry transaction is issued and the commit still completes."""
        from zae_limiter.lease import Lease

        entry = self._make_entry(consumed=0)
        mock_repo = self._make_mock_repo()
        exc_cls = type(
            "TransactionCanceledException",
            (Exception,),
            {
                "response": {
                    "Error": {"Code": "TransactionCanceledException"},
                    "CancellationReasons": [{"Code": "ConditionalCheckFailed"}],
                }
            },
        )
        mock_repo.transact_write.side_effect = [exc_cls()]

        lease = Lease(repository=mock_repo, entries=[entry])
        await lease._commit_initial()

        assert lease._initial_committed is True
        assert mock_repo.transact_write.call_count == 1
        mock_repo.build_composite_retry.assert_not_called()

    async def test_commit_initial_create_race_retries_on_the_same_shard(self):
        """Losing the create race to the aggregator retries consumption-only
        on that same shard, never on shard 0 (issue #439)."""
        from zae_limiter.lease import Lease

        entry = self._make_entry(is_new=True)
        entry._shard_id = 1
        mock_repo = self._make_mock_repo()

        exc_cls = type(
            "TransactionCanceledException",
            (Exception,),
            {
                "response": {
                    "Error": {"Code": "TransactionCanceledException"},
                    "CancellationReasons": [{"Code": "ConditionalCheckFailed"}],
                }
            },
        )
        mock_repo.transact_write.side_effect = [exc_cls(), None]

        lease = Lease(repository=mock_repo, entries=[entry])
        await lease._commit_initial()

        assert mock_repo.build_composite_retry.call_args.kwargs["shard_id"] == 1

    async def test_retry_non_condition_check_reraises(self):
        """Non-condition-check error in retry path propagates (line 301)."""
        from zae_limiter.lease import Lease

        entry = self._make_entry()
        mock_repo = self._make_mock_repo()

        exc_cls = type("TransactionCanceledException", (Exception,), {})
        condition_exc = exc_cls()
        condition_exc.response = {  # type: ignore[attr-defined]
            "Error": {"Code": "TransactionCanceledException"},
            "CancellationReasons": [{"Code": "ConditionalCheckFailed"}],
        }
        mock_repo.transact_write.side_effect = [condition_exc, RuntimeError("retry fail")]

        lease = Lease(repository=mock_repo, entries=[entry])
        with pytest.raises(RuntimeError, match="retry fail"):
            await lease._commit_initial()

    async def test_commit_adjustments_skips_when_committed(self):
        """_commit_adjustments is no-op when already committed (line 315)."""
        from zae_limiter.lease import Lease

        entry = self._make_entry(consumed=10, initial_consumed=5)
        mock_repo = self._make_mock_repo()

        lease = Lease(repository=mock_repo, entries=[entry])
        lease._committed = True

        await lease._commit_adjustments()
        mock_repo.transact_write.assert_not_called()

    async def test_commit_adjustments_skips_when_rolled_back(self):
        """_commit_adjustments is no-op when already rolled back (line 315)."""
        from zae_limiter.lease import Lease

        entry = self._make_entry(consumed=10, initial_consumed=5)
        mock_repo = self._make_mock_repo()

        lease = Lease(repository=mock_repo, entries=[entry])
        lease._rolled_back = True

        await lease._commit_adjustments()
        mock_repo.transact_write.assert_not_called()

    async def test_commit_adjustments_writes_delta(self):
        """_commit_adjustments writes delta when adjustments exist."""
        from zae_limiter.lease import Lease

        entry = self._make_entry(consumed=15, initial_consumed=10)
        mock_repo = self._make_mock_repo()

        lease = Lease(repository=mock_repo, entries=[entry])
        await lease._commit_adjustments()

        assert lease._committed is True
        mock_repo.build_composite_adjust.assert_called_once_with(
            entity_id="e1",
            resource="gpt-4",
            deltas={"rpm": 5000},  # (15-10) * 1000
            shard_id=0,
        )
        mock_repo.write_each.assert_called_once()

    async def test_commit_adjustments_noop_when_no_change(self):
        """_commit_adjustments skips transact_write when no adjustments."""
        from zae_limiter.lease import Lease

        entry = self._make_entry(consumed=10, initial_consumed=10)
        mock_repo = self._make_mock_repo()

        lease = Lease(repository=mock_repo, entries=[entry])
        await lease._commit_adjustments()

        assert lease._committed is True
        mock_repo.transact_write.assert_not_called()

    async def test_commit_adjustments_failure_leaves_nothing_to_roll_back(self):
        """A failed adjustment write never refunds the initial consumption (#682).

        The caller's code has finished, so the work happened: the lease is committed
        before the first write and _rollback() is a no-op afterwards.
        """
        from zae_limiter.lease import Lease

        entry = self._make_entry(consumed=15, initial_consumed=10)
        mock_repo = self._make_mock_repo()
        mock_repo.write_each.side_effect = RuntimeError("network error")

        lease = Lease(repository=mock_repo, entries=[entry])
        lease._initial_committed = True

        with pytest.raises(RuntimeError, match="network error"):
            await lease._commit_adjustments()

        assert lease._committed is True
        mock_repo.write_each.side_effect = None
        mock_repo.write_each.reset_mock()
        await lease._rollback()
        assert lease._rolled_back is False
        mock_repo.write_each.assert_not_called()

    @staticmethod
    def _condition_failed():
        return ClientError(
            {"Error": {"Code": "ConditionalCheckFailedException", "Message": "over"}},
            "UpdateItem",
        )

    async def test_a_credit_within_the_ceiling_is_one_conditional_write(self):
        """#721: the usual credit lands in one write, conditioned on its ceiling."""
        from zae_limiter.lease import Lease

        entry = self._make_entry(consumed=5, initial_consumed=10)  # a credit of 5
        entry.state.ceiling_milli.return_value = 100_000
        mock_repo = self._make_mock_repo()

        lease = Lease(repository=mock_repo, entries=[entry])
        await lease._commit_adjustments()

        mock_repo.build_composite_adjust.assert_called_once_with(
            entity_id="e1",
            resource="gpt-4",
            deltas={"rpm": -5000},
            shard_id=0,
            ceilings={"rpm": CreditCeiling(100_000, 100_000, None, (None, None))},
            # the item's shard count, (absent) vu and schedule strings, as read
            pin=(1, None, (None, None, None)),
        )
        mock_repo.write_each.assert_called_once()

    async def test_a_credit_over_the_ceiling_is_re_issued_with_vu_zero(self):
        """#721: a failed ceiling condition re-issues the same credit with trim=True."""
        from zae_limiter.lease import Lease

        entry = self._make_entry(consumed=5, initial_consumed=10)
        entry.state.ceiling_milli.return_value = 100_000
        mock_repo = self._make_mock_repo()
        mock_repo.write_each.side_effect = [self._condition_failed(), []]

        lease = Lease(repository=mock_repo, entries=[entry])
        await lease._commit_adjustments()

        assert mock_repo.write_each.call_count == 2
        assert mock_repo.build_composite_adjust.call_args.kwargs == {
            "entity_id": "e1",
            "resource": "gpt-4",
            "deltas": {"rpm": -5000},
            "shard_id": 0,
            "ceilings": {"rpm": CreditCeiling(100_000, 100_000, None, (None, None))},
            "trim": True,
        }

    async def test_a_failure_other_than_the_ceiling_is_not_re_issued(self):
        """Only the ceiling condition triggers the fallback; anything else propagates."""
        from zae_limiter.lease import Lease

        entry = self._make_entry(consumed=5, initial_consumed=10)
        entry.state.ceiling_milli.return_value = 100_000
        mock_repo = self._make_mock_repo()
        mock_repo.write_each.side_effect = RuntimeError("throttled")

        lease = Lease(repository=mock_repo, entries=[entry])
        with pytest.raises(RuntimeError, match="throttled"):
            await lease._commit_adjustments()
        mock_repo.write_each.assert_called_once()

    async def test_a_debit_onto_a_gone_item_is_skipped(self):
        """A debit's only condition is that the item exists: failing it means the
        bucket is gone, so there is nothing to adjust (#721) -- not an error."""
        from zae_limiter.lease import write_credit

        mock_repo = self._make_mock_repo()
        mock_repo.write_each.side_effect = self._condition_failed()

        await write_credit(mock_repo, "e1", "gpt-4", {"rpm": 5000}, 0, {}, None)
        mock_repo.write_each.assert_called_once()

    async def test_a_trimmed_credit_onto_a_gone_item_is_skipped(self):
        """Step 1 and then the trimmed write both fail: the item is gone."""
        from zae_limiter.lease import Lease

        entry = self._make_entry(consumed=5, initial_consumed=10)
        entry.state.ceiling_milli.return_value = 100_000
        mock_repo = self._make_mock_repo()
        mock_repo.write_each.side_effect = [self._condition_failed(), self._condition_failed()]

        lease = Lease(repository=mock_repo, entries=[entry])
        await lease._commit_adjustments()

        assert mock_repo.write_each.call_count == 2
        assert lease._committed is True

    async def test_a_bucket_item_with_nothing_to_refund_gets_no_write(self):
        """Rollback writes only the bucket items the initial commit debited."""
        from zae_limiter.lease import Lease

        debited = self._make_entry(consumed=10, initial_consumed=10, entity_id="e1")
        untouched = self._make_entry(consumed=0, initial_consumed=0, entity_id="e2")
        debited.state.ceiling_milli.return_value = 100_000
        mock_repo = self._make_mock_repo()

        lease = Lease(repository=mock_repo, entries=[debited, untouched])
        lease._initial_committed = True
        await lease._rollback()

        mock_repo.build_composite_adjust.assert_called_once()
        assert mock_repo.build_composite_adjust.call_args.kwargs["entity_id"] == "e1"

    async def test_a_credit_with_no_known_pin_is_trimmed_outright(self):
        """#721: with the item's rf unknown the ceiling cannot be trusted: one trimmed write."""
        from zae_limiter.lease import write_credit

        mock_repo = self._make_mock_repo()

        await write_credit(
            mock_repo,
            "e1",
            "gpt-4",
            {"rpm": -5000},
            0,
            {"rpm": CreditCeiling(100_000, 100_000, None, (None, None))},
            None,
        )

        mock_repo.build_composite_adjust.assert_called_once_with(
            entity_id="e1",
            resource="gpt-4",
            deltas={"rpm": -5000},
            shard_id=0,
            ceilings={"rpm": CreditCeiling(100_000, 100_000, None, (None, None))},
            trim=True,
        )
        mock_repo.write_each.assert_called_once()

    async def test_a_trimmed_credit_with_nothing_to_write_writes_nothing(self):
        from zae_limiter.lease import write_credit

        mock_repo = self._make_mock_repo()
        mock_repo.build_composite_adjust = MagicMock(return_value={})

        await write_credit(
            mock_repo, "e1", "gpt-4", {"rpm": 0}, 0, {"rpm": CreditCeiling(1, 1, None)}, None
        )
        mock_repo.write_each.assert_not_called()

    async def test_a_quota_credit_with_no_known_period_is_dropped(self):
        """#721: a quota credit whose period cannot be told is dropped, not landed."""
        from zae_limiter.lease import write_credit

        mock_repo = self._make_mock_repo()
        mock_repo.build_composite_adjust = MagicMock(
            side_effect=lambda **k: {"Update": {}} if any(k["deltas"].values()) else {}
        )
        ceiling = CreditCeiling(10_000, 10_000, None, (None, None), quota=True)

        await write_credit(
            mock_repo, "e1", "gpt-4", {"q": -5000}, 0, {"q": ceiling}, (1, None, (None,) * 3)
        )
        mock_repo.write_each.assert_not_called()

    async def test_a_guarded_trimmed_write_propagates_other_errors(self):
        """Only a failed condition drops a quota credit; anything else propagates."""
        from zae_limiter.lease import write_credit
        from zae_limiter.models import QuotaPeriodPin

        mock_repo = self._make_mock_repo()
        mock_repo.build_composite_adjust = MagicMock(return_value={"Update": {}})
        mock_repo.write_each.side_effect = RuntimeError("throttled")
        ceiling = CreditCeiling(10_000, 10_000, None, (None, None), True, QuotaPeriodPin(9))

        with pytest.raises(RuntimeError, match="throttled"):
            await write_credit(mock_repo, "e1", "gpt-4", {"q": -5000}, 0, {"q": ceiling}, None)
        mock_repo.write_each.assert_called_once()

    async def test_a_single_quota_retry_propagates_other_errors(self):
        """After the guarded trimmed write fails, each quota credit is retried on
        its own guard; only a failed condition drops it (#721)."""
        from zae_limiter.lease import write_credit
        from zae_limiter.models import QuotaPeriodPin

        mock_repo = self._make_mock_repo()
        mock_repo.build_composite_adjust = MagicMock(
            side_effect=lambda **k: {"Update": {}} if any(k["deltas"].values()) else {}
        )
        mock_repo.write_each.side_effect = [self._condition_failed(), RuntimeError("throttled")]
        ceiling = CreditCeiling(10_000, 10_000, None, (None, None), True, QuotaPeriodPin(9))

        with pytest.raises(RuntimeError, match="throttled"):
            await write_credit(mock_repo, "e1", "gpt-4", {"q": -5000}, 0, {"q": ceiling}, None)
        assert mock_repo.write_each.call_count == 2

    async def test_nothing_to_adjust_writes_nothing(self):
        from zae_limiter.lease import write_credit

        mock_repo = self._make_mock_repo()
        mock_repo.build_composite_adjust = MagicMock(return_value={})

        await write_credit(mock_repo, "e1", "gpt-4", {"rpm": 0}, 0, {}, None)
        mock_repo.write_each.assert_not_called()

    async def test_rollback_skips_when_committed(self):
        """_rollback is no-op when already committed (line 358)."""
        from zae_limiter.lease import Lease

        entry = self._make_entry(consumed=10, initial_consumed=10)
        mock_repo = self._make_mock_repo()

        lease = Lease(repository=mock_repo, entries=[entry])
        lease._committed = True
        lease._initial_committed = True

        await lease._rollback()
        mock_repo.transact_write.assert_not_called()

    async def test_rollback_skips_when_no_initial_commit(self):
        """_rollback is no-op when _initial_committed is False (line 364)."""
        from zae_limiter.lease import Lease

        entry = self._make_entry(consumed=10, initial_consumed=10)
        mock_repo = self._make_mock_repo()

        lease = Lease(repository=mock_repo, entries=[entry])

        await lease._rollback()

        assert lease._rolled_back is True
        mock_repo.transact_write.assert_not_called()

    async def test_rollback_writes_compensating_delta(self):
        """_rollback writes negative delta to restore tokens."""
        from zae_limiter.lease import Lease

        entry = self._make_entry(consumed=10, initial_consumed=10)
        entry.state.ceiling_milli.return_value = 100_000
        mock_repo = self._make_mock_repo()

        lease = Lease(repository=mock_repo, entries=[entry])
        lease._initial_committed = True

        await lease._rollback()

        assert lease._rolled_back is True
        mock_repo.build_composite_adjust.assert_called_once_with(
            entity_id="e1",
            resource="gpt-4",
            deltas={"rpm": -10000},  # -10 * 1000
            shard_id=0,
            ceilings={"rpm": CreditCeiling(100_000, 100_000, None, (None, None))},  # #721
            pin=(1, None, (None, None, None)),
        )
        mock_repo.write_each.assert_called_once()

    async def test_rollback_failure_logs_warning(self, caplog):
        """_rollback logs warning and doesn't raise on write_each failure (lines 394-395)."""
        import logging

        from zae_limiter.lease import Lease

        entry = self._make_entry(consumed=10, initial_consumed=10)
        mock_repo = self._make_mock_repo()
        mock_repo.write_each.side_effect = RuntimeError("DynamoDB down")

        lease = Lease(repository=mock_repo, entries=[entry])
        lease._initial_committed = True

        with caplog.at_level(logging.WARNING, logger="zae_limiter.lease"):
            await lease._rollback()

        assert lease._rolled_back is True
        assert "Failed to roll back consumed tokens" in caplog.text

    async def test_cascade_normal_fails_retry_succeeds(self):
        """Cascade: normal path fails (optimistic lock), retry path succeeds.

        Two entries with different entity_ids (child + parent) simulate a
        cascade scenario where the shared parent bucket causes the normal
        transact_write to fail with ConditionalCheckFailed. The retry
        path uses build_composite_retry for both entries and succeeds.
        """
        from zae_limiter.lease import Lease

        child_entry = self._make_entry(consumed=5, entity_id="child-1")
        parent_entry = self._make_entry(consumed=5, entity_id="parent-1")
        mock_repo = self._make_mock_repo()

        exc_cls = type("TransactionCanceledException", (Exception,), {})
        condition_exc = exc_cls()
        condition_exc.response = {  # type: ignore[attr-defined]
            "Error": {"Code": "TransactionCanceledException"},
            "CancellationReasons": [
                {"Code": "ConditionalCheckFailed"},
                {"Code": "None"},
            ],
        }
        # Normal path fails, retry path succeeds
        mock_repo.transact_write.side_effect = [condition_exc, None]

        lease = Lease(repository=mock_repo, entries=[child_entry, parent_entry])
        await lease._commit_initial()

        assert lease._initial_committed is True
        assert mock_repo.transact_write.call_count == 2
        # Retry calls build_composite_retry for both entity groups
        assert mock_repo.build_composite_retry.call_count == 2

    async def test_cascade_both_paths_fail_raises_rate_limit_exceeded(self):
        """Cascade: both normal and retry paths fail → RateLimitExceeded.

        When both transact_write calls fail with condition check failures,
        _commit_initial raises RateLimitExceeded with statuses for all entries.
        """
        from zae_limiter.lease import Lease

        child_entry = self._make_entry(consumed=5, entity_id="child-1")
        parent_entry = self._make_entry(consumed=5, entity_id="parent-1")
        mock_repo = self._make_mock_repo()

        exc_cls = type("TransactionCanceledException", (Exception,), {})
        condition_exc = exc_cls()
        condition_exc.response = {  # type: ignore[attr-defined]
            "Error": {"Code": "TransactionCanceledException"},
            "CancellationReasons": [{"Code": "ConditionalCheckFailed"}],
        }
        # Both normal and retry paths fail with ConditionalCheckFailed
        mock_repo.transact_write.side_effect = condition_exc

        lease = Lease(repository=mock_repo, entries=[child_entry, parent_entry])
        with pytest.raises(RateLimitExceeded) as exc_info:
            await lease._commit_initial()

        # Should have statuses for both entries
        assert len(exc_info.value.statuses) == 2
        entity_ids = {s.entity_id for s in exc_info.value.statuses}
        assert entity_ids == {"child-1", "parent-1"}

    async def test_commit_initial_transaction_conflict_retries_original(self):
        """TransactionConflict retries original transaction, not consumption-only.

        When transact_write fails with TransactionConflict (not ConditionalCheckFailed),
        _commit_initial should retry the same transaction with backoff rather than
        falling through to the retry (consumption-only) path.
        """
        from zae_limiter.lease import Lease

        entry = self._make_entry()
        mock_repo = self._make_mock_repo()

        # Build TransactionConflict exception with proper CancellationReasons
        exc_cls = type("TransactionCanceledException", (Exception,), {})
        conflict_exc = exc_cls()
        conflict_exc.response = {  # type: ignore[attr-defined]
            "Error": {"Code": "TransactionCanceledException"},
            "CancellationReasons": [
                {"Code": "None"},
                {"Code": "TransactionConflict"},
            ],
        }
        # First call: TransactionConflict, second call: success
        mock_repo.transact_write.side_effect = [conflict_exc, None]

        lease = Lease(repository=mock_repo, entries=[entry])
        await lease._commit_initial()

        assert lease._initial_committed is True
        assert mock_repo.transact_write.call_count == 2
        # Should NOT have called build_composite_retry (not the consumption-only path)
        mock_repo.build_composite_retry.assert_not_called()

    async def test_commit_initial_transaction_conflict_exhausts_retries(self):
        """TransactionConflict exhausts retries, then a contention 429 (#724).

        After max retries on TransactionConflict the commit raises a short
        ``RateLimitExceeded`` (``contended``, nothing exceeded) rather than the
        raw error, which would reach ``on_unavailable``, and does not enter the
        consumption-only retry path.
        """
        from zae_limiter.lease import _CONFLICT_MAX_RETRIES, Lease

        entry = self._make_entry()
        mock_repo = self._make_mock_repo()

        exc_cls = type("TransactionCanceledException", (Exception,), {})
        conflict_exc = exc_cls()
        conflict_exc.response = {  # type: ignore[attr-defined]
            "Error": {"Code": "TransactionCanceledException"},
            "CancellationReasons": [
                {"Code": "TransactionConflict"},
            ],
        }
        # All retries fail with TransactionConflict
        mock_repo.transact_write.side_effect = conflict_exc

        lease = Lease(repository=mock_repo, entries=[entry])
        with pytest.raises(RateLimitExceeded) as exc_info:
            await lease._commit_initial()
        assert exc_info.value.contended is True
        assert exc_info.value.violations == []
        assert exc_info.value.retry_after_seconds == pytest.approx(0.1)
        assert exc_info.value.__cause__ is conflict_exc

        # Should have retried _CONFLICT_MAX_RETRIES times + 1 initial attempt
        assert mock_repo.transact_write.call_count == _CONFLICT_MAX_RETRIES + 1
        # Should NOT have entered consumption-only path
        mock_repo.build_composite_retry.assert_not_called()

    async def test_commit_initial_conflicted_consumption_only_retry_is_a_short_429(self):
        """The rf lock was lost, then the consumption-only retry kept conflicting (#724)."""
        from zae_limiter.lease import _CONFLICT_MAX_RETRIES, Lease

        entry = self._make_entry()
        mock_repo = self._make_mock_repo()
        lock_lost = ClientError(
            {"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem"
        )
        conflict = ClientError({"Error": {"Code": "TransactionConflictException"}}, "UpdateItem")
        mock_repo.transact_write.side_effect = [lock_lost] + [conflict] * (
            _CONFLICT_MAX_RETRIES + 1
        )

        lease = Lease(repository=mock_repo, entries=[entry])
        with pytest.raises(RateLimitExceeded) as exc_info:
            await lease._commit_initial()

        assert exc_info.value.contended is True
        assert exc_info.value.violations == []
        assert exc_info.value.__cause__ is conflict
        assert mock_repo.transact_write.call_count == _CONFLICT_MAX_RETRIES + 2

    async def test_commit_initial_condition_check_still_enters_retry_path(self):
        """ConditionalCheckFailed still enters consumption-only retry path.

        Regression test: the TransactionConflict fix should not break the
        existing ConditionalCheckFailed → retry path behavior.
        """
        from zae_limiter.lease import Lease

        entry = self._make_entry()
        mock_repo = self._make_mock_repo()

        exc_cls = type("TransactionCanceledException", (Exception,), {})
        condition_exc = exc_cls()
        condition_exc.response = {  # type: ignore[attr-defined]
            "Error": {"Code": "TransactionCanceledException"},
            "CancellationReasons": [
                {"Code": "ConditionalCheckFailed"},
                {"Code": "None"},
            ],
        }
        # First call: ConditionalCheckFailed, second call (retry): success
        mock_repo.transact_write.side_effect = [condition_exc, None]

        lease = Lease(repository=mock_repo, entries=[entry])
        await lease._commit_initial()

        assert lease._initial_committed is True
        assert mock_repo.transact_write.call_count == 2
        # Should have entered consumption-only retry path
        mock_repo.build_composite_retry.assert_called_once()

    async def test_commit_initial_mixed_reasons_prefers_condition_check(self):
        """Mixed ConditionalCheckFailed + TransactionConflict enters retry path.

        When both codes are present in CancellationReasons, ConditionalCheckFailed
        takes precedence — the consumption-only retry path should be used rather
        than the TransactionConflict retry loop.
        """
        from zae_limiter.lease import Lease

        entry = self._make_entry()
        mock_repo = self._make_mock_repo()

        exc_cls = type("TransactionCanceledException", (Exception,), {})
        mixed_exc = exc_cls()
        mixed_exc.response = {  # type: ignore[attr-defined]
            "Error": {"Code": "TransactionCanceledException"},
            "CancellationReasons": [
                {"Code": "ConditionalCheckFailed"},
                {"Code": "TransactionConflict"},
            ],
        }
        mock_repo.transact_write.side_effect = [mixed_exc, None]

        lease = Lease(repository=mock_repo, entries=[entry])
        await lease._commit_initial()

        assert lease._initial_committed is True
        assert mock_repo.transact_write.call_count == 2
        # Should have entered consumption-only retry path (not TransactionConflict loop)
        mock_repo.build_composite_retry.assert_called_once()

    async def test_cascade_transaction_conflict_does_not_raise_rate_limit_exceeded(self):
        """Cascade TransactionConflict does not raise false RateLimitExceeded (Issue #332).

        When cascade transact_write fails with TransactionConflict (parent bucket
        contention), it should retry the original transaction, not enter the
        consumption-only path that would raise false RateLimitExceeded.
        """
        from zae_limiter.lease import Lease

        child_entry = self._make_entry(consumed=5, entity_id="child-1")
        parent_entry = self._make_entry(consumed=5, entity_id="parent-1")
        mock_repo = self._make_mock_repo()

        exc_cls = type("TransactionCanceledException", (Exception,), {})
        conflict_exc = exc_cls()
        conflict_exc.response = {  # type: ignore[attr-defined]
            "Error": {"Code": "TransactionCanceledException"},
            "CancellationReasons": [
                {"Code": "None"},
                {"Code": "TransactionConflict"},
            ],
        }
        # First call: TransactionConflict (parent contention), second call: success
        mock_repo.transact_write.side_effect = [conflict_exc, None]

        lease = Lease(repository=mock_repo, entries=[child_entry, parent_entry])
        # Should NOT raise RateLimitExceeded
        await lease._commit_initial()

        assert lease._initial_committed is True
        assert mock_repo.transact_write.call_count == 2
        mock_repo.build_composite_retry.assert_not_called()

    async def test_acquire_writes_on_enter(self, limiter):
        """Tokens are consumed in DynamoDB immediately on context enter."""
        limits = [Limit.per_minute("rpm", 100)]
        # A fill instant reads its refill exactly at any instant (#821), so the
        # read-back is exact only at the instant of the write.
        freeze_clock(limiter._repository)

        async with limiter.acquire(
            entity_id="enter-test",
            resource="gpt-4",
            limits=limits,
            consume={"rpm": 10},
        ):
            # Inside context: check DynamoDB already has consumption
            buckets = await limiter._repository.get_buckets(
                entity_id="enter-test", resource="gpt-4"
            )
            bucket = next(b for b in buckets if b.limit_name == "rpm")
            # 100 capacity - 10 consumed = 90 tokens = 90000 millitokens
            assert bucket.tokens_milli == 90_000

    async def test_acquire_rollback_restores_on_error(self, limiter):
        """Rollback writes compensating transaction on error."""
        limits = [Limit.per_minute("rpm", 100)]

        try:
            async with limiter.acquire(
                entity_id="rollback-test",
                resource="gpt-4",
                limits=limits,
                consume={"rpm": 10},
            ):
                raise ValueError("boom")
        except ValueError:
            pass

        # After rollback, tokens should be restored
        available = await limiter.available(
            entity_id="rollback-test",
            resource="gpt-4",
            limits=limits,
        )
        # Immune to clock drift (#503): 100 is the capacity ceiling and
        # `refill_bucket()` clamps there.
        assert available["rpm"] == 100

    async def test_cascade_writes_both_on_enter(self, limiter):
        """Cascade writes both child and parent buckets on enter."""
        await limiter.create_entity(entity_id="proj-cascade")
        await limiter.create_entity(entity_id="key-cascade", parent_id="proj-cascade", cascade=True)

        # Both read-backs below are exact values under the ceiling, read inside
        # the lease body, so 600 ms of wall clock between the write that stamps
        # ``rf`` and either read refills them to 96 (#503, same mechanism and
        # same threshold as #498). Pin the clock; see ``freeze_clock``.
        freeze_clock(limiter._repository)

        limits = [Limit.per_minute("rpm", 100)]

        async with limiter.acquire(
            entity_id="key-cascade",
            resource="gpt-4",
            limits=limits,
            consume={"rpm": 5},
        ):
            # Inside context: both child and parent should already be consumed
            child_available = await limiter.available(
                entity_id="key-cascade",
                resource="gpt-4",
                limits=limits,
            )
            parent_available = await limiter.available(
                entity_id="proj-cascade",
                resource="gpt-4",
                limits=limits,
            )
            assert child_available["rpm"] == 95
            assert parent_available["rpm"] == 95

    async def test_concurrent_adjust_no_lost_tokens(self, limiter):
        """Concurrent leases with adjust() don't lose tokens via ADD atomicity.

        Two callers acquire the same entity concurrently, both call adjust()
        inside the lease, and their _commit_adjustments writes interleave.
        Because adjustments use atomic ADD (not SET), no tokens are lost.

        Uses per_day limit to avoid refill drift between writes and assertion.
        """
        limits = [Limit.per_day("rpd", 1000)]

        barrier = asyncio.Barrier(2)

        async def caller(consume: int, adjust: int):
            async with limiter.acquire(
                entity_id="concurrent-adjust",
                resource="gpt-4",
                limits=limits,
                consume={"rpd": consume},
            ) as lease:
                await lease.adjust(rpd=adjust)
                # Sync so both _commit_adjustments fire close together
                await barrier.wait()

        await asyncio.gather(
            caller(consume=10, adjust=20),
            caller(consume=5, adjust=15),
        )

        # Total consumed: (10+20) + (5+15) = 50
        available = await limiter.available(
            entity_id="concurrent-adjust",
            resource="gpt-4",
            limits=limits,
        )
        assert available["rpd"] == 950

        # Verify consumption counter is also correct
        buckets = await limiter._repository.get_buckets(
            entity_id="concurrent-adjust", resource="gpt-4"
        )
        rpd_bucket = next(b for b in buckets if b.limit_name == "rpd")
        assert rpd_bucket.total_consumed_milli == 50_000


class TestRateLimiterLeaseCounter:
    """Tests for consumption counter tracking (issue #179).

    The counter tracks net consumption in millitokens, stored as a flat
    top-level DynamoDB attribute to enable atomic ADD operations.
    """

    async def test_acquire_initializes_counter(self, limiter):
        """Initial acquire initializes counter to consumed amount."""
        limits = [Limit.per_minute("tpm", 10_000)]

        async with limiter.acquire(
            entity_id="counter-test-1",
            resource="gpt-4",
            limits=limits,
            consume={"tpm": 100},
        ):
            pass

        # Check the bucket state has counter initialized
        buckets = await limiter._repository.get_buckets(
            entity_id="counter-test-1", resource="gpt-4"
        )
        bucket = next(b for b in buckets if b.limit_name == "tpm")
        # Counter should be 100 tokens * 1000 = 100000 millitokens
        assert bucket.total_consumed_milli == 100_000

    async def test_lease_consume_increments_counter(self, limiter):
        """Additional consume() calls increment the counter."""
        limits = [Limit.per_minute("tpm", 10_000)]

        async with limiter.acquire(
            entity_id="counter-test-2",
            resource="gpt-4",
            limits=limits,
            consume={"tpm": 100},
        ) as lease:
            await lease.consume(tpm=50)

        buckets = await limiter._repository.get_buckets(
            entity_id="counter-test-2", resource="gpt-4"
        )
        bucket = next(b for b in buckets if b.limit_name == "tpm")
        # Counter: (100 + 50) * 1000 = 150000 millitokens
        assert bucket.total_consumed_milli == 150_000

    async def test_lease_adjust_negative_decrements_counter(self, limiter):
        """Negative adjust() decrements counter (net tracking)."""
        limits = [Limit.per_minute("tpm", 10_000)]

        async with limiter.acquire(
            entity_id="counter-test-3",
            resource="gpt-4",
            limits=limits,
            consume={"tpm": 100},
        ) as lease:
            # Return 30 tokens via adjust (negative amount)
            await lease.adjust(tpm=-30)

        buckets = await limiter._repository.get_buckets(
            entity_id="counter-test-3", resource="gpt-4"
        )
        bucket = next(b for b in buckets if b.limit_name == "tpm")
        # Counter: (100 - 30) * 1000 = 70000 millitokens
        assert bucket.total_consumed_milli == 70_000

    async def test_lease_release_decrements_counter(self, limiter):
        """release() decrements counter (same as negative adjust)."""
        limits = [Limit.per_minute("tpm", 10_000)]

        async with limiter.acquire(
            entity_id="counter-test-4",
            resource="gpt-4",
            limits=limits,
            consume={"tpm": 100},
        ) as lease:
            # Return 40 tokens via release
            await lease.release(tpm=40)

        buckets = await limiter._repository.get_buckets(
            entity_id="counter-test-4", resource="gpt-4"
        )
        bucket = next(b for b in buckets if b.limit_name == "tpm")
        # Counter: (100 - 40) * 1000 = 60000 millitokens
        assert bucket.total_consumed_milli == 60_000

    async def test_lease_adjust_positive_increments_counter(self, limiter):
        """Positive adjust() increments counter (same as consume)."""
        limits = [Limit.per_minute("tpm", 10_000)]

        async with limiter.acquire(
            entity_id="counter-test-5",
            resource="gpt-4",
            limits=limits,
            consume={"tpm": 100},
        ) as lease:
            # Consume 200 more tokens via adjust (positive amount)
            await lease.adjust(tpm=200)

        buckets = await limiter._repository.get_buckets(
            entity_id="counter-test-5", resource="gpt-4"
        )
        bucket = next(b for b in buckets if b.limit_name == "tpm")
        # Counter: (100 + 200) * 1000 = 300000 millitokens
        assert bucket.total_consumed_milli == 300_000


class TestRateLimiterCascade:
    """Tests for cascade functionality (entity-level cascade)."""

    async def test_cascade_consumes_parent(self, limiter):
        """Test that entity with cascade=True consumes from parent too."""
        await limiter.create_entity(entity_id="proj-1")
        await limiter.create_entity(entity_id="key-1", parent_id="proj-1", cascade=True)

        # Both assertions below read back an exact value under the ceiling, so
        # 600 ms of wall clock between the write and the read would refill them
        # to 100 (#498). Pin the clock; see ``freeze_clock``.
        freeze_clock(limiter._repository)

        limits = [Limit.per_minute("rpm", 100)]

        async with limiter.acquire(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
            consume={"rpm": 1},
        ):
            pass

        # Check both entities have consumed
        child_available = await limiter.available(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
        )
        parent_available = await limiter.available(
            entity_id="proj-1",
            resource="gpt-4",
            limits=limits,
        )

        assert child_available["rpm"] == 99
        assert parent_available["rpm"] == 99

    async def test_no_cascade_by_default(self, limiter):
        """Test that entities without cascade=True do NOT cascade."""
        await limiter.create_entity(entity_id="proj-1")
        await limiter.create_entity(entity_id="key-1", parent_id="proj-1")

        # `child_available == 99` is under the ceiling and would refill to 100
        # after 600 ms (#498). Pin the clock; see ``freeze_clock``.
        freeze_clock(limiter._repository)

        limits = [Limit.per_minute("rpm", 100)]

        async with limiter.acquire(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
            consume={"rpm": 1},
        ):
            pass

        # Child consumed, parent should NOT have consumed
        child_available = await limiter.available(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
        )
        parent_available = await limiter.available(
            entity_id="proj-1",
            resource="gpt-4",
            limits=limits,
        )

        assert child_available["rpm"] == 99
        # The parent never cascaded, so it has no bucket at all and
        # `check_availability` reports `limit.capacity`. Even once it had one,
        # 100 is the capacity ceiling and `refill_bucket()` clamps there, so
        # this assertion cannot drift upward the way `== 99` can (#498).
        assert parent_available["rpm"] == 100  # Parent untouched

    async def test_cascade_parent_limit_exceeded(self, limiter):
        """Test that parent limit can block child when cascade is enabled."""
        await limiter.create_entity(entity_id="proj-1")
        await limiter.create_entity(entity_id="key-1", parent_id="proj-1", cascade=True)

        # Child has high limit, parent has low limit
        child_limits = [Limit.per_minute("rpm", 100)]
        parent_limits = [Limit.per_minute("rpm", 5)]

        # Set parent's stored limits
        await limiter.set_limits("proj-1", parent_limits)

        # First, consume parent's capacity
        async with limiter.acquire(
            entity_id="proj-1",
            resource="gpt-4",
            limits=parent_limits,
            consume={"rpm": 5},
        ):
            pass

        # Now child should be blocked by parent
        with pytest.raises(RateLimitExceeded) as exc_info:
            async with limiter.acquire(
                entity_id="key-1",
                resource="gpt-4",
                limits=child_limits,
                consume={"rpm": 1},
            ):
                pass

        # The violation should be on the parent
        exc = exc_info.value
        assert any(v.entity_id == "proj-1" for v in exc.violations)

    async def test_cascade_entity_without_parent(self, limiter):
        """Test that cascade=True on entity without parent is harmless."""
        await limiter.create_entity(entity_id="orphan-1", cascade=True)

        # `available == 99` is under the ceiling and would refill to 100 after
        # 600 ms (#498). Pin the clock; see ``freeze_clock``.
        freeze_clock(limiter._repository)

        limits = [Limit.per_minute("rpm", 100)]

        async with limiter.acquire(
            entity_id="orphan-1",
            resource="gpt-4",
            limits=limits,
            consume={"rpm": 1},
        ):
            pass

        available = await limiter.available(
            entity_id="orphan-1",
            resource="gpt-4",
            limits=limits,
        )
        assert available["rpm"] == 99

    async def test_backward_compat_missing_cascade_field(self, limiter):
        """Test that entities without cascade field default to False."""
        # Create entity normally (cascade defaults to False)
        entity = await limiter.create_entity(entity_id="legacy-1", parent_id=None)
        assert entity.cascade is False


class TestRateLimiterStoredLimits:
    """Tests for stored limit configs."""

    async def test_set_and_get_limits(self, limiter):
        """Test storing and retrieving limits."""
        limits = [
            Limit.per_minute("rpm", 100),
            Limit.per_minute("tpm", 10_000),
        ]
        await limiter.set_limits("key-1", limits, resource="gpt-4")

        retrieved = await limiter.get_limits("key-1", resource="gpt-4")
        assert len(retrieved) == 2

        names = {limit.name for limit in retrieved}
        assert names == {"rpm", "tpm"}

    async def test_use_stored_limits(self, limiter):
        """Test using stored limits in acquire."""
        # Store custom limits
        stored_limits = [Limit.per_minute("rpm", 500)]
        await limiter.set_limits("key-1", stored_limits, resource="gpt-4")

        # Stored limits are resolved automatically (use_stored_limits is deprecated)
        with pytest.deprecated_call():
            async with limiter.acquire(
                entity_id="key-1",
                resource="gpt-4",
                consume={"rpm": 200},  # within stored limit of 500
                use_stored_limits=True,
            ):
                pass  # should succeed with stored limit of 500

    async def test_delete_limits(self, limiter):
        """Test deleting stored limits."""
        limits = [Limit.per_minute("rpm", 100)]
        await limiter.set_limits("key-1", limits)

        await limiter.delete_limits("key-1")

        retrieved = await limiter.get_limits("key-1")
        assert len(retrieved) == 0

    async def test_use_stored_limits_available_deprecation(self, limiter):
        """Test that use_stored_limits in available() emits deprecation warning."""
        import warnings

        limits = [Limit.per_minute("rpm", 100)]
        await limiter.set_limits("key-1", limits, resource="gpt-4")

        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            await limiter.available(
                entity_id="key-1",
                resource="gpt-4",
                limits=limits,
                use_stored_limits=True,
            )
            assert len(w) == 1
            assert issubclass(w[0].category, DeprecationWarning)
            assert "use_stored_limits is deprecated" in str(w[0].message)

    async def test_use_stored_limits_time_until_available_deprecation(self, limiter):
        """Test that use_stored_limits in time_until_available() emits deprecation warning."""
        import warnings

        limits = [Limit.per_minute("rpm", 100)]
        await limiter.set_limits("key-1", limits, resource="gpt-4")

        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            await limiter.time_until_available(
                entity_id="key-1",
                resource="gpt-4",
                limits=limits,
                needed={"rpm": 1},
                use_stored_limits=True,
            )
            assert len(w) == 1
            assert issubclass(w[0].category, DeprecationWarning)
            assert "use_stored_limits is deprecated" in str(w[0].message)


class TestRateLimiterResourceDefaults:
    """Tests for resource-level default configs."""

    async def test_set_and_get_resource_defaults(self, limiter):
        """Test storing and retrieving resource-level defaults."""
        limits = [
            Limit.per_minute("rpm", 100),
            Limit.per_minute("tpm", 10_000),
        ]
        await limiter.set_resource_defaults("gpt-4", limits)

        retrieved = await limiter.get_resource_defaults("gpt-4")
        assert len(retrieved) == 2

        names = {limit.name for limit in retrieved}
        assert names == {"rpm", "tpm"}

    async def test_delete_resource_defaults(self, limiter):
        """Test deleting resource-level defaults."""
        limits = [Limit.per_minute("rpm", 100)]
        await limiter.set_resource_defaults("gpt-4", limits)

        await limiter.delete_resource_defaults("gpt-4")

        retrieved = await limiter.get_resource_defaults("gpt-4")
        assert len(retrieved) == 0

    async def test_get_resource_defaults_empty(self, limiter):
        """Test getting resource defaults when none exist."""
        retrieved = await limiter.get_resource_defaults("nonexistent")
        assert len(retrieved) == 0

    async def test_list_resources_with_defaults(self, limiter):
        """Test listing resources with configured defaults."""
        # Initially empty
        resources = await limiter.list_resources_with_defaults()
        assert len(resources) == 0

        # Add defaults for two resources
        limits = [Limit.per_minute("rpm", 100)]
        await limiter.set_resource_defaults("gpt-4", limits)
        await limiter.set_resource_defaults("claude-3", limits)

        resources = await limiter.list_resources_with_defaults()
        assert "gpt-4" in resources
        assert "claude-3" in resources

    async def test_resource_defaults_replace_on_update(self, limiter):
        """Test that setting defaults replaces existing ones."""
        # Set initial defaults
        await limiter.set_resource_defaults("gpt-4", [Limit.per_minute("rpm", 100)])

        # Replace with different defaults
        await limiter.set_resource_defaults("gpt-4", [Limit.per_minute("tpm", 5000)])

        retrieved = await limiter.get_resource_defaults("gpt-4")
        assert len(retrieved) == 1
        assert retrieved[0].name == "tpm"


class TestRateLimiterSystemDefaults:
    """Tests for system-level default configs."""

    async def test_set_and_get_system_defaults(self, limiter):
        """Test storing and retrieving system-level defaults."""
        limits = [
            Limit.per_minute("rpm", 50),
            Limit.per_minute("tpm", 5_000),
        ]
        await limiter.set_system_defaults(limits)

        retrieved, on_unavailable = await limiter.get_system_defaults()
        assert len(retrieved) == 2

        names = {limit.name for limit in retrieved}
        assert names == {"rpm", "tpm"}
        assert on_unavailable is None

    async def test_set_system_defaults_with_on_unavailable(self, limiter):
        """Test storing system defaults with on_unavailable config."""
        from zae_limiter import OnUnavailable

        limits = [Limit.per_minute("rpm", 50)]
        await limiter.set_system_defaults(limits, on_unavailable=OnUnavailable.ALLOW)

        retrieved, on_unavailable = await limiter.get_system_defaults()
        assert len(retrieved) == 1
        assert on_unavailable == OnUnavailable.ALLOW

    async def test_delete_system_defaults(self, limiter):
        """Test deleting system-level defaults."""
        limits = [Limit.per_minute("rpm", 50)]
        await limiter.set_system_defaults(limits)

        await limiter.delete_system_defaults()

        retrieved, on_unavailable = await limiter.get_system_defaults()
        assert len(retrieved) == 0
        assert on_unavailable is None

    async def test_get_system_defaults_empty(self, limiter):
        """Test getting system defaults when none exist."""
        retrieved, on_unavailable = await limiter.get_system_defaults()
        assert len(retrieved) == 0
        assert on_unavailable is None

    async def test_system_defaults_replace_on_update(self, limiter):
        """Test that setting defaults replaces existing ones."""
        # Set initial defaults
        await limiter.set_system_defaults([Limit.per_minute("rpm", 50)])

        # Replace with different defaults
        await limiter.set_system_defaults([Limit.per_minute("tpm", 2500)])

        retrieved, _ = await limiter.get_system_defaults()
        assert len(retrieved) == 1
        assert retrieved[0].name == "tpm"


class TestRateLimiterFourTierResolution:
    """Tests for four-tier limit resolution: Entity > Entity Default > Resource > System."""

    async def test_resolution_entity_level(self, limiter):
        """Test that entity-level limits take precedence."""
        # Set all three levels
        await limiter.set_system_defaults([Limit.per_minute("rpm", 10)])
        await limiter.set_resource_defaults("gpt-4", [Limit.per_minute("rpm", 50)])
        await limiter.set_limits("user-1", [Limit.per_minute("rpm", 100)], resource="gpt-4")

        # Entity-level should be used (100 rpm)
        async with limiter.acquire(
            entity_id="user-1",
            resource="gpt-4",
            limits=None,  # Auto-resolve
            consume={"rpm": 75},  # Exceeds resource (50) and system (10), but not entity (100)
        ):
            pass  # Should succeed

    async def test_resolution_entity_default_fallback(self, limiter):
        """Entity _default_ config is used when no resource-specific entity config exists.

        Resolution for acquire(entity_id="user-1", resource="gpt-4"):
        1. Entity config for "gpt-4"? -> No
        2. Entity config for "_default_"? -> Yes (100 rpm) <- USED
        3. Resource defaults for "gpt-4"? -> Yes (50 rpm)
        4. System defaults? -> Yes (10 rpm)

        Entity's _default_ config (100 rpm) takes precedence over resource defaults (50 rpm).
        """
        # Set system and resource defaults
        await limiter.set_system_defaults([Limit.per_minute("rpm", 10)])
        await limiter.set_resource_defaults("gpt-4", [Limit.per_minute("rpm", 50)])

        # Set entity-level _default_ (should apply to all resources for this entity)
        await limiter.set_limits("user-1", [Limit.per_minute("rpm", 100)], resource="_default_")

        # Entity's _default_ should be used (100 rpm), not resource defaults (50 rpm)
        async with limiter.acquire(
            entity_id="user-1",
            resource="gpt-4",
            limits=None,  # Auto-resolve
            consume={"rpm": 75},  # Exceeds resource (50), but not entity _default_ (100)
        ):
            pass  # Should succeed if entity _default_ is used

    async def test_resolution_resource_level_fallback(self, limiter):
        """Test that resource-level limits are used when no entity limits exist."""
        # Set system and resource levels only
        await limiter.set_system_defaults([Limit.per_minute("rpm", 10)])
        await limiter.set_resource_defaults("gpt-4", [Limit.per_minute("rpm", 50)])

        # Resource-level should be used (50 rpm)
        async with limiter.acquire(
            entity_id="user-2",  # No entity-level limits
            resource="gpt-4",
            limits=None,  # Auto-resolve
            consume={"rpm": 25},  # Exceeds system (10), but not resource (50)
        ):
            pass  # Should succeed

    async def test_resolution_system_level_fallback(self, limiter):
        """Test that system-level limits are used when no entity/resource limits exist."""
        # Set system level only
        await limiter.set_system_defaults([Limit.per_minute("rpm", 100)])

        # System-level should be used (100 rpm)
        async with limiter.acquire(
            entity_id="user-3",  # No entity-level limits
            resource="claude-3",  # No resource-level limits
            limits=None,  # Auto-resolve
            consume={"rpm": 50},
        ):
            pass  # Should succeed

    async def test_resolution_override_fallback(self, limiter):
        """Test that override parameter is used when no stored config exists."""
        # No stored config at any level

        # Override parameter should be used
        async with limiter.acquire(
            entity_id="user-4",
            resource="new-resource",
            limits=[Limit.per_minute("rpm", 100)],  # Override
            consume={"rpm": 50},
        ):
            pass  # Should succeed

    async def test_resolution_no_limits_raises_validation_error(self, limiter):
        """Test that ValidationError is raised when no limits found anywhere."""
        # No stored config and no override

        with pytest.raises(ValidationError) as exc_info:
            async with limiter.acquire(
                entity_id="user-5",
                resource="unknown-resource",
                limits=None,  # No override
                consume={"rpm": 1},
            ):
                pass

        assert "No limits configured" in str(exc_info.value)
        assert "user-5" in str(exc_info.value)
        assert "unknown-resource" in str(exc_info.value)

    async def test_on_unavailable_resolution_from_system_config(self, limiter):
        """Test that on_unavailable is resolved from system config."""
        from zae_limiter import OnUnavailable

        # Set system defaults with on_unavailable
        await limiter.set_system_defaults(
            [Limit.per_minute("rpm", 100)],
            on_unavailable=OnUnavailable.ALLOW,
        )

        # Acquire should use the system config on_unavailable
        async with limiter.acquire(
            entity_id="user-6",
            resource="gpt-4",
            limits=None,  # Auto-resolve limits and on_unavailable
            consume={"rpm": 1},
        ):
            pass  # Should succeed

    async def test_available_uses_resolution(self, limiter):
        """Test that available() also uses three-tier resolution."""
        # Set resource-level limits
        await limiter.set_resource_defaults("gpt-4", [Limit.per_minute("rpm", 100)])

        # available() should resolve to resource level
        available = await limiter.available(
            entity_id="user-7",
            resource="gpt-4",
            limits=None,  # Auto-resolve
        )
        assert available["rpm"] == 100

    async def test_time_until_available_uses_resolution(self, limiter):
        """Test that time_until_available() also uses three-tier resolution."""
        # Set resource-level limits
        await limiter.set_resource_defaults("gpt-4", [Limit.per_minute("rpm", 100)])

        # time_until_available() should resolve to resource level
        wait_time = await limiter.time_until_available(
            entity_id="user-8",
            resource="gpt-4",
            needed={"rpm": 50},
            limits=None,  # Auto-resolve
        )
        assert wait_time == 0.0  # Full capacity available


class TestRateLimiterCapacity:
    """Tests for capacity queries."""

    async def test_available(self, limiter):
        """Test checking available capacity."""
        # The post-consumption read-back below is an exact value under the
        # ceiling, so 600 ms of wall clock would refill it to 71 (#503). Pin
        # the clock; see ``freeze_clock``. (The first read is the ceiling and
        # is immune either way.)
        freeze_clock(limiter._repository)

        limits = [Limit.per_minute("rpm", 100)]

        # Initial - full capacity
        available = await limiter.available(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
        )
        assert available["rpm"] == 100

        # After consumption
        async with limiter.acquire(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
            consume={"rpm": 30},
        ):
            pass

        available = await limiter.available(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
        )
        assert available["rpm"] == 70

    async def test_time_until_available(self, limiter):
        """Test calculating time until capacity available."""
        # Every token refilled between the write and the read shaves 0.6 s off
        # the estimate, so ~1 s of wall clock walks 30.0 out of the 29..31
        # window (#503). Pin the clock; see ``freeze_clock``.
        freeze_clock(limiter._repository)

        limits = [Limit.per_minute("rpm", 100)]

        # Consume all capacity
        async with limiter.acquire(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
            consume={"rpm": 100},
        ):
            pass

        # Should need to wait
        wait = await limiter.time_until_available(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
            needed={"rpm": 50},
        )
        # 50 tokens at 100/min = 30 seconds
        assert 29 < wait < 31


class TestRateLimiterCheckAvailability:
    """Tests for check_availability() (issue #472)."""

    async def test_returns_full_capacity_for_fresh_entity(self, limiter):
        """A never-seen entity reports full capacity and no wait."""
        limits = [Limit.per_minute("rpm", 100), Limit.per_minute("tpm", 10_000)]

        check = await limiter.check_availability(
            entity_id="key-1",
            resource="gpt-4",
            needed={"rpm": 1, "tpm": 500},
            limits=limits,
        )

        assert check.entity_id == "key-1"
        assert check.resource == "gpt-4"
        # Immune to clock drift (#503): the entity has no bucket at all, so
        # `check_availability` reports `limit.capacity` directly and the lazy
        # refill never runs. No pin needed.
        assert check.available == {"rpm": 100, "tpm": 10_000}
        assert check.needed == {"rpm": 1, "tpm": 500}
        assert check.retry_after_seconds == 0.0
        assert check.allowed is True
        assert check.exceeded == []
        assert check.deficit == {}

    async def test_needed_is_optional(self, limiter):
        """Omitting needed answers availability only, with no wait."""
        # `available == 0` is a drained bucket, not the floor: refill only adds,
        # so 600 ms of wall clock between the write and the read turns it into
        # 1 (#503). Pin the clock; see ``freeze_clock``.
        freeze_clock(limiter._repository)

        limits = [Limit.per_minute("rpm", 100)]

        async with limiter.acquire(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
            consume={"rpm": 100},
        ):
            pass

        check = await limiter.check_availability(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
        )

        assert check.available == {"rpm": 0}
        assert check.needed == {}
        assert check.retry_after_seconds == 0.0
        # Nothing was asked for, so nothing is exceeded
        assert check.allowed is True

    async def test_reports_availability_and_wait_together(self, limiter):
        """One call answers both questions for an exhausted bucket."""
        # `available == 0` flips to 1 after 600 ms and `deficit == 50` follows
        # it down (#503). Pin the clock; see ``freeze_clock``.
        freeze_clock(limiter._repository)

        limits = [Limit.per_minute("rpm", 100)]

        async with limiter.acquire(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
            consume={"rpm": 100},
        ):
            pass

        check = await limiter.check_availability(
            entity_id="key-1",
            resource="gpt-4",
            needed={"rpm": 50},
            limits=limits,
        )

        assert check.available["rpm"] == 0
        # 50 tokens at 100/min = 30 seconds
        assert 29 < check.retry_after_seconds < 31
        assert check.allowed is False
        assert check.exceeded == ["rpm"]
        assert check.deficit == {"rpm": 50}

    async def test_wait_is_max_across_limits(self, limiter):
        """retry_after_seconds is the slowest limit, and zero amounts are skipped."""
        # Each rpm token refilled between the write and the read shaves 0.6 s
        # off the estimate, so ~1 s of wall clock walks it out of the 29..31
        # window (#503). Pin the clock; see ``freeze_clock``.
        freeze_clock(limiter._repository)

        limits = [
            Limit.per_minute("rpm", 100),
            Limit.per_minute("tpm", 10_000),
        ]

        async with limiter.acquire(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
            consume={"rpm": 100, "tpm": 10_000},
        ):
            pass

        check = await limiter.check_availability(
            entity_id="key-1",
            resource="gpt-4",
            needed={"rpm": 50, "tpm": 0},
            limits=limits,
        )

        # tpm is requested as 0, so only rpm drives the wait (30s) and the verdict
        assert 29 < check.retry_after_seconds < 31
        assert check.exceeded == ["rpm"]

    async def test_reports_debt_as_negative_available(self, limiter):
        """A bucket pushed into debt by adjust() reports negative availability."""
        limits = [Limit.per_minute("rpm", 100)]

        async with limiter.acquire(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
            consume={"rpm": 90},
        ) as lease:
            await lease.adjust(rpm=30)

        check = await limiter.check_availability(
            entity_id="key-1",
            resource="gpt-4",
            needed={"rpm": 10},
            limits=limits,
        )

        # Immune to clock drift (#503): the bucket sits at -20, and climbing
        # back to 0 would take 20 tokens = 12 s of wall clock, far outside the
        # window a moto-backed test can drift. No pin needed.
        assert check.available["rpm"] < 0
        assert check.allowed is False
        assert check.deficit["rpm"] > 10

    async def test_uses_four_tier_resolution(self, limiter):
        """Without a limits override, stored config is resolved."""
        await limiter.set_system_defaults(limits=[Limit.per_minute("rpm", 50)])

        check = await limiter.check_availability(entity_id="key-1", resource="gpt-4")

        # Immune to clock drift (#503): no bucket exists, so this is
        # `limit.capacity` reported directly and refill never runs.
        assert check.available == {"rpm": 50}
        assert [limit.name for limit in check.limits] == ["rpm"]

    async def test_raises_when_no_limits_configured(self, limiter):
        """No stored config and no override is a ValidationError."""
        with pytest.raises(ValidationError):
            await limiter.check_availability(entity_id="key-1", resource="gpt-4")

    async def test_issues_one_bucket_read_for_all_limits(self, limiter):
        """Both answers come from a single bucket read, whatever the limit count."""
        limits = [
            Limit.per_minute("rpm", 100),
            Limit.per_minute("tpm", 10_000),
            Limit.per_minute("ipm", 500),
        ]

        repo = limiter._repository
        with (
            patch.object(
                repo, "get_bucket_shards", wraps=repo.get_bucket_shards
            ) as get_bucket_shards,
            patch.object(repo, "get_buckets", wraps=repo.get_buckets) as get_buckets,
            patch.object(repo, "get_bucket", wraps=repo.get_bucket) as get_bucket,
        ):
            await limiter.check_availability(
                entity_id="key-1",
                resource="gpt-4",
                needed={"rpm": 1, "tpm": 1, "ipm": 1},
                limits=limits,
            )

        # One read of the resource's shards (#791), not the entity-wide scan
        get_bucket_shards.assert_called_once_with("key-1", "gpt-4")
        get_buckets.assert_not_called()
        # ADR-114 puts every limit in one composite item, so the per-limit
        # GetItem loop the two older methods ran was a pure N+1.
        get_bucket.assert_not_called()

    async def test_carries_a_status_per_limit(self, limiter):
        """The UI renders each limit on its own line, so each needs its own
        availability and its own countdown from the same snapshot."""
        # The hourly refill period only makes `rpm` immune: 100/hour is one
        # token per 36 s, so `rpm.available == 0` cannot drift. `tpm` is
        # 10_000/hour — one token every *360 ms*, a tighter window than the
        # 600 ms of #498/#503 — so `tpm.available == 5_000` drifts to 5_001
        # sooner than any per-minute limit in this file would. Pin the clock;
        # see ``freeze_clock``.
        freeze_clock(limiter._repository)

        limits = [
            Limit.custom("rpm", 100, refill_amount=100, refill_period_seconds=3600),
            Limit.custom("tpm", 10_000, refill_amount=10_000, refill_period_seconds=3600),
        ]

        async with limiter.acquire(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
            consume={"rpm": 100, "tpm": 5_000},
        ):
            pass

        check = await limiter.check_availability(
            entity_id="key-1",
            resource="gpt-4",
            needed={"rpm": 50, "tpm": 1_000},
            limits=limits,
        )

        assert [s.limit_name for s in check.statuses] == ["rpm", "tpm"]
        rpm = check.status("rpm")
        tpm = check.status("tpm")
        assert rpm.available == 0
        assert rpm.requested == 50
        assert rpm.exceeded is True
        # 50 tokens at 100/hour = half an hour
        assert 1799 < rpm.retry_after_seconds < 1801
        assert tpm.available == 5_000
        assert tpm.requested == 1_000
        assert tpm.exceeded is False
        assert tpm.retry_after_seconds == 0.0
        # The aggregate countdown is the slowest limit, not a per-limit answer
        assert check.retry_after_seconds == rpm.retry_after_seconds
        assert check.status("nope") is None

    async def test_pins_one_instant_for_every_number(self, limiter):
        """Availability and wait must come from one clock read, so a client
        can tick the countdown locally from `checked_at_ms`."""
        await limiter.set_system_defaults(limits=[Limit.per_minute("rpm", 50)])

        with patch.object(limiter._repository, "_now_ms", return_value=1_700_000_000_000) as clock:
            check = await limiter.check_availability(entity_id="key-1", resource="gpt-4")

        assert clock.call_count == 1
        assert check.checked_at_ms == 1_700_000_000_000

    async def test_available_matches_check_availability(self, limiter):
        """available() delegates, so the two can never disagree."""
        # Two independent reads are compared, so this drifts on the gap
        # *between* them: 600 ms there and one side reports 70 while the other
        # reports 71 (#503). Pin the clock; see ``freeze_clock``.
        freeze_clock(limiter._repository)

        limits = [Limit.per_minute("rpm", 100)]

        async with limiter.acquire(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
            consume={"rpm": 30},
        ):
            pass

        available = await limiter.available(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
        )
        check = await limiter.check_availability(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
        )

        assert available == check.available

    async def test_time_until_available_matches_check_availability(self, limiter):
        """time_until_available() delegates, so the two can never disagree."""
        # Same between-the-reads drift as above, and here it is already at the
        # edge: 600 ms between the two calls is one extra token, which moves
        # the estimate by 0.6 s — past the `abs=0.5` tolerance below (#503).
        # Pin the clock; see ``freeze_clock``.
        freeze_clock(limiter._repository)

        limits = [Limit.per_minute("rpm", 100)]

        async with limiter.acquire(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
            consume={"rpm": 100},
        ):
            pass

        wait = await limiter.time_until_available(
            entity_id="key-1",
            resource="gpt-4",
            needed={"rpm": 50},
            limits=limits,
        )
        check = await limiter.check_availability(
            entity_id="key-1",
            resource="gpt-4",
            needed={"rpm": 50},
            limits=limits,
        )

        assert wait == pytest.approx(check.retry_after_seconds, abs=0.5)


class TestCheckAvailabilityReportsConfigSource:
    """check_availability() names the config level its limits came from.

    A dashboard shows "set for this user" or "plan default" beside the numbers;
    reading both off one resolution keeps the label and the numbers from
    disagreeing.
    """

    async def test_system_defaults(self, limiter):
        await limiter.set_system_defaults(limits=[Limit.per_minute("rpm", 50)])

        check = await limiter.check_availability("key-1", "gpt-4")

        assert check.config_source == "system"
        assert check.available == {"rpm": 50}

    async def test_resource_defaults_outrank_system(self, limiter):
        await limiter.set_system_defaults(limits=[Limit.per_minute("rpm", 50)])
        await limiter.set_resource_defaults("gpt-4", [Limit.per_minute("rpm", 70)])

        check = await limiter.check_availability("key-1", "gpt-4")

        assert check.config_source == "resource"
        assert check.available == {"rpm": 70}

    async def test_entity_default_outranks_resource(self, limiter):
        """``set_limits`` with no resource is the entity's ``_default_`` level."""
        await limiter.set_resource_defaults("gpt-4", [Limit.per_minute("rpm", 70)])
        await limiter.set_limits("key-1", [Limit.per_minute("rpm", 80)])

        check = await limiter.check_availability("key-1", "gpt-4")

        assert check.config_source == "entity_default"
        assert check.available == {"rpm": 80}

    async def test_entity_resource_config_outranks_entity_default(self, limiter):
        await limiter.set_limits("key-1", [Limit.per_minute("rpm", 80)])
        await limiter.set_limits("key-1", [Limit.per_minute("rpm", 90)], resource="gpt-4")

        check = await limiter.check_availability("key-1", "gpt-4")

        assert check.config_source == "entity"
        assert check.available == {"rpm": 90}

    async def test_another_entity_still_reads_the_shared_level(self, limiter):
        """One entity's own config does not relabel another entity."""
        await limiter.set_resource_defaults("gpt-4", [Limit.per_minute("rpm", 70)])
        await limiter.set_limits("key-1", [Limit.per_minute("rpm", 90)], resource="gpt-4")

        check = await limiter.check_availability("key-2", "gpt-4")

        assert check.config_source == "resource"
        assert check.available == {"rpm": 70}

    async def test_override_reports_no_stored_level(self, limiter):
        """A ``limits=`` override is used whatever is stored: no level supplied it."""
        await limiter.set_limits("key-1", [Limit.per_minute("rpm", 90)], resource="gpt-4")

        check = await limiter.check_availability(
            "key-1", "gpt-4", limits=[Limit.per_minute("tpm", 1_000)]
        )

        assert check.config_source is None
        assert check.available == {"tpm": 1_000}

    async def test_a_config_change_relabels_the_next_check(self, limiter):
        """Setting an entity level evicts the cached resolution, label included."""
        await limiter.set_resource_defaults("gpt-4", [Limit.per_minute("rpm", 70)])
        before = await limiter.check_availability("key-1", "gpt-4")

        await limiter.set_limits("key-1", [Limit.per_minute("rpm", 90)], resource="gpt-4")
        after = await limiter.check_availability("key-1", "gpt-4")

        assert before.config_source == "resource"
        assert after.config_source == "entity"

    async def test_wrappers_keep_their_return_types(self, limiter):
        await limiter.set_system_defaults(limits=[Limit.per_minute("rpm", 50)])

        assert await limiter.available("key-1", "gpt-4") == {"rpm": 50}
        assert await limiter.time_until_available("key-1", "gpt-4", {"rpm": 1}) == 0.0

    def test_availability_constructed_without_it_defaults_to_none(self):
        """The field is additive: existing constructions keep working."""
        availability = Availability(
            entity_id="key-1", resource="gpt-4", checked_at_ms=0, statuses=[]
        )

        assert availability.config_source is None


class TestAvailabilityAcrossShards:
    """The non-consuming query must read every shard (GHSA-76rv, #466).

    ``available()`` already sums across shards. ``time_until_available()`` did
    not: it called ``get_bucket()``, which defaults to ``shard_id=0``, so its
    estimate was computed from one shard's balance and one shard's *share* of
    the refill rate. The two public methods therefore disagreed about the same
    entity, and the UI they exist to serve could render "40 remaining" beside a
    countdown derived from 20.
    """

    @staticmethod
    async def _seed_shards(limiter, limit, balances_milli: list[int], rf_ms: int):
        """Create shards 0..N-1, each at its own balance, all at the same rf."""
        repo = limiter._repository
        shard_count = len(balances_milli)
        await limiter.create_entity("user-1")
        await limiter.set_system_defaults([limit])
        for shard_id, tokens_milli in enumerate(balances_milli):
            state = BucketState.from_limit("user-1", "gpt-4", limit, rf_ms)
            state.tokens_milli = tokens_milli
            await repo.transact_write(
                [
                    repo.build_composite_create(
                        "user-1",
                        "gpt-4",
                        [state],
                        rf_ms,
                        shard_id=shard_id,
                        shard_count=shard_count,
                    )
                ]
            )
        repo._entity_cache[(repo._namespace_id, "user-1")] = (
            False,
            None,
            {"gpt-4": shard_count},
        )
        return repo

    async def test_wait_is_computed_across_every_shard(self, limiter):
        """Two shards at 20 tokens each: the entity holds 40 and refills at the
        full 100/min, so 60 tokens are 12s away. Reading shard 0 alone sees 20
        tokens refilling at its 50/min share and says 48s — four times too
        long, for an entity that is not even at its limit."""
        limit = Limit.custom("rpm", 100, refill_amount=100, refill_period_seconds=60)
        now_ms = int(time.time() * 1000)
        repo = await self._seed_shards(limiter, limit, [20_000, 20_000], now_ms)

        # Pin the clock to the seeded rf so refill cannot move the numbers
        with patch.object(repo, "_now_ms", return_value=now_ms):
            check = await limiter.check_availability(
                entity_id="user-1", resource="gpt-4", needed={"rpm": 60}
            )

        assert check.available == {"rpm": 40}
        assert check.deficit == {"rpm": 20}
        assert 11 < check.retry_after_seconds < 13

    async def test_time_until_available_is_shard_aware(self, limiter):
        """The public wrapper inherits the shard-aware estimate."""
        limit = Limit.custom("rpm", 100, refill_amount=100, refill_period_seconds=60)
        now_ms = int(time.time() * 1000)
        repo = await self._seed_shards(limiter, limit, [20_000, 20_000], now_ms)

        with patch.object(repo, "_now_ms", return_value=now_ms):
            wait = await limiter.time_until_available(
                entity_id="user-1", resource="gpt-4", needed={"rpm": 60}
            )

        assert 11 < wait < 13

    async def test_available_still_sums_every_shard(self, limiter):
        """The #466 fix survives the rewrite: shard 0's balance alone is 20."""
        limit = Limit.custom("rpm", 100, refill_amount=1, refill_period_seconds=3600)
        now_ms = int(time.time() * 1000)
        await self._seed_shards(limiter, limit, [20_000, 20_000], now_ms)

        # Immune to clock drift (#503) without a pin, unlike its siblings
        # above: `refill_amount=1` over an hour is one token per 3600 s.
        assert await limiter.available("user-1", "gpt-4") == {"rpm": 40}

    async def test_the_two_methods_agree_on_a_sharded_entity(self, limiter):
        """The bug this replaces: available() summed, time_until_available()
        did not, so a caller asking both got a contradiction."""
        limit = Limit.custom("rpm", 100, refill_amount=100, refill_period_seconds=60)
        now_ms = int(time.time() * 1000)
        repo = await self._seed_shards(limiter, limit, [30_000, 30_000], now_ms)

        with patch.object(repo, "_now_ms", return_value=now_ms):
            available = await limiter.available("user-1", "gpt-4")
            wait = await limiter.time_until_available(
                entity_id="user-1", resource="gpt-4", needed={"rpm": 60}
            )

        # 60 are available entity-wide, so there is nothing to wait for
        assert available == {"rpm": 60}
        assert wait == 0.0

    async def test_wait_survives_a_share_that_floors_to_zero(self, limiter):
        """A slow limit split many ways has an effective per-shard refill of 0.
        Summing the shares would divide by zero; fall back to the undivided
        rate, as BucketState.retry_refill_amount_milli does."""
        limit = Limit.custom("rpm", 32, refill_amount=1, refill_period_seconds=60)
        now_ms = int(time.time() * 1000)
        # 1 // 32 == 0 per shard
        await self._seed_shards(limiter, limit, [0] * 32, now_ms)

        check = await limiter.check_availability(
            entity_id="user-1", resource="gpt-4", needed={"rpm": 1}
        )

        # Immune to clock drift (#503) without a pin: the effective per-shard
        # refill is `1 // 32 == 0`, so `tokens_to_add` is 0 for any elapsed
        # time — which is the very condition this test exists to exercise.
        assert check.available == {"rpm": 0}
        assert check.retry_after_seconds > 0


class TestCheckAvailabilitySeesAJustCreatedBucket:
    """A bucket GSI3 has not indexed yet is not reported as full capacity (#791).

    ``check_availability()`` used to discover buckets only through GSI3, which
    DynamoDB updates eventually. Right after an ``acquire()`` created the bucket
    the index could still be empty, and "no bucket" read as full capacity with
    no wait (seen on real AWS). moto indexes synchronously, so the lag is
    simulated by making every GSI3 query return nothing.
    """

    # One token per hour: refill between the acquire and the read cannot move
    # the integer balance, so no clock pin is needed.
    LIMIT = Limit.custom("rpm", 100, refill_amount=1, refill_period_seconds=3600)

    @staticmethod
    async def _consume(limiter, entity_id, amount):
        async with limiter.acquire(
            entity_id=entity_id,
            resource="gpt-4",
            limits=[TestCheckAvailabilitySeesAJustCreatedBucket.LIMIT],
            consume={"rpm": amount},
        ):
            pass

    @staticmethod
    async def _gsi3_lagging(limiter):
        """Patch the client so every GSI3 query comes back empty."""
        client = await limiter._repository._get_client()
        original_query = client.query

        async def _query(**kwargs):
            if kwargs.get("IndexName") == GSI3_NAME:
                return {"Items": [], "Count": 0, "ScannedCount": 0}
            return await original_query(**kwargs)

        return patch.object(client, "query", _query)

    async def test_check_availability_reports_the_consumed_balance(self, limiter):
        await self._consume(limiter, "lag-1", 20)

        with await self._gsi3_lagging(limiter):
            check = await limiter.check_availability(
                entity_id="lag-1", resource="gpt-4", needed={"rpm": 90}, limits=[self.LIMIT]
            )

        assert check.available == {"rpm": 80}
        assert check.deficit == {"rpm": 10}
        assert check.retry_after_seconds > 0

    async def test_available_reports_the_consumed_balance(self, limiter):
        await self._consume(limiter, "lag-2", 20)

        with await self._gsi3_lagging(limiter):
            available = await limiter.available("lag-2", "gpt-4", limits=[self.LIMIT])

        assert available == {"rpm": 80}

    async def test_time_until_available_waits_for_the_deficit(self, limiter):
        await self._consume(limiter, "lag-3", 20)

        with await self._gsi3_lagging(limiter):
            wait = await limiter.time_until_available(
                "lag-3", "gpt-4", needed={"rpm": 90}, limits=[self.LIMIT]
            )

        # 10 tokens short at one token per hour
        assert wait > 3600

    async def test_shard_zero_listed_by_gsi3_is_counted_once(self, limiter):
        """Reading shard 0 by key beside the index must not double it."""
        await self._consume(limiter, "lag-4", 20)

        assert await limiter.available("lag-4", "gpt-4", limits=[self.LIMIT]) == {"rpm": 80}

    async def test_a_backend_without_get_bucket_shards_falls_back(self, limiter):
        """``get_bucket_shards`` is optional: the pre-#791 discovery still works."""
        await self._consume(limiter, "lag-5", 20)

        with patch.object(type(limiter._repository), "get_bucket_shards", None):
            available = await limiter.available("lag-5", "gpt-4", limits=[self.LIMIT])

        assert available == {"rpm": 80}


class TestRefillPastCapacityOverAdmits:
    """Refill accrued while a bucket sat full is spent later (issue #808).

    A strict token bucket discards refill past ``capacity``. The speculative
    fast path debits the stored balance with a plain ``ADD`` and leaves ``rf``
    where it was, so once that balance runs out the slow path credits every
    millisecond since ``rf``, capped at the ceiling, including refill that
    accrued while the bucket was already full. A burst therefore admits the
    stored balance **plus** up to a full ceiling of stale refill: nearly twice
    the configured capacity after a long idle period.

    Fixed by ADR-154's fill instants (#819): the fast path records
    ``max(z, t) + c / r``, so time a bucket sat full is never credited. The
    control shows the slow path alone (``speculative_writes=False``) admits the
    same. The clock is frozen during each burst, so no refill accrues inside
    it.
    """

    LIMITS = [Limit.custom("rpm", capacity=300, refill_amount=300, refill_period_seconds=14_400)]

    @staticmethod
    def _clock(limiter):
        repo = limiter._repository
        clock = {"now": repo._now_ms()}
        repo._now_ms = lambda: clock["now"]
        return clock

    @staticmethod
    async def _use(limiter, entity_id, times):
        for _ in range(times):
            async with limiter.acquire(entity_id, "gpt-4", consume={"rpm": 1}):
                pass

    @staticmethod
    async def _burst(limiter, entity_id):
        admitted = 0
        while admitted < 2_000:
            try:
                async with limiter.acquire(entity_id, "gpt-4", consume={"rpm": 1}):
                    admitted += 1
            except RateLimitExceeded:
                break
        return admitted

    async def test_burst_after_partial_use_admits_at_most_capacity(self, limiter):
        """300 per 4h: 10 uses, 45 idle minutes (56 accrued, bucket full again)."""
        clock = self._clock(limiter)
        await limiter._repository.set_limits("user-1", self.LIMITS, resource="gpt-4")
        await self._use(limiter, "user-1", 10)
        clock["now"] += 45 * 60_000

        assert await limiter.available("user-1", "gpt-4") == {"rpm": 300}
        # Admitted 346 before #819: the 290 stored, then 56 of stale refill.
        assert await self._burst(limiter, "user-1") == 300

    async def test_burst_after_long_idle_admits_at_most_capacity(self, limiter):
        """300 per 4h: one use, then a day idle."""
        clock = self._clock(limiter)
        await limiter._repository.set_limits("user-1", self.LIMITS, resource="gpt-4")
        await self._use(limiter, "user-1", 1)
        clock["now"] += 24 * 3_600_000

        assert await limiter.available("user-1", "gpt-4") == {"rpm": 300}
        # Admitted 599 before #819: the 299 stored, then a full 300 of stale refill.
        assert await self._burst(limiter, "user-1") == 300

    async def test_slow_path_alone_admits_capacity(self, limiter):
        """Control: with the fast path off, every pass clamps and moves ``rf``."""
        slow = RateLimiter(repository=limiter._repository, speculative_writes=False)
        clock = self._clock(limiter)
        await limiter._repository.set_limits("user-1", self.LIMITS, resource="gpt-4")
        await self._use(slow, "user-1", 1)
        clock["now"] += 24 * 3_600_000

        assert await self._burst(slow, "user-1") == 300


class TestRateLimitExceededException:
    """Tests for RateLimitExceeded exception."""

    async def test_as_dict(self, limiter):
        """Test exception serialization."""
        limits = [Limit.per_minute("rpm", 10)]

        try:
            async with limiter.acquire(
                entity_id="key-1",
                resource="gpt-4",
                limits=limits,
                consume={"rpm": 20},
            ):
                pass
        except RateLimitExceeded as e:
            data = e.as_dict()

            assert data["error"] == "rate_limit_exceeded"
            assert "retry_after_seconds" in data
            assert "retry_after_ms" in data
            assert len(data["limits"]) == 1
            assert data["limits"][0]["exceeded"] is True

    async def test_retry_after_header(self, limiter):
        """Test retry_after_header property."""
        limits = [Limit.per_minute("rpm", 10)]

        try:
            async with limiter.acquire(
                entity_id="key-1",
                resource="gpt-4",
                limits=limits,
                consume={"rpm": 20},
            ):
                pass
        except RateLimitExceeded as e:
            header = e.retry_after_header
            assert header.isdigit()
            assert int(header) > 0


class TestRateLimiterOnUnavailable:
    """Tests for ALLOW vs BLOCK behavior when DynamoDB is unavailable."""

    @pytest.mark.asyncio
    async def test_allow_returns_noop_lease_on_dynamodb_error(self, limiter, monkeypatch):
        """ALLOW should return no-op lease on infrastructure error."""

        # Mock repository method to raise error
        async def mock_error(*args, **kwargs):
            raise ClientError(
                {"Error": {"Code": "ServiceUnavailable", "Message": "DynamoDB down"}},
                "BatchGetItem",
            )

        monkeypatch.setattr(limiter._repository, "batch_get_entity_and_buckets", mock_error)

        # Set on_unavailable to ALLOW via repository system config
        monkeypatch.setattr(
            limiter._repository, "resolve_on_unavailable", AsyncMock(return_value="allow")
        )

        # Should not raise, should return no-op lease
        limits = [Limit.per_minute("rpm", 100)]
        async with limiter.acquire(
            entity_id="test-entity",
            resource="api",
            limits=limits,
            consume={"rpm": 1},
        ) as lease:
            # No-op lease has no entries
            assert len(lease.entries) == 0
            assert lease.consumed == {}

    @pytest.mark.asyncio
    async def test_block_raises_unavailable_on_dynamodb_error(self, limiter, monkeypatch):
        """BLOCK should reject requests when DynamoDB is down."""

        # Mock repository method to raise error
        async def mock_error(*args, **kwargs):
            raise ClientError(
                {"Error": {"Code": "ProvisionedThroughputExceededException"}},
                "BatchGetItem",
            )

        monkeypatch.setattr(limiter._repository, "batch_get_entity_and_buckets", mock_error)

        # Default on_unavailable is BLOCK (from repository system config)
        # Should raise RateLimiterUnavailable
        limits = [Limit.per_minute("rpm", 100)]
        with pytest.raises(RateLimiterUnavailable) as exc_info:
            async with limiter.acquire(
                entity_id="test-entity",
                resource="api",
                limits=limits,
                consume={"rpm": 1},
            ):
                pass

        # Verify exception details
        assert exc_info.value.cause is not None
        assert "ProvisionedThroughputExceededException" in str(exc_info.value.cause)

    @pytest.mark.asyncio
    async def test_allow_override_in_acquire_call(self, limiter, monkeypatch):
        """on_unavailable parameter should override limiter default."""

        # Mock error
        async def mock_error(*args, **kwargs):
            raise ClientError(
                {"Error": {"Code": "InternalServerError"}},
                "BatchGetItem",
            )

        monkeypatch.setattr(limiter._repository, "batch_get_entity_and_buckets", mock_error)

        # Default is BLOCK from repository, but override in acquire
        limits = [Limit.per_minute("rpm", 100)]
        async with limiter.acquire(
            entity_id="test-entity",
            resource="api",
            limits=limits,
            consume={"rpm": 1},
            on_unavailable=OnUnavailable.ALLOW,  # Override to ALLOW
        ) as lease:
            # Should get no-op lease due to override
            assert len(lease.entries) == 0

    @pytest.mark.asyncio
    async def test_block_override_in_acquire_call(self, limiter, monkeypatch):
        """on_unavailable parameter should override limiter default."""

        # Mock error
        async def mock_error(*args, **kwargs):
            raise Exception("DynamoDB timeout")

        monkeypatch.setattr(limiter._repository, "batch_get_entity_and_buckets", mock_error)

        # Repository says ALLOW, but override in acquire to BLOCK
        monkeypatch.setattr(
            limiter._repository, "resolve_on_unavailable", AsyncMock(return_value="allow")
        )

        limits = [Limit.per_minute("rpm", 100)]
        with pytest.raises(RateLimiterUnavailable):
            async with limiter.acquire(
                entity_id="test-entity",
                resource="api",
                limits=limits,
                consume={"rpm": 1},
                on_unavailable=OnUnavailable.BLOCK,  # Override to BLOCK
            ):
                pass


class TestRateLimiterStackOptions:
    """Tests for stack_options initialization."""

    @pytest.mark.asyncio
    async def test_limiter_with_stack_options_calls_ensure_infrastructure(
        self, mock_dynamodb, monkeypatch
    ):
        """When stack_options is provided, _ensure_initialized calls ensure_infrastructure."""
        from unittest.mock import AsyncMock

        # mock_dynamodb fixture is needed to set up AWS credentials
        from zae_limiter import RateLimiter, StackOptions

        stack_options = StackOptions(lambda_timeout=120)
        limiter = RateLimiter(
            name="test-with-stack-options",
            region="us-east-1",
            stack_options=stack_options,
        )

        # Mock ensure_infrastructure to isolate test
        ensure_infrastructure_mock = AsyncMock(return_value=None)
        monkeypatch.setattr(
            limiter._repository, "ensure_infrastructure", ensure_infrastructure_mock
        )

        # Call _ensure_initialized
        await limiter._ensure_initialized()

        # Verify ensure_infrastructure was called
        ensure_infrastructure_mock.assert_called_once()

        await limiter.close()

    @pytest.mark.asyncio
    async def test_limiter_without_stack_options_calls_ensure_infrastructure(
        self, mock_dynamodb, monkeypatch
    ):
        """When stack_options is None, _ensure_initialized still calls ensure_infrastructure.

        The ensure_infrastructure method is always called by RateLimiter, but it's
        a no-op when Repository was created without stack_options.
        """
        from unittest.mock import AsyncMock

        # mock_dynamodb fixture is needed to set up AWS credentials
        from zae_limiter import RateLimiter

        limiter = RateLimiter(
            name="test-without-stack-options",
            region="us-east-1",
            stack_options=None,  # No stack options
        )

        # Mock ensure_infrastructure to isolate test
        ensure_infrastructure_mock = AsyncMock(return_value=None)
        monkeypatch.setattr(
            limiter._repository, "ensure_infrastructure", ensure_infrastructure_mock
        )

        # Call _ensure_initialized
        await limiter._ensure_initialized()

        # Verify ensure_infrastructure WAS called (it's a no-op when no stack_options)
        ensure_infrastructure_mock.assert_called_once()

        await limiter.close()


class TestRateLimiterResourceCapacity:
    """Tests for get_resource_capacity."""

    @pytest.mark.asyncio
    async def test_get_resource_capacity_basic_aggregation(self, limiter):
        """Should aggregate capacity across all entities for a resource."""
        # `get_resource_capacity()` refills lazily off the same
        # `Repository._now_ms()` seam, so every per-entity `available` below is
        # an exact value under the ceiling that 600 ms of wall clock lifts by
        # one — and `total_available` by up to three (#503). Pin the clock; see
        # ``freeze_clock``. (`total_capacity` is config-derived and immune.)
        freeze_clock(limiter._repository)

        # Create 3 entities with different consumption levels
        entities = ["entity-a", "entity-b", "entity-c"]
        for entity_id in entities:
            await limiter.create_entity(entity_id)

        limits = [Limit.per_minute("rpm", 100)]

        # Entity A: consume 20
        async with limiter.acquire("entity-a", "gpt-4", {"rpm": 20}, limits=limits):
            pass

        # Entity B: consume 50
        async with limiter.acquire("entity-b", "gpt-4", {"rpm": 50}, limits=limits):
            pass

        # Entity C: consume 10
        async with limiter.acquire("entity-c", "gpt-4", {"rpm": 10}, limits=limits):
            pass

        # Query aggregated capacity
        capacity = await limiter.get_resource_capacity(
            resource="gpt-4",
            limit_name="rpm",
        )

        # Verify aggregation
        assert capacity.resource == "gpt-4"
        assert capacity.limit_name == "rpm"
        assert capacity.total_capacity == 300  # 100 * 3 entities
        assert capacity.total_available == 220  # 300 - (20 + 50 + 10)
        assert len(capacity.entities) == 3

        # Verify individual entity capacities
        entity_map = {e.entity_id: e for e in capacity.entities}
        assert entity_map["entity-a"].available == 80
        assert entity_map["entity-b"].available == 50
        assert entity_map["entity-c"].available == 90

    @pytest.mark.asyncio
    async def test_get_resource_capacity_parents_only_filter(self, limiter):
        """parents_only=True should exclude child entities."""
        # Create hierarchy
        await limiter.create_entity("org-1")  # Parent
        await limiter.create_entity("team-1", parent_id="org-1")  # Child
        await limiter.create_entity("org-2")  # Parent

        limits = [Limit.per_minute("rpm", 100)]

        # Create buckets for all
        for entity_id in ["org-1", "team-1", "org-2"]:
            async with limiter.acquire(entity_id, "api", {"rpm": 10}, limits=limits):
                pass

        # Query with parents_only=False (all)
        all_capacity = await limiter.get_resource_capacity("api", "rpm", parents_only=False)
        assert len(all_capacity.entities) == 3
        assert all_capacity.total_capacity == 300

        # Query with parents_only=True
        parent_capacity = await limiter.get_resource_capacity("api", "rpm", parents_only=True)
        assert len(parent_capacity.entities) == 2  # Only org-1 and org-2
        assert parent_capacity.total_capacity == 200

        # Verify only parents are included
        parent_ids = {e.entity_id for e in parent_capacity.entities}
        assert parent_ids == {"org-1", "org-2"}
        assert "team-1" not in parent_ids

    @pytest.mark.asyncio
    async def test_get_resource_capacity_utilization_calculation(self, limiter):
        """Should calculate utilization percentage correctly."""
        # `entity.available == 70` drifts to 71 after 600 ms, and that also
        # moves `utilization_pct` to 29.0 — outside the `< 0.1` tolerance
        # below (#503). Pin the clock; see ``freeze_clock``.
        freeze_clock(limiter._repository)

        await limiter.create_entity("entity-1")

        limits = [Limit.per_minute("rpm", 100)]

        # Consume 30%
        async with limiter.acquire("entity-1", "api", {"rpm": 30}, limits=limits):
            pass

        capacity = await limiter.get_resource_capacity("api", "rpm")

        # Should have 70% available, 30% utilized
        assert len(capacity.entities) == 1
        entity = capacity.entities[0]
        assert entity.available == 70
        assert entity.capacity == 100
        # Utilization is (used / capacity * 100) = (30 / 100 * 100) = 30%
        assert abs(entity.utilization_pct - 30.0) < 0.1

    @pytest.mark.asyncio
    async def test_get_resource_capacity_empty_result(self, limiter):
        """Should return empty capacity when no buckets match."""
        capacity = await limiter.get_resource_capacity("nonexistent-resource", "rpm")

        assert capacity.resource == "nonexistent-resource"
        assert capacity.limit_name == "rpm"
        assert capacity.total_capacity == 0
        assert capacity.total_available == 0
        assert len(capacity.entities) == 0
        assert capacity.utilization_pct == 0.0

    @pytest.mark.asyncio
    async def test_get_resource_capacity_sharded_entity_deduplication(self, limiter):
        """Sharded entities should report capacity once, not per-shard."""
        from zae_limiter import schema

        await limiter.create_entity("sharded-user")
        limits = [Limit.per_minute("rpm", 100)]

        async with limiter.acquire("sharded-user", "gpt-4", {"rpm": 10}, limits=limits):
            pass

        # Manually create shard 1 to simulate sharding
        repo = limiter._repository
        client = await repo._get_client()
        shard0_key = {
            "PK": {"S": schema.pk_bucket(repo._namespace_id, "sharded-user", "gpt-4", 0)},
            "SK": {"S": schema.sk_state()},
        }
        shard0_resp = await client.get_item(TableName=repo.table_name, Key=shard0_key)
        shard0_item = shard0_resp["Item"]

        shard1_item = dict(shard0_item)
        shard1_item["PK"] = {"S": schema.pk_bucket(repo._namespace_id, "sharded-user", "gpt-4", 1)}
        shard1_item["GSI2SK"] = {"S": schema.gsi2_sk_bucket("sharded-user", 1)}
        shard1_item["GSI3SK"] = {"S": schema.gsi3_sk_bucket("gpt-4", 1)}
        shard1_item["shard_count"] = {"N": "2"}
        await client.update_item(
            TableName=repo.table_name,
            Key=shard0_key,
            UpdateExpression="SET shard_count = :sc",
            ExpressionAttributeValues={":sc": {"N": "2"}},
        )
        await client.put_item(TableName=repo.table_name, Item=shard1_item)

        capacity = await limiter.get_resource_capacity("gpt-4", "rpm")

        assert capacity.total_capacity == 100  # Not 200
        assert len(capacity.entities) == 1  # Not 2
        assert capacity.entities[0].entity_id == "sharded-user"
        assert capacity.entities[0].capacity == 100


class TestRateLimiterCapacityEdgeCases:
    """Tests for edge cases in capacity calculations."""

    async def test_time_until_available_skips_zero_amount(self, limiter):
        """time_until_available should skip limits with zero needed amount."""
        limits = [
            Limit.per_minute("rpm", 100),
            Limit.per_minute("tpm", 10_000),
        ]

        # Consume all rpm capacity
        async with limiter.acquire(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
            consume={"rpm": 100, "tpm": 100},
        ):
            pass

        # Wait time for rpm=50, tpm=0 should only be based on rpm
        wait = await limiter.time_until_available(
            entity_id="key-1",
            resource="gpt-4",
            limits=limits,
            needed={"rpm": 50, "tpm": 0},
        )
        # Should wait for rpm only (50 tokens at 100/min = 30 seconds)
        assert 29 < wait < 31


class TestListResourcesWithEntityConfigs:
    """Tests for listing resources with entity-level custom limits."""

    async def test_list_resources_with_entity_configs(self, limiter):
        """Should list resources that have entity-level custom limits."""
        # Set entity limits for two resources
        await limiter.set_limits("user-1", [Limit.per_minute("rpm", 100)], resource="gpt-4")
        await limiter.set_limits("user-1", [Limit.per_minute("rpm", 200)], resource="claude-3")

        resources = await limiter.list_resources_with_entity_configs()

        assert "gpt-4" in resources
        assert "claude-3" in resources

    async def test_list_resources_with_entity_configs_empty(self, limiter):
        """Should return empty list when no entity configs exist."""
        resources = await limiter.list_resources_with_entity_configs()
        assert resources == []


class TestRateLimiterFetchBucketsFallback:
    """Tests for _fetch_buckets fallback path when batch not supported."""

    async def test_fetch_buckets_fallback_fresh_entity(self, limiter, monkeypatch):
        """Fallback path should work for entities without existing buckets."""
        from zae_limiter.models import BackendCapabilities

        limits = [Limit.per_minute("rpm", 100)]

        # Override capabilities to disable batch operations
        no_batch_capabilities = BackendCapabilities(
            supports_audit_logging=True,
            supports_usage_snapshots=True,
            supports_infrastructure_management=True,
            supports_change_streams=True,
            supports_batch_operations=False,
        )
        monkeypatch.setattr(limiter._repository, "_capabilities", no_batch_capabilities)

        # Acquire should still work (uses sequential get_buckets fallback)
        async with limiter.acquire(
            entity_id="fresh-entity",
            resource="gpt-4",
            limits=limits,
            consume={"rpm": 1},
        ) as lease:
            assert lease.consumed == {"rpm": 1}


class TestRateLimiterInputValidation:
    @pytest.mark.asyncio
    async def test_acquire_validates_entity_id(self, limiter):
        """Acquire should reject entity_id containing reserved delimiter."""
        limits = [Limit.per_minute("rpm", 100)]

        with pytest.raises(InvalidIdentifierError) as exc_info:
            async with limiter.acquire("user#123", "api", {"rpm": 1}, limits=limits):
                pass

        assert exc_info.value.field == "entity_id"
        assert "#" in exc_info.value.reason

    @pytest.mark.asyncio
    async def test_acquire_validates_resource(self, limiter):
        """Acquire should reject resource containing reserved delimiter."""
        limits = [Limit.per_minute("rpm", 100)]

        with pytest.raises(InvalidNameError) as exc_info:
            async with limiter.acquire("user-123", "api#v2", {"rpm": 1}, limits=limits):
                pass

        assert exc_info.value.field == "resource"
        assert "#" in exc_info.value.reason

    @pytest.mark.asyncio
    async def test_acquire_validates_empty_entity_id(self, limiter):
        """Acquire should reject empty entity_id."""
        limits = [Limit.per_minute("rpm", 100)]

        with pytest.raises(InvalidIdentifierError) as exc_info:
            async with limiter.acquire("", "api", {"rpm": 1}, limits=limits):
                pass

        assert exc_info.value.field == "entity_id"
        assert "empty" in exc_info.value.reason

    @pytest.mark.asyncio
    async def test_acquire_validates_empty_resource(self, limiter):
        """Acquire should reject empty resource."""
        limits = [Limit.per_minute("rpm", 100)]

        with pytest.raises(InvalidNameError) as exc_info:
            async with limiter.acquire("user-123", "", {"rpm": 1}, limits=limits):
                pass

        assert exc_info.value.field == "resource"
        assert "empty" in exc_info.value.reason

    @pytest.mark.asyncio
    async def test_acquire_accepts_valid_inputs(self, limiter):
        """Acquire should accept valid entity_id and resource."""
        limits = [Limit.per_minute("rpm", 100)]

        # Should not raise
        async with limiter.acquire("user-123", "gpt-3.5-turbo", {"rpm": 1}, limits=limits):
            pass


class TestRateLimiterIsAvailable:
    """Tests for is_available() health check method."""

    @pytest.mark.asyncio
    async def test_is_available_returns_true_when_table_exists(self, limiter):
        """is_available should return True when DynamoDB table is reachable."""
        result = await limiter.is_available()
        assert result is True

    @pytest.mark.asyncio
    async def test_is_available_returns_false_on_client_error(self, limiter, monkeypatch):
        """is_available should return False when DynamoDB returns error."""

        async def mock_error(*args, **kwargs):
            raise ClientError(
                {"Error": {"Code": "ResourceNotFoundException", "Message": "Table not found"}},
                "GetItem",
            )

        monkeypatch.setattr(limiter._repository, "ping", mock_error)
        result = await limiter.is_available()
        assert result is False

    @pytest.mark.asyncio
    async def test_is_available_returns_false_on_timeout(self, limiter, monkeypatch):
        """is_available should return False when request times out."""

        async def mock_slow(*args, **kwargs):
            await asyncio.sleep(10)  # Will be cancelled by timeout
            return True

        monkeypatch.setattr(limiter._repository, "ping", mock_slow)
        result = await limiter.is_available(timeout=0.1)
        assert result is False

    @pytest.mark.asyncio
    async def test_is_available_returns_false_on_connection_error(self, limiter, monkeypatch):
        """is_available should return False when connection fails."""

        async def mock_connection_error(*args, **kwargs):
            raise ConnectionError("Cannot connect to DynamoDB")

        monkeypatch.setattr(limiter._repository, "ping", mock_connection_error)
        result = await limiter.is_available()
        assert result is False

    @pytest.mark.asyncio
    async def test_is_available_custom_timeout(self, limiter):
        """is_available should respect custom timeout parameter."""
        # With a reasonable timeout, should still succeed
        result = await limiter.is_available(timeout=5.0)
        assert result is True


class TestRateLimiterAudit:
    """Tests for audit functionality."""

    @pytest.mark.asyncio
    async def test_get_audit_events_after_create_entity(self, limiter):
        """Test that create_entity logs an audit event."""
        await limiter.create_entity(
            entity_id="proj-1",
            name="Test Project",
            principal="admin@example.com",
        )

        events = await limiter.get_audit_events("proj-1")
        assert len(events) == 1
        assert events[0].action == "entity_created"
        assert events[0].entity_id == "proj-1"
        assert events[0].principal == "admin@example.com"
        assert events[0].details["name"] == "Test Project"

    @pytest.mark.asyncio
    async def test_get_audit_events_after_delete_entity(self, limiter):
        """Test that delete_entity logs an audit event."""
        await limiter.create_entity(entity_id="proj-1", principal="admin")
        await limiter.delete_entity("proj-1", principal="admin")

        events = await limiter.get_audit_events("proj-1")
        # Should have 2 events: create and delete
        assert len(events) == 2
        assert events[0].action == "entity_deleted"  # Most recent first
        assert events[1].action == "entity_created"

    @pytest.mark.asyncio
    async def test_get_audit_events_after_set_limits(self, limiter):
        """Test that set_limits logs an audit event."""
        await limiter.create_entity(entity_id="proj-1")
        limits = [Limit.per_minute("rpm", 100)]
        await limiter.set_limits("proj-1", limits, principal="admin")

        events = await limiter.get_audit_events("proj-1")
        # Find the limits_set event
        limit_events = [e for e in events if e.action == "limits_set"]
        assert len(limit_events) == 1
        assert limit_events[0].principal == "admin"

    @pytest.mark.asyncio
    async def test_get_audit_events_after_delete_limits(self, limiter):
        """Test that delete_limits logs an audit event."""
        await limiter.create_entity(entity_id="proj-1")
        limits = [Limit.per_minute("rpm", 100)]
        await limiter.set_limits("proj-1", limits)
        await limiter.delete_limits("proj-1", principal="admin")

        events = await limiter.get_audit_events("proj-1")
        delete_events = [e for e in events if e.action == "limits_deleted"]
        assert len(delete_events) == 1
        assert delete_events[0].principal == "admin"

    @pytest.mark.asyncio
    async def test_get_audit_events_with_limit(self, limiter):
        """Test pagination limit parameter."""
        await limiter.create_entity(entity_id="proj-1")
        # Create multiple events by setting limits multiple times
        for i in range(5):
            await limiter.set_limits("proj-1", [Limit.per_minute("rpm", 100 + i)])

        events = await limiter.get_audit_events("proj-1", limit=3)
        assert len(events) == 3

    @pytest.mark.asyncio
    async def test_get_audit_events_empty(self, limiter):
        """Test getting events for entity with no events."""
        events = await limiter.get_audit_events("nonexistent")
        assert events == []

    @pytest.mark.asyncio
    async def test_create_entity_without_principal_uses_auto_detection(self, limiter):
        """Test that principal is auto-detected from AWS identity when not provided."""
        await limiter.create_entity(entity_id="proj-1")
        events = await limiter.get_audit_events("proj-1")
        assert len(events) == 1
        # In moto tests, STS call may fail, so principal could be None
        # In real AWS, it would be the caller's ARN
        # This test just verifies the flow works without explicit principal

    @pytest.mark.asyncio
    async def test_explicit_principal_overrides_auto_detection(self, limiter):
        """Test that explicit principal overrides auto-detection."""
        await limiter.create_entity(entity_id="proj-1", principal="explicit-user")
        events = await limiter.get_audit_events("proj-1")
        assert len(events) == 1
        assert events[0].principal == "explicit-user"


class TestRateLimiterUsageSnapshots:
    """Tests for usage snapshot queries."""

    @pytest.fixture
    async def limiter_with_snapshots(self, limiter):
        """Limiter with test usage snapshots."""
        from zae_limiter import schema

        # Access the repository's client to insert test data
        repo = limiter._repository
        client = await repo._get_client()

        snapshots_data = [
            ("entity-1", "gpt-4", "hourly", "2024-01-15T10:00:00Z", {"tpm": 1000, "rpm": 5}),
            ("entity-1", "gpt-4", "hourly", "2024-01-15T11:00:00Z", {"tpm": 2000, "rpm": 10}),
            ("entity-1", "gpt-4", "daily", "2024-01-15T00:00:00Z", {"tpm": 3000, "rpm": 15}),
        ]

        for entity_id, resource, window_type, window_start, counters in snapshots_data:
            item = {
                "PK": {"S": schema.pk_entity(limiter._repository.namespace_id, entity_id)},
                "SK": {"S": schema.sk_usage(resource, window_start)},
                "entity_id": {"S": entity_id},
                "resource": {"S": resource},
                "window": {"S": window_type},
                "window_start": {"S": window_start},
                "total_events": {"N": str(sum(counters.values()))},
                "GSI2PK": {
                    "S": schema.gsi2_pk_resource(limiter._repository.namespace_id, resource)
                },
                "GSI2SK": {"S": f"USAGE#{window_start}#{entity_id}"},
            }
            for name, value in counters.items():
                item[name] = {"N": str(value)}

            await client.put_item(TableName=repo.table_name, Item=item)

        yield limiter

    @pytest.mark.asyncio
    async def test_get_usage_snapshots_basic(self, limiter_with_snapshots):
        """Test basic snapshot query."""
        snapshots, next_key = await limiter_with_snapshots.get_usage_snapshots(entity_id="entity-1")

        assert len(snapshots) == 3
        assert all(s.entity_id == "entity-1" for s in snapshots)
        assert next_key is None

    @pytest.mark.asyncio
    async def test_get_usage_snapshots_with_datetime_conversion(self, limiter_with_snapshots):
        """Test datetime parameters are converted to ISO strings."""
        from datetime import datetime

        snapshots, _ = await limiter_with_snapshots.get_usage_snapshots(
            entity_id="entity-1",
            start_time=datetime(2024, 1, 15, 10, 0, 0),
            end_time=datetime(2024, 1, 15, 11, 0, 0),
        )

        # Should match 10:00 and 11:00 hourly snapshots
        assert len(snapshots) == 2
        window_starts = {s.window_start for s in snapshots}
        assert "2024-01-15T10:00:00Z" in window_starts
        assert "2024-01-15T11:00:00Z" in window_starts

    @pytest.mark.asyncio
    async def test_get_usage_snapshots_with_timezone_aware_datetime(self, limiter_with_snapshots):
        """Test timezone-aware datetime is converted to UTC."""
        from datetime import datetime

        # Create timezone-aware datetime (UTC-5)
        eastern = UTC  # Using UTC for simplicity in test
        start = datetime(2024, 1, 15, 10, 0, 0, tzinfo=eastern)

        snapshots, _ = await limiter_with_snapshots.get_usage_snapshots(
            entity_id="entity-1",
            start_time=start,
        )

        # Should work without error
        assert len(snapshots) >= 1

    @pytest.mark.asyncio
    async def test_get_usage_summary_basic(self, limiter_with_snapshots):
        """Test basic summary aggregation."""
        summary = await limiter_with_snapshots.get_usage_summary(
            entity_id="entity-1",
            resource="gpt-4",
            window_type="hourly",
        )

        assert summary.snapshot_count == 2
        assert summary.total["tpm"] == 3000  # 1000 + 2000
        assert summary.total["rpm"] == 15  # 5 + 10

    @pytest.mark.asyncio
    async def test_get_usage_summary_with_datetime(self, limiter_with_snapshots):
        """Test summary with datetime parameters."""
        from datetime import datetime

        summary = await limiter_with_snapshots.get_usage_summary(
            entity_id="entity-1",
            start_time=datetime(2024, 1, 15, 10, 0, 0),
            end_time=datetime(2024, 1, 15, 10, 0, 0),
        )

        assert summary.snapshot_count == 1
        assert summary.total["tpm"] == 1000

    @pytest.mark.asyncio
    async def test_get_usage_snapshots_requires_entity_or_resource(self, limiter_with_snapshots):
        """Should raise ValueError if neither entity_id nor resource provided."""
        with pytest.raises(ValueError, match="Either entity_id or resource"):
            await limiter_with_snapshots.get_usage_snapshots()

    @pytest.mark.asyncio
    async def test_get_usage_summary_requires_entity_or_resource(self, limiter_with_snapshots):
        """Should raise ValueError if neither entity_id nor resource provided."""
        with pytest.raises(ValueError, match="Either entity_id or resource"):
            await limiter_with_snapshots.get_usage_summary()


class TestInfrastructureDiscovery:
    """Tests for InfrastructureDiscovery class."""

    @pytest.mark.asyncio
    async def test_list_limiters_empty(self):
        """list_limiters returns empty list when no managed stacks exist."""
        with patch.object(
            InfrastructureDiscovery, "_get_client", new_callable=AsyncMock
        ) as mock_get_client:
            mock_client = MagicMock()
            mock_client.describe_stacks = AsyncMock(return_value={"Stacks": []})
            mock_get_client.return_value = mock_client

            async with InfrastructureDiscovery(region="us-east-1") as discovery:
                limiters = await discovery.list_limiters()

            assert limiters == []

    @pytest.mark.asyncio
    async def test_list_limiters_filters_by_tag_or_prefix(self):
        """list_limiters returns stacks with ManagedBy tag or ZAEL- prefix."""
        with patch.object(
            InfrastructureDiscovery, "_get_client", new_callable=AsyncMock
        ) as mock_get_client:
            mock_client = MagicMock()
            mock_client.describe_stacks = AsyncMock(
                return_value={
                    "Stacks": [
                        {
                            "StackName": "my-tagged-app",
                            "StackStatus": "CREATE_COMPLETE",
                            "CreationTime": datetime(2024, 1, 15, 10, 30, 0),
                            "Tags": [
                                {"Key": "ManagedBy", "Value": "zae-limiter"},
                                {"Key": "zae-limiter:name", "Value": "my-tagged-app"},
                            ],
                        },
                        {
                            "StackName": "other-stack",
                            "StackStatus": "CREATE_COMPLETE",
                            "CreationTime": datetime(2024, 1, 15, 10, 30, 0),
                            "Tags": [],
                        },
                        {
                            "StackName": "ZAEL-another",
                            "StackStatus": "UPDATE_COMPLETE",
                            "CreationTime": datetime(2024, 1, 14, 9, 0, 0),
                            "Tags": [],
                        },
                    ],
                }
            )
            mock_get_client.return_value = mock_client

            async with InfrastructureDiscovery(region="us-east-1") as discovery:
                limiters = await discovery.list_limiters()

            # Should include tagged stack and legacy ZAEL- prefixed stack, but not other-stack
            assert len(limiters) == 2
            stack_names = {lim.stack_name for lim in limiters}
            assert "my-tagged-app" in stack_names
            assert "ZAEL-another" in stack_names
            assert "other-stack" not in stack_names

    @pytest.mark.asyncio
    async def test_list_limiters_extracts_user_name_from_tag(self):
        """list_limiters extracts user_name from zae-limiter:name tag."""
        with patch.object(
            InfrastructureDiscovery, "_get_client", new_callable=AsyncMock
        ) as mock_get_client:
            mock_client = MagicMock()
            mock_client.describe_stacks = AsyncMock(
                return_value={
                    "Stacks": [
                        {
                            "StackName": "my-app",
                            "StackStatus": "CREATE_COMPLETE",
                            "CreationTime": datetime(2024, 1, 15, 10, 30, 0),
                            "Tags": [
                                {"Key": "ManagedBy", "Value": "zae-limiter"},
                                {"Key": "zae-limiter:name", "Value": "my-app"},
                            ],
                        },
                    ],
                }
            )
            mock_get_client.return_value = mock_client

            async with InfrastructureDiscovery(region="us-east-1") as discovery:
                limiters = await discovery.list_limiters()

            assert len(limiters) == 1
            assert limiters[0].stack_name == "my-app"
            assert limiters[0].user_name == "my-app"

    @pytest.mark.asyncio
    async def test_list_limiters_extracts_user_name_from_legacy_prefix(self):
        """list_limiters strips ZAEL- prefix for user_name on legacy stacks."""
        with patch.object(
            InfrastructureDiscovery, "_get_client", new_callable=AsyncMock
        ) as mock_get_client:
            mock_client = MagicMock()
            mock_client.describe_stacks = AsyncMock(
                return_value={
                    "Stacks": [
                        {
                            "StackName": "ZAEL-my-app",
                            "StackStatus": "CREATE_COMPLETE",
                            "CreationTime": datetime(2024, 1, 15, 10, 30, 0),
                            "Tags": [],
                        },
                    ],
                }
            )
            mock_get_client.return_value = mock_client

            async with InfrastructureDiscovery(region="us-east-1") as discovery:
                limiters = await discovery.list_limiters()

            assert len(limiters) == 1
            assert limiters[0].stack_name == "ZAEL-my-app"
            assert limiters[0].user_name == "my-app"

    @pytest.mark.asyncio
    async def test_list_limiters_with_version_tags(self):
        """list_limiters extracts version info from tags."""
        with patch.object(
            InfrastructureDiscovery, "_get_client", new_callable=AsyncMock
        ) as mock_get_client:
            mock_client = MagicMock()
            mock_client.describe_stacks = AsyncMock(
                return_value={
                    "Stacks": [
                        {
                            "StackName": "my-app",
                            "StackStatus": "CREATE_COMPLETE",
                            "CreationTime": datetime(2024, 1, 15, 10, 30, 0),
                            "Tags": [
                                {"Key": "ManagedBy", "Value": "zae-limiter"},
                                {"Key": "zae-limiter:name", "Value": "my-app"},
                                {"Key": "zae-limiter:version", "Value": "0.5.0"},
                                {"Key": "zae-limiter:lambda-version", "Value": "0.5.0"},
                                {"Key": "zae-limiter:schema-version", "Value": "1.0.0"},
                            ],
                        }
                    ]
                }
            )
            mock_get_client.return_value = mock_client

            async with InfrastructureDiscovery(region="us-east-1") as discovery:
                limiters = await discovery.list_limiters()

            assert len(limiters) == 1
            assert limiters[0].version == "0.5.0"
            assert limiters[0].lambda_version == "0.5.0"
            assert limiters[0].schema_version == "1.0.0"

    @pytest.mark.asyncio
    async def test_list_limiters_missing_tags(self):
        """list_limiters handles missing version tags gracefully."""
        with patch.object(
            InfrastructureDiscovery, "_get_client", new_callable=AsyncMock
        ) as mock_get_client:
            mock_client = MagicMock()
            mock_client.describe_stacks = AsyncMock(
                return_value={
                    "Stacks": [
                        {
                            "StackName": "ZAEL-my-app",
                            "StackStatus": "CREATE_COMPLETE",
                            "CreationTime": datetime(2024, 1, 15, 10, 30, 0),
                            "Tags": [],
                        },
                    ],
                }
            )
            mock_get_client.return_value = mock_client

            async with InfrastructureDiscovery(region="us-east-1") as discovery:
                limiters = await discovery.list_limiters()

            assert len(limiters) == 1
            assert limiters[0].version is None
            assert limiters[0].lambda_version is None
            assert limiters[0].schema_version is None

    @pytest.mark.asyncio
    async def test_list_limiters_handles_tagging_api_error(self):
        """list_limiters handles tagging API errors gracefully with describe_stacks fallback."""
        with patch.object(
            InfrastructureDiscovery, "_get_client", new_callable=AsyncMock
        ) as mock_get_client:
            mock_client = MagicMock()
            # describe_stacks works and returns a managed stack
            mock_client.describe_stacks = AsyncMock(
                return_value={
                    "Stacks": [
                        {
                            "StackName": "my-app",
                            "StackStatus": "CREATE_COMPLETE",
                            "CreationTime": datetime(2024, 1, 15, 10, 30, 0),
                            "Tags": [
                                {"Key": "ManagedBy", "Value": "zae-limiter"},
                                {"Key": "zae-limiter:name", "Value": "my-app"},
                            ],
                        },
                    ],
                }
            )
            mock_get_client.return_value = mock_client

            # Tagging API fails (e.g., not available in LocalStack)
            with patch.object(
                InfrastructureDiscovery,
                "_discover_via_tagging_api",
                new_callable=AsyncMock,
                return_value=[],
            ):
                async with InfrastructureDiscovery(region="us-east-1") as discovery:
                    limiters = await discovery.list_limiters()

            # Should still return the limiter via describe_stacks fallback
            assert len(limiters) == 1
            assert limiters[0].stack_name == "my-app"

    @pytest.mark.asyncio
    async def test_list_limiters_with_last_updated_time(self):
        """list_limiters includes last_updated_time when present."""
        with patch.object(
            InfrastructureDiscovery, "_get_client", new_callable=AsyncMock
        ) as mock_get_client:
            mock_client = MagicMock()
            mock_client.describe_stacks = AsyncMock(
                return_value={
                    "Stacks": [
                        {
                            "StackName": "ZAEL-my-app",
                            "StackStatus": "UPDATE_COMPLETE",
                            "CreationTime": datetime(2024, 1, 15, 10, 30, 0),
                            "LastUpdatedTime": datetime(2024, 1, 16, 14, 0, 0),
                            "Tags": [],
                        },
                    ],
                }
            )
            mock_get_client.return_value = mock_client

            async with InfrastructureDiscovery(region="us-east-1") as discovery:
                limiters = await discovery.list_limiters()

            assert len(limiters) == 1
            assert limiters[0].creation_time == "2024-01-15T10:30:00"
            assert limiters[0].last_updated_time == "2024-01-16T14:00:00"

    @pytest.mark.asyncio
    async def test_list_limiters_various_statuses(self):
        """list_limiters correctly reports various stack statuses."""
        with patch.object(
            InfrastructureDiscovery, "_get_client", new_callable=AsyncMock
        ) as mock_get_client:
            mock_client = MagicMock()
            mock_client.describe_stacks = AsyncMock(
                return_value={
                    "Stacks": [
                        {
                            "StackName": "ZAEL-healthy",
                            "StackStatus": "CREATE_COMPLETE",
                            "CreationTime": datetime(2024, 1, 15, 10, 30, 0),
                            "Tags": [],
                        },
                        {
                            "StackName": "ZAEL-in-progress",
                            "StackStatus": "UPDATE_IN_PROGRESS",
                            "CreationTime": datetime(2024, 1, 15, 10, 30, 0),
                            "Tags": [],
                        },
                        {
                            "StackName": "ZAEL-failed",
                            "StackStatus": "CREATE_FAILED",
                            "CreationTime": datetime(2024, 1, 15, 10, 30, 0),
                            "Tags": [],
                        },
                    ],
                }
            )
            mock_get_client.return_value = mock_client

            async with InfrastructureDiscovery(region="us-east-1") as discovery:
                limiters = await discovery.list_limiters()

            assert len(limiters) == 3

            # Find by user_name
            limiter_map = {lim.user_name: lim for lim in limiters}

            # Check statuses and properties
            assert limiter_map["healthy"].is_healthy is True
            assert limiter_map["healthy"].is_in_progress is False
            assert limiter_map["healthy"].is_failed is False

            assert limiter_map["in-progress"].is_healthy is False
            assert limiter_map["in-progress"].is_in_progress is True
            assert limiter_map["in-progress"].is_failed is False

            assert limiter_map["failed"].is_healthy is False
            assert limiter_map["failed"].is_in_progress is False
            assert limiter_map["failed"].is_failed is True

    @pytest.mark.asyncio
    async def test_list_limiters_sorted_by_user_name(self):
        """list_limiters returns results sorted by user_name."""
        with patch.object(
            InfrastructureDiscovery, "_get_client", new_callable=AsyncMock
        ) as mock_get_client:
            mock_client = MagicMock()
            mock_client.describe_stacks = AsyncMock(
                return_value={
                    "Stacks": [
                        {
                            "StackName": "ZAEL-zebra",
                            "StackStatus": "CREATE_COMPLETE",
                            "CreationTime": datetime(2024, 1, 15, 10, 30, 0),
                            "Tags": [],
                        },
                        {
                            "StackName": "ZAEL-apple",
                            "StackStatus": "CREATE_COMPLETE",
                            "CreationTime": datetime(2024, 1, 15, 10, 30, 0),
                            "Tags": [],
                        },
                        {
                            "StackName": "ZAEL-banana",
                            "StackStatus": "CREATE_COMPLETE",
                            "CreationTime": datetime(2024, 1, 15, 10, 30, 0),
                            "Tags": [],
                        },
                    ],
                }
            )
            mock_get_client.return_value = mock_client

            async with InfrastructureDiscovery(region="us-east-1") as discovery:
                limiters = await discovery.list_limiters()

            user_names = [lim.user_name for lim in limiters]
            assert user_names == ["apple", "banana", "zebra"]

    @pytest.mark.asyncio
    async def test_list_limiters_pagination(self):
        """list_limiters handles pagination correctly."""
        with patch.object(
            InfrastructureDiscovery, "_get_client", new_callable=AsyncMock
        ) as mock_get_client:
            mock_client = MagicMock()
            # describe_stacks with pagination
            mock_client.describe_stacks = AsyncMock(
                side_effect=[
                    {
                        "Stacks": [
                            {
                                "StackName": "ZAEL-first",
                                "StackStatus": "CREATE_COMPLETE",
                                "CreationTime": datetime(2024, 1, 15, 10, 30, 0),
                                "Tags": [],
                            },
                        ],
                        "NextToken": "page2token",
                    },
                    {
                        "Stacks": [
                            {
                                "StackName": "ZAEL-second",
                                "StackStatus": "CREATE_COMPLETE",
                                "CreationTime": datetime(2024, 1, 15, 10, 30, 0),
                                "Tags": [],
                            },
                        ],
                    },
                ]
            )
            mock_get_client.return_value = mock_client

            async with InfrastructureDiscovery(region="us-east-1") as discovery:
                limiters = await discovery.list_limiters()

            assert len(limiters) == 2
            user_names = {lim.user_name for lim in limiters}
            assert "first" in user_names
            assert "second" in user_names

    @pytest.mark.asyncio
    async def test_list_limiters_includes_region(self):
        """list_limiters includes region in LimiterInfo."""
        with patch.object(
            InfrastructureDiscovery, "_get_client", new_callable=AsyncMock
        ) as mock_get_client:
            mock_client = MagicMock()
            mock_client.describe_stacks = AsyncMock(
                return_value={
                    "Stacks": [
                        {
                            "StackName": "ZAEL-my-app",
                            "StackStatus": "CREATE_COMPLETE",
                            "CreationTime": datetime(2024, 1, 15, 10, 30, 0),
                            "Tags": [],
                        },
                    ],
                }
            )
            mock_get_client.return_value = mock_client

            async with InfrastructureDiscovery(region="eu-west-1") as discovery:
                limiters = await discovery.list_limiters()

            assert len(limiters) == 1
            assert limiters[0].region == "eu-west-1"

    @pytest.mark.asyncio
    async def test_list_limiters_default_region(self):
        """list_limiters uses 'default' for region display when not specified."""
        with patch.object(
            InfrastructureDiscovery, "_get_client", new_callable=AsyncMock
        ) as mock_get_client:
            mock_client = MagicMock()
            mock_client.describe_stacks = AsyncMock(
                return_value={
                    "Stacks": [
                        {
                            "StackName": "ZAEL-my-app",
                            "StackStatus": "CREATE_COMPLETE",
                            "CreationTime": datetime(2024, 1, 15, 10, 30, 0),
                            "Tags": [],
                        },
                    ],
                }
            )
            mock_get_client.return_value = mock_client

            async with InfrastructureDiscovery(region=None) as discovery:
                limiters = await discovery.list_limiters()

            assert len(limiters) == 1
            assert limiters[0].region == "default"

    @pytest.mark.asyncio
    async def test_context_manager_cleanup(self):
        """Context manager properly cleans up resources."""
        with patch.object(
            InfrastructureDiscovery, "_get_client", new_callable=AsyncMock
        ) as mock_get_client:
            mock_client = MagicMock()
            mock_client.describe_stacks = AsyncMock(return_value={"Stacks": []})
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_get_client.return_value = mock_client

            discovery = InfrastructureDiscovery(region="us-east-1")
            async with discovery:
                await discovery.list_limiters()

            # Verify close was called
            assert discovery._client is None
            assert discovery._session is None


class TestRateLimiterListDeployed:
    """Tests for RateLimiter.list_deployed() class method."""

    @pytest.mark.asyncio
    async def test_list_deployed_returns_limiter_info_list(self):
        """list_deployed returns a list of LimiterInfo objects."""
        mock_limiters = [
            LimiterInfo(
                stack_name="app1",
                user_name="app1",
                region="us-east-1",
                stack_status="CREATE_COMPLETE",
                creation_time="2024-01-15T10:30:00Z",
            ),
            LimiterInfo(
                stack_name="app2",
                user_name="app2",
                region="us-east-1",
                stack_status="UPDATE_COMPLETE",
                creation_time="2024-01-14T09:00:00Z",
            ),
        ]

        with patch("zae_limiter.infra.discovery.InfrastructureDiscovery") as mock_discovery_class:
            mock_discovery = MagicMock()
            mock_discovery.list_limiters = AsyncMock(return_value=mock_limiters)
            mock_discovery.__aenter__ = AsyncMock(return_value=mock_discovery)
            mock_discovery.__aexit__ = AsyncMock(return_value=False)
            mock_discovery_class.return_value = mock_discovery

            result = await RateLimiter.list_deployed(region="us-east-1")

            assert result == mock_limiters
            mock_discovery_class.assert_called_once_with(region="us-east-1", endpoint_url=None)

    @pytest.mark.asyncio
    async def test_list_deployed_passes_endpoint_url(self):
        """list_deployed passes endpoint_url to InfrastructureDiscovery."""
        with patch("zae_limiter.infra.discovery.InfrastructureDiscovery") as mock_discovery_class:
            mock_discovery = MagicMock()
            mock_discovery.list_limiters = AsyncMock(return_value=[])
            mock_discovery.__aenter__ = AsyncMock(return_value=mock_discovery)
            mock_discovery.__aexit__ = AsyncMock(return_value=False)
            mock_discovery_class.return_value = mock_discovery

            await RateLimiter.list_deployed(
                region="us-east-1",
                endpoint_url="http://localhost:4566",
            )

            mock_discovery_class.assert_called_once_with(
                region="us-east-1", endpoint_url="http://localhost:4566"
            )

    @pytest.mark.asyncio
    async def test_list_deployed_empty_result(self):
        """list_deployed returns empty list when no stacks exist."""
        with patch("zae_limiter.infra.discovery.InfrastructureDiscovery") as mock_discovery_class:
            mock_discovery = MagicMock()
            mock_discovery.list_limiters = AsyncMock(return_value=[])
            mock_discovery.__aenter__ = AsyncMock(return_value=mock_discovery)
            mock_discovery.__aexit__ = AsyncMock(return_value=False)
            mock_discovery_class.return_value = mock_discovery

            result = await RateLimiter.list_deployed(region="us-east-1")

            assert result == []

    @pytest.mark.asyncio
    async def test_list_deployed_propagates_client_error(self):
        """list_deployed propagates ClientError from CloudFormation."""
        # Patch at the discovery module level to catch the fresh import
        with patch.object(
            InfrastructureDiscovery, "_get_client", new_callable=AsyncMock
        ) as mock_get_client:
            mock_client = MagicMock()
            mock_client.describe_stacks = AsyncMock(
                side_effect=ClientError(
                    {"Error": {"Code": "AccessDenied", "Message": "Not authorized"}},
                    "DescribeStacks",
                )
            )
            mock_get_client.return_value = mock_client

            with pytest.raises(ClientError) as exc_info:
                await RateLimiter.list_deployed(region="us-east-1")

            assert "AccessDenied" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_list_deployed_is_class_method(self):
        """list_deployed is a class method, not an instance method."""
        # Verify it can be called on the class without an instance
        assert hasattr(RateLimiter, "list_deployed")
        assert callable(RateLimiter.list_deployed)

        # Verify it's a classmethod (or staticmethod - it's implemented as classmethod)
        # We can check by seeing if we can call it without self
        with patch("zae_limiter.infra.discovery.InfrastructureDiscovery") as mock_discovery_class:
            mock_discovery = MagicMock()
            mock_discovery.list_limiters = AsyncMock(return_value=[])
            mock_discovery.__aenter__ = AsyncMock(return_value=mock_discovery)
            mock_discovery.__aexit__ = AsyncMock(return_value=False)
            mock_discovery_class.return_value = mock_discovery

            # Should work without creating an instance
            result = await RateLimiter.list_deployed(region="us-east-1")
            assert isinstance(result, list)

    @pytest.mark.asyncio
    async def test_describe_stacks_excludes_delete_complete(self):
        """describe_stacks discovery excludes DELETE_COMPLETE stacks."""
        with patch.object(
            InfrastructureDiscovery, "_get_client", new_callable=AsyncMock
        ) as mock_get_client:
            mock_client = MagicMock()
            mock_client.describe_stacks = AsyncMock(
                return_value={
                    "Stacks": [
                        {
                            "StackName": "ZAEL-active-app",
                            "StackStatus": "CREATE_COMPLETE",
                            "CreationTime": datetime(2024, 1, 15, 10, 30, 0),
                            "Tags": [],
                        },
                        {
                            "StackName": "ZAEL-deleted-app",
                            "StackStatus": "DELETE_COMPLETE",
                            "CreationTime": datetime(2024, 1, 14, 9, 0, 0),
                            "Tags": [],
                        },
                    ],
                }
            )
            mock_get_client.return_value = mock_client

            async with InfrastructureDiscovery(region="us-east-1") as discovery:
                limiters = await discovery.list_limiters()

            # Should only return the active stack, not the deleted one
            assert len(limiters) == 1
            assert limiters[0].stack_name == "ZAEL-active-app"

    @pytest.mark.asyncio
    async def test_discovery_close_with_client_exception(self):
        """close() handles exceptions during client cleanup gracefully."""
        with patch.object(
            InfrastructureDiscovery, "_get_client", new_callable=AsyncMock
        ) as mock_get_client:
            mock_client = MagicMock()
            mock_client.describe_stacks = AsyncMock(return_value={"Stacks": []})
            # Simulate exception during cleanup
            mock_client.__aexit__ = AsyncMock(side_effect=Exception("Cleanup failed"))
            mock_get_client.return_value = mock_client

            discovery = InfrastructureDiscovery(region="us-east-1")
            async with discovery:
                # Force client creation
                await discovery.list_limiters()

            # Should have cleaned up despite exception
            assert discovery._client is None
            assert discovery._session is None

    @pytest.mark.asyncio
    async def test_discovery_close_without_client(self):
        """close() handles case when no client was ever created."""
        discovery = InfrastructureDiscovery(region="us-east-1")
        # close() should not raise when no client exists
        await discovery.close()
        assert discovery._client is None
        assert discovery._session is None

    @pytest.mark.asyncio
    async def test_get_client_caches_client(self):
        """_get_client caches the client for subsequent calls."""
        with patch("zae_limiter.infra.discovery.get_session") as mock_get_session:
            mock_session = MagicMock()
            mock_client = MagicMock()
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_session.create_client.return_value = mock_client
            mock_get_session.return_value = mock_session

            discovery = InfrastructureDiscovery(region="us-east-1")

            # First call creates client
            client1 = await discovery._get_client()
            # Second call should return cached client
            client2 = await discovery._get_client()

            assert client1 is client2
            # Session should only be created once
            mock_get_session.assert_called_once()

            # Clean up
            await discovery.close()

    @pytest.mark.asyncio
    async def test_get_client_passes_region_and_endpoint(self):
        """_get_client passes region and endpoint_url to boto3."""
        with patch("zae_limiter.infra.discovery.get_session") as mock_get_session:
            mock_session = MagicMock()
            mock_client = MagicMock()
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_session.create_client.return_value = mock_client
            mock_get_session.return_value = mock_session

            discovery = InfrastructureDiscovery(
                region="eu-west-1", endpoint_url="http://localhost:4566"
            )

            await discovery._get_client()

            # Check session.create_client was called with correct kwargs
            mock_session.create_client.assert_called_once_with(
                "cloudformation",
                region_name="eu-west-1",
                endpoint_url="http://localhost:4566",
            )

            await discovery.close()

    @pytest.mark.asyncio
    async def test_get_client_without_region_or_endpoint(self):
        """_get_client works without region or endpoint_url."""
        with patch("zae_limiter.infra.discovery.get_session") as mock_get_session:
            mock_session = MagicMock()
            mock_client = MagicMock()
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_session.create_client.return_value = mock_client
            mock_get_session.return_value = mock_session

            discovery = InfrastructureDiscovery()

            await discovery._get_client()

            # Should be called with just "cloudformation" and no kwargs
            mock_session.create_client.assert_called_once_with("cloudformation")

            await discovery.close()


class TestRateLimiterRepositoryParameter:
    """Tests for the new repository parameter in RateLimiter constructor."""

    @pytest.mark.asyncio
    async def test_repository_parameter_accepted(self, mock_dynamodb):
        """Test RateLimiter accepts repository parameter."""
        from zae_limiter import Repository

        repo = Repository(
            name="my-repo-app",
            region="us-east-1",
        )
        limiter = RateLimiter(repository=repo)

        assert limiter._repository is repo
        assert limiter._repository.stack_name == "my-repo-app"
        await limiter.close()

    @pytest.mark.asyncio
    async def test_repository_parameter_conflict_with_name_raises(self, mock_dynamodb):
        """Test ValueError when both repository and name are provided."""
        from zae_limiter import Repository

        repo = Repository(name="my-app", region="us-east-1", _skip_deprecation_warning=True)

        with pytest.raises(ValueError) as exc_info:
            RateLimiter(repository=repo, name="other-app")

        assert "Cannot specify both 'repository'" in str(exc_info.value)
        await repo.close()

    @pytest.mark.asyncio
    async def test_repository_parameter_conflict_with_region_raises(self, mock_dynamodb):
        """Test ValueError when both repository and region are provided."""
        from zae_limiter import Repository

        repo = Repository(name="my-app", region="us-east-1", _skip_deprecation_warning=True)

        with pytest.raises(ValueError) as exc_info:
            RateLimiter(repository=repo, region="eu-west-1")

        assert "Cannot specify both 'repository'" in str(exc_info.value)
        await repo.close()

    @pytest.mark.asyncio
    async def test_repository_parameter_conflict_with_endpoint_url_raises(self, mock_dynamodb):
        """Test ValueError when both repository and endpoint_url are provided."""
        from zae_limiter import Repository

        repo = Repository(name="my-app", region="us-east-1", _skip_deprecation_warning=True)

        with pytest.raises(ValueError) as exc_info:
            RateLimiter(repository=repo, endpoint_url="http://localhost:4566")

        assert "Cannot specify both 'repository'" in str(exc_info.value)
        await repo.close()

    @pytest.mark.asyncio
    async def test_repository_parameter_conflict_with_stack_options_raises(self, mock_dynamodb):
        """Test ValueError when both repository and stack_options are provided."""
        from zae_limiter import Repository, StackOptions

        repo = Repository(name="my-app", region="us-east-1", _skip_deprecation_warning=True)

        with pytest.raises(ValueError) as exc_info:
            RateLimiter(repository=repo, stack_options=StackOptions())

        assert "Cannot specify both 'repository'" in str(exc_info.value)
        await repo.close()

    @pytest.mark.asyncio
    async def test_default_limiter_creates_repository_with_deprecation(self, mock_dynamodb):
        """Test RateLimiter() with no args creates default repository but warns."""
        import warnings

        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            limiter = RateLimiter()
            deprecation_warnings = [x for x in w if issubclass(x.category, DeprecationWarning)]
            assert len(deprecation_warnings) >= 1
            limiter_warnings = [
                x for x in deprecation_warnings if "without a repository" in str(x.message).lower()
            ]
            assert len(limiter_warnings) == 1

        assert limiter._repository.stack_name == "limiter"
        assert limiter._repository is not None
        await limiter.close()


class TestDeprecatedConstructorParams:
    """Tests for individual deprecated constructor parameter warnings."""

    async def test_on_unavailable_param_warns(self, mock_dynamodb):
        """Passing on_unavailable to constructor emits DeprecationWarning."""
        from zae_limiter.limiter import OnUnavailable
        from zae_limiter.repository import Repository

        with pytest.warns(DeprecationWarning, match="on_unavailable"):
            limiter = RateLimiter(name="test", on_unavailable=OnUnavailable.ALLOW)
        repo = limiter._repository
        assert isinstance(repo, Repository)
        assert repo._on_unavailable_cache == "allow"
        await limiter.close()

    async def test_auto_update_param_warns(self, mock_dynamodb):
        """Passing auto_update to constructor emits DeprecationWarning."""
        with pytest.warns(DeprecationWarning, match="auto_update"):
            limiter = RateLimiter(name="test", auto_update=True)
        await limiter.close()

    async def test_name_property_warns(self, mock_dynamodb):
        """Accessing RateLimiter.name emits DeprecationWarning."""
        limiter = RateLimiter(name="test")
        with pytest.warns(DeprecationWarning, match=r"RateLimiter\.name is deprecated"):
            name = limiter.name
        assert name == "test"
        await limiter.close()

    async def test_speculative_writes_does_not_warn(self, mock_dynamodb):
        """Passing speculative_writes does NOT emit DeprecationWarning."""
        import warnings

        from zae_limiter import Repository

        repo = Repository(name="test", region="us-east-1", _skip_deprecation_warning=True)
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            limiter = RateLimiter(repository=repo, speculative_writes=False)
            deprecation_warnings = [x for x in w if issubclass(x.category, DeprecationWarning)]
            assert len(deprecation_warnings) == 0
        assert limiter._speculative_writes is False
        await limiter.close()

    async def test_stack_name_property_warns(self, mock_dynamodb):
        """Accessing RateLimiter.stack_name emits DeprecationWarning."""
        limiter = RateLimiter(name="test")
        with pytest.warns(DeprecationWarning, match="stack_name"):
            name = limiter.stack_name
        assert name == "test"
        await limiter.close()

    async def test_table_name_property_warns(self, mock_dynamodb):
        """Accessing RateLimiter.table_name emits DeprecationWarning."""
        limiter = RateLimiter(name="test")
        with pytest.warns(DeprecationWarning, match="table_name"):
            name = limiter.table_name
        assert name == "test"
        await limiter.close()


class TestRepositoryProtocolCompliance:
    """Tests that Repository implements RepositoryProtocol."""

    def test_repository_is_instance_of_protocol(self):
        """Test that Repository passes isinstance check for RepositoryProtocol."""
        from zae_limiter import Repository, RepositoryProtocol

        repo = Repository(name="test", region="us-east-1", _skip_deprecation_warning=True)
        assert isinstance(repo, RepositoryProtocol)

    def test_repository_protocol_is_runtime_checkable(self):
        """Test that RepositoryProtocol is runtime checkable."""
        from zae_limiter import RepositoryProtocol

        # Should have __subclasshook__ from @runtime_checkable
        assert hasattr(RepositoryProtocol, "__subclasshook__")

    def test_repository_has_capabilities_property(self):
        """Test that Repository exposes capabilities."""
        from zae_limiter import BackendCapabilities, Repository

        repo = Repository(name="test", region="us-east-1", _skip_deprecation_warning=True)
        caps = repo.capabilities

        assert isinstance(caps, BackendCapabilities)
        assert caps.supports_audit_logging is True
        assert caps.supports_usage_snapshots is True
        assert caps.supports_infrastructure_management is True
        assert caps.supports_change_streams is True


class TestLazyImports:
    """Tests for lazy imports in __init__.py."""

    def test_repository_lazy_import(self):
        """Test Repository can be imported from zae_limiter."""
        from zae_limiter import Repository

        assert Repository is not None
        assert Repository.__name__ == "Repository"

    def test_repository_protocol_lazy_import(self):
        """Test RepositoryProtocol can be imported from zae_limiter."""
        from zae_limiter import RepositoryProtocol

        assert RepositoryProtocol is not None
        assert RepositoryProtocol.__name__ == "RepositoryProtocol"

    def test_stack_manager_lazy_import(self):
        """Test StackManager can be imported from zae_limiter."""
        from zae_limiter import StackManager

        assert StackManager is not None
        assert StackManager.__name__ == "StackManager"

    def test_invalid_attribute_raises(self):
        """Test accessing invalid attribute raises AttributeError."""
        import zae_limiter

        with pytest.raises(AttributeError) as exc_info:
            _ = zae_limiter.NonExistentClass

        assert "has no attribute 'NonExistentClass'" in str(exc_info.value)


class TestRateLimiterConfigCache:
    """Tests for config cache management via Repository (ADR-122)."""

    @pytest.mark.asyncio
    async def test_get_cache_stats_returns_cache_stats(self, mock_dynamodb):
        """Test Repository.get_cache_stats() returns CacheStats object."""
        limiter = RateLimiter()

        stats = limiter._repository.get_cache_stats()

        assert isinstance(stats, CacheStats)
        assert stats.hits == 0
        assert stats.misses == 0
        assert stats.size == 0
        assert stats.ttl_seconds == 60  # Default TTL
        await limiter.close()

    @pytest.mark.asyncio
    async def test_get_cache_stats_with_custom_ttl(self, mock_dynamodb):
        """Test Repository.get_cache_stats() reflects custom TTL."""
        from zae_limiter import Repository

        repo = Repository(
            name="test-rate-limits",
            region="us-east-1",
            config_cache_ttl=120,
            _skip_deprecation_warning=True,
        )
        limiter = RateLimiter(repository=repo)

        stats = limiter._repository.get_cache_stats()

        assert stats.ttl_seconds == 120
        await limiter.close()

    @pytest.mark.asyncio
    async def test_invalidate_config_cache(self, mock_dynamodb):
        """Test Repository.invalidate_config_cache() clears cache entries."""
        from zae_limiter.config_cache import CacheEntry

        limiter = RateLimiter()

        # Manually populate the cache to verify invalidation
        entry = CacheEntry(value=[], expires_at=9999999999.0)
        limiter._repository._config_cache._resource_defaults["gpt-4"] = entry

        assert limiter._repository.get_cache_stats().size == 1

        await limiter._repository.invalidate_config_cache()

        assert limiter._repository.get_cache_stats().size == 0
        await limiter.close()

    @pytest.mark.asyncio
    async def test_resolve_on_unavailable_uses_cache(self, limiter):
        """resolve_on_unavailable() goes through config cache, not direct GetItem (#333)."""
        from zae_limiter import OnUnavailable

        # Set system defaults with on_unavailable
        await limiter.set_system_defaults(
            [Limit.per_minute("rpm", 100)],
            on_unavailable=OnUnavailable.ALLOW,
        )

        # First call: cache miss
        result = await limiter._repository.resolve_on_unavailable()
        assert result == "allow"

        stats_after_first = limiter._repository.get_cache_stats()
        assert stats_after_first.misses == 1

        # Second call: cache hit (no additional DynamoDB read)
        result = await limiter._repository.resolve_on_unavailable()
        assert result == "allow"

        stats_after_second = limiter._repository.get_cache_stats()
        assert stats_after_second.hits == 1
        assert stats_after_second.misses == 1  # No new misses


class TestResolveLinitsSequentialFallback:
    """Tests for Repository._resolve_limits_sequential() (ADR-122)."""

    @pytest.mark.asyncio
    async def test_sequential_entity_level(self, limiter):
        """Sequential fallback returns entity-level config."""
        await limiter.set_system_defaults([Limit.per_minute("rpm", 100)])
        await limiter.set_limits("user-seq", [Limit.per_minute("rpm", 500)], resource="api")

        repo = limiter._repository
        limits, on_unavailable, source = await repo._resolve_limits_sequential("user-seq", "api")

        assert source == "entity"
        assert limits is not None
        assert limits[0].capacity == 500
        assert on_unavailable is None

    @pytest.mark.asyncio
    async def test_sequential_entity_default_level(self, limiter):
        """Sequential fallback returns entity _default_ config."""
        await limiter.set_system_defaults([Limit.per_minute("rpm", 100)])
        await limiter.set_limits("user-def", [Limit.per_minute("rpm", 300)], resource="_default_")

        repo = limiter._repository
        limits, _, source = await repo._resolve_limits_sequential("user-def", "api")

        assert source == "entity_default"
        assert limits is not None
        assert limits[0].capacity == 300

    @pytest.mark.asyncio
    async def test_sequential_resource_level(self, limiter):
        """Sequential fallback returns resource-level config."""
        await limiter.set_resource_defaults("api", [Limit.per_minute("rpm", 200)])

        repo = limiter._repository
        limits, _, source = await repo._resolve_limits_sequential("user-res", "api")

        assert source == "resource"
        assert limits is not None
        assert limits[0].capacity == 200

    @pytest.mark.asyncio
    async def test_sequential_system_level(self, limiter):
        """Sequential fallback returns system-level config."""
        from zae_limiter import OnUnavailable

        await limiter.set_system_defaults(
            [Limit.per_minute("rpm", 100)],
            on_unavailable=OnUnavailable.ALLOW,
        )

        repo = limiter._repository
        limits, on_unavailable, source = await repo._resolve_limits_sequential("user-sys", "api")

        assert source == "system"
        assert limits is not None
        assert limits[0].capacity == 100
        assert on_unavailable == "allow"

    @pytest.mark.asyncio
    async def test_sequential_no_config(self, limiter):
        """Sequential fallback returns None when no config exists."""
        repo = limiter._repository
        limits, on_unavailable, source = await repo._resolve_limits_sequential("user-none", "api")

        assert limits is None
        assert source is None


class TestListEntitiesWithCustomLimits:
    """Tests for list_entities_with_custom_limits method."""

    @pytest.mark.asyncio
    async def test_list_entities_with_custom_limits(self, limiter):
        """list_entities_with_custom_limits returns entities with custom configs."""
        # Set up limits for test entities
        await limiter.set_limits("user-1", [Limit.per_minute("rpm", 100)], resource="gpt-4")
        await limiter.set_limits("user-2", [Limit.per_minute("rpm", 200)], resource="gpt-4")

        # Query
        entities, cursor = await limiter.list_entities_with_custom_limits("gpt-4")

        assert set(entities) == {"user-1", "user-2"}
        assert cursor is None  # No more results

    @pytest.mark.asyncio
    async def test_list_entities_with_custom_limits_filters_by_resource(self, limiter):
        """list_entities_with_custom_limits only returns entities for specified resource."""
        await limiter.set_limits("user-1", [Limit.per_minute("rpm", 100)], resource="gpt-4")
        await limiter.set_limits("user-2", [Limit.per_minute("rpm", 200)], resource="claude-3")

        # Query gpt-4
        entities, _ = await limiter.list_entities_with_custom_limits("gpt-4")
        assert set(entities) == {"user-1"}

        # Query claude-3
        entities, _ = await limiter.list_entities_with_custom_limits("claude-3")
        assert set(entities) == {"user-2"}

    @pytest.mark.asyncio
    async def test_list_entities_with_custom_limits_empty_result(self, limiter):
        """Returns empty list when no entities have custom limits for resource."""
        entities, cursor = await limiter.list_entities_with_custom_limits("nonexistent")
        assert entities == []
        assert cursor is None


class TestConfigSourceTracking:
    """Tests for config source tracking (Issue #271: Refill-based TTL).

    _resolve_limits() should return (limits, config_source) tuple where
    config_source indicates which level the limits came from:
    - 'entity': Entity-level config
    - 'resource': Resource-level defaults
    - 'system': System-level defaults
    - 'override': Override parameter provided
    """

    async def test_resolve_limits_returns_entity_source_when_entity_config_exists(self, limiter):
        """_resolve_limits returns ('entity', limits) when entity has custom config."""
        # Set entity-level limits
        await limiter.set_limits("user-1", [Limit.per_minute("rpm", 100)], resource="gpt-4")

        limits, source = await limiter._resolve_limits("user-1", "gpt-4", None)

        assert source == "entity"
        assert len(limits) == 1
        assert limits[0].name == "rpm"

    async def test_resolve_limits_returns_resource_source_when_no_entity_config(self, limiter):
        """_resolve_limits returns ('resource', limits) when using resource defaults."""
        # Set resource-level limits only (no entity-level)
        await limiter.set_resource_defaults("gpt-4", [Limit.per_minute("rpm", 50)])

        limits, source = await limiter._resolve_limits("user-1", "gpt-4", None)

        assert source == "resource"
        assert len(limits) == 1
        assert limits[0].capacity == 50

    async def test_resolve_limits_returns_system_source_when_no_resource_config(self, limiter):
        """_resolve_limits returns ('system', limits) when using system defaults."""
        # Set system-level limits only
        await limiter.set_system_defaults([Limit.per_minute("rpm", 10)])

        limits, source = await limiter._resolve_limits("user-1", "gpt-4", None)

        assert source == "system"
        assert len(limits) == 1
        assert limits[0].capacity == 10

    async def test_resolve_limits_returns_override_source_when_parameter_provided(self, limiter):
        """_resolve_limits returns ('override', limits) when using parameter override."""
        # No stored limits at any level, but provide override parameter
        override_limits = [Limit.per_minute("rpm", 200)]

        limits, source = await limiter._resolve_limits("user-1", "gpt-4", override_limits)

        assert source == "override"
        assert len(limits) == 1
        assert limits[0].capacity == 200

    async def test_resolve_limits_entity_takes_precedence_over_resource(self, limiter):
        """Entity-level config takes precedence over resource-level defaults."""
        # Set both levels
        await limiter.set_resource_defaults("gpt-4", [Limit.per_minute("rpm", 50)])
        await limiter.set_limits("user-1", [Limit.per_minute("rpm", 100)], resource="gpt-4")

        limits, source = await limiter._resolve_limits("user-1", "gpt-4", None)

        assert source == "entity"
        assert limits[0].capacity == 100

    async def test_resolve_limits_resource_takes_precedence_over_system(self, limiter):
        """Resource-level defaults take precedence over system-level defaults."""
        # Set both levels
        await limiter.set_system_defaults([Limit.per_minute("rpm", 10)])
        await limiter.set_resource_defaults("gpt-4", [Limit.per_minute("rpm", 50)])

        limits, source = await limiter._resolve_limits("user-1", "gpt-4", None)

        assert source == "resource"
        assert limits[0].capacity == 50


class TestBatchedConfigResolutionFallback:
    """Tests for batched config resolution exception fallback (Issue #298)."""

    @pytest.mark.asyncio
    async def test_resolve_limits_falls_back_on_batch_exception(self, limiter):
        """When batch_get_configs raises, _resolve_limits falls back to sequential."""
        from unittest.mock import AsyncMock, patch

        # Set system limits so sequential fallback succeeds
        await limiter.set_system_defaults([Limit.per_minute("rpm", 1000)])

        # Make batch_get_configs raise an exception
        with patch.object(
            limiter._repository,
            "batch_get_configs",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ):
            limits, source = await limiter._resolve_limits("user-1", "gpt-4", None)

        assert source == "system"
        assert len(limits) == 1
        assert limits[0].capacity == 1000


class TestBucketTTLConfiguration:
    """Tests for bucket_ttl_refill_multiplier on Repository (Issue #271)."""

    async def test_bucket_ttl_multiplier_default_is_seven(self, mock_dynamodb):
        """Default bucket_ttl_refill_multiplier on Repository is 7."""
        limiter = RateLimiter(name="test")
        assert limiter._repository._bucket_ttl_refill_multiplier == 7
        await limiter.close()

    async def test_bucket_ttl_multiplier_deprecated_param_warns(self, mock_dynamodb):
        """Passing bucket_ttl_refill_multiplier to constructor emits DeprecationWarning."""
        with pytest.warns(DeprecationWarning, match="bucket_ttl_refill_multiplier"):
            limiter = RateLimiter(name="test", bucket_ttl_refill_multiplier=14)
        await limiter.close()

    async def test_bucket_ttl_multiplier_zero_disables(self, limiter):
        """Setting bucket_ttl_refill_multiplier=0 on Repository disables TTL."""
        limiter._repository._bucket_ttl_refill_multiplier = 0
        assert limiter._repository._bucket_ttl_refill_multiplier == 0


class TestLeaseEntryConfigTracking:
    """Tests for LeaseEntry config source tracking (Issue #271)."""

    def test_lease_entry_has_custom_config_field(self):
        """LeaseEntry has _has_custom_config field."""
        from zae_limiter.lease import LeaseEntry
        from zae_limiter.models import BucketState

        state = BucketState(
            entity_id="test",
            resource="api",
            limit_name="rpm",
            tokens_milli=1000,
            capacity_milli=1000,
            refill_amount_milli=1000,
            refill_period_ms=60000,
            last_refill_ms=0,
        )

        # Default should be False
        entry = LeaseEntry(
            entity_id="test",
            resource="api",
            limit=Limit.per_minute("rpm", 100),
            state=state,
        )
        assert entry._has_custom_config is False

        # Should be settable
        entry_with_custom = LeaseEntry(
            entity_id="test",
            resource="api",
            limit=Limit.per_minute("rpm", 100),
            state=state,
            _has_custom_config=True,
        )
        assert entry_with_custom._has_custom_config is True


class TestLeaseConfigPropagation:
    """Tests for Lease config source propagation (Issue #271)."""

    def test_lease_reads_ttl_multiplier_from_repository(self):
        """Lease reads bucket_ttl_refill_multiplier from repository."""
        from unittest.mock import MagicMock

        from zae_limiter.lease import Lease

        repo = MagicMock()
        repo._bucket_ttl_refill_multiplier = 7
        lease = Lease(repository=repo)
        assert lease.repository._bucket_ttl_refill_multiplier == 7

        repo_custom = MagicMock()
        repo_custom._bucket_ttl_refill_multiplier = 14
        lease_custom = Lease(repository=repo_custom)
        assert lease_custom.repository._bucket_ttl_refill_multiplier == 14


class TestLeaseCommitTTL:
    """Tests for TTL behavior in Lease._commit() (Issue #271)."""

    async def test_commit_sets_ttl_for_default_config(self, limiter):
        """Lease._commit() sets TTL when using system/resource defaults."""
        # Set system defaults (not entity-level config)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 100)])

        # Acquire should set TTL (config source is 'system', not 'entity')
        async with limiter.acquire(
            entity_id="user-1",
            resource="api",
            consume={"rpm": 1},
        ):
            pass

        # Verify bucket has TTL set
        buckets = await limiter._repository.get_buckets("user-1", "api")
        # TTL should be present (non-None)
        # The bucket TTL attribute should be set
        bucket = next((b for b in buckets if b.limit_name == "rpm"), None)
        assert bucket is not None
        # We need to check the raw item has ttl - let's query directly
        from zae_limiter.schema import pk_bucket, sk_state

        item = await limiter._repository._get_item(
            pk_bucket(limiter._repository.namespace_id, "user-1", "api", 0), sk_state()
        )
        assert item is not None
        assert "ttl" in item

    async def test_get_item_returns_none_for_missing_bucket(self, limiter):
        """_get_item returns None when bucket doesn't exist."""
        from zae_limiter.schema import pk_bucket, sk_state

        # Query for a bucket that doesn't exist
        pk = pk_bucket(limiter._repository.namespace_id, "nonexistent-user", "api", 0)
        item = await limiter._repository._get_item(pk, sk_state())
        assert item is None

    async def test_commit_removes_ttl_for_entity_config(self, limiter):
        """Lease._commit() removes TTL when entity has custom limits."""
        # First set system defaults and create a bucket with TTL
        await limiter.set_system_defaults([Limit.per_minute("rpm", 100)])
        async with limiter.acquire(
            entity_id="user-1",
            resource="api",
            consume={"rpm": 1},
        ):
            pass

        # Now set entity-level config
        await limiter.set_limits("user-1", [Limit.per_minute("rpm", 200)], resource="api")

        # Invalidate cache to ensure entity config is read (cache has negative entry)
        await limiter._repository.invalidate_config_cache()

        # Acquire again - should remove TTL since entity now has custom config
        async with limiter.acquire(
            entity_id="user-1",
            resource="api",
            consume={"rpm": 1},
        ):
            pass

        # Verify TTL was removed
        from zae_limiter.schema import pk_bucket, sk_state

        item = await limiter._repository._get_item(
            pk_bucket(limiter._repository.namespace_id, "user-1", "api", 0), sk_state()
        )
        assert item is not None
        assert "ttl" not in item

    async def test_commit_removes_ttl_for_entity_default_config(self, limiter):
        """Lease._commit() removes TTL when limits come from the entity's `_default_` config.

        ADR-136: entity configuration is custom at *either* entity level — the
        per-resource one and the entity-wide `_default_` one — so a bucket born
        from `_default_` limits must persist indefinitely, exactly like one born
        from resource-specific entity limits. Only the resource and system levels
        make a bucket ephemeral (issue #489).
        """
        # Set entity _default_ config (applies to all resources for this entity)
        await limiter.set_limits("user-1", [Limit.per_minute("rpm", 100)])  # resource="_default_"

        # Acquire for a specific resource - should use entity _default_ config
        async with limiter.acquire(
            entity_id="user-1",
            resource="gpt-4",  # Different from _default_
            consume={"rpm": 1},
        ):
            pass

        # Verify no TTL (entity_default is the entity's own config, so custom)
        from zae_limiter.schema import pk_bucket, sk_state

        pk = pk_bucket(limiter._repository.namespace_id, "user-1", "gpt-4", 0)
        item = await limiter._repository._get_item(pk, sk_state())
        assert item is not None
        assert "ttl" not in item, "entity_default config is custom config (ADR-136): no TTL"

    async def test_commit_sets_ttl_for_resource_config(self, limiter):
        """Guard (ADR-136): resource-derived buckets still carry a TTL.

        The fix for #489 widens "custom config" to cover entity `_default_`; it
        must not widen to *everything*. Resource and system defaults do not fan
        out on change, so their buckets pick up new parameters by expiring and
        being recreated — making them custom would break that mechanism and
        stop ephemeral buckets from ever being reclaimed.
        """
        await limiter.set_resource_defaults("gpt-4", [Limit.per_minute("rpm", 100)])

        async with limiter.acquire(
            entity_id="user-1",
            resource="gpt-4",
            consume={"rpm": 1},
        ):
            pass

        from zae_limiter.schema import pk_bucket, sk_state

        pk = pk_bucket(limiter._repository.namespace_id, "user-1", "gpt-4", 0)
        item = await limiter._repository._get_item(pk, sk_state())
        assert item is not None
        assert "ttl" in item, "resource defaults are not custom config: TTL must stay"

    async def test_parent_only_path_removes_ttl_for_parent_default_config(self, limiter):
        """Parent-only slow path drops the TTL when the parent's own `_default_` config wins.

        ADR-136 / issue #489. `_try_parent_only_acquire` returns None when the
        parent bucket is missing, so this path can only ever *update* a bucket —
        a "created via the parent-only path" test is not constructible.

        The arrangement writes the `ttl` attribute onto the parent's bucket
        directly rather than getting some API to stamp it. That is the state
        under test — a bucket that predates the entity's configuration, or was
        created by a pre-ADR-136 client — and stamping it by hand keeps the
        precondition from depending on which writer happens to set TTLs today.
        Deriving it from `set_limits(..., resource="_default_")` was the
        original arrangement and it silently stopped working when #487/#488
        made that call reach real-resource buckets and clear their TTL itself,
        which would have left the final assertion passing vacuously.
        """
        from zae_limiter.schema import pk_bucket, sk_state

        await limiter.create_entity("parent-1")
        await limiter.create_entity("child-1", parent_id="parent-1", cascade=True)
        # The parent carries an entity-wide `_default_` config; the child has
        # none, so it resolves from system. Configured before any bucket
        # exists, so the fan-out has nothing to find and writes nothing.
        await limiter.set_system_defaults([Limit.per_minute("rpm", 1000)])
        await limiter.set_limits("parent-1", [Limit.per_minute("rpm", 1000)])

        # Prime both buckets
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        parent_pk = pk_bucket(limiter._repository.namespace_id, "parent-1", "gpt-4", 0)
        client = await limiter._repository._get_client()
        await client.update_item(
            TableName=limiter._repository.table_name,
            Key={"PK": {"S": parent_pk}, "SK": {"S": sk_state()}},
            UpdateExpression="SET #ttl = :ttl",
            ExpressionAttributeNames={"#ttl": "ttl"},
            ExpressionAttributeValues={":ttl": {"N": str(int(time.time()) + 3600)}},
        )
        item = await limiter._repository._get_item(parent_pk, sk_state())
        assert item is not None
        assert "ttl" in item, "precondition: the parent bucket under test carries a TTL"

        limiter._speculative_writes = True
        now_ms = int(time.time() * 1000)

        child_bucket = BucketState(
            entity_id="child-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=900_000,
            last_refill_ms=now_ms,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )
        # Parent rpm exhausted on the image, but a full refill period elapsed,
        # so would_refill_satisfy() sends us to the parent-only slow path.
        parent_bucket = BucketState(
            entity_id="parent-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=0,
            last_refill_ms=now_ms - 60_000,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )

        original_speculative = limiter._repository.speculative_consume
        call_count = 0

        async def mock_speculative(
            entity_id, resource, consume, ttl_seconds=None, shard_id=None, now_ms=None
        ):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return SpeculativeResult(
                    success=True,
                    buckets=[child_bucket],
                    cascade=True,
                    parent_id="parent-1",
                )
            if call_count == 2:
                return SpeculativeResult(success=False, old_buckets=[parent_bucket])
            return await original_speculative(
                entity_id, resource, consume, ttl_seconds, shard_id, now_ms
            )

        limiter._repository.speculative_consume = mock_speculative
        try:
            async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}) as lease:
                assert "parent-1" in {e.entity_id for e in lease.entries}
        finally:
            limiter._repository.speculative_consume = original_speculative

        item = await limiter._repository._get_item(parent_pk, sk_state())
        assert item is not None
        assert "ttl" not in item, (
            "parent limits resolved from the parent's own `_default_` config: "
            "the parent-only path must REMOVE the TTL (ADR-136)"
        )

    async def test_ttl_value_matches_formula(self, limiter):
        """TTL = now + max_refill_period × multiplier."""
        import time

        # Set system defaults with known refill period (60 seconds)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 100)])

        now_before = int(time.time())
        async with limiter.acquire(
            entity_id="user-1",
            resource="api",
            consume={"rpm": 1},
        ):
            pass
        now_after = int(time.time())

        # Get TTL from item
        from zae_limiter.schema import pk_bucket, sk_state

        item = await limiter._repository._get_item(
            pk_bucket(limiter._repository.namespace_id, "user-1", "api", 0), sk_state()
        )

        # TTL = now + (60 seconds * 7 multiplier) = now + 420
        # Allow ±1 second for timing
        expected_min = now_before + (60 * 7)
        expected_max = now_after + (60 * 7) + 1

        ttl = item["ttl"]
        assert expected_min <= ttl <= expected_max

    async def test_ttl_accounts_for_slow_refill_rate(self, limiter):
        """TTL should be based on time to fill bucket, not just refill period (Issue #296).

        For a limit with capacity=1000 and refill_rate=10/min:
        - Time to fill bucket = 1000 / (10/min) = 100 minutes = 6000 seconds
        - TTL should be >= 6000 seconds × multiplier = 42000 seconds (700 minutes)
        """
        import time

        # Create a slow-refill limit: 1000 capacity, refills 10 per minute
        slow_refill_limit = Limit(
            name="tokens",
            capacity=1000,
            refill_amount=10,
            refill_period_seconds=60,
        )
        await limiter.set_system_defaults([slow_refill_limit])

        now_before = int(time.time())
        async with limiter.acquire(
            entity_id="user-slow",
            resource="api",
            consume={"tokens": 1},
        ):
            pass

        from zae_limiter.schema import pk_bucket, sk_state

        pk = pk_bucket(limiter._repository.namespace_id, "user-slow", "api", 0)
        item = await limiter._repository._get_item(pk, sk_state())

        # Time to fill = (capacity / refill_amount) × refill_period = 100 × 60 = 6000 seconds
        # Expected TTL = time_to_fill × multiplier = 6000 × 7 = 42000 seconds
        time_to_fill = (1000 / 10) * 60  # 6000 seconds
        expected_min = now_before + int(time_to_fill * 7)

        ttl = item["ttl"]
        assert ttl >= expected_min, (
            f"TTL {ttl - now_before}s is shorter than time to fill bucket "
            f"({time_to_fill}s × 7 = {time_to_fill * 7}s)"
        )

    async def test_ttl_disabled_when_multiplier_zero(self, mock_dynamodb):
        """No TTL when bucket_ttl_refill_multiplier=0."""
        from zae_limiter import Repository

        repo = Repository(
            name="test-no-ttl",
            region="us-east-1",
        )
        repo._bucket_ttl_refill_multiplier = 0
        limiter = RateLimiter(repository=repo)
        await repo.create_table()
        async with limiter:
            await limiter.set_system_defaults([Limit.per_minute("rpm", 100)])
            async with limiter.acquire(
                entity_id="user-1",
                resource="api",
                consume={"rpm": 1},
            ):
                pass

            # Verify no TTL set
            from zae_limiter.schema import pk_bucket, sk_state

            pk = pk_bucket(limiter._repository.namespace_id, "user-1", "api", 0)
            item = await limiter._repository._get_item(pk, sk_state())
            assert item is not None
            assert "ttl" not in item

    async def test_commit_sets_ttl_after_deleting_entity_config(self, limiter):
        """Lease._commit() sets TTL when entity downgrades from custom to default limits.

        When an entity's custom limits are deleted, the next acquire() should set TTL
        on the bucket since the entity now uses default limits again.
        """
        from zae_limiter.schema import pk_bucket, sk_state

        # Set system defaults
        await limiter.set_system_defaults([Limit.per_minute("rpm", 100)])

        # Set entity-level config (custom limits)
        await limiter.set_limits("user-1", [Limit.per_minute("rpm", 200)], resource="api")

        # Acquire with custom limits - should NOT have TTL
        async with limiter.acquire(
            entity_id="user-1",
            resource="api",
            consume={"rpm": 1},
        ):
            pass

        # Verify no TTL (entity has custom config)
        item = await limiter._repository._get_item(
            pk_bucket(limiter._repository.namespace_id, "user-1", "api", 0), sk_state()
        )
        assert item is not None
        assert "ttl" not in item

        # Delete entity-level config (downgrade to defaults)
        await limiter.delete_limits("user-1", resource="api")

        # Invalidate cache to ensure deleted config is recognized
        await limiter._repository.invalidate_config_cache()

        # Acquire again - should now set TTL since entity uses defaults
        async with limiter.acquire(
            entity_id="user-1",
            resource="api",
            consume={"rpm": 1},
        ):
            pass

        # Verify TTL is now set (entity uses default config)
        item = await limiter._repository._get_item(
            pk_bucket(limiter._repository.namespace_id, "user-1", "api", 0), sk_state()
        )
        assert item is not None
        assert "ttl" in item


class TestBucketLimitSync:
    """Tests for bucket synchronization when limits are updated.

    These tests verify that bucket parameters (capacity, refill)
    are updated when entity limits change via set_limits().
    """

    async def test_bucket_updated_when_limit_increased(self, limiter):
        """Bucket capacity is synced when entity limit is increased.

        Behavior (issue #294):
        1. Create entity with rpm=100
        2. Use bucket (creates bucket with capacity=100)
        3. Update limit to rpm=200 - set_limits() syncs bucket
        4. Bucket capacity is now 200
        """
        from zae_limiter.schema import pk_bucket, sk_state

        # Step 1: Set initial limit (rpm=100)
        await limiter.set_limits("user-1", [Limit.per_minute("rpm", 100)], resource="api")

        # Step 2: Use the bucket (creates it with capacity=100)
        async with limiter.acquire(
            entity_id="user-1",
            resource="api",
            consume={"rpm": 10},
        ):
            pass

        # Verify bucket was created with capacity=100
        item = await limiter._repository._get_item(
            pk_bucket(limiter._repository.namespace_id, "user-1", "api", 0), sk_state()
        )
        assert item is not None
        assert item["b_rpm_cp"] == 100000, "Initial capacity should be 100 RPM"

        # Step 3: Update limit to rpm=200 - bucket synced immediately
        await limiter.set_limits("user-1", [Limit.per_minute("rpm", 200)], resource="api")

        # Verify bucket capacity was updated immediately (no acquire needed)
        item = await limiter._repository._get_item(
            pk_bucket(limiter._repository.namespace_id, "user-1", "api", 0), sk_state()
        )
        assert item is not None
        assert item["b_rpm_cp"] == 200000, "Bucket capacity should be synced to 200 RPM"

    async def test_bucket_updated_when_limit_decreased(self, limiter):
        """Bucket capacity is synced when entity limit is decreased.

        Behavior (issue #294):
        1. Create entity with rpm=200
        2. Use bucket (creates bucket with capacity=200)
        3. Update limit to rpm=100 - set_limits() syncs bucket
        4. Bucket capacity is now 100
        """
        from zae_limiter.schema import pk_bucket, sk_state

        # Step 1: Set initial limit (rpm=200)
        await limiter.set_limits("user-1", [Limit.per_minute("rpm", 200)], resource="api")

        # Step 2: Use the bucket (creates it with capacity=200)
        async with limiter.acquire(
            entity_id="user-1",
            resource="api",
            consume={"rpm": 10},
        ):
            pass

        # Verify bucket was created with capacity=200
        item = await limiter._repository._get_item(
            pk_bucket(limiter._repository.namespace_id, "user-1", "api", 0), sk_state()
        )
        assert item is not None
        assert item["b_rpm_cp"] == 200000, "Initial capacity should be 200 RPM"

        # Step 3: Downgrade limit to rpm=100 - bucket synced immediately
        await limiter.set_limits("user-1", [Limit.per_minute("rpm", 100)], resource="api")

        # Verify bucket capacity was updated immediately (no acquire needed)
        item = await limiter._repository._get_item(
            pk_bucket(limiter._repository.namespace_id, "user-1", "api", 0), sk_state()
        )
        assert item is not None
        assert item["b_rpm_cp"] == 100000, "Bucket capacity should be synced to 100 RPM"

    async def test_bucket_updated_with_multiple_limits(self, limiter):
        """All bucket params synced when entity has multiple limits.

        Verifies that the SET expression correctly handles multiple limits
        and all parameters (capacity, refill) are updated.
        """
        from zae_limiter.schema import pk_bucket, sk_state

        # Set initial limits: rpm=100, tpm=10000
        await limiter.set_limits(
            "user-2",
            [Limit.per_minute("rpm", 100), Limit.per_minute("tpm", 10000)],
            resource="api",
        )

        # Create buckets via acquire
        async with limiter.acquire(
            entity_id="user-2", resource="api", consume={"rpm": 1, "tpm": 10}
        ):
            pass

        # Verify initial values
        item = await limiter._repository._get_item(
            pk_bucket(limiter._repository.namespace_id, "user-2", "api", 0), sk_state()
        )
        assert item is not None
        assert item["b_rpm_cp"] == 100000
        assert item["b_tpm_cp"] == 10000000

        # Update both limits
        await limiter.set_limits(
            "user-2",
            [Limit.per_minute("rpm", 200), Limit.per_minute("tpm", 20000)],
            resource="api",
        )

        # Verify both buckets synced
        item = await limiter._repository._get_item(
            pk_bucket(limiter._repository.namespace_id, "user-2", "api", 0), sk_state()
        )
        assert item is not None
        assert item["b_rpm_cp"] == 200000, "rpm capacity should be synced"
        assert item["b_tpm_cp"] == 20000000, "tpm capacity should be synced"

    async def test_bucket_refill_params_synced_when_changed(self, limiter):
        """Bucket refill rate is synced when limit period changes.

        Verifies that all bucket parameters are updated:
        capacity, refill_amount, refill_period.
        """
        from zae_limiter.schema import pk_bucket, sk_state

        # Initial: 100 per minute
        await limiter.set_limits(
            "user-3",
            [Limit.per_minute("rpm", 100)],
            resource="api",
        )
        async with limiter.acquire(entity_id="user-3", resource="api", consume={"rpm": 1}):
            pass

        # Verify initial values (per minute: refill_period=60s)
        item = await limiter._repository._get_item(
            pk_bucket(limiter._repository.namespace_id, "user-3", "api", 0), sk_state()
        )
        assert item is not None
        assert item["b_rpm_cp"] == 100000  # capacity: 100 * 1000
        assert item["b_rpm_ra"] == 100000  # refill_amount: 100 * 1000
        assert item["b_rpm_rp"] == 60000  # refill_period: 60s * 1000

        # Update to 200 per hour
        await limiter.set_limits(
            "user-3",
            [Limit.per_hour("rpm", 200)],
            resource="api",
        )

        # Verify all params updated
        item = await limiter._repository._get_item(
            pk_bucket(limiter._repository.namespace_id, "user-3", "api", 0), sk_state()
        )
        assert item is not None
        assert item["b_rpm_cp"] == 200000, "capacity should be synced"
        assert item["b_rpm_ra"] == 200000, "refill_amount should be synced"
        assert item["b_rpm_rp"] == 3600000, "refill_period should be synced (3600s)"

    async def test_set_limits_with_empty_list_skips_bucket_sync(self, limiter):
        """set_limits() with empty limits list skips bucket sync.

        Verifies the early return path when limits=[] is passed.
        """
        # Set limits then clear them - should not raise
        await limiter.set_limits("user-4", [Limit.per_minute("rpm", 100)], resource="api")
        await limiter.set_limits("user-4", [], resource="api")
        # No error means the empty list path was handled

    async def test_bucket_sync_skipped_when_bucket_does_not_exist(self, limiter):
        """Bucket sync is skipped when bucket doesn't exist yet.

        Verifies ConditionalCheckFailedException is handled gracefully.
        """
        # Set limits without creating bucket first - should not raise
        await limiter.set_limits("user-5", [Limit.per_minute("rpm", 100)], resource="api")
        # Update limits again - still no bucket exists
        await limiter.set_limits("user-5", [Limit.per_minute("rpm", 200)], resource="api")
        # No error means ConditionalCheckFailedException was handled

    async def test_bucket_sync_reraises_unexpected_client_error(self, limiter):
        """Unexpected ClientError during bucket sync is re-raised.

        Verifies that non-ConditionalCheckFailed errors propagate. They
        surface wrapped in `FanoutIncomplete`, which reports how many bucket
        items the fan-out managed to write before stopping — the config item
        is already committed at that point, so the caller has to be told the
        change is half-applied (#487, same contract as the ADR-125 fan-out).
        """
        from zae_limiter.exceptions import FanoutIncomplete

        # First create a bucket so the conditional check passes
        await limiter.set_limits("user-6", [Limit.per_minute("rpm", 100)], resource="api")
        async with limiter.acquire(entity_id="user-6", resource="api", consume={"rpm": 1}):
            pass

        # Mock update_item to raise an unexpected error
        original_update = limiter._repository._client.update_item

        async def mock_update_item(**kwargs):
            # Only fail for bucket sync calls (SK=#STATE for bucket items)
            if kwargs.get("Key", {}).get("SK", {}).get("S", "") == "#STATE":
                raise ClientError(
                    {"Error": {"Code": "InternalServerError", "Message": "Test error"}},
                    "UpdateItem",
                )
            return await original_update(**kwargs)

        limiter._repository._client.update_item = mock_update_item

        with pytest.raises(FanoutIncomplete) as exc_info:
            await limiter.set_limits("user-6", [Limit.per_minute("rpm", 200)], resource="api")

        assert isinstance(exc_info.value.cause, ClientError)
        assert exc_info.value.cause.response["Error"]["Code"] == "InternalServerError"
        assert exc_info.value.stamped == 0
        assert exc_info.value.entity_id == "user-6"
        assert exc_info.value.resource == "api"


class TestBucketReconciliation:
    """Tests for eager bucket reconciliation on config changes (issue #327).

    Verifies that set_limits() removes TTL, delete_limits() syncs bucket to
    effective defaults, and stale limit attributes are removed.
    """

    async def test_set_limits_removes_ttl_from_bucket(self, limiter):
        """set_limits() removes TTL from existing bucket that had TTL.

        Transition: system defaults (TTL) → entity config (no TTL).
        """
        from zae_limiter.schema import pk_bucket, sk_state

        # Create bucket with system defaults (has TTL)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 100)])
        async with limiter.acquire(entity_id="user-ttl", resource="api", consume={"rpm": 1}):
            pass

        # Verify bucket has TTL
        pk = pk_bucket(limiter._repository.namespace_id, "user-ttl", "api", 0)
        item = await limiter._repository._get_item(pk, sk_state())
        assert item is not None
        assert "ttl" in item

        # Set entity-level config — should remove TTL from bucket
        await limiter.set_limits("user-ttl", [Limit.per_minute("rpm", 200)], resource="api")

        # Verify TTL removed and capacity updated
        item = await limiter._repository._get_item(pk, sk_state())
        assert item is not None
        assert "ttl" not in item
        assert item["b_rpm_cp"] == 200000

    async def test_delete_limits_sets_ttl_and_syncs_to_defaults(self, limiter):
        """delete_limits() syncs bucket to resource defaults with TTL.

        Transition: entity config (no TTL) → resource defaults (TTL).
        """
        from zae_limiter.schema import pk_bucket, sk_state

        # Set resource defaults
        await limiter.set_resource_defaults("api", [Limit.per_minute("rpm", 100)])

        # Set entity config (overrides resource defaults)
        await limiter.set_limits("user-del", [Limit.per_minute("rpm", 500)], resource="api")

        # Create bucket with entity config (no TTL, capacity=500)
        await limiter._repository.invalidate_config_cache()
        async with limiter.acquire(entity_id="user-del", resource="api", consume={"rpm": 1}):
            pass

        pk = pk_bucket(limiter._repository.namespace_id, "user-del", "api", 0)
        item = await limiter._repository._get_item(pk, sk_state())
        assert item is not None
        assert "ttl" not in item
        assert item["b_rpm_cp"] == 500000

        # Delete entity config — should reconcile to resource defaults
        await limiter.delete_limits("user-del", resource="api")

        item = await limiter._repository._get_item(pk, sk_state())
        assert item is not None
        assert "ttl" in item, "TTL should be set (now using defaults)"
        assert item["b_rpm_cp"] == 100000, "Capacity should match resource defaults"

    async def test_delete_limits_removes_stale_attributes(self, limiter):
        """delete_limits() removes stale limit attributes from bucket.

        Entity had [rpm, tpm], defaults have [rpm] only — tpm attrs removed.
        """
        from zae_limiter.schema import pk_bucket, sk_state

        # Set system defaults with rpm only
        await limiter.set_system_defaults([Limit.per_minute("rpm", 100)])

        # Set entity config with rpm + tpm
        await limiter.set_limits(
            "user-stale",
            [Limit.per_minute("rpm", 500), Limit.per_minute("tpm", 50000)],
            resource="api",
        )

        # Create bucket with both limits
        await limiter._repository.invalidate_config_cache()
        async with limiter.acquire(
            entity_id="user-stale",
            resource="api",
            consume={"rpm": 1, "tpm": 100},
        ):
            pass

        pk = pk_bucket(limiter._repository.namespace_id, "user-stale", "api", 0)
        item = await limiter._repository._get_item(pk, sk_state())
        assert item is not None
        assert "b_tpm_cp" in item, "tpm limit should exist in bucket"

        # Delete entity config — tpm attrs should be removed
        await limiter.delete_limits("user-stale", resource="api")

        item = await limiter._repository._get_item(pk, sk_state())
        assert item is not None
        assert "b_rpm_cp" in item, "rpm limit should still exist"
        assert item["b_rpm_cp"] == 100000, "rpm should match system defaults"
        assert "b_tpm_cp" not in item, "Stale tpm limit should be removed"
        assert "b_tpm_tk" not in item, "Stale tpm tokens should be removed"
        assert "b_tpm_tc" not in item, "Stale tpm counter should be removed"

    async def test_delete_limits_no_effective_defaults(self, limiter):
        """delete_limits() leaves bucket as-is when no fallback config exists."""
        from zae_limiter.schema import pk_bucket, sk_state

        # Set entity config (no resource or system defaults)
        await limiter.set_limits("user-orphan", [Limit.per_minute("rpm", 100)], resource="api")

        # Create bucket
        await limiter._repository.invalidate_config_cache()
        async with limiter.acquire(entity_id="user-orphan", resource="api", consume={"rpm": 1}):
            pass

        item_before = await limiter._repository._get_item(
            pk_bucket(limiter._repository.namespace_id, "user-orphan", "api", 0), sk_state()
        )
        assert item_before is not None

        # Delete entity config — no fallback, bucket left as-is
        await limiter.delete_limits("user-orphan", resource="api")

        pk = pk_bucket(limiter._repository.namespace_id, "user-orphan", "api", 0)
        item_after = await limiter._repository._get_item(pk, sk_state())
        assert item_after is not None
        # Bucket should be unchanged (no reconciliation)
        assert item_after["b_rpm_cp"] == item_before["b_rpm_cp"]

    async def test_delete_limits_bucket_does_not_exist(self, limiter):
        """delete_limits() does not error when bucket doesn't exist."""
        # Set system defaults (needed for reconciliation)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 100)])

        # Set entity config but never acquire (no bucket created)
        await limiter.set_limits("user-nobucket", [Limit.per_minute("rpm", 200)], resource="api")

        # Delete should succeed without error (reconciliation is a no-op)
        await limiter.delete_limits("user-nobucket", resource="api")

    async def test_set_limits_evicts_config_cache(self, limiter):
        """set_limits() evicts entity from config cache."""
        # Warm cache via acquire (creates negative entity cache entry)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 100)])
        async with limiter.acquire(entity_id="user-cache", resource="api", consume={"rpm": 1}):
            pass

        # set_limits should evict cache
        await limiter.set_limits("user-cache", [Limit.per_minute("rpm", 200)], resource="api")

        # Verify cache entry was evicted
        assert ("user-cache", "api") not in limiter._repository._config_cache._entity_limits

    async def test_delete_limits_evicts_config_cache(self, limiter):
        """delete_limits() evicts stale entity config from cache."""
        from zae_limiter.config_cache import _NO_CONFIG

        # Set system defaults and entity config
        await limiter.set_system_defaults([Limit.per_minute("rpm", 100)])
        await limiter.set_limits("user-dcache", [Limit.per_minute("rpm", 200)], resource="api")

        # Warm cache — entity config (rpm=200) is now cached
        await limiter._repository.invalidate_config_cache()
        async with limiter.acquire(entity_id="user-dcache", resource="api", consume={"rpm": 1}):
            pass

        # Verify entity config is cached (not _NO_CONFIG)
        ns_id = limiter._repository.namespace_id
        cache_key = (ns_id, "user-dcache", "api")
        entry = limiter._repository._config_cache._entity_limits.get(cache_key)
        assert entry is not None and entry.value is not _NO_CONFIG

        # delete_limits should evict stale entity config
        await limiter.delete_limits("user-dcache", resource="api")

        # After delete, _resolve_limits() re-caches with _NO_CONFIG sentinel
        # (entity config is gone → negative cache entry). The stale entity
        # limits (rpm=200) must NOT be in the cache.
        entry = limiter._repository._config_cache._entity_limits.get(cache_key)
        assert entry is None or entry.value is _NO_CONFIG, (
            "Cache should not contain stale entity limits after delete"
        )


class TestSpeculativeAcquire:
    """Tests for speculative UpdateItem fast path (Issue #315)."""

    async def test_speculative_enabled_by_default(self, limiter):
        """speculative_writes defaults to True."""
        assert limiter._speculative_writes is True

    async def test_speculative_success_non_cascade(self, limiter):
        """Speculative write succeeds for non-cascade entity with sufficient tokens."""
        # Setup: create entity and initial bucket via normal acquire
        await limiter.create_entity("entity-1")
        await limiter.set_system_defaults([Limit.per_minute("rpm", 100)])
        async with limiter.acquire("entity-1", "gpt-4", {"rpm": 1}):
            pass

        # Enable speculative writes
        limiter._speculative_writes = True

        # Acquire should use speculative path (bucket exists, tokens available)
        async with limiter.acquire("entity-1", "gpt-4", {"rpm": 1}) as lease:
            assert lease._initial_committed is True
            assert len(lease.entries) > 0
            assert lease.entries[0].consumed == 1
            assert lease.entries[0]._initial_consumed == 1

    async def test_speculative_fallback_on_missing_bucket(self, limiter):
        """Falls back to slow path when bucket doesn't exist."""
        await limiter.create_entity("entity-new")
        await limiter.set_system_defaults([Limit.per_minute("rpm", 100)])

        limiter._speculative_writes = True

        # First acquire: bucket doesn't exist → speculative fails → slow path
        async with limiter.acquire("entity-new", "gpt-4", {"rpm": 1}) as lease:
            assert len(lease.entries) > 0

    async def test_speculative_fast_rejection(self, limiter):
        """Raises RateLimitExceeded immediately when refill won't help."""
        await limiter.create_entity("entity-1")
        await limiter.set_system_defaults([Limit.per_minute("rpm", 1)])

        # Exhaust the bucket
        async with limiter.acquire("entity-1", "gpt-4", {"rpm": 1}):
            pass

        limiter._speculative_writes = True

        # Bucket is exhausted, refill won't help (just acquired 1 of 1)
        with pytest.raises(RateLimitExceeded) as exc_info:
            async with limiter.acquire("entity-1", "gpt-4", {"rpm": 1}):
                pass

        assert len(exc_info.value.violations) >= 1

    async def test_speculative_fallback_when_refill_helps(self, limiter):
        """Falls back to slow path when refill would provide enough tokens."""
        await limiter.create_entity("entity-1")
        # High refill rate: 1000/min
        await limiter.set_system_defaults([Limit.per_minute("rpm", 1000)])

        # Consume most tokens via normal path
        async with limiter.acquire("entity-1", "gpt-4", {"rpm": 999}):
            pass

        limiter._speculative_writes = True

        # 1 token left + high refill → speculative fails but refill helps → slow path
        # The slow path does refill and should succeed
        async with limiter.acquire("entity-1", "gpt-4", {"rpm": 1}) as lease:
            assert len(lease.entries) > 0

    async def test_speculative_with_multi_limit(self, limiter):
        """Speculative works with multiple limits."""
        await limiter.create_entity("entity-1")
        await limiter.set_system_defaults(
            [
                Limit.per_minute("rpm", 100),
                Limit.per_minute("tpm", 200000),
            ]
        )

        # Prime the bucket
        async with limiter.acquire("entity-1", "gpt-4", {"rpm": 1, "tpm": 100}):
            pass

        limiter._speculative_writes = True

        async with limiter.acquire("entity-1", "gpt-4", {"rpm": 1, "tpm": 100}) as lease:
            assert len(lease.entries) > 0

    async def test_speculative_rollback_on_exception(self, limiter):
        """Speculative lease rolls back on exception."""
        await limiter.create_entity("entity-1")
        await limiter.set_system_defaults([Limit.per_minute("rpm", 100)])

        # Prime the bucket
        async with limiter.acquire("entity-1", "gpt-4", {"rpm": 1}):
            pass

        limiter._speculative_writes = True

        async def acquire_and_raise(lim):
            async with lim.acquire("entity-1", "gpt-4", {"rpm": 10}):
                raise ValueError("test error")

        with pytest.raises(ValueError):
            await acquire_and_raise(limiter)

        # Tokens should be restored after rollback — verify we can still acquire
        async with limiter.acquire("entity-1", "gpt-4", {"rpm": 1}):
            pass

    async def test_speculative_cascade_both_succeed(self, limiter):
        """Speculative cascade succeeds for both child and parent."""
        await limiter.create_entity("parent-1")
        await limiter.create_entity("child-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 100)])

        # Prime both buckets via normal path
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        limiter._speculative_writes = True

        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}) as lease:
            # Should have entries for both child and parent
            entity_ids = {e.entity_id for e in lease.entries}
            assert "child-1" in entity_ids
            assert "parent-1" in entity_ids

    async def test_speculative_adjust_after_speculative(self, limiter):
        """Adjustments work correctly after speculative commit."""
        await limiter.create_entity("entity-1")
        await limiter.set_system_defaults([Limit.per_minute("rpm", 100)])

        # Prime
        async with limiter.acquire("entity-1", "gpt-4", {"rpm": 1}):
            pass

        limiter._speculative_writes = True

        async with limiter.acquire("entity-1", "gpt-4", {"rpm": 10}) as lease:
            # Adjust: actually only used 5
            await lease.adjust(rpm=-5)

        # Should have released 5 tokens back
        async with limiter.acquire("entity-1", "gpt-4", {"rpm": 1}):
            pass

    async def test_speculative_config_changed_fallback(self, limiter):
        """Falls back to slow path when limit is missing from bucket (config change).

        The clock is frozen before anything is written (#769): the mocked
        failure image below is stamped with the same instant every later read
        and write observes, however long a loaded host takes between them.
        """
        freeze_clock(limiter._repository)
        await limiter.create_entity("entity-1")
        # Set both rpm and tpm so slow path can resolve them
        await limiter.set_system_defaults(
            [Limit.per_minute("rpm", 1000), Limit.per_minute("tpm", 100000)]
        )

        # Prime bucket via normal path with both limits
        async with limiter.acquire("entity-1", "gpt-4", {"rpm": 1, "tpm": 1}):
            pass

        limiter._speculative_writes = True
        now_ms = limiter._repository._now_ms()

        # Mock: old_buckets only has "rpm" but request also needs "tpm"
        old_bucket_rpm_only = BucketState(
            entity_id="entity-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=50_000,
            last_refill_ms=now_ms,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )

        original_speculative = limiter._repository.speculative_consume

        call_count = 0

        async def mock_speculative(
            entity_id, resource, consume, ttl_seconds=None, shard_id=None, now_ms=None
        ):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # old_buckets has "rpm" but not "tpm" → config changed → slow path
                return SpeculativeResult(success=False, old_buckets=[old_bucket_rpm_only])
            return await original_speculative(
                entity_id, resource, consume, ttl_seconds, shard_id=shard_id, now_ms=now_ms
            )

        limiter._repository.speculative_consume = mock_speculative
        try:
            # Request both rpm and tpm, but old_buckets only has rpm
            async with limiter.acquire("entity-1", "gpt-4", {"rpm": 1, "tpm": 1}) as lease:
                assert len(lease.entries) > 0
        finally:
            limiter._repository.speculative_consume = original_speculative

    async def test_speculative_cascade_parent_fails_compensate_and_fallback(self, limiter):
        """Cascade: parent fails, child compensated, falls back to slow path."""
        await limiter.create_entity("parent-1")
        await limiter.create_entity("child-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 1000)])

        # Prime both buckets
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        limiter._speculative_writes = True
        now_ms = int(__import__("time").time() * 1000)

        # Build mock buckets
        child_bucket = BucketState(
            entity_id="child-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=900_000,
            last_refill_ms=now_ms,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )
        parent_bucket = BucketState(
            entity_id="parent-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=500_000,
            last_refill_ms=now_ms,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )

        original_speculative = limiter._repository.speculative_consume
        call_count = 0

        async def mock_speculative(
            entity_id, resource, consume, ttl_seconds=None, shard_id=None, now_ms=None
        ):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # Child succeeds
                return SpeculativeResult(
                    success=True,
                    buckets=[child_bucket],
                    cascade=True,
                    parent_id="parent-1",
                )
            if call_count == 2:
                # Parent fails but refill would help
                return SpeculativeResult(success=False, old_buckets=[parent_bucket])
            return await original_speculative(
                entity_id, resource, consume, ttl_seconds, shard_id=shard_id, now_ms=now_ms
            )

        limiter._repository.speculative_consume = mock_speculative
        try:
            # Should compensate child and fall back to slow path
            async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}) as lease:
                entity_ids = {e.entity_id for e in lease.entries}
                assert "child-1" in entity_ids
                assert "parent-1" in entity_ids
        finally:
            limiter._repository.speculative_consume = original_speculative

    async def test_speculative_cascade_parent_missing_fallback(self, limiter):
        """Cascade: parent bucket missing, compensate child, slow path."""
        await limiter.create_entity("parent-1")
        await limiter.create_entity("child-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 1000)])

        # Prime both
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        limiter._speculative_writes = True
        now_ms = int(__import__("time").time() * 1000)

        child_bucket = BucketState(
            entity_id="child-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=900_000,
            last_refill_ms=now_ms,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )

        original_speculative = limiter._repository.speculative_consume
        call_count = 0

        async def mock_speculative(
            entity_id, resource, consume, ttl_seconds=None, shard_id=None, now_ms=None
        ):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return SpeculativeResult(
                    success=True,
                    buckets=[child_bucket],
                    cascade=True,
                    parent_id="parent-1",
                )
            if call_count == 2:
                # Parent missing (no ALL_OLD)
                return SpeculativeResult(success=False, old_buckets=None)
            return await original_speculative(
                entity_id, resource, consume, ttl_seconds, shard_id=shard_id, now_ms=now_ms
            )

        limiter._repository.speculative_consume = mock_speculative
        try:
            async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}) as lease:
                assert len(lease.entries) > 0
        finally:
            limiter._repository.speculative_consume = original_speculative

    async def test_speculative_cascade_parent_config_changed(self, limiter):
        """Cascade: parent config changed (limit missing), compensate child, slow path."""
        await limiter.create_entity("parent-1")
        await limiter.create_entity("child-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 1000)])

        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        limiter._speculative_writes = True
        now_ms = int(__import__("time").time() * 1000)

        child_bucket = BucketState(
            entity_id="child-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=900_000,
            last_refill_ms=now_ms,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )
        # Parent bucket has "tpm" but request needs "rpm"
        parent_bucket_wrong_limit = BucketState(
            entity_id="parent-1",
            resource="gpt-4",
            limit_name="tpm",
            tokens_milli=900_000,
            last_refill_ms=now_ms,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )

        original_speculative = limiter._repository.speculative_consume
        call_count = 0

        async def mock_speculative(
            entity_id, resource, consume, ttl_seconds=None, shard_id=None, now_ms=None
        ):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return SpeculativeResult(
                    success=True,
                    buckets=[child_bucket],
                    cascade=True,
                    parent_id="parent-1",
                )
            if call_count == 2:
                return SpeculativeResult(success=False, old_buckets=[parent_bucket_wrong_limit])
            return await original_speculative(
                entity_id, resource, consume, ttl_seconds, shard_id=shard_id, now_ms=now_ms
            )

        limiter._repository.speculative_consume = mock_speculative
        try:
            async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}) as lease:
                assert len(lease.entries) > 0
        finally:
            limiter._repository.speculative_consume = original_speculative

    async def test_speculative_cascade_parent_exhausted_raises(self, limiter):
        """Cascade: parent exhausted (refill won't help), raises RateLimitExceeded."""
        await limiter.create_entity("parent-1")
        await limiter.create_entity("child-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 10)])

        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        limiter._speculative_writes = True
        now_ms = int(__import__("time").time() * 1000)

        child_bucket = BucketState(
            entity_id="child-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=9_000,
            last_refill_ms=now_ms,
            capacity_milli=10_000,
            refill_amount_milli=10_000,
            refill_period_ms=60_000,
        )
        parent_bucket_exhausted = BucketState(
            entity_id="parent-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=0,
            last_refill_ms=now_ms,
            capacity_milli=10_000,
            refill_amount_milli=10_000,
            refill_period_ms=60_000,
        )

        original_speculative = limiter._repository.speculative_consume
        call_count = 0

        async def mock_speculative(
            entity_id, resource, consume, ttl_seconds=None, shard_id=None, now_ms=None
        ):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return SpeculativeResult(
                    success=True,
                    buckets=[child_bucket],
                    cascade=True,
                    parent_id="parent-1",
                )
            if call_count == 2:
                return SpeculativeResult(success=False, old_buckets=[parent_bucket_exhausted])
            return await original_speculative(
                entity_id, resource, consume, ttl_seconds, shard_id=shard_id, now_ms=now_ms
            )

        limiter._repository.speculative_consume = mock_speculative
        try:
            with pytest.raises(RateLimitExceeded) as exc_info:
                async with limiter.acquire("child-1", "gpt-4", {"rpm": 10}):
                    pass
            # Should have both child (passed) and parent (failed) statuses
            assert len(exc_info.value.violations) >= 1
        finally:
            limiter._repository.speculative_consume = original_speculative

    async def test_speculative_cascade_parent_refill_helps_no_compensate(self, limiter):
        """Cascade: parent fails with refill-would-help, parent-only slow path succeeds.

        Child stays consumed (no compensation). Parent is acquired via slow path.
        Saves 1 WCU (no compensation) + uses single-item write for parent only.
        """
        await limiter.create_entity("parent-1")
        await limiter.create_entity("child-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 1000)])

        # Prime both buckets
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        limiter._speculative_writes = True
        now_ms = int(__import__("time").time() * 1000)

        child_bucket = BucketState(
            entity_id="child-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=900_000,
            last_refill_ms=now_ms,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )
        # Parent has low stored tokens but refill would help (30s elapsed)
        parent_bucket = BucketState(
            entity_id="parent-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=0,
            last_refill_ms=now_ms - 30_000,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )

        original_speculative = limiter._repository.speculative_consume
        original_write_each = limiter._repository.write_each
        call_count = 0
        child_compensated = False

        async def mock_speculative(
            entity_id, resource, consume, ttl_seconds=None, shard_id=None, now_ms=None
        ):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # Child succeeds
                return SpeculativeResult(
                    success=True,
                    buckets=[child_bucket],
                    cascade=True,
                    parent_id="parent-1",
                )
            if call_count == 2:
                # Parent fails but refill would help
                return SpeculativeResult(success=False, old_buckets=[parent_bucket])
            return await original_speculative(
                entity_id, resource, consume, ttl_seconds, shard_id=shard_id, now_ms=now_ms
            )

        async def mock_write_each(items):
            nonlocal child_compensated
            for item in items:
                # Compensation targets child-1 entity via build_composite_adjust
                key = item.get("Update", {}).get("Key", {})
                pk = key.get("PK", {}).get("S", "")
                if "child-1" in pk:
                    child_compensated = True
            return await original_write_each(items)

        limiter._repository.speculative_consume = mock_speculative
        limiter._repository.write_each = mock_write_each
        try:
            async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}) as lease:
                entity_ids = {e.entity_id for e in lease.entries}
                assert "child-1" in entity_ids
                assert "parent-1" in entity_ids
            # Child was NOT compensated — parent-only slow path succeeded
            assert not child_compensated, (
                "Child should not be compensated when parent slow path succeeds"
            )
        finally:
            limiter._repository.speculative_consume = original_speculative
            limiter._repository.write_each = original_write_each

    async def test_speculative_cascade_parent_only_skips_undeclared_limit(self, limiter):
        """Parent-only slow path: an undeclared parent limit is refilled but
        never checked, never reported, and never adjustable (#455).

        The parent has rpm and tpm; the call declares only rpm. The parent's
        tpm entry is a write-only carrier: it does not gate admission (even
        when in debt), does not appear in lease.consumed, and is untouched.
        """
        await limiter.create_entity("parent-1")
        await limiter.create_entity("child-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults(
            [Limit.per_minute("rpm", 1000), Limit.per_minute("tpm", 1000)]
        )

        # Prime both buckets, then drive the parent's tpm into debt.
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1, "tpm": 0}):
            pass
        async with limiter.acquire("parent-1", "gpt-4", {"tpm": 0}) as lease:
            await lease.adjust(tpm=1500)

        limiter._speculative_writes = True
        now_ms = int(__import__("time").time() * 1000)

        child_bucket = BucketState(
            entity_id="child-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=900_000,
            last_refill_ms=now_ms,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )
        # Parent rpm exhausted but refill would help -> parent-only slow path
        parent_bucket = BucketState(
            entity_id="parent-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=0,
            last_refill_ms=now_ms - 30_000,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )

        original_speculative = limiter._repository.speculative_consume
        call_count = 0

        async def mock_speculative(
            entity_id, resource, consume, ttl_seconds=None, shard_id=None, now_ms=None
        ):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return SpeculativeResult(
                    success=True,
                    buckets=[child_bucket],
                    cascade=True,
                    parent_id="parent-1",
                )
            if call_count == 2:
                return SpeculativeResult(success=False, old_buckets=[parent_bucket])
            return await original_speculative(
                entity_id, resource, consume, ttl_seconds, shard_id=shard_id, now_ms=now_ms
            )

        limiter._repository.speculative_consume = mock_speculative
        try:
            async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}) as lease:
                parent_entries = [e for e in lease.entries if e.entity_id == "parent-1"]
                # The reserved wcu carrier rides along undeclared (ADR-133)
                assert {e.limit.name for e in parent_entries if e.limit.name != "wcu"} == {
                    "rpm",
                    "tpm",
                }
                assert {e.limit.name for e in parent_entries if e._declared} == {"rpm"}
                # consumed sums across entities (child 1 + parent 1); no tpm key
                assert lease.consumed == {"rpm": 2}
        finally:
            limiter._repository.speculative_consume = original_speculative

        buckets = await limiter._repository.get_buckets("parent-1", resource="gpt-4")
        tpm = next(b for b in buckets if b.limit_name == "tpm")
        assert tpm.tokens_milli < 0, "parent tpm was in debt and must be left untouched"

    async def test_speculative_cascade_parent_slow_path_fails_compensates(self, limiter):
        """Cascade: parent-only slow path fails → compensate child → full slow path.

        ALL_OLD says refill WOULD help, but actual DDB parent is drained
        (concurrent consumer). Parent-only try_consume fails, returns None,
        child is compensated, then full _do_acquire also fails.
        """
        await limiter.create_entity("parent-1")
        await limiter.create_entity("child-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 10)])

        # Prime both buckets
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        limiter._speculative_writes = True
        now_ms = int(__import__("time").time() * 1000)

        child_bucket = BucketState(
            entity_id="child-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=9_000,
            last_refill_ms=now_ms,
            capacity_milli=10_000,
            refill_amount_milli=10_000,
            refill_period_ms=60_000,
        )
        # ALL_OLD with 60s elapsed → 10 tokens after refill → enough for 10
        parent_bucket_old = BucketState(
            entity_id="parent-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=0,
            last_refill_ms=now_ms - 60_000,
            capacity_milli=10_000,
            refill_amount_milli=10_000,
            refill_period_ms=60_000,
        )

        original_speculative = limiter._repository.speculative_consume
        call_count = 0

        async def mock_speculative(
            entity_id, resource, consume, ttl_seconds=None, shard_id=None, now_ms=None
        ):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return SpeculativeResult(
                    success=True,
                    buckets=[child_bucket],
                    cascade=True,
                    parent_id="parent-1",
                )
            if call_count == 2:
                # Parent fails, ALL_OLD says refill would help
                return SpeculativeResult(success=False, old_buckets=[parent_bucket_old])
            return await original_speculative(
                entity_id, resource, consume, ttl_seconds, shard_id=shard_id, now_ms=now_ms
            )

        # Drain parent so parent-only slow path's try_consume fails
        async with limiter.acquire("parent-1", "gpt-4", {"rpm": 9}):
            pass

        limiter._repository.speculative_consume = mock_speculative
        try:
            # Path: speculative parent fails → ALL_OLD says refill helps →
            # parent-only slow path → try_consume fails → return None →
            # compensate child → full _do_acquire → also fails
            with pytest.raises(RateLimitExceeded):
                async with limiter.acquire("child-1", "gpt-4", {"rpm": 10}):
                    pass
        finally:
            limiter._repository.speculative_consume = original_speculative

    async def test_speculative_cascade_parent_only_bucket_missing(self, limiter):
        """Parent-only slow path returns None when parent bucket is missing.

        Covers line 975: parent bucket missing for a limit → return None →
        compensate child → full slow path.
        """
        await limiter.create_entity("parent-1")
        await limiter.create_entity("child-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 1000)])

        # Prime both buckets
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        limiter._speculative_writes = True
        now_ms = int(__import__("time").time() * 1000)

        child_bucket = BucketState(
            entity_id="child-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=900_000,
            last_refill_ms=now_ms,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )
        # ALL_OLD says refill would help (60s elapsed, full refill)
        parent_bucket_old = BucketState(
            entity_id="parent-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=0,
            last_refill_ms=now_ms - 60_000,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )

        original_speculative = limiter._repository.speculative_consume
        original_fetch = limiter._fetch_entity_and_buckets
        call_count = 0
        fetch_call_count = 0

        async def mock_speculative(
            entity_id, resource, consume, ttl_seconds=None, shard_id=None, now_ms=None
        ):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return SpeculativeResult(
                    success=True,
                    buckets=[child_bucket],
                    cascade=True,
                    parent_id="parent-1",
                )
            if call_count == 2:
                return SpeculativeResult(success=False, old_buckets=[parent_bucket_old])
            return await original_speculative(
                entity_id, resource, consume, ttl_seconds, shard_id=shard_id, now_ms=now_ms
            )

        async def mock_fetch_buckets(entity_id, resource, shard_id):
            nonlocal fetch_call_count
            entity, buckets = await original_fetch(entity_id, resource, shard_id)
            if entity_id == "parent-1":
                fetch_call_count += 1
                if fetch_call_count == 1:
                    # First parent read, from _try_parent_only_acquire — no bucket
                    return entity, {}
            return entity, buckets

        limiter._repository.speculative_consume = mock_speculative
        limiter._fetch_entity_and_buckets = mock_fetch_buckets
        try:
            # _try_parent_only_acquire finds no parent bucket → returns None
            # → compensate child → full _do_acquire
            async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}) as lease:
                entity_ids = {e.entity_id for e in lease.entries}
                assert "child-1" in entity_ids
                assert "parent-1" in entity_ids
        finally:
            limiter._repository.speculative_consume = original_speculative
            limiter._fetch_entity_and_buckets = original_fetch
        assert fetch_call_count >= 1  # the parent-only read was the one emptied

    async def test_speculative_cascade_parent_only_commit_fails(self, limiter):
        """Parent-only slow path: _commit_initial raises → return None.

        Covers lines 1037-1038: RateLimitExceeded from _commit_initial during
        parent write (concurrent contention).
        """
        await limiter.create_entity("parent-1")
        await limiter.create_entity("child-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 1000)])

        # Prime both buckets
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        limiter._speculative_writes = True
        now_ms = int(__import__("time").time() * 1000)

        child_bucket = BucketState(
            entity_id="child-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=900_000,
            last_refill_ms=now_ms,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )
        # ALL_OLD says refill would help (60s elapsed, full refill = 1000 tokens)
        parent_bucket_old = BucketState(
            entity_id="parent-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=0,
            last_refill_ms=now_ms - 60_000,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )

        original_speculative = limiter._repository.speculative_consume
        original_transact = limiter._repository.transact_write
        call_count = 0
        transact_call_count = 0

        async def mock_speculative(
            entity_id, resource, consume, ttl_seconds=None, shard_id=None, now_ms=None, **kwargs
        ):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return SpeculativeResult(
                    success=True,
                    buckets=[child_bucket],
                    cascade=True,
                    parent_id="parent-1",
                )
            if call_count == 2:
                return SpeculativeResult(success=False, old_buckets=[parent_bucket_old])
            # The redo of the full slow path's lost write (below) passes its
            # write budget through.
            return await original_speculative(
                entity_id,
                resource,
                consume,
                ttl_seconds,
                shard_id=shard_id,
                now_ms=now_ms,
                **kwargs,
            )

        async def mock_transact_write(items):
            nonlocal transact_call_count
            transact_call_count += 1
            if transact_call_count <= 2:
                # Fail both normal and retry paths of parent-only _commit_initial
                from botocore.exceptions import ClientError

                raise ClientError(
                    {
                        "Error": {
                            "Code": "ConditionalCheckFailedException",
                            "Message": "Condition not met",
                        }
                    },
                    "TransactWriteItems",
                )
            return await original_transact(items)

        limiter._repository.speculative_consume = mock_speculative
        limiter._repository.transact_write = mock_transact_write
        try:
            # Parent-only _commit_initial fails (ConditionalCheckFailed → retry also fails)
            # → return None → compensate child → full slow path, whose own
            # lost write is retried through the fill-instant write pair
            async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}) as lease:
                entity_ids = {e.entity_id for e in lease.entries}
                assert "child-1" in entity_ids
                assert "parent-1" in entity_ids
        finally:
            limiter._repository.speculative_consume = original_speculative
            limiter._repository.transact_write = original_transact

    async def test_speculative_skips_zero_consume_entries(self, limiter):
        """Speculative path skips bucket entries with zero consume."""
        await limiter.create_entity("entity-1")
        await limiter.set_system_defaults(
            [Limit.per_minute("rpm", 100), Limit.per_minute("tpm", 200000)]
        )

        # Prime
        async with limiter.acquire("entity-1", "gpt-4", {"rpm": 1, "tpm": 100}):
            pass

        limiter._speculative_writes = True
        now_ms = int(__import__("time").time() * 1000)

        rpm_bucket = BucketState(
            entity_id="entity-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=99_000,
            last_refill_ms=now_ms,
            capacity_milli=100_000,
            refill_amount_milli=100_000,
            refill_period_ms=60_000,
        )
        tpm_bucket = BucketState(
            entity_id="entity-1",
            resource="gpt-4",
            limit_name="tpm",
            tokens_milli=199_900_000,
            last_refill_ms=now_ms,
            capacity_milli=200_000_000,
            refill_amount_milli=200_000_000,
            refill_period_ms=60_000,
        )

        original_speculative = limiter._repository.speculative_consume

        async def mock_speculative(
            entity_id, resource, consume, ttl_seconds=None, shard_id=None, now_ms=None
        ):
            return SpeculativeResult(
                success=True,
                buckets=[rpm_bucket, tpm_bucket],
                cascade=False,
                parent_id=None,
            )

        limiter._repository.speculative_consume = mock_speculative
        try:
            # Only consume rpm, not tpm — tpm entry should be skipped
            async with limiter.acquire("entity-1", "gpt-4", {"rpm": 1}) as lease:
                # Only rpm entry should be created (tpm has zero consume)
                limit_names = [e.limit.name for e in lease.entries]
                assert "rpm" in limit_names
        finally:
            limiter._repository.speculative_consume = original_speculative

    async def test_speculative_cascade_parent_skips_zero_consume(self, limiter):
        """Cascade: parent entries with zero consume are skipped."""
        await limiter.create_entity("parent-1")
        await limiter.create_entity("child-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults(
            [Limit.per_minute("rpm", 100), Limit.per_minute("tpm", 200000)]
        )

        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1, "tpm": 1}):
            pass

        limiter._speculative_writes = True
        now_ms = int(__import__("time").time() * 1000)

        child_rpm = BucketState(
            entity_id="child-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=99_000,
            last_refill_ms=now_ms,
            capacity_milli=100_000,
            refill_amount_milli=100_000,
            refill_period_ms=60_000,
        )
        parent_rpm = BucketState(
            entity_id="parent-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=99_000,
            last_refill_ms=now_ms,
            capacity_milli=100_000,
            refill_amount_milli=100_000,
            refill_period_ms=60_000,
        )
        # Parent also has tpm bucket, but we won't consume tpm
        parent_tpm = BucketState(
            entity_id="parent-1",
            resource="gpt-4",
            limit_name="tpm",
            tokens_milli=199_000_000,
            last_refill_ms=now_ms,
            capacity_milli=200_000_000,
            refill_amount_milli=200_000_000,
            refill_period_ms=60_000,
        )

        original_speculative = limiter._repository.speculative_consume
        call_count = 0

        async def mock_speculative(
            entity_id, resource, consume, ttl_seconds=None, shard_id=None, now_ms=None
        ):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return SpeculativeResult(
                    success=True,
                    buckets=[child_rpm],
                    cascade=True,
                    parent_id="parent-1",
                )
            if call_count == 2:
                # Parent succeeds with 2 buckets, but tpm has zero consume
                return SpeculativeResult(
                    success=True,
                    buckets=[parent_rpm, parent_tpm],
                    cascade=False,
                    parent_id=None,
                )
            return await original_speculative(
                entity_id, resource, consume, ttl_seconds, shard_id=shard_id, now_ms=now_ms
            )

        limiter._repository.speculative_consume = mock_speculative
        try:
            # Only consume rpm — parent_tpm entry should be skipped (line 856)
            async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}) as lease:
                entity_ids = {e.entity_id for e in lease.entries}
                assert "child-1" in entity_ids
                assert "parent-1" in entity_ids
                # Parent should only have rpm entry, not tpm
                parent_entries = [e for e in lease.entries if e.entity_id == "parent-1"]
                assert all(e.limit.name == "rpm" for e in parent_entries)
        finally:
            limiter._repository.speculative_consume = original_speculative

    async def test_speculative_child_refill_helps_fallback(self, limiter):
        """Falls back to slow path when child refill would satisfy the request."""
        await limiter.create_entity("entity-1")
        await limiter.set_system_defaults([Limit.per_minute("rpm", 1000)])

        # Prime bucket via normal path
        async with limiter.acquire("entity-1", "gpt-4", {"rpm": 1}):
            pass

        limiter._speculative_writes = True
        now_ms = int(__import__("time").time() * 1000)

        # Bucket with 0 tokens but high refill rate — refill would satisfy 1 rpm
        old_bucket = BucketState(
            entity_id="entity-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=0,
            last_refill_ms=now_ms - 30_000,  # 30s ago → 50% refill = 500 tokens
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )

        original_speculative = limiter._repository.speculative_consume
        call_count = 0

        async def mock_speculative(
            entity_id, resource, consume, ttl_seconds=None, shard_id=None, now_ms=None
        ):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # Child fails but refill would help → slow path (line 821)
                return SpeculativeResult(success=False, old_buckets=[old_bucket])
            return await original_speculative(
                entity_id, resource, consume, ttl_seconds, shard_id=shard_id, now_ms=now_ms
            )

        limiter._repository.speculative_consume = mock_speculative
        try:
            async with limiter.acquire("entity-1", "gpt-4", {"rpm": 1}) as lease:
                assert len(lease.entries) > 0
        finally:
            limiter._repository.speculative_consume = original_speculative

    async def test_speculative_cascade_parent_error_compensates_child_tokens(self, limiter):
        """Parent-only slow path error must restore child tokens in DynamoDB.

        Regression test: before the fix, _try_parent_only_acquire exceptions
        propagated without compensating the child's speculative consumption,
        permanently leaking tokens from the child bucket.

        This test verifies the actual DynamoDB bucket balance is restored.
        """
        await limiter.create_entity("parent-1")
        await limiter.create_entity("child-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 1000)])

        # The fill instant is read exactly (#821): frozen, the balance before
        # and after the refund is the same number.
        now_ms = freeze_clock(limiter._repository)

        # Prime both buckets and record child's initial balance
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass
        buckets_before = await limiter._fetch_buckets(["child-1"], "gpt-4", 0)
        child_key = ("child-1", "gpt-4", "rpm")
        tokens_before = buckets_before[child_key].tokens_milli

        limiter._speculative_writes = True

        # ALL_OLD says refill would help → triggers parent-only slow path
        parent_bucket_old = BucketState(
            entity_id="parent-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=0,
            last_refill_ms=now_ms - 60_000,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )

        original_speculative = limiter._repository.speculative_consume
        original_fetch = limiter._fetch_buckets
        original_entity_fetch = limiter._fetch_entity_and_buckets
        spec_call_count = 0
        fetch_call_count = 0

        async def mock_speculative(
            entity_id, resource, consume, ttl_seconds=None, shard_id=None, now_ms=None
        ):
            nonlocal spec_call_count
            spec_call_count += 1
            if spec_call_count == 1:
                # Child succeeds speculatively — deduct 10 rpm from real DDB.
                # Its real image is what the refund is computed from: a fill
                # instant goes back by its exact return (ADR-155).
                debit = await original_speculative(
                    entity_id, resource, consume, ttl_seconds, shard_id=shard_id, now_ms=now_ms
                )
                return SpeculativeResult(
                    success=True,
                    buckets=[b for b in debit.buckets if b.entity_id == "child-1"],
                    cascade=True,
                    parent_id="parent-1",
                )
            if spec_call_count == 2:
                return SpeculativeResult(success=False, old_buckets=[parent_bucket_old])
            return await original_speculative(
                entity_id, resource, consume, ttl_seconds, shard_id=shard_id, now_ms=now_ms
            )

        async def mock_fetch_raising(entity_id, resource, shard_id):
            nonlocal fetch_call_count
            fetch_call_count += 1
            if fetch_call_count == 1 and entity_id == "parent-1":
                raise RuntimeError("DynamoDB service unavailable")
            return await original_entity_fetch(entity_id, resource, shard_id)

        limiter._repository.speculative_consume = mock_speculative
        limiter._fetch_entity_and_buckets = mock_fetch_raising
        try:
            with pytest.raises(RateLimiterUnavailable, match="DynamoDB service unavailable"):
                async with limiter.acquire("child-1", "gpt-4", {"rpm": 10}):
                    pass

            # Verify child tokens were restored in DynamoDB
            buckets_after = await original_fetch(["child-1"], "gpt-4", 0)
            tokens_after = buckets_after[child_key].tokens_milli
            assert tokens_after == tokens_before, (
                f"Child tokens leaked! Before={tokens_before}, after={tokens_after}. "
                f"Expected compensation to restore tokens."
            )
        finally:
            limiter._repository.speculative_consume = original_speculative
            limiter._fetch_entity_and_buckets = original_entity_fetch


class TestCascadeEntityCache:
    """Tests for cascade entity cache and parallel speculative writes (Issue #318)."""

    async def test_cache_populated_from_speculative_success(self, limiter):
        """Entity cache populated after first speculative success."""
        await limiter.create_entity("entity-1")
        await limiter.set_system_defaults([Limit.per_minute("rpm", 100)])

        # Prime bucket via normal path
        async with limiter.acquire("entity-1", "gpt-4", {"rpm": 1}):
            pass

        limiter._speculative_writes = True

        # Second acquire uses speculative path — should populate cache
        async with limiter.acquire("entity-1", "gpt-4", {"rpm": 1}):
            pass

        cache = limiter._repository._entity_cache
        ns_id = limiter._repository.namespace_id
        assert (ns_id, "entity-1") in cache
        cascade, parent_id, _shards = cache[(ns_id, "entity-1")]
        assert cascade is False
        assert parent_id is None

    async def test_cache_populated_from_slow_path(self, limiter):
        """Entity cache populated from slow path entity metadata."""
        await limiter.create_entity("entity-1")
        await limiter.set_system_defaults([Limit.per_minute("rpm", 100)])

        limiter._speculative_writes = False

        # Slow path: _do_acquire fetches entity metadata + populates cache
        async with limiter.acquire("entity-1", "gpt-4", {"rpm": 1}):
            pass

        cache = limiter._repository._entity_cache
        ns_id = limiter._repository.namespace_id
        assert (ns_id, "entity-1") in cache
        cascade, parent_id, _shards = cache[(ns_id, "entity-1")]
        assert cascade is False
        assert parent_id is None

    async def test_cache_populated_cascade_entity(self, limiter):
        """Entity cache correctly stores cascade + parent_id."""
        await limiter.create_entity("parent-1")
        await limiter.create_entity("child-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 100)])

        # Prime buckets via normal path (slow path populates cache)
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        cache = limiter._repository._entity_cache
        ns_id = limiter._repository.namespace_id
        assert (ns_id, "child-1") in cache
        cascade, parent_id, _shards = cache[(ns_id, "child-1")]
        assert cascade is True
        assert parent_id == "parent-1"

    async def test_cache_hit_non_cascade_single_write(self, limiter):
        """Cache hit with cascade=False issues single speculative write."""
        await limiter.create_entity("entity-1")
        await limiter.set_system_defaults([Limit.per_minute("rpm", 100)])

        # Prime bucket
        async with limiter.acquire("entity-1", "gpt-4", {"rpm": 1}):
            pass

        limiter._speculative_writes = True

        # Second acquire populates cache
        async with limiter.acquire("entity-1", "gpt-4", {"rpm": 1}):
            pass

        # Third acquire uses cache hit (non-cascade) — single _speculative_consume_single
        single_call_count = 0
        original_single = limiter._repository._speculative_consume_single

        async def counting_single(
            entity_id, resource, consume, ttl_seconds=None, shard_id=0, now_ms=None
        ):
            nonlocal single_call_count
            single_call_count += 1
            return await original_single(entity_id, resource, consume, ttl_seconds)

        limiter._repository._speculative_consume_single = counting_single
        try:
            async with limiter.acquire("entity-1", "gpt-4", {"rpm": 1}) as lease:
                assert lease._initial_committed is True
            assert single_call_count == 1  # Only child, no parent
        finally:
            limiter._repository._speculative_consume_single = original_single

    async def test_parallel_cascade_both_succeed(self, limiter):
        """Cache hit with cascade=True issues parallel writes, both succeed."""
        await limiter.create_entity("parent-1")
        await limiter.create_entity("child-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 100)])

        # Prime buckets via normal path (populates cache)
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        limiter._speculative_writes = True

        # Second acquire: cache miss (speculative), populates cache
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        # Third acquire: cache hit, should use parallel path via _speculative_consume_single
        single_calls: list[str] = []
        original_single = limiter._repository._speculative_consume_single

        async def tracking_single(
            entity_id, resource, consume, ttl_seconds=None, shard_id=0, now_ms=None
        ):
            single_calls.append(entity_id)
            return await original_single(
                entity_id, resource, consume, ttl_seconds, shard_id=shard_id
            )

        limiter._repository._speculative_consume_single = tracking_single
        try:
            async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}) as lease:
                assert lease._initial_committed is True
                entity_ids = {e.entity_id for e in lease.entries}
                assert "child-1" in entity_ids
                assert "parent-1" in entity_ids

            # Both child and parent _speculative_consume_single were called
            assert "child-1" in single_calls
            assert "parent-1" in single_calls
        finally:
            limiter._repository._speculative_consume_single = original_single

    async def test_parallel_child_fails_parent_succeeds_compensates_parent(self, limiter):
        """Parallel: child fails, parent succeeds — parent compensated, fall back."""
        await limiter.create_entity("parent-1")
        await limiter.create_entity("child-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 1000)])

        # Prime buckets
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        limiter._speculative_writes = True

        # Populate entity cache
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        now_ms = int(__import__("time").time() * 1000)

        child_bucket_exhausted = BucketState(
            entity_id="child-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=500_000,
            last_refill_ms=now_ms - 30_000,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )
        parent_bucket = BucketState(
            entity_id="parent-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=900_000,
            last_refill_ms=now_ms,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )

        original_single = limiter._repository._speculative_consume_single
        compensated_entity_ids: list[str] = []
        original_compensate = limiter._compensate_speculative

        async def tracking_compensate(entity_id, resource, consume, shard_id, *args, **kwargs):
            compensated_entity_ids.append(entity_id)
            return await original_compensate(
                entity_id, resource, consume, shard_id, *args, **kwargs
            )

        async def mock_single(
            entity_id, resource, consume, ttl_seconds=None, shard_id=0, now_ms=None
        ):
            if entity_id == "child-1":
                return SpeculativeResult(
                    success=False,
                    old_buckets=[child_bucket_exhausted],
                )
            if entity_id == "parent-1":
                return SpeculativeResult(
                    success=True,
                    buckets=[parent_bucket],
                    cascade=False,
                    parent_id=None,
                )
            return await original_single(entity_id, resource, consume, ttl_seconds)

        limiter._repository._speculative_consume_single = mock_single
        limiter._compensate_speculative = tracking_compensate
        try:
            # Should fall back to slow path (child refill helps)
            async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}) as lease:
                assert len(lease.entries) > 0
            # Parent should have been compensated
            assert "parent-1" in compensated_entity_ids
        finally:
            limiter._repository._speculative_consume_single = original_single
            limiter._compensate_speculative = original_compensate

    async def test_parallel_parent_fails_child_succeeds_compensates_child(self, limiter):
        """Parallel: parent fails, child succeeds — child compensated or parent-only slow path."""
        await limiter.create_entity("parent-1")
        await limiter.create_entity("child-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 1000)])

        # Prime buckets
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        limiter._speculative_writes = True

        # Populate entity cache
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        now_ms = int(__import__("time").time() * 1000)

        child_bucket = BucketState(
            entity_id="child-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=900_000,
            last_refill_ms=now_ms,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )

        original_single = limiter._repository._speculative_consume_single
        call_count = 0

        async def mock_single(
            entity_id, resource, consume, ttl_seconds=None, shard_id=0, now_ms=None
        ):
            nonlocal call_count
            call_count += 1
            if entity_id == "child-1" and call_count <= 2:
                return SpeculativeResult(
                    success=True,
                    buckets=[child_bucket],
                    cascade=True,
                    parent_id="parent-1",
                )
            if entity_id == "parent-1" and call_count <= 2:
                # Parent bucket missing
                return SpeculativeResult(success=False, old_buckets=None)
            return await original_single(entity_id, resource, consume, ttl_seconds)

        limiter._repository._speculative_consume_single = mock_single
        try:
            # Should compensate child and fall back to slow path
            async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}) as lease:
                entity_ids = {e.entity_id for e in lease.entries}
                assert "child-1" in entity_ids
                assert "parent-1" in entity_ids
        finally:
            limiter._repository._speculative_consume_single = original_single

    async def test_parallel_both_fail_no_compensation(self, limiter):
        """Parallel: both fail — no compensation needed, falls back to slow path."""
        await limiter.create_entity("parent-1")
        await limiter.create_entity("child-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 1000)])

        # Prime buckets
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        limiter._speculative_writes = True

        # Populate entity cache
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        now_ms = int(__import__("time").time() * 1000)

        child_old = BucketState(
            entity_id="child-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=500_000,
            last_refill_ms=now_ms - 30_000,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )
        parent_old = BucketState(
            entity_id="parent-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=500_000,
            last_refill_ms=now_ms - 30_000,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )

        original_single = limiter._repository._speculative_consume_single
        call_count = 0

        async def mock_single(
            entity_id, resource, consume, ttl_seconds=None, shard_id=0, now_ms=None
        ):
            nonlocal call_count
            call_count += 1
            if entity_id == "child-1" and call_count <= 2:
                return SpeculativeResult(success=False, old_buckets=[child_old])
            if entity_id == "parent-1" and call_count <= 2:
                return SpeculativeResult(success=False, old_buckets=[parent_old])
            return await original_single(entity_id, resource, consume, ttl_seconds)

        limiter._repository._speculative_consume_single = mock_single
        try:
            # Both fail with refill-would-help → falls back to slow path
            async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}) as lease:
                assert len(lease.entries) > 0
        finally:
            limiter._repository._speculative_consume_single = original_single

    async def test_parallel_parent_exhausted_compensates_child_raises(self, limiter):
        """Parallel: parent exhausted (no refill help), child compensated, raises."""
        await limiter.create_entity("parent-1")
        await limiter.create_entity("child-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 10)])

        # Prime buckets
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        limiter._speculative_writes = True

        # Populate entity cache
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        now_ms = int(__import__("time").time() * 1000)

        child_bucket = BucketState(
            entity_id="child-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=9_000,
            last_refill_ms=now_ms,
            capacity_milli=10_000,
            refill_amount_milli=10_000,
            refill_period_ms=60_000,
        )
        parent_bucket_exhausted = BucketState(
            entity_id="parent-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=0,
            last_refill_ms=now_ms,
            capacity_milli=10_000,
            refill_amount_milli=10_000,
            refill_period_ms=60_000,
        )

        original_single = limiter._repository._speculative_consume_single

        async def mock_single(
            entity_id, resource, consume, ttl_seconds=None, shard_id=0, now_ms=None
        ):
            if entity_id == "child-1":
                return SpeculativeResult(
                    success=True,
                    buckets=[child_bucket],
                    cascade=True,
                    parent_id="parent-1",
                )
            if entity_id == "parent-1":
                return SpeculativeResult(
                    success=False,
                    old_buckets=[parent_bucket_exhausted],
                )
            return await original_single(entity_id, resource, consume, ttl_seconds)

        limiter._repository._speculative_consume_single = mock_single
        try:
            with pytest.raises(RateLimitExceeded):
                async with limiter.acquire("child-1", "gpt-4", {"rpm": 10}):
                    pass
        finally:
            limiter._repository._speculative_consume_single = original_single

    async def test_parallel_both_succeed_skips_zero_amount_buckets(self, limiter):
        """Parallel both succeed: buckets not in consume dict are skipped."""
        await limiter.create_entity("parent-1")
        await limiter.create_entity("child-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 1000)])

        # Prime buckets
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        limiter._speculative_writes = True

        # Populate entity cache
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        now_ms = int(__import__("time").time() * 1000)

        # Include an extra "tpm" bucket not in consume dict
        child_rpm = BucketState(
            entity_id="child-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=900_000,
            last_refill_ms=now_ms,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )
        child_tpm = BucketState(
            entity_id="child-1",
            resource="gpt-4",
            limit_name="tpm",
            tokens_milli=50_000_000,
            last_refill_ms=now_ms,
            capacity_milli=100_000_000,
            refill_amount_milli=100_000_000,
            refill_period_ms=60_000,
        )
        parent_rpm = BucketState(
            entity_id="parent-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=900_000,
            last_refill_ms=now_ms,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )

        original_single = limiter._repository._speculative_consume_single

        async def mock_single(
            entity_id, resource, consume, ttl_seconds=None, shard_id=0, now_ms=None
        ):
            if entity_id == "child-1":
                return SpeculativeResult(
                    success=True,
                    buckets=[child_rpm, child_tpm],
                    cascade=True,
                    parent_id="parent-1",
                )
            if entity_id == "parent-1":
                return SpeculativeResult(
                    success=True,
                    buckets=[parent_rpm],
                    cascade=False,
                    parent_id=None,
                )
            return await original_single(entity_id, resource, consume, ttl_seconds)

        limiter._repository._speculative_consume_single = mock_single
        try:
            # Only consume rpm — tpm bucket should be skipped
            async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}) as lease:
                assert lease._initial_committed is True
                # Only rpm entries, tpm skipped
                limit_names = {e.limit.name for e in lease.entries}
                assert "rpm" in limit_names
                assert "tpm" not in limit_names
        finally:
            limiter._repository._speculative_consume_single = original_single

    async def test_parallel_parent_fails_refill_helps_skips_zero_amount(self, limiter):
        """Parent fails with refill help: extra child buckets not in consume are skipped."""
        await limiter.create_entity("parent-1")
        await limiter.create_entity("child-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 1000)])

        # Prime buckets
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        limiter._speculative_writes = True

        # Populate entity cache
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        now_ms = int(__import__("time").time() * 1000)

        child_rpm = BucketState(
            entity_id="child-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=900_000,
            last_refill_ms=now_ms,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )
        child_tpm = BucketState(
            entity_id="child-1",
            resource="gpt-4",
            limit_name="tpm",
            tokens_milli=50_000_000,
            last_refill_ms=now_ms,
            capacity_milli=100_000_000,
            refill_amount_milli=100_000_000,
            refill_period_ms=60_000,
        )
        parent_old_rpm = BucketState(
            entity_id="parent-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=500_000,
            last_refill_ms=now_ms - 30_000,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )

        original_single = limiter._repository._speculative_consume_single
        call_count = 0

        async def mock_single(
            entity_id, resource, consume, ttl_seconds=None, shard_id=0, now_ms=None
        ):
            nonlocal call_count
            call_count += 1
            if entity_id == "child-1" and call_count <= 2:
                return SpeculativeResult(
                    success=True,
                    buckets=[child_rpm, child_tpm],
                    cascade=True,
                    parent_id="parent-1",
                )
            if entity_id == "parent-1" and call_count <= 2:
                return SpeculativeResult(
                    success=False,
                    old_buckets=[parent_old_rpm],
                )
            return await original_single(entity_id, resource, consume, ttl_seconds)

        limiter._repository._speculative_consume_single = mock_single
        try:
            # Parent refill helps → parent-only slow path; tpm bucket skipped in entries
            async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}) as lease:
                entity_ids = {e.entity_id for e in lease.entries}
                assert "child-1" in entity_ids
                assert "parent-1" in entity_ids
                # Only rpm entries from child pre-committed, tpm skipped
                child_entries = [e for e in lease.entries if e.entity_id == "child-1"]
                child_limit_names = {e.limit.name for e in child_entries}
                assert "rpm" in child_limit_names
                assert "tpm" not in child_limit_names
        finally:
            limiter._repository._speculative_consume_single = original_single

    async def test_parallel_both_succeed_parent_skips_zero_amount(self, limiter):
        """Parallel both succeed: parent bucket with zero consume amount is skipped."""
        await limiter.create_entity("parent-1")
        await limiter.create_entity("child-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 1000)])

        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        limiter._speculative_writes = True
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        now_ms = int(__import__("time").time() * 1000)
        child_rpm = BucketState(
            entity_id="child-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=900_000,
            last_refill_ms=now_ms,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )
        parent_rpm = BucketState(
            entity_id="parent-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=900_000,
            last_refill_ms=now_ms,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )
        parent_tpm = BucketState(
            entity_id="parent-1",
            resource="gpt-4",
            limit_name="tpm",
            tokens_milli=50_000_000,
            last_refill_ms=now_ms,
            capacity_milli=100_000_000,
            refill_amount_milli=100_000_000,
            refill_period_ms=60_000,
        )
        original_single = limiter._repository._speculative_consume_single

        async def mock_single(
            entity_id, resource, consume, ttl_seconds=None, shard_id=0, now_ms=None
        ):
            if entity_id == "child-1":
                return SpeculativeResult(
                    success=True,
                    buckets=[child_rpm],
                    cascade=True,
                    parent_id="parent-1",
                )
            if entity_id == "parent-1":
                return SpeculativeResult(
                    success=True,
                    buckets=[parent_rpm, parent_tpm],
                    cascade=False,
                    parent_id=None,
                )
            return await original_single(entity_id, resource, consume, ttl_seconds)

        limiter._repository._speculative_consume_single = mock_single
        try:
            async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}) as lease:
                parent_entries = [e for e in lease.entries if e.entity_id == "parent-1"]
                parent_limit_names = {e.limit.name for e in parent_entries}
                assert "rpm" in parent_limit_names
                assert "tpm" not in parent_limit_names
        finally:
            limiter._repository._speculative_consume_single = original_single

    async def test_nested_parent_failure_missing_limit_names(self, limiter):
        """Nested parent failure: old_buckets don't include all consume keys."""
        await limiter.create_entity("parent-1")
        await limiter.create_entity("child-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 1000)])

        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass
        limiter._speculative_writes = True
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        now_ms = int(__import__("time").time() * 1000)
        child_bucket = BucketState(
            entity_id="child-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=900_000,
            last_refill_ms=now_ms,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )
        parent_old_tpm_only = BucketState(
            entity_id="parent-1",
            resource="gpt-4",
            limit_name="tpm",
            tokens_milli=50_000_000,
            last_refill_ms=now_ms,
            capacity_milli=100_000_000,
            refill_amount_milli=100_000_000,
            refill_period_ms=60_000,
        )
        original_single = limiter._repository._speculative_consume_single

        async def mock_single(
            entity_id, resource, consume, ttl_seconds=None, shard_id=0, now_ms=None
        ):
            if entity_id == "child-1":
                return SpeculativeResult(
                    success=True,
                    buckets=[child_bucket],
                    cascade=True,
                    parent_id="parent-1",
                )
            if entity_id == "parent-1":
                return SpeculativeResult(success=False, old_buckets=[parent_old_tpm_only])
            return await original_single(entity_id, resource, consume, ttl_seconds)

        limiter._repository._speculative_consume_single = mock_single
        try:
            async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}) as lease:
                assert len(lease.entries) > 0
        finally:
            limiter._repository._speculative_consume_single = original_single

    async def test_nested_parent_only_acquire_exception_compensates(self, limiter):
        """Nested parent failure: exception during parent-only acquire compensates child."""
        await limiter.create_entity("parent-1")
        await limiter.create_entity("child-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 1000)])

        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass
        limiter._speculative_writes = True
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        now_ms = int(__import__("time").time() * 1000)
        child_bucket = BucketState(
            entity_id="child-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=900_000,
            last_refill_ms=now_ms,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )
        parent_old = BucketState(
            entity_id="parent-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=500_000,
            last_refill_ms=now_ms - 30_000,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )
        original_single = limiter._repository._speculative_consume_single
        original_parent_acquire = limiter._try_parent_only_acquire

        async def mock_single(
            entity_id, resource, consume, ttl_seconds=None, shard_id=0, now_ms=None
        ):
            if entity_id == "child-1":
                return SpeculativeResult(
                    success=True,
                    buckets=[child_bucket],
                    cascade=True,
                    parent_id="parent-1",
                )
            if entity_id == "parent-1":
                return SpeculativeResult(success=False, old_buckets=[parent_old])
            return await original_single(entity_id, resource, consume, ttl_seconds)

        async def mock_parent_acquire(*args, **kwargs):
            raise RuntimeError("simulated parent acquire failure")

        limiter._repository._speculative_consume_single = mock_single
        limiter._try_parent_only_acquire = mock_parent_acquire
        try:
            with pytest.raises(RateLimiterUnavailable):
                async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
                    pass
        finally:
            limiter._repository._speculative_consume_single = original_single
            limiter._try_parent_only_acquire = original_parent_acquire

    async def test_nested_parent_only_acquire_returns_none_compensates(self, limiter):
        """Nested parent failure: parent-only acquire returns None compensates child."""
        await limiter.create_entity("parent-1")
        await limiter.create_entity("child-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([Limit.per_minute("rpm", 1000)])

        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass
        limiter._speculative_writes = True
        async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}):
            pass

        now_ms = int(__import__("time").time() * 1000)
        child_bucket = BucketState(
            entity_id="child-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=900_000,
            last_refill_ms=now_ms,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )
        parent_old = BucketState(
            entity_id="parent-1",
            resource="gpt-4",
            limit_name="rpm",
            tokens_milli=500_000,
            last_refill_ms=now_ms - 30_000,
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )
        original_single = limiter._repository._speculative_consume_single
        original_parent_acquire = limiter._try_parent_only_acquire

        async def mock_single(
            entity_id, resource, consume, ttl_seconds=None, shard_id=0, now_ms=None
        ):
            if entity_id == "child-1":
                return SpeculativeResult(
                    success=True,
                    buckets=[child_bucket],
                    cascade=True,
                    parent_id="parent-1",
                )
            if entity_id == "parent-1":
                return SpeculativeResult(success=False, old_buckets=[parent_old])
            return await original_single(entity_id, resource, consume, ttl_seconds)

        async def mock_parent_acquire(*args, **kwargs):
            return None

        limiter._repository._speculative_consume_single = mock_single
        limiter._try_parent_only_acquire = mock_parent_acquire
        try:
            async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}) as lease:
                assert len(lease.entries) > 0
        finally:
            limiter._repository._speculative_consume_single = original_single
            limiter._try_parent_only_acquire = original_parent_acquire


class TestShardRetry:
    """Tests for shard retry and doubling in acquire flow."""

    async def test_acquire_retries_on_another_shard(self, limiter):
        """When one shard's app limit is exhausted, retry on another shard."""
        repo = limiter._repository
        ns = repo._namespace_id

        await limiter.create_entity("user-1")
        await limiter.set_system_defaults([Limit.per_minute("rpm", 100)])

        # Create buckets at shard 0 and shard 1
        now_ms = int(time.time() * 1000)
        for shard_id in range(2):
            states = [
                BucketState.from_limit("user-1", "gpt-4", Limit.per_minute("rpm", 100), now_ms),
            ]
            put_item = repo.build_composite_create(
                "user-1", "gpt-4", states, now_ms, shard_id=shard_id, shard_count=2
            )
            await repo.transact_write([put_item])

        # Pre-populate entity cache with shard_count=2
        repo._entity_cache[(ns, "user-1")] = (False, None, {"gpt-4": 2})

        # Exhaust shard 0's rpm tokens via direct speculative_consume_single
        for _ in range(100):
            await repo._speculative_consume_single("user-1", "gpt-4", {"rpm": 1}, shard_id=0)

        # Force shard_id=0 first, then let retry find shard 1
        limiter._speculative_writes = True
        with patch("zae_limiter.repository.random.randrange", return_value=0):
            async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}) as lease:
                rpm_entry = next(e for e in lease.entries if e.limit.name == "rpm")
                assert rpm_entry is not None

    async def test_acquire_doubles_shards_on_wcu_exhaustion(self, limiter):
        """When wcu is exhausted, shard_count doubles and acquire falls to slow path.

        The bucket holds a dripping limit, so the doubling is a raise (ADR-156,
        #821): the new shard is created by it, holding shard 0's surplus.
        """
        repo = limiter._repository
        ns = repo._namespace_id

        await limiter.create_entity("user-1")
        await limiter.set_system_defaults([Limit.per_minute("rpm", 100_000)])

        # Create bucket at shard 0 with shard_count=1
        now_ms = int(time.time() * 1000)
        states = [
            BucketState.from_limit("user-1", "gpt-4", Limit.per_minute("rpm", 100_000), now_ms),
        ]
        put_item = repo.build_composite_create(
            "user-1",
            "gpt-4",
            states,
            now_ms,
            shard_id=0,
            shard_count=1,
            **await owner_stamp(repo, "user-1"),
        )
        await repo.transact_write([put_item])

        # Pre-populate entity cache
        repo._entity_cache[(ns, "user-1")] = (False, None, {"gpt-4": 1})

        # Exhaust wcu tokens on shard 0 under sustained pressure: frozen, its
        # wcu never refills, so the drained balance means a hot partition (a
        # wcu that would refill takes the slow path instead, ADR-133)
        freeze_clock(repo)
        await exhaust_wcu(repo, "user-1", "gpt-4")

        # Now shard 0's wcu is exhausted. Acquire should:
        # 1. Detect wcu exhaustion
        # 2. Raise the bucket to 2 shards (ADR-156)
        # 3. Fall through to the slow path on the shard the raise created
        limiter._speculative_writes = True

        # Acquire should still succeed (falls to slow path which creates bucket)
        async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}) as lease:
            rpm_entry = next(e for e in lease.entries if e.limit.name == "rpm")
            assert rpm_entry is not None

        # Verify shard_count was bumped in entity cache
        cache_entry = repo._entity_cache[(ns, "user-1")]
        assert cache_entry[2]["gpt-4"] == 2

    async def test_retry_on_other_shard_returns_none_when_all_exhausted(self, limiter):
        """_retry_on_other_shard returns None when all shards are exhausted."""
        repo = limiter._repository
        ns = repo._namespace_id

        await limiter.create_entity("user-1")
        await limiter.set_system_defaults([Limit.per_minute("rpm", 1)])

        now_ms = int(time.time() * 1000)
        # Create 2 shards, each with only 1 rpm token
        for shard_id in range(2):
            states = [
                BucketState.from_limit("user-1", "gpt-4", Limit.per_minute("rpm", 1), now_ms),
            ]
            put_item = repo.build_composite_create(
                "user-1", "gpt-4", states, now_ms, shard_id=shard_id, shard_count=2
            )
            await repo.transact_write([put_item])

        repo._entity_cache[(ns, "user-1")] = (False, None, {"gpt-4": 2})

        # Exhaust rpm on both shards
        for shard_id in range(2):
            await repo._speculative_consume_single("user-1", "gpt-4", {"rpm": 1}, shard_id=shard_id)

        # Both shards exhausted, retry should return None and fall to slow path
        limiter._speculative_writes = True
        from zae_limiter.exceptions import RateLimitExceeded

        with pytest.raises(RateLimitExceeded):
            async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}):
                pass


class TestClientShardCreation:
    """The client slow path creates shard N>0 bucket items itself (issue #439).

    Before this, only the aggregator's ``propagate_shard_count`` (Path 2) ever
    wrote a shard N>0 item, so with ``--no-aggregator`` the GHSA-76rv write
    sharding mitigation never engaged: the slow path read and wrote shard 0
    regardless of which shard the speculative write had selected.

    Since #821 a dripping shard the slow path creates while others exist starts
    empty, and a ``wcu`` exhaustion raises the bucket, moving balance into the
    shards it creates (ADR-156). Seeds are fill instants carrying their owner's
    stamp, as the limiter writes them.
    """

    # Refill of 1 token/hour keeps refill out of every token assertion below.
    CAPACITY = 100_000

    @staticmethod
    async def _seed_shard0(limiter, shard_count: int, limit):
        repo = limiter._repository
        ns = repo._namespace_id
        await limiter.create_entity("user-1")
        await limiter.set_system_defaults([limit])
        now_ms = int(time.time() * 1000)
        states = [BucketState.from_limit("user-1", "gpt-4", limit, now_ms, shard_count)]
        await repo.transact_write(
            [
                repo.build_composite_create(
                    "user-1",
                    "gpt-4",
                    states,
                    now_ms,
                    shard_id=0,
                    shard_count=shard_count,
                    **await owner_stamp(repo, "user-1"),
                )
            ]
        )
        repo._entity_cache[(ns, "user-1")] = (False, None, {"gpt-4": shard_count})
        limiter._speculative_writes = True
        return repo

    @staticmethod
    async def _raw_item(repo, shard_id: int) -> dict | None:
        from zae_limiter import schema

        client = await repo._get_client()
        resp = await client.get_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(repo._namespace_id, "user-1", "gpt-4", shard_id)},
                "SK": {"S": schema.sk_state()},
            },
        )
        return resp.get("Item")

    @staticmethod
    def _n(item: dict, limit_name: str, field: str) -> int:
        from zae_limiter import schema

        return int(item[schema.bucket_attr(limit_name, field)]["N"])

    @staticmethod
    async def _raw_parent(repo) -> dict | None:
        from zae_limiter import schema

        client = await repo._get_client()
        resp = await client.get_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(repo._namespace_id, "parent-1", "gpt-4", 0)},
                "SK": {"S": schema.sk_state()},
            },
        )
        return resp.get("Item")

    @staticmethod
    async def _seed_shards(limiter, shard_count: int, limit, *, tokens_milli: int, rf_ms: int):
        """Create every shard 0..shard_count-1 at the same balance and rf."""
        repo = limiter._repository
        ns = repo._namespace_id
        await limiter.create_entity("user-1")
        await limiter.set_system_defaults([limit])
        owner = await owner_stamp(repo, "user-1")
        for shard_id in range(shard_count):
            state = BucketState.from_limit("user-1", "gpt-4", limit, rf_ms, shard_count)
            state.tokens_milli = tokens_milli
            await repo.transact_write(
                [
                    repo.build_composite_create(
                        "user-1",
                        "gpt-4",
                        [state],
                        rf_ms,
                        shard_id=shard_id,
                        shard_count=shard_count,
                        **owner,
                    )
                ]
            )
        repo._entity_cache[(ns, "user-1")] = (False, None, {"gpt-4": shard_count})
        return repo

    async def test_slow_path_refills_a_shard_to_its_effective_share(self, limiter):
        """The slow path must refill shard N toward capacity // shard_count.

        The bucket item stores undivided cp/ra (ADR-133 keeps that), so a
        refill that reads them verbatim tops every shard up to the full
        capacity after one idle window and the entity admits
        shard_count x capacity in steady state. Per-shard refill is what the
        aggregator's try_refill_bucket does; the client must match it.
        """
        from zae_limiter.exceptions import RateLimitExceeded

        limit = Limit.custom("rpm", 1000, refill_amount=1000, refill_period_seconds=60)
        now_ms = freeze_clock(limiter._repository)
        # Both shards drained two full refill windows ago
        repo = await self._seed_shards(limiter, 2, limit, tokens_milli=0, rf_ms=now_ms - 120_000)
        limiter._speculative_writes = False  # slow path only

        with patch("zae_limiter.repository.random.randrange", return_value=0):
            with pytest.raises(RateLimitExceeded):
                async with limiter.acquire("user-1", "gpt-4", {"rpm": 501}):
                    pass
            async with limiter.acquire("user-1", "gpt-4", {"rpm": 500}):
                pass
        with patch("zae_limiter.repository.random.randrange", return_value=1):
            async with limiter.acquire("user-1", "gpt-4", {"rpm": 500}):
                pass

        # 500 + 500 = the configured 1000, not 2 x 1000
        for shard_id in (0, 1):
            item = await self._raw_item(repo, shard_id)
            assert balance_milli(repo, item, "rpm", now_ms) == 0

    async def test_slow_path_creates_the_selected_shard(self, limiter):
        """BUCKET_MISSING on shard 1 creates shard 1; shard 0 is not touched.

        Created empty (ADR-156, #821): shard 0 already holds the bucket's
        balance, and a full shard 1 would add a share nothing paid for. The
        rejected pass still writes the create, so the shard exists to refill.
        """
        from zae_limiter import schema
        from zae_limiter.exceptions import RateLimitExceeded

        limit = Limit.custom("rpm", self.CAPACITY, refill_amount=1, refill_period_seconds=3600)
        repo = await self._seed_shard0(limiter, shard_count=2, limit=limit)
        now_ms = freeze_clock(repo)
        shard0_before = await self._raw_item(repo, 0)

        with patch("zae_limiter.repository.random.randrange", return_value=1):
            with pytest.raises(RateLimitExceeded):
                async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}):
                    pass

        shard1 = await self._raw_item(repo, 1)
        assert shard1 is not None, "the client slow path must create the shard it selected"
        assert shard1["shard_count"]["N"] == "2"
        cp_milli = self.CAPACITY * 1000
        assert balance_milli(repo, shard1, "rpm", now_ms) == 0
        # Stored limits stay undivided; only the token balance is per-shard
        assert self._n(shard1, "rpm", schema.BUCKET_FIELD_CP) == cp_milli
        assert self._n(shard1, "rpm", schema.BUCKET_FIELD_RA) == 1000
        # wcu is per-partition and is NOT divided, and a new shard's starts full
        assert (
            balance_milli(repo, shard1, schema.WCU_LIMIT_NAME, now_ms)
            == schema.WCU_LIMIT_CAPACITY * 1000
        )

        assert await self._raw_item(repo, 0) == shard0_before, (
            "shard 0 served nothing and must not be debited"
        )

    async def test_wcu_exhaustion_creates_the_new_shard(self, limiter):
        """After doubling, the slow path lands on the brand-new shard.

        The raise created it (ADR-156, #821), holding shard 0's balance above
        the new share, and trimmed shard 0 to that share.
        """
        from zae_limiter import schema

        limit = Limit.custom("rpm", self.CAPACITY, refill_amount=1, refill_period_seconds=3600)
        repo = await self._seed_shard0(limiter, shard_count=1, limit=limit)
        # Frozen, the drained wcu stays drained: a hot partition.
        now_ms = freeze_clock(repo)

        await exhaust_wcu(repo, "user-1", "gpt-4")
        cp_milli = self.CAPACITY * 1000
        shard0_before = balance_milli(repo, await self._raw_item(repo, 0), "rpm", now_ms)
        assert shard0_before == cp_milli - schema.WCU_LIMIT_CAPACITY * 1000
        moved = shard0_before - cp_milli // 2

        async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}) as lease:
            assert {e._shard_id for e in lease.entries} == {1}

        shard1 = await self._raw_item(repo, 1)
        assert shard1 is not None, "write sharding must engage without the aggregator"
        assert shard1["shard_count"]["N"] == "2"
        assert balance_milli(repo, shard1, "rpm", now_ms) == moved - 1000
        shard0_after = balance_milli(repo, await self._raw_item(repo, 0), "rpm", now_ms)
        assert shard0_after == cp_milli // 2, "the hot shard must not absorb the write"

        # The shard now exists, so the next acquire on it is a fast-path hit.
        slow_path_calls: list[int | None] = []
        original = limiter._do_acquire

        async def spy(*args, **kwargs):
            slow_path_calls.append(kwargs.get("shard_id"))
            return await original(*args, **kwargs)

        limiter._do_acquire = spy
        with patch("zae_limiter.repository.random.randrange", return_value=1):
            async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}) as lease:
                assert {e._shard_id for e in lease.entries} == {1}
        assert slow_path_calls == [], "a created shard must not BUCKET_MISSING-fallback"
        assert balance_milli(repo, await self._raw_item(repo, 1), "rpm", now_ms) == moved - 2000

    async def test_retry_on_a_missing_shard_creates_it(self, limiter):
        """Shard 0 drained, shard 1 never created: the retry's BUCKET_MISSING
        sends the slow path to shard 1 instead of fast-rejecting the caller.

        The slow path creates it empty (ADR-156, #821), so this request is
        still rejected, but by the pass that created the shard.
        """
        import random as _random

        from zae_limiter.exceptions import RateLimitExceeded

        limit = Limit.custom("rpm", 10, refill_amount=1, refill_period_seconds=3600)
        repo = await self._seed_shard0(limiter, shard_count=2, limit=limit)
        now_ms = freeze_clock(repo)
        await repo._speculative_consume_single("user-1", "gpt-4", {"rpm": 5}, shard_id=0)

        with (
            patch("zae_limiter.repository.random.randrange", return_value=0),
            patch.object(_random, "choice", lambda seq: seq[0]),
            pytest.raises(RateLimitExceeded),
        ):
            async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}):
                pass

        shard1 = await self._raw_item(repo, 1)
        assert shard1 is not None
        assert balance_milli(repo, shard1, "rpm", now_ms) == 0

    async def test_cold_cache_retry_sizes_the_new_shard_from_the_failure_image(self, limiter):
        """A failed speculative write never updates the entity cache, so with a
        cold cache the retry knows shard_count=2 (ALL_OLD) but the slow path
        used to size the new shard from the cache: full tokens, shard_count=1.
        The count observed on the failure image must reach the create.

        The shard is created empty (ADR-156, #821), so the request is rejected;
        the count it is stamped and expressed at is the observed one.
        """
        from zae_limiter.exceptions import RateLimitExceeded

        limit = Limit.custom("rpm", 10, refill_amount=1, refill_period_seconds=3600)
        repo = await self._seed_shard0(limiter, shard_count=2, limit=limit)
        now_ms = freeze_clock(repo)
        # Deliberately NOT seeding the entity cache
        del repo._entity_cache[(repo._namespace_id, "user-1")]
        await repo._speculative_consume_single("user-1", "gpt-4", {"rpm": 5}, shard_id=0)

        # Cold cache draws shard 0 (drained); the only untried shard is 1.
        with pytest.raises(RateLimitExceeded):
            async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}):
                pass

        shard1 = await self._raw_item(repo, 1)
        assert shard1 is not None
        assert shard1["shard_count"]["N"] == "2"
        assert balance_milli(repo, shard1, "rpm", now_ms) == 0

    async def test_child_compensation_credits_the_shard_that_was_debited(self, limiter):
        """Child succeeds speculatively on shard 3, parent is BUCKET_MISSING:
        the compensating credit must land on shard 3, not on shard 0. Crediting
        shard 0 leaves shard 3 double-debited and mints tokens on shard 0."""

        repo = limiter._repository
        ns = repo._namespace_id
        limit = Limit.custom("rpm", self.CAPACITY, refill_amount=1, refill_period_seconds=3600)
        await limiter.create_entity("parent-1")
        await limiter.create_entity("user-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([limit])
        now_ms = freeze_clock(repo)
        for shard_id in range(4):
            state = BucketState.from_limit("user-1", "gpt-4", limit, now_ms, shard_count=4)
            await repo.transact_write(
                [
                    repo.build_composite_create(
                        "user-1",
                        "gpt-4",
                        [state],
                        now_ms,
                        cascade=True,
                        parent_id="parent-1",
                        shard_id=shard_id,
                        shard_count=4,
                    )
                ]
            )
        # Warm cache -> parallel child+parent speculative path; no parent bucket yet
        repo._entity_cache[(ns, "user-1")] = (True, "parent-1", {"gpt-4": 4})
        limiter._speculative_writes = True
        share = self.CAPACITY * 1000 // 4
        shard0_before = await self._raw_item(repo, 0)

        with patch("zae_limiter.repository.random.randrange", return_value=3):
            async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}) as lease:
                assert {e._shard_id for e in lease.entries if e.entity_id == "user-1"} == {3}

        # One net debit on shard 3 (speculative debit, compensated, slow-path debit)
        shard3 = await self._raw_item(repo, 3)
        assert balance_milli(repo, shard3, "rpm", now_ms) == share - 1000
        assert await self._raw_item(repo, 0) == shard0_before, (
            "shard 0 served nothing; a credit here mints capacity"
        )

    async def _seed_cascade_child(self, limiter, limit, *, parent_tokens_milli: int):
        """Parent bucket at the given balance; child with 2 shards, shard 0 drained.

        The clock is frozen: a fill instant is read exactly at any instant
        (#821), so only a frozen one keeps every balance where it was written.
        """
        repo = limiter._repository
        now_ms = freeze_clock(repo)
        await limiter.create_entity("parent-1")
        await limiter.create_entity("user-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([limit])
        parent_state = BucketState.from_limit("parent-1", "gpt-4", limit, now_ms)
        parent_state.tokens_milli = parent_tokens_milli
        await repo.transact_write(
            [
                repo.build_composite_create(
                    "parent-1",
                    "gpt-4",
                    [parent_state],
                    now_ms,
                    **await owner_stamp(repo, "parent-1"),
                )
            ]
        )
        child_owner = await owner_stamp(repo, "user-1")
        for shard_id in range(2):
            state = BucketState.from_limit("user-1", "gpt-4", limit, now_ms, shard_count=2)
            if shard_id == 0:
                state.tokens_milli = 0
            await repo.transact_write(
                [
                    repo.build_composite_create(
                        "user-1",
                        "gpt-4",
                        [state],
                        now_ms,
                        cascade=True,
                        parent_id="parent-1",
                        shard_id=shard_id,
                        shard_count=2,
                        **child_owner,
                    )
                ]
            )
        limiter._speculative_writes = True
        return repo

    async def test_cascade_shard_retry_cannot_bypass_an_exhausted_parent(self, limiter):
        """Cold cache: child shard 0 drained, parent exhausted. The shard retry
        used to succeed on child shard 1 and hand back a child-only lease,
        admitting unbounded child traffic past the parent's limit."""
        from zae_limiter.exceptions import RateLimitExceeded

        limit = Limit.custom("rpm", self.CAPACITY, refill_amount=1, refill_period_seconds=3600)
        repo = await self._seed_cascade_child(limiter, limit, parent_tokens_milli=0)
        repo._entity_cache.pop((repo._namespace_id, "user-1"), None)

        with pytest.raises(RateLimitExceeded):
            async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}):
                pass

        share = self.CAPACITY * 1000 // 2
        shard1 = await self._raw_item(repo, 1)
        assert balance_milli(repo, shard1, "rpm", repo._now_ms()) == share, (
            "nothing may be consumed from the child when the parent rejects"
        )

    async def test_cascade_shard_retry_charges_the_parent(self, limiter):
        """Warm cache: the parallel parent debit was compensated after the
        child failed on shard 0 (where a refill would help, so no fast
        rejection); the shard retry must not then admit the child alone. The
        slow path commits child shard 1 and the parent together.

        Child shard 0 is a legacy item: a fill instant is read exactly (#821),
        so "a refill would help" only arises on one still stored as ``tk``.
        """
        from zae_limiter import schema

        # 1 token/s; child shard 0 was drained 100 s ago -> refill would help
        limit = Limit.custom("rpm", self.CAPACITY, refill_amount=3600, refill_period_seconds=3600)
        cp_milli = self.CAPACITY * 1000
        repo = await self._seed_cascade_child(limiter, limit, parent_tokens_milli=cp_milli)
        ns = repo._namespace_id
        await as_legacy(repo, "user-1", "gpt-4", 0)
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(ns, "user-1", "gpt-4", 0)},
                "SK": {"S": schema.sk_state()},
            },
            UpdateExpression="SET #rf = :rf",
            ExpressionAttributeNames={"#rf": schema.BUCKET_FIELD_RF},
            ExpressionAttributeValues={":rf": {"N": str(repo._now_ms() - 100_000)}},
        )
        repo._entity_cache[(ns, "user-1")] = (True, "parent-1", {"gpt-4": 2})

        with patch("zae_limiter.repository.random.randrange", return_value=0):
            async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}) as lease:
                assert {e.entity_id for e in lease.entries} == {"user-1", "parent-1"}

        parent = await repo.get_buckets("parent-1", resource="gpt-4", shard_id=0)
        assert next(b for b in parent if b.limit_name == "rpm").tokens_milli == cp_milli - 1000
        shard1 = await self._raw_item(repo, 1)
        assert balance_milli(repo, shard1, "rpm", repo._now_ms()) == cp_milli // 2 - 1000

    async def test_new_child_shard_survives_a_parent_rf_conflict(self, limiter):
        """Cascade slow path creating child shard 1 while the parent's rf lock
        is lost to a concurrent refill: the acquire must succeed and shard 1
        must exist afterwards (the Put is re-issued, not retried as a debit).

        On a quota since #821: a dripping shard 1 is created empty (ADR-156),
        and a lost lock on a debited fill instant re-plans the pass
        (``FillInstantLostError``) instead of taking the retry.
        """
        from zae_limiter import schema

        limit = Limit.quota("rpd", self.CAPACITY, cron="0 0 * * *")
        cp_milli = self.CAPACITY * 1000
        repo = await self._seed_cascade_child(limiter, limit, parent_tokens_milli=cp_milli)
        ns = repo._namespace_id
        # Child shard 1 must not exist yet: the slow path will create it
        client = await repo._get_client()
        await client.delete_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(ns, "user-1", "gpt-4", 1)},
                "SK": {"S": schema.sk_state()},
            },
        )
        repo._entity_cache[(ns, "user-1")] = (True, "parent-1", {"gpt-4": 2})

        original_transact = repo.transact_write
        bumped = False

        async def parent_refilled_first(items):
            nonlocal bumped
            # Child Put, parent update, the child's META check (ADR-150) and
            # its shard-0 guard (ADR-157).
            if not bumped and len(items) == 4:
                bumped = True
                # A concurrent refill moves the parent's rf; the transaction's
                # rf lock on the parent fails while the child's Put is innocent
                await client.update_item(
                    TableName=repo.table_name,
                    Key={
                        "PK": {"S": schema.pk_bucket(ns, "parent-1", "gpt-4", 0)},
                        "SK": {"S": schema.sk_state()},
                    },
                    UpdateExpression="SET #rf = :rf",
                    ExpressionAttributeNames={"#rf": schema.BUCKET_FIELD_RF},
                    ExpressionAttributeValues={":rf": {"N": str(repo._now_ms() + 5)}},
                )
            return await original_transact(items)

        repo.transact_write = parent_refilled_first
        with patch("zae_limiter.repository.random.randrange", return_value=1):
            async with limiter.acquire("user-1", "gpt-4", {"rpd": 1}) as lease:
                assert {e.entity_id for e in lease.entries} == {"user-1", "parent-1"}

        assert bumped
        shard1 = await self._raw_item(repo, 1)
        assert shard1 is not None, "the innocent Put must be re-issued after the rollback"
        # No sibling's grant covers slot 1, so it took a fresh share (ADR-145)
        assert self._n(shard1, "rpd", schema.BUCKET_FIELD_TK) == cp_milli // 2 - 1000
        parent = await self._raw_parent(repo)
        assert self._n(parent, "rpd", schema.BUCKET_FIELD_TK) == cp_milli - 1000

    async def test_parent_only_slow_path_reuses_the_parent_shard_it_judged(self, limiter):
        """The "refill would help" decision was made on the ALL_OLD image of
        the parent shard the speculative write hit; the parent-only slow path
        must read and debit that same shard rather than draw a new one.

        The parent shards are legacy items: a fill instant is read exactly
        (#821), so "a refill would help" only arises on one still stored as
        ``tk``.
        """
        repo = limiter._repository
        ns = repo._namespace_id
        # 1 token/s; both parent shards drained 100 s ago -> refill would help
        limit = Limit.custom("rpm", 100_000, refill_amount=3600, refill_period_seconds=3600)
        now_ms = freeze_clock(repo)
        await limiter.create_entity("parent-1")
        await limiter.create_entity("user-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([limit])
        for shard_id in range(2):
            state = BucketState.from_limit("parent-1", "gpt-4", limit, now_ms - 100_000, 2)
            state.tokens_milli = 0
            await repo.transact_write(
                [
                    repo.build_composite_create(
                        "parent-1",
                        "gpt-4",
                        [state],
                        now_ms - 100_000,
                        shard_id=shard_id,
                        shard_count=2,
                    )
                ]
            )
            await as_legacy(repo, "parent-1", "gpt-4", shard_id)
        child = BucketState.from_limit("user-1", "gpt-4", limit, now_ms)
        await repo.transact_write(
            [
                repo.build_composite_create(
                    "user-1",
                    "gpt-4",
                    [child],
                    now_ms,
                    cascade=True,
                    parent_id="parent-1",
                )
            ]
        )
        # Cold child cache -> sequential parent speculative; parent draws from 2
        repo._entity_cache.pop((ns, "user-1"), None)
        repo._entity_cache[(ns, "parent-1")] = (False, None, {"gpt-4": 2})
        limiter._speculative_writes = True

        parent_reads: list[int] = []
        original_fetch = limiter._fetch_entity_and_buckets

        async def spy(entity_id, resource, shard_id):
            if entity_id == "parent-1":
                parent_reads.append(shard_id)
            return await original_fetch(entity_id, resource, shard_id)

        limiter._fetch_entity_and_buckets = spy
        # First draw (parent speculative) -> shard 1; a second draw would give 0
        with patch("zae_limiter.repository.random.randrange", side_effect=[1, 0, 0]):
            async with limiter.acquire("user-1", "gpt-4", {"rpm": 10}) as lease:
                parent_entry = next(e for e in lease.entries if e.entity_id == "parent-1")
                assert parent_entry._shard_id == 1

        assert parent_reads == [1]
        shard0 = await repo.get_buckets("parent-1", resource="gpt-4", shard_id=0)
        assert next(b for b in shard0 if b.limit_name == "rpm").tokens_milli == 0, (
            "parent shard 0 was never judged and must not be written"
        )
        shard1 = await repo.get_buckets("parent-1", resource="gpt-4", shard_id=1)
        # 100 s at half of 1 token/s refilled 50, and the pass took 10
        assert next(b for b in shard1 if b.limit_name == "rpm").tokens_milli == 40_000

    async def test_reissued_put_that_loses_the_create_race_is_downgraded(self, limiter):
        """First transaction: parent rf conflict rolls back the innocent child
        Put. The Put is re-issued, but the aggregator creates the shard in
        between, so the retry transaction cancels on the Put. That must be
        downgraded to a consumption-only debit, not surfaced as a rejection.

        On a quota since #821, for the reasons
        ``test_new_child_shard_survives_a_parent_rf_conflict`` gives.
        """
        from zae_limiter import schema

        limit = Limit.quota("rpd", self.CAPACITY, cron="0 0 * * *")
        cp_milli = self.CAPACITY * 1000
        repo = await self._seed_cascade_child(limiter, limit, parent_tokens_milli=cp_milli)
        ns = repo._namespace_id
        client = await repo._get_client()
        await client.delete_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(ns, "user-1", "gpt-4", 1)},
                "SK": {"S": schema.sk_state()},
            },
        )
        repo._entity_cache[(ns, "user-1")] = (True, "parent-1", {"gpt-4": 2})

        original_transact = repo.transact_write
        calls = 0

        async def hostile_environment(items):
            nonlocal calls
            calls += 1
            if calls == 1:  # parent refilled concurrently -> rf lock lost
                await client.update_item(
                    TableName=repo.table_name,
                    Key={
                        "PK": {"S": schema.pk_bucket(ns, "parent-1", "gpt-4", 0)},
                        "SK": {"S": schema.sk_state()},
                    },
                    UpdateExpression="SET #rf = :rf",
                    ExpressionAttributeNames={"#rf": schema.BUCKET_FIELD_RF},
                    ExpressionAttributeValues={":rf": {"N": str(repo._now_ms() + 5)}},
                )
            elif calls == 2:  # aggregator Path 2 creates shard 1 first
                now_ms = repo._now_ms()
                state = BucketState.from_limit("user-1", "gpt-4", limit, now_ms, 2)
                await original_transact(
                    [
                        repo.build_composite_create(
                            "user-1", "gpt-4", [state], now_ms, shard_id=1, shard_count=2
                        )
                    ]
                )
            return await original_transact(items)

        repo.transact_write = hostile_environment
        with patch("zae_limiter.repository.random.randrange", return_value=1):
            async with limiter.acquire("user-1", "gpt-4", {"rpd": 1}) as lease:
                assert {e.entity_id for e in lease.entries} == {"user-1", "parent-1"}

        assert calls == 3
        shard1 = await self._raw_item(repo, 1)
        assert self._n(shard1, "rpd", schema.BUCKET_FIELD_TK) == cp_milli // 2 - 1000
        parent = await self._raw_parent(repo)
        assert self._n(parent, "rpd", schema.BUCKET_FIELD_TK) == cp_milli - 1000

    async def test_sharded_cascade_child_still_fast_rejects(self, limiter):
        """Refill would not help on the child's shard: reject from the ALL_OLD
        image with zero slow-path reads (as on main), compensating the parent
        debit that succeeded in parallel. The slow path is only for the case
        where refill would help."""
        from zae_limiter.exceptions import RateLimitExceeded

        limit = Limit.custom("rpm", self.CAPACITY, refill_amount=1, refill_period_seconds=3600)
        cp_milli = self.CAPACITY * 1000
        repo = await self._seed_cascade_child(limiter, limit, parent_tokens_milli=cp_milli)
        repo._entity_cache[(repo._namespace_id, "user-1")] = (True, "parent-1", {"gpt-4": 2})

        reads = AsyncMock(side_effect=AssertionError("slow path must not read"))
        with (
            patch.object(repo, "batch_get_entity_and_buckets", reads),
            patch("zae_limiter.repository.random.randrange", return_value=0),
        ):
            with pytest.raises(RateLimitExceeded):
                async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}):
                    pass

        reads.assert_not_called()
        parent = await repo.get_buckets("parent-1", resource="gpt-4", shard_id=0)
        assert next(b for b in parent if b.limit_name == "rpm").tokens_milli == cp_milli

    async def test_available_sums_every_shard(self, limiter):
        """available() must report the entity's total across shards, not the
        balance of shard 0 alone (which now holds at most capacity // N)."""
        limit = Limit.custom("rpm", 100, refill_amount=1, refill_period_seconds=3600)
        now_ms = int(time.time() * 1000)
        repo = await self._seed_shards(limiter, 2, limit, tokens_milli=50_000, rf_ms=now_ms)
        # A drained bucket for another resource must not leak into the sum
        other = BucketState.from_limit("user-1", "other", limit, now_ms)
        other.tokens_milli = 0
        await repo.transact_write([repo.build_composite_create("user-1", "other", [other], now_ms)])

        # Immune to clock drift (#503) without a pin: `refill_amount=1` over an
        # hour is one token per 3600 s, so the drained "other" bucket stays at
        # 0. The two 100s are the capacity ceiling, where refill clamps.
        assert await limiter.available("user-1", "gpt-4") == {"rpm": 100}
        assert await limiter.available("user-1", "other") == {"rpm": 0}
        assert await limiter.available("user-1", "unused") == {"rpm": 100}

    async def test_missing_parent_shard_is_created_where_the_fast_path_looked(self, limiter):
        """Parent cache says 2 shards; the speculative parent write hit shard 1
        and found it missing. The slow path must create parent shard 1, not
        draw a fresh parent shard (which could be 0).

        A shard created at a count above 1 starts empty (ADR-156, #821), so
        the request is rejected; the rejected pass still writes the create.
        """
        from zae_limiter import schema
        from zae_limiter.exceptions import RateLimitExceeded

        repo = limiter._repository
        ns = repo._namespace_id
        limit = Limit.custom("rpm", self.CAPACITY, refill_amount=1, refill_period_seconds=3600)
        now_ms = freeze_clock(repo)
        await limiter.create_entity("parent-1")
        await limiter.create_entity("user-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([limit])
        child = BucketState.from_limit("user-1", "gpt-4", limit, now_ms)
        await repo.transact_write(
            [
                repo.build_composite_create(
                    "user-1",
                    "gpt-4",
                    [child],
                    now_ms,
                    cascade=True,
                    parent_id="parent-1",
                )
            ]
        )
        # The parent's shard 0 exists and says 2 shards: a shard N>0 is only
        # created beside a shard 0 that holds a count above N (ADR-157).
        parent_state = BucketState.from_limit("parent-1", "gpt-4", limit, now_ms)
        await repo.transact_write(
            [
                repo.build_composite_create(
                    "parent-1", "gpt-4", [parent_state], now_ms, shard_count=2
                )
            ]
        )
        child_before = await self._raw_item(repo, 0)
        # Cold child cache -> sequential parent speculative; parent draws from 2
        repo._entity_cache.pop((ns, "user-1"), None)
        repo._entity_cache[(ns, "parent-1")] = (False, None, {"gpt-4": 2})
        limiter._speculative_writes = True

        # First draw (parent speculative) -> shard 1; a re-draw would give 0
        with (
            patch("zae_limiter.repository.random.randrange", side_effect=[1, 0, 0]),
            pytest.raises(RateLimitExceeded) as exc_info,
        ):
            async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}):
                pass
        assert {s.entity_id for s in exc_info.value.violations} == {"parent-1"}
        child_after = await self._raw_item(repo, 0)
        assert balance_milli(repo, child_after, "rpm", now_ms) == balance_milli(
            repo, child_before, "rpm", now_ms
        ), "the child is refunded: nothing a rejected request asked for is debited"

        client = await repo._get_client()
        for shard_id, expect in ((1, True), (0, True)):
            resp = await client.get_item(
                TableName=repo.table_name,
                Key={
                    "PK": {"S": schema.pk_bucket(ns, "parent-1", "gpt-4", shard_id)},
                    "SK": {"S": schema.sk_state()},
                },
            )
            assert ("Item" in resp) is expect, f"parent shard {shard_id}"
        item1 = await client.get_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(ns, "parent-1", "gpt-4", 1)},
                "SK": {"S": schema.sk_state()},
            },
        )
        assert item1["Item"]["shard_count"]["N"] == "2"

    @staticmethod
    async def _drain_wcu(repo, shard_id: int, rf_ms: int) -> None:
        """Zero the wcu balance on a shard and pin the shared rf."""
        await drain_wcu_at(repo, "user-1", "gpt-4", shard_id, rf_ms)

    async def test_slow_path_refills_wcu_as_an_undeclared_carrier(self, limiter):
        """Without the aggregator nobody refilled wcu. The slow path must refill
        it from its stored ra/rp like any undeclared limit — never gated,
        never a status, never visible through the lease.

        On a legacy item: a fill instant reads its refill exactly at any
        instant (#821), so only a ``wcu`` still stored as ``tk`` needs the
        pass, which converts it.
        """
        from zae_limiter import schema

        limit = Limit.custom("rpm", self.CAPACITY, refill_amount=1, refill_period_seconds=3600)
        now_ms = freeze_clock(limiter._repository)
        repo = await self._seed_shards(
            limiter, 1, limit, tokens_milli=self.CAPACITY * 1000, rf_ms=now_ms
        )
        await as_legacy(repo, "user-1", "gpt-4")
        await self._drain_wcu(repo, 0, now_ms - 2_000)  # two wcu refill windows ago
        limiter._speculative_writes = False

        async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}) as lease:
            assert lease.consumed == {"rpm": 1}
            assert {e.limit.name for e in lease.entries if e._declared} == {"rpm"}

        item = await self._raw_item(repo, 0)
        assert schema.bucket_attr(schema.WCU_LIMIT_NAME, schema.BUCKET_FIELD_FI) in item
        assert (
            balance_milli(repo, item, schema.WCU_LIMIT_NAME, now_ms)
            == schema.WCU_LIMIT_CAPACITY * 1000
        )

    async def test_exhausted_wcu_that_would_refill_does_not_double(self, limiter):
        """wcu exhausted an instant ago is not a hot partition: the image's
        refill would restore it, so take the slow path on the same shard
        (which refills wcu) instead of doubling toward the cap.

        On a legacy item, for the reason the test above gives: a ``wcu`` stored
        as a fill instant is not exhausted once its refill has restored it.
        """
        from zae_limiter import schema

        limit = Limit.custom("rpm", self.CAPACITY, refill_amount=1, refill_period_seconds=3600)
        now_ms = freeze_clock(limiter._repository)
        repo = await self._seed_shards(
            limiter, 1, limit, tokens_milli=self.CAPACITY * 1000, rf_ms=now_ms
        )
        await as_legacy(repo, "user-1", "gpt-4")
        await self._drain_wcu(repo, 0, now_ms - 2_000)
        ns = repo._namespace_id

        async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}) as lease:
            assert {e._shard_id for e in lease.entries} == {0}

        assert repo._entity_cache[(ns, "user-1")][2]["gpt-4"] == 1, "no doubling"
        assert await self._raw_item(repo, 1) is None
        item = await self._raw_item(repo, 0)
        assert schema.bucket_attr(schema.WCU_LIMIT_NAME, schema.BUCKET_FIELD_FI) in item
        assert (
            balance_milli(repo, item, schema.WCU_LIMIT_NAME, now_ms)
            == schema.WCU_LIMIT_CAPACITY * 1000
        )
        assert balance_milli(repo, item, "rpm", now_ms) == self.CAPACITY * 1000 - 1000

    async def test_rejected_acquire_never_doubles_the_shard_count(self, limiter):
        """The non-cascade twin of #474 (issue #480): a doubling on the way to a
        rejection is a pure side effect. `BOTH_EXHAUSTED` means the reserved wcu
        *and* a declared limit are drained, so the acquire is about to raise —
        nothing then creates or reads the shard the doubling hands back. Repeat
        it once per rejection and an entity sitting at its limit walks from 1 to
        MAX_SHARD_COUNT (``_learn_shard_count`` is monotonic, nothing shrinks
        it), after which every shard's share is `capacity // 32` forever and any
        request above that is unadmittable on every shard (#475)."""
        from zae_limiter import schema
        from zae_limiter.exceptions import RateLimitExceeded

        limit = Limit.custom("rpm", self.CAPACITY, refill_amount=1, refill_period_seconds=3600)
        now_ms = freeze_clock(limiter._repository)
        # rpm drained and refilling once an hour, wcu drained on the frozen
        # clock: this is BOTH_EXHAUSTED with no refill in reach on either limit.
        repo = await self._seed_shards(limiter, 1, limit, tokens_milli=0, rf_ms=now_ms)
        ns = repo._namespace_id
        await self._drain_wcu(repo, 0, now_ms)

        for _ in range(3):
            with pytest.raises(RateLimitExceeded):
                async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}):
                    pass

        assert repo._entity_cache[(ns, "user-1")][2]["gpt-4"] == 1
        item = await self._raw_item(repo, 0)
        assert item["shard_count"]["N"] == "1", "a rejected acquire must not shard the entity"
        assert await self._raw_item(repo, 1) is None
        assert balance_milli(repo, item, schema.WCU_LIMIT_NAME, now_ms) == 0

    async def test_wcu_exhaustion_with_room_to_admit_still_doubles(self, limiter):
        """The other half of the #480 gate, and the GHSA-76rv mitigation itself:
        the *same* drained wcu on an entity whose declared limit can still admit
        must double and move off the hot shard. Differs from the test above in
        one input — the rpm balance.

        The doubling is a raise (ADR-156, #821): shard 1 is created by it,
        holding shard 0's balance above the new share. The frozen clock keeps
        the drained wcu drained.
        """
        limit = Limit.custom("rpm", self.CAPACITY, refill_amount=1, refill_period_seconds=3600)
        now_ms = freeze_clock(limiter._repository)
        repo = await self._seed_shards(
            limiter, 1, limit, tokens_milli=self.CAPACITY * 1000, rf_ms=now_ms
        )
        ns = repo._namespace_id
        await self._drain_wcu(repo, 0, now_ms)

        async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}) as lease:
            assert {e._shard_id for e in lease.entries} == {1}

        assert repo._entity_cache[(ns, "user-1")][2]["gpt-4"] == 2
        shard1 = await self._raw_item(repo, 1)
        assert shard1 is not None, "the hot shard's wcu must still spread the entity"
        assert shard1["shard_count"]["N"] == "2"
        assert balance_milli(repo, shard1, "rpm", now_ms) == self.CAPACITY * 1000 // 2 - 1000

    async def test_create_race_lost_to_aggregator_consumes_once(self, limiter):
        """If another writer wins the create, the client debits the bucket it
        created: one debit, no over-admission, no second fallback.

        Since #821 the race is on the bucket's first shard: a dripping shard
        N>0 the slow path creates starts empty (ADR-156), and the aggregator no
        longer clones one. The lost create re-plans from a fresh read
        (``FillInstantLostError``) instead of taking the consumption-only retry.
        """
        limit = Limit.custom("rpm", self.CAPACITY, refill_amount=1, refill_period_seconds=3600)
        repo = limiter._repository
        await limiter.create_entity("user-1")
        await limiter.set_system_defaults([limit])
        now_ms = freeze_clock(repo)
        limiter._speculative_writes = True
        cp_milli = self.CAPACITY * 1000

        original_transact = repo.transact_write
        raced = False

        async def another_writer_wins(items):
            nonlocal raced
            if not raced and any("Put" in item for item in items):
                raced = True
                # A concurrent first acquire creates the bucket full
                state = BucketState.from_limit("user-1", "gpt-4", limit, now_ms)
                await original_transact(
                    [
                        repo.build_composite_create(
                            "user-1",
                            "gpt-4",
                            [state],
                            now_ms,
                            **await owner_stamp(repo, "user-1"),
                        )
                    ]
                )
            return await original_transact(items)

        repo.transact_write = another_writer_wins
        async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}) as lease:
            assert {e._shard_id for e in lease.entries} == {0}

        assert raced
        shard0 = await self._raw_item(repo, 0)
        assert balance_milli(repo, shard0, "rpm", now_ms) == cp_milli - 1000

    async def test_bump_lost_race_still_moves_off_the_hot_shard(self, limiter):
        """If another client doubled first, our conditional bump loses. The
        loser must learn the winner's shard_count from the failed write's
        ALL_OLD image and draw from the newly added range, not cache its own
        stale count and land back on the exhausted shard 0.

        The doubling is a raise (ADR-156, #821), whose loser learns the
        winner's count from the shard it stores.
        """
        limit = Limit.custom("rpm", self.CAPACITY, refill_amount=1, refill_period_seconds=3600)
        repo = await self._seed_shard0(limiter, shard_count=1, limit=limit)
        ns = repo._namespace_id
        freeze_clock(repo)
        await exhaust_wcu(repo, "user-1", "gpt-4")

        original_raise = repo.raise_shards

        async def winner_raises_first(entity_id, resource, current_count):
            # The concurrent winner lands 1 -> 2 just before our raise
            assert await original_raise(entity_id, resource, current_count) == 2
            repo._entity_cache[(ns, "user-1")] = (False, None, {"gpt-4": current_count})
            return await original_raise(entity_id, resource, current_count)

        repo.raise_shards = winner_raises_first

        slow_path_shards: list[int | None] = []
        original_do_acquire = limiter._do_acquire

        async def spy(*args, **kwargs):
            slow_path_shards.append(kwargs.get("shard_id"))
            return await original_do_acquire(*args, **kwargs)

        limiter._do_acquire = spy
        async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}) as lease:
            assert {e._shard_id for e in lease.entries} == {1}

        assert slow_path_shards == [1], "the loser must draw from range(old=1, new=2)"
        assert repo._entity_cache[(ns, "user-1")][2]["gpt-4"] == 2
        shard1 = await self._raw_item(repo, 1)
        assert shard1 is not None and shard1["shard_count"]["N"] == "2"

    async def test_bump_without_increase_stays_on_the_selected_shard(self, limiter):
        """If the bump cannot report a larger count (shard 0 vanished between
        the failed write and the bump), there is no new range to draw from;
        the slow path keeps the shard it already selected.

        The bucket holds a dripping limit, so it is the raise that reports no
        larger count (ADR-156, #821), as it does when it gives up.
        """

        limit = Limit.custom("rpm", self.CAPACITY, refill_amount=1, refill_period_seconds=3600)
        repo = await self._seed_shard0(limiter, shard_count=1, limit=limit)
        freeze_clock(repo)
        await exhaust_wcu(repo, "user-1", "gpt-4")
        repo.raise_shards = AsyncMock(return_value=1)

        slow_path_shards: list[int | None] = []
        original_do_acquire = limiter._do_acquire

        async def spy(*args, **kwargs):
            slow_path_shards.append(kwargs.get("shard_id"))
            return await original_do_acquire(*args, **kwargs)

        limiter._do_acquire = spy
        async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}) as lease:
            assert {e._shard_id for e in lease.entries} == {0}
        assert slow_path_shards == [0]

    async def test_cascade_slow_path_reads_parent_shard_without_batch_support(
        self, limiter, monkeypatch
    ):
        """The sequential get_buckets fallback carries the parent's shard too."""
        from zae_limiter.models import BackendCapabilities

        await limiter.create_entity("parent-1")
        await limiter.create_entity("child-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults(
            [Limit.custom("rpm", 100, refill_amount=1, refill_period_seconds=3600)]
        )
        monkeypatch.setattr(
            limiter._repository,
            "_capabilities",
            BackendCapabilities(
                supports_audit_logging=True,
                supports_usage_snapshots=True,
                supports_infrastructure_management=True,
                supports_change_streams=True,
                supports_batch_operations=False,
            ),
        )

        for _ in range(2):  # create, then read back existing buckets via get_buckets
            async with limiter.acquire("child-1", "gpt-4", {"rpm": 1}) as lease:
                by_entity = {e.entity_id: e._shard_id for e in lease.entries}
                assert by_entity == {"child-1": 0, "parent-1": 0}

        parent = await limiter._repository.get_buckets("parent-1", "gpt-4", shard_id=0)
        assert next(b for b in parent if b.limit_name == "rpm").tokens_milli == 98_000


class TestCascadeParentSharding:
    """The parallel cascade fast path must shard the parent too (issue #474).

    ``speculative_consume`` drew the child's shard from the entity cache but
    called the parent's ``_speculative_consume_single`` with the default
    ``shard_id=0``. A high-fanout cascade parent — the exact case write
    sharding exists to protect (GHSA-76rv, issue #116) — therefore kept every
    warm-path write on parent shard 0 no matter how far its ``shard_count``
    had been doubled, while the slow path (#466) drew the parent's shard from
    its cached count: the two paths disagreed about which parent shard holds
    the tokens.
    """

    CAPACITY = 100_000

    @staticmethod
    def _n(item: dict, limit_name: str, field: str) -> int:
        from zae_limiter import schema

        return int(item[schema.bucket_attr(limit_name, field)]["N"])

    @staticmethod
    async def _raw_item(repo, entity_id: str, shard_id: int) -> dict | None:
        from zae_limiter import schema

        client = await repo._get_client()
        resp = await client.get_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(repo._namespace_id, entity_id, "gpt-4", shard_id)},
                "SK": {"S": schema.sk_state()},
            },
        )
        return resp.get("Item")

    @staticmethod
    async def _drain_wcu(repo, entity_id: str, shard_id: int) -> None:
        """Zero this shard's wcu as of now.

        A drained balance that refill cannot restore is what the client reads
        as a hot partition (ADR-133); the stock 1000/s rate would restore a
        write on any elapsed millisecond, so every test here runs on the clock
        ``_seed`` freezes. ``rf`` is shared by every limit on the item, so
        pinning it to now also freezes the app limits.
        """
        await drain_wcu_at(repo, entity_id, "gpt-4", shard_id, repo._now_ms())

    async def _seed(
        self,
        limiter,
        limit,
        *,
        parent_shard_count: int,
        parent_shards=(0,),
        parent_tokens_milli: int | None = None,
        parent_rf_ms: int | None = None,
    ):
        """Child on a single shard; parent with ``parent_shard_count`` shards.

        Only ``parent_shards`` exist as items, so a draw onto another one is a
        ``BUCKET_MISSING`` the slow path has to create. The child's cache entry
        is warm, which is what selects the parallel cascade path. Every bucket
        is a fill instant carrying its owner's stamp, as the limiter writes it
        since #821, and the clock is frozen: a fill instant is read exactly at
        any instant, so only a frozen clock keeps a balance where it was put.
        """
        repo = limiter._repository
        ns = repo._namespace_id
        now_ms = freeze_clock(repo)
        rf_ms = parent_rf_ms if parent_rf_ms is not None else now_ms
        await limiter.create_entity("parent-1")
        await limiter.create_entity("user-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([limit])
        parent_owner = await owner_stamp(repo, "parent-1")
        for shard_id in parent_shards:
            state = BucketState.from_limit("parent-1", "gpt-4", limit, rf_ms, parent_shard_count)
            if parent_tokens_milli is not None:
                state.tokens_milli = parent_tokens_milli
            await repo.transact_write(
                [
                    repo.build_composite_create(
                        "parent-1",
                        "gpt-4",
                        [state],
                        rf_ms,
                        shard_id=shard_id,
                        shard_count=parent_shard_count,
                        **parent_owner,
                    )
                ]
            )
        child = BucketState.from_limit("user-1", "gpt-4", limit, now_ms)
        await repo.transact_write(
            [
                repo.build_composite_create(
                    "user-1",
                    "gpt-4",
                    [child],
                    now_ms,
                    cascade=True,
                    parent_id="parent-1",
                    **await owner_stamp(repo, "user-1"),
                )
            ]
        )
        repo._entity_cache[(ns, "user-1")] = (True, "parent-1", {"gpt-4": 1})
        repo._entity_cache[(ns, "parent-1")] = (False, None, {"gpt-4": parent_shard_count})
        limiter._speculative_writes = True
        return repo

    async def test_parallel_cascade_debits_the_parents_own_shard(self, limiter):
        """The parent's shard comes from the parent's cached shard_count, drawn
        exactly once — not from the child's, and never hardcoded to 0."""

        limit = Limit.custom("rpm", self.CAPACITY, refill_amount=1, refill_period_seconds=3600)
        repo = await self._seed(limiter, limit, parent_shard_count=4, parent_shards=range(4))
        share = self.CAPACITY * 1000 // 4

        # The child's cached count is 1, so the single draw is the parent's.
        with patch("zae_limiter.repository.random.randrange", side_effect=[3]):
            async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}) as lease:
                parent_entry = next(e for e in lease.entries if e.entity_id == "parent-1")
                assert parent_entry._shard_id == 3

        now_ms = repo._now_ms()
        item3 = await self._raw_item(repo, "parent-1", 3)
        assert balance_milli(repo, item3, "rpm", now_ms) == share - 1000
        item0 = await self._raw_item(repo, "parent-1", 0)
        assert balance_milli(repo, item0, "rpm", now_ms) == share, (
            "parent shard 0 must not absorb every cascade write"
        )

    async def test_parallel_cascade_spreads_the_parent_across_its_shards(self, limiter):
        """Unpatched, repeated cascade acquires must reach more than one parent
        shard: shard 0 alone is the hot partition sharding exists to avoid."""
        limit = Limit.custom("rpm", self.CAPACITY, refill_amount=1, refill_period_seconds=3600)
        repo = await self._seed(limiter, limit, parent_shard_count=4, parent_shards=range(4))

        parent_shards: set[int] = set()
        original = repo._speculative_consume_single

        async def spy(entity_id, resource, consume, ttl_seconds=None, shard_id=0, now_ms=None):
            if entity_id == "parent-1":
                parent_shards.add(shard_id)
            return await original(entity_id, resource, consume, ttl_seconds, shard_id=shard_id)

        repo._speculative_consume_single = spy
        for _ in range(24):
            async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}):
                pass

        assert parent_shards <= {0, 1, 2, 3}
        assert len(parent_shards) > 1, "every parent write landed on one shard"

    async def test_compensation_credits_the_parent_shard_that_was_debited(self, limiter):
        """The child fails while the parent's parallel debit succeeded: the
        compensating credit must go back to the parent shard that was debited."""
        from zae_limiter import schema

        limit = Limit.custom("rpm", self.CAPACITY, refill_amount=1, refill_period_seconds=3600)
        repo = await self._seed(limiter, limit, parent_shard_count=4, parent_shards=range(4))
        # Drain the child: its speculative write fails and refill cannot help
        await repo._speculative_consume_single(
            "user-1", "gpt-4", {"rpm": self.CAPACITY}, shard_id=0
        )
        # As if another process drained it: this process has not seen the
        # drain, so it writes child and parent (ADR-147 would otherwise reject
        # locally from the drain's image and write neither).
        repo._rejection_cache.clear()
        share = self.CAPACITY * 1000 // 4

        with patch("zae_limiter.repository.random.randrange", side_effect=[2]):
            with pytest.raises(RateLimitExceeded):
                async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}):
                    pass

        # rpm is debited and credited back on the same shard, so the wcu the
        # debit spent (and compensation never returns) is the fingerprint of
        # which parent shard the pair of writes hit.
        now_ms = repo._now_ms()
        shard2 = await self._raw_item(repo, "parent-1", 2)
        assert balance_milli(repo, shard2, "rpm", now_ms) == share
        assert balance_milli(repo, shard2, schema.WCU_LIMIT_NAME, now_ms) == (
            (schema.WCU_LIMIT_CAPACITY - 1) * 1000
        )
        shard0 = await self._raw_item(repo, "parent-1", 0)
        assert balance_milli(repo, shard0, schema.WCU_LIMIT_NAME, now_ms) == (
            schema.WCU_LIMIT_CAPACITY * 1000
        )

    async def test_parent_only_fallback_reuses_the_drawn_parent_shard(self, limiter):
        """The "refill would help" decision was made on the ALL_OLD image of
        the parent shard the parallel write hit; the parent-only slow path must
        read and debit that same shard rather than draw a new one.

        The parent shards are legacy items: a fill instant is read exactly
        (#821), so "a refill would help" only arises on one still stored as
        ``tk``.
        """
        from zae_limiter import schema

        # 1 token/s; every parent shard was drained 100 s ago -> refill helps
        limit = Limit.custom("rpm", self.CAPACITY, refill_amount=3600, refill_period_seconds=3600)
        now_ms = int(time.time() * 1000)
        repo = await self._seed(
            limiter,
            limit,
            parent_shard_count=4,
            parent_shards=range(4),
            parent_tokens_milli=0,
            parent_rf_ms=now_ms - 100_000,
        )
        for shard_id in range(4):
            await as_legacy(repo, "parent-1", "gpt-4", shard_id)

        parent_reads: list[int] = []
        original_fetch = limiter._fetch_entity_and_buckets

        async def spy(entity_id, resource, shard_id):
            if entity_id == "parent-1":
                parent_reads.append(shard_id)
            return await original_fetch(entity_id, resource, shard_id)

        limiter._fetch_entity_and_buckets = spy
        with patch("zae_limiter.repository.random.randrange", side_effect=[2]):
            async with limiter.acquire("user-1", "gpt-4", {"rpm": 10}) as lease:
                parent_entry = next(e for e in lease.entries if e.entity_id == "parent-1")
                assert parent_entry._shard_id == 2

        assert parent_reads == [2]
        item2 = await self._raw_item(repo, "parent-1", 2)
        assert balance_milli(repo, item2, "rpm", repo._now_ms()) > 0
        item0 = await self._raw_item(repo, "parent-1", 0)
        assert self._n(item0, "rpm", schema.BUCKET_FIELD_TK) == 0, (
            "a parent shard the fast path never judged must not be written"
        )

    async def test_learning_the_parent_keeps_its_cascade_metadata(self, limiter):
        """Growing the parent's shard_count must not rewrite its cascade
        metadata. A parent shard created by a *child's* cascade slow path is
        stamped ``cascade=False, parent_id=None`` (`_do_acquire` only
        denormalizes the acquiring entity's own flags), so learning
        ``meta`` from such an item downgrades the parent's cache entry and the
        next ``acquire(parent)`` silently stops debiting the grandparent for
        the life of the process — ``_entity_cache`` has no TTL."""

        repo = limiter._repository
        ns = repo._namespace_id
        now_ms = freeze_clock(repo)
        limit = Limit.custom("rpm", self.CAPACITY, refill_amount=1, refill_period_seconds=3600)
        await limiter.create_entity("grandparent-1")
        await limiter.create_entity("parent-1", parent_id="grandparent-1", cascade=True)
        await limiter.create_entity("user-1", parent_id="parent-1", cascade=True)
        await limiter.set_system_defaults([limit])
        limiter._speculative_writes = True

        # The parent's own acquire creates its shard 0 (stamped cascade=True)
        # plus the grandparent's, and caches (cascade=True, "grandparent-1")
        # from the authoritative entity META record.
        async with limiter.acquire("parent-1", "gpt-4", {"rpm": 1}):
            pass
        assert repo._entity_cache[(ns, "parent-1")][:2] == (True, "grandparent-1")
        # One child acquire to warm the child's cache for the parallel path
        async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}):
            pass

        # Parent shard 1 as a pre-#684 child's cascade slow path created it: no
        # cascade flag, no parent_id. The parent's cached count grows to cover
        # it. A legacy item, as every such stamp is (#821): a slow pass that
        # converts an item to fill instants re-stamps its owner from META.
        state = BucketState.from_limit("parent-1", "gpt-4", limit, now_ms, 2)
        await repo.transact_write(
            [
                repo.build_composite_create(
                    "parent-1", "gpt-4", [state], now_ms, shard_id=1, shard_count=2
                )
            ]
        )
        await as_legacy(repo, "parent-1", "gpt-4", 1)
        repo._entity_cache[(ns, "parent-1")] = (True, "grandparent-1", {"gpt-4": 2})

        with patch("zae_limiter.repository.random.randrange", return_value=1):
            # Warm cascade acquire drawing the parent's shard 1
            async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}):
                pass
            assert repo._entity_cache[(ns, "parent-1")][:2] == (True, "grandparent-1"), (
                "a bucket item must not rewrite the parent's cascade metadata"
            )

            before = balance_milli(
                repo, await self._raw_item(repo, "grandparent-1", 0), "rpm", now_ms
            )
            async with limiter.acquire("parent-1", "gpt-4", {"rpm": 1}) as lease:
                assert "grandparent-1" in {e.entity_id for e in lease.entries}
        after = balance_milli(repo, await self._raw_item(repo, "grandparent-1", 0), "rpm", now_ms)
        assert after == before - 1000, "the grandparent must still be debited"

    async def test_exhausted_parent_shard_does_not_pin_the_slow_path(self, limiter):
        """An exhausted parent shard must not be handed to the slow path. Each
        shard holds its own share and ADR-134 re-picks on every call, so
        re-drawing can admit where the drawn shard could not — pinning turns a
        recoverable cascade into a rejection (here: 3 of the parent's 4 shards
        are full)."""
        from zae_limiter import schema

        # 1 token/s
        limit = Limit.custom("rpm", self.CAPACITY, refill_amount=3600, refill_period_seconds=3600)
        now_ms = int(time.time() * 1000)
        repo = await self._seed(limiter, limit, parent_shard_count=4, parent_shards=range(4))
        ns = repo._namespace_id
        # Legacy items: a fill instant is read exactly (#821), so "a refill
        # would help" only arises on one still stored as `tk`.
        await as_legacy(repo, "parent-1", "gpt-4", 2)
        await as_legacy(repo, "user-1", "gpt-4", 0)
        client = await repo._get_client()
        # Parent shard 2 drained just now: refill cannot rescue it
        await client.update_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(ns, "parent-1", "gpt-4", 2)},
                "SK": {"S": schema.sk_state()},
            },
            UpdateExpression="SET #tk = :zero, #rf = :now",
            ExpressionAttributeNames={
                "#tk": schema.bucket_attr("rpm", schema.BUCKET_FIELD_TK),
                "#rf": schema.BUCKET_FIELD_RF,
            },
            ExpressionAttributeValues={":zero": {"N": "0"}, ":now": {"N": str(now_ms)}},
        )
        # Child drained 100 s ago: its own refill would help, so the child
        # failure falls through to the slow path instead of fast-rejecting
        await client.update_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(ns, "user-1", "gpt-4", 0)},
                "SK": {"S": schema.sk_state()},
            },
            UpdateExpression="SET #tk = :zero, #rf = :then",
            ExpressionAttributeNames={
                "#tk": schema.bucket_attr("rpm", schema.BUCKET_FIELD_TK),
                "#rf": schema.BUCKET_FIELD_RF,
            },
            ExpressionAttributeValues={
                ":zero": {"N": "0"},
                ":then": {"N": str(now_ms - 100_000)},
            },
        )

        # Parent's parallel draw -> the drained shard 2; the slow path's
        # re-draw -> shard 1, which is full.
        with patch("zae_limiter.repository.random.randrange", side_effect=[2, 1]):
            async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}) as lease:
                parent_entry = next(e for e in lease.entries if e.entity_id == "parent-1")
                assert parent_entry._shard_id == 1

        drained = await self._raw_item(repo, "parent-1", 2)
        assert self._n(drained, "rpm", schema.BUCKET_FIELD_TK) == 0, (
            "the drained shard must not be debited further"
        )

    async def test_missing_parent_shard_is_still_created_where_it_was_sought(self, limiter):
        """The one reason that does pin the slow path: a parent shard the fast
        path found missing must be created there, not re-drawn. Guards the
        narrowing above — the patched draw raises StopIteration on a re-draw.

        Created empty while its shard 0 exists (ADR-156, #821), so the request
        is rejected; the rejected pass still writes the create.
        """
        limit = Limit.custom("rpm", self.CAPACITY, refill_amount=1, refill_period_seconds=3600)
        # Cached count of 4, but only the parent's shard 0 exists
        repo = await self._seed(limiter, limit, parent_shard_count=4)

        with (
            patch("zae_limiter.repository.random.randrange", side_effect=[2]),
            pytest.raises(RateLimitExceeded) as exc_info,
        ):
            async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}):
                pass
        assert {s.entity_id for s in exc_info.value.violations} == {"parent-1"}

        shard2 = await self._raw_item(repo, "parent-1", 2)
        assert shard2 is not None, "the missing parent shard must be created where it was sought"
        assert shard2["shard_count"]["N"] == "4"
        assert balance_milli(repo, shard2, "rpm", repo._now_ms()) == 0

    async def test_cold_cache_cascade_spreads_the_parent_too(self, limiter):
        """The sequential (cache-miss) cascade branch must handle a parent
        failure exactly like the warm parallel path: the first acquire of an
        entity is just as capable of finding the parent's shard hot, and left
        to itself it kept writing to the hot partition forever."""
        limit = Limit.custom("rpm", self.CAPACITY, refill_amount=1, refill_period_seconds=3600)
        repo = await self._seed(limiter, limit, parent_shard_count=1)
        ns = repo._namespace_id
        await self._drain_wcu(repo, "parent-1", 0)
        # Cold child cache -> the sequential parent speculative write
        del repo._entity_cache[(ns, "user-1")]

        async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}) as lease:
            parent_entry = next(e for e in lease.entries if e.entity_id == "parent-1")
            assert parent_entry._shard_id == 1

        assert repo._entity_cache[(ns, "parent-1")][2]["gpt-4"] == 2
        shard1 = await self._raw_item(repo, "parent-1", 1)
        assert shard1 is not None, "a cold-cache cascade must spread a hot parent too"
        assert shard1["shard_count"]["N"] == "2"

    async def test_parent_doubling_skips_the_futile_parent_only_attempt(self, limiter):
        """A doubling hands back a shard from `range(old, new)`, which by
        construction does not exist yet, so a parent-only attempt could only
        resolve limits, BatchGet a miss and return None before the caller falls
        through to the full slow path anyway. Skip it."""
        limit = Limit.custom("rpm", self.CAPACITY, refill_amount=1, refill_period_seconds=3600)
        repo = await self._seed(limiter, limit, parent_shard_count=1)
        # Parent wcu drained with an hourly refill, rpm untouched: a hot
        # partition whose app limit still has room, so the acquire proceeds.
        await self._drain_wcu(repo, "parent-1", 0)

        parent_only_shards: list[int] = []
        original = limiter._try_parent_only_acquire

        async def spy(parent_id, resource, consume, child_entries, parent_shard, parent_count):
            parent_only_shards.append(parent_shard)
            return await original(
                parent_id, resource, consume, child_entries, parent_shard, parent_count
            )

        limiter._try_parent_only_acquire = spy
        async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}) as lease:
            parent_entry = next(e for e in lease.entries if e.entity_id == "parent-1")
            assert parent_entry._shard_id == 1

        assert parent_only_shards == [], "a shard the doubling just added cannot exist yet"
        assert await self._raw_item(repo, "parent-1", 1) is not None

    async def test_rejected_cascade_never_doubles_the_parent(self, limiter):
        """A doubling on the way to a rejection is a pure side effect: nothing
        creates or reads the shard it hands back. Repeating it once per
        rejection walks a parent sitting at its limit from 1 to
        MAX_SHARD_COUNT (``_learn_shard_count`` is monotonic, nothing shrinks
        it), and every shard's share is then `capacity // 32` forever — the
        "an exhausted shard must not drive doubling forever" failure ADR-133's
        cap is meant to prevent, which the cap only guards for the
        wcu-would-refill case."""
        from zae_limiter import schema

        limit = Limit.custom("rpm", self.CAPACITY, refill_amount=1, refill_period_seconds=3600)
        # Parent drained on both rpm and wcu, refilling once an hour: this is
        # BOTH_EXHAUSTED, the steady state of a hot parent at its limit.
        repo = await self._seed(limiter, limit, parent_shard_count=1, parent_tokens_milli=0)
        ns = repo._namespace_id
        await self._drain_wcu(repo, "parent-1", 0)

        for _ in range(3):
            with pytest.raises(RateLimitExceeded):
                async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}):
                    pass

        assert repo._entity_cache[(ns, "parent-1")][2]["gpt-4"] == 1
        item = await self._raw_item(repo, "parent-1", 0)
        assert item["shard_count"]["N"] == "1", "a rejected acquire must not shard the parent"
        assert balance_milli(repo, item, schema.WCU_LIMIT_NAME, repo._now_ms()) == 0

    async def test_parent_wcu_exhaustion_doubles_the_parents_shard_count(self, limiter):
        """A hot cascade parent must spread: the parent's own wcu exhaustion
        doubles the parent's shard_count and routes the fallback to one of the
        shards the doubling added.

        The doubling is a raise (ADR-156, #821): it creates shard 1 holding the
        parent's balance above the new share, which the slow path then debits.
        """
        from zae_limiter import schema

        limit = Limit.custom("rpm", self.CAPACITY, refill_amount=1, refill_period_seconds=3600)
        repo = await self._seed(limiter, limit, parent_shard_count=1)
        ns = repo._namespace_id
        await exhaust_wcu(repo, "parent-1", "gpt-4")
        cp_milli = self.CAPACITY * 1000
        now_ms = repo._now_ms()
        held = balance_milli(repo, await self._raw_item(repo, "parent-1", 0), "rpm", now_ms)

        async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}) as lease:
            parent_entry = next(e for e in lease.entries if e.entity_id == "parent-1")
            assert parent_entry._shard_id == 1

        assert repo._entity_cache[(ns, "parent-1")][2]["gpt-4"] == 2
        shard1 = await self._raw_item(repo, "parent-1", 1)
        assert shard1 is not None, "the parent must spread off its hot shard"
        assert shard1["shard_count"]["N"] == "2"
        assert held == cp_milli - schema.WCU_LIMIT_CAPACITY * 1000
        assert balance_milli(repo, shard1, "rpm", now_ms) == held - cp_milli // 2 - 1000


class TestWcuHiddenFromUser:
    """Tests that wcu infrastructure limit is hidden from user-facing output."""

    async def test_rate_limit_exceeded_hides_wcu(self, limiter):
        """wcu never appears in RateLimitExceeded statuses."""
        from zae_limiter.exceptions import RateLimitExceeded

        repo = limiter._repository
        ns = repo._namespace_id

        await limiter.create_entity("user-1")
        await limiter.set_system_defaults([Limit.per_minute("rpm", 1)])

        # Create bucket at shard 0
        now_ms = int(time.time() * 1000)
        states = [BucketState.from_limit("user-1", "gpt-4", Limit.per_minute("rpm", 1), now_ms)]
        put_item = repo.build_composite_create(
            "user-1", "gpt-4", states, now_ms, shard_id=0, shard_count=1
        )
        await repo.transact_write([put_item])

        # Pre-populate entity cache
        repo._entity_cache[(ns, "user-1")] = (False, None, {"gpt-4": 1})

        # Exhaust rpm via speculative path
        await repo._speculative_consume_single("user-1", "gpt-4", {"rpm": 1}, shard_id=0)

        limiter._speculative_writes = True
        with pytest.raises(RateLimitExceeded) as exc_info:
            async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}):
                pass

        # wcu must not appear in any statuses
        all_limit_names = [s.limit_name for s in exc_info.value.statuses]
        assert "wcu" not in all_limit_names

    async def test_get_buckets_hides_wcu(self, limiter):
        """get_buckets omits wcu from returned bucket states."""
        repo = limiter._repository

        await limiter.create_entity("user-1")
        await limiter.set_system_defaults([Limit.per_minute("rpm", 100)])

        # Create bucket at shard 0
        now_ms = int(time.time() * 1000)
        states = [BucketState.from_limit("user-1", "gpt-4", Limit.per_minute("rpm", 100), now_ms)]
        put_item = repo.build_composite_create(
            "user-1", "gpt-4", states, now_ms, shard_id=0, shard_count=1
        )
        await repo.transact_write([put_item])

        # get_buckets should not include wcu
        buckets = await repo.get_buckets("user-1", resource="gpt-4")
        limit_names = {b.limit_name for b in buckets}
        assert "wcu" not in limit_names
        assert "rpm" in limit_names


class TestScheduleBoundaryRouting:
    """An expired ``vu`` routes acquire() to the slow path (#222 §2.1).

    ``vu`` (valid-until, epoch ms) says when the ``tk`` on the item stopped
    reflecting the parameters in force. A fast-path write that trips it is
    **not** a rejection: the limits that refused it are stale and the new
    window may have widened them. Only the slow path can re-materialise, so
    SCHEDULE_BOUNDARY must reach it rather than raising RateLimitExceeded or
    burning a shard retry.

    The tests below pin the *route*, not the outcome, and deliberately so:
    until the slow path materialises, an exhausted-and-expired bucket still
    ends in RateLimitExceeded either way. What changes is who decides — the
    stale image, or a fresh read that can see the new window.

    On legacy items since #821: a fill instant never waits on ``vu``
    (ADR-155), so only a limit still stored as ``tk`` is gated by it.
    """

    LIMITS = [Limit.custom("rpm", capacity=100, refill_amount=100, refill_period_seconds=60)]

    @staticmethod
    async def _stamp(repo, entity_id, resource, expression, names, values, shard_id=0):
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": pk_bucket(repo._namespace_id, entity_id, resource, shard_id)},
                "SK": {"S": sk_state()},
            },
            UpdateExpression=expression,
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )

    async def _drain(self, repo, entity_id, resource, shard_id=0):
        """Empty the rpm balance without touching ``rf``, so no refill helps."""
        await self._stamp(
            repo,
            entity_id,
            resource,
            "SET #tk = :zero",
            {"#tk": bucket_attr("rpm", BUCKET_FIELD_TK)},
            {":zero": {"N": "0"}},
            shard_id=shard_id,
        )

    async def _expire_vu(self, repo, entity_id, resource, now_ms, shard_id=0):
        await self._stamp(
            repo,
            entity_id,
            resource,
            "SET #vu = :vu",
            {"#vu": BUCKET_FIELD_VU},
            {":vu": {"N": str(now_ms - 1)}},
            shard_id=shard_id,
        )

    @staticmethod
    def _spy_slow_path(limiter) -> list[dict]:
        """Record every ``_do_acquire`` call; the calls still run for real."""
        calls: list[dict] = []
        original = limiter._do_acquire

        async def spy(*args, **kwargs):
            calls.append(kwargs)
            return await original(*args, **kwargs)

        limiter._do_acquire = spy
        return calls

    async def test_expired_vu_reaches_the_slow_path(self, limiter):
        repo = limiter._repository
        now_ms = freeze_clock(repo)
        async with limiter.acquire("vu-route", "gpt-4", limits=self.LIMITS, consume={"rpm": 1}):
            pass

        await as_legacy(repo, "vu-route", "gpt-4")
        await self._drain(repo, "vu-route", "gpt-4")
        await self._expire_vu(repo, "vu-route", "gpt-4", now_ms)

        calls = self._spy_slow_path(limiter)
        with pytest.raises(RateLimitExceeded):
            async with limiter.acquire("vu-route", "gpt-4", limits=self.LIMITS, consume={"rpm": 1}):
                pass

        assert len(calls) == 1, "a closed window must be decided by the slow path, not the image"

    async def test_absent_vu_still_fast_rejects(self, limiter):
        """The contrast case: identical bucket, no ``vu``, no slow path.

        Without this, a fix that routed *every* failure to the slow path — or
        treated a missing attribute as ``vu = 0`` — would look correct.
        """
        repo = limiter._repository
        freeze_clock(repo)
        async with limiter.acquire("vu-noroute", "gpt-4", limits=self.LIMITS, consume={"rpm": 1}):
            pass

        await as_legacy(repo, "vu-noroute", "gpt-4")
        await self._drain(repo, "vu-noroute", "gpt-4")

        calls = self._spy_slow_path(limiter)
        with pytest.raises(RateLimitExceeded):
            async with limiter.acquire(
                "vu-noroute", "gpt-4", limits=self.LIMITS, consume={"rpm": 1}
            ):
                pass

        assert calls == [], "an exhausted unscheduled bucket must still fast-reject (0 RCU)"

    async def test_expired_parent_vu_reaches_the_slow_path_and_refunds_the_child(self, limiter):
        """The cascade twin: a closed window on the parent is not a rejection.

        The parent is judged on the warm parallel path, which has no shared
        helper to short-circuit — it calls ``would_refill_satisfy`` directly.
        The child's speculative debit must be handed back before the acquire
        is re-run through the slow path, or the entity pays twice.
        """
        repo = limiter._repository
        now_ms = freeze_clock(repo)
        await limiter.create_entity("vu-parent")
        await limiter.create_entity("vu-child", parent_id="vu-parent", cascade=True)

        # Two acquires: the first creates both buckets, the second warms the
        # entity cache so the parent is written on the parallel fast path.
        for _ in range(2):
            async with limiter.acquire("vu-child", "gpt-4", limits=self.LIMITS, consume={"rpm": 1}):
                pass

        await as_legacy(repo, "vu-parent", "gpt-4")
        await self._drain(repo, "vu-parent", "gpt-4")
        await self._expire_vu(repo, "vu-parent", "gpt-4", now_ms)
        before = await repo.get_buckets("vu-child", resource="gpt-4")
        child_before = next(b.tokens_milli for b in before if b.limit_name == "rpm")

        calls = self._spy_slow_path(limiter)
        with pytest.raises(RateLimitExceeded):
            async with limiter.acquire("vu-child", "gpt-4", limits=self.LIMITS, consume={"rpm": 1}):
                pass

        assert len(calls) == 1, "a closed parent window must be decided by the slow path"
        after = await repo.get_buckets("vu-child", resource="gpt-4")
        child_after = next(b.tokens_milli for b in after if b.limit_name == "rpm")
        assert child_after == child_before, "the child's speculative debit was not refunded"

    async def test_boundary_on_a_probed_shard_reaches_the_slow_path(self, limiter):
        """A shard retry that lands on a closed window must not fast-reject.

        Shard 0 is exhausted under limits still in force; shard 1 crossed its
        boundary but still holds a full share — the transient state while
        shards re-materialise one at a time. Probing shard 1 returns no lease,
        and falling through to the caller's fast rejection would raise
        RateLimitExceeded on shard 0's balance while shard 1 was one slow-path
        pass away from admitting. Handing the probed shard to the slow path
        turns that rejection into an admission, so this test discriminates on
        the outcome, not the route.
        """
        repo = limiter._repository
        now_ms = freeze_clock(repo)
        async with limiter.acquire("vu-shard", "gpt-4", limits=self.LIMITS, consume={"rpm": 1}):
            pass

        # Shard 1: a full clone whose window has closed. Shard 0: drained.
        states = [BucketState.from_limit("vu-shard", "gpt-4", self.LIMITS[0], now_ms)]
        await repo.transact_write(
            [
                repo.build_composite_create(
                    "vu-shard", "gpt-4", states, now_ms, shard_id=1, shard_count=2
                )
            ]
        )
        await self._stamp(
            repo, "vu-shard", "gpt-4", "SET shard_count = :two", {}, {":two": {"N": "2"}}
        )
        for shard_id in (0, 1):
            await as_legacy(repo, "vu-shard", "gpt-4", shard_id)
        await self._drain(repo, "vu-shard", "gpt-4")
        await self._expire_vu(repo, "vu-shard", "gpt-4", now_ms, shard_id=1)

        # Pin the first draw to the drained shard so the retry is the one that
        # meets the boundary; ADR-134 would otherwise re-pick at random.
        def pinned_shard(entity_id, resource, shard_id=None, shard_count=None):
            return (0, 2) if shard_id is None else (shard_id, 2)

        repo.select_shard = pinned_shard

        calls = self._spy_slow_path(limiter)
        async with limiter.acquire("vu-shard", "gpt-4", limits=self.LIMITS, consume={"rpm": 1}):
            pass

        assert len(calls) == 1, "the probed boundary shard must be handed to the slow path"
        assert calls[0].get("shard_id") == 1, (
            f"the slow path must target the boundary shard, got {calls[0]}"
        )


class TestSlowPathMaterialisesVu:
    """The slow path writes the ``vu`` the fast path gates on (#222, Task 12).

    Task 11 taught the speculative condition to *read* ``vu``; nothing wrote
    one, so a scheduled bucket fell through to the slow path on every acquire
    and could never clear its own boundary. These pin the write, on both
    builder shapes and across the four places the system has **N** of
    something: many limits on one item, many shards, cascade's two items, and
    create-versus-update.
    """

    # 2026-09-15 is a Tuesday. 10:05Z is inside `9-17` and outside `:30`.
    NOW = int(datetime(2026, 9, 15, 10, 5, tzinfo=UTC).timestamp() * 1000)
    LATE = int(datetime(2026, 9, 15, 18, 0, tzinfo=UTC).timestamp() * 1000)
    EARLY = int(datetime(2026, 9, 15, 10, 30, tzinfo=UTC).timestamp() * 1000)

    BUSINESS = (ScheduleEntry(cron="* 9-17 * * *", tz="UTC", scale=0.5),)
    HALF_HOUR = (ScheduleEntry(cron="30 * * * *", tz="UTC", scale=0.25),)

    RPM = Limit.per_minute("rpm", 1000).with_schedule(BUSINESS)  # boundary: 18:00Z
    TPM = Limit.per_minute("tpm", 5000).with_schedule(HALF_HOUR)  # boundary: 10:30Z

    @staticmethod
    def _pin(repo, instant):
        repo._now_ms = lambda: instant
        return instant

    @staticmethod
    async def _raw(repo, entity_id, resource="gpt-4", shard=0):
        """Read a bucket item straight from DynamoDB, bypassing deserialisation."""
        client = await repo._get_client()
        response = await client.get_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": pk_bucket(repo._namespace_id, entity_id, resource, shard)},
                "SK": {"S": sk_state()},
            },
        )
        return response["Item"]

    @staticmethod
    def _slow(limiter):
        return RateLimiter(repository=limiter._repository, speculative_writes=False)

    async def test_create_stamps_the_first_boundary(self, limiter):
        """The create path: no bucket yet, so this is ``build_composite_create``."""
        repo = limiter._repository
        self._pin(repo, self.NOW)
        slow = self._slow(limiter)

        async with slow.acquire("vu-new", "gpt-4", limits=[self.RPM], consume={"rpm": 1}):
            pass

        item = await self._raw(repo, "vu-new")
        assert item[BUCKET_FIELD_VU]["N"] == str(self.LATE)

    async def test_update_restamps_the_boundary(self, limiter):
        """The update path: the bucket now exists, so ``build_composite_normal``."""
        repo = limiter._repository
        self._pin(repo, self.NOW)
        slow = self._slow(limiter)

        async with slow.acquire("vu-upd", "gpt-4", limits=[self.RPM], consume={"rpm": 1}):
            pass
        # Wipe the create's stamp so only the second write can put it back.
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": pk_bucket(repo._namespace_id, "vu-upd", "gpt-4", 0)},
                "SK": {"S": sk_state()},
            },
            UpdateExpression="REMOVE #vu",
            ExpressionAttributeNames={"#vu": BUCKET_FIELD_VU},
        )
        async with slow.acquire("vu-upd", "gpt-4", limits=[self.RPM], consume={"rpm": 1}):
            pass

        item = await self._raw(repo, "vu-upd")
        assert item[BUCKET_FIELD_VU]["N"] == str(self.LATE)

    async def test_an_unscheduled_bucket_gets_no_vu(self, limiter):
        """The overwhelming majority. A stamp here would cost every one of them
        a slow-path pass per boundary they do not have."""
        repo = limiter._repository
        self._pin(repo, self.NOW)
        slow = self._slow(limiter)

        async with slow.acquire(
            "vu-plain", "gpt-4", limits=[Limit.per_minute("rpm", 1000)], consume={"rpm": 1}
        ):
            pass

        assert BUCKET_FIELD_VU not in await self._raw(repo, "vu-plain")

    async def test_vu_is_the_minimum_across_the_items_limits(self, limiter):
        """``vu`` is one item-level attribute, so the *earliest* change wins.

        ``rpm`` changes at 18:00Z and ``tpm`` at 10:30Z. Taking the maximum —
        or the first limit in the list, which is ``rpm`` — leaves the fast
        path admitting against ``tpm``'s stale ceiling for seven and a half
        hours.
        """
        repo = limiter._repository
        self._pin(repo, self.NOW)
        slow = self._slow(limiter)

        async with slow.acquire(
            "vu-min", "gpt-4", limits=[self.RPM, self.TPM], consume={"rpm": 1, "tpm": 1}
        ):
            pass

        item = await self._raw(repo, "vu-min")
        assert item[BUCKET_FIELD_VU]["N"] == str(self.EARLY)

    async def test_vu_covers_a_limit_the_caller_did_not_declare(self, limiter):
        """Undeclared limits are materialised by the same write, so they set
        the boundary too (Issue #455 makes them write-only, not invisible).

        Here the caller names only ``rpm`` (18:00Z) while ``tpm`` (10:30Z) is
        resolved but undeclared. A ``vu`` computed over declared limits alone —
        which is what the plan's prose says — would read 18:00Z and leave
        ``tpm`` unenforced across its own boundary.
        """
        repo = limiter._repository
        self._pin(repo, self.NOW)
        slow = self._slow(limiter)

        async with slow.acquire(
            "vu-undecl", "gpt-4", limits=[self.RPM, self.TPM], consume={"rpm": 1}
        ):
            pass

        item = await self._raw(repo, "vu-undecl")
        assert item[BUCKET_FIELD_VU]["N"] == str(self.EARLY)

    async def test_every_shard_of_one_entity_agrees_on_vu(self, limiter):
        """Shards materialise one at a time, at whatever instant they are next
        touched. ``vu`` must be a function of the schedule and the window, not
        of the instant — otherwise two shards of one entity open their fast
        paths at different times and the entity's ceiling changes piecewise.

        Nothing consumed: a shard the slow path creates at a count above 1
        starts empty (ADR-156, #821).
        """
        repo = limiter._repository
        self._pin(repo, self.NOW)
        slow = self._slow(limiter)

        lease = await slow._do_acquire(
            "vu-shards", "gpt-4", [self.RPM], {"rpm": 0}, shard_id=0, shard_count=2
        )
        await lease._commit_initial()

        # A different instant, still inside the same window.
        self._pin(repo, self.NOW + 90_000)
        lease = await slow._do_acquire(
            "vu-shards", "gpt-4", [self.RPM], {"rpm": 0}, shard_id=1, shard_count=2
        )
        await lease._commit_initial()

        shard0 = await self._raw(repo, "vu-shards", shard=0)
        shard1 = await self._raw(repo, "vu-shards", shard=1)
        assert shard0[BUCKET_FIELD_VU]["N"] == str(self.LATE)
        assert shard1[BUCKET_FIELD_VU]["N"] == str(self.LATE)

    async def test_child_and_parent_are_stamped_from_their_own_schedules(self, limiter):
        """Cascade writes two items, and each carries its own ``vu``.

        The parent schedules independently of the child (#474 established the
        same for shards). A single lease-wide ``vu`` would stamp one of them
        with the other's boundary.
        """
        repo = limiter._repository
        await limiter.create_entity("vu-parent")
        await limiter.create_entity("vu-child", parent_id="vu-parent", cascade=True)
        await limiter.set_limits("vu-child", [self.RPM], resource="gpt-4")
        await limiter.set_limits("vu-parent", [self.TPM], resource="gpt-4")

        self._pin(repo, self.NOW)
        slow = self._slow(limiter)
        async with slow.acquire("vu-child", "gpt-4", consume={"rpm": 1}):
            pass

        child = await self._raw(repo, "vu-child")
        parent = await self._raw(repo, "vu-parent")
        assert child[BUCKET_FIELD_VU]["N"] == str(self.LATE)
        assert parent[BUCKET_FIELD_VU]["N"] == str(self.EARLY)

    async def test_vu_comes_from_the_refill_instant_not_the_commit_instant(self, limiter):
        """A boundary crossed *during* the slow path must fail closed.

        ``_do_acquire()`` and ``_commit_initial()`` take separate clock
        readings — a round trip apart — and the tokens are materialised at the
        earlier one. Deriving ``vu`` from the later reading would skip the
        boundary that just passed and point at the one *after* it, advertising
        a window the balance on the item never belonged to. Derived from the
        refill instant, the stamp lands at or before ``rf`` and the next
        acquire simply re-materialises: one extra pass instead of a whole
        window of stale admissions.
        """
        repo = limiter._repository
        self._pin(repo, self.NOW)
        slow = self._slow(limiter)

        from zae_limiter.lease import Lease

        original = Lease._commit_initial
        after = self.EARLY + 60_000  # past tpm's boundary, still inside rpm's

        async def commit_later(lease_self):
            self._pin(repo, after)
            return await original(lease_self)

        with patch.object(Lease, "_commit_initial", commit_later):
            async with slow.acquire("vu-race", "gpt-4", limits=[self.TPM], consume={"tpm": 1}):
                pass

        item = await self._raw(repo, "vu-race")
        vu = int(item[BUCKET_FIELD_VU]["N"])
        rf = int(item["rf"]["N"])
        assert vu == self.EARLY, "the boundary in force when the tokens were refilled"
        assert vu <= rf, "a boundary crossed mid-pass must expire the item, not skip"

    async def test_the_slow_path_refills_at_the_scheduled_rate(self, limiter):
        """``vu`` would be a lie without this: the stamp asserts that ``tk``
        was materialised under the window it names.

        The bucket is created inside the ``0.5x`` window, so it starts at the
        scheduled half-capacity rather than the base ceiling — and the stored
        ``cp``/``ra`` stay the undivided base, which is the only copy from
        which the next window can be computed.
        """
        repo = limiter._repository
        self._pin(repo, self.NOW)
        slow = self._slow(limiter)

        async with slow.acquire("vu-scale", "gpt-4", limits=[self.RPM], consume={"rpm": 1}):
            pass

        item = await self._raw(repo, "vu-scale")
        assert balance_milli(repo, item, "rpm", self.NOW) == 500_000 - 1_000
        assert item[bucket_attr("rpm", "cp")]["N"] == "1000000"

    async def test_the_slow_path_trims_a_surplus_left_by_a_closing_window(self, limiter):
        """Entering a ``0.5x`` window with a full base balance, the very next
        slow pass must bring the balance down to the scheduled ceiling.

        A fill instant reads it trimmed already, re-expressed across the
        boundary (ADR-155, #821); the pass stores it expressed at its instant.
        """
        repo = limiter._repository
        outside = int(datetime(2026, 9, 15, 3, 0, tzinfo=UTC).timestamp() * 1000)
        self._pin(repo, outside)
        slow = self._slow(limiter)

        async with slow.acquire("vu-trim", "gpt-4", limits=[self.RPM], consume={"rpm": 0}):
            pass
        item = await self._raw(repo, "vu-trim")
        assert balance_milli(repo, item, "rpm", outside) == 1_000_000

        self._pin(repo, self.NOW)  # inside the 0.5x window
        assert balance_milli(repo, item, "rpm", self.NOW) == 500_000
        async with slow.acquire("vu-trim", "gpt-4", limits=[self.RPM], consume={"rpm": 0}):
            pass

        item = await self._raw(repo, "vu-trim")
        assert balance_milli(repo, item, "rpm", self.NOW) == 500_000
        assert item["xi"]["N"] == str(self.NOW)


class TestFanOutVuSelfClears:
    """`vu = 0` from the #468 fan-out must survive exactly one acquire.

    Task 13 writes `vu = 0` on **every** fan-out, scheduled or not, so that a
    capacity shrink gets one materialising pass that clamps the surplus before
    the fast path (a pure `ADD` with no cap maths) can spend it.

    That only works if the pass can *clear* the stamp again. On an unscheduled
    bucket there is no boundary to re-stamp, and `build_composite_normal`'s
    `vu=None` means "leave it alone" — so before `clear_vu` the `0` stayed on
    the item forever and the fast-path condition `(attribute_not_exists(vu) OR
    vu > now)` failed on every subsequent acquire. The entity was permanently
    demoted from 1 round trip to 3, at $1.375/M instead of $0.625/M, and
    entity-level buckets carry no TTL so nothing would ever have recycled it.

    On legacy items since #821: a fill instant never waits on ``vu``
    (ADR-155), and the param sync re-expresses it exactly instead (#820), so
    only an item still stored as ``tk`` takes the forced pass.
    """

    NOW = int(datetime(2026, 9, 15, 10, 5, tzinfo=UTC).timestamp() * 1000)

    @staticmethod
    async def _raw(repo, entity_id, resource="gpt-4", shard=0):
        client = await repo._get_client()
        response = await client.get_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": pk_bucket(repo._namespace_id, entity_id, resource, shard)},
                "SK": {"S": sk_state()},
            },
        )
        return response["Item"]

    async def test_an_unscheduled_bucket_clears_vu_on_the_forced_pass(self, limiter):
        repo = limiter._repository
        await repo.create_entity("vu-clear")
        async with limiter.acquire(
            "vu-clear", "gpt-4", limits=[Limit.per_minute("rpm", 1000)], consume={"rpm": 1}
        ):
            pass
        await as_legacy(repo, "vu-clear", "gpt-4")

        await repo.set_limits("vu-clear", [Limit.per_minute("rpm", 10)], resource="gpt-4")
        assert (await self._raw(repo, "vu-clear"))[BUCKET_FIELD_VU]["N"] == "0"

        # The forced pass. It is a slow path by construction: `vu = 0` fails
        # the speculative condition, which is the whole point of the stamp.
        async with limiter.acquire("vu-clear", "gpt-4", consume={"rpm": 1}):
            pass

        assert BUCKET_FIELD_VU not in await self._raw(repo, "vu-clear")

    async def test_a_cut_landing_during_a_slow_pass_keeps_its_vu(self, limiter):
        """#701: the rf lock cannot see a fan-out, so the write pins the `vu` it read.

        The slow pass reads the item with no `vu`; a limit cut elsewhere then
        rewrites `cp`/`ra` and stamps `vu = 0` without moving `rf`. Erasing that
        stamp let the fast path spend a balance above the new limit.
        """
        repo = limiter._repository
        await repo.create_entity("vu-race")
        await repo.set_limits("vu-race", [Limit.per_minute("rpm", 1000)], resource="gpt-4")
        t0 = repo._now_ms()
        with patch.object(repo, "_now_ms", return_value=t0):
            async with limiter.acquire("vu-race", "gpt-4", consume={"rpm": 1}):  # creates
                pass
            async with limiter.acquire("vu-race", "gpt-4", consume={"rpm": 999}):  # tk 0
                pass
        await as_legacy(repo, "vu-race", "gpt-4")
        client = await repo._get_client()
        real_write = repo.transact_write
        fired = []

        async def racing_write(items):
            if not fired:  # what _sync_bucket_params writes, from another process
                fired.append(True)
                await client.update_item(
                    TableName=repo.table_name,
                    Key={
                        "PK": {"S": pk_bucket(repo._namespace_id, "vu-race", "gpt-4", 0)},
                        "SK": {"S": sk_state()},
                    },
                    UpdateExpression="SET #cp = :cp, #ra = :ra, #vu = :zero",
                    ExpressionAttributeNames={
                        "#cp": bucket_attr("rpm", BUCKET_FIELD_CP),
                        "#ra": bucket_attr("rpm", BUCKET_FIELD_RA),
                        "#vu": BUCKET_FIELD_VU,
                    },
                    ExpressionAttributeValues={
                        ":cp": {"N": "10000"},
                        ":ra": {"N": "10000"},
                        ":zero": {"N": "0"},
                    },
                )
            return await real_write(items)

        with (
            patch.object(repo, "_now_ms", return_value=t0 + 6_000),  # 100 of refill due
            patch.object(repo, "transact_write", side_effect=racing_write),
        ):
            try:  # a slow pass: tk 0 cannot cover 50, refill can
                async with limiter.acquire("vu-race", "gpt-4", consume={"rpm": 50}):
                    pass
            except RateLimitExceeded:
                pass  # the re-plan (#818) reads the cut: 50 is above its 10
        assert fired
        assert (await self._raw(repo, "vu-race"))[BUCKET_FIELD_VU]["N"] == "0"

    async def test_the_forced_pass_trims_the_surplus_it_exists_for(self, limiter):
        """#469's scenario end to end: shrink 1000 -> 10 on a full bucket."""
        repo = limiter._repository
        await repo.create_entity("vu-trim-shrink")
        now_ms = freeze_clock(repo)
        async with limiter.acquire(
            "vu-trim-shrink", "gpt-4", limits=[Limit.per_minute("rpm", 1000)], consume={"rpm": 0}
        ):
            pass
        await as_legacy(repo, "vu-trim-shrink", "gpt-4")
        assert (await self._raw(repo, "vu-trim-shrink"))[bucket_attr("rpm", BUCKET_FIELD_TK)][
            "N"
        ] == "1000000"

        await repo.set_limits("vu-trim-shrink", [Limit.per_minute("rpm", 10)], resource="gpt-4")

        async with limiter.acquire("vu-trim-shrink", "gpt-4", consume={"rpm": 0}):
            pass

        item = await self._raw(repo, "vu-trim-shrink")
        assert bucket_attr("rpm", BUCKET_FIELD_FI) in item, "the pass converts the item"
        assert balance_milli(repo, item, "rpm", now_ms) == 10_000
        assert BUCKET_FIELD_VU not in item

    async def test_the_fast_path_is_restored_after_one_pass(self, limiter):
        """The cost claim: one demoted acquire, not every acquire forever."""
        repo = limiter._repository
        await repo.create_entity("vu-restore")
        async with limiter.acquire(
            "vu-restore", "gpt-4", limits=[Limit.per_minute("rpm", 1000)], consume={"rpm": 1}
        ):
            pass
        await repo.set_limits("vu-restore", [Limit.per_minute("rpm", 500)], resource="gpt-4")

        async with limiter.acquire("vu-restore", "gpt-4", consume={"rpm": 1}):
            pass

        calls: list[str] = []
        real = repo.speculative_consume

        async def spy(*args, **kwargs):
            result = await real(*args, **kwargs)
            calls.append("ok" if result.success else str(result.reason))
            return result

        with patch.object(repo, "speculative_consume", spy):
            async with limiter.acquire("vu-restore", "gpt-4", consume={"rpm": 1}):
                pass

        assert calls == ["ok"]

    async def test_a_scheduled_bucket_restamps_rather_than_clears(self, limiter):
        """The contrast case: `clear_vu` must not fire where a boundary exists,
        or a scheduled bucket would fast-path straight past its next window."""
        repo = limiter._repository
        repo._now_ms = lambda: self.NOW
        scheduled = Limit.per_minute("rpm", 1000).with_schedule(
            (ScheduleEntry(cron="* 9-17 * * *", tz="UTC", scale=0.5),)
        )
        await repo.create_entity("vu-sched")
        async with limiter.acquire("vu-sched", "gpt-4", limits=[scheduled], consume={"rpm": 1}):
            pass
        await as_legacy(repo, "vu-sched", "gpt-4")
        await repo.set_limits("vu-sched", [scheduled], resource="gpt-4")
        assert (await self._raw(repo, "vu-sched"))[BUCKET_FIELD_VU]["N"] == "0"

        async with limiter.acquire("vu-sched", "gpt-4", consume={"rpm": 1}):
            pass

        item = await self._raw(repo, "vu-sched")
        expected = int(datetime(2026, 9, 15, 18, 0, tzinfo=UTC).timestamp() * 1000)
        assert item[BUCKET_FIELD_VU]["N"] == str(expected)

    async def test_every_shard_clears_its_own_stamp(self, limiter):
        """`vu` is per item. The fan-out stamps N shards; each clears its own
        on its own next acquire, and one cleared shard does not clear another.
        """
        repo = limiter._repository
        await repo.create_entity("vu-shards")
        now_ms = repo._now_ms()
        limits = [Limit.per_minute("rpm", 1000)]
        for shard_id in (0, 1):
            states = [BucketState.from_limit("vu-shards", "gpt-4", lim, now_ms) for lim in limits]
            await repo.transact_write(
                [
                    repo.build_composite_create(
                        "vu-shards", "gpt-4", states, now_ms, shard_id=shard_id, shard_count=2
                    )
                ]
            )
            await as_legacy(repo, "vu-shards", "gpt-4", shard_id)
        await repo.set_limits("vu-shards", [Limit.per_minute("rpm", 500)], resource="gpt-4")

        # Pin the draw to shard 0. ADR-134 re-picks at random on every call,
        # so assuming an acquire lands on a given shard is flaky by
        # construction; `acquire()` takes no `shard_id`, unlike
        # `speculative_consume()`.
        result = await repo.speculative_consume("vu-shards", "gpt-4", {"rpm": 1}, shard_id=0)
        assert not result.success, "vu = 0 must close the fast path"
        with patch.object(repo, "select_shard", lambda *a, **k: (0, 2)):
            async with limiter.acquire("vu-shards", "gpt-4", consume={"rpm": 1}):
                pass

        assert BUCKET_FIELD_VU not in await self._raw(repo, "vu-shards", shard=0)
        assert (await self._raw(repo, "vu-shards", shard=1))[BUCKET_FIELD_VU]["N"] == "0"


class TestAStampedShardIsTrimmedWhereItIs:
    """A `vu = 0` on one shard of a sharded bucket is cleared on that shard (#741).

    The #680 clamp re-issues an above-ceiling credit with `vu = 0` on the one
    shard it landed on, and a session-window fan-out stamps siblings one by
    one: the stamp is per shard. Only a slow pass on that shard clamps it and
    clears `vu`. When the fast path draws the stamped shard, the slow pass it
    leads to must run there, or the stamp stays and every later draw of that
    shard fails its write first (1 WCU and a round trip each time).

    On legacy items since #821: a fill instant's credit is capped for free and
    it never waits on `vu` (ADR-155), so only an item still stored as `tk`
    carries such a stamp. The slow pass converts it.
    """

    NOW = int(datetime(2026, 9, 15, 10, 5, tzinfo=UTC).timestamp() * 1000)
    RPM = Limit.per_minute("rpm", 100)  # 50 per shard at shard_count = 2
    # Active only in the first minute of a year: far from NOW, but it makes the
    # item scheduled, so a `vu = 0` on it reads as a closed window
    # (SCHEDULE_BOUNDARY), not as a trim (`rejection_cache.vu_only_trims`).
    SCHEDULED = Limit.per_minute("rpm", 100).with_schedule(
        (ScheduleEntry(cron="0 0 1 1 *", scale=0.5),)
    )
    CEILING_MILLI = 50_000

    @staticmethod
    async def _raw(repo, entity_id, shard):
        client = await repo._get_client()
        response = await client.get_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": pk_bucket(repo._namespace_id, entity_id, "gpt-4", shard)},
                "SK": {"S": sk_state()},
            },
        )
        return response.get("Item")

    def _tk(self, repo, item) -> int:
        """The rpm balance at ``NOW``, as a ``tk`` or as the fill instant a pass converted it to."""
        return balance_milli(repo, item, "rpm", self.NOW)

    def _assert_trimmed(self, repo, item) -> None:
        """Converted by the slow pass: a fill instant, which holds no more than its share."""
        assert bucket_attr("rpm", BUCKET_FIELD_FI) in item
        assert bucket_attr("rpm", BUCKET_FIELD_TK) not in item
        assert self._tk(repo, item) <= self.CEILING_MILLI

    @staticmethod
    async def _set_tk(repo, entity_id, shard, tk_milli, *, stamp, limit_name="rpm"):
        """Set shard ``shard``'s balance of a limit; with ``stamp``, also `vu = 0`.

        With ``stamp`` this is what the #680 clamp leaves: a balance above the
        shard's ceiling and the `vu = 0` its trimmed credit writes beside it.
        """
        client = await repo._get_client()
        names = {"#tk": bucket_attr(limit_name, BUCKET_FIELD_TK)}
        values = {":tk": {"N": str(tk_milli)}}
        expression = "SET #tk = :tk"
        if stamp:
            names["#vu"] = BUCKET_FIELD_VU
            values[":zero"] = {"N": "0"}
            expression += ", #vu = :zero"
        await client.update_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": pk_bucket(repo._namespace_id, entity_id, "gpt-4", shard)},
                "SK": {"S": sk_state()},
            },
            UpdateExpression=expression,
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )

    async def _two_shards(self, limiter, entity_id, limit=None, *, also=(), **create):
        """`entity_id` raised to two shards, at a frozen clock, as legacy items.

        ``also`` adds limits beside rpm; the first acquire consumes 1 of every
        one. The raise creates shard 1 holding shard 0's surplus (ADR-156).
        """
        repo = limiter._repository
        repo._now_ms = lambda: self.NOW
        await repo.create_entity(entity_id, **create)
        limits = [limit or self.RPM, *also]
        await repo.set_limits(entity_id, limits, resource="gpt-4")
        consume = {each.name: 1 for each in limits}
        async with limiter.acquire(entity_id, "gpt-4", consume=consume):
            pass
        assert await repo.raise_shards(entity_id, "gpt-4", 1) == 2
        for shard in (0, 1):
            await as_legacy(repo, entity_id, "gpt-4", shard)

    async def test_a_released_credit_is_trimmed_on_the_shard_it_landed_on(self, limiter):
        """Non-cascade: the draw that hits the stamped shard runs the slow pass there."""
        repo = limiter._repository
        await self._two_shards(limiter, "solo")
        with patch("zae_limiter.repository.random.randrange", return_value=1):
            async with limiter.acquire("solo", "gpt-4", consume={"rpm": 1}) as lease:
                await lease.release(rpm=50)  # more than consumed: lands above 50
        stamped = await self._raw(repo, "solo", 1)
        assert stamped[BUCKET_FIELD_VU]["N"] == "0"
        # Raw: a reader caps a `tk` at the ceiling, and the surplus is the point
        assert int(stamped[bucket_attr("rpm", BUCKET_FIELD_TK)]["N"]) > self.CEILING_MILLI

        with patch("zae_limiter.repository.random.randrange", return_value=1):
            async with limiter.acquire("solo", "gpt-4", consume={"rpm": 1}):
                pass

        shard1 = await self._raw(repo, "solo", 1)
        assert BUCKET_FIELD_VU not in shard1
        self._assert_trimmed(repo, shard1)

    async def test_a_soft_limit_in_debt_does_not_hide_the_stamp(self, limiter):
        """A soft limit in debt beside the stamped hard one is still a stamp failure.

        A live soft stamp admits the soft limit whatever its balance, so the
        write failed only on `vu`. Judging the soft limit's debt as a short
        balance (#741 review) sent the slow pass elsewhere and kept the stamp.
        """
        repo = limiter._repository
        soft_tpm = Limit.per_minute("tpm", 1000, soft=True)
        await self._two_shards(limiter, "metered", also=(soft_tpm,))
        await self._set_tk(repo, "metered", 1, 98_000, stamp=True)
        await self._set_tk(repo, "metered", 1, -5_000, stamp=False, limit_name="tpm")
        # The fast path draws shard 1; any re-draw after it gets 0.
        draws = iter([1, 0, 0, 0])
        with patch("zae_limiter.repository.random.randrange", lambda n: next(draws)):
            async with limiter.acquire("metered", "gpt-4", consume={"rpm": 1, "tpm": 1}):
                pass

        shard1 = await self._raw(repo, "metered", 1)
        assert BUCKET_FIELD_VU not in shard1
        self._assert_trimmed(repo, shard1)

    async def test_a_probe_that_hits_the_stamped_shard_runs_the_slow_pass_there(self, limiter):
        """Non-cascade: shard 0 is drained, so the shard retry probes the stamped shard.

        Before #741 the probe's stamp failure read as exhausted: with two
        shards nothing was left to probe, so the acquire was rejected on shard
        0's balance while shard 1 held room, and the stamp stayed.
        """
        repo = limiter._repository
        await self._two_shards(limiter, "probe")
        await self._set_tk(repo, "probe", 1, 98_000, stamp=True)
        await self._set_tk(repo, "probe", 0, 0, stamp=False)

        with patch("zae_limiter.repository.random.randrange", return_value=0):
            async with limiter.acquire("probe", "gpt-4", consume={"rpm": 1}):
                pass

        shard1 = await self._raw(repo, "probe", 1)
        assert BUCKET_FIELD_VU not in shard1
        assert self._tk(repo, shard1) == self.CEILING_MILLI - 1000
        assert self._tk(repo, await self._raw(repo, "probe", 0)) == 0

    async def test_a_cascading_child_is_trimmed_on_its_stamped_shard(self, limiter):
        repo = limiter._repository
        repo._now_ms = lambda: self.NOW
        await repo.create_entity("org")
        await repo.set_limits("org", [Limit.per_minute("rpm", 1000)], resource="gpt-4")
        await self._two_shards(limiter, "child", parent_id="org", cascade=True)
        await self._set_tk(repo, "child", 1, 98_000, stamp=True)
        # The fast path draws child shard 1; any re-draw after it gets 0.
        draws = iter([1, 0, 0, 0])
        with patch("zae_limiter.repository.random.randrange", lambda n: next(draws)):
            async with limiter.acquire("child", "gpt-4", consume={"rpm": 1}):
                pass

        shard1 = await self._raw(repo, "child", 1)
        assert BUCKET_FIELD_VU not in shard1
        self._assert_trimmed(repo, shard1)

    async def _sharded_parent(self, limiter, limit):
        """`kid` (one shard, cascading) under `boss` (two shards, 1 stamped)."""
        repo = limiter._repository
        await self._two_shards(limiter, "boss", limit=limit)
        await repo.create_entity("kid", parent_id="boss", cascade=True)
        await repo.set_limits("kid", [Limit.per_minute("rpm", 1000)], resource="gpt-4")
        with patch("zae_limiter.repository.random.randrange", return_value=0):
            async with limiter.acquire("kid", "gpt-4", consume={"rpm": 1}):
                pass
        await self._set_tk(repo, "boss", 1, 98_000, stamp=True)

    async def _acquire_drawing_parent_shard_1_first(self, limiter):
        # Every fast-path draw of the parent is shard 1; once the slow path
        # starts, every draw is 0, so only a pinned shard lands on 1.
        slow = []
        real_slow_acquire = limiter._slow_acquire

        async def slow_acquire(*args, **kwargs):
            slow.append(True)
            return await real_slow_acquire(*args, **kwargs)

        with (
            patch("zae_limiter.repository.random.randrange", lambda n: 0 if slow else 1),
            patch.object(limiter, "_slow_acquire", slow_acquire),
        ):
            async with limiter.acquire("kid", "gpt-4", consume={"rpm": 1}):
                pass

    async def test_a_cascade_parent_is_trimmed_on_its_stamped_shard(self, limiter):
        """A trim-only `vu = 0` on the parent's drawn shard."""
        repo = limiter._repository
        await self._sharded_parent(limiter, self.RPM)
        await self._acquire_drawing_parent_shard_1_first(limiter)

        shard1 = await self._raw(repo, "boss", 1)
        assert BUCKET_FIELD_VU not in shard1
        self._assert_trimmed(repo, shard1)

    async def test_a_stamped_parent_shard_is_pinned_when_the_child_goes_slow(self, limiter):
        """The warm parallel path: the child must take the slow path as well.

        Child and parent are written at once; the child's write fails on a
        drained balance a refill will restore, and the parent's on its stamp
        only. No parent-only attempt runs, so the full slow path must be
        pinned to the stamped parent shard, not re-draw it.
        """
        repo = limiter._repository
        await self._sharded_parent(limiter, self.RPM)
        # Warm the child's cache so the next acquire takes the parallel path.
        with patch("zae_limiter.repository.random.randrange", return_value=0):
            async with limiter.acquire("kid", "gpt-4", consume={"rpm": 1}):
                pass
        await as_legacy(repo, "kid", "gpt-4")
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": pk_bucket(repo._namespace_id, "kid", "gpt-4", 0)},
                "SK": {"S": sk_state()},
            },
            UpdateExpression="SET #tk = :zero, #rf = :rf",
            ExpressionAttributeNames={
                "#tk": bucket_attr("rpm", BUCKET_FIELD_TK),
                "#rf": BUCKET_FIELD_RF,
            },
            ExpressionAttributeValues={
                ":zero": {"N": "0"},
                ":rf": {"N": str(self.NOW - 60_000)},  # a full minute of refill due
            },
        )
        await self._acquire_drawing_parent_shard_1_first(limiter)

        shard1 = await self._raw(repo, "boss", 1)
        assert BUCKET_FIELD_VU not in shard1
        assert self._tk(repo, shard1) == self.CEILING_MILLI - 1000

    async def test_a_scheduled_cascade_parent_is_materialised_on_its_stamped_shard(self, limiter):
        """A `vu = 0` on a scheduled parent shard reads as a closed window.

        Before #741 the parent's SCHEDULE_BOUNDARY left its shard unpinned
        ("every shard crosses the boundary at once"): true for a cron boundary,
        not for a per-shard stamp. The slow path re-drew shard 0, and shard 1
        kept `vu = 0` and its balance above the ceiling.
        """
        repo = limiter._repository
        await self._sharded_parent(limiter, self.SCHEDULED)
        await self._acquire_drawing_parent_shard_1_first(limiter)

        shard1 = await self._raw(repo, "boss", 1)
        assert int(shard1[BUCKET_FIELD_VU]["N"]) > self.NOW
        self._assert_trimmed(repo, shard1)


# ---------------------------------------------------------------------------
# Calendar resets (#222 §3.6) — a crossed reset edge sets the balance back to
# the effective capacity, before admission, without ever touching `tc`.
# ---------------------------------------------------------------------------

RESET_NY = ZoneInfo("America/New_York")


def _ny(s: str) -> int:
    """An ISO local time in America/New_York, as epoch milliseconds."""
    return int(datetime.fromisoformat(s).replace(tzinfo=RESET_NY).timestamp() * 1000)


# ADR-137: a quota is built in one call. `per_day(...).with_reset_schedule(...)`
# raises, because the intermediate value is a positive rate beside a reset.
RPD = Limit.quota("rpd", 10_000, cron="0 0 * * *", tz="America/New_York")


class TestApplyResetEdge:
    """The reset decision, isolated from DynamoDB (#222 §3.6).

    ``_apply_reset_edge`` answers one question — "has a rising reset edge been
    crossed since this item was last refilled?" — and, when it has, sets the
    balance to the shard's share of the capacity in force *at that instant*.
    """

    @staticmethod
    def _state(**kwargs) -> BucketState:
        base = dict(
            entity_id="user-1",
            resource="gpt-4",
            limit_name="rpd",
            tokens_milli=0,
            last_refill_ms=_ny("2026-09-15 18:00"),
            capacity_milli=10_000_000,
            # A quota does not drip (ADR-137), so the stored rate is zero and
            # the period is the inert `_QUOTA_REFILL_PERIOD_SECONDS`.
            refill_amount_milli=0,
            refill_period_ms=1_000,
        )
        base.update(kwargs)
        return BucketState(**base)

    def test_sets_tokens_to_the_effective_capacity(self):
        state = self._state()
        assert RateLimiter._apply_reset_edge(RPD, state, _ny("2026-09-16 09:00")) is True
        assert state.tokens_milli == 10_000_000

    def test_uses_the_shards_share(self):
        """Resetting every shard to the undivided capacity multiplies the
        entity's quota by shard_count (§3.6)."""
        state = self._state(shard_count=4)
        assert RateLimiter._apply_reset_edge(RPD, state, _ny("2026-09-16 09:00")) is True
        assert state.tokens_milli == 2_500_000

    def test_respects_a_concurrent_param_schedule(self):
        """A reset landing inside a 0.5x window restores half — the limit in
        force, not the base. Effective params first, balance second."""
        limit = RPD.with_schedule(
            (ScheduleEntry(cron="* 0-6 * * *", tz="America/New_York", scale=0.5),)
        )
        state = self._state(sched=limit.schedule)
        assert RateLimiter._apply_reset_edge(limit, state, _ny("2026-09-16 03:00")) is True
        assert state.tokens_milli == 5_000_000

    def test_no_edge_since_the_last_refill_changes_nothing(self):
        state = self._state(tokens_milli=42, last_refill_ms=_ny("2026-09-16 01:00"))
        assert RateLimiter._apply_reset_edge(RPD, state, _ny("2026-09-16 09:00")) is False
        assert state.tokens_milli == 42

    def test_an_edge_exactly_at_the_last_refill_does_not_re_fire(self):
        """``> rf``, not ``>= rf``. The pass that applies a reset stamps ``rf``
        at or after the edge, so ``>=`` would re-apply it on every subsequent
        request and refund everything spent since — an unbounded quota."""
        state = self._state(tokens_milli=42, last_refill_ms=_ny("2026-09-16 00:00"))
        assert RateLimiter._apply_reset_edge(RPD, state, _ny("2026-09-16 09:00")) is False
        assert state.tokens_milli == 42

    def test_two_missed_edges_apply_once(self):
        """Setting the balance to the capacity is idempotent, so one edge is
        enough and ``prev_reset_edge`` reporting only the latest is sufficient.
        An implementation that *added* a window's worth per missed edge would
        hand back 20,000 here."""
        state = self._state(last_refill_ms=_ny("2026-09-14 18:00"))
        assert RateLimiter._apply_reset_edge(RPD, state, _ny("2026-09-16 09:00")) is True
        assert state.tokens_milli == 10_000_000

    def test_a_limit_without_a_reset_schedule_is_untouched(self):
        state = self._state(tokens_milli=7)
        plain = Limit.per_day("rpd", 10_000)
        assert RateLimiter._apply_reset_edge(plain, state, _ny("2026-09-16 09:00")) is False
        assert state.tokens_milli == 7

    def test_a_never_matching_expression_resets_nothing(self):
        """A leap day, out of reach of the scan. ``prev_reset_edge`` returns
        None and nothing happens — the contract Task 2 pins from the other
        side."""
        limit = Limit.quota("rpd", 10_000, cron="0 0 29 2 *", tz="America/New_York")
        state = self._state(tokens_milli=7)
        assert RateLimiter._apply_reset_edge(limit, state, _ny("2026-09-16 09:00")) is False
        assert state.tokens_milli == 7

    def test_debt_is_cleared_rather_than_carried(self):
        """A reset *sets* the balance; it does not add to it. An entity that
        overdrew via adjust() starts the new day whole. This is what makes the
        aggregator's ``ADD (eff_cp - tk_observed)`` the same operation."""
        state = self._state(tokens_milli=-3_000_000)
        assert RateLimiter._apply_reset_edge(RPD, state, _ny("2026-09-16 09:00")) is True
        assert state.tokens_milli == 10_000_000

    def test_the_wcu_carrier_is_exempt(self):
        """``rsched`` is an item-level attribute that applies to every limit on
        the item by default, and the aggregator has to exempt ``wcu`` by hand.
        On the client it is free — ``Limit._carrier()`` never sets a reset
        schedule — but "free" is a property to pin, not to assume."""
        wcu_state = self._state(
            limit_name="wcu",
            capacity_milli=1_000_000,
            refill_amount_milli=1_000_000,
            refill_period_ms=60_000,
        )
        carrier = Limit._carrier(wcu_state)
        assert carrier.reset_schedule == ()
        assert RateLimiter._apply_reset_edge(carrier, wcu_state, _ny("2026-09-16 09:00")) is False
        assert wcu_state.tokens_milli == 0


class TestResetMaterialisationThroughAcquire:
    """The reset must gate admission, not just the write that follows it."""

    @staticmethod
    def _slow(limiter):
        """The same moto repository, forced onto the slow path.

        The speculative fast path is a conditional UpdateItem that never
        evaluates a schedule; in production it reaches the slow path because
        `vu` expires at the reset edge. Here we go straight there.
        """
        return RateLimiter(repository=limiter._repository, speculative_writes=False)

    @staticmethod
    async def _raw(repo, entity_id, resource="gpt-4", shard=0):
        client = await repo._get_client()
        response = await client.get_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": pk_bucket(repo._namespace_id, entity_id, resource, shard)},
                "SK": {"S": sk_state()},
            },
        )
        return response["Item"]

    @staticmethod
    async def _bucket(repo, entity_id, limit_name="rpd", resource="gpt-4"):
        return next(
            b
            for b in await repo.get_buckets(entity_id, resource=resource)
            if b.limit_name == limit_name
        )

    async def test_the_quota_comes_back_in_one_lump(self, limiter):
        """Burn 10,000 at 23:00, cross midnight, spend 9,000 at 00:30.

        Without the reset the second acquire raises outright: a quota does not
        drip (ADR-137), so the 90 minutes between the two calls return exactly
        nothing and the balance is still 0. That is what makes this
        discriminating rather than a restatement of the balance — and it is
        also why the final assertion is an exact 1_000_000 with no drip term.
        """
        repo = limiter._repository
        slow = self._slow(limiter)
        await repo.set_limits("reset-1", [RPD], resource="gpt-4")

        repo._now_ms = lambda: _ny("2026-09-15 23:00")
        async with slow.acquire("reset-1", "gpt-4", consume={"rpd": 10_000}):
            pass

        repo._now_ms = lambda: _ny("2026-09-16 00:30")
        # The clock seam does not reach config_cache.py, which still calls
        # time.time(), so without this the resolved Limit — and its
        # reset_schedule — is the one cached before the jump.
        await repo.invalidate_config_cache()

        async with slow.acquire("reset-1", "gpt-4", consume={"rpd": 9_000}):
            pass

        assert (await self._bucket(repo, "reset-1")).tokens_milli == 1_000_000

    async def test_the_reset_never_touches_tc(self, limiter):
        """The total-consumed counter must stay monotonic across the edge.

        19,000 tokens were consumed across the two calls and `tc` must say so.
        An implementation that expressed the reset by rewriting the item, or by
        crediting `tc`, fails here — the failure mode #471's `reset_bucket()`
        had, and the reason `.claude/rules/design-validation.md` exists.
        """
        repo = limiter._repository
        slow = self._slow(limiter)
        await repo.set_limits("reset-2", [RPD], resource="gpt-4")

        repo._now_ms = lambda: _ny("2026-09-15 23:00")
        async with slow.acquire("reset-2", "gpt-4", consume={"rpd": 10_000}):
            pass

        repo._now_ms = lambda: _ny("2026-09-16 00:30")
        await repo.invalidate_config_cache()
        async with slow.acquire("reset-2", "gpt-4", consume={"rpd": 9_000}):
            pass

        assert (await self._bucket(repo, "reset-2")).total_consumed_milli == 19_000_000

    async def test_the_reset_gates_admission_not_just_the_write(self, limiter):
        """The whole point of the seam's position.

        The quota is burnt to exactly 0 before midnight and the post-midnight
        request asks for the *entire* allowance. Applied after `_admit_limit`
        the balance would be right in DynamoDB and the request still rejected;
        applied before it, the request is admitted against the restored quota.
        """
        repo = limiter._repository
        slow = self._slow(limiter)
        await repo.set_limits("reset-gate", [RPD], resource="gpt-4")

        repo._now_ms = lambda: _ny("2026-09-15 23:00")
        async with slow.acquire("reset-gate", "gpt-4", consume={"rpd": 10_000}):
            pass
        assert (await self._bucket(repo, "reset-gate")).tokens_milli == 0

        repo._now_ms = lambda: _ny("2026-09-16 00:30")
        await repo.invalidate_config_cache()
        async with slow.acquire("reset-gate", "gpt-4", consume={"rpd": 10_000}):
            pass
        assert (await self._bucket(repo, "reset-gate")).tokens_milli == 0

    async def test_an_idle_bucket_resets_on_wake_not_at_the_edge(self, limiter):
        """Idle 18:00 -> 09:00 the next morning: the missed midnight is found
        by the backwards scan and applied by the 09:00 pass (§3.6)."""
        repo = limiter._repository
        slow = self._slow(limiter)
        await repo.set_limits("reset-3", [RPD], resource="gpt-4")

        repo._now_ms = lambda: _ny("2026-09-15 18:00")
        async with slow.acquire("reset-3", "gpt-4", consume={"rpd": 10_000}):
            pass

        repo._now_ms = lambda: _ny("2026-09-16 09:00")
        await repo.invalidate_config_cache()
        async with slow.acquire("reset-3", "gpt-4", consume={"rpd": 10_000}):
            pass

        assert (await self._bucket(repo, "reset-3")).tokens_milli == 0

    async def test_two_missed_midnights_still_hand_back_one_allowance(self, limiter):
        """Idle across *two* edges. Setting the balance is idempotent, so the
        entity gets one day's quota back, not two."""
        repo = limiter._repository
        slow = self._slow(limiter)
        await repo.set_limits("reset-idle2", [RPD], resource="gpt-4")

        repo._now_ms = lambda: _ny("2026-09-14 18:00")
        async with slow.acquire("reset-idle2", "gpt-4", consume={"rpd": 10_000}):
            pass

        repo._now_ms = lambda: _ny("2026-09-16 09:00")
        await repo.invalidate_config_cache()
        async with slow.acquire("reset-idle2", "gpt-4", consume={"rpd": 1_000}):
            pass

        assert (await self._bucket(repo, "reset-idle2")).tokens_milli == 9_000_000

    async def test_only_the_limit_carrying_the_reset_is_restored(self, limiter):
        """One item, two limits, one `rf` — but the reset is decided per limit.

        `rpm` drips and carries no reset; `rpd` is a quota that does. Crossing
        midnight must not hand `rpm` its ceiling back, which an item-level
        reset would.
        """
        repo = limiter._repository
        slow = self._slow(limiter)
        # Ceiling 100, but only 10 a minute, so 90 seconds of drip is visibly
        # short of the ceiling an item-level reset would have restored.
        rpm = Limit.custom("rpm", capacity=100, refill_amount=10, refill_period_seconds=60)
        await repo.set_limits("reset-multi", [RPD, rpm], resource="gpt-4")

        repo._now_ms = lambda: _ny("2026-09-15 23:59")
        async with slow.acquire("reset-multi", "gpt-4", consume={"rpd": 10_000, "rpm": 100}):
            pass
        assert (await self._bucket(repo, "reset-multi", "rpm")).tokens_milli == 0

        # 30 seconds past midnight, 90 seconds after the burn: the daily quota
        # resets in full, while `rpm` has earned 15 tokens of drip and no more.
        repo._now_ms = lambda: _ny("2026-09-16 00:00:30")
        await repo.invalidate_config_cache()
        async with slow.acquire("reset-multi", "gpt-4", consume={"rpd": 0, "rpm": 0}):
            pass

        assert (await self._bucket(repo, "reset-multi", "rpd")).tokens_milli == 10_000_000
        assert (await self._bucket(repo, "reset-multi", "rpm")).tokens_milli == 15_000

    async def test_a_cascading_child_resets_both_items(self, limiter):
        """Child and parent are separate items with separate `rf` stamps, and
        each is reset from its own resolved limits.

        Both items' `vu` expire at the edge, so this runs through the *full*
        slow path — `_try_parent_only_acquire` is covered separately below,
        because a boundary-expired parent is routed away from it by design.
        """
        repo = limiter._repository
        await limiter.create_entity("org-1")
        await limiter.create_entity("key-1", parent_id="org-1", cascade=True)
        await repo.set_limits("org-1", [RPD], resource="gpt-4")
        await repo.set_limits("key-1", [RPD], resource="gpt-4")

        repo._now_ms = lambda: _ny("2026-09-15 23:00")
        async with limiter.acquire("key-1", "gpt-4", consume={"rpd": 10_000}):
            pass

        repo._now_ms = lambda: _ny("2026-09-16 00:30")
        await repo.invalidate_config_cache()
        async with limiter.acquire("key-1", "gpt-4", consume={"rpd": 9_000}):
            pass

        assert (await self._bucket(repo, "org-1")).tokens_milli == 1_000_000
        assert (await self._bucket(repo, "key-1")).tokens_milli == 1_000_000

    async def test_the_parent_only_slow_path_also_resets(self, limiter):
        """`_try_parent_only_acquire` builds its own LeaseEntry list and is a
        second, easily-missed seam.

        Driven directly, because the fast path routes a *boundary-expired*
        parent to the full slow path rather than here — this seam is reached
        only when the parent's `vu` is intact (an item predating the schedule,
        or one whose other limits forced the fallback) while a reset edge has
        still been crossed since its `rf`. Without the reset here, the parent
        is exhausted and the method returns None, which the caller reads as a
        rejection and compensates the child for.
        """
        repo = limiter._repository
        slow = self._slow(limiter)
        await repo.set_limits("po-org", [RPD], resource="gpt-4")

        repo._now_ms = lambda: _ny("2026-09-15 23:00")
        async with slow.acquire("po-org", "gpt-4", consume={"rpd": 10_000}):
            pass
        assert (await self._bucket(repo, "po-org")).tokens_milli == 0

        repo._now_ms = lambda: _ny("2026-09-16 00:30")
        await repo.invalidate_config_cache()
        lease = await limiter._try_parent_only_acquire("po-org", "gpt-4", {"rpd": 9_000}, [], 0, 1)

        assert lease is not None, "the restored quota must admit the request"
        assert (await self._bucket(repo, "po-org")).tokens_milli == 1_000_000
        # ADR-145 I3: the parent's reset re-grants it at its own count.
        assert (await self._raw(repo, "po-org"))[bucket_attr("rpd", BUCKET_FIELD_GC)] == {"N": "1"}

    async def test_vu_is_stamped_for_a_reset_only_limit(self, limiter):
        """A limit with a reset schedule and no parameter schedule still needs
        `vu`, or the fast path never yields and the reset never fires.

        This is the whole daily-quota shape.
        """
        repo = limiter._repository
        slow = self._slow(limiter)
        await repo.set_limits("reset-4", [RPD], resource="gpt-4")

        repo._now_ms = lambda: _ny("2026-09-15 23:00")
        async with slow.acquire("reset-4", "gpt-4", consume={"rpd": 1}):
            pass

        item = await self._raw(repo, "reset-4")
        assert int(item[BUCKET_FIELD_VU]["N"]) == _ny("2026-09-16 00:00")

    async def test_vu_is_the_earlier_of_a_param_boundary_and_a_reset_edge(self, limiter):
        """Both tuples vote. The 0.5x window closes at 07:00, three hours
        before the reset would fire again, so `vu` is the window's edge —
        a `vu` taken from the reset alone would be 17 hours late."""
        repo = limiter._repository
        slow = self._slow(limiter)
        night = RPD.with_schedule(
            (ScheduleEntry(cron="* 0-6 * * *", tz="America/New_York", scale=0.5),)
        )
        await repo.set_limits("reset-5", [night], resource="gpt-4")

        repo._now_ms = lambda: _ny("2026-09-16 03:00")
        async with slow.acquire("reset-5", "gpt-4", consume={"rpd": 1}):
            pass

        item = await self._raw(repo, "reset-5")
        assert int(item[BUCKET_FIELD_VU]["N"]) == _ny("2026-09-16 07:00")

    async def test_an_edge_crossed_between_the_two_clock_readings_is_not_lost(self, limiter):
        """The acquire path and `_commit_initial()` read the clock a round trip
        apart, and `rf` is stamped at the *later* reading.

        An edge that falls in that gap is invisible to `_apply_reset_edge`,
        which ran at the earlier one — and the `rf` it then stamps is already
        past the edge, so the *next* pass skips it too, and the aggregator,
        reading the same `rf` off the stream image, skips it as well. A whole
        period's quota disappears with no error anywhere. The commit
        re-expresses the delta rather than letting that happen.
        """
        repo = limiter._repository
        slow = self._slow(limiter)
        await repo.set_limits("reset-race", [RPD], resource="gpt-4")

        repo._now_ms = lambda: _ny("2026-09-15 23:00")
        async with slow.acquire("reset-race", "gpt-4", consume={"rpd": 10_000}):
            pass
        assert (await self._bucket(repo, "reset-race")).tokens_milli == 0

        from zae_limiter.lease import Lease

        original = Lease._commit_initial

        async def commit_after_midnight(lease_self):
            repo._now_ms = lambda: _ny("2026-09-16 00:00:01")
            return await original(lease_self)

        repo._now_ms = lambda: _ny("2026-09-15 23:59:59")
        await repo.invalidate_config_cache()
        with patch.object(Lease, "_commit_initial", commit_after_midnight):
            async with slow.acquire("reset-race", "gpt-4", consume={"rpd": 0}):
                pass

        bucket = await self._bucket(repo, "reset-race")
        assert bucket.tokens_milli == 10_000_000, "the edge crossed mid-pass still applies"
        assert bucket.total_consumed_milli == 10_000_000, "and `tc` is still monotonic"
        # ADR-145 I3: the commit-time reset is a re-grant like any other.
        raw = await self._raw(repo, "reset-race")
        assert raw[bucket_attr("rpd", BUCKET_FIELD_GC)] == {"N": "1"}


class TestResetStampsGrantCount:
    """ADR-145 I3/I4: a reset or roll writes gc = the item's shard count, pinned."""

    _slow = staticmethod(TestResetMaterialisationThroughAcquire._slow)
    _raw = staticmethod(TestResetMaterialisationThroughAcquire._raw)
    _bucket = staticmethod(TestResetMaterialisationThroughAcquire._bucket)

    async def test_calendar_reset_writes_gc(self, limiter):
        repo = limiter._repository
        slow = self._slow(limiter)
        await repo.set_limits("gc-reset", [RPD], resource="gpt-4")

        repo._now_ms = lambda: _ny("2026-09-15 23:00")
        async with slow.acquire("gc-reset", "gpt-4", consume={"rpd": 1}):
            pass

        repo._now_ms = lambda: _ny("2026-09-16 00:30")
        await repo.invalidate_config_cache()
        with patch.object(repo, "build_composite_normal", wraps=repo.build_composite_normal) as spy:
            async with slow.acquire("gc-reset", "gpt-4", consume={"rpd": 1}):
                pass
        assert spy.call_args.kwargs["grant_counts"] == {"rpd": 1}
        assert spy.call_args.kwargs["pin_shard_count"] == 1

        raw = await self._raw(repo, "gc-reset")
        assert raw[bucket_attr("rpd", BUCKET_FIELD_GC)] == {"N": "1"}
        assert (await self._bucket(repo, "gc-reset")).grant_count == 1

    async def test_window_roll_writes_gc(self, limiter):
        session = Limit.quota("session", 1_000, reset_after=timedelta(hours=5))
        repo = limiter._repository
        slow = self._slow(limiter)
        await repo.set_limits("gc-roll", [session], resource="gpt-4")

        t0 = _ny("2026-09-15 09:00")
        repo._now_ms = lambda: t0
        async with slow.acquire("gc-roll", "gpt-4", consume={"session": 1}):
            pass

        repo._now_ms = lambda: t0 + 6 * 3_600_000
        await repo.invalidate_config_cache()
        with patch.object(repo, "build_composite_normal", wraps=repo.build_composite_normal) as spy:
            async with slow.acquire("gc-roll", "gpt-4", consume={"session": 1}):
                pass
        assert spy.call_args.kwargs["grant_counts"] == {"session": 1}
        assert spy.call_args.kwargs["pin_shard_count"] == 1

        raw = await self._raw(repo, "gc-roll")
        assert raw[bucket_attr("session", BUCKET_FIELD_GC)] == {"N": "1"}

    async def test_a_pass_without_a_reset_writes_no_gc_and_no_pin(self, limiter):
        """Only a reset or roll grants; a plain slow pass leaves `gc` alone."""
        repo = limiter._repository
        slow = self._slow(limiter)
        await repo.set_limits("gc-none", [RPD], resource="gpt-4")

        repo._now_ms = lambda: _ny("2026-09-15 23:00")
        async with slow.acquire("gc-none", "gpt-4", consume={"rpd": 1}):
            pass
        before = (await self._raw(repo, "gc-none")).get(bucket_attr("rpd", BUCKET_FIELD_GC))

        repo._now_ms = lambda: _ny("2026-09-15 23:30")
        with patch.object(repo, "build_composite_normal", wraps=repo.build_composite_normal) as spy:
            async with slow.acquire("gc-none", "gpt-4", consume={"rpd": 1}):
                pass
        assert spy.call_args.kwargs["grant_counts"] == {}
        assert spy.call_args.kwargs["pin_shard_count"] is None
        after = (await self._raw(repo, "gc-none")).get(bucket_attr("rpd", BUCKET_FIELD_GC))
        assert after == before

    async def test_normal_write_pins_shard_count_when_granting(self, limiter):
        update = limiter._repository.build_composite_normal(
            entity_id="e1",
            resource="gpt-4",
            consumed={"rpd": 1000},
            refill_amounts={"rpd": 0},
            now_ms=10,
            expected_rf=5,
            grant_counts={"rpd": 4},
            pin_shard_count=4,
        )["Update"]
        assert "#gc0 = :gc0" in update["UpdateExpression"]
        assert update["ExpressionAttributeNames"]["#gc0"] == bucket_attr("rpd", BUCKET_FIELD_GC)
        assert update["ExpressionAttributeValues"][":gc0"] == {"N": "4"}
        assert "#pinsc <= :pinsc" in update["ConditionExpression"]
        assert update["ExpressionAttributeValues"][":pinsc"] == {"N": "4"}


# ---------------------------------------------------------------------------
# Boundary-aware retry estimates on the query surface (#222 §7, surface Task 5)
# ---------------------------------------------------------------------------

NIGHT_HALF = (ScheduleEntry(cron="* 0-6 * * *", tz="America/New_York", scale=0.5),)


class TestCheckAvailabilityIsScheduleAware:
    """The query surface must agree with the rejection path at one instant.

    `available()` and `time_until_available()` are thin wrappers over
    `check_availability()` (#473), so converting it converts all three. Missing
    it would leave `acquire()` saying "at midnight" while the display said "in
    eleven hours" about the same bucket at the same instant.

    These run against a real (moto-backed) repository: the schedules reach the
    walk through `_deserialize_limits`, which decodes `l_{name}_sched` and
    `l_{name}_rsched` off the config item, so this half of Task 5 is verified
    end to end rather than through a constructed `BucketState`.
    """

    async def test_reports_the_scheduled_capacity_for_a_missing_bucket(self, limiter):
        """The no-bucket branch reported `limit.capacity` outright; inside a
        0.5x window that is twice what the first acquire would admit."""
        repo = limiter._repository
        await repo.set_limits(
            "ca-1", [Limit.per_minute("rpm", 1000).with_schedule(NIGHT_HALF)], resource="gpt-4"
        )
        repo._now_ms = lambda: _ny("2026-09-16 03:00")
        await repo.invalidate_config_cache()

        check = await limiter.check_availability("ca-1", "gpt-4")
        assert check.status("rpm").available == 500

    async def test_the_same_limit_outside_the_window_reports_the_base(self, limiter):
        """Discriminates the test above against a hardcoded halving."""
        repo = limiter._repository
        await repo.set_limits(
            "ca-1b", [Limit.per_minute("rpm", 1000).with_schedule(NIGHT_HALF)], resource="gpt-4"
        )
        repo._now_ms = lambda: _ny("2026-09-15 14:00")
        await repo.invalidate_config_cache()

        check = await limiter.check_availability("ca-1b", "gpt-4")
        assert check.status("rpm").available == 1000

    async def test_clamps_a_live_balance_to_the_scheduled_capacity(self, limiter):
        """The other base-capacity site: `min(total_across_shards,
        limit.capacity)`. A bucket full at 1000 entering a 0.5x window reports
        500, not 1000 — the surplus is unspendable (#222 §3.3)."""
        repo = limiter._repository
        await repo.set_limits(
            "ca-2", [Limit.per_minute("rpm", 1000).with_schedule(NIGHT_HALF)], resource="gpt-4"
        )
        repo._now_ms = lambda: _ny("2026-09-15 14:00")  # outside the window
        await repo.invalidate_config_cache()
        async with limiter.acquire("ca-2", "gpt-4", consume={"rpm": 1}):
            pass

        repo._now_ms = lambda: _ny("2026-09-16 03:00")  # inside it
        await repo.invalidate_config_cache()
        check = await limiter.check_availability("ca-2", "gpt-4")
        assert check.status("rpm").available == 500

    async def test_the_wait_walks_boundaries(self, limiter):
        """A daily quota's honest answer is "at midnight". Before this it was
        0.0 — "retry now", an hour early and repeatedly (#530)."""
        repo = limiter._repository
        await repo.set_limits("ca-3", [RPD], resource="gpt-4")
        repo._now_ms = lambda: _ny("2026-09-15 23:00")
        await repo.invalidate_config_cache()
        async with limiter.acquire("ca-3", "gpt-4", consume={"rpd": 10_000}):
            pass

        check = await limiter.check_availability("ca-3", "gpt-4", needed={"rpd": 5_000})
        assert check.status("rpd").available == 0
        assert check.status("rpd").retry_after_seconds == pytest.approx(3600.001, abs=0.5)

    async def test_a_pending_reset_is_reflected_in_the_balance(self, limiter):
        """The bucket crossed midnight and nothing has touched it since, so
        disk still holds the burnt balance. Without this the display says
        "0 remaining, resets tomorrow" while the very next acquire restores the
        quota immediately."""
        repo = limiter._repository
        await repo.set_limits("ca-4", [RPD], resource="gpt-4")
        repo._now_ms = lambda: _ny("2026-09-15 23:00")
        await repo.invalidate_config_cache()
        async with limiter.acquire("ca-4", "gpt-4", consume={"rpd": 10_000}):
            pass

        repo._now_ms = lambda: _ny("2026-09-16 00:30")
        await repo.invalidate_config_cache()
        check = await limiter.check_availability("ca-4", "gpt-4", needed={"rpd": 5_000})
        assert check.status("rpd").available == 10_000
        assert check.status("rpd").retry_after_seconds == 0.0

    async def test_a_lowering_boundary_lengthens_the_displayed_wait(self):
        """The spec's worked example through the query surface. Verified
        against the walk directly, since `check_availability` sums shards and
        so hands it `shard_count=1`."""
        business = (ScheduleEntry(cron="* 9-17 * * MON-FRI", tz="America/New_York", scale=0.5),)
        got = retry_after_with_schedule(
            deficit_milli=500_000,
            cp_milli=1_000_000,
            ra_milli=1_000_000,
            rp_ms=60_000,
            sched=business,
            now_ms=_ny("2026-09-15 08:59:50"),
        )
        assert got == pytest.approx(50.001, abs=0.002)

    def test_a_pending_reset_is_decided_per_shard(self):
        """Two shards of one quota, only one of them past the edge. Deciding
        per *limit name* instead would report the whole entity restored on the
        strength of a single stale shard."""

        def _shard(rf: str) -> BucketState:
            return BucketState(
                entity_id="ca-7",
                resource="gpt-4",
                limit_name="rpd",
                tokens_milli=0,
                last_refill_ms=_ny(rf),
                capacity_milli=10_000_000,
                refill_amount_milli=0,
                refill_period_ms=86_400_000,
                shard_count=2,
                reset_sched=RPD.reset_schedule,
            )

        now = _ny("2026-09-16 00:30")
        stale = RateLimiter._readable_balance(_shard("2026-09-15 23:00"), RPD, now)
        fresh = RateLimiter._readable_balance(_shard("2026-09-16 00:15"), RPD, now)
        assert stale == 5_000, "the shard that missed the edge reports its restored share"
        assert fresh == 0, "the shard that already applied it keeps its spent balance"

    def test_a_limit_without_a_reset_is_never_pending(self):
        """Discriminates the test above: the edge, not the staleness, is what
        restores the balance."""
        plain = Limit.per_day("rpd", 10_000)
        state = BucketState(
            entity_id="ca-8",
            resource="gpt-4",
            limit_name="rpd",
            tokens_milli=0,
            last_refill_ms=_ny("2026-09-15 23:00"),
            capacity_milli=10_000_000,
            refill_amount_milli=10_000_000,
            refill_period_ms=86_400_000,
        )
        got = RateLimiter._readable_balance(state, plain, _ny("2026-09-16 00:30"))
        assert got == calculate_available(state, _ny("2026-09-16 00:30"))

    async def test_an_unscheduled_entity_is_unchanged(self, limiter):
        """Every existing check_availability assertion in the suite must still
        hold; this is the regression guard for the two capacity sites."""
        repo = limiter._repository
        await repo.set_limits("ca-5", [Limit.per_minute("rpm", 1000)], resource="gpt-4")
        check = await limiter.check_availability("ca-5", "gpt-4", needed={"rpm": 1})
        assert check.status("rpm").available == 1000
        assert check.status("rpm").retry_after_seconds == 0.0

    async def test_time_until_available_agrees_with_check_availability(self, limiter):
        """`time_until_available()` is a wrapper, so it converts with it —
        and this is what would catch it drifting back to a flat estimate."""
        repo = limiter._repository
        await repo.set_limits("ca-6", [RPD], resource="gpt-4")
        repo._now_ms = lambda: _ny("2026-09-15 23:00")
        await repo.invalidate_config_cache()
        async with limiter.acquire("ca-6", "gpt-4", consume={"rpd": 10_000}):
            pass

        wait = await limiter.time_until_available("ca-6", "gpt-4", needed={"rpd": 5_000})
        assert wait == pytest.approx(3600.001, abs=0.5)


class TestSlowPathRejectionWalksBoundaries:
    """Site 2: slow-path admission, reached through `_admit_limit`.

    The slow path attaches the resolved config's schedules to each
    `BucketState` before admission — `sched` was already attached, and the
    reset schedule now travels with it. Without that pairing a quota's
    rejection here quotes the drip ADR-137 says it does not have.
    """

    @staticmethod
    def _slow(limiter):
        return RateLimiter(repository=limiter._repository, speculative_writes=False)

    async def test_an_exhausted_quota_reports_its_reset_edge(self, limiter):
        repo = limiter._repository
        slow = self._slow(limiter)
        await repo.set_limits("slow-q", [RPD], resource="gpt-4")
        repo._now_ms = lambda: _ny("2026-09-15 23:00")
        await repo.invalidate_config_cache()

        async with slow.acquire("slow-q", "gpt-4", consume={"rpd": 10_000}):
            pass

        with pytest.raises(RateLimitExceeded) as exc:
            async with slow.acquire("slow-q", "gpt-4", consume={"rpd": 5_000}):
                pass
        assert exc.value.retry_after_seconds == pytest.approx(3600.001, abs=0.5)

    async def test_a_dripping_limit_is_unchanged(self, limiter):
        """Discriminates the test above: an ordinary limit still reports the
        rate arithmetic, not a calendar instant."""
        repo = limiter._repository
        slow = self._slow(limiter)
        await repo.set_limits("slow-d", [Limit.per_minute("rpm", 100)], resource="gpt-4")
        repo._now_ms = lambda: _ny("2026-09-15 23:00")
        await repo.invalidate_config_cache()

        async with slow.acquire("slow-d", "gpt-4", consume={"rpm": 100}):
            pass

        with pytest.raises(RateLimitExceeded) as exc:
            async with slow.acquire("slow-d", "gpt-4", consume={"rpm": 50}):
                pass
        # 50 tokens at 100/min = 30 s
        assert exc.value.retry_after_seconds == pytest.approx(30.001, abs=0.5)


# ---------------------------------------------------------------------------
# Duration reset windows on the slow path (ADR-139, #623)
# ---------------------------------------------------------------------------

SESSION = Limit.quota("session", 1_000, reset_after=timedelta(hours=5))


def _window_state(**kwargs) -> BucketState:
    """A shard of ``SESSION`` whose balance is spent, window opened at 5_000."""
    base = dict(
        entity_id="e1",
        resource="gpt-4",
        limit_name="session",
        tokens_milli=0,
        last_refill_ms=1_000,
        capacity_milli=1_000_000,
        # A quota does not drip (ADR-137): zero rate, inert period.
        refill_amount_milli=0,
        refill_period_ms=1_000,
        total_consumed_milli=1_000_000,
        shard_count=1,
        window_start_ms=5_000,
        reset_after_seconds=18_000,
    )
    base.update(kwargs)
    return BucketState(**base)


class TestApplyWindowRoll:
    """The duration-window reset, isolated from DynamoDB (ADR-139).

    ``_apply_reset_edge`` with the backwards cron scan replaced by the
    attribute read ``ws > rf``.
    """

    def test_window_roll_fires_when_ws_is_newer_than_rf(self):
        # `ws > rf` is the whole coherence rule: a shard whose window start is
        # newer than its own last materialisation has not applied that window.
        state = _window_state()
        assert RateLimiter._apply_window_roll(SESSION, state, now_ms=6_000) is True
        assert state.tokens_milli == 1_000_000

    def test_window_roll_is_strictly_greater_than(self):
        # `>=` would re-fire on every later request and refund everything
        # spent since — an unbounded quota. Same reasoning as the reset edge.
        state = _window_state(last_refill_ms=5_000)
        assert RateLimiter._apply_window_roll(SESSION, state, now_ms=6_000) is False
        assert state.tokens_milli == 0

    def test_window_roll_resets_to_the_shard_share(self):
        # Resetting every shard to the undivided capacity would multiply the
        # entity's quota by shard_count.
        state = _window_state(shard_count=4)
        assert RateLimiter._apply_window_roll(SESSION, state, now_ms=6_000) is True
        assert state.tokens_milli == 250_000

    def test_window_roll_does_nothing_for_a_cron_quota(self):
        limit = Limit.quota("rpd", 1_000, cron="0 0 * * *")
        state = _window_state(limit_name="rpd", window_start_ms=None, reset_after_seconds=None)
        assert RateLimiter._apply_window_roll(limit, state, now_ms=6_000) is False
        assert state.tokens_milli == 0

    def test_window_roll_leaves_tc_alone(self):
        # The consumption counter must stay monotonic
        # (.claude/rules/design-validation.md).
        state = _window_state()
        before = state.total_consumed_milli
        assert RateLimiter._apply_window_roll(SESSION, state, now_ms=6_000) is True
        assert state.total_consumed_milli == before

    def test_window_roll_clears_debt_rather_than_carrying_it(self):
        state = _window_state(tokens_milli=-3_000_000)
        assert RateLimiter._apply_window_roll(SESSION, state, now_ms=6_000) is True
        assert state.tokens_milli == 1_000_000


class TestOpenWindowIfElapsed:
    """Anchoring a new window: idle-restarting, never tiling (ADR-139)."""

    def test_open_window_does_nothing_inside_the_window(self):
        # Exhaustion inside the window must not move the anchor.
        state = _window_state()
        assert RateLimiter._open_window_if_elapsed(SESSION, state, now_ms=6_000) is None
        assert state.window_start_ms == 5_000

    def test_open_window_anchors_at_now_once_elapsed(self):
        # Idle-restarting: the new window starts at the first use past the old
        # one's end, not at `ws_old + rsa` (a grid tile).
        now = 5_000 + 3 * 18_000_000 + 7
        state = _window_state()
        assert RateLimiter._open_window_if_elapsed(SESSION, state, now_ms=now) == now
        assert state.window_start_ms == now
        assert state.window_end_ms == now + 18_000_000

    def test_open_window_fires_exactly_at_the_end(self):
        # The window is half-open, [ws, ws + rsa): its end instant belongs to
        # the next window, the same instant `vu` stops admitting fast writes.
        end = 5_000 + 18_000_000
        state = _window_state()
        assert RateLimiter._open_window_if_elapsed(SESSION, state, now_ms=end) == end

    def test_open_window_opens_the_first_window_when_ws_is_absent(self):
        # A shard stamped before its limit gained a window carries `rsa` and
        # no `ws`; the first materialising pass opens it.
        state = _window_state(window_start_ms=None)
        assert RateLimiter._open_window_if_elapsed(SESSION, state, now_ms=9_000) == 9_000
        assert state.window_start_ms == 9_000

    def test_open_window_ignores_a_limit_without_reset_after(self):
        limit = Limit.quota("rpd", 1_000, cron="0 0 * * *")
        state = _window_state(limit_name="rpd", window_start_ms=None)
        assert RateLimiter._open_window_if_elapsed(limit, state, now_ms=9_000) is None
        assert state.window_start_ms is None

    def test_open_then_roll_compose_into_one_pass(self):
        now = 5_000 + 18_000_000 + 1
        state = _window_state(last_refill_ms=5_000)
        assert RateLimiter._open_window_if_elapsed(SESSION, state, now_ms=now) == now
        assert RateLimiter._apply_window_roll(SESSION, state, now_ms=now) is True
        assert state.tokens_milli == 1_000_000


class TestTheOpenerResetsItsOwnWindow:
    """The pass that anchors a window resets unconditionally (ADR-139).

    `ws > rf` is the rule for a shard that *sees* a window someone else
    opened. The opener "applies its own reset under its own rf lock": with
    another writer's clock ahead of this one, `rf` can sit after the `now` the
    opener anchors at, and gating its reset on `ws > rf` would anchor a fresh
    window over the dead one's leftovers — and since `ws > rf` never holds
    again after the commit, hold the entity to them for the whole new window.
    """

    def test_the_opener_resets_even_when_rf_is_ahead_of_its_clock(self):
        end = 5_000 + 18_000_000
        now = end + 20
        state = _window_state(tokens_milli=300_000, last_refill_ms=end + 50)
        assert RateLimiter._open_window_if_elapsed(SESSION, state, now_ms=now) == now
        assert state.window_rolled is False, "the shard-side rule would not fire"
        assert RateLimiter._apply_window_roll(SESSION, state, now_ms=now, opened=True) is True
        assert state.tokens_milli == 1_000_000

    def test_opened_does_nothing_for_a_limit_without_a_window(self):
        plain = Limit.per_minute("session", 1_000)
        state = _window_state(tokens_milli=7)
        assert RateLimiter._apply_window_roll(plain, state, now_ms=6_000, opened=True) is False
        assert state.tokens_milli == 7


class TestMaterialisationStampsWindow:
    """`ws + rsa` is the third voting member of `vu`'s minimum.

    See #597 and CLAUDE.md "Session Quotas".
    """

    def test_vu_is_the_window_end_for_a_duration_quota(self):
        state = _window_state()
        vu, reset_ms = RateLimiter._materialisation_stamps(SESSION, state, 6_000)
        assert vu == 5_000 + 18_000_000
        assert reset_ms is None

    def test_vu_is_the_earlier_of_a_param_boundary_and_the_window_end(self):
        limit = SESSION.with_schedule((ScheduleEntry(cron="* 0-6 * * *", tz="UTC", scale=0.5),))
        now = int(datetime(2026, 9, 16, 3, 0, tzinfo=UTC).timestamp() * 1000)
        state = _window_state(window_start_ms=now - 17_000_000)
        vu, _ = RateLimiter._materialisation_stamps(limit, state, now)
        assert vu == now - 17_000_000 + 18_000_000  # 04:00-ish, before 07:00

    def test_a_window_on_the_state_alone_does_not_vote(self):
        # The limit, not the item, decides whether a window is in force.
        plain = Limit.per_minute("session", 1_000)
        vu, _ = RateLimiter._materialisation_stamps(plain, _window_state(), 6_000)
        assert vu is None


async def _raw_bucket(repo, entity_id, resource="gpt-4", shard=0):
    """The raw item of one bucket shard, straight off the table."""
    client = await repo._get_client()
    response = await client.get_item(
        TableName=repo.table_name,
        Key={
            "PK": {"S": pk_bucket(repo._namespace_id, entity_id, resource, shard)},
            "SK": {"S": sk_state()},
        },
    )
    return response["Item"]


async def _stored_ws(repo, entity_id, resource, limit_name, shard=0):
    """``b_{limit}_ws`` off one shard's raw item, or None when absent."""
    item = await _raw_bucket(repo, entity_id, resource, shard)
    attr = item.get(bucket_attr(limit_name, BUCKET_FIELD_WS))
    return None if attr is None else int(attr["N"])


async def _stored_tk(repo, entity_id, resource, limit_name, shard=0):
    """One shard's balance of ``limit_name``, millitokens.

    A quota's (or a legacy item's) stored ``tk`` as is; a dripping limit is a
    fill instant since #821 (ADR-154), read at the repository's clock.
    """
    item = await _raw_bucket(repo, entity_id, resource, shard)
    if bucket_attr(limit_name, BUCKET_FIELD_FI) in item:
        return balance_milli(repo, item, limit_name, repo._now_ms())
    return int(item[bucket_attr(limit_name, BUCKET_FIELD_TK)]["N"])


async def _strip_window(repo, entity_id, resource, limit_name, shard=0):
    """REMOVE ``b_{limit}_ws`` and ``b_{limit}_rsa``: an item stamped before
    its limit gained a window (a resource-level `reset_after` never fans out)."""
    client = await repo._get_client()
    await client.update_item(
        TableName=repo.table_name,
        Key={
            "PK": {"S": pk_bucket(repo._namespace_id, entity_id, resource, shard)},
            "SK": {"S": sk_state()},
        },
        UpdateExpression="REMOVE #ws, #rsa",
        ExpressionAttributeNames={
            "#ws": bucket_attr(limit_name, BUCKET_FIELD_WS),
            "#rsa": bucket_attr(limit_name, BUCKET_FIELD_RSA),
        },
    )


class TestWindowRollThroughAcquire:
    """Duration windows through `acquire()` (ADR-139).

    The fast path is left on: an elapsed window reaches the slow path through
    `vu`, which `ws + rsa` votes into, so these exercise the real route.
    """

    async def test_first_use_anchors_and_stamps_vu_at_the_window_end(self, limiter):
        repo = limiter._repository
        await repo.set_limits("user-1", [SESSION_10], resource="gpt-4")
        repo._now_ms = lambda: T0
        async with limiter.acquire("user-1", "gpt-4", consume={"session": 1}):
            pass
        item = await _raw_bucket(repo, "user-1")
        assert await _stored_ws(repo, "user-1", "gpt-4", "session") == T0
        assert int(item[BUCKET_FIELD_VU]["N"]) == T0 + FIVE_HOURS_MS

    async def test_exhaustion_inside_the_window_does_not_move_the_anchor(self, limiter):
        """ADR-139: only a persisted materialising pass anchors. An exhausted
        quota is still inside the window it already anchored, so a caller
        retrying against it must not keep restarting its own five hours."""
        repo = limiter._repository
        await repo.set_limits("user-1", [SESSION_10], resource="gpt-4")
        repo._now_ms = lambda: T0
        async with limiter.acquire("user-1", "gpt-4", consume={"session": 10}):
            pass
        assert await _stored_ws(repo, "user-1", "gpt-4", "session") == T0

        # 1 hour later, still inside the window, and now exhausted.
        repo._now_ms = lambda: T0 + 3_600_000
        for _ in range(3):
            with pytest.raises(RateLimitExceeded):
                async with limiter.acquire("user-1", "gpt-4", consume={"session": 1}):
                    pass
        assert await _stored_ws(repo, "user-1", "gpt-4", "session") == T0

    async def test_exhaustion_on_the_slow_path_does_not_move_the_anchor_either(self, limiter):
        """The same reading with the fast path off, so the rejection is the
        slow path's `RateLimitExceeded` rather than a 0-WCU fast rejection."""
        repo = limiter._repository
        slow = RateLimiter(repository=repo, speculative_writes=False)
        await repo.set_limits("user-1", [SESSION_10], resource="gpt-4")
        repo._now_ms = lambda: T0
        async with slow.acquire("user-1", "gpt-4", consume={"session": 10}):
            pass
        repo._now_ms = lambda: T0 + 3_600_000
        with pytest.raises(RateLimitExceeded):
            async with slow.acquire("user-1", "gpt-4", consume={"session": 1}):
                pass
        assert await _stored_ws(repo, "user-1", "gpt-4", "session") == T0

    async def test_the_window_rolls_the_balance_back_in_one_lump(self, limiter):
        """Spend the allowance, cross the window's end, spend it all again.
        A quota does not drip, so without the roll the second acquire raises."""
        repo = limiter._repository
        await repo.set_limits("user-1", [SESSION_10], resource="gpt-4")
        repo._now_ms = lambda: T0
        async with limiter.acquire("user-1", "gpt-4", consume={"session": 10}):
            pass

        now = T0 + FIVE_HOURS_MS + 1
        repo._now_ms = lambda: now
        async with limiter.acquire("user-1", "gpt-4", consume={"session": 10}):
            pass

        bucket = next(b for b in await repo.get_buckets("user-1", resource="gpt-4"))
        assert bucket.tokens_milli == 0
        assert bucket.total_consumed_milli == 20_000, "`tc` stays monotonic across the roll"
        assert await _stored_ws(repo, "user-1", "gpt-4", "session") == now
        item = await _raw_bucket(repo, "user-1")
        assert int(item[BUCKET_FIELD_VU]["N"]) == now + FIVE_HOURS_MS

    async def test_a_rejection_at_a_boundary_writes_nothing(self, limiter):
        """A pass that crosses a boundary and is then rejected for another
        reason (here: asking for more than the whole allowance) leaves the item
        unchanged. See the plan's "anchoring rule": write-on-enter raises
        before any write, so the restored balance is in-memory only and there
        is no half-applied state. The window anchors at the next request that
        writes.

        **This test encodes a decision.** If the owner prefers the rollover to
        be persisted on a rejection path, this is the test to change, and the
        change is visible rather than silent.
        """
        repo = limiter._repository
        await repo.set_limits("user-1", [SESSION_10], resource="gpt-4")
        repo._now_ms = lambda: T0
        async with limiter.acquire("user-1", "gpt-4", consume={"session": 10}):
            pass
        before = await _raw_bucket(repo, "user-1")

        repo._now_ms = lambda: T0 + FIVE_HOURS_MS + 1
        with pytest.raises(RateLimitExceeded):
            async with limiter.acquire("user-1", "gpt-4", consume={"session": 999_999}):
                pass
        assert await _raw_bucket(repo, "user-1") == before, "nothing was written"
        assert await _stored_ws(repo, "user-1", "gpt-4", "session") == T0

        # And the next admitted request anchors at its own now.
        repo._now_ms = lambda: T0 + FIVE_HOURS_MS + 2
        async with limiter.acquire("user-1", "gpt-4", consume={"session": 1}):
            pass
        assert await _stored_ws(repo, "user-1", "gpt-4", "session") == T0 + FIVE_HOURS_MS + 2
        assert await _stored_tk(repo, "user-1", "gpt-4", "session") == 9_000

    async def test_a_rejection_at_a_boundary_reports_the_rolled_view(self, limiter):
        """Even though nothing is written, the rejection tells the truth about
        what the caller would have got: the restored balance, not the burnt
        one. `resets_at_ms` for the new window is pinned in test_window_reporting."""
        repo = limiter._repository
        await repo.set_limits("user-1", [SESSION_10], resource="gpt-4")
        repo._now_ms = lambda: T0
        async with limiter.acquire("user-1", "gpt-4", consume={"session": 10}):
            pass

        repo._now_ms = lambda: T0 + FIVE_HOURS_MS + 1
        with pytest.raises(RateLimitExceeded) as exc:
            async with limiter.acquire("user-1", "gpt-4", consume={"session": 999_999}):
                pass
        status = next(s for s in exc.value.statuses if s.limit_name == "session")
        assert status.available == 10

    async def test_an_idle_entity_restarts_its_window(self, limiter):
        """Window ends at t0+5h, entity quiet, calls again at t0+11h -> a FRESH
        window starting t0+11h, not a grid tile at t0+10h."""
        repo = limiter._repository
        await repo.set_limits("user-1", [SESSION_10], resource="gpt-4")
        repo._now_ms = lambda: T0
        async with limiter.acquire("user-1", "gpt-4", consume={"session": 1}):
            pass

        repo._now_ms = lambda: T0 + 11 * 3_600_000
        async with limiter.acquire("user-1", "gpt-4", consume={"session": 1}):
            pass
        assert await _stored_ws(repo, "user-1", "gpt-4", "session") == T0 + 11 * 3_600_000
        assert await _stored_tk(repo, "user-1", "gpt-4", "session") == 9_000

    async def test_cascade_parent_and_child_anchor_independently(self, limiter):
        """ADR-139: the parent's window does not track the child's, consistent
        with cascade already treating limits, shards and `disabled` as
        per-entity state."""
        repo = limiter._repository
        await repo.set_resource_defaults("gpt-4", [SESSION_10])
        await repo.create_entity("parent")
        await repo.create_entity("child", parent_id="parent", cascade=True)
        repo._now_ms = lambda: T0
        async with limiter.acquire("child", "gpt-4", consume={"session": 1}):
            pass
        # A second child, first seen an hour later, gives the parent nothing
        # new: the parent anchored at t0 with the first child's call.
        await repo.create_entity("child2", parent_id="parent", cascade=True)
        repo._now_ms = lambda: T0 + 3_600_000
        async with limiter.acquire("child2", "gpt-4", consume={"session": 1}):
            pass
        assert await _stored_ws(repo, "parent", "gpt-4", "session") == T0
        assert await _stored_ws(repo, "child", "gpt-4", "session") == T0
        assert await _stored_ws(repo, "child2", "gpt-4", "session") == T0 + 3_600_000
        assert await _stored_tk(repo, "parent", "gpt-4", "session") == 8_000

    async def test_config_reset_after_reaches_an_item_carrying_no_window(self, limiter):
        """The slow path takes `reset_after_seconds` from resolved config, as
        it does `sched` and `reset_sched`. A resource-level `reset_after` never
        fans out, so an item created before it carries no `rsa`/`ws`; without
        the config value its window would never open."""
        repo = limiter._repository
        slow = RateLimiter(repository=repo, speculative_writes=False)
        await repo.set_limits("user-1", [SESSION_10], resource="gpt-4")
        repo._now_ms = lambda: T0
        async with slow.acquire("user-1", "gpt-4", consume={"session": 10}):
            pass

        await _strip_window(repo, "user-1", "gpt-4", "session")

        repo._now_ms = lambda: T0 + 60_000
        async with slow.acquire("user-1", "gpt-4", consume={"session": 1}):
            pass
        assert await _stored_ws(repo, "user-1", "gpt-4", "session") == T0 + 60_000
        # And `rsa` lands beside it (#624): the aggregator and a new shard's
        # inheritance read only the item, so a `ws` alone would leave the
        # window's end unknowable to them.
        item = await _raw_bucket(repo, "user-1")
        assert item[bucket_attr("session", BUCKET_FIELD_RSA)] == {"N": "18000"}

    async def test_the_opener_resets_even_when_rf_is_ahead_of_its_clock(self, limiter):
        """Another writer (a client or the aggregator with a faster clock)
        stamped `rf` after this client's `now`. The window has elapsed by this
        client's clock, so this pass anchors — and must restore the allowance
        rather than admit against the dead window's 3 leftover tokens."""
        repo = limiter._repository
        await repo.set_limits("user-1", [SESSION_10], resource="gpt-4")
        repo._now_ms = lambda: T0
        async with limiter.acquire("user-1", "gpt-4", consume={"session": 7}):
            pass

        end = T0 + FIVE_HOURS_MS
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": pk_bucket(repo._namespace_id, "user-1", "gpt-4", 0)},
                "SK": {"S": sk_state()},
            },
            UpdateExpression="SET #rf = :rf",
            ExpressionAttributeNames={"#rf": BUCKET_FIELD_RF},
            ExpressionAttributeValues={":rf": {"N": str(end + 50)}},
        )

        now = end + 20
        repo._now_ms = lambda: now
        async with limiter.acquire("user-1", "gpt-4", consume={"session": 5}):
            pass
        assert await _stored_ws(repo, "user-1", "gpt-4", "session") == now
        assert await _stored_tk(repo, "user-1", "gpt-4", "session") == 5_000

    async def test_the_parent_only_path_rolls_the_parents_window(self, limiter):
        """`_try_parent_only_acquire` is the second slow-path seam. It is
        reached when a parent's speculative write failed for a reason refill
        could fix; a boundary-expired parent normally reaches the full slow
        path through `vu` instead, so it is driven directly here."""
        repo = limiter._repository
        await repo.set_limits("parent", [SESSION_10], resource="gpt-4")
        repo._now_ms = lambda: T0
        async with limiter.acquire("parent", "gpt-4", consume={"session": 10}):
            pass

        # Strip the window as well, so this also pins the parent path taking
        # `reset_after_seconds` from resolved config rather than the item.
        await _strip_window(repo, "parent", "gpt-4", "session")

        now = T0 + 60_000
        repo._now_ms = lambda: now
        lease = await limiter._try_parent_only_acquire(
            "parent",
            "gpt-4",
            {"session": 4},
            child_entries=[],
            parent_shard=0,
            parent_shard_count=1,
        )
        assert lease is not None
        assert await _stored_ws(repo, "parent", "gpt-4", "session") == now
        assert await _stored_tk(repo, "parent", "gpt-4", "session") == 6_000


_UTC_MIDNIGHT = int(datetime(2026, 9, 16, tzinfo=UTC).timestamp() * 1000)
_RPM_1000 = Limit.per_minute("rpm", 1000)
_DAILY_10 = Limit.quota("q", 10, cron="0 0 * * *")


class TestOverrideMaterialisesItemLimits:
    """An `acquire(limits=[...])` pass advances the shared `rf` (#744).

    The override replaces the configured limits for this request only, so the
    pass resolves none of the item's other limits — yet its rf-locked write
    stamps the item-level `rf`. Each configured limit on the item that the
    override does not name is carried through the write exactly as a pass
    without the override materialises an undeclared limit — its schedules
    from config, its state from the item: a pending reset or window roll is
    applied, refill is credited, and its next boundary votes into `vu`.
    Without that, the reset the pass stepped over was lost for a whole period.
    """

    @staticmethod
    async def _drain(limiter, entity_id, resource, name):
        """Acquire one `name` at a time until rejected; return the count."""
        admitted = 0
        for _ in range(50):
            try:
                async with limiter.acquire(entity_id, resource, consume={name: 1}):
                    admitted += 1
            except RateLimitExceeded:
                return admitted
        return admitted

    async def test_an_override_pass_applies_a_pending_calendar_reset(self, limiter):
        repo = limiter._repository
        slow = RateLimiter(repository=repo, speculative_writes=False)
        await repo.set_limits("o", [_RPM_1000, _DAILY_10], resource="r")

        repo._now_ms = lambda: _UTC_MIDNIGHT - 60_000
        async with limiter.acquire("o", "r", consume={"q": 4, "rpm": 1}):
            pass

        repo._now_ms = lambda: _UTC_MIDNIGHT + 1_000
        async with slow.acquire("o", "r", consume={"rpm": 1}, limits=[_RPM_1000]):
            pass

        item = await _raw_bucket(repo, "o", "r")
        assert int(item[bucket_attr("q", BUCKET_FIELD_TK)]["N"]) == 10_000
        assert int(item[bucket_attr("q", BUCKET_FIELD_GC)]["N"]) == 1, "ADR-145 I3"
        assert int(item[BUCKET_FIELD_VU]["N"]) == _UTC_MIDNIGHT + 86_400_000
        assert await self._drain(limiter, "o", "r", "q") == 10

    async def test_a_carried_quota_resets_on_the_configured_schedule(self, limiter):
        """A resource-level change never reaches the bucket (#271/#296), so the
        item still says daily after config moved to monthly. The carrier takes
        the reset schedule from config, as a pass without the override does:
        reading it off the item admitted 31 in three days against 10."""
        repo = limiter._repository
        slow = RateLimiter(repository=repo, speculative_writes=False)
        monthly = Limit.quota("q", 10, cron="0 0 1 * *")
        await repo.set_resource_defaults("r", [_RPM_1000, _DAILY_10])
        repo._now_ms = lambda: _UTC_MIDNIGHT - 60_000
        async with limiter.acquire("o", "r", consume={"q": 1, "rpm": 1}):
            pass
        await repo.set_resource_defaults("r", [_RPM_1000, monthly])
        await repo.invalidate_config_cache()

        admitted = 1
        for day in range(3):
            t = _UTC_MIDNIGHT + day * 86_400_000 + 1_000
            repo._now_ms = lambda t=t: t
            async with slow.acquire("o", "r", consume={"rpm": 1}, limits=[_RPM_1000]):
                pass
            repo._now_ms = lambda t=t: t + 1_000
            admitted += await self._drain(limiter, "o", "r", "q")
        assert admitted == 10

    async def test_a_limit_config_no_longer_has_is_not_carried(self, limiter):
        """A pass without the override leaves such a limit alone; so does this."""
        repo = limiter._repository
        slow = RateLimiter(repository=repo, speculative_writes=False)
        await repo.set_resource_defaults("r", [_RPM_1000, _DAILY_10])
        repo._now_ms = lambda: _UTC_MIDNIGHT - 60_000
        async with limiter.acquire("o", "r", consume={"q": 4, "rpm": 1}):
            pass
        # A bucket the change's fan-out missed (#823): an acquire in flight
        # during its discovery (ADR-125). The item still carries `q`.
        with patch.object(repo, "_fanout_params", AsyncMock(return_value=0)):
            await repo.set_resource_defaults("r", [_RPM_1000])
        await repo.invalidate_config_cache()

        repo._now_ms = lambda: _UTC_MIDNIGHT + 1_000
        async with slow.acquire("o", "r", consume={"rpm": 1}, limits=[_RPM_1000]):
            pass
        assert await _stored_tk(repo, "o", "r", "q") == 6_000

    @pytest.mark.parametrize("stripped", [False, True], ids=["ended", "never-opened"])
    async def test_a_rejected_move_commit_does_not_anchor_a_carried_window(self, limiter, stripped):
        """A rejected override pass that seeds a quota by an ADR-145 move still
        commits the move, carriers included. A request that never named the
        session quota, and was rejected, must not open its window, and must
        leave `vu` at or before now so the next pass does. `never-opened`: an
        item carrying no `ws` yet, which votes no window end of its own."""
        repo = limiter._repository
        slow = RateLimiter(repository=repo, speculative_writes=False)
        q2 = Limit.quota("q2", 10, cron="0 0 * * *")
        await repo.set_limits("o", [_RPM_1000, SESSION_10], resource="r")
        repo._now_ms = lambda: T0
        async with slow.acquire("o", "r", consume={"session": 1, "rpm": 1}):
            pass
        # `q2` seeded on shard 0 at one shard (gc = 1), so it covers slot 1.
        async with slow.acquire("o", "r", consume={"rpm": 1}, limits=[_RPM_1000, q2]):
            pass
        await repo.bump_shard_count("o", "r", 1)
        with patch.object(repo, "select_shard", lambda *a, **k: (1, 2)):
            repo._now_ms = lambda: T0 + 1_000
            # Nothing consumed: a dripping shard the slow path creates at a
            # count above 1 starts empty (ADR-156, #821).
            async with slow.acquire("o", "r", consume={"rpm": 0}):
                pass
            if stripped:
                await _strip_window(repo, "o", "r", "session", shard=1)
            ws = await _stored_ws(repo, "o", "r", "session", shard=1)

            now = T0 + FIVE_HOURS_MS + 10_000
            repo._now_ms = lambda: now
            # Seeding `q2` on shard 1 moves 5 off shard 0; 9 does not fit.
            with pytest.raises(RateLimitExceeded):
                async with slow.acquire("o", "r", consume={"q2": 9}, limits=[_RPM_1000, q2]):
                    pass
            assert await _stored_tk(repo, "o", "r", "q2", shard=1) == 5_000, "the move landed"
            assert await _stored_ws(repo, "o", "r", "session", shard=1) == ws
            item = await _raw_bucket(repo, "o", "r", shard=1)
            assert int(item[BUCKET_FIELD_VU]["N"]) <= now

            # The next admitted pass opens it.
            async with slow.acquire("o", "r", consume={"rpm": 1}):
                pass
            assert await _stored_ws(repo, "o", "r", "session", shard=1) == now

    async def test_a_limit_waiting_to_be_seeded_survives_an_override_pass(self, limiter):
        """A limit configured after the item existed is seeded by the next pass
        without the override (#633). The override pass clears the param sync's
        `vu = 0`; a soft quota's stamp must still not admit fast-path debits
        onto a balance that was never granted (no `tk`, no `gc`)."""
        repo = limiter._repository
        slow = RateLimiter(repository=repo, speculative_writes=False)
        soft_daily = Limit.quota("q", 10, cron="0 0 * * *", soft=True)
        await repo.set_limits("o", [_RPM_1000], resource="r")
        repo._now_ms = lambda: T0
        async with limiter.acquire("o", "r", consume={"rpm": 1}):
            pass
        await repo.set_limits("o", [_RPM_1000, soft_daily], resource="r")

        repo._now_ms = lambda: T0 + 1_000
        async with slow.acquire("o", "r", consume={"rpm": 1}, limits=[_RPM_1000]):
            pass

        repo._now_ms = lambda: T0 + 2_000
        async with limiter.acquire("o", "r", consume={"q": 3}):
            pass
        assert await _stored_tk(repo, "o", "r", "q") == 7_000
        item = await _raw_bucket(repo, "o", "r")
        assert int(item[bucket_attr("q", BUCKET_FIELD_GC)]["N"]) == 1

    async def test_an_item_with_only_the_override_limits_reads_no_config(self, limiter):
        repo = limiter._repository
        slow = RateLimiter(repository=repo, speculative_writes=False)
        await repo.set_limits("o", [_RPM_1000], resource="r")
        repo._now_ms = lambda: T0
        async with limiter.acquire("o", "r", consume={"rpm": 1}):
            pass
        repo._now_ms = lambda: T0 + 1_000
        with patch.object(repo, "resolve_limits", wraps=repo.resolve_limits) as config_read:
            async with slow.acquire("o", "r", consume={"rpm": 1}, limits=[_RPM_1000]):
                pass
        assert config_read.call_count == 0

    async def test_override_traffic_returns_to_the_fast_path(self, limiter):
        """A resource-level limit added after the bucket existed never reaches
        it (#271/#296) and only a pass without the override seeds it. Holding
        `vu` at now for it kept every later override acquire on the slow path,
        forever under override-only traffic (20 of 20, against 0 on main)."""
        repo = limiter._repository
        slow = RateLimiter(repository=repo, speculative_writes=False)
        await repo.set_resource_defaults("r", [_RPM_1000])
        repo._now_ms = lambda: T0
        async with limiter.acquire("o", "r", consume={"rpm": 1}):
            pass
        await repo.set_resource_defaults("r", [_RPM_1000, Limit.per_minute("tpm", 1000)])
        await repo.invalidate_config_cache()
        repo._now_ms = lambda: T0 + 1_000
        async with slow.acquire("o", "r", consume={"rpm": 1}, limits=[_RPM_1000]):
            pass

        with patch.object(limiter, "_do_acquire", wraps=limiter._do_acquire) as slow_pass:
            for _ in range(20):
                async with limiter.acquire("o", "r", consume={"rpm": 1}, limits=[_RPM_1000]):
                    pass
        assert slow_pass.call_count == 0

    async def test_the_carried_reset_is_pinned_on_the_shard_count(self, limiter):
        """ADR-145 I4: the grant the carrier stamps rides the `shard_count` pin."""
        repo = limiter._repository
        slow = RateLimiter(repository=repo, speculative_writes=False)
        await repo.set_limits("o", [_RPM_1000, _DAILY_10], resource="r")

        repo._now_ms = lambda: _UTC_MIDNIGHT - 60_000
        async with limiter.acquire("o", "r", consume={"q": 4, "rpm": 1}):
            pass

        repo._now_ms = lambda: _UTC_MIDNIGHT + 1_000
        with patch.object(repo, "build_composite_normal", wraps=repo.build_composite_normal) as spy:
            async with slow.acquire("o", "r", consume={"rpm": 1}, limits=[_RPM_1000]):
                pass
        assert spy.call_args.kwargs["grant_counts"] == {"q": 1}
        assert spy.call_args.kwargs["pin_shard_count"] == 1
        assert spy.call_args.kwargs["clear_vu"] is False

    async def test_an_override_pass_applies_a_pending_window_roll(self, limiter):
        repo = limiter._repository
        slow = RateLimiter(repository=repo, speculative_writes=False)
        await repo.set_limits("o", [_RPM_1000, SESSION_10], resource="r")

        repo._now_ms = lambda: T0
        async with limiter.acquire("o", "r", consume={"session": 4, "rpm": 1}):
            pass

        now = T0 + FIVE_HOURS_MS + 1_000
        repo._now_ms = lambda: now
        async with slow.acquire("o", "r", consume={"rpm": 1}, limits=[_RPM_1000]):
            pass

        assert await _stored_ws(repo, "o", "r", "session") == now
        assert await _stored_tk(repo, "o", "r", "session") == 10_000
        assert await self._drain(limiter, "o", "r", "session") == 10

    async def test_an_override_pass_keeps_another_limits_refill(self, limiter):
        """The same seam for a dripping limit: the refill accrued since `rf`
        is credited, not skipped by the `rf` the override's write stamps."""
        repo = limiter._repository
        slow = RateLimiter(repository=repo, speculative_writes=False)
        tpm = Limit.per_minute("tpm", 60)
        await repo.set_limits("o", [_RPM_1000, tpm], resource="r")

        repo._now_ms = lambda: T0
        async with limiter.acquire("o", "r", consume={"tpm": 60, "rpm": 1}):
            pass

        repo._now_ms = lambda: T0 + 30_000
        async with slow.acquire("o", "r", consume={"rpm": 1}, limits=[_RPM_1000]):
            pass

        assert await _stored_tk(repo, "o", "r", "tpm") == 30_000


class TestSoftStampNeedsTheBalance:
    """The fast path admits on a soft stamp only beside the balance (#467, #633).

    The entity-level param sync writes a new limit's `cp` and soft stamp onto
    an existing bucket but never its `tk`, and stamps `vu = 0` so the next
    acquire takes the slow pass that seeds it. Anything that clears that `vu`
    (an `acquire(limits=...)` pass, #744) left the fast path admitting on the
    stamp beside `cp` alone, and its ADD created a balance nothing granted.
    """

    async def test_a_soft_limit_with_no_balance_is_seeded_not_debited(self, limiter):
        repo = limiter._repository
        soft_daily = Limit.quota("q", 10, cron="0 0 * * *", soft=True)
        await repo.set_limits("o", [_RPM_1000], resource="r")
        repo._now_ms = lambda: T0
        async with limiter.acquire("o", "r", consume={"rpm": 1}):
            pass
        await repo.set_limits("o", [_RPM_1000, soft_daily], resource="r")
        item = await _raw_bucket(repo, "o", "r")
        assert bucket_attr("q", "cp") in item
        assert bucket_attr("q", BUCKET_FIELD_TK) not in item

        # What clearing the param sync's `vu = 0` leaves behind.
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key={"PK": item["PK"], "SK": item["SK"]},
            UpdateExpression="REMOVE #vu",
            ExpressionAttributeNames={"#vu": BUCKET_FIELD_VU},
        )

        repo._now_ms = lambda: T0 + 1_000
        async with limiter.acquire("o", "r", consume={"q": 3}):
            pass
        assert await _stored_tk(repo, "o", "r", "q") == 7_000
        item = await _raw_bucket(repo, "o", "r")
        assert int(item[bucket_attr("q", BUCKET_FIELD_GC)]["N"]) == 1, "seeded, ADR-145 I3"


class TestWindowRolloverFansOut:
    """A rollover on one shard reaches the entity's other shards (ADR-140, #624).

    Driven through `acquire()` on moto so the sync twin exercises the same
    fan-out through `_run_in_executor`.
    """

    async def _seed_shards(self, repo, entity_id, count):
        """``count`` shards of ``entity_id``'s session quota, anchored at T0."""
        await repo.set_limits(entity_id, [SESSION_10], resource="gpt-4")
        for shard in range(count):
            state = BucketState.from_limit(entity_id, "gpt-4", SESSION_10, T0, shard_count=count)
            await repo.transact_write(
                [
                    repo.build_composite_create(
                        entity_id,
                        "gpt-4",
                        [state],
                        T0,
                        ttl_seconds=None,
                        shard_id=shard,
                        shard_count=count,
                        vu=T0 + FIVE_HOURS_MS,
                    )
                ]
            )
        repo._entity_cache[(repo._namespace_id, entity_id)] = (False, None, {"gpt-4": count})

    async def test_a_rollover_on_one_shard_stamps_every_sibling(self, limiter):
        repo = limiter._repository
        await self._seed_shards(repo, "user-1", 2)
        before = await _raw_bucket(repo, "user-1", shard=1)

        rolled_at = T0 + FIVE_HOURS_MS + 1
        repo._now_ms = lambda: rolled_at
        with patch("zae_limiter.repository.random.randrange", return_value=0):
            async with limiter.acquire("user-1", "gpt-4", consume={"session": 1}):
                pass

        assert await _stored_ws(repo, "user-1", "gpt-4", "session", shard=0) == rolled_at
        assert await _stored_ws(repo, "user-1", "gpt-4", "session", shard=1) == rolled_at
        sibling = await _raw_bucket(repo, "user-1", shard=1)
        assert int(sibling[BUCKET_FIELD_VU]["N"]) == 0, "the sibling's fast path demotes"
        tk = bucket_attr("session", BUCKET_FIELD_TK)
        assert sibling[tk] == before[tk], "the fan-out never touches a balance"
        assert sibling["rf"] == before["rf"], "nor the sibling's own lock"

    async def test_the_sibling_resets_itself_on_its_next_pass(self, limiter):
        """The fan-out only moves `ws`; the sibling sees `ws > rf` on its own
        next materialising pass and restores its share under its own lock --
        into the window the entity already opened, not a new one of its own."""
        repo = limiter._repository
        await self._seed_shards(repo, "user-1", 2)
        repo._now_ms = lambda: T0
        with patch("zae_limiter.repository.random.randrange", return_value=1):
            async with limiter.acquire("user-1", "gpt-4", consume={"session": 5}):
                pass
        assert await _stored_tk(repo, "user-1", "gpt-4", "session", shard=1) == 0

        rolled_at = T0 + FIVE_HOURS_MS + 1
        repo._now_ms = lambda: rolled_at
        with patch("zae_limiter.repository.random.randrange", return_value=0):
            async with limiter.acquire("user-1", "gpt-4", consume={"session": 1}):
                pass

        repo._now_ms = lambda: rolled_at + 60_000
        with patch("zae_limiter.repository.random.randrange", return_value=1):
            async with limiter.acquire("user-1", "gpt-4", consume={"session": 2}):
                pass

        assert await _stored_tk(repo, "user-1", "gpt-4", "session", shard=1) == 3_000
        assert await _stored_ws(repo, "user-1", "gpt-4", "session", shard=1) == rolled_at
        item = await _raw_bucket(repo, "user-1", shard=1)
        assert int(item[BUCKET_FIELD_VU]["N"]) == rolled_at + FIVE_HOURS_MS

    async def test_concurrent_openers_never_reset_one_shard_twice(self, limiter):
        """Two clients cross the boundary 5 ms apart, each opening a window on
        its own shard; the first one's fan-out is still in flight when the
        second's lands. Moving the first opener's shard to the later start
        made it read `ws > rf` and restore a second time in one window --
        15 admitted against a quota of 10. The entity admits at most one
        allowance per window."""
        repo = limiter._repository
        await self._seed_shards(repo, "user-1", 2)
        t1 = T0 + FIVE_HOURS_MS + 1
        t2 = t1 + 5
        admitted = 0

        repo._now_ms = lambda: t1
        real_fan_out = repo._propagate_window_start
        with (
            patch.object(repo, "_propagate_window_start", AsyncMock(return_value=0)),
            patch("zae_limiter.repository.random.randrange", return_value=0),
        ):
            async with limiter.acquire("user-1", "gpt-4", consume={"session": 5}):
                admitted += 5

        repo._now_ms = lambda: t2
        with patch("zae_limiter.repository.random.randrange", return_value=1):
            async with limiter.acquire("user-1", "gpt-4", consume={"session": 5}):
                admitted += 5
        # The delayed first fan-out lands last.
        assert await real_fan_out("user-1", "gpt-4", 0, 2, {"session": (t1, 18_000)}) == 0

        repo._now_ms = lambda: t2 + 1_000
        for shard in (0, 1):
            with patch("zae_limiter.repository.random.randrange", return_value=shard):
                try:
                    async with limiter.acquire("user-1", "gpt-4", consume={"session": 5}):
                        admitted += 5
                except RateLimitExceeded:
                    pass

        assert admitted <= 10, f"admitted {admitted} against a quota of 10 in one window"
        # Each opener keeps its own start: staggered by 5 ms until the next window.
        assert await _stored_ws(repo, "user-1", "gpt-4", "session", shard=0) == t1
        assert await _stored_ws(repo, "user-1", "gpt-4", "session", shard=1) == t2

    async def test_the_fan_out_lands_rsa_on_a_sibling_that_had_none(self, limiter):
        repo = limiter._repository
        await self._seed_shards(repo, "user-1", 2)
        await _strip_window(repo, "user-1", "gpt-4", "session", shard=1)
        rolled_at = T0 + FIVE_HOURS_MS + 1
        repo._now_ms = lambda: rolled_at
        with patch("zae_limiter.repository.random.randrange", return_value=0):
            async with limiter.acquire("user-1", "gpt-4", consume={"session": 1}):
                pass
        item = await _raw_bucket(repo, "user-1", shard=1)
        assert item[bucket_attr("session", BUCKET_FIELD_WS)] == {"N": str(rolled_at)}
        assert item[bucket_attr("session", BUCKET_FIELD_RSA)] == {"N": "18000"}

    async def test_an_unsharded_entity_issues_no_fan_out(self, limiter):
        """(S-1) x L writes per rollover: zero at S = 1."""
        repo = limiter._repository
        await self._seed_shards(repo, "user-1", 1)
        repo._now_ms = lambda: T0 + FIVE_HOURS_MS + 1
        with patch.object(
            repo, "_propagate_window_start", wraps=repo._propagate_window_start
        ) as spy:
            async with limiter.acquire("user-1", "gpt-4", consume={"session": 1}):
                pass
        spy.assert_not_called()
        assert await _stored_ws(repo, "user-1", "gpt-4", "session") == T0 + FIVE_HOURS_MS + 1


class TestRfNeverMovesBackward:
    """A slow-path write stamps ``rf = max(now, stored rf, applied ws)`` (ADR-140).

    A window rolls when ``ws > rf``, so a client whose clock runs behind the one
    that stamped the item must not move ``rf`` back below ``ws``: the next pass
    would read a fresh roll and refund everything spent.
    """

    async def test_a_lagging_clock_cannot_re_roll_the_window(self, limiter):
        """The review repro: window opened at T0, then 20 slow-path acquires
        from a clock 900 ms behind. Before the clamp all 20 were admitted and
        the balance stayed at 9."""
        repo = limiter._repository
        slow = RateLimiter(repository=repo, speculative_writes=False)
        await repo.set_limits("user-1", [SESSION_10], resource="gpt-4")
        repo._now_ms = lambda: T0
        async with slow.acquire("user-1", "gpt-4", consume={"session": 1}):
            pass

        admitted = 1
        for i in range(20):
            repo._now_ms = lambda i=i: T0 - 900 + i
            try:
                async with slow.acquire("user-1", "gpt-4", consume={"session": 1}):
                    admitted += 1
            except RateLimitExceeded:
                pass
        assert admitted == 10, f"admitted {admitted} against a quota of 10 in one window"
        item = await _raw_bucket(repo, "user-1")
        assert int(item[BUCKET_FIELD_RF]["N"]) == T0, "rf never moves backward"
        assert await _stored_tk(repo, "user-1", "gpt-4", "session") == 0

    async def test_a_lagging_creator_stamps_rf_at_the_inherited_window(self, limiter):
        """A new shard inherits the `ws` a faster clock opened; `rf = now` from
        a slower one would sit below it and the shard would re-roll."""
        repo = limiter._repository
        slow = RateLimiter(repository=repo, speculative_writes=False)
        await repo.set_limits("user-1", [SESSION_10], resource="gpt-4")
        repo._now_ms = lambda: T0
        async with slow.acquire("user-1", "gpt-4", consume={"session": 1}):
            pass
        assert await repo.bump_shard_count("user-1", "gpt-4", 1) == 2

        with patch("zae_limiter.repository.random.randrange", return_value=1):
            repo._now_ms = lambda: T0 - 900
            async with slow.acquire("user-1", "gpt-4", consume={"session": 1}):
                pass
            item = await _raw_bucket(repo, "user-1", shard=1)
            assert await _stored_ws(repo, "user-1", "gpt-4", "session", shard=1) == T0
            assert int(item[BUCKET_FIELD_RF]["N"]) == T0

            repo._now_ms = lambda: T0 - 800
            async with slow.acquire("user-1", "gpt-4", consume={"session": 1}):
                pass
        # A share of 5 moved off shard 0's 9 (ADR-145), then 2 spent: no re-roll.
        assert await _stored_tk(repo, "user-1", "gpt-4", "session", shard=1) == 3_000

    async def test_a_drip_limit_behind_rf_gets_no_negative_refill(self, limiter):
        """A lagging clock is credited no refill it has not reached, and the
        write keeps `rf` where it was rather than rewinding it.

        A fill instant is read at the writer's own clock (#821): one 10 s
        behind sees 10 s less refill than one in step, never more.
        """
        repo = limiter._repository
        slow = RateLimiter(repository=repo, speculative_writes=False)
        await repo.set_limits("user-1", [Limit.per_minute("rpm", 60)], resource="gpt-4")
        repo._now_ms = lambda: T0
        async with slow.acquire("user-1", "gpt-4", consume={"rpm": 30}):
            pass

        repo._now_ms = lambda: T0 - 10_000
        async with slow.acquire("user-1", "gpt-4", consume={"rpm": 1}):
            pass  # 20 held at this reading
        item = await _raw_bucket(repo, "user-1")
        assert balance_milli(repo, item, "rpm", T0) == 29_000
        assert int(item[BUCKET_FIELD_RF]["N"]) == T0

        # One second past `T0` refills exactly one token.
        repo._now_ms = lambda: T0 + 1_000
        async with slow.acquire("user-1", "gpt-4", consume={"rpm": 1}):
            pass
        item = await _raw_bucket(repo, "user-1")
        assert balance_milli(repo, item, "rpm", T0 + 1_000) == 29_000

    async def test_a_lagging_clock_before_the_edge_cannot_re_apply_a_calendar_reset(self, limiter):
        """(#635) The general form of the bug above, for a calendar
        ``reset_schedule`` rather than a duration window.

        A correct-clock writer already applied today's midnight edge (its own
        edge scan compares against the *stored* ``rf``, so it decides
        correctly regardless of the clamp) and stamped ``rf`` just after it.
        A slower writer, whose own clock reads *before* the edge, does not
        mis-admit itself either -- but on `main`, its unclamped `rf = now`
        write erases the record that the edge was ever applied. The next
        correct-clock write then reads a stale, pre-edge `rf`, sees a fresh
        edge, and refunds the quota a second time -- exactly #635's
        reproduction, generalised from a window start to a calendar edge.
        """
        repo = limiter._repository
        slow = RateLimiter(repository=repo, speculative_writes=False)
        await repo.set_limits("reset-skew", [RPD], resource="gpt-4")

        # Yesterday, before the edge: spend 6,000 of the 10,000.
        repo._now_ms = lambda: _ny("2026-09-15 23:00")
        async with slow.acquire("reset-skew", "gpt-4", consume={"rpd": 6_000}):
            pass

        # Correct clock, just after midnight: applies the edge (restoring the
        # full 10,000), then spends 3,000. This stamps rf.
        repo._now_ms = lambda: _ny("2026-09-16 00:05")
        await repo.invalidate_config_cache()
        async with slow.acquire("reset-skew", "gpt-4", consume={"rpd": 3_000}):
            pass

        # A slower clock, believing it is still before midnight: its own edge
        # scan reads the correctly-stored rf (already past the edge) and does
        # not re-fire -- it just spends another 2,000 against the 7,000 left.
        repo._now_ms = lambda: _ny("2026-09-15 23:58")
        await repo.invalidate_config_cache()
        async with slow.acquire("reset-skew", "gpt-4", consume={"rpd": 2_000}):
            pass
        item = await _raw_bucket(repo, "reset-skew", "gpt-4")
        assert int(item[BUCKET_FIELD_RF]["N"]) == _ny("2026-09-16 00:05"), (
            "rf never moves backward, even before the edge it already passed"
        )

        # A later, correct-clock pass, still the same day: with rf rewound to
        # before midnight (pre-#635) this reads a fresh edge and refunds the
        # 5,000 already spent since -- an unbounded quota.
        repo._now_ms = lambda: _ny("2026-09-16 00:10")
        await repo.invalidate_config_cache()
        async with slow.acquire("reset-skew", "gpt-4", consume={"rpd": 1}):
            pass

        assert await _stored_tk(repo, "reset-skew", "gpt-4", "rpd") == (
            10_000_000 - 3_000_000 - 2_000_000 - 1_000
        ), "the 5,000 spent since midnight must not be refunded by the skewed write"


class TestLimitNamesWithDotsAndHyphens:
    """#634: every name `NAME_PATTERN` accepts works on every write path.

    `rpm.v2` and `req-min` are legal limit names, and neither `.` nor `-` is
    legal in a DynamoDB expression token. moto rejects them the way DynamoDB
    does, so each path below failed on main with a `ValidationException`
    (the fast path as `RateLimiterUnavailable`, the rest as a raw
    `ClientError`) — only the create `Put` succeeded.

    The clock is frozen and advanced one second between acquires, which is
    what tells the paths apart on the stored item: a fast-path success never
    touches `rf`, the slow path's rf-locked write stamps it. Each balance is a
    fill instant read exactly (#821): the second's refill is credited on every
    path, capped at the ceiling.
    """

    T0 = 1_800_000_000_000
    LIMITS = [Limit.per_minute("rpm.v2", 100), Limit.per_minute("req-min", 1000)]
    CONSUME = {"rpm.v2": 1, "req-min": 10}

    async def _seed(self, limiter, entity_id):
        repo = limiter._repository
        repo._now_ms = lambda: self.T0
        await repo.set_limits(entity_id, self.LIMITS, resource="gpt-4")
        # The create Put: the one write that was never affected.
        async with limiter.acquire(entity_id, "gpt-4", consume=self.CONSUME):
            pass
        repo._now_ms = lambda: self.T0 + 1_000
        return repo

    async def test_fast_path(self, limiter):
        repo = await self._seed(limiter, "dots-fast")
        async with limiter.acquire("dots-fast", "gpt-4", consume=self.CONSUME):
            pass

        item = await _raw_bucket(repo, "dots-fast")
        assert int(item[BUCKET_FIELD_RF]["N"]) == self.T0, "the fast path took the write"
        # Refilled to the ceiling in the second, less the second consumption
        assert await _stored_tk(repo, "dots-fast", "gpt-4", "rpm.v2") == 99_000
        assert await _stored_tk(repo, "dots-fast", "gpt-4", "req-min") == 990_000

    async def test_slow_path(self, limiter):
        slow = RateLimiter(repository=limiter._repository, speculative_writes=False)
        repo = await self._seed(slow, "dots-slow")
        async with slow.acquire("dots-slow", "gpt-4", consume=self.CONSUME):
            pass

        item = await _raw_bucket(repo, "dots-slow")
        assert int(item[BUCKET_FIELD_RF]["N"]) == self.T0 + 1_000, "the rf-locked write landed"
        # 99 left after the create, one second of refill (100/min) is 1_666
        # milli, capped at the 100_000 ceiling, less the second consumption.
        assert await _stored_tk(repo, "dots-slow", "gpt-4", "rpm.v2") == 100_000 - 1_000
        assert await _stored_tk(repo, "dots-slow", "gpt-4", "req-min") == 1_000_000 - 10_000

    async def test_adjust(self, limiter):
        repo = await self._seed(limiter, "dots-adjust")
        async with limiter.acquire("dots-adjust", "gpt-4", consume=self.CONSUME) as lease:
            await lease.adjust(**{"rpm.v2": 4, "req-min": -5})

        # Refilled to the ceiling in the second, less the second consumption
        # and its adjustment
        assert await _stored_tk(repo, "dots-adjust", "gpt-4", "rpm.v2") == 100_000 - 1_000 - 4_000
        assert await _stored_tk(repo, "dots-adjust", "gpt-4", "req-min") == (
            1_000_000 - 10_000 + 5_000
        )

    async def test_rollback(self, limiter):
        repo = await self._seed(limiter, "dots-rollback")
        with pytest.raises(RuntimeError, match="boom"):
            async with limiter.acquire("dots-rollback", "gpt-4", consume=self.CONSUME):
                raise RuntimeError("boom")

        # The return landed: the second's refill had restored the seeding
        # acquire's consumption, so the bucket is full again.
        assert await _stored_tk(repo, "dots-rollback", "gpt-4", "rpm.v2") == 100_000
        assert await _stored_tk(repo, "dots-rollback", "gpt-4", "req-min") == 1_000_000


class TestSlowPathCommitErrorsHonourOnUnavailable:
    """A backend error from the slow path's commit is an outage, like one from
    the fast path: `RateLimiterUnavailable` under BLOCK, a degraded lease under
    ALLOW. On main it escaped `acquire()` as the raw `ClientError`, bypassing
    `on_unavailable` entirely (found under #634, where an invalid expression
    token failed exactly this write)."""

    @staticmethod
    def _validation_error():
        return ClientError(
            {"Error": {"Code": "ValidationException", "Message": "invalid token"}},
            "TransactWriteItems",
        )

    async def test_block_raises_rate_limiter_unavailable(self, limiter):
        repo = limiter._repository
        slow = RateLimiter(repository=repo, speculative_writes=False)
        await repo.set_limits("commit-block", [Limit.per_minute("rpm", 100)], resource="gpt-4")
        with patch.object(repo, "transact_write", side_effect=self._validation_error()):
            with pytest.raises(RateLimiterUnavailable, match="invalid token") as exc_info:
                async with slow.acquire(
                    "commit-block",
                    "gpt-4",
                    consume={"rpm": 1},
                    on_unavailable=OnUnavailable.BLOCK,
                ):
                    pass
        assert isinstance(exc_info.value.__cause__, ClientError)

    async def test_allow_yields_a_degraded_lease(self, limiter):
        repo = limiter._repository
        slow = RateLimiter(repository=repo, speculative_writes=False)
        await repo.set_limits("commit-allow", [Limit.per_minute("rpm", 100)], resource="gpt-4")
        with patch.object(repo, "transact_write", side_effect=self._validation_error()):
            async with slow.acquire(
                "commit-allow",
                "gpt-4",
                consume={"rpm": 1},
                on_unavailable=OnUnavailable.ALLOW,
            ) as lease:
                assert lease.degraded is True

    async def test_a_retry_rejection_still_propagates(self, limiter):
        """The consumption-only retry's `RateLimitExceeded` is a verdict, not an
        outage: it must pass through unchanged, even under ALLOW."""
        repo = limiter._repository
        slow = RateLimiter(repository=repo, speculative_writes=False)
        await repo.set_limits("commit-retry", [Limit.per_minute("rpm", 100)], resource="gpt-4")
        async with slow.acquire("commit-retry", "gpt-4", consume={"rpm": 1}):
            pass

        # The rf-locked write and then the consumption-only retry both lose
        # their condition: the lease's verdict is a rejection.
        exc_cls = type("TransactionCanceledException", (Exception,), {})
        lost = exc_cls()
        lost.response = {  # type: ignore[attr-defined]
            "Error": {"Code": "TransactionCanceledException"},
            "CancellationReasons": [{"Code": "ConditionalCheckFailed"}],
        }
        with patch.object(repo, "transact_write", side_effect=[lost, lost]):
            with pytest.raises(RateLimitExceeded):
                async with slow.acquire(
                    "commit-retry",
                    "gpt-4",
                    consume={"rpm": 1},
                    on_unavailable=OnUnavailable.ALLOW,
                ):
                    pass


class TestPermissionDeniedIsNeverAdmitted:
    """An IAM denial raises `PermissionDenied` under every mode (#751).

    ALLOW covers an outage, which heals. A missing permission does not, and the
    denied write is the one that would create the bucket, so before #751 ALLOW
    admitted every later call with no limit at all (50 of 50 against 2/day).
    On real AWS both the fast path's `UpdateItem` and a `Put` inside the create's
    `TransactWriteItems` fail as `AccessDeniedException` (the #750 red run).
    """

    MODES = [OnUnavailable.ALLOW, OnUnavailable.BLOCK]

    @staticmethod
    def _denied(operation: str) -> ClientError:
        return ClientError(
            {
                "Error": {
                    "Code": "AccessDeniedException",
                    "Message": (
                        "User: arn:aws:sts::123456789012:assumed-role/app/s is not "
                        "authorized to perform: dynamodb:PutItem"
                    ),
                }
            },
            operation,
        )

    @staticmethod
    async def _expect_denied(limiter, entity_id, mode):
        admitted = False
        with pytest.raises(PermissionDenied) as exc_info:
            async with limiter.acquire(entity_id, "gpt-4", consume={"rpm": 1}, on_unavailable=mode):
                admitted = True
        assert admitted is False
        return exc_info.value

    @pytest.mark.parametrize("mode", MODES)
    async def test_a_denied_fast_path_write_is_never_admitted(self, limiter, mode):
        repo = limiter._repository
        await repo.set_resource_defaults("gpt-4", [Limit.per_day("rpm", 2)])
        async with limiter.acquire("deny-fast", "gpt-4", consume={"rpm": 1}):
            pass  # the bucket exists, so the next call takes the fast path

        with patch.object(repo, "speculative_consume", side_effect=self._denied("UpdateItem")):
            exc = await self._expect_denied(limiter, "deny-fast", mode)

        assert isinstance(exc, RateLimiterUnavailable)
        assert "not authorized to perform: dynamodb:PutItem" in str(exc)
        assert IAM_DOCS_URL in str(exc)
        assert exc.entity_id == "deny-fast"
        assert exc.resource == "gpt-4"
        assert exc.stack_name == repo.stack_name
        assert isinstance(exc.__cause__, ClientError)
        assert exc.cause is exc.__cause__

    @pytest.mark.parametrize("mode", MODES)
    async def test_a_denied_create_transaction_is_never_admitted(self, limiter, mode):
        repo = limiter._repository
        await repo.set_resource_defaults("gpt-4", [Limit.per_day("rpm", 2)])

        with patch.object(repo, "transact_write", side_effect=self._denied("TransactWriteItems")):
            exc = await self._expect_denied(limiter, "deny-create", mode)

        assert isinstance(exc, RateLimiterUnavailable)
        assert await repo.get_buckets("deny-create") == []

    async def test_a_denial_deeper_in_the_chain_is_still_detected(self, limiter):
        """A denial wrapped as a `__cause__` of a `__context__` still counts."""
        repo = limiter._repository
        await repo.set_resource_defaults("gpt-4", [Limit.per_day("rpm", 2)])
        middle = ValueError("while handling the denial")
        middle.__context__ = self._denied("TransactWriteItems")
        outer = RuntimeError("wrapped")
        outer.__cause__ = middle

        with patch.object(repo, "transact_write", side_effect=outer):
            exc = await self._expect_denied(limiter, "deny-deep", OnUnavailable.ALLOW)

        assert exc.cause is outer
        assert "not authorized to perform" in str(exc)

    async def test_an_outage_still_degrades_under_allow(self, limiter):
        """Throughput exhaustion is an outage: ALLOW keeps admitting, as before."""
        repo = limiter._repository
        await repo.set_resource_defaults("gpt-4", [Limit.per_day("rpm", 2)])
        throttled = ClientError(
            {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "slow"}},
            "TransactWriteItems",
        )

        with patch.object(repo, "transact_write", side_effect=throttled):
            async with limiter.acquire(
                "outage", "gpt-4", consume={"rpm": 1}, on_unavailable=OnUnavailable.ALLOW
            ) as lease:
                assert lease.degraded is True

    async def test_an_outage_is_not_reported_as_a_denial_under_block(self, limiter):
        repo = limiter._repository
        await repo.set_resource_defaults("gpt-4", [Limit.per_day("rpm", 2)])
        throttled = ClientError(
            {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "slow"}},
            "TransactWriteItems",
        )

        with patch.object(repo, "transact_write", side_effect=throttled):
            with pytest.raises(RateLimiterUnavailable) as exc_info:
                async with limiter.acquire(
                    "outage-block", "gpt-4", consume={"rpm": 1}, on_unavailable=OnUnavailable.BLOCK
                ):
                    pass

        assert not isinstance(exc_info.value, PermissionDenied)


class TestTheCallersOwnErrorIsNotTheLimiters:
    """Only an error raised inside ``acquire()`` decides what it raises (#891).

    Python sets an error's ``__context__`` to whatever was being handled when
    it was raised. So every backend error raised inside an ``acquire()`` that
    is called from an ``except`` block has the caller's error behind it, and
    the walk that looks for an IAM denial (#751) or a fill-instant overflow
    (#824) found that one: a caller handling a denied S3 call saw a DynamoDB
    throttle refused as ``PermissionDenied`` naming ``s3:GetObject``, under
    every mode.
    """

    MODES = [OnUnavailable.ALLOW, OnUnavailable.BLOCK]
    OUTSIDE = ["a denial", "an overflow", "another error"]

    @staticmethod
    def _handled_by_the_caller(kind: str) -> Exception:
        """An error that has nothing to do with the limiter."""
        from zae_limiter.fill_instant import FillInstantOverflowError

        if kind == "a denial":
            return ClientError(
                {
                    "Error": {
                        "Code": "AccessDeniedException",
                        "Message": "not authorized to perform: s3:GetObject",
                    }
                },
                "GetObject",
            )
        if kind == "an overflow":
            return FillInstantOverflowError("the caller's own value is outside the exact range")
        return KeyError("nothing to do with the limiter")

    @staticmethod
    def _denied() -> ClientError:
        return ClientError(
            {
                "Error": {
                    "Code": "AccessDeniedException",
                    "Message": "not authorized to perform: dynamodb:PutItem",
                }
            },
            "TransactWriteItems",
        )

    @staticmethod
    def _throttled() -> ClientError:
        return ClientError(
            {"Error": {"Code": "ThrottlingException", "Message": "slow down"}},
            "TransactWriteItems",
        )

    @staticmethod
    def _raising(inside: Exception, shape: str):
        """A backend call that fails with ``inside``, in one of three shapes."""

        def fail(*args, **kwargs):
            if shape == "raised":
                raise inside
            try:
                raise inside
            except Exception:
                if shape == "context only":
                    # No `from`: the wrapper holds `inside` only as context.
                    raise RuntimeError("cleanup failed")
                # `from` another error: `inside` is still only context (#887).
                raise RuntimeError("cleanup failed") from ValueError("unrelated")

        return fail

    @pytest.mark.parametrize("outside", ["a denial", "an overflow"])
    async def test_a_throttle_degrades_under_allow(self, limiter, outside):
        repo = limiter._repository
        await repo.set_resource_defaults("gpt-4", [Limit.per_day("rpm", 2)])

        with patch.object(repo, "transact_write", side_effect=self._throttled()):
            try:
                raise self._handled_by_the_caller(outside)
            except Exception:
                async with limiter.acquire(
                    "caller-allow", "gpt-4", consume={"rpm": 1}, on_unavailable=OnUnavailable.ALLOW
                ) as lease:
                    assert lease.degraded is True

    @pytest.mark.parametrize("outside", ["a denial", "an overflow"])
    async def test_the_callers_error_raised_again_elsewhere_is_still_the_callers(
        self, limiter, outside
    ):
        """A failed task hands the same error to everything waiting on it.

        So the caller's error can be raised again while the request runs, by
        another waiter that has nothing to do with it. The throttle is still
        an outage.
        """
        repo = limiter._repository
        await repo.set_resource_defaults("gpt-4", [Limit.per_day("rpm", 2)])
        handled = self._handled_by_the_caller(outside)
        throttled = self._throttled()

        def another_waiter():
            try:
                raise handled
            except Exception:
                pass

        def fail(*args, **kwargs):
            another_waiter()  # gets the same error, meanwhile
            raise throttled

        with patch.object(repo, "transact_write", side_effect=fail):
            try:
                raise handled
            except Exception:
                async with limiter.acquire(
                    "elsewhere", "gpt-4", consume={"rpm": 1}, on_unavailable=OnUnavailable.ALLOW
                ) as lease:
                    assert lease.degraded is True

    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize("handled", ["an earlier refusal", "a raw denial"])
    async def test_the_callers_denial_raised_again_and_wrapped_is_refused(
        self, limiter, mode, handled
    ):
        """The backend raises the very error the caller is handling, and wraps it plainly.

        A failed task hands an earlier refusal to a backend that awaits it
        too. The wrapper holds it only as the error it was raised while
        handling, which is also what Python hangs on every error of a request
        made from the caller's handler. This one the request raised again
        itself, in the frame the wrapper came out of.
        """
        repo = limiter._repository
        await repo.set_resource_defaults("gpt-4", [Limit.per_day("rpm", 2)])
        kept: list[Exception] = []
        admitted = False

        def fail(*args, **kwargs):
            if not kept:
                raise self._denied()
            try:
                raise kept[0]
            except Exception:
                raise RuntimeError("the shared write failed")

        with patch.object(repo, "transact_write", side_effect=fail):
            try:
                if handled == "a raw denial":
                    raise self._denied()
                async with limiter.acquire("shared", "gpt-4", consume={"rpm": 1}):
                    admitted = True
            except (ClientError, PermissionDenied) as first:
                kept.append(first)
                with pytest.raises(PermissionDenied, match="dynamodb:PutItem"):
                    async with limiter.acquire(
                        "shared", "gpt-4", consume={"rpm": 1}, on_unavailable=mode
                    ):
                        admitted = True

        assert admitted is False

    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize("shape", ["behind a failed cleanup", "after another waiter took it"])
    async def test_the_denial_behind_the_callers_refusal_raised_again_is_refused(
        self, limiter, mode, shape
    ):
        """The backend raises the denial behind the refusal the caller is handling.

        A failed task hands one denial to every request that awaits it, and
        the caller retries from the handler of the first refusal, which holds
        that denial. Nothing ties the wrapper's frames to the denial's: the
        error it hangs on came out of a cleanup's own frames, or another
        waiter took the denial meanwhile, which starts its traceback again.
        Raised again at all since the request began, it is the request's.
        """
        repo = limiter._repository
        await repo.set_resource_defaults("gpt-4", [Limit.per_day("rpm", 2)])
        denied = self._denied()
        admitted = False

        def cleanup():
            try:
                raise self._throttled()  # a new one each time
            except ClientError:
                raise RuntimeError("the cleanup failed")

        def another_waiter():
            try:
                raise denied.with_traceback(None)  # as a failed task hands it out
            except ClientError:
                pass

        def fail(*args, **kwargs):
            try:
                raise denied
            except ClientError:
                if shape == "behind a failed cleanup":
                    cleanup()
                another_waiter()  # gets the same denial, meanwhile
                raise RuntimeError("the shared write failed")

        with patch.object(repo, "transact_write", side_effect=fail):
            try:
                async with limiter.acquire("shared", "gpt-4", consume={"rpm": 1}):
                    admitted = True
            except PermissionDenied:
                with pytest.raises(PermissionDenied, match="dynamodb:PutItem"):
                    async with limiter.acquire(
                        "shared", "gpt-4", consume={"rpm": 1}, on_unavailable=mode
                    ):
                        admitted = True

        assert admitted is False

    @pytest.mark.parametrize("outside", ["a denial", "an overflow"])
    async def test_a_throttle_is_a_plain_outage_under_block(self, limiter, outside):
        repo = limiter._repository
        await repo.set_resource_defaults("gpt-4", [Limit.per_day("rpm", 2)])

        with patch.object(repo, "transact_write", side_effect=self._throttled()):
            try:
                raise self._handled_by_the_caller(outside)
            except Exception:
                with pytest.raises(RateLimiterUnavailable) as exc_info:
                    async with limiter.acquire(
                        "caller-block",
                        "gpt-4",
                        consume={"rpm": 1},
                        on_unavailable=OnUnavailable.BLOCK,
                    ):
                        pass

        assert type(exc_info.value) is RateLimiterUnavailable  # not PermissionDenied
        assert "s3:GetObject" not in str(exc_info.value)
        assert "every on_unavailable mode" not in str(exc_info.value)
        assert "slow down" in str(exc_info.value)

    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize("outside", OUTSIDE)
    @pytest.mark.parametrize("shape", ["raised", "context only", "beside a cause"])
    async def test_a_denial_inside_acquire_is_still_refused(self, limiter, mode, outside, shape):
        """#751 holds whatever the caller is handling, an overflow of its own included."""
        repo = limiter._repository
        await repo.set_resource_defaults("gpt-4", [Limit.per_day("rpm", 2)])
        admitted = False

        with patch.object(repo, "transact_write", side_effect=self._raising(self._denied(), shape)):
            try:
                raise self._handled_by_the_caller(outside)
            except Exception:
                with pytest.raises(PermissionDenied) as exc_info:
                    async with limiter.acquire(
                        "inside-denied", "gpt-4", consume={"rpm": 1}, on_unavailable=mode
                    ):
                        admitted = True

        assert admitted is False
        assert "dynamodb:PutItem" in str(exc_info.value)
        assert "s3:GetObject" not in str(exc_info.value)

    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize("outside", OUTSIDE)
    @pytest.mark.parametrize("shape", ["raised", "context only", "beside a cause"])
    async def test_an_overflow_inside_acquire_is_still_refused(self, limiter, mode, outside, shape):
        """#824 holds whatever the caller is handling, a denial of its own included."""
        from zae_limiter.fill_instant import FillInstantOverflowError

        repo = limiter._repository
        await repo.set_resource_defaults("gpt-4", [Limit.per_day("rpm", 2)])
        overflow = FillInstantOverflowError("fill instant value 10**40 is outside the range")
        admitted = False

        with patch.object(repo, "transact_write", side_effect=self._raising(overflow, shape)):
            try:
                raise self._handled_by_the_caller(outside)
            except Exception:
                with pytest.raises(RateLimiterUnavailable) as exc_info:
                    async with limiter.acquire(
                        "inside-overflow", "gpt-4", consume={"rpm": 1}, on_unavailable=mode
                    ):
                        admitted = True

        assert admitted is False
        assert type(exc_info.value) is RateLimiterUnavailable
        assert "10**40" in str(exc_info.value)
        assert "every on_unavailable mode" in str(exc_info.value)

    @pytest.mark.parametrize("mode", MODES)
    async def test_a_denial_raised_from_again_is_refused_again(self, limiter, mode):
        """A retry inside the handler of the first refusal, which holds the same denial.

        A backend that keeps the denial it got and raises ``from`` it again:
        the caller is handling that very error, but a ``from`` is the
        backend's own statement of the cause, never Python's doing.
        """
        repo = limiter._repository
        await repo.set_resource_defaults("gpt-4", [Limit.per_day("rpm", 2)])
        kept = self._denied()
        admitted = False

        def fail(*args, **kwargs):
            raise RuntimeError("the table refused the write") from kept

        with patch.object(repo, "transact_write", side_effect=fail):
            try:
                async with limiter.acquire("again", "gpt-4", consume={"rpm": 1}):
                    admitted = True
            except PermissionDenied as first:
                assert first.__cause__.__cause__ is kept
                with pytest.raises(PermissionDenied, match="dynamodb:PutItem"):
                    async with limiter.acquire(
                        "again", "gpt-4", consume={"rpm": 1}, on_unavailable=mode
                    ):
                        admitted = True

        assert admitted is False

    @pytest.mark.parametrize("mode", MODES)
    async def test_a_kept_denial_raised_again_is_refused_again(self, limiter, mode):
        """The same retry, by a backend that raises the denial it kept and wraps it plainly.

        The wrapper holds the denial only as the error it was raised while
        handling, and the caller's own error holds that very denial. Only code
        handling it inside this request can have left it there.
        """
        repo = limiter._repository
        await repo.set_resource_defaults("gpt-4", [Limit.per_day("rpm", 2)])
        kept = self._denied()
        admitted = False

        def fail(*args, **kwargs):
            try:
                raise kept
            except ClientError:
                raise RuntimeError("the table refused the write")

        with patch.object(repo, "transact_write", side_effect=fail):
            try:
                async with limiter.acquire("kept", "gpt-4", consume={"rpm": 1}):
                    admitted = True
            except PermissionDenied:
                with pytest.raises(PermissionDenied, match="dynamodb:PutItem"):
                    async with limiter.acquire(
                        "kept", "gpt-4", consume={"rpm": 1}, on_unavailable=mode
                    ):
                        admitted = True

        assert admitted is False

    @pytest.mark.parametrize("again", ["raised again", "raised from"])
    async def test_a_kept_wrapper_of_a_denial_is_refused_again(self, limiter, again):
        """The same retry, by a backend that keeps the error it built around the denial.

        The wrapper holds the denial only as the error it was raised while
        handling. Raised again inside the caller's handler, Python puts the
        caller's error in that place; the denial is the one it came in with.
        """
        repo = limiter._repository
        await repo.set_resource_defaults("gpt-4", [Limit.per_day("rpm", 2)])
        kept: list[Exception] = []
        admitted = False

        def fail(*args, **kwargs):
            if not kept:
                try:
                    raise self._denied()
                except ClientError:
                    kept.append(RuntimeError("the table refused the write"))
                    raise kept[0]
            if again == "raised again":
                raise kept[0]
            raise RuntimeError("still refused") from kept[0]

        with patch.object(repo, "transact_write", side_effect=fail):
            try:
                async with limiter.acquire("wrapper", "gpt-4", consume={"rpm": 1}):
                    admitted = True
            except PermissionDenied:
                with pytest.raises(PermissionDenied, match="dynamodb:PutItem"):
                    async with limiter.acquire(
                        "wrapper", "gpt-4", consume={"rpm": 1}, on_unavailable=OnUnavailable.ALLOW
                    ):
                        admitted = True

        assert admitted is False

    @pytest.mark.parametrize("outside", ["a denial", "an overflow"])
    async def test_a_consume_call_inside_an_except_block_is_an_outage_too(self, limiter, outside):
        """``lease.consume()`` maps a backend error as ``acquire()`` does."""
        repo = limiter._repository
        await repo.set_resource_defaults("gpt-4", [Limit.per_minute("rpm", 100)])
        throttled = self._throttled()

        async with limiter.acquire(
            "caller-consume", "gpt-4", consume={"rpm": 1}, on_unavailable=OnUnavailable.ALLOW
        ) as lease:
            with patch.object(repo, "speculative_consume", side_effect=throttled):
                try:
                    raise self._handled_by_the_caller(outside)
                except Exception:
                    await lease.consume(rpm=1)  # an outage under ALLOW: let through

        async with limiter.acquire(
            "caller-consume", "gpt-4", consume={"rpm": 1}, on_unavailable=OnUnavailable.BLOCK
        ) as lease:
            with patch.object(repo, "speculative_consume", side_effect=throttled):
                try:
                    raise self._handled_by_the_caller(outside)
                except Exception:
                    with pytest.raises(RateLimiterUnavailable) as exc_info:
                        await lease.consume(rpm=1)
        assert type(exc_info.value) is RateLimiterUnavailable
        assert "every on_unavailable mode" not in str(exc_info.value)

    async def test_the_boundary_does_not_outlive_the_admission(self, limiter):
        """What the caller handled on entry is set aside only while admitting."""
        from zae_limiter.repository import _access_denied_in

        repo = limiter._repository
        await repo.set_resource_defaults("gpt-4", [Limit.per_day("rpm", 2)])
        handled = self._handled_by_the_caller("a denial")
        try:
            raise handled
        except Exception:
            async with limiter.acquire("boundary", "gpt-4", consume={"rpm": 1}):
                wrapped = RuntimeError("wrapped")
                wrapped.__context__ = handled
                # Inside the block, and after it, the denial is found again.
                assert _access_denied_in(wrapped) is handled
        assert _access_denied_in(wrapped) is handled

    def test_a_context_copied_during_the_call_does_not_keep_the_callers_error(self):
        """A connection opened during the admission holds a copy of the context for its life."""
        import contextvars
        import gc
        import weakref

        from zae_limiter.repository import _callers_errors_set_aside

        class CallersOwnError(Exception):
            pass

        try:
            raise CallersOwnError("holds a traceback, and every local of its frames")
        except CallersOwnError as handled:
            alive = weakref.ref(handled)
            with _callers_errors_set_aside():
                copied = contextvars.copy_context()
        gc.collect()
        assert copied is not None
        assert alive() is None

    @pytest.mark.parametrize("kind", ["admitted", "degraded"])
    async def test_an_open_lease_does_not_keep_the_callers_error(self, limiter, kind):
        """A lease entered in an ``except`` block can outlive it."""
        import contextlib
        import gc
        import weakref

        class CallersOwnError(Exception):
            pass

        repo = limiter._repository
        await repo.set_resource_defaults("gpt-4", [Limit.per_day("rpm", 2)])
        entered = limiter.acquire(
            "open", "gpt-4", consume={"rpm": 1}, on_unavailable=OnUnavailable.ALLOW
        )
        with contextlib.ExitStack() as outage:
            if kind == "degraded":
                outage.enter_context(
                    patch.object(repo, "transact_write", side_effect=self._throttled())
                )
            try:
                raise CallersOwnError("holds a traceback, and every local of its frames")
            except CallersOwnError as handled:
                alive = weakref.ref(handled)
                lease = await entered.__aenter__()
        gc.collect()
        try:
            assert lease.degraded is (kind == "degraded")
            assert alive() is None
        finally:
            await entered.__aexit__(None, None, None)

    def test_a_context_copied_during_the_call_sets_nothing_aside_after_it(self):
        """A task started during an admission runs on, in a copy of its context.

        What the admission set aside ends with it, in the copy too: left
        there, a later denial raised while handling the same error, or one
        Python built at a freed error's address, read as the caller's.
        """
        import contextvars

        from zae_limiter.repository import _access_denied_in, _callers_errors_set_aside

        def read_again(error):
            with _callers_errors_set_aside():
                return _access_denied_in(error)

        denial = self._handled_by_the_caller("a denial")
        try:
            raise denial
        except ClientError:
            with _callers_errors_set_aside():
                copied = contextvars.copy_context()
        later = RuntimeError("raised later, while handling it")
        later.__context__ = denial
        assert copied.run(_access_denied_in, later) is denial
        assert copied.run(read_again, later) is denial

    def test_what_an_error_was_raised_from_is_read_before_its_context(self):
        """An error holding an explicit cause and an implicit denial reports the cause's."""
        from zae_limiter.repository import _access_denied_in

        explicit, implicit = self._denied(), self._handled_by_the_caller("a denial")
        error = RuntimeError("wrapped")
        error.__cause__ = explicit
        error.__context__ = implicit
        assert _access_denied_in(error) is explicit

    def test_the_callers_errors_are_never_followed(self):
        """The walk stops at an error set aside, and at everything behind it."""
        from zae_limiter.repository import _access_denied_in, _callers_errors_set_aside

        denial = self._handled_by_the_caller("a denial")
        try:
            try:
                raise denial
            except ClientError:
                raise KeyError("the caller's own, raised while handling its denial")
        except KeyError:
            with _callers_errors_set_aside():
                try:
                    raise self._throttled()
                except ClientError as throttle:
                    assert throttle.__context__.__context__ is denial
                    assert _access_denied_in(throttle) is None
                inside = self._denied()
                try:
                    try:
                        raise inside
                    except ClientError:
                        raise RuntimeError("cleanup failed")
                except RuntimeError as wrapped:
                    assert _access_denied_in(wrapped) is inside
            try:
                raise self._throttled()
            except ClientError as throttle:
                assert _access_denied_in(throttle) is denial  # no boundary: as before


class TestRetryRejectionReportsTheRealWait:
    """A consumption-only retry that fails is reported from the item it failed
    against, not from the in-memory state that just proved stale (#633). From
    memory the deficit was always 0, so every such rejection quoted
    ``retry_after_seconds == 0.0``: a hot retry loop driven by the 429 itself."""

    async def test_retry_rejection_reports_the_real_wait(self, limiter):
        """A consumption-only retry that fails reports the item's real balance
        and the wait to refill it, not the in-memory ``0.0``.

        On a daily quota since #821: a dripping debit that loses its lock
        re-plans instead of taking the retry (ADR-155). Its real wait is the
        next reset edge.
        """
        slow = RateLimiter(repository=limiter._repository, speculative_writes=False)
        repo = limiter._repository
        repo._now_ms = lambda: T0
        await repo.set_resource_defaults("gpt-4", [Limit.quota("rpd", 100, cron="0 0 * * *")])
        async with slow.acquire("real-wait", "gpt-4", consume={"rpd": 1}):
            pass
        stale = await slow._fetch_entity_and_buckets("real-wait", "gpt-4", 0)

        # Another writer drains the item and moves `rf` after our read.
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": pk_bucket(repo._namespace_id, "real-wait", "gpt-4", 0)},
                "SK": {"S": sk_state()},
            },
            UpdateExpression="SET #tk = :z, #rf = :rf",
            ExpressionAttributeNames={
                "#tk": bucket_attr("rpd", BUCKET_FIELD_TK),
                "#rf": BUCKET_FIELD_RF,
            },
            ExpressionAttributeValues={":z": {"N": "0"}, ":rf": {"N": str(T0 + 1)}},
        )
        repo._now_ms = lambda: T0 + 1

        with patch.object(slow, "_fetch_entity_and_buckets", AsyncMock(return_value=stale)):
            with pytest.raises(RateLimitExceeded) as exc_info:
                async with slow.acquire("real-wait", "gpt-4", consume={"rpd": 1}):
                    pass

        status = exc_info.value.statuses[0]
        assert status.exceeded
        assert status.available == 0
        # T0 is 15:33:20Z: the allowance returns at midnight, 30_400 s on.
        assert status.retry_after_seconds == pytest.approx(30_400, abs=0.01)


class TestLimitAddedToExistingBucket:
    """#633: a limit added to a config level whose bucket items already exist.

    The first acquire creates the composite item carrying only the limits
    configured at the time. A limit added afterwards is absent from that item,
    and before the fix every path that touched it broke:

    * mode 1 - an acquire consuming the new limit was rejected on every call,
      with ``retry_after_seconds == 0.0``, because every write guarded on an
      attribute that did not exist;
    * mode 2 - a slow-path acquire *not* consuming it created ``b_{n}_tk = 0``
      (no ``cp`` at resource/system level, so every later read divided by
      zero; an empty balance at entity level);
    * mode 3 - with the new limit resolved first, the ``rf`` lock compared
      against a synthetic ``now`` and never matched, so refill was never
      credited.

    The fix seeds the missing limit on the same write, at its per-shard,
    schedule-effective starting share.
    """

    RPM = Limit.per_minute("rpm", 100)
    TPM = Limit.per_minute("tpm", 1_000)

    @staticmethod
    async def _configure(repo, level, entity_id, limits):
        if level == "resource":
            await repo.set_resource_defaults("gpt-4", limits)
        elif level == "system":
            await repo.set_system_defaults(limits)
        else:
            await repo.set_limits(entity_id, limits, resource="gpt-4")
        await repo.invalidate_config_cache()

    async def _item_then_new_limit(self, limiter, level, entity_id, new_limits):
        """Create the item with ``rpm`` alone, then configure ``new_limits``."""
        repo = limiter._repository
        repo._now_ms = lambda: T0
        await self._configure(repo, level, entity_id, [self.RPM])
        async with limiter.acquire(entity_id, "gpt-4", consume={"rpm": 1}):
            pass
        await self._configure(repo, level, entity_id, new_limits)
        return repo

    @pytest.mark.parametrize("level", ["resource", "entity", "system"])
    @pytest.mark.parametrize("speculative", [True, False])
    @pytest.mark.parametrize(
        "consume", [{"rpm": 1, "tpm": 1}, {"tpm": 1}], ids=["both", "new-only"]
    )
    async def test_consuming_the_new_limit_is_admitted(self, limiter, level, speculative, consume):
        entity_id = f"add-{level}-{speculative}-{len(consume)}"
        acq = RateLimiter(repository=limiter._repository, speculative_writes=speculative)
        repo = await self._item_then_new_limit(acq, level, entity_id, [self.RPM, self.TPM])

        async with acq.acquire(entity_id, "gpt-4", consume=consume):
            pass

        item = await _raw_bucket(repo, entity_id)
        assert balance_milli(repo, item, "tpm", T0) == 999_000
        assert item[bucket_attr("tpm", "cp")]["N"] == "1000000"
        assert item[bucket_attr("tpm", "tc")]["N"] == "1000"
        rpm_left = 98_000 if "rpm" in consume else 99_000
        assert balance_milli(repo, item, "rpm", T0) == rpm_left
        assert await acq.available(entity_id, "gpt-4") == {
            "rpm": rpm_left // 1000,
            "tpm": 999,
        }

        # The seed restored the fast path: the next acquire leaves `rf` alone.
        repo._now_ms = lambda: T0 + 1_000
        async with limiter.acquire(entity_id, "gpt-4", consume=consume):
            pass
        after = await _raw_bucket(repo, entity_id)
        assert after[BUCKET_FIELD_RF] == item[BUCKET_FIELD_RF]
        # The second's refill (16.7 tokens) refilled it to the ceiling first:
        # a fill instant is read exactly (#821).
        assert balance_milli(repo, after, "tpm", T0 + 1_000) == 999_000

    @pytest.mark.parametrize("level", ["resource", "entity", "system"])
    async def test_slow_path_not_consuming_the_new_limit_seeds_it_full(self, limiter, level):
        """Mode 2: the undeclared new limit is seeded at its full share, with
        its parameters, rather than created as ``tk = 0`` with no ``cp``."""
        entity_id = f"mode2-{level}"
        slow = RateLimiter(repository=limiter._repository, speculative_writes=False)
        repo = await self._item_then_new_limit(slow, level, entity_id, [self.RPM, self.TPM])

        async with slow.acquire(entity_id, "gpt-4", consume={"rpm": 1}):
            pass

        item = await _raw_bucket(repo, entity_id)
        assert balance_milli(repo, item, "tpm", T0) == 1_000_000
        assert item[bucket_attr("tpm", "cp")]["N"] == "1000000"
        assert item[bucket_attr("tpm", "ra")]["N"] == "1000000"
        assert item[bucket_attr("tpm", "rp")]["N"] == "60000"
        assert await slow.available(entity_id, "gpt-4") == {"rpm": 98, "tpm": 1000}
        async with limiter.acquire(entity_id, "gpt-4", consume={"tpm": 10}):
            pass
        assert await _stored_tk(repo, entity_id, "gpt-4", "tpm") == 990_000

    async def test_entity_level_calendar_quota_added_mid_period_is_seeded_full(self, limiter):
        rpd = Limit.quota("rpd", 1_000, cron="0 0 * * *")
        repo = await self._item_then_new_limit(limiter, "entity", "mode2-rpd", [self.RPM, rpd])

        # Undeclared: a fill instant never waits on the entity-level sync's
        # `vu = 0` (ADR-155, #821), so the fast path admits it and the quota
        # waits for the first pass that uses it.
        async with limiter.acquire("mode2-rpd", "gpt-4", consume={"rpm": 1}):
            pass
        assert bucket_attr("rpd", BUCKET_FIELD_TK) not in await _raw_bucket(repo, "mode2-rpd")

        async with limiter.acquire("mode2-rpd", "gpt-4", consume={"rpd": 1}):
            pass
        assert await _stored_tk(repo, "mode2-rpd", "gpt-4", "rpd") == 999_000

    async def test_entity_level_session_quota_is_seeded_with_its_window(self, limiter):
        """Seeded by its first use: a fill instant never waits on the sync's
        `vu = 0` (ADR-155, #821), so an acquire not naming it takes the fast
        path and leaves it unseeded."""
        repo = await self._item_then_new_limit(
            limiter, "entity", "mode2-session", [self.RPM, SESSION_10]
        )

        async with limiter.acquire("mode2-session", "gpt-4", consume={"rpm": 1, "session": 1}):
            pass
        item = await _raw_bucket(repo, "mode2-session")
        assert item[bucket_attr("session", BUCKET_FIELD_TK)]["N"] == "9000"
        assert int(item[bucket_attr("session", BUCKET_FIELD_WS)]["N"]) == T0
        assert int(item[bucket_attr("session", BUCKET_FIELD_RSA)]["N"]) == FIVE_HOURS_MS // 1000
        assert int(item[BUCKET_FIELD_VU]["N"]) == T0 + FIVE_HOURS_MS

        # An hour in, the fast path admits it: `rf` does not move.
        repo._now_ms = lambda: T0 + 3_600_000
        async with limiter.acquire("mode2-session", "gpt-4", consume={"session": 1}):
            pass
        after = await _raw_bucket(repo, "mode2-session")
        assert after[BUCKET_FIELD_RF] == item[BUCKET_FIELD_RF]
        assert after[bucket_attr("session", BUCKET_FIELD_TK)]["N"] == "8000"

    async def test_new_limit_resolved_first_still_credits_refill(self, limiter):
        """Mode 3: the `rf` lock is taken from a limit the item really has."""
        slow = RateLimiter(repository=limiter._repository, speculative_writes=False)
        rpm = Limit.per_minute("rpm", 10)
        repo = limiter._repository
        repo._now_ms = lambda: T0
        await self._configure(repo, "resource", "mode3", [rpm])
        async with slow.acquire("mode3", "gpt-4", consume={"rpm": 5}):
            pass
        await self._configure(repo, "resource", "mode3", [self.TPM, rpm])
        limits, _source = await slow._resolve_limits("mode3", "gpt-4", None)
        assert [limit.name for limit in limits][0] == "tpm", "precondition: tpm resolves first"

        for minute in range(1, 16):
            now = T0 + minute * 60_000
            repo._now_ms = lambda now=now: now
            async with slow.acquire("mode3", "gpt-4", consume={"rpm": 1}):
                pass
            item = await _raw_bucket(repo, "mode3")
            assert int(item[BUCKET_FIELD_RF]["N"]) == now, f"minute {minute}: rf-locked write"
            assert balance_milli(repo, item, "rpm", now) == 9_000

    async def test_repairs_an_item_damaged_by_an_older_client(self, limiter):
        """An item holding ``b_tpm_tk`` without ``b_tpm_cp`` (mode 2 on an old
        client) is read as missing the limit and reseeded on the next write."""
        slow = RateLimiter(repository=limiter._repository, speculative_writes=False)
        repo = await self._item_then_new_limit(slow, "resource", "damaged", [self.RPM, self.TPM])
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": pk_bucket(repo._namespace_id, "damaged", "gpt-4", 0)},
                "SK": {"S": sk_state()},
            },
            UpdateExpression="ADD #tk :z, #tc :z",
            ExpressionAttributeNames={
                "#tk": bucket_attr("tpm", BUCKET_FIELD_TK),
                "#tc": bucket_attr("tpm", "tc"),
            },
            ExpressionAttributeValues={":z": {"N": "0"}},
        )

        assert await slow.available("damaged", "gpt-4") == {"rpm": 99, "tpm": 1000}
        async with slow.acquire("damaged", "gpt-4", consume={"rpm": 1, "tpm": 1}):
            pass
        item = await _raw_bucket(repo, "damaged")
        assert balance_milli(repo, item, "tpm", T0) == 999_000
        assert item[bucket_attr("tpm", "cp")]["N"] == "1000000"

    async def test_retry_seeds_when_the_lock_is_lost_to_a_writer_that_does_not(self, limiter):
        """The rf-locked seed can lose its lock to a writer that moves `rf`
        without seeding (an aggregator refill); the limit is then seeded rather
        than rejected on as missing.

        Since #821 the seed is a fill instant, so the lost write re-plans from a
        fresh read (``FillInstantLostError``, ADR-155) instead of taking the
        consumption-only retry, and the re-plan's locked write seeds it.
        """
        slow = RateLimiter(repository=limiter._repository, speculative_writes=False)
        repo = await self._item_then_new_limit(slow, "resource", "lost-lock", [self.RPM, self.TPM])
        stale = await slow._fetch_entity_and_buckets("lost-lock", "gpt-4", 0)
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": pk_bucket(repo._namespace_id, "lost-lock", "gpt-4", 0)},
                "SK": {"S": sk_state()},
            },
            UpdateExpression="SET #rf = :rf",
            ExpressionAttributeNames={"#rf": BUCKET_FIELD_RF},
            ExpressionAttributeValues={":rf": {"N": str(T0 + 1)}},
        )
        repo._now_ms = lambda: T0 + 1
        fresh = slow._fetch_entity_and_buckets
        reads: list[int] = []

        async def stale_first(*args, **kwargs):
            reads.append(1)
            return stale if len(reads) == 1 else await fresh(*args, **kwargs)

        with patch.object(slow, "_fetch_entity_and_buckets", stale_first):
            async with slow.acquire("lost-lock", "gpt-4", consume={"tpm": 1}):
                pass

        assert len(reads) == 2, "re-planned from a fresh read"
        item = await _raw_bucket(repo, "lost-lock")
        assert int(item[BUCKET_FIELD_RF]["N"]) == T0 + 1
        assert balance_milli(repo, item, "tpm", T0 + 1) == 999_000
        assert item[bucket_attr("tpm", "cp")]["N"] == "1000000"

    async def _lose_the_lock(self, slow, repo, entity_id):
        """Read the item, then move its `rf` the way a non-seeding writer
        (an aggregator refill) would, so the rf-locked write loses its lock."""
        stale = await slow._fetch_entity_and_buckets(entity_id, "gpt-4", 0)
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": pk_bucket(repo._namespace_id, entity_id, "gpt-4", 0)},
                "SK": {"S": sk_state()},
            },
            UpdateExpression="SET #rf = :rf",
            ExpressionAttributeNames={"#rf": BUCKET_FIELD_RF},
            ExpressionAttributeValues={":rf": {"N": str(T0 + 1)}},
        )
        repo._now_ms = lambda: T0 + 1
        return stale

    async def test_the_retry_leaves_a_scheduled_seed_to_the_next_locked_pass(self, limiter):
        """The retry stamps no `vu`, so it must not seed a quota: a quota seeded
        there could be spent by the fast path past its reset edge. One extra
        rejection, then the next rf-locked pass seeds it with its `vu`.

        Every read here is the stale one, so the #771 redo loses its lock too.
        Each is a copy: a pass settles the states it read in memory.
        """
        slow = RateLimiter(repository=limiter._repository, speculative_writes=False)
        rpd = Limit.quota("rpd", 1_000, cron="0 0 * * *")
        repo = await self._item_then_new_limit(slow, "resource", "retry-quota", [self.RPM, rpd])
        stale = await self._lose_the_lock(slow, repo, "retry-quota")

        def stale_read(*args, **kwargs):
            return copy.deepcopy(stale)

        with patch.object(slow, "_fetch_entity_and_buckets", AsyncMock(side_effect=stale_read)):
            with pytest.raises(RateLimitExceeded) as exc_info:
                async with slow.acquire("retry-quota", "gpt-4", consume={"rpd": 1}):
                    pass
        assert exc_info.value.retry_after_seconds > 0
        assert bucket_attr("rpd", BUCKET_FIELD_TK) not in await _raw_bucket(repo, "retry-quota")

        async with slow.acquire("retry-quota", "gpt-4", consume={"rpd": 1}):
            pass
        item = await _raw_bucket(repo, "retry-quota")
        assert item[bucket_attr("rpd", BUCKET_FIELD_TK)]["N"] == "999000"
        assert BUCKET_FIELD_VU in item

    async def test_the_retry_does_not_bake_in_a_damaged_limit_it_does_not_debit(self, limiter):
        """A stray `tk = 0` without `cp` (an older client's mode 2) on a limit
        the retry does not debit is left alone, so the next locked pass can
        still recognise and repair it; writing `cp` beside it would make it
        read as a genuinely spent balance.

        The item holds a quota where it held ``rpm``: since #821 only a write
        debiting no fill instant takes the retry (ADR-155).
        """
        slow = RateLimiter(repository=limiter._repository, speculative_writes=False)
        rpd = Limit.quota("rpd", 1_000, cron="0 0 * * *")
        repo = limiter._repository
        repo._now_ms = lambda: T0
        await self._configure(repo, "resource", "retry-damaged", [rpd])
        async with slow.acquire("retry-damaged", "gpt-4", consume={"rpd": 1}):
            pass
        await self._configure(repo, "resource", "retry-damaged", [rpd, self.TPM])
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": pk_bucket(repo._namespace_id, "retry-damaged", "gpt-4", 0)},
                "SK": {"S": sk_state()},
            },
            UpdateExpression="ADD #tk :z",
            ExpressionAttributeNames={"#tk": bucket_attr("tpm", BUCKET_FIELD_TK)},
            ExpressionAttributeValues={":z": {"N": "0"}},
        )
        stale = await self._lose_the_lock(slow, repo, "retry-damaged")

        with patch.object(slow, "_fetch_entity_and_buckets", AsyncMock(return_value=stale)):
            async with slow.acquire("retry-damaged", "gpt-4", consume={"rpd": 1}):
                pass
        assert bucket_attr("tpm", "cp") not in await _raw_bucket(repo, "retry-damaged")

        async with slow.acquire("retry-damaged", "gpt-4", consume={"rpd": 1}):
            pass
        item = await _raw_bucket(repo, "retry-damaged")
        assert balance_milli(repo, item, "tpm", T0 + 1) == 1_000_000
        assert item[bucket_attr("tpm", "cp")]["N"] == "1000000"


class TestLimitAddedToExistingShards:
    """#633 on a sharded entity: each shard is seeded once, and a quota's seeds
    never mint allowance (#587): a seed whose slot a current-period sibling
    covers takes its share by an ADR-145 move off that sibling."""

    RPM = Limit.per_minute("rpm", 100)
    RPD = Limit.quota("rpd", 1_000, cron="0 0 * * *")

    async def _two_shards(self, limiter, entity_id, extra_on_shard0=None):
        """Shards 0 and 1 carrying ``rpm`` only (optionally ``rpd`` on shard 0
        as ``(tokens_milli, tc_milli)``, granted at count 1 — before the
        doubling — so its grant covers shard 1's slot), then ``rpd``
        configured."""
        repo = limiter._repository
        ns = repo._namespace_id
        repo._now_ms = lambda: T0
        await repo.set_resource_defaults("gpt-4", [self.RPM])
        for shard_id in (0, 1):
            states = [BucketState.from_limit(entity_id, "gpt-4", self.RPM, T0, shard_count=2)]
            if shard_id == 0 and extra_on_shard0 is not None:
                rpd = BucketState.from_limit(entity_id, "gpt-4", self.RPD, T0, shard_count=2)
                rpd.tokens_milli, rpd.total_consumed_milli = extra_on_shard0
                rpd.grant_count = 1
                states.append(rpd)
            await repo.transact_write(
                [
                    repo.build_composite_create(
                        entity_id, "gpt-4", states, T0, shard_id=shard_id, shard_count=2
                    )
                ]
            )
        repo._entity_cache[(ns, entity_id)] = (False, None, {"gpt-4": 2})
        await repo.set_resource_defaults("gpt-4", [self.RPM, self.RPD])
        await repo.invalidate_config_cache()
        return repo

    @staticmethod
    async def _acquire_on(limiter, entity_id, shard_id, consume):
        slow = RateLimiter(repository=limiter._repository, speculative_writes=False)
        with patch("zae_limiter.repository.random.randrange", return_value=shard_id):
            async with slow.acquire(entity_id, "gpt-4", consume=consume):
                pass

    async def test_each_shard_is_seeded_once_and_the_seeds_sum_to_capacity(self, limiter):
        repo = await self._two_shards(limiter, "shards-sum")
        await self._acquire_on(limiter, "shards-sum", 0, {"rpd": 1})
        await self._acquire_on(limiter, "shards-sum", 1, {"rpd": 1})
        await self._acquire_on(limiter, "shards-sum", 1, {"rpd": 1})

        tk0 = await _stored_tk(repo, "shards-sum", "gpt-4", "rpd", shard=0)
        tk1 = await _stored_tk(repo, "shards-sum", "gpt-4", "rpd", shard=1)
        assert (tk0, tk1) == (499_000, 498_000)
        assert tk0 + tk1 + 3_000 == 1_000_000

    async def test_a_quota_seed_moves_a_share_off_a_partly_spent_sibling(self, limiter):
        """Shard 0 holds the new quota at the unsharded share (granted before
        the doubling) and has spent 300 of it, holding 700. Seeding shard 1
        with a fresh 500 on top of it would admit 1,500 in one period; the
        seed moves one share (500) off shard 0 instead, which keeps 200, so
        what is left to spend is exactly the 700 not yet spent (ADR-145)."""
        repo = await self._two_shards(limiter, "shards-spent", extra_on_shard0=(700_000, 300_000))
        await self._acquire_on(limiter, "shards-spent", 1, {"rpd": 1})

        tk0 = await _stored_tk(repo, "shards-spent", "gpt-4", "rpd", shard=0)
        tk1 = await _stored_tk(repo, "shards-spent", "gpt-4", "rpd", shard=1)
        assert (tk0, tk1) == (200_000, 499_000)
        assert tk0 + tk1 + 300_000 + 1_000 == 1_000_000

    async def test_a_sibling_that_spent_in_an_earlier_period_does_not_starve_the_seed(
        self, limiter
    ):
        """Review of #633: `tc` is cumulative across periods, so a sibling that
        consumed before a reset edge used to read as over-granted forever.
        Every seed then took a transfer of nothing, was rejected before any
        write, and the shard was never seeded. The rule is the surplus held."""
        day = 86_400_000
        midnight = (T0 // day + 1) * day
        repo = await self._two_shards(limiter, "starve-rpd")
        repo._now_ms = lambda: T0 + 1_000
        await self._acquire_on(limiter, "starve-rpd", 0, {"rpd": 1})
        repo._now_ms = lambda: midnight + 1_000
        await self._acquire_on(limiter, "starve-rpd", 0, {"rpd": 1})
        assert await _stored_tk(repo, "starve-rpd", "gpt-4", "rpd", shard=0) == 499_000

        repo._now_ms = lambda: midnight + 60_000
        await self._acquire_on(limiter, "starve-rpd", 1, {"rpd": 1})
        assert await _stored_tk(repo, "starve-rpd", "gpt-4", "rpd", shard=1) == 499_000

    async def test_a_sibling_that_spent_in_an_earlier_window_does_not_starve_the_seed(
        self, limiter
    ):
        """The session-quota twin: shard 0 consumed in a window that has since
        rolled over; shard 1 is seeded at its full share and joins the new one."""
        repo = limiter._repository
        ns = repo._namespace_id
        repo._now_ms = lambda: T0
        await repo.set_resource_defaults("gpt-4", [self.RPM, SESSION_10])
        s0 = [
            BucketState.from_limit("starve-sess", "gpt-4", limit, T0, shard_count=2)
            for limit in (self.RPM, SESSION_10)
        ]
        s1 = [BucketState.from_limit("starve-sess", "gpt-4", self.RPM, T0, shard_count=2)]
        for shard_id, states in ((0, s0), (1, s1)):
            await repo.transact_write(
                [
                    repo.build_composite_create(
                        "starve-sess", "gpt-4", states, T0, shard_id=shard_id, shard_count=2
                    )
                ]
            )
        repo._entity_cache[(ns, "starve-sess")] = (False, None, {"gpt-4": 2})
        await repo.invalidate_config_cache()
        repo._now_ms = lambda: T0 + 1_000
        await self._acquire_on(limiter, "starve-sess", 0, {"session": 2})
        rolled = T0 + FIVE_HOURS_MS + 1_000
        repo._now_ms = lambda: rolled
        await self._acquire_on(limiter, "starve-sess", 0, {"session": 1})
        assert await _stored_tk(repo, "starve-sess", "gpt-4", "session", shard=0) == 4_000

        repo._now_ms = lambda: rolled + 60_000
        await self._acquire_on(limiter, "starve-sess", 1, {"session": 1})
        shard1 = await _raw_bucket(repo, "starve-sess", shard=1)
        assert shard1[bucket_attr("session", BUCKET_FIELD_TK)]["N"] == "4000"
        assert int(shard1[bucket_attr("session", BUCKET_FIELD_WS)]["N"]) == rolled

    async def test_the_seed_share_honours_a_sibling_with_a_higher_shard_count(self, limiter):
        """A doubling that reached shard 0 but not the seeding shard or the
        cache: the sibling read the quota rule already pays supplies the count."""
        repo = await self._two_shards(limiter, "shards-count")
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": pk_bucket(repo._namespace_id, "shards-count", "gpt-4", 0)},
                "SK": {"S": sk_state()},
            },
            UpdateExpression="SET shard_count = :four",
            ExpressionAttributeValues={":four": {"N": "4"}},
        )
        await self._acquire_on(limiter, "shards-count", 1, {"rpd": 1})
        assert await _stored_tk(repo, "shards-count", "gpt-4", "rpd", shard=1) == 249_000

    async def test_a_quota_seed_moves_a_share_off_an_unspent_sibling(self, limiter):
        """Shard 0 holds the whole unspent quota at the unsharded share: the
        seed moves one share off it, and nothing is discarded."""
        repo = await self._two_shards(limiter, "shards-full", extra_on_shard0=(1_000_000, 0))
        await self._acquire_on(limiter, "shards-full", 1, {"rpd": 1})

        tk0 = await _stored_tk(repo, "shards-full", "gpt-4", "rpd", shard=0)
        tk1 = await _stored_tk(repo, "shards-full", "gpt-4", "rpd", shard=1)
        assert (tk0, tk1) == (500_000, 499_000)

    async def test_a_dripping_limit_is_seeded_at_the_share_without_reading_siblings(self, limiter):
        """Only a quota can be minted; a dripping limit's seed amortises against
        its drip, so no sibling is read."""
        repo = limiter._repository
        repo._now_ms = lambda: T0
        await self._two_shards(limiter, "shards-drip")
        await repo.set_resource_defaults("gpt-4", [self.RPM, Limit.per_minute("tpm", 1_000)])
        await repo.invalidate_config_cache()
        with patch.object(repo, "plan_quota_shard", AsyncMock()) as plan:
            await self._acquire_on(limiter, "shards-drip", 1, {"tpm": 1})
        plan.assert_not_called()
        assert await _stored_tk(repo, "shards-drip", "gpt-4", "tpm", shard=1) == 499_000

    async def test_a_session_quota_seed_opens_the_window_and_the_sibling_joins_it(self, limiter):
        """The first shard seeded opens the entity's window and fans it out; the
        second joins it on its own seed and is admitted on the fast path."""
        repo = limiter._repository
        ns = repo._namespace_id
        repo._now_ms = lambda: T0
        await repo.set_resource_defaults("gpt-4", [self.RPM])
        for shard_id in (0, 1):
            state = BucketState.from_limit("sess-shards", "gpt-4", self.RPM, T0, shard_count=2)
            await repo.transact_write(
                [
                    repo.build_composite_create(
                        "sess-shards", "gpt-4", [state], T0, shard_id=shard_id, shard_count=2
                    )
                ]
            )
        repo._entity_cache[(ns, "sess-shards")] = (False, None, {"gpt-4": 2})
        await repo.set_resource_defaults("gpt-4", [self.RPM, SESSION_10])
        await repo.invalidate_config_cache()

        repo._now_ms = lambda: T0 + 1_000
        await self._acquire_on(limiter, "sess-shards", 1, {"session": 1})
        assert await _stored_ws(repo, "sess-shards", "gpt-4", "session", shard=1) == T0 + 1_000
        # Fanned out onto shard 0 before shard 0 carries the limit at all.
        assert await _stored_ws(repo, "sess-shards", "gpt-4", "session", shard=0) == T0 + 1_000

        repo._now_ms = lambda: T0 + 2_000
        await self._acquire_on(limiter, "sess-shards", 0, {"session": 1})
        shard0 = await _raw_bucket(repo, "sess-shards", shard=0)
        assert int(shard0[bucket_attr("session", BUCKET_FIELD_WS)]["N"]) == T0 + 1_000, "joined"
        assert shard0[bucket_attr("session", BUCKET_FIELD_TK)]["N"] == "4000"
        assert int(shard0[BUCKET_FIELD_VU]["N"]) == T0 + 1_000 + FIVE_HOURS_MS

        repo._now_ms = lambda: T0 + 3_000
        with patch("zae_limiter.repository.random.randrange", return_value=0):
            async with limiter.acquire("sess-shards", "gpt-4", consume={"session": 1}):
                pass
        after = await _raw_bucket(repo, "sess-shards", shard=0)
        assert after[BUCKET_FIELD_RF] == shard0[BUCKET_FIELD_RF], "the fast path took it"
        assert after[bucket_attr("session", BUCKET_FIELD_TK)]["N"] == "3000"

    async def test_a_reset_edge_crossed_before_the_commit_restores_a_transfer_seed(self, limiter):
        """A seed that took a transfer of nothing, committed after the midnight
        edge its acquire read just missed, starts the new period at its share."""
        midnight = 1_757_030_400_000  # the first 00:00 UTC after T0
        repo = await self._two_shards(limiter, "shards-edge", extra_on_shard0=(100_000, 900_000))
        slow = RateLimiter(repository=repo, speculative_writes=False)
        repo._now_ms = lambda: midnight - 1_000
        lease = await slow._do_acquire(
            "shards-edge", "gpt-4", None, {"rpm": 1}, shard_id=1, shard_count=2
        )
        repo._now_ms = lambda: midnight + 1_000
        await lease._commit_initial()
        assert await _stored_tk(repo, "shards-edge", "gpt-4", "rpd", shard=1) == 500_000

    async def test_a_joined_window_ending_before_the_commit_is_reanchored(self, limiter):
        """A session seed that joined shard 0's window, committed after that
        window ended, anchors the next one at the commit and fans it out."""
        repo = limiter._repository
        ns = repo._namespace_id
        repo._now_ms = lambda: T0
        await repo.set_resource_defaults("gpt-4", [self.RPM, SESSION_10])
        s0 = [
            BucketState.from_limit("sess-end", "gpt-4", limit, T0, shard_count=2)
            for limit in (self.RPM, SESSION_10)
        ]
        s1 = [BucketState.from_limit("sess-end", "gpt-4", self.RPM, T0, shard_count=2)]
        for shard_id, states in ((0, s0), (1, s1)):
            await repo.transact_write(
                [
                    repo.build_composite_create(
                        "sess-end", "gpt-4", states, T0, shard_id=shard_id, shard_count=2
                    )
                ]
            )
        repo._entity_cache[(ns, "sess-end")] = (False, None, {"gpt-4": 2})
        await repo.invalidate_config_cache()
        slow = RateLimiter(repository=repo, speculative_writes=False)

        repo._now_ms = lambda: T0 + FIVE_HOURS_MS - 1_000
        lease = await slow._do_acquire(
            "sess-end", "gpt-4", None, {"session": 1}, shard_id=1, shard_count=2
        )
        commit_at = T0 + FIVE_HOURS_MS + 1_000
        repo._now_ms = lambda: commit_at
        await lease._commit_initial()

        shard1 = await _raw_bucket(repo, "sess-end", shard=1)
        assert int(shard1[bucket_attr("session", BUCKET_FIELD_WS)]["N"]) == commit_at
        assert shard1[bucket_attr("session", BUCKET_FIELD_TK)]["N"] == "4000"
        assert await _stored_ws(repo, "sess-end", "gpt-4", "session", shard=0) == commit_at

    async def test_a_doubling_racing_an_unsharded_quota_seed_does_not_mint(self, limiter):
        """Re-review of #633 (R3): shard 0 at S=1 seeds the whole quota and
        reads no siblings; an aggregator doubling lands between its read and
        its write (without moving `rf`), and the Path 2 clone of the pre-seed
        image carries no quota. Unpinned, shard 0 kept all 1000 at count 2,
        the fast path spent it, and shard 1 then seeded 500 more: 1500 admitted
        against 1000. The seed now pins the count it was sized for."""
        rpm = Limit.per_minute("rpm", 100_000)
        repo = limiter._repository
        ns = repo._namespace_id
        repo._now_ms = lambda: T0
        await repo.set_resource_defaults("gpt-4", [rpm])
        state = BucketState.from_limit("race", "gpt-4", rpm, T0, shard_count=1)
        await repo.transact_write(
            [repo.build_composite_create("race", "gpt-4", [state], T0, shard_id=0, shard_count=1)]
        )
        await repo.set_resource_defaults("gpt-4", [rpm, self.RPD])
        await repo.invalidate_config_cache()
        repo._entity_cache[(ns, "race")] = (False, None, {"gpt-4": 1})
        slow = RateLimiter(repository=repo, speculative_writes=False)
        repo._now_ms = lambda: T0 + 1_000
        stale = await slow._fetch_entity_and_buckets("race", "gpt-4", 0)
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key={"PK": {"S": pk_bucket(ns, "race", "gpt-4", 0)}, "SK": {"S": sk_state()}},
            UpdateExpression="SET shard_count = :two",
            ExpressionAttributeValues={":two": {"N": "2"}},
        )
        clone = BucketState.from_limit("race", "gpt-4", rpm, T0, shard_count=2)
        await repo.transact_write(
            [repo.build_composite_create("race", "gpt-4", [clone], T0, shard_id=1, shard_count=2)]
        )

        admitted = 0
        with patch.object(slow, "_fetch_entity_and_buckets", AsyncMock(return_value=stale)):
            with pytest.raises(RateLimitExceeded):
                async with slow.acquire("race", "gpt-4", consume={"rpd": 1}):
                    admitted += 1
        item = await _raw_bucket(repo, "race", shard=0)
        assert bucket_attr("rpd", BUCKET_FIELD_TK) not in item, "the pinned seed lost"

        # Every later pass sees the doubled count (the cache learns it the way
        # the fast path's images teach it) and seeds at the half share.
        repo._entity_cache[(ns, "race")] = (False, None, {"gpt-4": 2})
        repo._now_ms = lambda: T0 + 2_000
        for shard in (0, 1, 0, 1):
            while True:
                try:
                    await self._acquire_on(limiter, "race", shard, {"rpd": 100})
                except RateLimitExceeded:
                    break
                admitted += 100
        assert admitted == 1_000

    async def test_a_rejected_seed_still_commits_its_move(self, limiter):
        """ADR-145 I5 (replaces #633's persist): the seed moves 500 off shard 0,
        the acquire asks for 600 and is rejected, and the move is committed
        with nothing consumed — shard 1 keeps the 500, shard 0 the 200 left.
        The next pass debits the seed rather than seeding a share on top."""
        repo = await self._two_shards(limiter, "r2-reject", extra_on_shard0=(700_000, 300_000))
        with pytest.raises(RateLimitExceeded):
            await self._acquire_on(limiter, "r2-reject", 1, {"rpd": 600, "rpm": 1})
        assert await _stored_tk(repo, "r2-reject", "gpt-4", "rpd", shard=0) == 200_000
        shard1 = await _raw_bucket(repo, "r2-reject", shard=1)
        assert shard1[bucket_attr("rpd", BUCKET_FIELD_TK)]["N"] == "500000"
        assert shard1[bucket_attr("rpd", "tc")]["N"] == "0"
        assert shard1[bucket_attr("rpd", "gc")]["N"] == "2"
        assert BUCKET_FIELD_VU in shard1, "the reset edge still forces a pass"
        # The admitted `rpm` was not debited: nothing a rejected request asked
        # for is ever written (write-on-enter invariant 1).
        assert balance_milli(repo, shard1, "rpm", T0) == 50_000
        assert shard1[bucket_attr("rpm", "tc")]["N"] == "0"

        await self._acquire_on(limiter, "r2-reject", 1, {"rpd": 1})
        assert await _stored_tk(repo, "r2-reject", "gpt-4", "rpd", shard=1) == 499_000

    async def test_a_rejected_seed_whose_move_is_lost_writes_nothing(self, limiter, caplog):
        """The rejected pass's move is best effort: when its transaction fails
        (the donor spent meanwhile) nothing was written and the rejection
        stands, never an `on_unavailable` outcome. The loss is logged at
        WARNING (R9), naming the resource but never the entity id."""
        repo = await self._two_shards(limiter, "r2-lost", extra_on_shard0=(700_000, 300_000))
        real = repo.transact_write

        async def spend_donor_first(items):
            await _set_tk(repo, "r2-lost", "rpd", 0, 100_000)
            return await real(items)

        with patch.object(repo, "transact_write", spend_donor_first):
            with pytest.raises(RateLimitExceeded):
                await self._acquire_on(limiter, "r2-lost", 1, {"rpd": 600})
        assert await _stored_tk(repo, "r2-lost", "gpt-4", "rpd", shard=0) == 100_000
        shard1 = await _raw_bucket(repo, "r2-lost", shard=1)
        assert bucket_attr("rpd", BUCKET_FIELD_TK) not in shard1
        warned = [
            r for r in caplog.records if r.levelname == "WARNING" and "quota move" in r.message
        ]
        assert len(warned) == 1 and "gpt-4" in warned[0].message
        assert "r2-lost" not in warned[0].message

    async def test_a_seed_that_loses_its_lock_is_replanned_and_admitted(self, limiter):
        """Design §6 step 6: the rf-locked write carrying the move loses its
        lock, the whole transaction rolls back (donor untouched), and the
        acquire re-plans once from a fresh read and is admitted."""
        repo = await self._two_shards(limiter, "r2-lock", extra_on_shard0=(700_000, 300_000))
        slow = RateLimiter(repository=repo, speculative_writes=False)
        stale = await slow._fetch_entity_and_buckets("r2-lock", "gpt-4", 1)
        await _set_rf(repo, "r2-lock", 1, T0 + 1)
        real_fetch = slow._fetch_entity_and_buckets
        reads: list[int] = []

        async def stale_once(*args, **kwargs):
            reads.append(1)
            return stale if len(reads) == 1 else await real_fetch(*args, **kwargs)

        repo._now_ms = lambda: T0 + 1
        with patch.object(slow, "_fetch_entity_and_buckets", stale_once):
            with patch("zae_limiter.repository.random.randrange", return_value=1):
                async with slow.acquire("r2-lock", "gpt-4", consume={"rpd": 1}):
                    pass
        assert len(reads) == 2, "re-planned exactly once"
        assert await _stored_tk(repo, "r2-lock", "gpt-4", "rpd", shard=1) == 499_000
        assert await _stored_tk(repo, "r2-lock", "gpt-4", "rpd", shard=0) == 200_000

    async def test_a_move_lost_twice_grants_zero_and_never_is_unavailable(self, limiter):
        """R8, design §6 step 6: a second loss is not `RateLimiterUnavailable`
        (under ALLOW that admits without limit). The third pass seeds the
        covered slot with nothing and no move: a request against it is
        rejected, and neither lost attempt wrote anything.

        Every read is a copy of the stale one: a pass settles the states it
        read in memory, and the next must still read them as the table held
        them before ``rf`` moved.
        """
        repo = await self._two_shards(limiter, "r2-twice", extra_on_shard0=(700_000, 300_000))
        slow = RateLimiter(repository=repo, speculative_writes=False)
        stale = await slow._fetch_entity_and_buckets("r2-twice", "gpt-4", 1)
        await _set_rf(repo, "r2-twice", 1, T0 + 1)
        repo._now_ms = lambda: T0 + 1

        def stale_read(*args, **kwargs):
            return copy.deepcopy(stale)

        fetch = AsyncMock(side_effect=stale_read)
        with patch.object(slow, "_fetch_entity_and_buckets", fetch):
            with patch("zae_limiter.repository.random.randrange", return_value=1):
                with pytest.raises(RateLimitExceeded):
                    async with slow.acquire(
                        "r2-twice",
                        "gpt-4",
                        consume={"rpd": 1},
                        on_unavailable=OnUnavailable.ALLOW,
                    ):
                        pass
        assert fetch.call_count == 3, "planned, re-planned, then planned without moves"
        assert await _stored_tk(repo, "r2-twice", "gpt-4", "rpd", shard=0) == 700_000
        shard1 = await _raw_bucket(repo, "r2-twice", shard=1)
        assert bucket_attr("rpd", BUCKET_FIELD_TK) not in shard1

    async def test_a_rejected_seed_behind_a_reset_edge_advances_rf(self, limiter):
        """Re-review of #633, the 1300 case: shard 1 last materialised before
        midnight, shard 0 after it (its grant is today's). The #633 persist
        left `rf` behind the edge and a later pass reset shard 1 to a full
        share on top of the spent transfer. The rejected pass's move is now
        committed on the rf-locked write, which advances `rf` past the edge,
        so the period's total stays at the configured 1000."""
        repo, midnight = await self._spent_sibling_after_midnight(limiter, "edge-reject")
        with pytest.raises(RateLimitExceeded):
            await self._acquire_on(limiter, "edge-reject", 1, {"rpd": 600})
        shard1 = await _raw_bucket(repo, "edge-reject", shard=1)
        assert shard1[bucket_attr("rpd", BUCKET_FIELD_TK)]["N"] == "500000"
        assert int(shard1[BUCKET_FIELD_RF]["N"]) > midnight

        admitted = 0
        for shard in (1, 0, 1, 0):
            while True:
                try:
                    await self._acquire_on(limiter, "edge-reject", shard, {"rpd": 100})
                except RateLimitExceeded:
                    break
                admitted += 100
        assert 300 + admitted == 1_000

    async def _spent_sibling_after_midnight(self, limiter, entity_id):
        """Shard 0 granted the whole quota at count 1 and materialised after
        midnight (its grant is today's); shard 1 last materialised before it."""
        day = 86_400_000
        midnight = (T0 // day + 1) * day
        repo = await self._two_shards(limiter, entity_id, extra_on_shard0=(700_000, 300_000))
        await _set_rf(repo, entity_id, 0, midnight + 1_000)
        repo._now_ms = lambda: midnight + 2_000
        return repo, midnight


async def _set_rf(repo, entity_id, shard, rf):
    client = await repo._get_client()
    await client.update_item(
        TableName=repo.table_name,
        Key={
            "PK": {"S": pk_bucket(repo._namespace_id, entity_id, "gpt-4", shard)},
            "SK": {"S": sk_state()},
        },
        UpdateExpression="SET #rf = :rf",
        ExpressionAttributeNames={"#rf": BUCKET_FIELD_RF},
        ExpressionAttributeValues={":rf": {"N": str(rf)}},
    )


async def _set_tk(repo, entity_id, limit_name, shard, tokens_milli):
    client = await repo._get_client()
    await client.update_item(
        TableName=repo.table_name,
        Key={
            "PK": {"S": pk_bucket(repo._namespace_id, entity_id, "gpt-4", shard)},
            "SK": {"S": sk_state()},
        },
        UpdateExpression="SET #tk = :tk",
        ExpressionAttributeNames={"#tk": bucket_attr(limit_name, BUCKET_FIELD_TK)},
        ExpressionAttributeValues={":tk": {"N": str(tokens_milli)}},
    )


class TestResetAfterOverrideGate:
    """``acquire(limits=[...])`` with a ``reset_after`` override is gated (#638).

    The override is never stored as config, but the slow path writes it onto
    the bucket item, where a pre-v0.15 aggregator's shard clone over-admits it.
    Passing costs nothing: the ``lambda_version`` the repository already read
    is trusted, and only a refusal re-reads.
    """

    SESSION = Limit.quota("session", 10, reset_after=timedelta(hours=5))

    @pytest.fixture
    async def repo(self, mock_dynamodb):
        from zae_limiter.repository import Repository

        repo = Repository(name="override-gate", region="us-east-1", _skip_deprecation_warning=True)
        await repo.create_table()
        await repo._register_namespace("default")
        yield repo
        await repo.close()

    @staticmethod
    async def _stamp(repo, lambda_version):
        from zae_limiter.version import get_schema_version

        await repo.set_version_record(
            schema_version=get_schema_version(), lambda_version=lambda_version
        )

    @staticmethod
    async def _buckets(repo):
        client = await repo._get_client()
        items = (await client.scan(TableName=repo.table_name))["Items"]
        return [i for i in items if "BUCKET#" in i["PK"]["S"]]

    @staticmethod
    def _count_version_reads(repo, client):
        original = client.get_item
        reads: list[dict] = []

        async def counting(*args, **kwargs):
            if kwargs["Key"]["SK"]["S"] == "#VERSION":
                reads.append(kwargs)
            return await original(*args, **kwargs)

        client.get_item = counting
        return reads, original

    async def _acquire(self, limiter, on_unavailable=None):
        async with limiter.acquire(
            "user-1", "gpt-4", {"session": 1}, limits=[self.SESSION], on_unavailable=on_unavailable
        ):
            pass

    @pytest.mark.parametrize("on_unavailable", [None, OnUnavailable.ALLOW])
    async def test_refused_on_an_old_stamp_and_nothing_is_written(self, repo, on_unavailable):
        await self._stamp(repo, "0.14.0")
        limiter = RateLimiter(repository=repo)
        with patch("zae_limiter.__version__", "0.15.0"):
            with pytest.raises(VersionMismatchError, match="zae-limiter upgrade"):
                await self._acquire(limiter, on_unavailable)
        assert await self._buckets(repo) == []

    async def test_admitted_on_a_new_stamp_with_one_read_for_the_repository(self, repo):
        await self._stamp(repo, "0.15.0")
        limiter = RateLimiter(repository=repo)
        client = await repo._get_client()
        reads, original = self._count_version_reads(repo, client)
        try:
            with patch("zae_limiter.__version__", "0.15.0"):
                await self._acquire(limiter)
                await self._acquire(limiter)
        finally:
            client.get_item = original
        # The deprecated constructor never read the record: one read, then cached.
        assert len(reads) == 1
        assert reads[0]["ConsistentRead"] is True
        assert any("b_session_rsa" in b for b in await self._buckets(repo))

    async def test_a_known_good_cache_costs_no_read(self, repo):
        await self._stamp(repo, "0.15.0")
        repo._remember_lambda_version("0.15.0")  # as open()/connect() leave it
        limiter = RateLimiter(repository=repo)
        client = await repo._get_client()
        reads, original = self._count_version_reads(repo, client)
        try:
            with patch("zae_limiter.__version__", "0.15.0"):
                await self._acquire(limiter)
        finally:
            client.get_item = original
        assert reads == []

    async def test_a_stale_refusal_re_reads_and_admits_an_upgraded_stack(self, repo):
        await self._stamp(repo, "0.15.0")
        repo._remember_lambda_version("0.14.0")  # opened before the upgrade
        limiter = RateLimiter(repository=repo)
        with patch("zae_limiter.__version__", "0.15.0"):
            await self._acquire(limiter)
        assert repo._lambda_version == "0.15.0"

    async def test_the_backend_is_asked_only_for_a_reset_after_override(self, repo):
        """RepositoryProtocol is public: a backend without the method still
        serves every override that carries no reset_after."""
        limiter = RateLimiter(repository=repo)
        with patch.object(repo, "require_reset_after_readers", AsyncMock()) as asked:
            async with limiter.acquire(
                "user-1", "gpt-4", {"rpm": 1}, limits=[Limit.per_minute("rpm", 10)]
            ):
                pass
        asked.assert_not_called()

    @pytest.mark.parametrize("on_unavailable", [OnUnavailable.ALLOW, OnUnavailable.BLOCK])
    async def test_a_failed_version_read_is_a_backend_error(self, repo, on_unavailable):
        """Routed like any other backend failure, never a raw ClientError."""
        await self._stamp(repo, "0.15.0")
        limiter = RateLimiter(repository=repo)
        outage = ClientError(
            {"Error": {"Code": "InternalServerError", "Message": "down"}}, "GetItem"
        )
        with patch.object(repo, "require_reset_after_readers", AsyncMock(side_effect=outage)):
            if on_unavailable is OnUnavailable.ALLOW:
                async with limiter.acquire(
                    "user-1",
                    "gpt-4",
                    {"session": 1},
                    limits=[self.SESSION],
                    on_unavailable=on_unavailable,
                ) as lease:
                    assert lease.degraded
                assert await self._buckets(repo) == []
            else:
                with pytest.raises(RateLimiterUnavailable):
                    await self._acquire(limiter, on_unavailable)

    async def test_an_override_without_reset_after_reads_nothing(self, repo):
        limiter = RateLimiter(repository=repo)
        client = await repo._get_client()
        reads, original = self._count_version_reads(repo, client)
        try:
            async with limiter.acquire(
                "user-1", "gpt-4", {"rpm": 1}, limits=[Limit.per_minute("rpm", 10)]
            ):
                pass
        finally:
            client.get_item = original
        assert reads == []


class TestCreditAboveCapacity:
    """A credit can lift a balance above its ceiling; the fast path must not spend it (#679).

    ``release()`` and a negative ``adjust()`` write an unconditional ``ADD``, and a
    rollback returns consumption after refill may have accrued. The speculative
    fast path is a pure ``ADD`` with no cap, so an excess was admitted there while
    the slow path clamped it and ``check_availability`` reported the cap.

    On a quota since #821: a dripping limit is a fill instant, whose credit is
    capped at capacity for free (ADR-155); a quota's ``tk`` credit is still
    conditioned on its ceiling (#721). The clock is frozen in each test, so no
    reset edge lands inside one.
    """

    # No refill at all, so refill cannot blur the arithmetic
    SLOW = Limit.quota("q", 100, cron="0 0 * * *")

    @staticmethod
    async def _raw(repo, entity_id, resource="r", shard=0):
        client = await repo._get_client()
        response = await client.get_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": pk_bucket(repo._namespace_id, entity_id, resource, shard)},
                "SK": {"S": sk_state()},
            },
        )
        return response["Item"]

    async def test_a_release_above_capacity_is_not_spent_by_the_fast_path(self, limiter):
        repo = limiter._repository
        freeze_clock(repo)
        await repo.set_limits("over", [self.SLOW], resource="r")

        async with limiter.acquire("over", "r", consume={"q": 10}) as lease:
            await lease.release(q=500)  # 100 - 10 + 500 = 590 > 100

        assert (await self._raw(repo, "over"))[BUCKET_FIELD_VU]["N"] == "0"
        with pytest.raises(RateLimitExceeded):
            async with limiter.acquire("over", "r", consume={"q": 200}):
                pass

    async def test_an_overshoot_from_a_fast_path_lease_is_caught_too(self, limiter):
        """A warm bucket: the lease's state is the speculative ALL_NEW image, not a read."""
        repo = limiter._repository
        freeze_clock(repo)
        await repo.set_limits("warm", [self.SLOW], resource="r")
        async with limiter.acquire("warm", "r", consume={"q": 1}):
            pass  # creates the bucket; the next acquire is speculative

        async with limiter.acquire("warm", "r", consume={"q": 10}) as lease:
            await lease.release(q=500)

        assert (await self._raw(repo, "warm"))[BUCKET_FIELD_VU]["N"] == "0"
        with pytest.raises(RateLimitExceeded):
            async with limiter.acquire("warm", "r", consume={"q": 200}):
                pass

    async def test_the_forced_pass_trims_the_excess_to_the_ceiling(self, limiter):
        repo = limiter._repository
        freeze_clock(repo)
        await repo.set_limits("trim", [self.SLOW], resource="r")

        async with limiter.acquire("trim", "r", consume={"q": 10}) as lease:
            await lease.release(q=500)

        async with limiter.acquire("trim", "r", consume={"q": 100}):
            pass  # exactly the ceiling: admitted, and spends all of it

        with pytest.raises(RateLimitExceeded):
            async with limiter.acquire("trim", "r", consume={"q": 1}):
                pass

    async def test_a_credit_within_capacity_costs_nothing_extra(self, limiter):
        """The common LLM reconcile (estimate high, return the rest) stays on the fast path."""
        repo = limiter._repository
        freeze_clock(repo)
        await repo.set_limits("within", [self.SLOW], resource="r")
        # Warm: the bucket exists, and this process holds its image, so the next
        # acquire is one speculative write (the first per shard also sends the
        # write an item storing fill instants refuses, ADR-154).
        for _ in range(2):
            async with limiter.acquire("within", "r", consume={"q": 1}):
                pass

        client = await repo._get_client()
        calls: list[str] = []
        original = client.update_item

        async def spy(**kwargs):
            calls.append(kwargs["UpdateExpression"])
            return await original(**kwargs)

        client.update_item = spy
        try:
            async with limiter.acquire("within", "r", consume={"q": 50}) as lease:
                await lease.release(q=20)
        finally:
            client.update_item = original

        assert len(calls) == 2  # the speculative debit and the adjustment, nothing more
        # A quota's `vu` is its next reset edge; only the trim writes 0
        assert (await self._raw(repo, "within"))[BUCKET_FIELD_VU]["N"] != "0"

    async def test_a_rollback_that_overshoots_is_trimmed(self, limiter):
        """Returning consumption after a refill landed can overshoot as well."""
        repo = limiter._repository
        freeze_clock(repo)
        await repo.set_limits("rollback", [self.SLOW], resource="r")
        client = await repo._get_client()
        tk = bucket_attr("q", BUCKET_FIELD_TK)

        with pytest.raises(RuntimeError):
            async with limiter.acquire("rollback", "r", consume={"q": 10}):
                # Another writer credits the bucket while the lease is open.
                await client.update_item(
                    TableName=repo.table_name,
                    Key={
                        "PK": {"S": pk_bucket(repo._namespace_id, "rollback", "r", 0)},
                        "SK": {"S": sk_state()},
                    },
                    UpdateExpression="ADD #tk :c",
                    ExpressionAttributeNames={"#tk": tk},
                    ExpressionAttributeValues={":c": {"N": "5000"}},
                )
                raise RuntimeError("caller failed; the lease rolls back")

        item = await self._raw(repo, "rollback")
        assert item[tk]["N"] == "105000"  # 90 + 5 + 10 returned
        assert item[BUCKET_FIELD_VU]["N"] == "0"

    async def test_a_failed_trimmed_write_is_an_adjustment_failure(self, limiter, monkeypatch):
        """The fallback write failing is re-raised like any adjustment write (#682).

        Nothing landed — neither the credit nor the stamp — and the lease is
        committed, so the initial consumption stays and nothing rolls it back.
        """
        repo = limiter._repository
        freeze_clock(repo)
        await repo.set_limits("ghost-trim", [self.SLOW], resource="r")
        original = repo.write_each

        async def fail_the_trim(items):
            if any("#vu" in item["Update"].get("ExpressionAttributeNames", {}) for item in items):
                raise RuntimeError("throttled")
            return await original(items)

        monkeypatch.setattr(repo, "write_each", fail_the_trim)

        with pytest.raises(RuntimeError, match="throttled"):
            async with limiter.acquire("ghost-trim", "r", consume={"q": 10}) as lease:
                await lease.release(q=500)

        item = await self._raw(repo, "ghost-trim")
        assert item[bucket_attr("q", BUCKET_FIELD_TK)]["N"] == "90000"
        assert item[BUCKET_FIELD_VU]["N"] != "0"  # the quota's next reset edge, not the trim

    async def test_write_each_of_nothing_returns_nothing(self, limiter):
        assert await limiter._repository.write_each([]) == []

    async def test_a_failing_check_neither_raises_nor_rolls_back(
        self, limiter, monkeypatch, caplog
    ):
        """The credit already landed: an error in the check must not undo the lease.

        Escaping ``_commit_adjustments`` before ``_committed`` is set would make the
        context manager roll back the initial consumption on top of the applied
        adjustment — a double credit.
        """
        import logging

        repo = limiter._repository
        freeze_clock(repo)
        await repo.set_limits("broken-check", [self.SLOW], resource="r")

        def boom(self, now_ms):
            raise ValueError("corrupt state")

        with caplog.at_level(logging.WARNING, logger="zae_limiter.lease"):
            async with limiter.acquire("broken-check", "r", consume={"q": 10}) as lease:
                await lease.release(q=500)
                # Break only the post-commit check: admission and release() use
                # the same method, so it fails from here, on the way out.
                monkeypatch.setattr(BucketState, "ceiling_milli", boom)

        assert "Could not check a credit against its ceiling" in caplog.text
        item = await self._raw(repo, "broken-check")
        assert item[bucket_attr("q", BUCKET_FIELD_TK)]["N"] == "590000"  # 100 - 10 + 500, once


class TestCreditImage:
    """The bucket item a refund pins, as the lease last wrote or read it (#721)."""

    def test_an_empty_or_missing_item_is_unknown(self):
        from zae_limiter.lease import credit_image_from_item

        assert credit_image_from_item(None) is None
        assert credit_image_from_item({}) is None

    def test_a_raw_item_skips_wcu_and_a_stray_balance(self):
        from zae_limiter.lease import credit_image_from_item

        image = credit_image_from_item(
            {
                "rf": {"N": "5"},
                "vu": {"N": "9"},
                "sched": {"S": "1m0h0"},
                "sched_tz": {"S": "UTC"},
                bucket_attr("wcu", "tk"): {"N": "1000"},
                bucket_attr("wcu", "cp"): {"N": "1000"},
                bucket_attr("stray", "tk"): {"N": "0"},  # no `cp`: not a limit
                bucket_attr("q", "tk"): {"N": "1000"},
                bucket_attr("q", "cp"): {"N": "10000"},
                bucket_attr("q", "gc"): {"N": "2"},
                bucket_attr("q", "sched"): {"S": "-"},
                bucket_attr("q", "ws"): {"N": "7"},
                bucket_attr("q", "wa"): {"N": "7"},
            }
        )
        assert image is not None
        assert (image.shard_count, image.vu, image.rf) == (1, 9, 5)
        assert image.item_sched == ("1m0h0", None, "UTC")
        assert [name for name, _ in image.limits] == ["q"]
        q = image.limit("q")
        assert q is not None
        assert (q.capacity_milli, q.grant_count, q.sched_raw) == (10_000, 2, ("-", None))
        assert (q.window_start_ms, q.window_applied_ms) == (7, 7)
        assert image.limit("missing") is None

    def test_a_seeding_write_records_the_seed_in_full(self):
        """A seed writes its own schedule overrides and, when it has a zone, the
        item's `sched_tz` (#633): the image is what the write leaves."""
        from zae_limiter.lease import LeaseEntry, _written_image

        def state(name, **kwargs):
            return BucketState(
                entity_id="e",
                resource="r",
                limit_name=name,
                tokens_milli=1000,
                last_refill_ms=1,
                capacity_milli=10_000,
                refill_amount_milli=10_000,
                refill_period_ms=60_000,
                **kwargs,
            )

        read = state(
            "a",
            stored_vu_ms=None,
            stored_vu_read=True,
            stored_item_sched_raw=(None, None, None),
            stored_sched_raw=(None, None),
        )
        sched = (ScheduleEntry(cron="* 9-17 * * *", tz="America/New_York", scale=0.5),)
        seeded = state("b", sched=sched)
        entries = [
            LeaseEntry(entity_id="e", resource="r", limit=Limit.per_minute("a", 10), state=read),
            LeaseEntry(
                entity_id="e",
                resource="r",
                limit=Limit.per_minute("b", 10).with_schedule(sched),
                state=seeded,
                _seed=True,
            ),
        ]

        image = _written_image(entries, rf=42, vu=99, windows={}, applied={})

        assert image is not None
        assert (image.rf, image.vu) == (42, 99)
        assert image.item_sched == (None, None, "America/New_York")
        b = image.limit("b")
        assert b is not None
        assert b.sched_raw[0] is not None and b.sched_raw[1] == "-"

    def test_a_write_with_no_read_image_is_unknown(self):
        from zae_limiter.lease import LeaseEntry, _written_image

        state = BucketState(
            entity_id="e",
            resource="r",
            limit_name="a",
            tokens_milli=0,
            last_refill_ms=0,
            capacity_milli=1000,
            refill_amount_milli=1000,
            refill_period_ms=60_000,
        )
        entry = LeaseEntry(entity_id="e", resource="r", limit=Limit.per_minute("a", 1), state=state)
        assert _written_image([entry], rf=1, vu=None, windows={}, applied={}) is None

    def test_a_seeding_write_whose_carrier_was_not_read_is_unknown(self):
        """A write that seeded every user limit takes the item's facts from its
        `wcu` carrier (#862). A carrier no item was read into says nothing."""
        from zae_limiter import schema
        from zae_limiter.lease import LeaseEntry, _written_image

        def state(name):
            return BucketState(
                entity_id="e",
                resource="r",
                limit_name=name,
                tokens_milli=1000,
                last_refill_ms=1,
                capacity_milli=10_000,
                refill_amount_milli=10_000,
                refill_period_ms=60_000,
            )

        carrier = state(schema.WCU_LIMIT_NAME)
        entries = [
            LeaseEntry(entity_id="e", resource="r", limit=Limit._carrier(carrier), state=carrier),
            LeaseEntry(
                entity_id="e",
                resource="r",
                limit=Limit.per_minute("b", 10),
                state=state("b"),
                _seed=True,
            ),
        ]

        assert _written_image(entries, rf=42, vu=99, windows={}, applied={}) is None


class TestSelfTrimmingRefunds:
    """A refund cannot be spent above the ceiling before it is trimmed (#721).

    A refund (rollback, release, speculative compensation) is an ``ADD``. A reset
    edge or a refill to capacity can land between the debit and the refund, so
    the refund lifts the balance above the ceiling. The #680 trim used to be a
    separate ``vu = 0`` write one round trip later, and another process's fast
    path spent the surplus in between: a daily quota of 10 admitted 15. The
    credit is now conditioned on staying within the ceiling and, when it would
    not, re-issued with ``vu = 0`` in the same write.
    """

    QUOTA = Limit.quota("q", 10, cron="0 0 * * *")
    T0 = int(datetime(2026, 10, 9, 23, 59, 0, tzinfo=UTC).timestamp() * 1000)
    MIDNIGHT = int(datetime(2026, 10, 10, 0, 0, 0, tzinfo=UTC).timestamp() * 1000)

    @pytest.fixture
    async def two(self, limiter):
        """Two processes on one table, both on one clock, neither caching rejections."""
        from zae_limiter.repository import Repository

        now = [self.T0]
        r1 = limiter._repository
        r2 = await Repository.open(stack="test-rate-limits", rejection_cache_ttl=0)
        for repo in (r1, r2):
            repo._rejection_cache.ttl_seconds = 0
            repo._now_ms = lambda: now[0]
        await r1.set_resource_defaults("budget", [self.QUOTA])
        l2 = RateLimiter(repository=r2)
        yield limiter, l2, now
        await r2.close()

    @staticmethod
    async def _raw(repo, entity_id, resource="budget", shard=0):
        client = await repo._get_client()
        response = await client.get_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": pk_bucket(repo._namespace_id, entity_id, resource, shard)},
                "SK": {"S": sk_state()},
            },
        )
        return response["Item"]

    async def _admitted(self, limiter, amounts) -> list[int]:
        admitted = []
        for amount in amounts:
            try:
                async with limiter.acquire("solo", "budget", {"q": amount}):
                    admitted.append(amount)
            except RateLimitExceeded:
                pass
        return admitted

    async def test_a_rollback_across_a_reset_is_not_spent_by_the_fast_path(self, two):
        """The reviewer's reproduction: 15 of 10 admitted on main."""
        l1, l2, now = two
        r1 = l1._repository
        async with l1.acquire("solo", "budget", {"q": 2}):
            pass
        async with l1.acquire("solo", "budget", {"q": 3}):
            pass  # day 1: 5 spent, the bucket is warm
        now[0] = self.T0 + 59_000  # 23:59:59

        real_write_each = r1.write_each
        seen = {"refund": False}
        admitted_before_the_trim: list[int] = []

        async def write_each(items):
            text = repr(items)
            if not seen["refund"] and "b_q_tk" in text and "ADD" in text:
                seen["refund"] = True
                # Midnight passes while the refund is in flight; another
                # process's slow pass applies the reset (tk -> 10).
                now[0] = self.MIDNIGHT + 1000
                async with l2.acquire("solo", "budget", {"q": 0}):
                    pass
                return await real_write_each(items)
            if seen["refund"] and "vu" in text and "ADD" not in text:
                # A separate trim write: another process's fast path first.
                admitted_before_the_trim.extend(await self._admitted(l2, [15]))
            return await real_write_each(items)

        r1.write_each = write_each
        with pytest.raises(RuntimeError):
            async with l1.acquire("solo", "budget", {"q": 5}):
                raise RuntimeError("user code failed")
        r1.write_each = real_write_each

        assert admitted_before_the_trim == []
        # The refund belonged to day 1: dropped, not landed in day 2 (#730 review).
        item = await self._raw(r1, "solo")
        assert item[bucket_attr("q", BUCKET_FIELD_TK)]["N"] == "10000"
        # Day 2's quota is 10, however the attempts are split.
        assert await self._admitted(l2, [15, 10, 1]) == [10]

    async def test_a_rollback_within_the_ceiling_is_one_write(self, two):
        """The usual refund: one conditional write, no `vu` stamp."""
        l1, _, _ = two
        r1 = l1._repository
        async with l1.acquire("solo", "budget", {"q": 2}):
            pass  # created
        async with l1.acquire("solo", "budget", {"q": 0}):
            pass  # warm: this process holds the image, so the next debit is one write

        calls: list[dict] = []
        client = await r1._get_client()
        original = client.update_item

        async def spy(**kwargs):
            calls.append(kwargs)
            return await original(**kwargs)

        client.update_item = spy
        try:
            with pytest.raises(RuntimeError):
                async with l1.acquire("solo", "budget", {"q": 5}):
                    raise RuntimeError("user code failed")
        finally:
            client.update_item = original

        assert len(calls) == 2  # the speculative debit and the refund
        assert "ConditionExpression" in calls[1]
        item = await self._raw(r1, "solo")
        assert item[bucket_attr("q", BUCKET_FIELD_TK)]["N"] == "8000"
        assert item[BUCKET_FIELD_VU]["N"] != "0"  # the quota's own next edge, untouched

    async def test_a_compensation_across_a_reset_is_not_spent_by_the_fast_path(self, two):
        """Speculative compensation is the same credit, built from the debit's image."""
        l1, l2, now = two
        r1 = l1._repository
        async with l1.acquire("solo", "budget", {"q": 2}):
            pass
        now[0] = self.T0 + 59_000
        result = await r1.speculative_consume("solo", "budget", {"q": 5}, shard_id=0)
        assert result.success  # 3 left on day 1

        now[0] = self.MIDNIGHT + 1000
        async with l2.acquire("solo", "budget", {"q": 0}):
            pass  # another process resets the quota to 10

        await l1._compensate_speculative("solo", "budget", {"q": 5}, 0, result.buckets)

        item = await self._raw(r1, "solo")
        assert item[bucket_attr("q", BUCKET_FIELD_TK)]["N"] == "10000"  # day 1's: dropped
        assert await self._admitted(l2, [15, 10, 1]) == [10]

    async def test_a_compensation_within_the_ceiling_leaves_vu_alone(self, two):
        l1, _, _ = two
        r1 = l1._repository
        async with l1.acquire("solo", "budget", {"q": 2}):
            pass
        result = await r1.speculative_consume("solo", "budget", {"q": 5}, shard_id=0)

        await l1._compensate_speculative("solo", "budget", {"q": 5}, 0, result.buckets)

        item = await self._raw(r1, "solo")
        assert item[bucket_attr("q", BUCKET_FIELD_TK)]["N"] == "8000"
        assert item[BUCKET_FIELD_VU]["N"] != "0"  # the quota's own next edge, untouched

    # ~no refill during a test, so refill cannot blur the arithmetic
    SLOW = Limit.custom("q", capacity=100, refill_amount=1, refill_period_seconds=86400)

    async def _bucket_rf_and_shard_moved(self, l1, entity_id, during, limit=None, *, legacy=False):
        """Debit 10 of 100, run `during` inside the body, then roll back.

        ``legacy`` rewrites the created bucket as a legacy item: a dripping
        limit stored as a fill instant is returned exactly, capped for free
        (ADR-155, #821), so only a ``tk`` credit has a ceiling to overshoot.
        """
        r1 = l1._repository
        await r1.set_limits(entity_id, [limit or self.SLOW], resource="r")
        async with l1.acquire(entity_id, "r", {"q": 1}):
            pass  # create; the next acquire is speculative
        if legacy:
            await as_legacy(r1, entity_id, "r")

        with pytest.raises(RuntimeError):
            async with l1.acquire(entity_id, "r", {"q": 10}):
                await during()
                raise RuntimeError("user code failed")
        return await self._raw(r1, entity_id, resource="r")

    async def test_a_doubling_before_the_refund_lowers_the_ceiling(self, two):
        """The #720 review: the in-memory ceiling (100) is stale once the count doubles
        (the real share is 50); `tk + credit <= 100` would pass and leave 99 spendable."""
        l1, _, _ = two
        r1 = l1._repository
        client = await r1._get_client()

        async def double():
            await client.update_item(
                TableName=r1.table_name,
                Key={
                    "PK": {"S": pk_bucket(r1._namespace_id, "dbl", "r", 0)},
                    "SK": {"S": sk_state()},
                },
                UpdateExpression="SET shard_count = :two",
                ExpressionAttributeValues={":two": {"N": "2"}},
            )

        item = await self._bucket_rf_and_shard_moved(l1, "dbl", double, legacy=True)

        assert item[bucket_attr("q", BUCKET_FIELD_TK)]["N"] == "99000"
        assert item[BUCKET_FIELD_VU]["N"] == "0"  # the fast path cannot spend it
        spend = await r1.speculative_consume("dbl", "r", {"q": 60}, shard_id=0)
        assert not spend.success

    T10 = int(datetime(2026, 10, 9, 10, 0, 0, tzinfo=UTC).timestamp() * 1000)

    @staticmethod
    def _windowed(cap_in_window):
        base = Limit.custom("q", capacity=100, refill_amount=1, refill_period_seconds=86400)
        return base.with_schedule((ScheduleEntry(cron="* 0-11 * * *", capacity=cap_in_window),))

    async def test_entity_schedule_scale_change_same_boundary(self, two):
        """A window's capacity tuned 100 -> 50 under the same cron (#730 review): cp,
        gc, shard_count and vu all come out identical, so only the stored schedule
        strings show that the ceiling dropped. Spent 60 against 50 before."""
        l1, l2, now = two
        now[0] = self.T10
        r1, r2 = l1._repository, l2._repository
        await r1.set_limits("e", [self._windowed(100)], resource="r")
        async with l1.acquire("e", "r", {"q": 1}):
            pass  # create

        with pytest.raises(RuntimeError):
            async with l1.acquire("e", "r", {"q": 10}):  # speculative: 99 -> 89
                await r2.set_limits("e", [self._windowed(50)], resource="r")
                async with l2.acquire("e", "r", {"q": 0}):
                    pass  # clamps to 50, re-stamps the same boundary
                raise RuntimeError("body failed")

        item = await self._raw(r1, "e", resource="r")
        assert item[BUCKET_FIELD_VU]["N"] == "0"
        spend = await r2.speculative_consume("e", "r", {"q": 60}, shard_id=0)
        assert not spend.success

    async def test_sharded_compensation_within_ceiling_cost(self, two):
        """On a sharded entity a compensation that fits is one write and leaves `vu`
        alone (#730 review): the pin's count came from `wcu`, which always reads as
        one shard, so every compensation used to fail it and stamp `vu = 0`."""
        l1, _, _ = two
        r1 = l1._repository
        limit = Limit.custom("q", capacity=1000, refill_amount=1, refill_period_seconds=86400)
        await r1.set_limits("s", [limit], resource="r")
        async with l1.acquire("s", "r", {"q": 1}):
            pass
        client = await r1._get_client()
        await client.update_item(
            TableName=r1.table_name,
            Key={
                "PK": {"S": pk_bucket(r1._namespace_id, "s", "r", 0)},
                "SK": {"S": sk_state()},
            },
            # Two shards, and this one within its share (500 of 1000).
            UpdateExpression="SET shard_count = :c, #tk = :tk",
            ExpressionAttributeNames={"#tk": bucket_attr("q", BUCKET_FIELD_TK)},
            ExpressionAttributeValues={":c": {"N": "2"}, ":tk": {"N": "400000"}},
        )
        result = await r1.speculative_consume("s", "r", {"q": 5}, shard_id=0)
        assert result.success

        calls: list[dict] = []
        original = client.update_item

        async def spy(**kwargs):
            calls.append(kwargs)
            return await original(**kwargs)

        client.update_item = spy
        try:
            await l1._compensate_speculative("s", "r", {"q": 5}, 0, result.buckets)
        finally:
            client.update_item = original

        assert len(calls) == 1
        assert "ConditionExpression" in calls[0]
        assert BUCKET_FIELD_VU not in await self._raw(r1, "s", resource="r")

    async def test_refund_after_item_deleted(self, two):
        """The bucket is swept (TTL) or deleted between the debit and the refund
        (#730 review): the refund used to `ADD` onto nothing, creating a stub with
        no parameters that rejected the entity forever."""
        l1, l2, now = two
        now[0] = self.T10
        r1 = l1._repository
        await r1.set_resource_defaults("r", [Limit.per_minute("q", 100)])
        async with l1.acquire("d", "r", {"q": 1}):
            pass
        client = await r1._get_client()
        key = {"PK": {"S": pk_bucket(r1._namespace_id, "d", "r", 0)}, "SK": {"S": sk_state()}}

        with pytest.raises(RuntimeError):
            async with l1.acquire("d", "r", {"q": 10}):
                await client.delete_item(TableName=r1.table_name, Key=key)
                raise RuntimeError("body failed")

        assert "Item" not in await client.get_item(TableName=r1.table_name, Key=key)
        async with l2.acquire("d", "r", {"q": 1}):
            pass  # recreates a normal bucket
        item = await self._raw(r1, "d", resource="r")
        assert balance_milli(r1, item, "q", now[0]) == 99_000
        assert bucket_attr("q", BUCKET_FIELD_CP) in item

    @staticmethod
    async def _update_items(repo):
        """Every `UpdateItem` the client sends from here, and a function to stop."""
        client = await repo._get_client()
        calls: list[dict] = []
        original = client.update_item

        async def spy(**kwargs):
            calls.append(kwargs)
            return await original(**kwargs)

        client.update_item = spy
        return calls, lambda: setattr(client, "update_item", original)

    async def test_cost_rollback_after_create(self, two):
        """A refund of the lease that created the bucket fits: one conditional write
        and `vu` left alone (#730 review). Its pin is the create's own `Put`; before,
        the lease knew nothing after a create and every such refund stamped `vu = 0`.

        On a quota since #821: a dripping limit's refund is an exact return,
        with no ceiling to check (ADR-155).
        """
        l1, _, now = two
        now[0] = self.T10
        r1 = l1._repository
        await r1.set_limits("c", [Limit.quota("q", 1000, cron="0 0 * * *")], resource="r")

        calls, stop = await self._update_items(r1)
        try:
            with pytest.raises(RuntimeError):
                async with l1.acquire("c", "r", {"q": 1}):
                    raise RuntimeError("body failed")
        finally:
            stop()
        # The failed speculative attempt (no bucket yet), then the refund alone.
        refunds = [c for c in calls if "#bc0" in c["ExpressionAttributeNames"]]
        assert len(refunds) == 1
        assert refunds[0]["UpdateExpression"].startswith("ADD")
        assert "#bt0 <= :bm0" in refunds[0]["ConditionExpression"]
        assert (await self._raw(r1, "c", resource="r"))[BUCKET_FIELD_VU]["N"] != "0"

        # The LLM pattern on a first lease: estimate high, give the rest back.
        await r1.set_limits("c2", [Limit.quota("q", 1000, cron="0 0 * * *")], resource="r")
        async with l1.acquire("c2", "r", {"q": 100}) as lease:
            await lease.adjust(q=-80)
        # A quota's `vu` is its next reset edge; only a trim writes 0
        assert (await self._raw(r1, "c2", resource="r"))[BUCKET_FIELD_VU]["N"] != "0"

    async def test_cost_retry_lease_credit_trims(self, two):
        """A lease committed by the consumption-only retry (it lost the `rf` lock)
        pins the retry's `ALL_NEW` image, so a credit that fits is one write and
        leaves `vu` alone (#730 review). Before, it had no pin and stamped `vu = 0`,
        which under contention sent the next wave to the slow path again."""
        l1, _, now = two
        now[0] = self.T10
        r1 = l1._repository
        slow = RateLimiter(repository=r1, speculative_writes=False)
        await r1.set_limits("rt", [Limit.per_minute("q", 10_000_000)], resource="r")
        async with slow.acquire("rt", "r", {"q": 1}):
            pass  # create
        client = await r1._get_client()
        key = {"PK": {"S": pk_bucket(r1._namespace_id, "rt", "r", 0)}, "SK": {"S": sk_state()}}
        original = r1.transact_write
        raced: list[int] = []

        async def racing(items):
            if not raced:  # another writer moves `rf` first: the lock is lost
                raced.append(1)
                await client.update_item(
                    TableName=r1.table_name,
                    Key=key,
                    UpdateExpression="ADD rf :one",
                    ExpressionAttributeValues={":one": {"N": "1"}},
                )
            return await original(items)

        r1.transact_write = racing
        try:
            async with slow.acquire("rt", "r", {"q": 100}) as lease:
                assert lease.entries[0]._image is not None
                calls, stop = await self._update_items(r1)
                await lease.adjust(q=-50)
        finally:
            r1.transact_write = original
        stop()
        assert raced
        assert len(calls) == 1
        assert BUCKET_FIELD_VU not in await self._raw(r1, "rt", resource="r")

    async def _drain(self, limiter, entity_id) -> int:
        """Admit one at a time until rejected; the total admitted."""
        admitted = 0
        while admitted <= 100:
            try:
                async with limiter.acquire(entity_id, "r", {"q": 1}):
                    admitted += 1
            except RateLimitExceeded:
                break
        return admitted

    async def test_quota_refund_across_reset_spent_first(self, two):
        """A refund of yesterday's debit lands after another process reset the quota
        and spent from it (#730 review): today's allowance took the refund too, 15
        admitted against a daily quota of 10. The credit is now dropped."""
        l1, l2, now = two
        now[0] = self.T0 + 59_000  # 23:59:59
        r1 = l1._repository
        await r1.set_limits("e", [Limit.quota("q", 10, cron="0 0 * * *")], resource="r")
        async with l1.acquire("e", "r", {"q": 1}):
            pass  # create: 9 left
        async with l1.acquire("e", "r", {"q": 4}):
            pass  # 5 left yesterday

        today = 0
        with pytest.raises(RuntimeError):
            async with l1.acquire("e", "r", {"q": 5}):  # 0 left
                now[0] = self.MIDNIGHT + 1000
                async with l2.acquire("e", "r", {"q": 6}):  # resets to 10, spends 6
                    today += 6
                raise RuntimeError("body failed")

        today += await self._drain(l2, "e")
        assert today == 10

    async def test_session_window_refund_across_roll(self, two):
        """The same across a session window: debit in window 1, another process opens
        window 2 and spends, then the refund lands. Dropped: window 2 admits 10."""
        l1, l2, now = two
        now[0] = self.T10
        r1 = l1._repository
        await r1.set_limits(
            "w", [Limit.quota("q", 10, reset_after=timedelta(hours=1))], resource="r"
        )
        async with l1.acquire("w", "r", {"q": 5}):
            pass

        second = 0
        with pytest.raises(RuntimeError):
            async with l1.acquire("w", "r", {"q": 5}):  # 0 left in window 1
                now[0] = self.T10 + 3_601_000
                async with l2.acquire("w", "r", {"q": 6}):  # opens window 2
                    second += 6
                raise RuntimeError("body failed")

        second += await self._drain(l2, "w")
        assert second == 10

    async def test_a_quota_refund_within_its_period_lands(self, two):
        """The guard costs nothing when the period has not moved: one write."""
        l1, _, now = two
        now[0] = self.T10
        r1 = l1._repository
        await r1.set_limits("p", [Limit.quota("q", 10, cron="0 0 * * *")], resource="r")
        async with l1.acquire("p", "r", {"q": 1}):
            pass
        calls, stop = await self._update_items(r1)
        try:
            with pytest.raises(RuntimeError):
                async with l1.acquire("p", "r", {"q": 5}):
                    raise RuntimeError("body failed")
        finally:
            stop()
        refunds = [c for c in calls if "#bc0" in c["ExpressionAttributeNames"]]
        assert len(refunds) == 1
        assert "#bqrf < :bq0" in refunds[0]["ConditionExpression"]
        item = await self._raw(r1, "p", resource="r")
        assert item[bucket_attr("q", BUCKET_FIELD_TK)]["N"] == "9000"

    async def test_a_dropped_quota_credit_keeps_the_rate_credit(self, two):
        """Only the quota's credit is dropped; a rate limit on the same item is
        refunded as before (#721)."""
        l1, l2, now = two
        now[0] = self.T0 + 59_000
        r1 = l1._repository
        rate = Limit.custom("rpm", capacity=100, refill_amount=1, refill_period_seconds=86400)
        quota = Limit.quota("q", 10, cron="0 0 * * *")
        await r1.set_limits("m", [quota, rate], resource="r")
        async with l1.acquire("m", "r", {"q": 1, "rpm": 1}):
            pass
        with pytest.raises(RuntimeError):
            async with l1.acquire("m", "r", {"q": 5, "rpm": 5}):
                now[0] = self.MIDNIGHT + 1000
                async with l2.acquire("m", "r", {"q": 0, "rpm": 0}):
                    pass  # applies the reset
                raise RuntimeError("body failed")
        item = await self._raw(r1, "m", resource="r")
        assert item[bucket_attr("q", BUCKET_FIELD_TK)]["N"] == "10000"  # not 15
        assert balance_milli(r1, item, "rpm", now[0]) >= 99_000  # refunded

    async def _lose_the_rf_lock(self, repo, entity_id, *, image=True):
        """Make the next commit lose its `rf` lock once, so it takes the retry.

        ``image=False`` also hides the retry's `ALL_NEW`, as a backend whose
        `transact_write` returns ``None`` would. Returns a function to undo.
        """
        client = await repo._get_client()
        key = {
            "PK": {"S": pk_bucket(repo._namespace_id, entity_id, "r", 0)},
            "SK": {"S": sk_state()},
        }
        original = repo.transact_write
        raced: list[int] = []

        async def racing(items):
            if not raced:
                raced.append(1)
                await client.update_item(
                    TableName=repo.table_name,
                    Key=key,
                    UpdateExpression="ADD rf :one",
                    ExpressionAttributeValues={":one": {"N": "1"}},
                )
            attrs = await original(items)
            return attrs if image else None

        repo.transact_write = racing
        return lambda: setattr(repo, "transact_write", original)

    async def test_cascade_retry_quota_credit(self, two):
        """A cascade's consumption-only retry writes child and parent in one
        transaction, which returns no image (#730 third review). Its quota credits
        used to be dropped as having no known period: refunds lost in their own
        period (child 94, parent 94). The read's period now stands."""
        l1, _, now = two
        now[0] = self.T10
        r1 = l1._repository
        slow = RateLimiter(repository=r1, speculative_writes=False)
        await r1.create_entity("p")
        await r1.create_entity("c", parent_id="p", cascade=True)
        quota = [Limit.quota("q", 100, cron="0 0 * * *")]
        await r1.set_limits("p", quota, resource="r")
        await r1.set_limits("c", quota, resource="r")
        async with slow.acquire("c", "r", {"q": 1}):
            pass  # 99 each

        undo = await self._lose_the_rf_lock(r1, "c")
        try:
            with pytest.raises(RuntimeError):
                async with slow.acquire("c", "r", {"q": 5}) as lease:
                    assert {e.entity_id for e in lease.entries} == {"c", "p"}
                    raise RuntimeError("body failed")
        finally:
            undo()

        for entity_id in ("c", "p"):
            item = await self._raw(r1, entity_id, resource="r")
            assert item[bucket_attr("q", BUCKET_FIELD_TK)]["N"] == "99000"

    async def test_retry_with_no_image_keeps_the_reads_period(self, two):
        """A backend whose `transact_write` returns no image after the retry: the
        quota credit is guarded on the read's period and lands in it."""
        l1, _, now = two
        now[0] = self.T10
        r1 = l1._repository
        slow = RateLimiter(repository=r1, speculative_writes=False)
        await r1.set_limits("n", [Limit.quota("q", 100, cron="0 0 * * *")], resource="r")
        async with slow.acquire("n", "r", {"q": 1}):
            pass

        undo = await self._lose_the_rf_lock(r1, "n", image=False)
        try:
            with pytest.raises(RuntimeError):
                async with slow.acquire("n", "r", {"q": 5}):
                    raise RuntimeError("body failed")
        finally:
            undo()

        item = await self._raw(r1, "n", resource="r")
        assert item[bucket_attr("q", BUCKET_FIELD_TK)]["N"] == "99000"

    async def test_two_quotas_one_reset_drops_the_other(self, two):
        """A daily and a monthly quota on one item; a reset of the daily one races
        the refund (#730 third review). Only the daily credit belongs to a period
        that ended: the monthly one is in its own period and must land (98), where
        dropping every quota credit on the item left it at 97."""
        l1, l2, now = two
        now[0] = self.T0 + 59_000
        r1 = l1._repository
        quotas = [Limit.quota("d", 10, cron="0 0 * * *"), Limit.quota("m", 100, cron="0 0 1 * *")]
        await r1.set_limits("mm", quotas, resource="r")
        async with l1.acquire("mm", "r", {"d": 1, "m": 1}):
            pass  # d 9, m 99
        with pytest.raises(RuntimeError):
            async with l1.acquire("mm", "r", {"d": 1, "m": 1}):
                now[0] = self.MIDNIGHT + 1000
                async with l2.acquire("mm", "r", {"d": 1, "m": 1}):
                    pass  # resets d to 10 and spends 1; m goes on: 97
                raise RuntimeError("body failed")

        item = await self._raw(r1, "mm", resource="r")
        assert item[bucket_attr("d", BUCKET_FIELD_TK)]["N"] == "9000"  # day 1's: dropped
        assert item[bucket_attr("m", BUCKET_FIELD_TK)]["N"] == "98000"  # refunded

    async def test_cron_change_moves_reset_before_guard_edge(self, two):
        """The calendar guard's edge comes from the cron the lease held (#730 fourth
        review). An entity-level change moves the reset from 06:00 to 00:00 under an
        open lease; another client resets at 00:00:01 and spends 6; `rf < 06:00`
        still held, so the old period's refund landed in the new one: 15 against 10.
        The guard now also pins the reset-schedule strings, and the credit drops."""
        l1, l2, now = two
        now[0] = self.T0 + 59_000
        r1, r2 = l1._repository, l2._repository
        await r1.set_limits("cc", [Limit.quota("q", 10, cron="0 6 * * *")], resource="r")
        async with l1.acquire("cc", "r", {"q": 1}):
            pass  # 9

        today = 0
        with pytest.raises(RuntimeError):
            async with l1.acquire("cc", "r", {"q": 5}):  # 4, in the old period
                await r2.set_limits("cc", [Limit.quota("q", 10, cron="0 0 * * *")], resource="r")
                now[0] = self.MIDNIGHT + 1000
                async with l2.acquire("cc", "r", {"q": 6}):  # resets under the new cron
                    today += 6
                raise RuntimeError("body failed")

        today += await self._drain(l2, "cc")
        assert today == 10

    async def test_a_lowered_limit_clamped_before_the_refund(self, two):
        """The limit drops to 50 and another process's slow pass clamps to it (moving
        `rf`) before the refund: the in-memory ceiling is still 100.

        On a quota since #821: the clamping pass converts a legacy item, and a
        fill instant's return is capped for free (ADR-155).
        """
        l1, l2, _ = two
        r1 = l1._repository

        async def lower_and_clamp():
            await r1.set_limits("low", [Limit.quota("q", 50, cron="0 0 * * *")], resource="r")
            async with l2.acquire("low", "r", {"q": 0}):
                pass  # the slow pass: clamps to 50, clears `vu`, moves `rf`

        item = await self._bucket_rf_and_shard_moved(
            l1, "low", lower_and_clamp, Limit.quota("q", 100, cron="0 0 * * *")
        )

        assert item[bucket_attr("q", BUCKET_FIELD_TK)]["N"] == "60000"  # 50 + 10
        assert item[BUCKET_FIELD_VU]["N"] == "0"
        spend = await r1.speculative_consume("low", "r", {"q": 55}, shard_id=0)
        assert not spend.success

    async def test_a_speculative_compensation_trims_itself(self, two):
        """A fast-path refund is the same self-trimming credit, from its debit's image."""
        l1, _, now = two
        r1 = l1._repository
        async with l1.acquire("solo", "budget", {"q": 2}):
            pass
        result = await r1.speculative_consume("solo", "budget", {"q": 5}, shard_id=0)
        await r1._get_client()
        tk = bucket_attr("q", BUCKET_FIELD_TK)
        client = await r1._get_client()
        await client.update_item(  # a refill to capacity lands meanwhile
            TableName=r1.table_name,
            Key={
                "PK": {"S": pk_bucket(r1._namespace_id, "solo", "budget", 0)},
                "SK": {"S": sk_state()},
            },
            UpdateExpression="SET #tk = :full",
            ExpressionAttributeNames={"#tk": tk},
            ExpressionAttributeValues={":full": {"N": "10000"}},
        )

        await l1._compensate_speculative("solo", "budget", {"q": 5}, 0, result.buckets)

        item = await self._raw(r1, "solo")
        assert item[tk]["N"] == "15000"
        assert item[BUCKET_FIELD_VU]["N"] == "0"


class TestMiddleEntityKeepsCascading:
    """#684: a parent bucket a child created must still cascade on the parent's own acquires.

    Bucket items denormalise ``cascade`` / ``parent_id`` so the fast path can decide
    without reading META. A child's slow path that created its parent's bucket used
    to stamp it ``cascade=False`` with no ``parent_id``, so the middle entity's own
    acquires silently stopped debiting the grandparent — over-admission there.
    """

    RPM = Limit.per_minute("rpm", 100)

    async def _chain(self, limiter) -> None:
        repo = limiter._repository
        await repo.set_resource_defaults("gpt-4", [self.RPM])
        await repo.create_entity("org")
        await repo.create_entity("team", parent_id="org", cascade=True)
        await repo.create_entity("user", parent_id="team", cascade=True)
        async with limiter.acquire("user", "gpt-4", consume={"rpm": 1}):
            pass  # creates the user's and the team's buckets

    @staticmethod
    async def _raw(repo, entity_id, resource="gpt-4", shard=0):
        client = await repo._get_client()
        response = await client.get_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": pk_bucket(repo._namespace_id, entity_id, resource, shard)},
                "SK": {"S": sk_state()},
            },
        )
        return response.get("Item")

    async def _org_consumed(self, repo) -> int:
        item = await self._raw(repo, "org")
        return 0 if item is None else int(item[bucket_attr("rpm", "tc")]["N"]) // 1000

    async def test_the_child_stamps_the_parent_bucket_with_the_parents_own_cascade(self, limiter):
        await self._chain(limiter)
        team = await self._raw(limiter._repository, "team")
        assert team["cascade"] == {"BOOL": True}
        assert team["parent_id"] == {"S": "org"}

    async def test_the_middle_entitys_own_acquire_reaches_its_parent(self, limiter):
        repo = limiter._repository
        await self._chain(limiter)
        repo._entity_cache.clear()  # a fresh process: decide from the item

        async with limiter.acquire("team", "gpt-4", consume={"rpm": 5}):
            pass

        assert await self._org_consumed(repo) == 5

    async def test_a_slow_pass_repairs_a_bucket_an_older_version_mis_stamped(self, limiter):
        repo = limiter._repository
        await self._chain(limiter)
        client = await repo._get_client()
        await client.update_item(  # what v0.15 left behind
            TableName=repo.table_name,
            Key={
                "PK": {"S": pk_bucket(repo._namespace_id, "team", "gpt-4", 0)},
                "SK": {"S": sk_state()},
            },
            UpdateExpression="SET #c = :f REMOVE parent_id",
            ExpressionAttributeNames={"#c": "cascade"},
            ExpressionAttributeValues={":f": {"BOOL": False}},
        )

        slow = RateLimiter(repository=repo, speculative_writes=False)
        async with slow.acquire("team", "gpt-4", consume={"rpm": 1}):
            pass

        team = await self._raw(repo, "team")
        assert team["cascade"] == {"BOOL": True}
        assert team["parent_id"] == {"S": "org"}

    async def test_a_childs_cold_cascade_never_reaches_the_grandparent(self, limiter):
        """The child's lease covers child + parent only; the grandparent is the parent's own
        acquire's business. The sequential parent write used to cascade by itself when the
        parent's cache entry said so, debiting the grandparent with no lease entry: never
        reconciled, never refunded.
        """
        repo = limiter._repository
        await self._chain(limiter)
        async with limiter.acquire("team", "gpt-4", consume={"rpm": 1}):
            pass  # the team's own acquire: org's bucket exists, team cached as cascading
        org_before = await self._org_consumed(repo)

        repo._entity_cache.pop((repo._namespace_id, "user"), None)  # the child is cold
        async with limiter.acquire("user", "gpt-4", consume={"rpm": 3}) as lease:
            assert {e.entity_id for e in lease.entries} == {"user", "team"}

        assert await self._org_consumed(repo) == org_before


class TestAdjustmentCommitFailure:
    """#682: an adjustment commit that fails never refunds the initial consumption.

    The adjustment commit runs after the caller's code finished, so the work happened.
    ``write_each`` writes one item at a time; when a later item failed, the context
    manager used to call ``_rollback()``, which refunded the initial consumption on
    every item — including one whose adjustment had already landed, crediting it twice.
    """

    RPM = Limit.per_minute("rpm", 100)

    async def _cascade(self, limiter) -> None:
        repo = limiter._repository
        await repo.set_resource_defaults("gpt-4", [self.RPM])
        await repo.create_entity("org")
        await repo.create_entity("user", parent_id="org", cascade=True)

    @staticmethod
    async def _consumed(repo, entity_id: str) -> int:
        client = await repo._get_client()
        response = await client.get_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": pk_bucket(repo._namespace_id, entity_id, "gpt-4", 0)},
                "SK": {"S": sk_state()},
            },
        )
        return int(response["Item"][bucket_attr("rpm", "tc")]["N"]) // 1000

    @staticmethod
    def _fail_writes_to(repo, *entity_ids: str) -> None:
        """Make the next independent write to these entities' buckets raise, once.

        Later writes land, so a refund the fix must not make would be visible.
        A fill instant's positive adjustment is its own debit write (#820), so
        that is intercepted beside ``write_each``.
        """
        failing = {pk_bucket(repo._namespace_id, e, "gpt-4", 0) for e in entity_ids}
        real_write_each = repo.write_each
        real_debit = repo.debit_fill_instants

        async def write_each(items):
            results = []
            for item in items:
                if item["Update"]["Key"]["PK"]["S"] in failing:
                    failing.clear()
                    raise RuntimeError("throttled")
                results.extend(await real_write_each([item]))
            return results

        async def debit_fill_instants(entity_id, resource, shard_id, debits, **kwargs):
            if pk_bucket(repo._namespace_id, entity_id, resource, shard_id) in failing:
                failing.clear()
                raise RuntimeError("throttled")
            return await real_debit(entity_id, resource, shard_id, debits, **kwargs)

        repo.write_each = write_each
        repo.debit_fill_instants = debit_fill_instants

    async def test_a_failed_parent_adjustment_leaves_the_child_credited_once(self, limiter):
        repo = limiter._repository
        await self._cascade(limiter)

        with pytest.raises(RuntimeError, match="throttled"):
            async with limiter.acquire("user", "gpt-4", consume={"rpm": 10}) as lease:
                await lease.adjust(rpm=5)
                self._fail_writes_to(repo, "org")

        assert await self._consumed(repo, "user") == 15  # initial + adjustment, once
        assert await self._consumed(repo, "org") == 10  # initial stands, adjustment lost

    async def test_a_failed_child_adjustment_refunds_nothing(self, limiter):
        repo = limiter._repository
        await self._cascade(limiter)

        with pytest.raises(RuntimeError, match="throttled"):
            async with limiter.acquire("user", "gpt-4", consume={"rpm": 10}) as lease:
                await lease.adjust(rpm=5)
                self._fail_writes_to(repo, "user")

        # The adjustments are independent writes, issued together (ADR-148 D7):
        # the child's fails and keeps its initial consumption, unrefunded; the
        # parent's lands.
        assert await self._consumed(repo, "user") == 10
        assert await self._consumed(repo, "org") == 15


class TestADebitWhoseBucketIsGone:
    """A positive adjustment whose bucket or limit is gone is skipped (#839).

    A dripping limit's positive adjustment is ADR-155's debit pair, never
    dropped while the item holds the limit. Once the item is gone (deleted,
    TTL-swept) or no longer holds the limit, there is no debt to keep: a
    recreated bucket starts from its own state. The exit raised
    ``RateLimiterUnavailable`` for work that had finished; v0.17.0 skipped the
    adjustment with a debug log (#721), and so does this.
    """

    ENTITY = "key-839-secret"  # an API key, routinely: never logged
    RESOURCE = "gpt-4"
    RPM = Limit.per_minute("rpm", 100)
    TPM = Limit.per_minute("tpm", 10_000)

    def _key(self, repo) -> dict:
        return {
            "PK": {"S": pk_bucket(repo._namespace_id, self.ENTITY, self.RESOURCE, 0)},
            "SK": {"S": sk_state()},
        }

    async def _item(self, repo) -> dict | None:
        client = await repo._get_client()
        response = await client.get_item(
            TableName=repo.table_name, Key=self._key(repo), ConsistentRead=True
        )
        return response.get("Item")

    async def _delete(self, repo) -> None:
        client = await repo._get_client()
        await client.delete_item(TableName=repo.table_name, Key=self._key(repo))

    def _assert_skip_logged(self, caplog) -> None:
        import logging

        records = [r for r in caplog.records if r.name.startswith("zae_limiter")]
        assert any(
            r.levelno == logging.DEBUG
            and "skipped" in r.getMessage()
            and f"resource={self.RESOURCE}" in r.getMessage()
            and "shard=0" in r.getMessage()
            for r in records
        )
        assert not [r.getMessage() for r in records if self.ENTITY in r.getMessage()]

    async def test_an_adjustment_on_a_deleted_bucket_is_skipped(self, limiter, caplog):
        import logging

        repo = limiter._repository
        await repo.set_limits(self.ENTITY, [self.RPM], resource=self.RESOURCE)
        caplog.set_level(logging.DEBUG, logger="zae_limiter")

        async with limiter.acquire(self.ENTITY, self.RESOURCE, consume={"rpm": 1}) as lease:
            await self._delete(repo)
            await lease.adjust(rpm=5)

        assert await self._item(repo) is None  # no stub created
        self._assert_skip_logged(caplog)

    async def test_an_adjustment_whose_limit_was_removed_is_skipped(self, limiter, caplog):
        import logging

        repo = limiter._repository
        await limiter.set_resource_defaults(self.RESOURCE, [self.TPM])
        await limiter.set_limits(self.ENTITY, [self.RPM, self.TPM], resource=self.RESOURCE)
        caplog.set_level(logging.DEBUG, logger="zae_limiter")

        async with limiter.acquire(self.ENTITY, self.RESOURCE, consume={"rpm": 1}) as lease:
            # Back on the resource defaults, which lack `rpm`: the param sync
            # REMOVEs it from every shard (#327).
            await limiter.delete_limits(self.ENTITY, resource=self.RESOURCE)
            await lease.adjust(rpm=5)

        item = await self._item(repo)
        assert item is not None
        assert bucket_attr("rpm", BUCKET_FIELD_FI) not in item
        assert bucket_attr("rpm", BUCKET_FIELD_TK) not in item
        self._assert_skip_logged(caplog)

    async def test_the_limits_still_held_are_debited(self, limiter):
        repo = limiter._repository
        await limiter.set_resource_defaults(self.RESOURCE, [self.RPM, self.TPM])

        async with limiter.acquire(
            self.ENTITY, self.RESOURCE, consume={"rpm": 1, "tpm": 1}
        ) as lease:
            # The defaults' fan-out REMOVEs `rpm` from every bucket (#823).
            await limiter.set_resource_defaults(self.RESOURCE, [self.TPM])
            before = await self._item(repo)
            await lease.adjust(rpm=5, tpm=7)

        after = await self._item(repo)
        tc = bucket_attr("tpm", "tc")
        assert int(after[tc]["N"]) - int(before[tc]["N"]) == 7_000
        assert bucket_attr("rpm", BUCKET_FIELD_FI) not in after

    async def test_a_bucket_deleted_under_the_last_write_is_skipped(self, limiter):
        """The 16th write's failure image decides too: gone, not "kept changing"."""
        repo = limiter._repository
        await limiter.set_limits(self.ENTITY, [self.RPM], resource=self.RESOURCE)
        real = repo._update_item_retrying_conflict
        sent = 0

        async def overtaken_then_deleted(client, **request):
            nonlocal sent
            sent += 1
            if sent < 16:  # every write but the last loses its pin on `xi`
                await client.update_item(
                    TableName=repo.table_name,
                    Key=self._key(repo),
                    UpdateExpression="ADD xi :one",
                    ExpressionAttributeValues={":one": {"N": "1"}},
                )
            else:
                await client.delete_item(TableName=repo.table_name, Key=self._key(repo))
            return await real(client, **request)

        async with limiter.acquire(self.ENTITY, self.RESOURCE, consume={"rpm": 1}) as lease:
            await lease.adjust(rpm=5)
            repo._update_item_retrying_conflict = overtaken_then_deleted

        assert sent == 16
        assert await self._item(repo) is None

    async def test_a_cached_image_that_lacks_the_limit_is_read_again(self, limiter):
        """Only the item says a debit is gone, never this process's cached image."""
        repo = limiter._repository
        await repo.set_limits(self.ENTITY, [self.RPM, self.TPM], resource=self.RESOURCE)
        async with limiter.acquire(self.ENTITY, self.RESOURCE, consume={"rpm": 1}):
            pass
        item = await self._item(repo)
        stale = {k: v for k, v in item.items() if not k.startswith("b_rpm_")}
        repo._fill_images.store((repo._namespace_id, self.ENTITY, self.RESOURCE, 0), stale)

        landed = await repo.debit_fill_instants(self.ENTITY, self.RESOURCE, 0, {"rpm": 5_000})

        assert landed is not None
        tc = bucket_attr("rpm", "tc")
        assert int((await self._item(repo))[tc]["N"]) - int(item[tc]["N"]) == 5_000

    async def test_a_debit_given_attempts_on_a_deleted_bucket_returns_none(self, limiter):
        repo = limiter._repository
        await repo.set_limits(self.ENTITY, [self.RPM], resource=self.RESOURCE)
        async with limiter.acquire(self.ENTITY, self.RESOURCE, consume={"rpm": 1}):
            pass
        item = await self._item(repo)
        await self._delete(repo)

        landed = await repo.debit_fill_instants(
            self.ENTITY, self.RESOURCE, 0, {"rpm": 5_000}, item=item, attempts=4
        )

        assert landed is None
        assert await self._item(repo) is None


class TestBypass:
    """Bypass admits, debits nothing and keeps counting (#311); sync twin generated."""

    async def test_bypass_admits_without_debiting(self, limiter):
        repo = limiter._repository
        await limiter.set_resource_defaults("llm", [Limit.per_minute("rpm", 1)])
        await repo.bypass_resource("llm")
        for _ in range(4):  # create, refund-and-learn, then bypass-shaped
            async with limiter.acquire("user-1", "llm", {"rpm": 1}) as lease:
                assert lease.bypassed
        (bucket,) = [b for b in await repo.get_buckets("user-1", "llm") if b.limit_name == "rpm"]
        assert bucket.tokens_milli == 1000
        assert bucket.total_consumed_milli == 4000
        await repo.clear_resource_disabled("llm")
        async with limiter.acquire("user-1", "llm", {"rpm": 1}) as lease:
            assert not lease.bypassed
        with pytest.raises(RateLimitExceeded):
            async with limiter.acquire("user-1", "llm", {"rpm": 1}):
                pass


class TestSoftLimits:
    """Soft limits are metered, never enforced (#467, ADR-151); sync twin generated."""

    async def test_soft_limit_admits_into_debt_on_both_paths(self, limiter):
        await limiter.set_resource_defaults(
            "llm",
            [Limit.per_minute("rpm", 100), Limit.per_minute("tpm", 1000, soft=True)],
        )
        # Slow path (create), then the warm fast path.
        for _ in range(2):
            async with limiter.acquire("user-1", "llm", {"rpm": 1, "tpm": 800}) as lease:
                pass
        assert lease.overdrawn == ["tpm"]
        (status,) = [
            s
            for s in (await limiter.check_availability("user-1", "llm")).statuses
            if s.limit_name == "tpm"
        ]
        assert status.soft and status.overdrawn

    async def test_hard_limit_still_rejects_beside_a_soft_one(self, limiter):
        await limiter.set_resource_defaults(
            "llm",
            [Limit.per_minute("rpm", 1), Limit.per_minute("tpm", 10, soft=True)],
        )
        async with limiter.acquire("user-1", "llm", {"rpm": 1, "tpm": 50}):
            pass
        with pytest.raises(RateLimitExceeded) as exc_info:
            async with limiter.acquire("user-1", "llm", {"rpm": 1, "tpm": 50}):
                pass
        assert [s.limit_name for s in exc_info.value.violations] == ["rpm"]
        assert [s.limit_name for s in exc_info.value.passed] == ["tpm"]

    async def test_a_soft_limit_in_debt_sets_no_wait(self, limiter):
        """#467 AC7: the wait comes from the hard limit alone, never from a
        soft limit's debt (here ~1000 tokens behind at 10/day)."""
        await limiter.set_resource_defaults(
            "llm",
            [Limit.per_minute("rpm", 1), Limit.per_day("tpd", 10, soft=True)],
        )
        async with limiter.acquire("user-1", "llm", {"rpm": 1, "tpd": 1_000}):
            pass
        with pytest.raises(RateLimitExceeded) as exc_info:
            async with limiter.acquire("user-1", "llm", {"rpm": 1, "tpd": 1}):
                pass
        assert exc_info.value.retry_after_seconds <= 61

    async def test_a_cascade_parent_soft_limit_never_rejects(self, limiter):
        """#467 AC3, cascade: the parent's own soft limit goes into debt on the
        cold and warm paths; each entity resolves its own limits, so the same
        limit hard on the parent still rejects."""
        await limiter.create_entity(entity_id="org")
        await limiter.create_entity(entity_id="u", parent_id="org", cascade=True)
        await limiter.set_limits("u", [Limit.per_minute("tpm", 10_000)], resource="llm")
        await limiter.set_limits("org", [Limit.per_minute("tpm", 10, soft=True)], resource="llm")
        for _ in range(3):  # cold, then warm (parallel cascade)
            async with limiter.acquire("u", "llm", {"tpm": 8}):
                pass
        parent = await limiter.check_availability("org", "llm")
        assert parent.available["tpm"] < 0

        await limiter.set_limits("org", [Limit.per_minute("tpm", 10)], resource="llm")
        with pytest.raises(RateLimitExceeded) as exc_info:
            async with limiter.acquire("u", "llm", {"tpm": 8}):
                pass
        assert [s.entity_id for s in exc_info.value.violations] == ["org"]


def _transaction_conflict() -> ClientError:
    """What botocore raises when a single-item write meets an in-flight
    transaction on the same item (#724). moto never raises it."""
    return ClientError(
        {
            "Error": {
                "Code": "TransactionConflictException",
                "Message": "Transaction is ongoing for the item",
            }
        },
        "UpdateItem",
    )


class TestTransactionConflictIsContention:
    """A fast-path write that meets an in-flight transaction is contention (#724).

    ``TransactionConflictException`` on the speculative ``UpdateItem`` used to
    reach ``acquire()``'s generic handler: a degraded lease (no limiting) under
    ALLOW, ``RateLimiterUnavailable`` under BLOCK. Every test here asserts the
    request is admitted or rejected exactly as it would be without the
    conflict, and that no lease is degraded.
    """

    LIMITS = [Limit.per_minute("rpm", 10)]

    async def _inject(
        self,
        repo,
        entity_id: str,
        times: int,
        *,
        speculative_only: bool = True,
        refunds_only: bool = False,
    ):
        """Make the next ``times`` writes to ``entity_id``'s bucket conflict.

        ``speculative_only`` limits it to the fast path's conditional
        ``UpdateItem``: today's write (the only one carrying ``:thresh_wcu``)
        or, on an item storing fill instants, the admission write debiting
        one, which carries its stamp ``:zs{i}`` (#819) and the fast path's
        guards (``:vu_now``) — the first fast request after this process's own
        slow pass is one, since the pass keeps the image it wrote (#821);
        ``refunds_only`` to every other ``UpdateItem`` (refunds, commits) except
        a debit of a fill instant.
        """
        client = await repo._get_client()
        original = client.update_item
        state = {"left": times, "hits": 0}

        async def conflicted(**kwargs):
            pk = kwargs.get("Key", {}).get("PK", {}).get("S", "")
            values = kwargs.get("ExpressionAttributeValues", {})
            debit = any(token.startswith(":zs") and token[3:].isdigit() for token in values)
            speculative = ":thresh_wcu" in values or (debit and ":vu_now" in values)
            if refunds_only:
                targeted = not speculative and not debit
            else:
                targeted = speculative or not speculative_only
            if f"/BUCKET#{entity_id}#" in pk and targeted and state["left"] > 0:
                state["left"] -= 1
                state["hits"] += 1
                raise _transaction_conflict()
            return await original(**kwargs)

        client.update_item = conflicted
        return state

    def _allow(self, limiter, monkeypatch) -> None:
        monkeypatch.setattr(
            limiter._repository, "resolve_on_unavailable", AsyncMock(return_value="allow")
        )

    async def _acquire(self, limiter, entity_id: str, rpm: int = 1):
        async with limiter.acquire(
            entity_id, "gpt-4", limits=self.LIMITS, consume={"rpm": rpm}
        ) as lease:
            assert not lease.degraded
            assert lease.entries

    async def _available(self, limiter, entity_id: str) -> int:
        result = await limiter.available(entity_id, "gpt-4", limits=self.LIMITS)
        return result["rpm"]

    async def _cascade(self, limiter) -> None:
        await limiter.create_entity("org")
        await limiter.create_entity("user", parent_id="org", cascade=True)
        freeze_clock(limiter._repository)
        # Creates both buckets and warms the entity cache for the parallel path.
        await self._acquire(limiter, "user")

    # -- child, fast path ---------------------------------------------------

    async def test_one_conflict_is_retried_on_the_fast_path(self, limiter):
        freeze_clock(limiter._repository)
        await self._acquire(limiter, "solo")
        state = await self._inject(limiter._repository, "solo", 1)

        await self._acquire(limiter, "solo")

        assert state["hits"] == 1
        assert await self._available(limiter, "solo") == 8

    @pytest.mark.parametrize("allow", [False, True])
    async def test_a_persistent_conflict_falls_to_the_slow_path(self, limiter, monkeypatch, allow):
        if allow:
            self._allow(limiter, monkeypatch)
        freeze_clock(limiter._repository)
        await self._acquire(limiter, "solo")
        state = await self._inject(limiter._repository, "solo", 1000)

        await self._acquire(limiter, "solo")

        assert state["hits"] == 4  # the first write and three retries
        assert await self._available(limiter, "solo") == 8

    @pytest.mark.parametrize("allow", [False, True])
    async def test_a_conflicted_exhausted_bucket_is_still_rejected(
        self, limiter, monkeypatch, allow
    ):
        if allow:
            self._allow(limiter, monkeypatch)
        freeze_clock(limiter._repository)
        await self._acquire(limiter, "solo", rpm=10)
        await self._inject(limiter._repository, "solo", 1000)

        for _ in range(5):
            with pytest.raises(RateLimitExceeded):
                await self._acquire(limiter, "solo")

        assert await self._available(limiter, "solo") == 0

    # -- cascade parent, parallel path (#318) --------------------------------

    @pytest.mark.parametrize("allow", [False, True])
    async def test_a_conflicted_parent_falls_to_the_slow_path(self, limiter, monkeypatch, allow):
        if allow:
            self._allow(limiter, monkeypatch)
        await self._cascade(limiter)
        state = await self._inject(limiter._repository, "org", 1000)

        await self._acquire(limiter, "user")

        assert state["hits"] == 4
        # Child debited once (its fast-path debit refunded, the slow path's
        # landed), parent debited once by the slow path.
        assert await self._available(limiter, "user") == 8
        assert await self._available(limiter, "org") == 8

    @pytest.mark.parametrize("allow", [False, True])
    async def test_a_conflicted_exhausted_parent_rejects_and_refunds_the_child(
        self, limiter, monkeypatch, allow
    ):
        if allow:
            self._allow(limiter, monkeypatch)
        await self._cascade(limiter)
        await self._acquire(limiter, "org", rpm=9)  # parent now at 0
        await self._inject(limiter._repository, "org", 1000)

        for _ in range(3):
            with pytest.raises(RateLimitExceeded):
                await self._acquire(limiter, "user")

        assert await self._available(limiter, "user") == 9  # every debit refunded
        assert await self._available(limiter, "org") == 0

    async def test_a_conflicted_child_refunds_the_parallel_parent(self, limiter):
        await self._cascade(limiter)
        state = await self._inject(limiter._repository, "user", 1000)

        await self._acquire(limiter, "user")

        assert state["hits"] == 4
        assert await self._available(limiter, "user") == 8
        assert await self._available(limiter, "org") == 8

    # -- cascade parent, sequential path (cold cache) ------------------------

    @pytest.mark.parametrize("allow", [False, True])
    async def test_a_conflicted_parent_on_the_sequential_path(self, limiter, monkeypatch, allow):
        if allow:
            self._allow(limiter, monkeypatch)
        await self._cascade(limiter)
        repo = limiter._repository
        repo._entity_cache.clear()
        repo._cascade_cache.clear()
        state = await self._inject(repo, "org", 1000)

        await self._acquire(limiter, "user")

        assert state["hits"] == 4
        assert await self._available(limiter, "user") == 8
        assert await self._available(limiter, "org") == 8

    async def test_a_conflicted_exhausted_parent_on_the_sequential_path(self, limiter):
        await self._cascade(limiter)
        await self._acquire(limiter, "org", rpm=9)
        repo = limiter._repository
        repo._entity_cache.clear()
        repo._cascade_cache.clear()
        await self._inject(repo, "org", 1000)

        with pytest.raises(RateLimitExceeded):
            await self._acquire(limiter, "user")

        assert await self._available(limiter, "user") == 9
        assert await self._available(limiter, "org") == 0

    # -- other single-item writes on the acquire path ------------------------

    async def test_a_conflicted_compensation_is_retried(self, limiter):
        """The refund of a child debit must land even under contention."""
        await self._cascade(limiter)
        await self._acquire(limiter, "org", rpm=9)
        repo = limiter._repository
        await self._inject(repo, "org", 1000)
        # The first write to the child that is not a fast-path debit (the
        # refund) conflicts once.
        client = await repo._get_client()
        inner = client.update_item
        refunds = {"left": 1, "hits": 0}

        async def conflicted_refund(**kwargs):
            pk = kwargs.get("Key", {}).get("PK", {}).get("S", "")
            values = kwargs.get("ExpressionAttributeValues", {})
            if "/BUCKET#user#" in pk and ":thresh_wcu" not in values and refunds["left"] > 0:
                refunds["left"] -= 1
                refunds["hits"] += 1
                raise _transaction_conflict()
            return await inner(**kwargs)

        client.update_item = conflicted_refund

        with pytest.raises(RateLimitExceeded):
            await self._acquire(limiter, "user")

        assert refunds["hits"] == 1
        assert await self._available(limiter, "user") == 9

    @pytest.mark.parametrize("allow", [False, True])
    async def test_a_lost_child_refund_still_rejects(self, limiter, monkeypatch, allow):
        """A refund that stays conflicted must not turn a 429 into an admission.

        The parent is exhausted and its fast-path write stays contended, so the
        child's parallel debit is refunded — and that refund conflicts on every
        attempt. The refund is best-effort: the request is still rejected, never
        degraded under ALLOW nor ``RateLimiterUnavailable`` under BLOCK.
        """
        if allow:
            self._allow(limiter, monkeypatch)
        await self._cascade(limiter)
        await self._acquire(limiter, "org", rpm=9)  # parent now at 0
        repo = limiter._repository
        await self._inject(repo, "org", 1000)
        refunds = await self._inject(repo, "user", 1000, refunds_only=True)

        for _ in range(3):
            with pytest.raises(RateLimitExceeded):
                await self._acquire(limiter, "user")

        assert refunds["hits"] == 3 * 4  # every refund tried, every one lost
        assert await self._available(limiter, "org") == 0

    @pytest.mark.parametrize("allow", [False, True])
    async def test_a_lost_parent_refund_still_falls_to_the_slow_path(
        self, limiter, monkeypatch, allow
    ):
        """The child's write stays contended, the parent's parallel debit landed,
        and its refund is lost: the acquire still takes the slow path."""
        if allow:
            self._allow(limiter, monkeypatch)
        await self._cascade(limiter)
        repo = limiter._repository
        await self._inject(repo, "user", 1000)
        refunds = await self._inject(repo, "org", 4, refunds_only=True)

        await self._acquire(limiter, "user")

        assert refunds["hits"] == 4
        assert await self._available(limiter, "user") == 8
        # The lost refund leaves the parallel debit standing on the parent.
        assert await self._available(limiter, "org") == 7

    @pytest.mark.parametrize("allow", [False, True])
    async def test_sustained_contention_is_a_short_429_not_an_outage(
        self, limiter, monkeypatch, allow
    ):
        """Every write to a bucket with room conflicts: a short 429, nothing debited.

        Under ALLOW this used to admit without limit (a degraded lease), under
        BLOCK raise ``RateLimiterUnavailable``. The slow path's commit ran out
        of conflict retries and the raw error reached ``on_unavailable``.
        """
        if allow:
            self._allow(limiter, monkeypatch)
        freeze_clock(limiter._repository)
        await self._acquire(limiter, "solo")
        await self._inject(limiter._repository, "solo", 10_000, speculative_only=False)

        for _ in range(3):
            with pytest.raises(RateLimitExceeded) as exc_info:
                await self._acquire(limiter, "solo")
            rejection = exc_info.value
            assert rejection.contended is True
            assert rejection.violations == []
            assert rejection.retry_after_seconds == pytest.approx(0.1)
            assert [s.limit_name for s in rejection.statuses] == ["rpm"]
            assert rejection.as_dict()["contended"] is True

        assert await self._available(limiter, "solo") == 9  # nothing debited

    @pytest.mark.parametrize(("stuck", "refunded"), [("user", "org"), ("org", "user")])
    async def test_one_stuck_rollback_refund_does_not_drop_the_others(
        self, limiter, caplog, stuck, refunded
    ):
        """A cascade rollback writes every refund on its own (#729 item 10).

        One item's refund keeps conflicting past its retries; the other item's
        refund is still written, the failure is logged without the entity id,
        and the caller sees its own exception, not the rollback's.
        """
        import logging

        await self._cascade(limiter)  # one admitted request each: both at 9
        refunds = await self._inject(limiter._repository, stuck, 1000, refunds_only=True)

        class WorkFailedError(Exception):
            pass

        with caplog.at_level(logging.WARNING):
            with pytest.raises(WorkFailedError):
                async with limiter.acquire("user", "gpt-4", limits=self.LIMITS, consume={"rpm": 1}):
                    raise WorkFailedError

        assert refunds["hits"] == 4  # the stuck refund and its three retries
        assert await self._available(limiter, refunded) == 9  # refunded
        assert await self._available(limiter, stuck) == 8  # its refund was lost
        # Each refund is an exact fill-instant return since #821 (ADR-155).
        failures = [
            r.getMessage() for r in caplog.records if r.getMessage().startswith("Failed to re")
        ]
        assert failures == ["Failed to return a fill instant on rollback (ClientError)"]

    async def test_a_contended_commit_reports_the_undebited_balance(self, limiter):
        """The commit wrote nothing, so the 429 reports the 5 the bucket still
        holds, not the 3 the in-memory debit of 2 left."""
        freeze_clock(limiter._repository)
        await self._acquire(limiter, "solo", rpm=5)  # 5 of 10 left
        await self._inject(limiter._repository, "solo", 10_000, speculative_only=False)

        with pytest.raises(RateLimitExceeded) as exc_info:
            await self._acquire(limiter, "solo", rpm=2)

        assert exc_info.value.contended is True
        assert [(s.available, s.requested) for s in exc_info.value.statuses] == [(5, 2)]

    async def test_a_conflicted_slow_path_commit_is_retried(self, limiter):
        """A one-item slow-path commit goes out as a plain UpdateItem."""
        limiter._speculative_writes = False
        freeze_clock(limiter._repository)
        await self._acquire(limiter, "solo")
        state = await self._inject(limiter._repository, "solo", 1, speculative_only=False)

        await self._acquire(limiter, "solo")

        assert state["hits"] == 1
        assert await self._available(limiter, "solo") == 8

    async def test_a_conflicted_consumption_only_retry_is_retried(self):
        from zae_limiter.lease import _transact_retrying_conflict

        repo = MagicMock()
        repo.transact_write = AsyncMock(side_effect=[_transaction_conflict(), None])

        await _transact_retrying_conflict(repo, [{"Update": {}}])

        assert repo.transact_write.call_count == 2

    async def test_a_persistent_conflict_on_the_retry_propagates(self):
        from zae_limiter.lease import _transact_retrying_conflict

        repo = MagicMock()
        repo.transact_write = AsyncMock(side_effect=_transaction_conflict())

        with pytest.raises(ClientError):
            await _transact_retrying_conflict(repo, [{"Update": {}}])

        assert repo.transact_write.call_count == 4

    async def test_other_errors_on_the_retry_propagate_at_once(self):
        from zae_limiter.lease import _transact_retrying_conflict

        repo = MagicMock()
        boom = ClientError({"Error": {"Code": "ValidationException"}}, "UpdateItem")
        repo.transact_write = AsyncMock(side_effect=boom)

        with pytest.raises(ClientError):
            await _transact_retrying_conflict(repo, [{"Update": {}}])

        assert repo.transact_write.call_count == 1

    def test_the_single_item_code_is_a_transaction_conflict(self):
        from zae_limiter.lease import _is_condition_check_failure, _is_transaction_conflict
        from zae_limiter.repository import _is_item_transaction_conflict

        assert _is_transaction_conflict(_transaction_conflict()) is True
        assert _is_condition_check_failure(_transaction_conflict()) is False
        other = ClientError({"Error": {"Code": "ThrottlingException"}}, "UpdateItem")
        assert _is_transaction_conflict(other) is False
        assert _is_transaction_conflict(RuntimeError("x")) is False
        assert _is_item_transaction_conflict(_transaction_conflict()) is True
        assert _is_item_transaction_conflict(other) is False
        assert _is_item_transaction_conflict(RuntimeError("x")) is False

    async def test_a_conflicted_doubling_is_skipped_not_raised(self, limiter):
        repo = limiter._repository
        freeze_clock(repo)
        await self._acquire(limiter, "solo")
        client = await repo._get_client()
        original = client.update_item

        async def conflicted(**kwargs):
            if ":old" in kwargs.get("ExpressionAttributeValues", {}):
                raise _transaction_conflict()
            return await original(**kwargs)

        client.update_item = conflicted

        assert await repo.bump_shard_count("solo", "gpt-4", 1) == 1

    async def test_a_doubling_that_conflicts_once_still_doubles(self, limiter):
        repo = limiter._repository
        freeze_clock(repo)
        await self._acquire(limiter, "solo")
        state = await self._inject(repo, "solo", 1, speculative_only=False)

        assert await repo.bump_shard_count("solo", "gpt-4", 1) == 2
        assert state["hits"] == 1

    async def test_a_conflicted_probe_shard_goes_to_the_slow_path(self, limiter):
        """A probed shard that stays contended is handed to the slow path."""
        from zae_limiter.repository_protocol import SpeculativeFailureReason

        repo = limiter._repository
        exhausted = SpeculativeResult(
            success=False,
            shard_id=0,
            shard_count=2,
            failure_reason=SpeculativeFailureReason.APP_LIMIT_EXHAUSTED,
        )
        contended = SpeculativeResult(
            success=False, shard_id=1, failure_reason=SpeculativeFailureReason.CONTENTION
        )
        repo.speculative_consume = AsyncMock(return_value=contended)

        lease, shard = await limiter._retry_on_other_shard(
            "solo", "gpt-4", {"rpm": 1}, None, exhausted, repo._now_ms()
        )

        assert lease is None
        assert shard == 1


class TestContendedZeroGrant:
    """A quota slot granted 0 because its move kept conflicting (#724, #729).

    After two lost ADR-145 moves the third pass grants the covered slot 0
    (design §6 step 6). When the moves were lost to write conflicts the donor
    was busy, not spent: a rejection caused by that zero grant is the
    contended 429 (retry in ~0.1 s), not an exhausted one quoting the next
    reset edge hours away. A donor that genuinely holds nothing still gets the
    ordinary exhausted 429.
    """

    QUOTA = Limit.quota("rpd", 1000, cron="0 0 * * *")

    async def _shard0_then_doubled(self, limiter, entity_id: str):
        """Shard 0 granted the whole quota at count 1, then doubled to 2."""
        repo = limiter._repository
        now_ms = freeze_clock(repo)
        await limiter.create_entity(entity_id)
        await limiter.set_system_defaults([self.QUOTA])
        state = BucketState.from_limit(entity_id, "gpt-4", self.QUOTA, now_ms)
        vu, _reset = RateLimiter._materialisation_stamps(self.QUOTA, state, now_ms)
        await repo.transact_write(
            [
                repo.build_composite_create(
                    entity_id, "gpt-4", [state], now_ms, shard_id=0, shard_count=1, vu=vu
                )
            ]
        )
        assert await repo.bump_shard_count(entity_id, "gpt-4", 1) == 2
        return repo

    async def _set_shard0_tokens(self, repo, entity_id: str, tokens_milli: int) -> None:
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": pk_bucket(repo._namespace_id, entity_id, "gpt-4", 0)},
                "SK": {"S": sk_state()},
            },
            UpdateExpression="SET #t = :v",
            ExpressionAttributeNames={"#t": bucket_attr("rpd", BUCKET_FIELD_TK)},
            ExpressionAttributeValues={":v": {"N": str(tokens_milli)}},
        )

    async def _shard_tokens(self, repo, entity_id: str, shard_id: int) -> int | None:
        client = await repo._get_client()
        response = await client.get_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": pk_bucket(repo._namespace_id, entity_id, "gpt-4", shard_id)},
                "SK": {"S": sk_state()},
            },
        )
        raw = (response.get("Item") or {}).get(bucket_attr("rpd", BUCKET_FIELD_TK))
        return None if raw is None else int(raw["N"])

    @staticmethod
    def _move_conflict() -> ClientError:
        return ClientError(
            {
                "Error": {"Code": "TransactionCanceledException", "Message": "conflict"},
                "CancellationReasons": [{"Code": "None"}, {"Code": "TransactionConflict"}],
            },
            "TransactWriteItems",
        )

    @pytest.mark.parametrize("mode", [OnUnavailable.BLOCK, OnUnavailable.ALLOW])
    async def test_a_zero_grant_after_contended_moves_is_a_contended_429(self, limiter, mode):
        repo = await self._shard0_then_doubled(limiter, "busy")
        real = repo.transact_write
        moves = {"n": 0}

        async def moves_conflict(items):
            if len(items) > 1:  # only a transaction carrying a donor debit
                moves["n"] += 1
                raise self._move_conflict()
            return await real(items)

        repo.transact_write = moves_conflict
        slow = RateLimiter(repository=repo, speculative_writes=False)
        with patch("zae_limiter.repository.random.randrange", return_value=1):
            with pytest.raises(RateLimitExceeded) as exc_info:
                async with slow.acquire("busy", "gpt-4", {"rpd": 1}, on_unavailable=mode):
                    pass

        rejection = exc_info.value
        assert moves["n"] == 2 * 4  # two planned moves, each with 3 retries
        assert rejection.contended is True
        assert rejection.violations == []
        assert rejection.retry_after_seconds == pytest.approx(0.1)
        assert [s.limit_name for s in rejection.statuses] == ["rpd"]
        # Nothing debited, nothing created: the donor still holds the quota.
        assert await self._shard_tokens(repo, "busy", 0) == 1_000_000
        assert await self._shard_tokens(repo, "busy", 1) is None

    async def test_a_contended_zero_grant_reports_the_requested_amount(self, limiter):
        """The zeroed slot admitted nothing (``consumed == 0``); the 429 still
        reports what the caller asked for."""
        repo = await self._shard0_then_doubled(limiter, "asked")
        real = repo.transact_write

        async def moves_conflict(items):
            if len(items) > 1:
                raise self._move_conflict()
            return await real(items)

        repo.transact_write = moves_conflict
        slow = RateLimiter(repository=repo, speculative_writes=False)
        with patch("zae_limiter.repository.random.randrange", return_value=1):
            with pytest.raises(RateLimitExceeded) as exc_info:
                async with slow.acquire("asked", "gpt-4", {"rpd": 7}):
                    pass

        assert exc_info.value.contended is True
        assert [(s.limit_name, s.requested) for s in exc_info.value.statuses] == [("rpd", 7)]

    async def test_a_donor_holding_nothing_is_an_ordinary_429(self, limiter):
        """No conflict involved: the quota is genuinely spent."""
        repo = await self._shard0_then_doubled(limiter, "spent")
        await self._set_shard0_tokens(repo, "spent", 0)
        slow = RateLimiter(repository=repo, speculative_writes=False)
        with patch("zae_limiter.repository.random.randrange", return_value=1):
            with pytest.raises(RateLimitExceeded) as exc_info:
                async with slow.acquire("spent", "gpt-4", {"rpd": 1}):
                    pass

        rejection = exc_info.value
        assert rejection.contended is False
        assert [v.limit_name for v in rejection.violations] == ["rpd"]
        assert rejection.retry_after_seconds > 60  # the next reset edge

    async def test_a_donor_spent_after_a_contended_loss_is_an_ordinary_429(self, limiter):
        """The first move loses to contention, the re-planned one finds the donor
        spent: the slot's 0 is the donor's empty balance, not the table being busy."""
        repo = await self._shard0_then_doubled(limiter, "drained")
        real = repo.transact_write
        moves = {"n": 0}

        async def conflict_then_spent(items):
            if len(items) > 1:
                moves["n"] += 1
                if moves["n"] <= 4:  # the first move and its 3 retries
                    raise self._move_conflict()
                await self._set_shard0_tokens(repo, "drained", 0)
            return await real(items)

        repo.transact_write = conflict_then_spent
        slow = RateLimiter(repository=repo, speculative_writes=False)
        with patch("zae_limiter.repository.random.randrange", return_value=1):
            with pytest.raises(RateLimitExceeded) as exc_info:
                async with slow.acquire("drained", "gpt-4", {"rpd": 1}):
                    pass

        assert moves["n"] == 5
        assert exc_info.value.contended is False
        assert [v.limit_name for v in exc_info.value.violations] == ["rpd"]


class TestDoublingSurvivesASiblingStampConflict:
    """A conflict on a sibling's ``shard_count`` stamp is not a skipped doubling (#729).

    ``bump_shard_count`` read a ``TransactionConflictException`` from
    ``_propagate_shard_count`` as "shard 0 stayed contended": it returned the old
    count while shard 0 had already doubled, so the caller drew from the old
    range, the conflicted sibling kept its stale count, and every shard created
    from the stale count was born with it too. Each stale shard refills toward
    ``capacity // 2`` instead of ``// 4``: 1496 admitted in one minute against
    1000/min before the fix. Shard 0 doubled is the truth; each sibling stamp
    retries its own conflict.
    """

    RPM = Limit.per_minute("rpm", 1000)

    async def _two_shards(self, limiter, entity_id: str):
        """A 1000/min limit on shards 0 and 1 at count 2, with a settable clock."""
        repo = limiter._repository
        clock = {"now": repo._now_ms()}
        repo._now_ms = lambda: clock["now"]
        await limiter.create_entity(entity_id)
        await limiter.set_system_defaults([self.RPM])
        async with limiter.acquire(entity_id, "gpt-4", {"rpm": 0}):
            pass
        assert await repo.bump_shard_count(entity_id, "gpt-4", 1) == 2
        with patch("zae_limiter.repository.random.randrange", return_value=1):
            async with limiter.acquire(entity_id, "gpt-4", {"rpm": 0}):
                pass
        return repo, clock

    def _key(self, repo, entity_id: str, shard_id: int) -> dict:
        return {
            "PK": {"S": pk_bucket(repo._namespace_id, entity_id, "gpt-4", shard_id)},
            "SK": {"S": sk_state()},
        }

    async def _shard_count_of(self, repo, entity_id: str, shard_id: int) -> int:
        client = await repo._get_client()
        response = await client.get_item(
            TableName=repo.table_name, Key=self._key(repo, entity_id, shard_id)
        )
        return int(response["Item"]["shard_count"]["N"])

    async def _conflict_sibling_stamp(self, repo, entity_id: str, shard_id: int, times: int):
        client = await repo._get_client()
        original = client.update_item
        state = {"left": times, "hits": 0}
        sibling_pk = pk_bucket(repo._namespace_id, entity_id, "gpt-4", shard_id)

        async def conflicted(**kwargs):
            if (
                kwargs.get("Key", {}).get("PK", {}).get("S") == sibling_pk
                and kwargs.get("ConditionExpression", "").startswith("shard_count < :new")
                and state["left"] > 0
            ):
                state["left"] -= 1
                state["hits"] += 1
                raise ClientError(
                    {"Error": {"Code": "TransactionConflictException", "Message": "busy"}},
                    "UpdateItem",
                )
            return await original(**kwargs)

        client.update_item = conflicted
        return state

    async def test_the_doubling_stands_and_every_sibling_is_stamped(self, limiter):
        repo, clock = await self._two_shards(limiter, "hot")
        stamps = await self._conflict_sibling_stamp(repo, "hot", 1, times=1)

        assert await repo.bump_shard_count("hot", "gpt-4", 2) == 4
        assert stamps["hits"] == 1  # the conflicted stamp was retried, not skipped

        for shard in (2, 3):  # the new range, created by the real slow path
            with patch("zae_limiter.repository.random.randrange", return_value=shard):
                async with limiter.acquire("hot", "gpt-4", {"rpm": 0}):
                    pass
        assert [await self._shard_count_of(repo, "hot", s) for s in range(4)] == [4, 4, 4, 4]

        # Empty every shard, let one full minute pass, then spend it: each
        # shard refills to its own share, and the shares must sum to the limit.
        client = await repo._get_client()
        for shard in range(4):
            await client.update_item(
                TableName=repo.table_name,
                Key=self._key(repo, "hot", shard),
                UpdateExpression="SET #t = :z, #rf = :rf",
                ExpressionAttributeNames={
                    "#t": bucket_attr("rpm", BUCKET_FIELD_TK),
                    "#rf": BUCKET_FIELD_RF,
                },
                ExpressionAttributeValues={":z": {"N": "0"}, ":rf": {"N": str(clock["now"])}},
            )
        clock["now"] += 60_000
        admitted = 0
        for _ in range(1500):
            try:
                async with limiter.acquire("hot", "gpt-4", {"rpm": 1}):
                    admitted += 1
            except RateLimitExceeded:
                pass
        assert admitted <= 1000

    async def test_a_sibling_stamp_that_stays_contended_keeps_the_new_count(self, limiter):
        """Even a stamp whose retries run out does not undo shard 0's doubling."""
        repo, _clock = await self._two_shards(limiter, "stuck")
        stamps = await self._conflict_sibling_stamp(repo, "stuck", 1, times=1000)

        assert await repo.bump_shard_count("stuck", "gpt-4", 2) == 4

        assert stamps["hits"] == 4  # the stamp and its three retries
        assert await self._shard_count_of(repo, "stuck", 0) == 4


class TestFreezeConflictIsContention:
    """A conflict on the ADR-145 grant-size freeze is contention (#729).

    Before a fresh grant, quota planning raises a lagging sibling's
    ``shard_count`` with its grant size frozen. That write had no conflict
    handling: a ``TransactionConflictException`` reached ``acquire()``'s generic
    handler, a degraded lease (no limiting) under ALLOW, ``RateLimiterUnavailable``
    under BLOCK. It is now retried, and a conflict that outlasts the retries is
    the contended 429.
    """

    QUOTA = Limit.quota("rpd", 1000, cron="0 0 * * *")

    async def _lagging_sibling(self, limiter, entity_id: str):
        """Shard 0 at count 4; shard 1 still at count 2, granted half the quota
        there (it covers slots 1 and 3). Slot 2 is a fresh grant, and shard 1
        lags the planned count. A plan never raises shard 0 (#877), so the
        lagging shard is a sibling."""
        repo = limiter._repository
        now_ms = freeze_clock(repo)
        await limiter.create_entity(entity_id)
        await limiter.set_system_defaults([self.QUOTA])
        creates = []
        for shard_id, count in ((0, 4), (1, 2)):
            state = BucketState.from_limit(
                entity_id, "gpt-4", self.QUOTA, now_ms, shard_count=count
            )
            state.grant_count = count
            vu, _reset = RateLimiter._materialisation_stamps(self.QUOTA, state, now_ms)
            creates.append(
                repo.build_composite_create(
                    entity_id,
                    "gpt-4",
                    [state],
                    now_ms,
                    shard_id=shard_id,
                    shard_count=count,
                    vu=vu,
                    sgen=now_ms,
                )
            )
        await repo.transact_write(creates)
        repo._entity_cache[(repo._namespace_id, entity_id)] = (False, None, {"gpt-4": 4})
        return repo

    async def _conflict_freeze(self, repo, times: int):
        client = await repo._get_client()
        original = client.update_item
        state = {"left": times, "hits": 0}

        async def conflicted(**kwargs):
            if (
                kwargs.get("ConditionExpression", "").startswith("#qsc < :qnew")
                and state["left"] > 0
            ):
                state["left"] -= 1
                state["hits"] += 1
                raise ClientError(
                    {"Error": {"Code": "TransactionConflictException", "Message": "busy"}},
                    "UpdateItem",
                )
            return await original(**kwargs)

        client.update_item = conflicted
        return state

    async def _sibling_count(self, repo, entity_id: str) -> int:
        client = await repo._get_client()
        response = await client.get_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": pk_bucket(repo._namespace_id, entity_id, "gpt-4", 1)},
                "SK": {"S": sk_state()},
            },
        )
        return int(response["Item"]["shard_count"]["N"])

    @pytest.mark.parametrize("mode", [OnUnavailable.BLOCK, OnUnavailable.ALLOW])
    async def test_a_freeze_that_keeps_conflicting_is_a_contended_429(self, limiter, mode):
        repo = await self._lagging_sibling(limiter, "frozen")
        freezes = await self._conflict_freeze(repo, 1000)

        with patch("zae_limiter.repository.random.randrange", return_value=2):
            with pytest.raises(RateLimitExceeded) as exc_info:
                async with limiter.acquire("frozen", "gpt-4", {"rpd": 1}, on_unavailable=mode):
                    pass

        rejection = exc_info.value
        assert freezes["hits"] == 4  # the freeze and its three retries
        assert rejection.contended is True
        assert rejection.violations == []
        assert rejection.retry_after_seconds == pytest.approx(0.1)
        assert [s.limit_name for s in rejection.statuses] == ["rpd"]
        assert await self._sibling_count(repo, "frozen") == 2  # nothing written

    async def test_a_freeze_that_conflicts_once_is_retried(self, limiter):
        repo = await self._lagging_sibling(limiter, "thawed")
        freezes = await self._conflict_freeze(repo, 1)

        with patch("zae_limiter.repository.random.randrange", return_value=2):
            async with limiter.acquire("thawed", "gpt-4", {"rpd": 1}) as lease:
                assert not lease.degraded

        assert freezes["hits"] == 1
        assert await self._sibling_count(repo, "thawed") == 4

    async def test_other_planning_errors_still_reach_on_unavailable(self, limiter):
        repo = await self._lagging_sibling(limiter, "broken")
        repo.plan_quota_shard = AsyncMock(side_effect=RuntimeError("backend down"))

        with patch("zae_limiter.repository.random.randrange", return_value=3):
            with pytest.raises(RateLimiterUnavailable):
                async with limiter.acquire("broken", "gpt-4", {"rpd": 1}):
                    pass


class TestContendedZeroGrantNeedsTokensToMove:
    """Only a slot whose donor still held tokens counts as zeroed by contention (#729).

    Two moves are lost to contention, and by the third pass the donor has been
    spent by other traffic. The planner then gives the slot nothing because the
    donor holds nothing: the quota is genuinely exhausted, and the rejection
    must be the ordinary 429 with real violations, not the contended one.
    """

    QUOTA = Limit.quota("rpd", 1000, cron="0 0 * * *")

    async def test_a_donor_drained_before_the_third_pass_is_an_ordinary_429(self, limiter):
        repo = limiter._repository
        now_ms = freeze_clock(repo)
        await limiter.create_entity("drained3")
        await limiter.set_system_defaults([self.QUOTA])
        state = BucketState.from_limit("drained3", "gpt-4", self.QUOTA, now_ms)
        vu, _reset = RateLimiter._materialisation_stamps(self.QUOTA, state, now_ms)
        await repo.transact_write(
            [
                repo.build_composite_create(
                    "drained3", "gpt-4", [state], now_ms, shard_id=0, shard_count=1, vu=vu
                )
            ]
        )
        assert await repo.bump_shard_count("drained3", "gpt-4", 1) == 2
        client = await repo._get_client()
        real = repo.transact_write
        moves = {"n": 0}

        async def moves_conflict_then_donor_spent(items):
            if len(items) > 1:  # only a transaction carrying a donor debit
                moves["n"] += 1
                if moves["n"] == 2 * 4:
                    # Other traffic spends the donor before the third pass reads it.
                    await client.update_item(
                        TableName=repo.table_name,
                        Key={
                            "PK": {"S": pk_bucket(repo._namespace_id, "drained3", "gpt-4", 0)},
                            "SK": {"S": sk_state()},
                        },
                        UpdateExpression="SET #t = :z",
                        ExpressionAttributeNames={"#t": bucket_attr("rpd", BUCKET_FIELD_TK)},
                        ExpressionAttributeValues={":z": {"N": "0"}},
                    )
                raise ClientError(
                    {
                        "Error": {"Code": "TransactionCanceledException", "Message": "busy"},
                        "CancellationReasons": [{"Code": "None"}, {"Code": "TransactionConflict"}],
                    },
                    "TransactWriteItems",
                )
            return await real(items)

        repo.transact_write = moves_conflict_then_donor_spent
        slow = RateLimiter(repository=repo, speculative_writes=False)
        with patch("zae_limiter.repository.random.randrange", return_value=1):
            with pytest.raises(RateLimitExceeded) as exc_info:
                async with slow.acquire("drained3", "gpt-4", {"rpd": 1}):
                    pass

        rejection = exc_info.value
        assert moves["n"] == 2 * 4  # two moves lost to contention
        assert rejection.contended is False
        assert [v.limit_name for v in rejection.violations] == ["rpd"]


class TestPeriodRedoKeepsContention:
    """The #743 period redo of the third pass keeps ``moves_contended`` (#729)."""

    async def test_the_redo_passes_moves_contended_through(self, limiter):
        from zae_limiter.lease import PeriodNotAppliedError, QuotaMoveLostError
        from zae_limiter.models import LimitStatus

        status = LimitStatus(
            entity_id="e",
            resource="gpt-4",
            limit_name="rpd",
            limit=Limit.quota("rpd", 1000, cron="0 0 * * *"),
            available=0,
            requested=1,
            exceeded=True,
            retry_after_seconds=1.0,
        )
        outcomes = [
            QuotaMoveLostError(contended=True),
            QuotaMoveLostError(contended=True),
            PeriodNotAppliedError([status]),
            None,
        ]
        calls: list[dict] = []

        async def fake_do_acquire(**kwargs):
            calls.append(kwargs)
            lease = MagicMock()
            lease._commit_initial = AsyncMock(side_effect=outcomes[len(calls) - 1])
            return lease

        limiter._do_acquire = fake_do_acquire
        await limiter._slow_acquire("e", "gpt-4", None, {"rpd": 1})

        assert [(c["disable_moves"], c["moves_contended"]) for c in calls] == [
            (False, False),
            (False, False),
            (True, True),
            (True, True),  # the redo, which dropped it before
        ]


class TestStampingContinuesPastAContendedSibling:
    """A sibling stamp still contended after its retries skips only that sibling (#729).

    ``_propagate_shard_count``'s ``stamp()`` re-raised such a conflict. The sync
    twin in serial mode runs the stamps one by one (``tuple(fn() for fn in
    funcs)``), so the first contended sibling stopped every later one, and in
    async the raise left the other stamps un-awaited. Measured: doubling 4 -> 8
    with shard 1 contended left counts [8, 4, 4, 4] and admitted 1375 in one
    minute against 1000/min. The sync twin is forced to serial below; it is
    what ``parallel_mode="auto"`` picks on a 1-vCPU host.
    """

    RPM = Limit.per_minute("rpm", 1000)

    async def _sharded(self, limiter, entity_id: str, old_count: int):
        """``old_count`` shards of a 1000/min limit, all stamped ``old_count``."""
        repo = limiter._repository
        if hasattr(repo, "_executor_fn"):  # the sync twin: one stamp after another
            repo._executor_fn = lambda funcs: tuple(fn() for fn in funcs)
        clock = {"now": repo._now_ms()}
        repo._now_ms = lambda: clock["now"]
        await limiter.create_entity(entity_id)
        await limiter.set_system_defaults([self.RPM])
        for shard in range(old_count):
            state = BucketState.from_limit(
                entity_id, "gpt-4", self.RPM, clock["now"], shard_count=old_count
            )
            await repo.transact_write(
                [
                    repo.build_composite_create(
                        entity_id,
                        "gpt-4",
                        [state],
                        clock["now"],
                        shard_id=shard,
                        shard_count=old_count,
                    )
                ]
            )
        repo._entity_cache[(repo._namespace_id, entity_id)] = (False, None, {"gpt-4": old_count})
        return repo, clock

    def _key(self, repo, entity_id: str, shard_id: int) -> dict:
        return {
            "PK": {"S": pk_bucket(repo._namespace_id, entity_id, "gpt-4", shard_id)},
            "SK": {"S": sk_state()},
        }

    async def _counts(self, repo, entity_id: str, shards: int) -> list[int]:
        client = await repo._get_client()
        counts = []
        for shard in range(shards):
            response = await client.get_item(
                TableName=repo.table_name, Key=self._key(repo, entity_id, shard)
            )
            counts.append(int(response["Item"]["shard_count"]["N"]))
        return counts

    async def _contend(self, repo, entity_id: str, shards: set[int]) -> None:
        client = await repo._get_client()
        original = client.update_item
        contended = {pk_bucket(repo._namespace_id, entity_id, "gpt-4", s) for s in shards}

        async def conflicted(**kwargs):
            if kwargs.get("Key", {}).get("PK", {}).get("S") in contended and kwargs.get(
                "ConditionExpression", ""
            ).startswith("shard_count < :new"):
                raise ClientError(
                    {"Error": {"Code": "TransactionConflictException", "Message": "busy"}},
                    "UpdateItem",
                )
            return await original(**kwargs)

        client.update_item = conflicted

    @pytest.mark.parametrize("old_count", [4, 16])
    @pytest.mark.parametrize("position", ["first", "middle", "last", "two"])
    async def test_every_other_sibling_is_stamped(self, limiter, old_count, position):
        repo, _clock = await self._sharded(limiter, "busy", old_count)
        stuck = {
            "first": {1},
            "middle": {old_count // 2},
            "last": {old_count - 1},
            "two": {1, old_count - 1},
        }[position]
        await self._contend(repo, "busy", stuck)

        assert await repo.bump_shard_count("busy", "gpt-4", old_count) == 2 * old_count

        counts = await self._counts(repo, "busy", old_count)
        assert counts == [old_count if s in stuck else 2 * old_count for s in range(old_count)]

    async def test_one_contended_sibling_bounds_the_overshoot(self, limiter):
        """4 -> 8 with shard 1 contended: only that shard stays on the old share.

        It refills toward 1000 // 4 = 250 instead of 125, so a minute admits at
        most 7 * 125 + 250 = 1125 (that stale sibling is a separate item); before
        the fix shards 2 and 3 were skipped too and a minute admitted 1375.
        """
        repo, clock = await self._sharded(limiter, "hot", 4)
        await self._contend(repo, "hot", {1})
        assert await repo.bump_shard_count("hot", "gpt-4", 4) == 8
        for shard in range(4, 8):  # the new range, created by the real slow path
            with patch("zae_limiter.repository.random.randrange", return_value=shard):
                async with limiter.acquire("hot", "gpt-4", {"rpm": 0}):
                    pass

        client = await repo._get_client()
        for shard in range(8):
            await client.update_item(
                TableName=repo.table_name,
                Key=self._key(repo, "hot", shard),
                UpdateExpression="SET #t = :z, #rf = :rf",
                ExpressionAttributeNames={
                    "#t": bucket_attr("rpm", BUCKET_FIELD_TK),
                    "#rf": BUCKET_FIELD_RF,
                },
                ExpressionAttributeValues={":z": {"N": "0"}, ":rf": {"N": str(clock["now"])}},
            )
        clock["now"] += 60_000
        admitted = 0
        for _ in range(1600):
            try:
                async with limiter.acquire("hot", "gpt-4", {"rpm": 1}):
                    admitted += 1
            except RateLimitExceeded:
                pass
        assert admitted <= 1125


class TestPlanningContentionOnACascadeParent:
    """A planning conflict on a cascade parent is a 429, never an outage (#729).

    The parent is sharded and carries only a daily quota, which shares no name
    with ``consume={"rpm": 1}``. Its quota planning keeps conflicting.
    """

    RPM = Limit.per_minute("rpm", 10)
    DAILY = Limit.quota("daily", 1000, cron="0 0 * * *")

    async def _setup(self, limiter, child_tokens: int):
        repo = limiter._repository
        now_ms = freeze_clock(repo)
        await limiter.create_entity("org")
        await limiter.create_entity("kid", parent_id="org", cascade=True)
        await limiter.set_limits("kid", [self.RPM], resource="gpt-4")
        await limiter.set_limits("org", [self.DAILY], resource="gpt-4")
        state = BucketState.from_limit("kid", "gpt-4", self.RPM, now_ms)
        state.tokens_milli = child_tokens
        await repo.transact_write(
            [
                repo.build_composite_create(
                    "kid", "gpt-4", [state], now_ms, cascade=True, parent_id="org"
                )
            ]
        )
        # The parent has no bucket yet and is believed sharded, so its quota
        # must be planned; the planning conflicts on every attempt.
        repo._entity_cache[(repo._namespace_id, "org")] = (False, None, {"gpt-4": 4})
        original = repo.plan_quota_shard

        async def conflicting_for_parent(entity_id, *args, **kwargs):
            if entity_id == "org":
                raise ClientError(
                    {"Error": {"Code": "TransactionConflictException", "Message": "busy"}},
                    "UpdateItem",
                )
            return await original(entity_id, *args, **kwargs)

        repo.plan_quota_shard = conflicting_for_parent
        return RateLimiter(repository=repo, speculative_writes=False)

    @pytest.mark.parametrize("mode", [OnUnavailable.BLOCK, OnUnavailable.ALLOW])
    async def test_a_parent_sharing_no_limit_name_is_still_a_429(self, limiter, mode):
        slow = await self._setup(limiter, child_tokens=0)  # the child is exhausted

        with pytest.raises(RateLimitExceeded):
            async with slow.acquire("kid", "gpt-4", {"rpm": 1}, on_unavailable=mode):
                pass

    async def test_the_childs_real_violation_outranks_a_busy_parent(self, limiter):
        """The child is exhausted: its real wait is reported, not "retry in 0.1 s"."""
        slow = await self._setup(limiter, child_tokens=0)

        with pytest.raises(RateLimitExceeded) as exc_info:
            async with slow.acquire("kid", "gpt-4", {"rpm": 1}):
                pass

        rejection = exc_info.value
        assert rejection.contended is False
        assert [v.limit_name for v in rejection.violations] == ["rpm"]
        assert rejection.retry_after_seconds > 0.1

    async def test_a_fine_child_with_a_busy_parent_is_contended_with_both(self, limiter):
        slow = await self._setup(limiter, child_tokens=10_000)

        with pytest.raises(RateLimitExceeded) as exc_info:
            async with slow.acquire("kid", "gpt-4", {"rpm": 1}):
                pass

        rejection = exc_info.value
        assert rejection.contended is True
        assert rejection.violations == []
        assert [(s.entity_id, s.limit_name) for s in rejection.statuses] == [
            ("kid", "rpm"),
            ("org", "daily"),
        ]

    async def test_a_contended_429_reports_the_per_shard_share(self, limiter):
        """The parent is planned at 4 shards: its 1000/day quota is reported as
        the 250 a shard holds, like every other 429 (#475), not the undivided 1000."""
        slow = await self._setup(limiter, child_tokens=10_000)

        with pytest.raises(RateLimitExceeded) as exc_info:
            async with slow.acquire("kid", "gpt-4", {"rpm": 1}):
                pass

        capacities = {s.entity_id: s.limit.capacity for s in exc_info.value.statuses}
        assert capacities == {"kid": 10, "org": 250}


class TestDoublingSurvivesAPropagationError:
    """Once shard 0 has doubled, any propagation error leaves the new count (#729)."""

    async def test_an_unexpected_propagation_error_still_returns_the_new_count(
        self, limiter, caplog
    ):
        import logging

        repo = limiter._repository
        freeze_clock(repo)
        await limiter.create_entity("odd")
        await limiter.set_system_defaults([Limit.per_minute("rpm", 1000)])
        async with limiter.acquire("odd", "gpt-4", {"rpm": 0}):
            pass
        repo._propagate_shard_count = AsyncMock(side_effect=RuntimeError("boom"))

        with caplog.at_level(logging.WARNING):
            assert await repo.bump_shard_count("odd", "gpt-4", 1) == 2

        assert "shard_count propagation to 2 for resource=gpt-4 incomplete (RuntimeError)" in (
            caplog.text
        )
        assert "odd" not in caplog.text


class TestZeroGrantedChildUnderABusyParent:
    """A child slot zeroed by contended moves stays contended under a busy parent (#729).

    The child's quota moves are lost to conflicts twice, so the third pass
    grants its slot 0; on that pass the parent's quota planning conflicts too.
    The child's violation is itself contention, so the 429 is the contended
    one (retry in 0.1 s), not the exhausted one quoting the reset edge.
    """

    CHILD = Limit.quota("rpd", 1000, cron="0 0 * * *")
    PARENT = Limit.quota("daily", 1000, cron="0 0 * * *")

    async def test_the_429_stays_contended(self, limiter):
        repo = limiter._repository
        now_ms = freeze_clock(repo)
        await limiter.create_entity("org")
        await limiter.create_entity("kid", parent_id="org", cascade=True)
        await limiter.set_limits("kid", [self.CHILD], resource="gpt-4")
        await limiter.set_limits("org", [self.PARENT], resource="gpt-4")
        state = BucketState.from_limit("kid", "gpt-4", self.CHILD, now_ms)
        vu, _reset = RateLimiter._materialisation_stamps(self.CHILD, state, now_ms)
        await repo.transact_write(
            [
                repo.build_composite_create(
                    "kid", "gpt-4", [state], now_ms, cascade=True, parent_id="org", vu=vu
                )
            ]
        )
        assert await repo.bump_shard_count("kid", "gpt-4", 1) == 2
        repo._entity_cache[(repo._namespace_id, "org")] = (False, None, {"gpt-4": 4})

        real_write = repo.transact_write
        moves = {"n": 0}

        async def moves_conflict(items):
            if len(items) > 1:  # the child's move rides in the commit
                moves["n"] += 1
                raise ClientError(
                    {
                        "Error": {"Code": "TransactionCanceledException", "Message": "busy"},
                        "CancellationReasons": [{"Code": "TransactionConflict"}] * len(items),
                    },
                    "TransactWriteItems",
                )
            return await real_write(items)

        real_plan = repo.plan_quota_shard
        parent_plans = {"n": 0}

        async def parent_busy_on_the_third_pass(entity_id, *args, **kwargs):
            if entity_id == "org":
                parent_plans["n"] += 1
                if parent_plans["n"] == 3:
                    raise ClientError(
                        {"Error": {"Code": "TransactionConflictException", "Message": "busy"}},
                        "UpdateItem",
                    )
            return await real_plan(entity_id, *args, **kwargs)

        repo.transact_write = moves_conflict
        repo.plan_quota_shard = parent_busy_on_the_third_pass
        slow = RateLimiter(repository=repo, speculative_writes=False)
        with patch("zae_limiter.repository.random.randrange", return_value=1):
            with pytest.raises(RateLimitExceeded) as exc_info:
                async with slow.acquire("kid", "gpt-4", {"rpd": 1}):
                    pass

        rejection = exc_info.value
        assert moves["n"] == 2 * 4  # two passes' moves, each with 3 retries
        assert parent_plans["n"] == 3
        assert rejection.contended is True
        assert rejection.retry_after_seconds == pytest.approx(0.1)


class TestRetryDebitsOnlyAGrantedBalance:
    """The consumption-only retry never debits a limit missing from the item (#771).

    An entity-level ``set_limits`` adds a daily quota to an existing bucket:
    the param sync writes its ``cp`` (and, when soft, its stamp) but no ``tk``,
    and the next slow pass seeds it (#633) through the ADR-145 grant. When that
    pass loses its ``rf`` lock to a writer that does not seed, the retry cannot
    seed a quota (it stamps no ``vu``). Before the fix a soft quota was admitted
    on the stamp alone and its ``ADD`` wrote ``tk = -3000`` with no ``gc``, a
    balance nothing granted that every later pass read as present and so never
    seeded; a hard one failed ``tk >= c`` on the missing attribute and the
    request was rejected for a limit holding its whole allowance.

    The item's other limit is a quota too since #821: a dripping limit's debit
    that loses its lock re-plans the pass (``FillInstantLostError``) and never
    takes the retry (ADR-155), so only a write debiting quotas alone does.
    """

    RPD = Limit.quota("rpd", 100, cron="0 0 * * *")

    async def _with_quota_added(self, limiter, entity_id, quota):
        """A warm item carrying ``rpd`` only, then ``quota`` added at entity level."""
        repo = limiter._repository
        await repo.set_limits(entity_id, [self.RPD], resource="r")
        async with limiter.acquire(entity_id, "r", {"rpd": 1}):
            pass
        await repo.set_limits(entity_id, [self.RPD, quota], resource="r")
        item = await _raw_bucket(repo, entity_id, resource="r")
        assert bucket_attr("q", BUCKET_FIELD_CP) in item
        assert bucket_attr("q", BUCKET_FIELD_TK) not in item
        return repo

    @staticmethod
    async def _lose_the_rf_lock(repo, entity_id, times=1):
        """The next ``times`` rf-locked commits lose their lock to a non-seeding writer."""
        client = await repo._get_client()
        key = {
            "PK": {"S": pk_bucket(repo._namespace_id, entity_id, "r", 0)},
            "SK": {"S": sk_state()},
        }
        original = repo.transact_write
        raced: list[int] = []

        async def racing(items):
            if len(raced) < times and ":expected_rf" in repr(items):
                raced.append(1)
                await client.update_item(
                    TableName=repo.table_name,
                    Key=key,
                    UpdateExpression="ADD rf :one",
                    ExpressionAttributeValues={":one": {"N": "1"}},
                )
            return await original(items)

        repo.transact_write = racing
        return raced, lambda: setattr(repo, "transact_write", original)

    async def test_a_soft_quota_is_seeded_not_debited_onto_nothing(self, limiter):
        quota = Limit.quota("q", 10, cron="0 0 * * *", soft=True)
        repo = await self._with_quota_added(limiter, "soft", quota)
        slow = RateLimiter(repository=repo, speculative_writes=False)
        raced, undo = await self._lose_the_rf_lock(repo, "soft")
        try:
            async with slow.acquire("soft", "r", {"rpd": 1, "q": 3}) as lease:
                assert lease.consumed["q"] == 3
        finally:
            undo()
        assert raced == [1]
        item = await _raw_bucket(repo, "soft", resource="r")
        assert item[bucket_attr("q", BUCKET_FIELD_TK)]["N"] == "7000"
        assert item[bucket_attr("q", BUCKET_FIELD_GC)]["N"] == "1"

    async def test_a_trusted_soft_seed_still_carries_the_retrys_condition(self, limiter):
        """The seeding pass reads config fresh, so its soft quota is trusted
        (`_soft_trusted`), and a trusted soft limit carries no balance
        condition in the retry at all. A seed is never handed over as trusted:
        its debit gets the `cp`/`tk` waiver and fails, so the redo seeds it."""
        from zae_limiter.lease import Lease

        quota = Limit.quota("q", 10, cron="0 0 * * *", soft=True)
        repo = await self._with_quota_added(limiter, "trust", quota)
        slow = RateLimiter(repository=repo, speculative_writes=False)
        real_retry = repo.build_composite_retry
        calls: list[frozenset[str]] = []

        def spy(*args, **kwargs):
            calls.append(kwargs.get("soft_trusted", frozenset()))
            return real_retry(*args, **kwargs)

        real_commit = Lease._commit_initial
        trusted_seeds: list[bool] = []

        async def commit(lease):
            trusted_seeds.extend(
                e._soft_trusted for e in lease.entries if e._seed and e.limit.name == "q"
            )
            return await real_commit(lease)

        raced, undo = await self._lose_the_rf_lock(repo, "trust")
        try:
            with (
                patch.object(repo, "build_composite_retry", spy),
                patch.object(Lease, "_commit_initial", commit),
            ):
                async with slow.acquire("trust", "r", {"rpd": 1, "q": 3}):
                    pass
        finally:
            undo()
        assert raced == [1]
        assert trusted_seeds and trusted_seeds[0] is True, "the seed was trusted soft"
        assert calls and all("q" not in trusted for trusted in calls)
        item = await _raw_bucket(repo, "trust", resource="r")
        assert item[bucket_attr("q", BUCKET_FIELD_TK)]["N"] == "7000"
        assert item[bucket_attr("q", BUCKET_FIELD_GC)]["N"] == "1"

    @pytest.mark.parametrize(
        ("soft", "wcu_spent"),
        [(True, False), (False, False), (True, True)],
        ids=["soft", "hard", "soft-wcu-spent"],
    )
    async def test_a_lost_create_race_to_an_item_without_the_quota_is_replanned(
        self, limiter, soft, wcu_spent
    ):
        """The second door (#771 review): this pass creates the bucket, and
        another writer (a process with a stale config, or an aggregator clone
        of a pre-seed image) creates it first carrying ``rpd`` only. The lost
        ``Put`` is downgraded to the consumption-only retry, whose quota is
        trusted soft (config read fresh on a create) — no condition at all —
        so its ``ADD`` landed on the winner's item: ``tk = -3000`` with no
        ``cp`` or ``gc``, then seeded at 7000, forgiving the 3 (13 admitted
        against 10). A hard one was a 429 marking ``q`` exceeded although it
        held its whole allowance. Either way the pass now re-plans and seeds.
        A winner whose reserved ``wcu`` is spent is no real shortfall: it must
        not stand in for one and turn the re-plan into a 429."""
        repo = limiter._repository
        quota = Limit.quota("q", 10, cron="0 0 * * *", soft=soft)
        await repo.set_limits("race", [self.RPD, quota], resource="r")
        slow = RateLimiter(repository=repo, speculative_writes=False)
        original = repo.transact_write
        raced: list[int] = []

        async def winner_first(items):
            if not raced and "Put" in repr(items):
                raced.append(1)
                now_ms = repo._now_ms()
                state = BucketState.from_limit("race", "r", self.RPD, now_ms)
                await original([repo.build_composite_create("race", "r", [state], now_ms)])
                if wcu_spent:
                    client = await repo._get_client()
                    winner = await _raw_bucket(repo, "race", resource="r")
                    await client.update_item(
                        TableName=repo.table_name,
                        Key={
                            "PK": {"S": pk_bucket(repo._namespace_id, "race", "r", 0)},
                            "SK": {"S": sk_state()},
                        },
                        UpdateExpression="SET #w = :empty",
                        ExpressionAttributeNames={"#w": bucket_attr("wcu", BUCKET_FIELD_FI)},
                        ExpressionAttributeValues={
                            ":empty": {"N": str(empty_fill_instant(winner, "wcu", now_ms))}
                        },
                    )
            return await original(items)

        repo.transact_write = winner_first
        try:
            async with slow.acquire("race", "r", {"rpd": 1, "q": 3}):
                pass
        finally:
            repo.transact_write = original
        assert raced == [1]
        item = await _raw_bucket(repo, "race", resource="r")
        assert item[bucket_attr("q", BUCKET_FIELD_TK)]["N"] == "7000"
        assert item[bucket_attr("q", BUCKET_FIELD_GC)]["N"] == "1"
        assert bucket_attr("q", BUCKET_FIELD_CP) in item

    async def test_a_soft_limit_removed_from_the_item_mid_flight_is_replanned(self, limiter):
        """A soft quota the item carried when read is gone by the retry (a
        swept item or a param-sync REMOVE, here its attributes removed by the
        writer that took the lock). The retry fails on it; before, the failure
        was a 429 marking the soft limit exceeded from memory, which ADR-151
        decision 1 forbids. It now re-plans, and the fresh pass seeds it."""
        quota = Limit.quota("q", 10, cron="0 0 * * *", soft=True)
        repo = await self._with_quota_added(limiter, "gone", quota)
        async with limiter.acquire("gone", "r", {"rpd": 1, "q": 1}):
            pass  # seeded: q = 9
        slow = RateLimiter(repository=repo, speculative_writes=False)
        client = await repo._get_client()
        original = repo.transact_write
        raced: list[int] = []

        async def remove_q_first(items):
            if not raced and ":expected_rf" in repr(items):
                raced.append(1)
                await client.update_item(
                    TableName=repo.table_name,
                    Key={
                        "PK": {"S": pk_bucket(repo._namespace_id, "gone", "r", 0)},
                        "SK": {"S": sk_state()},
                    },
                    UpdateExpression="REMOVE #tk, #cp, #gc ADD rf :one",
                    ExpressionAttributeNames={
                        "#tk": bucket_attr("q", BUCKET_FIELD_TK),
                        "#cp": bucket_attr("q", BUCKET_FIELD_CP),
                        "#gc": bucket_attr("q", BUCKET_FIELD_GC),
                    },
                    ExpressionAttributeValues={":one": {"N": "1"}},
                )
            return await original(items)

        repo.transact_write = remove_q_first
        try:
            async with slow.acquire("gone", "r", {"rpd": 1, "q": 3}):
                pass
        finally:
            repo.transact_write = original
        assert raced == [1]
        item = await _raw_bucket(repo, "gone", resource="r")
        assert item[bucket_attr("q", BUCKET_FIELD_TK)]["N"] == "7000"
        assert item[bucket_attr("q", BUCKET_FIELD_GC)]["N"] == "1"

    async def test_a_real_shortfall_outranks_the_missing_limits_replan(self, limiter):
        """The lock is lost to a writer that also spent ``rpd``: the retry's
        image shows the quota still missing **and** ``rpd`` genuinely short.
        The rejection is the real one, ``rpd`` exceeded — not a re-plan that
        would only find the same shortfall, nor a contended 429."""
        quota = Limit.quota("q", 10, cron="0 0 * * *")
        repo = await self._with_quota_added(limiter, "short", quota)
        slow = RateLimiter(repository=repo, speculative_writes=False)
        client = await repo._get_client()
        original = repo.transact_write
        raced: list[int] = []

        async def spend_rpd_first(items):
            if not raced and ":expected_rf" in repr(items):
                raced.append(1)
                await client.update_item(
                    TableName=repo.table_name,
                    Key={
                        "PK": {"S": pk_bucket(repo._namespace_id, "short", "r", 0)},
                        "SK": {"S": sk_state()},
                    },
                    UpdateExpression="SET #tk = :zero ADD rf :one",
                    ExpressionAttributeNames={"#tk": bucket_attr("rpd", BUCKET_FIELD_TK)},
                    ExpressionAttributeValues={":zero": {"N": "0"}, ":one": {"N": "1"}},
                )
            return await original(items)

        repo.transact_write = spend_rpd_first
        fetches: list[int] = []
        real_fetch = slow._fetch_entity_and_buckets

        async def counting(*args, **kwargs):
            fetches.append(1)
            return await real_fetch(*args, **kwargs)

        try:
            with patch.object(slow, "_fetch_entity_and_buckets", counting):
                with pytest.raises(RateLimitExceeded) as exc_info:
                    async with slow.acquire("short", "r", {"rpd": 1, "q": 3}):
                        pass
        finally:
            repo.transact_write = original
        assert raced == [1]
        assert len(fetches) == 1, "not re-planned"
        rejection = exc_info.value
        assert rejection.contended is False
        assert any(s.limit_name == "rpd" and s.exceeded for s in rejection.statuses)

    @pytest.mark.parametrize("soft", [True, False], ids=["soft", "hard"])
    async def test_a_limit_missing_from_the_failed_item_is_not_reported_exceeded(
        self, limiter, soft
    ):
        """The rejection above stands on ``rpd``; the quota the item does not
        carry yet is no part of it (#775). Its report came from memory, which
        marked every debited limit exceeded: a soft one listed in
        ``violations`` (ADR-151 decision 1 forbids it) and a hard one holding
        its whole allowance quoted as short."""
        quota = Limit.quota("q", 10, cron="0 0 * * *", soft=soft)
        entity_id = f"short-{soft}"
        repo = await self._with_quota_added(limiter, entity_id, quota)
        slow = RateLimiter(repository=repo, speculative_writes=False)
        client = await repo._get_client()
        original = repo.transact_write
        raced: list[int] = []

        async def spend_rpd_first(items):
            if not raced and ":expected_rf" in repr(items):
                raced.append(1)
                await client.update_item(
                    TableName=repo.table_name,
                    Key={
                        "PK": {"S": pk_bucket(repo._namespace_id, entity_id, "r", 0)},
                        "SK": {"S": sk_state()},
                    },
                    UpdateExpression="SET #tk = :zero ADD rf :one",
                    ExpressionAttributeNames={"#tk": bucket_attr("rpd", BUCKET_FIELD_TK)},
                    ExpressionAttributeValues={":zero": {"N": "0"}, ":one": {"N": "1"}},
                )
            return await original(items)

        repo.transact_write = spend_rpd_first
        try:
            with pytest.raises(RateLimitExceeded) as exc_info:
                async with slow.acquire(entity_id, "r", {"rpd": 1, "q": 3}):
                    pass
        finally:
            repo.transact_write = original
        assert raced == [1]
        rejection = exc_info.value
        assert [s.limit_name for s in rejection.violations] == ["rpd"]
        assert rejection.violations[0].retry_after_seconds > 0
        q_status = next(s for s in rejection.statuses if s.limit_name == "q")
        assert q_status.exceeded is False
        assert q_status.retry_after_seconds == 0.0
        assert q_status.available == 10
        assert rejection.retry_after_seconds == rejection.violations[0].retry_after_seconds

    async def test_a_soft_limit_the_item_carries_is_never_reported_exceeded(self, limiter):
        """The retry's rejection stands on ``rpd``. The soft limit is on the
        item and is driven past its balance by this request, which is
        admitted on a soft limit (ADR-151 decision 1). Its status came from
        the image's ``tk`` against the debit alone, so it was listed in
        ``violations`` beside ``rpd`` (review of #776). A soft quota only
        since #821: a soft dripping limit's debit re-plans (ADR-155)."""
        soft_limit = Limit.quota("s", 5, cron="0 0 * * *", soft=True)
        entity_id = "soft-on-item"
        repo = limiter._repository
        await repo.set_limits(entity_id, [self.RPD, soft_limit], resource="r")
        async with limiter.acquire(entity_id, "r", {"rpd": 1, "s": 1}):
            pass
        slow = RateLimiter(repository=repo, speculative_writes=False)
        client = await repo._get_client()
        original = repo.transact_write
        raced: list[int] = []

        async def spend_rpd_first(items):
            if not raced and ":expected_rf" in repr(items):
                raced.append(1)
                await client.update_item(
                    TableName=repo.table_name,
                    Key={
                        "PK": {"S": pk_bucket(repo._namespace_id, entity_id, "r", 0)},
                        "SK": {"S": sk_state()},
                    },
                    UpdateExpression="SET #tk = :zero ADD rf :one",
                    ExpressionAttributeNames={"#tk": bucket_attr("rpd", BUCKET_FIELD_TK)},
                    ExpressionAttributeValues={":zero": {"N": "0"}, ":one": {"N": "1"}},
                )
            return await original(items)

        repo.transact_write = spend_rpd_first
        try:
            with pytest.raises(RateLimitExceeded) as exc_info:
                async with slow.acquire(entity_id, "r", {"rpd": 1, "s": 10}):
                    pass
        finally:
            repo.transact_write = original
        assert raced == [1]
        rejection = exc_info.value
        assert [s.limit_name for s in rejection.violations] == ["rpd"]
        s_status = next(s for s in rejection.statuses if s.limit_name == "s")
        assert s_status.exceeded is False
        assert s_status in rejection.passed

    async def _retry_fails_without_an_image(self, repo, entity_id, soft_limit, consume):
        """The rf-locked write loses its lock; the retry then fails with no
        image, as from a backend that returns none, so the 429 is built from
        memory."""
        await repo.set_limits(entity_id, [self.RPD, soft_limit], resource="r")
        async with RateLimiter(repository=repo).acquire(entity_id, "r", {"rpd": 1, "s": 1}):
            pass
        slow = RateLimiter(repository=repo, speculative_writes=False)
        client = await repo._get_client()
        original = repo.transact_write
        calls: list[str] = []

        async def lose_then_fail_bare(items):
            if ":expected_rf" in repr(items):
                calls.append("locked")
                await client.update_item(
                    TableName=repo.table_name,
                    Key={
                        "PK": {"S": pk_bucket(repo._namespace_id, entity_id, "r", 0)},
                        "SK": {"S": sk_state()},
                    },
                    UpdateExpression="ADD rf :one",
                    ExpressionAttributeValues={":one": {"N": "1"}},
                )
                return await original(items)
            calls.append("retry")
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException", "Message": "x"}},
                "UpdateItem",
            )

        repo.transact_write = lose_then_fail_bare
        try:
            with pytest.raises(RateLimitExceeded) as exc_info:
                async with slow.acquire(entity_id, "r", consume):
                    pass
        finally:
            repo.transact_write = original
        assert calls == ["locked", "retry"]
        return exc_info.value

    async def test_a_soft_limit_is_never_reported_exceeded_from_memory(self, limiter):
        """With no image the 429 is built from memory, which marked every
        debited limit exceeded: a soft one was listed in ``violations``
        (ADR-151 decision 1, review of #776). A soft quota only since #821, as
        above."""
        soft_limit = Limit.quota("s", 5, cron="0 0 * * *", soft=True)
        rejection = await self._retry_fails_without_an_image(
            limiter._repository, "mem", soft_limit, {"rpd": 1, "s": 10}
        )
        assert [s.limit_name for s in rejection.violations] == ["rpd"]
        s_status = next(s for s in rejection.statuses if s.limit_name == "s")
        assert s_status.exceeded is False
        assert s_status in rejection.passed

    async def test_a_retry_with_only_soft_limits_waived_is_a_contended_429(self, limiter):
        """Every debited limit is a waived soft one, so nothing seen is short:
        the write failed for a reason the 429 cannot name. Contended (#724),
        never a ``ValueError`` from a rejection with no violation."""
        rejection = await self._retry_fails_without_an_image(
            limiter._repository,
            "only-soft",
            Limit.quota("s", 5, cron="0 0 * * *", soft=True),
            {"s": 10},
        )
        assert rejection.contended is True
        assert not rejection.violations
        assert rejection.retry_after_seconds > 0

    async def test_a_hard_quota_is_seeded_not_rejected(self, limiter):
        quota = Limit.quota("q", 10, cron="0 0 * * *")
        repo = await self._with_quota_added(limiter, "hard", quota)
        slow = RateLimiter(repository=repo, speculative_writes=False)
        raced, undo = await self._lose_the_rf_lock(repo, "hard")
        try:
            async with slow.acquire("hard", "r", {"rpd": 1, "q": 3}):
                pass
        finally:
            undo()
        assert raced == [1]
        item = await _raw_bucket(repo, "hard", resource="r")
        assert item[bucket_attr("q", BUCKET_FIELD_TK)]["N"] == "7000"
        assert item[bucket_attr("q", BUCKET_FIELD_GC)]["N"] == "1"

    @pytest.mark.parametrize("soft", [True, False], ids=["soft", "hard"])
    async def test_a_seed_lost_twice_is_a_contended_429_without_a_write(self, limiter, soft):
        """Two rf locks lost in a row to writers that do not seed: the redo is
        spent, and the request is the contended 429 (#724) — retry shortly,
        no limit marked exceeded. Never a rejection on a soft limit's own
        balance (ADR-151 decision 1), and nothing is written. The next pass
        seeds the quota."""
        quota = Limit.quota("q", 10, cron="0 0 * * *", soft=soft)
        repo = await self._with_quota_added(limiter, "twice", quota)
        before = await _raw_bucket(repo, "twice", resource="r")
        slow = RateLimiter(repository=repo, speculative_writes=False)
        raced, undo = await self._lose_the_rf_lock(repo, "twice", times=2)
        try:
            with pytest.raises(RateLimitExceeded) as exc_info:
                async with slow.acquire("twice", "r", {"rpd": 1, "q": 3}):
                    pass
        finally:
            undo()
        assert raced == [1, 1]
        rejection = exc_info.value
        assert rejection.contended is True
        assert not any(s.exceeded for s in rejection.statuses)
        assert rejection.retry_after_seconds == pytest.approx(0.1)
        item = await _raw_bucket(repo, "twice", resource="r")
        assert bucket_attr("q", BUCKET_FIELD_TK) not in item
        rpd_tk = bucket_attr("rpd", BUCKET_FIELD_TK)
        assert item[rpd_tk] == before[rpd_tk]

        async with slow.acquire("twice", "r", {"rpd": 1, "q": 3}):
            pass
        item = await _raw_bucket(repo, "twice", resource="r")
        assert item[bucket_attr("q", BUCKET_FIELD_TK)]["N"] == "7000"
        assert item[bucket_attr("q", BUCKET_FIELD_GC)]["N"] == "1"

    def test_a_failure_with_no_image_is_replanned(self):
        """A backend whose failed retry returns no image: nothing tells whether
        the missing limit was the cause, and a re-plan is the safe answer."""
        from zae_limiter.lease import _still_unseeded

        key, other = ("e", "r", 0), ("p", "r", 0)
        assert _still_unseeded({key: {"q"}}, {}) is True
        # Unless nothing on the pass was to seed or create: the rejection stands.
        assert _still_unseeded({key: {"q"}}, {}, maybe_missing=False) is False
        seeded = {
            bucket_attr("q", BUCKET_FIELD_CP): {"N": "10000"},
            bucket_attr("q", BUCKET_FIELD_TK): {"N": "1000"},
        }
        assert _still_unseeded({key: {"q"}}, {key: seeded}) is False
        # In a transaction only the items that failed carry an image: one
        # without passed its condition, so its limit is not the cause.
        assert _still_unseeded({key: {"q"}}, {other: seeded}) is False
        assert _still_unseeded({key: {"q"}}, {key: {}, other: seeded}) is True

    def test_only_an_enforced_declared_limit_is_genuinely_short(self):
        """A shortfall outranks a missing limit's re-plan only on a limit the
        retry enforced: never the reserved ``wcu``, a trusted soft limit, or one
        whose image carries a live soft stamp (ADR-151 decision 1)."""
        from types import SimpleNamespace

        from zae_limiter.lease import _genuinely_short

        def entry(name, *, declared=True, trusted=False):
            return SimpleNamespace(
                limit=SimpleNamespace(name=name),
                consumed=3,
                _declared=declared,
                _soft_trusted=trusted,
                _seed=False,
                state=SimpleNamespace(soft=trusted),
            )

        key, now_ms = ("e", "r", 0), 1_000

        def image(name, *, stamp=None):
            item = {
                bucket_attr(name, BUCKET_FIELD_CP): {"N": "10000"},
                bucket_attr(name, BUCKET_FIELD_TK): {"N": "0"},
            }
            if stamp is not None:
                item[bucket_attr(name, "soft")] = {"N": str(stamp)}
            return item

        def short(group, item):
            return _genuinely_short([(key, group)], {key: item}, now_ms)

        assert short([entry("rpd")], image("rpd")) is True
        assert short([entry("wcu", declared=False)], image("wcu")) is False
        assert short([entry("tpm", trusted=True)], image("tpm")) is False
        assert short([entry("tpm")], image("tpm", stamp=now_ms + 1)) is False
        assert short([entry("tpm")], image("tpm", stamp=now_ms)) is True  # expired

    async def test_a_cascading_childs_seed_is_replanned(self, limiter):
        """A cascade commits child and parent in one transaction: the child's
        lost lock rolls both back, its retry finds its soft quota missing, and
        the redo seeds it while debiting the parent once."""
        repo = limiter._repository
        await repo.create_entity("org")
        await repo.create_entity("kid", parent_id="org", cascade=True)
        await repo.set_limits("org", [self.RPD], resource="r")
        await repo.set_limits("kid", [self.RPD], resource="r")
        async with limiter.acquire("kid", "r", {"rpd": 1}):
            pass
        quota = Limit.quota("q", 10, cron="0 0 * * *", soft=True)
        await repo.set_limits("kid", [self.RPD, quota], resource="r")
        slow = RateLimiter(repository=repo, speculative_writes=False)
        raced, undo = await self._lose_the_rf_lock(repo, "kid")
        try:
            async with slow.acquire("kid", "r", {"rpd": 1, "q": 3}):
                pass
        finally:
            undo()
        assert raced == [1]
        kid = await _raw_bucket(repo, "kid", resource="r")
        assert kid[bucket_attr("q", BUCKET_FIELD_TK)]["N"] == "7000"
        assert kid[bucket_attr("q", BUCKET_FIELD_GC)]["N"] == "1"
        org = await _raw_bucket(repo, "org", resource="r")
        assert int(org[bucket_attr("rpd", BUCKET_FIELD_TK)]["N"]) < 100_000
        assert int(org[bucket_attr("rpd", BUCKET_FIELD_TK)]["N"]) >= 98_000

    async def test_a_soft_session_quota_is_seeded_in_its_window(self, limiter):
        """A session window cannot be seeded by the retry either (no `vu`)."""
        quota = Limit.quota("q", 10, reset_after=timedelta(hours=5), soft=True)
        repo = await self._with_quota_added(limiter, "sess", quota)
        slow = RateLimiter(repository=repo, speculative_writes=False)
        raced, undo = await self._lose_the_rf_lock(repo, "sess")
        try:
            async with slow.acquire("sess", "r", {"rpd": 1, "q": 3}):
                pass
        finally:
            undo()
        assert raced == [1]
        item = await _raw_bucket(repo, "sess", resource="r")
        assert item[bucket_attr("q", BUCKET_FIELD_TK)]["N"] == "7000"
        assert item[bucket_attr("q", BUCKET_FIELD_GC)]["N"] == "1"
        assert bucket_attr("q", BUCKET_FIELD_WS) in item


class TestConsumeWritesWhenCalled:
    """``lease.consume()`` is admitted and written when called (ADR-153, #822).

    It used to check against the lease's in-memory state and write at exit, so
    two leases on one bucket each passed against their own stale state: 18
    admitted against 10 in the 2026-11-06 review.
    """

    RPM = Limit.custom("rpm", capacity=10, refill_amount=10, refill_period_seconds=86_400)
    USD = Limit.custom("usd", capacity=10, refill_amount=10, refill_period_seconds=86_400)

    @staticmethod
    async def _consumed(repo, limit_name: str = "rpm", resource: str = "gpt-4") -> int:
        client = await repo._get_client()
        response = await client.get_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": pk_bucket(repo._namespace_id, "user-1", resource, 0)},
                "SK": {"S": sk_state()},
            },
        )
        return int(response["Item"][bucket_attr(limit_name, "tc")]["N"]) // 1000

    @staticmethod
    def _limiter(limiter, speculative: bool):
        if speculative:
            return limiter
        return RateLimiter(repository=limiter._repository, speculative_writes=False)

    @pytest.mark.parametrize("speculative", [True, False], ids=["fast", "slow"])
    async def test_two_leases_admit_at_most_the_capacity(self, limiter, speculative):
        repo = limiter._repository
        await repo.set_limits("user-1", [self.RPM], resource="gpt-4")
        freeze_clock(repo)  # nothing refills
        target = self._limiter(limiter, speculative)

        rejected = 0
        async with target.acquire("user-1", "gpt-4", {"rpm": 1}) as a:
            async with target.acquire("user-1", "gpt-4", {"rpm": 1}) as b:
                for lease in (a, b):
                    try:
                        await lease.consume(rpm=8)
                    except RateLimitExceeded:
                        rejected += 1

        assert rejected == 1
        assert await self._consumed(repo) == 10  # 1 + 1 + 8, the capacity

    async def test_a_predicted_consume_is_one_write(self, limiter):
        repo = limiter._repository
        await repo.set_limits("user-1", [Limit.per_minute("rpm", 1000)], resource="gpt-4")
        freeze_clock(repo)
        # Warm: the bucket exists and this process holds its image, so the
        # fill-instant fast path predicts the write (ADR-154).
        for _ in range(2):
            async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}):
                pass

        client = await repo._get_client()
        calls: list[str] = []
        originals = {
            op: getattr(client, op)
            for op in ("get_item", "batch_get_item", "query", "update_item", "transact_write_items")
        }

        def spy(op):
            async def call(*args, **kwargs):
                calls.append(op)
                return await originals[op](*args, **kwargs)

            return call

        async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}) as lease:
            for op in originals:
                setattr(client, op, spy(op))
            try:
                await lease.consume(rpm=2)
            finally:
                for op, original in originals.items():
                    setattr(client, op, original)
            assert calls == ["update_item"]  # one write, no read
            assert lease.consumed == {"rpm": 3}
        assert await self._consumed(repo) == 2 + 3

    @pytest.mark.parametrize("speculative", [True, False], ids=["fast", "slow"])
    async def test_a_rejected_consume_debits_nothing_and_leaves_the_lease_open(
        self, limiter, speculative
    ):
        repo = limiter._repository
        await repo.set_limits("user-1", [self.RPM], resource="gpt-4")
        freeze_clock(repo)
        target = self._limiter(limiter, speculative)

        async with target.acquire("user-1", "gpt-4", {"rpm": 2}) as lease:
            with pytest.raises(RateLimitExceeded) as exc:
                await lease.consume(rpm=9)
            assert exc.value.statuses[0].exceeded
            await lease.consume(rpm=3)
            assert lease.consumed == {"rpm": 5}

        assert await self._consumed(repo) == 5

    @pytest.mark.parametrize("speculative", [True, False], ids=["fast", "slow"])
    async def test_a_block_that_raises_refunds_a_landed_consume(self, limiter, speculative):
        repo = limiter._repository
        await repo.set_limits("user-1", [self.RPM], resource="gpt-4")
        freeze_clock(repo)
        target = self._limiter(limiter, speculative)

        with pytest.raises(RuntimeError, match="boom"):
            async with target.acquire("user-1", "gpt-4", {"rpm": 2}) as lease:
                await lease.consume(rpm=3)
                await lease.consume(rpm=1)
                raise RuntimeError("boom")

        assert await self._consumed(repo) == 0
        assert (await target.available("user-1", "gpt-4"))["rpm"] == 10

    @pytest.mark.parametrize("speculative", [True, False], ids=["fast", "slow"])
    async def test_a_release_after_a_consume_lands(self, limiter, speculative):
        """The lease's return follows its own consume's write (ADR-155 pin)."""
        repo = limiter._repository
        await repo.set_limits("user-1", [self.RPM], resource="gpt-4")
        freeze_clock(repo)
        target = self._limiter(limiter, speculative)

        async with target.acquire("user-1", "gpt-4", {"rpm": 4}) as lease:
            await lease.consume(rpm=3)
            await lease.release(rpm=2)

        assert await self._consumed(repo) == 5
        assert (await target.available("user-1", "gpt-4"))["rpm"] == 5

    async def test_a_failed_adjustment_commit_refunds_no_consume(self, limiter):
        """#682: once the adjustment commit has started, nothing is refunded."""
        repo = limiter._repository
        await repo.set_limits("user-1", [self.RPM], resource="gpt-4")
        freeze_clock(repo)

        with pytest.raises(RuntimeError, match="throttled"):
            async with limiter.acquire("user-1", "gpt-4", {"rpm": 2}) as lease:
                await lease.consume(rpm=3)
                await lease.adjust(rpm=1)
                TestAdjustmentCommitFailure._fail_writes_to(repo, "user-1")

        assert await self._consumed(repo) == 5  # initial and consume stand, adjustment lost

    async def test_a_resource_handle_consume_is_written_when_called(self, limiter):
        repo = limiter._repository
        await repo.set_limits("user-1", [self.RPM], resource="gpt-4")
        await repo.set_limits("user-1", [self.USD], resource="budget")
        freeze_clock(repo)

        async with limiter.acquire(
            "user-1", "gpt-4", {"rpm": 1}, also={"budget": {"usd": 2}}
        ) as lease:
            budget = lease.resource("budget")
            await budget.consume(usd=5)
            # Visible to every other caller at once.
            assert (await limiter.available("user-1", "budget"))["usd"] == 3
            with pytest.raises(RateLimitExceeded):
                await budget.consume(usd=4)
            assert budget.consumed == {"usd": 7}
            assert lease.consumed == {"rpm": 1}

        assert await self._consumed(repo, "usd", "budget") == 7
        assert await self._consumed(repo) == 1

    async def test_a_consume_under_allow_lets_an_outage_through(self, limiter):
        repo = limiter._repository
        await repo.set_limits("user-1", [self.RPM], resource="gpt-4")
        freeze_clock(repo)

        async with limiter.acquire(
            "user-1", "gpt-4", {"rpm": 1}, on_unavailable=OnUnavailable.ALLOW
        ) as lease:
            with patch.object(limiter, "_admit_one", AsyncMock(side_effect=RuntimeError("outage"))):
                await lease.consume(rpm=3)
            assert lease.consumed == {"rpm": 1}

        assert await self._consumed(repo) == 1

    async def test_a_consume_under_block_raises_on_an_outage(self, limiter):
        repo = limiter._repository
        await repo.set_limits("user-1", [self.RPM], resource="gpt-4")
        freeze_clock(repo)

        async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}) as lease:
            with patch.object(limiter, "_admit_one", AsyncMock(side_effect=RuntimeError("outage"))):
                with pytest.raises(RateLimiterUnavailable):
                    await lease.consume(rpm=3)

        assert await self._consumed(repo) == 1

    async def test_a_hand_built_lease_refuses_consume(self, limiter):
        """``consume()`` is admitted by the limiter that yielded the lease."""
        repo = limiter._repository
        await repo.set_limits("user-1", [self.RPM], resource="gpt-4")

        async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}) as lease:
            hand_built = Lease(repository=repo, entries=lease.entries)
            with pytest.raises(RuntimeError, match="yielded by RateLimiter.acquire"):
                await hand_built.consume(rpm=1)


class TestAmountBounds:
    """Amounts above ``MAX_TOKENS`` are refused before any I/O (ADR-154, #824)."""

    @staticmethod
    async def _spy_requests(repo):
        client = await repo._get_client()
        calls: list[str] = []
        ops = ("get_item", "batch_get_item", "query", "update_item", "transact_write_items")
        originals = {op: getattr(client, op) for op in ops}

        def spy(op):
            async def call(*args, **kwargs):
                calls.append(op)
                return await originals[op](*args, **kwargs)

            return call

        for op in ops:
            setattr(client, op, spy(op))
        return calls, client, originals

    @pytest.mark.parametrize("mode", [OnUnavailable.BLOCK, OnUnavailable.ALLOW])
    @pytest.mark.parametrize("where", ["consume", "also"])
    async def test_acquire_refuses_an_amount_above_max_tokens_without_io(
        self, limiter, mode, where
    ):
        from zae_limiter.schedule import MAX_TOKENS

        repo = limiter._repository
        await repo.set_limits("e1", [Limit.per_minute("rpm", 1000)], resource="gpt-4")
        await repo.set_limits("e1", [Limit.per_minute("rpm", 1000)], resource="budget")
        calls, client, originals = await self._spy_requests(repo)
        consume = {"rpm": 1}
        also = None
        if where == "consume":
            consume = {"rpm": MAX_TOKENS + 1}
        else:
            also = {"budget": {"rpm": MAX_TOKENS + 1}}
        try:
            with pytest.raises(ValidationError, match="MAX_TOKENS"):
                async with limiter.acquire("e1", "gpt-4", consume, also=also, on_unavailable=mode):
                    pass
        finally:
            for op, original in originals.items():
                setattr(client, op, original)
        assert calls == []

    async def test_lease_methods_refuse_an_amount_above_max_tokens(self, limiter):
        from zae_limiter.schedule import MAX_TOKENS

        repo = limiter._repository
        await repo.set_limits("e1", [Limit.per_minute("rpm", 1000)], resource="gpt-4")
        too_large = MAX_TOKENS + 1
        async with limiter.acquire("e1", "gpt-4", {"rpm": 1}) as lease:
            with pytest.raises(ValidationError):
                await lease.consume(rpm=too_large)
            with pytest.raises(ValidationError):
                await lease.release(rpm=too_large)
            with pytest.raises(ValidationError):
                await lease.adjust(rpm=too_large)
            with pytest.raises(ValidationError):
                await lease.adjust(rpm=-too_large)  # a magnitude
            handle = lease.resource("gpt-4")
            for method in (handle.consume, handle.release, handle.adjust):
                with pytest.raises(ValidationError):
                    await method(rpm=too_large)
            assert lease.consumed == {"rpm": 1}  # nothing recorded
        tokens = await _raw_bucket(repo, "e1", resource="gpt-4")
        assert int(tokens[bucket_attr("rpm", "tc")]["N"]) == 1_000  # nothing written

    async def test_a_leases_net_adjustment_is_bounded_too(self, limiter):
        """Two accepted calls cannot add up past MAX_TOKENS: the exit writes the
        net as one debit or return, which would otherwise fail there."""
        from zae_limiter.schedule import MAX_TOKENS

        repo = limiter._repository
        await repo.set_limits("e1", [Limit.per_minute("rpm", 1000)], resource="gpt-4")
        async with limiter.acquire("e1", "gpt-4", {"rpm": 1}) as lease:
            await lease.adjust(rpm=-MAX_TOKENS)
            with pytest.raises(ValidationError, match="net adjustment"):
                await lease.release(rpm=MAX_TOKENS)
            handle = lease.resource("gpt-4")
            with pytest.raises(ValidationError, match="net adjustment"):
                await handle.adjust(rpm=-2)
            await lease.adjust(rpm=MAX_TOKENS)  # back to the initial consumption
            assert lease.consumed == {"rpm": 1}
            await lease.adjust(rpm=MAX_TOKENS)
            with pytest.raises(ValidationError, match="net adjustment"):
                await handle.release(rpm=-1)  # a negative release adds
        assert lease.consumed == {"rpm": 1 + MAX_TOKENS}

    async def test_exactly_max_tokens_is_accepted(self, limiter):
        from zae_limiter.schedule import MAX_TOKENS

        repo = limiter._repository
        await repo.set_limits("e1", [Limit.per_minute("rpm", MAX_TOKENS)], resource="gpt-4")
        async with limiter.acquire("e1", "gpt-4", {"rpm": MAX_TOKENS}) as lease:
            await lease.adjust(rpm=MAX_TOKENS)  # into debt
            await lease.release(rpm=MAX_TOKENS)
        assert lease.consumed == {"rpm": MAX_TOKENS}

    @pytest.mark.parametrize("mode", [OnUnavailable.BLOCK, OnUnavailable.ALLOW])
    async def test_a_fill_instant_overflow_is_never_degraded(self, limiter, mode):
        """A computed fill instant past DynamoDB's exact range is refused under
        both modes, as an IAM denial is (#751): ALLOW would admit unlimited."""
        repo = limiter._repository
        await repo.set_limits("e1", [Limit.per_minute("rpm", 1000)], resource="gpt-4")
        # A clock whose stamp is past 10**38 at this refill rate.
        with patch.object(repo, "_now_ms", return_value=10**33):
            with pytest.raises(RateLimiterUnavailable, match="exact range"):
                async with limiter.acquire("e1", "gpt-4", {"rpm": 1}, on_unavailable=mode) as lease:
                    assert not lease.degraded  # never reached

    def test_an_overflow_is_found_beside_an_explicit_cause(self):
        """An error raised ``from`` another while an overflow was being handled
        keeps the overflow in ``__context__``. Following ``__cause__`` alone lost
        it, and ALLOW admitted the request (#887)."""
        from zae_limiter.fill_instant import FillInstantOverflowError
        from zae_limiter.limiter import _overflow_in

        overflow = FillInstantOverflowError("fill instant value 10**40 is outside the range")
        try:
            try:
                raise overflow
            except FillInstantOverflowError:
                raise RuntimeError("cleanup failed") from ValueError("unrelated")
        except RuntimeError as wrapped:
            assert _overflow_in(wrapped) is overflow
        assert _overflow_in(RuntimeError("no overflow anywhere")) is None


def _bucket_of(entity_id: str):
    """Match a single-item write to one entity's bucket, for ``ReplyFaults``."""

    def match(body: dict) -> bool:
        return f"/BUCKET#{entity_id}#" in body.get("Key", {}).get("PK", {}).get("S", "")

    return match


#: A write that raises: its reply lost, a 5xx, or refused by IAM (nothing written).
_RAISES = [
    pytest.param({}, RateLimiterUnavailable, id="no-reply"),
    pytest.param({"status": 500}, RateLimiterUnavailable, id="500"),
    pytest.param(
        {"status": 400, "code": "AccessDeniedException", "land": False},
        PermissionDenied,
        id="denied",
    ),
]


async def _a_cascade(limiter, *, warm: bool = True, soft: str | None = None) -> ReplyFaults:
    """``user`` cascades to ``org``, both buckets written; then the fast path.

    ``soft`` names the entity that also holds ``tpm`` as a soft limit; the
    other holds it hard.
    """
    repo = limiter._repository
    await limiter.create_entity("org")
    await limiter.create_entity("user", parent_id="org", cascade=True)
    limits = [Limit.per_minute("rpm", 1000)]
    if soft is not None:
        limits.append(Limit.per_minute("tpm", 1000))
        await repo.set_limits(
            soft, [limits[0], Limit.per_minute("tpm", 1000, soft=True)], resource="gpt-4"
        )
    await repo.set_resource_defaults("gpt-4", limits)
    freeze_clock(repo)
    for _ in range(2):
        async with limiter.acquire("user", "gpt-4", {"rpm": 1}):
            pass
    if not warm:
        # As for the first acquire of the entity in a process: the child's
        # write goes out alone, and the parent's follows it.
        repo._entity_cache.clear()
    return ReplyFaults(await repo._get_client())


async def _tokens_consumed(limiter, entity_id: str, limit: str = "rpm") -> int:
    """The bucket's consumption counter of ``limit``, in tokens."""
    repo = limiter._repository
    item = await repo._get_item_consistent(
        pk_bucket(repo._namespace_id, entity_id, "gpt-4", 0), sk_state()
    )
    return int(item[f"b_{limit}_tc"]["N"]) // 1000


class TestACascadeWriteThatRaises:
    """One write of a cascade's fast path raises after the other landed (#870).

    The child's and the parent's writes are two requests. When one raises, the
    other's debit is known to have landed and nothing refunded it: the entity
    lost the request's tokens until refill. The write that raised is left
    alone, since its own outcome is unknown (#731).
    """

    @pytest.mark.parametrize("warm", [True, False], ids=["warm", "cold"])
    @pytest.mark.parametrize("fault, error", _RAISES)
    async def test_the_parents_write_raises_and_the_child_is_refunded(
        self, limiter, warm, fault, error
    ):
        faults = await _a_cascade(limiter, warm=warm)
        before = await _tokens_consumed(limiter, "user")
        faults.lose("UpdateItem", match=_bucket_of("org"), **fault)

        with pytest.raises(error):
            async with limiter.acquire("user", "gpt-4", {"rpm": 40}):
                pass

        assert await _tokens_consumed(limiter, "user") == before
        # The parent's own outcome is unknown: sent once, and never refunded.
        assert faults.count("UpdateItem", _bucket_of("org")) == 1

    @pytest.mark.parametrize("fault, error", _RAISES)
    async def test_the_childs_write_raises_and_the_parent_is_refunded(self, limiter, fault, error):
        """The parallel pair the other way round: the parent's debit landed."""
        faults = await _a_cascade(limiter)
        before = await _tokens_consumed(limiter, "org")
        faults.lose("UpdateItem", match=_bucket_of("user"), **fault)

        with pytest.raises(error):
            async with limiter.acquire("user", "gpt-4", {"rpm": 40}):
                pass

        assert await _tokens_consumed(limiter, "org") == before
        assert faults.count("UpdateItem", _bucket_of("user")) == 1

    @pytest.mark.parametrize("denied", ["user", "org"])
    async def test_a_denial_behind_another_error_is_never_admitted(self, limiter, denied):
        """Both writes raise, one of them an IAM denial. Raised behind the
        other's 500, the denial was dropped, and ALLOW admitted the request on
        a degraded lease; a denial is refused under every mode (#751)."""
        faults = await _a_cascade(limiter)
        other = "org" if denied == "user" else "user"
        faults.lose("UpdateItem", match=_bucket_of(other), status=500, land=False)
        faults.lose(
            "UpdateItem",
            match=_bucket_of(denied),
            status=400,
            code="AccessDeniedException",
            land=False,
        )

        with pytest.raises(PermissionDenied):
            async with limiter.acquire(
                "user", "gpt-4", {"rpm": 40}, on_unavailable=OnUnavailable.ALLOW
            ):
                raise AssertionError("a denied request was admitted")

    @pytest.mark.parametrize("denied", ["user", "org"])
    async def test_a_denial_held_only_in_a_context_is_refused_from_a_handler(self, limiter, denied):
        """A client wrapper's own error holds the denial as its context only,
        and the caller is handling an error of its own. Raising the wrapper
        again would put the caller's error in place of the denial (#891)."""
        await _a_cascade(limiter)
        repo = limiter._repository

        async def write(entity_id, *args, **kwargs):
            if entity_id != denied:
                raise ClientError({"Error": {"Code": "ThrottlingException"}}, "UpdateItem")
            message = {"Code": "AccessDeniedException", "Message": "dynamodb:UpdateItem"}
            try:
                raise ClientError({"Error": message}, "UpdateItem")
            except ClientError:
                raise RuntimeError("the client gave up")

        with patch.object(repo, "_speculative_consume_single", side_effect=write):
            try:
                raise KeyError("the caller's own")
            except KeyError:
                with pytest.raises(PermissionDenied, match="dynamodb:UpdateItem"):
                    async with limiter.acquire(
                        "user", "gpt-4", {"rpm": 40}, on_unavailable=OnUnavailable.ALLOW
                    ):
                        raise AssertionError("a denied request was admitted")

    async def test_two_ordinary_errors_degrade_under_allow(self, limiter):
        """Nothing landed and nothing was refused for good: ALLOW still admits."""
        faults = await _a_cascade(limiter)
        before = (await _tokens_consumed(limiter, "user"), await _tokens_consumed(limiter, "org"))
        faults.lose("UpdateItem", status=500, land=False, times=2)

        async with limiter.acquire(
            "user", "gpt-4", {"rpm": 40}, on_unavailable=OnUnavailable.ALLOW
        ) as lease:
            assert lease.degraded

        assert (
            await _tokens_consumed(limiter, "user"),
            await _tokens_consumed(limiter, "org"),
        ) == before


async def _consumed_by_limit(limiter) -> dict[tuple[str, str], int]:
    """``rpm`` and ``tpm`` consumed on ``user``'s and ``org``'s buckets."""
    return {
        (entity_id, limit): await _tokens_consumed(limiter, entity_id, limit)
        for entity_id in ("user", "org")
        for limit in ("rpm", "tpm")
    }


async def _shard_consumed(limiter, shard_id: int) -> int:
    """``rpm`` consumed on one shard of ``user``'s bucket, in tokens."""
    repo = limiter._repository
    item = await repo._get_item_consistent(
        pk_bucket(repo._namespace_id, "user", "gpt-4", shard_id), sk_state()
    )
    return int(item["b_rpm_tc"]["N"]) // 1000


class _Interrupt(BaseException):
    """Something that ends a call and is not an ``Exception``, as a cancellation is."""


async def _never_returns(reached: asyncio.Event) -> None:
    """Say the call was reached, then wait for the caller to be cancelled."""
    reached.set()
    await asyncio.Event().wait()


async def _cancelled_acquire(limiter, reached: asyncio.Event, *limits: str) -> None:
    """Start an acquire of 40, cancel it once ``reached``, and expect the cancellation."""
    consume = dict.fromkeys(limits or ("rpm",), 40)

    async def acquire():
        async with limiter.acquire("user", "gpt-4", consume):
            pytest.fail("a cancelled acquire must not yield a lease")

    task = asyncio.ensure_future(acquire())
    await reached.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


class TestAnAcquireCancelledBeforeItsLease:
    """A cancellation between a debit landing and the lease being yielded (#869).

    The request was never admitted, so the debits known to have landed are
    returned before the ``CancelledError`` propagates. A write still in flight
    when the cancellation arrives is left alone: its outcome is unknown (#731).
    The cancelled cases are async only: a sync call cannot be cancelled.
    """

    async def test_cancelled_during_the_parallel_parent_write(self, limiter):
        await _a_cascade(limiter)
        repo = limiter._repository
        before = await _tokens_consumed(limiter, "user"), await _tokens_consumed(limiter, "org")
        child_landed, reached = asyncio.Event(), asyncio.Event()
        real = repo._speculative_consume_single

        async def single(entity_id, *args, **kwargs):
            if entity_id == "org":
                await child_landed.wait()
                await _never_returns(reached)
            result = await real(entity_id, *args, **kwargs)
            child_landed.set()
            return result

        repo._speculative_consume_single = single
        await _cancelled_acquire(limiter, reached)

        assert (
            await _tokens_consumed(limiter, "user"),
            await _tokens_consumed(limiter, "org"),
        ) == before

    async def test_cancelled_during_the_sequential_parent_write(self, limiter):
        await _a_cascade(limiter, warm=False)
        repo = limiter._repository
        before = await _tokens_consumed(limiter, "user")
        reached = asyncio.Event()
        real = repo.speculative_consume

        async def speculative_consume(entity_id, *args, **kwargs):
            if entity_id == "org":
                await _never_returns(reached)
            return await real(entity_id, *args, **kwargs)

        repo.speculative_consume = speculative_consume
        await _cancelled_acquire(limiter, reached)

        assert await _tokens_consumed(limiter, "user") == before

    async def test_cancelled_during_the_parents_raise(self, limiter):
        await _a_cascade(limiter)
        repo = limiter._repository
        before = await _tokens_consumed(limiter, "user")
        await drain_wcu(repo, "org", 0)  # the parent is hot: its write tries to raise
        reached = asyncio.Event()

        async def raise_shards(*args, **kwargs):
            await _never_returns(reached)

        repo.raise_shards = raise_shards
        await _cancelled_acquire(limiter, reached)

        assert await _tokens_consumed(limiter, "user") == before

    async def test_cancelled_during_the_parent_only_acquire(self, limiter):
        await _a_cascade(limiter)
        repo = limiter._repository
        before = await _tokens_consumed(limiter, "user"), await _tokens_consumed(limiter, "org")
        await drain_wcu(repo, "org", 0)
        reached = asyncio.Event()

        async def raise_shards(entity_id, resource, current_count):
            return current_count  # a raise that gave up: the parent keeps its shard

        async def fetch(*args, **kwargs):
            await _never_returns(reached)

        repo.raise_shards = raise_shards
        limiter._fetch_entity_and_buckets = fetch
        await _cancelled_acquire(limiter, reached)

        assert (
            await _tokens_consumed(limiter, "user"),
            await _tokens_consumed(limiter, "org"),
        ) == before

    @pytest.mark.parametrize("warm", [True, False], ids=["warm", "cold"])
    @pytest.mark.parametrize("soft", ["user", "org"])
    @pytest.mark.parametrize("sent", [False, True], ids=["unsent", "reply-lost"])
    async def test_cancelled_while_a_soft_limit_is_debited(self, limiter, warm, soft, sent):
        """A soft limit is debited by a write of its own, after the one that
        admitted the request. That first write has landed when the
        cancellation arrives, and the call it belongs to never returns it.
        The soft debit is the write in flight: landed or not, it is left."""
        await _a_cascade(limiter, warm=warm, soft=soft)
        repo = limiter._repository
        before = await _consumed_by_limit(limiter)
        reached = asyncio.Event()
        real = repo._debit_fill_pair

        async def debit(*args, **kwargs):
            if sent:
                await real(*args, **kwargs)  # it landed; its reply never comes
            await _never_returns(reached)

        repo._debit_fill_pair = debit
        await _cancelled_acquire(limiter, reached, "rpm", "tpm")

        if sent:
            before[(soft, "tpm")] += 40
        assert await _consumed_by_limit(limiter) == before

    @pytest.mark.parametrize("warm", [True, False], ids=["warm", "cold"])
    async def test_interrupted_while_the_parents_soft_limit_is_debited(self, limiter, warm):
        """The same window, ended by something raised inside the write itself
        rather than by a cancellation of the caller, so the sync twin has it
        too (on workers: ``test_cascade_ledger_workers.py``)."""
        await _a_cascade(limiter, warm=warm, soft="org")
        repo = limiter._repository
        before = await _consumed_by_limit(limiter)

        async def debit(*args, **kwargs):
            raise _Interrupt

        repo._debit_fill_pair = debit
        with pytest.raises(_Interrupt):
            async with limiter.acquire("user", "gpt-4", {"rpm": 40, "tpm": 40}):
                pytest.fail("an interrupted acquire must not yield a lease")

        assert await _consumed_by_limit(limiter) == before

    async def test_cancelled_while_a_probed_shards_soft_limit_is_debited(self, limiter):
        """The first shard is short and another is probed (ADR-133): the probe
        admitted the request when the cancellation arrives."""
        repo = limiter._repository
        await repo.set_resource_defaults(
            "gpt-4", [Limit.per_minute("rpm", 1000), Limit.per_minute("tpm", 1000, soft=True)]
        )
        freeze_clock(repo)
        async with limiter.acquire("user", "gpt-4", {"rpm": 1}):
            pass
        assert await repo.raise_shards("user", "gpt-4", 1) == 2
        with pinned_shard(0):
            async with limiter.acquire("user", "gpt-4", {"rpm": 480}):
                pass  # shard 0 holds too little for the request below
        repo._rejection_cache.clear()  # or the write is steered to shard 1 at once
        before = await _shard_consumed(limiter, 0), await _shard_consumed(limiter, 1)
        reached = asyncio.Event()

        async def debit(*args, **kwargs):
            await _never_returns(reached)

        repo._debit_fill_pair = debit
        with pinned_shard(0):
            await _cancelled_acquire(limiter, reached, "rpm", "tpm")

        assert (await _shard_consumed(limiter, 0), await _shard_consumed(limiter, 1)) == before

    async def test_cancelled_while_an_overruled_parent_is_refunded(self, limiter):
        """The child's item says it stopped cascading (ADR-146): the parent the
        cache's guess debited is being refunded when the cancellation arrives."""
        await _a_cascade(limiter)
        repo = limiter._repository
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": pk_bucket(repo._namespace_id, "user", "gpt-4", 0)},
                "SK": {"S": sk_state()},
            },
            UpdateExpression="SET #c = :c",
            ExpressionAttributeNames={"#c": "cascade"},
            ExpressionAttributeValues={":c": {"BOOL": False}},
        )
        repo._cascade_cache.clear()  # this process has not seen the policy yet
        before = await _tokens_consumed(limiter, "user"), await _tokens_consumed(limiter, "org")
        reached = asyncio.Event()
        real = limiter._compensate_speculative

        async def compensate(entity_id, *args, **kwargs):
            if entity_id == "org":
                await _never_returns(reached)  # the parent's refund, in flight
            await real(entity_id, *args, **kwargs)

        limiter._compensate_speculative = compensate
        await _cancelled_acquire(limiter, reached)

        # The child's debit landed and is returned; the parent's refund was
        # the write in flight, sent once and left as it is.
        assert await _tokens_consumed(limiter, "user") == before[0]
        assert await _tokens_consumed(limiter, "org") == before[1] + 40

    async def test_cancelled_after_the_slow_path_committed(self, limiter, monkeypatch):
        """The commit landed and its follow-up work was cancelled: the lease is
        committed, and nobody holds it."""
        await _a_cascade(limiter)
        slow = RateLimiter(repository=limiter._repository, speculative_writes=False)
        before = await _tokens_consumed(limiter, "user"), await _tokens_consumed(limiter, "org")
        reached = asyncio.Event()

        async def fan_out(self, fanouts):
            await _never_returns(reached)

        monkeypatch.setattr(Lease, "_fan_out_windows", fan_out)
        await _cancelled_acquire(slow, reached)

        assert (
            await _tokens_consumed(limiter, "user"),
            await _tokens_consumed(limiter, "org"),
        ) == before

    async def test_a_refund_that_fails_never_replaces_the_cancellation(self, limiter):
        faults = await _a_cascade(limiter, warm=False)
        repo = limiter._repository
        before = await _tokens_consumed(limiter, "user")
        reached = asyncio.Event()
        real = repo.speculative_consume

        async def speculative_consume(entity_id, *args, **kwargs):
            if entity_id == "org":
                # The child's debit has landed; its refund will be refused.
                faults.lose("UpdateItem", match=_bucket_of("user"), status=500, land=False)
                await _never_returns(reached)
            return await real(entity_id, *args, **kwargs)

        repo.speculative_consume = speculative_consume
        sent = faults.count("UpdateItem", _bucket_of("user"))
        await _cancelled_acquire(limiter, reached)

        # The debit, then its refund, which was refused.
        assert faults.count("UpdateItem", _bucket_of("user")) == sent + 2
        assert await _tokens_consumed(limiter, "user") == before + 40


class TestACancellationInsideTheLeaseBody:
    """A lease cancelled inside its block keeps what it consumed (#869).

    Work cancelled midway, such as a model call, has probably used its tokens
    upstream already, so refunding it would undercount real usage. Only an
    ``Exception`` raised in the block rolls the lease back. Nothing is written
    at the exit either: an adjustment made before the cancellation is not
    sent. The lease is closed all the same.
    """

    async def test_a_cancelled_block_keeps_its_consumption(self, limiter):
        await _a_cascade(limiter)
        before = await _tokens_consumed(limiter, "user"), await _tokens_consumed(limiter, "org")
        reached = asyncio.Event()

        async def work():
            async with limiter.acquire("user", "gpt-4", {"rpm": 40}) as lease:
                await lease.consume(rpm=6)  # admitted, and kept too
                await lease.adjust(rpm=-30)  # never written
                await _never_returns(reached)

        task = asyncio.ensure_future(work())
        await reached.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert (
            await _tokens_consumed(limiter, "user"),
            await _tokens_consumed(limiter, "org"),
        ) == (before[0] + 46, before[1] + 46)

    async def test_anything_but_an_exception_keeps_it(self, limiter):
        """The sync API has no cancellation; ``KeyboardInterrupt`` and gevent's
        ``Timeout`` end its block the same way."""
        await _a_cascade(limiter)
        before = await _tokens_consumed(limiter, "user"), await _tokens_consumed(limiter, "org")

        with pytest.raises(_Interrupt):
            async with limiter.acquire("user", "gpt-4", {"rpm": 40}) as lease:
                await lease.adjust(rpm=-30)  # never written
                raise _Interrupt

        assert (
            await _tokens_consumed(limiter, "user"),
            await _tokens_consumed(limiter, "org"),
        ) == (before[0] + 40, before[1] + 40)

    async def test_the_lease_is_closed(self, limiter):
        """A lease kept past its block takes no more requests or adjustments."""
        await _a_cascade(limiter)
        before = await _tokens_consumed(limiter, "user")

        with pytest.raises(_Interrupt):
            async with limiter.acquire("user", "gpt-4", {"rpm": 40}) as lease:
                raise _Interrupt

        with pytest.raises(LeaseExpiredError):
            await lease.consume(rpm=5)
        with pytest.raises(LeaseExpiredError):
            await lease.adjust(rpm=-5)
        assert await _tokens_consumed(limiter, "user") == before + 40


_SEEDED = [
    pytest.param(Limit.per_day("bbb", 1000), id="rate"),
    pytest.param(Limit.quota("bbb", 1000, cron="0 0 * * *"), id="quota"),
]


class TestARefundAfterSeedingEveryLimit:
    """A lease whose acquire seeded its limits can hand tokens back (#862).

    ``set_limits()`` replaced the entity's limits with differently named ones,
    so the bucket item holds none of them and the next acquire seeds them all
    (#633). That lease recorded neither the ``xi`` its write stamped nor an
    image of the item, and every refund of it was dropped without a word.
    """

    async def _a_bucket_holding_none_of_its_limits(self, limiter, *limits: Limit) -> int:
        repo = limiter._repository
        await repo.set_limits("e1", [Limit.per_day("aaa", 1000)], resource="gpt-4")
        now_ms = freeze_clock(repo)
        async with limiter.acquire("e1", "gpt-4", {"aaa": 1}):
            pass
        await repo.set_limits("e1", list(limits), resource="gpt-4")
        return now_ms

    async def _held(self, limiter, name: str, now_ms: int) -> tuple[int, int]:
        """``name``'s balance and consumption counter on shard 0, in millitokens."""
        repo = limiter._repository
        item = await repo._get_item_consistent(
            pk_bucket(repo._namespace_id, "e1", "gpt-4", 0), sk_state()
        )
        return balance_milli(repo, item, name, now_ms), int(item[f"b_{name}_tc"]["N"])

    @pytest.mark.parametrize("limit", _SEEDED)
    async def test_a_rollback_returns_the_tokens(self, limiter, limit):
        now_ms = await self._a_bucket_holding_none_of_its_limits(limiter, limit)

        with pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire("e1", "gpt-4", {"bbb": 400}):
                raise RuntimeError("abort")

        assert await self._held(limiter, "bbb", now_ms) == (1_000_000, 0)

    @pytest.mark.parametrize("limit", _SEEDED)
    async def test_a_release_returns_the_tokens(self, limiter, limit):
        now_ms = await self._a_bucket_holding_none_of_its_limits(limiter, limit)

        async with limiter.acquire("e1", "gpt-4", {"bbb": 400}) as lease:
            await lease.release(bbb=400)

        assert await self._held(limiter, "bbb", now_ms) == (1_000_000, 0)

    @pytest.mark.parametrize("limit", _SEEDED)
    async def test_a_negative_adjustment_returns_the_tokens(self, limiter, limit):
        now_ms = await self._a_bucket_holding_none_of_its_limits(limiter, limit)

        async with limiter.acquire("e1", "gpt-4", {"bbb": 400}) as lease:
            await lease.adjust(bbb=-400)

        assert await self._held(limiter, "bbb", now_ms) == (1_000_000, 0)

    async def test_a_quota_refund_is_not_trimmed(self, limiter):
        """The lease holds an image of the item, so its credit is checked against
        the ceiling and lands as it is: no ``vu = 0`` forcing a slow pass."""
        repo = limiter._repository
        quota = Limit.quota("bbb", 1000, cron="0 0 * * *")
        await self._a_bucket_holding_none_of_its_limits(limiter, quota)

        with pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire("e1", "gpt-4", {"bbb": 400}):
                raise RuntimeError("abort")

        item = await repo._get_item_consistent(
            pk_bucket(repo._namespace_id, "e1", "gpt-4", 0), sk_state()
        )
        assert int(item["vu"]["N"]) > 0

    async def test_a_quota_seeded_before_a_limit_the_lease_never_moved(self, limiter):
        """A quota seeded first has no ``xi`` of its own; the item's is on the
        limit read off it, which this lease named and did not move."""
        repo = limiter._repository
        aaa = Limit.per_day("aaa", 1000)
        await repo.set_limits("e1", [aaa], resource="gpt-4")
        now_ms = freeze_clock(repo)
        async with limiter.acquire("e1", "gpt-4", {"aaa": 10}):
            pass
        quota = Limit.quota("bbb", 1000, cron="0 0 * * *")
        await repo.set_limits("e1", [quota, aaa], resource="gpt-4")

        async with limiter.acquire("e1", "gpt-4", {"bbb": 1, "aaa": 0}) as lease:
            await lease.adjust(aaa=-10)

        assert await self._held(limiter, "aaa", now_ms) == (1_000_000, 0)

    async def test_a_seed_listed_before_a_limit_the_item_holds(self, limiter):
        """The return's ``xi`` was read off the lease's first entry only, so a
        seed listed first lost its refund beside a limit the item carries."""
        repo = limiter._repository
        aaa, bbb = Limit.per_day("aaa", 1000), Limit.per_day("bbb", 1000)
        await repo.set_limits("e1", [aaa], resource="gpt-4")
        now_ms = freeze_clock(repo)
        async with limiter.acquire("e1", "gpt-4", {"aaa": 1}):
            pass
        await repo.set_limits("e1", [bbb, aaa], resource="gpt-4")

        with pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire("e1", "gpt-4", {"bbb": 400}):
                raise RuntimeError("abort")

        assert await self._held(limiter, "bbb", now_ms) == (1_000_000, 0)
