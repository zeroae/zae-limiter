# ADR-106: Changes to system and resource config are audited under `$` IDs

Status: Accepted

Every audit event is stored under an entity ID, but a change to the config of the system or of a
resource belongs to no entity. Its event is stored under `$SYSTEM` or under `$RESOURCE:<name>`, such
as `$RESOURCE:gpt-4`. An operator lists these events by passing that ID in place of an entity ID.
`create_entity()` refuses an ID that starts with `$`, so an entity created with it cannot have one of
these IDs.

## Considered Options

- **The same names without the `$`.** An entity can have the ID `SYSTEM`, and its events would mix
  with those of the system config.

## Consequences

- Audit events are read for one ID at a time. No call lists all config changes.
