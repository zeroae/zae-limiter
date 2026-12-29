# ADR-114: One composite item holds all the limits of a bucket

Status: Accepted

Each limit used to have an item of its own. With limits `rpm` and `tpm`, an `acquire()` read two
bucket items and wrote two. Each further limit added one more of both. Several items can only be
written together in a transaction, and a transaction costs twice as much as plain writes.

Now one item holds all the limits an entity has on a resource. It is called a composite item. Each
limit has attributes named `b_<limit>_<field>`, for example for its capacity and its consumption.
The time of the last refill, `rf`, is one attribute that the limits share. A further limit makes the
item larger, but it adds no item to read or to write. Stored limits are kept the same way: the
limits of one config level are one composite item.

Two later decisions changed what is around this one and left it in place. A bucket that is split
into shards has one composite item for each shard ([ADR-133](133-client-shard-creation.md)). A
dripping limit stores a fill instant in place of its balance
([ADR-154](154-fill-instant-fast-path.md)).

## Considered Options

- **One item for each limit, changed with `UpdateItem` in place of `PutItem`.** That prevents lost
  updates, but the number of items stays the same.
- **The entity's own record inside the bucket item.** An entity has a bucket for each resource it
  uses, so its record would exist many times. A change to the record would have to be written to
  each copy, and the index that lists a parent's children would list a child once for each copy.
- **A nested map for each limit.** One update cannot set a map and add to a value in it
  ([ADR-111](111-flatten-all-records.md)).
