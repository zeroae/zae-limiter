"""Writes that move a balance check the bucket generation (ADR-157, #858).

A bucket item carries the generation ``sgen`` it belongs to. A lease's refund,
a counter credit and every debit are conditioned on it, so state a client holds
about one bucket never lands on the item that replaced it at the same key.
"""

import pytest

from tests.fixtures.balances import balance_milli
from tests.fixtures.sharding import pinned_shard
from tests.unit.test_fill_instant_fast_path import Clock
from tests.unit.test_shard_raise import QUOTA, RESOURCE, RPM, T0, TPM, _item, _spend_on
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


@pytest.mark.parametrize("cold", [False, True], ids=["known-generation", "unknown-generation"])
async def test_a_sibling_holding_tokens_checks_the_generation_too(limiter, split, cold):
    """An item written before v0.18 stores ``tk``: today's write carries the same pin.

    A process that knows no generation asks shard 0 first, so an unstamped
    orphan is not written as generation 0.
    """
    repo = split
    row = await _replace(repo, 1, None if cold else T0 + 1)
    if cold:
        repo._bucket_generations.clear()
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


async def test_a_probe_of_a_stale_sibling_keeps_the_first_shards_rejection(limiter, split):
    """A real "no" from shard 0 outranks a sibling that could not be asked."""
    repo = split
    await _spend_on(limiter, "e1", 0, rpm=400)
    replacement = await _replace(repo, 1, T0 + 1)
    repo._rejection_cache.clear()  # or the draw avoids shard 0, known short
    with pytest.raises(RateLimitExceeded) as exc:
        await _spend_on(limiter, "e1", 0, rpm=300)
    assert not exc.value.contended
    assert [status.limit_name for status in exc.value.violations] == ["rpm"]
    assert await _item(repo, "e1", 1) == replacement


@pytest.mark.parametrize("fast", [True, False], ids=["fast-path", "slow-path"])
async def test_a_sibling_is_not_written_before_shard_0_is_asked(limiter, split_mixed, fast):
    """A process that knows no generation has not asked shard 0: unknown is not 0."""
    repo = split_mixed
    limiter._speculative_writes = fast
    before = await _replace(repo, 1, None)
    key = (repo._namespace_id, "e1", RESOURCE)
    repo._bucket_generations.clear()
    repo._fill_images.clear()
    with pytest.raises(RateLimitExceeded) as exc:
        await _spend_on(limiter, "e1", 1, rpm=1)
    assert exc.value.contended
    assert await _item(repo, "e1", 1) == before
    assert repo._bucket_generations[key] == T0


async def test_a_sibling_follows_shard_0_to_an_unstamped_single_shard(limiter, split):
    """Generation 0 on both sides is still a collapse to one shard: shard 0 takes the write."""
    repo = split
    row = await _replace(repo, 0, None)
    row["shard_count"] = {"N": "1"}
    client = await repo._get_client()
    await client.put_item(TableName=repo.table_name, Item=row)
    orphan = await _replace(repo, 1, None)
    await _spend_on(limiter, "e1", 1, rpm=1)
    assert await _item(repo, "e1", 1) == orphan
    item = await _item(repo, "e1", 0)
    assert item is not None
    assert item["b_rpm_tc"] == {"N": "2000"}


async def test_a_quota_move_never_debits_a_sibling_of_another_generation(limiter, split_mixed):
    """ADR-145's donor is a shard of this bucket: an orphan at the key funds nothing."""
    repo = split_mixed
    assert await repo.raise_shards("e1", RESOURCE, 2) == 4
    orphan = await _replace(repo, 1, T0 + 1)
    await _spend_on(limiter, "e1", 3, rpd=1)
    assert await _item(repo, "e1", 1) == orphan
    seeded = await _item(repo, "e1", 3)
    assert seeded is not None
    assert seeded["b_rpd_tc"] == {"N": "1000"}


async def test_a_quota_seed_is_funded_by_the_siblings_of_shard_0s_generation(limiter, split):
    """Shard 0 says which siblings are the bucket's, whatever this process had cached."""
    repo = split
    # The quota arrives on a bucket of two shards, so each is granted half of
    # it and shard 1's grant covers slot 3 once the bucket is raised to four.
    await repo.set_limits("e1", [RPM, QUOTA], resource=RESOURCE)
    limiter._speculative_writes = False
    for shard in (0, 1):
        await _spend_on(limiter, "e1", shard, rpd=1)
    assert await repo.raise_shards("e1", RESOURCE, 2) == 4

    async def held() -> int:
        rows = [await _item(repo, "e1", shard) for shard in range(4)]
        return sum(int(row["b_rpd_tk"]["N"]) for row in rows if row and "b_rpd_tk" in row)

    before = await held()
    # This process knows a higher generation than shard 0 carries: the bucket
    # was re-created by a host whose clock lags, or by a pre-v0.19 writer.
    repo._bucket_generations[(repo._namespace_id, "e1", RESOURCE)] = T0 + 100
    await _spend_on(limiter, "e1", 3, rpd=1)
    assert await held() == before - 1000


async def test_a_quota_move_never_debits_the_bucket_that_replaced_its_donor(
    limiter, clock, monkeypatch
):
    """The donor's debit is pinned on the generation the plan read it at."""
    repo = limiter._repository
    await repo.set_limits("e1", [RPM, QUOTA], resource=RESOURCE)
    await _spend_on(limiter, "e1", 0, rpm=1, rpd=1)
    assert await repo.raise_shards("e1", RESOURCE, 1) == 2
    limiter._speculative_writes = False
    plan = repo.plan_quota_shard
    replacement = None

    async def race(*args, **kwargs):
        nonlocal replacement
        planned = await plan(*args, **kwargs)
        if replacement is None:
            replacement = await _replace(repo, 0, T0 + 100)
        return planned

    monkeypatch.setattr(repo, "plan_quota_shard", race)
    with pytest.raises(RateLimitExceeded) as exc:
        await _spend_on(limiter, "e1", 1, rpd=1)
    assert exc.value.contended
    assert replacement is not None
    assert await _item(repo, "e1", 0) == replacement


async def test_a_create_that_lost_its_race_is_refunded_on_the_winners_generation(
    limiter, clock, monkeypatch
):
    """The retry that debits the item that won, and its refund, take that item's generation."""
    repo = limiter._repository
    await repo.set_system_defaults([QUOTA])
    await repo.bypass_entity("e1")
    send = repo.transact_write
    raced = False

    async def race(items):
        nonlocal raced
        if not raced:
            raced = True
            async with limiter.acquire("e1", RESOURCE, consume={"rpd": 1}):
                pass
        return await send(items)

    monkeypatch.setattr(repo, "transact_write", race)
    with pytest.raises(RuntimeError, match="abort"):
        async with limiter.acquire("e1", RESOURCE, consume={"rpd": 2}, also={"other": {"rpd": 2}}):
            counted = await _item(repo, "e1", 0)
            assert counted is not None
            assert counted["b_rpd_tc"] == {"N": "3000"}
            replacement = await _replace(repo, 0, T0 + 1)
            raise RuntimeError("abort")
    assert await _item(repo, "e1", 0) == replacement


async def test_a_second_lost_create_re_plans_instead_of_rejecting(limiter, clock, monkeypatch):
    """A create that loses its race failed no debit: the winner's image is not a shortfall."""
    repo = limiter._repository
    await repo.set_system_defaults([QUOTA])
    limiter._speculative_writes = False
    async with limiter.acquire("e1", "a", consume={"rpd": 1}):
        pass
    send = repo.transact_write
    # Before each of the outer acquire's first three sends another request
    # lands: `a` loses its rf lock, then `b` and `c` are created in turn.
    races = iter(["a", "b", "c"])
    racing = False

    async def race(items):
        nonlocal racing
        other = None if racing else next(races, None)
        if other is not None:
            racing = True
            clock.now += 1
            async with limiter.acquire("e1", other, consume={"rpd": 1}):
                pass
            racing = False
        return await send(items)

    monkeypatch.setattr(repo, "transact_write", race)
    async with limiter.acquire(
        "e1", "a", consume={"rpd": 2}, also={"b": {"rpd": 2}, "c": {"rpd": 2}}
    ) as lease:
        assert not lease.degraded
    assert next(races, None) is None


async def test_a_bypassed_write_on_a_replaced_bucket_is_contended(limiter, clock, monkeypatch):
    """A lost generation pin is a replaced bucket, not a cleared bypass."""
    repo = limiter._repository
    await repo.set_limits("e1", [RPM], resource=RESOURCE)
    await repo.bypass_entity("e1", RESOURCE)
    await _spend_on(limiter, "e1", 0, rpm=1)
    limiter._speculative_writes = False
    send = repo.transact_write
    replacement = None

    async def race(items):
        nonlocal replacement
        if replacement is None:
            replacement = await _replace(repo, 0, T0 + 1)
        return await send(items)

    monkeypatch.setattr(repo, "transact_write", race)
    with pytest.raises(RateLimitExceeded) as exc:
        await _spend_on(limiter, "e1", 0, rpm=1)
    assert exc.value.contended
    assert replacement is not None
    assert await _item(repo, "e1", 0) == replacement


async def test_a_mixed_adjustment_still_debits_the_bucket_at_the_key(limiter, clock):
    """Only the credit belongs to the replaced bucket; a debit lands on the one there now."""
    repo = limiter._repository
    await repo.set_limits("e1", [RPM, TPM], resource=RESOURCE)
    await repo.bypass_entity("e1", RESOURCE)
    await _spend_on(limiter, "e1", 0, rpm=1, tpm=1)
    async with limiter.acquire("e1", RESOURCE, consume={"rpm": 2, "tpm": 2}) as lease:
        await lease.adjust(rpm=-1, tpm=3)
        replacement = await _replace(repo, 0, T0 + 1)
    item = await _item(repo, "e1", 0)
    assert item is not None
    assert item["b_rpm_tc"] == replacement["b_rpm_tc"]
    assert int(item["b_tpm_tc"]["N"]) == int(replacement["b_tpm_tc"]["N"]) + 3000


async def test_a_created_sibling_and_its_guard_share_one_generation(limiter, clock, monkeypatch):
    """The read of shard 0 comes before any item is built, never between a create and its guard."""
    repo = limiter._repository
    await repo.set_system_defaults([QUOTA])
    limiter._speculative_writes = False
    async with limiter.acquire("e1", RESOURCE, consume={"rpd": 1}, also={"other": {"rpd": 1}}):
        pass
    assert await repo.bump_shard_count("e1", RESOURCE, 1) == 2
    assert await repo.bump_shard_count("e1", "other", 1) == 2
    await _spend_on(limiter, "e1", 1, rpd=1)
    # This process forgets RESOURCE's generation, so its sibling costs a read of
    # shard 0; while that read is out, another task learns a newer one for "other".
    del repo._bucket_generations[(repo._namespace_id, "e1", RESOURCE)]
    learn = repo.learn_bucket_generation

    async def overtaken(entity_id, resource):
        await learn(entity_id, resource)
        if resource == RESOURCE:
            repo._bucket_generations[(repo._namespace_id, "e1", "other")] = T0 + 7

    monkeypatch.setattr(repo, "learn_bucket_generation", overtaken)
    send = repo.transact_write
    sent = []

    async def capture(items):
        sent.append(items)
        return await send(items)

    monkeypatch.setattr(repo, "transact_write", capture)
    with pinned_shard(1):
        async with limiter.acquire("e1", RESOURCE, consume={"rpd": 1}, also={"other": {"rpd": 1}}):
            pass
    creates = 0
    for items in sent:
        stamped = [
            item["Put"]["Item"]["sgen"]
            for item in items
            if "Put" in item and item["Put"]["Item"]["PK"]["S"].endswith("#other#1")
        ]
        guards = [
            values[":sgg"]
            for item in items
            for values in [next(iter(item.values())).get("ExpressionAttributeValues", {})]
            if ":sgg" in values
        ]
        if stamped:
            creates += 1
            assert guards == stamped
    assert creates
