# ADR-001: All records share one DynamoDB table

Status: Accepted

The limiter stores several kinds of records, such as entities, buckets, limits, audit events and
usage snapshots. With one table for each kind, an operator would have to set up and secure each of
them, and watch its cost. So all records share one table, billed per request. The key of a record
says which kind it is. Secondary indexes serve lookups that the table's own keys do not, such as the
children of an entity or the buckets of a resource.

Buckets once shared the partition key of their entity, so one busy entity could exceed what a
DynamoDB partition can take. A bucket now has its own partition key, and a busy bucket is split over
several ([ADR-133](133-client-shard-creation.md), [ADR-156](156-dripping-shard-raises.md)).

## Consequences

- The index over a resource's buckets copies the whole item. So DynamoDB makes and bills a second
  write, to that index, when a request changes a bucket (#979).
