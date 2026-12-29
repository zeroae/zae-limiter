# ADR-137: A limit drips or resets, never both

Status: Accepted

A limit gets its tokens back in one of two ways. A limit that drips refills all the time, in
proportion to the time that passes. That expresses a rate, such as 1000 requests a minute. A limit
that resets gets its whole allowance back at one instant, and nothing before it. That expresses an
allowance, such as 10,000 tokens a month, and a caller who has spent it waits. Such a limit is
called a quota. An operator can also reset a bucket or add to it by hand
([ADR-149](149-reset-and-top-up.md)).

A limit does one of the two, never both and never neither. With both, a caller could get about twice
the intended allowance. The reset gives a full balance, the caller spends it, and the drip then
gives the same amount again before the next reset. With neither, a spent bucket would stay empty for
good.

A `refill_amount` of zero says that the limit does not drip. A limit with a zero refill and no reset
cannot be created, and neither can one with a positive refill and a reset. The reset is either a set
of calendar instants (`reset_schedule`, [ADR-138](138-fixed-reset-windows-only.md)) or a window that
starts at the entity's first use (`reset_after`, [ADR-139](139-duration-reset-windows.md)), and a
limit cannot have both. `Limit.quota()` builds the right shape in one call: the capacity is the
whole allowance, the refill is zero, its refill period means nothing, and there is no burst. In a
manifest, `refill_amount` defaults to zero when the limit has a reset and to the capacity when it
has none, so a quota needs only its allowance and its reset.

A schedule can change the allowance of a quota, but it must not give the quota a refill. The
manifest refuses such a schedule. The Python API does not check it yet, and that quota drips while
the window is open (#983).

Whether a limit is a quota is read from its reset. A refill of zero alone does not prove it, because
one shard's share of a small, scaled-down refill can round down to zero for a limit that drips.

## Considered Options

- **A stored refill that is ignored when the limit has a reset.** The config would hold a number
  that does nothing, and an operator who reads it would expect it to apply.
- **Both at once, with a note in the documentation.** The obvious config would grant about twice the
  intended allowance, and nothing would warn the operator.
- **A reset that takes back what the drip gave since the last one.** The balance would depend on
  what the caller had consumed, and the bucket item alone does not say how much the drip gave.
