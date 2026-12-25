"""A shard-count write stays in the bucket generation it was computed in (ADR-157, #876, #863).

Every shard of a bucket must agree on ``shard_count``: each sizes its share
from the count it stores. A doubling writes the new count to shard 0 and then
stamps the siblings. Those stamps, the planner's count raise and the repair of
a created quota shard are conditioned on the bucket generation ``sgen`` their
caller saw, so one computed before a collapse never lands on a shard of the
bucket that replaced it, and a sibling of another generation than shard 0's is
left as it is.
"""

from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError

from tests.fixtures.capacity import CapacityCounter, _counting_client
from tests.fixtures.sharding import pinned_shard
from tests.unit.test_fill_instant_fast_path import Clock
from tests.unit.test_shard_raise import QUOTA, RESOURCE, T0, _item, _spend_on
from zae_limiter import Limit, OnUnavailable, RateLimitExceeded
from zae_limiter.exceptions import PermissionDenied

PER_DAY = Limit.per_day("rpm", 1000)


@pytest.fixture
def clock(limiter) -> Clock:
    clock = Clock(T0)
    limiter._repository._now_ms = lambda: clock.now
    return clock


async def _row(repo, shard: int) -> dict:
    row = await _item(repo, "e1", shard)
    assert row is not None, f"shard {shard} does not exist"
    return row


async def _put(repo, shard: int, **changes) -> dict:
    """Write ``changes`` (None removes) onto the shard's item, as another writer would."""
    row = await _row(repo, shard)
    for name, value in changes.items():
        if value is None:
            row.pop(name, None)
        else:
            row[name] = {"N": str(value)}
    client = await repo._get_client()
    await client.put_item(TableName=repo.table_name, Item=row)
    return row


async def _counts(repo, shards: int = 2) -> list[int]:
    rows = [await _item(repo, "e1", shard) for shard in range(shards)]
    return [int(row["shard_count"]["N"]) for row in rows if row is not None]


async def _put_generation(repo, entity_id: str, shard: int, generation: int) -> None:
    """Rewrite one shard of ``entity_id`` as carrying ``generation``."""
    row = await _item(repo, entity_id, shard)
    row["sgen"] = {"N": str(generation)}
    client = await repo._get_client()
    await client.put_item(TableName=repo.table_name, Item=row)


def _generation(row: dict) -> int:
    return int(row["sgen"]["N"])


@pytest.fixture
async def quota_pair(limiter, clock):
    """A quota-only bucket of ``e1`` on two shards of one generation."""
    repo = limiter._repository
    await repo.set_limits("e1", [QUOTA], resource=RESOURCE)
    await _spend_on(limiter, "e1", 0, rpd=1)
    assert await repo.bump_shard_count("e1", RESOURCE, 1) == 2
    await _spend_on(limiter, "e1", 1, rpd=1)
    assert await _counts(repo) == [2, 2]
    return repo


async def test_a_stamp_that_races_a_collapse_leaves_the_new_bucket_alone(
    limiter, quota_pair, clock, monkeypatch
):
    """#876: the doubling's sibling stamp goes out after a collapse and a new doubling."""
    repo = quota_pair
    send = repo._propagate_shard_count
    held = []

    async def after_a_collapse(*args, **kwargs):
        if not held:
            held.append(True)
            clock.now += 10
            await repo.collapse_shards("e1", RESOURCE)
            assert await repo.bump_shard_count("e1", RESOURCE, 1) == 2
            await _spend_on(limiter, "e1", 1, rpd=1)
        return await send(*args, **kwargs)

    monkeypatch.setattr(repo, "_propagate_shard_count", after_a_collapse)

    await repo.bump_shard_count("e1", RESOURCE, 2)

    assert held
    rows = [await _row(repo, shard) for shard in (0, 1)]
    assert [int(row["shard_count"]["N"]) for row in rows] == [2, 2]
    assert _generation(rows[0]) == _generation(rows[1]) > T0
    assert repo._entity_cache[(repo._namespace_id, "e1")][2][RESOURCE] == 2


async def test_a_stamp_is_one_conditional_write_and_no_read(limiter, quota_pair):
    repo = quota_pair
    generation = _generation(await _row(repo, 0))
    counter = CapacityCounter()
    with _counting_client(counter, limiter):
        assert await repo._propagate_shard_count("e1", RESOURCE, 2, 4, generation) == 1
    assert counter.update_item == 1
    assert counter.total_rcus == 0
    assert counter.total_wcus == 1
    assert await _counts(repo) == [2, 4]


@pytest.mark.parametrize("other", [T0 + 1, T0 - 1, None], ids=["newer", "older", "unstamped"])
async def test_a_stamp_leaves_a_sibling_of_another_generation_alone(quota_pair, other):
    """#863: it is not part of the bucket the doubling was made on, and is not counted."""
    repo = quota_pair
    before = await _put(repo, 1, sgen=other)
    assert await repo._propagate_shard_count("e1", RESOURCE, 2, 4, T0) == 0
    assert await _row(repo, 1) == before


async def test_an_item_with_no_generation_counts_as_generation_0(quota_pair):
    repo = quota_pair
    for shard in (0, 1):
        await _put(repo, shard, sgen=None)
    assert await repo._propagate_shard_count("e1", RESOURCE, 2, 4, 0) == 1
    assert await _counts(repo) == [2, 4]
    await _put(repo, 1, sgen=0)
    assert await repo._propagate_shard_count("e1", RESOURCE, 2, 8, 0) == 1
    assert await _counts(repo) == [2, 8]


@pytest.mark.parametrize("other", [T0 + 1, None], ids=["newer", "unstamped"])
async def test_the_count_raise_leaves_a_sibling_of_another_generation_alone(quota_pair, other):
    """The planner's raise freezes a grant size too: neither lands on another bucket's shard."""
    repo = quota_pair
    before = await _put(repo, 1, sgen=other, b_rpd_gc=None)
    raised = await repo._freeze_and_raise_shard_counts("e1", RESOURCE, [(1, [("rpd", 2)], T0)], 4)
    assert raised == 0
    assert await _row(repo, 1) == before


async def test_the_count_raise_reaches_a_sibling_of_the_generation_read(quota_pair):
    repo = quota_pair
    await _put(repo, 1, b_rpd_gc=None)
    raised = await repo._freeze_and_raise_shard_counts("e1", RESOURCE, [(1, [("rpd", 2)], T0)], 4)
    assert raised == 1
    row = await _row(repo, 1)
    assert (row["shard_count"], row["b_rpd_gc"]) == ({"N": "4"}, {"N": "2"})


@pytest.mark.parametrize("other", [T0 + 1, None], ids=["newer", "unstamped"])
async def test_a_created_shard_of_another_generation_is_not_repaired(quota_pair, other):
    """The repair raises a shard a doubling overtook, on shard 0's bucket only."""
    repo = quota_pair
    await _put(repo, 0, shard_count=4)
    before = await _put(repo, 1, sgen=other)
    assert await repo.repair_created_quota_shard("e1", RESOURCE, 1, 2, ["rpd"]) is False
    assert await _row(repo, 1) == before


async def test_a_created_shard_a_doubling_overtook_is_still_repaired(quota_pair):
    repo = quota_pair
    await _put(repo, 0, shard_count=4)
    assert await repo.repair_created_quota_shard("e1", RESOURCE, 1, 2, ["rpd"]) is True
    assert await _counts(repo) == [4, 4]


@pytest.fixture
async def short_sibling(limiter, clock):
    """``e1`` on two shards, the slow path only; shard 1 spent to its last token."""
    repo = limiter._repository
    await repo.set_limits("e1", [PER_DAY], resource=RESOURCE)
    await _spend_on(limiter, "e1", 0, rpm=1)
    assert await repo.raise_shards("e1", RESOURCE, 1) == 2
    await _spend_on(limiter, "e1", 1, rpm=499)
    limiter._speculative_writes = False
    return repo


async def test_a_short_sibling_still_answers_from_its_own_balance(limiter, short_sibling):
    with pytest.raises(RateLimitExceeded) as exc:
        await _spend_on(limiter, "e1", 1, rpm=1)
    assert not exc.value.contended
    assert exc.value.retry_after_seconds > 60


@pytest.mark.parametrize("other", [T0 + 1, None], ids=["newer", "unstamped"])
async def test_a_short_sibling_of_another_generation_is_contended_and_not_written(
    limiter, short_sibling, other
):
    """#863: the slow path rejected before its commit, where the generation is checked.

    The sibling answered the ordinary 429 from a balance that is not shard
    0's bucket's, and the stamp correction was then written to it.
    """
    repo = short_sibling
    # An expired soft stamp config does not back: the rejection would remove it.
    before = await _put(repo, 1, sgen=other, b_rpm_soft=1)
    with pytest.raises(RateLimitExceeded) as exc:
        await _spend_on(limiter, "e1", 1, rpm=1)
    assert exc.value.contended
    assert exc.value.retry_after_seconds < 1
    assert await _row(repo, 1) == before


async def test_a_denied_check_of_a_rejected_pass_is_raised(limiter, short_sibling, monkeypatch):
    """A missing permission does not heal (#751): the check's read of shard 0
    was caught with every other error, and the pass answered an ordinary 429."""
    repo = short_sibling
    await _put(repo, 1, sgen=T0 + 1)

    async def denied(entity_id, resource):
        raise ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "no GetItem"}}, "GetItem"
        )

    monkeypatch.setattr(repo, "_read_shard_0_stamp", denied)
    with pytest.raises(PermissionDenied):
        await _spend_on(limiter, "e1", 1, rpm=1)


async def test_a_rejection_stands_when_its_check_fails(limiter, short_sibling, monkeypatch, caplog):
    """The check's read of shard 0 failed: the request was still rejected. Raised
    as an outage, ``on_unavailable=ALLOW`` would have admitted it unlimited."""
    repo = short_sibling
    await _put(repo, 1, sgen=T0 + 1)

    async def unavailable(entity_id, resource):
        raise ClientError(
            {"Error": {"Code": "InternalServerError", "Message": "try again"}}, "GetItem"
        )

    monkeypatch.setattr(repo, "_read_shard_0_stamp", unavailable)
    with pinned_shard(1), pytest.raises(RateLimitExceeded) as exc:
        async with limiter.acquire("e1", RESOURCE, {"rpm": 1}, on_unavailable=OnUnavailable.ALLOW):
            pass
    assert not exc.value.contended
    assert "could not be checked" in caplog.text
    assert "e1" not in caplog.text  # an entity id is routinely an API key


@pytest.mark.parametrize("other", [T0, T0 + 1], ids=["its-own", "another"])
async def test_a_real_rejection_outranks_a_parent_shard_of_another_generation(
    limiter, clock, other
):
    """A child out of its own allowance is rejected for the day, whatever its
    parent's shard is: checking every shard the pass read answered "busy,
    retry in 0.1 s" for as long as the parent's stray shard existed."""
    repo = limiter._repository
    await limiter.create_entity("parent")
    await limiter.create_entity("child", parent_id="parent", cascade=True)
    await repo.set_limits("parent", [PER_DAY], resource=RESOURCE)
    await repo.set_limits("child", [Limit.per_day("rpm", 5)], resource=RESOURCE)
    await _spend_on(limiter, "parent", 0, rpm=1)
    assert await repo.raise_shards("parent", RESOURCE, 1) == 2
    await _spend_on(limiter, "parent", 1, rpm=1)
    async with limiter.acquire("child", RESOURCE, {"rpm": 5}):
        pass
    await _put_generation(repo, "parent", 1, other)
    limiter._speculative_writes = False
    drawn = repo.select_shard

    def parent_on_shard_1(entity_id, resource, *args, **kwargs):
        shard, count = drawn(entity_id, resource, *args, **kwargs)
        return (1, count) if entity_id == "parent" else (shard, count)

    with patch.object(repo, "select_shard", parent_on_shard_1):
        with pytest.raises(RateLimitExceeded) as exc:
            async with limiter.acquire("child", RESOURCE, {"rpm": 1}):
                pass
    assert not exc.value.contended
    assert exc.value.retry_after_seconds > 60
    assert [status.entity_id for status in exc.value.violations] == ["child"]


@pytest.mark.parametrize(
    ("other", "quoted"),
    [(T0, {"child", "parent"}), (T0 + 1, {"child"})],
    ids=["its-own", "another"],
)
async def test_a_rejection_quotes_no_balance_of_a_stray_parent_shard(limiter, clock, other, quoted):
    """Child and parent are both short, the parent on a shard that is not its
    bucket's: the 429 is the child's, with the child's wait. With the stray
    shard's statuses left in, it named the parent as the limit to wait for and
    quoted 173 s where the child needed 12."""
    repo = limiter._repository
    await limiter.create_entity("parent")
    await limiter.create_entity("child", parent_id="parent", cascade=True)
    await repo.set_limits("parent", [PER_DAY], resource=RESOURCE)
    await repo.set_limits("child", [Limit.per_minute("rpm", 5)], resource=RESOURCE)
    await _spend_on(limiter, "parent", 0, rpm=1)
    assert await repo.raise_shards("parent", RESOURCE, 1) == 2
    await _spend_on(limiter, "parent", 1, rpm=499)
    with pinned_shard(0):
        async with limiter.acquire("child", RESOURCE, {"rpm": 5}):
            pass
    await _put_generation(repo, "parent", 1, other)
    limiter._speculative_writes = False
    drawn = repo.select_shard

    def parent_on_shard_1(entity_id, resource, *args, **kwargs):
        shard, count = drawn(entity_id, resource, *args, **kwargs)
        return (1, count) if entity_id == "parent" else (shard, count)

    with patch.object(repo, "select_shard", parent_on_shard_1):
        with pytest.raises(RateLimitExceeded) as exc:
            async with limiter.acquire("child", RESOURCE, {"rpm": 1}):
                pass
    assert not exc.value.contended
    assert {status.entity_id for status in exc.value.violations} == quoted
    assert {status.entity_id for status in exc.value.statuses} == quoted
    if quoted == {"child"}:
        assert exc.value.primary_violation.entity_id == "child"
        assert exc.value.retry_after_seconds < 60


async def test_a_rejection_keeps_a_parent_shard_only_the_cache_was_behind_on(limiter, clock):
    """Child and parent are both short, on shards of their own buckets, and this
    process still knows the parent's earlier generation. Asking shard 0 shows
    the shard is the bucket's: its rejection stands with the child's. Read as
    a stray, it was left out, and the 429 quoted 12 s where 173 s was right."""
    repo = limiter._repository
    await limiter.create_entity("parent")
    await limiter.create_entity("child", parent_id="parent", cascade=True)
    await repo.set_limits("parent", [PER_DAY], resource=RESOURCE)
    await repo.set_limits("child", [Limit.per_minute("rpm", 5)], resource=RESOURCE)
    await _spend_on(limiter, "parent", 0, rpm=1)
    assert await repo.raise_shards("parent", RESOURCE, 1) == 2
    await _spend_on(limiter, "parent", 1, rpm=499)
    with pinned_shard(0):
        async with limiter.acquire("child", RESOURCE, {"rpm": 5}):
            pass
    repo._adopt_bucket_generation("parent", RESOURCE, 2, T0 - 1)
    limiter._speculative_writes = False

    with pinned_shard(1):
        with pytest.raises(RateLimitExceeded) as exc:
            async with limiter.acquire("child", RESOURCE, {"rpm": 1}):
                pass
    assert not exc.value.contended
    assert {status.entity_id for status in exc.value.violations} == {"child", "parent"}
    assert exc.value.primary_violation.entity_id == "parent"
    assert exc.value.retry_after_seconds > 60
    assert repo._cached_bucket("parent", RESOURCE) == (T0, 2)


async def test_a_contended_rejection_quotes_no_balance_of_a_stray_parent_shard(limiter, clock):
    """The child's slot was granted nothing because its moves kept conflicting,
    and the parent is short on a shard that is not its bucket's: the contended
    429 is the child's alone. Built from every entry of the pass, it put the
    stray shard's balance back."""
    repo = limiter._repository
    await limiter.create_entity("parent")
    await limiter.create_entity("child", parent_id="parent", cascade=True)
    await repo.set_limits("parent", [PER_DAY], resource=RESOURCE)
    await repo.set_limits("child", [Limit.quota("rpm", 1000, cron="0 0 * * *")], resource=RESOURCE)
    await _spend_on(limiter, "parent", 0, rpm=1)
    assert await repo.raise_shards("parent", RESOURCE, 1) == 2
    await _spend_on(limiter, "parent", 1, rpm=499)
    with pinned_shard(0):
        async with limiter.acquire("child", RESOURCE, {"rpm": 1}):
            pass
    assert await repo.bump_shard_count("child", RESOURCE, 1) == 2
    await _put_generation(repo, "parent", 1, T0 + 1)

    with pinned_shard(1):
        with pytest.raises(RateLimitExceeded) as exc:
            await limiter._do_acquire(
                "child", RESOURCE, None, {"rpm": 1}, disable_moves=True, moves_contended=True
            )
    assert exc.value.contended
    assert {status.entity_id for status in exc.value.statuses} == {"child"}


@pytest.mark.parametrize("other", [T0, T0 + 1], ids=["its-own", "another"])
async def test_a_planned_part_corrects_stamps_only_in_shard_0s_generation(
    limiter, short_sibling, clock, other
):
    """A multi-resource acquire rejected on one resource corrects the stamps of
    the parts it planned and never committed, where the generation is checked."""
    repo = short_sibling
    await repo.set_limits("e1", [Limit.per_day("rpm", 1)], resource="other")
    async with limiter.acquire("e1", "other", {"rpm": 1}):
        pass
    clock.now += 600_000  # shard 1 has a few tokens again; "other" has none
    before = await _put(repo, 1, sgen=other, b_rpm_soft=1)
    with pinned_shard(1), pytest.raises(RateLimitExceeded) as exc:
        async with limiter.acquire("e1", "other", {"rpm": 1}, also={RESOURCE: {"rpm": 1}}):
            pass
    assert not exc.value.contended
    after = await _row(repo, 1)
    if other == T0:
        assert "b_rpm_soft" not in after
    else:
        assert after == before
