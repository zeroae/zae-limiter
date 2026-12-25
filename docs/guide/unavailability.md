# Unavailability Handling

zae-limiter provides configurable behavior when DynamoDB is unavailable. This guide covers the `on_unavailable` modes and how to choose the right one for your application.

!!! note "Scope"
    This page covers **infrastructure unavailability** (DynamoDB errors, timeouts, throttling).

    For handling rate limit violations, see [Basic Usage](basic-usage.md#error-handling).

## Available Modes

| Mode | Behavior | Use Case |
|------|----------|----------|
| `BLOCK` | Reject requests | Security-critical, billing |
| `ALLOW` | Allow requests | User experience priority |

## What Triggers on_unavailable Logic

The `on_unavailable` mode **only applies to infrastructure errors**. These exceptions always propagate regardless of mode:

- `RateLimitExceeded` — Rate limit violated (business logic)
- `ValidationError` — Invalid configuration (user error)
- `ResourceDisabled` — Resource or entity explicitly disabled (ADR-125; not a retryable condition, so it is never suppressed by `ALLOW` mode)
- `PermissionDenied` — DynamoDB refused a call for lack of an IAM permission (see [ALLOW never covers permission errors](#allow-never-covers-permission-errors))

Infrastructure errors that trigger on_unavailable:

- Connection timeouts
- DynamoDB throttling
- Network failures
- Service unavailable errors
- A stored schedule that cannot be decoded

!!! note "An unreadable schedule is an unavailable limiter"
    A limiter that cannot work out what the limit is does not fall back to the unscheduled
    base — that would run a `scale: 0.5` window at full capacity, which is the one outcome
    worth avoiding. It raises `RateLimiterUnavailable` and your `on_unavailable` mode decides,
    exactly as it does for a timeout. The whole config item is rejected together, so a level
    with one unreadable limit supplies none of its limits rather than silently dropping the
    one.

## A lost reply is not retried

Most infrastructure errors are retried by the AWS SDK before the limiter sees them. One kind
of request is not: a write to a single bucket item that moves a balance (a debit, a refund or
an adjustment) and whose outcome is unknown, because no reply arrived, the reply was a 408 or
a 5xx, or its body failed the checksum. Sending it again after it landed would apply it twice,
and a refund applied twice admits more than the limit.

The limiter sends that write once and reports the error:

| Write whose reply is lost | `BLOCK` | `ALLOW` |
|---------------------------|---------|---------|
| The debit of `acquire()` | `RateLimiterUnavailable`. If the debit landed it is not refunded | The request is admitted on a degraded lease |
| The debit of `lease.consume()` | `RateLimiterUnavailable` from the call. The lease stays open | The call returns without recording its amount on the lease, which stays open and enforced |
| The refund after your block raised | Logged at WARNING and not sent again; your exception propagates as usual | Same |
| An `adjust()` or `release()`, written on exit | The SDK's error is raised from the `async with` block | Same |

What this costs depends on whether the write landed, which the limiter cannot know:

- **It landed.** A debit is counted against the entity. Under `BLOCK` the request was refused,
  so those tokens served nothing (under-admission by that request's tokens); under `ALLOW` the
  request ran and is counted. For a cascading entity the child and the parent are written
  together, and the one that landed is not refunded when the other's reply is lost. A refund
  or an adjustment that landed is simply done.
- **It did not land.** A debit was not counted: under `ALLOW` the request is admitted
  uncounted. A refund was not made, so that request's tokens stay counted (under-admission).
  A positive `adjust()` is not recorded.

Either way no tokens are handed back twice. Throttling is a refusal, so a throttled write is
still retried, and so are reads, multi-item transactions (DynamoDB deduplicates them by request
token) and writes that only stamp a bucket (a limit change, a disable, a shard count): sent a
second time, a stamp writes the same values or is refused.

## ALLOW never covers permission errors

An `AccessDeniedException` from DynamoDB — a principal missing an IAM action that `acquire()`
needs — raises `PermissionDenied` under **both** modes, never a degraded lease.

| Error | Lasts | `BLOCK` | `ALLOW` |
|-------|-------|---------|---------|
| Outage, throttling, timeout | Until the backend recovers | `RateLimiterUnavailable` | Request proceeds unlimited |
| `AccessDeniedException` | Until someone fixes IAM | `PermissionDenied` | `PermissionDenied` |

An outage heals on its own, so letting requests through while it lasts is a bounded risk. A
missing permission does not heal, and the write it blocks is the one that would create the
entity's bucket: no bucket ever exists, so `ALLOW` would admit every request from then on with
no limit at all, and nothing would report it. DynamoDB reports a denied write the same way
whether it is a single `UpdateItem` or one item inside a `TransactWriteItems`.

Only a denial raised inside `acquire()` (or `lease.consume()`) counts. Calling `acquire()` from
an `except` block that is handling a permission error of your own, such as a denied S3 call, does
not turn a later DynamoDB outage into `PermissionDenied`: under `ALLOW` that request proceeds
unlimited, as for any outage.

`PermissionDenied` is a subclass of `RateLimiterUnavailable`, so a handler written for `BLOCK`
already catches it. Its message carries AWS's own text, which names the missing action, and a
link to the [policies `acquire()` needs](../infra/deployment.md#application-iam-policies).

```python
from zae_limiter import PermissionDenied

try:
    async with limiter.acquire("user-123", "gpt-4", consume={"rpm": 1}):
        ...
except PermissionDenied as e:
    # A deployment problem, not load: alert someone, do not retry.
    logger.error("rate limiter IAM misconfigured: %s", e)
    raise
```

!!! warning "Breaking change in v0.17.0"
    Before v0.17.0 an IAM denial under `ALLOW` produced a degraded lease, like an outage.
    v0.17.0 clients also need IAM actions the v0.16.0 policies lack, so run
    `zae-limiter upgrade` on each stack before rolling out v0.17.0 clients: it applies the
    new template, policies included (see the
    [v0.17.0 IAM changes](../infra/deployment.md#application-iam-policies)).

## BLOCK (Default)

When DynamoDB is unavailable, reject all rate-limited requests by raising `RateLimiterUnavailable`.

!!! warning "Exception Handling Required"
    When using `BLOCK` mode (the default), your application **must** catch `RateLimiterUnavailable` to handle infrastructure failures gracefully. This exception inherits from `InfrastructureError`, not `RateLimitExceeded`.

```python
from zae_limiter import Repository, RateLimiter, Limit, OnUnavailable, RateLimiterUnavailable

repo = await Repository.open()
limiter = RateLimiter(repository=repo)

# Set BLOCK mode via system defaults (persisted in DynamoDB)
await limiter.set_system_defaults(
    limits=[Limit.per_minute("rpm", 1000)],
    on_unavailable=OnUnavailable.BLOCK,
)

try:
    async with limiter.acquire(
        entity_id="user-123",
        resource="gpt-4",
        limits=[Limit.per_minute("rpm", 100)],
        consume={"rpm": 1},
    ):
        await do_work()
except RateLimiterUnavailable as e:
    # DynamoDB is unavailable - handle degraded mode
    print(
        JSONResponse(
            status_code=503,
            content={"error": "Service temporarily unavailable"},
        ).status_code
    )
```

**When to use:**

- Billing/metering systems where accuracy is critical
- Security-sensitive operations
- When over-consumption has significant costs
- Compliance requirements

## ALLOW

When DynamoDB is unavailable, allow requests to proceed:

```python
repo = await Repository.open()
limiter = RateLimiter(repository=repo)

# Set ALLOW mode via system defaults (persisted in DynamoDB)
await limiter.set_system_defaults(
    limits=[Limit.per_minute("rpm", 1000)],
    on_unavailable=OnUnavailable.ALLOW,
)

# Requests proceed even if DynamoDB is down
async with limiter.acquire(
    entity_id="user-123",
    resource="gpt-4",
    limits=[Limit.per_minute("rpm", 100)],
    consume={"rpm": 1},
):
    await do_work()  # Runs without rate limiting
```

**When to use:**

- User experience is the priority
- Brief outages are acceptable
- Rate limiting is a soft limit
- Development/staging environments

### No-Op Lease Behavior

When `ALLOW` activates due to infrastructure failure:

- A **no-op lease** is returned with no bucket entries and `lease.degraded == True`
- `lease.consume()`, `lease.adjust()`, and `lease.release()` silently do nothing —
  the [declared-scope check](basic-usage.md#adjusting-consumption) that normally
  reports keys outside `consume` is skipped for a degraded lease, so an outage never
  turns into a warning storm
- `lease.degraded` is the only signal; a real lease with no entries is not degraded
- On a real lease, a `lease.consume()` call that meets an outage under `ALLOW` is let
  through unwritten (it is admitted as `acquire()` is); under `BLOCK` it raises
  `RateLimiterUnavailable`

To detect and log degraded operations, wrap with custom error handling:

```python
async def acquire_with_metrics(limiter, **kwargs):
    """Wrapper that tracks degraded operations."""
    try:
        async with limiter.acquire(**kwargs) as lease:
            yield lease
    except Exception as e:
        # BLOCK caught the error - we're in degraded mode
        # This only runs if you use BLOCK and catch manually
        metrics.increment("rate_limiter.degraded")
        logger.warning(f"Rate limiter degraded: {e}")
        raise
```

## Per-Request Override

Override the default mode for specific requests:

```python
# Default to BLOCK via builder
repo = await Repository.builder().on_unavailable("block").build()
limiter = RateLimiter(repository=repo)

# But allow this specific request to proceed
async with limiter.acquire(
    entity_id="user-123",
    resource="api",
    limits=[...],
    consume={"requests": 1},
    on_unavailable=OnUnavailable.ALLOW,  # Override for this call
) as lease:
    await do_work()
```

## Handling Unavailable Errors

The `RateLimiterUnavailable` exception includes details about the failure:

```python
from zae_limiter import RateLimiterUnavailable

try:
    async with limiter.acquire(
        entity_id="user-123",
        resource="gpt-4",
        limits=[Limit.per_minute("rpm", 100)],
        consume={"rpm": 1},
    ):
        await do_work()
except RateLimiterUnavailable as e:
    # Log the underlying error
    logger.error(f"Rate limiter unavailable: {e}")

    # Decide how to handle
    if is_critical_operation:
        raise HTTPException(status_code=503)
    else:
        # Proceed without rate limiting
        await do_work()
```

## Best Practices

### 1. Choose Based on Risk

```python
# High-risk: billing, security → BLOCK
billing_repo = await Repository.builder().namespace("billing").on_unavailable("block").build()
billing_limiter = RateLimiter(repository=billing_repo)

# Lower-risk: general API → ALLOW
api_repo = await Repository.builder().namespace("api").on_unavailable("allow").build()
api_limiter = RateLimiter(repository=api_repo)
```

### 2. Graceful Degradation

Implement fallback behavior:

```python
async def resilient_operation(entity_id: str):
    try:
        async with limiter.acquire(
            entity_id=entity_id,
            resource="api",
            on_unavailable=OnUnavailable.BLOCK,
        ):
            return await premium_operation()
    except RateLimiterUnavailable:
        # Fall back to degraded mode
        logger.warning("Rate limiter unavailable, using fallback")
        return await basic_operation()
```

### 3. Health Checks

Use `is_available()` to check rate limiter connectivity:

```python
async def health_check():
    checks = {}

    # Check rate limiter connectivity
    if await limiter.is_available():
        checks["rate_limiter"] = "healthy"
    else:
        checks["rate_limiter"] = "unhealthy"

    return checks
```

The `is_available()` method:

- Returns `True` if DynamoDB is reachable, `False` otherwise
- Never raises exceptions
- Uses a configurable timeout (default 1 second)
- Works without requiring initialization

```{.python .requires-external}
# FastAPI health endpoint example
@app.get("/health")
async def health():
    return {
        "status": "healthy" if await limiter.is_available() else "degraded",
    }

# Pre-flight check before operations
if not await limiter.is_available():
    logger.warning("Rate limiter unavailable, using fallback")
```

## Observability

For monitoring rate limiter health and setting up alerts, see the [Monitoring Guide](../monitoring.md).

## Next Steps

- [Operations Guide](../operations/index.md) - Troubleshooting and operational procedures
- [Deployment](../infra/deployment.md) - Infrastructure setup
- [API Reference](../api/limiter.md) - Complete API documentation
