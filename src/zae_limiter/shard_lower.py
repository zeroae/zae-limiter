"""Collapsing an over-sharded bucket back to one shard (ADR-157, #747, #859).

A bucket the pre-#745 aggregator walked past ``MAX_SHARD_COUNT`` (2048 seen)
admits almost nothing, and nothing lowered a ``shard_count``. The collapse is
three steps, all of them built here as pure functions on wire-format items:

1. **The fence and the flip** (:func:`fence_batch`, :func:`plan_flip`): every
   other shard is stamped with a raise marker that never lapses
   (``schema.COLLAPSE_FENCE``), so no write that moves a balance can land on
   it again, in the same transaction as the ``Update`` on shard 0 that stores
   ``shard_count = 1`` under a *newer bucket generation* (``sgen``). A bucket
   with more siblings than one transaction holds closes shard 0 first
   (:func:`close_root`), fences the siblings in batches, each checked against
   the closed shard 0, and flips last. Every client that learns the item
   learns the lower count (``_learn_shard_count`` replaces a count on a newer
   generation only), and the guard every shard N>0 create carries on shard 0
   (``schema.shard_guard_condition``) refuses to create a shard the count no
   longer covers. Shard 0's dripping limits are re-expressed from its share to
   the whole capacity keeping their balance, so nothing is minted; ``wcu``
   starts full; each quota is reset the way ``reset_bucket`` resets it (an
   operator reset, ADR-149), starting a fresh period at one shard. The flip
   records the count it replaced (``drain_count``) and its instant
   (``drain_at``) until the drain is done, so a re-run finds every retired
   shard by key.
2. **The drain and the fold** (:func:`drain_delete`, :func:`fold_amounts`,
   :func:`fold_update`): one transaction deletes a batch of retired shards,
   each pinned on the image its balance was read from, and moves what their
   dripping limits held (or owe) onto shard 0. Deleted and folded together or
   not at all, so a collapse stopped anywhere, or one whose reply is lost,
   neither loses a balance nor applies one twice. A quota's balance on a
   retired shard is dropped: the flip's reset already granted the new period.

Pure: imports only ``schema``, ``schedule``, ``fill_instant``, ``fill_sync``
and ``shard_raise`` (the helpers that read a wire-format item).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import fill_instant, fill_sync, schedule, schema, shard_raise

#: Siblings one fence transaction closes: with shard 0's own action it stays
#: well inside DynamoDB's 100 actions a transaction.
FENCE_BATCH = 64

#: DynamoDB's limit on one expression, in bytes.
MAX_EXPRESSION_BYTES = 4096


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
    """The flip's ``Update``, the generation it stamps and its instant."""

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
    """The ``Update`` collapsing shard 0 (``item``, strongly consistent) to one shard.

    None when the item already stores a count of 1 (nothing to flip). It rides
    in a transaction with the fences of the siblings it retires
    (:func:`fence_batch`). On an ``item`` a collapse has closed
    (:func:`close_root`) it requires that fence and removes it.

    ``shard_count = 1`` and ``sgen = max(now, stored + 1)`` are stamped
    together with ``xi = t_flip``; every dripping limit is re-expressed at
    ``t_flip`` from its share at the stored count to the whole capacity, its
    balance kept (``shard_raise._fill_at``, one count down); ``wcu`` is made
    full; each quota is reset (calendar: its full effective capacity,
    ``gc = 1``, ``rn`` bumped, ``tu`` dropped; session: its window ended and
    applied, ``wtc`` dropped), and ``vu = 0`` sends the next acquire through
    one materialising pass. ``collapsed_from`` records the generation the flip
    replaced, so a refund of a debit the bucket took before it can still land
    (#858, #859); ``drain_count`` and ``drain_at`` record the count replaced
    and ``t_flip`` until the drain is done. Pinned on everything read:
    ``shard_count``, ``sgen``, ``xi``, ``rf``, each fill instant (or the
    ``tk`` a pre-v0.18 item stores) with its ``cp`` / ``ra`` / ``rp`` /
    ``sched``, and a live raise marker (``schema.raise_guard``) cancels it.
    Positional tokens (#634): ``#sc`` / ``:sc`` / ``:scr``, ``#sg`` / ``:sg`` /
    ``:sgr``, ``#sgo`` / ``:sgo``, ``#dc`` / ``:dc``, ``#da``,
    ``#xi`` / ``:xi`` / ``:xir``, ``#rf`` / ``:rf`` / ``:rfr``, ``#vu``,
    ``#f{k}`` / ``:f{k}`` / ``:fb{k}`` and ``#c{f}{k}`` per dripping limit,
    ``#q{f}{m}`` / ``:q{f}{m}`` per quota.
    """
    from_count = shard_raise.stored_count(item)
    if from_count <= 1:
        return None
    t_flip = max(now_ms, shard_raise._expressed_at(item))
    prior_gen = stored_generation(item)
    new_gen = max(now_ms, prior_gen + 1)
    # Shards an earlier collapse retired and did not delete are still found by
    # key: the larger count stands until a drain finishes.
    drain_count = max(from_count, _number(item, schema.BUCKET_FIELD_DRAIN_COUNT) or 0)

    names: dict[str, str] = {
        "#sc": "shard_count",
        "#sg": schema.BUCKET_FIELD_SGEN,
        "#xi": schema.BUCKET_FIELD_XI,
        "#sgo": schema.BUCKET_FIELD_COLLAPSED_FROM,
        "#dc": schema.BUCKET_FIELD_DRAIN_COUNT,
        "#da": schema.BUCKET_FIELD_DRAIN_AT,
    }
    values: dict[str, Any] = {
        ":sc": _n(1),
        ":sg": _n(new_gen),
        ":xi": _n(t_flip),
        ":sgo": _n(prior_gen),
        ":dc": _n(drain_count),
    }
    sets = ["#sc = :sc", "#sg = :sg", "#xi = :xi", "#sgo = :sgo", "#dc = :dc", "#da = :xi"]
    removes: list[str] = []
    if schema.collapse_fenced(item):
        # Closed by this collapse (`close_root`): nothing has moved the item
        # since, and the flip reopens it.
        names["#rx"] = schema.BUCKET_FIELD_RAISE
        values[":hold"] = _n(schema.COLLAPSE_FENCE)
        guard = "#rx = :hold"
        removes.append("#rx")
    else:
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


def _root_pin(item: dict[str, Any], names: dict[str, str], values: dict[str, Any]) -> str:
    """The condition that shard 0 is still closed at the count and generation ``item`` read."""
    names.update(
        {"#rx": schema.BUCKET_FIELD_RAISE, "#sc": "shard_count", "#sg": schema.BUCKET_FIELD_SGEN}
    )
    values[":hold"] = _n(schema.COLLAPSE_FENCE)
    values[":scr"] = item["shard_count"]
    stored = item.get(schema.BUCKET_FIELD_SGEN)
    if stored is None:
        generation = "attribute_not_exists(#sg)"
    else:
        values[":sgr"] = stored
        generation = "#sg = :sgr"
    return f"#sc = :scr AND {generation}"


def close_root(table_name: str, item: dict[str, Any], now_ms: int) -> dict[str, Any]:
    """``UpdateItem`` kwargs closing shard 0 (``item``) for a collapse in batches.

    Stamps the fence on shard 0, which every write that moves a balance or the
    shard count refuses, and every shard create with them (its guard on shard
    0 refuses a live marker). So from here to the flip no shard of the bucket
    is created, and the siblings are fenced a batch at a time with nothing
    appearing behind the walk. Conditioned on the count and generation read
    and on no live raise marker; one a collapse left is accepted, so a re-run
    resumes. A stamp: sending it twice changes nothing.
    """
    guard, names, values = schema.raise_guard(now_ms)
    pin = _root_pin(item, names, values)
    return {
        "TableName": table_name,
        "Key": {"PK": item["PK"], "SK": item["SK"]},
        "UpdateExpression": "SET #rx = :hold",
        "ConditionExpression": f"attribute_exists(PK) AND {pin} AND ({guard} OR #rx = :hold)",
        "ExpressionAttributeNames": names,
        "ExpressionAttributeValues": values,
    }


def fence_batch(
    table_name: str,
    root: dict[str, Any],
    keys: list[dict[str, Any]],
    images: dict[str, dict[str, Any]],
    *,
    flip: dict[str, Any] | None,
    now_ms: int,
) -> list[dict[str, Any]]:
    """The transaction retiring one batch of siblings: ``TransactWriteItems`` actions.

    ``root`` is shard 0 as read, ``keys`` the batch's slots and ``images``
    what a strongly consistent read found at them, by ``PK``. Each sibling of
    shard 0's generation or an older one is fenced
    (``SET rx = COLLAPSE_FENCE``), unless it already is. The fence is refused
    while a raise holds the sibling.

    With ``flip`` (the flip's ``Update``, :func:`plan_flip`) that is the first
    action, so the siblings stop taking writes in the transaction that makes
    shard 0 the whole bucket, and a slot read as absent is checked absent: a
    create that landed after the read cancels the transaction rather than
    leave an unfenced shard behind. Without it (a walk in batches), the first
    action checks shard 0 is still closed by :func:`close_root` at the count
    and generation read; nothing is created while it is, so absent slots need
    no check. Empty when there is nothing to fence and no flip to send.
    """
    prior_gen = stored_generation(root)
    actions: list[dict[str, Any]] = []
    for key in keys:
        image = images.get(key["PK"]["S"])
        if image is None:
            if flip is not None:
                actions.append(
                    {
                        "ConditionCheck": {
                            "TableName": table_name,
                            "Key": key,
                            "ConditionExpression": "attribute_not_exists(PK)",
                        }
                    }
                )
            continue
        if schema.collapse_fenced(image) or stored_generation(image) > prior_gen:
            continue
        actions.append(
            {
                "Update": {
                    "TableName": table_name,
                    "Key": key,
                    "UpdateExpression": "SET #rx = :hold",
                    "ConditionExpression": (
                        "attribute_exists(PK) AND (attribute_not_exists(#g) OR #g <= :g)"
                        " AND (attribute_not_exists(#rx) OR #rx <= :now)"
                    ),
                    "ExpressionAttributeNames": {
                        "#g": schema.BUCKET_FIELD_SGEN,
                        "#rx": schema.BUCKET_FIELD_RAISE,
                    },
                    "ExpressionAttributeValues": {
                        ":g": _n(prior_gen),
                        ":now": _n(now_ms),
                        ":hold": _n(schema.COLLAPSE_FENCE),
                    },
                }
            }
        )
    if flip is not None:
        return [{"Update": flip}, *actions]
    if not actions:
        return []
    names: dict[str, str] = {}
    values: dict[str, Any] = {}
    pin = _root_pin(root, names, values)
    check = {
        "ConditionCheck": {
            "TableName": table_name,
            "Key": {"PK": root["PK"], "SK": root["SK"]},
            "ConditionExpression": f"{pin} AND #rx = :hold",
            "ExpressionAttributeNames": names,
            "ExpressionAttributeValues": values,
        }
    }
    return [check, *actions]


def retired_by(image: dict[str, Any], sgen: int) -> bool:
    """Whether shard N>0 ``image`` belongs to a bucket generation before ``sgen``.

    A collapse stamping ``sgen`` on shard 0 retires exactly those. A shard
    carrying ``sgen`` or a later generation was raised into existence after
    the flip: it is the new bucket's and is left alone. An item with no
    ``sgen`` (written before v0.19.0) is of the oldest generation.
    """
    return schema.BUCKET_FIELD_SGEN not in image or stored_generation(image) < sgen


def _folded_names(image: dict[str, Any]) -> list[str]:
    """The limits on shard N>0 ``image`` a drain folds: every dripping one but ``wcu``."""
    return [
        name
        for name in shard_raise.limit_names(image)
        if name != schema.WCU_LIMIT_NAME and shard_raise._drips(image, name)
    ]


def drain_delete(
    table_name: str,
    image: dict[str, Any],
    sgen: int,
    now_ms: int,
) -> dict[str, Any]:
    """``Delete`` kwargs removing the retired shard ``image``, as it was read.

    It rides in the transaction that folds the shard's balance onto shard 0,
    so it must delete exactly the item the balance was computed from: it is
    pinned on the item existing, on a generation before ``sgen``
    (:func:`retired_by`), on the marker read (the collapse's fence, or none:
    a live raise marker cancels it) and on everything :func:`fold_amounts`
    reads: each folded limit's fill instant (or the ``tk`` a pre-v0.18 item
    stores, with the item's ``rf``) and its ``cp`` / ``ra`` / ``rp`` /
    ``sched``, and the item's
    ``xi``, ``shard_count``, ``sgen``, ``sched`` and ``sched_tz``. A shard
    that is gone cancels the transaction: another run has already deleted it
    and moved its balance. Positional tokens (#634): ``#dg`` / ``:dg``,
    ``#rx`` / ``:rxt`` / ``:hold``, ``#p{i}`` / ``:p{i}``.
    """
    guard, names, values = schema.raise_guard(now_ms)
    names["#dg"] = schema.BUCKET_FIELD_SGEN
    values[":dg"] = _n(sgen)
    conditions = ["attribute_exists(PK)", "(attribute_not_exists(#dg) OR #dg < :dg)"]
    if schema.collapse_fenced(image):
        values[":hold"] = _n(schema.COLLAPSE_FENCE)
        del values[":rxt"]
        conditions.append("#rx = :hold")
    else:
        conditions.append(guard)
    pinned = [
        schema.BUCKET_FIELD_XI,
        "shard_count",
        schema.BUCKET_FIELD_SGEN,
        schema.BUCKET_FIELD_SCHED,
        schema.BUCKET_FIELD_SCHED_TZ,
    ]
    for name in _folded_names(image):
        fi_attr = schema.bucket_attr(name, schema.BUCKET_FIELD_FI)
        pinned.append(fi_attr)
        if fi_attr not in image:
            # A pre-v0.18 balance: an amount as of the item's `rf`.
            pinned.append(schema.bucket_attr(name, schema.BUCKET_FIELD_TK))
            if schema.BUCKET_FIELD_RF not in pinned:
                pinned.append(schema.BUCKET_FIELD_RF)
        pinned.extend(
            schema.bucket_attr(name, field)
            for field in (
                schema.BUCKET_FIELD_CP,
                schema.BUCKET_FIELD_RA,
                schema.BUCKET_FIELD_RP,
                schema.BUCKET_FIELD_SCHED,
            )
        )
    for i, attr in enumerate(pinned):
        names[f"#p{i}"] = attr
        if attr in image:
            values[f":p{i}"] = image[attr]
            conditions.append(f"#p{i} = :p{i}")
        else:
            conditions.append(f"attribute_not_exists(#p{i})")
    return {
        "TableName": table_name,
        "Key": {"PK": image["PK"], "SK": image["SK"]},
        "ConditionExpression": " AND ".join(conditions),
        "ExpressionAttributeNames": names,
        "ExpressionAttributeValues": values,
    }


def orphaned_at(image: dict[str, Any], prior_gen: int, t_flip: int) -> int:
    """The instant shard 0 took over the refill of the retired shard ``image``.

    ``prior_gen`` is the generation the flip replaced and ``t_flip`` its
    instant. A shard of an older generation was left behind by an earlier
    collapse that stopped: shard 0 has earned its refill since *that* flip,
    whose instant is the generation it stamped. Any other shard is orphaned by
    this flip.
    """
    return prior_gen if stored_generation(image) < prior_gen else t_flip


def fold_amounts(image: dict[str, Any], orphaned_ms: int, now_ms: int) -> dict[str, int]:
    """Per dripping limit, the millitokens to move off a retired shard (signed).

    What the shard held at ``max(orphaned_ms, xi)``, a balance or a debt
    (negative): every debit it took is in ``image`` (its fill instant), and
    refill since it was orphaned is shard 0's, so counting it would mint it
    twice. A balance is at most the shard's share (the balance of a fill
    instant never exceeds it). A fenced shard took no write after the flip, so
    the amount is exact whenever the drain runs.

    A shard with no fence (a stray beside a bucket nobody collapsed through
    this protocol) may have been spent from since: its debt is what it still
    owes at ``now_ms``, not what it owed then, since a shard that kept spending
    its refill reads as owing all of it at the earlier instant, and charging
    that would lock the entity out.

    ``wcu`` is the partition's own budget and is never folded. A quota is
    dropped.
    """
    at = max(orphaned_ms, shard_raise._expressed_at(image))
    own = shard_raise.stored_count(image)
    fenced = schema.collapse_fenced(image)
    folded: dict[str, int] = {}
    for name in _folded_names(image):
        filled = shard_raise._fill_at(image, name, at, own)
        if filled is None:
            continue
        z, params = filled
        balance = fill_instant.balance_milli(z, at, params)
        if balance <= 0 and not fenced:
            later = max(now_ms, at)
            owed = shard_raise._fill_at(image, name, later, own)
            assert owed is not None  # the same parameters, read at a later instant
            balance = min(0, fill_instant.balance_milli(owed[0], later, owed[1]))
        if balance:
            folded[name] = balance
    return folded


def refilled_since(
    root: dict[str, Any],
    images: list[dict[str, Any]],
    name: str,
    since_ms: int,
    now_ms: int,
) -> int | None:
    """Millitokens of ``name`` refilled from ``since_ms`` to ``now_ms``, rounded up.

    None when it cannot be told from the items: shard 0 (``root``) and a
    retired shard in ``images`` store different parameters or schedules for
    the limit (they were changed since the shard was closed, at a rate nothing
    records), or one of its schedule's boundaries fell in between.
    """
    if now_ms <= since_ms:
        return 0
    pinned = [
        *(
            schema.bucket_attr(name, field)
            for field in (
                schema.BUCKET_FIELD_CP,
                schema.BUCKET_FIELD_RA,
                schema.BUCKET_FIELD_RP,
                schema.BUCKET_FIELD_SCHED,
            )
        ),
        schema.BUCKET_FIELD_SCHED,
        schema.BUCKET_FIELD_SCHED_TZ,
    ]
    held = [image for image in images if name in _folded_names(image)]
    if not held or any(image.get(attr) != root.get(attr) for image in held for attr in pinned):
        return None
    cp, ra, rp = (int(root[attr]["N"]) for attr in pinned[:3])
    sched = fill_sync.limit_schedule(root, name)
    if sched:
        boundary = schedule.next_boundary(sched, now_ms=since_ms)
        if boundary is not None and boundary <= now_ms:
            return None
    params = fill_instant.params_at(since_ms, cp, ra, rp, sched, 1)
    moved = fill_instant.stamp(now_ms, params) - fill_instant.stamp(since_ms, params)
    return -(-moved // params.units_per_milli)


def without_refill(
    root: dict[str, Any],
    images: list[dict[str, Any]],
    totals: dict[str, int],
    since_ms: int,
    now_ms: int,
    forgone: dict[str, int],
) -> tuple[dict[str, int], dict[str, int]]:
    """``totals`` less the refill shard 0 has earned in the retired shards' place.

    Shard 0 took the whole rate at the flip, against the whole capacity, while
    the retired shards' balances waited outside it. One bucket holding both
    would have stopped refilling at its capacity sooner, so a balance moved
    late could sit on top of refill it would have displaced: 500 and 499 with
    the fold a minute after the flip admitted 1000 and then 499 more. How much
    was displaced depends on what shard 0 spent meanwhile, which nothing
    records, but it is never more than the refill since ``since_ms`` (the
    instant the shards were orphaned). So a balance moves less that refill
    (:func:`refilled_since`), a lower bound that cannot over-admit: exact when
    the drain follows the flip at once, and nothing of a balance moves once a
    whole capacity has refilled, or when the refill cannot be told.

    ``forgone`` is what earlier transactions of this run already gave up per
    limit: the refill is taken once across them, not once each. A debt is
    moved whole. Returns the amounts to move and what each limit gives up
    here.
    """
    moved: dict[str, int] = {}
    given_up: dict[str, int] = {}
    for name, milli in totals.items():
        if milli > 0:
            refilled = refilled_since(root, images, name, since_ms, now_ms)
            owed = milli if refilled is None else max(0, refilled - forgone.get(name, 0))
            given_up[name] = min(milli, owed)
            milli -= given_up[name]
        if milli:
            moved[name] = milli
    return moved, given_up


def collapse_fits(
    table_name: str, root: dict[str, Any], images: list[dict[str, Any]], now_ms: int
) -> bool:
    """Whether a collapse's drain writes fit DynamoDB's expression limit.

    Asked before the first write, beside the flip's own check: a refusal after
    the fence would leave the bucket closed by a marker that never lapses,
    with no run able to finish. ``root`` is shard 0 and ``images`` its
    siblings as read. Their deletes are built as the drain builds them, and
    the fold as it would be with every dripping limit of shard 0 moving, in
    each direction.
    """
    sgen = stored_generation(root) + 1
    after = dict(root)
    after[schema.BUCKET_FIELD_XI] = _n(now_ms)
    names = _folded_names(root)
    for name in names:
        # The flip leaves every dripping limit as a fill instant.
        after.setdefault(schema.bucket_attr(name, schema.BUCKET_FIELD_FI), _n(now_ms))
    writes = [drain_delete(table_name, image, sgen, now_ms) for image in images]
    for sign in (1, -1):
        fold = fold_update(table_name, after, dict.fromkeys(names, sign), now_ms, now_ms)
        if fold is not None:
            writes.extend(fold.values())
    return not any(oversized(write) for write in writes)


def fold_update(
    table_name: str,
    root: dict[str, Any],
    totals: dict[str, int],
    debt_at: int,
    now_ms: int,
) -> dict[str, Any] | None:
    """The action on shard 0 (``root``) of one drain transaction: a ``TransactWriteItems`` action.

    ``totals`` is the signed millitokens per dripping limit to move
    (:func:`fold_amounts`, then :func:`without_refill`). A balance is an exact
    return (``ADD fi -span``, ADR-155), which cannot lift shard 0 above its
    capacity. A debt is ADR-154's debit pair with no upper bound, stamped at
    ``debt_at`` and chosen from ``root``: ``ADD fi +span`` when shard 0 was
    below capacity then or has admitted since, ``SET fi = stamp + span`` when
    it has sat full since before, each under the side it was chosen for. So it
    records ``max(z, debt_at) + c / r``, never less than the debt, and it
    commutes with the admissions shard 0 keeps taking. A debt is not held to
    the bound on one request's amount (several leases can leave more), only to
    what a fill instant can store. Usage counters never move: the tokens were
    counted where they were spent. A limit shard 0 no longer stores as a fill
    instant has nothing to fold onto and is skipped. With nothing to move it
    is a ``ConditionCheck``.

    Pinned on shard 0 being the collapsed bucket still (``shard_count = 1``,
    its generation), on ``xi``, the hoisted ``sched`` / ``sched_tz`` and each
    moved limit's ``cp`` / ``ra`` / ``rp`` / ``sched`` as read, and it refuses
    a live raise marker. None when a schedule boundary since ``xi`` must be
    re-expressed first (the caller does, and reads shard 0 again).

    Positional tokens (#634): ``#fz{i}`` / ``:fd{i}`` / ``:fs{i}`` / ``:fv{i}``,
    ``#fc{i}`` / ``#fa{i}`` / ``#fr{i}`` / ``#fh{i}`` with their values,
    ``#fxi`` / ``:fxi``, ``#fsc`` / ``:fsc``, ``#fis`` / ``#fit``, and the
    generation pin's ``#sg`` / ``:sg``.
    """
    names: dict[str, str] = {"#fsc": "shard_count"}
    values: dict[str, Any] = {":fsc": _n(1)}
    conditions = [
        "attribute_exists(PK)",
        "#fsc = :fsc",
        schema.generation_pin(stored_generation(root), names, values),
    ]
    key = {"PK": root["PK"], "SK": root["SK"]}
    xi = _number(root, schema.BUCKET_FIELD_XI)
    sets: list[str] = []
    adds: list[str] = []
    i = 0
    for name, milli in totals.items():
        if xi is None or not milli:
            continue
        expressed = fill_sync.expressed_now(root, name, now_ms)
        if expressed is None:
            continue  # shard 0 no longer holds the limit as a fill instant
        if expressed != fill_sync.expressed_now(root, name, xi):
            return None  # a boundary since `xi`: re-expressed first
        z, params = expressed
        fi_attr = schema.bucket_attr(name, schema.BUCKET_FIELD_FI)
        names[f"#fz{i}"] = fi_attr
        if milli > 0:
            # More than the capacity cannot be held: the return caps for free.
            credit = min(milli, params.capacity_milli)
            values[f":fd{i}"] = _n(-fill_instant.span(credit, params))
            adds.append(f"#fz{i} :fd{i}")
            conditions.append(f"attribute_exists(#fz{i})")
        else:
            at = fill_instant.stamp(debt_at, params)
            # Several leases' adjustments can leave more debt than one request
            # may ask for, so it is not held to that bound: only to what a
            # fill instant can store.
            move = min(-milli * params.units_per_milli, schedule.MAX_STORED_MILLI - max(z, at))
            values[f":fs{i}"] = _n(at)
            if z < at:
                values[f":fv{i}"] = _n(at + move)
                sets.append(f"#fz{i} = :fv{i}")
                conditions.append(f"#fz{i} < :fs{i}")
            else:
                values[f":fd{i}"] = _n(move)
                adds.append(f"#fz{i} :fd{i}")
                conditions.append(f"#fz{i} >= :fs{i}")
        for token, field in (
            ("fc", schema.BUCKET_FIELD_CP),
            ("fa", schema.BUCKET_FIELD_RA),
            ("fr", schema.BUCKET_FIELD_RP),
            ("fh", schema.BUCKET_FIELD_SCHED),
        ):
            attr = schema.bucket_attr(name, field)
            names[f"#{token}{i}"] = attr
            if attr in root:
                values[f":{token}{i}"] = root[attr]
                conditions.append(f"#{token}{i} = :{token}{i}")
            else:
                conditions.append(f"attribute_not_exists(#{token}{i})")
        i += 1
    if not sets and not adds:
        return {
            "ConditionCheck": {
                "TableName": table_name,
                "Key": key,
                "ConditionExpression": " AND ".join(conditions),
                "ExpressionAttributeNames": names,
                "ExpressionAttributeValues": values,
            }
        }
    assert xi is not None
    names["#fxi"] = schema.BUCKET_FIELD_XI
    values[":fxi"] = _n(xi)
    conditions.append("#fxi = :fxi")
    for token, field in (("fis", schema.BUCKET_FIELD_SCHED), ("fit", schema.BUCKET_FIELD_SCHED_TZ)):
        names[f"#{token}"] = field
        if field in root:
            values[f":{token}"] = root[field]
            conditions.append(f"#{token} = :{token}")
        else:
            conditions.append(f"attribute_not_exists(#{token})")
    guard, guard_names, guard_values = schema.raise_guard(now_ms)
    names.update(guard_names)
    values.update(guard_values)
    conditions.append(guard)
    expression: list[str] = []
    if sets:
        expression.append("SET " + ", ".join(sets))
    if adds:
        expression.append("ADD " + ", ".join(adds))
    return {
        "Update": {
            "TableName": table_name,
            "Key": key,
            "UpdateExpression": " ".join(expression),
            "ConditionExpression": " AND ".join(conditions),
            "ExpressionAttributeNames": names,
            "ExpressionAttributeValues": values,
        }
    }


def oversized(action: dict[str, Any]) -> bool:
    """Whether a write's update or condition expression exceeds DynamoDB's 4 KB limit."""
    return any(
        len(action.get(field, "").encode()) > MAX_EXPRESSION_BYTES
        for field in ("UpdateExpression", "ConditionExpression")
    )
