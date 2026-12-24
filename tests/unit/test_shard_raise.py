"""A raise of a bucket holding a dripping limit conserves its balance (ADR-156, #821).

ADR-133 doubled ``shard_count`` without touching the existing shards and created
each new shard at a full share on first use: 1252, 1402 and 1902 admitted
against 1000 across doublings (2026-11-06 review). A raise stamps a marker on
every shard, reads them through it, and in one transaction re-expresses each
shard at the new count and creates the shard it splits off holding its balance
above the new share.
"""

import asyncio
from typing import Any

import pytest

from tests.fixtures.balances import balance_milli
from tests.fixtures.lost_reply import ReplyFaults
from tests.fixtures.sharding import mark_wcu_hot, pinned_shard
from tests.unit.test_fill_instant_fast_path import RESOURCE, T0, Clock
from zae_limiter import (
    Limit,
    OnUnavailable,
    PermissionDenied,
    RateLimiter,
    RateLimiterUnavailable,
    RateLimitExceeded,
    Repository,
    schema,
    shard_raise,
    shard_return,
)
from zae_limiter import fill_instant as fi
from zae_limiter.bucket import balance_milli_at
from zae_limiter.schema import BUCKET_FIELD_FI, BUCKET_FIELD_TC, bucket_attr, pk_bucket, sk_state

RPM = Limit.per_minute("rpm", 1000)
TPM = Limit.per_minute("tpm", 100_000)
QUOTA = Limit.quota("rpd", 500, cron="0 0 * * *")


@pytest.fixture
def clock(limiter) -> Clock:
    clock = Clock(T0)
    limiter._repository._now_ms = lambda: clock.now
    return clock


def _key(repo, entity_id: str, shard: int) -> dict[str, Any]:
    return {
        "PK": {"S": pk_bucket(repo._namespace_id, entity_id, RESOURCE, shard)},
        "SK": {"S": sk_state()},
    }


async def _item(repo, entity_id: str, shard: int) -> dict[str, Any] | None:
    client = await repo._get_client()
    response = await client.get_item(
        TableName=repo.table_name, Key=_key(repo, entity_id, shard), ConsistentRead=True
    )
    return response.get("Item")


async def _balances(repo, entity_id: str, name: str, count: int, now_ms: int) -> list[int | None]:
    """Each shard's balance of ``name`` in millitokens at ``now_ms``, read exactly."""
    out: list[int | None] = []
    for shard in range(count):
        item = await _item(repo, entity_id, shard)
        if item is None:
            out.append(None)
            continue
        state = next(s for s in repo._deserialize_composite_bucket(item) if s.limit_name == name)
        out.append(balance_milli_at(state, now_ms))
    return out


async def _spend_on(limiter, entity_id: str, shard: int, **consume: int) -> None:
    with pinned_shard(shard):
        async with limiter.acquire(entity_id, RESOURCE, consume=consume):
            pass


class TestTheRaiseConserves:
    @pytest.mark.parametrize("start", [1, 2, 4, 8, 16])
    async def test_every_doubling_conserves_and_keeps_each_shard_under_its_share(
        self, limiter, clock, start
    ) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM, TPM], resource=RESOURCE)
        count = 1
        # Build up to `start` shards by raising, spending unevenly on the way.
        await _spend_on(limiter, "e1", 0, rpm=1, tpm=1)
        while count < start:
            count = await repo.raise_shards("e1", RESOURCE, count)
            for shard in range(count):
                await _spend_on(limiter, "e1", shard, rpm=1 + shard, tpm=37 * (shard + 1))
        clock.now += 1_234
        before = {
            name: await _balances(repo, "e1", name, count, clock.now) for name in ("rpm", "tpm")
        }

        assert await repo.raise_shards("e1", RESOURCE, count) == 2 * count

        for name, limit in (("rpm", RPM), ("tpm", TPM)):
            after = await _balances(repo, "e1", name, 2 * count, clock.now)
            assert all(b is not None for b in after)
            assert sum(after) == sum(b for b in before[name] if b is not None)
            share = limit.capacity * 1000 // (2 * count)
            assert all(b <= share for b in after)
        for shard in range(2 * count):
            item = await _item(repo, "e1", shard)
            assert item is not None
            assert int(item["shard_count"]["N"]) == 2 * count
            assert schema.BUCKET_FIELD_RAISE not in item

    async def test_every_new_shards_wcu_starts_full(self, limiter, clock) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        for _ in range(5):
            await _spend_on(limiter, "e1", 0, rpm=1)
        assert await repo.raise_shards("e1", RESOURCE, 1) == 2
        wcu = await _balances(repo, "e1", schema.WCU_LIMIT_NAME, 2, clock.now)
        assert wcu[1] == schema.WCU_LIMIT_CAPACITY * 1000
        assert wcu[0] is not None and wcu[0] < schema.WCU_LIMIT_CAPACITY * 1000

    async def test_a_new_shard_starts_its_usage_counter_at_zero(self, limiter, clock) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=600)
        await repo.raise_shards("e1", RESOURCE, 1)
        child = await _item(repo, "e1", 1)
        assert child is not None
        assert child[bucket_attr("rpm", BUCKET_FIELD_TC)] == {"N": "0"}
        parent = await _item(repo, "e1", 0)
        assert parent is not None
        assert int(parent[bucket_attr("rpm", BUCKET_FIELD_TC)]["N"]) == 600_000

    async def test_a_new_shard_copies_its_parents_stamps_and_schedules(
        self, limiter, clock
    ) -> None:
        repo = limiter._repository
        await repo.create_entity("org")
        await repo.create_entity("e1", parent_id="org", cascade=True)
        await repo.set_limits("org", [RPM], resource=RESOURCE)
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        await repo.raise_shards("e1", RESOURCE, 1)
        parent, child = await _item(repo, "e1", 0), await _item(repo, "e1", 1)
        assert parent is not None and child is not None
        for attr in ("cascade", "parent_id", "pgen", "pinc", "entity_id", "resource", "GSI3PK"):
            assert child.get(attr) == parent.get(attr), attr
        assert child["GSI3SK"] == {"S": schema.gsi3_sk_bucket(RESOURCE, 1)}
        assert child["GSI2SK"] == {"S": schema.gsi2_sk_bucket("e1", 1)}

    async def test_a_quota_is_left_for_the_new_shard_to_seed(self, limiter, clock) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM, QUOTA], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1, rpd=100)
        await repo.raise_shards("e1", RESOURCE, 1)
        child = await _item(repo, "e1", 1)
        assert child is not None
        assert not any(attr.startswith("b_rpd_") for attr in child)
        # The first acquire on it seeds the quota, funded by a move off shard 0
        # (ADR-145): the entity still holds exactly what it held.
        await _spend_on(limiter, "e1", 1, rpd=1)
        quota = await _balances(repo, "e1", "rpd", 2, clock.now)
        assert sum(b for b in quota if b is not None) == 500_000 - 101_000


async def _raise_to(repo, entity_id: str, width: int) -> None:
    count = 1
    while count < width:
        assert await repo.raise_shards(entity_id, RESOURCE, count) == 2 * count
        count *= 2


def _moves_a_return(body: dict[str, Any]) -> bool:
    """A ``TransactWriteItems`` made only of fill-instant returns: a refund after a raise."""
    return all(
        "Update" in item and ":zd0" in item["Update"]["ExpressionAttributeValues"]
        for item in body["TransactItems"]
    )


class TestAReturnFollowsTheRaise:
    """A refund lands where the raise left the room its debit made (#857).

    A raise leaves a shard at most one new share and moves the rest of its
    balance to the shard it splits off. A refund sent to the original shard
    alone found it full and was capped away: 400 tokens of 400 lost.
    """

    async def test_a_rollback_after_a_raise_restores_the_total(self, limiter, clock) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        with pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 400}):
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                raise RuntimeError("abort")
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500_000, 499_000]

    @pytest.mark.parametrize("width", [2, 4, 8, 16, 32])
    async def test_a_rollback_leaves_every_shard_as_if_the_lease_never_was(
        self, limiter, clock, width
    ) -> None:
        # `ctl` is spent and raised the same way and never holds the lease.
        repo = limiter._repository
        for entity in ("e1", "ctl"):
            await repo.set_limits(entity, [RPM, TPM], resource=RESOURCE)
            await _spend_on(limiter, entity, 0, rpm=137, tpm=4_321)
        await _raise_to(repo, "ctl", width)
        with pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 613, "tpm": 70_000}):
                await _raise_to(repo, "e1", width)
                raise RuntimeError("abort")
        for name, limit, spent in (("rpm", RPM, 137), ("tpm", TPM, 4_321)):
            balances = await _balances(repo, "e1", name, width, clock.now)
            assert balances == await _balances(repo, "ctl", name, width, clock.now)
            assert sum(b for b in balances if b is not None) == (limit.capacity - spent) * 1000
        for shard in range(width):
            item = await _item(repo, "e1", shard)
            assert item is not None
            assert item["b_rpm_tc"] == {"N": "137000" if shard == 0 else "0"}
            assert item["b_tpm_tc"] == {"N": "4321000" if shard == 0 else "0"}

    async def test_a_refund_never_lifts_a_shard_above_its_share(self, limiter, clock) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        with pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 400}):
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                clock.now += 6_000  # 50 tokens of refill a shard: shard 1 holds 149
                raise RuntimeError("abort")
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500_000, 500_000]

    async def test_a_partial_release_stays_with_its_shard_and_the_shards_split_from_it(
        self, limiter, clock
    ) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [Limit.per_day("tokens", 64)], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, tokens=3)
        assert await repo.raise_shards("e1", RESOURCE, 1) == 2
        await _spend_on(limiter, "e1", 0, tokens=10)
        with pinned_shard(1):
            async with limiter.acquire("e1", RESOURCE, consume={"tokens": 7}) as lease:
                assert await repo.raise_shards("e1", RESOURCE, 2) == 4
                await lease.release(tokens=3)
        # Shard 1 is full at 16, so its 3 go to shard 3; shards 0 and 2 are not its own.
        assert await _balances(repo, "e1", "tokens", 4, clock.now) == [16_000, 16_000, 6_000, 9_000]
        assert (await _item(repo, "e1", 1))["b_tokens_tc"] == {"N": "4000"}

    async def test_a_release_above_the_debit_moves_no_more_than_the_debit(
        self, limiter, clock
    ) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=200)
        async with limiter.acquire("e1", RESOURCE, consume={"rpm": 100}) as lease:
            assert await repo.raise_shards("e1", RESOURCE, 1) == 2
            await lease.release(rpm=300)
        # Shard 1 held 200 and gains the lease's own 100; the other 200 find shard 0 full.
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500_000, 300_000]

    async def test_a_release_of_what_consume_took_follows_the_raise(self, limiter, clock) -> None:
        """``lease.consume()`` is the lease's own debit too (ADR-153)."""
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        async with limiter.acquire("e1", RESOURCE, consume={"rpm": 0}) as lease:
            await lease.consume(rpm=400)
            assert await repo.raise_shards("e1", RESOURCE, 1) == 2
            await lease.release(rpm=400)
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500_000, 500_000]
        assert (await _item(repo, "e1", 0))["b_rpm_tc"] == {"N": "0"}

    async def test_a_release_above_what_the_lease_took_in_all_moves_no_more(
        self, limiter, clock
    ) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=600)
        async with limiter.acquire("e1", RESOURCE, consume={"rpm": 100}) as lease:
            await lease.consume(rpm=200)
            assert await repo.raise_shards("e1", RESOURCE, 1) == 2
            await lease.release(rpm=800)
        # Shard 0 held 100 and fills; of the other 400 only the lease's own 300 follow.
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500_000, 300_000]

    async def test_what_consume_took_after_the_raise_does_not_follow_it(
        self, limiter, clock
    ) -> None:
        """A debit made at two shards was never split: shard 1 lent it nothing."""
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=200)
        async with limiter.acquire("e1", RESOURCE, consume={"rpm": 0}) as lease:
            assert await repo.raise_shards("e1", RESOURCE, 1) == 2
            with pinned_shard(0):
                await lease.consume(rpm=100)
            clock.now += 12_000  # each shard refills 100: [500, 400]
            await lease.release(rpm=50)
        # Shard 0 is full again, so the release is capped there.
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500_000, 400_000]

    async def test_a_release_above_what_consume_took_after_the_raise_stays_on_its_shard(
        self, limiter, clock
    ) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=500)
        async with limiter.acquire("e1", RESOURCE, consume={"rpm": 0}) as lease:
            assert await repo.raise_shards("e1", RESOURCE, 1) == 2
            with pinned_shard(0):
                await lease.consume(rpm=200)
            await lease.release(rpm=400)
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500_000, 0]

    async def test_a_soft_debit_that_never_landed_does_not_follow_the_raise(
        self, limiter, clock, monkeypatch
    ) -> None:
        """A refund of a debit that was not made must find no room to land in."""
        repo = limiter._repository
        soft = Limit.per_minute("tpm", 1000, soft=True)
        await repo.set_limits("e1", [RPM, soft], resource=RESOURCE)
        for _ in range(2):  # create, then learn the image
            await _spend_on(limiter, "e1", 0, rpm=1, tpm=100)

        async def fail(*args, **kwargs):
            raise OSError("no send")

        monkeypatch.setattr(repo, "_debit_fill_pair", fail)
        with pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 1, "tpm": 100}):
                # Now enforced: the balance is real, and the raise splits it.
                await repo.set_limits("e1", [RPM, Limit.per_minute("tpm", 1000)], resource=RESOURCE)
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                assert await _balances(repo, "e1", "tpm", 2, clock.now) == [500_000, 300_000]
                raise RuntimeError("abort")
        # Shard 0 is full and caps it, as before the refund could follow a raise.
        assert await _balances(repo, "e1", "tpm", 2, clock.now) == [500_000, 300_000]

    async def test_what_consume_took_after_a_collapse_and_a_raise_does_not_follow_it(
        self, limiter, clock
    ) -> None:
        """Shard counts compare within one bucket generation only (ADR-157).

        The lease opened at two shards, and so did the ``consume()`` call, but
        a collapse lies between them: the raise after it split nothing the call
        took, though the refund itself follows that collapse.
        """
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=500)
        assert await repo.raise_shards("e1", RESOURCE, 1) == 2
        with pinned_shard(0):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 0}) as lease:
                await repo.collapse_shards("e1", RESOURCE)
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                await lease.consume(rpm=200)
                assert await _balances(repo, "e1", "rpm", 2, clock.now) == [300_000, 0]
                await lease.release(rpm=400)
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500_000, 0]

    async def test_what_consume_took_right_after_a_collapse_follows_the_next_raise(
        self, limiter, clock
    ) -> None:
        """Taken from the one shard the collapse left, and split by the raise after it."""
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        assert await repo.raise_shards("e1", RESOURCE, 1) == 2
        with pinned_shard(0):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 0}) as lease:
                await repo.collapse_shards("e1", RESOURCE)
                await lease.consume(rpm=400)
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500_000, 99_000]
                await lease.release(rpm=400)
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500_000, 499_000]

    async def test_a_rollback_refunds_the_newest_consume_first(self, limiter, clock) -> None:
        """A call made after the raise made its room on shard 0; it takes that room back first.

        Refunded oldest first, the call from before the raise filled it and the
        newer call's refund, an ordinary return on its shard, was capped away.
        """
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        with pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 0}) as lease:
                await lease.consume(rpm=400)
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                with pinned_shard(0):
                    await lease.consume(rpm=100)
                assert await _balances(repo, "e1", "rpm", 2, clock.now) == [400_000, 99_000]
                raise RuntimeError("abort")
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500_000, 499_000]

    async def test_a_rollback_goes_by_the_shard_count_each_call_landed_at(
        self, limiter, clock, monkeypatch
    ) -> None:
        """Two calls overlap, and the one from before the raise gets its reply last.

        The order the calls finished in says nothing about the order their
        debits landed in: reversed, the debit from before the raise was
        refunded first and filled the room the other made on shard 0.
        """
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        with pytest.raises(RuntimeError, match="abort"), pinned_shard(0):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 0}) as lease:
                landed, deliver = asyncio.Event(), asyncio.Event()
                client = await repo._get_client()
                send = client.update_item

                async def delayed(**kwargs):
                    response = await send(**kwargs)
                    if asyncio.current_task() is first:
                        landed.set()
                        await deliver.wait()
                    return response

                monkeypatch.setattr(client, "update_item", delayed)
                first = asyncio.create_task(lease.consume(rpm=400))
                await asyncio.wait_for(landed.wait(), 5)
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                await lease.consume(rpm=100)
                deliver.set()
                await first
                assert [inner.consumed for inner in lease._consumes] == [{"rpm": 100}, {"rpm": 400}]
                assert await _balances(repo, "e1", "rpm", 2, clock.now) == [400_000, 99_000]
                raise RuntimeError("abort")
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500_000, 499_000]

    async def test_a_rollback_goes_by_the_bucket_every_call_debited(self, limiter, clock) -> None:
        """A cascade ends between two calls: only the child's bucket is in both.

        The parent's bucket, at four shards, is in the first call alone. Read
        as where that call landed, it sent the first call's refund ahead of
        the second's, which the child's raise came before.
        """
        repo = limiter._repository
        await repo.create_entity("org")
        await repo.create_entity("e1", parent_id="org", cascade=True)
        for entity in ("org", "e1"):
            await repo.set_limits(entity, [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        await _raise_to(repo, "org", 4)
        with pytest.raises(RuntimeError, match="abort"), pinned_shard(0):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 0}) as lease:
                await lease.consume(rpm=200)
                await repo.set_limits("e1", [RPM], resource=RESOURCE, cascade=False)
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                await lease.consume(rpm=100)
                raise RuntimeError("abort")
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500_000, 499_000]

    async def test_overlapping_calls_of_a_cascade_go_by_the_bucket_that_was_raised(
        self, limiter, clock, monkeypatch
    ) -> None:
        """The parent's shard count is the same for both calls; the child's is not."""
        repo = limiter._repository
        await repo.create_entity("org")
        await repo.create_entity("e1", parent_id="org", cascade=True)
        for entity in ("org", "e1"):
            await repo.set_limits(entity, [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        await _raise_to(repo, "org", 4)
        with pytest.raises(RuntimeError, match="abort"), pinned_shard(0):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 0}) as lease:
                landed, deliver = asyncio.Event(), asyncio.Event()
                admit = lease._admit

                async def delayed(target, amounts):
                    inner = await admit(target, amounts)
                    if amounts["rpm"] == 125:
                        landed.set()
                        await deliver.wait()
                    return inner

                monkeypatch.setattr(lease, "_admit", delayed)
                first = asyncio.create_task(lease.consume(rpm=125))
                await asyncio.wait_for(landed.wait(), 5)
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                await lease.consume(rpm=100)
                deliver.set()
                await first
                # In the order they finished; each counts the child and the parent.
                assert [inner.consumed for inner in lease._consumes] == [{"rpm": 200}, {"rpm": 250}]
                raise RuntimeError("abort")
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500_000, 499_000]

    async def test_a_call_whose_soft_debit_never_landed_is_not_refunded(
        self, limiter, clock, monkeypatch
    ) -> None:
        """Refunded first, a debit that was never made took the room of one that was."""
        repo = limiter._repository
        soft = Limit.per_minute("tpm", 1000, soft=True)
        await repo.set_limits("e1", [RPM, soft], resource=RESOURCE)
        for _ in range(2):  # create, then learn the image
            await _spend_on(limiter, "e1", 0, rpm=1, tpm=100)

        async def fail(*args, **kwargs):
            raise OSError("no send")

        with pytest.raises(RuntimeError, match="abort"), pinned_shard(0):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 1, "tpm": 0}) as lease:
                await lease.consume(rpm=1, tpm=400)
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                monkeypatch.setattr(repo, "_debit_fill_pair", fail)
                await lease.consume(rpm=1, tpm=100)
                # Now enforced: the balance is real.
                await repo.set_limits("e1", [RPM, Limit.per_minute("tpm", 1000)], resource=RESOURCE)
                assert await _balances(repo, "e1", "tpm", 2, clock.now) == [400_000, 0]
                raise RuntimeError("abort")
        # 200 were spent before the lease, and only the 400 it took come back.
        assert await _balances(repo, "e1", "tpm", 2, clock.now) == [500_000, 300_000]

    async def test_a_rollback_counts_only_its_own_lease_toward_what_may_follow(
        self, limiter, clock, monkeypatch
    ) -> None:
        """Each ``consume()`` call is rolled back on its own, with its own debit.

        The lease's soft debit never landed. Counting the call's debit again
        for the lease's own refund let it follow the raise: 100 tokens minted.
        """
        repo = limiter._repository
        soft = Limit.per_minute("tpm", 1000, soft=True)
        await repo.set_limits("e1", [RPM, soft], resource=RESOURCE)
        for _ in range(2):  # create, then learn the image
            await _spend_on(limiter, "e1", 0, rpm=1, tpm=100)
        debit = repo._debit_fill_pair

        async def fail(*args, **kwargs):
            raise OSError("no send")

        monkeypatch.setattr(repo, "_debit_fill_pair", fail)
        with pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 1, "tpm": 100}) as lease:
                monkeypatch.setattr(repo, "_debit_fill_pair", debit)
                await lease.consume(tpm=100)
                await repo.set_limits("e1", [RPM, Limit.per_minute("tpm", 1000)], resource=RESOURCE)
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                assert await _balances(repo, "e1", "tpm", 2, clock.now) == [500_000, 200_000]
                raise RuntimeError("abort")
        # What `consume()` took is back, and nothing else.
        assert await _balances(repo, "e1", "tpm", 2, clock.now) == [500_000, 300_000]

    @pytest.mark.parametrize("warm", [True, False])
    async def test_a_parent_soft_debit_that_never_landed_does_not_follow_the_raise(
        self, limiter, clock, monkeypatch, warm
    ) -> None:
        """The cascade parent's entries know it too, on the parallel and the sequential path."""
        repo = limiter._repository
        soft = Limit.per_minute("tpm", 1000, soft=True)
        await repo.create_entity("org")
        await repo.create_entity("e1", parent_id="org", cascade=True)
        for entity in ("org", "e1"):
            await repo.set_limits(entity, [RPM, soft], resource=RESOURCE)
        for _ in range(2):  # create, then learn the images
            await _spend_on(limiter, "e1", 0, rpm=1, tpm=100)
        if not warm:
            # The child's write goes first, and the parent's follows its answer.
            repo._entity_cache.clear()
            repo._cascade_cache.clear()

        async def fail(*args, **kwargs):
            raise OSError("no send")

        monkeypatch.setattr(repo, "_debit_fill_pair", fail)
        with pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 1, "tpm": 100}):
                for entity in ("org", "e1"):
                    await repo.set_limits(
                        entity, [RPM, Limit.per_minute("tpm", 1000)], resource=RESOURCE
                    )
                    assert await repo.raise_shards(entity, RESOURCE, 1) == 2
                raise RuntimeError("abort")
        for entity in ("org", "e1"):
            assert await _balances(repo, entity, "tpm", 2, clock.now) == [500_000, 300_000]

    async def test_a_shard_in_debt_takes_the_whole_refund(self, limiter, clock) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=600)
        with pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 300}):
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                with pinned_shard(0):
                    async with limiter.acquire("e1", RESOURCE, consume={"rpm": 0}) as other:
                        await other.adjust(rpm=300)
                assert await _balances(repo, "e1", "rpm", 2, clock.now) == [-200_000, 0]
                raise RuntimeError("abort")
        # The debt is room too: none of the refund goes looking for more.
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [100_000, 0]

    async def test_a_refund_that_fits_on_its_own_shard_is_one_more_write(
        self, limiter, clock, monkeypatch
    ) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=600)
        client = await repo._get_client()
        with pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 100}):
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                faults = ReplyFaults(client)
                raise RuntimeError("abort")
        faults.restore()
        # The return pinned on one shard is refused, then sent against two.
        assert [name for name, _body in faults.sends] == ["UpdateItem", "UpdateItem"]
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [400_000, 0]
        assert (await _item(repo, "e1", 0))["b_rpm_tc"] == {"N": "600000"}

    async def test_a_second_raise_under_the_refund_is_planned_again(
        self, limiter, clock, monkeypatch
    ) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        client = await repo._get_client()
        send = client.transact_write_items
        calls = 0

        async def raise_first(**kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                assert await repo.raise_shards("e1", RESOURCE, 2) == 4
            return await send(**kwargs)

        async with limiter.acquire("e1", RESOURCE, consume={"rpm": 300}) as lease:
            assert await repo.raise_shards("e1", RESOURCE, 1) == 2
            monkeypatch.setattr(client, "transact_write_items", raise_first)
            await lease.release(rpm=250)
        # The refund planned for two shards, the second raise, the refund planned for four.
        assert calls == 3
        assert sum(await _balances(repo, "e1", "rpm", 4, clock.now)) == 950_000
        assert (await _item(repo, "e1", 0))["b_rpm_tc"] == {"N": "50000"}

    async def test_a_raise_in_progress_under_the_refund_is_waited_out(
        self, limiter, clock, sleeps, monkeypatch
    ) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        client = await repo._get_client()
        send = client.transact_write_items
        calls = 0

        async def mark_first(**kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                # Another raise takes its marker on the split-off shard.
                await client.update_item(
                    TableName=repo.table_name,
                    Key=_key(repo, "e1", 1),
                    UpdateExpression="SET rx = :d",
                    ExpressionAttributeValues={":d": {"N": str(clock.now + 500)}},
                )
            return await send(**kwargs)

        with pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 400}):
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                monkeypatch.setattr(client, "transact_write_items", mark_first)
                raise RuntimeError("abort")
        # Refused by the marker, then sent once it lapsed: nothing lands under a raise.
        assert calls == 2 and any(wait > 100 for wait in sleeps)
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500_000, 500_000]

    async def test_a_raise_in_progress_on_a_shard_past_a_boundary_is_waited_out(
        self, limiter, clock, sleeps, monkeypatch
    ) -> None:
        """The marker comes first: a re-expression under it is refused (ADR-156)."""
        from zae_limiter import ScheduleEntry

        doubled = RPM.with_schedule((ScheduleEntry("1 * * * *", scale=2.0),))
        repo = limiter._repository
        clock.now = T0 + 55_000
        await repo.set_limits("e1", [doubled], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        client = await repo._get_client()
        reexpress = repo._reexpress_item
        calls = 0

        async def mark_first(*args):
            nonlocal calls
            calls += 1
            if calls == 1:
                # Another raise takes the lease's own shard, and outlives every backoff.
                await client.update_item(
                    TableName=repo.table_name,
                    Key=_key(repo, "e1", 0),
                    UpdateExpression="SET rx = :d",
                    ExpressionAttributeValues={
                        ":d": {"N": str(clock.now + schema.RAISE_MARKER_MS)}
                    },
                )
            return await reexpress(*args)

        with pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 900}):
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                clock.now += 10_000  # across the boundary at T0 + 60 s
                monkeypatch.setattr(repo, "_reexpress_item", mark_first)
                raise RuntimeError("abort")
        # Refused under the marker and waited out; then each shard is
        # re-expressed, and the refund returned.
        assert calls == 3 and any(wait > 1000 for wait in sleeps)
        assert (await _item(repo, "e1", 0))["b_rpm_tc"] == {"N": "1000"}

    async def test_a_collapse_under_the_refund_is_followed(
        self, limiter, clock, monkeypatch
    ) -> None:
        """Shard 0 still holds the debit after a collapse of its own bucket (ADR-157)."""
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        client = await repo._get_client()
        send = client.transact_write_items
        collapsed = False

        async def collapse_first(**kwargs):
            nonlocal collapsed
            if not collapsed and _moves_a_return(kwargs):
                collapsed = True
                await repo.collapse_shards("e1", RESOURCE)
            return await send(**kwargs)

        with pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 400}):
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                monkeypatch.setattr(client, "transact_write_items", collapse_first)
                raise RuntimeError("abort")
        assert collapsed
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [999_000]
        assert (await _item(repo, "e1", 0))["b_rpm_tc"] == {"N": "1000"}

    async def test_a_limit_removed_under_the_refund_drops_it(
        self, limiter, clock, sleeps, monkeypatch
    ) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM, TPM], resource=RESOURCE)
        client = await repo._get_client()
        send = client.transact_write_items
        calls = 0

        async def remove_first(**kwargs):
            nonlocal calls
            calls += 1
            # The limit leaves the entity's config and its buckets.
            await client.update_item(
                TableName=repo.table_name,
                Key=_key(repo, "e1", 0),
                UpdateExpression="REMOVE b_rpm_fi",
            )
            return await send(**kwargs)

        with pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 400}):
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                monkeypatch.setattr(client, "transact_write_items", remove_first)
                raise RuntimeError("abort")
        # The plan is refused, and the next read finds nothing to return to.
        assert calls == 1
        shard0, shard1 = await _item(repo, "e1", 0), await _item(repo, "e1", 1)
        assert "b_rpm_fi" not in shard0 and shard0["b_rpm_tc"] == {"N": "400000"}
        rpm = next(s for s in repo._deserialize_composite_bucket(shard1) if s.limit_name == "rpm")
        assert balance_milli_at(rpm, T0) == 100_000

    async def test_a_refund_that_keeps_losing_is_dropped(
        self, limiter, clock, sleeps, monkeypatch
    ) -> None:
        from botocore.exceptions import ClientError

        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        client = await repo._get_client()
        calls = 0

        async def lose(**kwargs):
            nonlocal calls
            calls += 1
            raise ClientError(
                {
                    "Error": {"Code": "TransactionCanceledException", "Message": "cancelled"},
                    "CancellationReasons": [{"Code": "None"}, {"Code": "TransactionConflict"}],
                },
                "TransactWriteItems",
            )

        with pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 400}):
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                monkeypatch.setattr(client, "transact_write_items", lose)
                raise RuntimeError("abort")
        # Never more attempts than the bound, and nothing half-applied.
        assert calls == 8
        assert await _balances(repo, "e1", "rpm", 2, T0) == [500_000, 100_000]
        assert (await _item(repo, "e1", 0))["b_rpm_tc"] == {"N": "400000"}

    async def test_a_debit_landing_under_the_plan_does_not_send_it_again(
        self, limiter, clock, monkeypatch
    ) -> None:
        # The refund is an `ADD`, so a hot shard's own writes never refuse it.
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        client = await repo._get_client()
        send = client.transact_write_items
        calls = 0

        async def debit_first(**kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                await _spend_on(limiter, "e1", 0, rpm=20)
                await _spend_on(limiter, "e1", 1, rpm=5)
            return await send(**kwargs)

        with pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 400}):
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                monkeypatch.setattr(client, "transact_write_items", debit_first)
                raise RuntimeError("abort")
        assert calls == 1
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [480_000, 495_000]

    async def test_room_another_refund_took_is_planned_again(
        self, limiter, clock, monkeypatch
    ) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        client = await repo._get_client()
        send = client.transact_write_items
        calls = 0
        abort = RuntimeError("abort")
        other = limiter.acquire("e1", RESOURCE, consume={"rpm": 300})
        await other.__aenter__()

        async def other_refund_first(**kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                assert not await other.__aexit__(RuntimeError, abort, None)
            return await send(**kwargs)

        with pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 300}):
                # 400 stays on shard 0, whose share is 500: both refunds plan 100 for it.
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                monkeypatch.setattr(client, "transact_write_items", other_refund_first)
                raise abort
        assert calls == 3
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500_000, 500_000]
        assert (await _item(repo, "e1", 0))["b_rpm_tc"] == {"N": "0"}

    async def test_a_lost_reply_does_not_apply_the_refund_twice(self, limiter, clock) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=100)
        faults = ReplyFaults(await repo._get_client(), idempotent_transactions=True)
        with pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 600}):
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                faults.lose("TransactWriteItems", match=_moves_a_return)
                raise RuntimeError("abort")
        faults.restore()
        # The SDK sends it again under the same token, which DynamoDB answers unapplied.
        first, resent = faults.tokens(_moves_a_return)
        assert first is not None and first == resent
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500_000, 400_000]
        assert (await _item(repo, "e1", 0))["b_rpm_tc"] == {"N": "100000"}

    async def test_a_refund_that_fails_for_another_reason_is_not_planned_again(
        self, limiter, clock, caplog
    ) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=100)
        faults = ReplyFaults(await repo._get_client())
        with pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 600}):
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                faults.lose(
                    "TransactWriteItems", match=_moves_a_return, status=500, land=False, times=99
                )
                raise RuntimeError("abort")
        faults.restore()
        # Every send is the SDK's own, under one token: no second plan was made.
        assert len(set(faults.tokens(_moves_a_return))) == 1
        assert "Failed to return a fill instant on rollback" in caplog.text
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [300_000, 0]

    async def test_a_shard_that_was_swept_is_passed_over(self, limiter, clock) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=100)
        client = await repo._get_client()
        with pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 600}):
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                await client.delete_item(TableName=repo.table_name, Key=_key(repo, "e1", 1))
                raise RuntimeError("abort")
        # Shard 0 takes what its share holds; the usage counter still goes back.
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [500_000, None]
        assert (await _item(repo, "e1", 0))["b_rpm_tc"] == {"N": "100000"}

    async def test_a_bucket_replaced_under_the_refund_is_left_alone(
        self, limiter, clock, monkeypatch
    ) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        client = await repo._get_client()
        send = client.transact_write_items
        replaced: dict[int, dict[str, Any]] = {}

        async def replace_first(**kwargs):
            if not replaced:
                for shard in range(2):
                    item = await _item(repo, "e1", shard)
                    assert item is not None
                    item[schema.BUCKET_FIELD_SGEN] = {"N": str(clock.now + 1)}
                    await client.put_item(TableName=repo.table_name, Item=item)
                    replaced[shard] = item
            return await send(**kwargs)

        with pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 600}):
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                monkeypatch.setattr(client, "transact_write_items", replace_first)
                raise RuntimeError("abort")
        assert replaced
        assert [await _item(repo, "e1", shard) for shard in range(2)] == [replaced[0], replaced[1]]

    async def test_a_schedule_boundary_since_the_raise_is_applied_first(
        self, limiter, clock
    ) -> None:
        from zae_limiter import ScheduleEntry

        # Minute 1 of every hour runs at twice the rate; T0 is on the hour.
        doubled = RPM.with_schedule((ScheduleEntry("1 * * * *", scale=2.0),))
        repo = limiter._repository
        clock.now = T0 + 55_000
        await repo.set_limits("e1", [doubled], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        with pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 900}):
                assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                clock.now += 10_000  # 5 s at 500/min a shard, then 5 s at 1000/min
                raise RuntimeError("abort")
        # Shard 0 held 99 and shard 1 nothing; each gained 125. Shard 0's share
        # of 1000 takes 776 of the refund and shard 1 the other 124.
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [1_000_000, 249_000]

    async def test_a_raise_after_a_collapse_is_followed_from_one_shard(
        self, limiter, clock
    ) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        assert await repo.raise_shards("e1", RESOURCE, 1) == 2
        with pytest.raises(RuntimeError, match="abort"):
            with pinned_shard(0):
                async with limiter.acquire("e1", RESOURCE, consume={"rpm": 400}):
                    await repo.collapse_shards("e1", RESOURCE)
                    assert await repo.raise_shards("e1", RESOURCE, 1) == 2
                    raise RuntimeError("abort")
        assert sum(await _balances(repo, "e1", "rpm", 2, clock.now)) == 999_000


class TestTheSyncTwinFollowsTheRaise:
    """The generated ``SyncRepository`` spreads a refund the same way (#857)."""

    def test_a_rollback_leaves_every_shard_as_if_the_lease_never_was(self, sync_repository) -> None:
        from zae_limiter import SyncRateLimiter

        repo = sync_repository
        repo._now_ms = lambda: T0
        sync_limiter = SyncRateLimiter(repository=repo)
        repo.set_limits("e1", [RPM], resource=RESOURCE)
        with sync_limiter.acquire("e1", RESOURCE, consume={"rpm": 1}):
            pass
        with pytest.raises(RuntimeError, match="abort"):
            with sync_limiter.acquire("e1", RESOURCE, consume={"rpm": 400}):
                assert repo.raise_shards("e1", RESOURCE, 1) == 2
                assert repo.raise_shards("e1", RESOURCE, 2) == 4
                raise RuntimeError("abort")
        items = [repo._read_bucket_item("e1", RESOURCE, shard) for shard in range(4)]
        # 999 split 1 -> 2 -> 4 with no lease open: [500, 499], then halves.
        assert [balance_milli(repo, item, "rpm", T0) for item in items] == [
            250_000,
            250_000,
            250_000,
            249_000,
        ]
        assert items[0]["b_rpm_tc"] == {"N": "1000"}

    def test_a_rollback_refunds_the_call_made_after_the_raise_first(self, sync_repository) -> None:
        from zae_limiter import SyncRateLimiter

        repo = sync_repository
        repo._now_ms = lambda: T0
        sync_limiter = SyncRateLimiter(repository=repo)
        repo.set_limits("e1", [RPM], resource=RESOURCE)
        with sync_limiter.acquire("e1", RESOURCE, consume={"rpm": 1}):
            pass
        with pytest.raises(RuntimeError, match="abort"), pinned_shard(0):
            with sync_limiter.acquire("e1", RESOURCE, consume={"rpm": 0}) as lease:
                lease.consume(rpm=400)
                assert repo.raise_shards("e1", RESOURCE, 1) == 2
                lease.consume(rpm=100)
                raise RuntimeError("abort")
        items = [repo._read_bucket_item("e1", RESOURCE, shard) for shard in range(2)]
        assert [balance_milli(repo, item, "rpm", T0) for item in items] == [500_000, 499_000]

    @pytest.mark.parametrize("exit_by", ["rollback", "release"])
    def test_a_soft_debit_that_never_landed_is_not_returned(
        self, sync_repository, monkeypatch, exit_by
    ) -> None:
        from zae_limiter import SyncRateLimiter

        repo = sync_repository
        repo._now_ms = lambda: T0
        sync_limiter = SyncRateLimiter(repository=repo)
        repo.set_limits("e1", [RPM, Limit.per_minute("tpm", 1000, soft=True)], resource=RESOURCE)
        for _ in range(2):  # create, then learn the image
            with sync_limiter.acquire("e1", RESOURCE, consume={"rpm": 1, "tpm": 100}):
                pass
        before = repo._read_bucket_item("e1", RESOURCE, 0)

        def fail(*args, **kwargs):
            raise OSError("no send")

        with pytest.raises(RuntimeError, match="done"), pinned_shard(0):
            with sync_limiter.acquire("e1", RESOURCE, consume={"rpm": 1, "tpm": 0}) as lease:
                monkeypatch.setattr(repo, "_debit_fill_pair", fail)
                lease.consume(tpm=100)
                if exit_by == "rollback":
                    raise RuntimeError("done")
                lease.release(tpm=100)
            raise RuntimeError("done")
        after = repo._read_bucket_item("e1", RESOURCE, 0)
        assert after["b_tpm_fi"] == before["b_tpm_fi"]
        assert after["b_tpm_tc"] == before["b_tpm_tc"]


class TestThePlanOfAReturn:
    """``shard_return``: which shards a refund spans, and what each takes."""

    def test_the_shards_split_from_one_are_filled_in_the_raises_order(self) -> None:
        # 1 -> 2 moves shard 0's excess to shard 1; 2 -> 4 moves it on to 2 and 3.
        assert shard_return.fill_order(0, 1, 4) == [0, 2, 1, 3]
        assert shard_return.fill_order(0, 1, 8) == [0, 4, 2, 6, 1, 5, 3, 7]
        assert shard_return.fill_order(1, 2, 8) == [1, 5, 3, 7]
        assert shard_return.fill_order(2, 3, 6) == [2, 5]

    @pytest.mark.parametrize("old, new", [(1, 3), (2, 1), (0, 4), (4, 24), (4, 4)])
    def test_counts_no_raise_leaves_span_only_the_shard_itself(self, old, new) -> None:
        assert shard_return.fill_order(0, old, new) == [0]

    def test_the_shard_itself_is_filled_first_then_the_rest_in_order(self) -> None:
        rooms = {0: 100, 2: 0, 1: 250, 3: 500}
        assert shard_return.plan_return(rooms, 0, owed=400, follows=400) == {0: 100, 1: 250, 3: 50}

    def test_what_no_shard_has_room_for_stays_on_the_shard_itself(self) -> None:
        assert shard_return.plan_return({0: 10, 1: 20}, 0, owed=100, follows=100) == {0: 80, 1: 20}

    def test_no_more_than_the_debit_follows(self) -> None:
        assert shard_return.plan_return({0: 0, 1: 500}, 0, owed=300, follows=100) == {
            0: 200,
            1: 100,
        }
        assert shard_return.plan_return({0: 0, 1: 500}, 0, owed=300, follows=0) == {0: 300}

    def test_a_shard_in_debt_takes_the_whole_return(self) -> None:
        assert shard_return.plan_return({0: 900, 1: 500}, 0, owed=300, follows=300) == {0: 300}


class TestTheRaiseGivesUp:
    async def test_a_live_marker_held_by_another_raise_leaves_the_count(
        self, limiter, clock
    ) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key=_key(repo, "e1", 0),
            **shard_raise.marker_write(clock.now + 500, clock.now),
        )
        assert await repo.raise_shards("e1", RESOURCE, 1) == 1
        assert await _item(repo, "e1", 1) is None
        # Once it lapses, the raise lands.
        clock.now += 501
        assert await repo.raise_shards("e1", RESOURCE, 1) == 2

    async def test_a_raise_from_a_count_a_collapse_lowered_is_refused_and_learns(
        self, limiter, clock
    ) -> None:
        """ADR-157: shard 0 stores 1, this process believes 4: nothing is raised.

        The count it believes is an earlier generation's, as a collapse leaves
        it.
        """
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        current = int((await _item(repo, "e1", 0))[schema.BUCKET_FIELD_SGEN]["N"])
        repo._adopt_bucket_generation("e1", RESOURCE, 4, current - 1)
        assert await repo.raise_shards("e1", RESOURCE, 4) == 1
        assert repo._bucket_generations[(repo._namespace_id, "e1", RESOURCE)] == current
        assert (await _item(repo, "e1", 0))["shard_count"]["N"] == "1"
        assert await _item(repo, "e1", 1) is None
        assert schema.BUCKET_FIELD_RAISE not in (await _item(repo, "e1", 0) or {})

    async def test_a_cancelled_transaction_removes_its_own_markers(self, limiter, clock) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        client = await repo._get_client()
        # A disable fan-out landing between the marker and the transaction is
        # not held off by the marker: the raise is pinned on it instead.
        real = client.transact_write_items

        async def disable_first(**kwargs):
            await client.update_item(
                TableName=repo.table_name,
                Key=_key(repo, "e1", 0),
                UpdateExpression="SET disabled = :t",
                ExpressionAttributeValues={":t": {"BOOL": True}},
            )
            return await real(**kwargs)

        client.transact_write_items = disable_first
        try:
            assert await repo.raise_shards("e1", RESOURCE, 1) == 1
        finally:
            client.transact_write_items = real
        item = await _item(repo, "e1", 0)
        assert item is not None and schema.BUCKET_FIELD_RAISE not in item
        assert await _item(repo, "e1", 1) is None

    async def test_a_larger_stored_count_is_adopted_without_writing(self, limiter, clock) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        assert await repo.raise_shards("e1", RESOURCE, 1) == 2
        # A client still holding count 1 asks again: the stored 2 wins.
        assert await repo.raise_shards("e1", RESOURCE, 1) == 2
        assert await _item(repo, "e1", 2) is None


class TestMissingShards:
    async def test_a_missing_shard_is_created_empty_with_its_split(self, limiter, clock) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        assert await repo.raise_shards("e1", RESOURCE, 1) == 2
        client = await repo._get_client()
        await client.delete_item(TableName=repo.table_name, Key=_key(repo, "e1", 1))  # swept
        before = await _balances(repo, "e1", "rpm", 2, clock.now)
        assert await repo.raise_shards("e1", RESOURCE, 2) == 4
        after = await _balances(repo, "e1", "rpm", 4, clock.now)
        assert after[1] == 0 and after[3] == 0
        assert sum(after) == sum(b for b in before if b is not None)

    async def test_the_client_creates_a_swept_shard_empty(self, limiter, clock) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        assert await repo.raise_shards("e1", RESOURCE, 1) == 2
        client = await repo._get_client()
        await client.delete_item(TableName=repo.table_name, Key=_key(repo, "e1", 1))
        with pytest.raises(RateLimitExceeded):
            await _spend_on(limiter, "e1", 1, rpm=1)
        item = await _item(repo, "e1", 1)
        assert item is not None
        z = int(item[bucket_attr("rpm", BUCKET_FIELD_FI)]["N"])
        assert fi.balance_milli(z, clock.now, fi.ShardParams(1_000_000, 1_000_000, 60_000, 2)) == 0

    async def test_a_swept_shard_0_is_created_empty_by_a_client_that_knows_no_sibling(
        self, limiter, clock
    ) -> None:
        """ADR-156: created full only when no shard of the bucket exists.

        Shard 0 is swept by its TTL while shard 1 lives. A client with a cold
        cache knows of no other shard and used to create shard 0 full, at a
        count of 1: 1496 admitted against 1000 (#821's verification).
        """
        slow = Limit.custom("rpm", 1000, refill_amount=1, refill_period_seconds=86_400)
        repo = limiter._repository
        await repo.set_limits("e1", [slow], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        assert await repo.raise_shards("e1", RESOURCE, 1) == 2  # 500 and 499
        client = await repo._get_client()
        await client.delete_item(TableName=repo.table_name, Key=_key(repo, "e1", 0))  # swept
        cold = await Repository.open(stack="test-rate-limits")
        cold._now_ms = lambda: clock.now
        try:
            with pytest.raises(RateLimitExceeded):  # created empty
                async with RateLimiter(repository=cold).acquire("e1", RESOURCE, consume={"rpm": 5}):
                    pass
        finally:
            await cold.close()
        item = await _item(repo, "e1", 0)
        assert item is not None and item["shard_count"]["N"] == "2"
        assert await _balances(repo, "e1", "rpm", 2, clock.now) == [0, 499_000]

    async def test_a_new_bucket_asks_once_and_is_created_full(self, limiter, clock) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        asked: list[tuple[str, str]] = []
        real = repo.sibling_shard_count

        async def spy(entity_id: str, resource: str) -> int | None:
            asked.append((entity_id, resource))
            return await real(entity_id, resource)

        repo.sibling_shard_count = spy
        await _spend_on(limiter, "e1", 0, rpm=1)
        await _spend_on(limiter, "e1", 0, rpm=1)
        assert asked == [("e1", RESOURCE)]  # the create only
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [998_000]

    async def test_a_sibling_swept_since_the_index_listed_it_floors_the_count(
        self, limiter, clock
    ) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        assert await repo.raise_shards("e1", RESOURCE, 1) == 2
        assert await repo.raise_shards("e1", RESOURCE, 2) == 4
        client = await repo._get_client()
        real_get = client.get_item

        async def gone(**kwargs: Any) -> Any:
            if kwargs.get("ProjectionExpression") == "shard_count":
                return {}  # deleted between the Query and this read
            return await real_get(**kwargs)

        client.get_item = gone
        try:
            assert await repo.sibling_shard_count("e1", RESOURCE) == 4  # shard 3 exists
        finally:
            client.get_item = real_get


P_WCU = fi.ShardParams(1_000_000, 1_000_000, 1_000, 1)


async def _drain_wcu(repo, entity_id: str, now_ms: int, *, full: bool = False) -> None:
    """Empty every shard's ``wcu`` at ``now_ms`` (the next write raises), or fill it."""
    client = await repo._get_client()
    value = fi.created_full(now_ms, P_WCU) if full else fi.created_empty(now_ms, P_WCU)
    for shard in range(schema.MAX_SHARD_COUNT):
        if await _item(repo, entity_id, shard) is None:
            continue
        await client.update_item(
            TableName=repo.table_name,
            Key=_key(repo, entity_id, shard),
            UpdateExpression="SET #w = :w",
            ExpressionAttributeNames={"#w": bucket_attr(schema.WCU_LIMIT_NAME, BUCKET_FIELD_FI)},
            ExpressionAttributeValues={":w": {"N": str(value)}},
        )
        if not full:
            mark_wcu_hot(repo, entity_id, RESOURCE, shard)


class TestDoublingsNeverOverAdmit:
    """The 2026-11-06 review's reproductions: 1252, 1402 and 1902 against 1000.

    The clock is frozen, so no refill accrues and ADR-153's bound is the
    capacity itself: every token admitted across the walk came from the
    bucket's 1000, however the doublings fall.
    """

    @pytest.mark.parametrize(
        ("raises", "spend_before"),
        [(1, 500), (2, 250), (5, 0)],
        ids=["one-doubling-half-spent", "two-doublings", "walk-to-32"],
    )
    async def test_admitted_never_exceeds_capacity(
        self, limiter, clock, raises, spend_before
    ) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        admitted = 0
        if spend_before:
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": spend_before}):
                admitted += spend_before
        else:
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 1}):
                admitted += 1
        count = 1
        while count < 2**raises:  # each write raises
            await _drain_wcu(repo, "e1", clock.now)
            try:
                async with limiter.acquire("e1", RESOURCE, consume={"rpm": 5}):
                    admitted += 5
            except RateLimitExceeded:
                pass
            shard0 = await _item(repo, "e1", 0)
            assert shard0 is not None
            count = int(shard0["shard_count"]["N"])
        assert count == 2**raises
        await _drain_wcu(repo, "e1", clock.now, full=True)
        misses = 0
        while misses < 4 * count:  # then spend what every shard holds
            try:
                async with limiter.acquire("e1", RESOURCE, consume={"rpm": 5}):
                    admitted += 5
                misses = 0
            except RateLimitExceeded:
                misses += 1
        assert admitted <= RPM.capacity
        # Every shard was drawn down to (nearly) nothing: the walk spent the bucket.
        balances = await _balances(repo, "e1", "rpm", count, clock.now)
        assert admitted + sum(b for b in balances if b is not None) // 1000 == RPM.capacity


async def _hold(repo, entity_id: str, shard: int, deadline_ms: int, now_ms: int) -> None:
    """Stamp a raise marker on one shard, as another raise's first step does."""
    client = await repo._get_client()
    await client.update_item(
        TableName=repo.table_name,
        Key=_key(repo, entity_id, shard),
        **shard_raise.marker_write(deadline_ms, now_ms),
    )


@pytest.fixture
def sleeps(monkeypatch, clock):
    """``asyncio.sleep`` advances the clock instead of waiting; records each wait in ms."""
    import asyncio

    real = asyncio.sleep
    waited: list[int] = []

    async def fake(seconds, *args, **kwargs):
        ms = int(seconds * 1000)
        if ms:
            waited.append(ms)
            clock.now += ms + 1
        await real(0)

    monkeypatch.setattr(asyncio, "sleep", fake)
    return waited


class TestWritersAndTheMarker:
    """Every write that moves a fill instant refuses a live marker; an expired one is ignored."""

    async def test_the_fast_path_answers_contended_then_admits(self, limiter, clock) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        for _ in range(2):  # create, then learn the image
            await _spend_on(limiter, "e1", 0, rpm=1)
        await _hold(repo, "e1", 0, clock.now + 1_000, clock.now)
        with pytest.raises(RateLimitExceeded) as caught:
            await _spend_on(limiter, "e1", 0, rpm=1)
        assert caught.value.contended
        clock.now += 1_001
        await _spend_on(limiter, "e1", 0, rpm=1)

    async def test_the_slow_path_answers_contended(self, limiter, clock) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        await _hold(repo, "e1", 0, clock.now + 1_000, clock.now)
        repo._fill_images.clear()
        limiter._speculative_writes = False
        try:
            with pytest.raises(RateLimitExceeded) as caught:
                await _spend_on(limiter, "e1", 0, rpm=1)
        finally:
            limiter._speculative_writes = True
        assert caught.value.contended
        before = await _balances(repo, "e1", "rpm", 1, clock.now)
        assert before == [RPM.capacity * 1000 - 1000]  # nothing written

    async def test_a_debit_waits_the_raise_out(self, limiter, clock, sleeps) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        async with limiter.acquire("e1", RESOURCE, consume={"rpm": 1}) as lease:
            await _hold(repo, "e1", 0, clock.now + 700, clock.now)
            await lease.adjust(rpm=10)
        assert sleeps and sleeps[0] <= 700
        # Full again by the time the raise lapsed (1 token per 60 ms): the
        # debit lands after the wait, at that instant.
        assert (await _balances(repo, "e1", "rpm", 1, clock.now))[0] == (
            RPM.capacity * 1000 - 10_000
        )

    async def test_the_param_sync_waits_the_raise_out(self, limiter, clock, sleeps) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        await _hold(repo, "e1", 0, clock.now + 700, clock.now)
        await repo.set_limits("e1", [Limit.per_minute("rpm", 500)], resource=RESOURCE)
        assert sleeps
        item = await _item(repo, "e1", 0)
        assert item is not None and item[bucket_attr("rpm", schema.BUCKET_FIELD_CP)] == {
            "N": "500000"
        }

    async def test_a_reset_waits_the_raise_out(self, limiter, clock, sleeps) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=300)
        await _hold(repo, "e1", 0, clock.now + 700, clock.now)
        await repo.reset_bucket("e1", RESOURCE)
        assert sleeps
        assert (await _balances(repo, "e1", "rpm", 1, clock.now))[0] == RPM.capacity * 1000

    async def test_a_return_waits_the_raise_out(self, limiter, clock, sleeps) -> None:
        # Re-sent from what the raise left (ADR-155), not dropped.
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        async with limiter.acquire("e1", RESOURCE, consume={"rpm": 50}) as lease:
            await _hold(repo, "e1", 0, clock.now + 700, clock.now)
            await lease.release(rpm=50)
        assert sleeps and sleeps[0] <= 700
        assert (await _balances(repo, "e1", "rpm", 1, clock.now))[0] == RPM.capacity * 1000

    async def test_the_consumption_only_retry_refuses_a_live_marker(self, limiter, clock) -> None:
        from botocore.exceptions import ClientError

        repo = limiter._repository
        await repo.set_limits("e1", [RPM, QUOTA], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1, rpd=1)
        client = await repo._get_client()
        await _hold(repo, "e1", 0, clock.now + 1_000, clock.now)
        live = repo.build_composite_retry("e1", RESOURCE, {"rpd": 1_000}, now_ms=clock.now)
        with pytest.raises(ClientError, match="ConditionalCheckFailed"):
            await client.update_item(**live["Update"])
        clock.now += 1_001  # the marker lapsed
        expired = repo.build_composite_retry("e1", RESOURCE, {"rpd": 1_000}, now_ms=clock.now)
        await client.update_item(**expired["Update"])
        item = await _item(repo, "e1", 0)
        assert item is not None and item[bucket_attr("rpd", schema.BUCKET_FIELD_TK)] == {
            "N": str(QUOTA.capacity * 1000 - 2_000)
        }

    async def test_a_re_expression_refuses_a_live_marker(self, limiter, clock) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        await _hold(repo, "e1", 0, clock.now + 1_000, clock.now)
        clock.now += 500
        item = await _item(repo, "e1", 0)
        assert item is not None
        xi = item[schema.BUCKET_FIELD_XI]
        await repo._reexpress_item("e1", RESOURCE, 0, item, clock.now)
        assert (await _item(repo, "e1", 0) or {})[schema.BUCKET_FIELD_XI] == xi  # refused
        clock.now += 501  # the marker lapsed
        item = await _item(repo, "e1", 0)
        assert item is not None
        await repo._reexpress_item("e1", RESOURCE, 0, item, clock.now)
        assert (await _item(repo, "e1", 0) or {})[schema.BUCKET_FIELD_XI] == {"N": str(clock.now)}

    async def test_the_aggregator_refill_refuses_a_live_marker(self, limiter, clock) -> None:
        import boto3

        from zae_limiter_aggregator.processor import aggregate_bucket_states, try_refill_bucket

        repo = limiter._repository
        await repo.set_limits("e1", [RPM, QUOTA], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1, rpd=10)
        midnight = T0 - T0 % 86_400_000 + 86_400_000
        clock.now = midnight + 5_000
        table = boto3.resource("dynamodb", region_name="us-east-1").Table(repo.table_name)

        async def record() -> dict[str, Any]:
            item = await _item(repo, "e1", 0)
            return {"eventName": "MODIFY", "dynamodb": {"NewImage": item, "OldImage": item}}

        await _hold(repo, "e1", 0, clock.now + 1_000, clock.now)
        state = next(iter(aggregate_bucket_states([await record()]).values()))
        assert not try_refill_bucket(table, state, clock.now)
        clock.now += 1_001
        assert try_refill_bucket(table, state, clock.now)  # the quota's midnight reset


class TestARaiseUnderLoad:
    async def test_a_raise_lands_while_another_task_keeps_writing(self, limiter, clock) -> None:
        """Stepped race: a writer keeps acquiring while the raise runs. The raise
        holds its writes off with the marker, lands, and nothing is lost."""
        import asyncio

        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        admitted = 1
        stop = asyncio.Event()

        async def writer() -> None:
            nonlocal admitted
            while not stop.is_set():
                try:
                    async with limiter.acquire("e1", RESOURCE, consume={"rpm": 3}):
                        admitted += 3
                except RateLimitExceeded:
                    pass
                await asyncio.sleep(0)

        task = asyncio.create_task(writer())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        raised = await repo.raise_shards("e1", RESOURCE, 1)
        for _ in range(5):
            await asyncio.sleep(0)
        stop.set()
        await task
        assert raised == 2
        balances = await _balances(repo, "e1", "rpm", 2, clock.now)
        assert admitted * 1000 + sum(b for b in balances if b is not None) == RPM.capacity * 1000


def _image(shard_count: int = 1, **extra: Any) -> dict[str, Any]:
    """A wire-format shard holding ``rpm`` as a fill instant, as a marker write returns it."""
    params = fi.ShardParams(1_000_000, 1_000_000, 60_000, shard_count)
    item: dict[str, Any] = {
        "PK": {"S": "ns/BUCKET#e1#gpt-4#0"},
        "SK": {"S": "#STATE"},
        "shard_count": {"N": str(shard_count)},
        "rf": {"N": str(T0)},
        "xi": {"N": str(T0)},
        "rx": {"N": str(T0 + 2_000)},
        "b_rpm_cp": {"N": "1000000"},
        "b_rpm_ra": {"N": "1000000"},
        "b_rpm_rp": {"N": "60000"},
        "b_rpm_tc": {"N": "0"},
        "b_rpm_fi": {"N": str(fi.created_full(T0, params))},
        "b_wcu_cp": {"N": "1000000"},
        "b_wcu_ra": {"N": "1000000"},
        "b_wcu_rp": {"N": "1000"},
        "b_wcu_fi": {"N": str(T0 * 1_000_000)},
    }
    item.update(extra)
    return item


def _plan(images, old_count=1):
    return shard_raise.plan_raise("t", "ns", "e1", "gpt-4", images, old_count, T0, T0 + 2_000)


class TestThePlanner:
    """`shard_raise.plan_raise`, pure: what it refuses to raise, and how it reads a shard."""

    def test_no_shard_is_nothing_to_raise(self) -> None:
        assert _plan({0: None}) is None

    def test_a_larger_stored_count_is_left_alone(self) -> None:
        assert _plan({0: _image(shard_count=2)}) is None

    def test_shards_with_two_owners_are_left_to_the_move(self) -> None:
        """ADR-150: a move's fan-out in progress; the owner check could match one only."""
        images = {
            0: _image(2, pgen={"N": "1"}, pinc={"S": "a"}),
            1: _image(2, pgen={"N": "2"}, pinc={"S": "a"}),
        }
        assert _plan(images, old_count=2) is None

    def test_a_quota_only_bucket_is_not_raised_here(self) -> None:
        image = _image()
        for field in ("cp", "ra", "rp", "tc", "fi"):
            image.pop(f"b_rpm_{field}")
        image.update(
            {
                "b_q_tk": {"N": "5000"},
                "b_q_cp": {"N": "10000"},
                "b_q_ra": {"N": "0"},
                "b_q_rp": {"N": "1000"},
                "b_q_rsched": {"S": "1m0h0"},
            }
        )
        assert not shard_raise.holds_dripping(image)
        assert _plan({0: image}) is None

    def test_a_limit_with_a_reset_beside_a_rate_is_not_dripping(self) -> None:
        """A corrupt shape (ADR-137 rejects it) reads as the aggregator reads it."""
        assert not shard_raise.holds_dripping(_image(b_rpm_rsched={"S": "1m0h0"}))
        assert not shard_raise.holds_dripping(_image(rsched={"S": "1m0h0"}))
        assert shard_raise.holds_dripping(_image(rsched={"S": "1m0h0"}, b_rpm_rsched={"S": "-"}))
        assert not shard_raise.holds_dripping(None)

    def test_a_lagging_count_is_trimmed_to_the_raised_share(self) -> None:
        """A shard left at a lower count holds a larger share: trimmed first, never moved whole."""
        lagging = _image(shard_count=1)  # full at the old count: 1000
        plan = _plan({0: _image(shard_count=2), 1: lagging}, old_count=2)
        assert plan is not None
        put = next(
            item["Put"]["Item"]
            for item in plan.transact_items
            if "Put" in item and item["Put"]["Item"]["PK"]["S"].endswith("#3")
        )
        quarter = fi.ShardParams(1_000_000, 1_000_000, 60_000, 4)
        z = int(put["b_rpm_fi"]["N"])
        assert fi.balance_milli(z, T0, quarter) == 250_000  # one new share, the rest trimmed

    def test_a_limit_with_nothing_to_express_is_left_off(self) -> None:
        """A dripping limit missing its `rp` (corrupt) is neither split nor copied."""
        image = _image()
        image.pop("b_rpm_rp")
        image["b_tpm_cp"] = {"N": "1000"}
        image["b_tpm_ra"] = {"N": "1000"}
        image["b_tpm_rp"] = {"N": "60000"}
        image["b_tpm_tk"] = {"N": "500"}
        plan = _plan({0: image})
        assert plan is not None
        put = next(item["Put"]["Item"] for item in plan.transact_items if "Put" in item)
        assert "b_rpm_fi" not in put and "b_tpm_fi" in put

    def test_a_legacy_quota_beside_a_dripping_limit_is_frozen(self) -> None:
        image = _image(
            b_q_tk={"N": "5000"},
            b_q_cp={"N": "10000"},
            b_q_ra={"N": "0"},
            b_q_rp={"N": "1000"},
            b_q_rsched={"S": "1m0h0"},
        )
        plan = _plan({0: image})
        assert plan is not None
        update = plan.transact_items[0]["Update"]
        assert "b_q_gc" in update["ExpressionAttributeNames"].values()
        assert "if_not_exists" in update["UpdateExpression"]
        put = next(item["Put"]["Item"] for item in plan.transact_items if "Put" in item)
        assert not any(attr.startswith("b_q_") for attr in put)

    def test_a_corrupt_limit_is_neither_split_nor_copied(self) -> None:
        """A dripping limit with no capacity, or a fill instant that is no number."""
        image = _image(b_tpm_cp={"N": "0"}, b_tpm_ra={"N": "1000"}, b_tpm_rp={"N": "60000"})
        image["b_tpm_fi"] = {"N": "5"}
        image["b_spm_cp"] = {"N": "1000"}
        image["b_spm_ra"] = {"N": "1000"}
        image["b_spm_rp"] = {"N": "60000"}
        image["b_spm_fi"] = {"S": "corrupt"}
        plan = _plan({0: image})
        assert plan is not None
        put = next(item["Put"]["Item"] for item in plan.transact_items if "Put" in item)
        assert "b_rpm_fi" in put
        assert "b_tpm_fi" not in put and "b_spm_fi" not in put

    def test_a_shard_with_no_stored_count_reads_as_one(self) -> None:
        image = _image()
        image.pop("shard_count")
        plan = _plan({0: image})
        assert plan is not None
        assert (
            "attribute_not_exists(#sc)" in plan.transact_items[0]["Update"]["ConditionExpression"]
        )

    def test_a_boundary_since_xi_is_applied_before_the_split(self) -> None:
        """Re-expressed window by window first (ADR-155), then split at the instant."""
        from zae_limiter import ScheduleEntry
        from zae_limiter.schedule import encode

        night = (ScheduleEntry(cron="* 0-6 * * *", tz="UTC", scale=0.5),)
        midnight = T0 - T0 % 86_400_000
        xi = midnight + 6 * 3_600_000 + 59 * 60_000  # 06:59, inside the half window
        at = midnight + 7 * 3_600_000 + 30 * 60_000  # 07:30, past it
        half = fi.ShardParams(500_000, 500_000, 60_000, 1)
        image = _image(xi={"N": str(xi)}, rf={"N": str(xi)}, sched={"S": encode(night)[0]})
        image["b_rpm_fi"] = {"N": str(fi.created_empty(xi, half))}  # empty at 06:59
        plan = shard_raise.plan_raise("t", "ns", "e1", "gpt-4", {0: image}, 1, at, at + 2_000)
        assert plan is not None
        kept = int(plan.transact_items[0]["Update"]["ExpressionAttributeValues"][":lf0"]["N"])
        two = fi.ShardParams(1_000_000, 1_000_000, 60_000, 2)
        # One minute at the half rate (250) and thirty at the full one, capped:
        # 500 kept by each side of the split.
        assert fi.balance_milli(kept, at, two) == 500_000


class TestTheClientRaiseGivesUp:
    async def test_at_the_cap_it_warns_once_and_writes_nothing(self, limiter, clock, caplog):
        repo = limiter._repository
        cap = schema.MAX_SHARD_COUNT
        assert await repo.raise_shards("e1", RESOURCE, cap) == cap
        assert await repo.raise_shards("e1", RESOURCE, cap) == cap
        assert caplog.text.count("refusing to raise further") == 1

    async def test_a_contended_marker_leaves_the_count(self, limiter, clock) -> None:
        from botocore.exceptions import ClientError

        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        conflict = ClientError({"Error": {"Code": "TransactionConflictException"}}, "UpdateItem")
        real = repo._update_item_retrying_conflict

        async def busy(client, **kwargs):
            if kwargs.get("ExpressionAttributeNames", {}).get("#rx") and "SET #rx" in kwargs.get(
                "UpdateExpression", ""
            ):
                raise conflict
            return await real(client, **kwargs)

        repo._update_item_retrying_conflict = busy
        assert await repo.raise_shards("e1", RESOURCE, 1) == 1
        assert await _item(repo, "e1", 1) is None

    async def test_an_empty_plan_removes_the_markers(self, limiter, clock) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [QUOTA], resource=RESOURCE)  # quota only: not raised here
        await _spend_on(limiter, "e1", 0, rpd=1)
        assert await repo.raise_shards("e1", RESOURCE, 1) == 1
        item = await _item(repo, "e1", 0)
        assert item is not None and schema.BUCKET_FIELD_RAISE not in item

    async def test_a_transaction_error_removes_the_markers_and_propagates(
        self, limiter, clock
    ) -> None:
        from botocore.exceptions import ClientError

        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        client = await repo._get_client()
        real = client.transact_write_items

        async def broken(**kwargs):
            raise ClientError({"Error": {"Code": "InternalServerError"}}, "TransactWriteItems")

        client.transact_write_items = broken
        try:
            with pytest.raises(ClientError):
                await repo.raise_shards("e1", RESOURCE, 1)
        finally:
            client.transact_write_items = real
        item = await _item(repo, "e1", 0)
        assert item is not None and schema.BUCKET_FIELD_RAISE not in item

    async def test_a_marker_that_cannot_be_removed_lapses(self, limiter, clock) -> None:
        """Giving up removes this raise's markers best effort: one that fails lapses."""
        from botocore.exceptions import ClientError

        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        assert await repo.raise_shards("e1", RESOURCE, 1) == 2
        await _hold(repo, "e1", 1, clock.now + 1_000, clock.now)  # another raise holds slot 1
        client = await repo._get_client()
        real = client.update_item

        async def no_release(**kwargs):
            if kwargs.get("UpdateExpression") == "REMOVE #rx":
                raise ClientError({"Error": {"Code": "ThrottlingException"}}, "UpdateItem")
            return await real(**kwargs)

        client.update_item = no_release
        try:
            assert await repo.raise_shards("e1", RESOURCE, 2) == 2
        finally:
            client.update_item = real
        item = await _item(repo, "e1", 0)
        assert item is not None and schema.BUCKET_FIELD_RAISE in item  # lapses at its deadline


def _cancelled(*codes: str):
    """A ``TransactionCanceledException`` as DynamoDB reports it: one reason per item.

    An item with no error carries the literal code ``"None"``:
    https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_TransactWriteItems.html
    """
    from botocore.exceptions import ClientError

    return ClientError(
        {
            "Error": {
                "Code": "TransactionCanceledException",
                "Message": "Transaction cancelled, please refer cancellation reasons for "
                f"specific reasons [{', '.join(codes)}]",
            },
            "CancellationReasons": [{"Code": code} for code in codes],
        },
        "TransactWriteItems",
    )


def _call_error(code: str, operation: str = "TransactWriteItems"):
    """An error DynamoDB reports on the call itself."""
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": code}}, operation)


@pytest.fixture
async def two_shards(limiter, clock):
    """A bucket already raised to two shards, as in #860's reproduction."""
    repo = limiter._repository
    await repo.set_limits("e1", [RPM], resource=RESOURCE)
    await _spend_on(limiter, "e1", 0, rpm=1)
    assert await repo.raise_shards("e1", RESOURCE, 1) == 2
    return repo


def _is_the_raise(kwargs: dict[str, Any]) -> bool:
    """Whether a ``TransactWriteItems`` is a raise's: only it pins a marker's deadline."""
    return any(
        ":rxd" in item.get("Update", {}).get("ExpressionAttributeValues", {})
        for item in kwargs["TransactItems"]
    )


async def _fail_the_transaction(repo, monkeypatch, error) -> list[dict[str, Any]]:
    """Make the raise's ``TransactWriteItems`` fail with ``error``; nothing lands.

    Any other transaction (a slow path's commit) is sent as it is. Returns the
    list each refused call is appended to.
    """
    client = await repo._get_client()
    real = client.transact_write_items
    refused: list[dict[str, Any]] = []

    async def fail(**kwargs):
        if not _is_the_raise(kwargs):
            return await real(**kwargs)
        refused.append(kwargs)
        raise error

    monkeypatch.setattr(client, "transact_write_items", fail)
    return refused


async def _fail_the_marker_write(repo, monkeypatch, shard: int, error) -> list[dict[str, Any]]:
    """Make the raise's marker write on ``shard`` fail with ``error``; the others land.

    Returns the list each refused call is appended to.
    """
    client = await repo._get_client()
    real = client.update_item
    target = _key(repo, "e1", shard)
    marker = shard_raise.marker_write(0, 0)["UpdateExpression"]
    refused: list[dict[str, Any]] = []

    async def fail(**kwargs):
        if kwargs["Key"] == target and kwargs.get("UpdateExpression") == marker:
            refused.append(kwargs)
            raise error
        return await real(**kwargs)

    monkeypatch.setattr(client, "update_item", fail)
    return refused


async def _before_soft_debits(repo, monkeypatch, entity_id: str, *steps) -> None:
    """Run ``steps[n]`` just ahead of the n-th soft debit write to ``entity_id``'s shard 0.

    A soft limit is debited after admission by a fill-instant write of its
    own: the one that carries a stamp and none of the admission's guards.
    Writes past the last step are sent as they are.
    """
    client = await repo._get_client()
    real = client.update_item
    target = _key(repo, entity_id, 0)
    pending = list(steps)

    async def update_item(**kwargs):
        soft_debit = (
            kwargs["Key"] == target
            and ":zs0" in kwargs.get("ExpressionAttributeValues", {})
            and "#disabled" not in kwargs.get("ExpressionAttributeNames", {})
        )
        if soft_debit and pending:
            await pending.pop(0)()
        return await real(**kwargs)

    monkeypatch.setattr(client, "update_item", update_item)


async def _assert_left_at_two_shards(repo) -> None:
    """The raise wrote nothing and removed its own markers."""
    for shard in range(2):
        item = await _item(repo, "e1", shard)
        assert item is not None and schema.BUCKET_FIELD_RAISE not in item
        assert item["shard_count"] == {"N": "2"}
    assert await _item(repo, "e1", 2) is None


def _assert_one_throttle_warning(caplog) -> None:
    [record] = caplog.records
    message = record.getMessage()
    assert record.levelname == "WARNING"
    assert "throttled" in message and RESOURCE in message
    assert "e1" not in message  # never the entity id: it is routinely an API key


class TestACancelledRaiseIsNotAlwaysALostRace:
    """Only a lost condition or a conflict means another writer got there first (#860).

    DynamoDB also cancels a transaction that can never succeed. Read as a lost
    race, such a raise failed on every attempt with nothing above debug in the
    log, and the hot shard was never split.
    """

    @pytest.mark.parametrize(
        "codes",
        [
            ("None", "ValidationError", "None", "None", "None"),
            ("ItemCollectionSizeLimitExceeded", "None", "None", "None", "None"),
            ("ConditionalCheckFailed", "ValidationError", "None", "None", "None"),
            ("ThrottlingError", "ValidationError", "None", "None", "None"),
            ("None", "None", "ACodeAddedLater", "None", "None"),
        ],
        ids=[
            "validation-error",
            "item-collection-too-large",
            "beside-a-lost-condition",
            "beside-a-throttle",
            "unknown-reason",
        ],
    )
    async def test_a_cancellation_that_is_not_a_race_raises(
        self, two_shards, monkeypatch, codes
    ) -> None:
        from botocore.exceptions import ClientError

        repo = two_shards
        await _fail_the_transaction(repo, monkeypatch, _cancelled(*codes))
        with pytest.raises(ClientError, match="TransactionCanceledException"):
            await repo.raise_shards("e1", RESOURCE, 2)
        await _assert_left_at_two_shards(repo)

    @pytest.mark.parametrize(
        "reasons",
        [None, [{"Code": "None"}] * 5],
        ids=["no-reasons-field", "no-item-names-an-error"],
    )
    async def test_a_cancellation_that_gives_no_reason_raises(
        self, two_shards, monkeypatch, reasons
    ) -> None:
        from botocore.exceptions import ClientError

        repo = two_shards
        response: dict[str, Any] = {"Error": {"Code": "TransactionCanceledException"}}
        if reasons is not None:
            response["CancellationReasons"] = reasons
        await _fail_the_transaction(repo, monkeypatch, ClientError(response, "TransactWriteItems"))
        with pytest.raises(ClientError, match="TransactionCanceledException"):
            await repo.raise_shards("e1", RESOURCE, 2)
        await _assert_left_at_two_shards(repo)

    @pytest.mark.parametrize(
        "error",
        [
            _cancelled("ConditionalCheckFailed", "None", "None", "None", "None"),
            _cancelled("None", "TransactionConflict", "None", "None", "None"),
            _cancelled("ConditionalCheckFailed", "TransactionConflict", "None", "None", "None"),
            _call_error("TransactionConflictException"),
        ],
        ids=["lost-condition", "conflict", "both", "conflict-on-the-call"],
    )
    async def test_a_lost_race_still_returns_the_known_count(
        self, two_shards, monkeypatch, caplog, error
    ) -> None:
        repo = two_shards
        await _fail_the_transaction(repo, monkeypatch, error)
        with caplog.at_level("WARNING", logger="zae_limiter.repository"):
            assert await repo.raise_shards("e1", RESOURCE, 2) == 2
        assert not caplog.records  # an ordinary race is not worth a warning
        await _assert_left_at_two_shards(repo)

    @pytest.mark.parametrize(
        "error",
        [
            _cancelled("None", "ThrottlingError", "None", "None", "None"),
            _cancelled("ProvisionedThroughputExceeded", "None", "None", "None", "None"),
            _cancelled("ConditionalCheckFailed", "ThrottlingError", "None", "None", "None"),
            _call_error("ThrottlingException"),
            _call_error("ProvisionedThroughputExceededException"),
            _call_error("RequestLimitExceeded"),
        ],
        ids=[
            "on-demand",
            "provisioned",
            "beside-a-lost-condition",
            "on-the-call",
            "provisioned-on-the-call",
            "account-limit-on-the-call",
        ],
    )
    async def test_a_throttled_transaction_keeps_the_count_and_warns(
        self, two_shards, monkeypatch, caplog, error
    ) -> None:
        """A throttle is not a race, but it clears: the next ``wcu`` exhaustion raises.

        DynamoDB reports it as a cancellation reason or on the call; it is the
        same throttle.
        """
        repo = two_shards
        await _fail_the_transaction(repo, monkeypatch, error)
        with caplog.at_level("WARNING", logger="zae_limiter.repository"):
            assert await repo.raise_shards("e1", RESOURCE, 2) == 2
        _assert_one_throttle_warning(caplog)
        await _assert_left_at_two_shards(repo)

    async def test_a_throttled_marker_write_keeps_the_count_and_warns(
        self, two_shards, monkeypatch, caplog
    ) -> None:
        """The marker write reaches the hot shard first, so it is the likelier one throttled.

        The markers the raise did set are removed, not left to lapse.
        """
        repo = two_shards
        throttle = _call_error("ThrottlingException", "UpdateItem")
        await _fail_the_marker_write(repo, monkeypatch, 1, throttle)
        with caplog.at_level("WARNING", logger="zae_limiter.repository"):
            assert await repo.raise_shards("e1", RESOURCE, 2) == 2
        _assert_one_throttle_warning(caplog)
        await _assert_left_at_two_shards(repo)

    @pytest.mark.parametrize("beside_a_throttle", [False, True], ids=["alone", "beside-a-throttle"])
    async def test_a_failed_marker_write_raises_once_the_other_markers_are_removed(
        self, two_shards, monkeypatch, beside_a_throttle
    ) -> None:
        """A throttle is kept only when every marker write that failed was one."""
        from botocore.exceptions import ClientError

        repo = two_shards
        if beside_a_throttle:
            throttle = _call_error("ThrottlingException", "UpdateItem")
            await _fail_the_marker_write(repo, monkeypatch, 0, throttle)
        broken = _call_error("InternalServerError", "UpdateItem")
        await _fail_the_marker_write(repo, monkeypatch, 1, broken)
        with pytest.raises(ClientError, match="InternalServerError"):
            await repo.raise_shards("e1", RESOURCE, 2)
        await _assert_left_at_two_shards(repo)

    @pytest.mark.parametrize("mode", [OnUnavailable.ALLOW, OnUnavailable.BLOCK])
    @pytest.mark.parametrize("step", ["marker", "transaction"])
    async def test_a_throttled_raise_inside_acquire_still_limits_the_request(
        self, limiter, clock, monkeypatch, mode, step
    ) -> None:
        """The raise runs inside ``acquire()``: a throttle there is not an outage.

        Propagated, ALLOW admitted the request with no limit (a degraded lease
        debits nothing) and BLOCK refused a bucket that still works.
        """
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        if step == "marker":
            throttle = _call_error("ThrottlingException", "UpdateItem")
            refused = await _fail_the_marker_write(repo, monkeypatch, 0, throttle)
        else:
            throttle = _cancelled("ThrottlingError", "None", "None")
            refused = await _fail_the_transaction(repo, monkeypatch, throttle)
        admitted = await _four_hot_requests(limiter, repo, clock, mode)
        assert len(refused) == 2  # each admitted request tried the raise and was throttled
        assert admitted == 801  # the third and fourth were rejected: 199 left of 1000
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [199_000]
        assert (await _item(repo, "e1", 0))["shard_count"] == {"N": "1"}


def _denied(operation: str = "TransactWriteItems"):
    """An IAM denial as DynamoDB reports it, for a single write or an item of a transaction."""
    from botocore.exceptions import ClientError

    # A transaction is denied for the action of one of its items.
    action = "ConditionCheckItem" if operation == "TransactWriteItems" else operation
    return ClientError(
        {
            "Error": {
                "Code": "AccessDeniedException",
                "Message": "User: arn:aws:sts::123456789012:assumed-role/app/x is not "
                f"authorized to perform: dynamodb:{action} on resource: "
                "arn:aws:dynamodb:us-east-1:123456789012:table/t",
            }
        },
        operation,
    )


def _assert_failures_logged(caplog, *names: str, count: int = 1) -> None:
    """One error per failed split, naming the resource and what failed, never the entity."""
    records = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(records) == count
    for record in records:
        message = record.getMessage()
        assert RESOURCE in message
        for name in names:
            assert name in message
        for entity_id in ("e1", "org"):  # never the entity id: it is routinely an API key
            assert entity_id not in message
        assert record.exc_info is None  # a traceback would carry DynamoDB's own message


def test_a_failure_is_logged_by_its_codes_alone() -> None:
    """DynamoDB's own text can name the item, whose key holds the entity id."""
    from botocore.exceptions import ClientError

    from zae_limiter.limiter import _failure_codes

    key = {"PK": {"S": "ns/BUCKET#e1#gpt-4#0"}, "SK": {"S": "#STATE"}}
    cancelled = ClientError(
        {
            "Error": {
                "Code": "TransactionCanceledException",
                "Message": "Transaction cancelled for ns/BUCKET#e1#gpt-4#0 [None, ValidationError]",
            },
            "CancellationReasons": [
                {"Code": "None"},
                {"Code": "ValidationError", "Message": "item e1 is too large", "Item": key},
                {"Code": ""},
                {},
            ],
        },
        "TransactWriteItems",
    )
    assert _failure_codes(cancelled) == "ClientError TransactionCanceledException [ValidationError]"
    assert _failure_codes(ClientError({"Error": {}}, "UpdateItem")) == "ClientError Unknown"
    assert _failure_codes(RuntimeError("e1 could not be reached")) == "RuntimeError"


async def _four_hot_requests(limiter, repo, clock, mode) -> int:
    """Four requests of 400 on ``e1``'s hot shard: tokens admitted, the 1 already spent included."""
    admitted = 1
    for _ in range(4):
        await _drain_wcu(repo, "e1", clock.now)  # hot: every write tries to raise
        try:
            async with limiter.acquire(
                "e1", RESOURCE, consume={"rpm": 400}, on_unavailable=mode
            ) as lease:
                assert not lease.degraded
                admitted += 400
        except RateLimitExceeded:
            pass
    return admitted


async def _a_child_and_its_parent(limiter) -> Repository:
    """A cascading child ``e1`` under ``org``, both buckets created and on the fast path."""
    repo = limiter._repository
    await repo.create_entity("org")
    await repo.create_entity("e1", parent_id="org", cascade=True)
    await repo.set_limits("org", [RPM], resource=RESOURCE)
    await repo.set_limits("e1", [RPM], resource=RESOURCE)
    for _ in range(2):  # the first creates both buckets; the second is on the fast path
        await _spend_on(limiter, "e1", 0, rpm=1)
    return repo


class TestARaiseThatFailsForGoodStillLimits:
    """A raise is an optimisation: its failure never decides the request (#868).

    Since #860 a raise that fails for a reason that is neither a lost race nor
    a throttle raises. Out of ``acquire()`` that read as an outage: ALLOW
    admitted the request on a degraded lease, which debits nothing, for as long
    as the failure lasted, and BLOCK refused a bucket that still works. The
    limiter logs the failure as an error and the slow path decides the request
    on the shard it has.
    """

    @pytest.mark.parametrize("mode", [OnUnavailable.ALLOW, OnUnavailable.BLOCK])
    @pytest.mark.parametrize(
        ("step", "names"),
        [
            ("marker", ("ClientError", "InternalServerError")),
            ("transaction", ("TransactionCanceledException", "ValidationError")),
            ("unexplained", ("TransactionCanceledException",)),
        ],
    )
    async def test_the_slow_path_decides_the_request_on_its_shard(
        self, limiter, clock, monkeypatch, caplog, mode, step, names
    ) -> None:
        from botocore.exceptions import ClientError

        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        if step == "marker":
            broken = _call_error("InternalServerError", "UpdateItem")
            refused = await _fail_the_marker_write(repo, monkeypatch, 0, broken)
        elif step == "transaction":
            refused = await _fail_the_transaction(
                repo, monkeypatch, _cancelled("ValidationError", "None", "None")
            )
        else:
            no_reason = ClientError(
                {"Error": {"Code": "TransactionCanceledException"}}, "TransactWriteItems"
            )
            refused = await _fail_the_transaction(repo, monkeypatch, no_reason)
        admitted = await _four_hot_requests(limiter, repo, clock, mode)
        assert len(refused) == 2  # each admitted request tried the raise, and it failed
        _assert_failures_logged(caplog, *names, count=2)
        assert admitted == 801  # the third and fourth were rejected: 199 left of 1000
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [199_000]
        item = await _item(repo, "e1", 0)
        assert item["shard_count"] == {"N": "1"} and schema.BUCKET_FIELD_RAISE not in item

    async def test_a_cascading_child_is_still_held_to_its_parent(
        self, limiter, clock, monkeypatch, caplog
    ) -> None:
        """#868's reproduction: a hot child with tokens to spare, a parent with none."""
        repo = await _a_child_and_its_parent(limiter)
        await _spend_on(limiter, "org", 0, rpm=998)  # the parent is spent
        repo._rejection_cache.clear()  # or the parent's cached state rejects with no write
        await _drain_wcu(repo, "e1", clock.now)  # the child is hot: its write tries to raise
        refused = await _fail_the_transaction(
            repo, monkeypatch, _cancelled("ValidationError", "None", "None")
        )

        with pytest.raises(RateLimitExceeded) as rejected:
            async with limiter.acquire(
                "e1", RESOURCE, consume={"rpm": 40}, on_unavailable=OnUnavailable.ALLOW
            ):
                pass

        assert not rejected.value.contended
        assert len(refused) == 1 and "BUCKET#e1#" in str(refused[0]["TransactItems"])
        _assert_failures_logged(caplog, "ValidationError")
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [998_000]
        assert await _balances(repo, "org", "rpm", 1, clock.now) == [0]

    @pytest.mark.parametrize("mode", [OnUnavailable.ALLOW, OnUnavailable.BLOCK])
    async def test_a_parents_failed_raise_leaves_the_request_to_its_slow_path(
        self, limiter, clock, monkeypatch, caplog, mode
    ) -> None:
        """The other caller of the raise: a hot cascade parent, its child already debited."""
        repo = await _a_child_and_its_parent(limiter)
        await _drain_wcu(repo, "org", clock.now)  # the parent is hot: its write tries to raise
        refused = await _fail_the_transaction(
            repo, monkeypatch, _cancelled("ValidationError", "None", "None")
        )

        async with limiter.acquire(
            "e1", RESOURCE, consume={"rpm": 40}, on_unavailable=mode
        ) as lease:
            assert not lease.degraded

        assert len(refused) == 1 and "BUCKET#org#" in str(refused[0]["TransactItems"])
        _assert_failures_logged(caplog, "ValidationError")
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [958_000]
        assert await _balances(repo, "org", "rpm", 1, clock.now) == [958_000]

    async def test_a_connection_failure_is_not_an_admission_either(
        self, limiter, clock, monkeypatch, caplog
    ) -> None:
        """An error that is no ``ClientError`` leaves the markers to lapse: contended, not open."""
        from botocore.exceptions import EndpointConnectionError

        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        await _drain_wcu(repo, "e1", clock.now)
        down = EndpointConnectionError(endpoint_url="https://dynamodb.us-east-1.amazonaws.com")
        refused = await _fail_the_transaction(repo, monkeypatch, down)

        with pytest.raises(RateLimitExceeded) as rejected:
            async with limiter.acquire(
                "e1", RESOURCE, consume={"rpm": 400}, on_unavailable=OnUnavailable.ALLOW
            ):
                pass

        assert rejected.value.contended  # the slow path met the raise's own live marker
        assert len(refused) == 1
        _assert_failures_logged(caplog, "EndpointConnectionError")
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [999_000]


class TestAFailedRaiseNeverHidesWhatAcquireAlwaysRefuses:
    """Two failures are refused under every mode, out of a raise too (#751, #824).

    Both can come out of one: IAM can deny a marker write or an item of the
    transaction, and the planner re-expresses and splits fill instants, which
    is where an overflow is computed. Neither heals, so neither is left to the
    slow path: the catch that keeps a failed raise from deciding the request
    (#868) lets them through.
    """

    @pytest.mark.parametrize("mode", [OnUnavailable.ALLOW, OnUnavailable.BLOCK])
    @pytest.mark.parametrize("step", ["marker", "transaction"])
    async def test_an_access_denial_is_a_permission_error_under_every_mode(
        self, limiter, clock, monkeypatch, mode, step
    ) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        await _drain_wcu(repo, "e1", clock.now)
        if step == "marker":
            await _fail_the_marker_write(repo, monkeypatch, 0, _denied("UpdateItem"))
        else:
            await _fail_the_transaction(repo, monkeypatch, _denied())

        with pytest.raises(PermissionDenied, match="not authorized to perform: dynamodb:"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 400}, on_unavailable=mode):
                pass

        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [999_000]

    @pytest.mark.parametrize("mode", [OnUnavailable.ALLOW, OnUnavailable.BLOCK])
    async def test_an_overflow_is_unavailable_under_every_mode(
        self, limiter, clock, monkeypatch, mode
    ) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        await _drain_wcu(repo, "e1", clock.now)

        def overflow(*args, **kwargs):
            raise fi.FillInstantOverflowError("fill instant value 10**40 is outside the range")

        monkeypatch.setattr(shard_raise, "plan_raise", overflow)

        with pytest.raises(RateLimiterUnavailable, match="refused under every on_unavailable"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 400}, on_unavailable=mode):
                pass

        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [999_000]

    @pytest.mark.parametrize("mode", [OnUnavailable.ALLOW, OnUnavailable.BLOCK])
    @pytest.mark.parametrize("denied_shard", [0, 1])
    @pytest.mark.parametrize("other", ["an error reply", "no reply"])
    async def test_a_denial_is_not_hidden_behind_another_shards_failure(
        self, limiter, two_shards, clock, monkeypatch, mode, denied_shard, other
    ) -> None:
        """Each shard's marker write fails on its own; the denial is the one raised (#887)."""
        from botocore.exceptions import EndpointConnectionError

        repo = two_shards
        await _drain_wcu(repo, "e1", clock.now)
        broken: Exception = _call_error("InternalServerError", "UpdateItem")
        if other == "no reply":
            broken = EndpointConnectionError(endpoint_url="https://dynamodb.invalid")
        await _fail_the_marker_write(repo, monkeypatch, 1 - denied_shard, broken)
        await _fail_the_marker_write(repo, monkeypatch, denied_shard, _denied("UpdateItem"))

        with pinned_shard(0), pytest.raises(PermissionDenied, match="dynamodb:UpdateItem"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 40}, on_unavailable=mode):
                pass

    @pytest.mark.parametrize("mode", [OnUnavailable.ALLOW, OnUnavailable.BLOCK])
    @pytest.mark.parametrize("denied_shard", [0, 1])
    async def test_a_wrapped_denial_is_not_hidden_behind_a_write_with_no_reply(
        self, limiter, two_shards, clock, monkeypatch, mode, denied_shard
    ) -> None:
        """A client wrapper that raises its own error keeps the denial behind it."""
        from botocore.exceptions import EndpointConnectionError

        repo = two_shards
        await _drain_wcu(repo, "e1", clock.now)
        wrapped = RuntimeError("an instrumented client's own error")
        wrapped.__cause__ = _denied("UpdateItem")
        unreachable = EndpointConnectionError(endpoint_url="https://dynamodb.invalid")
        await _fail_the_marker_write(repo, monkeypatch, 1 - denied_shard, unreachable)
        await _fail_the_marker_write(repo, monkeypatch, denied_shard, wrapped)

        with pinned_shard(0), pytest.raises(PermissionDenied, match="dynamodb:UpdateItem"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 40}, on_unavailable=mode):
                pass

    @pytest.mark.parametrize("mode", [OnUnavailable.ALLOW, OnUnavailable.BLOCK])
    async def test_a_wrapped_denial_survives_a_caller_that_is_handling_an_error(
        self, limiter, two_shards, clock, monkeypatch, mode
    ) -> None:
        """The denial itself is raised, not the wrapper that only holds it as context.

        A wrapper raised without ``from`` keeps the denial in ``__context__``,
        and raising it again while another error is being handled replaces
        that: the request then went to the slow path as if nothing was denied.
        """
        repo = two_shards
        await _drain_wcu(repo, "e1", clock.now)
        wrapped = RuntimeError("an instrumented client's own error")
        wrapped.__context__ = _denied("UpdateItem")
        await _fail_the_marker_write(repo, monkeypatch, 1, wrapped)

        with pinned_shard(0), pytest.raises(PermissionDenied, match="dynamodb:UpdateItem"):
            try:
                raise KeyError("nothing to do with the limiter")
            except KeyError:
                async with limiter.acquire(
                    "e1", RESOURCE, consume={"rpm": 40}, on_unavailable=mode
                ):
                    pass

    @pytest.mark.parametrize("mode", [OnUnavailable.ALLOW, OnUnavailable.BLOCK])
    @pytest.mark.parametrize("outer", ["InternalServerError", "ThrottlingException"])
    async def test_a_reply_raised_from_a_denial_is_a_denial(
        self, limiter, two_shards, clock, monkeypatch, mode, outer
    ) -> None:
        """What a reply was raised ``from`` counts, beside a write with no reply too."""
        from botocore.exceptions import EndpointConnectionError

        repo = two_shards
        await _drain_wcu(repo, "e1", clock.now)
        reply = _call_error(outer, "UpdateItem")
        reply.__cause__ = _denied("UpdateItem")
        unreachable = EndpointConnectionError(endpoint_url="https://dynamodb.invalid")
        await _fail_the_marker_write(repo, monkeypatch, 0, unreachable)
        await _fail_the_marker_write(repo, monkeypatch, 1, reply)

        with pinned_shard(0), pytest.raises(PermissionDenied, match="dynamodb:UpdateItem"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 40}, on_unavailable=mode):
                pass

    async def test_a_marker_write_with_no_reply_removes_the_markers_taken(
        self, two_shards, monkeypatch
    ) -> None:
        """Raised from the gather it left the other shards marked until their deadline."""
        from botocore.exceptions import EndpointConnectionError

        repo = two_shards
        unreachable = EndpointConnectionError(endpoint_url="https://dynamodb.invalid")
        await _fail_the_marker_write(repo, monkeypatch, 1, unreachable)

        with pytest.raises(EndpointConnectionError):
            await repo.raise_shards("e1", RESOURCE, 2)

        await _assert_left_at_two_shards(repo)

    @pytest.mark.parametrize("mode", [OnUnavailable.ALLOW, OnUnavailable.BLOCK])
    async def test_a_denial_survives_a_marker_removal_that_cannot_connect(
        self, limiter, two_shards, clock, monkeypatch, mode
    ) -> None:
        """Removing the markers set is best effort: its failure never replaces the denial (#887)."""
        from botocore.exceptions import EndpointConnectionError

        repo = two_shards
        await _drain_wcu(repo, "e1", clock.now)
        await _fail_the_marker_write(repo, monkeypatch, 1, _denied("UpdateItem"))
        client = await repo._get_client()
        real = client.update_item
        removal = shard_raise.release_write(0)["UpdateExpression"]
        removals: list[dict[str, Any]] = []

        async def fail(**kwargs):
            if kwargs.get("UpdateExpression") != removal:
                return await real(**kwargs)
            removals.append(kwargs)
            raise EndpointConnectionError(endpoint_url="https://dynamodb.us-east-1.amazonaws.com")

        monkeypatch.setattr(client, "update_item", fail)

        with pinned_shard(0), pytest.raises(PermissionDenied, match="dynamodb:UpdateItem"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 40}, on_unavailable=mode):
                pass
        assert len(removals) == 1  # shard 0's marker, which lapses at its deadline


def _unrelated_denial():
    """A denial of a call that has nothing to do with the limiter."""
    from botocore.exceptions import ClientError

    return ClientError(
        {
            "Error": {
                "Code": "AccessDeniedException",
                "Message": "not authorized to perform: s3:GetObject",
            }
        },
        "GetObject",
    )


class TestOnlyARaisesOwnErrorsDecideIt:
    """What the caller was handling when it called is not the raise's error (#891).

    Python hangs whatever is being handled on every error raised meanwhile, as
    its ``__context__``. A raise called from an ``except`` block handling an
    unrelated ``AccessDeniedException`` read each of its own failures as that
    denial, so ``acquire()`` refused a request a failed raise never decides
    (#868). Telling the caller's error from the raise's also closes what the
    narrower rule before it left open: a reply of another code that holds a
    denial of its own is a denial, on a marker write and on the transaction.
    """

    @pytest.mark.parametrize("mode", [OnUnavailable.ALLOW, OnUnavailable.BLOCK])
    @pytest.mark.parametrize("step", ["marker", "transaction"])
    async def test_a_failed_raise_inside_an_except_block_is_left_to_the_slow_path(
        self, limiter, clock, monkeypatch, caplog, mode, step
    ) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        await _drain_wcu(repo, "e1", clock.now)
        if step == "marker":
            broken = _call_error("InternalServerError", "UpdateItem")
            refused = await _fail_the_marker_write(repo, monkeypatch, 0, broken)
            names = ("InternalServerError",)
        else:
            refused = await _fail_the_transaction(
                repo, monkeypatch, _cancelled("ValidationError", "None", "None")
            )
            names = ("TransactionCanceledException", "ValidationError")

        try:
            raise _unrelated_denial()
        except Exception:
            async with limiter.acquire(
                "e1", RESOURCE, consume={"rpm": 400}, on_unavailable=mode
            ) as lease:
                assert not lease.degraded

        assert len(refused) == 1
        _assert_failures_logged(caplog, *names)
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [599_000]

    @pytest.mark.parametrize("mode", [OnUnavailable.ALLOW, OnUnavailable.BLOCK])
    async def test_a_throttled_raise_inside_an_except_block_keeps_the_count(
        self, limiter, clock, monkeypatch, caplog, mode
    ) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        await _drain_wcu(repo, "e1", clock.now)
        throttle = _cancelled("ThrottlingError", "None", "None")
        refused = await _fail_the_transaction(repo, monkeypatch, throttle)

        try:
            raise _unrelated_denial()
        except Exception as handled:
            with caplog.at_level("WARNING", logger="zae_limiter.repository"):
                async with limiter.acquire(
                    "e1", RESOURCE, consume={"rpm": 400}, on_unavailable=mode
                ) as lease:
                    assert not lease.degraded
            assert throttle.__context__ is handled  # it did pick the caller's error up

        assert len(refused) == 1
        _assert_one_throttle_warning(caplog)
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [599_000]

    @pytest.mark.parametrize("failure", ["a throttled reply", "no reply"])
    async def test_the_callers_denial_behind_a_marker_write_is_not_the_raises(
        self, two_shards, monkeypatch, caplog, failure
    ) -> None:
        """A marker write on the caller's stack (sync, serial) fails with it as context."""
        from botocore.exceptions import EndpointConnectionError

        repo = two_shards
        error: Exception = _call_error("ThrottlingException", "UpdateItem")
        if failure == "no reply":
            error = EndpointConnectionError(endpoint_url="https://dynamodb.invalid")
        await _fail_the_marker_write(repo, monkeypatch, 1, error)

        try:
            raise _unrelated_denial()
        except Exception as handled:
            error.__context__ = handled  # as raised while the caller handles it
            if failure == "no reply":
                with pytest.raises(EndpointConnectionError):  # itself, not the caller's denial
                    await repo.raise_shards("e1", RESOURCE, 2)
            else:
                with caplog.at_level("WARNING", logger="zae_limiter.repository"):
                    assert await repo.raise_shards("e1", RESOURCE, 2) == 2
                _assert_one_throttle_warning(caplog)
        await _assert_left_at_two_shards(repo)

    @pytest.mark.parametrize(
        "reply", ["ThrottlingException", "ConditionalCheckFailedException", "InternalServerError"]
    )
    @pytest.mark.parametrize("link", ["__cause__", "__context__"])
    async def test_a_marker_reply_holding_a_denial_of_its_own_is_a_denial(
        self, two_shards, monkeypatch, reply, link
    ) -> None:
        """Whatever the reply's code, and also when the caller handles an error of its own."""
        from botocore.exceptions import ClientError

        repo = two_shards
        error = _call_error(reply, "UpdateItem")
        denial = _denied("UpdateItem")
        setattr(error, link, denial)
        await _fail_the_marker_write(repo, monkeypatch, 1, error)

        try:
            raise _unrelated_denial()
        except Exception:
            with pytest.raises(ClientError) as raised:
                await repo.raise_shards("e1", RESOURCE, 2)
        assert raised.value is denial
        await _assert_left_at_two_shards(repo)

    @pytest.mark.parametrize(
        "reply",
        [
            _call_error("ThrottlingException"),
            _cancelled("ThrottlingError", "None", "None"),
            _cancelled("ConditionalCheckFailed", "None", "None"),
            _call_error("TransactionConflictException"),
        ],
        ids=["a throttle", "a throttled item", "a lost condition", "a conflict"],
    )
    @pytest.mark.parametrize("link", ["__cause__", "__context__"])
    async def test_a_transaction_reply_holding_a_denial_of_its_own_is_a_denial(
        self, two_shards, monkeypatch, reply, link
    ) -> None:
        """Read as a throttle or a lost race, the denial was a kept count (#891)."""
        from botocore.exceptions import ClientError

        repo = two_shards
        denial = _denied()
        setattr(reply, link, denial)
        try:
            await _fail_the_transaction(repo, monkeypatch, reply)

            with pytest.raises(ClientError) as raised:
                await repo.raise_shards("e1", RESOURCE, 2)
            assert raised.value is denial
            await _assert_left_at_two_shards(repo)
        finally:
            setattr(reply, link, None)  # the parameter is shared between cases

    @pytest.mark.parametrize("mode", [OnUnavailable.ALLOW, OnUnavailable.BLOCK])
    async def test_a_throttled_transaction_raised_from_a_denial_is_never_admitted(
        self, limiter, clock, monkeypatch, mode
    ) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        await _drain_wcu(repo, "e1", clock.now)
        throttle = _call_error("ThrottlingException")
        throttle.__cause__ = _denied()
        await _fail_the_transaction(repo, monkeypatch, throttle)

        with pytest.raises(PermissionDenied, match="dynamodb:ConditionCheckItem"):
            try:
                raise _unrelated_denial()
            except Exception:
                async with limiter.acquire(
                    "e1", RESOURCE, consume={"rpm": 400}, on_unavailable=mode
                ):
                    pass

        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [999_000]

    @pytest.mark.parametrize("mode", [OnUnavailable.ALLOW, OnUnavailable.BLOCK])
    @pytest.mark.parametrize("reply", ["ThrottlingException", "ConditionalCheckFailedException"])
    @pytest.mark.parametrize("link", ["__cause__", "__context__"])
    async def test_a_doubling_reply_holding_a_denial_is_never_admitted(
        self, limiter, clock, monkeypatch, mode, reply, link
    ) -> None:
        """``bump_shard_count`` read a throttle or a lost race off the reply's own code."""
        repo = limiter._repository
        await repo.set_limits("e1", [QUOTA], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpd=1)
        await _drain_wcu(repo, "e1", clock.now)
        error = _call_error(reply, "UpdateItem")
        setattr(error, link, _denied("UpdateItem"))
        client = await repo._get_client()
        real = client.update_item

        async def fail(**kwargs):
            if kwargs.get("UpdateExpression") != "SET shard_count = :new":
                return await real(**kwargs)
            raise error

        monkeypatch.setattr(client, "update_item", fail)

        with pytest.raises(PermissionDenied, match="dynamodb:UpdateItem"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpd": 400}, on_unavailable=mode):
                pass

        item = await _item(repo, "e1", 0)
        assert item[bucket_attr("rpd", schema.BUCKET_FIELD_TK)] == {"N": "499000"}

    @pytest.mark.parametrize("reply", ["ThrottlingException", "ConditionalCheckFailedException"])
    async def test_a_doubling_called_on_its_own_sets_its_callers_error_aside(
        self, limiter, clock, monkeypatch, reply
    ) -> None:
        """A backend or a tool may call ``bump_shard_count`` outside ``acquire()``."""
        repo = limiter._repository
        await repo.set_limits("e1", [QUOTA], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpd=1)
        client = await repo._get_client()
        real = client.update_item

        async def fail(**kwargs):
            if kwargs.get("UpdateExpression") != "SET shard_count = :new":
                return await real(**kwargs)
            raise _call_error(reply, "UpdateItem")

        monkeypatch.setattr(client, "update_item", fail)

        try:
            raise _unrelated_denial()
        except Exception:
            assert await repo.bump_shard_count("e1", RESOURCE, 1) == 1

    async def test_a_doubling_raises_the_denial_itself(self, limiter, clock, monkeypatch) -> None:
        """Not the reply holding it, which loses a context when it is raised again."""
        from botocore.exceptions import ClientError

        repo = limiter._repository
        await repo.set_limits("e1", [QUOTA], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpd=1)
        denial = _denied("UpdateItem")
        client = await repo._get_client()
        real = client.update_item

        async def fail(**kwargs):
            if kwargs.get("UpdateExpression") != "SET shard_count = :new":
                return await real(**kwargs)
            try:
                raise denial
            except ClientError:
                raise _call_error("ThrottlingException", "UpdateItem")  # no `from`

        monkeypatch.setattr(client, "update_item", fail)

        with pytest.raises(ClientError) as failure:
            await repo.bump_shard_count("e1", RESOURCE, 1)
        assert failure.value is denial

    @pytest.mark.parametrize("step", ["marker", "transaction"])
    async def test_a_reply_holding_an_overflow_is_an_overflow(
        self, two_shards, monkeypatch, step
    ) -> None:
        """``acquire()`` refuses an overflow as it refuses a denial (#824): never a throttle."""
        from zae_limiter.fill_instant import FillInstantOverflowError

        repo = two_shards
        overflow = FillInstantOverflowError("fill instant value 10**40 is outside the range")
        if step == "marker":
            error = _call_error("ThrottlingException", "UpdateItem")
            error.__context__ = overflow
            await _fail_the_marker_write(repo, monkeypatch, 1, error)
        else:
            error = _call_error("ThrottlingException", "TransactWriteItems")
            error.__context__ = overflow
            await _fail_the_transaction(repo, monkeypatch, error)

        with pytest.raises(FillInstantOverflowError) as failure:
            await repo.raise_shards("e1", RESOURCE, 2)
        assert failure.value is overflow
        await _assert_left_at_two_shards(repo)

    @pytest.mark.parametrize("gathered", [False, True])
    def test_what_the_loop_itself_runs_inside_is_not_the_requests(self, gathered) -> None:
        """An event loop started in an ``except`` block hands that error to every task.

        A write the request gathers runs in a task of its own, where what is
        being handled is the error behind the loop, not the one the caller of
        ``acquire()`` is handling. Neither was raised since the request began.
        """
        from zae_limiter.repository import (
            _access_denied_in,
            _callers_errors_set_aside,
            _handled_errors,
        )

        async def write() -> None:
            raise _call_error("ThrottlingException", "UpdateItem")

        async def request() -> Exception | None:
            with _callers_errors_set_aside(_handled_errors()):
                try:
                    if gathered:
                        await asyncio.gather(write())
                    else:
                        await write()
                except Exception as failed:
                    return _access_denied_in(failed)
            return None

        async def caller() -> Exception | None:
            try:
                raise KeyError("the caller's own")
            except KeyError:
                return await request()

        try:
            raise _call_error("AccessDeniedException", "GetObject")
        except Exception:
            assert asyncio.run(caller()) is None


class TestTheSyncTwinSetsTheCallersErrorsAside:
    """In serial mode a marker write runs on the caller's own stack (#891).

    That is where a write's error really does pick up what the caller is
    handling: an async marker write runs in a task of its own, and a pooled
    one on another thread, and neither sees it.
    """

    @pytest.fixture
    def serial(self, sync_limiter):
        """The serial-mode ``SyncRepository``, ``e1`` at two shards."""
        repo = sync_limiter._repository
        assert repo._parallel_mode == "serial"
        repo._now_ms = lambda: T0
        repo.set_limits("e1", [RPM], resource=RESOURCE)
        with pinned_shard(0), sync_limiter.acquire("e1", RESOURCE, consume={"rpm": 1}):
            pass
        assert repo.raise_shards("e1", RESOURCE, 1) == 2
        return repo

    @staticmethod
    def _fail_shard_ones_marker(repo, monkeypatch, make_error) -> list[Exception]:
        """Shard 1's marker write raises a new error, kept in the list returned."""
        client = repo._get_client()
        real = client.update_item
        marker = shard_raise.marker_write(0, 0)["UpdateExpression"]
        raised: list[Exception] = []

        def fail(**kwargs):
            if kwargs["Key"] == _key(repo, "e1", 1) and kwargs.get("UpdateExpression") == marker:
                raised.append(make_error())
                raise raised[-1]
            return real(**kwargs)

        monkeypatch.setattr(client, "update_item", fail)
        return raised

    def _assert_left_at_two_shards(self, repo) -> None:
        for shard in range(2):
            item = repo._read_bucket_item("e1", RESOURCE, shard)
            assert item is not None and schema.BUCKET_FIELD_RAISE not in item
            assert item["shard_count"] == {"N": "2"}

    def test_a_throttled_marker_write_keeps_the_count(self, serial, monkeypatch, caplog) -> None:
        repo = serial
        raised = self._fail_shard_ones_marker(
            repo, monkeypatch, lambda: _call_error("ThrottlingException", "UpdateItem")
        )

        try:
            raise _unrelated_denial()
        except Exception as handled:
            with caplog.at_level("WARNING", logger="zae_limiter.sync_repository"):
                assert repo.raise_shards("e1", RESOURCE, 2) == 2
            assert raised[0].__context__ is handled  # raised on the caller's stack

        _assert_one_throttle_warning(caplog)
        self._assert_left_at_two_shards(repo)

    def test_a_marker_write_with_no_reply_raises_its_own_error(self, serial, monkeypatch) -> None:
        """Not the caller's denial, which its error holds as context."""
        repo = serial
        raised = self._fail_shard_ones_marker(
            repo, monkeypatch, lambda: RuntimeError("an instrumented client's own error")
        )

        try:
            raise _unrelated_denial()
        except Exception as handled:
            with pytest.raises(RuntimeError, match="instrumented client") as failure:
                repo.raise_shards("e1", RESOURCE, 2)
            assert failure.value is raised[0]
            assert raised[0].__context__ is handled

        self._assert_left_at_two_shards(repo)

    @pytest.mark.parametrize("reply", ["ThrottlingException", "InternalServerError"])
    def test_a_reply_raised_while_handling_a_denial_of_the_write_is_a_denial(
        self, serial, monkeypatch, reply
    ) -> None:
        """A client wrapper that turns a denial into another reply, without ``from``."""
        from botocore.exceptions import ClientError

        repo = serial
        client = repo._get_client()
        real = client.update_item
        marker = shard_raise.marker_write(0, 0)["UpdateExpression"]
        denial = _denied("UpdateItem")

        def fail(**kwargs):
            if kwargs["Key"] == _key(repo, "e1", 1) and kwargs.get("UpdateExpression") == marker:
                try:
                    raise denial
                except ClientError:
                    raise _call_error(reply, "UpdateItem")  # no `from`
            return real(**kwargs)

        monkeypatch.setattr(client, "update_item", fail)

        try:
            raise _unrelated_denial()
        except Exception:
            with pytest.raises(ClientError) as failure:
                repo.raise_shards("e1", RESOURCE, 2)
        assert failure.value is denial
        self._assert_left_at_two_shards(repo)


class TestADoublingThatFailsForGoodStillLimits:
    """A quota-only bucket is doubled, not raised, and its failure took the same way out (#885).

    ``bump_shard_count`` raises whatever is neither a lost condition nor a
    conflict, inside ``acquire()``: ALLOW admitted on a degraded lease and
    BLOCK refused a bucket that still works.
    """

    @staticmethod
    async def _a_hot_quota_bucket(limiter, clock, monkeypatch, error) -> list[dict[str, Any]]:
        """One quota-only shard about to double; the doubling's write fails with ``error``."""
        repo = limiter._repository
        await repo.set_limits("e1", [QUOTA], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpd=1)
        await _drain_wcu(repo, "e1", clock.now)
        client = await repo._get_client()
        real = client.update_item
        refused: list[dict[str, Any]] = []

        async def fail(**kwargs):
            if kwargs.get("UpdateExpression") != "SET shard_count = :new":
                return await real(**kwargs)
            refused.append(kwargs)
            raise error

        monkeypatch.setattr(client, "update_item", fail)
        return refused

    @pytest.mark.parametrize("mode", [OnUnavailable.ALLOW, OnUnavailable.BLOCK])
    async def test_the_slow_path_decides_the_request_on_its_shard(
        self, limiter, clock, monkeypatch, caplog, mode
    ) -> None:
        broken = _call_error("InternalServerError", "UpdateItem")
        refused = await self._a_hot_quota_bucket(limiter, clock, monkeypatch, broken)

        async with limiter.acquire(
            "e1", RESOURCE, consume={"rpd": 400}, on_unavailable=mode
        ) as lease:
            assert not lease.degraded

        assert len(refused) == 1
        _assert_failures_logged(caplog, "InternalServerError")
        item = await _item(limiter._repository, "e1", 0)
        assert item["shard_count"] == {"N": "1"}
        assert item[bucket_attr("rpd", schema.BUCKET_FIELD_TK)] == {"N": "99000"}

    @pytest.mark.parametrize("mode", [OnUnavailable.ALLOW, OnUnavailable.BLOCK])
    async def test_a_throttled_doubling_is_a_warning_not_an_error(
        self, limiter, clock, monkeypatch, caplog, mode
    ) -> None:
        """A throttle clears: the count is kept and logged as a throttled raise is (#860)."""
        throttle = _call_error("ThrottlingException", "UpdateItem")
        refused = await self._a_hot_quota_bucket(limiter, clock, monkeypatch, throttle)

        async with limiter.acquire(
            "e1", RESOURCE, consume={"rpd": 400}, on_unavailable=mode
        ) as lease:
            assert not lease.degraded

        assert len(refused) == 1
        _assert_one_throttle_warning(caplog)
        item = await _item(limiter._repository, "e1", 0)
        assert item["shard_count"] == {"N": "1"}
        assert item[bucket_attr("rpd", schema.BUCKET_FIELD_TK)] == {"N": "99000"}

    @pytest.mark.parametrize("mode", [OnUnavailable.ALLOW, OnUnavailable.BLOCK])
    async def test_an_access_denial_is_a_permission_error_under_every_mode(
        self, limiter, clock, monkeypatch, mode
    ) -> None:
        refused = await self._a_hot_quota_bucket(limiter, clock, monkeypatch, _denied("UpdateItem"))

        with pytest.raises(PermissionDenied, match="not authorized to perform: dynamodb:"):
            async with limiter.acquire("e1", RESOURCE, consume={"rpd": 400}, on_unavailable=mode):
                pass

        assert len(refused) == 1
        item = await _item(limiter._repository, "e1", 0)
        assert item[bucket_attr("rpd", schema.BUCKET_FIELD_TK)] == {"N": "499000"}


class TestAFailedParentRaiseRefundsTheChild:
    """A cascading child is debited before its parent's shard is raised (#865).

    Since #868 only a failure ``acquire()`` refuses under every mode still
    propagates out of the raise, so that is what the refund is pinned on.
    """

    @pytest.mark.parametrize("mode", [OnUnavailable.ALLOW, OnUnavailable.BLOCK])
    async def test_the_child_gets_its_tokens_back(self, limiter, clock, monkeypatch, mode) -> None:
        repo = await _a_child_and_its_parent(limiter)
        await _drain_wcu(repo, "org", clock.now)  # the parent is hot: its write tries to raise
        refused = await _fail_the_transaction(repo, monkeypatch, _denied())

        with pytest.raises(PermissionDenied):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 40}, on_unavailable=mode):
                pass

        assert len(refused) == 1  # the parent's raise, after the child's write had landed
        assert "BUCKET#org#" in str(refused[0]["TransactItems"])
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [998_000]
        assert await _balances(repo, "org", "rpm", 1, clock.now) == [998_000]


class TestAnOverrideReachesTheCascadeParent:
    """A ``limits=`` override plans the parent too, whatever path the parent takes (#886).

    The parent-only slow path resolves the parent's stored config. A request
    carrying an override that got there (a hot parent whose raise was throttled
    or failed) was admitted with the parent not debited for a limit only the
    override declares, or refused with a ``ValidationError`` when the parent has
    no stored config at all.
    """

    async def _a_hot_parent_under_an_override(self, limiter, clock, stored: bool) -> Repository:
        """``e1`` cascades to a hot ``org``; only ``limits=[RPM]`` declares ``rpm``."""
        repo = limiter._repository
        await repo.create_entity("org")
        await repo.create_entity("e1", parent_id="org", cascade=True)
        if stored:  # config that never names the override's limit
            await repo.set_limits("org", [TPM], resource=RESOURCE)
            await repo.set_limits("e1", [TPM], resource=RESOURCE)
            async with limiter.acquire("e1", RESOURCE, consume={"tpm": 1}):
                pass
        for _ in range(3):  # the override's limit lands on both items; then the fast path
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 1}, limits=[RPM]):
                pass
        await _drain_wcu(repo, "org", clock.now)  # the parent is hot: its write tries to raise
        return repo

    @pytest.mark.parametrize("code", ["ThrottlingError", "ValidationError"])
    @pytest.mark.parametrize("stored", [True, False])
    async def test_the_parent_is_debited_for_the_overrides_limit(
        self, limiter, clock, monkeypatch, code, stored
    ) -> None:
        repo = await self._a_hot_parent_under_an_override(limiter, clock, stored)
        refused = await _fail_the_transaction(repo, monkeypatch, _cancelled(code, "None", "None"))

        async with limiter.acquire("e1", RESOURCE, consume={"rpm": 40}, limits=[RPM]) as lease:
            assert not lease.degraded

        assert len(refused) == 1 and "BUCKET#org#" in str(refused[0]["TransactItems"])
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [957_000]
        assert await _balances(repo, "org", "rpm", 1, clock.now) == [957_000]

    @pytest.mark.parametrize("stored", [True, False])
    async def test_it_reaches_the_parent_when_the_slow_commit_loses_its_race(
        self, limiter, clock, monkeypatch, stored
    ) -> None:
        """The redo of a lost slow-path commit is the fast path again (ADR-155)."""
        repo = await self._a_hot_parent_under_an_override(limiter, clock, stored)
        client = await repo._get_client()
        real = client.transact_write_items
        commits: list[dict[str, Any]] = []

        async def lose_the_first_commit(**kwargs):
            if _is_the_raise(kwargs):
                raise _cancelled("ThrottlingError", "None", "None")
            commits.append(kwargs)
            if len(commits) == 1:  # another writer moved an item since the read
                raise _cancelled(*["ConditionalCheckFailed"] * len(kwargs["TransactItems"]))
            return await real(**kwargs)

        monkeypatch.setattr(client, "transact_write_items", lose_the_first_commit)

        async with limiter.acquire("e1", RESOURCE, consume={"rpm": 40}, limits=[RPM]) as lease:
            assert not lease.degraded

        assert commits  # the slow path was taken, and its first commit lost
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [957_000]
        assert await _balances(repo, "org", "rpm", 1, clock.now) == [957_000]

    async def _a_soft_child_under_a_hard_parent(self, limiter, *limits: Limit) -> Repository:
        """Config makes ``limits`` soft on ``e1``; an override then declares them hard."""
        from dataclasses import replace

        limits = limits or (RPM,)
        repo = limiter._repository
        await repo.create_entity("org")
        await repo.create_entity("e1", parent_id="org", cascade=True)
        await repo.set_limits("org", list(limits), resource=RESOURCE)
        await repo.set_limits("e1", [replace(x, soft=True) for x in limits], resource=RESOURCE)
        for _ in range(3):  # both buckets exist, the child's stamped soft; then the fast path
            async with limiter.acquire("e1", RESOURCE, consume={x.name: 1 for x in limits}):
                pass
        return repo

    async def test_a_soft_stamped_child_is_debited_once(self, limiter, clock, monkeypatch) -> None:
        """The child's fast-path debit goes back whole before the slow path debits it again.

        A soft limit is debited after admission, and a refund used to leave
        that debit: only its reporting was at stake. An override that declares
        the limit hard enforces the balance, so the debit left there was a
        second charge for one request.
        """
        repo = await self._a_soft_child_under_a_hard_parent(limiter)
        await _drain_wcu(repo, "org", clock.now)
        await _fail_the_transaction(repo, monkeypatch, _cancelled("ThrottlingError", "None"))

        async with limiter.acquire("e1", RESOURCE, consume={"rpm": 40}, limits=[RPM]) as lease:
            assert not lease.degraded

        assert await _balances(repo, "org", "rpm", 1, clock.now) == [957_000]
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [957_000]

    async def test_a_rejection_debits_nothing_on_a_soft_stamped_child(self, limiter, clock) -> None:
        """Write-on-enter: what a rejected request asked for is never left debited."""
        repo = await self._a_soft_child_under_a_hard_parent(limiter)
        async with limiter.acquire("org", RESOURCE, consume={"rpm": 500}):
            pass  # the parent cannot fit the request below, the child can

        with pytest.raises(RateLimitExceeded):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 600}, limits=[RPM]):
                pass

        assert await _balances(repo, "org", "rpm", 1, clock.now) == [497_000]
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [997_000]

    async def test_a_soft_debit_that_never_landed_is_not_returned(
        self, limiter, clock, monkeypatch, caplog
    ) -> None:
        """Nothing of it goes back: returned, it would mint the request's tokens.

        Nor its ``tc``, which the debit never counted, nor a ``tk`` credit,
        which wrote a balance beside the fill instant and ``vu = 0``.
        """
        repo = await self._a_soft_child_under_a_hard_parent(limiter)
        async with limiter.acquire("org", RESOURCE, consume={"rpm": 500}):
            pass
        before = await _item(repo, "e1", 0)

        async def no_reply() -> None:
            raise _call_error("InternalServerError", "UpdateItem")

        await _before_soft_debits(repo, monkeypatch, "e1", no_reply)
        with pytest.raises(RateLimitExceeded):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 600}, limits=[RPM]):
                pass

        assert "soft debit failed" in caplog.text
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [997_000]
        after = await _item(repo, "e1", 0)
        assert after is not None and before is not None
        for attr in (
            bucket_attr("rpm", BUCKET_FIELD_TC),
            bucket_attr("rpm", schema.BUCKET_FIELD_TK),
            schema.BUCKET_FIELD_VU,
        ):
            assert after.get(attr) == before.get(attr), attr

    async def test_a_soft_debit_that_landed_in_part_returns_only_that_part(
        self, limiter, clock, monkeypatch
    ) -> None:
        """The debit skips a limit the item no longer holds (#839) and debits the rest.

        The item got ``rpm`` back before the write that debited ``tpm`` alone,
        so that write's image holds both: the image cannot say which limits
        were debited. Returned for both, ``rpm`` went from 997 to 1000.
        """
        repo = await self._a_soft_child_under_a_hard_parent(limiter, RPM, TPM)
        async with limiter.acquire("org", RESOURCE, consume={"rpm": 500}):
            pass
        client = await repo._get_client()
        before = await _item(repo, "e1", 0)
        assert before is not None
        rpm_fi = bucket_attr("rpm", BUCKET_FIELD_FI)
        ran: list[str] = []

        async def lose_rpm() -> None:  # another writer removes the limit...
            ran.append("lost")
            await client.update_item(
                TableName=repo.table_name,
                Key=_key(repo, "e1", 0),
                UpdateExpression="REMOVE #f",
                ExpressionAttributeNames={"#f": rpm_fi},
            )

        async def restore_rpm() -> None:  # ...and it is back before `tpm` is debited alone
            ran.append("restored")
            await client.update_item(
                TableName=repo.table_name,
                Key=_key(repo, "e1", 0),
                UpdateExpression="SET #f = :f",
                ExpressionAttributeNames={"#f": rpm_fi},
                ExpressionAttributeValues={":f": before[rpm_fi]},
            )

        await _before_soft_debits(repo, monkeypatch, "e1", lose_rpm, restore_rpm)
        with pytest.raises(RateLimitExceeded):
            async with limiter.acquire(
                "e1", RESOURCE, consume={"rpm": 600, "tpm": 40}, limits=[RPM, TPM]
            ):
                pass

        assert ran == ["lost", "restored"]
        assert await _balances(repo, "e1", "rpm", 1, clock.now) == [997_000]
        assert await _balances(repo, "e1", "tpm", 1, clock.now) == [99_997_000]
        after = await _item(repo, "e1", 0)
        assert after is not None
        for name in ("rpm", "tpm"):
            assert (
                after[bucket_attr(name, BUCKET_FIELD_TC)]
                == before[bucket_attr(name, BUCKET_FIELD_TC)]
            ), name
            assert bucket_attr(name, schema.BUCKET_FIELD_TK) not in after, name


class TestTheAggregatorRaise:
    """`processor.raise_bucket_shards`, through a wire-format client on moto."""

    @staticmethod
    def _client():
        import boto3

        return boto3.client("dynamodb", region_name="us-east-1")

    async def test_it_raises_and_conserves(self, limiter, clock) -> None:
        from zae_limiter_aggregator.processor import raise_bucket_shards

        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=300)
        before = await _balances(repo, "e1", "rpm", 1, clock.now)
        raised = raise_bucket_shards(
            self._client(), repo.table_name, repo._namespace_id, "e1", RESOURCE, 1, clock.now
        )
        assert raised == 2
        after = await _balances(repo, "e1", "rpm", 2, clock.now)
        assert sum(b for b in after if b is not None) == before[0]

    async def test_it_gives_up_on_a_live_marker_at_the_cap_and_on_an_empty_plan(
        self, limiter, clock
    ) -> None:
        from zae_limiter_aggregator.processor import raise_bucket_shards

        repo = limiter._repository
        client = self._client()
        args = (repo.table_name, repo._namespace_id, "e1", RESOURCE)
        assert raise_bucket_shards(client, *args, schema.MAX_SHARD_COUNT, clock.now) == (
            schema.MAX_SHARD_COUNT
        )
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        await _hold(repo, "e1", 0, clock.now + 500, clock.now)
        assert raise_bucket_shards(client, *args, 1, clock.now) == 1  # another raise holds it
        clock.now += 501
        # Asked to raise from 2 while shard 0 stores 1: a collapse lowered the
        # count since the caller learned it (ADR-157), so nothing is raised.
        assert raise_bucket_shards(client, *args, 2, clock.now) == 2
        assert (await _item(repo, "e1", 0))["shard_count"]["N"] == "1"
        # Asked to raise from 2 while slot 1 has no item and shard 0 stores 2:
        # it is created empty with its split (ADR-156), shard 0 split as ever.
        client.update_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(repo._namespace_id, "e1", RESOURCE, 0)},
                "SK": {"S": schema.sk_state()},
            },
            UpdateExpression="SET shard_count = :c",
            ExpressionAttributeValues={":c": {"N": "2"}},
        )
        assert raise_bucket_shards(client, *args, 2, clock.now) == 4
        assert (await _balances(repo, "e1", "rpm", 4, clock.now))[1] == 0

    async def test_it_gives_up_on_a_quota_only_bucket_and_on_a_cancelled_transaction(
        self, limiter, clock
    ) -> None:
        from unittest.mock import MagicMock

        from botocore.exceptions import ClientError

        from zae_limiter_aggregator.processor import raise_bucket_shards

        repo = limiter._repository
        await repo.set_limits("q1", [QUOTA], resource=RESOURCE)
        await _spend_on(limiter, "q1", 0, rpd=1)
        args = (repo.table_name, repo._namespace_id, "q1", RESOURCE)
        assert raise_bucket_shards(self._client(), *args, 1, clock.now) == 1
        assert schema.BUCKET_FIELD_RAISE not in (await _item(repo, "q1", 0) or {})

        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        real = self._client()
        client = MagicMock(wraps=real)
        client.transact_write_items.side_effect = ClientError(
            {"Error": {"Code": "TransactionCanceledException"}}, "TransactWriteItems"
        )
        args = (repo.table_name, repo._namespace_id, "e1", RESOURCE)
        assert raise_bucket_shards(client, *args, 1, clock.now) == 1
        assert schema.BUCKET_FIELD_RAISE not in (await _item(repo, "e1", 0) or {})

    async def test_a_marker_that_cannot_be_removed_lapses(self, limiter, clock) -> None:
        from unittest.mock import MagicMock

        from botocore.exceptions import ClientError

        from zae_limiter_aggregator.processor import raise_bucket_shards

        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        real = self._client()

        def update_item(**kwargs):
            if kwargs.get("UpdateExpression") == "REMOVE #rx":
                raise ClientError({"Error": {"Code": "ThrottlingException"}}, "UpdateItem")
            return real.update_item(**kwargs)

        client = MagicMock()
        client.update_item.side_effect = update_item
        client.transact_write_items.side_effect = ClientError(
            {"Error": {"Code": "TransactionCanceledException"}}, "TransactWriteItems"
        )
        args = (repo.table_name, repo._namespace_id, "e1", RESOURCE)
        assert raise_bucket_shards(client, *args, 1, clock.now) == 1
        item = await _item(repo, "e1", 0)
        assert item is not None and schema.BUCKET_FIELD_RAISE in item  # lapses at its deadline

    async def test_any_marker_error_gives_up(self, limiter, clock) -> None:
        from unittest.mock import MagicMock

        from botocore.exceptions import ClientError

        from zae_limiter_aggregator.processor import raise_bucket_shards

        repo = limiter._repository
        client = MagicMock()
        client.update_item.side_effect = ClientError(
            {"Error": {"Code": "ThrottlingException"}}, "UpdateItem"
        )
        args = (repo.table_name, repo._namespace_id, "e1", RESOURCE)
        assert raise_bucket_shards(client, *args, 1, clock.now) == 1
        client.transact_write_items.assert_not_called()


def _aggregator_logs(capsys) -> list[dict[str, Any]]:
    """Every record the aggregator's structured logger printed since the last read."""
    import json

    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line]


def _names_the_entity(record: dict[str, Any], entity_id: str = "e1") -> bool:
    """Whether a log record carries the entity id anywhere: it is routinely an API key."""
    import json

    return entity_id in json.dumps(record)


class TestTheAggregatorRaiseSaysWhyItFailed:
    """A raise that can never succeed was logged like a lost race, at debug (#866).

    The aggregator's half of #860: a lost race is nothing to report, a throttle
    clears, and anything else fails the same way on every batch. None of them
    fails the batch, each removes its markers, and none logs the entity id.
    """

    @staticmethod
    def _wrapping(real, *, transaction=None, marker=None):
        """A wire-format client whose raise transaction or marker write fails."""
        from unittest.mock import MagicMock

        client = MagicMock(wraps=real)
        if transaction is not None:
            client.transact_write_items.side_effect = transaction
        if marker is not None:
            mark = shard_raise.marker_write(0, 0)["UpdateExpression"]

            def update_item(**kwargs):
                if kwargs.get("UpdateExpression") == mark:
                    raise marker
                return real.update_item(**kwargs)

            client.update_item.side_effect = update_item
        return client

    async def _raise(self, limiter, clock, capsys, **faults) -> list[dict[str, Any]]:
        """One failed raise of ``e1``; its log records, once the count and markers are checked."""
        from zae_limiter_aggregator.processor import raise_bucket_shards

        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        client = self._wrapping(TestTheAggregatorRaise._client(), **faults)
        capsys.readouterr()
        raised = raise_bucket_shards(
            client, repo.table_name, repo._namespace_id, "e1", RESOURCE, 1, clock.now
        )
        assert raised == 1  # the count is left, and nothing is raised out of the batch
        assert schema.BUCKET_FIELD_RAISE not in (await _item(repo, "e1", 0) or {})
        records = _aggregator_logs(capsys)
        assert not any(_names_the_entity(record) for record in records)
        assert not any("exception" in record for record in records)  # no traceback either
        return records

    @pytest.mark.parametrize(
        "lost",
        [("ConditionalCheckFailed",), ("None", "TransactionConflict", "ConditionalCheckFailed")],
    )
    async def test_a_lost_race_is_still_a_debug_line(self, limiter, clock, capsys, lost) -> None:
        records = await self._raise(limiter, clock, capsys, transaction=_cancelled(*lost))
        assert [record["level"] for record in records] == ["DEBUG"]

    @pytest.mark.parametrize(
        "throttle",
        [
            _cancelled("None", "ThrottlingError"),
            _cancelled("ProvisionedThroughputExceeded", "ConditionalCheckFailed"),
            _call_error("ThrottlingException"),
            _call_error("ProvisionedThroughputExceededException"),
            _call_error("RequestLimitExceeded"),
        ],
    )
    async def test_a_throttled_raise_is_a_warning(self, limiter, clock, capsys, throttle) -> None:
        records = await self._raise(limiter, clock, capsys, transaction=throttle)
        assert [record["level"] for record in records] == ["WARNING"]
        assert records[0]["resource"] == RESOURCE

    @pytest.mark.parametrize(
        ("failure", "names"),
        [
            (_cancelled("None", "ValidationError"), "ValidationError"),
            (_cancelled("ItemCollectionSizeLimitExceeded"), "ItemCollectionSizeLimitExceeded"),
            (_cancelled("ThrottlingError", "ValidationError"), "ValidationError"),
            (_cancelled(), "TransactionCanceledException"),  # it gives no reason
            (_denied(), "AccessDeniedException"),
            (_call_error("InternalServerError"), "InternalServerError"),
        ],
    )
    async def test_any_other_failure_is_an_error(
        self, limiter, clock, capsys, failure, names
    ) -> None:
        records = await self._raise(limiter, clock, capsys, transaction=failure)
        assert [record["level"] for record in records] == ["ERROR"]
        assert records[0]["resource"] == RESOURCE
        assert names in records[0]["error"]

    async def test_an_error_names_no_item_dynamodb_quoted(self, limiter, clock, capsys) -> None:
        """DynamoDB's own text can quote the item, whose key holds the entity id."""
        from botocore.exceptions import ClientError

        quoting = ClientError(
            {
                "Error": {
                    "Code": "TransactionCanceledException",
                    "Message": "Transaction cancelled for ns/BUCKET#e1#gpt-4#0 [ValidationError]",
                },
                "CancellationReasons": [
                    {"Code": "ValidationError", "Message": "item e1 is too large"}
                ],
            },
            "TransactWriteItems",
        )
        records = await self._raise(limiter, clock, capsys, transaction=quoting)
        assert records[0]["error"] == "ClientError TransactionCanceledException [ValidationError]"

    async def test_a_transaction_that_gets_no_reply_is_an_error(
        self, limiter, clock, capsys
    ) -> None:
        """A connection failure is no ``ClientError``: it left the markers set and raised."""
        from botocore.exceptions import EndpointConnectionError

        down = EndpointConnectionError(endpoint_url="https://dynamodb.us-east-1.amazonaws.com")
        records = await self._raise(limiter, clock, capsys, transaction=down)
        assert [record["level"] for record in records] == ["ERROR"]
        assert records[0]["error"] == "EndpointConnectionError"

    async def test_a_plan_that_cannot_be_computed_is_an_error(
        self, limiter, clock, capsys, monkeypatch
    ) -> None:
        def overflow(*args, **kwargs):
            raise fi.FillInstantOverflowError("fill instant of e1 is outside the range")

        monkeypatch.setattr(shard_raise, "plan_raise", overflow)
        records = await self._raise(limiter, clock, capsys)
        assert [record["level"] for record in records] == ["ERROR"]
        assert records[0]["error"] == "FillInstantOverflowError"

    @pytest.mark.parametrize(
        ("failure", "level"),
        [
            (_call_error("TransactionConflictException", "UpdateItem"), "DEBUG"),
            (_call_error("ThrottlingException", "UpdateItem"), "WARNING"),
            (_denied("UpdateItem"), "ERROR"),
            (_call_error("ValidationException", "UpdateItem"), "ERROR"),
        ],
    )
    async def test_a_failed_marker_write_is_classified_the_same_way(
        self, limiter, clock, capsys, failure, level
    ) -> None:
        """A marker write that failed for good logged nothing at all."""
        records = await self._raise(limiter, clock, capsys, marker=failure)
        assert [record["level"] for record in records] == [level]

    async def test_a_marker_write_that_gets_no_reply_removes_the_markers_taken(
        self, two_shards, clock, capsys
    ) -> None:
        """Raised from the loop it left shard 0 marked until its deadline."""
        from botocore.exceptions import EndpointConnectionError

        from zae_limiter_aggregator.processor import raise_bucket_shards

        repo = two_shards
        real = TestTheAggregatorRaise._client()
        mark = shard_raise.marker_write(0, 0)["UpdateExpression"]
        down = EndpointConnectionError(endpoint_url="https://dynamodb.us-east-1.amazonaws.com")

        def update_item(**kwargs):
            if kwargs.get("UpdateExpression") == mark and kwargs["Key"]["PK"]["S"].endswith("#1"):
                raise down
            return real.update_item(**kwargs)

        from unittest.mock import MagicMock

        client = MagicMock(wraps=real)
        client.update_item.side_effect = update_item
        capsys.readouterr()
        raised = raise_bucket_shards(
            client, repo.table_name, repo._namespace_id, "e1", RESOURCE, 2, clock.now
        )
        assert raised == 2
        await _assert_left_at_two_shards(repo)
        records = _aggregator_logs(capsys)
        assert [record["level"] for record in records] == ["ERROR"]
        assert not any(_names_the_entity(record) for record in records)

    async def test_a_marker_that_landed_before_its_reply_was_lost_is_removed(
        self, two_shards, clock, capsys
    ) -> None:
        """The shard whose write failed was never released: it answered 429s for 2 s."""
        from unittest.mock import MagicMock

        from botocore.exceptions import EndpointConnectionError

        from zae_limiter_aggregator.processor import raise_bucket_shards

        repo = two_shards
        real = TestTheAggregatorRaise._client()
        mark = shard_raise.marker_write(0, 0)["UpdateExpression"]

        def update_item(**kwargs):
            reply = real.update_item(**kwargs)
            if kwargs.get("UpdateExpression") == mark and kwargs["Key"]["PK"]["S"].endswith("#1"):
                raise EndpointConnectionError(endpoint_url="https://dynamodb.invalid")
            return reply

        client = MagicMock(wraps=real)
        client.update_item.side_effect = update_item
        capsys.readouterr()
        raised = raise_bucket_shards(
            client, repo.table_name, repo._namespace_id, "e1", RESOURCE, 2, clock.now
        )
        assert raised == 2
        await _assert_left_at_two_shards(repo)
        assert [record["level"] for record in _aggregator_logs(capsys)] == ["ERROR"]

    async def test_the_marker_its_own_resent_write_left_is_this_raises(
        self, two_shards, clock, capsys
    ) -> None:
        """The SDK re-sends a write whose reply was lost: the second send fails on the first's.

        Read as another raise's marker, the raise gave up and left its own
        marker on that shard until the deadline.
        """
        from unittest.mock import MagicMock

        from botocore.exceptions import ClientError

        from zae_limiter_aggregator.processor import raise_bucket_shards

        repo = two_shards
        real = TestTheAggregatorRaise._client()
        mark = shard_raise.marker_write(0, 0)["UpdateExpression"]

        def update_item(**kwargs):
            reply = real.update_item(**kwargs)
            if kwargs.get("UpdateExpression") == mark and kwargs["Key"]["PK"]["S"].endswith("#1"):
                try:
                    real.update_item(**kwargs)  # the SDK's second send
                except ClientError as refused:
                    refused.response["ResponseMetadata"]["RetryAttempts"] = 1
                    raise
            return reply

        client = MagicMock(wraps=real)
        client.update_item.side_effect = update_item
        capsys.readouterr()
        raised = raise_bucket_shards(
            client, repo.table_name, repo._namespace_id, "e1", RESOURCE, 2, clock.now
        )
        assert raised == 4
        for shard in range(4):
            item = await _item(repo, "e1", shard)
            assert schema.BUCKET_FIELD_RAISE not in item
            assert item["shard_count"] == {"N": "4"}
        assert [r["level"] for r in _aggregator_logs(capsys) if r["level"] != "DEBUG"] == []

    async def test_an_unreadable_count_on_its_own_resent_marker_is_kept_in(
        self, two_shards, clock, capsys
    ) -> None:
        """A re-sent marker write whose image holds a count that cannot be read.

        Raised from the handler of the failed condition, it escaped the raise
        with both markers set and put an error on the batch.
        """
        from unittest.mock import MagicMock

        from botocore.exceptions import ClientError

        from zae_limiter_aggregator.processor import raise_bucket_shards

        repo = two_shards
        real = TestTheAggregatorRaise._client()
        mark = shard_raise.marker_write(0, 0)["UpdateExpression"]

        def update_item(**kwargs):
            reply = real.update_item(**kwargs)
            if kwargs.get("UpdateExpression") == mark and kwargs["Key"]["PK"]["S"].endswith("#1"):
                try:
                    real.update_item(**kwargs)  # the SDK's second send
                except ClientError as refused:
                    refused.response["ResponseMetadata"]["RetryAttempts"] = 1
                    refused.response["Item"]["shard_count"] = {"N": "1.5"}
                    raise
            return reply

        client = MagicMock(wraps=real)
        client.update_item.side_effect = update_item
        capsys.readouterr()
        raised = raise_bucket_shards(
            client, repo.table_name, repo._namespace_id, "e1", RESOURCE, 2, clock.now
        )
        assert raised == 2
        await _assert_left_at_two_shards(repo)
        assert [record["level"] for record in _aggregator_logs(capsys)] == ["ERROR"]

    async def test_another_raises_live_marker_is_no_failure(self, limiter, clock, capsys) -> None:
        """A shard another raise holds is a lost race with nothing to report."""
        from zae_limiter_aggregator.processor import raise_bucket_shards

        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        await _hold(repo, "e1", 0, clock.now + 500, clock.now)
        capsys.readouterr()
        args = (repo.table_name, repo._namespace_id, "e1", RESOURCE)
        assert raise_bucket_shards(TestTheAggregatorRaise._client(), *args, 1, clock.now) == 1
        assert [r["level"] for r in _aggregator_logs(capsys) if r["level"] != "DEBUG"] == []

    async def test_a_failed_raise_does_not_fail_proactive_sharding(
        self, limiter, clock, capsys, monkeypatch
    ) -> None:
        """One bucket's failed raise must not put an error on the batch."""
        import boto3

        from zae_limiter_aggregator import processor

        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        failing = self._wrapping(TestTheAggregatorRaise._client(), transaction=_denied())
        monkeypatch.setattr(processor.boto3, "client", lambda *args, **kwargs: failing)
        table = boto3.resource("dynamodb", region_name="us-east-1").Table(repo.table_name)
        state = processor.BucketRefillState(
            namespace_id=repo._namespace_id,
            entity_id="e1",
            resource=RESOURCE,
            rf_ms=clock.now,
            limits={
                "rpm": processor.LimitRefillInfo(
                    tc_delta=0, tk_milli=0, cp_milli=1_000_000, ra_milli=1_000_000, rp_ms=60_000
                )
            },
        )
        assert state.holds_dripping
        capsys.readouterr()
        raised = processor.try_proactive_shard(
            table,
            state,
            wcu_tk_milli=0,
            wcu_capacity_milli=1_000_000,
            wcu_refill_amount_milli=0,
            wcu_refill_period_ms=1000,
            now_ms=clock.now,
        )
        assert raised is False
        assert [record["level"] for record in _aggregator_logs(capsys)] == ["ERROR"]


class TestTheProvisionerSyncWaits:
    async def test_a_live_marker_is_waited_out(self, limiter, clock, monkeypatch) -> None:
        import boto3

        from zae_limiter_provisioner import bucket_sync

        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        await _hold(repo, "e1", 0, clock.now + 700, clock.now)
        slept: list[float] = []

        def sleep(seconds: float) -> None:
            slept.append(seconds)
            clock.now += int(seconds * 1000) + 1

        monkeypatch.setattr(bucket_sync.time, "sleep", sleep)
        monkeypatch.setattr(bucket_sync, "read_clock_ms", lambda: clock.now)
        expr, names, values = bucket_sync.build_bucket_param_update(
            {"rpm": {"capacity": 500, "refill_amount": 500, "refill_period": 60}},
            ttl_multiplier=0,
            stale_limit_names=None,
            now_ms=clock.now,
        )
        assert bucket_sync._update_one_shard(
            boto3.client("dynamodb", region_name="us-east-1"),
            repo.table_name,
            pk_bucket(repo._namespace_id, "e1", RESOURCE, 0),
            expr,
            names,
            values,
        )
        assert slept and slept[0] <= 0.7
        item = await _item(repo, "e1", 0)
        assert item is not None and item["b_rpm_cp"] == {"N": "500000"}


async def _to_legacy(repo, entity_id: str) -> None:
    """Rewrite shard 0 into the pre-#821 shape: `rpm` and `wcu` as `tk`, no `xi`."""
    item = await _item(repo, entity_id, 0)
    assert item is not None
    now = repo._now_ms()
    client = await repo._get_client()
    await client.update_item(
        TableName=repo.table_name,
        Key=_key(repo, entity_id, 0),
        UpdateExpression=(
            "SET b_rpm_tk = :t, b_wcu_tk = :w, rf = :now REMOVE b_rpm_fi, b_wcu_fi, xi"
        ),
        ExpressionAttributeValues={
            ":t": {"N": str(balance_milli(repo, item, "rpm", now))},
            ":w": {"N": str(balance_milli(repo, item, schema.WCU_LIMIT_NAME, now))},
            ":now": {"N": str(now)},
        },
    )
    repo._fill_images.clear()


class TestALegacyItemAndTheMarker:
    async def test_todays_write_answers_contended(self, limiter, clock) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1)
        await _to_legacy(repo, "e1")
        await _hold(repo, "e1", 0, clock.now + 1_000, clock.now)
        with pytest.raises(RateLimitExceeded) as caught:
            await _spend_on(limiter, "e1", 0, rpm=1)
        assert caught.value.contended

    async def test_a_raise_landing_before_the_retry_is_contended(self, limiter, clock) -> None:
        """A quota-only request on a mixed item takes the consumption-only retry
        when its lock is lost; a marker stamped meanwhile refuses it too."""
        repo = limiter._repository
        await repo.set_limits("e1", [RPM, QUOTA], resource=RESOURCE)
        await _spend_on(limiter, "e1", 0, rpm=1, rpd=1)
        real = repo.transact_write
        held = []

        async def raise_first(items, *args, **kwargs):
            if not held:
                held.append(True)
                await _hold(repo, "e1", 0, clock.now + 1_000, clock.now)
            return await real(items, *args, **kwargs)

        repo.transact_write = raise_first
        slow = RateLimiter(repository=repo, speculative_writes=False)
        before = await _item(repo, "e1", 0)
        with pytest.raises(RateLimitExceeded) as caught:
            async with slow.acquire("e1", RESOURCE, consume={"rpd": 1}):
                pass
        assert caught.value.contended
        after = await _item(repo, "e1", 0)
        assert before is not None and after is not None
        assert after["b_rpd_tk"] == before["b_rpd_tk"]  # nothing debited
