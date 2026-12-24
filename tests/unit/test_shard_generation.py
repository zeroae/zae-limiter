"""Writes that move a balance check the bucket generation (ADR-157, #858).

A bucket item carries the generation ``sgen`` it belongs to. A lease's refund,
a counter credit and every debit are conditioned on it, so state a client holds
about one bucket never lands on the item that replaced it at the same key.
"""

import pytest
from botocore.exceptions import ClientError

from tests.fixtures.balances import balance_milli
from tests.fixtures.sharding import pinned_shard
from tests.unit.test_fill_instant_fast_path import Clock
from tests.unit.test_shard_raise import QUOTA, RESOURCE, RPM, T0, TPM, _item, _key, _spend_on
from zae_limiter import Limit, RateLimitExceeded, schema
from zae_limiter.repository_protocol import QuotaPlanLostError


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


async def _two_shards(limiter):
    repo = limiter._repository
    await repo.set_limits("e1", [RPM], resource=RESOURCE)
    await _spend_on(limiter, "e1", 0, rpm=1)
    assert await repo.raise_shards("e1", RESOURCE, 1) == 2
    await _spend_on(limiter, "e1", 1, rpm=1)
    return repo


@pytest.fixture
async def split(limiter, clock):
    """``e1`` on two shards of one generation, both seen by this process."""
    return await _two_shards(limiter)


async def _four_shards_with_a_quota(limiter):
    """``e1`` on four shards, on the slow path. The quota arrived at two shards,

    so each was granted half of it and shard 1's grant covers slot 3.
    """
    repo = await _two_shards(limiter)
    await repo.set_limits("e1", [RPM, QUOTA], resource=RESOURCE)
    limiter._speculative_writes = False
    for shard in (0, 1):
        await _spend_on(limiter, "e1", shard, rpd=1)
    assert await repo.raise_shards("e1", RESOURCE, 2) == 4
    return repo


async def _quota_held(repo) -> int:
    rows = [await _item(repo, "e1", shard) for shard in range(4)]
    return sum(int(row["b_rpd_tk"]["N"]) for row in rows if row and "b_rpd_tk" in row)


async def _forget_deleted(repo) -> None:
    """Delete ``e1`` and what this process knew of it: another host does the rest."""
    await repo.delete_entity("e1")
    repo._entity_cache.pop((repo._namespace_id, "e1"), None)
    repo._bucket_generations.pop((repo._namespace_id, "e1", RESOURCE), None)


def _stale_read(monkeypatch, repo, alter, settled=None) -> None:
    """Pass the planner's next eventually consistent read of the shards through ``alter``.

    ``settled`` runs once, after its strongly consistent re-read was answered
    and before the planner sees the answer.
    """
    ask = repo._batch_get_all
    pending, late = [alter], [settled] if settled else []

    async def read(keys, *, consistent_read=False, **kwargs):
        rows = await ask(keys, consistent_read=consistent_read, **kwargs)
        if "quota shards" not in kwargs["context"]:
            return rows
        if consistent_read:
            if late:
                await late.pop()()
            return rows
        return pending.pop()(rows) if pending else rows

    monkeypatch.setattr(repo, "_batch_get_all", read)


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
@pytest.mark.parametrize("how", ["rollback", "release", "adjust"])
async def test_a_refund_after_seeding_leaves_a_bucket_of_another_generation_alone(
    limiter, clock, limit, how
):
    """A lease that seeded every user limit on its item read only ``wcu`` off it,

    and still knows the generation its refund belongs to (#862).
    """
    repo = limiter._repository
    await repo.set_limits("e1", [TPM], resource=RESOURCE)
    await _spend_on(limiter, "e1", 0, tpm=1)
    await repo.set_limits("e1", [limit], resource=RESOURCE)
    amounts = {limit.name: 2}
    if how == "rollback":
        with pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire("e1", RESOURCE, consume=amounts):
                before = await _replace(repo, 0, T0 + 1)
                raise RuntimeError("abort")
    else:
        async with limiter.acquire("e1", RESOURCE, consume=amounts) as lease:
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


@pytest.mark.parametrize("unknown", [False, True], ids=["known-generation", "unknown-generation"])
async def test_a_sibling_holding_tokens_checks_the_generation_too(limiter, split, unknown):
    """An item written before v0.18 stores ``tk``: today's write carries the same pin.

    A process that knows no generation asks shard 0 first, so an unstamped
    orphan is not written as generation 0.
    """
    repo = split
    row = await _replace(repo, 1, None if unknown else T0 + 1)
    if unknown:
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


async def test_a_quota_seed_is_funded_by_the_siblings_of_shard_0s_generation(limiter, clock):
    """Shard 0 says which siblings are the bucket's, whatever this process had cached."""
    repo = await _four_shards_with_a_quota(limiter)
    before = await _quota_held(repo)
    # This process knows a higher generation than shard 0 carries: the bucket
    # was re-created by a host whose clock lags, or by a pre-v0.19 writer.
    repo._bucket_generations[(repo._namespace_id, "e1", RESOURCE)] = T0 + 100
    await _spend_on(limiter, "e1", 3, rpd=1)
    assert await _quota_held(repo) == before - 1000


async def test_a_stale_image_of_a_live_donor_still_funds_the_seed(limiter, clock, monkeypatch):
    """A replica still serving the predecessor's shard 1: the live one covers the slot."""
    repo = limiter._repository
    clock.now = T0 + 100
    await _four_shards_with_a_quota(limiter)
    stale = await _item(repo, "e1", 1)
    assert stale is not None
    await _forget_deleted(repo)
    clock.now = T0 + 50  # re-created by a host whose clock lags
    await _four_shards_with_a_quota(limiter)
    before = await _quota_held(repo)
    repo._bucket_generations[(repo._namespace_id, "e1", RESOURCE)] = T0 + 100
    _stale_read(
        monkeypatch,
        repo,
        lambda rows: [stale if row["PK"] == stale["PK"] else row for row in rows],
    )
    await _spend_on(limiter, "e1", 3, rpd=1)
    assert await _quota_held(repo) == before - 1000


async def test_a_plan_made_on_a_predecessors_images_is_made_again(limiter, clock, monkeypatch):
    """Every image stale and agreeing: the commit's read of shard 0 moves the generation."""
    repo = limiter._repository
    clock.now = T0 + 100
    await _two_shards(limiter)
    stale = [await _item(repo, "e1", shard) for shard in (0, 1)]
    await _forget_deleted(repo)
    clock.now = T0 + 50
    await _four_shards_with_a_quota(limiter)
    before = await _quota_held(repo)
    repo._bucket_generations[(repo._namespace_id, "e1", RESOURCE)] = T0 + 100
    _stale_read(monkeypatch, repo, lambda rows: stale)
    await _spend_on(limiter, "e1", 3, rpd=1)
    assert await _quota_held(repo) == before - 1000


async def test_a_stale_image_of_shard_0_does_not_narrow_the_cached_count(
    limiter, clock, monkeypatch
):
    """A replica serves shard 0 as it was before its bucket was raised (#439)."""
    repo = await _four_shards_with_a_quota(limiter)
    head = _key(repo, "e1", 0)["PK"]
    _stale_read(
        monkeypatch,
        repo,
        lambda rows: [
            dict(row, sgen={"N": str(T0 - 1)}, shard_count={"N": "2"}) if row["PK"] == head else row
            for row in rows
        ],
    )
    count, grants, debits = await repo.plan_quota_shard("e1", RESOURCE, [QUOTA], 3, 4, clock.now)
    assert (count, grants["rpd"].donor_shard, len(debits)) == (4, 1, 1)
    assert _cached_count(repo) == 4


async def test_a_stale_image_of_a_swept_shard_0_keeps_the_siblings_generation(
    limiter, clock, monkeypatch
):
    """Shard 0 is gone and a replica still serves it: it is re-created beside its siblings."""
    repo = await _four_shards_with_a_quota(limiter)
    head = await _item(repo, "e1", 0)
    sibling = await _item(repo, "e1", 1)
    assert head is not None and sibling is not None
    client = await repo._get_client()
    await client.delete_item(TableName=repo.table_name, Key=_key(repo, "e1", 0))
    _stale_read(monkeypatch, repo, lambda rows: [dict(head, sgen={"N": str(T0 - 1)}), *rows])
    await _spend_on(limiter, "e1", 0, rpd=1)
    recreated = await _item(repo, "e1", 0)
    assert recreated is not None
    assert recreated["sgen"] == sibling["sgen"]


async def test_a_listed_donor_missing_from_the_first_read_is_asked_for_by_key(
    limiter, clock, monkeypatch
):
    """The index lists shard 1 and a replica has not got it yet: the re-read asks for it."""
    repo = await _four_shards_with_a_quota(limiter)
    donor, head = _key(repo, "e1", 1)["PK"], _key(repo, "e1", 0)["PK"]
    before = await _quota_held(repo)
    _stale_read(
        monkeypatch,
        repo,
        lambda rows: [
            dict(row, sgen={"N": str(T0 - 1)}) if row["PK"] == head else row
            for row in rows
            if row["PK"] != donor
        ],
    )
    await _spend_on(limiter, "e1", 3, rpd=1)
    assert await _quota_held(repo) == before - 1000


async def test_more_shards_than_one_batch_are_settled_in_several(limiter, clock, monkeypatch):
    """A bucket from before the shard cap, read again strongly consistent."""
    repo = await _four_shards_with_a_quota(limiter)
    sibling = await _item(repo, "e1", 1)
    assert sibling is not None
    client = await repo._get_client()
    for shard in range(4, 110):
        copy = dict(
            sibling,
            PK=_key(repo, "e1", shard)["PK"],
            GSI3SK={"S": schema.gsi3_sk_bucket(RESOURCE, shard)},
        )
        await client.put_item(TableName=repo.table_name, Item=copy)
    repo._bucket_generations[(repo._namespace_id, "e1", RESOURCE)] = T0 + 100
    ask = repo._batch_get_all
    settled: list[list[str]] = []

    async def read(keys, *, consistent_read=False, **kwargs):
        if consistent_read:
            settled.append([key["PK"]["S"] for key in keys])
        return await ask(keys, consistent_read=consistent_read, **kwargs)

    monkeypatch.setattr(repo, "_batch_get_all", read)
    count, _, debits = await repo.plan_quota_shard("e1", RESOURCE, [QUOTA], 3, 4, clock.now)
    assert (count, len(debits)) == (4, 1)
    # Every shard was asked for, none twice, no request above DynamoDB's limit.
    assert sorted(len(batch) for batch in settled) == [10, 100]
    assert sorted(pk for batch in settled for pk in batch) == sorted(
        _key(repo, "e1", shard)["PK"]["S"] for shard in range(110)
    )


async def test_a_settled_read_answered_late_does_not_undo_a_collapse(limiter, clock, monkeypatch):
    """The cache learned a collapse while the re-read was in flight: its answer is the old one."""
    repo = await _four_shards_with_a_quota(limiter)
    head = _key(repo, "e1", 0)["PK"]

    async def collapse() -> None:
        clock.now = T0 + 10
        await repo.collapse_shards("e1", RESOURCE)

    _stale_read(
        monkeypatch,
        repo,
        lambda rows: [
            dict(row, sgen={"N": str(T0 - 1)}) if row["PK"] == head else row for row in rows
        ],
        settled=collapse,
    )
    # The answer from before the collapse is not planned from (#880); the plan
    # made again finds one shard where it was asked at four (#877).
    with pytest.raises(QuotaPlanLostError) as lost:
        await repo.plan_quota_shard("e1", RESOURCE, [QUOTA], 3, 4, T0)
    assert not lost.value.contended
    assert repo._bucket_generations[(repo._namespace_id, "e1", RESOURCE)] == T0 + 10
    assert _cached_count(repo) == 1


async def test_a_generation_learned_during_the_planners_raise_is_planned_on(
    limiter, clock, monkeypatch
):
    """The plan raises a lagging sibling; another task learns a generation meanwhile."""
    repo = await _four_shards_with_a_quota(limiter)
    key = (repo._namespace_id, "e1", RESOURCE)
    lagging = await _item(repo, "e1", 2)
    assert lagging is not None
    lagging["shard_count"] = {"N": "2"}
    client = await repo._get_client()
    await client.put_item(TableName=repo.table_name, Item=lagging)
    clock.now += 86_400_000  # the next period: nobody covers slot 3, a fresh grant
    raise_counts = repo._freeze_and_raise_shard_counts
    raised = []

    async def while_another_task_learns(*args):
        raised.append(await raise_counts(*args))
        repo._bucket_generations[key] = T0 + 7
        return raised[-1]

    monkeypatch.setattr(repo, "_freeze_and_raise_shard_counts", while_another_task_learns)
    count, grants, _ = await repo.plan_quota_shard("e1", RESOURCE, [QUOTA], 3, 4, clock.now)
    # Planned again on what was learned, which the settled read then corrects.
    assert (count, grants["rpd"].donor_shard, raised) == (4, None, [1])
    assert repo._bucket_generations[key] == T0
    raised_sibling = await _item(repo, "e1", 2)
    assert raised_sibling is not None
    assert raised_sibling["shard_count"] == {"N": "4"}


async def test_a_plan_another_task_outdated_is_made_again(limiter, clock, monkeypatch):
    """Planned on a predecessor's images; another task then learns the live generation."""
    repo = limiter._repository
    clock.now = T0 + 100
    await _two_shards(limiter)
    stale = [await _item(repo, "e1", shard) for shard in (0, 1)]
    await _forget_deleted(repo)
    clock.now = T0 + 50
    await _four_shards_with_a_quota(limiter)
    before = await _quota_held(repo)
    key = (repo._namespace_id, "e1", RESOURCE)
    repo._bucket_generations[key] = T0 + 100
    _stale_read(monkeypatch, repo, lambda rows: stale)
    read_on = limiter._seed_window_starts
    learned = []

    async def while_another_task_asks_shard_0(*args):
        if not learned:
            await repo.refresh_bucket_generation("e1", RESOURCE)
            learned.append(repo._bucket_generations[key])
        return await read_on(*args)

    # The pass's next await after its plan: any other task may run there.
    monkeypatch.setattr(limiter, "_seed_window_starts", while_another_task_asks_shard_0)
    await _spend_on(limiter, "e1", 3, rpd=1)
    assert learned == [T0 + 50]
    assert await _quota_held(repo) == before - 1000


async def test_a_seed_on_shard_0_is_not_planned_on_a_predecessors_images(
    limiter, clock, monkeypatch
):
    """Shard 0 is read live and its siblings stale: the plan is made again on shard 0's."""
    repo = limiter._repository
    clock.now = T0 + 100
    await _two_shards(limiter)
    await repo.set_limits("e1", [RPM, QUOTA], resource=RESOURCE)
    limiter._speculative_writes = False
    for shard in (0, 1):
        await _spend_on(limiter, "e1", shard, rpd=1)
    stale = [await _item(repo, "e1", shard) for shard in (0, 1)]
    await _forget_deleted(repo)
    clock.now = T0 + 200
    await _four_shards_with_a_quota(limiter)
    # Shard 0 does not hold the quota yet, and this process still holds the
    # predecessor's count.
    head = await _item(repo, "e1", 0)
    assert head is not None
    head = {name: value for name, value in head.items() if not name.startswith("b_rpd_")}
    client = await repo._get_client()
    await client.put_item(TableName=repo.table_name, Item=head)
    before = await _quota_held(repo)
    repo._bucket_generations[(repo._namespace_id, "e1", RESOURCE)] = T0 + 100
    repo._entity_cache[(repo._namespace_id, "e1")][2][RESOURCE] = 2
    _stale_read(monkeypatch, repo, lambda rows: stale)
    await _spend_on(limiter, "e1", 0, rpd=1)
    # Nobody covers slot 0 of four: a fresh share of 500 // 4, less the one spent.
    assert await _quota_held(repo) == before + 125_000 - 1000


async def test_two_buckets_replaced_together_are_planned_again_once(limiter, clock):
    """Another host re-created the entity: every resource changed generation at once."""
    repo = limiter._repository
    for resource in ("a", "b"):
        await repo.set_limits("e1", [RPM], resource=resource)
        for shard in (0, 1):
            with pinned_shard(shard):
                async with limiter.acquire("e1", resource, consume={"rpm": 1}):
                    pass
            if shard == 0:
                assert await repo.raise_shards("e1", resource, 1) == 2
        repo._bucket_generations[(repo._namespace_id, "e1", resource)] = T0 + 100
    limiter._speculative_writes = False
    with pinned_shard(1):
        async with limiter.acquire("e1", "a", consume={"rpm": 1}, also={"b": {"rpm": 1}}) as lease:
            assert not lease.degraded
    for resource in ("a", "b"):
        assert repo._bucket_generations[(repo._namespace_id, "e1", resource)] == T0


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


def _race_each_send(monkeypatch, limiter, clock, resources) -> list[str]:
    """Before each of the next sends, another request lands on the next of ``resources``.

    Returns the resources not raced yet.
    """
    repo = limiter._repository
    send = repo.transact_write
    left = list(resources)
    racing = False

    async def race(items):
        nonlocal racing
        if left and not racing:
            racing = True
            clock.now += 1
            async with limiter.acquire("e1", left.pop(0), consume={"rpd": 1}):
                pass
            racing = False
        return await send(items)

    monkeypatch.setattr(repo, "transact_write", race)
    return left


@pytest.mark.parametrize("also", [None, {"a": {"rpd": 2}}], ids=["alone", "beside-another"])
async def test_a_quota_create_that_lost_its_race_is_refunded(limiter, clock, monkeypatch, also):
    """The lease never read the item that won, so its view of the quota's period

    is that item as the lost ``Put`` returned it (#862). With no view the
    refund was dropped.
    """
    repo = limiter._repository
    await repo.set_system_defaults([QUOTA])
    limiter._speculative_writes = False
    left = _race_each_send(monkeypatch, limiter, clock, ["b"])
    with pytest.raises(RuntimeError, match="abort"):
        async with limiter.acquire("e1", "b", consume={"rpd": 2}, also=also):
            raise RuntimeError("abort")
    assert not left
    client = await repo._get_client()
    key = _key(repo, "e1", 0) | {"PK": {"S": schema.pk_bucket(repo._namespace_id, "e1", "b", 0)}}
    won = (await client.get_item(TableName=repo.table_name, Key=key, ConsistentRead=True))["Item"]
    # The rival's one token is all that stays spent.
    assert (won["b_rpd_tk"], won["b_rpd_tc"]) == ({"N": "499000"}, {"N": "1000"})


async def test_a_lost_create_is_not_refunded_against_an_item_it_did_not_plan(
    limiter, clock, monkeypatch
):
    """The lease's ceiling is the planned item's. A winner created from other

    limits is not that item, so its image pins nothing and the quota's refund
    is dropped: under-admission, as before (#862).
    """
    repo = limiter._repository
    await repo.set_system_defaults([QUOTA])
    limiter._speculative_writes = False
    send = repo.transact_write
    raced = False

    async def race(items):
        nonlocal raced
        if not raced:
            raced = True
            await repo.set_system_defaults([Limit.quota("rpd", 300, cron="0 0 * * *")])
            async with limiter.acquire("e1", "b", consume={"rpd": 1}):
                pass
        return await send(items)

    monkeypatch.setattr(repo, "transact_write", race)
    with pytest.raises(RuntimeError, match="abort"):
        async with limiter.acquire("e1", "b", consume={"rpd": 2}):
            raise RuntimeError("abort")
    client = await repo._get_client()
    key = _key(repo, "e1", 0) | {"PK": {"S": schema.pk_bucket(repo._namespace_id, "e1", "b", 0)}}
    won = (await client.get_item(TableName=repo.table_name, Key=key, ConsistentRead=True))["Item"]
    assert (won["b_rpd_tk"], won["b_rpd_tc"]) == ({"N": "297000"}, {"N": "3000"})


async def test_a_second_lost_create_re_plans_instead_of_rejecting(limiter, clock, monkeypatch):
    """A create that loses its race failed no debit: the winner's image is not a shortfall."""
    repo = limiter._repository
    await repo.set_system_defaults([QUOTA])
    limiter._speculative_writes = False
    async with limiter.acquire("e1", "a", consume={"rpd": 1}):
        pass
    # `a` loses its rf lock, then `b` and `c` are created in turn.
    left = _race_each_send(monkeypatch, limiter, clock, ["a", "b", "c"])
    async with limiter.acquire(
        "e1", "a", consume={"rpd": 2}, also={"b": {"rpd": 2}, "c": {"rpd": 2}}
    ) as lease:
        assert not lease.degraded
    assert not left


async def test_a_lost_create_beside_a_real_shortfall_names_only_the_short_resource(
    limiter, clock, monkeypatch
):
    """The winner's image shows ``c`` short; ``a`` and ``b`` have none and are not exceeded."""
    repo = limiter._repository
    await repo.set_system_defaults([QUOTA])
    limiter._speculative_writes = False
    async with limiter.acquire("e1", "a", consume={"rpd": 1}):
        pass
    left = _race_each_send(monkeypatch, limiter, clock, ["a", "b", "c"])
    with pytest.raises(RateLimitExceeded) as exc:
        async with limiter.acquire(
            "e1", "a", consume={"rpd": 2}, also={"b": {"rpd": 2}, "c": {"rpd": 500}}
        ):
            pass
    assert not left
    assert not exc.value.contended
    assert [status.resource for status in exc.value.violations] == ["c"]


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

    asked = []

    async def overtaken(entity_id, resource):
        asked.append(resource)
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
    assert RESOURCE in asked


async def test_a_sibling_is_written_once_shard_0_agrees_with_it(limiter, split):
    """A generation this process holds that shard 0 does not carry is corrected, not a 429."""
    repo = split
    key = (repo._namespace_id, "e1", RESOURCE)
    repo._bucket_generations[key] = T0 + 100
    await _spend_on(limiter, "e1", 1, rpm=1)
    assert repo._bucket_generations[key] == T0
    item = await _item(repo, "e1", 1)
    assert item is not None
    assert item["b_rpm_tc"] == {"N": "2000"}


async def test_the_slow_path_follows_shard_0_down_to_one_shard(limiter, split_mixed):
    """A collapse elsewhere, met by a process holding the old count and no generation."""
    repo = split_mixed
    row = await _replace(repo, 0, T0 + 1)
    row["shard_count"] = {"N": "1"}
    client = await repo._get_client()
    await client.put_item(TableName=repo.table_name, Item=row)
    orphan = await _item(repo, "e1", 1)
    repo._bucket_generations.clear()
    await _spend_on(limiter, "e1", 1, rpd=1)
    assert await _item(repo, "e1", 1) == orphan
    item = await _item(repo, "e1", 0)
    assert item is not None
    assert item["b_rpd_tc"] == {"N": "2000"}


@pytest.mark.parametrize("shard", [0, 1], ids=["shard-0", "sibling"])
async def test_a_lost_create_with_no_image_takes_the_generation_known(
    limiter, clock, monkeypatch, shard
):
    """A backend that returns no image: a sibling is pinned on what this process knows."""
    repo = limiter._repository
    await repo.set_system_defaults([QUOTA])
    limiter._speculative_writes = False
    if shard:
        await _spend_on(limiter, "e1", 0, rpd=1)
        assert await repo.bump_shard_count("e1", RESOURCE, 1) == 2
        # Past the reset edge no sibling covers the slot: a fresh grant, no donor.
        clock.now += 86_400_000
    send = repo.transact_write
    raced, racing = False, False
    retries = []

    async def race(items):
        nonlocal raced, racing
        if racing:
            return await send(items)
        if raced:
            retries.append(items[0])
            return await send(items)
        raced = racing = True
        await _spend_on(limiter, "e1", shard, rpd=1)
        racing = False
        try:
            return await send(items)
        except Exception as exc:
            for reason in exc.response["CancellationReasons"]:
                reason.pop("Item", None)
            raise

    monkeypatch.setattr(repo, "transact_write", race)
    await _spend_on(limiter, "e1", shard, rpd=1)
    known = repo._bucket_generations[(repo._namespace_id, "e1", RESOURCE)]
    pinned = retries[0]["Update"]["ExpressionAttributeValues"].get(":sg")
    assert pinned == ({"N": str(known)} if shard else None)
    item = await _item(repo, "e1", shard)
    assert item is not None
    assert item["b_rpd_tc"] == {"N": "2000"}


async def test_a_retry_is_not_sent_once_a_newer_generation_is_known(
    limiter, split_mixed, monkeypatch
):
    """Another task learned a newer generation while the first write was out."""
    repo = split_mixed
    key = (repo._namespace_id, "e1", RESOURCE)
    send = repo.transact_write
    sent = []

    async def race(items):
        if not sent:
            sent.append(await _replace(repo, 1, T0 + 1))
            repo._bucket_generations[key] = T0 + 1
        else:
            sent.append(items)
        return await send(items)

    monkeypatch.setattr(repo, "transact_write", race)
    with pytest.raises(RateLimitExceeded) as exc:
        await _spend_on(limiter, "e1", 1, rpd=1)
    assert exc.value.contended
    assert len(sent) == 1
    assert await _item(repo, "e1", 1) == sent[0]


async def test_a_bypassed_retry_on_a_replaced_bucket_is_contended(limiter, clock, monkeypatch):
    """The retry's bypassed item lost its generation pin, not its bypass."""
    repo = limiter._repository
    await repo.set_system_defaults([QUOTA])
    await repo.bypass_entity("e1", RESOURCE)
    limiter._speculative_writes = False
    async with limiter.acquire("e1", "other", consume={"rpd": 1}, also={RESOURCE: {"rpd": 1}}):
        pass
    # `other` loses its rf lock on the first send; the bypassed bucket is
    # replaced before the retry.
    left = _race_each_send(monkeypatch, limiter, clock, ["other"])
    retry = repo.transact_write
    replacement = None

    async def race(items):
        nonlocal replacement
        if not left and replacement is None and len(items) > 1:
            replacement = await _replace(repo, 0, T0 + 1)
        return await retry(items)

    monkeypatch.setattr(repo, "transact_write", race)
    with pytest.raises(RateLimitExceeded) as exc:
        async with limiter.acquire("e1", "other", consume={"rpd": 1}, also={RESOURCE: {"rpd": 1}}):
            pass
    assert exc.value.contended
    assert replacement is not None
    assert await _item(repo, "e1", 0) == replacement


async def test_a_mixed_adjustment_on_a_legacy_item_still_debits_the_bucket_at_the_key(
    limiter, clock
):
    """An item written before v0.18: its credits go with their bucket, the debit is owed."""
    repo = limiter._repository
    await repo.set_limits("e1", [RPM, TPM, QUOTA], resource=RESOURCE)
    await _spend_on(limiter, "e1", 0, rpm=1, tpm=1, rpd=1)
    row = await _item(repo, "e1", 0)
    assert row is not None
    row.pop("xi")
    for name in ("rpm", "tpm", "wcu"):
        row.pop(f"b_{name}_fi")
        row[f"b_{name}_tk"] = {"N": "100000"}
    client = await repo._get_client()
    await client.put_item(TableName=repo.table_name, Item=row)
    repo._fill_images.clear()
    async with limiter.acquire("e1", RESOURCE, consume={"rpm": 2, "tpm": 2, "rpd": 2}) as lease:
        await lease.adjust(rpm=-1, rpd=-1, tpm=3)
        replacement = await _replace(repo, 0, T0 + 1)
    item = await _item(repo, "e1", 0)
    assert item is not None
    assert item["b_rpm_tk"] == replacement["b_rpm_tk"]
    assert item["b_rpd_tk"] == replacement["b_rpd_tk"]
    assert int(item["b_tpm_tk"]["N"]) == int(replacement["b_tpm_tk"]["N"]) - 3000


def _cached_count(repo) -> int:
    return repo._entity_cache[(repo._namespace_id, "e1")][2][RESOURCE]


@pytest.mark.parametrize("learned", [T0 + 10, T0 - 10], ids=["newer", "older"])
async def test_a_refresh_answered_late_keeps_what_was_learned_meanwhile(
    limiter, split, monkeypatch, learned
):
    """#882: another task learns a collapse while the read of shard 0 is in flight.

    Or a bucket re-created by a host whose clock lags: the generation learned
    is then the lower one, and the late answer must not put the old one back.
    """
    repo = split
    key = (repo._namespace_id, "e1", RESOURCE)
    ask = repo._read_shard_0_stamp

    async def answered_late(entity_id, resource):
        stamp = await ask(entity_id, resource)
        repo._adopt_bucket_generation(entity_id, resource, 1, learned)
        return stamp

    monkeypatch.setattr(repo, "_read_shard_0_stamp", answered_late)
    assert await repo.refresh_bucket_generation("e1", RESOURCE) == 1
    assert (repo._bucket_generations[key], _cached_count(repo)) == (learned, 1)


async def test_a_refresh_keeps_a_generation_learned_where_none_was_known(
    limiter, split, monkeypatch
):
    """#882: the process knew no generation when it asked, and learned one meanwhile."""
    repo = split
    key = (repo._namespace_id, "e1", RESOURCE)
    del repo._bucket_generations[key]
    ask = repo._read_shard_0_stamp

    async def answered_late(entity_id, resource):
        await ask(entity_id, resource)
        repo._adopt_bucket_generation(entity_id, resource, 1, T0 + 10)
        return None  # shard 0 was gone when the read was served

    monkeypatch.setattr(repo, "_read_shard_0_stamp", answered_late)
    assert await repo.refresh_bucket_generation("e1", RESOURCE) == 1
    assert repo._bucket_generations[key] == T0 + 10


async def test_a_refresh_takes_shard_0s_count_within_one_generation(limiter, split):
    """Shard 0 owns the count (#877): a higher one kept in the cache creates no shard."""
    repo = split
    head = await _item(repo, "e1", 0)
    assert head is not None
    head["shard_count"] = {"N": "1"}
    client = await repo._get_client()
    await client.put_item(TableName=repo.table_name, Item=head)
    assert await repo.refresh_bucket_generation("e1", RESOURCE) == 1
    assert _cached_count(repo) == 1


async def test_a_refresh_answered_late_keeps_a_count_learned_meanwhile(limiter, split, monkeypatch):
    """#882: a doubling is learned while the read of shard 0 is in flight.

    The answer was served before the doubling, so it is the one out of date:
    taken, it narrowed the draw to shards the bucket had before.
    """
    repo = split
    key = (repo._namespace_id, "e1", RESOURCE)
    generation = repo._bucket_generations[key]
    ask = repo._read_shard_0_stamp

    async def answered_late(entity_id, resource):
        stamp = await ask(entity_id, resource)
        repo._learn_shard_count(entity_id, resource, 4, sgen=generation)
        return stamp

    monkeypatch.setattr(repo, "_read_shard_0_stamp", answered_late)
    assert await repo.refresh_bucket_generation("e1", RESOURCE) == 4
    assert (repo._bucket_generations[key], _cached_count(repo)) == (generation, 4)


async def test_an_unstamped_shard_0_that_replaced_the_bucket_is_followed(limiter, clock):
    """A bucket written before v0.19 is replaced by a shard 0 that stamps no generation.

    Both read as generation 0, so no generation tells this process its count
    of 4 is the predecessor's. Its create of a shard above shard 0's count is
    refused; kept, the count made every such draw the contended 429 until the
    process restarted.
    """
    repo = limiter._repository
    limiter._speculative_writes = False
    await repo.set_limits("e1", [QUOTA], resource=RESOURCE)
    await _spend_on(limiter, "e1", 0, rpd=1)
    client = await repo._get_client()
    row = await _item(repo, "e1", 0)
    assert row is not None
    del row["sgen"]
    row["shard_count"] = {"N": "1"}
    await client.put_item(TableName=repo.table_name, Item=row)
    repo._adopt_bucket_generation("e1", RESOURCE, 4, 0)

    await _spend_on(limiter, "e1", 3, rpd=1)

    assert await _item(repo, "e1", 3) is None
    assert _cached_count(repo) == 1
    item = await _item(repo, "e1", 0)
    assert item is not None
    assert item["b_rpd_tc"] == {"N": "2000"}


async def test_a_top_up_that_creates_the_bucket_opens_a_generation(limiter, clock):
    """ADR-149 D5 creates shard 0: like every create that starts a bucket, it stamps one.

    Unstamped, the bucket read as generation 0 whatever it replaced, so a
    lease of a deleted predecessor could not be told from one of its own.
    """
    repo = limiter._repository
    await repo.set_limits("e1", [QUOTA], resource=RESOURCE)
    await repo.top_up("e1", RESOURCE, {"rpd": 1})
    item = await _item(repo, "e1", 0)
    assert item is not None
    assert item["sgen"] == {"N": str(clock.now)}


async def test_a_refresh_follows_shard_0_to_another_generation(limiter, split):
    """A collapse, or a bucket re-created by a host whose clock lags: shard 0 is the truth."""
    repo = split
    key = (repo._namespace_id, "e1", RESOURCE)
    head = await _item(repo, "e1", 0)
    assert head is not None
    for generation in (T0 + 10, T0 - 10):
        head["shard_count"], head["sgen"] = {"N": "1"}, {"N": str(generation)}
        client = await repo._get_client()
        await client.put_item(TableName=repo.table_name, Item=head)
        repo._entity_cache[(repo._namespace_id, "e1")][2][RESOURCE] = 2
        assert await repo.refresh_bucket_generation("e1", RESOURCE) == 1
        assert (repo._bucket_generations[key], _cached_count(repo)) == (generation, 1)


async def test_a_process_that_knows_no_generation_takes_shard_0s_count(limiter, split):
    """#882: a count cached without a generation may be a predecessor's (a collapse)."""
    repo = split
    row = await _replace(repo, 0, T0 + 1)
    row["shard_count"] = {"N": "1"}
    client = await repo._get_client()
    await client.put_item(TableName=repo.table_name, Item=row)
    await client.delete_item(TableName=repo.table_name, Key=_key(repo, "e1", 1))
    repo._bucket_generations.clear()
    repo._fill_images.clear()
    for _ in range(2):  # the second draw of shard 1 must not be contended either
        await _spend_on(limiter, "e1", 1, rpm=1)
    assert await _item(repo, "e1", 1) is None
    item = await _item(repo, "e1", 0)
    assert item is not None
    assert item["b_rpm_tc"] == {"N": "3000"}
    assert _cached_count(repo) == 1


async def _delete_shard(repo, shard: int) -> None:
    client = await repo._get_client()
    await client.delete_item(TableName=repo.table_name, Key=_key(repo, "e1", shard))


async def test_a_settled_read_answered_after_a_recreate_is_not_planned_from(
    limiter, clock, monkeypatch
):
    """#880: the bucket is replaced while the planner's settled read is in flight.

    Planned from, every sibling of that read was left out (another generation
    than the one just learned) and shard 3 took a fresh share beside the live
    shard 1, whose grant covers its slot: 622,000 held where 497,000 are owed.
    """
    repo = await _four_shards_with_a_quota(limiter)
    await _delete_shard(repo, 3)
    head = _key(repo, "e1", 0)["PK"]

    async def recreate() -> None:
        await _forget_deleted(repo)
        clock.now = T0 + 10
        await _four_shards_with_a_quota(limiter)
        await _delete_shard(repo, 3)

    _stale_read(
        monkeypatch,
        repo,
        lambda rows: [
            dict(row, sgen={"N": str(T0 - 1)}) if row["PK"] == head else row for row in rows
        ],
        settled=recreate,
    )
    await _spend_on(limiter, "e1", 3, rpd=1)
    assert await _quota_held(repo) == 497_000


async def test_a_bucket_that_keeps_changing_is_not_planned_without_end(limiter, clock, monkeypatch):
    """#880: every settled read is answered after another generation was learned."""
    repo = await _four_shards_with_a_quota(limiter)
    await _delete_shard(repo, 3)
    before = await _quota_held(repo)
    key = (repo._namespace_id, "e1", RESOURCE)
    repo._bucket_generations[key] = T0 + 100  # so the first plan settles its read
    ask = repo._batch_get_all
    settled = []

    async def read(keys, *, consistent_read=False, **kwargs):
        rows = await ask(keys, consistent_read=consistent_read, **kwargs)
        if consistent_read and "quota shards" in kwargs["context"]:
            settled.append(len(keys))
            repo._bucket_generations[key] += 1
        return rows

    monkeypatch.setattr(repo, "_batch_get_all", read)
    with pytest.raises(QuotaPlanLostError) as lost:
        await repo.plan_quota_shard("e1", RESOURCE, [QUOTA], 3, 4, clock.now)
    assert lost.value.contended
    assert len(settled) == 3
    # Through the limiter it is the contended 429: nothing is written.
    with pytest.raises(RateLimitExceeded) as busy:
        await _spend_on(limiter, "e1", 3, rpd=1)
    assert busy.value.contended
    assert await _item(repo, "e1", 3) is None
    assert await _quota_held(repo) == before


@pytest.mark.parametrize(
    "code", ["ProvisionedThroughputExceededException", "TransactionConflictException"]
)
async def test_a_doubling_that_keeps_its_count_keeps_what_was_learned_meanwhile(
    limiter, clock, monkeypatch, code
):
    """#882, the second route: another task learns a collapse while a doubling
    from 4 is in flight, and the doubling is then throttled or stays contended.

    It kept the count it was handed and learned it again with no generation,
    which put 4 back in the cache under the collapsed bucket's generation.
    """
    repo = limiter._repository
    await repo.set_limits("e1", [QUOTA], resource=RESOURCE)
    await _spend_on(limiter, "e1", 0, rpd=1)
    assert await repo.bump_shard_count("e1", RESOURCE, 1) == 2
    assert await repo.bump_shard_count("e1", RESOURCE, 2) == 4

    async def refused(client, **kwargs):
        repo._adopt_bucket_generation("e1", RESOURCE, 1, T0 + 10)
        raise ClientError(
            {"Error": {"Code": code, "Message": "busy"}, "ResponseMetadata": {}}, "UpdateItem"
        )

    monkeypatch.setattr(repo, "_update_item_retrying_conflict", refused)
    assert await repo.bump_shard_count("e1", RESOURCE, 4) == 1
    assert repo._cached_bucket("e1", RESOURCE) == (T0 + 10, 1)


def _lost_to_a_collapse() -> ClientError:
    """A doubling's failed condition, with the image of a shard 0 collapsed at T0 + 10."""
    return ClientError(
        {
            "Error": {"Code": "ConditionalCheckFailedException", "Message": "lost"},
            "Item": {"shard_count": {"N": "1"}, "sgen": {"N": str(T0 + 10)}},
            "ResponseMetadata": {},
        },
        "UpdateItem",
    )


@pytest.mark.parametrize("known", [T0 + 10, None], ids=["learned-before", "none-known"])
async def test_a_doubling_that_loses_its_condition_takes_shard_0s_count(
    limiter, clock, monkeypatch, known
):
    """A doubling from 4 loses its condition to a collapsed shard 0, with the
    collapse already cached or with no generation known at all. Shard 0's own
    image says one shard; the larger of it and the count handed in was kept."""
    repo = limiter._repository
    await repo.set_limits("e1", [QUOTA], resource=RESOURCE)
    await _spend_on(limiter, "e1", 0, rpd=1)
    if known is None:
        repo._bucket_generations.clear()
        repo._learn_shard_count("e1", RESOURCE, 4)
    else:
        repo._adopt_bucket_generation("e1", RESOURCE, 1, known)

    async def lost(client, **kwargs):
        raise _lost_to_a_collapse()

    monkeypatch.setattr(repo, "_update_item_retrying_conflict", lost)
    assert await repo.bump_shard_count("e1", RESOURCE, 4) == 1
    assert repo._cached_bucket("e1", RESOURCE) == (T0 + 10, 1)


@pytest.mark.parametrize("handed", [4, schema.MAX_SHARD_COUNT], ids=["throttled", "at-the-cap"])
async def test_a_doubling_handed_a_count_from_before_a_collapse_keeps_the_cache(
    limiter, clock, monkeypatch, handed
):
    """#882: a collapse is learned before the doubling starts, so the count it is
    handed was read off a failed write's image that the collapse overtook.
    Throttled, or refused at the cap with no write at all, it learned that
    count again under the collapsed bucket's generation."""
    repo = limiter._repository
    await repo.set_limits("e1", [QUOTA], resource=RESOURCE)
    await _spend_on(limiter, "e1", 0, rpd=1)
    repo._adopt_bucket_generation("e1", RESOURCE, 1, T0 + 10)

    async def throttled(client, **kwargs):
        raise ClientError(
            {
                "Error": {"Code": "ProvisionedThroughputExceededException", "Message": "busy"},
                "ResponseMetadata": {},
            },
            "UpdateItem",
        )

    monkeypatch.setattr(repo, "_update_item_retrying_conflict", throttled)
    assert await repo.bump_shard_count("e1", RESOURCE, handed) == 1
    assert repo._cached_bucket("e1", RESOURCE) == (T0 + 10, 1)


async def test_a_doubling_that_loses_to_a_collapse_learned_meanwhile_takes_its_count(
    limiter, clock, monkeypatch
):
    """#882, the third route: a doubling from 4 loses its condition to a collapse
    this process learned while the write was in flight.

    The failed write's image carries the generation now cached, so the count
    handed in, the earlier generation's, was kept as the larger of the two.
    """
    repo = limiter._repository
    await repo.set_limits("e1", [QUOTA], resource=RESOURCE)
    await _spend_on(limiter, "e1", 0, rpd=1)
    assert await repo.bump_shard_count("e1", RESOURCE, 1) == 2
    assert await repo.bump_shard_count("e1", RESOURCE, 2) == 4

    async def lost(client, **kwargs):
        repo._adopt_bucket_generation("e1", RESOURCE, 1, T0 + 10)
        raise _lost_to_a_collapse()

    monkeypatch.setattr(repo, "_update_item_retrying_conflict", lost)
    assert await repo.bump_shard_count("e1", RESOURCE, 4) == 1
    assert repo._cached_bucket("e1", RESOURCE) == (T0 + 10, 1)


async def test_a_doubling_that_loses_takes_shard_0s_count_over_one_no_answer_taught(
    limiter, clock, monkeypatch
):
    """No generation is known, and while a doubling from 4 is in flight another
    doubling, refused at the cap, learns the count it was handed. Nothing shard
    0 said taught that count; the image the first doubling then loses to is
    shard 0's own. It was learned beside the 32, which stayed cached under the
    collapsed bucket's generation."""
    repo = limiter._repository
    await repo.set_limits("e1", [QUOTA], resource=RESOURCE)
    await _spend_on(limiter, "e1", 0, rpd=1)
    repo._bucket_generations.clear()
    repo._learn_shard_count("e1", RESOURCE, 4)

    async def lost(client, **kwargs):
        cap = schema.MAX_SHARD_COUNT
        assert await repo.bump_shard_count("e1", RESOURCE, cap) == cap
        assert repo._cached_bucket("e1", RESOURCE) == (None, cap)
        raise _lost_to_a_collapse()

    monkeypatch.setattr(repo, "_update_item_retrying_conflict", lost)
    assert await repo.bump_shard_count("e1", RESOURCE, 4) == 1
    assert repo._cached_bucket("e1", RESOURCE) == (T0 + 10, 1)


async def test_a_move_is_not_planned_before_shard_0_named_the_generation(
    limiter, clock, monkeypatch
):
    """A process that knows no generation, and a listing that shows only an
    orphan at shard 1: its image agreed with itself, so the move was planned
    off it and tokens of another bucket funded the new shard."""
    repo = await _four_shards_with_a_quota(limiter)
    orphan = await _replace(repo, 1, T0 + 50)
    repo._bucket_generations.clear()
    listed = repo._discover_entity_bucket_pks

    async def only_the_orphan(entity_id, resource):
        return [pk for pk in await listed(entity_id, resource) if pk == orphan["PK"]["S"]]

    monkeypatch.setattr(repo, "_discover_entity_bucket_pks", only_the_orphan)
    await _spend_on(limiter, "e1", 3, rpd=1)
    assert await _item(repo, "e1", 1) == orphan
    assert repo._bucket_generations[(repo._namespace_id, "e1", RESOURCE)] == T0


async def test_a_count_learned_during_the_settled_read_makes_the_plan_again(
    limiter, clock, monkeypatch
):
    """The same orphan, and a count learned with no generation while the settled
    read is in flight: shard 0's answer was then discarded, the process still
    knew no generation, and the plan took the orphan as a donor."""
    repo = await _four_shards_with_a_quota(limiter)
    orphan = await _replace(repo, 1, T0 + 50)
    repo._bucket_generations.clear()
    listed = repo._discover_entity_bucket_pks

    async def only_the_orphan(entity_id, resource):
        return [pk for pk in await listed(entity_id, resource) if pk == orphan["PK"]["S"]]

    monkeypatch.setattr(repo, "_discover_entity_bucket_pks", only_the_orphan)
    settled = repo._settled_quota_shards

    async def a_count_is_learned_meanwhile(*args, **kwargs):
        monkeypatch.setattr(repo, "_settled_quota_shards", settled)
        rows = await settled(*args, **kwargs)
        repo._learn_shard_count("e1", RESOURCE, 8)
        return rows

    monkeypatch.setattr(repo, "_settled_quota_shards", a_count_is_learned_meanwhile)
    await _spend_on(limiter, "e1", 3, rpd=1)
    assert await _item(repo, "e1", 1) == orphan
    assert repo._cached_bucket("e1", RESOURCE) == (T0, 4)


@pytest.mark.parametrize("fast", [False, True], ids=["slow-path", "fast-path"])
async def test_a_plan_on_a_count_from_before_a_collapse_never_raises_shard_0(limiter, clock, fast):
    """#877: a process still holding four shards draws a drained one after the reset edge."""
    repo = await _four_shards_with_a_quota(limiter)
    key, entity = (repo._namespace_id, "e1", RESOURCE), (repo._namespace_id, "e1")
    clock.now = T0 + 10
    await repo.collapse_shards("e1", RESOURCE)
    # Another process ran the collapse: this one still believes what it did.
    repo._bucket_generations[key] = T0
    repo._entity_cache[entity][2][RESOURCE] = 4
    repo._fill_images.clear()
    repo._rejection_cache.clear()
    clock.now += 86_400_000  # the quota's next period: nobody covers slot 3
    limiter._speculative_writes = fast
    await _spend_on(limiter, "e1", 3, rpd=1)
    head = await _item(repo, "e1", 0)
    assert head is not None
    assert head["shard_count"] == {"N": "1"}
    assert [await _item(repo, "e1", shard) for shard in (1, 2, 3)] == [None, None, None]
    assert await _quota_held(repo) == 499_000
    assert (repo._bucket_generations[key], _cached_count(repo)) == (T0 + 10, 1)


async def test_a_plan_above_the_count_shard_0_stores_is_not_made(limiter, clock):
    """#877: within one generation too, shard 0 owns the count and a plan never raises it."""
    repo = await _four_shards_with_a_quota(limiter)
    await _delete_shard(repo, 3)
    head = await _item(repo, "e1", 0)
    assert head is not None
    head["shard_count"] = {"N": "2"}
    client = await repo._get_client()
    await client.put_item(TableName=repo.table_name, Item=head)
    clock.now += 86_400_000  # the next period: a fresh grant, which raised lagging shards
    with pytest.raises(QuotaPlanLostError) as lost:
        await repo.plan_quota_shard("e1", RESOURCE, [QUOTA], 3, 4, clock.now)
    assert not lost.value.contended
    assert await _item(repo, "e1", 0) == head
    with pytest.raises(RateLimitExceeded) as busy:
        await _spend_on(limiter, "e1", 3, rpd=1)
    assert busy.value.contended
    assert await _item(repo, "e1", 0) == head
    assert await _item(repo, "e1", 3) is None


@pytest.mark.parametrize("how", ["unlisted", "unread"])
async def test_a_live_donor_the_first_read_missed_still_funds_the_shard(
    limiter, clock, monkeypatch, how
):
    """#878: the index has not listed shard 1 yet, or a replica has not got it.

    Every image read agrees on the generation, so nothing but the fresh grant
    itself says the view may be short: it is made only from a read of every
    slot by key, strongly consistent.
    """
    repo = await _four_shards_with_a_quota(limiter)
    await _delete_shard(repo, 3)
    donor = _key(repo, "e1", 1)["PK"]
    before = await _quota_held(repo)
    if how == "unlisted":
        listed = repo._discover_entity_bucket_pks

        async def behind(entity_id, resource):
            return [pk for pk in await listed(entity_id, resource) if pk != donor["S"]]

        monkeypatch.setattr(repo, "_discover_entity_bucket_pks", behind)
    else:
        _stale_read(monkeypatch, repo, lambda rows: [row for row in rows if row["PK"] != donor])
    await _spend_on(limiter, "e1", 3, rpd=1)
    assert await _quota_held(repo) == before - 1000
    created = await _item(repo, "e1", 3)
    assert created is not None
    assert created["b_rpd_gc"] == {"N": "4"}


class _CacheOnly:
    """A repository as the commit's generation check sees it: the cache and two reads."""

    _namespace_id = "ns"

    def __init__(self, known, on_read):
        self._bucket_generations = dict(known)
        self._on_read = on_read

    async def learn_bucket_generation(self, entity_id, resource):
        self._on_read(self._bucket_generations, resource)

    async def refresh_bucket_generation(self, entity_id, resource):
        self._on_read(self._bucket_generations, resource)
        return 2

    def _cached_shard_count(self, entity_id, resource):
        return 2


def _entry(resource, shard, *, read_at=None, planned_on=None):
    from zae_limiter.lease import LeaseEntry
    from zae_limiter.models import BucketState

    state = BucketState.from_limit("e1", resource, QUOTA, T0, 2)
    state.stored_generation = read_at
    return LeaseEntry(
        entity_id="e1",
        resource=resource,
        limit=QUOTA,
        state=state,
        _shard_id=shard,
        _shard_count=2,
        _plan_generation=planned_on,
    )


@pytest.mark.parametrize("read", ["learn", "refresh"])
async def test_a_generation_learned_while_another_bucket_is_read_plans_again(read):
    """#881: ``a``'s plan was compared before the check awaited a read for ``b``.

    Another task learns a newer generation for ``a`` during that read: the
    create and its shard-0 guard would be built from it, on a plan made from
    the older one's images.
    """
    from zae_limiter.lease import ShardGuardLostError, _check_sibling_generations

    def another_task_learns_a(known, resource):
        assert resource == "b"
        known[("ns", "e1", "a")] = T0 + 100
        known.setdefault(("ns", "e1", "b"), T0)

    known = {("ns", "e1", "a"): T0}
    if read == "refresh":
        # A sibling of another generation than the one known, and shard 0
        # still says the known one: contention on its own.
        known[("ns", "e1", "b")] = T0 - 1
    repo = _CacheOnly(known, another_task_learns_a)
    a = _entry("a", 1, planned_on=T0)  # a create: nothing read off the item
    b = _entry("b", 1, read_at=T0)
    groups = [(("e1", "a", 1), [a]), (("e1", "b", 1), [b])]
    with pytest.raises(ShardGuardLostError):
        await _check_sibling_generations(repo, groups, [a, b], T0)


async def test_a_plan_on_the_generation_still_known_passes_the_check():
    """The same commit with nothing learned meanwhile: the check passes."""
    from zae_limiter.lease import _check_sibling_generations

    def b_is_learned(known, resource):
        known[("ns", "e1", "b")] = T0

    repo = _CacheOnly({("ns", "e1", "a"): T0}, b_is_learned)
    a = _entry("a", 1, planned_on=T0)
    b = _entry("b", 1, read_at=T0)
    await _check_sibling_generations(
        repo, [(("e1", "a", 1), [a]), (("e1", "b", 1), [b])], [a, b], T0
    )


async def test_a_rejection_on_a_plan_of_an_older_generation_is_planned_again():
    """The shard is the bucket's own, but its quota was planned before another
    task learned the bucket's newer generation: the grant it is short of was
    computed from the older one's siblings, so the rejection does not stand."""
    from zae_limiter.lease import ShardGuardLostError, settle_rejected_siblings

    def not_read(known, resource):
        raise AssertionError("nothing to ask shard 0")

    repo = _CacheOnly({("ns", "e1", "a"): T0 + 100}, not_read)
    short = _entry("a", 1, read_at=T0 + 100, planned_on=T0)
    with pytest.raises(ShardGuardLostError):
        await settle_rejected_siblings(repo, [short], {"e1"}, T0)


async def test_a_backend_that_keeps_no_generations_is_not_checked():
    """A custom backend need not keep ``_bucket_generations``: it knows none,
    and a rejection read off one of its shards stands."""
    from zae_limiter.lease import known_generation, settle_rejected_siblings

    backend = object()
    assert known_generation(backend, "e1", "a") is None
    assert (
        await settle_rejected_siblings(backend, [_entry("a", 1, read_at=T0)], {"e1"}, T0) == set()
    )
