"""Lease management for rate limit acquisitions."""

import asyncio
import logging
import random
import warnings
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import InitVar, dataclass, field, replace
from typing import TYPE_CHECKING, Any, NamedTuple

from . import fill_instant
from .bucket import (
    express_at,
    fill_params,
    retry_after_for_deficit,
    settle,
    try_consume,
    window_end_in_force,
)
from .exceptions import LeaseExpiredError, RateLimitExceeded, ValidationError
from .fill_images import FillImageCache
from .models import (
    BucketState,
    CreditCeiling,
    CreditImage,
    CreditLimitImage,
    CreditPin,
    Limit,
    LimitStatus,
    QuotaDonorDebit,
    QuotaPeriodPin,
)
from .repository_protocol import FillInstantWrite
from .schedule import MAX_TOKENS, next_reset_edge, prev_reset_edge
from .schema import (
    BUCKET_ATTR_PREFIX,
    BUCKET_FIELD_CP,
    BUCKET_FIELD_GC,
    BUCKET_FIELD_PGEN,
    BUCKET_FIELD_PINC,
    BUCKET_FIELD_RF,
    BUCKET_FIELD_RN,
    BUCKET_FIELD_RSCHED,
    BUCKET_FIELD_SCHED,
    BUCKET_FIELD_SCHED_TZ,
    BUCKET_FIELD_SGEN,
    BUCKET_FIELD_SOFT,
    BUCKET_FIELD_TK,
    BUCKET_FIELD_TU,
    BUCKET_FIELD_VU,
    BUCKET_FIELD_WA,
    BUCKET_FIELD_WS,
    BUCKET_FIELD_XI,
    COLLAPSE_FENCE,
    WCU_LIMIT_NAME,
    bucket_attr,
    calculate_bucket_ttl_seconds,
    calculate_ttl,
    decode_stamp,
    explicit_schedule_overrides,
    generation_pin,
    parse_bucket_pk,
    raise_deadline,
)
from .shard_lower import stored_generation
from .write_errors import failure_codes

# TransactionConflict retry constants (Issue #332)
_CONFLICT_MAX_RETRIES = 3
# Full jitter (ADR-145): a move's donor is usually the entity's busiest shard,
# so concurrent creators conflicting on it must not retry in lockstep.
_CONFLICT_BASE_DELAY_S = 0.025  # 25ms cap, doubling each retry: 25ms, 50ms, 100ms
# Floor for an exceeded retry-path status's wait (#633). At a high rate the
# real wait rounds to 0.0, and a 429 saying "retry after 0" is read as "retry
# now" — a hot loop driven by the rejection itself.
_MIN_RETRY_AFTER_S = 0.001
# The wait a contention 429 quotes (#724): the commit kept colliding with
# concurrent transactions on the same item, which clear in milliseconds.
_CONTENTION_RETRY_AFTER_S = 0.1

if TYPE_CHECKING:
    from .repository_protocol import RepositoryProtocol

logger = logging.getLogger(__name__)


@dataclass
class LeaseEntry:
    """Tracks a single bucket within a lease."""

    entity_id: str
    resource: str
    limit: Limit
    state: BucketState
    consumed: int = 0  # total consumed during this lease (tokens, not milli)
    # Original values from DynamoDB read, for ADD delta computation (ADR-115)
    _original_tokens_milli: int = 0  # stored tk before try_consume
    _original_rf_ms: int = 0  # shared rf from composite item read
    _is_new: bool = False  # True if item needs Create path (no existing item)
    # Config source tracking for TTL calculation (Issue #271)
    _has_custom_config: bool = False  # True if entity has custom limits (no TTL)
    # Write-on-enter tracking (Issue #309)
    _initial_consumed: int = 0  # consumption written to DynamoDB on enter
    # Shard the initial consumption was written to (GHSA-76rv). Adjustments
    # and rollbacks must target that same bucket item: the speculative path
    # picks a shard at random, so assuming shard 0 debits a bucket that never
    # held the consumption and, on rollback, credits it tokens it never lost.
    # The slow path targets the shard the fast path selected (issue #439), so
    # _commit_initial() reads and creates on this shard too.
    _shard_id: int = 0
    # Cached shard_count at acquire time; stamped on the item when
    # _commit_initial() creates a new shard bucket (issue #439).
    _shard_count: int = 1
    # The bucket item as this lease last wrote or read it, shared by every
    # entry on the item, or None when nothing is known. A refund pins it (#721).
    _image: CreditImage | None = None
    # The item's quota periods (`rf`, `ws`, `wa`) as last known, for a refund's
    # period guard. Usually `_image`; after the consumption-only retry it is
    # that write's `ALL_NEW`, while `_image` stays the read the ceiling was
    # computed from (#721).
    _period_image: CreditImage | None = None
    # Denormalized entity fields for speculative writes (Issue #315)
    _cascade: bool = False
    _parent_id: str | None = None
    # True when `_cascade` / `_parent_id` are this entry's OWNER's values, read
    # from its META this pass; the write then stamps them on the item (#684).
    _stamp_owner: bool = False
    # The owner's parent generation read with them (ADR-150), stamped beside
    # them and pinned so a pass that read META before a move cannot undo it.
    _parent_generation: int | None = None
    # And its incarnation (ADR-150): a generation only compares within one.
    _parent_incarnation: str | None = None
    # True when this pass read the owner's META, found or not (ADR-150). A
    # create of this entry's item then carries a `ConditionCheck` on that META
    # asserting what was read — `_stamp_owner`'s generation and incarnation, or
    # still no META — so a move landing in between cancels the create.
    _owner_read: bool = False
    # Whether the caller named this limit in acquire(consume=...) (Issue #455).
    # `consume` is the declared scope of a lease: only declared entries are
    # visible through `consumed` and adjustable through adjust()/consume()/
    # release(). The slow path still carries an entry for every resolved
    # limit because _commit_initial() needs them — build_composite_create()
    # writes only the states it is handed, and build_composite_normal()
    # advances the shared `rf` while crediting refill only to the limits it
    # is handed — but those undeclared entries are write-only carriers.
    _declared: bool = True
    # Next instant at which this limit's effective params change (#222 §2.1),
    # or None when it carries no schedule. Computed by the acquire path at the
    # **same** clock reading that drove `effective_params` for this entry's
    # refill, never re-derived at commit time: an item whose `tk` was
    # materialised under one window must not advertise a `vu` belonging to the
    # next one. `_commit_initial()` takes the minimum across the entries
    # sharing a bucket item, because `vu` is one item-level attribute.
    _boundary_ms: int | None = None
    # The next `reset_schedule` edge after that same clock reading, or None
    # when this limit carries no reset schedule (#222 §3.6). The reset half of
    # `_boundary_ms`, kept separate because `_commit_initial()` needs the two
    # apart: an edge crossed between the acquire path's reading and the
    # commit's is the one case `RateLimiter._apply_reset_edge()` cannot have
    # seen, and `rf` is stamped at the *later* reading.
    _reset_edge_ms: int | None = None
    # The duration window this pass opened, epoch ms, or None when it opened
    # none (ADR-140) — i.e. an anchor `_commit_initial` must fan out to the
    # item's siblings. Set by `_open_window_if_elapsed` on an existing bucket,
    # and on a create only for a shard N>0 whose sibling window had ended or
    # was absent (a shard joining a live window has nothing to propagate).
    # Taken at the acquire path's clock reading — never re-derived at commit
    # time, for the same reason
    # `_boundary_ms` is not: the two readings are a round trip apart, and a
    # window that elapsed in between must not silently move the anchor forward
    # past the boundary the admission was gated on.
    _window_start_ms: int | None = None
    # The end of the window in force at that same reading, or None when the
    # limit has no duration window. Set for every window-carrying entry, not
    # only the ones that opened a window, so `_commit_initial` can detect one
    # that elapsed **between** the two readings — the exact analogue of
    # `_reset_edge_ms`, and silent in the same way if unhandled.
    _window_end_ms: int | None = None
    # The `rsa` stored on the item as read, before the acquire path replaced
    # it on the state with the resolved config's length (ADR-139). None for a
    # create, or an item that carried none. `_commit_initial` compares the two
    # and re-stamps `rsa` when the config length changed: a resource- or
    # system-level `reset_after` change never fans out, and without this the
    # item would keep the old length — and the fast path read a window end
    # the slow path no longer enforces — until the window next moved.
    _stored_reset_after_seconds: int | None = None
    # True when the bucket item exists but this limit is missing from it —
    # configured after the item was created (#633). Newness is per limit:
    # `_is_new` stays the item-level create flag (a `Put` of the whole item),
    # while a seeded limit rides the normal `UpdateItem` and is SET in full
    # there instead of `ADD`ed to, since there is nothing to add to.
    _seed: bool = False
    # ADR-145: this pass set the entry's quota grant (a reset or roll), so
    # the rf-locked write must stamp `gc` and pin `shard_count` (I3, I4).
    _granted: bool = False
    # ADR-145: the donor side of the move that funds this created or seeded
    # quota shard, or None (a fresh grant, a dripping limit, an existing
    # limit). `_commit_initial` appends it to the same transaction, after
    # every bucket item, so the move is atomic (I5).
    _donor_debit: QuotaDonorDebit | None = None
    # ADR-157, #858: the bucket generation this pass's quota plan was made on
    # (the siblings it read were kept or left out by it), or None: no plan, or
    # none known then. `_commit_initial` plans again when it is no longer the
    # one this process knows, or not the one shard 0 was read at.
    _plan_generation: int | None = None
    # A dripping limit on a shard this pass creates empty, because others of
    # its bucket exist (ADR-156). A rejected pass still writes the create, with
    # nothing consumed, or the shard would never exist to refill: every later
    # request drawn to it would create it empty again and be rejected.
    _created_empty: bool = False
    # #467: soft-ness was decided on authority trusted over the item's stamp
    # (config read fresh, or an `acquire(limits=...)` override), so a soft
    # limit's balance condition is omitted from the write.
    _soft_trusted: bool = False
    # #467: config was read fresh (or, for an item carrying a soft stamp,
    # uncached) this pass, so the rf-locked write re-stamps `b_{name}_soft`
    # from it — SET to `_stamp_deadline_ms`, or REMOVE — pinned on the stamp as
    # read, and a stale stamp self-heals (ADR-151 decisions 4 and 8).
    _soft_restamp: bool = False
    # ADR-151 decision 8: the deadline a stamp this pass writes carries, at most
    # T after its uncached config read.
    _stamp_deadline_ms: int | None = None
    # The item's `xi` once this lease's slow-path commit landed (#819), or None
    # (a fast-path lease reads it off its `ALL_NEW` state): what an exact
    # return of a fill instant is pinned on.
    _fill_xi: int | None = None
    # A soft fill instant's debit not known to have landed (#819: it is sent
    # after admission and may be given up). A refund of it must not follow a
    # raise to another shard (#857): there it would find room the raise moved,
    # and return tokens this lease never took.
    _debit_lost: bool = False
    # #311: admitted under bypass. Fixed for the life of the lease: the initial
    # write, adjustments, release and rollback touch `tc` only, so tokens a
    # bypassed request never debited are never owed, even if the bypass is
    # cleared mid-lease (ADR-151 §5).
    _bypass: bool = False
    # ADR-151 decision 8: the deadline a bypassed create or bypassed write
    # stamps (renews), at most T after this pass's uncached config read.
    _bypass_until_ms: int | None = None
    # #311, ADR-151 decisions 4 and 8: `(deadline, read)` for an enforced
    # write on an existing item whose `bypass` stamp disagrees with the bypass
    # config this pass read uncached — SET it to `deadline`, or REMOVE it when
    # None — pinned on the deadline read (`read`, None when absent). None
    # leaves the stamp alone.
    _bypass_restamp: tuple[int | None, int | None] | None = None
    # ADR-149: the item as read carries `b_{name}_tu` for this limit, so a
    # reset or roll this commit applies must REMOVE it (the top-up belonged to
    # the period that just ended).
    _stored_top_up: bool = False


def check_amounts(amounts: dict[str, int], method: str) -> None:
    """Refuse an amount larger than ``MAX_TOKENS`` in magnitude, before any I/O (#824).

    ``MAX_TOKENS`` bounds a limit's configuration (#570); an amount past it
    would push a fill instant out of DynamoDB's exact integer range (ADR-154).
    A magnitude, since ``adjust()`` takes negative amounts and a return moves a
    fill instant as far as a debit.
    """
    too_large = sorted(name for name, amount in amounts.items() if abs(amount) > MAX_TOKENS)
    if too_large:
        raise ValidationError(
            method,
            ", ".join(too_large),
            f"amounts must be at most MAX_TOKENS ({MAX_TOKENS}) in magnitude",
        )


def credit_ceilings(
    states: Iterable[tuple[str, BucketState]],
    deltas: dict[str, int],
    now_ms: int,
    image: CreditImage | None,
    period_image: CreditImage | None,
) -> dict[str, CreditCeiling]:
    """The ceiling of every limit ``deltas`` credits, for a self-trimming credit (#721).

    ``states`` pairs each limit name with its shard's state; ``image`` is the
    item as of that state — what the ceiling was computed from, and so what
    its pins must hold. ``period_image`` is the newest known view of the
    item's quota periods, usually ``image`` itself; ``None`` when no view of
    the periods is known. One :func:`credit_ceiling` per credited limit. A
    state that cannot report a ceiling leaves its limit with no ceiling
    condition (the pre-#679 behaviour) rather than fail the refund:
    a credit is never blocked by a broken check.
    """
    ceilings: dict[str, CreditCeiling] = {}
    for name, state in states:
        if deltas.get(name, 0) >= 0 or name in ceilings:
            continue  # only a credit can lift a balance
        try:
            ceilings[name] = credit_ceiling(
                state,
                image.limit(name) if image is not None else None,
                now_ms,
                period_image.rf if period_image is not None else None,
                period_image.limit(name) if period_image is not None else None,
                image.item_sched if image is not None else None,
            )
        except Exception as exc:
            # Its type only: an error's text or a traceback can quote the
            # item, whose key holds the entity id (#893).
            logger.warning("Could not check a credit against its ceiling (%s)", failure_codes(exc))
    return ceilings


def credit_ceiling(
    state: BucketState,
    limit_image: CreditLimitImage | None,
    now_ms: int,
    rf_ms: int | None = None,
    period_limit: CreditLimitImage | None = None,
    item_sched: tuple[str | None, str | None, str | None] | None = None,
) -> CreditCeiling:
    """What one credited limit is checked against, and what that check pins (#721).

    The ceiling is ``BucketState.ceiling_milli`` at ``now_ms`` — schedule, shard
    share and quota grant (ADR-145), the refill clamp's own ceiling. The pins
    are the stored attributes **that ceiling was computed from**
    (``limit_image``, the image of the same state): a pin taken from a newer
    view of the item would match while the ceiling is stale, and the refund
    would land above the real ceiling. With no image there is nothing to pin,
    and the credit is trimmed outright (``sched_raw=None``).

    A quota's credit also carries its period (``QuotaPeriodPin``): a refund of
    a debit made before a reset edge or a window roll must not land in the
    period that followed, which has its own full allowance. ``rf_ms`` and
    ``period_limit`` (``ws``/``wa``) are the newest known view of the item's
    period, which may be newer than the ceiling's state; ``period_limit``
    defaults to ``limit_image``. Without ``rf_ms`` the period cannot be told
    and the credit is dropped. A calendar quota's edge comes from the reset
    cron the lease held, so the period also pins the stored strings that cron
    came from (``item_sched``'s ``rsched`` / ``sched_tz`` and the limit's own
    ``b_{name}_rsched``, from the same image as the ceiling); without them the
    credit is dropped too. An operator reset (ADR-149) crosses no edge, so it
    also pins the reset count ``b_{name}_rn`` from the newest view.

    Every credit also carries the bucket generation its state was read at
    (ADR-157, #858), so it never lands on an item that replaced the debit's.

    The one place the ceiling and its pins are decided, with
    ``Repository._credit_limit_terms`` the one place they become condition
    terms: a new input to the ceiling extends both, as a quota's top-up
    (``b_{name}_tu``, ADR-149) does.
    """
    quota = state.is_quota_state is True
    if period_limit is None:
        period_limit = limit_image
    period: QuotaPeriodPin | None = None
    if quota and rf_ms is not None:
        if state.reset_after_seconds is not None:
            if period_limit is not None:
                period = QuotaPeriodPin(
                    window=(period_limit.window_start_ms, period_limit.window_applied_ms)
                )
        elif limit_image is not None and item_sched is not None:
            period = QuotaPeriodPin(
                reset_edge_ms=next_reset_edge(state.reset_sched, now_ms=rf_ms),
                reset_sched_raw=(item_sched[1], item_sched[2], limit_image.sched_raw[1]),
                # An operator reset crosses no edge (ADR-149): pin its count,
                # from the newest view, like `rf_ms`.
                reset_number=period_limit.reset_number if period_limit is not None else None,
            )
    if limit_image is None:
        return CreditCeiling(
            ceiling_milli=int(state.ceiling_milli(now_ms)),
            capacity_milli=int(state.capacity_milli),
            grant_count=None if state.grant_count is None else int(state.grant_count),
            sched_raw=None,
            quota=quota,
            quota_period=period,
            generation=state.stored_generation,
        )
    return CreditCeiling(
        ceiling_milli=int(state.ceiling_milli(now_ms)),
        capacity_milli=limit_image.capacity_milli,
        grant_count=limit_image.grant_count,
        sched_raw=limit_image.sched_raw,
        topped_up_milli=limit_image.topped_up_milli,
        quota=quota,
        quota_period=period,
        generation=state.stored_generation,
    )


async def write_credit(
    repository: "RepositoryProtocol",
    entity_id: str,
    resource: str,
    deltas: dict[str, int],
    shard_id: int,
    ceilings: dict[str, CreditCeiling],
    pin: CreditPin | None,
    *,
    tokens: bool = True,
    counter: bool = True,
) -> None:
    """Write one adjust item whose credits trim themselves (#721, refs #680).

    A credit is an ``ADD``, and a reset edge or a refill to capacity can land
    between the debit and the credit; the credit then lifts the balance above
    the ceiling, and the speculative fast path (a pure ``ADD`` with no cap)
    spends the surplus. So each credited limit with a known ceiling is
    conditioned on staying at or below it. The usual credit lands in that one
    write (1 WCU). One that would overflow fails the condition (1 WCU) and is
    re-issued unconditionally **with** ``SET vu = 0`` in the same write, which
    keeps the fast path off the item until the next slow pass clamps it. There
    is no window between the credit and the stamp for another process to use.

    The ceilings come from memory, and the real one can have dropped since (a
    re-grant, a doubling, a lowered limit or schedule). So the condition also
    pins what each ceiling was computed from — the limit's stored ``cp`` and
    ``gc``, and the item's ``shard_count`` and ``vu`` as of ``pin`` — and any
    write that could lower it moves one of them. A moved pin only costs the
    fallback. With ``pin`` unknown (``None``), the credit
    goes straight to the trimmed write — one write, nothing to trust.

    A quota's credit is also conditioned, in both writes, on its debit's
    period still being current (``QuotaPeriodPin``): after a reset edge or a
    window roll the new period has its own full allowance, and a refund of
    the old period's debit landing there is spent twice. When the trimmed
    write fails, the quota credits are dropped (logged at debug) and the rest
    of the adjustment is written alone. A quota credit whose period cannot be
    told is dropped up front. Rate limits are unaffected.

    A debit, or a credit with no known ceiling, is one write with no ceiling
    condition. Every write is conditioned on the item existing: an adjustment
    onto an item swept or deleted since the debit would otherwise create a
    stub that rejects the entity forever. When the last write's condition
    fails, the item is gone and there is nothing to adjust: logged at debug,
    not an error. Errors other than a failed condition propagate.

    ``tokens=False`` is a bypassed item's adjustment (#311): it writes ``tc``
    only, so there is no balance to bound and no ceiling or period applies —
    a counter credit can admit nothing (review D6). It is still pinned on the
    bucket generation its ceilings carry (#858), like every credit here: a
    failed pin reads as "the bucket is gone". ``counter=False`` is the
    opposite, ``tk`` only: the bypass refund (#311), whose consumption stays
    counted; its credit trims itself like any other.
    """
    if not tokens:
        item = repository.build_composite_adjust(
            entity_id=entity_id,
            resource=resource,
            deltas=deltas,
            shard_id=shard_id,
            # Only for the generation each credit is pinned on (#858).
            ceilings=ceilings,
            tokens=False,
        )
        if item and not await _write_unless_gone(repository, item, resource):
            await _write_debits_alone(
                repository, entity_id, resource, deltas, shard_id, {"tokens": False}
            )
        return
    unknown = {
        name
        for name, ceiling in ceilings.items()
        if ceiling.quota and ceiling.quota_period is None and deltas.get(name, 0) < 0
    }
    if unknown:
        logger.debug("quota credit dropped for resource=%s: its period cannot be told", resource)
        deltas = {name: delta for name, delta in deltas.items() if name not in unknown}
        ceilings = {name: c for name, c in ceilings.items() if name not in unknown}
    if ceilings and (pin is None or any(c.sched_raw is None for c in ceilings.values())):
        await _write_trimmed(repository, entity_id, resource, deltas, shard_id, ceilings, counter)
        return
    kwargs: dict[str, Any] = {"ceilings": ceilings, "pin": pin} if ceilings else {}
    if not counter:
        kwargs["counter"] = False
    item = repository.build_composite_adjust(
        entity_id=entity_id, resource=resource, deltas=deltas, shard_id=shard_id, **kwargs
    )
    if not item:
        return
    if not ceilings:
        await _write_unless_gone(repository, item, resource)
        return
    try:
        await repository.write_each([item])
    except Exception as exc:
        if not _is_condition_check_failure(exc):
            raise
        await _write_trimmed(repository, entity_id, resource, deltas, shard_id, ceilings, counter)


async def _write_trimmed(
    repository: "RepositoryProtocol",
    entity_id: str,
    resource: str,
    deltas: dict[str, int],
    shard_id: int,
    ceilings: dict[str, CreditCeiling],
    counter: bool = True,
) -> None:
    """Step 2 of a credit: the same ``ADD`` plus ``vu = 0``, quota credits period-guarded.

    A failure with no quota guard means the item is gone. With one, some
    quota's period moved (or the item is gone), but not necessarily every
    quota's: the rest of the adjustment is written alone, then each quota
    credit on its own guard, so only the ones whose period moved are dropped
    (#721). That costs one write per quota credit on the item, on a path
    taken only after a reset or roll raced a refund.
    """
    # `tk` only for the bypass refund (#311); omitted otherwise, so a backend
    # predating the keyword still takes an ordinary credit.
    shape: dict[str, Any] = {} if counter else {"counter": False}
    trimmed = repository.build_composite_adjust(
        entity_id=entity_id,
        resource=resource,
        deltas=deltas,
        shard_id=shard_id,
        ceilings=ceilings,
        trim=True,
        **shape,
    )
    if not trimmed:
        return
    guarded = {
        name
        for name, ceiling in ceilings.items()
        if ceiling.quota_period is not None and deltas.get(name, 0) < 0
    }
    if not guarded:
        if not await _write_unless_gone(repository, trimmed, resource):
            await _write_debits_alone(repository, entity_id, resource, deltas, shard_id, shape)
        return
    try:
        await repository.write_each([trimmed])
    except Exception as exc:
        if not _is_condition_check_failure(exc):
            raise
        rest = repository.build_composite_adjust(
            entity_id=entity_id,
            resource=resource,
            deltas={name: delta for name, delta in deltas.items() if name not in guarded},
            shard_id=shard_id,
            # Still pinned on the bucket generation (#858).
            ceilings={name: c for name, c in ceilings.items() if name not in guarded},
            trim=True,
            **shape,
        )
        if rest and not await _write_unless_gone(repository, rest, resource):
            await _write_debits_alone(repository, entity_id, resource, deltas, shard_id, shape)
        for name in sorted(guarded):
            single = repository.build_composite_adjust(
                entity_id=entity_id,
                resource=resource,
                deltas={name: deltas[name]},
                shard_id=shard_id,
                ceilings={name: ceilings[name]},
                trim=True,
                **shape,
            )
            try:
                await repository.write_each([single])
            except Exception as single_exc:
                if not _is_condition_check_failure(single_exc):
                    raise
                logger.debug(
                    "quota credit dropped for resource=%s: a reset or window roll landed "
                    "since the debit, or the bucket is gone",
                    resource,
                )


async def _write_unless_gone(
    repository: "RepositoryProtocol", item: dict[str, Any], resource: str
) -> bool:
    """Write an adjust item whose only condition is that its bucket is still there.

    A failed condition means the bucket was swept, deleted or replaced by one
    of another generation since the lease saw it: nothing to adjust, and a
    stub must not be created (#721). The entity id is never logged
    (`py/clear-text-logging-sensitive-data`).

    Returns:
        Whether the write landed.
    """
    try:
        await repository.write_each([item])
    except Exception as exc:
        if not _is_condition_check_failure(exc):
            raise
        logger.debug("adjustment skipped: the bucket for resource=%s is gone", resource)
        return False
    return True


async def _write_debits_alone(
    repository: "RepositoryProtocol",
    entity_id: str,
    resource: str,
    deltas: dict[str, int],
    shard_id: int,
    shape: dict[str, Any],
) -> None:
    """Send an adjustment's debits again after its credits found no bucket to land on (#858).

    A credit is pinned on its debit's bucket generation, and the pin is one
    condition on the whole write, so the debits of a mixed adjustment fail
    with it. A debit is owed by whatever bucket is at the key: it is sent
    alone, conditioned only on the item existing. Nothing is sent for an
    adjustment with no debit, or with nothing but debits (never pinned).
    """
    debits = {name: delta for name, delta in deltas.items() if delta > 0}
    if not debits or len(debits) == len(deltas):
        return
    item = repository.build_composite_adjust(
        entity_id=entity_id, resource=resource, deltas=debits, shard_id=shard_id, **shape
    )
    if item:
        await _write_unless_gone(repository, item, resource)


_CreditWrite = tuple[
    str, str, int, dict[str, int], dict[str, CreditCeiling], CreditPin | None, dict[str, bool]
]
"""(entity_id, resource, shard_id, deltas, ceilings, pin, shape) for one adjust write (#721).

``shape`` is ``_bypass_shape``'s keywords for ``write_credit`` (#311)."""


class _FillReturn(NamedTuple):
    """One exact return of fill-instant debits to one bucket item (#819)."""

    entity_id: str
    resource: str
    shard_id: int
    returns: dict[str, tuple[int, BucketState]]
    """Per limit, the millitokens returned and the state its debit was computed against."""
    expressed_ms: int
    """The item's ``xi`` once the lease's commit landed: what the return is pinned on."""
    shard_count: int
    """The bucket's shard count when the debit was made."""
    reserved: dict[str, int]
    """Per limit, what the lease itself debited on the item, in millitokens (:func:`_split_as`)."""


class PeriodNotAppliedError(RateLimitExceeded):
    """The consumption-only retry found a quota period not yet applied (#743).

    The slow pass applied a reset, roll or window open in memory; its
    rf-locked write lost, and the retry's period guard found that nobody has
    applied that period on the item since. The retry must not debit the
    previous period's balance, so the acquire re-plans once from a fresh read
    (`RateLimiter._slow_acquire`). A `RateLimitExceeded`, so any
    other caller of `_commit_initial` reads it as a rejection: it can only
    under-admit.
    """


class SeedNotAppliedError(RateLimitExceeded):
    """The consumption-only retry found a limit the item does not carry yet (#771).

    The slow pass was to seed it (#633) on its rf-locked write, which lost its
    lock to a writer that does not seed; the retry cannot seed a quota,
    session window or schedule (it stamps no ``vu``), and must not debit a
    balance nothing granted — a ``tk`` with no ADR-145 ``gc``, which every
    later pass would read as present and never seed. Nothing was written, so
    the acquire re-plans once from a fresh read (`RateLimiter._slow_acquire`),
    whose rf-locked write seeds it. Raised as the contended 429 (#724): the
    request was not short of anything, it lost two writes in a row to other
    writers, so a second loss stands as "retry shortly" — never a rejection on
    a soft limit's own balance (ADR-151 decision 1).

    Also raised for a create that lost its race twice (#858): no debit failed,
    so the item that won is planned against from a fresh read.
    """

    def __init__(self, statuses: list[LimitStatus]) -> None:
        super().__init__(statuses, contended=True)


class FillInstantLostError(RateLimitExceeded):
    """A slow-path write carrying fill instants did not land (#818).

    Its fill instants were computed exactly from what the pass read, and a
    lost pin means something moved since. The consumption-only retry cannot
    follow: it debits ``tk``, which a limit stored as a fill instant does not
    carry, and writing one beside it would admit twice (ADR-154). Nothing was
    written, so the acquire re-plans once from a fresh read
    (`RateLimiter._slow_acquire`); a second loss stands as the contended 429
    (#724) it is raised as.
    """

    def __init__(self, statuses: list[LimitStatus]) -> None:
        super().__init__(statuses, contended=True)


class BypassLostError(Exception):
    """A bypass-shaped slow-path write found the bucket's stamp gone (internal, #311).

    The bypass was cleared between this pass's (uncached) config read and its
    write. Nothing was written; the acquire is planned again, enforced.
    ``resources`` names the resources whose bypass write failed, so a
    multi-resource acquire re-plans only those enforced (review M3); empty
    when it cannot be told.
    """

    def __init__(self, resources: frozenset[str] = frozenset()) -> None:
        super().__init__("bypass lost" + (f" on {sorted(resources)}" if resources else ""))
        self.resources = resources


class QuotaMoveLostError(Exception):
    """A commit carrying an ADR-145 quota move did not land (internal).

    The transaction failed a condition — the donor spent, reset or regranted
    since it was read, or the recipient raced — or kept conflicting past its
    retries. It rolled back whole, donor untouched, so the plan is stale and
    the acquire re-plans from a fresh read (design §6 step 6). Not exported.

    ``contended`` is True when the move was lost to write conflicts rather
    than to a failed condition: the donor was busy, not spent (#724).
    """

    def __init__(self, *, contended: bool = False) -> None:
        super().__init__("quota move lost" + (" to contention" if contended else ""))
        self.contended = contended


class OwnerStampLostError(RateLimitExceeded):
    """A bucket create was cancelled by its owner's META check (ADR-150).

    The commit created a bucket item stamped with an owner (``cascade`` /
    ``parent_id``) read from META, and the transaction's ``ConditionCheck``
    found that META changed since — a move, or a delete and recreate. Nothing
    was written. The acquire re-plans once from a strongly consistent META
    read (`RateLimiter._slow_acquire`), which also sends the cascade to the
    new parent. A contended `RateLimitExceeded`, so a caller that does not
    re-plan (or a second loss) reads it as a short "busy, retry" rejection:
    it can only under-admit, never reach `on_unavailable`.
    """


class ShardGuardLostError(OwnerStampLostError):
    """A shard N>0 create was cancelled by its guard on shard 0 (ADR-157).

    Shard 0 no longer holds a count above N at the generation the creator
    knew: a collapse landed, shard 0 was re-created, or a raise is live.
    Nothing was written. The cached count and generation were already
    replaced from a strongly consistent read of shard 0, so the acquire
    re-plans once on a shard drawn from them (`RateLimiter._slow_acquire`);
    a second loss stands as the contended 429, which only under-admits.
    """


def _mark_granted(entry: LeaseEntry) -> None:
    """Record a quota reset or roll applied at commit time (ADR-145 I3).

    The acquire path marks the resets it saw; an edge or window end crossed
    between its reading and the commit's is re-applied in `_commit_initial`,
    and that is a re-grant at the item's count exactly the same.
    """
    if entry.limit.is_quota:
        entry.state.grant_count = entry.state.shard_count
        entry.state.topped_up_milli = None
        entry._granted = True


@dataclass
class Lease:
    """
    Manages an active rate limit acquisition.

    Tracks consumption across multiple entities/limits and handles
    rollback on exception.
    """

    repository: "RepositoryProtocol"
    entries: list[LeaseEntry] = field(default_factory=list)
    _committed: bool = False
    _rolled_back: bool = False
    _initial_committed: bool = False  # True after _commit_initial() succeeds (Issue #309)
    degraded: bool = False
    """Whether this is the no-op lease yielded under ``on_unavailable=ALLOW``.

    ``True`` only when the backend was unreachable and the limiter degraded
    to allowing the request (Issue #455). Such a lease has no entries, and
    ``adjust()``, ``consume()`` and ``release()`` are silent no-ops on it —
    the declared-scope check that normally reports keys outside ``consume``
    is skipped, so an outage never turns into a warning storm. Set
    explicitly where that lease is built, never inferred from an empty
    ``entries``: a real lease with nothing declared is not degraded.
    """
    # Keys in acquire(consume=...) that named no configured limit. acquire()
    # already reported them with the right advice, so adjust()/consume()/
    # release() must not report them again with the wrong one ("name the
    # limit in consume" — the caller did). Set where the slow path builds the
    # lease (Issue #455).
    _unknown_keys: frozenset[str] = frozenset()
    # Infrastructure buckets that must be written but must never surface
    # through the lease: today only the reserved `wcu` limit, refilled on the
    # slow path so an idle shard does not look exhausted and drive doubling
    # (ADR-133). Kept out of `entries` so `wcu` cannot reach `consumed`,
    # `adjust()`, or a RateLimitExceeded status — CLAUDE.md requires it to be
    # filtered from every user-facing surface. Only _commit_initial() reads it.
    _carriers: list[LeaseEntry] = field(default_factory=list)
    # The rejection cache's mark taken before the slow path read these buckets
    # (ADR-147). `_record_written_states` records a written state only when no
    # shard of its bucket was forgotten since — a refund landed in between is
    # on the item but not in the state. None: never recorded, only forgotten.
    _cache_mark: int | None = None
    # Names of the declared limits, computed once at construction so the hot
    # path (adjust/consume/release on every request) allocates nothing to
    # answer "is this key declared?". Entries are never appended after the
    # lease is built.
    _declared_names: frozenset[str] = field(init=False, default=frozenset())
    # The resources this lease covers, primary first (ADR-148). Empty on a
    # lease built without `_bind_resources` (internal and test leases): the
    # lease-level methods then scope to every entry, exactly as before
    # multi-resource acquire existed.
    _resources: tuple[str, ...] = ()
    # Per resource, keys acquire() already reported as unknown (Issue #455);
    # `_unknown_keys` stays the primary resource's.
    _unknown_keys_by_resource: dict[str, frozenset[str]] = field(default_factory=dict)
    # Declared limit names per resource, for `resource(name)` handles.
    _declared_by_resource: dict[str, frozenset[str]] = field(init=False, default_factory=dict)
    # Each `consume()` call (ADR-153, #822): an acquire of its own, admitted
    # and committed when it was called, kept here to be rolled back with this
    # lease or committed with it. Its consumption is reported with this
    # lease's and never re-written as an adjustment.
    _consumes: list["Lease"] = field(default_factory=list)
    # How a `consume()` call is admitted: the limiter's own acquire path for
    # (resource, amounts), returning the committed lease, or None when it was
    # allowed through an outage. Set where the lease is yielded; a lease built
    # without a limiter refuses `consume()`.
    _admit: Callable[[str, dict[str, int]], Awaitable["Lease | None"]] | None = None
    # False when the entries are already committed (a combined multi-resource
    # lease, ADR-148): their credit images are the post-write ones, and
    # recomputing them from the entries' states, which are the pre-write ones,
    # would replace them (#721).
    compute_images: InitVar[bool] = True

    def __post_init__(self, compute_images: bool = True) -> None:
        self._index_declared()
        if not compute_images:
            return
        # Each state is the item as read or as a speculative write returned it
        # (ALL_NEW), so together they are the item's image until
        # `_commit_initial` writes a new one (#721). A state not read off an
        # item makes the image unknown.
        groups: dict[tuple[str, str, int], list[LeaseEntry]] = {}
        for entry in self.entries:
            groups.setdefault((entry.entity_id, entry.resource, entry._shard_id), []).append(entry)
        for group_entries in groups.values():
            # The read's own `rf`: the slow path refills the state in
            # memory before the lease exists (`_original_rf_ms`).
            read_rf = next((e._original_rf_ms for e in group_entries if e._original_rf_ms), None)
            image = credit_image([e.state for e in group_entries], rf=read_rf)
            for entry in group_entries:
                entry._image = entry._period_image = image

    def _index_declared(self) -> None:
        """Index declared limit names, lease-wide and per resource."""
        by_resource: dict[str, set[str]] = {}
        for entry in self.entries:
            if entry._declared:
                by_resource.setdefault(entry.resource, set()).add(entry.limit.name)
        self._declared_by_resource = {r: frozenset(names) for r, names in by_resource.items()}
        primary = self._primary
        self._declared_names = frozenset(
            entry.limit.name
            for entry in self.entries
            if entry._declared and (primary is None or entry.resource == primary)
        )

    def _bind_resources(self, resources: tuple[str, ...]) -> None:
        """Record the resources this lease covers, primary first (ADR-148)."""
        self._resources = resources
        self._index_declared()

    @property
    def _primary(self) -> str | None:
        """The primary resource, or None for a lease that never bound one."""
        return self._resources[0] if self._resources else None

    @property
    def resources(self) -> tuple[str, ...]:
        """The resources this lease covers, the primary one first (ADR-148).

        A single-resource acquire covers one resource; ``acquire(...,
        also={...})`` covers the primary resource and every resource in
        ``also``, in that order. Empty on the degraded lease yielded under
        ``on_unavailable=ALLOW``, which covers nothing.
        """
        if self._resources:
            return self._resources
        return tuple(dict.fromkeys(entry.resource for entry in self.entries))

    def resource(self, name: str) -> "LeaseResource":
        """A handle on one resource of this lease (ADR-148).

        ``lease.adjust()``, ``consume()``, ``release()`` and ``consumed`` act
        on the primary resource only — the ``resource`` argument of
        ``acquire()`` — so a single-resource lease behaves exactly as it
        always has. Every other resource of a multi-resource lease is reached
        through its handle::

            async with limiter.acquire(
                "user-1", "search", consume={"rpm": 1, "units": est},
                also={"budget": {"weekly": est}},
            ) as lease:
                ...
                await lease.adjust(units=actual - est)
                await lease.resource("budget").adjust(weekly=actual - est)

        Adjustments made through a handle are written with the rest of the
        lease's adjustments when the context exits, one write per bucket.
        Two resources may declare limits of the same name; each handle sees
        only its own.

        On the degraded lease yielded under ``on_unavailable=ALLOW`` every
        name returns a no-op handle.

        Raises:
            ValidationError: If ``name`` is not a resource of this lease.
        """
        if not self.degraded and name not in self.resources:
            raise ValidationError(
                "resource",
                name,
                f"not a resource of this lease (resources: {list(self.resources)})",
            )
        return LeaseResource(self, name)

    def _scoped(self, resource: str | None) -> list[LeaseEntry]:
        """The declared entries of ``resource`` (every resource for None)."""
        return [
            entry
            for entry in self.entries
            if entry._declared and (resource is None or entry.resource == resource)
        ]

    def _consumed_in(self, resource: str | None) -> dict[str, int]:
        """Total consumed amounts by limit name, for one resource, `consume()` calls included."""
        result: dict[str, int] = {}
        for entry in self._scoped(resource):
            name = entry.limit.name
            result[name] = result.get(name, 0) + entry.consumed
        for inner in self._consumes:
            for name, amount in inner._consumed_in(resource).items():
                result[name] = result.get(name, 0) + amount
        return result

    def _bypassed_in(self, resource: str | None) -> bool:
        """Whether the acquiring entity was admitted under bypass on ``resource``.

        The acquiring entity is the first entry's (a cascade parent's entries
        follow it); ``None`` is the first entry's own resource.
        """
        if not self.entries:
            return False
        entity_id = self.entries[0].entity_id
        for entry in self.entries:
            if entry.entity_id == entity_id and (resource is None or entry.resource == resource):
                return entry._bypass
        return False

    def _overdrawn_in(self, resource: str | None) -> list[str]:
        """The declared soft limits of ``resource`` in debt (every resource for None)."""
        return sorted(
            {
                entry.limit.name
                for entry in self._scoped(resource)
                if entry.limit.soft and entry.state.tokens_milli < 0
            }.union(*(inner._overdrawn_in(resource) for inner in self._consumes))
        )

    @property
    def bypassed(self) -> bool:
        """Whether the acquiring entity was admitted under bypass (#311).

        Nothing was debited from its limits' balances; consumption is still
        counted. A cascade parent resolves its own mode, so a bypassed child
        can still have been gated by its parent. False for the degraded lease.
        Scoped to the primary resource, like ``consumed``: each resource of a
        multi-resource lease resolves its own mode, so use
        ``lease.resource(name).bypassed`` for another one (ADR-148, review D10).
        """
        return self._bypassed_in(self._primary)

    @property
    def overdrawn(self) -> list[str]:
        """Declared soft limits whose balance is in debt on the shard written (#467).

        A soft limit is admitted whatever its balance and may go below zero;
        this says which ones did, read off the admission write's result
        (``ALL_NEW`` on the fast path, the in-memory state on the slow path),
        so it costs nothing. Per shard: a sharded entity can be overdrawn on
        one shard while its siblings still hold tokens. Reflects the state
        after any ``adjust()`` / ``consume()`` / ``release()`` made since.
        Empty for a hard limit, which is never admitted into debt, and for
        the degraded lease. Scoped to the primary resource, like ``consumed``;
        ``lease.resource(name).overdrawn`` for another one (ADR-148, review D10).
        """
        return self._overdrawn_in(self._primary)

    @property
    def consumed(self) -> dict[str, int]:
        """Total consumed amounts by limit name (declared limits only).

        Scoped to the primary resource; use ``lease.resource(name).consumed``
        for another resource of a multi-resource lease (ADR-148).
        """
        return self._consumed_in(self._primary)

    def _require_open(self) -> None:
        """Raise LeaseExpiredError once the lease has committed or rolled back."""
        if self._committed or self._rolled_back:
            raise LeaseExpiredError()

    def _check_declared(
        self,
        amounts: dict[str, int],
        method: str,
        resource: str | None = None,
    ) -> None:
        """Report keys that name no declared limit on this lease (Issue #455).

        A limit absent from ``consume`` was never checked at admission, so
        adjusting it afterwards would drive a bucket negative that never had
        the chance to reject; a typo (``tpmm`` for ``tpm``) would otherwise
        be silent forever. Emits ``FutureWarning`` now; becomes
        ``ValidationError`` in v1.0.0.

        ``FutureWarning`` rather than ``DeprecationWarning``: Python's default
        filters hide ``DeprecationWarning`` unless it is attributed to
        ``__main__``, and ``stacklevel`` attributes this one to application
        code, so it would never surface in a real deployment — the typo
        would stay silent, the exact failure Issue #455 exists to fix.
        ``FutureWarning`` is the category documented for warnings aimed at
        end users of an application and is shown by default.

        The degraded lease yielded under ``on_unavailable=ALLOW`` is exempt:
        it has no entries by design, and warning on every call during an
        outage would turn graceful degradation into noise.
        """
        # The primary resource (or a lease that never bound one) is the
        # common case and keeps its precomputed set. ``resource`` names the
        # handle's resource otherwise (ADR-148).
        if resource is None or resource == self._primary:
            names = self._declared_names
            unknown = self._unknown_keys
            label = f"lease.{method}()"
            where = "acquire(consume=...)"
        else:
            names = self._declared_by_resource.get(resource, frozenset())
            unknown = self._unknown_keys_by_resource.get(resource, frozenset())
            label = f"lease.resource({resource!r}).{method}()"
            where = f"acquire(also={{{resource!r}: ...}})"
        # Fast exit, no allocation: every key is declared (the common case).
        if self.degraded or amounts.keys() <= names:
            return
        # Keys acquire() already reported as unknown are skipped silently.
        undeclared = sorted(amounts.keys() - names - unknown)
        if not undeclared:
            return
        declared = sorted(names)
        warnings.warn(
            f"{label} names limit(s) {undeclared} that were not declared in "
            f"{where}; declared limits on this lease: {declared}. "
            "Undeclared keys are ignored. Name the limit in `consume` (an estimate "
            "of 0 is valid) to make it adjustable. This becomes a ValidationError "
            "in v1.0.0.",
            FutureWarning,
            # 1 = this helper, 2 = adjust()/consume()/release(), 3 = the caller
            stacklevel=3,
        )

    @property
    def _has_adjustments(self) -> bool:
        """Whether any post-enter adjustments were made (Issue #309)."""
        return any(entry.consumed != entry._initial_consumed for entry in self.entries)

    async def consume(self, **amounts: int) -> None:
        """
        Consume additional capacity, written when called (ADR-153, #822).

        Admitted exactly as ``acquire()`` admits a request for these amounts,
        in the same write and round trip: the speculative write (one write
        when this process predicts it), else the slow path. It is committed
        before this call returns, so concurrent callers see it at once, and it
        can raise inside the caller's block.

        A rejected call debits nothing and leaves the lease open. A call that
        landed is rolled back with the lease when the block raises an
        ``Exception``, and kept with it otherwise (a normal exit, or a
        cancellation, #869); ``lease.consumed`` includes it, and it is
        never written again at exit. Under ``on_unavailable=ALLOW`` a backend
        error lets the call through unwritten, as it lets ``acquire()``
        through. The amounts may land on another shard of the bucket than
        the initial consumption (ADR-134).

        Only limits declared in ``acquire(consume=...)`` can be consumed;
        other keys are reported (Issue #455) and ignored.
        On a multi-resource lease this acts on the primary resource only;
        reach the others through :meth:`resource` (ADR-148).

        Args:
            **amounts: Mapping of limit_name -> amount to consume

        Raises:
            ValidationError: If an amount is above ``MAX_TOKENS`` (#824);
                nothing is sent.
            RateLimitExceeded: If a limit cannot cover it, or the bucket is
                contended (``contended=True``); nothing was debited.
            ResourceDisabled: If the resource was disabled since the acquire.
            RateLimiterUnavailable: On a backend error under ``on_unavailable=BLOCK``.
            LeaseExpiredError: If the lease has already exited.
        """
        self._require_open()
        check_amounts(amounts, "consume")
        self._check_declared(amounts, "consume")
        await self._consume_in(self._primary, amounts)

    async def _consume_in(self, resource: str | None, amounts: dict[str, int]) -> None:
        """Admit and commit ``amounts`` of ``resource``'s declared limits, all or none."""
        if self.degraded:
            return
        if resource is None or resource == self._primary:
            declared = self._declared_names
        else:
            declared = self._declared_by_resource.get(resource, frozenset())
        wanted = {
            name: amount for name, amount in amounts.items() if name in declared and amount > 0
        }
        if not wanted:
            return
        if self._admit is None:
            raise RuntimeError("consume() needs a lease yielded by RateLimiter.acquire()")
        target = resource if resource is not None else self.entries[0].resource
        inner = await self._admit(target, wanted)
        if inner is not None:
            for earlier in (self, *self._consumes):
                earlier._follow_fill_pins(inner)
            self._consumes.append(inner)

    def _follow_fill_pins(self, landed: "Lease") -> None:
        """Move this lease's return pins past a later write of its own (#822).

        A ``consume()`` call that took the slow path moved its item's ``xi``,
        on which this lease's exact returns are pinned (ADR-155), and would
        drop them. That write was pinned on the ``xi`` it read: when it read
        this lease's pin, nothing else wrote the item's fill instants in
        between (a reset included), so the pin follows it.
        """
        moved = {
            (entry.entity_id, entry.resource, entry._shard_id): (
                entry.state.stored_expressed_ms,
                entry._fill_xi,
            )
            for entry in landed.entries
            if entry._fill_xi is not None and entry.state.stored_expressed_ms is not None
        }
        for entry in self.entries:
            key = (entry.entity_id, entry.resource, entry._shard_id)
            if key not in moved:
                continue
            read, written = moved[key]
            pin = entry._fill_xi if entry._fill_xi is not None else entry.state.stored_expressed_ms
            if pin == read:
                entry._fill_xi = written

    async def adjust(self, **amounts: int) -> None:
        """
        Adjust consumption by delta (positive or negative).

        Never raises - allows bucket to go negative.
        Use for post-hoc reconciliation (e.g., LLM token counts).

        A negative delta is a credit, an ``ADD``, and a reset edge or a refill
        to capacity since the debit can make it land above the shard's
        ceiling. So the credit is conditioned on staying within the ceiling
        and, when it would not, re-issued with ``vu = 0`` in the same write
        (#721): the next acquire takes the slow path, which clamps every limit,
        and the aggregator does not reopen the fast path meanwhile (#679,
        #681). No process can spend the excess in between. Not covered: a
        limit whose ceiling the lease could not compute (logged, the credit is
        then unconditional) and an adjustment commit that fails partway (#682).

        Only limits declared in ``acquire(consume=...)`` can be adjusted;
        other keys are reported (Issue #455) and ignored.
        On a multi-resource lease this acts on the primary resource only;
        reach the others through :meth:`resource` (ADR-148).

        Args:
            **amounts: Mapping of limit_name -> delta (positive = consume more)

        Raises:
            ValidationError: If a delta, or the lease's net adjustment of a
                limit, is above ``MAX_TOKENS`` in magnitude (#824); nothing is
                recorded.
        """
        self._require_open()
        check_amounts(amounts, "adjust")
        self._check_declared(amounts, "adjust")
        self._apply_adjust(amounts, self._primary)

    def _apply_adjust(
        self, amounts: dict[str, int], resource: str | None = None, method: str = "adjust"
    ) -> None:
        """Apply adjust() deltas to declared entries (shared with release()).

        Each call is bounded on its own (:func:`check_amounts`), and so is the
        net the exit writes per limit, ``consumed - _initial_consumed``: two
        accepted calls could otherwise add up past ``MAX_TOKENS`` and fail at
        exit instead (#824). Refused before anything is recorded.
        """
        too_large = sorted(
            entry.limit.name
            for entry in self._scoped(resource)
            if amounts.get(entry.limit.name, 0)
            and abs(entry.consumed + amounts[entry.limit.name] - entry._initial_consumed)
            > MAX_TOKENS
        )
        if too_large:
            raise ValidationError(
                method,
                ", ".join(too_large),
                f"a lease's net adjustment must stay within MAX_TOKENS ({MAX_TOKENS})",
            )
        now_ms = self.repository._now_ms()

        for entry in self._scoped(resource):
            amount = amounts.get(entry.limit.name, 0)
            if amount == 0:
                continue

            settle(entry.state, amount, now_ms)
            entry.consumed += amount
            # Update consumption counter if initialized (issue #179)
            # Net tracking: counter decreases on release/adjust(negative)
            if entry.state.total_consumed_milli is not None:
                entry.state.total_consumed_milli += amount * 1000

    async def release(self, **amounts: int) -> None:
        """
        Return unused capacity to bucket.

        Equivalent to ``adjust()`` with every amount negated, so the same
        ceiling rule applies: the stored balance can land above the shard's
        ceiling, and the excess is trimmed before the fast path can spend it
        (#679, #681). Returning more than was consumed is therefore not a way
        to grant extra capacity.

        Only limits declared in ``acquire(consume=...)`` can be released;
        other keys are reported (Issue #455) and ignored.
        On a multi-resource lease this acts on the primary resource only;
        reach the others through :meth:`resource` (ADR-148).

        Args:
            **amounts: Mapping of limit_name -> amount to return

        Raises:
            ValidationError: If an amount, or the lease's net adjustment of a
                limit, is above ``MAX_TOKENS`` in magnitude (#824); nothing is
                recorded.
        """
        self._require_open()
        check_amounts(amounts, "release")
        self._check_declared(amounts, "release")
        self._apply_adjust({k: -v for k, v in amounts.items()}, self._primary, "release")

    async def _commit_initial(self) -> None:
        """Write initial consumption to DynamoDB on context enter (Issue #309).

        Persists bucket state using ADD-based writes (ADR-115). Groups entries
        by (entity_id, resource, shard) to build one composite update per
        bucket item. Uses Normal write path first (ADD with refill, CONDITION
        rf=expected). On ConditionalCheckFailedException, falls back to Retry
        path.

        A new bucket is created on the shard the acquire selected, with the
        cached shard_count stamped on it (issue #439). The create is guarded
        by ``attribute_not_exists(PK)``, so if the aggregator's shard
        propagation wins the race the transaction fails its condition check
        and the Retry path debits the now-existing item under ``tk >=
        consumed`` — the same gate the speculative write uses, so the race
        can never over-admit.

        After successful write, records _initial_consumed on each entry so
        that _commit_adjustments() can compute deltas.
        """
        if self._initial_committed or self._committed or self._rolled_back:
            return

        now_ms = self.repository._now_ms()
        repo = self.repository
        # A shard a collapse closed (ADR-157, #859): re-plan on shard 0 when
        # the collapse has flipped, else the contention below.
        await _check_fenced_siblings(repo, (*self.entries, *self._carriers), self.entries, now_ms)
        if any(
            entry.state.raise_until_ms is not None and entry.state.raise_until_ms > now_ms
            for entry in (*self.entries, *self._carriers)
        ):
            # A raise holds a bucket this pass would write (ADR-156): every
            # write it could send is refused until the raise lands. Nothing
            # was written; the caller retries shortly.
            raise _contention_rejection(self.entries, now_ms)

        # Group entries by (entity_id, resource, shard) — one item per bucket,
        # and the shard is part of a bucket's identity (GHSA-76rv). Carriers
        # join here and nowhere else: they must be written, never seen.
        groups: dict[tuple[str, str, int], list[LeaseEntry]] = {}
        for entry in (*self.entries, *self._carriers):
            key = (entry.entity_id, entry.resource, entry._shard_id)
            groups.setdefault(key, []).append(entry)
        # #858: a sibling whose generation is not the one this process knows is
        # settled against shard 0 here, before any item is built: a create's
        # `Put` and its shard-0 guard must be built from one view of the cache.
        await _check_sibling_generations(repo, list(groups.items()), self.entries, now_ms)

        # Build transaction items
        items: list[dict[str, Any]] = []
        # Rollovers this commit persists, per bucket item, for the fan-out
        # after the write (ADR-140). Keyed with the item's shard count so a
        # cascade's child and parent each fan out over their own.
        window_fanouts: dict[tuple[str, str, int, int], dict[str, tuple[int, int]]] = {}
        # Quota shards N>0 this commit creates: (entity, resource, shard,
        # created count, quota names), repaired after the write (ADR-145).
        quota_creates: list[tuple[str, str, int, int, list[str]]] = []
        # Bucket items the rf-locked write leaves in a state the rejection
        # cache can record once it lands: (key, states, shard count, ttl
        # epoch, owner stamps). See `_record_written_states`.
        written_images: list[
            tuple[tuple[str, str, int], list[BucketState], int, int | None, tuple[bool, str | None]]
        ] = []
        # (`shard_count`, `vu`) each bucket item holds once this write lands,
        # for a later refund's pin (#721).
        credit_images: dict[tuple[str, str, int], CreditImage | None] = {}
        period_images: dict[tuple[str, str, int], CreditImage | None] = {}
        # The `xi` each bucket item holds once this write lands (#819).
        fill_xis: dict[tuple[str, str, int], int] = {}
        for (entity_id, resource, shard_id), group_entries in groups.items():
            is_new = group_entries[0]._is_new

            # Calculate TTL based on config source (Issue #271)
            has_custom_config = group_entries[0]._has_custom_config
            limits = [e.limit for e in group_entries]
            multiplier = self.repository._bucket_ttl_refill_multiplier

            if has_custom_config:
                ttl_seconds: int | None = 0  # 0 means REMOVE ttl
            elif multiplier <= 0:
                ttl_seconds = None
            else:
                ttl_seconds = calculate_bucket_ttl_seconds(limits, multiplier)

            # `vu` is one attribute for the whole item, so the earliest change
            # across every limit written here is what has to force the next
            # materialising pass (#222 §2.1). Undeclared entries count: they
            # are materialised by this same write, and a limit the caller did
            # not name still gates the fast path for everyone else. `None`
            # everywhere — the unscheduled majority — leaves `vu` untouched.
            boundaries = [e._boundary_ms for e in group_entries if e._boundary_ms is not None]
            vu = min(boundaries) if boundaries else None

            # The entry carrying the owner's META stamps, when this pass read
            # them (#684): never a carrier or an entry built without them.
            owner_entry = next((e for e in group_entries if e._stamp_owner), None)

            if group_entries[0]._bypass and not is_new:
                # Bypass (#311): `tc` only, conditioned on the stamp. No refill,
                # no `rf`, no reset or window roll — the first enforced pass
                # after the bypass is lifted applies whatever is pending.
                items.append(
                    repo.build_bypass_consume(
                        entity_id,
                        resource,
                        {e.limit.name: e.consumed * 1000 for e in group_entries if e._declared},
                        shard_id,
                        bypass_until_ms=_bypass_deadline(group_entries, now_ms, repo),
                    )
                )
                continue

            if is_new:
                first_entry = owner_entry or group_entries[0]
                items.append(
                    repo.build_composite_create(
                        entity_id=entity_id,
                        resource=resource,
                        states=[e.state for e in group_entries],
                        now_ms=now_ms,
                        ttl_seconds=ttl_seconds if ttl_seconds != 0 else None,
                        cascade=first_entry._cascade,
                        parent_id=first_entry._parent_id,
                        shard_id=shard_id,
                        shard_count=first_entry._shard_count,
                        vu=vu,
                        rf_ms=_monotonic_rf(now_ms, None, group_entries),
                        bypass_until_ms=(
                            _bypass_deadline(group_entries, now_ms, repo)
                            if group_entries[0]._bypass
                            else None
                        ),
                        pgen=(owner_entry._parent_generation if owner_entry is not None else None),
                        pinc=(owner_entry._parent_incarnation if owner_entry is not None else None),
                        **_generation_kwargs(
                            repo, entity_id, resource, shard_id, now_ms, first_entry
                        ),
                    )
                )
                # The create's own `Put` is the item once it lands (#721).
                created = items[-1].get("Put") if isinstance(items[-1], dict) else None
                created_xi = (
                    created.get("Item", {}).get(BUCKET_FIELD_XI, {}).get("N")
                    if isinstance(created, dict)
                    else None
                )
                if created_xi is not None:
                    fill_xis[(entity_id, resource, shard_id)] = int(created_xi)
                credit_images[(entity_id, resource, shard_id)] = credit_image_from_item(
                    created.get("Item") if isinstance(created, dict) else None
                )
                # A create fans out only when it anchored the entity's next
                # window: a shard N>0 whose sibling window had ended or was
                # absent (the limiter sets `_window_start_ms` for exactly that
                # case). A shard that joined a live window, or a shard 0, has
                # nothing to propagate — fanning its `now` out mid-window would
                # drag every sibling's window forward, a reset nobody earned.
                created = {
                    e.limit.name: (e._window_start_ms, e.state.reset_after_seconds)
                    for e in group_entries
                    if e._window_start_ms is not None and e.state.reset_after_seconds is not None
                }
                if created:
                    window_fanouts[(entity_id, resource, shard_id, first_entry._shard_count)] = (
                        created
                    )
                # ADR-145: a quota shard N>0 created at a count a racing
                # doubling may already have overtaken; checked after the write.
                created_quotas = [e.limit.name for e in group_entries if e.limit.is_quota]
                if shard_id != 0 and created_quotas:
                    quota_creates.append(
                        (entity_id, resource, shard_id, first_entry._shard_count, created_quotas)
                    )
            else:
                consumed: dict[str, int] = {}
                refill_amounts: dict[str, int] = {}
                # Every entry in the group participates, declared or not:
                # `ws` is per-limit but the write is one item, exactly as `vu`
                # is, and an undeclared quota sharing the item must still have
                # its window stamped or it will never roll. `rsa` rides with
                # every `ws`: the aggregator and a new shard's inheritance read
                # only the item, and a resource- or system-level `reset_after`
                # never reaches an existing bucket through the param sync.
                windows: dict[str, tuple[int, int]] = {}
                # The configured length where it differs from the item's and
                # the window did not move (a moved window carries it already).
                window_lengths: dict[str, int] = {}
                # Limits missing from this existing item, seeded in full on
                # this write (#633), and the windows they stamp without
                # anchoring the entity's next one (joined, or unsharded).
                seeds: dict[str, BucketState] = {}
                seed_windows: dict[str, tuple[int, int]] = {}
                # The lock compares the `rf` the item really holds, so it is
                # taken from a limit the item really has — never from a seed,
                # whose fresh state is stamped `now` (#633, mode 3). Every
                # entry read off the item shares one `rf`; the seed's own
                # `_original_rf_ms` is the item's too, as the last resort.
                expected_rf = next(
                    (e._original_rf_ms for e in group_entries if not e._seed),
                    group_entries[0]._original_rf_ms,
                )

                # Limits stored, or converted, as fill instants (#818): each is
                # written exactly from what this pass read, never by `ADD tk`,
                # and all at the one `xi` the write stamps — a limit this pass
                # rejected was never moved, and left at an older instant it
                # would skip a schedule boundary the next reader does not
                # re-apply.
                stamped: int | None = None
                if any(e.state.fill_instant is not None for e in group_entries):
                    stamped, _read = _expressed(group_entries)
                    for e in group_entries:
                        express_at(e.state, stamped)
                fill_writes: dict[str, FillInstantWrite] = {}
                for entry in group_entries:
                    name = entry.limit.name
                    consumed_milli = entry.consumed * 1000
                    if not entry._seed and entry.state.fill_instant is not None:
                        read_fi = entry.state.stored_fill_instant
                        pair = _pair_for(entry, consumed_milli)
                        if pair is None and entry.state.fill_instant == read_fi:
                            # Nothing moved it (a carrier, no boundary crossed):
                            # nothing to write.
                            continue
                        fill_writes[name] = FillInstantWrite(
                            fill_instant=entry.state.fill_instant,
                            consumed_milli=consumed_milli,
                            read_fill_instant=read_fi,
                            read_tokens_milli=(
                                entry._original_tokens_milli if read_fi is None else None
                            ),
                            capacity_milli=entry.state.capacity_milli,
                            refill_amount_milli=entry.state.refill_amount_milli,
                            refill_period_ms=entry.state.refill_period_ms,
                            pair=pair,
                        )
                        continue
                    if entry._seed:
                        seeds[name] = entry.state
                        # An edge or a window end crossed between the acquire
                        # path's reading and this one restarts the allowance:
                        # the seed starts at the share in force now, less this
                        # acquire's consumption — the same re-expression the
                        # branches below apply to a limit the item carries.
                        restarted = (
                            entry._reset_edge_ms is not None and entry._reset_edge_ms <= now_ms
                        ) or (entry._window_end_ms is not None and entry._window_end_ms <= now_ms)
                        if restarted:
                            entry.state.tokens_milli = (
                                entry.state.reset_target_milli(now_ms) - consumed_milli
                            )
                            if entry._window_end_ms is not None and entry._window_end_ms <= now_ms:
                                entry._window_start_ms = now_ms
                                entry.state.window_start_ms = now_ms
                        rsa = entry.state.reset_after_seconds
                        ws = entry.state.window_start_ms
                        if (
                            entry.limit.reset_after is not None
                            and rsa is not None
                            and ws is not None
                        ):
                            if entry._window_start_ms is not None:
                                windows[name] = (entry._window_start_ms, rsa)
                            else:
                                seed_windows[name] = (ws, rsa)
                        continue
                    consumed[name] = consumed_milli  # to millitokens
                    refill_amounts[name] = (
                        entry.state.tokens_milli - entry._original_tokens_milli + consumed_milli
                    )
                    # No reset code is needed for an edge the acquire path
                    # already saw: it put the reset target on the state
                    # before `try_consume`, so the line above resolves to
                    # `eff_cp - stored_tk + consumed` on its own, and
                    # `build_composite_normal` turns that into the identical
                    # `ADD (eff_cp - tk_observed)` the aggregator writes.
                    #
                    # An edge crossed *between* the two clock readings is the
                    # exception, and it is silent rather than merely late.
                    # `_apply_reset_edge()` ran at the earlier reading and saw
                    # nothing, yet `rf` below is stamped at this one — so the
                    # next pass compares the edge against an `rf` already past
                    # it and never applies it either. A whole period's quota
                    # disappears, and the aggregator cannot rescue it: it reads
                    # the same poisoned `rf` off the stream image.
                    #
                    # Re-expressing it here cannot double-apply: the acquire
                    # path covers every edge at or before its own reading, and
                    # `_reset_edge_ms` is strictly after it. Admission was
                    # gated against the pre-reset balance, which is the
                    # conservative direction — one request may be rejected at
                    # the boundary, rather than a whole period silently lost.
                    if entry._reset_edge_ms is not None and entry._reset_edge_ms <= now_ms:
                        refill_amounts[name] = (
                            entry.state.reset_target_milli(now_ms) - entry._original_tokens_milli
                        )
                        _mark_granted(entry)
                    # A duration window that elapsed between the acquire
                    # path's reading and this one is the mirror of the edge
                    # case above. `_open_window_if_elapsed()` saw a live window
                    # at the earlier reading, yet this write persists at a
                    # reading already past its end — and ADR-139's anchoring
                    # rule is that the first *persisted* materialising pass
                    # past the end anchors the next window. Left alone, this
                    # write would be that pass without anchoring: `ws` stays
                    # on the dead window, the request is charged to a window
                    # that has closed, and the anchor slips to whichever
                    # request happens to come next.
                    #
                    # So anchor here, at this reading, and restore the balance
                    # the same way the reset edge does. `ws == rf` after the
                    # write, so no later pass re-applies it, and it cannot
                    # double-apply: the acquire path covers every window end
                    # at or before its own reading, and `_window_end_ms` is
                    # strictly after it. Admission was gated against the
                    # pre-roll balance, the conservative direction. `vu` for
                    # this item was computed from the dead window's end and so
                    # is already `<= rf`: the next acquire takes one slow pass
                    # and re-stamps it, the same cost a param boundary crossed
                    # in the gap already pays.
                    if entry._window_end_ms is not None and entry._window_end_ms <= now_ms:
                        entry._window_start_ms = now_ms
                        entry.state.window_start_ms = now_ms
                        refill_amounts[name] = (
                            entry.state.reset_target_milli(now_ms) - entry._original_tokens_milli
                        )
                        _mark_granted(entry)
                    rsa = entry.state.reset_after_seconds
                    if entry._window_start_ms is not None and rsa is not None:
                        windows[name] = (entry._window_start_ms, rsa)
                    elif (
                        entry.limit.reset_after is not None
                        and rsa is not None
                        and rsa != entry._stored_reset_after_seconds
                    ):
                        window_lengths[name] = rsa

                grant_counts = {
                    e.limit.name: e.state.grant_count
                    for e in group_entries
                    if e._granted and not e._seed and e.state.grant_count is not None
                }
                # ADR-149: a reset or roll ends the period a top-up was bought in.
                cleared_top_ups = [
                    e.limit.name
                    for e in group_entries
                    if e._granted and not e._seed and e._stored_top_up
                ]
                pin = [e.state.shard_count for e in group_entries if e._seed and e.limit.is_quota]
                pin += list(grant_counts.values())
                # Computed after the loop above, which can anchor a window at
                # this reading; the lock still compares the stored `expected_rf`.
                written_rf = _monotonic_rf(now_ms, expected_rf, group_entries)
                # What the item holds once this write lands, for a refund's
                # pin (#721): the read image with what this write stamps.
                credit_images[(entity_id, resource, shard_id)] = _written_image(
                    group_entries,
                    rf=written_rf,
                    vu=vu,
                    windows={**seed_windows, **windows},
                    applied=_applied_windows(group_entries),
                )
                # The `vu` this pass read, to pin when the write sets or
                # removes it (#701): only from a state read off the item.
                read_state = next(
                    (e.state for e in group_entries if not e._seed and e.state.stored_vu_read),
                    None,
                )
                # What this write leaves on the item, for the rejection cache
                # (ADR-147): only the plain shape, where the in-memory state is
                # exactly what the write computed.
                if (
                    not seeds
                    and not windows
                    and not window_lengths
                    and not seed_windows
                    and not grant_counts
                    and not boundaries
                    and owner_entry is not None
                    and ttl_seconds is not None
                    and all(
                        not e.limit.is_quota
                        and e._reset_edge_ms is None
                        and e._window_end_ms is None
                        and not e.state.sched
                        for e in group_entries
                    )
                ):
                    written_images.append(
                        (
                            (entity_id, resource, shard_id),
                            [replace(e.state, last_refill_ms=written_rf) for e in group_entries],
                            group_entries[0].state.shard_count,
                            (calculate_ttl(now_ms, ttl_seconds) if ttl_seconds else None),
                            (owner_entry._cascade, owner_entry._parent_id),
                        )
                    )
                # #467: soft stamps re-asserted from config read fresh, and the
                # soft limits whose balance condition this write omits.
                # Each as a deadline or a REMOVE, pinned on the stamp as read
                # (ADR-151 decisions 4 and 8); nothing for a hard limit that
                # carries no stamp.
                soft_stamps: dict[str, int | None] = {}
                soft_reads: dict[str, int | None] = {}
                for e in group_entries:
                    if not e._soft_restamp or e._seed:
                        continue
                    wanted = _stamp_deadline(e, now_ms, repo) if e.state.soft else None
                    if wanted is None and e.state.soft_until_ms is None:
                        continue
                    soft_stamps[e.limit.name] = wanted
                    soft_reads[e.limit.name] = e.state.soft_until_ms
                # What a return is pinned on (ADR-155): the `xi` this write
                # stamps, which it stamps only with a fill instant to write,
                # a seed's included (#862: a lease that seeded every limit
                # recorded none, and its refunds were never sent).
                # Otherwise the item keeps the `xi` it was read with.
                stamps_xi = bool(fill_writes) or any(
                    e._seed and e.state.fill_instant is not None for e in group_entries
                )
                if stamps_xi and stamped is not None:
                    fill_xis[(entity_id, resource, shard_id)] = stamped
                items.append(
                    repo.build_composite_normal(
                        entity_id=entity_id,
                        resource=resource,
                        consumed=consumed,
                        refill_amounts=refill_amounts,
                        # A write to the partition like any other: counted in
                        # `b_wcu_tc`, the rate a shard is split on (#848).
                        count_write=True,
                        # The `tk` each refill delta was computed from (#730).
                        read_tokens={
                            e.limit.name: e._original_tokens_milli
                            for e in group_entries
                            if not e._seed and e.limit.name in consumed
                        },
                        now_ms=now_ms,
                        expected_rf=expected_rf,
                        ttl_seconds=ttl_seconds,
                        shard_id=shard_id,
                        vu=vu,
                        windows={**seed_windows, **windows},
                        window_lengths=window_lengths,
                        applied_windows=_applied_windows(group_entries),
                        seeds=seeds,
                        grant_counts=grant_counts,
                        cleared_top_ups=cleared_top_ups,
                        # A quota seed's share, and a reset or roll's grant,
                        # are only safe at the count they were sized for
                        # (#633, ADR-145 I4): pin them against a racing
                        # doubling. A lost pin falls to the consumption-only
                        # retry, which grants nothing (R5).
                        pin_shard_count=min(pin, default=None),
                        rf_ms=written_rf,
                        # No boundary anywhere in the group means nothing on
                        # this item is scheduled — the group covers every
                        # limit sharing it, declared or not. Leaving `vu`
                        # alone would strand a `vu = 0` written by the #468
                        # fan-out (which stamps it on every fan-out, scheduled
                        # or not, to force exactly this pass), and the fast
                        # path would fail its `vu > now` guard forever.
                        clear_vu=not boundaries,
                        # #701 for the `tk` limits on the write, a seed's
                        # included; a write of fill instants alone, a seeded
                        # one too, is pinned on `xi` instead and never on `vu`,
                        # which quota writers also stamp (ADR-155).
                        pin_vu=read_state is not None
                        and (
                            bool(consumed)
                            or any(state.fill_instant is None for state in seeds.values())
                        ),
                        expected_vu=read_state.stored_vu_ms if read_state is not None else None,
                        owner=(
                            (owner_entry._cascade, owner_entry._parent_id)
                            if owner_entry is not None
                            else None
                        ),
                        soft_stamps=soft_stamps or None,
                        soft_reads=soft_reads or None,
                        soft_trusted=_soft_trusted(group_entries),
                        bypass_stamp=next(
                            (
                                e._bypass_restamp
                                for e in group_entries
                                if e._bypass_restamp is not None
                            ),
                            None,
                        ),
                        owner_pgen=(
                            owner_entry._parent_generation if owner_entry is not None else None
                        ),
                        owner_pinc=(
                            owner_entry._parent_incarnation if owner_entry is not None else None
                        ),
                        fill_instants=fill_writes or None,
                        # Stamped whenever the write stores a fill instant, a
                        # seed's included: a seed is expressed at `stamped`,
                        # and under an older `xi` it would be read from there,
                        # across a boundary it was never expressed across.
                        expressed=_expressed(group_entries) if stamps_xi else None,
                        pin_shard_count_equal=next(
                            (
                                e.state.shard_count
                                for e in group_entries
                                if e.limit.name in fill_writes and e.limit.name != WCU_LIMIT_NAME
                            ),
                            None,
                        ),
                    )
                )
                # The rollover fan-out. A create fans out only in the one case
                # above (it anchored the entity's next window). The item's
                # own `shard_count` is consulted beside the cached one, which
                # can lag it; a sibling the cache has not learned about yet
                # would otherwise keep its old window.
                if windows:
                    fanout_count = max(
                        max(e._shard_count, e.state.shard_count) for e in group_entries
                    )
                    window_fanouts[(entity_id, resource, shard_id, fanout_count)] = dict(windows)

        if not items:
            self._initial_committed = True
            return

        # ADR-145 moves: each donor debit rides in this same transaction (I5),
        # appended after every bucket item so the per-index cancellation
        # reasons below still line up with `groups`. A donor is a sibling
        # shard of the same entity and resource, never the item this commit
        # writes, so no item is touched twice.
        by_bucket: dict[tuple[str, str], list[QuotaDonorDebit]] = {}
        for entry in self.entries:
            if entry._donor_debit is not None:
                by_bucket.setdefault((entry.entity_id, entry.resource), []).append(
                    entry._donor_debit
                )
        # #858: every write of an existing item is pinned on the bucket
        # generation it was planned at, so it cannot land on a replacement.
        _pin_admission_generations(repo, list(groups.items()), items, self.entries, now_ms)
        donor_items: list[dict[str, Any]] = []
        for (entity_id, resource), debits in by_bucket.items():
            donor_items += repo.build_quota_donor_debits(entity_id, resource, debits)
        items += donor_items
        # ADR-150: each create rides with a `ConditionCheck` on its owner's
        # META, last so the per-index reasons above still line up. A move
        # landing between this pass's META read and this write cancels it.
        meta_checks = _meta_checks(repo, list(groups.items()), self.entries, now_ms)
        first_check = len(items)
        items += meta_checks
        # ADR-157: a created shard N>0 also checks shard 0 still holds a count
        # above N at the generation this process knows, so a collapse cannot be
        # undone by a stale create. Where shard 0 is already in this
        # transaction (the donor of a quota move) the terms join that write's
        # own condition: a transaction may touch an item once.
        shard_guards, merged_guards = _shard_guards(repo, list(groups.items()), now_ms, items)
        guard_repo: Any = repo
        first_guard = len(items)
        items += shard_guards

        # Every send of this transaction goes through `_send_commit`, which
        # retries a TransactionConflict (Issue #332) and turns sustained
        # contention into the contended 429 (#724) or a lost move.
        condition_exc = await self._send_commit(items, bool(donor_items), now_ms)
        condition_failed = condition_exc is not None

        if condition_failed and _meta_check_failed(condition_exc, first_check, len(meta_checks)):
            # An owner moved (or was recreated) since this pass read it: the
            # whole transaction rolled back, so the caller re-plans from a
            # strongly consistent read (ADR-150).
            raise _owner_stamp_lost(self.entries, now_ms) from condition_exc

        if condition_failed and _meta_check_failed(condition_exc, first_guard, len(shard_guards)):
            # Shard 0 no longer says what this create was planned from
            # (ADR-157). Learn what it says now before the caller re-plans.
            for guarded_entity, guarded_resource in sorted(set(_guarded_pairs(shard_guards))):
                await guard_repo.refresh_bucket_generation(guarded_entity, guarded_resource)
            raise _shard_guard_lost(self.entries, now_ms) from condition_exc

        if (
            condition_failed
            and condition_exc is not None
            and await self._claim_owner_stamps(groups, condition_exc)
        ):
            # A predecessor's leftover was claimed for this incarnation
            # (ADR-150); the claim moves no `rf`, so the same write — refill
            # and owner stamp included — now passes the lock it lost. Once.
            resent_exc = await self._send_commit(items, bool(donor_items), now_ms)
            if resent_exc is None:
                condition_failed = False
                condition_exc = None
            else:
                if _meta_check_failed(resent_exc, first_check, len(meta_checks)):
                    raise _owner_stamp_lost(self.entries, now_ms) from resent_exc
                condition_exc = resent_exc

        if (
            condition_failed
            and condition_exc is not None
            and _owner_moved_since_read(groups, condition_exc)
        ):
            # The owner of this incarnation moved since this pass read its
            # META (ADR-150): the item already carries a newer generation. The
            # consumption-only retry would debit the parent planned from the
            # stale read and never the new one (review P1), so the acquire
            # re-plans once from a strongly consistent read instead, as a
            # cancelled create does. Nothing was written.
            raise _owner_stamp_lost(self.entries, now_ms) from condition_exc

        if condition_failed and merged_guards and await _merged_guard_lost(repo, merged_guards):
            # The donor was shard 0 and its write carried the guard: shard 0
            # moved on since this plan, so it is the guard that failed, not a
            # spent donor (ADR-157). The cache is already refreshed.
            raise _shard_guard_lost(self.entries, now_ms) from condition_exc

        if condition_failed and donor_items:
            # The whole transaction rolled back — donor untouched — and the
            # plan it carried may be stale: no consumption-only retry, which
            # could not carry the move. The acquire re-plans (design §6 step 6).
            # When neither a donor nor a bucket receiving a move failed — only
            # another item's lock, in a cascade or a multi-resource commit —
            # the move was lost to contention, not to a spent donor (review
            # M2): a second such loss zeroes the slot as a contended 429 that
            # says "retry shortly", not one pointing at the next reset.
            raise QuotaMoveLostError(
                contended=condition_exc is not None
                and not _move_items_failed(condition_exc, list(groups.values()), first_check)
            ) from condition_exc

        lost_bypass: frozenset[str] = frozenset()
        if condition_failed and condition_exc is not None:
            lost_bypass = _bypass_failed_resources(
                list(groups.values()),
                _get_cancellation_reason_codes(condition_exc),
                creates_lose_races=True,
            )
        if lost_bypass:
            if condition_exc is not None and _generation_moved(
                condition_exc, list(groups.items()), items[: len(groups)]
            ):
                # Not a cleared bypass: the bucket was replaced since the read
                # (#858). Nothing was written, and the replacement is planned
                # from its own item, not enforced on this pass's say-so.
                raise _contention_rejection(self.entries, now_ms) from condition_exc
            # The bypass was cleared since this pass read config (#311). The
            # whole transaction rolled back; the acquire is planned again,
            # enforced, rather than retried bypass-shaped or debited here.
            raise BypassLostError(lost_bypass) from condition_exc

        if condition_failed and any(
            e.state.fill_instant is not None and e.consumed > 0
            for group in groups.values()
            for e in group
        ):
            # A fill instant is written exactly from the read, so a lost pin or
            # lock means it moved: re-plan from a fresh read rather than take
            # the consumption-only retry, which writes `tk` (#818). The whole
            # transaction rolled back, so nothing was written. Only one this
            # write debits: the `wcu` carrier, and any fill instant nothing
            # moved, is not debited by the retry either, so a quota-only item
            # keeps it (#821).
            raise FillInstantLostError(
                _contention_rejection(self.entries, now_ms).statuses
            ) from condition_exc

        # Bucket items whose create `Put` was re-issued on the retry path and
        # landed there: a doubling can overtake them exactly as it can the
        # first transaction's, so they get the same repair (ADR-145 R7).
        reissued_creates: set[tuple[str, str, int]] = set()
        if condition_failed:
            # Retry path: ADD consumption only, CONDITION tk>=consumed per limit
            logger.debug("Normal write failed (optimistic lock), retrying consumption-only")
            # A cancelled transaction rolls back every item, including a
            # new-shard Put whose own condition passed. Per-index reasons tell
            # the innocent Put apart from the one that lost its
            # attribute_not_exists race: re-issue the former as-is (the item
            # is still missing, so a consumption-only retry would fail its
            # tk >= consumed check and surface as a spurious rejection); debit
            # the latter consumption-only on that same shard (issue #439). A
            # single-item write has no reasons list: that group is the loser.
            reason_codes = (
                _get_cancellation_reason_codes(condition_exc) if condition_exc is not None else None
            )

            # Quotas whose reset, roll or open the lost write carried (#743).
            retry_guards: dict[tuple[str, str, int], dict[str, tuple[int | None, int | None]]] = {}
            # Limits the lost write was to seed and the retry cannot (#771).
            retry_unseeded: dict[tuple[str, str, int], set[str]] = {}
            retry_maybe_missing: set[tuple[str, str, int]] = set()

            def _consumption_only(
                entity_id: str, resource: str, shard_id: int, group_entries: list[LeaseEntry]
            ) -> dict[str, Any] | None:
                consumed = {
                    e.limit.name: e.consumed * 1000 for e in group_entries if e.consumed > 0
                }
                if group_entries[0]._bypass:
                    # A bypassed create that lost its race to another creator:
                    # count the consumption on the item that won, still only
                    # while it carries the stamp (#311).
                    return (
                        repo.build_bypass_consume(
                            entity_id,
                            resource,
                            consumed,
                            shard_id,
                            bypass_until_ms=_bypass_deadline(group_entries, now_ms, repo),
                        )
                        if consumed
                        else None
                    )
                # A limit the lost write was to seed may still be missing —
                # the lock can be lost to a writer that does not seed (#633).
                # Only a limit this retry debits is seeded here, and only an
                # unscheduled one. Any other is left to the next rf-locked
                # pass: this write stamps no `vu`, so a quota, session window
                # or schedule seeded here could be spent by the fast path past
                # its first boundary; and seeding a limit it does not debit
                # would write `cp` beside a stray `tk = 0` an older client
                # left, turning a repairable item into one that reads as
                # genuinely spent. The cost is one extra rejection, at most,
                # when the lock was lost on the very pass that would seed.
                seeds = {
                    e.limit.name: e.state
                    for e in group_entries
                    if e._seed
                    and e.consumed > 0
                    and not e.state.sched
                    and not e.state.reset_sched
                    and e.state.reset_after_seconds is None
                }
                if not consumed:
                    return None
                # Every limit this retry debits without seeding it: one the
                # failed item turns out not to carry fails the write rather
                # than land on nothing (#771), and the pass is re-planned. A
                # limit to seed that this retry cannot (a quota, window or
                # schedule); every limit of a create that lost its race, since
                # the winner's item may not carry it (a stale config, or a
                # clone of a pre-seed image) and the create's plan is no seed
                # plan; and one gone since the read (a swept item, a param-sync
                # REMOVE), which would otherwise be reported exceeded from
                # memory — on a soft limit, a rejection ADR-151 decision 1
                # forbids.
                unseeded = {name for name in consumed if name not in seeds}
                # Without an image only a limit the pass already knew might be
                # missing (one to seed, or a lost create's) is worth a re-plan.
                if any((e._seed or e._is_new) and e.limit.name in unseeded for e in group_entries):
                    retry_maybe_missing.add((entity_id, resource, shard_id))
                if unseeded:
                    retry_unseeded[(entity_id, resource, shard_id)] = unseeded
                guards = _period_guards(group_entries, now_ms)
                if guards:
                    retry_guards[(entity_id, resource, shard_id)] = guards
                    return repo.build_composite_retry(
                        entity_id=entity_id,
                        resource=resource,
                        consumed=consumed,
                        shard_id=shard_id,
                        seeds=seeds or None,
                        soft_trusted=_soft_trusted(group_entries),
                        period_guards=guards,
                        now_ms=now_ms,
                    )
                return repo.build_composite_retry(
                    entity_id=entity_id,
                    resource=resource,
                    consumed=consumed,
                    shard_id=shard_id,
                    seeds=seeds or None,
                    soft_trusted=_soft_trusted(group_entries),
                    now_ms=now_ms,
                )

            # The item each lost create's debit lands on, when it is the item
            # the create planned (#862).
            winner_images: dict[tuple[str, str, int], CreditImage | None] = {}
            retry_items: list[dict[str, Any]] = []
            # Group behind each retry item, so a re-issued Put that loses its
            # own create race on the retry can be downgraded in place.
            retry_groups: list[tuple[tuple[str, str, int], list[LeaseEntry]]] = []
            for idx, (key, group_entries) in enumerate(groups.items()):
                failed_here = (
                    reason_codes is None
                    or idx >= len(reason_codes)
                    or reason_codes[idx] == "ConditionalCheckFailed"
                )
                if group_entries[0]._is_new and not failed_here:
                    retry_items.append(items[idx])
                    retry_groups.append((key, group_entries))
                    continue
                if group_entries[0]._is_new and condition_exc is not None:
                    winner_images[key] = _adopt_winner(
                        condition_exc, list(groups), key, group_entries, items[idx]
                    )
                retry_item = _consumption_only(*key, group_entries)
                if retry_item is not None:
                    retry_items.append(retry_item)
                    retry_groups.append((key, group_entries))

            # Bounded: a re-issued Put may lose the create race exactly once
            # more (the shard now exists), after which every item is a
            # consumption-only debit whose failure is a real rejection.
            for retry_attempt in range(2):
                if not retry_items:
                    break
                # A re-issued create keeps its META pin (ADR-150): the move
                # could land between the two transactions as well.
                retry_checks = _meta_checks(
                    repo,
                    [
                        group
                        for item, group in zip(retry_items, retry_groups, strict=True)
                        if isinstance(item, dict) and "Put" in item
                    ],
                    self.entries,
                    now_ms,
                )
                # ...and its shard-0 guard (ADR-157): a collapse could land
                # between the two transactions as well.
                retry_shard_guards, _ = _shard_guards(
                    repo,
                    [
                        group
                        for item, group in zip(retry_items, retry_groups, strict=True)
                        if isinstance(item, dict) and "Put" in item
                    ],
                    now_ms,
                    retry_items,
                )
                _pin_admission_generations(repo, retry_groups, retry_items, self.entries, now_ms)
                try:
                    retry_attrs = await _transact_retrying_conflict(
                        repo, retry_items + retry_checks + retry_shard_guards
                    )
                    break
                except Exception as retry_exc:
                    if _meta_check_failed(retry_exc, len(retry_items), len(retry_checks)):
                        raise _owner_stamp_lost(self.entries, now_ms) from retry_exc
                    if _meta_check_failed(
                        retry_exc,
                        len(retry_items) + len(retry_checks),
                        len(retry_shard_guards),
                    ):
                        for entity, resource in sorted(set(_guarded_pairs(retry_shard_guards))):
                            await guard_repo.refresh_bucket_generation(entity, resource)
                        raise _shard_guard_lost(self.entries, now_ms) from retry_exc
                    if not _is_condition_check_failure(retry_exc):
                        if _is_transaction_conflict(retry_exc):
                            # Every write in a transaction lands or none does,
                            # and a single-item one is all there is: nothing
                            # was debited (#724).
                            raise _contention_rejection(self.entries, now_ms) from retry_exc
                        raise
                    codes = _get_cancellation_reason_codes(retry_exc)
                    downgraded: list[dict[str, Any]] = []
                    downgraded_groups: list[tuple[tuple[str, str, int], list[LeaseEntry]]] = []
                    lost_put = False
                    for i, item in enumerate(retry_items):
                        failed_here = (
                            codes is None
                            or i >= len(codes)
                            or codes[i] == ("ConditionalCheckFailed")
                        )
                        if isinstance(item, dict) and "Put" in item and failed_here:
                            key, group_entries = retry_groups[i]
                            winner_images[key] = _adopt_winner(
                                retry_exc, [k for k, _g in retry_groups], key, group_entries, item
                            )
                            fallback = _consumption_only(*key, group_entries)
                            if fallback is not None:
                                downgraded.append(fallback)
                                downgraded_groups.append(retry_groups[i])
                                lost_put = True
                            continue
                        if failed_here:
                            lost_put = False  # a debit failed: truly exhausted
                            break
                        downgraded.append(item)
                        downgraded_groups.append(retry_groups[i])
                    lost_bypass = _bypass_failed_resources(
                        [group for _key, group in retry_groups], codes
                    )
                    if lost_bypass:
                        if _generation_moved(retry_exc, retry_groups, retry_items):
                            raise _contention_rejection(self.entries, now_ms) from retry_exc
                        raise BypassLostError(lost_bypass) from retry_exc
                    if not lost_put or retry_attempt == 1:
                        # Index-aligned with the items that were sent, so each
                        # failure image is attributed to its own bucket.
                        images = _retry_failure_images(
                            retry_exc, [key for key, _group in retry_groups]
                        )
                        if any(
                            raise_deadline(image, now_ms) is not None for image in images.values()
                        ):
                            # A raise took the item between the read and the
                            # retry (ADR-156): refused, nothing debited.
                            raise _contention_rejection(self.entries, now_ms) from retry_exc
                        if _generation_moved(retry_exc, retry_groups, retry_items):
                            # The bucket was replaced between the read and the
                            # retry (#858): its balance is another bucket's,
                            # and nothing was debited.
                            raise _contention_rejection(self.entries, now_ms) from retry_exc
                        # A create that lost its race again failed no debit,
                        # and its winner's image is the only one there is: a
                        # rejection built from it would report every other
                        # item from memory, as exceeded. The acquire re-plans
                        # like one whose seed did not land; a real shortfall
                        # is then rejected from a fresh read.
                        if lost_put or (
                            _still_unseeded(retry_unseeded, images, bool(retry_maybe_missing))
                            and not _genuinely_short(retry_groups, images, now_ms)
                        ):
                            raise SeedNotAppliedError(
                                _contention_rejection(self.entries, now_ms).statuses
                            ) from retry_exc
                        unapplied = _unapplied_periods(retry_guards, images, now_ms)
                        if unapplied:
                            raise PeriodNotAppliedError(
                                _period_statuses(self.entries, now_ms, unapplied)
                            ) from retry_exc
                        statuses = _build_retry_failure_statuses(self.entries, now_ms, images)
                        if not any(status.exceeded for status in statuses):
                            # Every debited limit is a waived soft one: the
                            # write failed for a reason no status can name,
                            # and nothing was debited (#724).
                            raise _contention_rejection(self.entries, now_ms) from retry_exc
                        raise RateLimitExceeded(statuses) from retry_exc
                    retry_items = downgraded
                    retry_groups = downgraded_groups

            # The loop exits only by a landed write (or with nothing to send);
            # every failure above raises. So each `Put` still in the list is
            # a re-issued create that landed — a lost one was downgraded.
            reissued_creates = {
                key
                for item, (key, _group) in zip(retry_items, retry_groups, strict=True)
                if isinstance(item, dict) and "Put" in item
            }
            # What the retry left on each item, for a refund's pin (#721): a
            # re-issued create's own `Put`, or the `ALL_NEW` image a single-item
            # write returns. Anything else -- a multi-item retry, an item the
            # retry did not write -- is as another writer left it: unknown.
            #
            # The ceiling stays the read's, so its pins stay the read's: a pin
            # from the retry's newer image would match while the ceiling it
            # guards is stale (a doubling or a clamp since the read). Only the
            # period guard takes the retry's image (`_period_images`).
            credit_images = {}
            for item, (key, _group) in zip(retry_items, retry_groups, strict=True):
                if isinstance(item, dict) and "Put" in item:
                    credit_images[key] = credit_image_from_item(item["Put"].get("Item"))
                elif len(retry_items) == 1:
                    newer = credit_image_from_item(retry_attrs)
                    if newer is not None:
                        period_images[key] = newer
            # Otherwise -- a multi-item retry (a cascade's child and parent),
            # or a backend that returns no image -- the read's period stands.
            # That never over-admits: a reset after the debit stamps `rf` at
            # or past the first edge after the read's `rf`, and a roll moves
            # `ws`, so the guard can only drop the credit, never land it in
            # the wrong period.
            #
            # A create that lost its race read nothing: its view of the item
            # is the winner's, as the lost `Put` returned it (#862). That is
            # the item before the retry's debit, so the same argument holds.
            for key, winner in winner_images.items():
                if winner is not None and key not in credit_images:
                    credit_images[key] = winner

        # Record initial consumed amounts after successful write
        self._initial_committed = True
        for entry in self.entries:
            entry._initial_consumed = entry.consumed
            # What the item now holds, for a refund's pin (#721).
            key = (entry.entity_id, entry.resource, entry._shard_id)
            entry._fill_xi = fill_xis.get(key)
            if key in credit_images:
                entry._image = entry._period_image = credit_images[key]
            if key in period_images:
                entry._period_image = period_images[key]
            if entry.state.stored_generation is None:
                # A state not read off an item takes the generation of the
                # item its write landed on, which every refund is pinned on
                # (#858): the one the rest of its item was read at (a limit
                # seeded there) or its create lost to, else the one the write
                # left (a create).
                entry.state.stored_generation = _group_generation(groups[key])
            if entry.state.stored_generation is None and entry._period_image is not None:
                entry.state.stored_generation = entry._period_image.generation

        # The lease is committed before the repair and the fan-out run:
        # nothing either does (both swallow their own failures) can leave it
        # half-recorded. The repair runs for every quota create `Put` that
        # landed, in the rf-locked write or re-issued on the retry. The
        # fan-out runs only when the rf-locked write itself landed -- the
        # retry path stamps no `ws`, so a rollover that fell back to it was
        # never persisted.
        self._record_written_states(
            groups, [] if condition_failed else written_images, condition_failed
        )
        try:
            if not condition_failed:
                await self._repair_created_quota_shards(quota_creates)
                await self._fan_out_windows(window_fanouts)
            elif reissued_creates:
                await self._repair_created_quota_shards(
                    [c for c in quota_creates if (c[0], c[1], c[2]) in reissued_creates]
                )
        except BaseException:
            # Both steps swallow their own failures, so this is a cancellation
            # (#869): the commit landed, the caller will never hold the lease,
            # and nothing else would refund it.
            await self._rollback()
            raise

    async def _send_commit(
        self, items: list[dict[str, Any]], carries_moves: bool, now_ms: int
    ) -> Exception | None:
        """Send the commit transaction once, retrying a write conflict (#332, #724).

        A ``TransactionConflict`` rolls the whole transaction back, so it is
        re-sent as-is with full jitter, up to ``_CONFLICT_MAX_RETRIES`` times.
        Every send of the commit goes through here — the first, and the
        re-send after a claimed predecessor's bucket (ADR-150) — so none of
        them can let a conflict escape raw: under ``on_unavailable=ALLOW`` a
        raw error is an unlimited degraded lease.

        Only an answer from DynamoDB is acted on (#731). A commit whose reply
        is lost may have landed: a transaction is re-sent by the SDK under its
        ``ClientRequestToken`` and answered without being applied twice, and a
        one-item commit (a plain ``UpdateItem`` / ``PutItem``) is not re-sent
        at all. Either way an error that is not an answer propagates
        unchanged, and nothing here reads it as a lost condition.

        Returns:
            None when the transaction landed, or the exception when it failed
            a condition (checked first: a lost lock routes to the
            consumption-only retry, a META check to a re-plan). The caller
            decides which.

        Raises:
            QuotaMoveLostError: Sustained contention on a commit carrying an
                ADR-145 move; nothing was written and the caller re-plans.
            RateLimitExceeded: Sustained contention otherwise — the contended
                429 (#724); nothing was debited.
            Exception: Any other error, unchanged; one with no answer from
                DynamoDB leaves it unknown whether the commit landed.
        """
        attempt = 0
        while True:
            try:
                written = await self.repository.transact_write(items)
                _remember_fill_images(self.repository, items, written)
                return None
            except Exception as exc:
                # ConditionalCheckFailed takes priority over TransactionConflict:
                # it means a condition (a lock, a pin) failed, not contention.
                if _is_condition_check_failure(exc):
                    return exc
                if not _is_transaction_conflict(exc):
                    raise  # other errors propagate unchanged
                if attempt < _CONFLICT_MAX_RETRIES:
                    delay = random.uniform(0, _CONFLICT_BASE_DELAY_S * (2**attempt))
                    logger.debug(
                        "TransactionConflict (attempt %d/%d), retrying in %.3fs",
                        attempt + 1,
                        _CONFLICT_MAX_RETRIES,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    attempt += 1
                    continue
                if carries_moves:
                    # A move that kept conflicting wrote nothing; the caller
                    # re-plans it rather than seeing a raw error.
                    raise QuotaMoveLostError(contended=True) from exc
                # Sustained contention, not an outage (#724): the transaction
                # did not apply, so nothing was debited. Reaching
                # `on_unavailable` would admit without limit under ALLOW; a
                # short 429 asks the caller to retry.
                raise _contention_rejection(self.entries, now_ms) from exc

    def _record_written_states(
        self,
        groups: dict[tuple[str, str, int], list[LeaseEntry]],
        written_images: list[
            tuple[tuple[str, str, int], list[BucketState], int, int | None, tuple[bool, str | None]]
        ],
        condition_failed: bool,
    ) -> None:
        """Replace each written bucket's cached state with what the write left (ADR-147).

        Before this the cache kept the image of the failed speculative write
        that sent the acquire here, with the pre-write ``rf``, stamped fresh:
        projected from that stale ``rf`` it could not see the debit this write
        made, and under steady over-demand local rejection then caught almost
        nothing between admissions (#700 review; the cost review measured
        phase 1 saving nothing at 2x without it). The recorded state is what
        the rf-locked write computed. A debit made elsewhere in between leaves
        the item lower than recorded, which only makes local rejection reject
        less; a credit elsewhere is the documented bounded under-admission.
        Every other written bucket — a create, a seed, a window, a quota, a
        schedule, the consumption-only retry, which moves no ``rf`` — is
        forgotten instead.
        """
        cache = getattr(self.repository, "_rejection_cache", None)
        namespace_id = getattr(self.repository, "_namespace_id", None)
        if cache is None or namespace_id is None:
            return
        # A bucket forgotten since the read (a refund that landed in between,
        # or an admin clear) is on the item but not in these states.
        mark = self._cache_mark
        written_images = [
            image
            for image in written_images
            if mark is not None and not cache.forgotten_since(namespace_id, *image[0][:2], mark)
        ]
        recorded = {key for key, *_rest in written_images}
        for key in groups:
            if condition_failed or key not in recorded:
                cache.forget(namespace_id, *key)
        for (entity_id, resource, shard_id), states, shard_count, ttl, owner in written_images:
            cascade, parent_id = owner
            cache.store(
                namespace_id,
                entity_id,
                resource,
                shard_id,
                states,
                shard_count=shard_count,
                vu_ms=None,
                ttl_epoch=ttl,
                disabled=False,  # the slow path resolved access before admitting
                cascades=bool(cascade and parent_id),
                parent_id=parent_id,
            )

    async def _repair_created_quota_shards(
        self, quota_creates: list[tuple[str, str, int, int, list[str]]]
    ) -> None:
        """Raise each quota shard this commit created if a doubling overtook it (ADR-145).

        A create is not pinned to the count it planned at: another client can
        double shard 0 between this pass's plan and its ``Put``, and that
        doubling's propagation finds nothing at this shard yet. Left alone, the
        shard resets at the old count every period, covering slots a shard
        created at the new count also covers. One strongly consistent read of
        shard 0's count per created quota shard (1 RCU), and a write only when
        it lags (:meth:`Repository.repair_created_quota_shard`). The current
        grant keeps its size, so at most one new share can overlap, once, in
        this period (design §8).

        After the commit, like the window fan-out: the caller was admitted and
        the write landed, so a failure here is logged — without the entity id,
        routinely an API key — and swallowed. Only for a ``Put`` that landed:
        in the rf-locked write itself, or re-issued as-is on the
        consumption-only retry after a sibling item failed its condition. A
        create that lost its race is some other writer's item.
        """
        for entity_id, resource, shard_id, created_count, names in quota_creates:
            try:
                await self.repository.repair_created_quota_shard(
                    entity_id, resource, shard_id, created_count, names
                )
            except Exception as exc:
                logger.warning(
                    "quota shard count repair failed for resource=%s shard=%d (%s); the "
                    "shard keeps its created count until a doubling reaches it",
                    resource,
                    shard_id,
                    failure_codes(exc),
                )

    async def _claim_owner_stamps(
        self,
        groups: dict[tuple[str, str, int], list[LeaseEntry]],
        exc: Exception,
    ) -> bool:
        """Claim buckets whose owner pin was lost to another incarnation (ADR-150).

        The rf-locked owner stamp only overwrites a stamp of its own
        incarnation, since this pass's META read may be a deleted
        predecessor's. A bucket a predecessor left behind then refuses every
        slow pass. Each failed item whose image carries a different ``pinc``
        is settled by one strongly consistent META read
        (:meth:`Repository.restamp_owner_if_current`): restamped when this
        pass's incarnation is current, left alone when this pass read a stale
        record. When a bucket was claimed the caller re-sends its write once;
        otherwise this acquire proceeds on the consumption-only retry with the
        parents it planned: a pass that read a predecessor's record debits
        that predecessor's parent once, like any lease opened before a move
        (§7). Failures are logged without the entity id and swallowed.

        Returns:
            Whether any bucket was claimed.
        """
        claimed = False
        images = _retry_failure_images(exc, list(groups))
        for key, group_entries in groups.items():
            owner = next((e for e in group_entries if e._stamp_owner), None)
            image = images.get(key)
            if group_entries[0]._is_new:
                continue  # a create that lost its race stamped no owner
            if owner is None or owner._parent_incarnation is None or image is None:
                continue
            stored = image.get(BUCKET_FIELD_PINC, {}).get("S")
            if stored is None or stored == owner._parent_incarnation:
                continue
            try:
                claimed = (
                    await self.repository.restamp_owner_if_current(*key, owner._parent_incarnation)
                    or claimed
                )
            except Exception as error:
                logger.warning(
                    "could not claim a predecessor's bucket for resource=%s shard=%d (%s)",
                    key[1],
                    key[2],
                    failure_codes(error),
                )
        return claimed

    async def _fan_out_windows(
        self, window_fanouts: dict[tuple[str, str, int, int], dict[str, tuple[int, int]]]
    ) -> None:
        """Propagate each rollover this commit persisted to the item's siblings (ADR-140).

        After the commit, never inside it. The transaction is what makes the
        roll durable on this shard; the fan-out is what stops the entity's
        other shards anchoring windows of their own. Called only when the
        rf-locked write itself landed: the consumption-only retry stamps no
        `ws`, so a rollover that fell back to it -- including one the
        re-expression anchored in memory -- was never persisted, and the next
        pass on this shard re-opens the window and fans out then.

        A failure here is not a failed acquire -- the caller was admitted and
        the write landed -- so it is logged and swallowed. A sibling left on
        the old `ws` opens its own window when that one elapses, which is the
        behaviour without a fan-out; the next rollover re-converges the
        entity. Cost: ``(S - 1) × L`` conditional writes per rollover, none at
        all for an unsharded entity. It runs after `_initial_committed` is
        recorded, so the lease's bookkeeping never depends on it.

        The entity id is never logged: it is routinely an API key
        (`py/clear-text-logging-sensitive-data`), the same rule
        ``bump_shard_count``'s ``MAX_SHARD_COUNT`` warning follows.
        """
        for (entity_id, resource, shard_id, shard_count), windows in window_fanouts.items():
            if shard_count <= 1:
                continue
            try:
                written = await self.repository._propagate_window_start(
                    entity_id, resource, shard_id, shard_count, windows
                )
            except Exception as exc:
                logger.warning(
                    "duration-window fan-out failed for resource=%s (%s); siblings will "
                    "anchor their own windows until one converges them",
                    resource,
                    failure_codes(exc),
                )
                continue
            expected = (shard_count - 1) * len(windows)
            if written < expected:
                logger.debug(
                    "duration-window fan-out wrote %d of %d for resource=%s",
                    written,
                    expected,
                    resource,
                )

    def _close_keeping_consumption(self) -> None:
        """Close a lease whose block ended on something that is not an ``Exception`` (#869).

        A cancellation inside the block keeps what the lease consumed and
        writes nothing at the exit, neither a rollback nor the block's
        adjustments. The lease is over all the same: left open, a reference
        kept past the block still admitted ``consume()`` calls and queued
        adjustments nothing would ever write.
        """
        for inner in self._consumes:
            inner._committed = True
        self._committed = True

    async def _commit_adjustments(self) -> None:
        """Write post-enter adjustment deltas to DynamoDB on context exit (Issue #309).

        No-op if no adjust/consume/release calls were made during the context.
        Each bucket item gets one adjust write (``write_credit``): an ``ADD``,
        whose credits are conditioned on staying within the ceiling and, when
        they would not, re-issued with ``vu = 0`` in the same write (#721).

        The lease is marked committed before the first write, so a write that
        fails is re-raised but never rolled back (#682): items that landed keep
        their adjustment and the rest keep their initial consumption.
        """
        if self._committed or self._rolled_back:
            return

        # Every `consume()` call landed already and is real usage now: none is
        # refunded once the adjustment commit has started (#682).
        for inner in self._consumes:
            inner._committed = True

        if not self._has_adjustments:
            self._committed = True
            return

        writes = self._adjust_writes(
            lambda entry: (entry.consumed - entry._initial_consumed) * 1000
        )

        # The caller's code has finished, so the work happened and the initial
        # consumption is real usage: once an adjustment write is attempted,
        # nothing refunds it (#682). The lease is committed before the first
        # write, so a failure leaves _rollback() a no-op — rolling back after
        # an earlier item landed credited that item twice. Each item is its own
        # write, issued concurrently (ADR-148 D7), so every item is attempted
        # and the ones that landed keep their adjustment before the error
        # propagates.
        returns = self._fill_returns(
            lambda entry: (entry.consumed - entry._initial_consumed) * 1000
        )
        debits = self._fill_debits(lambda entry: (entry.consumed - entry._initial_consumed) * 1000)
        self._committed = True
        failures = await self._write_credits_independently(writes)
        returned = await self._send_fill_returns(returns)
        debited = await self._send_fill_debits(debits)
        if failures:
            raise failures[0][1]
        if returned:
            raise returned[0]
        if debited:
            raise debited[0]

    async def _rollback(self) -> None:
        """Write compensating deltas to restore consumed tokens (Issue #309).

        On error, the initial consumption was already written to DynamoDB by
        _commit_initial(). This method restores those tokens with one
        self-trimming credit per bucket item (``write_credit``, #721): a reset
        edge or a refill to capacity that landed since the debit can no longer
        lift the balance above the ceiling where the fast path would spend it.

        Each refund is written on its own (#729): one that fails after its
        retries — a transaction conflict or throttling on a busy item — is
        logged and the rest are still attempted, so a stuck child refund
        cannot leave the parent debited for work that never happened. Never
        raises: a rollback failure must not mask the caller's exception.
        """
        if self._committed or self._rolled_back:
            return

        self._rolled_back = True

        # Each `consume()` call landed on its own and is refunded on its own,
        # the one that landed at the highest shard count first (the newest
        # on a tie): a call made after a raise made its room on its own
        # shard, and the refund of a call from before it, spread after that
        # raise, would fill it (#857).
        for inner in _refund_order(self._consumes):
            await inner._rollback()

        # Nothing was written to DynamoDB, no compensation needed
        if not self._initial_committed:
            return

        # Negate only what was written on enter
        writes = self._adjust_writes(lambda entry: -entry._initial_consumed * 1000)
        for exc in await self._send_fill_returns(
            self._fill_returns(lambda entry: -entry._initial_consumed * 1000, consumes=False)
        ):
            logger.warning("Failed to return a fill instant on rollback (%s)", type(exc).__name__)
        for (
            _entity_id,
            resource,
            shard_id,
            *_rest,
        ), exc in await self._write_credits_independently(writes):
            # Never the entity id: it is routinely an API key.
            logger.warning(
                "Failed to roll back consumed tokens for resource=%s shard=%d (%s)",
                resource,
                shard_id,
                type(exc).__name__,
            )

    def _adjust_writes(self, delta_of: Callable[[LeaseEntry], int]) -> list[_CreditWrite]:
        """One ``(entity, resource, shard, deltas, ceilings, pin)`` per bucket item touched.

        Grouped by (entity_id, resource, shard) — the shard is part of a
        bucket's identity. ``ceilings`` holds the ceiling the lease resolved
        (``BucketState.ceiling_milli`` now) for every credited limit, and
        ``pin`` the item's (``rf``, ``shard_count``) it was resolved against, or
        None when any entry on the item does not know it (#721).
        """
        groups: dict[tuple[str, str, int], list[LeaseEntry]] = {}
        for entry in self.entries:
            key = (entry.entity_id, entry.resource, entry._shard_id)
            groups.setdefault(key, []).append(entry)

        now_ms = self.repository._now_ms()
        writes: list[_CreditWrite] = []
        for (entity_id, resource, shard_id), group_entries in groups.items():
            # A bypassed item (#311) never had `tk` debited: its adjustments,
            # releases and rollbacks write `tc` only.
            shape = _bypass_shape(group_entries)
            deltas: dict[str, int] = {}
            for entry in group_entries:
                delta = delta_of(entry)
                if delta == 0:
                    continue
                if entry.state.fill_instant is not None and not shape:
                    # A fill instant is never adjusted by `ADD tk`, which would
                    # write a `tk` beside it (ADR-154). A credit is its exact
                    # return (`_fill_returns`), a debit ADR-155's debit pair
                    # (`_fill_debits`), never dropped.
                    continue
                deltas[entry.limit.name] = delta  # millitokens
            if not deltas:
                continue
            images = {e._image for e in group_entries}
            image = images.pop() if len(images) == 1 else None
            period_images = {e._period_image for e in group_entries}
            period_image = period_images.pop() if len(period_images) == 1 else None
            ceilings = credit_ceilings(
                [(e.limit.name, e.state) for e in group_entries],
                deltas,
                now_ms,
                image,
                period_image,
            )
            pin = image.pin if image is not None else None
            writes.append((entity_id, resource, shard_id, deltas, ceilings, pin, shape))
        return writes

    def _fill_returns(
        self, delta_of: Callable[[LeaseEntry], int], *, consumes: bool = True
    ) -> list[_FillReturn]:
        """The exact returns of this lease's fill-instant credits, per bucket item (#819).

        Every entry stored as a fill instant whose delta is negative, on an item
        written in the enforce shape (a bypassed one never had its fill instant
        debited). A soft debit not known to have landed is never returned
        (#871): returned when it was never made, it would mint its tokens. So
        when the lease holds one of a limit, on any shard, the return of that
        limit is at most the debits of it that did land.
        Pinned on the ``xi`` the item held once this lease's commit
        landed. ``reserved`` is what this lease itself debited on the item per
        limit, in millitokens: the most of a return that may follow a raise to
        the shards split from its own (#857). Its ``consume()`` calls count
        too (each a lease of its own, ADR-153), unless ``consumes`` is false:
        a rollback refunds each call on its own, with its own debit. A debit
        the raises since the return's own did not all split is left out
        (:func:`_split_as`), and so is a soft debit not known to have landed.
        """
        groups: dict[tuple[str, str, int], list[LeaseEntry]] = {}
        for entry in self.entries:
            groups.setdefault((entry.entity_id, entry.resource, entry._shard_id), []).append(entry)
        returns = []
        for (entity_id, resource, shard_id), group_entries in groups.items():
            if _bypass_shape(group_entries):
                continue
            leases = (self, *self._consumes) if consumes else (self,)
            credits = {}
            for e in group_entries:
                if e.state.fill_instant is None or delta_of(e) >= 0:
                    continue
                amount = -delta_of(e)
                debits = [
                    d
                    for lease in leases
                    for d in lease.entries
                    if (d.entity_id, d.resource, d.limit.name)
                    == (entity_id, resource, e.limit.name)
                ]
                if any(d._debit_lost for d in debits):
                    landed = sum(
                        d._initial_consumed for d in debits if not (d._debit_lost or d._bypass)
                    )
                    amount = min(amount, landed * 1000)
                if amount > 0:
                    credits[e.limit.name] = (amount, e.state)
            if not credits:
                continue
            # The item's `xi`, off any entry that knows it: a limit seeded on
            # the item was not read from it, and listed first it hid the `xi`
            # the others were read with (#862).
            xi = next(
                (e._fill_xi for e in group_entries if e._fill_xi is not None),
                next(
                    (
                        e.state.stored_expressed_ms
                        for e in group_entries
                        if e.state.stored_expressed_ms is not None
                    ),
                    None,
                ),
            )
            if xi is None:
                continue
            count = next(
                (e.state.shard_count for e in group_entries if e.limit.name != WCU_LIMIT_NAME),
                1,
            )
            generation = _group_generation(group_entries)
            reserved = dict.fromkeys(credits, 0)
            for lease in leases:
                for e in lease.entries:
                    if (
                        e.limit.name in reserved
                        and (e.entity_id, e.resource, e._shard_id)
                        == (entity_id, resource, shard_id)
                        and not e._bypass
                        and not e._debit_lost
                        and e.state.fill_instant is not None
                        and _split_as(e.state, generation, count)
                    ):
                        reserved[e.limit.name] += e._initial_consumed * 1000
            returns.append(_FillReturn(entity_id, resource, shard_id, credits, xi, count, reserved))
        return returns

    def _fill_debits(
        self, delta_of: Callable[[LeaseEntry], int]
    ) -> list[tuple[str, str, int, dict[str, int], int | None]]:
        """This lease's positive fill-instant adjustments, per bucket item (ADR-155).

        ``(entity, resource, shard, debits, generation)`` in millitokens: each
        written by ADR-154's debit pair, never dropped. A bypassed item never
        debits. ``generation`` is the bucket generation the lease's states were
        read at, so a debit for a shard a collapse retired follows its balance
        to shard 0 (ADR-157, #859).
        """
        groups: dict[tuple[str, str, int], list[LeaseEntry]] = {}
        for entry in self.entries:
            groups.setdefault((entry.entity_id, entry.resource, entry._shard_id), []).append(entry)
        debits = []
        for (entity_id, resource, shard_id), group_entries in groups.items():
            if _bypass_shape(group_entries):
                continue
            owed = {
                e.limit.name: delta_of(e)
                for e in group_entries
                if e.state.fill_instant is not None and delta_of(e) > 0
            }
            if owed:
                debits.append(
                    (entity_id, resource, shard_id, owed, _group_generation(group_entries))
                )
        return debits

    async def _send_fill_debits(
        self, debits: list[tuple[str, str, int, dict[str, int], int | None]]
    ) -> list[Exception]:
        """Send each debit on its own; the errors of those that could not land (ADR-155)."""
        repo = self.repository

        async def _send(
            debit: tuple[str, str, int, dict[str, int], int | None],
        ) -> Exception | None:
            entity_id, resource, shard_id, owed, generation = debit
            try:
                await repo.debit_fill_instants(
                    entity_id, resource, shard_id, owed, generation=generation
                )
            except Exception as exc:
                return exc
            return None

        if not debits:
            return []
        outcomes = await asyncio.gather(*[_send(debit) for debit in debits])
        return [exc for exc in outcomes if exc is not None]

    async def _send_fill_returns(self, returns: list[_FillReturn]) -> list[Exception]:
        """Send each exact return on its own; the errors of those that failed (#819)."""
        repo = self.repository

        async def _send(ret: _FillReturn) -> Exception | None:
            try:
                await repo.return_fill_instants(
                    ret.entity_id,
                    ret.resource,
                    ret.shard_id,
                    ret.returns,
                    expressed_ms=ret.expressed_ms,
                    shard_count=ret.shard_count,
                    reserved=ret.reserved,
                )
            except Exception as exc:
                return exc
            return None

        if not returns:
            return []
        outcomes = await asyncio.gather(*[_send(ret) for ret in returns])
        return [exc for exc in outcomes if exc is not None]

    async def _write_credits_independently(
        self, writes: list[_CreditWrite]
    ) -> list[tuple[_CreditWrite, Exception]]:
        """Write each bucket item's credit on its own, concurrently (ADR-148 D7).

        Adjustments and refunds are ``ADD``s with no cross-item atomicity, so
        their order does not matter — only knowing which ones landed does
        (#682). One round trip for every item instead of one each, and one
        that fails after its retries (#729) never stops the others from being
        attempted.

        Returns:
            Each write that failed, with its exception, in order.
        """

        async def _write(write: _CreditWrite) -> Exception | None:
            entity_id, resource, shard_id, deltas, ceilings, pin, shape = write
            try:
                await write_credit(
                    self.repository, entity_id, resource, deltas, shard_id, ceilings, pin, **shape
                )
            except Exception as exc:
                return exc
            return None

        outcomes = await asyncio.gather(*[_write(write) for write in writes])
        return [
            (write, outcome)
            for write, outcome in zip(writes, outcomes, strict=True)
            if outcome is not None
        ]


def _limit_image(
    state: BucketState,
    sched_raw: tuple[str | None, str | None] | None = None,
    window_start_ms: int | None = None,
    window_applied_ms: int | None = None,
) -> CreditLimitImage:
    return CreditLimitImage(
        capacity_milli=state.capacity_milli,
        grant_count=state.grant_count,
        sched_raw=sched_raw if sched_raw is not None else (state.stored_sched_raw or (None, None)),
        window_start_ms=window_start_ms,
        window_applied_ms=window_applied_ms,
        # Only a quota carries a top-up or a reset count (ADR-149), as
        # `report_top_up_milli` reads it.
        topped_up_milli=state.topped_up_milli if state.is_quota_state is True else None,
        reset_number=state.reset_number if state.is_quota_state is True else None,
    )


def credit_image(states: Iterable[BucketState], rf: int | None = None) -> CreditImage | None:
    """The image of the item a set of states was read off (#721).

    The states must all have been read off the item (or returned by a write
    to it); one that was not makes the image unknown (``None``). The reserved
    ``wcu`` limit is skipped: it always deserializes with ``shard_count = 1``.
    """
    read = [s for s in states if s.limit_name != WCU_LIMIT_NAME]
    if not read:
        return None
    first = read[0]
    item_sched = first.stored_item_sched_raw
    if not isinstance(item_sched, tuple) or any(
        s.stored_vu_read is not True
        or not isinstance(s.stored_item_sched_raw, tuple)
        or not isinstance(s.stored_sched_raw, tuple)
        for s in read
    ):
        return None
    return CreditImage(
        shard_count=first.shard_count,
        generation=first.stored_generation or 0,
        vu=first.stored_vu_ms,
        item_sched=item_sched,
        rf=rf if rf is not None else first.last_refill_ms,
        limits=tuple(
            (s.limit_name, _limit_image(s, None, s.window_start_ms, s.window_applied_ms))
            for s in read
        ),
    )


def credit_image_from_item(item: Any) -> CreditImage | None:
    """The image of a raw bucket item: a ``Put``'s ``Item`` or an ``ALL_NEW`` (#721)."""
    if not isinstance(item, dict) or not item:
        return None

    def num(attr: str) -> int | None:
        value = item.get(attr, {}).get("N")
        return int(value) if value is not None else None

    def text(attr: str) -> str | None:
        value = item.get(attr, {}).get("S")
        return value if isinstance(value, str) else None

    suffix = f"_{BUCKET_FIELD_TK}"
    limits: list[tuple[str, CreditLimitImage]] = []
    for attr in item:
        if not (attr.startswith(BUCKET_ATTR_PREFIX) and attr.endswith(suffix)):
            continue
        name = attr[len(BUCKET_ATTR_PREFIX) : -len(suffix)]
        capacity = num(bucket_attr(name, BUCKET_FIELD_CP))
        if not name or name == WCU_LIMIT_NAME or capacity is None:
            continue
        limits.append(
            (
                name,
                CreditLimitImage(
                    capacity_milli=capacity,
                    grant_count=num(bucket_attr(name, BUCKET_FIELD_GC)),
                    sched_raw=(
                        text(bucket_attr(name, BUCKET_FIELD_SCHED)),
                        text(bucket_attr(name, BUCKET_FIELD_RSCHED)),
                    ),
                    window_start_ms=num(bucket_attr(name, BUCKET_FIELD_WS)),
                    window_applied_ms=num(bucket_attr(name, BUCKET_FIELD_WA)),
                    topped_up_milli=num(bucket_attr(name, BUCKET_FIELD_TU)),
                    reset_number=num(bucket_attr(name, BUCKET_FIELD_RN)),
                ),
            )
        )
    return CreditImage(
        shard_count=num("shard_count") or 1,
        generation=stored_generation(item),
        vu=num(BUCKET_FIELD_VU),
        item_sched=(
            text(BUCKET_FIELD_SCHED),
            text(BUCKET_FIELD_RSCHED),
            text(BUCKET_FIELD_SCHED_TZ),
        ),
        rf=num(BUCKET_FIELD_RF) or 0,
        limits=tuple(limits),
    )


def _written_image(
    group: list[LeaseEntry],
    *,
    rf: int,
    vu: int | None,
    windows: dict[str, tuple[int, int]],
    applied: dict[str, int],
) -> CreditImage | None:
    """The item an rf-locked write leaves behind, from what it read and stamped (#721).

    The read image with the write's own stamps: ``rf``, ``vu`` (set to the
    earliest boundary, or removed), the windows it opened and applied, the
    grant counts already on the states, and each seeded limit in full —
    its explicit schedule overrides and, from the first that has one, the
    item's ``sched_tz`` (exactly as ``build_composite_normal`` writes them).
    """
    read = [e.state for e in group if not e._seed]
    base = credit_image(read) or _carrier_image(group, read)
    if base is None:
        return None
    sched, rsched, tz = base.item_sched
    seeded_tz: str | None = None
    limits: list[tuple[str, CreditLimitImage]] = []
    for entry in sorted(group, key=lambda e: e.limit.name):
        state = entry.state
        name = entry.limit.name
        sched_raw: tuple[str | None, str | None] | None = None
        if entry._seed:
            entry_tz, overrides = explicit_schedule_overrides(state.sched, state.reset_sched)
            seeded_tz = seeded_tz or entry_tz
            sched_raw = (overrides[BUCKET_FIELD_SCHED], overrides[BUCKET_FIELD_RSCHED])
        window = windows.get(name)
        limits.append(
            (
                name,
                _limit_image(
                    state,
                    sched_raw,
                    window[0] if window is not None else state.window_start_ms,
                    applied.get(name, state.window_applied_ms),
                ),
            )
        )
    return CreditImage(
        shard_count=base.shard_count,
        generation=base.generation,
        vu=vu,
        item_sched=(sched, rsched, seeded_tz or tz),
        rf=rf,
        limits=tuple(limits),
    )


def _carrier_image(group: list[LeaseEntry], read: list[BucketState]) -> CreditImage | None:
    """The item's own facts, when the write seeded every user limit on it (#862).

    Only the reserved ``wcu`` was read off such an item, and
    :func:`credit_image` skips it (it always reads ``shard_count = 1``). The
    item's generation, schedule strings and ``vu`` are on that state all the
    same; the shard count is the one the seeds were sized at. A count the item
    does not hold fails the credit's pin, and the credit is trimmed: the safe
    direction. Without this the lease had no image, and a quota's refund was
    dropped because its period could not be told.
    """
    seeded = next((e.state for e in group if e._seed), None)
    if seeded is None or not read or any(s.limit_name != WCU_LIMIT_NAME for s in read):
        return None
    carrier = read[0]
    item_sched = carrier.stored_item_sched_raw
    if carrier.stored_vu_read is not True or not isinstance(item_sched, tuple):
        return None
    return CreditImage(
        shard_count=seeded.shard_count,
        generation=carrier.stored_generation or 0,
        vu=carrier.stored_vu_ms,
        item_sched=item_sched,
        rf=carrier.last_refill_ms,
        limits=(),
    )


class LeaseResource:
    """One resource of a lease, reached through ``Lease.resource(name)`` (ADR-148).

    ``adjust()``, ``consume()``, ``release()`` and ``consumed`` behave exactly
    as the lease-level methods do, scoped to this resource's declared limits:
    the ones named for it in ``acquire()``'s ``consume`` (the primary
    resource) or ``also`` (every other one). ``consume()`` is written when
    called (#822); adjustments are written when the lease's context exits,
    where every resource is reconciled together.
    """

    def __init__(self, lease: "Lease", name: str) -> None:
        self._lease = lease
        self.name = name
        """The resource this handle acts on."""

    @property
    def consumed(self) -> dict[str, int]:
        """Total consumed amounts by limit name, for this resource."""
        return self._lease._consumed_in(self.name)

    @property
    def bypassed(self) -> bool:
        """Whether the acquiring entity was admitted under bypass on this resource (#311)."""
        return self._lease._bypassed_in(self.name)

    @property
    def overdrawn(self) -> list[str]:
        """This resource's declared soft limits in debt on the shard written (#467)."""
        return self._lease._overdrawn_in(self.name)

    async def consume(self, **amounts: int) -> None:
        """Consume more of this resource; see :meth:`Lease.consume`.

        Raises:
            ValidationError: If an amount is above ``MAX_TOKENS`` (#824);
                nothing is requested.
            RateLimitExceeded: If any of this resource's limits cannot cover it.
            LeaseExpiredError: If the lease has already exited.
        """
        lease = self._lease
        lease._require_open()
        check_amounts(amounts, "consume")
        lease._check_declared(amounts, "consume", self.name)
        await lease._consume_in(self.name, amounts)

    async def adjust(self, **amounts: int) -> None:
        """Adjust this resource's consumption by delta; see :meth:`Lease.adjust`.

        Never raises for capacity: the bucket may go negative.

        Raises:
            ValidationError: If a delta, or the lease's net adjustment of a
                limit, is above ``MAX_TOKENS`` in magnitude (#824); nothing is
                recorded.
            LeaseExpiredError: If the lease has already exited.
        """
        lease = self._lease
        lease._require_open()
        check_amounts(amounts, "adjust")
        lease._check_declared(amounts, "adjust", self.name)
        lease._apply_adjust(amounts, self.name)

    async def release(self, **amounts: int) -> None:
        """Return unused capacity of this resource; see :meth:`Lease.release`.

        Raises:
            ValidationError: If an amount, or the lease's net adjustment of a
                limit, is above ``MAX_TOKENS`` in magnitude (#824); nothing is
                recorded.
            LeaseExpiredError: If the lease has already exited.
        """
        lease = self._lease
        lease._require_open()
        check_amounts(amounts, "release")
        lease._check_declared(amounts, "release", self.name)
        lease._apply_adjust({k: -v for k, v in amounts.items()}, self.name, "release")

    def __repr__(self) -> str:
        return f"LeaseResource({self.name!r})"


def _move_items_failed(exc: Exception, groups: list[list[LeaseEntry]], first_check: int) -> bool:
    """Whether a cancelled commit failed on a quota move's own items (ADR-145).

    The commit's items are one per group (bucket items, in order), then the
    donor debits, then the META checks (from ``first_check``). The move is in
    play when a donor debit failed, or the bucket receiving a move did. With
    no per-item reasons nothing can be told, and the move counts as lost.
    """
    codes = _get_cancellation_reason_codes(exc)
    if codes is None:
        return True
    for index, code in enumerate(codes[:first_check]):
        if code == "None":
            continue
        if index >= len(groups):
            return True  # a donor debit
        if any(entry._donor_debit is not None for entry in groups[index]):
            return True  # the recipient
    return False


def _get_cancellation_reason_codes(exc: Exception) -> list[str] | None:
    """Extract CancellationReasons codes from a TransactionCanceledException.

    Returns a list of reason codes (e.g. ["ConditionalCheckFailed", "None"]),
    or None if the exception is not a TransactionCanceledException or has no reasons.
    """
    response = getattr(exc, "response", None)
    if response is None:
        return None
    error_code = response.get("Error", {}).get("Code", "")
    exc_name = type(exc).__name__
    if exc_name != "TransactionCanceledException" and error_code != "TransactionCanceledException":
        return None
    reasons = response.get("CancellationReasons", [])
    return [r.get("Code", "None") for r in reasons]


def _is_condition_check_failure(exc: Exception) -> bool:
    """Check if an exception is a DynamoDB ConditionalCheckFailedException.

    For TransactionCanceledException, inspects CancellationReasons to distinguish
    ConditionalCheckFailed (returns True) from TransactionConflict (returns False).
    """
    exc_name = type(exc).__name__
    if exc_name == "ConditionalCheckFailedException":
        return True
    # Check CancellationReasons for TransactionCanceledException
    reason_codes = _get_cancellation_reason_codes(exc)
    if reason_codes is not None:
        return "ConditionalCheckFailed" in reason_codes
    # botocore ClientError fallback (non-transaction). A transport error (a
    # read timeout, a closed connection) carries `response = None`.
    if hasattr(exc, "response"):
        error_code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code", "")
        if error_code == "ConditionalCheckFailedException":
            return True
    return False


def _is_transaction_conflict(exc: Exception) -> bool:
    """Check if an exception is a DynamoDB TransactionConflict.

    TransactionConflict occurs when concurrent transactions touch the same items.
    Unlike ConditionalCheckFailed, this indicates transient contention that should
    be retried as-is (not via the consumption-only retry path).
    """
    reason_codes = _get_cancellation_reason_codes(exc)
    if reason_codes is not None:
        return "TransactionConflict" in reason_codes
    # A one-item commit goes out as a plain UpdateItem / PutItem
    # (`transact_write`), where the same collision surfaces as its own error
    # code rather than a cancellation reason (#724).
    if hasattr(exc, "response"):
        error_code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code", "")
        return bool(error_code == "TransactionConflictException")
    return False


def _bypass_write_failed(
    groups: list[list[LeaseEntry]],
    reason_codes: list[str] | None,
    *,
    creates_lose_races: bool = False,
) -> bool:
    """Whether a failed transaction failed on a bypass-shaped write (#311).

    ``groups`` is index-aligned with the transaction's items. Without reasons
    (a single-item write) the one group is the one that failed. With
    ``creates_lose_races``, a bypassed create is not counted: its ``Put``
    fails only by losing the create race, which the retry path handles.
    """
    failed = _bypass_failed_resources(groups, reason_codes, creates_lose_races=creates_lose_races)
    return bool(failed)


def _bypass_failed_resources(
    groups: list[list[LeaseEntry]],
    reason_codes: list[str] | None,
    *,
    creates_lose_races: bool = False,
) -> frozenset[str]:
    """The resources whose bypass-shaped write failed, by :func:`_bypass_write_failed`'s rule."""
    failed: set[str] = set()
    for idx, group in enumerate(groups):
        if not group[0]._bypass or (creates_lose_races and group[0]._is_new):
            continue
        if (
            reason_codes is None
            or idx >= len(reason_codes)
            or reason_codes[idx] == "ConditionalCheckFailed"
        ):
            failed.add(group[0].resource)
    return frozenset(failed)


def _stamp_deadline(entry: LeaseEntry, now_ms: int, repo: Any) -> int:
    """The deadline a soft stamp this entry's write sets (ADR-151 decision 8).

    The one the acquire computed before its uncached config read; an entry
    built without one (by hand) takes the commit's own reading.
    """
    if entry._stamp_deadline_ms is not None:
        return entry._stamp_deadline_ms
    return int(repo._stamp_deadline(now_ms))


def _pair_for(entry: LeaseEntry, consumed_milli: int) -> fill_instant.Write | None:
    """ADR-154's write that takes ``entry``'s read fill instant to the one the pass computed.

    Chosen from the read (#820): not full when the read shows ``z >= t``, full
    otherwise, at the clock reading the pass admitted at, bounded by the slack
    for a hard limit and unbounded for a soft one. None when no such write
    reproduces it exactly — a conversion from ``tk``, a re-expression across a
    schedule boundary, nothing consumed — which the pinned ``SET`` writes.
    """
    state = entry.state
    read = state.stored_fill_instant
    if read is None or consumed_milli <= 0 or state.fill_instant is None:
        return None
    t_ms = state.last_refill_ms
    params = fill_params(state, max(t_ms, state.expressed_ms or t_ms))
    if read >= fill_instant.stamp(t_ms, params):
        pair = fill_instant.not_full_write(t_ms, consumed_milli, params, bounded=not state.soft)
    else:
        pair = fill_instant.full_write(t_ms, consumed_milli, params)
    if not pair.applies(read) or pair.apply(read) != state.fill_instant:
        return None
    return pair


def _expressed(group_entries: list[LeaseEntry]) -> tuple[int, int | None]:
    """The expression instant a write of fill instants stamps, and the one it read (#818).

    The latest any of its fill instants was expressed at, and the item's `xi` as
    the pass read it, off any limit read from the item.
    """
    stamped = max(
        e.state.expressed_ms
        for e in group_entries
        if e.state.fill_instant is not None and e.state.expressed_ms is not None
    )
    read = next(
        (e.state.stored_expressed_ms for e in group_entries if e.state.stored_vu_read),
        None,
    )
    return stamped, read


def _generation_kwargs(
    repo: Any,
    entity_id: str,
    resource: str,
    shard_id: int,
    now_ms: int,
    first_entry: LeaseEntry,
) -> dict[str, int]:
    """The ``sgen`` keyword for a shard create (ADR-157), empty when there is none.

    Asked of the repository only when it offers ``create_generation``: a
    backend without it stamps no generation, which reads as generation 0.
    """
    decide = getattr(repo, "create_generation", None)
    sgen = (
        decide(entity_id, resource, shard_id, now_ms, created_empty=first_entry._created_empty)
        if decide is not None
        else None
    )
    return {} if sgen is None else {"sgen": sgen}


def _bypass_deadline(group: list[LeaseEntry], now_ms: int, repo: Any) -> int:
    """The deadline a bypassed group's write stamps (ADR-151 decision 8).

    The one the acquire computed from its uncached config read; a lease built
    without one (a hand-built entry) takes the commit's own reading, which is
    later than any read the entry could have come from only by the commit's
    own latency.
    """
    deadline = group[0]._bypass_until_ms
    return deadline if deadline is not None else int(repo._stamp_deadline(now_ms))


def _bypass_shape(group: list[LeaseEntry]) -> dict[str, bool]:
    """``build_composite_adjust`` keywords for one bucket item's adjustment.

    A bypassed item (#311) never had ``tk`` debited, so its adjustments,
    releases and rollbacks write ``tc`` only. Passed only when needed, so a
    backend whose builder predates the keyword keeps working.
    """
    return {"tokens": False} if group and group[0]._bypass else {}


def _soft_trusted(group: list[LeaseEntry]) -> frozenset[str]:
    """The soft limits whose balance condition a write may omit (#467).

    Only limits admitted as soft on authority trusted over the item's own
    stamp. Every other limit's condition admits on the item's stamp instead,
    so a limit soft on the item is never rejected by a write either way.
    """
    return frozenset(
        e.limit.name for e in group if e._soft_trusted and e.state.soft and not e._seed
    )


def _remember_fill_images(
    repo: "RepositoryProtocol", items: list[dict[str, Any]], written: dict[str, Any] | None
) -> None:
    """Keep what a landed commit wrote as the fast path's image of its shards (#821).

    A create's ``Put`` is the item exactly, and so is a single update's
    ``ALL_NEW``. Without it, the first fast-path request after this process's
    own slow pass on a shard storing fill instants sent today's write only to
    have it refused and learn the image (+1 WCU). An image decides no
    admission (``fill_images``), so a stale one costs at most a failed write.
    A backend without the cache keeps nothing.
    """
    images = [
        item["Put"]["Item"]
        for item in items
        if isinstance(item, dict) and isinstance(item.get("Put"), dict) and "Item" in item["Put"]
    ]
    # A create that landed is the generation it stamped (ADR-157): learned at
    # once, or this process's next shard create would be guarded on 0.
    learn = getattr(repo, "learn_created_generation", None)
    if learn is not None:
        for image in images:
            pk = image.get("PK", {}).get("S", "")
            if BUCKET_FIELD_SGEN in image and "/BUCKET#" in pk:
                _ns, entity_id, resource, _shard = parse_bucket_pk(pk)
                learn(entity_id, resource, int(image[BUCKET_FIELD_SGEN]["N"]))
    cache = getattr(repo, "_fill_images", None)
    if not isinstance(cache, FillImageCache):
        return
    if isinstance(written, dict):
        images.append(written)
    for image in images:
        pk = image.get("PK", {}).get("S", "")
        if BUCKET_FIELD_XI not in image or "/BUCKET#" not in pk:
            continue
        cache.store(parse_bucket_pk(pk), image)


async def _transact_retrying_conflict(
    repo: "RepositoryProtocol", items: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """``transact_write`` retried with full jitter on a transaction conflict (#724).

    A conflict rolls the whole write back, so re-sending it is safe. Returns
    what ``transact_write`` returns (a single update's ``ALL_NEW`` image). The
    last attempt's error propagates unchanged.
    """
    for attempt in range(_CONFLICT_MAX_RETRIES):
        try:
            return await repo.transact_write(items)
        except Exception as exc:
            if not _is_transaction_conflict(exc) or _is_condition_check_failure(exc):
                raise
            await asyncio.sleep(random.uniform(0, _CONFLICT_BASE_DELAY_S * (2**attempt)))
    return await repo.transact_write(items)


def _applied_windows(group: list[LeaseEntry]) -> dict[str, int]:
    """The window each window limit's balance reflects after this write (#640).

    Stamped as ``b_{name}_wa`` for **every** limit on the item whose duration
    window is in force, not only the ones this pass opened or rolled: the
    acquire path has already applied any window the shard had not
    (``RateLimiter._apply_window_roll``), a seed starts in the window it
    joined or opened, and a window that elapsed between the two clock readings
    was re-anchored above — so after this write every such balance reflects
    ``state.window_start_ms``. Stamping the ones that did not move is what
    marks an item written before the marker, so it stops depending on ``rf``.

    The value is the ``ws`` this pass read or opened. A rollover fan-out that
    lands on the item between the read and this write moves ``ws`` without
    touching ``rf``, so the ``rf`` lock passes; the stale value stamped here
    leaves that newer window unapplied (``ws > wa``) and the next pass rolls
    it, which is the point of stamping a value rather than copying the path.
    """
    return {
        e.limit.name: e.state.window_start_ms
        for e in group
        if e.limit.reset_after is not None
        and e.state.reset_after_seconds is not None
        and e.state.window_start_ms is not None
    }


def _monotonic_rf(now_ms: int, stored_rf: int | None, group: list[LeaseEntry]) -> int:
    """The ``rf`` a materialising write stamps: never backward, never below a window (ADR-140).

    ``max(now, stored rf, every applied window start on the item)``. On an item
    without the #640 ``wa`` marker a duration window rolls when ``ws > rf``
    (``BucketState.window_rolled``'s fallback), so there ``rf`` is the only
    record that a shard has applied its window, and a writer whose clock runs
    **behind** the one that stamped the item would otherwise erase that
    record (the marker is what protects an item against a writer that does
    not follow this rule — one predating ADR-139):

    * on an existing item, ``rf = now`` moves ``rf`` backward past ``ws``, the
      next pass reads ``ws > rf`` and resets the balance again, and every
      request from the slow clock refunds everything spent before it — an
      unbounded quota;
    * on a created shard, the inherited ``ws`` of a window a faster clock
      opened lands above ``rf = now``, so the shard re-rolls on its next pass.

    Holding ``rf`` at or above both closes each. Refill is unaffected in the
    direction that matters: ``bucket.refill_bucket`` treats a non-positive
    elapsed time as zero, so an ``rf`` ahead of a later reader's clock grants
    nothing rather than a negative refill. Only entries whose limit has a
    window vote with their ``ws``: a stale start left behind by a limit that no
    longer has one is not a window in force.

    Args:
        now_ms: The commit's clock reading.
        stored_rf: The ``rf`` read off the item, or ``None`` for a create.
        group: Every entry written to this one bucket item.
    """
    candidates = [now_ms]
    if stored_rf is not None:
        candidates.append(stored_rf)
    candidates.extend(
        e.state.window_start_ms
        for e in group
        if e.limit.reset_after is not None and e.state.window_start_ms is not None
    )
    return max(candidates)


def _period_guards(
    group: list[LeaseEntry], now_ms: int
) -> dict[str, tuple[int | None, int | None]]:
    """The period each quota this pass reset, rolled or opened (#743).

    ``(reset_edge_ms, None)`` for a calendar quota — the edge the write would
    have applied, the latest at or before ``now_ms`` — or ``(None,
    window_start_ms)`` for a session quota, the window it opened or rolled to.
    Only a quota the retry debits, and only one this pass granted: a period
    nobody granted was already current. Never a trusted soft quota (review
    D7): a soft limit is never a reason to reject (ADR-151 decision 1), and
    its guard tripping raised a 429 marking it exceeded. Debiting the old
    period instead is harmless for it — the reset that is still pending
    forgives its debt — and the consumption stays counted in ``tc``. A soft
    quota trusted only on the item's stamp keeps a guard, waived by a live
    stamp exactly as its balance floor is (``build_composite_retry``).
    """
    guards: dict[str, tuple[int | None, int | None]] = {}
    trusted_soft = _soft_trusted(group)
    for entry in group:
        if not (entry._granted and entry.limit.is_quota and entry.consumed > 0):
            continue
        if entry.limit.name in trusted_soft:
            continue
        state = entry.state
        if state.reset_after_seconds is not None:
            if state.window_start_ms is not None:
                guards[entry.limit.name] = (None, state.window_start_ms)
        else:
            edge = prev_reset_edge(state.reset_sched, now_ms)
            if edge is not None:
                guards[entry.limit.name] = (edge, None)
    return guards


def _unapplied_periods(
    guards: dict[tuple[str, str, int], dict[str, tuple[int | None, int | None]]],
    images: dict[tuple[str, str, int], dict[str, Any]],
    now_ms: int,
) -> set[tuple[tuple[str, str, int], str]]:
    """The (bucket, quota) pairs whose period guard the failed retry tripped (#743).

    Read off each failed write's ``ALL_OLD`` image: a calendar quota whose
    ``rf`` is still before the edge, or a session quota whose ``wa`` is not
    the window. No image, nothing can be told: the rejection stands as before.
    A quota whose image carries a live soft stamp waived its guard (review
    D7): it did not trip, and it is never reported exceeded.
    """
    unapplied: set[tuple[tuple[str, str, int], str]] = set()
    for key, per_limit in guards.items():
        item = images.get(key)
        if not item:
            continue
        rf = int(item.get(BUCKET_FIELD_RF, {}).get("N", "0"))
        for name, (edge, window_start) in per_limit.items():
            soft_until = decode_stamp(item.get(bucket_attr(name, BUCKET_FIELD_SOFT)))
            if soft_until is not None and soft_until > now_ms:
                continue
            applied = item.get(bucket_attr(name, BUCKET_FIELD_WA), {}).get("N")
            if (edge is not None and rf < edge) or (
                window_start is not None and applied != str(window_start)
            ):
                unapplied.add((key, name))
    return unapplied


def _still_unseeded(
    unseeded: dict[tuple[str, str, int], set[str]],
    images: dict[tuple[str, str, int], dict[str, Any]],
    maybe_missing: bool = True,
) -> bool:
    """A failed retry's item lacks a limit the retry debited without seeding (#771).

    Read off each failed write's ``ALL_OLD`` image: the limit's ``cp`` or
    ``tk`` is absent. A transaction returns an image only for the items whose
    condition failed, so an item with none passed its condition and is not
    the cause. With no image at all (a backend that returns none) nothing can
    be told: the pass is re-planned when ``maybe_missing`` — it was to seed a
    limit, or its create lost its race, so the retry's debit may have had no
    balance to land on and a fresh read either seeds it or finds the real
    shortfall. Otherwise the rejection stands, as before.
    """
    if not images:
        return maybe_missing and bool(unseeded)
    return any(
        (item := images.get(key)) is not None
        and any(
            bucket_attr(name, field) not in item
            for name in names
            for field in (BUCKET_FIELD_CP, BUCKET_FIELD_TK)
        )
        for key, names in unseeded.items()
    )


def _genuinely_short(
    groups: list[tuple[tuple[str, str, int], list[LeaseEntry]]],
    images: dict[tuple[str, str, int], dict[str, Any]],
    now_ms: int,
) -> bool:
    """A failed retry's image shows a limit the item carries short of its debit.

    A real rejection outranks a missing limit's re-plan (#771 review): the
    redo would only find the same shortfall, a round trip later — or, on a
    second loss, report it as the contended 429. Only an enforced limit
    counts: a trusted soft one carries no balance condition, and one whose
    image stamp is live is waived (ADR-151 decision 1). Only a declared one:
    the reserved ``wcu`` is never a reason to reject (a short one doubles the
    shard count on the fast path).
    """
    for key, group in groups:
        item = images.get(key)
        if not item:
            continue
        trusted = _soft_trusted(group)
        for entry in group:
            name = entry.limit.name
            raw_tk = item.get(bucket_attr(name, BUCKET_FIELD_TK), {}).get("N")
            if (
                entry.consumed <= 0
                or not entry._declared
                or name in trusted
                or raw_tk is None
                or bucket_attr(name, BUCKET_FIELD_CP) not in item
            ):
                continue
            soft_until = decode_stamp(item.get(bucket_attr(name, BUCKET_FIELD_SOFT)))
            if soft_until is not None and soft_until > now_ms:
                continue
            if int(raw_tk) < entry.consumed * 1000:
                return True
    return False


def _period_statuses(
    entries: list[LeaseEntry],
    now_ms: int,
    unapplied: set[tuple[tuple[str, str, int], str]],
) -> list[LimitStatus]:
    """Statuses for a rejection on a period nobody has applied yet (#743).

    The in-memory statuses, with each such quota marked exceeded: the request
    was not admitted against it. The wait is the floor, never ``0.0`` — the
    next pass applies the period, so the answer is "shortly", not "now".
    """
    statuses = _retry_statuses(entries, now_ms, None)
    names = {name for _key, name in unapplied}
    return [
        replace(
            status,
            exceeded=True,
            retry_after_seconds=max(status.retry_after_seconds, _MIN_RETRY_AFTER_S),
        )
        if status.limit_name in names
        else status
        for status in statuses
    ]


def _retry_failure_images(
    exc: Exception, keys: list[tuple[str, str, int]]
) -> dict[tuple[str, str, int], dict[str, Any]]:
    """The ``ALL_OLD`` image each failed retry write returned, by bucket key (#633).

    ``build_composite_retry`` asks for ``ReturnValuesOnConditionCheckFailure``,
    so a single-item ``UpdateItem`` carries the item under ``Item`` on the
    error response and a transaction under ``CancellationReasons[i].Item``.
    Missing either way (a backend that returns none) yields ``{}``, and the
    statuses fall back to the in-memory state.
    """
    response = getattr(exc, "response", None) or {}
    reasons = response.get("CancellationReasons")
    if reasons is None:
        item = response.get("Item")
        return {keys[0]: item} if item and len(keys) == 1 else {}
    return {
        keys[i]: reason["Item"]
        for i, reason in enumerate(reasons)
        if i < len(keys) and reason.get("Item")
    }


def _build_retry_failure_statuses(
    entries: list[LeaseEntry],
    now_ms: int,
    images: dict[tuple[str, str, int], dict[str, Any]] | None = None,
) -> list[LimitStatus]:
    """Build LimitStatus list for a retry failure (rate limit exceeded).

    Only declared entries are reported (Issue #455): undeclared entries are
    write-only carriers that never gate admission.

    ``now_ms`` is the commit's single clock reading, not a fresh one (#222
    §3.5): a scheduled limit's effective refill rate depends on when you ask,
    so a second reading could quote a different window than the rejection it
    describes.

    ``images`` holds the item each failed retry write saw (#633). The in-memory
    state is exactly what just proved stale — the lock was lost because another
    writer moved the item — so where an image is available each status is
    built from the item's real balance and ``rf`` instead: ``exceeded`` is the
    condition the retry actually failed (``tk < consumed``) and
    ``retry_after_seconds`` the wait for that balance to cover the request.
    From the in-memory state the deficit was always 0, so every such rejection
    quoted ``0.0`` — a hot retry loop driven by the 429 itself.
    """
    if images:
        from_items = _retry_statuses(entries, now_ms, images)
        # The write failed, so some image must be short. One that is not means
        # the images cannot be matched to what failed: the rejection stands,
        # reported the way it was before the images existed.
        if any(status.exceeded for status in from_items):
            return from_items
    return _retry_statuses(entries, now_ms, None)


def _meta_checks(
    repo: "RepositoryProtocol",
    groups: list[tuple[tuple[str, str, int], list[LeaseEntry]]],
    entries: list[LeaseEntry],
    now_ms: int,
) -> list[dict[str, Any]]:
    """One ``ConditionCheck`` per distinct owner whose bucket these groups create (ADR-150).

    Asserts the META each create's pass read: the parent generation and
    incarnation it stamps, or no META at all when the read found none. A
    group whose pass read no META (an entry built elsewhere) carries none.
    One per owner: two actions on one item are not allowed in a transaction.

    Raises:
        OwnerStampLostError: Two creates of one owner read different META
            (a multi-resource commit plans each resource with its own read),
            so one of them is stale and no single check can pin both.
    """
    read: dict[str, tuple[bool, int | None, str | None]] = {}
    for (entity_id, _resource, _shard), group_entries in groups:
        if not group_entries[0]._is_new or not any(e._owner_read for e in group_entries):
            continue
        owner = next((e for e in group_entries if e._stamp_owner), None)
        seen = (
            (True, owner._parent_generation, owner._parent_incarnation)
            if owner is not None
            else (False, None, None)
        )
        if read.setdefault(entity_id, seen) != seen:
            raise _owner_stamp_lost(entries, now_ms)
    return [
        repo.build_owner_check(entity_id, exists=exists, pgen=pgen, pinc=pinc)
        for entity_id, (exists, pgen, pinc) in read.items()
    ]


def _shard_guards(
    repo: "RepositoryProtocol",
    groups: list[tuple[tuple[str, str, int], list[LeaseEntry]]],
    now_ms: int,
    items: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[tuple[str, str], tuple[int, int]]]:
    """The shard-0 guards of the shards these groups create (ADR-157).

    One per (entity, resource), pinned for the highest shard created. A guard
    whose shard 0 is already written by an ``Update`` in ``items`` (the donor
    of an ADR-145 move) is merged into that write's condition and reported in
    the second result as ``(shard, generation)`` for the failure check.
    A repository without ``build_shard_guard`` guards nothing.
    """
    build = getattr(repo, "build_shard_guard", None)
    if build is None:
        return [], {}
    highest: dict[tuple[str, str], int] = {}
    for (entity_id, resource, shard_id), group_entries in groups:
        if shard_id > 0 and group_entries[0]._is_new:
            pair = (entity_id, resource)
            highest[pair] = max(highest.get(pair, 0), shard_id)
    guards: list[dict[str, Any]] = []
    merged: dict[tuple[str, str], tuple[int, int]] = {}
    for (entity_id, resource), shard_id in highest.items():
        guard = build(entity_id, resource, shard_id, now_ms)
        check = guard["ConditionCheck"]
        twin = next(
            (
                item["Update"]
                for item in items
                if "Update" in item and item["Update"]["Key"] == check["Key"]
            ),
            None,
        )
        if twin is None:
            guards.append(guard)
            continue
        twin["ConditionExpression"] = (
            f"({twin['ConditionExpression']}) AND ({check['ConditionExpression']})"
        )
        twin.setdefault("ExpressionAttributeNames", {}).update(check["ExpressionAttributeNames"])
        twin.setdefault("ExpressionAttributeValues", {}).update(check["ExpressionAttributeValues"])
        merged[(entity_id, resource)] = (
            shard_id,
            int(check["ExpressionAttributeValues"][":sgg"]["N"]),
        )
    return guards, merged


def _guarded_pairs(guards: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """The ``(entity_id, resource)`` each guard check protects, read off its key."""
    pairs = []
    for guard in guards:
        # `{ns}/BUCKET#{entity}#{resource}#0`
        _ns, entity_id, resource, _shard = parse_bucket_pk(
            guard["ConditionCheck"]["Key"]["PK"]["S"]
        )
        pairs.append((entity_id, resource))
    return pairs


async def _merged_guard_lost(repo: Any, merged: dict[tuple[str, str], tuple[int, int]]) -> bool:
    """Whether shard 0 no longer satisfies a guard merged into a donor write.

    Refreshes the cache from shard 0 and compares: a count at or below the
    created shard, or a generation other than the one the create knew.
    """
    lost = False
    for (entity_id, resource), (shard_id, known) in merged.items():
        count = await repo.refresh_bucket_generation(entity_id, resource)
        generation = known_generation(repo, entity_id, resource) or 0
        lost = lost or count <= shard_id or generation != known
    return lost


def _split_as(state: BucketState, generation: int | None, count: int) -> bool:
    """Whether every raise that split a debit made at ``count`` shards also split this one.

    ``generation`` and ``count`` are those of a fill-instant return, ``state``
    that of another debit on the same item (#857). Shard counts compare only
    within one bucket generation (ADR-157): there, a debit made at or below
    the return's count was split by the same raises. A debit of a newer
    generation was made after a collapse of the bucket, which the return
    follows to the one shard it left, so only a debit made on that one shard
    was split by every raise since. An unknown generation reads as 0, as an
    item that stores none does.
    """
    own, theirs = generation or 0, state.stored_generation or 0
    if theirs == own:
        return state.shard_count <= count
    return theirs > own and state.shard_count == 1


def _refund_order(consumes: list["Lease"]) -> list["Lease"]:
    """``consume()`` calls in the order a rollback refunds them (#857).

    The one whose debits landed at the newest bucket generation and highest
    shard count first, and the one that finished last on a tie: the order two
    overlapping calls finished in is not the order their debits landed in.
    Compared on the entities every call wrote a bucket of, in one fixed order,
    by the generation and count of the item each call wrote there. A bucket
    only some of the calls wrote (a cascade that began or ended in between)
    says nothing about the others, so it is left out.
    """
    landed = [
        {
            e.entity_id: (e.state.stored_generation or 0, e.state.shard_count)
            for e in lease.entries
            if e.limit.name != WCU_LIMIT_NAME
        }
        for lease in consumes
    ]
    shared = sorted(set.intersection(*map(set, landed))) if landed else []
    newest_first = reversed(range(len(consumes)))
    order = sorted(
        newest_first,
        key=lambda i: [landed[i][entity] for entity in shared],
        reverse=True,
    )
    return [consumes[i] for i in order]


def _group_generation(group: list[LeaseEntry]) -> int | None:
    """The bucket generation one item's entries were read at; None when none was read."""
    return next(
        (e.state.stored_generation for e in group if e.state.stored_generation is not None),
        None,
    )


def _adopt_winner(
    exc: Exception,
    keys: list[tuple[str, str, int]],
    key: tuple[str, str, int],
    group: list[LeaseEntry],
    create: dict[str, Any],
) -> CreditImage | None:
    """Give a create that lost its race the item that won (#858, #862).

    The create's ``Put`` asks for the item on a failed condition. The retry
    that debits that item, and every refund after it, is pinned on the
    generation it carries. No image (a backend that returns none) adopts
    nothing.

    Returns that item as a refund's image, or ``None`` when it is not the item
    ``create`` planned. The lease's ceilings were computed from the planned
    item, so the winner stands in for it only when it agrees on everything a
    ceiling is computed from: the shard count, the schedule strings, and each
    planned limit's capacity and grant count. Pins from any other item would
    hold while the ceiling is wrong (#721); the image then stays unknown, and
    a quota's refund is dropped, since its period cannot be told.
    """
    image = _retry_failure_images(exc, keys).get(key)
    if image is None:
        return None
    for entry in group:
        entry.state.stored_generation = stored_generation(image)
    planned = credit_image_from_item(create.get("Put", {}).get("Item"))
    won = credit_image_from_item(image)
    if (
        planned is None
        or won is None
        or (won.shard_count, won.item_sched) != (planned.shard_count, planned.item_sched)
        or any(
            _ceiling_inputs(won.limit(name)) != _ceiling_inputs(mine)
            for name, mine in planned.limits
        )
    ):
        return None
    return won


def _ceiling_inputs(limit: CreditLimitImage | None) -> tuple[Any, ...] | None:
    """What a limit's stored attributes contribute to its ceiling (#721)."""
    return None if limit is None else (limit.capacity_milli, limit.grant_count, limit.sched_raw)


def _tracks_generations(repo: "RepositoryProtocol") -> bool:
    """Whether ``repo`` keeps bucket generations at all; a custom backend may not."""
    return isinstance(getattr(repo, "_bucket_generations", None), dict)


def known_generation(repo: "RepositoryProtocol", entity_id: str, resource: str) -> int | None:
    """The bucket generation ``repo`` knows for one bucket (ADR-157); None when it knows none.

    The one place the lease reads the repository's generation cache: every
    check and pin below asks here, so they cannot key it differently.
    """
    if not _tracks_generations(repo):
        return None
    backend: Any = repo
    known: dict[tuple[str, str, str], int] = backend._bucket_generations
    return known.get((getattr(backend, "_namespace_id", ""), entity_id, resource))


async def _check_fenced_siblings(
    repo: "RepositoryProtocol",
    written: Iterable[LeaseEntry],
    entries: list[LeaseEntry],
    now_ms: int,
) -> None:
    """Send a commit that read a shard a collapse closed back to planning (ADR-157, #859).

    A collapse closes every shard N>0 with a fence that never lapses and then
    deletes it, so no commit can ever land there. Shard 0 is read again: once
    it no longer counts the shard, or carries another generation than this
    process knew, the collapse has flipped and the caller re-plans, on shard 0
    (a lost shard guard). Until then the fence reads as any live marker does:
    contention, raised by the caller. Nothing is written in either case.
    """
    if not _tracks_generations(repo):
        return
    checking: Any = repo
    fenced = {
        (entry.entity_id, entry.resource): entry._shard_id
        for entry in written
        if entry._shard_id and entry.state.raise_until_ms == COLLAPSE_FENCE
    }
    moved = False
    for (entity_id, resource), shard_id in fenced.items():
        cached = known_generation(repo, entity_id, resource)
        count = await checking.refresh_bucket_generation(entity_id, resource)
        moved = moved or count <= shard_id or known_generation(repo, entity_id, resource) != cached
    if moved:
        raise _shard_guard_lost(entries, now_ms)


async def _check_sibling_generations(
    repo: "RepositoryProtocol",
    groups: list[tuple[tuple[str, str, int], list[LeaseEntry]]],
    entries: list[LeaseEntry],
    now_ms: int,
) -> None:
    """Settle every bucket's generation against shard 0 before a commit (#858).

    Only shard 0 says which generation a bucket is in. A sibling (shard N>0)
    read before this process asked shard 0 at all costs one strongly
    consistent read of it, and one read at another generation than the one
    this process knows costs one more. When that read shows shard 0 no longer
    counts the shard, or carries another generation than this process knew, it
    is a lost shard guard: the caller re-plans. So is a quota plan made on
    another generation than the one known now (another task learned a newer
    one since), or than the one shard 0 itself was read at: the siblings it
    read were kept or left out by it. A sibling that disagrees with a shard 0
    that did not move is contention. Every bucket of the commit is settled
    before either is raised, so one re-plan serves all of them (an entity
    re-created elsewhere changes every resource at once). Nothing is written
    in either case. A repository without ``_bucket_generations`` checks
    nothing.

    Each read here is an await, during which another task can learn a newer
    generation for a bucket this loop has already compared (#881: a commit
    of several buckets). So every plan is compared once more after the last
    read, with no await before the caller builds its items: a create and its
    shard-0 guard are then built from the generation the plan was made on,
    or not at all.
    """
    if not _tracks_generations(repo):
        return
    checking: Any = repo
    moved = stale = False
    planned: list[tuple[str, str, int]] = []
    for (entity_id, resource, shard_id), group in groups:
        planned_on = next(
            (e._plan_generation for e in group if e._plan_generation is not None), None
        )
        if planned_on is not None:
            planned.append((entity_id, resource, planned_on))
            if known_generation(repo, entity_id, resource) != planned_on:
                moved = True
                continue
        generation = _group_generation(group)
        if generation is None:
            continue
        if not shard_id:
            if planned_on is not None and generation != planned_on:
                await checking.refresh_bucket_generation(entity_id, resource)
                moved = True
            continue
        if known_generation(repo, entity_id, resource) is None:
            await checking.learn_bucket_generation(entity_id, resource)
        cached = known_generation(repo, entity_id, resource)
        if cached == generation:
            continue
        count = await checking.refresh_bucket_generation(entity_id, resource)
        if count <= shard_id or known_generation(repo, entity_id, resource) != cached:
            moved = True
        else:
            stale = True
    if any(
        known_generation(repo, entity_id, resource) != planned_on
        for entity_id, resource, planned_on in planned
    ):
        moved = True
    if moved:
        raise _shard_guard_lost(entries, now_ms)
    if stale:
        raise _contention_rejection(entries, now_ms)


async def settle_rejected_siblings(
    repo: "RepositoryProtocol", entries: list[LeaseEntry], rejected: set[str], now_ms: int
) -> set[str]:
    """Settle a rejected pass's short siblings against shard 0 before it answers (#863).

    A rejection is quoted from the balance the pass read, and a rejected pass
    never reaches the commit, where :func:`_check_sibling_generations` runs.
    On a shard N>0 of another generation than shard 0's that balance is
    another bucket's: the same check runs here, with the same two answers, a
    lost shard guard (the caller plans again) or the contended 429. Reads
    only for a sibling that disagrees with the generation known, or when none
    is known.

    Only the buckets of the entities in ``rejected`` (those with an exceeded
    status) are asked: a shard that did not reject the request changes
    nothing about the answer. And one bucket that is short on a shard of its
    own generation settles it: a real "no" outranks a shard that is not this
    bucket's (#724), so a child out of its own allowance is not told to retry
    in 0.1 s for as long as its parent has a stray shard. A shard the check
    refused only because this process knew an earlier generation of its
    bucket is the bucket's own once shard 0 has answered, and short for real.

    Returns:
        The entities whose rejection was read off a shard that is not their
        bucket's, when another entity's rejection stands: the caller leaves
        their statuses out of the 429, or the wait it quotes could be a
        balance's that is not the request's to wait for.
    """
    groups: dict[tuple[str, str, int], list[LeaseEntry]] = {}
    for entry in entries:
        if entry.entity_id in rejected:
            groups.setdefault((entry.entity_id, entry.resource, entry._shard_id), []).append(entry)
    lost: RateLimitExceeded | None = None
    stray: set[str] = set()
    real: set[str] = set()
    for group in groups.items():
        try:
            await _check_sibling_generations(repo, [group], entries, now_ms)
        except RateLimitExceeded as exc:
            if _is_bucket_shard(repo, *group):
                # Only what this process knew was behind: shard 0, just
                # asked, counts the shard, so the balance read is the bucket's.
                real.add(group[0][0])
                continue
            stray.add(group[0][0])
            # A lost shard guard (plan again) outranks contention, as in the check.
            if lost is None or isinstance(exc, ShardGuardLostError):
                lost = exc
        else:
            real.add(group[0][0])
    if lost is not None and not real:
        raise lost
    return stray - real


def _is_bucket_shard(
    repo: "RepositoryProtocol", key: tuple[str, str, int], group: list[LeaseEntry]
) -> bool:
    """Whether a shard the check refused is one of the bucket this process now knows.

    Asked after :func:`_check_sibling_generations` read shard 0: the shard
    carries the generation now cached, sits below the count now cached, and
    no quota plan on it was made on another generation.
    """
    entity_id, resource, shard_id = key
    known = known_generation(repo, entity_id, resource)
    if known is None or _group_generation(group) != known:
        return False
    if any(e._plan_generation not in (None, known) for e in group):
        return False
    backend: Any = repo
    return shard_id < int(backend._cached_shard_count(entity_id, resource))


def read_off_another_generation(repo: "RepositoryProtocol", entry: LeaseEntry) -> bool:
    """Whether ``entry`` was read off a shard N>0 that is not shard 0's bucket's (#863).

    Its generation is not the one this process knows for the bucket, which
    only shard 0 teaches. Nothing is read: a pass that will not commit asks
    here before it writes anything to the item.
    """
    if not entry._shard_id or not _tracks_generations(repo):
        return False
    known = known_generation(repo, entry.entity_id, entry.resource)
    return entry.state.stored_generation != known


def _pin_admission_generations(
    repo: "RepositoryProtocol",
    groups: list[tuple[tuple[str, str, int], list[LeaseEntry]]],
    items: list[dict[str, Any]],
    entries: list[LeaseEntry],
    now_ms: int,
) -> None:
    """Pin every ``Update`` of an admission on the bucket generation it was planned at (#858).

    The generation is the one the pass read off the item, or the one a lost
    create adopted from the item that won. A create (``Put``) is left to its
    own guards. A sibling (shard N>0) whose generation is not the one this
    process knows for the bucket is contention: :func:`_check_sibling_generations`
    settled the ones the pass read, so this is a create that lost its race to
    an item of another generation, and nothing was written. Reads nothing: a
    ``Put`` and its shard-0 guard are built from one view of the cache.
    A repository without ``_bucket_generations`` pins nothing.
    """
    if not _tracks_generations(repo):
        return
    for ((entity_id, resource, shard_id), group), item in zip(groups, items, strict=True):
        if "Update" not in item:
            continue
        update = item["Update"]
        names = update.setdefault("ExpressionAttributeNames", {})
        if "#sg" in names:
            continue  # a retry re-sends an item it pinned already
        generation = _group_generation(group)
        if generation is None:
            if not shard_id:
                continue  # a lost create of shard 0 with no image: nothing to compare
            generation = known_generation(repo, entity_id, resource) or 0
        elif shard_id and known_generation(repo, entity_id, resource) != generation:
            raise _contention_rejection(entries, now_ms)
        values = update.setdefault("ExpressionAttributeValues", {})
        pin = generation_pin(generation, names, values)
        update["ConditionExpression"] = f"({update['ConditionExpression']}) AND {pin}"


def _generation_moved(
    exc: Exception,
    groups: list[tuple[tuple[str, str, int], list[LeaseEntry]]],
    items: list[dict[str, Any]],
) -> bool:
    """Whether a failed item's image shows another bucket generation than its pin (#858)."""
    images = _retry_failure_images(exc, [key for key, _group in groups])
    for (key, _group), item in zip(groups, items, strict=True):
        image = images.get(key)
        if image is None or not isinstance(item, dict):
            continue
        pinned = item.get("Update", {}).get("ExpressionAttributeValues", {}).get(":sg")
        if pinned is None:
            continue
        if stored_generation(image) != int(pinned["N"]):
            return True
    return False


def _shard_guard_lost(entries: list[LeaseEntry], now_ms: int) -> "ShardGuardLostError":
    """The rejection a shard-guard cancellation raises: nothing was written (ADR-157)."""
    return ShardGuardLostError(_contention_rejection(entries, now_ms).statuses, contended=True)


def _meta_check_failed(exc: Exception | None, first: int, count: int) -> bool:
    """Whether a cancelled transaction failed one of its META checks (ADR-150).

    The checks sit at indices ``first .. first + count - 1``; the per-index
    cancellation reasons say which items failed their condition.
    """
    if exc is None or count == 0:
        return False
    codes = _get_cancellation_reason_codes(exc) or []
    return any(code == "ConditionalCheckFailed" for code in codes[first : first + count])


def _owner_moved_since_read(
    groups: dict[tuple[str, str, int], list[LeaseEntry]], exc: Exception
) -> bool:
    """Whether a failed item shows its owner moved after this pass read META (ADR-150).

    The item's stamp is of the incarnation this pass read, at a higher parent
    generation: a move landed (and its fan-out reached this bucket) after an
    eventually consistent META read. A stamp of another incarnation is
    `_claim_owner_stamps`' case, and an item with no stamp proves nothing.
    """
    images = _retry_failure_images(exc, list(groups))
    for key, group_entries in groups.items():
        owner = next((e for e in group_entries if e._stamp_owner), None)
        image = images.get(key)
        if group_entries[0]._is_new:
            continue  # a create that lost its race carried no owner pin
        if owner is None or image is None or owner._parent_generation is None:
            continue
        if image.get(BUCKET_FIELD_PINC, {}).get("S") != owner._parent_incarnation:
            continue
        stored = image.get(BUCKET_FIELD_PGEN, {}).get("N")
        if stored is not None and int(stored) > owner._parent_generation:
            return True
    return False


def _owner_stamp_lost(entries: list[LeaseEntry], now_ms: int) -> "OwnerStampLostError":
    """The rejection a META-check cancellation raises: nothing was written (ADR-150)."""
    return OwnerStampLostError(_contention_rejection(entries, now_ms).statuses, contended=True)


def _contention_rejection(
    entries: list[LeaseEntry], now_ms: int, consume: dict[str, int] | None = None
) -> RateLimitExceeded:
    """A short 429 for a commit that kept conflicting (#724).

    One status per declared entry, from the in-memory state, none marked
    exceeded: the request was not short of capacity, it lost to concurrent
    transactions on the same items. Nothing was debited.

    ``requested`` is what the caller asked for (``consume``), not what the
    entry was admitted for: a slot granted 0 after its moves were lost
    admits nothing (``consumed == 0``) and must still report the request.
    Without ``consume`` the admitted amount stands in, which on the commit
    path is the same number.
    """
    statuses = [
        LimitStatus(
            entity_id=entry.entity_id,
            resource=entry.resource,
            limit_name=entry.limit.name,
            limit=entry.limit.per_shard(
                entry.state.report_shard_count, now_ms, entry.state.report_top_up_milli
            ),
            # Nothing was written, so the balance is the one before this
            # pass's in-memory debit: `_admit_limit` took `consumed` whole
            # tokens off `tokens_milli` when it admitted the entry.
            available=(entry.state.tokens_milli + entry.consumed * 1000) // 1000,
            requested=(consume or {}).get(entry.limit.name, entry.consumed),
            exceeded=False,
            retry_after_seconds=_CONTENTION_RETRY_AFTER_S,
            resets_at_ms=window_end_in_force(entry.limit, entry.state, now_ms),
        )
        for entry in [e for e in entries if e._declared] or entries
    ]
    return RateLimitExceeded(statuses, contended=True)


def _retry_statuses(
    entries: list[LeaseEntry],
    now_ms: int,
    images: dict[tuple[str, str, int], dict[str, Any]] | None,
) -> list[LimitStatus]:
    """One status per declared entry: from its image where there is one, else
    from the in-memory state (see :func:`_build_retry_failure_statuses`).

    A limit an image exists for but does not carry is never exceeded (#775).
    """
    statuses: list[LimitStatus] = []
    for entry in entries:
        if not entry._declared:
            continue
        item = (images or {}).get((entry.entity_id, entry.resource, entry._shard_id))
        raw_tk = (
            item.get(bucket_attr(entry.limit.name, BUCKET_FIELD_TK), {}).get("N") if item else None
        )
        if item is not None and raw_tk is not None:
            real = replace(
                entry.state,
                tokens_milli=int(raw_tk),
                last_refill_ms=int(item.get(BUCKET_FIELD_RF, {}).get("N", now_ms)),
            )
            result = try_consume(real, entry.consumed, now_ms)
            # A soft limit is never a reason to reject (ADR-151 decision 1):
            # waived exactly as `_genuinely_short` waives it, when trusted or
            # when the image's stamp is live.
            soft_until = decode_stamp(item.get(bucket_attr(entry.limit.name, BUCKET_FIELD_SOFT)))
            waived = bool(_soft_trusted([entry])) or (
                soft_until is not None and soft_until > now_ms
            )
            exceeded = not waived and entry.consumed > 0 and int(raw_tk) < entry.consumed * 1000
            statuses.append(
                LimitStatus(
                    entity_id=entry.entity_id,
                    resource=entry.resource,
                    limit_name=entry.limit.name,
                    limit=entry.limit.per_shard(
                        real.report_shard_count, now_ms, real.report_top_up_milli
                    ),
                    available=result.available,
                    requested=entry.consumed,
                    exceeded=exceeded,
                    retry_after_seconds=(
                        max(result.retry_after_seconds, _MIN_RETRY_AFTER_S)
                        if exceeded
                        else result.retry_after_seconds
                    ),
                    resets_at_ms=window_end_in_force(entry.limit, real, now_ms),
                )
            )
            continue
        if item is not None:
            # The failed item does not carry this limit (#775): one the retry
            # could not seed (#633: a quota, window or schedule), a create
            # that lost its race to a winner lacking it (stale config, an
            # aggregator clone of a pre-seed image), or one removed since the
            # read. Its absence is no
            # shortfall — the retry re-plans for it unless another limit is
            # genuinely short (`_genuinely_short`), and that limit is the
            # rejection. Nothing was spent from it, so it holds the balance
            # this pass planned before its in-memory debit, and it carries no
            # wait of its own. From memory it was marked exceeded, which
            # listed a soft limit in `violations` (ADR-151 decision 1) and
            # quoted a hard quota holding its whole allowance as short.
            statuses.append(
                LimitStatus(
                    entity_id=entry.entity_id,
                    resource=entry.resource,
                    limit_name=entry.limit.name,
                    limit=entry.limit.per_shard(
                        entry.state.report_shard_count, now_ms, entry.state.report_top_up_milli
                    ),
                    available=(entry.state.tokens_milli + entry.consumed * 1000) // 1000,
                    requested=entry.consumed,
                    exceeded=False,
                    retry_after_seconds=0.0,
                    resets_at_ms=window_end_in_force(entry.limit, entry.state, now_ms),
                )
            )
            continue
        deficit_milli = max(0, entry.consumed * 1000 - entry.state.tokens_milli)
        # A sharded bucket refills at its share (GHSA-76rv); the undivided
        # rate would under-report the wait by shard_count. The walk takes the
        # undivided base and does both narrowings — schedule, then shard —
        # itself (#222 §7), and returns the next reset edge outright when one
        # lands before the deficit clears. A duration window answers with the
        # wait to its end instead (ADR-139), the same helper `try_consume`
        # uses, so the fast and slow paths cannot answer it differently.
        #
        # Both schedules and the window come off the **state**, not off
        # `entry.limit`. In production they are the same values —
        # `_do_acquire` attaches the resolved config's schedules and window
        # length to each state before admission, and `BucketState.from_limit`
        # stamps them onto a new one — but the state is the single source
        # `try_consume` also reads.
        retry_after = retry_after_for_deficit(entry.state, deficit_milli, now_ms)
        # Waived as from an image, but the stamp is the one this pass read.
        soft_until = entry.state.soft_until_ms
        waived = bool(_soft_trusted([entry])) or (soft_until is not None and soft_until > now_ms)
        exceeded = not waived and entry.consumed > 0
        if exceeded:
            retry_after = max(retry_after, _MIN_RETRY_AFTER_S)
        statuses.append(
            LimitStatus(
                entity_id=entry.entity_id,
                resource=entry.resource,
                limit_name=entry.limit.name,
                limit=entry.limit.per_shard(
                    entry.state.report_shard_count, now_ms, entry.state.report_top_up_milli
                ),
                available=entry.state.tokens_milli // 1000,
                requested=entry.consumed,
                exceeded=exceeded,
                retry_after_seconds=retry_after,
                resets_at_ms=window_end_in_force(entry.limit, entry.state, now_ms),
            )
        )
    return statuses
