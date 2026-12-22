# ADR-157: Collapse an over-sharded bucket under a bucket generation

**Status:** Proposed
**Date:** 2026-12-14
**Issue:** Refs [#747](https://github.com/zeroae/zae-limiter/issues/747), [#858](https://github.com/zeroae/zae-limiter/issues/858)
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

Each write an acquire or its lease makes to an existing bucket item is conditioned on the
generation of the item it was planned against, as one more term of that same write (#858):
the fast path's writes, the slow path's commit and its consumption-only retry, a lease's
refund (rollback, release, negative adjustment, and a bypassed lease's counter credit), the
debit of a soft limit after admission, and the donor's debit of an ADR-145 quota move, pinned
on the generation the plan read the donor at. A first write to shard 0, planned against no
image, carries no such term, since shard 0 is the item that defines the generation; a first
write to a sibling carries the generation the client knows, and a client that knows none
reads shard 0 before it writes a sibling. A create that loses its race debits the item that
won on that item's generation. A refund that finds another
generation at its key is dropped: that item replaced
the bucket the debit was made on and never lent the tokens. The one generation change a rate
limit's refund follows is a collapse of its own bucket: the flip records the generation it
replaced on shard 0 (`collapsed_from`), and shard 0 still holds the debit. Only shard 0 says
which generation a bucket is in. A shard N>0 carrying any other generation than the one the
client knows is not written and teaches the client nothing: the client reads shard 0 again,
sends the request to that shard if the two now agree, or to shard 0 if the bucket is down to
one shard, and otherwise answers the contended 429. When that sibling was only a probe for
another shard, the answer the first shard gave stands. A sibling of another generation
neither covers a slot nor donates in an ADR-145 quota plan. The plan's read of the shards is
eventually consistent, so an image of another generation may be a live shard's, served late:
when the images and the generation the client knows do not all agree, the plan reads each
shard the index listed, and shard 0, again, strongly consistent, takes the generation from
that answer of shard 0 (unless the client learned another while the read was in flight: then
the answer is the one out of date), and leaves out only a sibling that still disagrees. The
generation a plan was made on is kept with the pass. Its commit is planned again, once, when
the client no longer knows that generation (another task learned a newer one), when shard 0
was read at another, or when the commit's own read of shard 0 moves it. Every bucket of the
commit is settled before that is decided, so one new plan serves an entity whose resources
were all replaced together. The one sibling a generation is learned from is the highest one
found when shard 0 does not exist (the check before shard 0 is created beside others): there
is no shard 0 to ask, and the shard about to be created must join the siblings' generation. An item with no `sgen`, written before v0.19.0, counts as
generation 0.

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
- What a client holds about one bucket never lands on the item that replaced it at the same
  key. Before the check, a lease rolled back after its entity was deleted and created again
  credited the new bucket: 1400 tokens spendable against 1000.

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
- The generation check costs no capacity on a warm request: it is a condition term. A client
  whose sibling disagrees with the generation it knows pays one strongly consistent read of
  shard 0 (1 RCU) before it retries or answers contended.
- A refund dropped by the check is an under-admission of what it would have returned. That
  includes a quota's refund after a collapse (the quota was reset) and any refund of a debit
  made on a shard the collapse deleted.
- A sibling orphaned by a collapse still carries the generation a client with the old count
  knows, so the check does not close the window in the first Negative above.
- A positive lease adjustment is debited from whatever bucket is at the key when it lands
  (under-admission only), also when the same adjustment's credit is dropped, and two buckets
  created at one key in the same millisecond share a generation and are not told apart.
- `collapsed_from` records one generation. A bucket collapsed twice inside one open lease no
  longer names the generation that lease was debited in, and its refund is dropped
  (under-admission of one refund).
- A process that has not yet learned a bucket's generation pays one strongly consistent read
  of shard 0 (1 RCU, once per process and bucket) before its first write to a sibling.
  A quota plan whose images and known generation do not all agree reads each shard the
  index listed, and shard 0, once more, strongly consistent (1 RCU per 4 KB of each, only
  then).
- A quota plan made from images that are all stale and all agree (every replica behind a
  delete and re-create) is caught only when it writes: a create by its shard-0 guard, a donor
  by its pin, a seed on a sibling by the commit's own read of shard 0 when the client knew
  another generation, a seed on shard 0 by the generation shard 0 itself was read at. A
  client that knows no generation and lists no shard 0 can still seed from such a plan: the
  exposure any eventually consistent sibling read already had. So can any plan whose index
  query did not list a donor at all.
- Three interleavings inside one process are left open. A plan's settled read answered after
  another task learned a newer generation is still planned from, and can grant a fresh share
  beside a live donor (#880). The commit's check compares each bucket's plan generation
  before it reads for the next bucket, so in a commit of several buckets a generation learned
  during that read is missed, with the same result (#881). And a refresh of shard 0 adopts
  its answer whatever the client learned meanwhile, and can lower the cached count within
  one generation (#882). Each needs a bucket replaced or collapsed during one round trip of
  a request that is planning a quota shard on it.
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
