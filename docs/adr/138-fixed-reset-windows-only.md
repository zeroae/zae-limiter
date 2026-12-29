# ADR-138: A reset schedule names the same calendar instants for every entity

Status: Accepted

A quota gets its whole allowance back at a reset ([ADR-137](137-reset-replaces-drip.md)). A reset
schedule is one or more cron expressions, and cron names instants on a wall clock. So every entity
with the same schedule resets at the same instants. `0 */5 * * *` resets everyone at 00:00, 05:00,
10:00 and so on, not five hours after each caller began. That is what a billing period needs,
because "10,000 tokens per calendar month" is a statement about the calendar and not about the
caller.

A session cap needs the other kind, a window that starts at each caller's own first use. Cron cannot
express that, so it is a separate setting, `reset_after` ([ADR-139](139-duration-reset-windows.md)),
and a limit takes one of the two.

No job runs at the instant of a reset. Whoever next brings the balance up to date, such as a request
on the slow path or the aggregator, works out from the cron whether a reset has passed since the
last time. If so, it sets the balance to a full allowance, or to the shard's share of one. A bucket
that was idle over several resets therefore gets one allowance and not several. A quota that resets
on the 29th, 30th or 31st can still miss a reset (#969).

A reset is never read off `vu`, the instant until which the fast path may use the bucket. Changing a
limit sets `vu` to zero, so each change would look like a reset and give every caller a full
balance.

## Considered Options

- **An offset for each entity, worked out from its id**, to spread the resets over time. Entities
  would then reset at other instants than the config says, and nobody could tell from the config.

## Consequences

- All entities on one schedule reset together, so load can concentrate right after that instant.
  Nothing in the design spreads it. A session quota resets each entity at a time of its own.
