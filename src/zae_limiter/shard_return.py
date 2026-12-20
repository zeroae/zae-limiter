"""Return a debit whose original shard split while the lease was open."""

from typing import Any

from . import fill_instant, fill_sync, schema, shard_lower, shard_raise

Item = dict[str, Any]


def plan_return(
    table: str,
    images: dict[int, Item],
    source: int,
    old_count: int,
    returns: dict[str, int],
    reserved: dict[str, int],
    now_ms: int,
    *,
    counter: bool,
) -> list[Item]:
    """Allocate one refund in exact fill-instant units, newest balances pinned.

    The raise kept up to one new share on the original shard. The rest of
    its balance, including the space left by this debit, is now on slots
    congruent to its ID modulo the original count. Only the original shard
    recorded usage. Never transfer idle refill or an oversized release to
    another slot.
    """
    origin = images[source]
    count = shard_raise.stored_count(origin)
    generation = shard_lower.stored_generation(origin)
    slots = range(source, count, old_count)
    if any(
        shard_raise.stored_count(row) != count
        or shard_lower.stored_generation(row) != generation
        or row.get(schema.BUCKET_FIELD_PINC) != origin.get(schema.BUCKET_FIELD_PINC)
        for row in images.values()
    ):
        return []  # different generations read during a resize
    # A legacy sibling can still have a token balance and no fill clock.
    # expressed_now skips it, just as it skips a removed limit.
    at = max(
        now_ms, *(int(row.get(schema.BUCKET_FIELD_XI, {}).get("N", "0")) for row in images.values())
    )
    fills: dict[int, dict[str, int]] = {source: {}}
    for name, milli in returns.items():
        current = fill_sync.expressed_now(origin, name, at)
        if current is None:
            continue
        z, params = current
        after = fill_instant.returned(z, milli, params)
        stamp = fill_instant.stamp(at, params)
        surplus = min(
            max(0, stamp - after),
            fill_instant.span(min(milli, reserved.get(name, milli)), params),
        )
        for slot in slots[1:]:
            if not surplus or name == schema.WCU_LIMIT_NAME:
                break
            if slot not in images:
                continue
            other = fill_sync.expressed_now(images[slot], name, at)
            if other is None or other[1] != params:
                continue
            moved = min(surplus, max(0, other[0] - stamp))
            if moved:
                fills.setdefault(slot, {})[name] = other[0] - moved
                after += moved
                surplus -= moved
        fills[source][name] = after

    if not fills[source]:
        return []
    counts = {name: returns[name] for name in fills[source]} if counter else {}
    actions = [
        pinned_update(table, images[slot], updated, counts if slot == source else {}, at, now_ms)
        for slot, updated in fills.items()
    ]
    if source:
        # On collapse shard zero changes generation before the others drain.
        # Do not settle against siblings already detached from the bucket.
        condition, names, values = schema.shard_guard_condition(count - 1, generation, now_ms)
        ns, entity, resource, _ = schema.parse_bucket_pk(origin["PK"]["S"])
        actions.append(
            {
                "ConditionCheck": {
                    "TableName": table,
                    "Key": {
                        "PK": {"S": schema.pk_bucket(ns, entity, resource, 0)},
                        "SK": origin["SK"],
                    },
                    "ConditionExpression": condition,
                    "ExpressionAttributeNames": names,
                    "ExpressionAttributeValues": values,
                }
            }
        )
    return actions


def pinned_update(
    table: str,
    row: Item,
    fills: dict[str, int],
    counts: dict[str, int],
    at: int,
    now_ms: int,
) -> Item:
    """Pin every balance and parameter used to divide the return."""
    guard, names, values = schema.raise_guard(now_ms)
    conditions = ["attribute_exists(PK)", guard]

    def pin(attr: str) -> str:
        index = len(names)
        alias, token = f"#p{index}", f":p{index}"
        names[alias] = attr
        if attr in row:
            values[token] = row[attr]
            conditions.append(f"{alias} = {token}")
        else:
            conditions.append(f"attribute_not_exists({alias})")
        return alias

    for attr in (
        "shard_count",
        schema.BUCKET_FIELD_SGEN,
        schema.BUCKET_FIELD_PINC,
        schema.BUCKET_FIELD_SCHED,
        schema.BUCKET_FIELD_SCHED_TZ,
    ):
        pin(attr)
    xi = pin(schema.BUCKET_FIELD_XI)
    sets = []
    if at > int(row[schema.BUCKET_FIELD_XI]["N"]):
        # xi is shared. Re-express scheduled siblings in this same write
        # so no untouched limit skips a boundary as the clock advances.
        for name in shard_raise.limit_names(row):
            if name not in fills and fill_sync.limit_schedule(row, name):
                other = fill_sync.expressed_now(row, name, at)
                if other is not None:
                    fills[name] = other[0]
        sets.append(f"{xi} = :at")
        values[":at"] = {"N": str(at)}
    for i, (name, z) in enumerate(fills.items()):
        fi = pin(schema.bucket_attr(name, schema.BUCKET_FIELD_FI))
        for field in (
            schema.BUCKET_FIELD_CP,
            schema.BUCKET_FIELD_RA,
            schema.BUCKET_FIELD_RP,
            schema.BUCKET_FIELD_SCHED,
        ):
            pin(schema.bucket_attr(name, field))
        sets.append(f"{fi} = :z{i}")
        values[f":z{i}"] = {"N": str(z)}
    update = "SET " + ", ".join(sets)
    adds = []
    for i, (name, milli) in enumerate(counts.items()):
        names[f"#c{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_TC)
        values[f":c{i}"] = {"N": str(-milli)}
        adds.append(f"#c{i} :c{i}")
    if adds:
        update += " ADD " + ", ".join(adds)
    return {
        "Update": {
            "TableName": table,
            "Key": {"PK": row["PK"], "SK": row["SK"]},
            "UpdateExpression": update,
            "ConditionExpression": " AND ".join(conditions),
            "ExpressionAttributeNames": names,
            "ExpressionAttributeValues": values,
        }
    }
