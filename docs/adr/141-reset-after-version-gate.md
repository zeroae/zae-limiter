# ADR-141: Storing a reset_after limit is gated on reader versions

Status: Accepted

A session quota is a limit with a `reset_after` duration ([ADR-139](139-duration-reset-windows.md)).
Lambda functions older than v0.15 misread it. The aggregator takes it for a limit that drips, so
each shard that it creates gets a fresh share, and the entity gets more than its quota. The
provisioner stores a session quota from a manifest as a limit that drips. A stack has at most one of
each function, so a writer can check their version before it stores such a limit. It has no such way
to check the clients.

So a writer refuses a session quota unless the stack's version record says that the Lambda functions
are v0.15.0 or later, or that they are the writer's own build. A development build needs the second
case, because its number can be lower than that of the release. A missing record or an unknown
version means a refusal. This gate covers config that a client or the provisioner stores, and limits
passed to `acquire()`, because those are written to the bucket.

A writer that stores a session quota as config also raises the lowest client version in the record,
`client_min_version`, to 0.15.0. A development build with a lower number raises it to its own
version. From v0.15.0 on, a deployment or an upgrade leaves that value as it is, and a client that
is older than it refuses to open the stack.

The gate works only if the version in the record is true. So a writer records its own version there
only when it has just created the stack, or when it has updated both functions in that run. A
function that does not exist needs no update.

Later features use the same gate with a version of their own: a cascade policy for each resource
([ADR-146](146-per-resource-cascade-policy.md)), a top-up of a quota
([ADR-149](149-reset-and-top-up.md)), a new parent for an entity
([ADR-150](150-move-entity-to-new-parent.md)), soft limits and bypass
([ADR-151](151-non-enforcing-limits.md)), and bringing a split bucket back to one shard
([ADR-157](157-collapse-over-sharded-buckets.md)).

## Considered Options

- **Only the lowest client version.** Version 0.14 ignores that value, so it would stop neither a
  v0.14 client nor a v0.14 aggregator.
- **A new major version of the schema.** Older clients refuse to open such a table. But that shuts
  out each 0.x client, and the table needs a migration.
- **A flag in the config that old clients reject.** An old client with `on_unavailable="allow"`
  would then admit requests without a limit.
- **The stack's `EnableAggregator` setting as proof that there is no aggregator.** The setting can
  be on while the function does not exist, because the template also needs a role for it. The writer
  asks Lambda whether the function exists.
- **Only hiding the limit from old readers.** We do that as well
  ([ADR-142](142-hide-reset-after-config.md)). It protects the config, but an old aggregator reads
  the bucket.

## Consequences

- A client older than v0.15.0 ignores the lowest client version, and it does not enforce the session
  quota.
- The check is made when a limit is stored. A v0.14 `deploy` or `upgrade` can put the old functions
  back after that, and it sets the lowest client version back to 0.0.0.
- An old provisioner does not make the check. When CloudFormation sends it a manifest with a session
  quota, it stores a limit that drips.
- The lowest client version is checked when a repository is opened, so a process that is already
  running is not refused. `zae-limiter deploy` does not check it.
