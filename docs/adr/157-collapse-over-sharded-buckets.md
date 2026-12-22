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

A bucket carries a generation, an epoch-millisecond stamp that only goes up, written on shard 0 when
the bucket is created or collapsed and copied onto every shard created beside it. A client replaces
its cached shard count only on a newer generation, or on shard 0's own answer to a consistent read;
any other image of an equal generation only raises it. A shard N>0 must be created in a transaction
that checks shard 0 still holds a count above N at the generation the creator knows.

`Repository.collapse_shards` lowers a bucket to one shard in three steps (#859). It closes the
bucket: shard 0, then every shard below its count of its generation or an earlier one, takes a
fence, an ADR-156 raise marker that never lapses, until one strongly consistent read shows them all
closed. One write then flips shard 0 to count 1 at a newer generation and reopens it: its dripping
balances re-expressed with what each closed shard of its generation held or owed added in, every
quota reset as an operator reset (ADR-149), and the generation it replaced recorded. Later
transactions delete the closed shards. No balance the flip counted moves after it, so a collapse
stopped at any write, or whose reply is lost (#874), is finished by a re-run from what shard 0
records, and no write to shard 0 in between can count one twice. Before its first write a collapse
must check that the flip fits one DynamoDB expression, and refuse the bucket otherwise.

The fence refuses every request's write on a shard N>0, so the read the flip folds stays what the
shard holds, and a closed shard answers the contended 429. A refund or a debit whose shard a
collapse closed or deleted is written to shard 0, and a request drawn to a closed shard is served
by shard 0 once the flip has landed. A lease's writes that admit nothing pass the fence on shard 0;
a limit change passes it on every shard. A stray the flip did not count (recreated without the
guarded create, or of an earlier generation) is deleted with its balance dropped and what it owes
charged to shard 0 in the same transaction; a lease's debit for a closed one is charged to shard 0
and its refund dropped. A raise or doubling is refused while shard 0 is closed or still draining.

Each write an acquire or its lease makes to an existing bucket item, and each shard count written to
a sibling (#876), must be pinned on the generation it was planned in (#858). Only shard 0 says a
bucket's generation and count: a sibling of another generation is not written, teaches nothing and
joins no quota plan; a plan above shard 0's count is made again and never raises shard 0 (#877); a
fresh grant first reads every slot consistently (#878). A refund that finds another generation is
dropped, except on shard 0 after its own bucket's collapse. An item with no `sgen` is generation 0.

## Consequences

**Positive:**
- A running client recovers on its own: its first write after the flip shows it the newer
  generation, and its create of a drained shard is refused.
- No shard below the count admits beside shard 0's full rate, and a collapse conserves dripping
  balances and debts to a millitoken a shard, whatever is written to shard 0 before the drain.
- A collapse stopped after its flip leaves a working bucket and has lost nothing; a lease open on a
  closed shard settles on shard 0, and never on an item that replaced its bucket.

**Negative:**
- The bucket admits less and then nothing from the close until the flip: a round trip per 64
  shards, two per 100 and three more (77 at 2048 shards). A collapse stopped in that window leaves
  it answering the contended 429, and resets and top-ups refused, until it is run again.
- A quota is reset, not conserved: up to one extra allowance in the period of the collapse, audited
  (ADR-149). A drained quota shard's balance, and a quota's refund after it, are dropped.
- A refund sent to a closed shard 0 is capped at its share, not spread as after a raise; a lease
  on a pre-v0.18 item does not follow its shard (#896), a limit change landing between the walk's
  last read and the flip is not seen by it, and closed shards with no shard 0 are deleted.
- A collapse costs about four write units a shard, a shard N>0 create 2 more WCU, a sibling of an
  unknown or another generation one consistent read of shard 0, a fresh quota grant one per slot.
- A process without the guarded create can recreate drained shards, and a stray at or above the
  count stays open until the drain; discovery is a CLI-only table scan.

## Alternatives Considered

### Delete every shard and recreate shard 0 full
Rejected because: it grants up to one extra allowance of every limit and restarts every quota.

### A token that replaces the cached count whenever it differs, or accepting any lower count
Rejected because: a shard not yet deleted, or one lagging its siblings, flips a client back.

### Fold quota balances exactly onto shard 0
Rejected because: ADR-145's grant bookkeeping is intricate, and operators already accept a reset.

### Delete each shard on its own, then add the deleted balances to shard 0
Rejected because: a run killed in between, or a lost delete reply (#874), lost the balance (#859).

### Flip first, and move each closed shard's balance onto shard 0 when it is deleted
Rejected because: shard 0 refills at the whole rate and takes refunds, resets, top-ups and limit
changes in between, so a balance added later was spendable twice (up to 1499 against 1000).

### Fence and flip in one transaction pinned on every sibling's balance, never closing shard 0
Rejected because: under traffic it keeps losing, and past 99 siblings it cannot fit.

### Close shard 0 with a marker that lapses
Rejected because: a stopped collapse would reopen shard 0 at the old count beside closed shards.
