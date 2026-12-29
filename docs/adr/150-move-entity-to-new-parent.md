# ADR-150: A move writes the new parent to every bucket of the entity

Status: Accepted

When a user changes organisation, their calls must count against the new one at once (#674). An
entity's parent used to be set once, when the entity was created. Every bucket of the entity carries
a copy, and the fast path charges the parent that the copy names, or the one that the process
remembers. It does not read the entity's own record.

So one operation, `set_parent`, changes the parent on the entity's record and then on every bucket
of the entity, with the fan-out of [ADR-146](146-per-resource-cascade-policy.md). A process that
remembers the old parent learns the new one from the first bucket that shows it. If it charged the
old parent on that request, it refunds it and charges the new one.

A late writer is the danger. A slow pass, or the aggregator creating a shard, can read the old
parent before the move and write it after. If the bucket then stays on the fast path, it charges the
old parent for good. Two rules prevent this, so that a late writer can lose its write but cannot
undo a move:

- A stamp of the parent on an existing bucket carries the entity's parent generation, which every
  move raises. It also carries a token that names this creation of the entity. A stamp with a lower
  generation than the stored one is refused, when both belong to the same creation.
- When a request, a top-up or the aggregator creates a bucket or a shard, the write carries an owner
  check. This is a `ConditionCheck` in the same transaction, and it fails when the entity's
  generation or its token is not the one that the writer read.

What was charged to the old parent stays there, and so do the later adjustments and refunds of a
lease that was open during the move. A move is refused unless the stack's Lambdas are at v0.17.0 or
later, and it raises the minimum client version ([ADR-141](141-reset-after-version-gate.md)),
because an older version stamps the parent with no generation.

The [design note](https://github.com/zeroae/zae-limiter/blob/main/docs/plans/2026-10-09-move-entity-design.md)
has the race and the decisions D1 to D7 that code and tests cite.

## Considered Options

- **Check a new bucket's parent after it is created.** We built this first, and dropped it before
  release. Until the check ran, other processes could charge the old parent, and the check needed
  its own handling for cancellation and failure.
- **Read the entity's record strongly consistently on every slow pass.** A pass can still read
  before the move and write after it.
- **Run the fan-out once more after a delay.** A slow pass can outlast any fixed delay.
- **Let the remembered parent expire.** Every process would read the record of every active entity
  again and again, for a value that each bucket already returns.
- **Delete the entity and create it under the new parent.** Its limits, balances and usage history
  would be lost.

## Consequences

- A move costs a write for each bucket of the entity that it reaches. Until the fan-out reaches a
  bucket, a request on it may still charge the old parent.
- Creating a bucket with the owner check takes a transaction. That costs more than a plain write,
  and it needs the permission `dynamodb:ConditionCheckItem`, which a custom IAM policy must grant.
- The index that lists the buckets lags. A bucket that was created just before the move can be
  missed, and it keeps the old parent until its next slow pass or until the move is repeated.
- Deleting an entity and creating it again has the same gap. A bucket that the delete missed, or
  that a late slow pass or an earlier move wrote, can keep the earlier parent until its next slow
  pass.
- A client older than v0.17.0 is refused only when it opens the stack. One that is already running
  can still write the old parent back. So restart every client after the upgrade and before the
  first move.
- For up to `rejection_cache_ttl`, another process can refuse a request because of the old parent's
  balance ([ADR-147](147-client-side-rejection-cache.md)).
- `set_parent` is required of every storage backend. It is not an optional capability
  ([ADR-109](109-backend-capability-matrix.md)).
