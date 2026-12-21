"""Writes that move a balance check the bucket generation (ADR-157, #858).

A bucket item carries the generation ``sgen`` it belongs to. A lease's refund,
a counter credit and every debit are conditioned on it, so state a client holds
about one bucket never lands on the item that replaced it at the same key.
"""

import pytest

from tests.fixtures.balances import balance_milli
from tests.fixtures.sharding import pinned_shard
from tests.unit.test_fill_instant_fast_path import Clock
from tests.unit.test_shard_raise import QUOTA, RESOURCE, RPM, T0, _item, _spend_on
from zae_limiter import Limit, RateLimitExceeded


@pytest.fixture
def clock(limiter) -> Clock:
    clock = Clock(T0)
    limiter._repository._now_ms = lambda: clock.now
    return clock


async def _replace(repo, shard: int, generation: int | None) -> dict:
    """Put the shard's item back under another generation: the bucket was replaced."""
    row = await _item(repo, "e1", shard)
    assert row is not None
    if generation is None:
        row.pop("sgen", None)
    else:
        row["sgen"] = {"N": str(generation)}
    client = await repo._get_client()
    await client.put_item(TableName=repo.table_name, Item=row)
    return row


@pytest.fixture
async def split(limiter, clock):
    """``e1`` on two shards of one generation, both seen by this process."""
    repo = limiter._repository
    await repo.set_limits("e1", [RPM], resource=RESOURCE)
    await _spend_on(limiter, "e1", 0, rpm=1)
    assert await repo.raise_shards("e1", RESOURCE, 1) == 2
    await _spend_on(limiter, "e1", 1, rpm=1)
    return repo


async def test_a_rollback_does_not_credit_the_bucket_that_replaced_its_own(limiter, clock):
    """#858: delete and re-create the entity inside a lease, then roll the lease back."""
    repo = limiter._repository
    per_day = Limit.per_day("rpm", 1000)
    await repo.set_limits("e1", [per_day], resource=RESOURCE)
    with pytest.raises(RuntimeError, match="abort"):
        async with limiter.acquire("e1", RESOURCE, consume={"rpm": 400}):
            await repo.delete_entity("e1")
            await repo.set_limits("e1", [per_day], resource=RESOURCE)
            clock.now += 5
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 1000}):
                pass
            raise RuntimeError("abort")
    item = await _item(repo, "e1", 0)
    assert item is not None
    assert balance_milli(repo, item, "rpm", clock.now) == 0


@pytest.mark.parametrize("limit", [RPM, QUOTA], ids=["rate", "quota"])
@pytest.mark.parametrize("warm", [False, True], ids=["created", "fast-path"])
async def test_a_rollback_leaves_a_bucket_of_another_generation_alone(limiter, clock, limit, warm):
    repo = limiter._repository
    await repo.set_limits("e1", [limit], resource=RESOURCE)
    amounts = {limit.name: 2}
    if warm:
        await _spend_on(limiter, "e1", 0, **amounts)
    with pytest.raises(RuntimeError, match="abort"):
        async with limiter.acquire("e1", RESOURCE, consume=amounts):
            before = await _replace(repo, 0, T0 + 1)
            raise RuntimeError("abort")
    assert await _item(repo, "e1", 0) == before


@pytest.mark.parametrize("limit", [RPM, QUOTA], ids=["rate", "quota"])
@pytest.mark.parametrize("how", ["release", "adjust"])
async def test_tokens_handed_back_leave_a_bucket_of_another_generation_alone(
    limiter, clock, limit, how
):
    repo = limiter._repository
    await repo.set_limits("e1", [limit], resource=RESOURCE)
    await _spend_on(limiter, "e1", 0, **{limit.name: 2})
    async with limiter.acquire("e1", RESOURCE, consume={limit.name: 2}) as lease:
        if how == "release":
            await lease.release(**{limit.name: 1})
        else:
            await lease.adjust(**{limit.name: -1})
        before = await _replace(repo, 0, T0 + 1)
    assert await _item(repo, "e1", 0) == before


@pytest.mark.parametrize("limit", [RPM, QUOTA], ids=["rate", "quota"])
async def test_a_bucket_with_no_generation_still_admits_and_refunds(limiter, clock, limit):
    """An item written before v0.19.0 carries no ``sgen``: it is generation 0."""
    repo = limiter._repository
    await repo.set_limits("e1", [limit], resource=RESOURCE)
    await _spend_on(limiter, "e1", 0, **{limit.name: 1})
    before = await _replace(repo, 0, None)
    await repo.refresh_bucket_generation("e1", RESOURCE)
    with pytest.raises(RuntimeError, match="abort"):
        async with limiter.acquire("e1", RESOURCE, consume={limit.name: 2}):
            admitted = await _item(repo, "e1", 0)
            raise RuntimeError("abort")
    assert admitted is not None
    counter = f"b_{limit.name}_tc"
    assert admitted[counter] == {"N": "3000"}
    after = await _item(repo, "e1", 0)
    assert after is not None
    assert "sgen" not in after
    assert balance_milli(repo, after, limit.name, clock.now) == balance_milli(
        repo, before, limit.name, clock.now
    )
    assert after[counter] == before[counter]


async def test_a_rollback_follows_a_collapse_of_its_own_bucket(limiter, split, clock):
    """The flip re-expresses shard 0, which still holds the debit: the refund lands."""
    repo = split
    with pytest.raises(RuntimeError, match="abort"):
        with pinned_shard(0):
            async with limiter.acquire("e1", RESOURCE, consume={"rpm": 100}):
                held = await _item(repo, "e1", 0)
                assert held is not None
                await repo.collapse_shards("e1", RESOURCE)
                raise RuntimeError("abort")
    item = await _item(repo, "e1", 0)
    assert item is not None
    assert item["sgen"] != held["sgen"]
    assert balance_milli(repo, item, "rpm", clock.now) == 998_000


async def test_a_bypassed_rollback_leaves_the_replacements_counter_alone(limiter, clock):
    repo = limiter._repository
    await repo.set_limits("e1", [RPM], resource=RESOURCE)
    await repo.bypass_entity("e1", RESOURCE)
    await _spend_on(limiter, "e1", 0, rpm=1)
    with pytest.raises(RuntimeError, match="abort"):
        async with limiter.acquire("e1", RESOURCE, consume={"rpm": 1}) as lease:
            assert lease.bypassed
            before = await _replace(repo, 0, T0 + 1)
            raise RuntimeError("abort")
    assert await _item(repo, "e1", 0) == before


@pytest.mark.parametrize("cold", [False, True], ids=["cached-image", "no-image"])
@pytest.mark.parametrize("generation", [T0 + 1, None], ids=["newer", "unstamped"])
async def test_a_debit_on_a_sibling_of_another_generation_is_contended(
    limiter, split, cold, generation
):
    """Only shard 0 says which generation a bucket is in: a sibling's image teaches none."""
    repo = split
    if cold:
        repo._fill_images.clear()
    key = (repo._namespace_id, "e1", RESOURCE)
    before = await _replace(repo, 1, generation)
    with pytest.raises(RateLimitExceeded) as exc:
        await _spend_on(limiter, "e1", 1, rpm=1)
    assert exc.value.contended
    assert await _item(repo, "e1", 1) == before
    assert repo._bucket_generations[key] == T0
    # Back in shard 0's generation, the sibling admits again.
    await _replace(repo, 1, T0)
    await _spend_on(limiter, "e1", 1, rpm=1)
    item = await _item(repo, "e1", 1)
    assert item is not None
    assert item["b_rpm_tc"] == {"N": "2000"}


@pytest.fixture
async def split_mixed(limiter, clock):
    """Like ``split``, with a rate limit and a quota, on the slow path only."""
    repo = limiter._repository
    await repo.set_limits("e1", [RPM, QUOTA], resource=RESOURCE)
    await _spend_on(limiter, "e1", 0, rpm=1, rpd=1)
    assert await repo.raise_shards("e1", RESOURCE, 1) == 2
    await _spend_on(limiter, "e1", 1, rpm=1, rpd=1)
    limiter._speculative_writes = False
    return repo


@pytest.mark.parametrize("limit", [RPM, QUOTA], ids=["rate", "quota"])
async def test_the_slow_path_refuses_a_sibling_of_another_generation(limiter, split_mixed, limit):
    repo = split_mixed
    before = await _replace(repo, 1, T0 + 1)
    with pytest.raises(RateLimitExceeded) as exc:
        await _spend_on(limiter, "e1", 1, **{limit.name: 1})
    assert exc.value.contended
    assert await _item(repo, "e1", 1) == before


@pytest.mark.parametrize("limit", [RPM, QUOTA], ids=["rate", "quota"])
async def test_a_sibling_replaced_between_the_slow_read_and_its_commit_is_not_written(
    limiter, split_mixed, monkeypatch, limit
):
    """The rf-locked write and its consumption-only retry carry the generation read."""
    repo = split_mixed
    send = repo.transact_write
    replacement = None
    writes = []

    async def race(items):
        nonlocal replacement
        if replacement is None:
            replacement = await _replace(repo, 1, T0 + 1)
        writes.append(items[0]["Update"])
        return await send(items)

    monkeypatch.setattr(repo, "transact_write", race)
    with pytest.raises(RateLimitExceeded) as exc:
        await _spend_on(limiter, "e1", 1, **{limit.name: 1})
    assert exc.value.contended
    assert replacement is not None
    assert await _item(repo, "e1", 1) == replacement
    assert all(write["ExpressionAttributeValues"][":sg"] == {"N": str(T0)} for write in writes)
    if limit is QUOTA:
        assert len(writes) == 2  # the rf-locked write, then the consumption-only retry


async def test_a_soft_debit_does_not_follow_a_replaced_bucket(limiter, split):
    """The debit after admission belongs to the bucket that admitted the request."""
    repo = split
    admitted = await _item(repo, "e1", 1)
    replacement = await _replace(repo, 1, T0 + 1)
    landed = await repo.debit_fill_instants(
        "e1", RESOURCE, 1, {"rpm": 1000}, item=admitted, attempts=2
    )
    assert landed is None
    assert await _item(repo, "e1", 1) == replacement


async def test_a_sibling_holding_tokens_checks_the_generation_too(limiter, split):
    """An item written before v0.18 stores ``tk``: today's write carries the same pin."""
    repo = split
    row = await _replace(repo, 1, T0 + 1)
    row.pop("xi")
    for name in ("rpm", "wcu"):
        row.pop(f"b_{name}_fi")
        row[f"b_{name}_tk"] = {"N": "100000"}
    client = await repo._get_client()
    await client.put_item(TableName=repo.table_name, Item=row)
    repo._fill_images.clear()
    with pytest.raises(RateLimitExceeded) as exc:
        await _spend_on(limiter, "e1", 1, rpm=1)
    assert exc.value.contended
    assert await _item(repo, "e1", 1) == row


async def test_a_sibling_debit_and_its_rollback_take_one_write_each(limiter, split, monkeypatch):
    """The generation is a term of the write that moves the balance, never a read."""
    client = await split._get_client()
    calls = []
    send = client._make_api_call

    async def trace(operation, kwargs):
        calls.append(operation)
        return await send(operation, kwargs)

    monkeypatch.setattr(client, "_make_api_call", trace)
    with pinned_shard(1), pytest.raises(RuntimeError, match="abort"):
        async with limiter.acquire("e1", RESOURCE, consume={"rpm": 10}):
            assert calls == ["UpdateItem"]
            raise RuntimeError("abort")
    assert calls == ["UpdateItem", "UpdateItem"]
    item = await _item(split, "e1", 1)
    assert item is not None
    assert item["b_rpm_tc"] == {"N": "1000"}
