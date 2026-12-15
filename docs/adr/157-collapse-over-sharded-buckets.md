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
existing shards inherits their generation. `Repository.collapse_shards` lowers a bucket to one
shard: it flips shard 0 to count 1 at a newer generation with its dripping balances
re-expressed and every quota reset as an operator reset (ADR-149), deletes each other shard
unless it already carries the new generation, and adds each deleted image's dripping balances,
evaluated at the instant that shard was orphaned, to shard 0 as exact returns (ADR-155). A
debt a deleted shard still owes is debited from shard 0.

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
- From the flip until a shard is deleted, a client that has not read shard 0 yet can spend that
  shard's refill while shard 0 earns at the full rate: up to the limit's refill over that time
  beyond ADR-153's bound. 2048 shards took
  about 5.5 s on AWS (at most 9% of a minute's refill, once); a stopped drain leaves it open until the re-run.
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

### Fence shard 0 with the raise marker during the flip
Rejected because the flip reads only shard 0 and the generation check already blocks creates once it lands, so the marker would only add contended 429s.

### Make shard 0's `shard_count` writable only through a fenced operator write
Rejected because it does not reach running clients, which never read shard 0 to learn the count.
