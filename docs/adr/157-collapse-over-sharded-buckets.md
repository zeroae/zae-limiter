# ADR-157: Collapse an over-sharded bucket under a bucket generation

**Status:** Proposed
**Date:** 2026-12-14
**Issue:** Refs [#747](https://github.com/zeroae/zae-limiter/issues/747), [#858](https://github.com/zeroae/zae-limiter/issues/858), [#859](https://github.com/zeroae/zae-limiter/issues/859), [#874](https://github.com/zeroae/zae-limiter/issues/874)
**Amends:** [ADR-156](156-dripping-shard-raises.md) (a raise requires shard 0 to still store the count it raises from, pinned on the generation)
**Related:** [ADR-133](133-client-shard-creation.md), [ADR-145](145-sharded-quota-conserves-allowance.md), [ADR-149](149-reset-and-top-up.md), [ADR-153](153-admission-contract-for-dripping-limits.md), [ADR-155](155-fill-instant-writers.md)
**Design:** [Collapse plan](../plans/2026-12-14-collapse-over-sharded-buckets-plan.md), whose section 9 holds the mechanism and the full list of residuals

## Context

A pre-#745 aggregator doubled an entity's `shard_count` on light traffic until it reached 2048.
Each shard holds `capacity // shard_count`, so almost every request exceeds a shard's share and the
entity is blocked. No writer lowers the count, and the manual runbook (stop every client, delete
every bucket item, restart) needs downtime: a client left running recreates the deleted shards at
the count it cached. A repair must move the balance off the shards it removes and make every
running process forget the count.

## Decision

A bucket carries a generation, an epoch-millisecond stamp that only goes up, written on shard 0
when the bucket is created or collapsed and copied onto every shard created beside it. A client
replaces its cached shard count only when it reads a newer generation on shard 0; at an equal
generation the count stays monotonic. A shard N>0 must be created in a transaction that checks
shard 0 still holds a count above N at the generation the creator knows.

`Repository.collapse_shards` lowers a bucket to one shard in two kinds of transaction (#859). The
first closes every other shard with a fence, an ADR-156 raise marker that never lapses, and flips
shard 0 to count 1 at a newer generation: dripping balances re-expressed, every quota reset as an
operator reset (ADR-149), and what it replaced recorded on it. Each later transaction deletes up to
16 closed shards, pinned on the images read, and moves what their dripping limits held at the flip
onto shard 0. A debt moves whole. A balance moves less the refill shard 0 has been granted since
the flip: shard 0 refills at the whole bucket's rate, so a balance added later in full would count
that refill twice. A balance is deleted and moved in one transaction or not at all, so a collapse
stopped at any write, or whose reply is lost, is finished by a re-run from what shard 0 records.
Before its first write a collapse must check that every write it will send fits one DynamoDB
expression, and refuse the bucket otherwise.

The fence refuses every write that moves a balance on a shard N>0. A refund or a debit whose shard
a collapse closed or deleted is written to shard 0, and a request drawn to a closed shard is served
by shard 0 once the flip has landed. A bucket with more than 64 siblings, or whose first attempt
lost a race, is closed in batches: shard 0 takes the fence first, so no shard is created behind the
walk, and the flip follows the last batch; until then shard 0 and the closed shards answer the
contended 429. Writes that admit nothing pass the fence on shard 0. A raise or doubling is refused
while shard 0 is closed or still draining.

Each write an acquire or its lease makes to an existing bucket item must be conditioned on the
generation of the item it was planned against (#858). Only shard 0 says which generation a bucket
is in: a sibling carrying another one than the client knows is not written and teaches nothing, and
the client re-reads shard 0. A refund that finds another generation is dropped, except on shard 0
after a collapse of its own bucket. A quota plan leaves out a sibling of another generation. An
item with no `sgen` is generation 0.

## Consequences

**Positive:**
- A running client recovers on its own: its first write after the flip shows it the newer
  generation, and its create of a drained shard is refused.
- No shard admits beside shard 0's full rate, and a collapse that stops grants nothing.
- A collapse conserves dripping balances, debts included, but for that refill; a lease open on a
  closed shard settles on shard 0, and never on an item that replaced its bucket.

**Negative:**
- A balance moved after the flip is short by the refill since then (moments in a run that is not
  stopped), and is given up whole when a limit or schedule changed in between; a debt moved after
  shard 0 was spent from is charged in full. Both under-admit; the balance refills.
- A collapse in batches stopped before its flip leaves shard 0 and the closed shards answering the
  contended 429, and resets and top-ups refused, until it is run again.
- A quota is reset, not conserved: up to one extra allowance in the period of the collapse, audited
  (ADR-149). A drained quota shard's balance, and a quota's refund after it, are dropped.
- A refund sent to shard 0 before the flip or after a later raise is capped at its share, a
  pre-v0.18 lease does not follow its shard, and closed shards with no shard 0 are deleted
  unfolded.
- A collapse costs about four write units a shard, a shard N>0 create 2 more WCU, and a sibling of
  an unknown or another generation one consistent read of shard 0.
- A process without the guarded create can recreate drained shards (a re-run folds them); discovery
  is a CLI-only table scan; #880, #881 and #882 stay open.

## Alternatives Considered

### Delete every shard and recreate shard 0 full
Rejected because: it grants up to one extra allowance of every limit and restarts every quota.

### A token that replaces the cached count whenever it differs, or accepting any lower count
Rejected because: a shard not yet deleted, or one lagging its siblings, flips a client back.

### Fold quota balances exactly onto shard 0
Rejected because: ADR-145's grant bookkeeping is intricate, and operators already accept a reset.

### Delete each shard on its own, then add the deleted balances to shard 0
Rejected because: a run killed in between, or a lost delete reply (#874), lost the balance (#859).

### Move every balance in the flip's own transaction
Rejected because: pinned on every sibling's balance it keeps losing under traffic, or cannot fit.

### Record on shard 0 what an unsharded bucket would hold, to move a late balance exactly
Rejected because: every admission on shard 0 would have to maintain it, for a brief shortfall.

### Close shard 0 with a marker that lapses during a collapse in batches
Rejected because: a stopped collapse would reopen shard 0 at the old count beside closed shards.
