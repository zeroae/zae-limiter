# ADR-156: A raise splits a dripping balance between the old shards and the new

Status: Accepted

[ADR-133](133-client-shard-creation.md) doubled the shard count, created each new shard full on its
first use, and left the balances of the old shards alone. A bucket could then admit up to 1.5x its
limit for a while, which the bound of [ADR-153](153-admission-contract-for-dripping-limits.md) makes
a defect. So a bucket that holds a dripping limit is raised in one step. One transaction splits
every shard in two. The old shard keeps at most its new, smaller share, and the shard split from it
starts with the rest. The new shard copies the stamps of the old one, and those of
[ADR-151](151-non-enforcing-limits.md) keep their deadlines. The total balance stays the same,
except that a shard still at an older count is first cut to the share it should have
([proofs](../contributing/fill-instant-proofs.md), section 8). A refund whose shard was split after
its debit goes to that shard first, and what does not fit goes to the shards split from it (#857).

The transaction is pinned on what the raise read. A raise happens when a shard takes about 1000
writes a second, and those writes would keep breaking the pins. The raise therefore first puts a
raise marker with a short deadline on each shard. While the marker is live, no other write moves a
fill instant on that shard. A new request that meets it is not admitted there. It usually gets the
contended 429, with a wait of a tenth of a second (#724). A debit, a refund, a limit change or a
reset waits until the deadline at most. A marker past its deadline is ignored, because the pins keep
the raise correct and not the marker.

A shard can also go missing on its own, because each shard has its own TTL
([ADR-136](136-entity-config-bucket-ttl.md)). A missing shard that a request creates holds its
dripping limits empty, and earns its share by refill. It is stored even when the request is then
refused, because it has to exist to refill. The one exception is shard 0 of a bucket for which the
client knows a count of one and a look-up finds no other shard. It starts full.

The reserved `wcu` limit is not split. It is the write budget of one partition, so every new shard
starts with a full one. Quotas are not split either. A new shard carries none, and its first slow
pass adds each one, funded as [ADR-145](145-sharded-quota-conserves-allowance.md) says. A bucket
that holds only quotas is not raised this way. Its count doubles first, and its new shards are
created afterwards.

The aggregator raises a bucket the same way as the client. It no longer refills, trims or clones a
dripping limit. A fill instant gives the balance at any moment without a write, and the raise
creates the shards.

## Considered Options

- **Stop the fast path with `vu = 0`, the item's "valid until" stamp, and try the raise again.**
  Slow passes still move fill instants and break the pins, and quota writers use `vu` too.
- **Create each new shard on first use, funded by a move from another shard, as ADR-145 does for
  quotas.** A dripping limit has no period and no recorded grant to plan such a move from.
- **Split `wcu` like a dripping limit.** The whole bucket would then be held to the writes of one
  partition, and each new shard would soon ask for another raise.
- **Create a missing shard with a full share.** It creates up to one share from nothing each time a
  shard expires.

## Consequences

- A raise can give up: another raise is running, a write broke a pin, or DynamoDB throttled it. The
  count then stays as it is, and the request is decided on the shard it drew. A later request that
  finds the shard out of write budget tries again.
- A missing shard that is created empty admits less until it refills, up to one share.
