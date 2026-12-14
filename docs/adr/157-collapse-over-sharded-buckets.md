# ADR-157: Collapse an over-sharded bucket under a bucket generation

**Status:** Proposed
**Date:** 2026-12-14
**Issue:** Refs [#747](https://github.com/zeroae/zae-limiter/issues/747)
**Amends:** [ADR-156](156-dripping-shard-raises.md) (the raise marker also holds off shard creates while a collapse is in progress)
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
an equal generation the count stays monotonic as before. A shard N>0 is created only in a
transaction that checks shard 0 still holds a count above N at the generation the client
knows, otherwise the client re-reads shard 0 and re-plans. `Repository.collapse_shards` then
lowers a bucket to one shard: it stamps the raise marker on shard 0, flips shard 0 to count 1
at a newer generation with every dripping balance re-expressed, resets every quota as an
operator reset (ADR-149), deletes each other shard keeping the image it returns, and adds each
image's dripping balances to shard 0 as exact returns (ADR-155).

## Consequences

**Positive:**
- A running client recovers on its own: the first write it makes after the flip shows it the
  newer generation, and its create of a drained shard is refused.
- Dripping limits conserve their total balance exactly, so ADR-153's bound holds across a
  collapse, and a lease's refund of a debit made before it still lands.
- Every step fails toward under-admission, and a re-run finishes a collapse that stopped.
- The generation is also what a later fix for swept shards coming back empty (#848) needs to
  tell "my count is from an older bucket" from "siblings exist".

**Negative:**
- A quota loses its held balance and starts a new period at one shard: up to one extra
  allowance in the period of the collapse, audited (ADR-149). The balance on a drained quota
  shard is not folded.
- A shard N>0 create costs 2 more WCU, once per shard.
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

### Make shard 0's `shard_count` writable only through a fenced operator write
Rejected because it does not reach running clients, which never read shard 0 to learn the count.
