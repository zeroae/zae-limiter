# ADR-151: Expiring stamps on the bucket decide soft limits and bypass

Status: Accepted

Operators need two ways to run a limit without enforcing it. A soft limit (#467) is charged like any
other limit and may go into debt, but it does not reject. It serves a `tpm` that is only billed
beside an `rpm` that is enforced, or a new limit that is tried out first. Bypass (#311) is a waiver
for one entity or one resource. Its limits admit every request and count it, but they are not
charged.

The fast path reads no config, so both are stamped on the bucket, as `disabled` is
([ADR-125](125-resource-disable.md)). A stamp that is left behind after enforcement is restored
would admit without limit, so both of these stamps expire.

1. **Soft-ness belongs to the limit.** It is stored with the limit's other values and resolved with
   them, and each bucket carries a stamp per soft limit. On the fast path, a limit whose stamp is
   live does not reject a request. The rejection cache
   ([ADR-147](147-client-side-rejection-cache.md)) and the reported wait leave it out too. The limit
   is still debited. If it drips, the fast path debits it with a second write after the admission
   ([ADR-154](154-fill-instant-fast-path.md)).
2. **Bypass is a fourth value of the config field `disabled`,** beside `true`, `false` and no value.
   It resolves by the same walk, in which the first level with a value wins and system config cannot
   set one. On the bucket it is a separate stamp, `bypass`, which clients older than v0.17.0 ignore.
   A bypassed write debits none of the entity's limits, and it adds the request to the usage
   counters of the limits that the bucket holds. On the fast path it still debits and obeys the
   reserved write limit `wcu`.
3. **A process learns bypass from the items that its writes return.** It must know before it builds
   a write, because a bypassed write has another shape. On the fast path, a bypassed write needs a
   live stamp. So it fails after the bypass is lifted, and the request is sent again as an enforced
   write. An enforced write that meets the stamp there fails without a debit, and is sent again as a
   bypassed one. On an item from before v0.18.0 it can land instead, and its debit is then refunded.
4. **A change is written to the existing buckets at once.** Bypass uses the fan-out of ADR-125.
   Soft-ness goes with an entity's limit change, and by a fan-out of its own when resource or system
   config changes it. When the slow path creates a bucket, or adds a limit to one, it takes the
   stamps from config that it read from the table in that pass, never from the config cache. A slow
   pass that has read config this way also corrects a stamp that disagrees with it, even when it
   rejects the request.
5. **Each entity resolves both for itself.** A soft limit or a bypass of a child does not extend to
   its cascade parent.
6. **A bypassed request touches no period.** It does not open, join or roll a session window, and it
   does not reset a quota. A bucket created under bypass gets its share as any other does
   ([ADR-145](145-sharded-quota-conserves-allowance.md)). The reset of a soft quota restores the
   allowance and forgives the debt.
7. **Storing either one is behind a version gate.** The Lambdas must be at v0.17.0 or later, and the
   minimum client version is raised to it ([ADR-141](141-reset-after-version-gate.md)), because an
   older limits provisioner can erase the setting on its next apply.
8. **Each of the two stamps has a deadline, at most T after the config read that justified it.** T
   is the writer's `stamp_ttl`, 60 seconds by default. The fast path honours a stamp only before its
   deadline. After it, the request takes the slow path, which renews or removes the stamp from
   config that it reads from the table. A write that sets or extends a deadline must be built from
   config that did not come from the config cache. A change of an entity's limits for all its
   resources can still break this (#989). The aggregator, and the raise of a shard count
   ([ADR-156](156-dripping-shard-raises.md)), copy a stamp with the deadline that it has.

The [design note](https://github.com/zeroae/zae-limiter/blob/main/docs/plans/2026-10-09-non-enforcing-limits-design.md)
has the sections that code and tests cite. Its own decisions D1 to D12 are not the eight above.

## Considered Options

- **Let each call name the limits that do not reject (#455).** The debt that such a call leaves
  would still reject the next caller.
- **Resolve soft-ness by a walk of its own, as `disabled` does.** An entity's own hard `tpm` would
  then take the soft flag of the resource's `tpm`.
- **Give bypass its own config field beside `disabled`.** One level could then set both, and nothing
  would say which one wins.
- **Stamp the bucket's `disabled` for bypass too.** Every client older than v0.17.0 would refuse the
  entity.
- **Debit under bypass too, and reset the balance when it is lifted.** The reset would give a quota
  its whole allowance again in the middle of a period.
- **Let `vu` expire the stamp.** `vu` is the instant after which the fast path must not use the
  item. Other writers move or remove it for reasons of their own, without reading config.

## Consequences

- While it is in use, a soft or bypassed bucket pays about one slow pass per shard every T, to renew
  its stamp.
- A stamp that a fan-out missed keeps its old meaning until its deadline, plus the clock difference
  between processes. In that time it can admit without limit.
- A bucket with no stamp enforces, until a fan-out or a slow pass that reads config from the table
  sets one.
- A soft limit's debt is per shard. One shard can be overdrawn while others hold tokens.
- A limit that an existing bucket does not hold yet is not counted under a bypass (#988).
- The second write of a soft limit is given up after a few failed attempts. That request is then
  neither debited nor counted on that limit.
- A client older than v0.17.0 ignores both stamps and enforces. The minimum version stops it only
  when it opens the stack, and a client older than v0.15.0 does not check it.
- Every storage backend must implement both. They are not an optional capability
  ([ADR-109](109-backend-capability-matrix.md)).
