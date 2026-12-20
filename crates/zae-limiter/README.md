# zae-limiter

A distributed rate limiter for applications sharing a DynamoDB table with
the Python zae-limiter library. The unit of admission is an entity's request
for capacity on one or more resources. A request can spend several named
limits at once. A successful reservation is visible before the caller starts
work. The caller can then charge actual usage, including debt, or roll back.

## What belongs in the library

| Responsibility | Why it belongs here |
| --- | --- |
| Exact token buckets and quotas | A rate refills continuously up to a burst ceiling. A quota recovers only when its window resets. Neither can bank idle time. |
| Time-varying limits | Apply ordered cron rules to capacity and refill before dividing a limit among shards. |
| Sharding | Distribute writes, conserve balances as the count changes, and route each adjustment back to the shard that paid. |
| Atomic admission | A failed limit, resource or parent charge must leave every other balance unchanged. |
| Leases | Additional usage must be admitted immediately. Adjustments reconcile estimates and can leave debt. Returning tokens cannot exceed the ceiling or refund a later quota period. |
| Distributed coordination | Conditional speculative writes, contention handling and the existing key and number formats let independent clients enforce the same limits. |
| Policy and diagnostics | Namespace and entity isolation, stored defaults, parent charges, access flags and retry information affect application decisions. |

The operations around that contract can evolve separately. Python continues
to own table provisioning and migrations, configuration writes and fan-out,
audit and usage reporting, Lambda code, CLI commands,
Locust integration and load testing. Applications can use the Rust library
without installing those tools.

## Rust usage

Use the AWS SDK client for your region and an existing zae-limiter table.
`connect` resolves the namespace name through the registry. If you already
have the opaque ID from Python's `repository.namespace_id`, use
`RateLimiter::new(client, table, id)?`. Clone and reuse the limiter across
requests to share connections and speculative write predictions.

```rust,no_run
use aws_sdk_dynamodb::Client;
use zae_limiter::{Limit, RateLimiter, Request, Result};

async fn charge(client: Client, actual_tokens: i64) -> Result<()> {
    let limiter = RateLimiter::connect(client, "zae-limiter", "default").await?;
    let request = Request::new("chat", [("rpm", 1), ("tokens", 500), ("session", 1)])
        .with_limits([
            Limit::per_minute("rpm", 60),
            Limit::per_minute("tokens", 10_000),
            Limit::quota("session", 100, 18_000),
        ]);
    let mut lease = limiter.acquire("key-123", request).await?;
    // If the application fails, call lease.rollback().await instead.
    lease.adjust("chat", [("tokens".into(), actual_tokens - 500)].into())?;
    lease.commit().await
}
```

Omit `with_limits` for stored limits. Resolution selects the first nonempty
level in order of entity/resource, entity default, resource default, system
default. Use `acquire_many` for up to 16 distinct resources. A cascading
child also charges its immediate parent for matching limits. Stored disabled,
bypass and soft flags apply independently to each entity. Invalid or unknown
requested names fail closed.

`check` reads balances without reserving capacity. An `Error::Exceeded`
contains every checked status, including available tokens, the request size
and a retry delay in milliseconds. A delay of `None` means the request is
too large for the current share or has no forecast within the retry horizon. `Error::Contended` means a write
could not be decided within the retry budget. Backend errors propagate.
An ambiguous network failure may have committed a debit. Repeating the
application request can charge again.

## Blocking applications

`zae_limiter::blocking::RateLimiter` has the same operations without
`.await`. It drives the async engine on a shared Tokio runtime. Use the
async API from a Tokio task. A blocking call from inside a Tokio runtime
returns an error.

```rust,no_run
use aws_sdk_dynamodb::Client;
use zae_limiter::{blocking::RateLimiter, Limit, Request, Result, Schedule, ScheduleEntry};

fn charge(client: Client) -> Result<()> {
    let limiter = RateLimiter::connect(client, "zae-limiter", "default")?;
    let hours = Schedule::new("America/New_York", [
        ScheduleEntry::scale("* 9-16 * * 1-5", 500)?,
    ])?;
    let limit = Limit::per_minute("rpm", 100).with_schedule(hours)?;
    let request = Request::new("chat", [("rpm", 1)]).with_limits([limit]);
    limiter.acquire("key-123", request)?.commit()
}
```

## Schedules and shards

The first matching five-field cron entry wins. A scale of 500 per mille
halves capacity and refill. `ScheduleEntry::absolute` overrides any of the
capacity, refill amount or period. All entries on one item share a time zone.
Outside the configured windows the base parameters apply. Refill walks
each change since the stored fill instant was expressed. Changing a ceiling
can trim credit and preserves outstanding debt.

Each resource draws a shard and can retry other shards when short. The
requested limits for that resource must fit together on one shard.
`check` sums whole tokens on each shard, so its aggregate can exceed the
largest single request that fits. For example, two 32.5-token shares report
64 whole tokens. Rust's `available_milli` also reports the full 65,000
millitokens, rounding only after summing. Confirmed WCU pressure triggers automatic
doubling up to 32 shards. `raise_shards` also lets an operator double a
bucket explicitly. A split moves existing credit into the new slots. A
missing rate slot starts empty, and creating a covered quota slot transfers
its share from the donor. If a lease returns rate tokens after a split, the
original slot takes what fits and its descendants receive any remainder
up to their ceilings. The return and counter change commit together.
`collapse_shards` folds rate balances into one slot and **resets quotas**,
so use it only when a fresh allowance is intended. `collapse_details` also
returns the original count and the number of rows removed.

Older deployments could double past the 32-shard creation cap. For these
buckets, admission reads one selected slot and never recreates a missing
one. Collapse closes old slots before publishing a new generation on
shard zero. A conditional write to a cached slot cannot spend its refill
once the root takes over. Use an updated client for every collapse.
Changing only the root by hand bypasses this protection.

Closing a large bucket can take multiple transactions. During preparation
the reserved marker `rx = 9223372036854775807` blocks writes to closed
slots and creates beside the root. The marker has no timeout. **Repeat
`collapse_shards` after an interruption** to finish the operation. After
the flip, `drain_count` and `drain_at` track the pending legacy drain.
Each batch transfers credit or debt and deletes its sources atomically.
The root retains `collapsed_from` to identify the generation whose rate
refunds it can accept. No table or index migration is required.

## Accounting and compatibility

- The Rust API takes whole tokens. DynamoDB stores millitokens, timestamps
  in milliseconds, TTL in seconds, and undivided refill parameters.
  The client reads legacy balances and converts them to fill instants under
  a conditional update. Counter changes use atomic addition.
- `Limit::custom` accepts a burst capacity, refill amount and period in
  seconds. `Limit::quota` opens a duration window on first use.
  `Limit::calendar("daily", 100, "0 0 * * *", "America/New_York")?` resets
  on a calendar boundary. The Rust constructor accepts numeric five-field
  cron. Stored Python reset schedules use the same compact encoding.
- A warm single-resource request can issue one conditional UpdateItem
  without a preceding read. A cached image predicts which side of the
  fill instant applies. DynamoDB checks the actual balance, parameters,
  generation and access stamps. Multi-item requests use TransactWriteItems.
  Cache age uses a monotonic clock. Bucket time still controls schedule and
  policy deadlines. `Error::AdmissionContended` carries the attempted charges
  after the retry budget runs out. Python reports these as a contended 429.
- The lower-level `speculative_consume` operation attempts an existing,
  unsharded bucket and returns DynamoDB's new or rejected image. The caller
  must handle cascade routing and policy refresh. Use `acquire` for complete
  decisions across limits, resources and parents.
- `lease.consume` is another immediate admission. `adjust` and `release`
  are buffered until `commit`. `rollback` refunds the initial and additional
  admissions and discards buffered changes. An ordinary single-item rollback
  reuses the admission image for one conditional `UpdateItem`. A confirmed
  conflict or a more complex lease can require strong reads and a transaction.
  A lost write response never triggers a second unconditional refund.
  Dropping a Rust lease leaves
  the already written charges in place. Rust destructors cannot await a refund.
- This preview targets schema `0.11.0`, requires a version record and GSI3,
  and performs no migration. Keep readers current for fill instants.
  Ordinary rate admission checks the schema and minimum client version.
  Explicit duration quotas require Lambda readers from 0.15 onward.
  Collapse requires generation-aware readers from 0.19 or the same build.
  Stored shard counts must be powers of two from 1 to 32,768.
  Use the Python repository for administrative changes to limit definitions.
  The Rust client rejects mismatched stored parameters. DynamoDB expression
  and transaction size limits apply. A settlement involving more than
  100 actions fails without writing a partial refund.

## Testing the accounting and failure paths

Run `cargo test --locked --workspace` from the repository root. The unit
tests compare generated histories with independent rate and quota ledgers.
They exercise fractional balances, negative tokens, schedule boundaries,
speculative conditions and shard transfers. The SDK tests inject responses
after request serialization. They can exhaust retries, simulate timeouts
and inspect transaction tokens without AWS credentials.

The native CI job builds the wheel and runs `python -m pytest -o addopts='' crates/python/tests`
against DynamoDB Local. Set `ZAE_TEST_ENDPOINT` to its loopback HTTP URL
and use local test credentials. The suite creates and deletes disposable
tables. It also runs the two Rust client tests marked ignored in Cargo.
The generated client test checks balances after every operation, including
a refused multi-resource request or a rollback across a split. A loopback
proxy lets a second writer change rows just before a conditional write,
or discards a successful reply to simulate an ambiguous outcome.

The client test defaults to 20 histories with a fixed seed. Set
`PROPTEST_CASES` and `PROPTEST_RNG_SEED` to run more examples or replay a
particular generation sequence. Each shrink uses fresh bucket keys.
