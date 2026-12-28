# ADR-122: Each storage backend resolves and caches limits itself

Status: Accepted

Finding the limits for a request means looking at four levels of config and taking the first that
has any ([ADR-118](118-four-level-config-hierarchy.md)). Each storage backend has its own way to do
that in one round trip and to cache the result. SQL can use one `UNION ALL` query, and Redis can use
a Lua script. So `resolve_limits()` is a method of the repository, the class that each backend
provides, and so are the methods that clear the cache and report on it. `RateLimiter` holds no config
cache. When a call passes its own `limits`, `RateLimiter` enforces those in place of the stored ones,
and resolves nothing to choose them.

Limits rarely change, so the DynamoDB repository keeps what it read in memory for 60 seconds by
default. It also caches that a level has no config, because most entities have no limits of their own
and would otherwise be looked up each time.

A call that changes or deletes limits evicts the old ones from the cache of the repository object it
was made on. No other repository object is told, in the same process or in another one. Each of them
sees the change when its own cache entry expires.

## Considered Options

- **A config cache owned by `RateLimiter`.** We did this, and dropped it because every backend had to
  offer one fetch method per level and use the same cache in Python, even a backend with a better
  cache of its own. A caching wrapper around the repository has the same problem.
- **Telling other processes about a change**, through DynamoDB Streams, a message topic or a shared
  cache such as Redis. It needs more infrastructure, and a delay of 60 seconds is acceptable for a
  change this rare.
