# ADR-155: Every write of a fill instant is exact, in one of three forms

Status: Accepted

The bound of [ADR-153](153-admission-contract-for-dripping-limits.md) needs every writer to move a
fill instant by exactly what it means to, not only the fast path. Slow passes, refunds, adjustments,
limit changes, operator resets and top-ups write it too. So a write of a fill instant on an existing
item takes one of three forms ([proofs](../contributing/fill-instant-proofs.md), section 8):

- **The two writes of [ADR-154](154-fill-instant-fast-path.md).** Their condition proves on which
  side of the clock reading the fill instant lies. The fast path uses them, and a slow pass where it
  can. A positive adjustment uses them without the upper bound, as the debit pair.
- **A write that is exact on every item.** Moving the fill instant earlier returns tokens, and it
  cannot lift the balance above the capacity. Refunds, releases and negative adjustments do that.
  Setting the fill instant to the clock reading, as an operator reset does, is such a write too. It
  forgives debt.
- **A write computed from a read and pinned on the fill instants it read.** A top-up, a limit change
  and the conversion of an old balance need this. An operator reset is pinned like this too.

A fill instant has a meaning only under the capacity, refill, schedule and shard count it was
computed with. So each of these writes is also pinned on the stored capacity and refill, and on the
item's expression instant: the moment at which its fill instants were last computed afresh. A limit
change, a shard raise and a collapse compute them afresh in the same write that changes the item,
and so does the first slow pass after a schedule boundary. It goes window by window, so each window
refills at its own rate. The pin is not `vu`, the item's "valid until" stamp, because quota writers
move that too.

A positive adjustment is a debt that must be kept. It is sent again with a new clock reading until
it lands. After a fixed number of tries the lease raises an error on exit (#682). It is skipped when
the bucket is gone or no longer has the limit (#839).

## Considered Options

- **Keep the blind parameter update of [ADR-120](120-bucket-param-sync.md) and force a slow pass
  after it.** The slow pass cannot compute a fill instant afresh when the parameters behind it are
  already overwritten.
- **Keep resets and top-ups as changes to a balance, locked on the refill time
  ([ADR-149](149-reset-and-top-up.md)).** The full write of the fast path sets the fill instant and
  leaves the refill time alone, so it could overtake such a change unseen. Quotas keep this form.
- **Pin on `vu`.** A quota writer that sets it to 0 would make every refund read first, and one that
  moves it forward would hide a schedule boundary from the dripping limits.
- **Record a positive adjustment by always adding to the fill instant.** On a full bucket that
  forgives the debt. It was measured at 17 times the `2·r·s` that the bound allows.

## Consequences

- A limit change, a reset and a top-up have to read a bucket item before they write it, and start
  again when a request lands in between.
- A refund that finds the item changed is built again from what it finds, a few times, and is then
  dropped. That can only admit less.
- When a slow pass loses the write of a fill instant that it debits, the request is decided again
  from the item as it is now. The retry that only debits a stored balance stays for quotas.
