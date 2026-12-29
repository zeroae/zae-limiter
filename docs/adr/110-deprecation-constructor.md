# ADR-110: `RateLimiter` takes a repository, and its old parameters are deprecated until 1.0.0

Status: Accepted

`RateLimiter` once took the name, region, endpoint and stack options of its table, although storage
is the job of the repository ([ADR-108](108-repository-protocol.md)). It now takes a `repository`.
The old parameters still work and emit a `DeprecationWarning`, so that users can change their code
in their own time. They will be removed in version 1.0.0. Passing a repository together with one of
them raises a `ValueError`, because the limiter could not tell which table is meant.
`SyncRateLimiter` does the same.

`on_unavailable`, `auto_update` and `bucket_ttl_refill_multiplier` are deprecated too, because they
are now settings of the repository or of the stored config. So is the constructor of `Repository`
itself, in favour of `Repository.open()`, `Repository.connect()` and `Repository.builder()`.

## Considered Options

- **Removing the old parameters at once.** Every user would have had to change their code to
  upgrade.
- **A second constructor, `RateLimiter.from_repository()`.** There would be two right ways to make a
  limiter.

## Consequences

- `RateLimiter()` with no arguments still works, with a warning. It uses a table named `limiter`,
  while `Repository.open()` uses one named `zae-limiter` by default.
- `RateLimiter` ignores `auto_update`. It also ignores `on_unavailable` and
  `bucket_ttl_refill_multiplier` when it is given a repository (#985).
