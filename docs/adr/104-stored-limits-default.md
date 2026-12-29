# ADR-104: acquire() uses stored limits unless the call passes its own

Status: Accepted

`acquire()` takes its limits from stored config ([ADR-100](100-centralized-config.md)) by default.
This used to be an option, `use_stored_limits=True`, so each caller had to remember it or pass
`limits` on every call. Stored config is the better default because an operator can change a limit in
one place and every client enforces it.

The `limits` parameter stays as an override, for tests and for a gradual move to stored config. The
first call for an entity on a resource raises `ValidationError` when it passes no `limits` and no
level has any. So limits must be stored before that call.

## Consequences

- On a bucket already in use, a limit that refills over time keeps its own capacity and refill,
  whatever limits a call passes (#972). A call that passes 10 a minute can still take 50 tokens from
  a bucket created at 1000 a minute. The passed numbers count when the call creates the bucket, or
  adds a limit to it.
