# ADR-006: A usage snapshot has no nested map

Status: Accepted

The aggregator adds consumption to a usage snapshot that may not exist yet. One atomic update should
create the snapshot when it is missing and add to its counters when it is there. DynamoDB refuses
such an update when the counters are inside a map. One expression cannot set a map and add to a
value in it, because the two document paths overlap (#168). So the fields and the counters of a
snapshot are top-level attributes of the item. [ADR-111](111-flatten-all-records.md) later removed
the nested `data` map from the other records that had one.

## Considered Options

- **Create the snapshot, then update it.** That takes two calls, and another run of the aggregator
  can write between them.
- **Conditional writes with retries.** They need more code and more writes for what one update does.

## Consequences

- A counter has the name of its limit and sits beside the snapshot's own fields. A limit with the
  name of such a field, for example `ttl` or `window`, gets no usage snapshots (#978).
