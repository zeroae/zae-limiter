# ADR-118: Limits resolve at four levels, one of them an entity-wide default

Status: Accepted

An operator often gives one entity, such as a premium customer, higher limits on every resource.
Without a level for that, the operator would have to repeat the same limits for each resource. So an
entity can have limits under the name `_default_`, which apply to every resource it has no limits of
its own for. `acquire(entity_id, resource)` looks for limits in this order:

1. the entity, for that resource
2. the entity, for every resource (`_default_`)
3. the resource
4. the system

The first level that has any limits supplies all of them. The levels are not merged, so an entity
whose own config has only `rpm` has no `tpm` limit, even when the resource has one.

## Considered Options

- **Three levels, with no entity-wide default.** We did this, and dropped it because an operator had
  to repeat an entity's limits for every resource.
- **Only the system and the entity.** Limits that differ by model are common. Without a resource
  level, every entity would have to repeat them.
- **A system level keyed by resource.** It would say the same thing as the resource level. The system
  level is the one default for everything.
