# ADR-146: A policy in config decides cascade per entity and resource

Status: Accepted

An entity's `cascade` flag is set when the entity is created and covers every resource that it uses
([ADR-112](112-cascade-per-entity.md)). One entity can need both answers (#674). A model's resource
should cascade, because the organisation's limit on that model protects the provider's quota. A cost
budget per user should not, because the parent has no such budget to check, and charging it costs a
write on every call.

So the config of a resource, and of an entity, can hold a cascade policy: on, off, or absent, which
means inherit. It is resolved in the order that `disabled` uses
([ADR-125](125-resource-disable.md)): the entity's config for the resource, the entity's `_default_`
config, then the resource's config. The first level that sets a policy decides, whichever level
supplies the limits. When none sets one, the entity's own flag decides, so nothing changes for a
stack that has no policy. An entity with no parent never cascades. System config cannot hold a
policy.

The fast path reads no config, so the policy that applies to a bucket's entity and resource is
stamped on the bucket. A bucket in constant use may never leave the fast path, so changing a policy
also writes to the buckets that it can reach. This fan-out resolves the policy for each bucket's own
entity and resource, so a change on a resource does not overwrite an entity's own policy. A bucket
is also stamped when it is created, and again by most slow-path writes.

Storing a policy is refused unless the stack's Lambdas are known to understand it (v0.16.0 or
later), and it raises the minimum client version of the stack
([ADR-141](141-reset-after-version-gate.md)). An older provisioner would erase the policy on its
next apply, and an older client would ignore it.

The [design note](https://github.com/zeroae/zae-limiter/blob/main/docs/plans/2026-10-05-cascade-policy-design.md)
has the decisions in detail.

## Considered Options

- **A flag on the entity that can be changed.** One value per entity cannot say that models cascade
  and the budget does not.
- **A policy on the resource only.** It could not exempt one entity, and reading the entity levels
  costs nothing more, since the slow path already reads those items for `disabled`.

## Consequences

- Changing a policy writes to every bucket of the resource or the entity, as disabling does.
- An acquire that read config before the change can create a bucket that the fan-out misses. That
  bucket keeps the old policy until its next slow-path write.
- A client process follows the last stamp that it saw for the entity and resource, or the entity's
  flag when it has seen none. When that is wrong, the bucket's own stamp corrects it. The correction
  costs one write to refund the parent, or one more round trip to charge it.
- The repository methods behind the policy are required of every storage backend. They are not an
  optional capability ([ADR-109](109-backend-capability-matrix.md)).
- A v0.14 client ignores the minimum version. It decides by the entity's flag, and when it replaces
  a config item, the policy on that item is lost.
