# ADR-123: The table has all five local secondary indexes from the start

Status: Accepted

A local secondary index gives the items of one partition key a second sort order. DynamoDB allows a
table five of them, and they can be defined only when the table is created. After version 1.0.0 a
new index would mean that every user has to create the table again and move the data. So the
template defines all five now. Nothing in the library writes or reads them yet. An index costs
nothing as long as no item has its sort key.

The sort keys are `LSI1SK` to `LSI5SK`, and all are strings, so that one index can serve items of
different kinds. Indexes 1, 3 and 5 hold a copy of the whole item. Indexes 2 and 4 hold only its
keys (`KEYS_ONLY`). What an index holds cannot be changed later either, so there are some of each
kind to choose from.

## Considered Options

- **Global secondary indexes only.** They can be added at any time, and they fit a query across
  partition keys. A local index fits a query inside one partition key better, and that choice would
  be gone.
- **The same kind of copy in all five.** Whole items cost storage in each index that is used. Keys
  alone cost a second read in each query that needs another field.

## Consequences

- A table from before schema version 0.10.0 has to be created again to get the indexes.
- DynamoDB limits the items under one partition key to 10 GB in a table that has local secondary
  indexes. Their copies in the indexes count too.
