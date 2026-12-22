"""Where a refund goes once its shard has been split (ADR-156, #857).

A raise from ``S`` to ``2S`` shards leaves each shard at most one new share of
its balance and moves the rest to the shard it splits off, ``i + S``
(``fill_instant.split``). A debit made before the raise is room in that
balance, so after the raise the room is wherever the raise put the tokens
around it: on the shard itself, or on a shard split from it. A return sent to
the shard alone finds it at its smaller share and is capped away.

Pure: which shards a return spans, in the order a raise fills them, and how
much each takes. ``Repository._return_after_raise`` reads the shards, turns the
plan into exact returns (ADR-155) and sends them together.
"""

from collections.abc import Mapping


def fill_order(source: int, old_count: int, count: int) -> list[int]:
    """The shards a debit made on ``source`` at ``old_count`` shards now spans.

    ``source`` first, then the shards split from it, in the order successive
    raises fill them. Each raise keeps a shard's balance up to its new share
    and moves only the excess to the shard it splits off, so everything a
    shard keeps, and splits again later, is full before the shard it gave to
    holds anything. That is the shards' offsets from ``source`` in bit-reversed
    order: 0, 4, 2, 6, 1, 5, 3, 7 across three doublings.

    A return filled in this order leaves every shard as the raises would have
    left it had the debit never been made. Only ``source`` when the two counts
    are not a number of doublings apart, or ``source`` is not a shard of
    ``old_count``.
    """
    if not 0 <= source < old_count or count % old_count:
        return [source]
    ratio = count // old_count
    if ratio < 2 or ratio & (ratio - 1):
        return [source]
    doublings = ratio.bit_length() - 1
    offsets = sorted(range(ratio), key=lambda k: int(f"{k:0{doublings}b}"[::-1], 2))
    return [source + offset * old_count for offset in offsets]


def plan_return(rooms: Mapping[int, int], source: int, owed: int, follows: int) -> dict[int, int]:
    """How much of one limit's return each shard takes.

    Every amount is in the fill instant's own units, so the plan is exact.
    ``rooms`` maps each shard that can take part of the return to the room it
    has, in fill order (:func:`fill_order`), ``source`` included. ``source``
    takes what its room holds. What is left, and at most ``follows`` of it (the
    caller's own debit: a release above it must not hand another shard tokens
    nobody took from the bucket), goes down the order. Whatever no other shard
    has room for stays with ``source``, where it is capped as any return is.

    Returns the amount per shard, ``source`` always among them; the amounts
    sum to ``owed``.
    """
    spill = min(max(0, owed - rooms[source]), follows)
    moved: dict[int, int] = {}
    for shard, room in rooms.items():
        if spill <= 0:
            break
        if shard == source:
            continue
        part = min(spill, room)
        if part > 0:
            moved[shard] = part
            spill -= part
    return {source: owed - sum(moved.values()), **moved}
