# ADR-148: One acquire may debit several resources, all or none

Status: Accepted

One call can draw on several resources. In #674 a call debits a model's own limits, which cascade to
the organisation, and a budget that the user spends across all models. Two acquires take two round
trips and two leases, and the second can reject after the first has debited.

So one acquire can name several resources for one entity, and it returns one lease for all of them.
It admits all or none of them. When one resource is rejected, is disabled or fails, the debits that
this acquire is known to have made are refunded before the caller gets its answer. Each resource is
resolved as in an acquire of its own: its limits, `disabled`, cascade policy, shard and quota
grants.

The fast path writes to all the resources at the same time, except in the sync library's serial
mode. A resource that it admits keeps its debit. Those that it cannot settle are planned together
and committed in one transaction. DynamoDB allows 100 items in a transaction, so an acquire names at
most 16 resources, and a plan that is still too large is made again without quota moves
([ADR-145](145-sharded-quota-conserves-allowance.md)).

`ResourceDisabled` on one resource outranks `RateLimitExceeded` on another, because waiting does not
help. The lease's own methods act on the resource named first, as they do on any lease, and
`lease.resource(name)` reaches each of the others. The
[design note](https://github.com/zeroae/zae-limiter/blob/main/docs/plans/2026-10-09-multi-resource-acquire-design.md)
has the decisions D1 to D8 that code and tests cite.

## Considered Options

- **Refund what the fast path debited, and commit every resource in one transaction.** This is
  atomic in one step. But one resource that needs the slow path would make all of them pay for a
  second, transactional write.
- **Write to one resource after another, the likeliest to reject first.** A rejection would need
  fewer refunds. But each admission would take one more round trip per extra resource, and
  admissions are the common case.
- **One bucket item per entity that holds every resource.** Sharding, cascade, `disabled` and the
  aggregator all depend on a partition key per resource.

## Consequences

- An admission on the fast path costs as many writes as separate acquires. The gain is fewer round
  trips and one lease.
- A debit can be visible to other callers before it is refunded. They can be refused because of it,
  never admitted.
- Refunds are best effort, as for a cascade. A debit whose write got no reply is not refunded, and
  neither is one whose refund fails. It stays until the limit refills or resets.
- When the fast path rejects a request, the resources that it could not settle are still checked for
  one that is disabled, which takes extra reads. If such a check fails, the 429 stands.
- A rejection that the cache of [ADR-147](147-client-side-rejection-cache.md) did not foresee costs
  a write per resource, and a refund for each one that landed.
- That cache answers from the first resource that it knows is short. So for up to
  `rejection_cache_ttl`, a disabled resource named later can be hidden by a 429.
- When the sync library uses threads, the resources of one acquire and the writes at a lease's exit
  run on a thread pool of their own. The repository's pool has two workers. Two resources that ran
  there could hold both while each waits for its own cascade writes, and none would finish.
