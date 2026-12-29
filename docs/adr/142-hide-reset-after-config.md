# ADR-142: A reset_after limit's config is hidden from pre-v0.15 readers

Status: Accepted

A client older than v0.15 cannot read a session quota, which is a limit with a `reset_after`
duration ([ADR-139](139-duration-reset-windows.md)). It sees a limit with no refill and no reset,
refuses it, and loses the other limits of that config level with it. With `on_unavailable="block"`,
each request that needs the level then fails. With `"allow"`, each is admitted without a limit. The
version gate of [ADR-141](141-reset-after-version-gate.md) keeps old Lambda functions away, but an
old client ignores it.

So the config of a session quota is stored under names that begin with `w_`, where the names of
other limits begin with `l_`. A reader older than v0.15 looks only for `l_`, and it skips what it
does not know. It goes on enforcing the other limits of the level. When the level has only the
session quota, the level looks empty to it, and it uses the next level's limits.

A reader from v0.15 on reads both prefixes. It treats the item as corrupt when a limit is stored
under both, or when a `w_` limit has no window length.

Only the config is hidden. On a bucket, a session quota has the same kind of names as other limits,
because an old client can read and write such a bucket without an error.

The owner accepted that, with `"block"`, an old client skips the session quota, where it would have
failed the request before. Since v0.18 each client on a table must run v0.18 or later
([ADR-153](153-admission-contract-for-dripping-limits.md)). So this now helps only when an older
client was left running by mistake.

## Considered Options

- **The names on the bucket hidden as well.** Old clients do not need it. The old aggregator
  misreads the bucket, and ADR-141 keeps that one away.
- **A separate config item for the session quotas of a level.** One write could then no longer
  replace the whole level, and reading a level that is not in the cache would cost one more read.
- **One map attribute that holds the whole limit.** Items have only top-level attributes
  ([ADR-111](111-flatten-all-records.md)).
- **Names that old clients can see, and a rule to upgrade each client first.** One forgotten client
  with `"allow"` would admit requests on the whole level without a limit.

## Consequences

- An old client does not enforce the session quota for the requests that it serves.
- An old client that sets the limits of a level replaces the whole level, so the session quota is
  lost from the config. Tools that change limits have to be upgraded first.
- An old client sets a bucket's TTL from the limits that it can see, so the TTL can be shorter than
  the window. When DynamoDB deletes the bucket inside a window, the entity can spend the allowance a
  second time.
- An old client that changes an entity's limits also writes the schedule that the limits of a bucket
  share. That can change the schedule of a session quota on that bucket.
- A shard that an old client creates does not have the session quota. The next slow-path request
  from a newer client adds it under the rules of
  [ADR-145](145-sharded-quota-conserves-allowance.md), so the entity's allowance does not grow.
