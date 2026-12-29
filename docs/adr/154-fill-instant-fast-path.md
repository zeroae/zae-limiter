# ADR-154: A dripping limit stores when it is full again, and two writes admit against it

Status: Accepted

The fast path used to subtract from a dripping limit's stored balance and leave the refill to the
slow path. A full bucket gains nothing while it waits, but a subtraction cannot record that. So the
next slow pass paid out the idle time as refill, and a bucket that had been idle admitted almost
twice its capacity (#808).

So a dripping limit stores its fill instant `z`, the moment at which its share on the shard is full
again. With capacity `C` and refill rate `r`, the balance at time `t` is `C − r × max(0, z − t)`.
That is exact at any moment, so nothing has to write refill into it. An admission of `c` tokens has
to move `z` to `max(z, t) + c/r`. One DynamoDB write cannot record that maximum
([proofs](../contributing/fill-instant-proofs.md), Theorem 2). It can when its condition proves on
which side of `t` the fill instant lies, so there are two writes:

- **The not-full write** adds `c/r` to `z`, on the condition `t ≤ z ≤ t + (C − c)/r`.
- **The full write** sets `z` to `t + c/r`, on the condition `z < t`. It does not test the amount,
  so an admission does not send it for a request larger than the shard's share.

The client predicts the side of each hard dripping limit from the last image it saw of the shard,
and from how often earlier requests found it full. When a write fails, it chooses again from the
image that the failure returns. It keeps the same `t`, because admissions by others only move the
fill instant later (Theorem 3(b)). An image can pick the write or reject the request, but only a
write whose condition held admits it. Refunds that land in between can keep a request undecided
(Theorem 3(c)), so after a limited number of writes it gets the contended 429 (#724). That number
covers the whole request, with its cascade parent and its other resources, except on the paths that
#930 lists. What the two writes cannot express, such as a schedule boundary since the last write,
goes to the slow path.

On the fast path a dripping soft limit takes no part in the admission. It is debited afterwards by
the debit pair: the same two writes without the upper bound
([ADR-155](155-fill-instant-writers.md)). Quotas keep their balance and their resets
([ADR-137](137-reset-replaces-drip.md)), so one bucket item can hold both forms. A quota, hard or
soft, is debited in the admission write.

The fill instant is scaled by the refill amount of the whole limit, which makes it an exact integer
([ADR-002](002-integer-arithmetic-millitokens.md)). A shard's share is then exact as well. It is not
rounded down, so a bucket with many shards does not end up with a refill rate of zero.

## Considered Options

- **Keep the balance and the refill time, and add a write for a full bucket.** The limits on an item
  share one refill time, and a condition cannot test whether a balance plus its refill has reached
  the capacity.
- **Read the bucket before every write.** Every request would take two round trips. The two writes
  usually take one.
- **Store the fill instant as an offset from the moment it was computed.** That needs an image
  before any write, and one more value to pin. It is the remedy if the largest limits allowed (#570)
  grow.
- **A store that can take a maximum on the server, such as Redis.** It would replace DynamoDB and
  not repair the use of it (#149).

## Consequences

- Each hard dripping limit of a request has to be predicted, the reserved `wcu` limit included. A
  wrong prediction costs one more write and one more round trip. A nearly full bucket that many
  processes write to, such as a cascade parent, is often predicted wrong.
- A request can get the contended 429 while tokens remain.
- A dripping soft limit's debit that keeps failing is given up. The request is then missing from its
  usage and its debt, even when an `acquire(limits=...)` override made that limit hard (#871).
- At the largest limits allowed (#570), a date in 2100 is stored as about 4.1e36, and the largest
  integer that DynamoDB stores exactly is just under 1e38. To keep that headroom, an amount above
  `MAX_TOKENS` raises `ValidationError`. A number that would still not fit is refused, also under
  `on_unavailable=ALLOW` (#824).
- An item from before v0.18.0 keeps its balance until its next slow pass converts it. An older
  client or Lambda on the same table would store a balance beside the fill instant and admit against
  it as well, and v0.18.0 does not refuse one
  ([ADR-153](153-admission-contract-for-dripping-limits.md)).
