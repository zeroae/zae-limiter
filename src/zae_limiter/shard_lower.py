"""Collapsing an over-sharded bucket back to one shard (ADR-157, #747).

A bucket the pre-#745 aggregator walked past ``MAX_SHARD_COUNT`` (2048 seen)
admits almost nothing, and nothing lowered a ``shard_count``. The collapse is
three steps, all of them built here as pure functions on wire-format items:

1. **The flip** (:func:`plan_flip`): one ``UpdateItem`` on shard 0 that stores
   ``shard_count = 1`` under a *newer bucket generation* (``sgen``). Every
   client that learns the item learns the lower count (``_learn_shard_count``
   replaces a count on a newer generation only), and the guard every shard
   N>0 create carries on shard 0 (``schema.shard_guard_condition``) refuses
   to create a shard the count no longer covers. Shard 0's dripping limits are
   re-expressed from its share to the whole capacity keeping their balance, so
   nothing is minted; ``wcu`` starts full; each quota is reset the way
   ``reset_bucket`` resets it (an operator reset, ADR-149), starting a fresh
   period at one shard.
2. **The drain** (:func:`drain_delete`): every other shard is deleted, the
   item it held returned by the delete itself (``ALL_OLD``), conditioned on
   not carrying the flip's generation, so a shard a hot entity legitimately
   raised into existence afterwards is left alone.
3. **The fold** (:func:`fold_amounts`): the balance each drained shard's
   dripping limits held, evaluated at the flip's instant and no later (shard 0
   already earns refill at the full rate since the flip; counting a drained
   shard's refill after it would credit it twice), returned to shard 0 as an
   exact fill-instant return. A debt a drained shard still owes moves too, as
   a debit. A quota's balance on a drained shard is dropped: the flip's reset
   already granted the new period.

Pure: imports only ``schema``, ``schedule``, ``fill_instant``, ``fill_sync``
and ``shard_raise`` (the helpers that read a wire-format item).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import fill_instant, fill_sync, schedule, schema, shard_raise


def _n(value: int) -> dict[str, str]:
    return {"N": str(value)}


def _key(namespace_id: str, entity_id: str, resource: str, shard: int) -> dict[str, Any]:
    return {
        "PK": {"S": schema.pk_bucket(namespace_id, entity_id, resource, shard)},
        "SK": {"S": schema.sk_state()},
    }


def _number(item: dict[str, Any], attr: str) -> int | None:
    raw = item.get(attr, {}).get("N")
    return int(raw) if raw is not None else None


def stored_generation(item: dict[str, Any]) -> int:
    """The bucket generation ``item`` carries; 0, the oldest, when it has none."""
    return _number(item, schema.BUCKET_FIELD_SGEN) or 0


@dataclass(frozen=True)
class FlipPlan:
    """The flip's write: ``UpdateItem`` kwargs, the generation it stamps and its instant."""

    from_count: int
    sgen: int
    t_flip: int
    update: dict[str, Any]


def _quota_names(item: dict[str, Any]) -> list[str]:
    """Every quota on ``item``: a limit with a balance that does not drip (ADR-137)."""
    return [
        name
        for name in shard_raise.limit_names(item)
        if name != schema.WCU_LIMIT_NAME
        and not shard_raise._drips(item, name)
        and schema.bucket_attr(name, schema.BUCKET_FIELD_TK) in item
    ]


def plan_flip(
    table_name: str,
    namespace_id: str,
    entity_id: str,
    resource: str,
    item: dict[str, Any],
    now_ms: int,
) -> FlipPlan | None:
    """The write collapsing shard 0 (``item``, strongly consistent) to one shard.

    None when the item already stores a count of 1 (nothing to flip).

    ``shard_count = 1`` and ``sgen = max(now, stored + 1)`` are stamped
    together with ``xi = t_flip``; every dripping limit is re-expressed at
    ``t_flip`` from its share at the stored count to the whole capacity, its
    balance kept (``shard_raise._fill_at``, one count down); ``wcu`` is made
    full; each quota is reset (calendar: its full effective capacity,
    ``gc = 1``, ``rn`` bumped, ``tu`` dropped; session: its window ended and
    applied, ``wtc`` dropped), and ``vu = 0`` sends the next acquire through
    one materialising pass. ``collapsed_from`` records the generation the flip
    replaced, so a refund of a debit shard 0 took before it can still land
    (#858). Pinned on everything read: ``shard_count``,
    ``sgen``, ``xi``, ``rf``, each fill instant (or the ``tk`` a pre-v0.18
    item stores) with its ``cp`` / ``ra`` / ``rp`` / ``sched``, and a live
    raise marker (``schema.raise_guard``) cancels it. Positional tokens
    (#634): ``#sc`` / ``:sc`` / ``:scr``, ``#sg`` / ``:sg`` / ``:sgr``, ``#sgo`` / ``:sgo``,
    ``#xi`` / ``:xi`` / ``:xir``, ``#rf`` / ``:rf`` / ``:rfr``, ``#vu``,
    ``#f{k}`` / ``:f{k}`` / ``:fb{k}`` and ``#c{f}{k}`` per dripping limit,
    ``#q{f}{m}`` / ``:q{f}{m}`` per quota.
    """
    from_count = shard_raise.stored_count(item)
    if from_count <= 1:
        return None
    t_flip = max(now_ms, shard_raise._expressed_at(item))
    new_gen = max(now_ms, stored_generation(item) + 1)

    names: dict[str, str] = {
        "#sc": "shard_count",
        "#sg": schema.BUCKET_FIELD_SGEN,
        "#xi": schema.BUCKET_FIELD_XI,
    }
    values: dict[str, Any] = {
        ":sc": _n(1),
        ":sg": _n(new_gen),
        ":xi": _n(t_flip),
        ":sgo": _n(stored_generation(item)),
    }
    names["#sgo"] = schema.BUCKET_FIELD_COLLAPSED_FROM
    sets = ["#sc = :sc", "#sg = :sg", "#xi = :xi", "#sgo = :sgo"]
    removes: list[str] = []
    guard, guard_names, guard_values = schema.raise_guard(now_ms)
    names.update(guard_names)
    values.update(guard_values)
    conditions = ["attribute_exists(PK)", guard]

    def pin(token: str, attr: str, read: dict[str, Any] | None, alias: str) -> None:
        names[f"#{token}"] = attr
        if read is None:
            conditions.append(f"attribute_not_exists(#{token})")
        else:
            values[f":{alias}"] = read
            conditions.append(f"#{token} = :{alias}")

    # The count, generation and instant this was planned from (a count above 1
    # is always stored).
    values[":scr"] = item["shard_count"]
    conditions.append("#sc = :scr")
    pin("sg", schema.BUCKET_FIELD_SGEN, item.get(schema.BUCKET_FIELD_SGEN), "sgr")
    pin("xi", schema.BUCKET_FIELD_XI, item.get(schema.BUCKET_FIELD_XI), "xir")

    k = 0
    for name in shard_raise.limit_names(item):
        if not shard_raise._drips(item, name):
            continue
        is_wcu = name == schema.WCU_LIMIT_NAME
        filled = shard_raise._fill_at(item, name, t_flip, 1)
        if filled is None:
            continue
        z, params = filled
        fi_attr = schema.bucket_attr(name, schema.BUCKET_FIELD_FI)
        names[f"#f{k}"] = fi_attr
        # The partition's own budget starts full; every other limit keeps its
        # balance at the whole capacity (the share it had, now the share).
        values[f":f{k}"] = _n(fill_instant.created_full(t_flip, params) if is_wcu else z)
        sets.append(f"#f{k} = :f{k}")
        stored_fi = item.get(fi_attr)
        if stored_fi is not None:
            if not is_wcu:
                values[f":fb{k}"] = stored_fi
                conditions.append(f"#f{k} = :fb{k}")
        else:
            tk_attr = schema.bucket_attr(name, schema.BUCKET_FIELD_TK)
            names[f"#t{k}"] = tk_attr
            if not is_wcu:
                values[f":tb{k}"] = item[tk_attr]
                conditions.append(f"attribute_not_exists(#f{k}) AND #t{k} = :tb{k}")
            removes.append(f"#t{k}")
        if not is_wcu:
            for token, field in (
                ("cc", schema.BUCKET_FIELD_CP),
                ("ca", schema.BUCKET_FIELD_RA),
                ("cr", schema.BUCKET_FIELD_RP),
                ("ch", schema.BUCKET_FIELD_SCHED),
            ):
                attr = schema.bucket_attr(name, field)
                names[f"#{token}{k}"] = attr
                if attr in item:
                    values[f":{token}{k}"] = item[attr]
                    conditions.append(f"#{token}{k} = :{token}{k}")
                else:
                    conditions.append(f"attribute_not_exists(#{token}{k})")
        k += 1

    quotas = _quota_names(item)
    for m, name in enumerate(quotas):
        window = _number(item, schema.bucket_attr(name, schema.BUCKET_FIELD_RSA))
        removes.append(f"#qu{m}")
        names[f"#qu{m}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_TU)
        if window is not None:
            # Session quota (ADR-139): the window is ended and marked applied,
            # so the next opener restores the full share at one shard
            # (ADR-149's reset of a session quota; `tk` and `gc` are left to it).
            names[f"#qs{m}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_WS)
            names[f"#qa{m}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_WA)
            names[f"#qc{m}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_WTC)
            values[f":qs{m}"] = _n(t_flip - window * 1000)
            sets.append(f"#qs{m} = :qs{m}")
            sets.append(f"#qa{m} = :qs{m}")
            removes.append(f"#qc{m}")
            continue
        # Calendar quota: a new period at one shard, the whole effective capacity.
        names[f"#qt{m}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_TK)
        names[f"#qg{m}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_GC)
        names[f"#qn{m}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_RN)
        cp = _number(item, schema.bucket_attr(name, schema.BUCKET_FIELD_CP)) or 0
        rp = _number(item, schema.bucket_attr(name, schema.BUCKET_FIELD_RP)) or 1000
        try:
            capacity = schedule.effective_params(
                cp, 0, rp, fill_sync.limit_schedule(item, name), t_flip
            )[0]
        except ValueError:
            capacity = cp  # an undecodable stored schedule: the base capacity
        values[f":qt{m}"] = _n(capacity)
        values[f":qg{m}"] = _n(1)
        values[f":qn{m}"] = _n(1)
        sets.append(f"#qt{m} = :qt{m}")
        sets.append(f"#qg{m} = :qg{m}")
        # `rn` counts operator resets (a refund of an earlier period's debit
        # must see the period moved): an `ADD`, in its own clause below.

    if quotas:
        # `rf` moves strictly forward past what was read, so a writer locked
        # on it (an aggregator refill of a stale image) loses; `vu = 0` sends
        # the next acquire through one materialising pass.
        names["#rf"] = schema.BUCKET_FIELD_RF
        names["#vu"] = schema.BUCKET_FIELD_VU
        rf = _number(item, schema.BUCKET_FIELD_RF)
        values[":rf"] = _n(max(t_flip, (rf or 0) + 1))
        sets.append("#rf = :rf")
        sets.append("#vu = :vz")
        values[":vz"] = _n(0)
        if rf is not None:
            values[":rfr"] = _n(rf)
            conditions.append("#rf = :rfr")
        else:
            conditions.append("attribute_not_exists(#rf)")

    adds = [
        f"#qn{m} :qn{m}"
        for m, name in enumerate(quotas)
        if _number(item, schema.bucket_attr(name, schema.BUCKET_FIELD_RSA)) is None
    ]
    expression = f"SET {', '.join(sets)}"
    if removes:
        expression += f" REMOVE {', '.join(removes)}"
    if adds:
        expression += f" ADD {', '.join(adds)}"
    return FlipPlan(
        from_count=from_count,
        sgen=new_gen,
        t_flip=t_flip,
        update={
            "TableName": table_name,
            "Key": _key(namespace_id, entity_id, resource, 0),
            "UpdateExpression": expression,
            "ConditionExpression": " AND ".join(conditions),
            "ExpressionAttributeNames": names,
            "ExpressionAttributeValues": values,
        },
    )


def drain_delete(
    table_name: str,
    namespace_id: str,
    entity_id: str,
    resource: str,
    shard: int,
    sgen: int,
    now_ms: int,
) -> dict[str, Any]:
    """``DeleteItem`` kwargs removing one shard N>0 the flip left behind.

    Conditioned on the shard not carrying the flip's generation or a later one
    (a shard raised into existence after the flip is the new bucket's, S4) and
    on no live raise marker (``schema.raise_guard``); the item it held comes
    back as ``ALL_OLD``, on success and on a failed condition alike. A shard
    that does not exist deletes harmlessly and returns no image.
    """
    guard, guard_names, guard_values = schema.raise_guard(now_ms)
    return {
        "TableName": table_name,
        "Key": _key(namespace_id, entity_id, resource, shard),
        "ConditionExpression": f"(attribute_not_exists(#dg) OR #dg < :dg) AND {guard}",
        "ExpressionAttributeNames": {"#dg": schema.BUCKET_FIELD_SGEN, **guard_names},
        "ExpressionAttributeValues": {":dg": _n(sgen), **guard_values},
        "ReturnValues": "ALL_OLD",
        "ReturnValuesOnConditionCheckFailure": "ALL_OLD",
    }


def orphaned_at(image: dict[str, Any], prior_gen: int, t_flip: int) -> int:
    """The instant shard 0 took over the refill of the drained shard ``image``.

    ``prior_gen`` is the generation shard 0 stored when this call read it. A
    shard of an older one was left behind by an earlier collapse that stopped:
    shard 0 has earned its refill since *that* flip, whose instant is the
    generation it stamped. Any other shard is orphaned by this call's flip.
    """
    return prior_gen if stored_generation(image) < prior_gen else t_flip


def fold_amounts(image: dict[str, Any], orphaned_ms: int, now_ms: int) -> dict[str, int]:
    """Per dripping limit, the millitokens to move off a drained shard (signed).

    A **balance** is what the shard held at ``max(orphaned_ms, xi)``: every
    debit it took up to its delete is in ``image`` (its fill instant), and
    refill since it was orphaned is shard 0's, so counting it would mint it
    twice. At most the shard's share (the balance of a fill instant never
    exceeds it). A **debt** (negative) is what the shard still owes at
    ``now_ms``, not what it owed then: a shard that kept spending its refill
    since an old flip reads as owing all of it at that instant, and charging
    that would lock the entity out. ``wcu`` is the partition's own budget and
    is never folded. A quota is dropped.
    """
    at = max(orphaned_ms, shard_raise._expressed_at(image))
    own = shard_raise.stored_count(image)
    folded: dict[str, int] = {}
    for name in shard_raise.limit_names(image):
        if name == schema.WCU_LIMIT_NAME or not shard_raise._drips(image, name):
            continue
        filled = shard_raise._fill_at(image, name, at, own)
        if filled is None:
            continue
        z, params = filled
        balance = fill_instant.balance_milli(z, at, params)
        if balance <= 0:
            later = max(now_ms, at)
            owed = shard_raise._fill_at(image, name, later, own)
            assert owed is not None  # the same parameters, read at a later instant
            balance = min(0, fill_instant.balance_milli(owed[0], later, owed[1]))
        if balance:
            folded[name] = balance
    return folded
