# ADR-136: Buckets on an entity's own limits never expire

Status: Accepted

DynamoDB deletes a bucket when its TTL runs out, which frees the storage of entities that never come
back. A bucket whose limits come from the entity's own config has no TTL, whether that config is for
one resource or for every resource (`_default_`). An operator chose those limits for that entity, and
a bucket that is deleted while the entity still owes tokens comes back full.

Every other bucket gets a TTL of seven times the time that its slowest limit needs to recover. For a
limit that drips, that is its time to fill from empty, at the slowest point of its schedule. For a
calendar quota, it is the period over which the resets repeat, such as a day or a month. For a
session quota, it is the length of the window. A limit that neither drips nor resets cannot be
created ([ADR-137](137-reset-replaces-drip.md)), so every limit has a time to recover.

A month counts as 31 days and a year as 366, because a bucket deleted too late costs a little storage
and one deleted too early comes back full. Seven is a balance between the two. It also leaves room
for a quota that can wait longer than one period, such as one that resets on the 31st.
`bucket_ttl_multiplier` changes the seven for the buckets that the repository writes, and 0 turns
their TTL off. The provisioner always uses seven.

## Considered Options

- **A TTL on buckets from an entity's `_default_` limits.** We did this, and dropped it because an
  operator chooses those limits as deliberately as limits for one resource. The storage it saved was
  negligible (#489).
- **A flat TTL of 24 hours.** We did this, and dropped it because a limit that needs more than a day
  to refill lost its bucket before the bucket was full.
- **No TTL, and a write to every affected bucket when a resource or system default changes.** We
  rejected this because one change can affect every bucket in the namespace. We later added those
  writes ([ADR-153](153-admission-contract-for-dripping-limits.md)), because a bucket in constant use
  could keep its old limits for good. The TTL stayed, to save storage and to replace a bucket that
  the writes missed.

## Consequences

- A bucket on an entity's own limits stays in the table when the entity never comes back. Deleting
  the entity removes it.
- Each shard of a bucket has its own TTL, so DynamoDB can delete one shard and keep the others. When
  that shard is created again, a limit that drips starts empty on it, not full
  ([ADR-156](156-dripping-shard-raises.md)).
