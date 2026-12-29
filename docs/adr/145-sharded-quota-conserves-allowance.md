# ADR-145: A sharded quota conserves its allowance

Status: Accepted

A quota does not refill between resets ([ADR-137](137-reset-replaces-drip.md)). On a sharded entity
each shard holds a part of the period's allowance, so when the shard count doubles, the new shards
must be funded without creating or destroying allowance. The balances cannot say how. A shard
created after a reset is owed a share of its own, while a shard split off a sibling is owed only
what that sibling still holds, and both cases look the same in the tokens.

So a quota shard records the shard count that its current grant was sized at, its grant count. A
grant at count `g` on shard `i` covers every slot `j` where `j % g` equals `i % g`: the shard's own
slot, and those split off it later. Seeding adds a quota to a shard that exists without it. When a
quota is created or seeded on a shard of a sharded entity, the shard is funded by a move: it takes
up to one share from the sibling whose current grant covers its slot. It gets a fresh share only
when no such sibling exists. The aggregator funds the quota shards that it creates by the same rule,
and leaves a shard to the client when it cannot size the funding safely.

The [design note](https://github.com/zeroae/zae-limiter/blob/main/docs/plans/2026-09-28-quota-shard-grant-design.md)
has the model, the races and the numbers. Code and tests cite the rules below by label. `C` is the
quota's capacity in force and `S` is the shard count. A share is `C // S`.

- **I1.** Within a period, tokens only move between shards. New ones come only from a reset or a
  window roll, from a fresh share for a slot that no current grant covers, and from an operator's
  top-up, which adds exactly its amount ([ADR-149](149-reset-and-top-up.md)).
- **I2.** Within a period, the grants made by a reset, a roll or as a fresh share cover separate
  slots, so the shares that they stand for add up to at most `C`. A grant made by a move lies inside
  its donor's. R6 and R7 give the two exceptions.
- **I3.** A grant count is written when a grant is made, by a reset, roll, create or seed, and it is
  the count that the grant was sized at. The only other writes record the size of an old grant that
  has none recorded, and change nothing about that grant. The fast path never writes it.
- **I4.** A write that makes a grant on an existing item requires that the item's shard count has
  not risen since the grant was sized. A doubling that lands in between makes the write fail.
- **I5.** A move is atomic: the donor's debit and the receiving shard's credit are in one
  transaction. When the request itself is rejected, that transaction is still sent, with nothing
  consumed.
- **I6.** Only a sibling whose grant belongs to the current period may donate or cover a slot.
- **I7.** A quota shard's ceiling is `C` divided by its grant count, plus the shard's part of this
  period's top-ups. It is not `C // S`.
- **I8.** Within a period, and while `C` does not change, three amounts add up to `C` plus the
  period's top-ups: the tokens debited and not returned, the tokens that current grants still hold,
  and the shares still to be granted. Integer division can lower that total. R6 and R7 give the two
  cases that raise it. An operator's reset, or a collapse of the shards
  ([ADR-157](157-collapse-over-sharded-buckets.md)), ends the period early. When `C` is lowered
  during the period, a split bucket can keep more than the new quota until its next reset (#994).
- **R5.** A sibling that still stores the lower shard count after a doubling would reset at that
  count and cover a slot that another shard was granted. Its count is therefore raised before a
  fresh share is granted, and I4 stops a reset that a doubling overtakes. The raise also records the
  size of an old grant that has none recorded.
- **R6.** This label has two meanings. A client whose cached config is older than the quota creates
  a shard without it, and a later request seeds it by the rule above. It is also the first period
  after an upgrade from v0.14, whose items record no grant count. A doubling that raises such an
  item's shard count without recording the size of its grant makes the grant read as smaller than it
  was. A slot that the item still holds tokens for can then be granted again: at most one old share,
  once. The item's next reset records its grant.
- **R7.** This label has two meanings. A shard whose create lands after a doubling that it did not
  plan for is raised to the new count at once. In that period one new share can be granted twice,
  once. If the raise fails, this can repeat each period until a later raise reaches the shard. It is
  also how an item with no grant count is read: as granted at the shard count it stores. An item
  that holds more than one share at that count may have been granted at a smaller one. Whoever funds
  another shard from it, or records the size of that old grant, uses the count that its balance
  implies.

## Considered Options

- **Cut every sibling down to the new share, and give the new shard what was cut.** We did this
  (#587), and dropped it because it lost and created allowance. An unspent quota of 1000 fell to 187
  over a walk from 1 to 32 shards (#637). A slot that a sibling had been granted and had spent was
  granted again, which admitted 1250 and 1300 against 1000 (#642).
- **The full capacity on every shard.** Each shard could then admit the whole quota in every period.
- **Borrow from a sibling when a shard rejects.** An entity that is truly out would lose its
  rejection without a read. How a limit is divided over shards is still open in #477.
- **Record the unclaimed remainder with no item that holds it.** Two shards created at the same time
  would both claim it.
- **One allowance item per entity.** Every shard creation would write to that one item, which is the
  hot partition that sharding exists to avoid.

## Consequences

- Shards can be uneven until the next reset. A shard whose donor was spent starts with nothing, so a
  request can be rejected on it while another shard still holds tokens.
- A donor is often the busiest shard, so a move can lose to other writes. It is planned again once.
  After a second loss the slot gets 0, and so it does when the moves of a multi-resource acquire do
  not fit in one transaction ([ADR-148](148-multi-resource-acquire.md)). A shard that is stored with
  0 stays empty until the next reset or top-up.
- A rejected request can open a session window, when the transaction that carries its move is the
  one that starts the window ([ADR-139](139-duration-reset-windows.md)).
