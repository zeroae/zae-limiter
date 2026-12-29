# ADR-105: acquire() reads limits with eventual consistency

Status: Accepted

To resolve limits, `acquire()` reads config with eventually consistent reads, and so do the getters
such as `get_limits()`. Such a read costs half as much as a strongly consistent one. The limits are
then cached for 60 seconds ([ADR-122](122-resolve-limits-on-repository.md)), so `acquire()` may use
old limits for that long anyway. A replica that is usually less than a second behind adds almost
nothing.

Some config reads are strongly consistent, because their result decides what is written to buckets
and no cache expiry corrects that. An example is the read that decides which limits a changed default
writes to each bucket.

## Consequences

- Just after a limit is stored for the first time, `acquire()` can still miss it. The cache keeps
  that miss like any other result, so the process can go without the new limit for up to 60 seconds.
