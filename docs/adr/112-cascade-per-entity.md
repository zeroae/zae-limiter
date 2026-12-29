# ADR-112: Cascade is stored for the entity, not passed to `acquire()`

Status: Accepted

An entity that cascades takes tokens from its parent too, in the same `acquire()`. Cascade used to be
an argument of `acquire()`. A caller that forgot it skipped the parent's limits without an error, and
two callers could treat the same entity differently.

Whether an entity cascades follows from its place in the hierarchy and not from a single request. So
the setting is stored with the entity. `create_entity()` takes it, the default is off, and
`acquire()` has no argument for it.

[ADR-146](146-per-resource-cascade-policy.md) later added a policy that can be set on a resource, or
on an entity for one resource or for all of them. The entity's own setting is what holds when none of
these policies is set. `create_entity()` sets it once, and only a policy can be changed later.

## Considered Options

- **Store the setting on the parent.** The child decides, so one parent can have children that
  cascade and children that do not.
- **More choices than on and off, such as "all ancestors".** An `acquire()` reaches the entity and
  its parent. It does not reach the parent of that parent, so there is no third case to name.
