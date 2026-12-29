# ADR-134: Each request draws its bucket shard at random

Status: Accepted

A bucket is split into shards because of one busy entity, such as a cascade parent that a thousand
children write to. Two entities already have different partition keys, because the entity id is part
of the key. So the writes to spread are those of a single entity, and a shard computed from the
entity id would be the same shard every time.

The client therefore draws a shard at random for each request, from the number of shards it knows
of. It leaves out the shards it already knows to be too low for the request
([ADR-147](147-client-side-rejection-cache.md)). The draw is never computed from the entity id or
the resource.

Nobody can work out later which shard was drawn. So when the slow path has to work on the shard that
the fast path tried, for example to create it ([ADR-133](133-client-shard-creation.md)), it is told
which one that was. When that shard was only out of tokens and the client knows of others, another
one may be tried, because each shard holds its own share of the limit.

## Considered Options

- **A hash of the entity and the resource**, which the security advisory GHSA-w6c2-33wf-qfwf
  suggested. All writes of the busy entity would stay on one shard.
- **A hash that also takes the time.** The shard would change from one time slot to the next, but
  within a slot all writes of the entity would still go to one shard.
- **Each client takes the shards in turn.** Clients do not coordinate, so together they would spread
  the writes no better than a random draw, and each would have to keep its position.

## Consequences

- Nobody can predict which shard holds how many of an entity's tokens. A request can be refused by
  the shards it tries while another shard has enough.
- A test that needs a certain shard has to name it. On a bucket with several shards, a test that
  assumes where an `acquire()` lands fails now and then.
