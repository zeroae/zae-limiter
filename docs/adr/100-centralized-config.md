# ADR-100: Limits are stored in DynamoDB, at four levels

Status: Accepted

Every process that uses the limiter must enforce the same limits. When callers passed limits on each
`acquire()` call, they drifted apart, and there was no one place to change a limit. So limits are
stored in the same DynamoDB table as the buckets, and `acquire()` reads them from there.

Limits can be set at four levels. In order of precedence, they are the entity for one resource, the
entity for every resource (`_default_`), the resource, and the system. The first level that has
limits supplies all of them.

Each part of the design has its own ADR, so that one part can change without the others:

- [ADR-118](118-four-level-config-hierarchy.md): why there are four levels
- [ADR-104](104-stored-limits-default.md): when a call uses stored limits
- [ADR-122](122-resolve-limits-on-repository.md): where limits are resolved and cached
- [ADR-105](105-eventual-consistency.md): how consistent the reads are
- [ADR-153](153-admission-contract-for-dripping-limits.md): how a changed default reaches the
  buckets in use
- [ADR-136](136-entity-config-bucket-ttl.md): which buckets expire
- [ADR-101](101-flat-schema-config.md): why the one item that holds a level's limits is flat, with no
  nested map
- [ADR-125](125-resource-disable.md), [ADR-146](146-per-resource-cascade-policy.md) and
  [ADR-151](151-non-enforcing-limits.md): the disable, cascade, bypass and soft settings that are
  stored beside the limits
- [ADR-135](135-scheduled-limits.md), [ADR-139](139-duration-reset-windows.md) and
  [ADR-142](142-hide-reset-after-config.md): limits that follow a schedule or a session window

## Considered Options

- **A changed default that waits for the bucket's TTL.** We did this, and dropped it because a
  bucket in constant use could keep the old limits for good.
