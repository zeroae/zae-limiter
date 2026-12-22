# Rate Limit Operations

This guide covers troubleshooting rate limit enforcement issues and procedures for adjusting limits at runtime.

## Decision Tree

```mermaid
flowchart TD
    START([Rate Limit Issue]) --> Q1{What's happening?}

    Q1 -->|Unexpected RateLimitExceeded| A1[Check bucket state]
    Q1 -->|Limits not enforcing| A2[Check entity exists]
    Q1 -->|Cascade not working| A3[Check parent entity]
    Q1 -->|Need to adjust limits| A4[Runtime adjustment]

    A1 --> CHECK1[Query bucket in DynamoDB]
    A2 --> CHECK2[Query entity metadata]
    A3 --> CHECK3[Verify parent_id and entity cascade setting]

    CHECK1 --> FIX1{Bucket state?}
    FIX1 -->|Depleted| WAIT[Wait for refill or reset]
    FIX1 -->|Has capacity| CONFIG[Check limit configuration]

    CHECK2 --> FIX2{Entity exists?}
    FIX2 -->|No| CREATE[Create entity first]
    FIX2 -->|Yes| LIMITS[Check stored limits config]

    click A1 "#unexpected-ratelimitexceeded" "Diagnose unexpected limits"
    click A2 "#limits-not-enforcing" "Check entity setup"
    click A3 "#cascade-not-working" "Check parent setup"
    click A4 "#adjust-limits-at-runtime" "Adjust limits"
    click WAIT "#reset-bucket-state" "Reset bucket"
    click CHECK1 "#debug-bucket-state" "Query bucket state"
```

## Troubleshooting

### Symptoms

- Requests succeed when they should be rate limited
- `RateLimitExceeded` raised unexpectedly
- Cascade to parent entity not working
- Bucket state appears incorrect

### Diagnostic Steps

**Check entity and bucket state:**

```bash
# Query entity metadata
aws dynamodb get-item --table-name <name> \
  --key '{"PK": {"S": "ENTITY#<entity_id>"}, "SK": {"S": "#META"}}'

# Query bucket state for a specific resource (shard 0)
# v0.9.0+ bucket key format: PK={ns}/BUCKET#{entity}#{resource}#{shard}, SK=#STATE
aws dynamodb get-item --table-name <name> \
  --key '{"PK": {"S": "{ns}/BUCKET#<entity_id>#<resource>#0"}, "SK": {"S": "#STATE"}}'
```

**Verify stored limits:**

```bash
aws dynamodb query --table-name <name> \
  --key-condition-expression "PK = :pk AND begins_with(SK, :sk)" \
  --expression-attribute-values '{":pk": {"S": "ENTITY#<entity_id>"}, ":sk": {"S": "#LIMIT#"}}'
```

### Unexpected RateLimitExceeded

**Possible causes:**

| Cause | Diagnosis | Solution |
|-------|-----------|----------|
| Bucket depleted | Check bucket `tokens` value | Wait for refill or increase limit |
| Limit too restrictive | Compare limit capacity vs usage | Increase capacity |
| Cascade triggered | Check `violations` array | Increase parent limit |
| Clock skew | Compare server time with bucket `last_update` | Sync NTP |
| Over-sharded entity | `shard_count` above 32 on the bucket item | See [Over-sharded entities](#over-sharded-entities) |

**Check bucket state:**

```bash
# v0.9.0+ bucket key format
aws dynamodb get-item --table-name <name> \
  --key '{"PK": {"S": "{ns}/BUCKET#<entity_id>#<resource>#0"}, "SK": {"S": "#STATE"}}' \
  --projection-expression "b_<limit_name>_tk, rf, b_<limit_name>_cp, shard_count"
```

**Interpret the response:**

- `tokens`: Current token count (in millitokens, divide by 1000)
- `last_update`: Unix timestamp of last access
- `capacity`: Maximum bucket capacity (in millitokens)

### Over-sharded entities

Before [#745](https://github.com/zeroae/zae-limiter/pull/745), the aggregator's proactive
sharding could double an entity's `shard_count` on light traffic, with no upper bound: one
entity went from 1 to 2048 shards over 11 aggregator invocations. Each shard holds
`capacity // shard_count`, so at 2048 shards almost every request is larger than one shard's
share.

**Symptom:** `RateLimitExceeded` while the entity is far below its configured limit. In one
measurement, 1 request in 200 was admitted.

**How to spot it:**

- The bucket item's `shard_count` is above 32 (`MAX_SHARD_COUNT`). Use the
  `get-item` command above; `shard_count` is in the projection.
- Or the GSI3 discovery in [Debug Bucket State](#debug-bucket-state) returns more than 32
  bucket items for one entity and resource.

**Upgrading does not repair it.** A current version never doubles past 32 and never
propagates a count above 32, but a `shard_count` that is already there stays until you
collapse it. Collapsing needs a stack whose Lambdas are 0.19.0 or later (`zae-limiter upgrade`);
it raises the stack's minimum client version to 0.19.0.

#### Find every over-sharded bucket

```bash
zae-limiter entity list-over-sharded --name <name>
```

Each line is `ENTITY_ID  RESOURCE  SHARD_COUNT`, largest first. The command scans the whole
table (every item is read and billed, about 0.5 RCU per 4 KB) filtered to the namespace, so
run it once and work from its output; add `-N <namespace>` for a namespace other than
`default`, and `--threshold N` to list buckets above a smaller count. A bucket whose collapse
stopped part-way is listed too, whatever its count, with the count it had before the collapse.

#### Repair

```bash
# One entity and resource
zae-limiter entity collapse-shards user-123 --resource gpt-4 --name <name> --yes

# Every bucket stored above 32 shards in the namespace
zae-limiter entity collapse-shards --all --name <name> --yes
```

The collapse works on a live system; **no client has to be stopped** (see
[ADR-157](../adr/157-collapse-over-sharded-buckets.md)). It runs in three steps:

1. **Close.** Shard 0 and then every shard below its stored count are closed with a marker,
   64 shards per transaction, so no request moves a balance while they are read.
2. **Flip.** One write stamps shard 0 with `shard_count = 1` under a new *bucket generation*
   and reopens it, holding, beside its own balance, what each closed shard of its generation
   held or owed.
3. **Drain.** The closed shards are deleted, up to 16 per transaction.

**From the first write until the flip the bucket is closing:** a request on shard 0, or on a
shard the close has reached, gets a short "contended" 429 (`retry_after_seconds` of 0.1), a
shard not yet closed still serves, and from the last shard closed until the flip every
request gets the 429. That is six round trips for a bucket of up to 65 shards, well under a
second, and 77 for 2048 (one transaction per 64 shards and two reads per 100), a few seconds.
The bucket was admitting almost nothing before, which is why it is being collapsed.

After the flip, running clients adopt the single shard on their next request, because the
generation is newer than the one they cached; a request drawn to a closed shard is served by
shard 0, a lease still open on one settles on shard 0, and a client still holding the old
count can no longer recreate a shard at it.

Before it writes anything, the collapse checks that the bucket's limits fit the flip. A
bucket carrying more limits than one write can pin is refused with "the bucket carries more
limits than one collapse write can pin", unchanged.

| Limit shape | What the collapse does |
|-------------|------------------------|
| Dripping (`rpm`, `tpm`, …) | Total balance kept, to within a thousandth of a token per shard: shard 0 ends up holding the sum of every shard's balance, less what any shard owed |
| Calendar quota | Reset to a fresh period (as `entity reset`): **up to one allowance is granted again** for the current period |
| Session quota | Its window ends; the next request opens a fresh one at its full share |
| `wcu` | Starts full |

Consumption counters (usage snapshots), `disabled` / bypass / soft stamps, owner stamps,
entity metadata, stored limits and operation records are not touched.

It is safe to repeat. If a collapse stops part-way (a crash, a timeout, a lost reply, a shard
held by a live shard raise), run the command again to finish it; the command exits 1 and says
so when shards remain. Apart from the cases listed below, a stopped collapse does not let the
entity exceed its limit and loses no balance. What it costs:

- **Stopped before the flip:** shard 0 and the shards already closed keep answering the
  contended 429, and `entity reset` and `entity top-up` on it fail with "a shard collapse of
  this bucket has not finished". A limit change still reaches every shard. The marker does not
  time out, so **run the command again promptly**.
- **Stopped after the flip:** the bucket works at its full limit; only the closed shard items
  are left to delete. Raising the bucket's shard count is refused until they are.

Smaller cases. These under-admit: a refund for a closed shard that arrives before the flip
is capped at shard 0's own share; a shard an old process recreates after the collapse, or one
left from an earlier bucket generation, is deleted with its balance dropped (what it owes is
charged to shard 0); a refund for a lease on such a shard is dropped once the collapse
has closed it, and a soft limit's debit for a request it admitted is not recorded; and a
refund overtaken, within one of its round trips, by its collapse finishing, a raise and a
second collapse closing the bucket is dropped (#907). These can also over-admit, by a
bounded amount:

- A lease opened on a bucket item still stored in the pre-v0.18 form does not follow its
  shard to shard 0. What it returns after the collapse read its shard is lost, and so is
  what it adds: a positive `adjust()` lost this way is spent again (#896).
- A limit change that lands on a closed shard in the moment between the collapse's last read
  of it and the flip is counted under the old parameters, never above the new capacity.
- If shard 0 itself was deleted or expired while a collapse was stopped, the re-run deletes
  the closed shards with what they held or owed, and the next request creates a full bucket.
- A shard left from an earlier bucket generation at a slot at or above the stored count is
  not closed with the rest. A client still using it keeps doing so, as it did before the
  collapse, until the drain deletes it.
- A limit change that reaches a closed shard still stored in the pre-v0.18 form applies the
  new refill rate back to that shard's last refill, as it does on any such item (#905).
- A positive `adjust()` on a lease whose shard was left from an earlier bucket generation,
  made after the collapse has deleted that shard, is not charged (#906).
- A positive `adjust()` on a lease that was open across two collapses of its bucket, made
  after the second has deleted the shard at its key, is not charged (#915).

A bucket that is already one shard, or has no bucket, is left alone. Each collapse writes a
`bucket_shards_collapsed` audit event, and the Python API is
`Repository.collapse_shards(entity_id, resource)`.

**Cost.** A collapse from `S` shards is `4S + 4 + 2 × ceil((S − 1) / 16)` write units (14 at
2 shards, 136 at 32; each batch of 64 after the first adds two, about 8,500 at 2048) and
about `3S` strongly consistent read units (plus two index queries), once; discovery with
`list-over-sharded` adds the one table scan.


**Client clock skew can still double up to 32.** The aggregator projects a bucket's stored
`wcu` balance from its `rf` timestamp to the aggregator's own clock before deciding to double.
`rf` is stamped from the client's clock, so when a client runs about 2 seconds ahead, the
projection adds no refill, a stale low balance still reads as a hot partition, and the
aggregator can double the entity again on following invocations. The walk is bounded: it stops
at `MAX_SHARD_COUNT` (32) and never goes past it. Keep client and Lambda clocks in sync (NTP;
Lambda's clock is already synced) to avoid it.

### Limits Not Enforcing

**Common causes:**

| Cause | Solution |
|-------|----------|
| **Entity not created** | Create entity before rate limiting: `await limiter.create_entity(...)` |
| **No stored limits configured** | Set limits via `set_system_defaults()`, `set_resource_defaults()`, or `set_limits()` |
| **Stale bucket state** | Bucket refills over time; tokens may have refilled |
| **Limit configuration mismatch** | Verify limit `capacity` and `refill_rate` match expectations |

**Verify entity exists:**

```bash
aws dynamodb get-item --table-name <name> \
  --key '{"PK": {"S": "ENTITY#<entity_id>"}, "SK": {"S": "#META"}}'
```

### Resource or Entity Disabled

`acquire()` raises `ResourceDisabled` instead of `RateLimitExceeded` when the resource or
entity has been explicitly turned off (ADR-125). Unlike a throttling error, retrying will
never succeed until the disable is cleared — treat it as a 403, not a 429.

**Check the resolved state:**

```python
repo = await Repository.open()
disabled, level = await repo.resolve_disabled("<entity_id>", "<resource>")
print(f"disabled={disabled} (decided at {level} level)")
```

`level` is `"entity"`, `"entity_default"`, `"resource"`, or `None` when nothing along the walk
sets `disabled` explicitly (so it resolves to enabled).

**Re-enable:**

```bash
# Clear the resource-level disable (reverts to inherit — currently always enabled,
# since there is no system-level disable)
zae-limiter resource clear-disabled <resource>

# Or carve out a single entity while the resource stays disabled for everyone else
zae-limiter entity enable <entity_id> --resource <resource>
```

Because disabling stamps every existing bucket, an `enable`/`clear-disabled` call also
re-stamps eagerly before returning, so the fix takes effect on the next request, not after a
TTL or cache delay. It does not necessarily touch *every* bucket: `resource enable`/
`clear-disabled` skip any bucket whose entity has its own disagreeing override (that carve-out
is left alone, by design), and the unscoped `entity clear-disabled` (no `--resource`) restamps
every bucket the entity has to its own freshly re-resolved value rather than to a single
directive. See [CLI: Disabling Resources and Entities](../cli.md#disabling-resources-and-entities)
and [ADR-125](../adr/125-resource-disable.md).

### Cascade Not Working

If cascade to parent is not enforced:

**Step 1: Verify parent entity exists:**

```bash
aws dynamodb get-item --table-name <name> \
  --key '{"PK": {"S": "ENTITY#<parent_id>"}, "SK": {"S": "#META"}}'
```

**Step 2: Verify child has `parent_id` set:**

```bash
aws dynamodb get-item --table-name <name> \
  --key '{"PK": {"S": "ENTITY#<child_id>"}, "SK": {"S": "#META"}}'
# Check the "parent_id" attribute in response
```

**Step 3: Check whether a cascade policy decides it for this resource.** Cascade is decided
per resource ([ADR-146](../adr/146-per-resource-cascade-policy.md)): a policy on the entity's
config for the resource, then on its entity-wide (`_default_`) config, then on the resource
wins over the entity's own flag. `get-limits` / `get-defaults` print a `Cascade:` line for a
level that sets one:

```bash
zae-limiter entity get-limits <child_id> --resource <resource>
zae-limiter entity get-limits <child_id> --resource _default_
zae-limiter resource get-defaults <resource>
# "Cascade: off (explicit)" on any of these turns cascade off for this resource
```

**Step 4: With no policy anywhere, the entity's own flag applies:**

```bash
# Check the entity's cascade setting in its metadata
aws dynamodb get-item --table-name <name> \
  --key '{"PK": {"S": "ENTITY#<child_id>"}, "SK": {"S": "#META"}}'
# Check the "cascade" attribute in response — should be true
```

To turn cascade on without recreating the entity, set a policy — for one resource, or for
every resource of the entity — which restamps its existing buckets immediately:

```bash
zae-limiter entity set-cascade <child_id> on --resource <resource>
zae-limiter entity set-cascade <child_id> on
```

If the stack was deployed before 0.16.0, run `zae-limiter upgrade` first; on such a stack the
only option is to recreate the entity with `create_entity(..., cascade=True)`.

### Verification

Test that rate limiting is working correctly:

```python
from zae_limiter import Repository, RateLimiter, Limit, RateLimitExceeded

repo = await Repository.open()
limiter = RateLimiter(repository=repo)

# Consume all capacity
for i in range(100):
    try:
        async with limiter.acquire(
            entity_id="test-entity",
            resource="test",
            limits=[Limit.per_minute("rpm", 100)],
            consume={"rpm": 1},
        ):
            pass
    except RateLimitExceeded as e:
        print(f"Rate limited after {i} requests, retry_after={e.retry_after_seconds}s")
        break
```

## Procedures

### Adjust Limits at Runtime

#### Programmatic Adjustment

Update stored limits for an entity without redeployment:

```python
from zae_limiter import Repository, RateLimiter, Limit

repo = await Repository.open()
limiter = RateLimiter(repository=repo)

# Update limits for an entity
await limiter.set_limits(
    entity_id="api-key-123",
    resource="gpt-4",  # Resource these limits apply to
    limits=[
        Limit.per_minute("rpm", 1000),  # Requests per minute
        Limit.per_minute("tpm", 100_000),  # Tokens per minute
    ],
)

print("Limits updated successfully")
```

#### Direct DynamoDB Update

!!! warning "Advanced"
    Direct DynamoDB updates bypass validation. Use programmatic API when possible.

```bash
# Update a stored limit
aws dynamodb put-item --table-name <name> \
  --item '{
    "PK": {"S": "ENTITY#<entity_id>"},
    "SK": {"S": "#LIMIT#<resource>#<limit_name>"},
    "capacity": {"N": "1000000"},
    "refill_amount": {"N": "1000000"},
    "refill_period": {"N": "60"}
  }'
```

### Reset Bucket State

Give an entity its full allowance back on one resource, on every shard, now:

```bash
zae-limiter entity reset <entity_id> --resource <resource>
# or one limit only
zae-limiter entity reset <entity_id> -r <resource> --limit <limit>
```

```python
await repo.reset_bucket("user-123", "gpt-4")
```

The reset is written in place: the consumption counter, the `disabled` flag, the shard count and
the quota grant record survive, and a quota starts a new period (a session quota's window ends,
so the next request opens a fresh one). Every shard takes one slow pass on its next acquire. It
is audited as `bucket_reset`. See [ADR-149](../adr/149-reset-and-top-up.md).

!!! warning "Do not delete bucket items"
    Deleting a bucket item loses its consumption counter (usage snapshots go wrong), its
    `disabled` stamp and, for a quota, its grant record, and a sharded quota whose shards are
    not all deleted together can over-admit. Use `entity reset`.

### Grant More Allowance

A purchase, a goodwill credit, or the difference after a plan upgrade:

```bash
zae-limiter entity top-up <entity_id> -r <resource> --add <limit>:<tokens>
```

A quota gains exactly that many tokens for the current period (stored as `b_{limit}_tu`); a
dripping limit gains at most the room below its ceiling. Needs Lambdas at 0.17.0 or later for a
quota. Audited as `bucket_topped_up`.

### Debug Bucket State

Query all buckets for an entity using GSI3:

```bash
# Discover all bucket PKs via GSI3 (KEYS_ONLY)
aws dynamodb query --table-name <name> \
  --index-name GSI3 \
  --key-condition-expression "GSI3PK = :gsi3pk" \
  --expression-attribute-values '{":gsi3pk": {"S": "{ns}/ENTITY#<entity_id>"}}' \
  --output json
```

Then fetch individual bucket items using the PKs returned above.

**Interpret bucket values:**

All token values are stored as **millitokens** (multiply by 1000). Bucket attributes
use the `b_{limit_name}_{field}` naming convention:

| Field | Attribute | Description | Example |
|-------|-----------|-------------|---------|
| Tokens | `b_rpm_tk` | Current available tokens × 1000 | `50000` = 50 tokens |
| Capacity | `b_rpm_cp` | **Base** bucket size × 1000, before schedule scaling and shard division | `100000` = 100 tokens |
| Refill timestamp | `rf` | Last refill (epoch ms) | `1705312800000` |
| Shard count | `shard_count` | Number of shards for this bucket | `2` |
| Valid until | `vu` | Next instant the effective parameters change (epoch ms). Absent means nothing here is scheduled. `vu` at or before now is why a bucket is taking the slow path | `1705334400000` |
| Schedule | `sched` | Item-level schedule, compact encoding (leading digits are the encoding version) | `1h9-17w1-5s500` |
| Reset schedule | `rsched` | Item-level reset schedule, compact encoding | `1m0h0` |
| Timezone | `sched_tz` | IANA zone shared by every schedule on this item | `America/New_York` |
| Per-limit overrides | `b_rpm_sched`, `b_rpm_rsched` | That limit's own schedule, when it differs from the item default. A literal `-` means that limit has **no** schedule; a missing attribute means it inherits the item default | `1h0-6c2000` or `-` |
| Session window start | `b_session_ws` | A [session quota's](../guide/session-quotas.md) current window start (epoch ms). The window ends at `ws + rsa × 1000` | `1705312800000` |
| Session window applied | `b_session_wa` | The window start this shard's balance reflects. A `ws` later than `wa` means a new window has been opened and this shard has not yet restored its balance; an item written before the marker existed carries none, and `rf` is compared instead | `1705312800000` |
| Session window snapshot | `b_session_wtc` | The consumption counter as it stood when another shard's new window reached this one. While the window is pending (`ws` later than `wa`), the shard restores its share less whatever it consumed since, so nothing spent in between is forgiven | `4000` |
| Session window length | `b_session_rsa` | The session window's length in seconds, copied from config so readers need no config lookup | `18000` |
| Quota grant count | `b_rpd_gc` | Quotas only (calendar and session): the shard count this shard's current-period share was sized at ([ADR-145](../adr/145-sharded-quota-conserves-allowance.md)). The shard's ceiling is `cp // gc`, and its grant covers every shard `j` with `j % gc == this shard % gc`. An item written before the attribute existed carries none and reads as `gc = shard_count` — unless it holds more than one share at that count, in which case it is read at the smaller count whose share covers its balance (the grant that balance implies) | `2` |
| Quota top-up | `b_rpd_tu` | Quotas only: allowance an operator topped this shard up by this period (millitokens, [ADR-149](../adr/149-reset-and-top-up.md)). The shard's ceiling is `cp // gc + tu`; the next reset or window roll removes it | `5000000` |

The ceiling actually enforced is **not** `b_rpm_cp`. The schedule in force at the current
instant is applied to the base first, and the result is then divided by `shard_count` — or, for a
quota, by `b_{name}_gc`. An entity on a `scale: 0.5` window across 2 shards admits `cp × 0.5 / 2`
per shard. Compare observed rejections against that, not against the stored number.

### Bucket Expiry

Bucket items carry a DynamoDB TTL, and whether they do depends on where their limits came
from:

| Limits resolved from | TTL |
|----------------------|-----|
| Entity config, for that resource | None — the item persists |
| Entity config, entity-wide `_default_` | None — the item persists |
| Resource defaults | `recovery_horizon × multiplier` |
| System defaults | `recovery_horizon × multiplier` |
| A `limits=` override passed to `acquire()` | `recovery_horizon × multiplier` |

The multiplier is `bucket_ttl_refill_multiplier`, default 7; set it to 0 to disable expiry
everywhere.

Changing resource- or system-level defaults rewrites the live buckets they decide, as an
entity-level change does (#823): each bucket is read and written once, keeping its balance or
trimming it to the new share. A bucket whose entity has its own config for the limit is left
alone. The expiry still reaches a bucket that change missed: one created, from configuration a
process had cached before the change, while the change's discovery ran.

The recovery horizon is the longest a limit could need to come back:

- A limit that drips uses time-to-fill, `(capacity / refill_amount) × refill_period_seconds`,
  taken at its **slowest** across the base parameters and every schedule window. An entry that
  overrides `refill_amount` or `refill_period_seconds` to something slower therefore lengthens
  the TTL for the whole item.
- A quota uses its **reset period** — the cycle its reset cron repeats on, rounded up (31 days
  for a monthly pattern, 366 for an annual one).
- A [session quota](../guide/session-quotas.md) uses its `reset_after` exactly — 5 hours for a
  5-hour window, so 35 hours at the default multiplier. An expired item simply means the next
  request opens a fresh window, which is what an idle entity would get anyway.

Across limits sharing one item the largest horizon wins.

### Verification After Changes

After adjusting limits, verify:

```
# Check available capacity
available = await limiter.available(
    entity_id="<entity_id>",
    resource="<resource>",
    limits=[Limit.per_minute("<limit_name>", <capacity>)],
)

print(f"Available: {available}")
# Output: {'<limit_name>': <available_tokens>}
```

## DynamoDB Key Patterns

| Pattern | Key | Description |
|---------|-----|-------------|
| Entity metadata | `PK={ns}/ENTITY#<id>, SK=#META` | Entity configuration |
| Bucket state (v0.9.0+) | `PK={ns}/BUCKET#<id>#<resource>#<shard>, SK=#STATE` | Token bucket (per shard) |
| Entity config | `PK={ns}/ENTITY#<id>, SK=#CONFIG#<resource>` | Stored limit config |
| Resource config | `PK={ns}/RESOURCE#<resource>, SK=#CONFIG` | Resource default limits |
| System config | `PK={ns}/SYSTEM#, SK=#CONFIG` | System default limits |

## Related

- [Recovery & Rollback](recovery.md) - Reset corrupted buckets
- [Performance Tuning](../performance.md) - Capacity planning for rate limits
- [Hierarchical Limits](../guide/hierarchical.md) - Cascade configuration
