# ADR-115: Writers add to a bucket's balance and do not replace it

Status: Accepted

A writer used to replace the whole bucket item. When two requests wrote at the same time, the second
replaced what the first had written. Tokens and part of the consumption counter were lost.

So a writer sends the change and not the result. DynamoDB's `ADD` lowers the balance and raises the
consumption counter, whatever another writer did in between. Refill is not written as time passes. A
reader works it out from `rf`, the time of the last refill, and a writer may store it only on the
condition that `rf` is still what it read. Of two writers that saw the same refill, one stores it
and the other's write fails.

Most requests are admitted by a single conditional write, with no read before it. A request that
this write cannot express takes one of the first three paths below. A lease that later corrects its
use or gives tokens back takes the fourth:

- Path 1, create. The first request on a bucket writes the whole item, on the condition that there
  is none yet. A check of the entity's own record is in the same transaction
  ([ADR-150](150-move-entity-to-new-parent.md)).
- Path 2, normal. After a read, one write adds the refill and takes the tokens, on the condition
  that `rf` is what was read.
- Path 3, retry. When path 2 fails because another writer was first, a second write takes the tokens
  and leaves the refill out. It needs no new read. Its condition is that the balance covers the
  request.
- Path 4, adjust. A correction or a refund is an `ADD` to an item that must exist. A correction may
  take the balance below zero. A refund that would lift it above the limit's ceiling also marks the
  item, and the next write of path 2 then trims the balance.

Two later decisions changed parts of this. A dripping limit stores a fill instant in place of a
balance ([ADR-154](154-fill-instant-fast-path.md)), and the writers of a fill instant follow
[ADR-155](155-fill-instant-writers.md). A soft limit is debited without a condition on its balance
([ADR-151](151-non-enforcing-limits.md)), so a request can take it below zero too.

What is said above about the balance, `rf` and path 3 now holds for quotas, where a reset takes the
place of refill. A request that loses path 2 on a dripping limit is decided again from the item as
it is now.

## Considered Options

- **Replace the item, with a version number as the lock.** The writer that loses would have to read
  the item again before it could take its tokens.
- **A refill time for each limit.** The condition of each write would grow with the number of
  limits. One time is enough, because path 2 writes the refill of all the bucket's limits at once.
- **`ADD` with no condition on `rf`.** Writers that read the same state would each add the same
  refill.
