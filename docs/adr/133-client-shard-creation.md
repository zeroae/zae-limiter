# ADR-133: The client creates a missing bucket shard itself

Status: Accepted

DynamoDB limits how many writes one partition takes each second. A bucket that gets near that limit
is split into more shards, each with a partition key of its own. That protects the table from one
busy entity (GHSA-76rv-2r9v-c5m6), so it has to work in every deployment, and a stack can run
without the aggregator (`--no-aggregator`). So the client splits a busy bucket and creates the
missing shards itself. When the stack has an aggregator, it may do either one first.

When the fast path draws a shard that does not exist yet, the slow path creates that same shard. The
create costs several times an ordinary request, but it is paid once per shard, unless the shard is
deleted later. Each create requires that the item does not exist, so when two writers create one
shard, one of them wins. A request that loses is decided on the item that won.

Every shard carries a write budget, the reserved `wcu` limit. When it is spent and the shard's
writes arrive at a high rate, a request that its own limits would admit splits the bucket. When the
budget has refilled by the time of the request, or the rate is not high, the bucket is not split,
and the slow path handles the request on the same shard. On a bucket that still stores the budget as
a balance, as before v0.18, that pass also records the refilled budget, so that an idle shard does
not look busy. A bucket that stores the instant at which the budget is full again needs no such
write ([ADR-154](154-fill-instant-fast-path.md)).

A bucket that holds only quotas doubles its shard count, and each new shard is created afterwards,
by the aggregator or by the first request that draws it. A bucket with a limit that drips gets all
its new shards at once, in the write that splits it ([ADR-156](156-dripping-shard-raises.md)).

A shard stores each limit's full capacity and refill, and its share is worked out from the shard
count. `wcu` is not divided, because each partition has a budget of its own. What a new shard holds
at first is decided in [ADR-145](145-sharded-quota-conserves-allowance.md) for a quota, and in
ADR-156 for a limit that drips.

Neither the client nor the aggregator splits a bucket past 32 shards (`MAX_SHARD_COUNT`). A busy
bucket must not double its count forever, because each doubling halves what one shard may hold.

## Considered Options

- **New shards created by the aggregator alone.** We did this, and dropped it because without an
  aggregator, or with one that lagged, nobody created the missing shard, and its writes went back to
  the busy one (#439).
- **A new shard that starts with a full share, while the old shards keep their balances.** We did
  this, and dropped it because one doubling could let a bucket admit up to 1.5 times its limit.
- **A second random draw on the slow path.** It can land on a shard that exists, and then the
  missing one is still missing.

## Consequences

- When a limit drips and is enforced, a request for more than one shard's share of it is refused on
  every shard, even when the entity has that much left in total. The error reports the share, not
  the whole limit.
- A client made with `speculative_writes=False` never splits a bucket, because it does not spend
  `wcu`. Its requests go to shard 0 even after another client has split the bucket, so it reaches
  only that shard's share (#898).
