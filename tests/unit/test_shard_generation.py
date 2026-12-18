"""Generation checks on the Python speculative path and lease settlement."""

from unittest.mock import AsyncMock

import pytest
from botocore.exceptions import ClientError

from tests.fixtures.sharding import pinned_shard
from tests.unit.test_shard_raise import QUOTA, RESOURCE, RPM, T0, _item, _spend_on
from zae_limiter import RateLimitExceeded


@pytest.fixture
async def split(limiter):
    repo = limiter._repository
    repo._now_ms = lambda: T0
    await repo.set_limits("e1", [RPM], resource=RESOURCE)
    await _spend_on(limiter, "e1", 0, rpm=1)
    assert await repo.raise_shards("e1", RESOURCE, 1) == 2
    await _spend_on(limiter, "e1", 1, rpm=1)
    return repo


async def _replace(repo, shard, generation):
    row = await _item(repo, "e1", shard)
    if generation is None:
        row.pop("sgen", None)
    else:
        row["sgen"] = {"N": str(generation)}
    client = await repo._get_client()
    await client.put_item(TableName=repo.table_name, Item=row)
    return row


@pytest.mark.parametrize("cold", [False, True])
@pytest.mark.parametrize("generation", [T0 + 1, None])
async def test_lone_sibling_cannot_teach_a_new_generation(limiter, split, cold, generation):
    """Even a failed write's ALL_OLD cannot authorize spending an unrelated shard."""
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
    await _replace(repo, 1, T0)
    await _spend_on(limiter, "e1", 1, rpm=1)
    assert (await _item(repo, "e1", 1))["b_rpm_tc"] == {"N": "2000"}


@pytest.mark.parametrize("limit", [RPM, QUOTA])
@pytest.mark.parametrize("warm", [False, True])
async def test_refund_never_moves_to_a_replacement_generation(limiter, limit, warm):
    repo = limiter._repository
    repo._now_ms = lambda: T0
    await repo.set_limits("e1", [limit], resource=RESOURCE)
    amounts = {limit.name: 2}
    if warm:
        await _spend_on(limiter, "e1", 0, **amounts)
    with pytest.raises(RuntimeError, match="abort"):
        async with limiter.acquire("e1", RESOURCE, consume=amounts):
            before = await _replace(repo, 0, T0 + 1)
            raise RuntimeError("abort")
    assert await _item(repo, "e1", 0) == before


async def test_sibling_debit_and_rollback_take_one_write_each(limiter, split, monkeypatch):
    client = await split._get_client()
    calls = []
    send = client._make_api_call

    async def trace(op, args):
        calls.append(op)
        return await send(op, args)

    monkeypatch.setattr(client, "_make_api_call", trace)
    with pinned_shard(1), pytest.raises(RuntimeError, match="abort"):
        async with limiter.acquire("e1", RESOURCE, consume={"rpm": 10}):
            assert calls == ["UpdateItem"]
            raise RuntimeError("abort")
    assert calls == ["UpdateItem", "UpdateItem"]
    assert (await _item(split, "e1", 1))["b_rpm_tc"] == {"N": "1000"}


async def test_unexplained_split_refund_cancellation_is_not_replayed(split, monkeypatch):
    source = await _item(split, "e1", 0)
    client = await split._get_client()
    failed = ClientError(
        {"Error": {"Code": "TransactionCanceledException"}, "CancellationReasons": [{}]},
        "TransactWriteItems",
    )
    send = AsyncMock(side_effect=failed)
    monkeypatch.setattr(client, "transact_write_items", send)
    with pytest.raises(ClientError):
        await split._return_after_raise(
            "e1", RESOURCE, 0, 1, source, {"rpm": 1000}, {"rpm": 1000}, counter=True
        )
    send.assert_awaited_once()


@pytest.mark.parametrize("limit", [RPM, QUOTA])
async def test_unstamped_bucket_can_still_admit_and_refund(limiter, limit):
    repo = limiter._repository
    repo._now_ms = lambda: T0
    await repo.set_limits("e1", [limit], resource=RESOURCE)
    amounts = {limit.name: 1}
    await _spend_on(limiter, "e1", 0, **amounts)
    before = await _replace(repo, 0, None)
    await repo.refresh_bucket_generation("e1", RESOURCE)
    with pytest.raises(RuntimeError, match="abort"):
        async with limiter.acquire("e1", RESOURCE, consume=amounts):
            raise RuntimeError("abort")
    after = await _item(repo, "e1", 0)
    assert "sgen" not in after
    assert {k: v for k, v in after.items() if k.startswith(f"b_{limit.name}_")} == {
        k: v for k, v in before.items() if k.startswith(f"b_{limit.name}_")
    }


async def test_bypassed_rollback_leaves_replacement_counter_alone(limiter):
    repo = limiter._repository
    repo._now_ms = lambda: T0
    await repo.set_limits("e1", [RPM], resource=RESOURCE)
    await repo.bypass_entity("e1", RESOURCE)
    await _spend_on(limiter, "e1", 0, rpm=1)
    with pytest.raises(RuntimeError, match="abort"):
        async with limiter.acquire("e1", RESOURCE, consume={"rpm": 1}) as lease:
            assert lease.bypassed
            before = await _replace(repo, 0, T0 + 1)
            raise RuntimeError("abort")
    assert await _item(repo, "e1", 0) == before


async def test_legacy_token_debit_checks_the_known_generation(limiter, split):
    row = await _replace(split, 1, T0 + 1)
    row.pop("xi")
    for name in ("rpm", "wcu"):
        row.pop(f"b_{name}_fi")
        row[f"b_{name}_tk"] = {"N": "100000"}
    client = await split._get_client()
    await client.put_item(TableName=split.table_name, Item=row)
    split._fill_images.clear()
    with pytest.raises(RateLimitExceeded) as exc:
        await _spend_on(limiter, "e1", 1, rpm=1)
    assert exc.value.contended
    assert await _item(split, "e1", 1) == row


async def test_soft_debit_does_not_follow_a_recreated_item(split):
    initial = await _item(split, "e1", 1)
    replacement = await _replace(split, 1, T0 + 1)
    assert (
        await split.debit_fill_instants("e1", RESOURCE, 1, {"rpm": 1000}, item=initial, attempts=2)
        is None
    )
    assert await _item(split, "e1", 1) == replacement


@pytest.mark.parametrize("limit", [RPM, QUOTA])
async def test_slow_admission_refuses_a_detached_sibling(limiter, limit):
    repo = limiter._repository
    repo._now_ms = lambda: T0
    await repo.set_limits("e1", [RPM, QUOTA], resource=RESOURCE)
    await _spend_on(limiter, "e1", 0, rpm=1, rpd=1)
    assert await repo.raise_shards("e1", RESOURCE, 1) == 2
    await _spend_on(limiter, "e1", 1, rpm=1, rpd=1)
    limiter._speculative_writes = False
    before = await _replace(repo, 1, T0 + 1)
    with pytest.raises(RateLimitExceeded) as exc:
        await _spend_on(limiter, "e1", 1, **{limit.name: 1})
    assert exc.value.contended
    assert await _item(repo, "e1", 1) == before


@pytest.mark.parametrize("operation", ["Item", "Key"])
def test_sdk_retry_policy_distinguishes_unknown_outcomes_from_confirmed_refusals(operation):
    from types import SimpleNamespace

    from zae_limiter.repository import _identify_bucket_write, _stop_ambiguous_replay

    context = {}
    request = {"context": context}
    _identify_bucket_write({operation: {"PK": {"S": "ns/ENTITY#id"}}}, context)
    assert _stop_ambiguous_replay(request, None) is None
    _identify_bucket_write({operation: {"PK": {"S": "ns/BUCKET#id#api#0"}}}, context)
    assert _stop_ambiguous_replay(request, None) is False
    for status in (408, 500, 503):
        assert _stop_ambiguous_replay(request, (SimpleNamespace(status_code=status), {})) is False
    for status in (200, 400, 429):
        assert _stop_ambiguous_replay(request, (SimpleNamespace(status_code=status), {})) is None


@pytest.mark.parametrize("limit", [RPM, QUOTA])
async def test_generation_moves_between_slow_read_and_commit(limiter, monkeypatch, limit):
    repo = limiter._repository
    repo._now_ms = lambda: T0
    await repo.set_limits("e1", [RPM, QUOTA], resource=RESOURCE)
    await _spend_on(limiter, "e1", 0, rpm=1, rpd=1)
    assert await repo.raise_shards("e1", RESOURCE, 1) == 2
    await _spend_on(limiter, "e1", 1, rpm=1, rpd=1)
    limiter._speculative_writes = False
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
    with pytest.raises(RateLimitExceeded):
        await _spend_on(limiter, "e1", 1, **{limit.name: 1})
    assert replacement and await _item(repo, "e1", 1) == replacement
    assert all(write["ExpressionAttributeValues"][":sg"] == {"N": str(T0)} for write in writes)
    if limit == QUOTA:
        assert len(writes) == 2  # both the normal update and the consumption-only retry


async def test_unexplained_raise_cancellation_releases_its_markers(split, monkeypatch):
    client = await split._get_client()
    failed = ClientError(
        {"Error": {"Code": "TransactionCanceledException"}, "CancellationReasons": [{}]},
        "TransactWriteItems",
    )
    send = AsyncMock(side_effect=failed)
    monkeypatch.setattr(client, "transact_write_items", send)
    with pytest.raises(ClientError):
        await split.raise_shards("e1", RESOURCE, 2)
    send.assert_awaited_once()
    for slot in range(2):
        image = await _item(split, "e1", slot)
        assert "rx" not in image
        assert image["shard_count"] == {"N": "2"}
