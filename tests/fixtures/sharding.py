"""Helpers that drive a bucket through ``wcu``-driven shard doublings (#587, ADR-140).

Shared by the quota shard-creation tests and the duration-window shard-creation
tests, which both need to force a real doubling and measure what a created
shard was granted. Async only: these call the async ``Repository`` directly.
"""

import contextlib
import random

from zae_limiter import RateLimitExceeded, fill_instant, schema
from zae_limiter.bucket import balance_milli_at, fill_params

RESOURCE = "gpt-4"


@contextlib.contextmanager
def pinned_shard(shard: int):
    """Force every random shard draw to ``shard`` for the duration."""
    real_randrange, real_choice = random.randrange, random.choice
    random.randrange = lambda a, b=None: shard if b is None else real_randrange(a, b)
    random.choice = lambda seq: shard if shard in seq else real_choice(seq)
    try:
        yield
    finally:
        random.randrange, random.choice = real_randrange, real_choice


def mark_wcu_hot(repo, entity_id, resource, shard_id) -> None:
    """Show this process a shard taking writes far past ``wcu``'s ceiling (#848).

    A drained ``wcu`` fill instant is also what a lagging clock reading sees on
    a quiet shard, so the client splits a shard only when the write rate it
    measured on its own monotonic clock says it is hot
    (``FillImageCache.is_wcu_hot``). A helper that sets the balance outright,
    or folds the writes into one ``ADD``, never let the process watch them
    land: this records the measurement they would have left. The anchor is
    placed the shortest measurable span ago with a counter far below any real
    one, so it reads hot for the next ``WCU_RATE_WINDOW_S`` less that span of
    this process's clock, until a store re-anchors it.
    """
    from zae_limiter.fill_images import WCU_RATE_MIN_SPAN_S

    images = repo._fill_images
    images._wcu_anchors[(repo._namespace_id, entity_id, resource, shard_id)] = (
        -(10**15),
        images._clock() - WCU_RATE_MIN_SPAN_S,
    )


def treat_wcu_as_hot(monkeypatch, repo, entity_id) -> None:
    """Report every shard of ``entity_id`` as measured hot, for the whole test (#848).

    For a test that models a hot partition by slowing ``wcu``'s refill rather
    than by writing at a hot rate, over more requests than one
    ``mark_wcu_hot`` lasts. Only a shard whose ``wcu`` is already short asks
    (``RateLimiter._wcu_shard_is_hot``), so a shard with a stock refill is not
    affected.
    """
    images = repo._fill_images
    measured = images.is_wcu_hot

    def is_wcu_hot(key, tc_milli):
        return key[1] == entity_id or measured(key, tc_milli)

    monkeypatch.setattr(images, "is_wcu_hot", is_wcu_hot)


async def drain_wcu(repo, entity_id, shard_id, resource=RESOURCE):
    """Spend a shard's whole ``wcu`` allowance, and slow its refill so it sticks.

    No-op on a shard that does not exist: a bare ``UpdateItem`` would *create*
    one carrying nothing but ``wcu``, which is not a state the limiter can
    produce.
    """
    client = await repo._get_client()
    key = {
        "PK": {"S": schema.pk_bucket(repo._namespace_id, entity_id, resource, shard_id)},
        "SK": {"S": schema.sk_state()},
    }
    item = (await client.get_item(TableName=repo.table_name, Key=key)).get("Item")
    if item is None:
        return
    if schema.bucket_attr(schema.WCU_LIMIT_NAME, schema.BUCKET_FIELD_FI) in item:
        # A fill instant (#821): emptied at the repository's clock under the
        # slowed refill, so it reads empty for an hour.
        slow = fill_instant.ShardParams(schema.WCU_LIMIT_CAPACITY * 1000, 1, 3_600_000, 1)
        await client.update_item(
            TableName=repo.table_name,
            Key=key,
            UpdateExpression="SET #rp = :hour, #ra = :one, #fi = :empty",
            ExpressionAttributeNames={
                "#rp": schema.bucket_attr(schema.WCU_LIMIT_NAME, schema.BUCKET_FIELD_RP),
                "#ra": schema.bucket_attr(schema.WCU_LIMIT_NAME, schema.BUCKET_FIELD_RA),
                "#fi": schema.bucket_attr(schema.WCU_LIMIT_NAME, schema.BUCKET_FIELD_FI),
            },
            ExpressionAttributeValues={
                ":hour": {"N": "3600000"},
                ":one": {"N": "1"},
                ":empty": {"N": str(fill_instant.created_empty(repo._now_ms(), slow))},
            },
        )
        mark_wcu_hot(repo, entity_id, resource, shard_id)
        return
    await client.update_item(
        TableName=repo.table_name,
        Key=key,
        UpdateExpression="SET #rp = :hour, #ra = :one",
        ExpressionAttributeNames={
            "#rp": schema.bucket_attr(schema.WCU_LIMIT_NAME, schema.BUCKET_FIELD_RP),
            "#ra": schema.bucket_attr(schema.WCU_LIMIT_NAME, schema.BUCKET_FIELD_RA),
        },
        ExpressionAttributeValues={":hour": {"N": "3600000"}, ":one": {"N": "1"}},
    )
    await client.update_item(
        TableName=repo.table_name,
        Key=key,
        UpdateExpression="SET #tk = :zero",
        ExpressionAttributeNames={
            "#tk": schema.bucket_attr(schema.WCU_LIMIT_NAME, schema.BUCKET_FIELD_TK)
        },
        ExpressionAttributeValues={":zero": {"N": "0"}},
    )


async def shard_balances(repo, entity_id, limit_name, shard_count, resource=RESOURCE):
    """Per-shard millitoken balances; ``None`` where the shard does not exist.

    A quota's ``tk`` as stored; a dripping limit's fill instant read exactly at
    the repository's clock (#821).
    """
    client = await repo._get_client()
    attr = schema.bucket_attr(limit_name, schema.BUCKET_FIELD_TK)
    fi_attr = schema.bucket_attr(limit_name, schema.BUCKET_FIELD_FI)
    out: list[int | None] = []
    for shard in range(shard_count):
        response = await client.get_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(repo._namespace_id, entity_id, resource, shard)},
                "SK": {"S": schema.sk_state()},
            },
        )
        item = response.get("Item") or {}
        if fi_attr in item:
            (state,) = [
                s for s in repo._deserialize_composite_bucket(item) if s.limit_name == limit_name
            ]
            out.append(balance_milli_at(state, repo._now_ms()))
            continue
        raw = item.get(attr)
        out.append(None if raw is None else int(raw["N"]))
    return out


async def spendable(repo, entity_id, limit_name, shard_count, resource=RESOURCE):
    """Entity-wide tokens still drawable, in whole tokens.

    Debt on one shard is dead weight for a quota — nothing repays it before the
    reset edge — so it must not offset a positive balance elsewhere. A shard
    that does not exist yet contributes whatever the *creation rule* would give
    it, which is the thing under test, so it is counted as zero here and the
    walk materialises every shard before reading.
    """
    balances = await shard_balances(repo, entity_id, limit_name, shard_count, resource)
    return sum(max(0, b) for b in balances if b is not None) // 1000


async def drain_shard(repo, entity_id, limit_name, shard_id, floor=2, resource=RESOURCE):
    """Spend one shard down to ``floor`` tokens. Returns how many were admitted.

    The spend is written straight to the item rather than looped through
    ``acquire()``: thousands of moto round trips per generation put this test
    past six minutes, and what #587 is about is what the *creation* rule grants,
    not how the balance got low. The doubling and the shard creation either side
    of every measurement still go through the real path.
    """
    client = await repo._get_client()
    key = {
        "PK": {"S": schema.pk_bucket(repo._namespace_id, entity_id, resource, shard_id)},
        "SK": {"S": schema.sk_state()},
    }
    response = await client.get_item(TableName=repo.table_name, Key=key)
    item = response.get("Item") or {}
    fi_attr = schema.bucket_attr(limit_name, schema.BUCKET_FIELD_FI)
    if fi_attr in item:
        # A fill instant (#821): set to hold ``floor`` at the repository's clock.
        (state,) = [
            s for s in repo._deserialize_composite_bucket(item) if s.limit_name == limit_name
        ]
        now_ms = repo._now_ms()
        current = balance_milli_at(state, now_ms)
        if current <= floor * 1000:
            return 0
        params = fill_params(state, now_ms)
        await client.update_item(
            TableName=repo.table_name,
            Key=key,
            UpdateExpression="SET #fi = :floor",
            ExpressionAttributeNames={"#fi": fi_attr},
            ExpressionAttributeValues={
                ":floor": {"N": str(fill_instant.from_tokens(floor * 1000, now_ms, params))}
            },
        )
        return (current - floor * 1000) // 1000
    attr = schema.bucket_attr(limit_name, schema.BUCKET_FIELD_TK)
    raw = item.get(attr)
    if raw is None:
        return 0
    current = int(raw["N"])
    if current <= floor * 1000:
        return 0
    await client.update_item(
        TableName=repo.table_name,
        Key=key,
        UpdateExpression="SET #tk = :floor",
        ExpressionAttributeNames={"#tk": attr},
        ExpressionAttributeValues={":floor": {"N": str(floor * 1000)}},
    )
    return (current - floor * 1000) // 1000


async def materialise(limiter, entity_id, limit_name, shard, resource=RESOURCE, amount=1):
    """Force ``shard`` into existence the way a random draw eventually would.

    Returns 1 if the acquire that created it was admitted, 0 if it was rejected.
    ``amount=0`` declares the limit with a zero consumption: it spends nothing,
    so only a bucket in debt rejects it.
    """
    with pinned_shard(shard):
        try:
            async with limiter.acquire(entity_id, resource, {limit_name: amount}):
                return 1
        except RateLimitExceeded:
            return 0


async def walk_doublings(limiter, entity_id, limit_name, generations=5, resource=RESOURCE):
    """The issue's probe: drain every shard, trip ``wcu``, let the count double.

    Returns ``(admitted, shard_count, spends)`` where ``spends`` is the list of
    ``(spendable_before, spendable_after, admitted_in_generation)`` triples
    bracketing each doubling; a conserving creation rule keeps
    ``after + admitted_in_generation == before``.

    The doubling attempt itself declares the quota at zero (ADR-145): a shard
    drained to its last tokens hands them to the shard split off it, and an
    attempt that asked for a token would then be ``BOTH_EXHAUSTED``, which
    never doubles (#480) — the walk would stall on a correctly spent entity.
    """
    repo = limiter._repository
    admitted = 0
    shard_count = 1
    spends = []

    for _ in range(generations):
        for shard in range(shard_count):
            admitted += await drain_shard(repo, entity_id, limit_name, shard, resource=resource)
        for shard in range(shard_count):
            await drain_wcu(repo, entity_id, shard, resource=resource)

        before = await spendable(repo, entity_id, limit_name, shard_count, resource)

        # The wcu-exhausted acquire doubles shard_count and falls to the slow
        # path, which creates a shard drawn from the newly added range. Draw
        # shard 0 for the attempt itself: it exists and its wcu is spent.
        await materialise(limiter, entity_id, limit_name, 0, resource, amount=0)
        shard_count = repo._entity_cache[(repo._namespace_id, entity_id)][2][resource]

        # Force the rest of the new range into existence too.
        generation = 0
        balances = await shard_balances(repo, entity_id, limit_name, shard_count, resource)
        for shard, balance in enumerate(balances):
            if balance is None:
                generation += await materialise(limiter, entity_id, limit_name, shard, resource)
        admitted += generation

        after = await spendable(repo, entity_id, limit_name, shard_count, resource)
        spends.append((before, after, generation))

    return admitted, shard_count, spends


async def walk_doublings_no_spend(limiter, entity_id, limit_name, generations=5, resource=RESOURCE):
    """Drive `wcu` doublings 1 -> 2**generations without spending the quota (#637).

    Each generation drains `wcu` on every shard and makes a zero-cost acquire
    of the quota on shard 0 (a declared zero consumption, so only `wcu` trips),
    then materialises every shard of the new range the same way, so each
    exists. Shard 0 is created first when the entity has none yet. Returns the
    final shard count.
    """
    repo = limiter._repository
    if (await shard_balances(repo, entity_id, limit_name, 1, resource))[0] is None:
        await materialise(limiter, entity_id, limit_name, 0, resource, amount=0)
    shard_count = 1
    for _ in range(generations):
        for shard in range(shard_count):
            await drain_wcu(repo, entity_id, shard, resource=resource)
        await materialise(limiter, entity_id, limit_name, 0, resource, amount=0)
        shard_count = repo._entity_cache[(repo._namespace_id, entity_id)][2][resource]
        balances = await shard_balances(repo, entity_id, limit_name, shard_count, resource)
        for shard, balance in enumerate(balances):
            if balance is None:
                await materialise(limiter, entity_id, limit_name, shard, resource, amount=0)
    return shard_count
