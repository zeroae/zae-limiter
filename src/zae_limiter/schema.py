"""DynamoDB schema definitions and key builders."""

import random
from typing import TYPE_CHECKING, Any

from .schedule import cycle_seconds, encode, encode_reset, entry_params, parse_cron

if TYPE_CHECKING:
    from .models import Limit
    from .schedule import ScheduleEntry

# Table and index names
DEFAULT_TABLE_NAME = "rate_limits"
GSI1_NAME = "GSI1"  # For parent -> children lookups
GSI2_NAME = "GSI2"  # For resource aggregation
GSI3_NAME = "GSI3"  # For entity config queries (sparse)
GSI4_NAME = "GSI4"  # For namespace-scoped item discovery
LSI1_NAME = "LSI1"  # Reserved, ALL projection (ADR-123)
LSI2_NAME = "LSI2"  # Reserved, KEYS_ONLY projection (ADR-123)
LSI3_NAME = "LSI3"  # Reserved, ALL projection (ADR-123)
LSI4_NAME = "LSI4"  # Reserved, KEYS_ONLY projection (ADR-123)
LSI5_NAME = "LSI5"  # Reserved, ALL projection (ADR-123)

# Namespace constants
RESERVED_NAMESPACE = "_"
DEFAULT_NAMESPACE = "default"

# Key prefixes
ENTITY_PREFIX = "ENTITY#"
PARENT_PREFIX = "PARENT#"
CHILD_PREFIX = "CHILD#"
RESOURCE_PREFIX = "RESOURCE#"
SYSTEM_PREFIX = "SYSTEM#"
ENTITY_CONFIG_PREFIX = "ENTITY_CONFIG#"  # For GSI3 sparse index

# Bucket PK prefix (pre-shard buckets, GHSA-76rv)
BUCKET_PREFIX = "BUCKET#"
SK_STATE = "#STATE"

# Sort key prefixes
SK_META = "#META"
SK_BUCKET = "#BUCKET#"
SK_LIMIT = "#LIMIT#"
SK_RESOURCE = "#RESOURCE#"
SK_USAGE = "#USAGE#"
SK_VERSION = "#VERSION"
SK_AUDIT = "#AUDIT#"
SK_CONFIG = "#CONFIG"
SK_RESOURCES = "#RESOURCES"
SK_ENTITY_CONFIG_RESOURCES = "#ENTITY_CONFIG_RESOURCES"

# Namespace registry sort key prefixes
SK_NAMESPACE_PREFIX = "#NAMESPACE#"
SK_NSID_PREFIX = "#NSID#"

# Provisioner state sort key (declarative limits management)
SK_PROVISIONER = "#PROVISIONER"

# Partition key prefix for audit logs
AUDIT_PREFIX = "AUDIT#"

# Special resource for default limits
DEFAULT_RESOURCE = "_default_"

# Composite bucket attribute prefix and field suffixes (ADR-114)
BUCKET_ATTR_PREFIX = "b_"
BUCKET_FIELD_TK = "tk"  # tokens (millitokens)
BUCKET_FIELD_CP = "cp"  # capacity / ceiling (millitokens)
BUCKET_FIELD_RA = "ra"  # refill amount (millitokens)
BUCKET_FIELD_RP = "rp"  # refill period (ms)
BUCKET_FIELD_TC = "tc"  # total consumed counter (millitokens)
BUCKET_FIELD_RF = "rf"  # shared refill timestamp (ms) — optimistic lock

# Fill instants (ADR-154, #818). A dripping limit, the reserved `wcu` included,
# stores `b_{name}_fi` in place of `b_{name}_tk`: its scaled fill instant
# `Z = z_ms × ra` (`zae_limiter.fill_instant`), the instant its share is back
# at capacity times the undivided refill amount in force. `rf` is not its
# baseline. A quota keeps `tk`, `rf` and `gc` (ADR-137, ADR-145), so one item
# can carry both forms. `xi` is item-level: the instant (epoch ms) the item's
# fill instants were last expressed against their parameters and schedule
# (ADR-155), stamped by every write that expresses them.
BUCKET_FIELD_FI = "fi"  # b_{name}_fi — scaled fill instant
BUCKET_FIELD_XI = "xi"  # expression instant, epoch ms

# The raise marker (ADR-156, #821): a deadline, epoch ms, stamped on every shard
# of a bucket holding a dripping limit while its shard count is raised. Every
# write that moves a fill instant, `xi` or the shard count refuses it while it
# is live (`raise_guard`), so the raise's pins hold even on the hottest bucket;
# an expired one is ignored. Correctness never rests on it: the raise is pinned
# on everything it read, the marker only keeps it from being starved.
BUCKET_FIELD_RAISE = "rx"
#: How long a raise marker holds other writers off, ms. A raise is a marker
#: write and one transaction; a raiser that dies leaves the bucket refusing
#: writes for at most this long, and a writer that must land waits at most this.
RAISE_MARKER_MS = 2_000
#: The marker a collapse (ADR-157, #859) stamps on every shard it closes, and
#: on shard 0 from its first write until its flip: a raise marker that never
#: lapses, so every write `raise_guard` refuses stays refused until the
#: collapse deletes the shard (or, on shard 0, lands the flip). The largest
#: signed 64-bit integer, which is never a real deadline.
COLLAPSE_FENCE = 2**63 - 1

# Scheduled limits (#222, ADR-135). The compact encoding lives in
# ``zae_limiter.schedule``; these are the attribute names it is stored under.
#
# ``sched`` is the item-level *default* schedule and ``b_{name}_sched`` the
# per-limit override written only where a limit's schedule differs from it
# (§4.1). ``sched_tz`` is hoisted to one item-level attribute, so every entry
# on one bucket item shares a timezone.
#
# ``vu`` ("valid until", epoch ms) is the materialisation stamp: the fast path
# gates on ``vu > now`` so it can honour a schedule without ever evaluating
# one. ``vu = 0`` forces exactly one materialising pass.
# ``rsched`` / ``b_{name}_rsched`` carry the **reset** schedule (§3.6) under the
# same item-level-default rule and the same hoisted ``sched_tz``. A separate
# attribute rather than a tag inside ``sched``: the two tuples mean opposite
# things (a reset is edge-triggered and overrides no parameters, a parameter
# entry is level-triggered and overrides nothing else), and one list the reader
# has to partition into two meanings is exactly what §4.1 rejected.
BUCKET_FIELD_SCHED = "sched"  # item-level default schedule, compact-encoded
BUCKET_FIELD_RSCHED = "rsched"  # item-level default reset schedule (§3.6, §4.1)
BUCKET_FIELD_SCHED_TZ = "sched_tz"  # IANA name, hoisted out of every entry
BUCKET_FIELD_VU = "vu"  # valid-until, epoch ms — schedule materialisation stamp

# Duration reset windows (ADR-139). Two plain numbers rather than a token
# inside `rsched`: `decode_reset` rejects unknown modifier tags by design, so a
# token would make every stored entry conditionally-a-cron and grow a branch in
# `cycle_seconds`, `prev_reset_edge`, `next_reset_edge` and `to_cron`.
#
# Deliberately OUTSIDE the versioned compact encoding (#515). That marker lives
# inside the string `encode()` / `encode_reset()` produce; these are plain `N`
# attributes and are never part of it, so the marker neither covers them nor
# needs to — a number has no grammar to version. Staying outside is also what
# keeps them readable by the aggregator without a decoder.
#
# `ws` is the window START, per limit, epoch ms. Absent means the window has
# not started. It is an ENTITY-WIDE fact replicated verbatim to every shard —
# only the balance is per-shard — and it is monotonic. The rollover fan-out
# (`Repository._propagate_window_start()`) does NOT use a plain `ws < :new`:
# it moves a sibling only if that sibling's own window had ENDED by the new
# start (`ws <= :new - rsa * 1000`, the half-open rule the opener applied to
# itself). A sibling without the `wa` marker below must also have `rf < :new`,
# since it applies the window by reading `ws > rf` and one already past the new
# start would otherwise keep its burnt balance for the whole window; a marked
# sibling reads `ws > wa`, which no `rf` masks.
#
# The window END is derived (`ws + rsa * 1000`) and never stored, so the pair
# cannot disagree after a partial write.
BUCKET_FIELD_WS = "ws"  # b_{name}_ws — window start, epoch ms
BUCKET_FIELD_RSA = "rsa"  # b_{name}_rsa — window length, seconds

# `wa` is the window-APPLIED marker (ADR-140, #640), per limit, per shard, epoch ms: the
# `ws` whose allowance this shard's balance reflects, so `wa <= ws` always. A
# shard has an unapplied window when `ws > wa` (`BucketState.window_rolled`).
# It replaces the shared `ws > rf` comparison because a writer predating
# ADR-139 stamps `rf` from its own clock and knows nothing of `ws`: a backward
# stamp would roll a window twice, a forward one would skip it. Old writers
# never touch `wa`. Absent on an item written before #640, where the rule
# falls back to `ws > rf` until the first v0.15 write marks it.
#
# Stamped only by writers already serialised with the balance it describes —
# under the `rf` lock, at item creation, or by the seed persist under
# `attribute_not_exists(tk)` — and always as the `ws` VALUE the writer read or
# opened, never as a copy of the `ws` path: a rollover fan-out moves `ws`
# without touching `rf`, and must stay unapplied until a pass rolls it.
BUCKET_FIELD_WA = "wa"  # b_{name}_wa — window applied, epoch ms

# `wtc` is the consumption SNAPSHOT a rollover fan-out takes as it leaves a
# shard unapplied (ADR-140): a path copy of `b_{name}_tc` at the instant the new
# `ws` lands. The deferred roll targets `eff_cp - max(0, tc - wtc)` rather than
# `eff_cp`, so whatever the shard spent while the roll was pending — from the
# old window's leftover, once a writer predating ADR-139 removed `vu` — is
# charged to the new window instead of being forgiven by the roll's SET. Every
# debit path ADDs `tc`, so the result is exactly an immediate roll at the
# snapshot instant. Only consulted while `ws > wa`.
BUCKET_FIELD_WTC = "wtc"  # b_{name}_wtc — tc at the fan-out, millitokens

# `b_{name}_gc` (ADR-145): the shard count this shard's current-period grant of a
# quota was sized at. A shard with grant count `g` covers every slot `j` with
# `j mod g == its own id mod g`, and its balance is the unspent part of those
# slots' allowance. Written only by a reset, window roll, create or seed — never
# by the fast path. Absent on items written before ADR-145; read as the item's
# `shard_count` (owner decision, design §9).
BUCKET_FIELD_GC = "gc"  # b_{name}_gc — grant count, per limit, per shard

# `b_{name}_tu` (ADR-149): allowance an operator topped this quota shard up by
# this period, in millitokens — every token of its portion, not only what lands
# above the grant, since what `tk` held at the time says nothing about what will
# be spent. Raises the shard's ceiling to `C // gc + tu` so a purchase is not
# clamped away by the next materialising pass. Written only by
# `Repository.top_up` (`tu += portion`, behind the 0.17.0 version gate);
# removed by every reset, window roll and opener, client and aggregator,
# because it belongs to the period it was bought in. Never read or written by
# the fast path.
BUCKET_FIELD_TU = "tu"  # b_{name}_tu — topped-up allowance, millitokens

# `b_{name}_rn` (ADR-149): how many operator resets this calendar quota shard
# has taken, a counter `Repository.reset_bucket` ADDs 1 to. A reset starts a new
# period without crossing a cron edge, so the period guard of a refund (`rf`
# before the next edge, #721) cannot see it; every calendar quota refund also
# pins this counter and is dropped when it moved, exactly like a refund across
# an edge. Absent until the first reset. A session quota needs none: its reset
# moves `ws` / `wa`, which its refunds already pin.
BUCKET_FIELD_RN = "rn"  # b_{name}_rn — operator reset count, calendar quotas

# The operation record of a reset or top-up (ADR-149): one item per call, in the
# shard-0 bucket's partition (`PK = pk_bucket(..., 0)`, `SK = #OP#{id}`), Put
# under `attribute_not_exists(PK)` in the same transaction as the shard writes.
# Exactly one transaction carrying a given id can ever commit, and after an
# unclear failure the record says whether this call landed. It stores the
# call's result so a retry with the same id returns it. Expires after
# `OPERATION_RECORD_TTL_SECONDS`; carries no GSI1-3 keys, so no bucket reader
# sees it, and the GSI4 keys so `purge_namespace` removes it.
SK_OPERATION_PREFIX = "#OP#"
OPERATION_RECORD_TTL_SECONDS = 3 * 86_400


def sk_operation(operation_id: str) -> str:
    """Sort key of a reset or top-up's operation record (ADR-149)."""
    return f"{SK_OPERATION_PREFIX}{operation_id}"


# The explicit spelling of "this limit has no schedule of its own" (#541).
#
# Absence of a `b_{name}_sched` still means "inherit the item default" — that is
# what keeps a 20-limit item on one shared schedule down to one attribute. But
# absence cannot *also* mean "unscheduled", which is what it meant before #541:
# an unscheduled limit sharing an item with a scheduled one then inherited a
# window it never declared, in both directions at once (a rate limit acquiring a
# quota's midnight reset, a quota acquiring the rate limit's 0.5x scale).
#
# Not a legal compact encoding: it carries no version marker, so `schedule`'s
# decoders reject it before they reach the tokeniser (#515). It can never
# collide with a real schedule, and a reader that has not learned it fails
# loudly on an undecodable attribute rather than silently scaling a limit.
# Written only on items that carry an item-level default — an entirely
# unscheduled bucket grows no schedule attributes at all.
BUCKET_SCHED_NONE = "-"

# Soft limits (#467, ADR-151). `b_{name}_soft = BOOL true` on a bucket item
# marks the limit as metered but never enforced; absent means hard. The
# speculative write tests it server-side (`attribute_exists(soft) OR tk >= c`),
# so the fast path needs no knowledge of which limits are soft. Invisible to
# pre-0.17 readers, which discover limits by the `_tk`/`_cp` pair only.
BUCKET_FIELD_SOFT = "soft"  # b_{name}_soft

# Usage-snapshot counter `{limit}#od` (#467): stream records in the window
# where a soft limit was debited and its shard's balance ended below zero.
# Written by the aggregator in the same snapshot `UpdateItem`; `#` cannot occur
# in a limit name, so it cannot collide with a consumption counter.
OVERDRAWN_COUNTER_SUFFIX = "#od"

# Disable flag (ADR-125). Tri-state on config items: absent = inherit,
# True/False = explicit. On bucket items the attribute is present only
# when the bucket is effectively disabled, so the speculative guard can
# stay `attribute_not_exists(disabled)`.
CONFIG_FIELD_DISABLED = "disabled"
BUCKET_FIELD_DISABLED = "disabled"

# Bypass (#311, ADR-151): the fourth value of the ADR-125 `disabled` config
# attribute, stored as `S "bypass"` beside `BOOL true` (disabled) and
# `BOOL false` (explicit enforce), so one walk and one precedence decide all
# three. A pre-0.17 reader decodes the string as explicit `false` and enforces.
# Buckets are stamped with a separate `bypass` attribute, never `disabled`,
# which every client since v0.12 rejects on: an old client simply ignores it
# and enforces.
DISABLED_BYPASS = "bypass"
BUCKET_FIELD_BYPASS = "bypass"

# Stamps expire (ADR-151 decision 8). A `bypass` or `b_{name}_soft` stamp holds
# a deadline, `N` epoch milliseconds, at most T (the writer's `stamp_ttl`) after
# the config read that justified it, and means something only before it. A
# fan-out can miss a bucket (a create landing after it, an aggregator clone of
# an older image, a partial failure), and a stamp the fast path honoured
# forever would then admit without limit forever (review D1). Past the deadline
# the fast path sends the request to the slow path, which renews the stamp or
# removes it from config read uncached. Only a write built from a fresh config
# read sets or extends one; the aggregator only ever copies them.
DEFAULT_STAMP_TTL_SECONDS = 60
# The smallest T a writer accepts: every stamped bucket pays one slow pass per
# shard per T, so a T of a few seconds would demote it to the slow path.
MIN_STAMP_TTL_SECONDS = 10
# A stamp written as `BOOL true` by a pre-release build: present, and already
# expired. `BOOL > N` is false on DynamoDB (mismatched types compare false), so
# the fast path sends it to the slow path, which replaces or removes it.
STAMP_EXPIRED = -1
_STAMP_RNG = random.Random()


def validate_stamp_ttl(seconds: float) -> float:
    """Check a writer's ``stamp_ttl`` (ADR-151 decision 8) and return it.

    Raises:
        ValueError: Below :data:`MIN_STAMP_TTL_SECONDS`: every bypassed or soft
            bucket renews its stamp through a slow pass once per shard per T,
            so a T of a few seconds would demote it to the slow path.
    """
    if seconds < MIN_STAMP_TTL_SECONDS:
        raise ValueError(
            f"stamp_ttl must be at least {MIN_STAMP_TTL_SECONDS} seconds, got {seconds!r}: "
            "every bypassed or soft bucket renews its stamp through a slow pass once per "
            "shard per stamp_ttl"
        )
    return seconds


def decode_stamp(attr: dict[str, Any] | None) -> int | None:
    """A stamp's deadline (epoch ms) from its attribute, or None when absent.

    Anything but a number (a pre-release ``BOOL true``) reads as present and
    expired, :data:`STAMP_EXPIRED`.
    """
    if attr is None:
        return None
    raw = attr.get("N")
    if raw is None:
        return STAMP_EXPIRED
    return int(raw)


def generation_pin(generation: int, names: dict[str, str], values: dict[str, Any]) -> str:
    """The condition term pinning a write on its bucket's generation (ADR-157, #858).

    Adds ``#sg`` / ``:sg`` to ``names`` and ``values`` and returns the term. A
    write that moves a balance carries it, so what a client holds about one
    bucket (a lease's refund, a cached image) never lands on the item that
    replaced it at the same key. Generation 0 also matches an item written
    before v0.19.0, which carries no ``sgen``.
    """
    names["#sg"] = BUCKET_FIELD_SGEN
    values[":sg"] = {"N": str(generation)}
    return "(attribute_not_exists(#sg) OR #sg = :sg)" if generation == 0 else "#sg = :sg"


def shard_guard_condition(
    shard_id: int, sgen: int, now_ms: int
) -> tuple[str, dict[str, str], dict[str, dict[str, str]]]:
    """The condition a shard N>0 create pins on shard 0 (ADR-157).

    Shard 0 must exist, still hold a count above ``shard_id`` and carry the
    bucket generation the creator knows (0 also matches an item with none), and
    no raise marker may be live. A collapse (or a re-created shard 0) cancels a
    create planned from a stale count. Aliases are private to the guard so it
    can be merged into another write's condition on the same item.

    Returns:
        ``(expression, names, values)`` with values already serialised.
    """
    generation = "(attribute_not_exists(#sgg) OR #sgg = :sgg)" if sgen == 0 else "#sgg = :sgg"
    return (
        f"attribute_exists(PK) AND #sgc > :sgn AND {generation}"
        " AND (attribute_not_exists(#sgrx) OR #sgrx <= :sgnow)",
        {"#sgc": "shard_count", "#sgg": BUCKET_FIELD_SGEN, "#sgrx": BUCKET_FIELD_RAISE},
        {
            ":sgn": {"N": str(shard_id)},
            ":sgg": {"N": str(sgen)},
            ":sgnow": {"N": str(now_ms)},
        },
    )


def raise_guard(
    now_ms: int, *, through_fence: bool = False
) -> tuple[str, dict[str, str], dict[str, dict[str, str]]]:
    """The condition term refusing a live raise marker at ``now_ms`` (ADR-156).

    ``(term, names, values)``: ``#rx`` / ``:rxt``, which no other bucket write
    uses. A marker at or before ``now_ms`` has expired and passes.

    ``through_fence`` also passes a collapse's fence (``:rxh``, ADR-157, #859):
    for a write to shard 0 that admits nothing (a refund, a positive
    adjustment, a parameter sync). The fence stops admissions; the collapse's
    own write to shard 0 is pinned on what those writes move, so one landing
    first makes the collapse plan again. On a shard N>0 only for a parameter
    sync, which no request's balance rides on: a refund or a debit for a
    closed shard goes to shard 0, since the closed one is read once and taken
    in.
    """
    if through_fence:
        return (
            "(attribute_not_exists(#rx) OR #rx <= :rxt OR #rx = :rxh)",
            {"#rx": BUCKET_FIELD_RAISE},
            {":rxt": {"N": str(now_ms)}, ":rxh": {"N": str(COLLAPSE_FENCE)}},
        )
    return (
        "(attribute_not_exists(#rx) OR #rx <= :rxt)",
        {"#rx": BUCKET_FIELD_RAISE},
        {":rxt": {"N": str(now_ms)}},
    )


def raise_deadline(item: dict[str, Any] | None, now_ms: int) -> int | None:
    """The deadline of the live raise marker on wire-format ``item``, else None."""
    raw = (item or {}).get(BUCKET_FIELD_RAISE, {}).get("N")
    if raw is None:
        return None
    deadline = int(raw)
    return deadline if deadline > now_ms else None


def collapse_fenced(item: dict[str, Any] | None) -> bool:
    """Whether wire-format ``item`` carries a collapse's fence (ADR-157, #859).

    A fenced shard N>0 is closed for good: no request debits or credits a
    fill instant on it again (a lease on a pre-v0.18 ``tk`` item still can,
    #896; a limit change still reaches it), the collapse's flip takes its
    balance into shard 0 (one of an earlier generation is not counted: its
    balance is dropped), and its drain deletes the shard. A fenced shard 0 is
    closed from a collapse's first write until its flip.
    """
    raw: str | None = (item or {}).get(BUCKET_FIELD_RAISE, {}).get("N")
    return raw == str(COLLAPSE_FENCE)


def stamp_value(deadline_ms: int) -> dict[str, Any]:
    """The attribute a stamp read as ``deadline_ms`` holds, for a pin on it."""
    if deadline_ms == STAMP_EXPIRED:
        return {"BOOL": True}
    return {"N": str(deadline_ms)}


def stamp_deadline(now_ms: int, ttl_seconds: float, *, rng: random.Random | None = None) -> int:
    """A stamp's deadline: ``now_ms + T × U(0.8, 1.0)`` (ADR-151 decision 8).

    ``now_ms`` must be no later than the config read that justifies the stamp.
    The jitter only shortens, so stamps written together are renewed spread
    out rather than all at once.
    """
    draw = (rng or _STAMP_RNG).uniform(0.8, 1.0)
    return now_ms + int(ttl_seconds * 1000 * draw)


# Cascade policy (ADR-146). Tri-state on resource and entity config items:
# absent = inherit, True/False = explicit; resolved by the ADR-125 walk and,
# when nothing sets it, falls back to the entity's own META `cascade`. Bucket
# items keep their existing `cascade` attribute, which carries the resolved
# policy for that (entity, resource).
CONFIG_FIELD_CASCADE = "cascade"

# Parent generation (ADR-150). A number on an entity's META, set to the
# creation instant (epoch ms) by `create_entity` so a recreated entity is never
# below a bucket its predecessor left, incremented by every move to a new
# parent (absent = 0, an entity created before v0.17), and on its bucket items beside the
# `cascade` / `parent_id` owner stamp: every writer of that stamp carries the
# generation it read and is conditioned on not lowering it, so a writer that
# read META before a move can lose but never undo it. A bucket item carrying
# `pgen` is authoritative for both `cascade` and `parent_id`, with or without
# a `parent_id`.
ENTITY_FIELD_PGEN = "pgen"
BUCKET_FIELD_PGEN = "pgen"

# Bucket generation (ADR-157, #747): an epoch-ms stamp, written on shard 0 when
# a bucket is created or collapsed and copied onto every shard created beside
# it. Absent reads as 0, the oldest. A client replaces its cached shard count
# only on reading a newer generation; within one generation the count stays
# monotonic.
BUCKET_FIELD_SGEN = "sgen"

# The generation a collapse replaced (ADR-157, #858), written on shard 0 by the
# flip beside the new `sgen`. A refund pinned on that exact generation may
# follow the collapse: the debit it returns is still in shard 0's balance. A
# fresh bucket at the same key carries none, so no refund follows a re-create.
BUCKET_FIELD_COLLAPSED_FROM = "collapsed_from"

# A collapse's unfinished drain (ADR-157, #859), written on shard 0 by the flip
# and removed once every closed shard is deleted: the shard count the flip
# replaced, so a re-run finds the shards by key (GSI3 is eventually consistent).
# While it is there nothing raises the bucket's shard count.
BUCKET_FIELD_DRAIN_COUNT = "drain_count"

# Incarnation (ADR-150). A random token `create_entity` writes on META, and
# every owner stamp copies onto the bucket beside `pgen`. A generation is only
# comparable within one incarnation: a bucket outliving its entity can carry a
# higher `pgen` than the recreated entity (two clocks a few seconds apart), and
# would then win every pinned write forever. So an owner-stamp pin passes when
# the stored stamp belongs to another incarnation, whatever its generation:
# `attribute_not_exists(pinc) OR pinc <> :inc OR attribute_not_exists(pgen) OR
# pgen <= :pg`. An entity created before v0.17 has no `pinc`; it reads as its
# `created_at`, which a recreate changes, and only an entity with neither reads
# as the legacy incarnation below. #677 (`create_entity`) owns the write side;
# every reader of an entity's incarnation goes through `entity_incarnation`.
ENTITY_FIELD_PINC = "pinc"
BUCKET_FIELD_PINC = "pinc"
LEGACY_INCARNATION = "-"

# Infrastructure limit: DynamoDB partition write capacity ceiling (GHSA-76rv)
# Auto-injected on every bucket to track per-partition write pressure.
# When exhausted, the client doubles shard_count to spread writes.
WCU_LIMIT_NAME = "wcu"
WCU_LIMIT_CAPACITY = 1000  # DynamoDB per-partition WCU/sec limit
WCU_LIMIT_REFILL_AMOUNT = 1000  # Refills to full capacity each second
WCU_LIMIT_REFILL_PERIOD_SECONDS = 1
# Hard cap on shard_count (ADR-133). Bounds how small a per-shard share can get
# (capacity // shard_count) and how far an exhausted shard can drive doubling
# without the aggregator. Surfaced as a metric in #475.
MAX_SHARD_COUNT = 32

# Composite limit config attribute prefix and field suffixes (ADR-114 for configs)
LIMIT_ATTR_PREFIX = "l_"
# The prefix a limit carrying `reset_after` (ADR-139) is stored under instead
# (ADR-142, #640). Readers predating ADR-139 discover config limits by `l_` alone — the
# client by `startswith("l_") and endswith("_cp")`, the provisioner through
# `parse_limit_attr` — so a session limit stored here is simply not seen by
# them, and they keep enforcing the level's other limits instead of failing the
# whole level on a quota they cannot reconstruct. It must never start with `l_`,
# and it collides with no other top-level config attribute. Config items only:
# bucket attributes stay `b_*`.
WINDOW_LIMIT_ATTR_PREFIX = "w_"
LIMIT_FIELD_CP = "cp"  # capacity (ceiling)
LIMIT_FIELD_RA = "ra"  # refill_amount
LIMIT_FIELD_RP = "rp"  # refill_period_seconds
LIMIT_FIELD_SCHED = "sched"  # compact-encoded schedule (#222 §4.1)
LIMIT_FIELD_RSCHED = "rsched"  # compact-encoded reset schedule (#222 §4.1)
LIMIT_FIELD_RSA = "rsa"  # w_{name}_rsa — duration window length, seconds (ADR-142)
# `l_{name}_soft` (or `w_…`) = BOOL true: the limit is soft (#467, ADR-151).
# Two-state, part of the limit's definition: absent = hard. Ignored by
# pre-0.17 readers, which discover a limit by its `_cp` attribute.
LIMIT_FIELD_SOFT = "soft"

# IANA timezone name for every schedule on the item, hoisted out of the
# individual entries (#222 §4.1). One attribute per item, not per limit: it is
# the same 16-ish bytes for every entry and the design measured that repetition
# out. The corollary is that all scheduled limits on one config item must agree
# on a timezone; `models.hoisted_schedule_timezone()` enforces it at the write.
# It covers **both** tuples: a limit carrying a parameter schedule in one zone
# and a reset schedule in another has nowhere to store the second one, so
# `Limit.__post_init__` rejects the pair rather than letting storage pick.
CONFIG_FIELD_SCHED_TZ = "sched_tz"


def entity_incarnation(meta_item: dict[str, Any]) -> str:
    """An entity's incarnation, read off its META item (ADR-150).

    ``pinc`` when present (#677 writes it in ``create_entity``); else the
    entity's ``created_at``, which differs between an entity created before
    incarnations existed and one recreated in its place; else
    ``LEGACY_INCARNATION``. Accepts both the low-level client's typed values
    (``{"S": ...}``) and the boto3 ``Table`` resource's native ones (the
    aggregator), so every reader shares one rule. Shared with #720 under the
    same name and signature.
    """
    for field in (ENTITY_FIELD_PINC, "created_at"):
        value = meta_item.get(field)
        if isinstance(value, dict):
            value = value.get("S")
        if isinstance(value, str) and value:
            return value
    return LEGACY_INCARNATION


def owner_meta_condition(
    *, exists: bool | None, pgen: int | None, pinc: str | None
) -> tuple[str, dict[str, str], dict[str, int | str]]:
    """The condition a bucket create pins on its owner's META item (ADR-150).

    A create stamps the owner's ``cascade`` / ``parent_id`` from a META read,
    and a ``Put`` has no stored stamp to pin against. So the create's
    transaction carries a ``ConditionCheck`` on the owner's META asserting it
    still holds what was read: a move (``pgen`` + 1) or a delete and recreate
    (a new incarnation) between the read and the create cancels it.

    Args:
        exists: True when the read found META, False when it found none
            (``attribute_not_exists(PK)``: an entity created since cancels
            it), None when the reader cannot tell (an aggregator image with no
            generation stamp): no term on ``PK``.
        pgen: The parent generation read, or None for none stamped. 0 is also
            what a META without ``pgen`` reads as, so 0 accepts either.
        pinc: The incarnation read (:func:`entity_incarnation`), or None for
            none stamped. Matched by the same rule: ``pinc``, else
            ``created_at``, else the legacy incarnation.

    Returns:
        ``(expression, names, values)``, values native (``int`` / ``str``) for
        the caller to serialise; only the tokens the expression uses.
    """
    if exists is False:
        return "attribute_not_exists(PK)", {}, {}
    parts: list[str] = []
    names: dict[str, str] = {}
    values: dict[str, int | str] = {}
    if exists:
        parts.append("attribute_exists(PK)")
    names["#opg"] = ENTITY_FIELD_PGEN
    if pgen is None:
        parts.append("attribute_not_exists(#opg)")
    else:
        values[":opg"] = pgen
        parts.append("(attribute_not_exists(#opg) OR #opg = :opg)" if pgen == 0 else "#opg = :opg")
    names["#opi"] = ENTITY_FIELD_PINC
    if pinc is None:
        parts.append("attribute_not_exists(#opi)")
    else:
        names["#oca"] = "created_at"
        values[":opi"] = pinc
        created = "#oca = :opi"
        if pinc == LEGACY_INCARNATION:
            created = f"({created} OR attribute_not_exists(#oca))"
        parts.append(f"(#opi = :opi OR (attribute_not_exists(#opi) AND {created}))")
    return " AND ".join(parts), names, values


def encode_disabled(value: bool | str | None) -> dict[str, Any] | None:
    """Encode a ``disabled`` config value as a DynamoDB attribute.

    Args:
        value: True (disabled), False (explicit enforce), ``"bypass"``
            (#311), or None (meaning "inherit from the level above").

    Returns:
        A DynamoDB attribute (``BOOL``, or ``S "bypass"``), or None when the
        value is "inherit" (the caller should omit the attribute entirely).

    Raises:
        ValueError: any other string.
    """
    if value is None:
        return None
    if isinstance(value, str):
        if value != DISABLED_BYPASS:
            raise ValueError(
                f"disabled must be True, False, None or {DISABLED_BYPASS!r}, got {value!r}"
            )
        return {"S": value}
    return {"BOOL": value}


def decode_disabled(item: dict[str, Any]) -> bool | str | None:
    """Decode the ``disabled`` attribute from a DynamoDB item.

    Returns:
        True or False when explicitly set, ``"bypass"`` for a bypass (#311),
        None when the attribute is absent (meaning "inherit from the level
        above"). A string this build does not know reads as explicit False,
        the way a pre-0.17 reader reads ``"bypass"``: it enforces.
    """
    attr = item.get(CONFIG_FIELD_DISABLED)
    if not attr:
        return None
    if attr.get("S") == DISABLED_BYPASS:
        return DISABLED_BYPASS
    return bool(attr.get("BOOL", False))


def encode_cascade(value: bool | None) -> dict[str, Any] | None:
    """Encode a tri-state cascade policy as a DynamoDB attribute (ADR-146).

    Returns None when the value is "inherit": the caller omits the attribute.
    """
    if value is None:
        return None
    return {"BOOL": value}


def decode_cascade(item: dict[str, Any]) -> bool | None:
    """Decode the tri-state cascade policy from a config item (ADR-146).

    Returns True or False when explicitly set, None when absent (inherit).
    """
    attr = item.get(CONFIG_FIELD_CASCADE)
    if not attr:
        return None
    return bool(attr.get("BOOL", False))


def bucket_attr(limit_name: str, field: str) -> str:
    """Build composite bucket attribute name: b_{limit_name}_{field}."""
    return f"{BUCKET_ATTR_PREFIX}{limit_name}_{field}"


def parse_bucket_attr(attr_name: str) -> tuple[str, str] | None:
    """Parse limit_name and field from a composite bucket attribute.

    Returns (limit_name, field) or None if not a bucket attribute.
    """
    if not attr_name.startswith(BUCKET_ATTR_PREFIX):
        return None
    rest = attr_name[len(BUCKET_ATTR_PREFIX) :]
    # Find the last underscore to split name from field
    idx = rest.rfind("_")
    if idx <= 0:
        return None
    return rest[:idx], rest[idx + 1 :]


def limit_attr(limit_name: str, field: str, *, windowed: bool = False) -> str:
    """Build a composite limit config attribute name.

    ``l_{limit_name}_{field}``, or ``w_{limit_name}_{field}`` for a limit
    carrying ``reset_after`` (``windowed=True``, #640): the prefix a reader
    predating ADR-139 does not scan.
    """
    prefix = WINDOW_LIMIT_ATTR_PREFIX if windowed else LIMIT_ATTR_PREFIX
    return f"{prefix}{limit_name}_{field}"


def parse_limit_attr(attr_name: str) -> tuple[str, str] | None:
    """Parse limit_name and field from a composite limit config attribute.

    Accepts both config prefixes (``l_`` and the ``w_`` of a ``reset_after``
    limit, #640); :func:`config_limit_names` says which one a name is stored
    under, and rejects an item that stores one name under both.

    Returns (limit_name, field) or None if not a limit attribute.
    """
    for prefix in (LIMIT_ATTR_PREFIX, WINDOW_LIMIT_ATTR_PREFIX):
        if attr_name.startswith(prefix):
            rest = attr_name[len(prefix) :]
            break
    else:
        return None
    # Find the last underscore to split name from field
    idx = rest.rfind("_")
    if idx <= 0:
        return None
    return rest[:idx], rest[idx + 1 :]


def config_limit_names(item: dict[str, Any]) -> dict[str, bool]:
    """The limits a config item stores, and whether each is under ``w_`` (ADR-142).

    Discovers a limit by its ``_cp`` attribute under either prefix, in item
    order — the one discovery rule every config reader shares (the client's
    ``Repository._deserialize_composite_limits`` and the provisioner's
    ``bucket_sync._decode_limits``), so the two cannot disagree about which
    limits a level holds. Every other field of a limit is then read under the
    prefix returned here.

    Raises:
        ValueError: The item is corrupt in one of the two ways the prefix
            makes possible. A name stored under **both** prefixes leaves the
            reader no way to tell which copy is current; and a ``w_`` limit
            carrying no ``rsa`` breaks the prefix's one promise, that the limit
            has a duration window. Either one takes the whole item with it,
            exactly as an undecodable schedule does: dropping the one limit
            would let the level's other limits win outright and the dropped
            one go unenforced.
    """
    names: dict[str, bool] = {}
    suffix = f"_{LIMIT_FIELD_CP}"
    for attr_name in item:
        if not attr_name.endswith(suffix):
            continue
        for prefix, windowed in ((LIMIT_ATTR_PREFIX, False), (WINDOW_LIMIT_ATTR_PREFIX, True)):
            if not attr_name.startswith(prefix):
                continue
            name = attr_name[len(prefix) : -len(suffix)]
            if not name:
                continue
            if name in names:
                raise ValueError(
                    f"limit {name!r} is stored under both {LIMIT_ATTR_PREFIX!r} and "
                    f"{WINDOW_LIMIT_ATTR_PREFIX!r}; cannot tell which one is current"
                )
            names[name] = windowed
    for name, windowed in names.items():
        if windowed and limit_attr(name, LIMIT_FIELD_RSA, windowed=True) not in item:
            raise ValueError(
                f"limit {name!r} is stored under {WINDOW_LIMIT_ATTR_PREFIX!r}, which is "
                f"reserved for a reset_after limit, but carries no "
                f"{limit_attr(name, LIMIT_FIELD_RSA, windowed=True)!r}"
            )
    return names


def pk_entity(namespace_id: str, entity_id: str) -> str:
    """Build partition key for an entity."""
    return f"{namespace_id}/{ENTITY_PREFIX}{entity_id}"


def pk_system(namespace_id: str) -> str:
    """Build partition key for system records (e.g., version)."""
    return f"{namespace_id}/{SYSTEM_PREFIX}"


def pk_resource(namespace_id: str, resource: str) -> str:
    """Build partition key for resource config records."""
    return f"{namespace_id}/{RESOURCE_PREFIX}{resource}"


def sk_version() -> str:
    """Build sort key for version record."""
    return SK_VERSION


def sk_meta() -> str:
    """Build sort key for entity metadata."""
    return SK_META


def sk_bucket(resource: str) -> str:
    """Build sort key for a composite bucket (all limits for entity+resource)."""
    return f"{SK_BUCKET}{resource}"


def sk_limit(resource: str, limit_name: str) -> str:
    """Build sort key for an entity limit config (includes resource)."""
    return f"{SK_LIMIT}{resource}#{limit_name}"


def sk_limit_prefix(resource: str) -> str:
    """Build sort key prefix for querying entity limits by resource."""
    return f"{SK_LIMIT}{resource}#"


def sk_system_limit(limit_name: str) -> str:
    """Build sort key for a system-level limit (no resource)."""
    return f"{SK_LIMIT}{limit_name}"


def sk_system_limit_prefix() -> str:
    """Build sort key prefix for querying all system limits."""
    return SK_LIMIT


def sk_resource_limit(limit_name: str) -> str:
    """Build sort key for a resource-level limit (no resource in SK)."""
    return f"{SK_LIMIT}{limit_name}"


def sk_resource_limit_prefix() -> str:
    """Build sort key prefix for querying all resource limits."""
    return SK_LIMIT


def sk_resources() -> str:
    """Build sort key for resource registry record (tracks all resources with defaults)."""
    return SK_RESOURCES


def sk_entity_config_resources() -> str:
    """Build sort key for entity config resources registry (wide column with ref counts)."""
    return SK_ENTITY_CONFIG_RESOURCES


def sk_config(resource: str | None = None) -> str:
    """Build sort key for config record.

    Args:
        resource: Resource name for entity-level configs. None for system/resource level.

    Returns:
        SK for config record: '#CONFIG' or '#CONFIG#{resource}'
    """
    if resource is not None:
        return f"{SK_CONFIG}#{resource}"
    return SK_CONFIG


def sk_resource(resource: str) -> str:
    """Build sort key for resource access tracking."""
    return f"{SK_RESOURCE}{resource}"


def sk_usage(resource: str, window_key: str) -> str:
    """Build sort key for usage snapshot."""
    return f"{SK_USAGE}{resource}#{window_key}"


def gsi1_pk_parent(namespace_id: str, parent_id: str) -> str:
    """Build GSI1 partition key for parent lookup."""
    return f"{namespace_id}/{PARENT_PREFIX}{parent_id}"


def gsi1_sk_child(entity_id: str) -> str:
    """Build GSI1 sort key for child entry."""
    return f"{CHILD_PREFIX}{entity_id}"


def gsi2_pk_resource(namespace_id: str, resource: str) -> str:
    """Build GSI2 partition key for resource aggregation."""
    return f"{namespace_id}/{RESOURCE_PREFIX}{resource}"


def gsi2_sk_bucket(entity_id: str, shard_id: int = 0) -> str:
    """Build GSI2 sort key for a composite bucket entry.

    Args:
        entity_id: Entity owning the bucket
        shard_id: Shard index (default 0 for backward compatibility)

    Returns:
        GSI2SK string in format ``BUCKET#{entity_id}#{shard_id}``
    """
    return f"BUCKET#{entity_id}#{shard_id}"


def gsi2_sk_access(entity_id: str) -> str:
    """Build GSI2 sort key for access tracking entry."""
    return f"ACCESS#{entity_id}"


def gsi2_sk_usage(window_key: str, entity_id: str) -> str:
    """Build GSI2 sort key for usage snapshot entry."""
    return f"USAGE#{window_key}#{entity_id}"


def gsi3_pk_entity_config(namespace_id: str, resource: str) -> str:
    """Build GSI3 partition key for entity config lookup by resource."""
    return f"{namespace_id}/{ENTITY_CONFIG_PREFIX}{resource}"


def gsi3_sk_entity(entity_id: str) -> str:
    """Build GSI3 sort key for entity config (just entity_id)."""
    return entity_id


def pk_audit(namespace_id: str, entity_id: str) -> str:
    """Build partition key for audit log records."""
    return f"{namespace_id}/{AUDIT_PREFIX}{entity_id}"


def sk_audit(event_id: str) -> str:
    """Build sort key for audit log record."""
    return f"{SK_AUDIT}{event_id}"


def parse_namespace(key: str) -> tuple[str, str]:
    """Parse namespace_id and remainder from a namespaced key.

    Splits on the first '/' character.

    Args:
        key: A namespaced key like 'a7x3kq/ENTITY#user-123'

    Returns:
        Tuple of (namespace_id, remainder)

    Raises:
        ValueError: If key contains no '/'
    """
    idx = key.find("/")
    if idx < 0:
        raise ValueError(f"Key has no namespace separator '/': {key}")
    return key[:idx], key[idx + 1 :]


def sk_namespace(namespace_name: str) -> str:
    """Build sort key for namespace registry record (name -> nsid lookup)."""
    return f"{SK_NAMESPACE_PREFIX}{namespace_name}"


def sk_nsid(namespace_id: str) -> str:
    """Build sort key for namespace ID registry record (nsid -> name lookup)."""
    return f"{SK_NSID_PREFIX}{namespace_id}"


def sk_namespace_prefix() -> str:
    """Return the sort key prefix for namespace name queries."""
    return SK_NAMESPACE_PREFIX


def sk_nsid_prefix() -> str:
    """Return the sort key prefix for namespace ID queries."""
    return SK_NSID_PREFIX


def sk_provisioner() -> str:
    """Build sort key for provisioner state record (tracks managed limits)."""
    return SK_PROVISIONER


def parse_bucket_sk(sk: str) -> str:
    """Parse resource from composite bucket sort key."""
    # SK format: #BUCKET#{resource}
    if not sk.startswith(SK_BUCKET):
        raise ValueError(f"Invalid bucket SK: {sk}")
    resource = sk[len(SK_BUCKET) :]
    if not resource:
        raise ValueError(f"Invalid bucket SK format: {sk}")
    return resource


def pk_bucket(namespace_id: str, entity_id: str, resource: str, shard_id: int) -> str:
    """Build partition key for a pre-shard bucket item.

    Bucket items use per-(entity, resource, shard) partition keys to distribute
    writes across DynamoDB partitions, mitigating hot partition risk (GHSA-76rv).

    Args:
        namespace_id: Opaque namespace identifier
        entity_id: Entity owning the bucket
        resource: Resource name (e.g., "gpt-4")
        shard_id: Shard index (0-based)

    Returns:
        PK string in format ``{ns}/BUCKET#{entity_id}#{resource}#{shard_id}``
    """
    return f"{namespace_id}/{BUCKET_PREFIX}{entity_id}#{resource}#{shard_id}"


def sk_state() -> str:
    """Build sort key for bucket state (fixed)."""
    return SK_STATE


def parse_bucket_pk(pk: str) -> tuple[str, str, str, int]:
    """Parse namespace, entity_id, resource, and shard_id from a bucket PK.

    Inverse of :func:`pk_bucket`. Splits on the ``BUCKET#`` prefix and
    separates ``entity_id#resource#shard_id`` components.

    Args:
        pk: A bucket PK like ``'ns1/BUCKET#user-1#gpt-4#0'``

    Returns:
        Tuple of (namespace_id, entity_id, resource, shard_id)

    Raises:
        ValueError: If PK does not match the ``{ns}/BUCKET#{id}#{res}#{shard}`` format
    """
    namespace_id, remainder = parse_namespace(pk)
    if not remainder.startswith(BUCKET_PREFIX):
        raise ValueError(f"Not a bucket PK: {pk}")
    rest = remainder[len(BUCKET_PREFIX) :]
    # Split from the right: last # is shard_id
    parts = rest.rsplit("#", 1)
    if len(parts) != 2:
        raise ValueError(f"Invalid bucket PK format: {pk}")
    entity_resource, shard_str = parts
    shard_id = int(shard_str)
    # Split entity_id and resource: first # separates them
    er_parts = entity_resource.split("#", 1)
    if len(er_parts) != 2:
        raise ValueError(f"Invalid bucket PK format: {pk}")
    entity_id, resource = er_parts
    return namespace_id, entity_id, resource, shard_id


def gsi3_pk_entity(namespace_id: str, entity_id: str) -> str:
    """Build GSI3 partition key for entity bucket discovery.

    GSI3 is a KEYS_ONLY index used by ``get_buckets(entity_id)`` (resource=None)
    to discover all bucket PKs for an entity across resources and shards,
    then BatchGetItem fetches the full items from the main table.

    Args:
        namespace_id: Opaque namespace identifier
        entity_id: Entity whose buckets to discover

    Returns:
        GSI3PK string in format ``{ns}/ENTITY#{entity_id}``
    """
    return f"{namespace_id}/{ENTITY_PREFIX}{entity_id}"


def gsi3_sk_bucket(resource: str, shard_id: int) -> str:
    """Build GSI3 sort key for a bucket entry.

    Args:
        resource: Resource name (e.g., "gpt-4")
        shard_id: Shard index (0-based)

    Returns:
        GSI3SK string in format ``BUCKET#{resource}#{shard_id}``
    """
    return f"{BUCKET_PREFIX}{resource}#{shard_id}"


def gsi4_sk_bucket(entity_id: str, resource: str, shard_id: int) -> str:
    """Build GSI4 sort key for bucket item (namespace-scoped discovery).

    Args:
        entity_id: Entity owning the bucket
        resource: Resource name
        shard_id: Shard index (0-based)

    Returns:
        GSI4SK string in format ``BUCKET#{entity_id}#{resource}#{shard_id}``
    """
    return f"{BUCKET_PREFIX}{entity_id}#{resource}#{shard_id}"


def get_table_definition(table_name: str) -> dict[str, Any]:
    """
    Get the DynamoDB table definition for CreateTable.

    Returns a dictionary suitable for boto3 create_table().
    """
    return {
        "TableName": table_name,
        "BillingMode": "PAY_PER_REQUEST",
        "AttributeDefinitions": [
            {"AttributeName": "PK", "AttributeType": "S"},
            {"AttributeName": "SK", "AttributeType": "S"},
            {"AttributeName": "GSI1PK", "AttributeType": "S"},
            {"AttributeName": "GSI1SK", "AttributeType": "S"},
            {"AttributeName": "GSI2PK", "AttributeType": "S"},
            {"AttributeName": "GSI2SK", "AttributeType": "S"},
            {"AttributeName": "GSI3PK", "AttributeType": "S"},
            {"AttributeName": "GSI3SK", "AttributeType": "S"},
            {"AttributeName": "GSI4PK", "AttributeType": "S"},
            {"AttributeName": "GSI4SK", "AttributeType": "S"},
            {"AttributeName": "LSI1SK", "AttributeType": "S"},
            {"AttributeName": "LSI2SK", "AttributeType": "S"},
            {"AttributeName": "LSI3SK", "AttributeType": "S"},
            {"AttributeName": "LSI4SK", "AttributeType": "S"},
            {"AttributeName": "LSI5SK", "AttributeType": "S"},
        ],
        "KeySchema": [
            {"AttributeName": "PK", "KeyType": "HASH"},
            {"AttributeName": "SK", "KeyType": "RANGE"},
        ],
        "GlobalSecondaryIndexes": [
            {
                "IndexName": GSI1_NAME,
                "KeySchema": [
                    {"AttributeName": "GSI1PK", "KeyType": "HASH"},
                    {"AttributeName": "GSI1SK", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            },
            {
                "IndexName": GSI2_NAME,
                "KeySchema": [
                    {"AttributeName": "GSI2PK", "KeyType": "HASH"},
                    {"AttributeName": "GSI2SK", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            },
            {
                "IndexName": GSI3_NAME,
                "KeySchema": [
                    {"AttributeName": "GSI3PK", "KeyType": "HASH"},
                    {"AttributeName": "GSI3SK", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "KEYS_ONLY"},
            },
            {
                "IndexName": GSI4_NAME,
                "KeySchema": [
                    {"AttributeName": "GSI4PK", "KeyType": "HASH"},
                    {"AttributeName": "GSI4SK", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "KEYS_ONLY"},
            },
        ],
        "LocalSecondaryIndexes": [
            {
                "IndexName": LSI1_NAME,
                "KeySchema": [
                    {"AttributeName": "PK", "KeyType": "HASH"},
                    {"AttributeName": "LSI1SK", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            },
            {
                "IndexName": LSI2_NAME,
                "KeySchema": [
                    {"AttributeName": "PK", "KeyType": "HASH"},
                    {"AttributeName": "LSI2SK", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "KEYS_ONLY"},
            },
            {
                "IndexName": LSI3_NAME,
                "KeySchema": [
                    {"AttributeName": "PK", "KeyType": "HASH"},
                    {"AttributeName": "LSI3SK", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            },
            {
                "IndexName": LSI4_NAME,
                "KeySchema": [
                    {"AttributeName": "PK", "KeyType": "HASH"},
                    {"AttributeName": "LSI4SK", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "KEYS_ONLY"},
            },
            {
                "IndexName": LSI5_NAME,
                "KeySchema": [
                    {"AttributeName": "PK", "KeyType": "HASH"},
                    {"AttributeName": "LSI5SK", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            },
        ],
        "StreamSpecification": {
            "StreamEnabled": True,
            "StreamViewType": "NEW_AND_OLD_IMAGES",
        },
    }


def calculate_ttl(now_ms: int, ttl_seconds: int = 86400) -> int:
    """Calculate TTL timestamp (epoch seconds)."""
    return (now_ms // 1000) + ttl_seconds


# --------------------------------------------------------------------------
# Bucket TTL horizons (#271, #296, #532)
#
# The horizon of a cron pattern: how long it takes for the set of instants it
# matches to repeat. Read off the COARSEST field the pattern constrains, which
# is the opposite end from `schedule._granularity` (that one picks a scan step
# from the finest field). `0 0 * * *` constrains hour, so it repeats daily;
# `0 0 1 * *` constrains day-of-month, so it repeats monthly.
# --------------------------------------------------------------------------


def _reset_cycle_seconds(entry: "ScheduleEntry") -> int:
    """Upper bound on the gap between two consecutive edges of one reset entry.

    A thin wrapper over :func:`schedule.cycle_seconds`, which owns the ladder.
    Two unrelated callers ask this same question — here, to size a quota
    bucket's TTL recovery horizon (#532), and ``schedule._reset_scan``, to size
    a reset edge's scan horizon (#574) — and letting the two answers drift is
    precisely what #574 was.

    Every branch rounds **up** — 31 days for a monthly pattern, 366 for an
    annual one — since a horizon that is too short is the harmful direction
    (see :func:`calculate_bucket_ttl_seconds`). The one class it understates is
    a pattern that skips whole years: ``0 0 29 2 *`` fires on Feb 29 and so has
    a real gap near four years against the one year reported here. The
    multiplier absorbs it: at the default 7 the resulting horizon is seven
    years, comfortably past the real gap, and the operator who writes a
    quadrennial quota has bigger questions than bucket expiry.
    """
    return cycle_seconds(parse_cron(entry.cron, entry.tz))


def _time_to_fill_seconds(name: str, cp_milli: int, ra_milli: int, rp_ms: int) -> float:
    """Seconds to refill one set of dripping parameters from empty to full.

    Parameters arrive in milli-units rather than whole ones because that is
    where the schedule overrides reaching here are defined:
    ``schedule.entry_params`` floors a scaled rate at one **milli**-unit, and
    rounding that back to whole tokens would divide by zero. For the unscaled
    base the quotient is identical either way.
    """
    if ra_milli <= 0:
        # Unreachable: `Limit.__post_init__` rejects a zero rate unless a
        # `reset_schedule` pairs with it (and `is_quota` catches those before
        # this function is reached), rejects a negative one outright, and
        # `ScheduleEntry.__post_init__` requires every override to be
        # positive. Stated rather than divided by, so that a future
        # constructor bypassing validation surfaces as this sentence and not
        # as the `ZeroDivisionError` of #532.
        raise ValueError(
            f"limit {name!r} neither drips (refill_amount="
            f"{ra_milli / 1000:g}) nor resets (no reset_schedule), so it can "
            f"never recover and has no bucket TTL horizon (ADR-137)."
        )
    return (cp_milli / ra_milli) * (rp_ms / 1000)


def _recovery_seconds(limit: "Limit") -> float:
    """How long ``limit`` needs to bring a fully spent balance back to full.

    Two shapes, because ADR-137 gives a limit two ways to recover and exactly
    one of them is a rate (see :func:`calculate_bucket_ttl_seconds` for why the
    TTL is built on this quantity rather than on time-to-fill directly).

    A **quota** (``Limit.is_quota`` — no drip at all, ``refill_amount = 0``
    paired with a ``reset_schedule``) recovers in a lump at a calendar edge, so
    its horizon is the reset *period*: the longest it can wait for the next
    edge. Where several reset entries share a limit, the **tightest** cycle
    wins — the balance is restored by whichever entry fires first, so every
    entry's cycle is independently an upper bound and the smallest of them is
    the sharpest one that is still correct.

    Asking :attr:`Limit.is_quota`, the **structural** predicate, is deliberate.
    The temporal question — "is this rate adding tokens right now?", which
    ``models.is_accrual_rate`` and ``BucketState.accrues`` ask — is the wrong
    one here twice over: a TTL is a horizon rather than an instant, and the
    limits reaching this function are the *undivided* config limits (the slow
    path's ``LeaseEntry.limit``, ``_sync_bucket_params``'s resolved config,
    the provisioner's manifest decls), never a per-shard share that could have
    floored to zero on the way in.

    A dripping limit's horizon is the **worst case** across its base parameters
    and every window of its ``schedule`` (#557). The base is always in the set:
    it applies outside every window, and including it is also the rounding-up
    direction. An *absolute* entry — one overriding ``capacity``,
    ``refill_amount`` or ``refill_period_seconds`` rather than scaling — moves
    time-to-fill, and the night window of
    ``per_minute("rpm", 60).with_schedule((ScheduleEntry(cron="0 0-6 * * *",
    refill_amount=1),))`` needs 3600 s against the base's 60 s. Reading the base
    alone gave that bucket a 420 s TTL, so it was swept while still in debt and
    recreated at full capacity — the over-admission ADR-136 exempts
    custom-configured buckets from TTL to avoid. ``scale`` entries come out
    unchanged, as §1.1 intends: capacity and refill move together.

    Worst case rather than the current window because this function holds no
    clock (see :func:`calculate_bucket_ttl_seconds`) and so cannot know which
    window the expiry will land in — nor which windows the bucket will sit idle
    through on the way there.

    The walk is reached only by a limit that drips. A quota takes the branch
    above whatever its parameter schedule says, which is both safe and correct:
    a quota's rate is zero by ADR-137 and dividing by a window's version of it
    would be #532 again, while the reset restores the balance in full within
    the reset period no matter what the windows do to the ceiling.

    A **duration-window** quota (``reset_after``, ADR-139) is the other
    spelling of the same reset half, and it needs no scan at all: the window
    length itself is the recovery horizon — the balance is restored in full
    at most ``reset_after`` after it was last spent, whichever bucket that
    lands on. ``ScheduleEntry.reset_schedule`` is empty for this shape
    (ADR-139: a quota carries `reset_after` or `reset_schedule`, never both),
    so folding it into the ``min()`` below would be ``min()`` over nothing.
    """
    if limit.is_quota:
        if limit.reset_after is not None:
            # A duration window's cycle is `reset_after`, exactly and by
            # construction (ADR-139): no cron parse, no `cycle_seconds`
            # ladder, no rounding-up approximation, and — decisively — no
            # clock, which this function does not have and none of
            # `calculate_bucket_ttl_seconds`'s three production callers can
            # supply. Strictly sharper than the calendar branch below, which
            # rounds a monthly pattern up to 31 days.
            #
            # The two spellings are mutually exclusive (ADR-137/ADR-139), so
            # this is an either/or rather than a `max` — and it must come
            # first, because a duration quota's `reset_schedule` is empty and
            # `min()` over an empty sequence raises.
            #
            # `reset_after_seconds` is `None` only when `reset_after` is —
            # asserted rather than re-derived from `reset_after.total_seconds()`
            # so this stays the single reader of the stored granularity.
            assert limit.reset_after_seconds is not None
            return float(limit.reset_after_seconds)
        return float(min(_reset_cycle_seconds(entry) for entry in limit.reset_schedule))

    cp_milli = limit.capacity * 1000
    ra_milli = limit.refill_amount * 1000
    rp_ms = limit.refill_period_seconds * 1000
    horizons = [_time_to_fill_seconds(limit.name, cp_milli, ra_milli, rp_ms)]
    horizons.extend(
        _time_to_fill_seconds(limit.name, *entry_params(cp_milli, ra_milli, rp_ms, entry))
        for entry in limit.schedule
    )
    return max(horizons)


def calculate_bucket_ttl_seconds(
    limits: "list[Limit]",
    multiplier: int,
) -> int | None:
    """
    Calculate bucket TTL in seconds from the slowest recovery (#271, #296, #532, #557).

    For buckets using default limits (system/resource), a TTL allows DynamoDB
    to auto-expire unused buckets. The TTL is ``max_recovery × multiplier``,
    where the recovery horizon of each limit depends on how that limit
    recovers:

    ===================================  ==========================================
    Limit shape                          Recovery horizon
    ===================================  ==========================================
    Drips (``refill_amount > 0``)        ``(capacity / refill_amount) × refill_period_seconds``,
                                         taken at its **slowest** over the base
                                         parameters and every ``schedule`` window (#557)
    Quota, calendar (``reset_schedule``) the reset period — the cycle of its ``reset_schedule``
    Quota, duration (``reset_after``,    ``reset_after`` itself (ADR-139) — the window is the
    ADR-139)                             horizon, no cron scan needed
    ===================================  ==========================================

    A single ``max`` still spans both shapes, so a composite bucket carrying a
    quota beside a dripping limit expires on whichever recovers more slowly.

    **Why a quota needs its own horizon, and why it is a period rather than a
    wait.** Time-to-fill divides by ``refill_amount``, which ADR-137 fixes at
    zero for every quota; #532 is the ``ZeroDivisionError`` that follows.
    ADR-136 confines the exposure — a bucket resolving its limits from *entity*
    configuration carries no TTL at all — so only resource- and system-level
    quotas reach here, but "no TTL for a quota" is not an available answer for
    exactly those levels: ADR-136 makes TTL the **propagation mechanism** for
    resource and system limits, which do not fan out on change and pick up new
    parameters only by expiring and being recreated. A quota with no TTL would
    enforce its original allowance forever.

    The reset **period** rather than the wait to the next edge, because this
    function holds no clock and every production caller
    (``lease._commit_initial``, ``Repository._sync_bucket_params``, the
    provisioner's ``bucket_sync``) calls it without one. The period bounds that
    wait from above at every instant, which keeps the signature and the three
    call sites unchanged.

    **Every approximation rounds the horizon up**, because the two error
    directions are not symmetric. Too long only delays propagation of a
    parameter change. Too short expires a bucket that is still carrying
    state — and a bucket recreated while in debt comes back at full capacity,
    which for a quota is an unscheduled reset and an over-admission of up to
    ``capacity``.

    Args:
        limits: List of Limit objects to consider (must be non-empty)
        multiplier: Multiplier applied to the max recovery horizon (default: 7)

    Returns:
        TTL in seconds, or None if multiplier <= 0 (disabled) or limits is empty

    Raises:
        ValueError: if a limit neither drips nor resets (unconstructible today;
            see :func:`_recovery_seconds`).
    """
    if multiplier <= 0 or not limits:
        return None

    # Max across all limits, so the slowest to recover governs the whole item.
    max_recovery = max(_recovery_seconds(limit) for limit in limits)
    return int(max_recovery * multiplier)


def calculate_bucket_ttl(
    now_ms: int,
    limits: "list[Limit]",
    multiplier: int,
) -> int | None:
    """
    Calculate bucket TTL timestamp from the slowest recovery (#271, #296, #532).

    ``now + calculate_bucket_ttl_seconds(limits, multiplier)``. See that
    function for the horizon each limit shape contributes — time-to-fill for a
    limit that drips, the reset period for a quota (ADR-137), and a single
    ``max`` across both.

    Args:
        now_ms: Current time in milliseconds
        limits: List of Limit objects to consider
        multiplier: Multiplier applied to the max recovery horizon (default: 7)

    Returns:
        TTL timestamp in epoch seconds, or None if multiplier <= 0 (disabled)
    """
    ttl_seconds = calculate_bucket_ttl_seconds(limits, multiplier)
    if ttl_seconds is None:
        return None
    return (now_ms // 1000) + ttl_seconds


def explicit_schedule_overrides(
    sched: "tuple[ScheduleEntry, ...]",
    reset_sched: "tuple[ScheduleEntry, ...]",
) -> tuple[str | None, dict[str, str]]:
    """A seeded limit's own schedule overrides, spelled out (#633, #541).

    Both ``b_{name}_sched`` and ``b_{name}_rsched`` are written explicitly — the
    limit's compact encoding, or ``BUCKET_SCHED_NONE`` when it has none of that
    kind — so the item default can never leak onto a limit added to an existing
    item. Shared by the seed write and the image a refund pins after it (#721).

    Returns:
        ``(tz, {field: compact})``: the zone the limit's schedules are written
        in, or ``None`` when it has none, and one entry per field.
    """
    tz: str | None = None
    overrides: dict[str, str] = {}
    for field, entries, encoder in (
        (BUCKET_FIELD_SCHED, sched, encode),
        (BUCKET_FIELD_RSCHED, reset_sched, encode_reset),
    ):
        if entries:
            compact, entry_tz = encoder(entries)
            overrides[field] = compact
            tz = tz or entry_tz
        else:
            overrides[field] = BUCKET_SCHED_NONE
    return tz, overrides
