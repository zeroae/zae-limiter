# ADR-139: A session quota's window starts at the entity's own first use

Status: Accepted

A session cap says "10,000 tokens, and you get them back five hours after you first used them". Two
callers who begin at 09:00 and at 14:30 have windows that end at 14:00 and at 19:30. Cron cannot say
that, because it names the same instants for every entity
([ADR-138](138-fixed-reset-windows-only.md)). So a quota can carry a duration, `reset_after`, in
place of a reset schedule, and is then called a session quota. The duration is a whole number of
seconds. A quota has one of the two, never both ([ADR-137](137-reset-replaces-drip.md)).

A window opens at the entity's first admitted request that spends the quota, and it is over when the
duration has passed. Once it is over, the next admitted request that spends the quota opens a new
window, and the whole allowance is back. A request for the resource's other limits can open one too,
when it takes the slow path. So an entity that comes back after its window is over gets a whole new
window, and not the rest of one. A refused request normally writes nothing, so a caller who keeps
trying on an empty quota does not move the window.

Each entity has a window of its own. When a request also debits the entity's parent, the parent's
window opens at the first use of the parent, and it ends at a time of its own.

Later decisions add to this rule. A top-up opens a window when none is open, and a reset by an
operator ends the open one ([ADR-149](149-reset-and-top-up.md)). Bringing a split bucket back to one
shard ends it as well ([ADR-157](157-collapse-over-sharded-buckets.md)). A request that is let
through by a bypass opens none ([ADR-151](151-non-enforcing-limits.md)). A refused request that
still has to write, because it creates a shard or moves quota tokens to one, can open a window too
([ADR-145](145-sharded-quota-conserves-allowance.md), [ADR-156](156-dripping-shard-raises.md)).

The start of the window and the duration are stored on the bucket for each limit, in attributes of
their own, and the end is worked out from the two. Changing the limit does not move the start.
[ADR-140](140-duration-window-shard-coherence.md) says how the shards of a bucket agree on one
window, and [ADR-141](141-reset-after-version-gate.md) says when a session quota may be stored.

The [plan of the work](https://github.com/zeroae/zae-limiter/blob/main/docs/plans/2026-09-15-session-quotas-plan.md)
and the [study before it](https://github.com/zeroae/zae-limiter/blob/main/docs/plans/2026-09-15-rolling-session-windows-analysis.md)
are in `docs/plans/`.

## Considered Options

- **One setting that holds either a cron expression or a duration.** Each reader would have to parse
  the value to find out what it means.
- **The end of the window read off `vu`**, the instant until which the fast path may use the bucket.
  Changing a limit sets `vu` to zero, so each change would have ended the open windows and given
  every caller a full balance.
- **Windows that follow one another from a fixed start.** They need the same stored start, and a
  caller who returns after a pause would get what is left of a window that is already running.
- **An offset for each entity in a fixed grid, worked out from its id.** The first window of a new
  entity would be cut short, and nobody could tell the boundaries from the config.
- **The start stored on the entity's own record.** An entity has a window for each resource and
  limit, so the record would grow with them, and each new window would write to that one item.
- **The duration stored inside the reset schedule's own string.** A reader refuses a token there
  that it does not know. If one of them could be a duration, no reader could treat a stored reset
  schedule as cron without a check.

## Consequences

- The start of a window is stored only on the bucket item, and the clock cannot give it back. When
  the item is deleted, the next request opens a fresh window. That is right when DynamoDB deleted
  the item because its TTL ran out. By default the TTL is at least seven times the length of the
  window ([ADR-136](136-entity-config-bucket-ttl.md)), so the last window that the item applied is
  over, and its next use would have restored the allowance anyway. When an operator deletes a bucket
  inside a window, the entity can spend the allowance a second time.
