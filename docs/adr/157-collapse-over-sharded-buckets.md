# ADR-157: A collapse takes a bucket back to one shard, under a generation that clients follow

Status: Accepted

An aggregator from before #745 doubled shard counts on light traffic, up to 2048 shards (#747). Each
shard holds its share of the capacity, so a bucket with that many shards rejects almost every
request. Nothing lowered a count. To repair a bucket by hand, every client had to stop, because a
running client created the deleted shards again at the count it had cached.

So each bucket has a generation, which is a time in milliseconds. Shard 0 gets a new one when the
bucket is created and when it is collapsed, and a shard created beside it carries the same one. An
item without one is generation 0, the oldest. Two rules make it safe to lower a count:

- **Clients follow shard 0.** Shard 0 holds the count and the generation of the bucket. A client
  that sees a newer generation on it takes its count, even a lower one. A client that knows shard
  0's generation admits nothing on a shard of another generation. With shard 0 gone, a request that
  creates it again can take both from the highest shard left.
- **The guard.** When the client or the aggregator creates another shard that is missing, the same
  transaction checks shard 0. Shard 0 must have the generation the writer knows and a count above
  the number of the new shard. So a writer with the old count cannot bring back a deleted shard.

`Repository.collapse_shards` lowers a bucket to one shard in three steps:

1. **Close.** Shard 0, and then the other shards, get a fence. It is a raise marker
   ([ADR-156](156-dripping-shard-raises.md)) that never lapses. A closed shard admits no enforced
   request, so the flip can read once what its dripping limits hold. On an item from before v0.18, a
   lease's refund or debit can still land after that read (#896). A limit change still passes the
   fence. On shard 0 the refunds and debits of open leases pass it too.
2. **Flip.** One write gives shard 0 a count of one and a new generation, adds to its dripping
   limits what the closed shards held or owed, and reopens it. Quotas are reset, as an operator
   reset does ([ADR-149](149-reset-and-top-up.md)).
3. **Drain.** The closed shards are deleted.

What the flip has added does not move again. So a collapse that stops part-way can be run again
without losing that balance or adding it twice (#859, #874). A lease that was open on a closed shard
settles on shard 0, apart from the cases in section 9.4 of the
[collapse plan](https://github.com/zeroae/zae-limiter/blob/main/docs/plans/2026-12-14-collapse-over-sharded-buckets-plan.md).
The count cannot be raised until the closed shards are deleted.

A write planned on one bucket must not land on another bucket that took over its key. So most writes
of an acquire and its lease also check the generation they were planned in (#858), and so does a
shard count written to a shard other than shard 0 (#876). A refund that finds another generation is
dropped. The exception is a dripping limit's refund on shard 0 after a collapse of its own bucket. A
positive adjustment is a debt that must be kept ([ADR-155](155-fill-instant-writers.md)), so it
lands on whichever bucket holds the key. A quota plan does not raise shard 0's count (#877), and it
reads all shards consistently before it grants new allowance (#878).

A collapse needs Lambdas of v0.19.0 or later, and raises the minimum client version
([ADR-141](141-reset-after-version-gate.md)).

## Considered Options

- **Delete all shards and create shard 0 full.** It grants up to one extra allowance of every limit.
- **Let a client take any count that differs from its own, or any lower one.** A shard that is not
  deleted yet, or that is behind on the count, would turn the client back.
- **Add up the quota balances too.** What each quota shard was granted
  ([ADR-145](145-sharded-quota-conserves-allowance.md)) is hard to add up exactly, and operators
  already accept a reset.
- **Delete each shard, then add its balance to shard 0.** A run that was killed in between (#859),
  or that lost the reply of a delete (#874), lost the balance.
- **Flip first, then move each balance as its shard is deleted.** Shard 0 refills at the whole rate
  and takes refunds and resets in between, so a balance that arrived later could be spent twice. Up
  to 1499 were admitted against 1000.
- **Fence and flip in one transaction, without closing shard 0.** Traffic keeps breaking its pins,
  and a bucket of more than 100 shards does not fit one transaction.
- **Close shard 0 with a marker that lapses.** A collapse that stopped would reopen shard 0 at the
  old count, beside closed shards.

## Consequences

- Between the close and the flip, requests get a 429, first on some shards and then on all. A
  collapse that stops there leaves the bucket like that, and refuses its resets and top-ups, until
  it is run again.
- A quota can admit up to one extra allowance in the period of the collapse.
- A client from before v0.19.0 that keeps running does not use the guard and can create a deleted
  shard again. The next collapse deletes such a stray shard, drops its balance and charges what it
  owes to shard 0.
- A bucket with so many limits that its flip does not fit one write is refused before the first
  write.
- No index lists over-sharded buckets, so `Repository.list_over_sharded_buckets` scans the table.
