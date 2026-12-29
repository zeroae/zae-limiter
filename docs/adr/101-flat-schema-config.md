# ADR-101: A level's limits are stored in one flat item

Status: Accepted

Limits can be set at four levels ([ADR-100](100-centralized-config.md)). The config of a level is
one item in the table, and each field of each limit is a top-level attribute of that item. Most
records at the time kept their fields inside one map named `data`. DynamoDB refuses an update that
creates a map and also changes a field inside it, because the two document paths overlap (#168). In
a flat item, one update can set a single field, such as `disabled`, whether or not the item exists
yet.

[ADR-111](111-flatten-all-records.md) later removed the `data` map from the other records too.
