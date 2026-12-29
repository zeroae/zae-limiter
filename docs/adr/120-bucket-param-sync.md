# ADR-120: A changed entity limit is written to the entity's buckets at once

Status: Accepted

A bucket has its own copy of the limits it enforces, because most requests are admitted without a
read of the stored limits. `set_limits()` used to change only the stored limits. An operator raised
a limit from 100 to 200 a minute, and the entity was still held to 100 until its bucket was created
again.

So `set_limits()` stores the limits and then writes them to each bucket the entity already has for
that resource, on every shard. Limits set for all of an entity's resources reach its buckets on
every resource, and each bucket gets the limits that apply to its own resource. Each shard keeps its
balance, or is cut to its new ceiling when that is lower. A higher limit adds no tokens at once.

`RateLimiter.delete_limits()` does the same with the limits the entity falls back to, if it has any.
Some gaps are left (#921, #984, #989), and the consequences below name them.

Two later decisions build on this one. [ADR-153](153-admission-contract-for-dripping-limits.md) does
the same for the limits of a resource and of the system. The first version wrote the new limits to a
bucket without a read. A fill instant only has a meaning together with its limit's numbers, so for a
bucket that has one the sync now reads it, converts it, and writes on the condition that nothing has
changed ([ADR-155](155-fill-instant-writers.md)).

## Considered Options

- **Delete the buckets, so that new ones are created.** The tokens already spent would be forgotten.
- **Let the next `acquire()` bring the bucket up to date.** It would have to read the stored limits
  on each request to know that they changed.

## Consequences

- The limits are stored before the buckets are written. When a write to a bucket fails, the call
  raises `FanoutIncomplete` with the number of buckets it did write. Calling `set_limits()` again
  completes the rest.
- A request in flight can create a bucket from the old limits just after the sync has looked for
  buckets. That bucket can keep the old limits until the entity's limits are set again.
- `Repository.delete_limits()` and `zae-limiter entity delete-limits` leave the deleted limits on
  the buckets (#984). So does `RateLimiter.delete_limits()` for all of an entity's resources, when
  the system has no default limits (#921).
- When `set_limits()` or `RateLimiter.delete_limits()` has to work out which limits apply to a
  bucket, it reads them through the config cache. So it can write ones that another process has just
  replaced (#989).
