# ADR-157: Collapse an over-sharded bucket under a bucket generation

**Status:** Proposed
**Date:** 2026-12-14
**Issue:** Refs [#747](https://github.com/zeroae/zae-limiter/issues/747)
**Amends:** [ADR-156](156-dripping-shard-raises.md) (a raise requires shard 0 to still store the count it raises from, pinned on the generation)
**Related:** [ADR-133](133-client-shard-creation.md), [ADR-145](145-sharded-quota-conserves-allowance.md), [ADR-149](149-reset-and-top-up.md), [ADR-150](150-move-entity-to-new-parent.md), [ADR-153](153-admission-contract-for-dripping-limits.md), [ADR-155](155-fill-instant-writers.md)
**Design:** [Collapse plan](../plans/2026-12-14-collapse-over-sharded-buckets-plan.md)

## Context

A pre-#745 aggregator doubled an entity's `shard_count` on light traffic until it reached 2048.
Each shard holds `capacity // shard_count`, so almost every request is larger than any shard's
share and the entity is blocked. Every writer is monotonic (`shard_count < :new`, the client's
`_learn_shard_count`), so nothing lowers the count. The manual runbook (stop every client,
delete every bucket item, restart) needs downtime, and a client left running recreates the
deleted shards at the count it cached (20 shards at 2048 in the moto check).

A repair therefore has two parts: moving the balance off the shards being removed, and getting
every running process to forget the high count. The second cannot be done from the table: a
cached count has no expiry (invariant 9), and a deleted item leaves nothing for a client to
compare against.

## Decision

A bucket carries a generation, an epoch-millisecond stamp that only goes up, written on shard
0 when the bucket is created or collapsed and copied onto every shard created beside it. A
client replaces its cached shard count, and forgets the rejection and fill-instant images of
that bucket, only when it reads a newer generation, and ignores the count of an older one; at
an equal generation the count stays monotonic as before. A shard N>0 is created, by a client or an aggregator clone, only in a transaction that
checks shard 0 still holds a count above N at the generation the creator knows; otherwise the
client re-reads shard 0, takes its count and generation, and re-plans. A shard 0 created beside
existing shards inherits their generation.

An admission or refund on a warm shard checks its generation in the same conditional
write that moves the balance. If a sibling disagrees, the client refreshes shard zero.
A persistent disagreement results in contention. An old item without `sgen` has generation zero.

A write to a sibling cannot check the root in the same `UpdateItem`. Before publishing the
lower width, a collapse must therefore close or delete all retired slots. Python closes them
with the reserved marker `rx = 9223372036854775807`. Rust deletes them in the flip transaction
at ordinary widths and uses the same marker for oversized buckets. The first transaction
checks empty slots and, when several transactions are required, closes shard zero to new
creates. The final transaction opens shard zero at width one. It records the previous
generation in `collapsed_from` so an outstanding rate refund can follow a known collapse.
Quotas reset as in ADR-149.

Each drain transaction transfers the signed balances of its source images to shard zero
and deletes those same images. Retrying after a lost reply cannot transfer them twice.
For legacy widths above 32, `drain_count` and `drain_at` preserve the width and flip instant
until the drain completes. Both implementations can resume this protocol.

## Consequences

**Positive:**
- A running client recovers on its own: the first write it makes after the flip shows it the
  newer generation, and its create of a drained shard is refused.
- Dripping limits conserve their total balance exactly, outstanding debt included, and a
  lease's refund of a debit made before the collapse still lands.
- A collapse that stops grants nothing by itself: the balances it has not folded are only
  withheld, and a re-run folds them without the refill shard 0 has earned since.
- The generation is also what a later fix for swept shards coming back empty (#848) needs to
  tell "my count is from an older bucket" from "siblings exist".

**Negative:**
- Collapse takes extra reads and transactional writes. Closed slots can return contention
  during preparation. Their markers never expire, so an interrupted operation must be resumed
  by calling `collapse_shards` again.
- A previous release or a manual change that lowers only the root count leaves cached writes
  to siblings unchecked. Every writer that performs a collapse must use the new protocol.
- A quota loses its held balance and starts a new period at one shard: up to one extra
  allowance in the period of the collapse, audited (ADR-149). The balance on a drained quota
  shard is not folded.
- A shard N>0 create costs 2 more WCU, once per shard, and counts one more item toward a
  transaction's 100-item limit.
- A process running a build without the guarded create can still recreate drained shards at
  its old count; the version gate refuses new ones, and the runbook says to restart old ones.
- Invariant 9 changes: a cached count is monotonic only within one generation.
- Discovery of over-sharded buckets is a table scan and lives in the CLI only, an exception to
  the API/CLI parity rule.

## Alternatives Considered

### Delete every shard and recreate shard 0 full
Rejected because it grants up to one extra allowance of every limit, restarts every quota's
period, and needs ADR-156's empty-create rule changed so that clients recreate shard 0 full.

### A random token that replaces the cached count whenever it differs
Rejected because a shard not yet deleted still carries the old token, so a client reading it
after shard 0 would flip back to the high count.

### Let a client accept any lower count it reads
Rejected because a shard N>0 can lag its siblings by propagation (#439), and adopting its lower
count narrows the draw range and stamps new shards with it.

### Fold quota balances exactly onto shard 0
Rejected for this release because the grant bookkeeping (`gc`, coverage, windows, top-ups) is
the most intricate in the library, and the reset the operator already accepts in the runbook
is simpler to verify than a new set of moves.

### Fence only shard 0
A cached writer can still debit a sibling until it is deleted. Closing each sibling prevents
a second source of refill while keeping a warm admission at one conditional write.

### Make shard 0's `shard_count` writable only through a fenced operator write
Rejected because it does not reach running clients, which never read shard 0 to learn the count.
