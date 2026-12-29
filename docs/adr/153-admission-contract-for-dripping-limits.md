# ADR-153: A dripping limit admits within one stated bound over any window

Status: Accepted

`acquire()` was said never to admit too much, but nothing said against what bound, so each case was
judged by its own standard. #587 accepted a new shard that starts full, because the long-run rate
stays the same. [ADR-133](133-client-shard-creation.md) accepted 1.5x the limit for a while after a
shard count doubled. #808 called any burst above the capacity a defect.

So a dripping limit has one bound. Take one entity on one resource, with all shards of the bucket
together, and any window `w` of real time. Count from the start of the window to the last admission
in it. The tokens debited by `acquire()`, `lease.consume()` and positive adjustments, minus the
tokens returned by releases, negative adjustments and rollbacks, are at most `C + R(w) + 2·r·s`,
plus what operator resets and top-ups grant in the window, plus the debt that positive adjustments
leave on shards other than the one that admits last.

- `C` is the largest ceiling in force between `s` before the start of the window and its start. A
  write planned just before a schedule lowers the capacity can land just after it.
- `R(w)` is the refill that the configured schedule grants across the window, and `r` is the largest
  refill rate in force across it.
- `s` is the largest gap between a writer's clock reading and the moment its write lands: the clock
  skew plus the time in flight. An admission keeps one reading for all its retries, so their time
  counts too.
- The last term is zero for a bucket with one shard. Each shard is a bucket of its own, so a debt
  holds back only its own shard.

The bound does not cover quotas, which keep their allowance per period
([ADR-145](145-sharded-quota-conserves-allowance.md)), soft and bypassed limits
([ADR-151](151-non-enforcing-limits.md)), requests that `on_unavailable=ALLOW` lets through in an
outage, or the reserved `wcu` limit, which is the write budget of one partition. The
[fill-instant proofs](../contributing/fill-instant-proofs.md) (Theorem 5) prove it for the writes of
the fast path ([ADR-154](154-fill-instant-fast-path.md)), of every other writer
([ADR-155](155-fill-instant-writers.md)) and of a shard raise
([ADR-156](156-dripping-shard-raises.md)).

The context was a review on 2026-11-06, whose findings are defects under this bound. It reproduced
almost 2x the capacity admitted after a bucket sat idle until it was full (#808). It reproduced
1252, 1402 and 1902 admitted against 1000 across one, two and three doublings of the shard count,
1000 against 117 across a schedule boundary that raises the rate, and 18 against 10 from two leases
that each called `consume()`. It also found that a lowered resource or system limit never reached a
bucket used at least once per TTL ([ADR-136](136-entity-config-bucket-ttl.md)).

Four rules follow from the bound:

- After a schedule boundary, a limit refills at the new rate from the boundary on. It does not start
  the new window full.
- `lease.consume()` is a request of its own, admitted as `acquire()` admits one and debited at the
  call. So it can raise `RateLimitExceeded` inside the caller's block (#822).
- A change of a resource's or the system's limits is written to the existing buckets that take their
  limits from that level (#823). For a dripping limit that a bucket already holds, the slow path
  takes the capacity, refill and schedule from the bucket and not from config. A process with an old
  config in its cache could otherwise undo a newer change, and a fill instant read under another
  schedule than its bucket's looks full or deep in debt (#841).
- A refund applied twice breaks the bound, so a refund whose reply is lost is not repeated (#731).

## Considered Options

- **A long-run rate, or a total since the bucket was created.** An entity that is idle for a week
  could then spend a week of refill at once, so neither bounds a burst.
- **A burst slack that an operator can set, with 2x the capacity as the default.** The fast path of
  ADR-154 needs no slack. It pays one more write for a wrong prediction. A slack would also hide
  other defects, because 1252 against 1000 is within 2x.
- **The old fast path, but only while the bucket cannot be full.** A caller below its limit refills
  to full between requests, so it would take the slow path on every request.
- **No speculative writes for callers that need strict bursts.** Only fast-path writes draw on the
  write budget that makes a bucket split, so this turns write sharding off. It also leaves the
  defects that do not involve the fast path.

## Consequences

- One residual is accepted. Another process can act on the old limits until its config cache
  expires. If it creates a bucket from them and both discovery passes of the change miss that
  bucket, the bucket keeps the old limits and schedule until the level changes again or its TTL runs
  out.
- The bound needs v0.18.0 or later in every client and Lambda that shares the table. That release
  did not raise the minimum client version ([ADR-141](141-reset-after-version-gate.md)), because
  there was no deployment to protect. So an older client can join, and break the bound.
