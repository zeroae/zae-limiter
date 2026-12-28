# ADR-104: acquire() uses stored limits unless the call passes its own

Status: Accepted

`acquire()` takes its limits from stored config ([ADR-100](100-centralized-config.md)) by default.
This used to be an option, `use_stored_limits=True`, so each caller had to remember it or pass
`limits` on every call. Stored config is the better default because an operator can change a limit in
one place and every client enforces it.

The `limits` parameter stays as an override, for tests and for a gradual move to stored config. When
a call passes no `limits` and no level has any, `acquire()` raises `ValidationError`. So limits must
be stored before the first call that relies on them.
