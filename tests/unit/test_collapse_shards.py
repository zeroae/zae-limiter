"""``Repository.collapse_shards`` collapses an over-sharded bucket to one shard (ADR-157, #747).

The flip stores ``shard_count = 1`` on shard 0 under a newer bucket generation,
the drain deletes every other shard, and the fold returns the dripping balance
each held, evaluated at the flip's instant, onto shard 0.
"""

from typing import Any
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError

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
from zae_limiter import Limit, RateLimiterUnavailable, ShardCollapseResult, schema, shard_lower
from zae_limiter.exceptions import VersionMismatchError
from zae_limiter.models import AuditAction


async def _sharded(limiter, clock, count: int, limits=(RPM, TPM)) -> Any:  # noqa: F811
    """A bucket raised to ``count`` shards, each spent on unevenly."""
    repo = limiter._repository
    await repo.set_limits("e1", list(limits), resource=RESOURCE)
    current = 1
    await _spend_on(limiter, "e1", 0, rpm=1, tpm=1)
    while current < count:
        current = await repo.raise_shards("e1", RESOURCE, current)
        for shard in range(current):
            await _spend_on(limiter, "e1", shard, rpm=1 + shard, tpm=37 * (shard + 1))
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


async def _stop_after_the_flip(repo) -> None:
    """Run a collapse that dies before it deletes a shard."""

    async def killed(*_args):
        raise RuntimeError("the process was killed")

    with patch.object(repo, "_drain_shard", killed):
        with pytest.raises(RuntimeError):
            await repo.collapse_shards("e1", RESOURCE)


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
        await repo.collapse_shards("e1", RESOURCE)
        # A process still believing the bucket has 8 shards (a cached image).
        repo._learn_shard_count("e1", RESOURCE, 8, meta=(False, None))
        assert repo._bucket_generations[(repo._namespace_id, "e1", RESOURCE)] > 0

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

    async def test_a_rerun_finishes_a_collapse_that_stopped_part_way(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        repo = await _sharded(limiter, clock, 8)
        real = repo._drain_shard
        calls: list[int] = []

        async def stop_after_three(entity_id, resource, shard, sgen):
            calls.append(shard)
            if len(calls) > 3:
                raise RuntimeError("the process was killed")
            return await real(entity_id, resource, shard, sgen)

        with patch.object(repo, "_drain_shard", stop_after_three):
            with pytest.raises(RuntimeError):
                await repo.collapse_shards("e1", RESOURCE)
        shard0 = await _item(repo, "e1", 0)
        assert shard0["shard_count"] == {"N": "1"}
        left = [s for s in range(1, 8) if await _item(repo, "e1", s) is not None]
        assert left, "the drain stopped part-way"

        result = await repo.collapse_shards("e1", RESOURCE)
        assert result.from_count == 1 and result.remaining == 0
        for shard in range(1, 8):
            assert await _item(repo, "e1", shard) is None

    async def test_refill_after_the_flip_is_not_folded_twice(self, limiter, clock) -> None:  # noqa: F811
        """S2: shard 0 earns refill at the full rate from the flip; a drained shard's
        balance is evaluated at the flip's instant, not at its own delete."""
        repo = limiter._repository
        await repo.set_limits("e1", [RPM], resource=RESOURCE)  # 1000 / min
        await _spend_on(limiter, "e1", 0, rpm=1)
        count = 1
        while count < 4:
            count = await repo.raise_shards("e1", RESOURCE, count)
        for shard in range(4):
            await _spend_on(limiter, "e1", shard, rpm=150)
        before = sum(b for b in await _balances(repo, "e1", "rpm", 4, clock.now) if b is not None)
        real = repo._drain_shard
        advanced = []

        async def after_thirty_seconds(entity_id, resource, shard, sgen):
            if not advanced:
                advanced.append(1)
                clock.now += 30_000  # the drain takes a while
            return await real(entity_id, resource, shard, sgen)

        with patch.object(repo, "_drain_shard", after_thirty_seconds):
            await repo.collapse_shards("e1", RESOURCE)

        (after,) = await _balances(repo, "e1", "rpm", 1, clock.now)
        refill = 1000 * 1000 * 30_000 // 60_000  # 30 s at the full rate
        assert after is not None
        assert before + refill - 8 <= after <= before + refill, (before, after)

    @pytest.mark.parametrize("raised_again", [False, True])
    async def test_a_rerun_does_not_fold_refill_shard_zero_already_earned(
        self,
        limiter,
        clock,  # noqa: F811
        raised_again,
    ) -> None:
        """#850 review: the rerun read leftover shards at its own clock, so a bucket
        empty at the flip admitted a minute's refill twice (1000, then 870 more)."""
        repo = limiter._repository
        await _emptied(limiter, clock, 8)
        await _stop_after_the_flip(repo)
        clock.now += 60_000
        await _spend_on(limiter, "e1", 0, rpm=1000)  # the whole minute's refill
        if raised_again:
            # A hot entity doubles the new bucket before the rerun: the rerun
            # flips again, and the old orphans still date from the first flip.
            client = await repo._get_client()
            await client.delete_item(TableName=repo.table_name, Key=_key(repo, "e1", 1))
            assert await repo.raise_shards("e1", RESOURCE, 1) == 2

        result = await repo.collapse_shards("e1", RESOURCE)

        assert result.from_count == (2 if raised_again else 1)
        assert result.drained == 7
        (after,) = await _balances(repo, "e1", "rpm", 1, clock.now)
        # Under one token: on this frozen clock the generation is a millisecond
        # past the flip (it must exceed the create's), worth 17 millitokens.
        assert after is not None and after < 1000

    async def test_a_debt_on_a_drained_shard_moves_to_shard_zero(self, limiter, clock) -> None:  # noqa: F811
        repo = await _sharded(limiter, clock, 4)
        with pinned_shard(2):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 1}) as lease:
                await lease.adjust(rpm=5000)
        before = sum(b for b in await _balances(repo, "e1", "rpm", 4, clock.now) if b is not None)
        assert before < 0
        tc = (await _item(repo, "e1", 0))[schema.bucket_attr("rpm", "tc")]

        await repo.collapse_shards("e1", RESOURCE)

        (after,) = await _balances(repo, "e1", "rpm", 1, clock.now)
        assert after is not None
        assert before - 8 <= after <= before + 8
        # Moving a debt is not new consumption.
        assert (await _item(repo, "e1", 0))[schema.bucket_attr("rpm", "tc")] == tc

    async def test_refill_spent_on_a_leftover_shard_is_not_charged_as_debt(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        """A shard that kept spending its refill for an hour after a stopped collapse
        owes nothing now; read at the old flip it would owe the whole hour."""
        repo = limiter._repository
        await _emptied(limiter, clock, 2)
        left = await _item(repo, "e1", 1)
        await _stop_after_the_flip(repo)
        flipped = clock.now
        clock.now += 3_600_000
        # What steady spending leaves: the fill instant at "just emptied" again.
        fi_attr = schema.bucket_attr("rpm", "fi")
        moved = int(left[fi_attr]["N"]) + 3_600_000 * 1_000_000
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key=_key(repo, "e1", 1),
            UpdateExpression="SET #f = :f",
            ExpressionAttributeNames={"#f": fi_attr},
            ExpressionAttributeValues={":f": {"N": str(moved)}},
        )
        image = await _item(repo, "e1", 1)
        assert shard_lower.fold_amounts(image, flipped, clock.now) == {}

        await repo.collapse_shards("e1", RESOURCE)

        (after,) = await _balances(repo, "e1", "rpm", 1, clock.now)
        assert after == 1000 * 1000

    async def test_a_shard_raised_after_the_flip_is_left_alone(self, limiter, clock) -> None:  # noqa: F811
        repo = await _sharded(limiter, clock, 2)
        await repo.collapse_shards("e1", RESOURCE)
        # A hot entity raises 1 -> 2 after the flip: the new shard carries the
        # new generation, and a drain of the same call must not delete it.
        assert await repo.raise_shards("e1", RESOURCE, 1) == 2
        shard1 = await _item(repo, "e1", 1)
        assert shard1 is not None and schema.BUCKET_FIELD_SGEN in shard1
        sgen = int(shard1[schema.BUCKET_FIELD_SGEN]["N"])
        assert await repo._drain_shard("e1", RESOURCE, 1, sgen) == (1, "kept", None)
        assert await _item(repo, "e1", 1) is not None
        # An older generation is deleted, its item returned.
        shard, outcome, image = await repo._drain_shard("e1", RESOURCE, 1, sgen + 1)
        assert (shard, outcome) == (1, "deleted") and image is not None

    async def test_a_live_raise_marker_is_waited_out_then_reported_busy(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        repo = await _sharded(limiter, clock, 2)
        client = await repo._get_client()
        far = clock.now + 10 * schema.RAISE_MARKER_MS
        await client.update_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(repo._namespace_id, "e1", RESOURCE, 1)},
                "SK": {"S": schema.sk_state()},
            },
            UpdateExpression="SET rx = :d",
            ExpressionAttributeValues={":d": {"N": str(far)}},
        )

        async def no_sleep(_s):
            return None

        with patch("zae_limiter.repository.asyncio.sleep", no_sleep):
            outcome = await repo._drain_shard("e1", RESOURCE, 1, 10**15)
        assert outcome[:2] == (1, "busy")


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
        plan = shard_lower.plan_flip("t", "ns", "e", "r", item, 2_000)
        assert (
            plan is not None and "b_rpm_fi" not in plan.update["ExpressionAttributeNames"].values()
        )
        assert shard_lower.fold_amounts(item, 2_000, 2_000) == {}

    def test_a_quota_without_a_refill_stamp_is_pinned_on_its_absence(self) -> None:
        quota = {
            "b_cal_cp": {"N": "50000"},
            "b_cal_ra": {"N": "0"},
            "b_cal_rp": {"N": "1000"},
            "b_cal_tk": {"N": "1"},
            "b_cal_rsched": {"S": "1m0h0"},
        }
        plan = shard_lower.plan_flip("t", "ns", "e", "r", self._item(**quota), 2_000)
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
        plan = shard_lower.plan_flip("t", "ns", "e", "r", self._item(**quota), 2_000)
        assert plan is not None
        assert plan.update["ExpressionAttributeValues"][":qt0"] == {"N": "50000"}

    def test_a_single_shard_is_not_flipped(self) -> None:
        assert shard_lower.plan_flip("t", "ns", "e", "r", {"shard_count": {"N": "1"}}, 5) is None

    def test_a_generation_is_newer_than_the_stored_one(self) -> None:
        item = {"shard_count": {"N": "4"}, "sgen": {"N": "9000000000000"}}
        plan = shard_lower.plan_flip("t", "ns", "e", "r", item, 5)
        assert plan is not None and plan.sgen == 9000000000001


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


class TestTheFlipRetries:
    async def _bump_xi(self, repo) -> None:
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(repo._namespace_id, "e1", RESOURCE, 0)},
                "SK": {"S": schema.sk_state()},
            },
            UpdateExpression="SET xi = xi + :one",
            ExpressionAttributeValues={":one": {"N": "1"}},
        )

    async def test_a_pin_lost_between_read_and_flip_is_planned_again(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        repo = await _sharded(limiter, clock, 2)
        real = repo._read_bucket_item
        reads: list[int] = []

        async def racing(entity_id, resource, shard):
            item = await real(entity_id, resource, shard)
            reads.append(shard)
            if len(reads) == 1:
                await self._bump_xi(repo)  # a write lands after the read
            return item

        async def no_sleep(_s):
            return None

        with patch.object(repo, "_read_bucket_item", racing):
            with patch("zae_limiter.repository.asyncio.sleep", no_sleep):
                result = await repo.collapse_shards("e1", RESOURCE)
        assert result.from_count == 2 and result.drained == 1

    async def test_a_shard_zero_that_never_settles_is_unavailable(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        repo = await _sharded(limiter, clock, 2)
        real = repo._read_bucket_item

        async def always_racing(entity_id, resource, shard):
            item = await real(entity_id, resource, shard)
            await self._bump_xi(repo)
            return item

        async def no_sleep(_s):
            return None

        with patch.object(repo, "_read_bucket_item", always_racing):
            with patch("zae_limiter.repository.asyncio.sleep", no_sleep):
                with pytest.raises(RateLimiterUnavailable):
                    await repo.collapse_shards("e1", RESOURCE)

    async def test_any_other_error_is_raised(self, limiter, clock) -> None:  # noqa: F811
        repo = await _sharded(limiter, clock, 2)
        client = await repo._get_client()
        boom = ClientError({"Error": {"Code": "ValidationException", "Message": "x"}}, "UpdateItem")
        real = client.update_item

        async def refuses_the_flip(**kwargs):
            if "#sg" in kwargs.get("ExpressionAttributeNames", {}):
                raise boom
            return await real(**kwargs)

        with patch.object(client, "update_item", refuses_the_flip):
            with pytest.raises(ClientError, match="ValidationException"):
                await repo.collapse_shards("e1", RESOURCE)

    async def test_a_raise_holding_shard_zero_is_waited_out(self, limiter, clock) -> None:  # noqa: F811
        repo = await _sharded(limiter, clock, 2)
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(repo._namespace_id, "e1", RESOURCE, 0)},
                "SK": {"S": schema.sk_state()},
            },
            UpdateExpression="SET rx = :d",
            ExpressionAttributeValues={":d": {"N": str(clock.now + 500)}},
        )

        async def lapse(_s):
            clock.now += 501

        with patch("zae_limiter.repository.asyncio.sleep", lapse):
            result = await repo.collapse_shards("e1", RESOURCE)
        assert result.drained == 1


class TestTheDrain:
    async def test_kept_and_busy_shards_are_reported_not_counted_as_drained(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        repo = await _sharded(limiter, clock, 4)
        real = repo._drain_shard

        async def outcomes(entity_id, resource, shard, sgen):
            if shard == 1:
                return shard, "kept", None
            if shard == 2:
                return shard, "busy", None
            return await real(entity_id, resource, shard, sgen)

        with patch.object(repo, "_drain_shard", outcomes):
            result = await repo.collapse_shards("e1", RESOURCE)
        assert result.drained == 1 and result.remaining == 1

    async def test_a_conflict_with_a_transaction_is_retried(self, limiter, clock) -> None:  # noqa: F811
        repo = await _sharded(limiter, clock, 2)
        client = await repo._get_client()
        real = client.delete_item
        calls: list[int] = []
        conflict = ClientError(
            {"Error": {"Code": "TransactionConflictException", "Message": "x"}}, "DeleteItem"
        )

        async def conflicted_once(**kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise conflict
            return await real(**kwargs)

        async def no_sleep(_s):
            return None

        with patch.object(client, "delete_item", conflicted_once):
            with patch("zae_limiter.repository.asyncio.sleep", no_sleep):
                assert (await repo._drain_shard("e1", RESOURCE, 1, 10**15))[1] == "deleted"

    async def test_a_delete_refused_for_no_live_reason_is_busy(self, limiter, clock) -> None:  # noqa: F811
        repo = await _sharded(limiter, clock, 2)
        client = await repo._get_client()
        raced = ClientError(
            {
                "Error": {"Code": "ConditionalCheckFailedException", "Message": "x"},
                "Item": {"PK": {"S": "x"}},
            },
            "DeleteItem",
        )
        with patch.object(client, "delete_item", side_effect=raced):
            assert await repo._drain_shard("e1", RESOURCE, 1, 10**15) == (1, "busy", None)

    async def test_any_other_delete_error_is_raised(self, limiter, clock) -> None:  # noqa: F811
        repo = await _sharded(limiter, clock, 2)
        client = await repo._get_client()
        boom = ClientError({"Error": {"Code": "ValidationException", "Message": "x"}}, "DeleteItem")
        with patch.object(client, "delete_item", side_effect=boom):
            with pytest.raises(ClientError):
                await repo._drain_shard("e1", RESOURCE, 1, 10**15)

    async def test_a_conflict_that_never_clears_leaves_the_shard_busy(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        repo = await _sharded(limiter, clock, 2)
        client = await repo._get_client()
        conflict = ClientError(
            {"Error": {"Code": "TransactionConflictException", "Message": "x"}}, "DeleteItem"
        )

        async def no_sleep(_s):
            return None

        with patch.object(client, "delete_item", side_effect=conflict):
            with patch("zae_limiter.repository.asyncio.sleep", no_sleep):
                outcome = await repo._drain_shard("e1", RESOURCE, 1, 10**15)
        assert outcome == (1, "busy", None)

    async def test_the_fold_has_nothing_to_do_for_quotas_or_a_missing_shard_zero(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        repo = await _sharded(limiter, clock, 2, limits=(RPM, QUOTA))
        image = await _item(repo, "e1", 1)
        await repo._fold_drained("e1", RESOURCE, [image], 0, clock.now)  # a quota is dropped
        await repo._fold_drained("e1", RESOURCE, [], 0, clock.now)
        rpm = await _sharded_image(limiter, clock)
        client = await repo._get_client()
        await client.delete_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(repo._namespace_id, "e1", RESOURCE, 0)},
                "SK": {"S": schema.sk_state()},
            },
        )
        await repo._fold_drained("e1", RESOURCE, [rpm], 0, clock.now)  # shard 0 is gone

    async def test_the_fold_needs_a_shard_zero_expressed_as_fill_instants(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        repo = await _sharded(limiter, clock, 2)
        image = await _item(repo, "e1", 1)
        real = repo._read_bucket_item

        async def without_xi(entity_id, resource, shard):
            item = await real(entity_id, resource, shard)
            assert item is not None
            item.pop(schema.BUCKET_FIELD_XI)
            return item

        with patch.object(repo, "_read_bucket_item", without_xi):
            await repo._fold_drained("e1", RESOURCE, [image], 0, clock.now)


async def _sharded_image(limiter, clock) -> dict[str, Any]:  # noqa: F811
    """A dripping shard's image from a second entity, for a fold with nowhere to go."""
    repo = limiter._repository
    await repo.set_limits("e2", [RPM], resource=RESOURCE)
    await _spend_on(limiter, "e2", 0, rpm=1)
    await repo.raise_shards("e2", RESOURCE, 1)
    image = await _item(repo, "e2", 1)
    assert image is not None
    return image
