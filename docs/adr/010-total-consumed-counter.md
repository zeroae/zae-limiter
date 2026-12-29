# ADR-010: Usage comes from a counter, not from the balance

Status: Accepted

The aggregator turns changes of a bucket into usage snapshots. It once took the old balance minus
the new one as the consumption. That is wrong when the bucket refills between the two. A limit of 10
million tokens a minute refills about 16,667 tokens in 100 ms, so a request for 1,000 tokens showed
up as minus 15,667 (#179).

So a bucket item has a counter of consumed tokens for each limit. Consumption adds to it, and a
release or a rollback subtracts from it. Refill does not change it. The aggregator takes the
difference between the counter in the new and in the old version of the item.

The counter is a top-level attribute and not in a map, so that one update can set the bucket's other
fields and add to the counter. In a map, the two document paths would overlap
([ADR-006](006-flat-schema-snapshots.md)).

## Considered Options

- **A separate record of consumption.** It would double the writes of a request.
- **Correct the balance for the refill between the two versions.** That needs the exact time of each
  refill and is easy to get wrong.

## Consequences

- The request that creates a bucket is missing from the snapshots, because the aggregator reads
  usage from updates of an item and not from its creation (#967).
