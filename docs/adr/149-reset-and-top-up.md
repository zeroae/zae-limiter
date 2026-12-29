# ADR-149: Reset and top-up change every shard in place, in one transaction

Status: Accepted

A purchase of more allowance, or a reset of a user's session, must take effect at once (#674).
Raising a quota's limit does not do that. It adds no tokens, so the quota keeps its old balance
until its next reset ([ADR-137](137-reset-replaces-drip.md)).

So an operator can reset one entity's balance on one resource, or add tokens to it, and either call
writes to every shard of the bucket in one transaction. Each write first brings its shard up to
date, as an acquire's slow path does, so that no refill and no pending reset is lost. When something
that the plan relies on has changed since the read, the whole transaction fails, and the call reads
and plans again, a few times at most. When there is no bucket yet, a reset writes no shard, and a
top-up of a quota creates shard 0.

The same transaction puts an audit event and one operation record. Only one transaction with a given
record id can commit, so after an unclear failure the record says whether the call took effect. A
caller can pass its own id as an idempotency key. The record is kept for three days.

A quota's top-up adds exactly the amount asked for, above the plan if need be. Each shard records
its part, which raises the shard's ceiling until the period ends (I7 of
[ADR-145](145-sharded-quota-conserves-allowance.md)). An older client or Lambda would cut the
balance back to the plan. So this top-up is behind a version gate: the Lambdas must be at v0.17.0 or
later, and the minimum client version is raised to it ([ADR-141](141-reset-after-version-gate.md)).
A dripping limit has no period that would end the extra tokens, so its top-up stops at its ceiling.

A reset of a session quota ends its window, and a later request opens a new one. A top-up of a
session quota with no open window opens one, so that the purchase starts the session. Here an
operator opens the window, not a request ([ADR-139](139-duration-reset-windows.md)).

The [design note](https://github.com/zeroae/zae-limiter/blob/main/docs/plans/2026-10-09-reset-and-top-up-design.md)
has the decisions D1 to D7 and the sections that code and tests cite. By its D3, a plan upgrade is a
new limit followed by a reset, not by a top-up, because a top-up would survive a downgrade until the
next reset.

## Considered Options

- **Delete the bucket items (#471).** The next request would create a full bucket. But the
  consumption counter, the `disabled` stamp, the shard count and the record of each shard's grant
  would be lost.
- **Write each shard on its own.** A reset that stopped part-way would leave quota grants that
  overlap, which over-admits.
- **Stop a quota's top-up at its ceiling too.** It could not express a purchase beyond the plan.
- **Sell the purchase as a higher limit.** It would last into later periods, until a second change
  took it back.

## Consequences

- Without an idempotency key, an error leaves the caller not knowing whether the call took effect,
  and a second call may apply it twice.
- The record belongs to one creation of the entity. If the entity is deleted and created again
  during a call, a retry with the same key may apply the call once more. A check of the entity
  inside the transaction would prevent that, but the owner check of
  [ADR-150](150-move-entity-to-new-parent.md) also pins the parent, so every move would cancel
  resets in flight.
- A top-up is split over the shards. A request can be rejected on one shard while another still
  holds purchased tokens.
- Another process can refuse a request for up to `rejection_cache_ttl` after the reset or top-up
  ([ADR-147](147-client-side-rejection-cache.md)).
- Only operators are meant to call these methods, and an acquire policy refuses their transaction
  because of the audit event in it. A principal that may acquire can still raise its buckets'
  balances with a direct write ([ADR-152](152-acquire-policies-grant-item-actions.md)).
- A bucket of more than 98 shards does not fit in one transaction, so both calls fail on it (#992).
- Both methods, and the audit event that they write, are required of every storage backend. They are
  not an optional capability ([ADR-109](109-backend-capability-matrix.md)).
