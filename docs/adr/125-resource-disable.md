# ADR-125: A resource or an entity can be disabled, and its limits stay stored

Status: Accepted

An operator has to be able to turn a resource off, for everyone or for one entity, and to turn it on
again with the limits it had. A limit with a capacity of 0 would not do that. The old capacity would
be lost, and a refused caller would be told to try again later, although waiting does not help.

So `disabled` is a setting of its own, stored beside the limits. It can be set on a resource, on an
entity for one resource, and on an entity for all resources (`_default_`), also where no limits are
stored. It is `true`, `false`, or absent, which means that the next level decides.
[ADR-151](151-non-enforcing-limits.md) later added a fourth value, `bypass`.

A walk over the levels finds the value that applies. It goes from the entity for the resource, to
the entity for all resources, to the resource. The first level with a value decides, whichever level
the limits come from. So `disabled: false` on an entity re-admits that entity to a resource that is
off for everyone else, which is called a carve-out. There is no system level. It would reach every
bucket of a namespace, and that needs a decision of its own (#759).

Most requests are admitted by one conditional write that reads no config. So the result of the walk
is stamped on the bucket, and that write fails on a bucket stamped as disabled. Before a bucket
exists there is no stamp, so the request that creates it makes the walk itself, as most requests on
the slow path do. It does not trust the config cache for that.

The stamps are written at once. The calls that disable, enable, bypass or clear store the setting,
fan out to the buckets it concerns, and return the number of buckets they wrote. The same fan-out
follows when `set_limits()` or `set_resource_defaults()` is given `disabled`, and when a level that
had a value is deleted. In a fan-out for a resource, an entity with a value of its own keeps it.

`acquire()` raises `ResourceDisabled`, which is not a rate limit error. A service should answer it
with 403 and not with 429, because waiting does not help. It is raised even when `on_unavailable` is
`allow`.

## Considered Options

- **The setting in config alone, with no stamp.** The write that admits most requests would not see
  it.
- **Let the aggregator stamp the buckets.** The call would return before the resource is off, and
  nothing would say when it is.
- **A reserved limit that always fails, like `wcu`.** It would have a balance too, which would have
  to be emptied on each bucket.

## Consequences

- The cost of a call grows with the number of buckets it stamps.
- There is a race. A request in flight can create a bucket after the fan-out has looked for buckets.
  The fan-out looks twice to make that less likely. It also reads the settings with eventual
  consistency, and an old answer can make it pass over a bucket (#965). A bucket it misses can keep
  its old stamp until the call is made again.
- When a write fails part-way, some buckets have the new stamp and others do not. The call raises
  `FanoutIncomplete` with the number it wrote, and making the call again completes the rest. That
  does not hold for a deletion, because a second call finds nothing to delete (#917).
- `set_limits()` and `set_resource_defaults()` replace the whole stored item. They read it first, so
  that they can keep a `disabled` that the caller did not mention.
- A request that cascades is refused when the parent is disabled, even if the entity has a carve-out
  of its own. The error names the parent.
- Under `on_unavailable=allow`, a request can be admitted although its parent is disabled, when the
  write to the child's own bucket fails with an error (#924).
