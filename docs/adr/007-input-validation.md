# ADR-007: IDs and names that contain `#` are refused

Status: Accepted

The table's keys join their parts with `#`. An ID with a `#` in it could therefore form the key of
another record, and an entity ID often comes from outside, for example as an API key. So entity IDs,
resource names and limit names each have a pattern of allowed characters, and `#` is in none of
them. `create_entity()` and `acquire()` raise an error that names the field and the reason. A
`Limit` checks its own name when it is created.

## Considered Options

- **Escape the `#`.** Each reader and writer of a key would have to escape it in the same way, and
  the stored keys would be harder to read.

## Consequences

- The patterns also leave out characters that would do no harm. An entity ID with a `/` or a `+` is
  refused, so the caller has to encode it first.
- Some admin calls do not check the entity ID they are given. Examples are `set_limits()`,
  `delete_entity()` and the calls that disable or bypass an entity.
