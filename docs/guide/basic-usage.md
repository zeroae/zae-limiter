# Basic Usage

This guide covers common rate limiting patterns with zae-limiter.

## The Acquire Context Manager

The `acquire()` method is the primary API for rate limiting:

```python
async with limiter.acquire(
    entity_id="user-123",  # Who is being rate limited
    resource="gpt-4",  # What resource they're accessing
    consume={"rpm": 1},  # How much to consume
) as lease:
    # Your code here - limits resolved from stored config
    pass
```

**Behavior:**

- On entry: Checks limits, consumes tokens, and writes consumption to DynamoDB immediately
- On success: Commits any adjustments made during the context (no-op if none)
- On exception: Writes compensating deltas to restore consumed tokens (independent writes, 1 WCU each)
- On cancellation inside the block: Keeps what was consumed and writes nothing more (see the note below)

!!! note "Cancellation"
    A cancellation is not an `Exception`: `asyncio.CancelledError`, or with
    the sync API `KeyboardInterrupt` and gevent's `Timeout`. What it does
    depends on when it arrives:

    - **While `acquire()` is still admitting the request**, before your block
      starts: the request was never admitted, so the debits known to have
      landed are returned, and the cancellation propagates unchanged. The
      refund is best effort. A write still in flight when the cancellation
      arrives may land afterwards and is not returned, since its outcome is
      unknown; the tokens come back as the bucket refills, or at a quota's
      next reset.
    - **Inside the block**: the consumption stays, including every
      `lease.consume()` call that was admitted. Nothing is written at the exit,
      so an `adjust()` or `release()` made in the block before the
      cancellation is not applied. The lease is closed: `consume()`,
      `adjust()` and `release()` on it raise `LeaseExpiredError` (the
      [no-op lease](unavailability.md#no-op-lease-behavior) handed out under
      `on_unavailable=ALLOW` during an outage stays the no-op it is). Work
      cancelled midway, such as a model call, has probably used its tokens
      upstream already, and returning them would undercount real usage.
      Closing an async generator that is suspended inside the block ends the
      block the same way.

    With asyncio, where a timeout sits decides whether the lease is rolled
    back or keeps its consumption. Around the work inside the block
    (`async with asyncio.timeout(5):` or `asyncio.wait_for(...)` within it),
    the block ends on `TimeoutError`, an `Exception`, and the lease is rolled
    back. Around the `acquire()` itself, a timeout that fires once the block
    has started ends it on the cancellation, and the consumption stays.
    A plain gevent `Timeout` is not an `Exception`, so once the block has
    started the consumption stays wherever the timeout sits; one given an
    `Exception` class to raise (`gevent.Timeout(5, MyError)`) rolls the lease
    back like any other exception.

Limits are resolved automatically from stored config (Entity > Resource > System). See [Configuration Hierarchy](config-hierarchy.md) for details.

## Multiple Limits

Track multiple limits in a single call:

```python
async with limiter.acquire(
    entity_id="api-key-123",
    resource="gpt-4",
    consume={"rpm": 1, "tpm": 500},
) as lease:
    response = await call_llm()
```

All limits are checked atomically. If any limit is exceeded, the request is rejected.

When using stored config, configure multiple limits at setup time:

=== "CLI"

    ```bash
    zae-limiter resource set-defaults gpt-4 \
        -l rpm:100 \
        -l tpm:10000
    ```

=== "Python"

    ```python
    await limiter.set_resource_defaults(
        resource="gpt-4",
        limits=[
            Limit.per_minute("rpm", 100),  # 100 requests/minute
            Limit.per_minute("tpm", 10_000),  # 10,000 tokens/minute
        ],
    )
    ```

!!! tip "Performance Tip"
    Combining multiple limits into a single `acquire()` call is more efficient than separate calls. See [Batch Operation Patterns](../performance.md#3-batch-operation-patterns) for details.

## Burst Capacity

Allow temporary bursts above the sustained rate by setting `burst` higher than the rate:

```python
# Sustain 10k tokens/minute, but allow bursts up to 15k
limits = [
    Limit.per_minute("tpm", 10_000, burst=15_000),
]
```

The bucket starts full at `burst` capacity and refills at `rate` tokens per period. See [Token Bucket Algorithm](token-bucket.md#capacity-and-burst) for details on how burst and rate interact.

## Adjusting Consumption

Use `lease.adjust()` to modify consumption after the fact:

```python
async with limiter.acquire(
    entity_id="key-123",
    resource="gpt-4",
    consume={"tpm": 500},  # Initial estimate
) as lease:
    response = await call_llm()

    # Adjust based on actual usage
    actual_tokens = response.usage.total_tokens
    await lease.adjust(tpm=actual_tokens - 500)
```

!!! note "Negative Adjustments"
    `adjust()` can go negative, allowing the bucket to go into debt.
    This is useful for post-hoc reconciliation when actual usage exceeds estimates.
    See [Token Bucket Algorithm - Negative Buckets](token-bucket.md#negative-buckets-debt) for how debt works.

### Consuming more inside the block

`lease.consume()` asks for more capacity mid-block, and unlike `adjust()` it is a request:
it is admitted exactly as `acquire()` admits one, and written before it returns, so every
other caller sees it at once. It can raise inside the block:

```python
async with limiter.acquire(
    entity_id="key-123",
    resource="gpt-4",
    consume={"rpm": 1, "tpm": 500},
) as lease:
    try:
        await lease.consume(tpm=2_000)  # a follow-up call, admitted now
    except RateLimitExceeded as e:
        ...  # nothing was debited; the lease is still open
```

- A rejected `consume()` raises `RateLimitExceeded` (with `contended=True` when the bucket
  was busy rather than short), debits nothing, and leaves the lease usable.
- A `consume()` that landed is refunded with the rest of the lease if the block raises an
  `Exception` (a cancellation keeps it, like the rest of the lease), and counts in
  `lease.consumed`. It is never written again when the block exits.
- It costs what an `acquire()` costs: one write when this process predicts it, else the slow
  path. It may land on a different shard of the bucket than the initial consumption.
- Under `on_unavailable=ALLOW` a backend error lets it through unwritten, as it lets
  `acquire()` through; under `BLOCK` it raises `RateLimiterUnavailable`.

`adjust()` and `release()` are reconciliation, not requests: they never raise for capacity
and are written when the block exits.

!!! warning "`consume` is the declared scope of a lease"
    Only limits named in `acquire(consume=...)` can be adjusted, consumed, or
    released through the lease, and only those appear in `lease.consumed`. A
    limit you did not name was never checked at admission, so adjusting it
    afterwards would drive a bucket negative that never had the chance to reject.

    If the cost is unknown up front, declare the limit with an estimate of `0`:

    ```python
    async with limiter.acquire(
        entity_id="key-123",
        resource="gpt-4",
        consume={"rpm": 1, "tpm": 0},  # tpm is in play; cost reconciled below
    ) as lease:
        response = await call_llm()
        await lease.adjust(tpm=response.usage.total_tokens)
    ```

    Declaring a limit means it gates admission, even at an estimate of `0`: the
    bucket must not be in debt. If a previous `adjust(tpm=...)` overdrew `tpm`,
    `acquire(consume={"rpm": 1, "tpm": 0})` raises `RateLimitExceeded` with a
    `retry_after` until refill clears the debt, while `{"rpm": 1}` alone is
    admitted. That is the point — an overdrawn `tpm` should wait for refill.

    An empty `consume` declares no limits, so nothing on that lease is adjustable —
    use `{"name": 0}` to declare a limit whose cost is unknown. A key in `consume`
    that names no limit configured for the resource is ignored at admission and
    reported by `acquire()` with a `FutureWarning`.

    Passing a key that names no declared limit (including a typo such as
    `adjust(tpmm=...)`) is ignored and emits a `FutureWarning` that lists the
    offending keys and the lease's declared limits. It becomes a `ValidationError`
    in v1.0.0. The no-op lease yielded under
    [`on_unavailable=ALLOW`](unavailability.md#no-op-lease-behavior) is exempt.

## Check Capacity Without Consuming

### Check Available Tokens

```python
available = await limiter.available(
    entity_id="key-123",
    resource="gpt-4",
)
print(f"Available tokens: {available['tpm']}")
```

### Check Time Until Available

```python
wait_seconds = await limiter.time_until_available(
    entity_id="key-123",
    resource="gpt-4",
    needed={"tpm": 5_000},
)

if wait_seconds > 0:
    print(f"Need to wait {wait_seconds}s for capacity")
```

### Check Both in One Call

Calling `available()` and `time_until_available()` back to back is two reads at
two *instants*. They can disagree — tokens refill in between, and each one
discovers the entity's shards separately — so a display built from the pair can
render "0 remaining, available now". `check_availability()` answers both from a
single snapshot:

```python
check = await limiter.check_availability(
    entity_id="key-123",
    resource="gpt-4",
    needed={"tpm": 5_000},
)

if check.allowed:
    print(f"Ready — {check.available['tpm']} tokens available")
else:
    print(f"Short {check.deficit} — retry in {check.retry_after_seconds}s")

# Per-limit detail: each limit gets its own count and its own countdown
for status in check.statuses:
    print(
        f"{status.limit_name}: {status.available} left, resets in {status.retry_after_seconds:.0f}s"
    )
```

The returned [`Availability`](../api/models.md#availability) carries one
[`LimitStatus`](../api/models.md#limitstatus) per resolved limit, which is what
a per-limit display needs.

`available`, `retry_after_seconds` (the slowest limit), `allowed`, `exceeded`
and `deficit` are all derived from those statuses, so the numbers cannot
contradict each other; `checked_at_ms` is the instant they were taken at, so a
client can tick a countdown locally. `available()` and `time_until_available()`
are thin wrappers over this method.

`config_source` names the config level those limits came from — `"entity"`,
`"entity_default"`, `"resource"` or `"system"` — from the same resolution as
the numbers, so a label such as "custom limit" or "plan default" cannot
disagree with them. It is `None` when you pass `limits=`, which overrides
stored config outright.

The `needed` argument is optional — omit it to ask only about current
availability, or pass `{"tpm": 1}` for "when may I spend one more token".

!!! warning "This is for display, not for gating"
    Checking here and then calling `acquire()` is a time-of-check/time-of-use
    race, and it costs an extra read. `acquire()` already answers "may I
    proceed, and if not when" — in 1 WCU either way, with no read —
    via `RateLimitExceeded.retry_after_seconds`. Use `check_availability()` when
    the answer is shown to a user, and `acquire()` when it is acted on.

!!! note "Sharded entities"
    A sharded entity's balance is spread across its shards
    ([GHSA-76rv](../performance.md#write-sharding-automatic-pre-shard-buckets)), and
    this call sums all of them, reporting totals against the undivided
    configured limit. One consequence, inherited from #475: a *single* request
    larger than `capacity // shard_count` cannot be admitted on any shard even
    while the entity is under its configured limit, so `acquire()` may reject an
    amount reported here as available.

## Automatic Limit Resolution

zae-limiter automatically resolves limits from stored configurations using a four-level hierarchy. See [Configuration Hierarchy](config-hierarchy.md) for full details.

**Resolution order (highest to lowest precedence):**

1. **Entity level (resource-specific)** - Specific limits for an entity+resource pair
2. **Entity level (_default_)** - Default limits for an entity (all resources)
3. **Resource level** - Default limits for a resource (all entities)
4. **System level** - Global defaults (all resources)
5. **Override parameter** - Fallback if no stored config exists

```python
# Set system-wide defaults (lowest precedence)
await limiter.set_system_defaults(
    limits=[Limit.per_minute("rpm", 100)],
)

# Set resource defaults (overrides system for this resource)
await limiter.set_resource_defaults(
    resource="gpt-4",
    limits=[Limit.per_minute("rpm", 50)],
)

# Set entity-specific limits (highest precedence)
await limiter.set_limits(
    entity_id="user-premium",
    resource="gpt-4",
    limits=[
        Limit.per_minute("rpm", 500),  # 5x normal
        Limit.per_minute("tpm", 50_000),  # 5x normal
    ],
)

# Limits are resolved automatically - no special flag needed
async with limiter.acquire(
    entity_id="user-premium",
    resource="gpt-4",
    consume={"rpm": 1},  # Auto-resolves to entity-level (500 rpm)
) as lease:
    ...

# Free user falls back to resource defaults (50 rpm)
async with limiter.acquire(
    entity_id="user-free",
    resource="gpt-4",
    consume={"rpm": 1},  # Auto-resolves to resource-level
) as lease:
    ...

# Override stored config for a specific call
async with limiter.acquire(
    entity_id="user-premium",
    resource="gpt-4",
    consume={"rpm": 1},
    limits=[Limit.per_minute("rpm", 10)],  # Explicit override
) as lease:
    ...
```

!!! note "v0.5.0 Breaking Change"
    Prior to v0.5.0, you needed `use_stored_limits=True` to enable limit lookup.
    This parameter is now deprecated - limits are always resolved automatically.

## Entity Management

!!! info "Namespace Scoping"
    Entity management operations are scoped to the namespace configured on the repository. Entities in different namespaces are fully isolated — they cannot share parent/child relationships across namespace boundaries.

### Create Entities

```python
# Create a standalone entity
await limiter.create_entity(
    entity_id="user-123",
    name="John Doe",
)

# Create a child entity (API key under a project)
await limiter.create_entity(
    entity_id="key-abc",
    parent_id="project-1",
    name="Production API Key",
)
```

### Get Entity Information

```python
entity = await limiter.get_entity("user-123")
print(f"Name: {entity.name}")
print(f"Parent: {entity.parent_id}")
```

## Error Handling

### RateLimitExceeded Details

```python
try:
    async with limiter.acquire(
        entity_id="user-123",
        resource="gpt-4",
        consume={"rpm": 2},  # Exceeds capacity to trigger error
        limits=[Limit.per_minute("rpm", 1)],
    ):
        pass
except RateLimitExceeded as e:
    # All limit statuses
    for status in e.statuses:
        print(f"{status.limit_name}: {status.available}/{status.limit.capacity}")

    # Only violations
    for v in e.violations:
        print(f"Exceeded: {v.limit_name}")

    # Primary bottleneck
    print(f"Bottleneck: {e.primary_violation.limit_name}")

    # For API responses
    print(e.as_dict())
```

A rejection can also mean "contended, retry shortly": when concurrent DynamoDB
transactions keep colliding with the request's write, `acquire()` raises
`RateLimitExceeded` with `e.contended == True`, nothing debited, no limit marked
exceeded and a `retry_after_seconds` of about 0.1 s. Its `violations` list is
therefore **empty**: never index `e.violations[0]`. Check `e.contended` first, or use
`e.primary_violation` and `e.retry_after_seconds`, which are set on every
rejection. See [`contended`](../api/exceptions.md#contended-retry-shortly).

Each entry in `as_dict()`'s `limits` array carries a `kind` — `"rate"`, which reports
`refill_amount` and `refill_period_seconds`, or `"quota"`, which reports `resets_at_ms` and no
drip fields at all. Read `kind` rather than inferring the shape from the fields present. See
[`as_dict()` Output](../api/exceptions.md#as_dict-output) for the full body.

For an allowance that resets a fixed time after each caller's own first use — "10,000 tokens per
five-hour session" — see [Session Quotas](session-quotas.md). For one that resets on the
calendar, see [Scheduled (Cron) Limits](scheduled-limits.md#quotas).

### Service Unavailable

```python
from zae_limiter import RateLimiterUnavailable

try:
    async with limiter.acquire(
        entity_id="user-123",
        resource="gpt-4",
        consume={"rpm": 1},
    ):
        pass
except RateLimiterUnavailable as e:
    # DynamoDB is unavailable
    # Behavior depends on on_unavailable setting
    print(f"Service unavailable: {e}")
```

## Turning a Resource Off

Beyond throttling, you can disable a resource or entity outright — useful for
incident response, deprecating a model, or blocking a single caller without
touching its stored limits. See [ADR-125](../adr/125-resource-disable.md) for
the full design.

These methods live on `Repository` (not `RateLimiter`) — the same object
returned by `Repository.open()` that you passed to `RateLimiter(repository=repo)`:

```python
await repo.disable_resource("gpt-4")  # off for everyone
await repo.enable_entity("vip-1", resource="gpt-4")  # carve out one entity
```

Disabling is **eager**: the call stamps every existing bucket for the
resource (or entity) before it returns, so the change takes effect on the
very next `acquire()` — no cache TTL or refill delay to wait out.

`acquire()` signals this with a distinct exception, `ResourceDisabled`, not
`RateLimitExceeded`. It is not a throttling signal — retrying will not help —
so map it to HTTP 403, not 429:

```{.python .lint-only}
from zae_limiter import RateLimitExceeded, ResourceDisabled

try:
    async with limiter.acquire("user-1", "gpt-4", {"rpm": 1}):
        ...
except ResourceDisabled:
    # Not retryable -- the resource is intentionally off for this caller.
    return http_403()
except RateLimitExceeded as e:
    return http_429(retry_after=e.retry_after_seconds)
```

An entity-level `disabled: false` override wins even when the resource is
disabled for everyone else — the resolution walk is entity(resource) →
entity(`_default_`) → resource, and the first level with an explicit value
wins regardless of which level supplies the limits. System-level disable is
not supported; disabling always targets a specific resource, or an entity's
access to one.

The same setting has a third value, **bypass**: admit every request without
debiting any limit, while still counting consumption — see
[Soft Limits and Bypass](soft-limits-and-bypass.md#bypass). To meter one limit
without enforcing it, make it [soft](soft-limits-and-bypass.md#soft-limits).

## Hard vs Soft Limits

Every limit is **hard** by default: a request that does not fit is rejected with
`RateLimitExceeded`. A **soft** limit (`soft=True` on any `Limit` factory, `--soft NAME`
on the CLI, `soft: true` in a manifest) is metered exactly the same way — its tokens are
debited and the bucket may go into debt — but it never rejects a request. Use one for a
billing-style `tpm` beside a hard `rpm`, or to roll a new limit out in shadow mode:

```{.python .lint-only}
await repo.set_resource_defaults("gpt-4", [
    Limit.per_minute("rpm", 500),                # hard: rejects
    Limit.per_minute("tpm", 50_000, soft=True),  # soft: metered only
])
```

A soft limit is reported as `soft` in every `LimitStatus` and never appears among a
rejection's `violations`; `lease.overdrawn` names the ones a request drove into debt. A
cascading child's soft limit does not relax its parent: each entity resolves its own
limits. See [Soft Limits and Bypass](soft-limits-and-bypass.md) for the details.

## Config Cache

zae-limiter caches config data (system defaults, resource defaults, entity limits) to reduce DynamoDB reads. The cache has a 60-second TTL by default.

### Configuring Cache TTL

```python
from zae_limiter import Repository, RateLimiter

# Default: 60-second cache TTL
repo = await Repository.open(config_cache_ttl=60)
limiter = RateLimiter(repository=repo)

# Disable caching (for testing)
repo = await Repository.open(config_cache_ttl=0)
limiter = RateLimiter(repository=repo)
```

`Repository.open()` also takes `rejection_cache_ttl` (seconds, default `1.0`, `0` disables) and
`rejection_cache_size` (default `10_000`) for the rejection cache; see
[Speculative Writes](#speculative-writes). `stamp_ttl` (seconds, default `60`, at least `10`)
bounds how long a soft or bypass stamp stands before it is renewed from configuration; see
[Stamps expire](soft-limits-and-bypass.md#stamps-expire).

### Automatic Cache Eviction

Config-modifying methods (`set_limits()`, `delete_limits()`) automatically evict relevant cache entries. Manual invalidation is only needed after external changes (e.g., direct DynamoDB writes).

### Manual Cache Invalidation

After external config changes, force immediate refresh:

```python
await repo.invalidate_config_cache()
```

### Monitoring Cache Performance

```python
stats = repo.get_cache_stats()
print(f"Hits: {stats.hits}, Misses: {stats.misses}")
print(f"Cache entries: {stats.size}")
```

See [Config Cache Tuning](../performance.md#7-config-cache-tuning) for advanced configuration.

## Speculative Writes

Speculative writes are enabled by default, skipping the read round trip for pre-warmed buckets. To disable them:

```python
repo = await Repository.open()
limiter = RateLimiter(
    repository=repo,
    speculative_writes=False,  # Disable speculative writes
)
```

With speculative writes, `acquire()` attempts a conditional UpdateItem directly instead of reading bucket state first. On success, this saves one DynamoDB round trip (0 RCU, 1 WCU instead of 1 RCU + 1 WCU). When the bucket is exhausted and refill would not help, it rejects immediately without a read (0 RCU, 1 WCU: the failed conditional write is charged).

The speculative path falls back to the normal read-write path when:

- The bucket does not exist yet (first acquire for an entity)
- A new limit was added that is not in the bucket. The first admitted fallback on each bucket
  shard adds the limit, starting at its per-shard share, and later requests take the fast path
  again. Until then, a request that names only the old limits can stay on the fast path and
  leaves the new one unadded
- Token refill since last access would provide enough capacity
- The bucket crossed a schedule boundary, so its balance was worked out under parameters no
  longer in force. One request per bucket per boundary pays this

A repeat rejection usually costs nothing. The repository keeps the last bucket state each
speculative write returned, and when that state, projected to now, shows every shard short,
`acquire()` raises `RateLimitExceeded` with no DynamoDB call (0 RCU, 0 WCU). It only ever
rejects, so it cannot over-admit. The trade-off is that for up to `rejection_cache_ttl` seconds
per process (default `1.0`) a request can be rejected after tokens came back by a route this
process cannot see, such as another process's refund or an admin change made elsewhere. Set
`rejection_cache_ttl=0` on `Repository.open()` to send every rejection to DynamoDB, and
`rejection_cache_size` (default `10_000`) to bound memory. `get_cache_stats().local_rejections`
counts the rejections answered locally.

!!! warning "Honour `retry_after_seconds`"
    A local rejection returns in microseconds, so it no longer slows a caller that retries a
    429 at once. Such a loop now spins on CPU: measured at about 10,000 retries per second per
    looping client, against about 100 when every rejection went to DynamoDB, with the same
    number admitted. Other tasks keep running (a local rejection hands control back to the
    event loop, or to other threads and greenlets in the sync API), but the looping client
    pins a core. Wait `retry_after_seconds` before retrying, or back off.

See [Performance Tuning - Speculative Writes](../performance.md#8-speculative-writes) for detailed cost analysis and guidance on when to disable this feature.

## Next Steps

- [Hierarchical Limits](hierarchical.md) - Parent/child rate limiting
- [LLM Integration](llm-integration.md) - Token estimation patterns
- [Unavailability Handling](unavailability.md) - Handling service outages
