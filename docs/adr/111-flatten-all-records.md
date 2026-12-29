# ADR-111: Every record is flat, with no nested `data` map

Status: Accepted

Records used to be stored in different shapes. Entities, limits, audit events and the version record
kept their fields in a nested map called `data`. Usage snapshots and stored limits had no such map,
and buckets had some of both. The code had to know each shape. Nor could one update both set the map
and add to a value in it, because DynamoDB refuses two paths that overlap (#168).

Now every record is flat. Each of its fields is a top-level attribute, and the code neither writes
nor reads the nested shape. A field can still have a map as its value, for example the `metadata` of
an entity and the `details` of an audit event.

## Considered Options

- **Convert the old records.** We did not, because the library was before 1.0.0, when a release may
  break stored data. A record of the nested shape has to be created again.

## Consequences

- Some fields have a name that DynamoDB reserves, such as `name`, `resource`, `action`, `timestamp`
  and `cascade`. An expression can use such a field only through an alias.
