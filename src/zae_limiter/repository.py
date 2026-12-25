"""DynamoDB repository for rate limiter data."""

import asyncio
import functools
import logging
import random
import re
import secrets
import sys
import time
import warnings
from binascii import crc32
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from types import TracebackType
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from aiobotocore.session import AioSession, get_session
from botocore.exceptions import ChecksumError, ClientError
from ulid import ULID

from . import (
    bucket_ops,
    fill_instant,
    fill_sync,
    schedule,
    schema,
    shard_lower,
    shard_raise,
    shard_return,
    write_errors,
)
from .bucket import (
    balance_milli_at,
    convert_to_fill_instant,
    express_at,
    express_created,
    fill_params,
    settle,
    would_refill_satisfy,
)
from .config_cache import CacheStats, ConfigCache, ConfigSource
from .exceptions import (
    EntityExistsError,
    FanoutIncomplete,
    NamespaceStateError,
    RateLimiterUnavailable,
    ResourceDisabled,
    ValidationError,
)
from .fill_images import FillImageCache
from .models import (
    AuditAction,
    AuditEvent,
    BackendCapabilities,
    BucketOperationResult,
    BucketState,
    ConfigAccess,
    CreditCeiling,
    CreditPin,
    Entity,
    Limit,
    OnUnavailableAction,
    QuotaDonorDebit,
    QuotaGrant,
    QuotaPeriodPin,
    QuotaSibling,
    ShardCollapseResult,
    StackOptions,
    UsageSnapshot,
    UsageSummary,
    effective_cascade,
    hoisted_schedule_timezone,
    plan_quota_grant,
    quota_grant_is_current,
    validate_identifier,
    validate_resource,
)
from .naming import normalize_stack_name
from .rejection_cache import (
    DEFAULT_REJECTION_CACHE_SIZE,
    DEFAULT_REJECTION_CACHE_TTL,
    RejectionCache,
    clears_rejection_cache,
    vu_only_trims,
)
from .repository_protocol import (
    PRESERVE_CASCADE as _PRESERVE_CASCADE,
)
from .repository_protocol import (
    PRESERVE_DISABLED as _PRESERVE_DISABLED,
)
from .repository_protocol import (
    FillInstantWrite,
    QuotaPlanLostError,
    SpeculativeFailureReason,
    SpeculativeResult,
)

if TYPE_CHECKING:
    from .repository_builder import RepositoryBuilder

logger = logging.getLogger(__name__)

#: Sentinel meaning "keep whatever `disabled` value is already stored" (ADR-125).
#: Distinct from None, which explicitly means "inherit from the level above".
# _PRESERVE_DISABLED is imported from repository_protocol so the contract and
# this implementation compare against the same object (ADR-108/ADR-125).

# A partial BatchGetItem must be retried rather than treated as "these items
# do not exist" (issue #444). Three retries with exponential backoff from 50ms
# covers a transient throttle without stalling the slow path; beyond that the
# caller is told the answer is unknown rather than given a short list it
# cannot tell apart from a complete one.
# One write to a bucket item, in the reserved `wcu` limit's millitokens: what
# every fast-path write debits and counts, and what a slow-path write counts in
# `b_wcu_tc` (#848).
WCU_WRITE_MILLI = 1000
_BATCH_GET_MAX_RETRIES = 3

# How many times `_require_reset_after_readers` re-reads the version record when
# a concurrent writer changes `client_min_version` under its conditional ratchet
# (#638). Each retry re-checks the gate too, so a lost race is never a stale pass.
_CLIENT_MIN_RATCHET_ATTEMPTS = 3
_BATCH_GET_RETRY_BASE_DELAY = 0.05

# BatchWriteItem's twin of the above (#742): throttled or partly applied
# deletes come back in `UnprocessedItems`, not as an error, and boto3 does not
# resend them. Five retries with full jitter from 50ms (up to 50, 100, 200,
# 400, 800ms) ride out a throttle on an admin path; past that the caller is
# told the delete is incomplete rather than left to believe it finished.
_BATCH_WRITE_MAX_RETRIES = 5
_BATCH_WRITE_RETRY_BASE_DELAY = 0.05
_BATCH_WRITE_MAX_ITEMS = 25

# A reset or top-up (ADR-149) re-reads and re-plans when another writer moved a
# shard's `rf` or `shard_count` between its read and its write: three retries,
# full jitter, then it fails. Before each retry its operation record says
# whether the failed write in fact landed. The codes are a lost condition, a
# cancelled transaction (any shard's condition, the record's, or a conflict
# with an in-flight transaction), a conflict reported on its own, and a
# transaction still in progress under the same ClientRequestToken — the SDK's
# retry of a write whose first attempt has not finished, which may yet land
# (AWS recommends retrying it; the record makes a re-plan just as safe) — and a
# token reused with a different payload, which says nothing about whether
# this call landed and is resolved by the record like the rest.
_OPERATION_MAX_ATTEMPTS = 4
_OPERATION_RETRY_BASE_DELAY = 0.05
_OPERATION_RETRY_CODES = frozenset(
    {
        "ConditionalCheckFailedException",
        "TransactionCanceledException",
        "TransactionConflictException",
        "TransactionInProgressException",
        "IdempotentParameterMismatchException",
    }
)
# Cancellation reasons no retry can clear: a re-plan builds the same invalid
# write, so retrying only hid the real error behind "kept changing" (Stack C
# review, F5). Listed rather than the retryable ones, so a reason AWS adds
# later keeps being retried as before.
# https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_TransactWriteItems.html#API_TransactWriteItems_Errors
_OPERATION_PERMANENT_REASONS = frozenset({"ValidationError", "ItemCollectionSizeLimitExceeded"})


def _operation_retryable(error: ClientError) -> bool:
    """Whether a reset or top-up should re-read and retry after ``error``."""
    code = error.response.get("Error", {}).get("Code")
    if code not in _OPERATION_RETRY_CODES:
        return False
    reasons = error.response.get("CancellationReasons") or []
    return not any(reason.get("Code") in _OPERATION_PERMANENT_REASONS for reason in reasons)


_IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9._:-]{1,64}")


def _validate_idempotency_key(key: str | None) -> None:
    """A caller's operation id (ADR-149): 1-64 of ``[A-Za-z0-9._:-]``.

    It becomes a sort key (``#OP#{key}``), so ``#`` and anything unprintable
    are refused, and the length is bounded.
    """
    if key is not None and (not isinstance(key, str) or not _IDEMPOTENCY_KEY.fullmatch(key)):
        raise ValidationError(
            "idempotency_key",
            str(key),
            "must be 1-64 characters of letters, digits, '.', '_', ':' or '-'",
        )


def _validate_principal(principal: str | None) -> None:
    """The check ``_log_audit_event`` applies, run before any write (ADR-149).

    A reset or top-up's audit event rides in its transaction, so an invalid
    principal is refused before any read rather than after the plan.
    """
    if principal is not None and not principal.startswith("arn:"):
        validate_identifier(principal, "principal")


# A single-item write that touches an item an in-flight TransactWriteItems is
# writing fails with `TransactionConflictException` (#724). That is contention
# on one item, not an outage: retry with full jitter a few times (cap 25ms,
# doubling: 25, 50, 100ms), then let the caller take its contention route.
_ITEM_CONFLICT_MAX_RETRIES = 3
_ITEM_CONFLICT_BASE_DELAY_S = 0.025


def _is_item_transaction_conflict(exc: Exception) -> bool:
    """True when a single-item write lost to an in-flight transaction (#724).

    botocore surfaces it as a ``ClientError`` coded
    ``TransactionConflictException`` on ``UpdateItem`` / ``PutItem`` /
    ``DeleteItem``. A ``TransactWriteItems`` call reports the same collision
    differently — ``TransactionCanceledException`` with a
    ``TransactionConflict`` cancellation reason — and is handled by
    ``lease._is_transaction_conflict``.
    """
    if not isinstance(exc, ClientError):
        return False
    return bool(exc.response.get("Error", {}).get("Code") == "TransactionConflictException")


#: The DynamoDB error code for a call IAM refused (#751).
_ACCESS_DENIED = "AccessDeniedException"


class _Aside(NamedTuple):
    """One of the caller's errors, as it stood when the caller called in (#891)."""

    #: The error itself, held so nothing else can take its ``id()`` meanwhile.
    error: BaseException
    #: Its ``__context__`` then.
    context: BaseException | None
    #: True for the error the caller was handling, False for one behind it.
    handled: bool
    #: Its traceback then. A raise since has put entries in front of it.
    traceback: TracebackType | None


#: What a caller was handling, and every error behind it, by ``id()``.
_Handled = dict[int, _Aside]


class _SetAside:
    """The errors one call into the limiter set aside, until that call ends (#891).

    Holds the errors themselves, so nothing else can take their ``id()`` while
    the call runs, and drops them when it ends: a context copied meanwhile (a
    connection opened during the call keeps one for as long as it lives, a
    task started in it runs on) keeps this object, never the caller's error,
    its traceback and every local of its frames.
    """

    __slots__ = ("errors",)

    def __init__(self, errors: _Handled) -> None:
        self.errors: _Handled | None = errors


# What the caller was handling when it called into the limiter (#891), set for
# as long as the call decides what its own errors were. ``None``, or one whose
# call has ended, outside any such call. Python hangs whatever is being
# handled on every error raised meanwhile, as its ``__context__``, so without
# this an ``acquire()`` called from an ``except`` block read the caller's
# error as its own.
_OUTSIDE: ContextVar[_SetAside | None] = ContextVar("zae_outside_errors", default=None)


def _set_aside() -> _Handled | None:
    """What the call in progress set aside, or ``None`` when no call is."""
    current = _OUTSIDE.get()
    return None if current is None else current.errors


def _handled_outside(error: BaseException | None, outside: _Handled) -> bool:
    """True when ``error`` is the one a caller was handling as it called in."""
    aside = None if error is None else outside.get(id(error))
    return aside is not None and aside.handled


def _tracebacks(traceback: TracebackType | None) -> Iterator[TracebackType]:
    """Each entry of a traceback, outermost frame first."""
    while traceback is not None:
        yield traceback
        traceback = traceback.tb_next


def _raised_through(aside: _Aside) -> set[int]:
    """The frames one of the caller's errors was last raised through since the call began.

    By ``id()``. Every frame an error is raised in, passes or is caught in
    puts an entry in front of its traceback, so these are the frames of the
    entries that were not there then. None means nothing raised it since.
    Only the last raise is sure to be there: a failed task starts its
    error's traceback again for each waiter it hands the error to.
    """
    known = {id(entry) for entry in _tracebacks(aside.traceback)}
    frames: set[int] = set()
    for entry in _tracebacks(aside.error.__traceback__):
        if id(entry) in known:
            break
        frames.add(id(entry.tb_frame))
    return frames


def _hung_by_python(link: BaseException, context: BaseException | None, outside: _Handled) -> bool:
    """True when ``context`` is on ``link`` only because the caller was handling it.

    Python hangs whatever is being handled on every error raised meanwhile.
    Inside a request that handles nothing, that is an error of the caller's:
    the one it was handling as it called in or, in a task the request
    started, the one being handled behind the event loop. For the request to
    have been handling it instead, it must have been raised again since the
    request began.

    Raised again is not always the request's doing: another waiter of the
    same failed task raises the error too, through its own frames and none
    of ``link``'s. So the error the caller was handling as it called in, the
    one such a waiter shares with it, is the request's only when it was
    raised through a frame ``link`` came out of too: the frame that caught
    it. Any other of the caller's errors raised again is read as the
    request's, whatever the frames: a helper called from the handler raises
    in frames of its own, and a failed task starts the traceback again for
    each waiter, so asking for a shared frame there dropped real denials.
    """
    aside = None if context is None else outside.get(id(context))
    if aside is None:
        return False
    since = _raised_through(aside)
    if not since:
        return True
    if not aside.handled or link.__traceback__ is None:
        # Raised again, and nothing says it was not the request's doing.
        return False
    return not any(id(entry.tb_frame) in since for entry in _tracebacks(link.__traceback__))


def _own_context(link: BaseException, outside: _Handled) -> BaseException | None:
    """The error ``link`` was raised while handling, when the request was handling it.

    Not one Python hung on it only because the caller was handling it
    (`_hung_by_python`). Python puts that in place of a context the error
    already had, too: an error of the caller's that the request raised again
    is read with the context it came in with.
    """
    context = link.__context__
    if not _hung_by_python(link, context, outside):
        return context
    aside = outside.get(id(link))
    if aside is None or _handled_outside(aside.context, outside):
        return None
    return aside.context


def _links(error: BaseException, outside: _Handled) -> Iterator[BaseException]:
    """``error`` and every error behind it, each once.

    Walks ``__cause__`` and ``__context__`` both: an error raised ``from``
    another while a third was being handled keeps that third in
    ``__context__`` only. What an error was raised ``from`` is read before
    its context, and each link once, so a cycle ends.

    Of ``outside``, only a ``__context__`` Python hung there because the
    caller was handling it is not followed (`_own_context`). Every other link
    is the request's own: a ``__cause__``, since only a ``raise ... from``
    sets one, and a context that is an error of the caller's the request
    raised again and was handling. So a backend that raises the denial it
    kept, or the error it built around that denial, is refused again, even
    when the caller is handling the first refusal, which holds them both.
    """
    seen: set[int] = set()
    pending: list[BaseException] = [error]
    while pending:
        link = pending.pop()
        if id(link) in seen:
            continue
        seen.add(id(link))
        yield link
        # Popped from the end: the cause goes on last.
        context = _own_context(link, outside)
        if context is not None:
            pending.append(context)
        if link.__cause__ is not None:
            pending.append(link.__cause__)


def _handled_errors() -> _Handled:
    """The error being handled right now and every error behind it, as they stand."""
    handled = sys.exc_info()[1]
    if handled is None:
        return {}
    return {
        id(link): _Aside(link, link.__context__, link is handled, link.__traceback__)
        for link in _links(handled, {})
    }


@contextmanager
def _callers_errors_set_aside(outside: _Handled | None = None) -> Iterator[None]:
    """Keep the caller's own errors out of what this block's errors are read as (#891).

    Inside the block `_error_chain` does not follow an error raised in it to
    the one Python hung on it: what the caller of ``acquire()`` was handling
    when it called (`_handled_errors`, read before the limiter's first
    ``try``). An error raised in the block still has it as its
    ``__context__``; it is simply not this call's, unless the block raises
    that very error, raises ``from`` it, or raised it again and was handling
    it (`_links`).

    With no argument, for an entry point that can also be called on its own
    (``raise_shards``): what is being handled right now, unless a call further
    out has already set its own aside, which then stands. A thread of a pool
    starts with nothing set and nothing being handled, which is right: no
    error raised there can pick up the caller's.

    Never left set across a ``yield``: a generator's caller would run with it.
    Ended with the block in every copy of its context too (`_SetAside`).
    """
    current = _set_aside()
    if outside is None:
        if current is not None:
            yield
            return
        outside = _handled_errors()
    # An error a call further out was handling stays the one it was handling.
    kept = {key: aside for key, aside in (current or {}).items() if aside.handled}
    aside = _SetAside({**(current or {}), **outside, **kept})
    token = _OUTSIDE.set(aside)
    try:
        yield
    finally:
        _OUTSIDE.reset(token)
        aside.errors = None


def _error_chain(error: BaseException) -> Iterator[BaseException]:
    """``error`` and every error behind it that is this call's own, each once.

    `_links`, past the error the caller was handling when it called in
    (`_callers_errors_set_aside`, #891). ``error`` itself is always read.
    """
    return _links(error, _set_aside() or {})


def _access_denied_in(exc: BaseException) -> ClientError | None:
    """The ``AccessDeniedException`` anywhere in ``exc``'s cause chain, if any (#751).

    The denial may arrive wrapped: a ``RateLimiterUnavailable`` raised from
    it, or an error raised while handling it. DynamoDB reports a denied
    single-item write and a denied item inside ``TransactWriteItems`` the same
    way, as this code, never as ``TransactionCanceledException``. One the
    caller was handling when it called in is not this call's, unless the call
    raised it again (`_links`, #891).
    """
    for link in _error_chain(exc):
        if (
            isinstance(link, ClientError)
            and link.response.get("Error", {}).get("Code") == _ACCESS_DENIED
        ):
            return link
    return None


def _overflow_in(error: BaseException) -> fill_instant.FillInstantOverflowError | None:
    """The fill-instant overflow anywhere in ``error``'s cause chain, if any (#824).

    Not one the caller was handling when it called in, unless the call raised
    it again (`_links`, #891).
    """
    for link in _error_chain(error):
        if isinstance(link, fill_instant.FillInstantOverflowError):
            return link
    return None


def _refusal_in(error: BaseException) -> Exception | None:
    """The error in ``error``'s chain that ``acquire()`` refuses under every mode, if any.

    An IAM denial (#751) or a fill-instant overflow (#824): neither heals, so
    neither is ever a lost race, a throttle or an outage, whatever error it
    sits behind (#887, #891).

    A caller that finds one raises it, not the error holding it: raised again
    while another error is handled, an error that holds the refusal only as
    its context has that context replaced, and the refusal is lost.
    """
    return _access_denied_in(error) or _overflow_in(error)


def _first_refused(errors: Sequence[Exception]) -> Exception:
    """Of the errors several writes of one request raised, the one to raise.

    A refusal first (`_refusal_in`), and the refusal itself rather than the
    error holding it: ``acquire()`` finds it only in the chain of the one
    error it catches. Raised behind another write's lost reply, a denial
    reached ``on_unavailable=ALLOW`` as an outage and was admitted (#870).
    """
    for error in errors:
        refused = _refusal_in(error)
        if refused is not None:
            return refused
    return errors[0]


# What a failed write was (a lost race, a throttle, something else) is decided
# in `write_errors`, shared with the aggregator's raise (#866).
_cancellation_reasons = write_errors.cancellation_reasons
_is_lost_race = write_errors.is_lost_race
_is_throttled = write_errors.is_throttled
_was_resent = write_errors.was_resent


def _marker_failure_rank(error: Exception) -> int:
    """Which failed marker write stands for all of a raise's: the lowest rank.

    An IAM denial or an overflow first, since ``acquire()`` refuses both
    under every mode (`_refusal_in`): the error itself, or one anywhere behind
    another error, a reply of another code included (#887, #891). Then a write
    that got no reply, then an error reply that is not a throttle. A throttle
    stands only when every failed marker write was one.
    """
    if _refusal_in(error) is not None:
        return 0
    if not isinstance(error, ClientError):
        return 1
    return 3 if _is_throttled(error) else 2


# A single-item bucket write is never sent twice when its outcome is unknown
# (#731). The context key marks such a request for the retry hook below; the
# error codes leave the outcome unknown whatever HTTP status carries them.
_BUCKET_WRITE_MARK = "zae_bucket_write"
_UNKNOWN_OUTCOME_CODES = frozenset(
    {"RequestTimeout", "RequestTimeoutException", "PriorRequestNotComplete"}
)
_CRC32_HEADER = "x-amz-crc32"

# Holds a one-use pass while a stamp is being sent: the one kind of bucket
# write the SDK may send again (see `_resendable`).
_RESENDABLE: ContextVar[list[bool] | None] = ContextVar("zae_resendable_write", default=None)


@contextmanager
def _resendable() -> Iterator[None]:
    """Leave the next bucket write built inside the block to the SDK's retries (#731).

    For a **stamp** only: a write that SETs or REMOVEs values under a
    condition a second send either passes with the same result or fails as a
    no-op (a shard count, a disable or soft stamp, a raise marker, a limit's
    parameters). Sent again after it landed, it leaves the item as the first
    send did, unless another change to the same values landed in between,
    which two concurrent changes could already do. Its callers were written
    against the SDK's retries: without them one transient 5xx left a sibling
    shard on its old count for good. A caller that reads the second send's
    failed condition must tell its own first send from another writer's
    (:func:`_was_resent`). Never for a write that moves a balance or a
    counter, or creates an item.

    The pass covers one request: the first built inside the block uses it up,
    so a write started while the stamp is in flight is guarded like any other.
    """
    token = _RESENDABLE.set([True])
    try:
        yield
    finally:
        _RESENDABLE.reset(token)


def _sent_twice(error: ClientError) -> bool:
    """Whether the SDK sent the write more than once, read behind a wrapper's error too.

    A client wrapper's own ``ClientError`` carries none of the reply's
    metadata, and reads as the answer to a write sent once. The denial behind
    it still says how often the write was sent (#888).
    """
    behind = _refusal_in(error)
    return _was_resent(error) or (isinstance(behind, ClientError) and _was_resent(behind))


def _outcome_unknown(error: Exception) -> bool:
    """Whether a write that failed with ``error`` may have landed all the same (#888).

    No reply at all (anything but DynamoDB's own answer), an answer that
    leaves it open (a 5xx, a 408, a request timeout), or any answer to a
    request the SDK sent more than once: an earlier send can have landed
    whatever a later one was told. A refusal of a request sent once (a failed
    condition, a throttle, a conflict, a denial) wrote nothing.
    """
    if not isinstance(error, ClientError):
        return True
    status = int(error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0))
    code = error.response.get("Error", {}).get("Code")
    return _sent_twice(error) or status >= 500 or status == 408 or code in _UNKNOWN_OUTCOME_CODES


def _mark_bucket_write(params: dict[str, Any], context: dict[str, Any], **_: Any) -> None:
    """Mark an ``UpdateItem`` / ``PutItem`` of a bucket item for the retry hook (#731).

    A ``before-parameter-build`` handler, run in the caller's own context, so
    it sees :func:`_resendable`. The request context it writes to is the one
    botocore hands every later event of the same call.
    """
    stamp = _RESENDABLE.get()
    if stamp:
        stamp.clear()
        return
    key = params.get("Key") or params.get("Item") or {}
    pk = key.get("PK", {}).get("S", "")
    if pk.partition("/")[2].startswith(schema.BUCKET_PREFIX):
        context[_BUCKET_WRITE_MARK] = True


async def _stop_ambiguous_resend(
    request_dict: dict[str, Any],
    response: Any,
    caught_exception: Exception | None,
    operation: Any,
    attempts: int = 1,
    *,
    error_for: Callable[[str], type[ClientError]],
    **_: Any,
) -> None:
    """Stop the SDK re-sending a bucket write whose outcome is unknown (#731).

    A ``needs-retry`` handler. Debits, refunds and adjustments are ``ADD``s,
    so one that landed and is sent again is applied twice: a refund twice
    over-admits. When no reply arrived, the reply is a 408 or a 5xx, or its
    body fails the ``x-amz-crc32`` check (the SDK re-sends on that too, though
    a 200 says the write landed), the write may have landed, and the error
    the SDK would raise after its last attempt is raised now instead. Every
    missing reply counts: aiobotocore reports a connection reset mid-request
    as ``EndpointConnectionError``, so even that one does not prove nothing
    was sent.

    It raises, and does not return ``False``, because botocore honours a
    ``False`` from this event only in recent releases; older ones within this
    package's supported range read it as "retry after 0 seconds", which would
    re-send at once and, on a persistent 5xx, forever. An exception leaves
    the retry loop on every release, whatever other handlers decide.

    A reply that settles the outcome (a throttle, a failed condition, a
    transaction conflict) is left to the SDK's own policy, as is every other
    request: a transaction is re-sent under its ``ClientRequestToken``, which
    DynamoDB answers without applying it twice.
    """
    if not request_dict.get("context", {}).get(_BUCKET_WRITE_MARK):
        return
    if caught_exception is not None:
        raise caught_exception
    if response is None:
        return
    http_response, parsed = response
    code = parsed.get("Error", {}).get("Code")
    status = http_response.status_code
    if status >= 500 or status == 408 or code in _UNKNOWN_OUTCOME_CODES:
        parsed.setdefault("ResponseMetadata", {})["RetryAttempts"] = attempts - 1
        raise error_for(code)(parsed, operation.name)
    expected = http_response.headers.get(_CRC32_HEADER)
    if expected is not None:
        actual = crc32(await http_response.content) & 0xFFFFFFFF
        if actual != int(expected):
            raise ChecksumError(
                checksum_type="crc32", expected_checksum=expected, actual_checksum=str(actual)
            )


def _guard_bucket_writes(client: Any) -> None:
    """Register the two handlers above on a DynamoDB client (#731)."""
    events = client.meta.events
    stop = functools.partial(_stop_ambiguous_resend, error_for=client.exceptions.from_code)
    for operation in ("UpdateItem", "PutItem"):
        events.register(f"before-parameter-build.dynamodb.{operation}", _mark_bucket_write)
        events.register_first(f"needs-retry.dynamodb.{operation}", stop)


def _conflict_backoff_s(attempt: int) -> float:
    """Full-jitter delay before retry ``attempt`` (0-based) of a conflicted write."""
    return random.uniform(0, _ITEM_CONFLICT_BASE_DELAY_S * (2**attempt))


# Token codes for the fields a seed writes (#633). A seeded limit's aliases are
# `#s{code}{j}` / `:s{code}{j}`, `j` its position among the seeds — positional,
# never the limit name (#634), alphanumeric only, and disjoint from every other
# family on the same expression (`#bt{i}`, `#ws{i}`, `#rsa{i}`, `#wl{i}`, the
# fixed `#rf` / `#ttl` / `#vu`).
# The write budget of the acquire in flight (ADR-154, #819): set by
# `speculative_consume`, read by every speculative write it makes.
_WRITE_BUDGET: ContextVar["fill_instant.WriteBudget | None"] = ContextVar(
    "zae_limiter_write_budget", default=None
)

# The fast-path debits known to have landed in a `speculative_consume` call
# that ended without a result (#870): the caller's list, set through
# `landed_debits`. Read where the call starts, so the writes it fans out to
# other tasks or threads share the one list.
_LANDED_DEBITS: ContextVar["list[tuple[str, SpeculativeResult]] | None"] = ContextVar(
    "zae_limiter_landed_debits", default=None
)


@contextmanager
def landed_debits() -> Iterator[list[tuple[str, SpeculativeResult]]]:
    """Collect the debits a ``speculative_consume`` call lands but cannot report (#870).

    The parallel cascade write is two requests. When one raises, the call
    raises too and its result is lost, while the other's debit is written.
    Each write of the pair whose reply came back as a success is appended to
    the yielded list, as ``(entity_id, result)``, so the caller can refund it.
    A write that raised is never listed: its own outcome is unknown (#731).
    Also listed: the write that admitted a request cancelled while its soft
    limits were being debited (#869), with those limits in
    ``soft_debits_lost``. That write landed; the soft debit was the one in
    flight.

    The list means something only when the call raised; when it returned, its
    result reports every write.
    """
    landed: list[tuple[str, SpeculativeResult]] = []
    token = _LANDED_DEBITS.set(landed)
    try:
        yield landed
    finally:
        _LANDED_DEBITS.reset(token)


def _list_landed_debit(entity_id: str, result: "SpeculativeResult") -> None:
    """List a landed write its call cannot report, when a caller collects them."""
    landed = _LANDED_DEBITS.get()
    if landed is not None:
        landed.append((entity_id, result))


# How many writes a soft limit's debit after admission may take before it is
# given up (ADR-154): it never rejects, so losing it loses only the reporting
# (and, under an override that declares the limit hard, that one debit: #871).
_SOFT_DEBIT_ATTEMPTS = 4

# How many writes one shard's parameter sync may take when a fill instant on it
# keeps moving between its read and its write (ADR-155).
_SYNC_ATTEMPTS = 8

# How many writes a debit that must not be dropped (a positive adjustment,
# ADR-155) may take before it is raised as an outage (#682).
_DEBIT_ATTEMPTS = 16

# How many times a fill-instant return that lost its pins is re-sent from the
# failure's image (ADR-155) before it is dropped: another writer re-expressed or
# reparameterised the item since the debit. A return can only lower a debt or
# refill a balance up to capacity, so a re-send never over-admits.
_RETURN_ATTEMPTS = 4

# A return whose shard was split since its debit (#857) is spread over that
# shard and the shards split from it, in one transaction: how many times it is
# planned again after losing to another writer (a second raise, another refund
# taking the same room, a transaction on one of the shards), and the most
# shards one plan reads and writes, a transaction's item limit. The second
# cannot bind while `MAX_SHARD_COUNT` is 32: it is there for a runaway count an
# older aggregator wrote.
_SPLIT_RETURN_ATTEMPTS = 8
_SPLIT_RETURN_SHARDS = 100

# How many times a quota shard is planned (ADR-145) before the acquire is told
# the bucket is busy: a plan is made again when the bucket's generation moved
# while its shards were read strongly consistently, or while its count raise
# was written (#880). One change converges on the second plan; a bucket
# replaced during every plan must not be chased without end.
_QUOTA_PLAN_ATTEMPTS = 3

# A collapse (ADR-157): how many times its close and walk, or a drain
# transaction's action on shard 0, may lose a condition and be planned again
# from a fresh read; how many rounds the walk reads the shards for one it has
# not closed, and how many passes the drain makes (a shard a pass could not
# delete is read again by key on the next); and how many shards one drain
# transaction deletes: one at a time is too slow for 2048 slots, and every one
# of them is a condition that can cancel the whole transaction.
_COLLAPSE_ATTEMPTS = 3
_COLLAPSE_PASSES = 3
_DRAIN_CHUNK = 16

# How many times a collapse plans its flip of a closed shard 0 from a fresh
# read: it is pinned on shard 0's balances, which leases still open move.
_FLIP_ATTEMPTS = 8

_SEED_TOKEN = {
    schema.BUCKET_FIELD_TK: "t",
    schema.BUCKET_FIELD_TC: "c",
    schema.BUCKET_FIELD_CP: "p",
    schema.BUCKET_FIELD_RA: "a",
    schema.BUCKET_FIELD_RP: "r",
    schema.BUCKET_FIELD_SCHED: "h",
    schema.BUCKET_FIELD_RSCHED: "x",
    schema.BUCKET_FIELD_RSA: "y",
    schema.BUCKET_FIELD_WS: "w",
    schema.BUCKET_FIELD_WA: "g",
    schema.BUCKET_FIELD_GC: "k",
    schema.BUCKET_FIELD_SOFT: "o",
    schema.BUCKET_FIELD_TU: "u",
    schema.BUCKET_FIELD_FI: "z",
}

# How far `set_parent` walks up the new parent's chain looking for the entity
# being moved (ADR-150, decision D4). Cascade debits one hop only (#686), so a
# cycle cannot loop an acquire; the walk is a guard against operator error, and
# a chain deeper than this is refused rather than walked further.
_MAX_ANCESTOR_HOPS = 32


def _owner_pin(pinc: str, pgen: str, inc_value: str, gen_value: str) -> str:
    """The owner-stamp pin (ADR-150): never lower a stamp of the same incarnation.

    A stored stamp of another incarnation (or none) always loses; within one
    incarnation, the higher generation wins.
    """
    return (
        f"(attribute_not_exists({pinc}) OR {pinc} <> {inc_value} "
        f"OR attribute_not_exists({pgen}) OR {pgen} <= {gen_value})"
    )


def _stamped_pgen(item: dict[str, Any]) -> int | None:
    """The parent generation a bucket item carries (ADR-150), or None if none."""
    raw = item.get(schema.BUCKET_FIELD_PGEN, {}).get("N")
    return None if raw is None else int(raw)


def _stamped_sgen(item: dict[str, Any]) -> int:
    """The bucket generation an item carries (ADR-157); 0, the oldest, if none."""
    raw = item.get(schema.BUCKET_FIELD_SGEN, {}).get("N")
    return 0 if raw is None else int(raw)


def _returns_generation(returns: dict[str, tuple[int, BucketState]]) -> int | None:
    """The bucket generation the states of a fill-instant return were read at.

    One item, so one generation: the first one a state carries. None when no
    state was read off an item, and the return pins none.
    """
    return next(
        (
            state.stored_generation
            for _milli, state in returns.values()
            if state.stored_generation is not None
        ),
        None,
    )


def _follows_collapse(image: dict[str, Any], shard_id: int, generation: int) -> bool:
    """Whether ``image`` is the bucket of ``generation`` after a collapse (ADR-157).

    A collapse flips shard 0 to one shard under a newer generation and records
    the one it replaced; the flip re-expresses shard 0's balance, so a debit
    made before it is still there to return. Any other generation at the key
    is another bucket.
    """
    raw = image.get(schema.BUCKET_FIELD_COLLAPSED_FROM, {}).get("N")
    return (
        shard_id == 0
        and raw is not None
        and int(raw) == generation
        and _stamped_sgen(image) > generation
    )


class _FillRoom(NamedTuple):
    """How far a fill instant can move back before its shard is full (#857)."""

    params: fill_instant.ShardParams
    """The parameters in force, which set the units of the other two."""
    stamp: int
    """The clock as the fill instant is scaled: at or below it, the shard is full."""
    room: int
    """The fill instant's distance above ``stamp``; zero when the shard is full."""


def _fill_room(item: dict[str, Any], state: BucketState, now_ms: int) -> _FillRoom:
    """The room of ``state``'s fill instant on ``item``.

    Read at ``now_ms``, or at the item's ``xi`` for a clock behind it, as every
    reader of a fill instant does.
    """
    at = max(now_ms, int(item[schema.BUCKET_FIELD_XI]["N"]))
    params = fill_params(state, at)
    stamp = fill_instant.stamp(at, params)
    return _FillRoom(params, stamp, max(0, cast(int, state.fill_instant) - stamp))


def _crossed_a_boundary(item: dict[str, Any], states: Iterable[BucketState], now_ms: int) -> bool:
    """Whether a schedule boundary of any of ``states`` lies between ``item``'s ``xi`` and now."""
    xi = int(item[schema.BUCKET_FIELD_XI]["N"])
    return any(
        state.sched
        and (crossed := schedule.next_boundary(state.sched, now_ms=xi)) is not None
        and crossed <= now_ms
        for state in states
    )


def _stamped_pinc(item: dict[str, Any]) -> str | None:
    """The entity incarnation a bucket item carries (ADR-150), or None if none."""
    raw = item.get(schema.BUCKET_FIELD_PINC, {}).get("S")
    return raw if isinstance(raw, str) else None


def _pin_string(alias: str, token: str, raw: str | None, values: dict[str, Any]) -> str:
    """A condition term holding a string attribute at ``raw``, or absent (#721)."""
    if raw is None:
        return f"attribute_not_exists({alias})"
    values[token] = {"S": raw}
    return f"{alias} = {token}"


def _credit_limit_terms(
    i: int,
    name: str,
    delta: int,
    ceiling: CreditCeiling,
    names: dict[str, str],
    values: dict[str, Any],
) -> list[str]:
    """The condition terms of one self-trimming credit (#721).

    The balance after the credit stays at or below the ceiling (debt may take
    any credit that satisfies it), and the ceiling is still the one computed:
    the stored base capacity (a limit change), the grant count (a re-grant),
    the schedule overrides (a window's capacity or scale changed under the
    same cron) and a quota's top-up (ADR-149) hold. With
    ``lease.credit_ceiling`` the one place a credited limit's ceiling and pins
    are decided: a new input to the ceiling adds its term here. Tokens are
    positional (#634).
    """
    tk_alias = f"#bt{i}"
    values[f":bm{i}"] = {"N": str(ceiling.ceiling_milli + delta)}
    terms = [f"{tk_alias} <= :bm{i}"]
    names[f"#bp{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_CP)
    values[f":bp{i}"] = {"N": str(ceiling.capacity_milli)}
    terms.append(f"#bp{i} = :bp{i}")
    names[f"#bg{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_GC)
    if ceiling.grant_count is None:
        terms.append(f"attribute_not_exists(#bg{i})")
    else:
        values[f":bg{i}"] = {"N": str(ceiling.grant_count)}
        terms.append(f"#bg{i} = :bg{i}")
    if ceiling.sched_raw is not None:
        for code, field, raw in zip(
            ("s", "r"),
            (schema.BUCKET_FIELD_SCHED, schema.BUCKET_FIELD_RSCHED),
            ceiling.sched_raw,
            strict=True,
        ):
            alias = f"#bx{code}{i}"
            names[alias] = schema.bucket_attr(name, field)
            terms.append(_pin_string(alias, f":bx{code}{i}", raw, values))
        if ceiling.quota:
            # ADR-149: an operator reset REMOVEs the top-up and can leave every
            # other pin as it was (its `vu = 0` is re-stamped by the next pass).
            names[f"#bu{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_TU)
            if ceiling.topped_up_milli is None:
                terms.append(f"attribute_not_exists(#bu{i})")
            else:
                values[f":bu{i}"] = {"N": str(ceiling.topped_up_milli)}
                terms.append(f"#bu{i} = :bu{i}")
    return terms


def _credit_period_terms(
    i: int,
    name: str,
    period: QuotaPeriodPin,
    names: dict[str, str],
    values: dict[str, Any],
) -> list[str]:
    """The terms that keep a quota credit in its debit's period (#721).

    Calendar: the item's ``rf`` is still before the first reset edge after the
    one the lease saw (a reset pass stamps ``rf`` at or past it), and the
    reset schedule that edge came from is still the item's (``rsched``,
    ``sched_tz``, ``b_{name}_rsched``), and no operator reset has landed since
    (``b_{name}_rn``, ADR-149). Session: the window start and applied marker
    are still the ones the lease saw. Tokens are positional (#634).
    """
    terms: list[str] = []
    if period.reset_edge_ms is not None:
        names["#bqrf"] = schema.BUCKET_FIELD_RF
        values[f":bq{i}"] = {"N": str(period.reset_edge_ms)}
        terms.append(f"#bqrf < :bq{i}")
    if period.reset_sched_raw is not None:
        item_rsched, item_tz, own_rsched = period.reset_sched_raw
        for alias, token, field, raw in (
            ("#bqis", ":bqis", schema.BUCKET_FIELD_RSCHED, item_rsched),
            ("#bqiz", ":bqiz", schema.BUCKET_FIELD_SCHED_TZ, item_tz),
        ):
            if alias not in names:  # item-level: once per write, however many quotas
                names[alias] = field
                terms.append(_pin_string(alias, token, raw, values))
        names[f"#bqo{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_RSCHED)
        terms.append(_pin_string(f"#bqo{i}", f":bqo{i}", own_rsched, values))
        # An operator reset (ADR-149) crosses no edge; it moves this count.
        names[f"#bqn{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_RN)
        if period.reset_number is None:
            terms.append(f"attribute_not_exists(#bqn{i})")
        else:
            values[f":bqn{i}"] = {"N": str(period.reset_number)}
            terms.append(f"#bqn{i} = :bqn{i}")
    if period.window is not None:
        for code, field, number in zip(
            ("w", "a"),
            (schema.BUCKET_FIELD_WS, schema.BUCKET_FIELD_WA),
            period.window,
            strict=True,
        ):
            alias = f"#bq{code}{i}"
            names[alias] = schema.bucket_attr(name, field)
            if number is None:
                terms.append(f"attribute_not_exists({alias})")
            else:
                values[f":bq{code}{i}"] = {"N": str(number)}
                terms.append(f"{alias} = :bq{code}{i}")
    return terms


@dataclass(frozen=True)
class _QuotaShardPlan:
    """What one view of a bucket's shards gives a quota shard (ADR-145)."""

    count: int
    grants: dict[str, QuotaGrant]
    debits: list[QuotaDonorDebit]
    # The siblings planned from, by shard: the recipient and every sibling
    # N>0 of another generation left out.
    stored: dict[int, dict[str, Any]]
    counts: dict[int, int]
    sizes: dict[int, list[tuple[str, int]]]

    @property
    def fresh(self) -> bool:
        """Whether any quota is granted a fresh share: allowance nobody moved."""
        return any(grant.donor_shard is None for grant in self.grants.values())


class Repository:
    """Async DynamoDB repository for rate limiter data.

    Handles all DynamoDB operations including entities, buckets,
    limit configs, and transactions.

    Use :meth:`open` to open a repository (recommended), or :meth:`builder`
    for custom infrastructure options (permission boundaries, IAM config).

    .. deprecated::
        Direct construction via ``Repository(...)`` is deprecated and will be
        removed in v1.0.0. Use ``Repository.open(...)`` or
        ``Repository.builder().build()`` instead.

    Args:
        name: Resource identifier (e.g., "my-app"). Used as the
            CloudFormation stack_name and DynamoDB table_name.
        region: AWS region (e.g., "us-east-1").
        endpoint_url: Custom endpoint URL (e.g., LocalStack).
        stack_options: Configuration for CloudFormation infrastructure.
            Pass StackOptions to enable declarative infrastructure management.
        config_cache_ttl: TTL in seconds for config cache (default: 60, 0 to disable).
            Controls caching of resolved limit configs in resolve_limits().
        rejection_cache_ttl: Seconds a cached bucket state may be used to reject a
            request without a DynamoDB call (default: 1.0, 0 to disable). ADR-147.
        rejection_cache_size: Maximum cached bucket states (default: 10,000).
        stamp_ttl: Seconds a ``bypass`` or soft stamp this repository writes
            stands after the config read that justified it (default: 60, at
            least 10). ADR-151 decision 8: a stamp a fan-out missed keeps its
            old meaning for at most this long, and every bypassed or soft
            bucket renews its stamp through one slow pass per shard per
            ``stamp_ttl``.

    Example::

        # Most users (auto-provisions if needed)
        repo = await Repository.open("my-app")

        # Custom infrastructure options
        repo = await Repository.builder().namespace("my-app").build()
    """

    def __init__(
        self,
        name: str,
        region: str | None = None,
        endpoint_url: str | None = None,
        stack_options: StackOptions | None = None,
        config_cache_ttl: int = 60,
        *,
        rejection_cache_ttl: float = DEFAULT_REJECTION_CACHE_TTL,
        rejection_cache_size: int = DEFAULT_REJECTION_CACHE_SIZE,
        stamp_ttl: float = schema.DEFAULT_STAMP_TTL_SECONDS,
        _skip_deprecation_warning: bool = False,
    ) -> None:
        if not _skip_deprecation_warning:
            warnings.warn(
                "Directly calling Repository(...) is deprecated. "
                "Use Repository.open(...) for most use cases "
                "or Repository.builder().build() for custom infrastructure options. "
                "This will be removed in v1.0.0.",
                DeprecationWarning,
                stacklevel=2,
            )
        # Validate and normalize name
        self.stack_name = normalize_stack_name(name)
        # Table name is always identical to stack name
        self.table_name = self.stack_name
        self.region = region
        self.endpoint_url = endpoint_url
        self._namespace_id = schema.DEFAULT_NAMESPACE
        self._namespace_name = "default"
        self._bucket_ttl_refill_multiplier = 7
        self._stack_options = stack_options
        self._session: AioSession | None = None
        self._client: Any = None
        self._caller_identity_arn: str | None = None
        self._caller_identity_fetched = False
        self._audit_retention_days_cache: int | None = None

        # Builder-initialized flag: set True by RepositoryBuilder.build()
        self._builder_initialized = False
        # Auto-update Lambda on version mismatch (set by builder)
        self._auto_update = True
        # Scoped repo flag: prevents close() from closing shared client
        self._is_scoped = False
        # #638: the version record's lambda_version as last read (open(),
        # connect(), builder() and the reset_after gate all read it), and
        # whether it has been read at all. The acquire() override gate trusts
        # it without a read of its own.
        self._lambda_version_read = False
        self._lambda_version: str | None = None
        # ADR-149: the 0.17.0 gate passed (and ratcheted) once for this
        # repository; a quota top-up above the plan then skips the read.
        self._top_up_readers_proven = False
        # #638: the version this Repository deployed the stack's Lambda code
        # at, if it did. Only that may be stamped as a new record's
        # lambda_version — a stamp the reset_after gate trusts.
        self._deployed_lambda_version: str | None = None

        # DynamoDB supports all extended features
        self._capabilities = BackendCapabilities(
            supports_audit_logging=True,
            supports_usage_snapshots=True,
            supports_infrastructure_management=True,
            supports_change_streams=True,
            supports_batch_operations=True,
        )

        # Config cache for resolve_limits() (ADR-122)
        self._config_cache = ConfigCache(
            ttl_seconds=config_cache_ttl, namespace_id=self._namespace_id
        )
        self._config_cache_ttl = config_cache_ttl

        # Entity metadata cache for parallel cascade writes (issue #318)
        # (entity_id, resource) pairs already warned about MAX_SHARD_COUNT
        self._shard_cap_warned: set[tuple[str, str]] = set()
        # Value: (cascade, parent_id, {resource: shard_count})
        # cascade/parent_id are immutable; shard_count updated on doubling
        self._entity_cache: dict[tuple[str, str], tuple[bool, str | None, dict[str, int]]] = {}
        # The cascade policy per (namespace, entity, resource), learned from the
        # bucket item's own stamp (ADR-146): the warm path decides with it. The
        # entity-wide flag above is only the guess for a resource not yet seen —
        # META's value at first, then the last stamp the entity showed, so it
        # can be another resource's policy; the item overrules a wrong guess.
        # Consulted only while the entity has an entry, so dropping that entry
        # still means "start cold".
        self._cascade_cache: dict[tuple[str, str, str], bool] = {}
        # (namespace, entity, resource) pairs whose bucket items carried the
        # `bypass` stamp the last time a write returned one (#311, ADR-151).
        # Positive entries only: bypassed pairs are few. The item a write
        # returns always overrules it.
        self._bypass_cache: set[tuple[str, str, str]] = set()
        # T, the longest a `bypass` or soft stamp this writer sets may stand
        # after the config read that justified it (ADR-151 decision 8).
        self._stamp_ttl_seconds: float = schema.validate_stamp_ttl(stamp_ttl)
        # The newest owner stamp seen per (namespace, entity): (incarnation,
        # parent generation), ADR-150. During a move's fan-out the entity's
        # shards carry different stamps, and adopting each one as it is drawn
        # would flip `_entity_cache` between the old and the new parent (and
        # refund and re-debit on every flip). A stamp of the same incarnation
        # and a lower generation is older than what the cache holds, so it
        # neither moves the cached owner nor teaches `_cascade_cache`. Kept
        # apart so `_entity_cache` keeps its shape. Shared with every scope.
        self._owner_stamp_cache: dict[tuple[str, str], tuple[str | None, int]] = {}
        # Newest bucket generation seen per (namespace, entity, resource), ADR-157.
        self._bucket_generations: dict[tuple[str, str, str], int] = {}
        # The last bucket state seen per (namespace, entity, resource, shard),
        # used only to reject a request that cannot fit without a DynamoDB
        # call (ADR-147, #695). Shared with every namespace() scope.
        self._rejection_cache = RejectionCache(
            ttl_seconds=rejection_cache_ttl, max_entries=rejection_cache_size
        )
        # The last item seen per shard storing fill instants, and how often a
        # request finds each limit not full: what the fill-instant fast path
        # chooses its writes from (ADR-154, #819). Shared with every scope.
        self._fill_images = FillImageCache(max_entries=rejection_cache_size)

        # Cached on_unavailable from system config (issue #366)
        # Once loaded, used as fallback when DynamoDB is unreachable
        self._on_unavailable_cache: OnUnavailableAction | None = None

        # Namespace resolution cache: shared across scoped repos
        self._namespace_cache: dict[str, str] = {}

    @classmethod
    def builder(cls) -> "RepositoryBuilder":
        """Create a RepositoryBuilder for fluent configuration.

        For most use cases, prefer :meth:`open` instead. Use ``builder()``
        when you need custom infrastructure options (permission boundaries,
        Lambda config, IAM role naming).

        Stack defaults mirror :meth:`open`: ``ZAEL_STACK`` env var
        or ``"zae-limiter"``, namespace ``"default"``.

        Example:
            repo = await (
                Repository.builder()
                .namespace("my-app")
                .lambda_memory(512)
                .build()
            )
        """
        from .repository_builder import RepositoryBuilder

        return RepositoryBuilder()

    @classmethod
    async def open(
        cls,
        namespace: str | None = None,
        *,
        stack: str | None = None,
        region: str | None = None,
        endpoint_url: str | None = None,
        config_cache_ttl: int = 60,
        auto_update: bool = True,
        rejection_cache_ttl: float = DEFAULT_REJECTION_CACHE_TTL,
        rejection_cache_size: int = DEFAULT_REJECTION_CACHE_SIZE,
        stamp_ttl: float = schema.DEFAULT_STAMP_TTL_SECONDS,
    ) -> "Repository":
        """Open a repository, auto-provisioning infrastructure if needed.

        This is the recommended entry point for most applications.
        Namespace is the primary parameter — stack name defaults to
        ``"zae-limiter"`` and is rarely needed.

        **Auto-provision behavior:**

        - If the DynamoDB table doesn't exist, deploys a new stack with
          default options (aggregator enabled).
        - If the table exists but the namespace isn't registered, registers it.
        - The ``"default"`` namespace is always registered.
        - Version check and Lambda auto-update run on every call.

        For custom infrastructure options (permission boundaries, Lambda
        config, IAM role naming), use ``Repository.builder()`` instead.

        **Stack resolution:** ``stack`` arg → ``ZAEL_STACK`` env var
        → ``"zae-limiter"``.

        **Namespace resolution:** ``namespace`` arg → ``ZAEL_NAMESPACE``
        env var → ``"default"``.

        Args:
            namespace: Namespace to open. Defaults to ``ZAEL_NAMESPACE``
                env var or ``"default"``.
            stack: Stack name. Defaults to ``ZAEL_STACK`` env var
                or ``"zae-limiter"``.
            region: AWS region (e.g., ``"us-east-1"``).
            endpoint_url: Custom endpoint URL (e.g., LocalStack).
            config_cache_ttl: Config cache TTL in seconds (default: 60,
                0 to disable).
            auto_update: Auto-update Lambda on version mismatch
                (default: True).
            rejection_cache_ttl: Seconds a cached bucket state may be used to
                reject a request without a DynamoDB call (default: 1.0, 0 to
                disable). See ADR-147.
            rejection_cache_size: Maximum cached bucket states (default:
                10,000).
            stamp_ttl: Seconds a ``bypass`` or soft stamp this repository
                writes stands after the config read that justified it
                (default: 60, at least 10). See ADR-151 decision 8.

        Returns:
            Fully initialized Repository ready for use.

        Raises:
            IncompatibleSchemaError: If schema migration is required.
            VersionMismatchError: If auto_update is False and versions differ.

        Example::

            # Most users
            repo = await Repository.open("my-app")

            # Multi-tenant
            repo_alpha = await Repository.open("tenant-alpha")

            # Explicit stack
            repo = await Repository.open("my-app", stack="custom-stack")

            # Simplest (stack="zae-limiter", namespace="default")
            repo = await Repository.open()
        """
        from .naming import resolve_namespace_name, resolve_stack_name

        name = resolve_stack_name(stack)
        ns_name = resolve_namespace_name(namespace)

        repo = cls(
            name=name,
            region=region,
            endpoint_url=endpoint_url,
            config_cache_ttl=config_cache_ttl,
            rejection_cache_ttl=rejection_cache_ttl,
            rejection_cache_size=rejection_cache_size,
            stamp_ttl=stamp_ttl,
            _skip_deprecation_warning=True,
        )
        repo._auto_update = auto_update

        # Try resolve namespace — auto-provision if needed
        try:
            namespace_id = await repo._resolve_namespace(ns_name)
        except ClientError as e:
            if e.response["Error"]["Code"] == "ResourceNotFoundException":
                # Table doesn't exist — deploy stack with defaults
                repo._stack_options = StackOptions()
                await repo._ensure_infrastructure_internal()
                # Always register "default" namespace
                await repo._register_namespace("default")
                # Register requested namespace (no-op if "default")
                namespace_id = await repo._register_namespace(ns_name)
            else:
                raise
        else:
            if namespace_id is None:
                # Table exists but namespace not found — register it
                namespace_id = await repo._register_namespace(ns_name)

        repo._namespace_id = namespace_id
        repo._namespace_name = ns_name
        repo._reinitialize_config_cache(namespace_id)

        # Version check + Lambda auto-update (always, no endpoint_url guard)
        if auto_update:
            await repo._check_and_update_version_auto()
        else:
            await repo._check_version_strict()

        repo._builder_initialized = True
        return repo

    @classmethod
    async def connect(
        cls,
        namespace: str | None = None,
        *,
        stack: str | None = None,
        region: str | None = None,
        endpoint_url: str | None = None,
        config_cache_ttl: int = 60,
        rejection_cache_ttl: float = DEFAULT_REJECTION_CACHE_TTL,
        rejection_cache_size: int = DEFAULT_REJECTION_CACHE_SIZE,
        stamp_ttl: float = schema.DEFAULT_STAMP_TTL_SECONDS,
    ) -> "Repository":
        """Connect to existing infrastructure without provisioning anything.

        Use this when the CloudFormation stack, the DynamoDB table, and the
        namespace registry are managed outside the library — a packaged
        CloudFormation template, Terraform, or CDK. Unlike :meth:`open`,
        ``connect()`` never creates or mutates infrastructure: it issues
        reads only and raises when something it needs is absent.

        **Differences from :meth:`open`:**

        ============================  ===============  ==========================
        Situation                     ``open()``       ``connect()``
        ============================  ===============  ==========================
        Table missing                 Deploys stack    ``InfrastructureNotFound``
        Namespace unregistered        Registers it     ``NamespaceNotFoundError``
        Version record missing        Writes it        ``InfrastructureNotFound``
        Lambda version behind client  Updates Lambda   ``VersionMismatchError``
        ============================  ===============  ==========================

        **Stack resolution:** ``stack`` arg → ``ZAEL_STACK`` env var
        → ``"zae-limiter"``.

        **Namespace resolution:** ``namespace`` arg → ``ZAEL_NAMESPACE``
        env var → ``"default"``.

        Args:
            namespace: Namespace to connect to. Defaults to
                ``ZAEL_NAMESPACE`` env var or ``"default"``.
            stack: Stack name. Defaults to ``ZAEL_STACK`` env var
                or ``"zae-limiter"``.
            region: AWS region (e.g., ``"us-east-1"``).
            endpoint_url: Custom endpoint URL (e.g., LocalStack).
            config_cache_ttl: Config cache TTL in seconds (default: 60,
                0 to disable).
            rejection_cache_ttl: Seconds a cached bucket state may be used to
                reject a request without a DynamoDB call (default: 1.0, 0 to
                disable). See ADR-147.
            rejection_cache_size: Maximum cached bucket states (default:
                10,000).
            stamp_ttl: Seconds a ``bypass`` or soft stamp this repository
                writes stands after the config read that justified it
                (default: 60, at least 10). See ADR-151 decision 8.

        Returns:
            Repository bound to the existing infrastructure.

        Raises:
            InfrastructureNotFoundError: If the table doesn't exist, or
                exists but was never initialized by ``zae-limiter deploy``.
            NamespaceNotFoundError: If the namespace isn't registered.
            VersionMismatchError: If the deployed Lambda version is behind
                the client version. Redeploy your stack to resolve.
            IncompatibleSchemaError: If schema migration is required.

        Example::

            # Infrastructure deployed by your own CloudFormation
            repo = await Repository.connect("my-app")
            limiter = RateLimiter(repository=repo)
        """
        from .exceptions import InfrastructureNotFoundError, NamespaceNotFoundError
        from .naming import resolve_namespace_name, resolve_stack_name

        name = resolve_stack_name(stack)
        ns_name = resolve_namespace_name(namespace)

        # stack_options stays None, so infrastructure provisioning is
        # structurally impossible for this Repository.
        repo = cls(
            name=name,
            region=region,
            endpoint_url=endpoint_url,
            config_cache_ttl=config_cache_ttl,
            rejection_cache_ttl=rejection_cache_ttl,
            rejection_cache_size=rejection_cache_size,
            stamp_ttl=stamp_ttl,
            _skip_deprecation_warning=True,
        )
        repo._auto_update = False

        try:
            namespace_id = await repo._resolve_namespace(ns_name)
        except ClientError as e:
            if e.response["Error"]["Code"] == "ResourceNotFoundException":
                raise InfrastructureNotFoundError(name) from e
            raise

        if namespace_id is None:
            raise NamespaceNotFoundError(ns_name)

        repo._namespace_id = namespace_id
        repo._namespace_name = ns_name
        repo._reinitialize_config_cache(namespace_id)

        # Strict version check — never writes, never updates the Lambda
        await repo._check_version_strict(initialize_if_missing=False)

        repo._builder_initialized = True
        return repo

    @property
    def namespace_name(self) -> str:
        """The human-readable namespace name."""
        return self._namespace_name

    @property
    def namespace_id(self) -> str:
        """The opaque namespace ID used in DynamoDB keys."""
        return self._namespace_id

    @property
    def capabilities(self) -> BackendCapabilities:
        """Declare which extended features this backend supports."""
        return self._capabilities

    async def _get_client(self) -> Any:
        """Get or create the DynamoDB client."""
        if self._client is None:
            self._session = get_session()
            client = await self._session.create_client(
                "dynamodb",
                region_name=self.region,
                endpoint_url=self.endpoint_url,
            ).__aenter__()
            # Guarded before it is published: another thread of the sync
            # twin must never be handed a client without the handlers (#731).
            _guard_bucket_writes(client)
            self._client = client
        return self._client

    async def namespace(
        self,
        name: str,
        *,
        on_unavailable: "OnUnavailableAction | None" = None,
        bucket_ttl_multiplier: int | None = None,
    ) -> "Repository":
        """Return a scoped Repository for the given namespace.

        The scoped repo shares the DynamoDB client, entity cache, and
        namespace cache with the parent, but has its own ``ConfigCache``
        and namespace identity.  Calling ``close()`` on a scoped repo
        is a no-op (it does not close the shared client).

        Args:
            name: Namespace name to resolve.
            on_unavailable: Override on_unavailable behavior for this
                namespace ("allow" or "block").  Persisted via
                ``set_system_defaults()``.
            bucket_ttl_multiplier: Override bucket TTL multiplier for
                this scoped repo.  Defaults to the parent's value.

        Returns:
            A new Repository scoped to the resolved namespace.

        Raises:
            NamespaceNotFoundError: If the namespace is not registered.
        """
        from .exceptions import NamespaceNotFoundError

        # Resolve namespace (uses cache if available)
        namespace_id = await self._resolve_namespace(name)
        if namespace_id is None:
            raise NamespaceNotFoundError(name)

        # Create scoped repo (shallow copy sharing client resources)
        scoped = Repository.__new__(Repository)
        scoped.stack_name = self.stack_name
        scoped.table_name = self.table_name
        scoped.region = self.region
        scoped.endpoint_url = self.endpoint_url
        scoped._namespace_id = namespace_id
        scoped._namespace_name = name
        scoped._bucket_ttl_refill_multiplier = (
            bucket_ttl_multiplier
            if bucket_ttl_multiplier is not None
            else self._bucket_ttl_refill_multiplier
        )
        scoped._stack_options = None  # scoped repos don't manage infrastructure
        scoped._session = self._session
        scoped._client = self._client
        scoped._caller_identity_arn = self._caller_identity_arn
        scoped._caller_identity_fetched = self._caller_identity_fetched
        scoped._audit_retention_days_cache = self._audit_retention_days_cache
        scoped._builder_initialized = self._builder_initialized
        scoped._auto_update = self._auto_update
        scoped._is_scoped = True
        scoped._capabilities = self._capabilities
        scoped._config_cache_ttl = self._config_cache_ttl
        scoped._config_cache = ConfigCache(
            ttl_seconds=self._config_cache_ttl, namespace_id=namespace_id
        )
        # Share mutable caches
        scoped._entity_cache = self._entity_cache
        scoped._cascade_cache = self._cascade_cache
        scoped._bypass_cache = self._bypass_cache
        scoped._stamp_ttl_seconds = self._stamp_ttl_seconds
        scoped._owner_stamp_cache = self._owner_stamp_cache
        scoped._bucket_generations = self._bucket_generations
        scoped._rejection_cache = self._rejection_cache
        scoped._fill_images = self._fill_images
        scoped._namespace_cache = self._namespace_cache
        scoped._shard_cap_warned = self._shard_cap_warned
        # Scoped repos start with no on_unavailable cache (each namespace
        # has its own system config)
        scoped._on_unavailable_cache = None
        # The stack's Lambdas are table-wide, so the #638 reading carries over.
        scoped._lambda_version_read = self._lambda_version_read
        scoped._lambda_version = self._lambda_version
        # ADR-149's gate reads the same table-wide record, so a pass carries over.
        scoped._top_up_readers_proven = self._top_up_readers_proven
        scoped._deployed_lambda_version = None

        # Persist on_unavailable as system config if set
        if on_unavailable is not None:
            existing_limits, _ = await scoped.get_system_defaults()
            await scoped.set_system_defaults(
                limits=existing_limits,
                on_unavailable=on_unavailable,
            )

        return scoped

    async def close(self) -> None:
        """Close the DynamoDB client.

        No-op for scoped repos (created via ``namespace()``).
        """
        if self._is_scoped:
            return
        if self._client is not None:
            await self._client.__aexit__(None, None, None)
            self._client = None
            self._session = None

    async def _get_item(self, pk: str, sk: str) -> dict[str, Any] | None:
        """Get a raw DynamoDB item by primary key (testing helper).

        Args:
            pk: Partition key value (already formatted, e.g., "ENTITY#user-1")
            sk: Sort key value (already formatted, e.g., "#BUCKET#api")

        Returns:
            Deserialized item dict or None if not found.
        """
        client = await self._get_client()
        response = await client.get_item(
            TableName=self.table_name,
            Key={"PK": {"S": pk}, "SK": {"S": sk}},
        )
        item = response.get("Item")
        if not item:
            return None
        # Deserialize DynamoDB types to Python types (S and N only for buckets)
        result: dict[str, Any] = {}
        for key, value in item.items():
            if "S" in value:
                result[key] = value["S"]
            elif "N" in value:
                result[key] = int(value["N"])
        return result

    async def _get_caller_identity_arn(self) -> str | None:
        """
        Get the ARN of the AWS caller identity (lazy cached).

        Returns the full ARN of the IAM user/role making API calls.
        Returns None if the identity cannot be determined (e.g., local testing).
        """
        if self._caller_identity_fetched:
            return self._caller_identity_arn

        self._caller_identity_fetched = True
        try:
            if self._session is None:
                self._session = get_session()

            async with self._session.create_client(
                "sts",
                region_name=self.region,
                endpoint_url=self.endpoint_url,
            ) as sts_client:
                response = await sts_client.get_caller_identity()
                self._caller_identity_arn = response.get("Arn")
        except Exception:
            # Silently fail - caller identity is optional
            self._caller_identity_arn = None

        return self._caller_identity_arn

    def _new_incarnation(self) -> str:
        """A fresh incarnation token for an entity being created (ADR-150)."""
        return secrets.token_hex(8)

    def _creation_generation(self) -> int:
        """The parent generation a new entity starts at (ADR-150): now, in epoch ms.

        Not 0: a bucket can outlive its entity (a delete that missed it in
        GSI3, an acquire in flight across the delete) and keep the generation
        the old entity reached. A recreated entity starting at 0 would sit
        below it, and the slow path's owner stamp, pinned on ``pgen <= :read``,
        would fail on that bucket forever, leaving the old parent on it. A
        creation instant is above every generation the old entity reached,
        since a move adds 1 and no entity is moved once per millisecond.
        """
        return self._now_ms()

    def _now_ms(self) -> int:
        """Current time in epoch milliseconds — the token-bucket clock (#430).

        Declared on ``RepositoryProtocol`` so the limiter and the lease read
        the clock through here too. Patching this one method controls refill
        math, ``rf`` stamps and bucket TTLs across a whole ``acquire()``
        without sleeping and without touching the global ``time`` module
        (which moto and botocore also read).

        It does **not** control the config cache, whose TTL is in seconds
        against ``time.time()``. See ``RepositoryProtocol._now_ms`` for what
        that means for a test that jumps the clock, and for how many readings
        each ``acquire()`` path takes.
        """
        return int(time.time() * 1000)

    def _stamp_deadline(self, now_ms: int) -> int:
        """The deadline a ``bypass`` or soft stamp written now carries (ADR-151 decision 8).

        ``now_ms`` must be no later than the uncached config read that
        justifies the stamp: the deadline is at most this writer's T after it.
        """
        return schema.stamp_deadline(now_ms, self._stamp_ttl_seconds)

    # -------------------------------------------------------------------------
    # Table operations
    # -------------------------------------------------------------------------

    async def create_table(self) -> None:
        """Create the DynamoDB table if it doesn't exist."""
        client = await self._get_client()
        definition = schema.get_table_definition(self.table_name)

        try:
            await client.create_table(**definition)
            # Wait for table to be active
            waiter = client.get_waiter("table_exists")
            await waiter.wait(TableName=self.table_name)
        except ClientError as e:
            if e.response["Error"]["Code"] != "ResourceInUseException":
                raise

    async def delete_table(self) -> None:
        """Delete the DynamoDB table."""
        client = await self._get_client()
        try:
            await client.delete_table(TableName=self.table_name)
        except ClientError as e:
            if e.response["Error"]["Code"] != "ResourceNotFoundException":
                raise

    async def delete_stack(self) -> None:
        """Delete the CloudFormation stack and all associated resources.

        Permanently removes the stack including DynamoDB table, Lambda
        aggregator, IAM roles, and CloudWatch log groups. Waits for
        deletion to complete. No-op if stack doesn't exist.

        Raises:
            StackOperationError: If deletion fails.
        """
        from .infra.stack_manager import StackManager

        async with StackManager(self.stack_name, self.region, self.endpoint_url) as manager:
            await manager.delete_stack(self.stack_name)

    async def ensure_infrastructure(self) -> None:
        """
        Ensure DynamoDB infrastructure exists.

        .. deprecated::
            Use ``Repository.builder(...).build()`` instead, which handles
            infrastructure creation during the build step.

        Creates CloudFormation stack using stack_options passed to the constructor.
        No-op if stack_options was not provided.

        Raises:
            StackOperationError: If CloudFormation stack creation fails
        """
        import warnings

        warnings.warn(
            "ensure_infrastructure() is deprecated. Use Repository.builder(...).build() instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        await self._ensure_infrastructure_internal()

    async def _ensure_infrastructure_internal(self) -> None:
        """Internal: ensure infrastructure exists (no deprecation warning)."""
        if self._stack_options is None:
            return

        from . import __version__
        from .infra.stack_manager import StackManager, stack_lambdas_current

        async with StackManager(self.stack_name, self.region, self.endpoint_url) as manager:
            result = await manager.create_stack(stack_options=self._stack_options)

            # Deploy Lambda code only for functions CloudFormation actually created.
            # Both gates mirror the template conditions: with create_iam=False the
            # functions have no execution role and are never created, so pushing
            # code to them would fail with ResourceNotFoundException.
            if self._stack_options.deploys_aggregator_lambda:
                await manager.deploy_lambda_code()

            if self._stack_options.deploys_provisioner_lambda:
                await manager.deploy_provisioner_code()

            # #638: may the version record claim this build's Lambdas?
            deployed = await stack_lambdas_current(
                created=isinstance(result, dict) and result.get("created") is True,
                aggregator_pushed=self._stack_options.deploys_aggregator_lambda,
                provisioner_pushed=self._stack_options.deploys_provisioner_lambda,
                aggregator_exists=manager.aggregator_exists,
                provisioner_exists=manager.provisioner_exists,
            )

        if deployed:
            self._deployed_lambda_version = __version__

        # Write retention config to system config item
        await self._write_audit_retention_config()

    async def create_stack(
        self,
        stack_options: StackOptions | None = None,
    ) -> None:
        """
        Create DynamoDB infrastructure via CloudFormation.

        .. deprecated:: 0.6.0
            Use :meth:`ensure_infrastructure` instead. Pass stack_options
            to the Repository constructor. Will be removed in v1.0.0.

        Args:
            stack_options: Configuration for CloudFormation stack.
                If None, uses the stack_options passed to the constructor.

        Raises:
            StackOperationError: If CloudFormation stack creation fails
        """
        import warnings

        warnings.warn(
            "create_stack() is deprecated. Use ensure_infrastructure() instead. "
            "Pass stack_options to the Repository constructor. "
            "This will be removed in v1.0.0.",
            DeprecationWarning,
            stacklevel=2,
        )

        if stack_options is not None:
            # Temporarily override stack_options for this call
            saved = self._stack_options
            self._stack_options = stack_options
            try:
                await self._ensure_infrastructure_internal()
            finally:
                self._stack_options = saved
        else:
            await self._ensure_infrastructure_internal()

    # -------------------------------------------------------------------------
    # Namespace registry (minimal, inline — #369 adds full CRUD + CLI)
    # -------------------------------------------------------------------------

    async def _register_namespace(self, name: str) -> str:
        """Register a namespace (idempotent).

        Creates two records under RESERVED_NAMESPACE:
        - ``PK=_/SYSTEM#, SK=#NAMESPACE#{name}`` (name → ID lookup)
        - ``PK=_/SYSTEM#, SK=#NSID#{id}`` (ID → name lookup)

        Uses TransactWriteItems with ConditionExpression to ensure atomicity.
        On TransactionCanceledException (namespace exists), resolves and returns
        the existing ID.

        Returns:
            The namespace_id (either newly created or existing).
        """
        import secrets

        client = await self._get_client()
        namespace_id = secrets.token_urlsafe(8)
        while namespace_id.startswith("-"):
            namespace_id = secrets.token_urlsafe(8)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        pk = schema.pk_system(schema.RESERVED_NAMESPACE)

        try:
            await client.transact_write_items(
                TransactItems=[
                    {
                        "Put": {
                            "TableName": self.table_name,
                            "Item": {
                                "PK": {"S": pk},
                                "SK": {"S": schema.sk_namespace(name)},
                                "namespace_id": {"S": namespace_id},
                                "namespace_name": {"S": name},
                                "status": {"S": "active"},
                                "created_at": {"S": now},
                                # GSI4: co-located under reserved namespace
                                "GSI4PK": {"S": schema.RESERVED_NAMESPACE},
                                "GSI4SK": {"S": pk},
                            },
                            "ConditionExpression": "attribute_not_exists(PK)",
                        }
                    },
                    {
                        "Put": {
                            "TableName": self.table_name,
                            "Item": {
                                "PK": {"S": pk},
                                "SK": {"S": schema.sk_nsid(namespace_id)},
                                "namespace_id": {"S": namespace_id},
                                "namespace_name": {"S": name},
                                "status": {"S": "active"},
                                "created_at": {"S": now},
                                # GSI4: co-located under reserved namespace
                                "GSI4PK": {"S": schema.RESERVED_NAMESPACE},
                                "GSI4SK": {"S": pk},
                            },
                            "ConditionExpression": "attribute_not_exists(PK)",
                        }
                    },
                ]
            )
        except ClientError as e:
            if e.response["Error"]["Code"] == "TransactionCanceledException":
                # Namespace already exists — resolve the existing ID
                existing_id = await self._resolve_namespace(name)
                if existing_id is not None:
                    return existing_id
                # Should not happen: transaction failed but record not found
                raise  # pragma: no cover
            raise

        # Cache the resolved namespace
        self._namespace_cache[name] = namespace_id
        return namespace_id

    async def _resolve_namespace(self, name: str) -> str | None:
        """Resolve a namespace name to its opaque ID.

        Returns None if the namespace doesn't exist or has status "deleted".
        """
        # Check cache first
        if name in self._namespace_cache:
            return self._namespace_cache[name]

        client = await self._get_client()
        pk = schema.pk_system(schema.RESERVED_NAMESPACE)

        response = await client.get_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": pk},
                "SK": {"S": schema.sk_namespace(name)},
            },
        )

        item = response.get("Item")
        if not item:
            return None

        status = item.get("status", {}).get("S", "")
        if status in ("deleted", "purging"):
            return None

        namespace_id: str = item["namespace_id"]["S"]
        self._namespace_cache[name] = namespace_id
        return namespace_id

    # -------------------------------------------------------------------------
    # Namespace registry — public API (#369)
    # -------------------------------------------------------------------------

    async def register_namespace(self, namespace: str) -> str:
        """Register a namespace in the registry (idempotent).

        Creates forward (name -> ID) and reverse (ID -> name) mappings.
        Idempotent: returns existing ID if namespace already registered.

        Args:
            namespace: Namespace name to register.

        Returns:
            The namespace_id (either newly created or existing).

        Raises:
            ValidationError: If namespace is the reserved namespace ``"_"``.
        """
        if namespace == schema.RESERVED_NAMESPACE:
            raise ValidationError("namespace", namespace, "reserved for system use")
        return await self._register_namespace(namespace)

    async def register_namespaces(self, namespaces: list[str]) -> dict[str, str]:
        """Bulk-register multiple namespaces.

        Registers all namespaces in DynamoDB (forward + reverse records each).

        Args:
            namespaces: List of namespace names to register.

        Returns:
            Mapping of ``{name: namespace_id}`` for all namespaces.

        Raises:
            ValidationError: If any namespace is the reserved namespace ``"_"``.
        """
        # Validate all names upfront (fail fast)
        for ns in namespaces:
            if ns == schema.RESERVED_NAMESPACE:
                raise ValidationError("namespace", ns, "reserved for system use")

        ids = await asyncio.gather(*[self._register_namespace(ns) for ns in namespaces])
        return dict(zip(namespaces, ids))

    async def get_namespace(self, namespace: str) -> dict[str, str] | None:
        """Get details for a single namespace by name.

        Args:
            namespace: Namespace name to look up.

        Returns:
            Dict with ``{name, namespace_id, status, created_at}``
            or ``None`` if not found.
        """
        client = await self._get_client()
        pk = schema.pk_system(schema.RESERVED_NAMESPACE)

        response = await client.get_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": pk},
                "SK": {"S": schema.sk_namespace(namespace)},
            },
        )
        item = response.get("Item")
        if not item:
            return None

        return {
            "name": namespace,
            "namespace_id": item["namespace_id"]["S"],
            "status": item.get("status", {}).get("S", "unknown"),
            "created_at": item.get("created_at", {}).get("S", "unknown"),
        }

    async def list_namespaces(self) -> list[dict[str, str]]:
        """List all active namespaces with their IDs.

        Performs a Query on ``PK = "_/SYSTEM#"`` with
        ``SK begins_with "#NAMESPACE#"`` (forward records only).

        Returns:
            List of ``{name, namespace_id, created_at}`` dicts.
        """
        client = await self._get_client()
        pk = schema.pk_system(schema.RESERVED_NAMESPACE)

        results: list[dict[str, str]] = []
        exclusive_start_key = None

        while True:
            query_params: dict[str, Any] = {
                "TableName": self.table_name,
                "KeyConditionExpression": "PK = :pk AND begins_with(SK, :sk_prefix)",
                "ExpressionAttributeValues": {
                    ":pk": {"S": pk},
                    ":sk_prefix": {"S": schema.sk_namespace_prefix()},
                },
            }
            if exclusive_start_key is not None:
                query_params["ExclusiveStartKey"] = exclusive_start_key

            response = await client.query(**query_params)

            for item in response.get("Items", []):
                results.append(
                    {
                        "name": item["namespace_name"]["S"],
                        "namespace_id": item["namespace_id"]["S"],
                        "created_at": item.get("created_at", {}).get("S", ""),
                    }
                )

            if "LastEvaluatedKey" not in response:
                break
            exclusive_start_key = response["LastEvaluatedKey"]

        return results

    async def delete_namespace(self, namespace: str) -> None:
        """Soft-delete a namespace. O(1) for data plane.

        Removes the forward record and marks the reverse record as
        ``status="deleted"``.  Data items are NOT deleted — they remain
        orphaned under the namespace's random ID prefix.

        No-op if the namespace does not exist.

        Args:
            namespace: Namespace name to delete.

        Raises:
            ValidationError: If namespace is the reserved namespace ``"_"``.
        """
        if namespace == schema.RESERVED_NAMESPACE:
            raise ValidationError("namespace", namespace, "reserved for system use")

        client = await self._get_client()
        pk = schema.pk_system(schema.RESERVED_NAMESPACE)

        # Step 1: Read the forward record to get the namespace_id
        response = await client.get_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": pk},
                "SK": {"S": schema.sk_namespace(namespace)},
            },
        )
        item = response.get("Item")
        if not item:
            return  # No-op if namespace does not exist

        namespace_id: str = item["namespace_id"]["S"]
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        # Step 2: Delete the forward record
        await client.delete_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": pk},
                "SK": {"S": schema.sk_namespace(namespace)},
            },
        )

        # Step 3: Update the reverse record — status="deleted", deleted_at
        await client.update_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": pk},
                "SK": {"S": schema.sk_nsid(namespace_id)},
            },
            UpdateExpression="SET #status = :deleted, deleted_at = :now",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":deleted": {"S": "deleted"},
                ":now": {"S": now},
            },
        )

        # Invalidate cache
        self._namespace_cache.pop(namespace, None)

    async def recover_namespace(self, namespace_id: str) -> str:
        """Recover a deleted namespace by its ID.

        Reads the reverse record to find the original name, re-creates
        the forward record, and marks the reverse record as active.

        Args:
            namespace_id: Opaque namespace ID to recover.

        Returns:
            The recovered namespace name.

        Raises:
            EntityNotFoundError: If the reverse record does not exist.
            ValidationError: If the namespace name is reserved.
            NamespaceStateError: If the namespace is active or being purged.
        """
        from .exceptions import EntityNotFoundError

        client = await self._get_client()
        pk = schema.pk_system(schema.RESERVED_NAMESPACE)

        # Step 1: Read the reverse record
        response = await client.get_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": pk},
                "SK": {"S": schema.sk_nsid(namespace_id)},
            },
        )
        item = response.get("Item")
        if not item:
            raise EntityNotFoundError(namespace_id)

        status = item.get("status", {}).get("S", "")
        namespace_name: str = item["namespace_name"]["S"]

        if namespace_name == schema.RESERVED_NAMESPACE:
            raise ValidationError("namespace", namespace_name, "reserved for system use")

        if status == "purging":
            raise NamespaceStateError(
                f"Cannot recover namespace '{namespace_name}' — purge is in progress "
                f"and is terminal",
                namespace_name=namespace_name,
                state=status,
            )

        if status == "active":
            raise NamespaceStateError(
                f"Namespace '{namespace_name}' is already active (not deleted)",
                namespace_name=namespace_name,
                state=status,
            )

        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        created_at = item.get("created_at", {}).get("S", now)

        # Step 2: Re-create the forward record
        try:
            await client.put_item(
                TableName=self.table_name,
                Item={
                    "PK": {"S": pk},
                    "SK": {"S": schema.sk_namespace(namespace_name)},
                    "namespace_id": {"S": namespace_id},
                    "namespace_name": {"S": namespace_name},
                    "status": {"S": "active"},
                    "created_at": {"S": created_at},
                    "GSI4PK": {"S": schema.RESERVED_NAMESPACE},
                    "GSI4SK": {"S": pk},
                },
                ConditionExpression="attribute_not_exists(PK)",
            )
        except client.exceptions.ConditionalCheckFailedException:
            raise NamespaceStateError(
                f"Cannot recover namespace '{namespace_name}' — "
                f"the name has been re-registered by another caller",
                namespace_name=namespace_name,
                state="re-registered",
            ) from None

        # Step 3: Update the reverse record — status="active", remove deleted_at
        await client.update_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": pk},
                "SK": {"S": schema.sk_nsid(namespace_id)},
            },
            UpdateExpression="SET #status = :active REMOVE deleted_at",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":active": {"S": "active"},
            },
        )

        # Update cache
        self._namespace_cache[namespace_name] = namespace_id
        return namespace_name

    async def list_orphan_namespaces(self) -> list[dict[str, str]]:
        """List deleted namespaces with orphaned data.

        Queries reverse records (``SK begins_with "#NSID#"``) and
        filters for ``status="deleted"``.

        Returns:
            List of ``{namespace_id, namespace, deleted_at}`` dicts.
        """
        client = await self._get_client()
        pk = schema.pk_system(schema.RESERVED_NAMESPACE)

        results: list[dict[str, str]] = []
        exclusive_start_key = None

        while True:
            query_params: dict[str, Any] = {
                "TableName": self.table_name,
                "KeyConditionExpression": "PK = :pk AND begins_with(SK, :sk_prefix)",
                "ExpressionAttributeValues": {
                    ":pk": {"S": pk},
                    ":sk_prefix": {"S": schema.sk_nsid_prefix()},
                },
            }
            if exclusive_start_key is not None:
                query_params["ExclusiveStartKey"] = exclusive_start_key

            response = await client.query(**query_params)

            for item in response.get("Items", []):
                status = item.get("status", {}).get("S", "")
                if status == "deleted":
                    results.append(
                        {
                            "namespace_id": item["namespace_id"]["S"],
                            "namespace": item["namespace_name"]["S"],
                            "deleted_at": item.get("deleted_at", {}).get("S", ""),
                        }
                    )

            if "LastEvaluatedKey" not in response:
                break
            exclusive_start_key = response["LastEvaluatedKey"]

        return results

    async def purge_namespace(self, namespace_id: str) -> None:
        """Purge all orphaned data for a deleted namespace.

        Verifies the namespace is in ``"deleted"`` status, transitions to
        ``"purging"``, queries GSI4 to find all items, deletes them in
        batches, then removes the reverse record.

        Safe to call on a non-existent namespace_id (no-op).

        Args:
            namespace_id: Opaque namespace ID to purge.

        Raises:
            NamespaceStateError: If the namespace is ``"active"`` (cannot purge
                an active namespace).
            RateLimiterUnavailable: DynamoDB kept some deletes unprocessed
                after the retries. The namespace stays ``"purging"``; re-run
                the purge to finish.
        """
        client = await self._get_client()
        pk = schema.pk_system(schema.RESERVED_NAMESPACE)

        # Step 1: Read the reverse record
        response = await client.get_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": pk},
                "SK": {"S": schema.sk_nsid(namespace_id)},
            },
        )
        item = response.get("Item")
        if not item:
            return  # No-op for non-existent namespace_id

        status = item.get("status", {}).get("S", "")
        if status == "active":
            ns_name = item["namespace_name"]["S"]
            raise NamespaceStateError(
                f"Cannot purge active namespace '{ns_name}'. "
                f"Delete it first with delete_namespace().",
                namespace_name=ns_name,
                state=status,
            )

        # Step 2: Set status="purging" (prevents concurrent recovery)
        if status != "purging":
            await client.update_item(
                TableName=self.table_name,
                Key={
                    "PK": {"S": pk},
                    "SK": {"S": schema.sk_nsid(namespace_id)},
                },
                UpdateExpression="SET #status = :purging",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={
                    ":purging": {"S": "purging"},
                },
            )

        # Step 3: Query GSI4 for all items belonging to the namespace
        exclusive_start_key = None
        while True:
            query_params: dict[str, Any] = {
                "TableName": self.table_name,
                "IndexName": schema.GSI4_NAME,
                "KeyConditionExpression": "GSI4PK = :pk",
                "ExpressionAttributeValues": {
                    ":pk": {"S": namespace_id},
                },
            }
            if exclusive_start_key is not None:
                query_params["ExclusiveStartKey"] = exclusive_start_key

            response = await client.query(**query_params)
            items = response.get("Items", [])

            # Step 4: Batch delete items (25 per batch), resending unprocessed
            # deletes with backoff and raising if they outlast the retries
            # (#742). The reverse record stays "purging", so re-running the
            # purge finishes it.
            if items:
                deleted, left = await self._batch_delete_all(
                    [{"PK": i["PK"], "SK": i["SK"]} for i in items]
                )
                if left:
                    raise RateLimiterUnavailable(
                        f"Could not purge namespace '{namespace_id}': DynamoDB left {left} "
                        f"delete(s) unprocessed after {_BATCH_WRITE_MAX_RETRIES} retries "
                        f"({deleted} of {len(items)} on this page deleted); run the purge "
                        f"again to finish",
                        stack_name=self.stack_name,
                    )

            if "LastEvaluatedKey" not in response:
                break
            exclusive_start_key = response["LastEvaluatedKey"]

        # Step 5: Delete the reverse record
        await client.delete_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": pk},
                "SK": {"S": schema.sk_nsid(namespace_id)},
            },
        )

    def _reinitialize_config_cache(self, namespace_id: str) -> None:
        """Reinitialize the config cache with a new namespace_id."""
        self._config_cache = ConfigCache(
            ttl_seconds=self._config_cache_ttl, namespace_id=namespace_id
        )

    # -------------------------------------------------------------------------
    # Version management (used by builder; replaces limiter-level version check)
    # -------------------------------------------------------------------------

    async def _check_and_update_version_auto(self) -> None:
        """Check version compatibility and auto-update Lambda if needed.

        Used when ``auto_update=True``. On version mismatch, deploys
        updated Lambda code and updates the version record. On schema
        migration needed, raises ``IncompatibleSchemaError``.
        """
        from . import __version__
        from .version import InfrastructureVersion, check_compatibility

        version_record = await self.get_version_record()

        if version_record is None:
            await self._initialize_version_record()
            return
        self._remember_lambda_version(version_record.get("lambda_version"))

        infra_version = InfrastructureVersion.from_record(version_record)
        compatibility = check_compatibility(__version__, infra_version)

        if compatibility.requires_client_upgrade:
            raise self._client_below_minimum(infra_version, compatibility.message)

        if compatibility.is_compatible and not compatibility.requires_lambda_update:
            return

        if compatibility.requires_schema_migration:
            from .exceptions import IncompatibleSchemaError

            raise IncompatibleSchemaError(
                client_version=__version__,
                schema_version=infra_version.schema_version,
                message=compatibility.message,
            )

        if compatibility.requires_lambda_update:
            await self._perform_lambda_update()

    async def _check_version_strict(self, *, initialize_if_missing: bool = True) -> None:
        """Check version compatibility in strict mode (no auto-update).

        Raises ``VersionMismatchError`` if the Lambda version differs
        from the client version.

        Args:
            initialize_if_missing: When True (default), write the version
                record if it is absent. When False, raise
                ``InfrastructureNotFoundError`` instead — used by
                ``connect()``, which must not write to externally
                managed infrastructure.
        """
        from . import __version__
        from .exceptions import InfrastructureNotFoundError, VersionMismatchError
        from .version import InfrastructureVersion, check_compatibility

        version_record = await self.get_version_record()

        if version_record is None:
            if not initialize_if_missing:
                raise InfrastructureNotFoundError(self.stack_name)
            await self._initialize_version_record()
            return
        self._remember_lambda_version(version_record.get("lambda_version"))

        infra_version = InfrastructureVersion.from_record(version_record)
        compatibility = check_compatibility(__version__, infra_version)

        if compatibility.requires_client_upgrade:
            raise self._client_below_minimum(infra_version, compatibility.message)

        if compatibility.is_compatible and not compatibility.requires_lambda_update:
            return

        if compatibility.requires_schema_migration:
            from .exceptions import IncompatibleSchemaError

            raise IncompatibleSchemaError(
                client_version=__version__,
                schema_version=infra_version.schema_version,
                message=compatibility.message,
            )

        if compatibility.requires_lambda_update:
            raise VersionMismatchError(
                client_version=__version__,
                schema_version=infra_version.schema_version,
                lambda_version=infra_version.lambda_version,
                message=compatibility.message,
                can_auto_update=True,
            )

    @staticmethod
    def _client_below_minimum(infra_version: Any, message: str) -> Exception:
        """The error for a client older than the record's ``client_min_version`` (#638 C).

        Raised, not returned as a soft incompatibility: a stack raises its
        minimum because it stores something older clients misread (the
        ``reset_after`` ratchet is the first such writer), so carrying on would
        be exactly the failure the minimum exists to prevent. Not auto-updatable
        — the fix is a newer client, not a Lambda deploy.
        """
        from . import __version__
        from .exceptions import VersionMismatchError

        return VersionMismatchError(
            client_version=__version__,
            schema_version=infra_version.schema_version,
            lambda_version=infra_version.lambda_version,
            message=message,
            can_auto_update=False,
        )

    def _remember_lambda_version(self, lambda_version: str | None) -> None:
        """Cache the version record's ``lambda_version`` for the override gate (#638)."""
        self._lambda_version_read = True
        self._lambda_version = lambda_version

    async def require_reset_after_readers(self, limits: list[Limit]) -> None:
        """Refuse a ``reset_after`` limit passed to ``acquire(limits=...)`` (#638 A).

        An override is never stored as config, but the slow path writes it onto
        the bucket item (``b_{name}_rsa`` beside a zero refill rate) — exactly
        the item a pre-v0.15 aggregator's shard clone mints a fresh share on. So
        it is gated like a config write, but on the hot path, so **at no cost
        when it passes**: the ``lambda_version`` that ``open()``, ``connect()``
        or ``builder()`` already read is trusted. Only a refusal re-reads, with
        one strongly consistent ``GetItem``, so a stack upgraded since the
        repository was opened is not refused on stale knowledge.

        A repository that never read the record (the deprecated constructor)
        reads it once here, then trusts the cache like everyone else — one
        read per repository lifetime, against failing every such caller closed
        with no remedy on the same object. The ratchet does not run: nothing
        is stored as config, so no older client is made to misread a level.

        Raises:
            VersionMismatchError: as for the config writers.
        """
        if not any(limit.reset_after is not None for limit in limits):
            return

        from . import __version__
        from .version import reads_reset_after

        if self._lambda_version_read and reads_reset_after(self._lambda_version, __version__):
            return
        await self._require_reset_after_readers(limits, ratchet=False)

    async def _require_reset_after_readers(
        self, limits: list[Limit], *, ratchet: bool = True
    ) -> None:
        """Refuse to store a ``reset_after`` limit the stack cannot read (#638 A, ADR-141).

        A reader predating ADR-139 misreads a ``reset_after`` limit: a client
        fails every acquire on that level (or, under ``on_unavailable=allow``,
        stops limiting it altogether), and an aggregator treats it as a
        dripping limit whose shard clone mints ``cp // new_count`` per new shard
        (#587). There is one aggregator per stack and its version is the
        record's ``lambda_version``, so this checks that before anything is
        written.

        **Free unless it matters:** returns before any I/O when no limit
        carries ``reset_after``. Otherwise one strongly consistent ``GetItem``
        of the version record (1 RCU) — consistent, because an eventually
        consistent read could miss an upgrade that just finished — plus, the
        first time only, one conditional ``UpdateItem`` raising
        ``client_min_version`` (the ratchet, #638 C; skipped when ``ratchet``
        is False).

        A **missing** record, or one whose ``lambda_version`` is unknown (it was
        initialized by a client that deployed no Lambda code), fails closed:
        nothing then proves the readers are new enough.

        Raises:
            VersionMismatchError: the record is missing, or its
                ``lambda_version`` is unknown or predates ``reset_after``.
        """
        if not any(limit.reset_after is not None for limit in limits):
            return

        from .version import MIN_READER_VERSION_FOR_RESET_AFTER, reset_after_refusal

        await self._require_readers(
            MIN_READER_VERSION_FOR_RESET_AFTER, reset_after_refusal, ratchet=ratchet
        )

    async def _require_soft_readers(self, limits: list[Limit]) -> None:
        """Refuse to store a soft limit the stack cannot keep (#467, ADR-151).

        The ADR-141 gate at 0.17.0: a provisioner predating soft limits erases
        ``l_{name}_soft`` on its next full-replace apply, and a v0.15-0.16
        client keeps creating buckets with no soft stamp. Every old reader fails
        toward enforcement, so this protects the flag rather than safety. Free
        when no limit is soft; otherwise one strongly consistent ``GetItem``
        (1 RCU), then the ``client_min_version`` ratchet to 0.17.0 the first
        time.

        Raises:
            VersionMismatchError: the record is missing, or its
                ``lambda_version`` is unknown or predates soft limits.
        """
        if not any(limit.soft for limit in limits):
            return
        await self._require_non_enforcing_readers()

    async def _require_non_enforcing_readers(self) -> None:
        """The 0.17.0 version gate shared by soft limits and bypass (ADR-151)."""
        from .version import MIN_READER_VERSION_FOR_NON_ENFORCING, non_enforcing_refusal

        await self._require_readers(MIN_READER_VERSION_FOR_NON_ENFORCING, non_enforcing_refusal)

    async def _require_cascade_policy_readers(self) -> None:
        """Refuse to store a cascade policy the stack cannot keep (ADR-146).

        The ``reset_after`` gate (ADR-141), for the cascade policy: one strongly
        consistent ``GetItem`` of the version record (1 RCU), then the
        ``client_min_version`` ratchet to 0.16.0 the first time. Called only by
        a write that sets or clears a policy, never on the acquire path.

        Raises:
            VersionMismatchError: the record is missing, or its
                ``lambda_version`` is unknown or predates the cascade policy.
        """
        from .version import MIN_READER_VERSION_FOR_CASCADE_POLICY, cascade_policy_refusal

        await self._require_readers(MIN_READER_VERSION_FOR_CASCADE_POLICY, cascade_policy_refusal)

    async def _require_readers(
        self,
        minimum: str,
        refusal: Callable[[bool, str | None], tuple[str, bool]],
        *,
        ratchet: bool = True,
    ) -> None:
        """The version gate shared by ``reset_after`` and the cascade policy.

        Refuses unless the version record's ``lambda_version`` is at least
        ``minimum`` (or this very build), then raises ``client_min_version`` to
        ``minimum`` — never lowering it — unless ``ratchet`` is False.
        """
        from . import __version__
        from .exceptions import VersionMismatchError
        from .version import ratcheted_client_min_version, reads_reset_after

        client = await self._get_client()
        key = {
            "PK": {"S": schema.pk_system(schema.RESERVED_NAMESPACE)},
            "SK": {"S": schema.sk_version()},
        }
        last_error: ClientError | None = None
        for _ in range(_CLIENT_MIN_RATCHET_ATTEMPTS):
            response = await client.get_item(
                TableName=self.table_name, Key=key, ConsistentRead=True
            )
            item = response.get("Item")
            lambda_version = (item or {}).get("lambda_version", {}).get("S")
            if item:
                self._remember_lambda_version(lambda_version)
            if not item or not reads_reset_after(lambda_version, __version__, minimum):
                message, can_auto_update = refusal(bool(item), lambda_version)
                raise VersionMismatchError(
                    client_version=__version__,
                    schema_version=(item or {}).get("schema_version", {}).get("S", "unknown"),
                    lambda_version=lambda_version,
                    message=message,
                    can_auto_update=can_auto_update,
                )
            if not ratchet:
                return
            assert item is not None
            stored_min = item.get("client_min_version", {}).get("S")
            new_min = ratcheted_client_min_version(stored_min, __version__, minimum)
            if new_min is None:
                return
            # Never lowered: conditioned on the value just read, so a concurrent
            # raise is re-read and re-compared rather than overwritten.
            condition = (
                "client_min_version = :stored"
                if stored_min is not None
                else "attribute_not_exists(client_min_version)"
            )
            values: dict[str, Any] = {":new": {"S": new_min}}
            if stored_min is not None:
                values[":stored"] = {"S": stored_min}
            try:
                await client.update_item(
                    TableName=self.table_name,
                    Key=key,
                    UpdateExpression="SET client_min_version = :new",
                    ConditionExpression=f"attribute_exists(PK) AND {condition}",
                    ExpressionAttributeValues=values,
                )
                return
            except ClientError as e:
                if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                    raise
                last_error = e
        assert last_error is not None
        raise last_error

    async def _initialize_version_record(self) -> None:
        """Initialize the version record for first-time setup.

        ``lambda_version`` is this build's version **only when this Repository
        deployed the stack's Lambda code** (``_ensure_infrastructure_internal``),
        or when the stack has neither an aggregator nor a limits provisioner
        for it to be older than (both probed with ``lambda_function_exists``;
        an application role without Lambda permissions gets "cannot tell");
        otherwise it is recorded as unknown (#638). The ``reset_after`` gate
        trusts the stamp, so an ``open()`` of a stack built by an older
        ``cfn-template`` / ``lambda-export`` must not claim Lambdas it never
        deployed. An unknown stamp is inert everywhere else: it asks for no
        Lambda update (so ``open(auto_update=True)`` neither loops nor tries to
        deploy onto a stack that may have no aggregator), and only the gate
        refuses on it, naming ``zae-limiter upgrade`` / ``deploy``.

        Written only if no record exists (conditional ``PutItem``): callers
        reach this after an eventually consistent miss, and a stale miss must
        not clobber a record — least of all a ratcheted ``client_min_version``.
        When the write loses, the record that won is read back instead.
        """
        from . import __version__
        from .version import get_schema_version

        client = await self._get_client()
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        stamp = self._deployed_lambda_version
        if stamp is None:
            from .infra.stack_manager import lambda_function_exists, stack_lambdas_current

            await self._get_client()  # creates the session the probe shares
            session = self._session
            assert session is not None
            if await stack_lambdas_current(
                created=False,
                aggregator_pushed=False,
                provisioner_pushed=False,
                aggregator_exists=lambda: lambda_function_exists(
                    session, f"{self.table_name}-aggregator", self.region, self.endpoint_url
                ),
                provisioner_exists=lambda: lambda_function_exists(
                    session,
                    f"{self.table_name}-limits-provisioner",
                    self.region,
                    self.endpoint_url,
                ),
            ):
                stamp = __version__
        item: dict[str, Any] = {
            "PK": {"S": schema.pk_system(schema.RESERVED_NAMESPACE)},
            "SK": {"S": schema.sk_version()},
            "schema_version": {"S": get_schema_version()},
            "client_min_version": {"S": "0.0.0"},
            "updated_at": {"S": now},
            "lambda_version": {"S": stamp} if stamp else {"NULL": True},
            "updated_by": {"S": f"client:{__version__}"},
            "GSI4PK": {"S": schema.RESERVED_NAMESPACE},
            "GSI4SK": {"S": schema.pk_system(schema.RESERVED_NAMESPACE)},
        }
        try:
            await client.put_item(
                TableName=self.table_name,
                Item=item,
                ConditionExpression="attribute_not_exists(PK)",
            )
        except ClientError as e:
            if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            record = await self.get_version_record()
            self._remember_lambda_version((record or {}).get("lambda_version"))
            return
        self._remember_lambda_version(stamp)

    async def _perform_lambda_update(self) -> None:
        """Update Lambda code to match client version.

        Pushes to each function the stack has and skips one it does not
        (#644): ``--no-aggregator`` deploys no aggregator, ``--no-provisioner``
        and ``--no-iam`` no provisioner. Only Lambda's own "not found" counts
        as absent (``skip_absent``), and the stamp is decided by the same rule
        as every other writer of it, ``stack_lambdas_current`` (#638). A push
        that fails raises before anything is stamped.
        """
        from . import __version__
        from .infra.stack_manager import StackManager, pushed_or_absent, stack_lambdas_current
        from .version import get_schema_version

        async with StackManager(
            self.stack_name,
            self.region,
            self.endpoint_url,
        ) as manager:
            aggregator_pushed, aggregator_exists = pushed_or_absent(
                await manager.deploy_lambda_code(skip_absent=True)
            )
            provisioner_pushed, provisioner_exists = pushed_or_absent(
                await manager.deploy_provisioner_code(skip_absent=True)
            )
            current = await stack_lambdas_current(
                created=False,
                aggregator_pushed=aggregator_pushed,
                provisioner_pushed=provisioner_pushed,
                aggregator_exists=aggregator_exists,
                provisioner_exists=provisioner_exists,
            )
            # Unreachable under skip_absent (each is pushed or proven absent); kept as a guard.
            stamp = __version__ if current else self._lambda_version

            # client_min_version is left as stored (#638 C): a Lambda update
            # must never lower a minimum a reset_after write ratcheted up.
            await self.set_version_record(
                schema_version=get_schema_version(),
                lambda_version=stamp,
                updated_by=f"client:{__version__}",
            )
        self._remember_lambda_version(stamp)

    # -------------------------------------------------------------------------
    # Entity operations
    # -------------------------------------------------------------------------

    async def create_entity(
        self,
        entity_id: str,
        name: str | None = None,
        parent_id: str | None = None,
        cascade: bool = False,
        metadata: dict[str, str] | None = None,
        principal: str | None = None,
    ) -> Entity:
        """
        Create a new entity.

        Args:
            entity_id: Unique identifier for the entity
            name: Optional display name (defaults to entity_id)
            parent_id: Optional parent entity ID (for hierarchical limits)
            cascade: If True, acquire() will also consume from parent entity
            metadata: Optional key-value metadata
            principal: Caller identity for audit logging

        Returns:
            The created Entity

        Raises:
            InvalidIdentifierError: If entity_id or parent_id is invalid
            EntityExistsError: If entity already exists
        """
        # Validate inputs at API boundary
        validate_identifier(entity_id, "entity_id")
        if parent_id is not None:
            validate_identifier(parent_id, "parent_id")

        client = await self._get_client()
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        generation = self._creation_generation()
        incarnation = self._new_incarnation()

        item: dict[str, Any] = {
            "PK": {"S": schema.pk_entity(self._namespace_id, entity_id)},
            "SK": {"S": schema.sk_meta()},
            "entity_id": {"S": entity_id},
            "name": {"S": name or entity_id},
            "parent_id": {"S": parent_id} if parent_id else {"NULL": True},
            "cascade": {"BOOL": cascade},
            schema.ENTITY_FIELD_PGEN: {"N": str(generation)},
            schema.ENTITY_FIELD_PINC: {"S": incarnation},
            "metadata": {"M": self._serialize_map(metadata or {})},
            "created_at": {"S": now},
            # GSI4: namespace-scoped item discovery
            "GSI4PK": {"S": self._namespace_id},
            "GSI4SK": {"S": schema.pk_entity(self._namespace_id, entity_id)},
        }

        # Add GSI1 keys for parent lookup if this is a child
        if parent_id:
            item["GSI1PK"] = {"S": schema.gsi1_pk_parent(self._namespace_id, parent_id)}
            item["GSI1SK"] = {"S": schema.gsi1_sk_child(entity_id)}

        try:
            # A bucket create asserts this META absent with a `ConditionCheck`
            # in its transaction (ADR-150), so a create racing an acquire can
            # meet a transaction conflict: not applied, re-sent (review P2).
            await self._put_item_retrying_conflict(
                client,
                TableName=self.table_name,
                Item=item,
                ConditionExpression="attribute_not_exists(PK)",
            )
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise EntityExistsError(entity_id)
            raise
        # Log audit event
        await self._log_audit_event(
            action=AuditAction.ENTITY_CREATED,
            entity_id=entity_id,
            principal=principal,
            details={
                "name": name or entity_id,
                "parent_id": parent_id,
                "cascade": cascade,
                "metadata": metadata or {},
            },
        )

        return Entity(
            id=entity_id,
            name=name or entity_id,
            parent_id=parent_id,
            cascade=cascade,
            metadata=metadata or {},
            created_at=now,
            parent_generation=generation,
            incarnation=incarnation,
        )

    async def get_entity(self, entity_id: str, *, consistent_read: bool = False) -> Entity | None:
        """Get an entity by ID.

        ``consistent_read`` asks for a strongly consistent read (1 RCU instead
        of 0.5): for a caller that must see a write it just made.
        """
        client = await self._get_client()

        response = await client.get_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": schema.pk_entity(self._namespace_id, entity_id)},
                "SK": {"S": schema.sk_meta()},
            },
            ConsistentRead=consistent_read,
        )

        item = response.get("Item")
        cache_key = (self._namespace_id, entity_id)
        existing_shards = self._entity_cache.get(cache_key, (False, None, {}))[2]
        if not item:
            self._entity_cache[cache_key] = (False, None, existing_shards)
            return None

        entity = self._deserialize_entity(item)
        self._cache_owner_from_meta(entity_id, entity)
        return entity

    @clears_rejection_cache
    async def delete_entity(
        self,
        entity_id: str,
        principal: str | None = None,
    ) -> None:
        """
        Delete an entity and all its related records.

        Deletes the entity's reset and top-up operation records, then every
        bucket item GSI3 indexes under it, then every item under the entity's
        PK (configs, usage snapshots, and ``#META`` last). The audit event
        records how many items this call deleted (``records_deleted``) and
        whether the entity is now gone (``complete``).

        Args:
            entity_id: ID of the entity to delete
            principal: Caller identity for audit logging

        Raises:
            RateLimiterUnavailable: DynamoDB kept some deletes unprocessed
                after the retries (#742). What this call deleted is audited
                with ``complete: False``, and what is left can still be found,
                so calling ``delete_entity`` again finishes it and audits the
                rest.
        """
        # Every page of every query is read (#742): a Query returns at most
        # 1 MB, and an entity with many usage snapshots, or many resources
        # times shards, spans pages. Stopping at the first left the rest.
        # First the items under the entity's PK (metadata, configs, usage).
        items = await self._query_all(
            {
                "TableName": self.table_name,
                "KeyConditionExpression": "PK = :pk",
                "ExpressionAttributeValues": {
                    ":pk": {"S": schema.pk_entity(self._namespace_id, entity_id)}
                },
                "ProjectionExpression": "PK, SK",
            }
        )

        # Bucket items via GSI3 (pre-shard buckets have separate PKs)
        bucket_items = await self._query_all(
            {
                "TableName": self.table_name,
                "IndexName": schema.GSI3_NAME,
                "KeyConditionExpression": "GSI3PK = :gsi3pk",
                "ExpressionAttributeValues": {
                    ":gsi3pk": {"S": schema.gsi3_pk_entity(self._namespace_id, entity_id)},
                },
            }
        )

        # Reset and top-up operation records (ADR-149) live in each resource's
        # shard-0 bucket partition with no GSI3 keys. Left to their three-day
        # ttl, a recreated entity reusing an idempotency key would get the old
        # entity's result back. One Query per resource the entity had a bucket
        # on (each at least 0.5 RCU, even when empty), all issued at once: an
        # admin path, so one round trip rather than R.
        shard0_pks = [item["PK"]["S"] for item in bucket_items if item["PK"]["S"].endswith("#0")]
        pages = await asyncio.gather(
            *[
                self._query_all(
                    {
                        "TableName": self.table_name,
                        "KeyConditionExpression": "PK = :pk AND begins_with(SK, :op)",
                        "ExpressionAttributeValues": {
                            ":pk": {"S": pk},
                            ":op": {"S": schema.SK_OPERATION_PREFIX},
                        },
                        "ProjectionExpression": "PK, SK",
                    }
                )
                for pk in shard0_pks
            ]
        )
        record_items = [record for page in pages for record in page]

        # Deleted in an order that keeps what is left findable (#742): a delete
        # can stop part-way, and a second call finds what remains through the
        # same queries. Operation records are found only through their shard-0
        # bucket, so they go first and every one must land before any bucket
        # is touched; buckets next; the entity's own items last, `#META` last
        # of all, so an entity that still exists still looks like it does.
        meta_sk = schema.sk_meta()
        phases = [
            record_items,
            bucket_items,
            sorted(items, key=lambda item: item["SK"]["S"] == meta_sk),
        ]
        seen: set[tuple[str, str]] = set()
        phase_keys: list[list[dict[str, Any]]] = []
        for phase in phases:
            keys: list[dict[str, Any]] = []
            for item in phase:
                # One key per item: BatchWriteItem rejects a request naming a
                # key twice.
                key_id = (item["PK"]["S"], item["SK"]["S"])
                if key_id not in seen:
                    seen.add(key_id)
                    keys.append({"PK": item["PK"], "SK": item["SK"]})
            phase_keys.append(keys)
        if not seen:
            return

        deleted = 0
        left = 0
        for keys in phase_keys:
            landed, left = await self._batch_delete_all(keys)
            deleted += landed
            if left:
                break

        # Every call that deleted anything is audited, including one that
        # stopped part-way: `records_deleted` is what this call deleted, and
        # `complete` says whether the entity is gone. A second call audits the
        # remainder the same way, so the events sum to the whole.
        if deleted:
            try:
                await self._log_audit_event(
                    action=AuditAction.ENTITY_DELETED,
                    entity_id=entity_id,
                    principal=principal,
                    details={"records_deleted": deleted, "complete": not left},
                )
            except Exception as exc:
                if not left:
                    raise
                # The incomplete delete is the error worth raising, and the
                # call that finishes it audits again. The error's type and
                # codes only: its text can quote the entity id (#893).
                logger.warning(
                    "Could not audit an incomplete entity delete (%s)",
                    write_errors.failure_codes(exc),
                )
        if left:
            raise RateLimiterUnavailable(
                f"Could not delete the entity: DynamoDB left {left} delete(s) unprocessed "
                f"after {_BATCH_WRITE_MAX_RETRIES} retries ({deleted} of {len(seen)} item(s) "
                f"deleted); call delete_entity again to finish",
                stack_name=self.stack_name,
                entity_id=entity_id,
            )

    async def _query_all(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        """Every item a Query matches, following ``LastEvaluatedKey`` (#742)."""
        client = await self._get_client()
        found: list[dict[str, Any]] = []
        start_key: dict[str, Any] | None = None
        while True:
            page_params = dict(params)
            if start_key:
                page_params["ExclusiveStartKey"] = start_key
            page = await client.query(**page_params)
            found.extend(page.get("Items", []))
            start_key = page.get("LastEvaluatedKey")
            if not start_key:
                return found

    async def _batch_delete_all(self, keys: list[dict[str, Any]]) -> tuple[int, int]:
        """Delete every key with BatchWriteItem, resending ``UnprocessedItems``.

        DynamoDB may apply part of a BatchWriteItem and return the rest in
        ``UnprocessedItems`` -- documented behaviour under throttling, not an
        error, and boto3 does not resend it (#742). Sends ``keys`` in requests
        of 25, in order, and resends each request's remainder with full-jitter
        backoff. A remainder that outlasts ``_BATCH_WRITE_MAX_RETRIES``
        retries stops it: no later request is sent, so every key after it is
        untouched. Deletes are idempotent, so the caller can run the whole
        operation again to finish it.

        Args:
            keys: DynamoDB key dicts, each naming a distinct item.

        Returns:
            ``(deleted, left)``: how many deletes DynamoDB processed, and how
            many it still held unprocessed when the retries ran out (0 when
            every key was deleted). The caller raises on ``left``.
        """
        client = await self._get_client()
        deleted = 0
        for start in range(0, len(keys), _BATCH_WRITE_MAX_ITEMS):
            pending: list[dict[str, Any]] = [
                {"DeleteRequest": {"Key": key}}
                for key in keys[start : start + _BATCH_WRITE_MAX_ITEMS]
            ]
            attempts = 0
            while True:
                response = await client.batch_write_item(RequestItems={self.table_name: pending})
                unprocessed = response.get("UnprocessedItems", {}).get(self.table_name) or []
                deleted += len(pending) - len(unprocessed)
                pending = unprocessed
                if not pending:
                    break
                attempts += 1
                if attempts > _BATCH_WRITE_MAX_RETRIES:
                    return deleted, len(pending)
                await asyncio.sleep(
                    random.uniform(0, _BATCH_WRITE_RETRY_BASE_DELAY * 2 ** (attempts - 1))
                )
        return deleted, 0

    async def get_children(self, parent_id: str) -> list[Entity]:
        """Get all children of a parent entity."""
        client = await self._get_client()

        response = await client.query(
            TableName=self.table_name,
            IndexName=schema.GSI1_NAME,
            KeyConditionExpression="GSI1PK = :pk",
            ExpressionAttributeValues={
                ":pk": {"S": schema.gsi1_pk_parent(self._namespace_id, parent_id)}
            },
        )

        entities = []
        for item in response.get("Items", []):
            entity = self._deserialize_entity(item)
            if entity:
                entities.append(entity)

        return entities

    @clears_rejection_cache
    async def set_parent(
        self,
        entity_id: str,
        parent_id: str | None,
        *,
        principal: str | None = None,
    ) -> int:
        """Move an entity to a new parent, or to no parent (ADR-150).

        Rewrites the entity's META record and its GSI1 parent -> children keys,
        bumping its parent generation, then restamps ``parent_id`` and the
        effective ``cascade`` policy on every bucket the entity owns through
        the ADR-146 cascade fan-out. Whether the entity debits its new parent
        is the same decision as before the move: the per-resource cascade
        policy (ADR-146), falling back to the entity's own ``cascade`` flag,
        which a move does not change. An entity with no parent never cascades.

        Nothing already debited moves: consumption charged to the old parent,
        including by leases open across the move, stays there.

        Idempotent: repeating a move re-runs the fan-out, which is also how a
        move that raised ``FanoutIncomplete`` is finished.

        Args:
            entity_id: Entity to move.
            parent_id: The new parent, which must exist, or None for no parent.
            principal: Caller identity for audit logging.

        Returns:
            Number of bucket items stamped.

        Raises:
            ValidationError: The entity would become its own ancestor, or the
                new parent's chain is deeper than 32 levels.
            EntityNotFoundError: The entity or the new parent does not exist.
            VersionMismatchError: The stack's Lambdas predate parent moves.
            FanoutIncomplete: The META record moved but a bucket write failed
                part-way; re-run the same call to finish.
        """
        validate_identifier(entity_id, "entity_id")
        if parent_id is not None:
            validate_identifier(parent_id, "parent_id")
            if parent_id == entity_id:
                raise ValidationError("parent_id", parent_id, "an entity cannot be its own parent")
        await self._require_parent_move_readers()
        if parent_id is not None:
            await self._check_new_parent(entity_id, parent_id)

        old_parent, entity = await self._write_parent(entity_id, parent_id)

        # This process knows the move: teach the entity cache, and forget the
        # per-resource policies learned under the old parent. The fan-out
        # relearns them for a parent, and with no parent nothing cascades.
        cache_key = (self._namespace_id, entity_id)
        self._cache_owner_from_meta(entity_id, entity)
        for key in [k for k in self._cascade_cache if k[:2] == cache_key]:
            del self._cascade_cache[key]

        details: dict[str, Any] = {
            "old_parent_id": old_parent,
            "parent_id": parent_id,
            "pgen": entity.parent_generation,
        }
        # The move is audited on every path. On the two error paths a failed
        # audit write must not replace the fan-out's exception: the META
        # record has moved, and only FanoutIncomplete tells the caller to
        # re-run the same call to finish the restamp.
        try:
            count = await self._fanout_cascade(entity_id=entity_id)
        except FanoutIncomplete as e:
            await self._audit_after_failed_fanout(
                entity_id, principal, {**details, "buckets_stamped": e.stamped}
            )
            raise
        except Exception:
            await self._audit_after_failed_fanout(
                entity_id, principal, {**details, "buckets_stamped": 0}
            )
            raise
        await self._log_audit_event(
            action=AuditAction.ENTITY_PARENT_CHANGED,
            entity_id=entity_id,
            principal=principal,
            details={**details, "buckets_stamped": count},
        )
        return count

    async def _audit_after_failed_fanout(
        self, entity_id: str, principal: str | None, details: dict[str, Any]
    ) -> None:
        """Audit a move whose fan-out failed, never raising (ADR-150).

        The caller is about to re-raise the fan-out's own exception, which is
        the one that says what to do next. A failed audit write is logged at
        WARNING with the action and the error type — never the entity id,
        routinely an API key — and swallowed.
        """
        try:
            await self._log_audit_event(
                action=AuditAction.ENTITY_PARENT_CHANGED,
                entity_id=entity_id,
                principal=principal,
                details=details,
            )
        except Exception as audit_error:
            logger.warning(
                "audit event %s was not written after an incomplete move (%s)",
                AuditAction.ENTITY_PARENT_CHANGED,
                type(audit_error).__name__,
            )

    async def _require_parent_move_readers(self) -> None:
        """Refuse a move the stack cannot keep (ADR-150).

        The ADR-141 gate at 0.17.0: one strongly consistent ``GetItem`` of the
        version record (1 RCU), then the ``client_min_version`` ratchet to
        0.17.0 the first time, so a client that does not pin its owner stamp on
        the parent generation can no longer open the stack.

        Raises:
            VersionMismatchError: the record is missing, or its
                ``lambda_version`` is unknown or predates parent moves.
        """
        from .version import MIN_READER_VERSION_FOR_PARENT_MOVE, parent_move_refusal

        await self._require_readers(MIN_READER_VERSION_FOR_PARENT_MOVE, parent_move_refusal)

    async def _check_new_parent(self, entity_id: str, parent_id: str) -> None:
        """Refuse a missing parent, or one whose ancestors include the entity (ADR-150).

        Walks the new parent's chain with strongly consistent META reads, one
        per level (D4, D5). A guard against operator error, not a lock: two
        concurrent moves can still build a cycle, which cascade (one hop, #686)
        cannot loop on. A chain deeper than ``_MAX_ANCESTOR_HOPS`` is refused.
        """
        from .exceptions import EntityNotFoundError

        parent = await self.get_entity(parent_id, consistent_read=True)
        if parent is None:
            raise EntityNotFoundError(parent_id)
        cursor = parent.parent_id
        for _hop in range(_MAX_ANCESTOR_HOPS):
            if cursor is None:
                return
            if cursor == entity_id:
                raise ValidationError(
                    "parent_id",
                    parent_id,
                    f"{entity_id} is an ancestor of {parent_id}; the move would make a cycle",
                )
            ancestor = await self.get_entity(cursor, consistent_read=True)
            cursor = ancestor.parent_id if ancestor is not None else None
        if cursor is not None:
            raise ValidationError(
                "parent_id",
                parent_id,
                f"its ancestor chain is deeper than {_MAX_ANCESTOR_HOPS} levels",
            )

    async def _write_parent(
        self, entity_id: str, parent_id: str | None
    ) -> tuple[str | None, Entity]:
        """Point an entity's META record at a new parent and bump its generation (ADR-150).

        One ``UpdateItem``: ``parent_id``, the GSI1 keys (removed for no
        parent), and ``pgen + 1``. ``ALL_OLD`` gives the old parent and
        generation without a read. ``cascade`` is not touched (D3).

        Returns:
            ``(old_parent_id, entity_after_the_move)``.

        Raises:
            EntityNotFoundError: The entity has no META record.
        """
        from .exceptions import EntityNotFoundError

        client = await self._get_client()
        names = {
            "#pid": "parent_id",
            "#g1pk": "GSI1PK",
            "#g1sk": "GSI1SK",
            "#pg": schema.ENTITY_FIELD_PGEN,
        }
        values: dict[str, Any] = {":zero": {"N": "0"}, ":one": {"N": "1"}}
        bump = "#pg = if_not_exists(#pg, :zero) + :one"
        if parent_id is not None:
            update = f"SET #pid = :pid, #g1pk = :g1pk, #g1sk = :g1sk, {bump}"
            values[":pid"] = {"S": parent_id}
            values[":g1pk"] = {"S": schema.gsi1_pk_parent(self._namespace_id, parent_id)}
            values[":g1sk"] = {"S": schema.gsi1_sk_child(entity_id)}
        else:
            update = f"SET #pid = :pid, {bump} REMOVE #g1pk, #g1sk"
            values[":pid"] = {"NULL": True}
        try:
            # Every bucket create holds a `ConditionCheck` on this item in its
            # transaction (ADR-150), so a busy entity's META write meets a
            # transaction conflict; it did not apply and is re-sent (review P2).
            response = await self._update_item_retrying_conflict(
                client,
                TableName=self.table_name,
                Key={
                    "PK": {"S": schema.pk_entity(self._namespace_id, entity_id)},
                    "SK": {"S": schema.sk_meta()},
                },
                UpdateExpression=update,
                ConditionExpression="attribute_exists(PK)",
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
                ReturnValues="ALL_OLD",
            )
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                raise EntityNotFoundError(entity_id) from e
            raise
        old = self._deserialize_entity(response["Attributes"])
        moved = Entity(
            id=old.id,
            name=old.name,
            parent_id=parent_id,
            cascade=old.cascade,
            metadata=old.metadata,
            created_at=old.created_at,
            parent_generation=old.parent_generation + 1,
            incarnation=old.incarnation,
        )
        return old.parent_id, moved

    # -------------------------------------------------------------------------
    # Bucket operations
    # -------------------------------------------------------------------------

    async def get_bucket(
        self,
        entity_id: str,
        resource: str,
        limit_name: str,
        shard_id: int = 0,
    ) -> BucketState | None:
        """Get a single limit's bucket from the composite item."""
        client = await self._get_client()

        response = await client.get_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(self._namespace_id, entity_id, resource, shard_id)},
                "SK": {"S": schema.sk_state()},
            },
        )

        item = response.get("Item")
        if not item:
            return None

        buckets = self._deserialize_composite_bucket(item)
        for b in buckets:
            if b.limit_name == limit_name:
                return b
        return None

    async def _batch_get_all(
        self,
        keys: list[dict[str, Any]],
        *,
        consistent_read: bool = False,
        context: str,
        entity_id: str | None = None,
        resource: str | None = None,
    ) -> list[dict[str, Any]]:
        """BatchGetItem that retries UnprocessedKeys and never returns a partial read.

        DynamoDB may answer a BatchGetItem partially and report the remainder
        in ``UnprocessedKeys`` -- documented behaviour under throttling or
        when the response would exceed 16 MB, not an error, and boto3 does not
        retry it for you. A withheld item is indistinguishable from an absent
        one, so accepting a partial response is silently wrong at every call
        site: the config precedence walk falls through to a more permissive
        level, the ADR-125 disable walk admits a disabled entity, and the
        ``acquire()`` slow path treats a live bucket as new.

        Raises rather than returning a short list when the retry budget runs
        out. For ``acquire()`` paths that routes the decision into the
        existing ``on_unavailable`` handling, which is what it is for.

        Chunking stays with the caller: this handles the unprocessed remainder
        *within* one request, so ``keys`` must already be <= 100 items.

        Args:
            keys: DynamoDB key dicts for a single request (at most 100).
            consistent_read: Passed through to the request.
            context: Short description of the read, used in the error message.
            entity_id: Attached to the raised exception when applicable.
            resource: Attached to the raised exception when applicable.

        Returns:
            Every item that exists among ``keys``, in no particular order.

        Raises:
            RateLimiterUnavailable: Keys remained unprocessed after
                ``_BATCH_GET_MAX_RETRIES`` retries.
        """
        client = await self._get_client()
        items: list[dict[str, Any]] = []
        pending = keys
        attempts = 0
        while pending:
            response = await client.batch_get_item(
                RequestItems={self.table_name: {"Keys": pending, "ConsistentRead": consistent_read}}
            )
            items.extend(response.get("Responses", {}).get(self.table_name, []))

            unprocessed = response.get("UnprocessedKeys", {}).get(self.table_name) or {}
            pending = unprocessed.get("Keys", [])
            if not pending:
                break

            attempts += 1
            if attempts > _BATCH_GET_MAX_RETRIES:
                raise RateLimiterUnavailable(
                    f"Could not read {context}: DynamoDB left {len(pending)} key(s) "
                    f"unprocessed after {_BATCH_GET_MAX_RETRIES} retries",
                    stack_name=self.stack_name,
                    entity_id=entity_id,
                    resource=resource,
                )
            await asyncio.sleep(_BATCH_GET_RETRY_BASE_DELAY * 2 ** (attempts - 1))

        return items

    async def get_buckets(
        self,
        entity_id: str,
        resource: str | None = None,
        shard_id: int = 0,
    ) -> list[BucketState]:
        """Get all buckets for an entity, optionally filtered by resource.

        With pre-shard buckets (v0.9.0+), each item lives on its own partition
        key ``PK={ns}/BUCKET#{id}#{resource}#{shard}``. When resource is
        specified, fetches the single bucket at the given shard_id. When
        resource is None, uses GSI3 (KEYS_ONLY) to discover all bucket PKs,
        then BatchGetItem to fetch full items.

        The internal ``wcu`` infrastructure limit is filtered from the
        returned bucket states.

        Args:
            entity_id: Entity to query buckets for.
            resource: Resource name filter, or None for all resources.
            shard_id: Shard index (used only when resource is specified).

        Returns:
            List of BucketState objects (one per application limit).
        """
        client = await self._get_client()

        if resource:
            # Single composite item for this entity+resource+shard
            response = await client.get_item(
                TableName=self.table_name,
                Key={
                    "PK": {
                        "S": schema.pk_bucket(self._namespace_id, entity_id, resource, shard_id)
                    },
                    "SK": {"S": schema.sk_state()},
                },
            )
            item = response.get("Item")
            if not item:
                return []
            return [
                b
                for b in self._deserialize_composite_bucket(item)
                if b.limit_name != schema.WCU_LIMIT_NAME
            ]

        # Step 1: GSI3 query to discover bucket PKs (KEYS_ONLY projection)
        key_condition = "GSI3PK = :gsi3pk"
        expression_values: dict[str, Any] = {
            ":gsi3pk": {"S": schema.gsi3_pk_entity(self._namespace_id, entity_id)},
        }

        response = await client.query(
            TableName=self.table_name,
            IndexName="GSI3",
            KeyConditionExpression=key_condition,
            ExpressionAttributeValues=expression_values,
        )

        gsi3_items = response.get("Items", [])
        if not gsi3_items:
            return []

        # Step 2: BatchGetItem to fetch full items from main table
        request_keys = [{"PK": item["PK"], "SK": item["SK"]} for item in gsi3_items]

        buckets: list[BucketState] = []
        for i in range(0, len(request_keys), 100):
            chunk = request_keys[i : i + 100]
            full_items = await self._batch_get_all(
                chunk,
                context=f"buckets for entity {entity_id!r}",
                entity_id=entity_id,
            )
            for full_item in full_items:
                buckets.extend(self._deserialize_composite_bucket(full_item))
        return [b for b in buckets if b.limit_name != schema.WCU_LIMIT_NAME]

    async def get_bucket_shards(self, entity_id: str, resource: str) -> list[BucketState]:
        """Every shard of one (entity, resource), including one created just now (#791).

        The read behind ``RateLimiter.check_availability()``. Discovers the
        shards through GSI3, scoped to the resource (``GSI3SK begins_with
        BUCKET#{resource}#``), and always adds shard 0's key to the
        ``BatchGetItem``: a GSI is eventually consistent, so the bucket an
        ``acquire()`` created milliseconds earlier can be missing from the
        index, and "no bucket" reads as full capacity. The ``BatchGetItem`` is
        strongly consistent, so a caller reads its own writes.

        Slots below shard 0's stored ``shard_count`` are **not** probed by key
        (``reset_bucket`` / ``top_up`` do, ADR-149): shards are created lazily,
        so a sharded entity usually has slots that do not exist yet, and every
        call would pay a second round trip and a read per absent slot. A
        just-created shard N>0 the index has not listed yet is left out of the
        sum, which under-reports by at most that shard's balance and never
        reports more than the entity holds.

        Cost: 1 GSI3 KEYS_ONLY Query + 1 strongly consistent ``BatchGetItem``
        of the listed shards plus shard 0 (1 RCU per item up to 4 KB; shard 0
        is read even when it does not exist).

        The internal ``wcu`` infrastructure limit is filtered out.

        Args:
            entity_id: Entity owning the bucket.
            resource: Resource name.

        Returns:
            One BucketState per application limit per existing shard.
        """
        raw = await self._read_shard_items(entity_id, resource, probe_below_count=False)
        return [
            bucket
            for _, item in sorted(raw.items())
            for bucket in self._deserialize_composite_bucket(item)
            if bucket.limit_name != schema.WCU_LIMIT_NAME
        ]

    async def sibling_shard_count(self, entity_id: str, resource: str) -> int | None:
        """The shard count another shard of one (entity, resource) stores, or None.

        Asked before the slow path creates shard 0 full (ADR-156): a missing
        shard 0 starts full only when no shard of its bucket exists. A shard
        swept by its TTL while a sibling lives would otherwise come back full,
        at the count of a client that knows of no other shard, and claim a
        whole capacity beside the sibling's share (1496 admitted against 1000).
        GSI3 lists the bucket's shards; the highest one's stored count (and
        bucket generation, which a shard 0 created now will carry) is read
        strongly consistent, and a count that slot's id implies is the floor.

        Cost: 1 GSI3 KEYS_ONLY Query (0.5 RCU), plus a projected strongly
        consistent ``GetItem`` (1 RCU) when a sibling exists.
        """
        pks = await self._discover_entity_bucket_pks(entity_id, resource)
        siblings = sorted({schema.parse_bucket_pk(pk)[3] for pk in pks} - {0})
        if not siblings:
            return None
        highest = siblings[-1]
        client = await self._get_client()
        response = await client.get_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(self._namespace_id, entity_id, resource, highest)},
                "SK": {"S": schema.sk_state()},
            },
            ProjectionExpression="shard_count, #sgen",
            ExpressionAttributeNames={"#sgen": schema.BUCKET_FIELD_SGEN},
            ConsistentRead=True,
        )
        item = response.get("Item", {})
        stored = int(item.get("shard_count", {}).get("N", "1"))
        # A shard 0 created beside siblings joins their generation (ADR-157): it
        # must never open one older than the bucket's, which strands clients.
        self.learn_created_generation(entity_id, resource, _stamped_sgen(item))
        # Shard `i` exists only at a count above `i`, a power of two.
        return max(stored, 1 << highest.bit_length())

    async def batch_get_buckets(
        self,
        keys: list[tuple[str, str, int]],
    ) -> dict[tuple[str, str, str], BucketState]:
        """
        Batch get composite buckets in a single DynamoDB call.

        With composite items, each (entity_id, resource, shard) is a single
        DynamoDB item containing all limits. Returns individual BucketStates
        keyed by (entity_id, resource, limit_name) for backward compatibility.

        Args:
            keys: List of (entity_id, resource, shard_id) tuples. The shard
                is the one the acquire selected (issue #439); it is never
                assumed to be 0.

        Returns:
            Dict mapping (entity_id, resource, limit_name) to BucketState.
            Missing composite items are not included in the result.

        Note:
            DynamoDB BatchGetItem supports up to 100 items per request.
            For larger batches, this method automatically chunks the requests.
        """
        if not keys:
            return {}

        result: dict[tuple[str, str, str], BucketState] = {}

        # Build request keys (deduplicate)
        unique_keys = list(set(keys))

        # BatchGetItem supports max 100 items per request
        for i in range(0, len(unique_keys), 100):
            chunk = unique_keys[i : i + 100]

            request_keys = [
                {
                    "PK": {
                        "S": schema.pk_bucket(self._namespace_id, entity_id, resource, shard_id)
                    },
                    "SK": {"S": schema.sk_state()},
                }
                for entity_id, resource, shard_id in chunk
            ]

            items = await self._batch_get_all(request_keys, context="rate limit buckets")

            # Process responses — each item is a composite bucket
            for item in items:
                buckets = self._deserialize_composite_bucket(item)
                for bucket in buckets:
                    key = (bucket.entity_id, bucket.resource, bucket.limit_name)
                    result[key] = bucket

        return result

    async def batch_get_entity_and_buckets(
        self,
        entity_id: str,
        bucket_keys: list[tuple[str, str, int]],
    ) -> tuple[Entity | None, dict[tuple[str, str, str], BucketState]]:
        """
        Fetch entity metadata and composite buckets in a single BatchGetItem.

        With composite items, each (entity_id, resource, shard) is a single
        DynamoDB item. Includes the entity's #META record alongside bucket
        records to avoid a separate get_entity() round trip.

        Args:
            entity_id: Entity whose META record to include
            bucket_keys: List of (entity_id, resource, shard_id) for composite
                buckets — the shard the acquire selected (issue #439)

        Returns:
            Tuple of (entity_or_none, bucket_dict) where bucket_dict maps
            (entity_id, resource, limit_name) to BucketState.

        Note:
            DynamoDB BatchGetItem supports up to 100 items per request.
            The META key counts toward that limit.
        """
        # Build all keys: META key + composite bucket keys
        meta_key = {
            "PK": {"S": schema.pk_entity(self._namespace_id, entity_id)},
            "SK": {"S": schema.sk_meta()},
        }

        request_keys = [meta_key]
        unique_bucket_keys = list(set(bucket_keys))
        for eid, resource, shard_id in unique_bucket_keys:
            request_keys.append(
                {
                    "PK": {"S": schema.pk_bucket(self._namespace_id, eid, resource, shard_id)},
                    "SK": {"S": schema.sk_state()},
                }
            )

        entity: Entity | None = None
        buckets: dict[tuple[str, str, str], BucketState] = {}

        # BatchGetItem in chunks of 100
        for i in range(0, len(request_keys), 100):
            chunk = request_keys[i : i + 100]

            items = await self._batch_get_all(
                chunk,
                context=f"entity {entity_id!r} and its buckets",
                entity_id=entity_id,
            )
            for item in items:
                sk = item.get("SK", {}).get("S", "")
                if sk == schema.sk_meta():
                    entity = self._deserialize_entity(item)
                elif sk == schema.sk_state():
                    for bucket in self._deserialize_composite_bucket(item):
                        key = (bucket.entity_id, bucket.resource, bucket.limit_name)
                        buckets[key] = bucket

        # Populate entity cache transparently (issue #318)
        cache_key = (self._namespace_id, entity_id)
        existing_shards = self._entity_cache.get(cache_key, (False, None, {}))[2]
        if entity is not None:
            self._cache_owner_from_meta(entity_id, entity)
        else:
            self._entity_cache[cache_key] = (False, None, existing_shards)
        return entity, buckets

    async def batch_get_configs(
        self,
        keys: list[tuple[str, str]],
        disabled_out: dict[tuple[str, str], bool | str | None] | None = None,
        cascade_out: dict[tuple[str, str], bool | str | None] | None = None,
    ) -> dict[tuple[str, str], tuple[list[Limit], OnUnavailableAction | None]]:
        """
        Batch get config items in a single DynamoDB call.

        Fetches config records (entity, resource, system level) in a single
        BatchGetItem request and returns deserialized limits.

        Args:
            keys: List of (PK, SK) tuples identifying config items
            disabled_out: Optional dict to receive the tri-state `disabled`
                value of every key actually requested here, so a caller that
                also needs the disable walk can reuse this read instead of
                issuing an identical second BatchGetItem (ADR-125). Keys that
                resolve to no item are recorded as None ("no explicit value"),
                which is exactly what the walk needs — a requested-but-absent
                level is still a *fresh* answer. Only keys present in this dict
                may be reused; anything served from the config cache must not
                be, since caching the gate would let a first acquire with no
                bucket yet be admitted to a disabled resource permanently.
            cascade_out: The same, for the tri-state cascade policy (ADR-146),
                and for the same reason: a bucket created from a stale cached
                policy and then only ever hit on the fast path keeps it.

        Returns:
            Dict mapping (PK, SK) to (limits, on_unavailable) tuples.
            on_unavailable is extracted from system config items (None for others).
            Missing items are not included in the result.

        Note:
            DynamoDB BatchGetItem supports up to 100 items per request.
            For larger batches, this method automatically chunks the requests.
            Uses eventually consistent reads (0.5 RCU per item).
        """
        if not keys:
            return {}

        result: dict[tuple[str, str], tuple[list[Limit], OnUnavailableAction | None]] = {}

        # Deduplicate keys
        unique_keys = list(set(keys))

        # BatchGetItem supports max 100 items per request
        for i in range(0, len(unique_keys), 100):
            chunk = unique_keys[i : i + 100]

            request_keys = [
                {
                    "PK": {"S": pk},
                    "SK": {"S": sk},
                }
                for pk, sk in chunk
            ]

            items = await self._batch_get_all(request_keys, context="limit configuration")

            # _batch_get_all never returns a partial read, so every key in this
            # chunk was genuinely read and each one gets a fresh `disabled`
            # answer — absent item included (None = no explicit value at that
            # level).
            if disabled_out is not None:
                for pk, sk in chunk:
                    disabled_out[(pk, sk)] = None
            if cascade_out is not None:
                for pk, sk in chunk:
                    cascade_out[(pk, sk)] = None

            # Process responses: deserialize each item
            for item in items:
                pk = item.get("PK", {}).get("S", "")
                sk = item.get("SK", {}).get("S", "")
                if pk and sk:
                    limits = self._deserialize_composite_limits(item)
                    ou_attr = item.get("on_unavailable", {})
                    ou_str = ou_attr.get("S") if ou_attr else None
                    on_unavailable: OnUnavailableAction | None = (
                        cast(OnUnavailableAction, ou_str) if ou_str else None
                    )
                    result[(pk, sk)] = (limits, on_unavailable)
                    if disabled_out is not None:
                        disabled_out[(pk, sk)] = schema.decode_disabled(item)
                    if cascade_out is not None:
                        cascade_out[(pk, sk)] = schema.decode_cascade(item)

        return result

    async def get_or_create_bucket(
        self,
        entity_id: str,
        resource: str,
        limit: Limit,
    ) -> BucketState:
        """
        Get an existing bucket or create a new one with the given limit.

        If the bucket exists, it is returned. If not, a new bucket is created
        with capacity set to the limit's capacity.

        Args:
            entity_id: Entity owning the bucket
            resource: Resource name (e.g., "gpt-4")
            limit: Limit configuration for the bucket

        Returns:
            Existing or newly created BucketState
        """
        existing = await self.get_bucket(entity_id, resource, limit.name)
        if existing is not None:
            return existing

        # Create new bucket at full capacity
        now_ms = self._now_ms()
        state = BucketState(
            entity_id=entity_id,
            resource=resource,
            limit_name=limit.name,
            tokens_milli=limit.capacity * 1000,
            last_refill_ms=now_ms,
            capacity_milli=limit.capacity * 1000,
            refill_amount_milli=limit.refill_amount * 1000,
            refill_period_ms=limit.refill_period_seconds * 1000,
            total_consumed_milli=0,
        )

        # Write bucket to DynamoDB
        put_item = self.build_bucket_put_item(state)
        await self.transact_write([put_item])

        return state

    def build_bucket_put_item(
        self,
        state: BucketState,
        ttl_seconds: int = 86400,
    ) -> dict[str, Any]:
        """Build a PutItem for a composite bucket (for use in transactions).

        Wraps build_composite_create for backward compatibility with protocol.
        """
        now_ms = self._now_ms()
        return self.build_composite_create(
            entity_id=state.entity_id,
            resource=state.resource,
            states=[state],
            now_ms=now_ms,
            ttl_seconds=ttl_seconds,
        )

    def build_bucket_update_item(
        self,
        entity_id: str,
        resource: str,
        limit_name: str,
        new_tokens_milli: int,
        new_last_refill_ms: int,
        expected_tokens_milli: int | None = None,
        shard_id: int = 0,
    ) -> dict[str, Any]:
        """Build an UpdateItem for a single limit in a composite bucket.

        Legacy method — prefer build_composite_normal/retry/adjust for
        composite writes. This updates one limit's tk within the composite item.
        """
        tk_attr = schema.bucket_attr(limit_name, schema.BUCKET_FIELD_TK)
        update: dict[str, dict[str, Any]] = {
            "Update": {
                "TableName": self.table_name,
                "Key": {
                    "PK": {
                        "S": schema.pk_bucket(self._namespace_id, entity_id, resource, shard_id)
                    },
                    "SK": {"S": schema.sk_state()},
                },
                "UpdateExpression": "SET #tokens = :tokens, #refill = :refill",
                "ExpressionAttributeNames": {
                    "#tokens": tk_attr,
                    "#refill": schema.BUCKET_FIELD_RF,
                },
                "ExpressionAttributeValues": {
                    ":tokens": {"N": str(new_tokens_milli)},
                    ":refill": {"N": str(new_last_refill_ms)},
                },
            }
        }

        # Add optimistic locking condition if provided
        if expected_tokens_milli is not None:
            update["Update"]["ConditionExpression"] = "#tokens = :expected"
            update["Update"]["ExpressionAttributeValues"][":expected"] = {
                "N": str(expected_tokens_milli)
            }

        return update

    # -------------------------------------------------------------------------
    # Composite bucket write paths (ADR-114, ADR-115)
    # -------------------------------------------------------------------------

    @staticmethod
    def _encode_one_tuple(
        named_schedules: list[tuple[str, tuple[schedule.ScheduleEntry, ...]]],
        encoder: Callable[[tuple[schedule.ScheduleEntry, ...]], tuple[str, str | None]],
    ) -> tuple[str, dict[str, str]] | None:
        """§4.1's item-level default plus per-limit overrides, for one tuple.

        Returns ``(default_compact, overrides)``, where ``overrides`` names
        only the limits whose encoding differs from the default, or ``None``
        when no limit on the item carries this kind of schedule. The timezone
        is resolved once for the whole item by the caller, not here.

        A limit with **no** schedule of this kind is an override too, spelled
        ``schema.BUCKET_SCHED_NONE`` (#541). Absence still means "inherit the
        item default", which is what keeps a shared schedule down to one
        attribute — but it can no longer *also* mean "unscheduled", because
        both readings applied to the same byte pattern and every reader picked
        the wrong one. The contamination ran both ways on a mixed item: a rate
        limit acquired the quota's midnight reset, and the quota acquired the
        rate limit's ``0.5x`` window.
        """
        scheduled = [(name, encoder(sched)[0]) for name, sched in named_schedules if sched]
        if not scheduled:
            return None
        # Order decides the item-level default, as it always has: a different
        # pick would relabel which limits need an override.
        default_compact = scheduled[0][1]
        encodings = dict(scheduled)
        overrides = {}
        for name, _sched in named_schedules:
            compact = encodings.get(name, schema.BUCKET_SCHED_NONE)
            if compact != default_compact:
                overrides[name] = compact
        return default_compact, overrides

    @classmethod
    def _encode_item_schedules(
        cls,
        named: list[
            tuple[str, tuple[schedule.ScheduleEntry, ...], tuple[schedule.ScheduleEntry, ...]]
        ],
    ) -> tuple[str, tuple[str, dict[str, str]] | None, tuple[str, dict[str, str]] | None] | None:
        """Encode **both** schedule tuples for one bucket item, under one zone.

        One encoder for both writers of these attributes — the bucket-create
        stamp (`_stamp_schedule`) and the `set_limits` fan-out
        (`_build_bucket_param_update`). They write into different shapes (a
        PutItem's item map vs an UpdateExpression's SET parts), but the
        *semantics* must not diverge: which schedule becomes the item-level
        default, which limits get an override, and what counts as a timezone
        conflict.

        The two tuples are resolved **together** rather than by two independent
        calls, because `sched_tz` is a single item-level attribute they share
        (§4.1). Two calls would each be internally consistent and jointly
        wrong — and on the fan-out, one of them would `SET` the attribute while
        the other `REMOVE`d it in the same expression, which is the #488
        `ValidationException`.

        Args:
            named: ``(limit_name, schedule, reset_schedule)`` for every limit
                on the item, scheduled or not. Order decides the item-level
                default, independently per tuple.

        Returns:
            ``(tz, param, reset)`` where each of ``param``/``reset`` is
            ``(default_compact, overrides)`` or ``None`` when no limit carries
            that kind. ``None`` overall when nothing on the item is scheduled
            at all — in which case there is no timezone to report either.

        Raises:
            ValueError: The scheduled limits disagree on a timezone. It is
                hoisted to a single item-level ``sched_tz``, so an item cannot
                carry two. ``set_limits()`` rejects this at config-write time
                (``hoisted_schedule_timezone``); the check is repeated here
                because an ``acquire(limits=[...])`` override reaches a bucket
                create without ever passing through a config write, and
                silently keeping the first limit's zone would reinterpret the
                second limit's cron in the wrong one.
        """
        zones = {
            entry.tz for _name, sched, reset in named for entry in (*(sched or ()), *(reset or ()))
        }
        if len(zones) > 1:
            raise ValueError(
                f"all scheduled limits on one bucket item must share a timezone, got "
                f"{sorted(zones)}. The timezone is stored once per item as "
                f"`sched_tz`, not per limit."
            )
        if not zones:
            return None

        param = cls._encode_one_tuple(
            [(name, sched or ()) for name, sched, _reset in named], schedule.encode
        )
        reset = cls._encode_one_tuple(
            [(name, reset or ()) for name, _sched, reset in named], schedule.encode_reset
        )
        return zones.pop(), param, reset

    def _stamp_schedule(self, item: dict[str, Any], states: list[BucketState]) -> None:
        """Write ``sched`` / ``rsched`` / ``sched_tz`` / overrides onto a new item.

        A fresh item carries no stale override to strip, so this is the SET
        half of what `_build_bucket_param_update` does; both go through
        `_encode_item_schedules` so the two cannot drift.
        """
        encoded = self._encode_item_schedules(
            [(s.limit_name, s.sched, s.reset_sched) for s in states]
        )
        if encoded is None:
            return
        tz, param, reset = encoded
        item[schema.BUCKET_FIELD_SCHED_TZ] = {"S": tz}
        for field, part in (
            (schema.BUCKET_FIELD_SCHED, param),
            (schema.BUCKET_FIELD_RSCHED, reset),
        ):
            if part is None:
                continue
            default_compact, overrides = part
            item[field] = {"S": default_compact}
            for name, compact in overrides.items():
                item[schema.bucket_attr(name, field)] = {"S": compact}

    @staticmethod
    def _limit_item_attrs(
        state: BucketState, *, include_window: bool = True
    ) -> dict[str, dict[str, Any]]:
        """The per-limit attributes a bucket item carries for one limit.

        ``{field: AttributeValue}`` for ``tk``, ``cp``, ``ra``, ``rp`` and
        ``tc``, plus the ADR-139 ``rsa`` / ``ws`` pair when the limit has a
        duration window, and the window-applied marker ``wa = ws`` beside
        ``ws`` (#640): a limit brought into existence starts with the balance
        of the window it is created in, opened or joined. The single source
        for both writers that bring a limit into existence on an item:
        :meth:`build_composite_create` (a new item) and the seed branch of
        :meth:`build_composite_normal` / :meth:`build_composite_retry` (a limit
        missing from an existing item, #633). Two copies would drift, and a
        drifted seed is a limit whose balance the next reader interprets
        against the wrong parameters.

        ``cp``/``ra``/``rp`` are the undivided base (#222 §2.1); only ``tk`` is
        the per-shard, schedule-effective balance. ``rsa`` is entity-wide and
        never divided.

        Args:
            state: The limit's bucket state, balance already materialised.
            include_window: Emit ``rsa``/``ws``/``wa``. The normal write path
                stamps those through its ``windows`` and ``applied_windows``
                arguments instead, so that one expression never SETs the same
                path twice.
        """
        tc = state.total_consumed_milli if state.total_consumed_milli is not None else 0
        # A dripping limit holding a fill instant is stored as one, in place
        # of `tk` (ADR-154, #818).
        balance = (
            (schema.BUCKET_FIELD_TK, state.tokens_milli)
            if state.fill_instant is None
            else (schema.BUCKET_FIELD_FI, state.fill_instant)
        )
        attrs: dict[str, dict[str, Any]] = {
            balance[0]: {"N": str(balance[1])},
            schema.BUCKET_FIELD_CP: {"N": str(state.capacity_milli)},
            schema.BUCKET_FIELD_RA: {"N": str(state.refill_amount_milli)},
            schema.BUCKET_FIELD_RP: {"N": str(state.refill_period_ms)},
            schema.BUCKET_FIELD_TC: {"N": str(tc)},
        }
        if state.grant_count is not None:
            attrs[schema.BUCKET_FIELD_GC] = {"N": str(state.grant_count)}
        # #467: a soft limit is born soft. Taken from config read uncached on
        # this pass (ADR-151 §6.2), never from the config cache, and stamped
        # as a deadline at most T after that read (decision 8): a stale soft
        # stamp admits without limit for as long as it stands. A soft limit
        # with no deadline (an `acquire(limits=...)` override) is not stamped.
        if state.soft and state.soft_until_ms is not None:
            attrs[schema.BUCKET_FIELD_SOFT] = {"N": str(state.soft_until_ms)}
        if state.topped_up_milli:
            # ADR-149: only a top-up into a bucket that did not exist yet
            # creates one carrying it (`Repository.top_up`, D5).
            attrs[schema.BUCKET_FIELD_TU] = {"N": str(state.topped_up_milli)}
        if include_window:
            if state.reset_after_seconds is not None:
                attrs[schema.BUCKET_FIELD_RSA] = {"N": str(state.reset_after_seconds)}
            if state.window_start_ms is not None:
                attrs[schema.BUCKET_FIELD_WS] = {"N": str(state.window_start_ms)}
                attrs[schema.BUCKET_FIELD_WA] = {"N": str(state.window_start_ms)}
        return attrs

    @staticmethod
    def _explicit_schedule_attrs(state: BucketState) -> tuple[str | None, dict[str, str]]:
        """A seeded limit's own schedule overrides, spelled out (#633, #541).

        A limit added to an existing item cannot rely on the item-level
        ``sched`` / ``rsched`` default: that default was chosen for the limits
        already on the item, and absence of an override means "inherit it". So
        the seed writes **both** overrides explicitly — the limit's own compact
        encoding, or ``schema.BUCKET_SCHED_NONE`` when it has none of that kind
        — and the item default can never leak onto it.

        Returns:
            ``(tz, {field: compact})``: the zone the limit's schedules are
            written in, or ``None`` when it has none, and one entry per field
            (``sched`` and ``rsched``).
        """
        return schema.explicit_schedule_overrides(state.sched, state.reset_sched)

    def build_owner_check(
        self, entity_id: str, *, exists: bool, pgen: int | None, pinc: str | None
    ) -> dict[str, Any]:
        """Build the ``ConditionCheck`` that pins a bucket create to its owner's META (ADR-150).

        Rides in the create's own transaction: the owner's META must still
        hold the parent generation and incarnation the create read (or still
        be absent, when the read found none), so a move landing between the
        read and the create cancels it instead of leaving the old parent on a
        new bucket. Needs ``dynamodb:ConditionCheckItem``. Writes nothing.

        Args:
            entity_id: The owner whose bucket the transaction creates.
            exists: Whether the create's read found the owner's META.
            pgen: The parent generation that read returned.
            pinc: The incarnation that read returned.
        """
        expression, names, values = schema.owner_meta_condition(exists=exists, pgen=pgen, pinc=pinc)
        check: dict[str, Any] = {
            "TableName": self.table_name,
            "Key": {
                "PK": {"S": schema.pk_entity(self._namespace_id, entity_id)},
                "SK": {"S": schema.sk_meta()},
            },
            "ConditionExpression": expression,
        }
        if names:
            check["ExpressionAttributeNames"] = names
        if values:
            check["ExpressionAttributeValues"] = {
                token: {"N": str(value)} if isinstance(value, int) else {"S": value}
                for token, value in values.items()
            }
        return {"ConditionCheck": check}

    def build_shard_guard(
        self, entity_id: str, resource: str, shard_id: int, now_ms: int
    ) -> dict[str, Any]:
        """A ``ConditionCheck`` on shard 0 for a create of shard ``shard_id`` (ADR-157).

        Rides in the create's own transaction: shard 0 must still hold a count
        above ``shard_id`` at the generation this process knows, so a collapse
        landing since the count was learned cancels the create instead of
        recreating a drained shard. Needs ``dynamodb:ConditionCheckItem``.
        Writes nothing.
        """
        known = self._bucket_generations.get((self._namespace_id, entity_id, resource), 0)
        expression, names, values = schema.shard_guard_condition(shard_id, known, now_ms)
        return {
            "ConditionCheck": {
                "TableName": self.table_name,
                "Key": {
                    "PK": {"S": schema.pk_bucket(self._namespace_id, entity_id, resource, 0)},
                    "SK": {"S": schema.sk_state()},
                },
                "ConditionExpression": expression,
                "ExpressionAttributeNames": names,
                "ExpressionAttributeValues": values,
            }
        }

    async def _read_shard_0_stamp(self, entity_id: str, resource: str) -> tuple[int, int] | None:
        """Shard 0's stored ``(shard_count, generation)``, or None when it does not exist.

        One strongly consistent, projected ``GetItem`` (1 RCU).
        """
        client = await self._get_client()
        response = await client.get_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(self._namespace_id, entity_id, resource, 0)},
                "SK": {"S": schema.sk_state()},
            },
            ProjectionExpression="shard_count, #g",
            ExpressionAttributeNames={"#g": schema.BUCKET_FIELD_SGEN},
            ConsistentRead=True,
        )
        item = response.get("Item")
        if not item:
            return None
        return int(item.get("shard_count", {}).get("N", "1")), _stamped_sgen(item)

    async def refresh_bucket_generation(self, entity_id: str, resource: str) -> int:
        """Re-read shard 0 and settle the cached count and generation on it (ADR-157).

        A guard cancelled a create, or a sibling disagreed with the generation
        known, so what this process knew may be wrong, including a generation
        ahead of a re-created shard 0: the answer replaces the cached
        generation and count, whatever their order. Shard 0 absent means no
        count to trust: the cache falls back to one shard, so the re-plan
        targets shard 0. One answer changes nothing (#882,
        :meth:`_settle_bucket_generation`): one that arrives after this
        process learned another generation or count for the bucket.

        Cost: one strongly consistent, projected ``GetItem`` (1 RCU).

        Returns:
            The shard count now cached.
        """
        held = self._cached_bucket(entity_id, resource)
        stamp = await self._read_shard_0_stamp(entity_id, resource)
        return self._settle_bucket_generation(entity_id, resource, held, stamp)

    def _settle_bucket_generation(
        self,
        entity_id: str,
        resource: str,
        held: tuple[int | None, int],
        stamp: tuple[int, int] | None,
    ) -> int:
        """Take a strongly consistent answer of shard 0 into the cache (ADR-157, #882).

        ``held`` is what the cache held for the bucket when the read was sent
        (:meth:`_cached_bucket`), ``stamp`` shard 0's ``(shard_count,
        generation)`` or None when it does not exist. One rule for every such
        read (the refresh, the quota planner's settled read):

        - the cache no longer holds ``held``: another task learned a
          generation or a count while the read was in flight, from a write or
          a later read, so this answer is the one out of date (a collapse or
          a doubling landed in between) and nothing is changed;
        - otherwise the answer replaces the cached generation and count, a
          missing shard 0 included (one shard, generation 0). Shard 0 owns
          the count (#877): no shard is created above the one it stores, so a
          higher count kept from an image, or from the bucket an unstamped
          shard 0 replaced, made every draw above it the contended 429.

        Returns:
            The shard count now cached.
        """
        if self._cached_bucket(entity_id, resource) != held:
            return self._cached_shard_count(entity_id, resource)
        count, generation = stamp or (1, 0)
        return self._adopt_bucket_generation(entity_id, resource, count, generation)

    def _cached_bucket(self, entity_id: str, resource: str) -> tuple[int | None, int]:
        """The ``(generation, shard_count)`` cached for a bucket: None and 1 when unknown."""
        return (
            self._bucket_generations.get((self._namespace_id, entity_id, resource)),
            self._cached_shard_count(entity_id, resource),
        )

    def _cached_shard_count(self, entity_id: str, resource: str) -> int:
        """The shard count cached for a bucket; 1 when none is."""
        entry = self._entity_cache.get((self._namespace_id, entity_id))
        return entry[2].get(resource, 1) if entry is not None else 1

    def _adopt_bucket_generation(
        self, entity_id: str, resource: str, count: int, generation: int
    ) -> int:
        """Make a count and generation read strongly consistent off shard 0 the cached truth."""
        self._bucket_generations[(self._namespace_id, entity_id, resource)] = generation
        entry = self._entity_cache.get((self._namespace_id, entity_id))
        if entry is not None:
            shards = dict(entry[2])
            shards[resource] = count
            self._entity_cache[(self._namespace_id, entity_id)] = (entry[0], entry[1], shards)
        self._rejection_cache.forget_bucket(self._namespace_id, entity_id, resource)
        self._fill_images.forget_bucket(self._namespace_id, entity_id, resource)
        return count

    async def learn_bucket_generation(self, entity_id: str, resource: str) -> None:
        """Ask shard 0 for a generation this process has never learned (ADR-157, #858).

        The answer is settled like every strongly consistent read of shard 0
        (:meth:`_settle_bucket_generation`): a process that knows no
        generation takes shard 0's count with it, since a count it cached
        without one may be a predecessor's (a collapse it never saw). Shard 0
        absent records generation 0 and leaves the cached count alone:
        nothing this process knew has been shown wrong.

        Cost: one strongly consistent, projected ``GetItem`` (1 RCU).
        """
        key = (self._namespace_id, entity_id, resource)
        held = self._cached_bucket(entity_id, resource)
        stamp = await self._read_shard_0_stamp(entity_id, resource)
        if stamp is None:
            self._bucket_generations.setdefault(key, 0)
            return
        self._settle_bucket_generation(entity_id, resource, held, stamp)

    def learn_created_generation(self, entity_id: str, resource: str, sgen: int) -> None:
        """Record the generation a landed create stamped (ADR-157); never lowers one known."""
        key = (self._namespace_id, entity_id, resource)
        if sgen > self._bucket_generations.get(key, -1):
            self._bucket_generations[key] = sgen

    def create_generation(
        self, entity_id: str, resource: str, shard_id: int, now_ms: int, *, created_empty: bool
    ) -> int | None:
        """The bucket generation a shard create stamps (ADR-157), or None for none.

        A shard 0 that starts a bucket (created full: no other shard exists)
        opens a generation at ``now_ms``. Any other shard joins the generation
        this process knows for the bucket; a shard 0 created beside siblings
        stamps the generation learned from them (``sibling_shard_count``), or
        none, which reads as generation 0 and so can never make clients forget
        the siblings' count.
        """
        if shard_id == 0 and not created_empty:
            return now_ms
        known = self._bucket_generations.get((self._namespace_id, entity_id, resource), 0)
        return known if known > 0 else None

    def build_composite_create(
        self,
        entity_id: str,
        resource: str,
        states: list[BucketState],
        now_ms: int,
        ttl_seconds: int | None = 86400,
        cascade: bool = False,
        parent_id: str | None = None,
        shard_id: int = 0,
        shard_count: int = 1,
        vu: int | None = None,
        rf_ms: int | None = None,
        bypass_until_ms: int | None = None,
        pgen: int | None = None,
        pinc: str | None = None,
        sgen: int | None = None,
    ) -> dict[str, Any]:
        """Build a PutItem for creating a new composite bucket.

        Used on first acquire for an entity+resource. Condition ensures no
        concurrent creation race (attribute_not_exists).

        Args:
            entity_id: Entity owning the bucket
            resource: Resource name
            states: BucketState objects for each limit
            now_ms: Current timestamp in milliseconds
            ttl_seconds: TTL in seconds from now, or None to omit TTL
            cascade: Whether the entity has cascade enabled
            parent_id: The entity's parent_id (if any)
            shard_id: Shard index for this bucket (default 0)
            shard_count: Total number of shards (default 1)
            vu: Valid-until stamp in epoch ms (#222 §2.1) — the earliest
                instant at which any limit on this item changes effective
                params. ``None`` omits the attribute, which the fast path
                reads as "no schedule, never expires".
            rf_ms: The ``rf`` to stamp, when the caller has clamped it above
                ``now_ms`` so that ``rf`` never sits below a window start the
                item carries (ADR-140). ``None`` stamps ``now_ms``.
            bypass_until_ms: Stamp the item ``bypass`` with this deadline
                (#311, ADR-151 decision 8): created by a bypassed acquire,
                from config read uncached on that pass. None stamps nothing.
            pgen: The owner's parent generation, read from its META with
                ``cascade`` / ``parent_id`` (ADR-150), or ``None`` when those
                did not come from the owner's META. A ``Put`` cannot pin it
                (no item exists to compare with); a create that read META
                before a move is the ADR-125 two-pass race, which the move's
                second fan-out pass restamps with the higher generation.
            pinc: The owner's incarnation, read with ``pgen`` (ADR-150), or
                ``None`` to stamp none.
        """
        item: dict[str, Any] = {
            "PK": {"S": schema.pk_bucket(self._namespace_id, entity_id, resource, shard_id)},
            "SK": {"S": schema.sk_state()},
            "entity_id": {"S": entity_id},
            "resource": {"S": resource},
            schema.BUCKET_FIELD_RF: {"N": str(now_ms if rf_ms is None else rf_ms)},
            "GSI2PK": {"S": schema.gsi2_pk_resource(self._namespace_id, resource)},
            "GSI2SK": {"S": schema.gsi2_sk_bucket(entity_id, shard_id)},
            "cascade": {"BOOL": cascade},
            # GSI3: bucket discovery by entity
            "GSI3PK": {"S": schema.gsi3_pk_entity(self._namespace_id, entity_id)},
            "GSI3SK": {"S": schema.gsi3_sk_bucket(resource, shard_id)},
            # GSI4: namespace-scoped item discovery
            "GSI4PK": {"S": self._namespace_id},
            "GSI4SK": {"S": schema.gsi4_sk_bucket(entity_id, resource, shard_id)},
            "shard_count": {"N": str(shard_count)},
        }
        if parent_id is not None:
            item["parent_id"] = {"S": parent_id}
        if pgen is not None:
            item[schema.BUCKET_FIELD_PGEN] = {"N": str(pgen)}
        if pinc is not None:
            item[schema.BUCKET_FIELD_PINC] = {"S": pinc}
        if sgen is None and shard_id:
            # A sibling always joins the generation this process knows (#858):
            # one stamped with none would disagree with shard 0 and be refused.
            sgen = self.create_generation(entity_id, resource, shard_id, now_ms, created_empty=True)
        if sgen is not None:
            item[schema.BUCKET_FIELD_SGEN] = {"N": str(sgen)}
        # Only add TTL if specified (None means no TTL for entity-level config)
        if ttl_seconds is not None:
            item["ttl"] = {"N": str(schema.calculate_ttl(now_ms, ttl_seconds))}

        if vu is not None:
            item[schema.BUCKET_FIELD_VU] = {"N": str(vu)}
        if bypass_until_ms is not None:
            item[schema.BUCKET_FIELD_BYPASS] = {"N": str(bypass_until_ms)}

        # Both schedules are stamped at bucket creation and re-stamped by the
        # `set_limits` fan-out (§2.2). Without it here, a bucket first seen by
        # the slow path inside a `0.5x` window would reach the aggregator
        # carrying `vu` but no `sched`: the aggregator reads the item and
        # nothing else, so it would refill toward the *base* ceiling and the
        # fast path would spend the surplus — the scheduled limit silently not
        # enforced until the next admin fan-out. `rsched` is the same argument
        # one step further: a quota bucket born without it is a bucket whose
        # `refill_amount` is 0 and which nothing ever refills.
        self._stamp_schedule(item, states)

        # Every dripping limit a create writes is a fill instant (#821): a
        # state still holding `tk` (built by a caller that skipped
        # `express_created`) is converted exactly, at the count the item is
        # created with, never written as `tk` beside the `xi` this item carries.
        for state in states:
            if state.fill_instant is None and state.is_dripping_state:
                state.shard_count = shard_count
                convert_to_fill_instant(state)

        # Auto-inject wcu infrastructure limit, full, as a fill instant like
        # every dripping limit (#818): undivided, so its parameters are the
        # partition's whatever the shard count. Every shard starts with its
        # partition's whole budget (ADR-156).
        wcu_cp_milli = schema.WCU_LIMIT_CAPACITY * 1000
        wcu_ra_milli = schema.WCU_LIMIT_REFILL_AMOUNT * 1000
        wcu_rp_ms = schema.WCU_LIMIT_REFILL_PERIOD_SECONDS * 1000
        wcu_name = schema.WCU_LIMIT_NAME
        expressed = [
            st.expressed_ms
            for st in states
            if st.fill_instant is not None and st.expressed_ms is not None
        ]
        xi = max(expressed, default=now_ms)
        item[schema.BUCKET_FIELD_XI] = {"N": str(xi)}
        item[schema.bucket_attr(wcu_name, schema.BUCKET_FIELD_FI)] = {
            "N": str(
                fill_instant.created_full(
                    xi, fill_instant.ShardParams(wcu_cp_milli, wcu_ra_milli, wcu_rp_ms, 1)
                )
            ),
        }
        item[schema.bucket_attr(wcu_name, schema.BUCKET_FIELD_CP)] = {
            "N": str(wcu_cp_milli),
        }
        item[schema.bucket_attr(wcu_name, schema.BUCKET_FIELD_RA)] = {
            "N": str(wcu_ra_milli),
        }
        item[schema.bucket_attr(wcu_name, schema.BUCKET_FIELD_RP)] = {
            "N": str(wcu_rp_ms),
        }
        item[schema.bucket_attr(wcu_name, schema.BUCKET_FIELD_TC)] = {"N": "0"}

        for state in states:
            # One helper for the per-limit attributes, shared with the seed a
            # limit missing from an existing item gets on the normal write
            # path (#633), so the two cannot drift. `wcu` is auto-injected
            # above and never reaches this loop, so it can never carry a
            # window.
            for field, value in self._limit_item_attrs(state).items():
                item[schema.bucket_attr(state.limit_name, field)] = value

        return {
            "Put": {
                "TableName": self.table_name,
                "Item": item,
                "ConditionExpression": "attribute_not_exists(PK)",
                # The item that won a lost create race: its generation is what
                # the retry that debits it is pinned on (#858).
                "ReturnValuesOnConditionCheckFailure": "ALL_OLD",
            }
        }

    def build_composite_normal(
        self,
        entity_id: str,
        resource: str,
        consumed: dict[str, int],
        refill_amounts: dict[str, int],
        now_ms: int,
        expected_rf: int,
        ttl_seconds: int | None = None,
        shard_id: int = 0,
        vu: int | None = None,
        clear_vu: bool = False,
        windows: dict[str, tuple[int, int]] | None = None,
        rf_ms: int | None = None,
        window_lengths: dict[str, int] | None = None,
        seeds: dict[str, BucketState] | None = None,
        pin_shard_count: int | None = None,
        applied_windows: dict[str, int] | None = None,
        grant_counts: dict[str, int] | None = None,
        owner: tuple[bool, str | None] | None = None,
        pin_vu: bool = False,
        expected_vu: int | None = None,
        soft_stamps: dict[str, int | None] | None = None,
        soft_trusted: frozenset[str] = frozenset(),
        owner_pgen: int | None = None,
        owner_pinc: str | None = None,
        read_tokens: dict[str, int] | None = None,
        cleared_top_ups: Sequence[str] = (),
        bypass_stamp: tuple[int | None, int | None] | None = None,
        soft_reads: dict[str, int | None] | None = None,
        fill_instants: dict[str, FillInstantWrite] | None = None,
        expressed: tuple[int, int | None] | None = None,
        pin_shard_count_equal: int | None = None,
        count_write: bool = False,
    ) -> dict[str, Any]:
        """Build an UpdateItem for the normal write path (ADR-115 path 2).

        ADD tk:(refill - consumed), tc:consumed for each limit.

        ``count_write`` (#848): count this write in the reserved ``wcu``
        limit's admitted-write counter ``b_wcu_tc``, exactly as a fast-path
        write does, without touching its balance: the slow path neither debits
        nor rejects on ``wcu``. A client splits a shard on the write rate that
        counter shows, so a host whose lagging clock sends it down the slow
        path on every request must still be counted. An unconditional ``ADD``,
        it commutes with every concurrent write. Folded into the ``wcu`` fill
        instant's own counter when this write stores one, and left out when
        ``wcu`` is written as ``tk`` (an item from before v0.18), whose split
        decision reads the balance, not the rate.

        ``fill_instants`` (#818): each dripping limit stored, or converted, as
        a fill instant is written exactly from what the pass read, never by an
        ``ADD``: ``SET b_{name}_fi`` to the fill instant the pass computed,
        ``ADD b_{name}_tc``, pinned on the ``fi`` read or, for a conversion, on
        no ``fi`` and the ``tk`` read (which it REMOVEs), and on the stored
        ``cp``/``ra``/``rp`` it is expressed against. A name here appears in
        none of ``consumed`` / ``refill_amounts`` / ``read_tokens``.
        ``expressed`` is ``(xi, read)``: the item's expression instant to
        stamp, pinned on the one read (``attribute_not_exists`` for None).
        ``pin_shard_count_equal`` pins ``shard_count`` on the count the fill
        instants were computed at: a doubling in between changes every share.
        A lost pin fails the write; the lease then re-plans from a fresh read
        rather than take the consumption-only retry, which would write ``tk``.

        ``read_tokens`` (limit name -> ``tk`` as read, millitokens): each
        limit whose refill delta is positive — a drip, a reset, a roll, a
        window opened — is pinned on ``tk <= :read``. The delta was computed
        from that read, and a credit landing in between (a refund, a release)
        moves neither ``rf`` nor ``vu``: the refill would stack on top of it.
        A pin that fails sends the write to the consumption-only retry, as a
        lost ``rf`` lock does. A trim (delta <= 0) stays unpinned so it still
        clamps.
        SET rf:now. CONDITION rf = :expected.

        Args:
            entity_id: Entity owning the bucket
            resource: Resource name
            consumed: Amount consumed per limit (millitokens)
            refill_amounts: Refill amount per limit (millitokens)
            now_ms: Current timestamp in milliseconds
            expected_rf: Expected refill timestamp for optimistic lock
            ttl_seconds: TTL behavior:
                - None: Don't change TTL
                - 0: REMOVE ttl (entity has custom limits)
                - >0: SET ttl to (now + ttl_seconds)
            shard_id: Shard index for this bucket (default 0)
            vu: Valid-until stamp in epoch ms (#222 §2.1), or ``None`` to
                leave the attribute untouched. ``None`` is not "no schedule":
                it means this pass has nothing to say about the boundary, so a
                `vu` already on the item survives.
            clear_vu: REMOVE `vu` instead of leaving it. Only meaningful with
                ``vu=None``, and only correct when the caller knows nothing on
                the item is scheduled — `_commit_initial()` does, because its
                group covers every limit sharing the item. This is the half of
                the #468 fan-out's `vu = 0` that makes it self-clearing rather
                than a permanent fast-path demotion.
            pin_vu: When this write sets or removes `vu`, require the item's
                `vu` to still be ``expected_vu`` (absent when None): the value
                the caller read. A fan-out's `vu = 0` stamped after the read
                is then never erased (#701).
            expected_vu: The `vu` the caller read off the item.
            windows: Limit name -> ``(window_start_ms, reset_after_seconds)``
                to stamp as ``b_{name}_ws`` and ``b_{name}_rsa`` (ADR-139).
                Only limits whose window rolled on **this** pass appear; an
                empty dict or ``None`` leaves every `ws` untouched. This is the
                only client write that moves a window start — the speculative
                fast path stays byte-identical — so `_commit_initial()` is
                where anchoring is decided, which is what makes "only admitted
                use anchors" fall out rather than being enforced.

                The pair is one argument so that `ws` can never land without
                `rsa`. The aggregator and a new shard's inheritance read only
                the item, and a resource- or system-level `reset_after` never
                reaches an existing bucket through the param sync (#271/#296)
                — so an item holding `ws` alone would carry a window whose end
                nothing but a config-resolving client could compute.
            rf_ms: The ``rf`` to stamp, when the caller has clamped it so that
                it never moves backward and never sits below a window start
                the item carries (ADR-140). ``None`` stamps ``now_ms``. The
                lock still compares against ``expected_rf``, the stored value.
            window_lengths: Limit name -> ``reset_after_seconds`` to stamp as
                ``b_{name}_rsa`` **alone**, for a limit whose window did not
                move on this pass but whose configured length differs from
                the one on the item (ADR-139). A resource- or system-level
                ``reset_after`` change never fans out (#271/#296), and
                ``windows`` stamps ``rsa`` only when ``ws`` moves, so without
                this the item kept the old length for a whole window: the fast
                path then read an end the slow path no longer enforces. A name
                also in ``windows`` is skipped — that pair already carries the
                length, and two SETs on one path are a ValidationException.
            seeds: Limit name -> the state of a limit **missing** from this
                existing item (#633): configured after the item was created,
                so no ``b_{name}_*`` attribute exists to ``ADD`` to. Each is
                SET in full on this same write — ``tk`` (its starting share
                less this acquire's consumption, already on the state), ``tc``,
                ``cp``/``ra``/``rp`` and explicit ``sched``/``rsched``
                overrides (:meth:`_explicit_schedule_attrs`) — through
                :meth:`_limit_item_attrs`, the helper the create shares. A
                seeded name must not also appear in ``consumed``. Its window,
                if any, travels in ``windows`` like any other.

                Each seed is guarded by ``attribute_not_exists(cp) OR
                attribute_not_exists(tk)``, so it can never overwrite a limit
                another writer seeded first — the ``rf`` lock already
                serialises two slow-path seeders, but ``rf`` does not move when
                both commit inside one millisecond. ``cp`` in the guard is what
                lets a seed repair ``tk = 0`` left without parameters by an
                older client. Explicit ``SET`` rather than ``if_not_exists``:
                the guard makes it exact, and the same attribute cannot also
                be ``ADD``ed in one expression (#168).
            pin_shard_count: The shard count a **quota** seed's share, or a
                reset or roll's grant (ADR-145 I4), was sized for, or ``None``
                when the write grants no quota. Pins the write
                on ``attribute_not_exists(shard_count) OR shard_count <=
                :sized``: a quota never drips, so a share sized for a count
                a doubling has since overtaken would be spent by the fast
                path (a pure ``ADD``) before any refill clamp trimmed it — the
                aggregator's proactive doubling can land between this pass's
                read and its write without moving ``rf`` (#633). A lost pin
                falls to the consumption-only retry, which never seeds a
                quota, and the next pass reads the new count. ``<=`` rather
                than ``=``: a share sized for a *higher* count (read off a
                sibling the item has not caught up with) is the smaller one,
                so only growth past it is unsafe.
            applied_windows: Limit name -> the window start this write leaves
                the limit's balance reflecting, stamped as ``b_{name}_wa``
                (#640). Every window limit on the write appears, whether this
                pass opened, rolled, seeded or merely carried its window — the
                last is what marks an item written before the marker. Always
                the ``ws`` *value* the pass read or opened, never a copy of
                the ``ws`` path: a rollover fan-out can move ``ws`` between
                this pass's read and its write without touching ``rf``, and
                that window has to stay unapplied until a pass rolls it. No
                condition term is needed: the ``rf`` lock already serialises
                every other writer of the marker.
            soft_stamps: Limit name -> the deadline to stamp as
                ``b_{name}_soft``, or None to REMOVE it (#467, ADR-151
                decisions 4 and 8). Only a pass whose limits were read
                **uncached** passes it, so a stamp left wrong — by an older
                client, or a missed fan-out — self-heals on the next fresh slow
                pass. A seeded name must not appear here; its stamp rides in
                the seed.
            soft_reads: Limit name -> the deadline the pass read off the item
                for that stamp (None when absent), for every name in
                ``soft_stamps``: each stamp write is pinned on it, so a pass
                that read config before a fan-out cannot undo the fan-out. A
                lost pin falls to the consumption-only retry. Omitted: no pins.
            soft_trusted: Names the caller admitted as soft on authority it
                trusts over the item's stamp (config read fresh, or an
                ``acquire(limits=...)`` override). Their balance floor is
                omitted. Every other floor is OR'ed with the item's own soft
                stamp while it is live (``> now_ms``), so a limit soft on the
                item is never rejected here.
            owner_pgen: The owner's parent generation, read from its META with
                ``owner`` (ADR-150), or ``None`` to stamp no generation. Stamped
                beside the owner pair and pinned on ``attribute_not_exists(pgen)
                OR pgen <= :pgen``: the move's fan-out never moves ``rf``, so
                without the pin a pass that read META before a move could land
                its owner stamp after the fan-out and put the old parent back
                for good. Ignored without ``owner``.
            owner_pinc: The owner's incarnation, read with ``owner_pgen``
                (ADR-150), stamped beside it. With it the pin passes over a
                stamp of another incarnation, so a bucket a deleted
                predecessor left behind cannot outrank the recreated entity.
            cleared_top_ups: Quotas whose ``b_{name}_tu`` this write removes
                (ADR-149): a reset or roll on it ends the period the top-up
                was bought in. Only names the item was read carrying one.
            bypass_stamp: ``(deadline, read)`` to SET the item's ``bypass``
                stamp to ``deadline`` or, when it is None, REMOVE it, from
                bypass config read uncached on this pass (#311, ADR-151
                decisions 4 and 8), or ``None`` to leave it. ``read`` is the
                deadline the pass read off the item (None when it carried no
                stamp): the write is pinned on it, so a pass that read config
                before a fan-out cannot undo the fan-out. A lost pin falls to
                the consumption-only retry, which writes no stamp.
        """
        wcu = schema.WCU_LIMIT_NAME
        count_separately = False
        if count_write and fill_instants and wcu in fill_instants:
            write = fill_instants[wcu]
            fill_instants = {
                **fill_instants,
                wcu: replace(write, consumed_milli=write.consumed_milli + WCU_WRITE_MILLI),
            }
        elif count_write and wcu not in consumed and wcu not in (seeds or {}):
            count_separately = True
        add_parts: list[str] = []
        set_parts: list[str] = ["#rf = :now"]
        remove_parts: list[str] = []
        attr_names: dict[str, str] = {"#rf": schema.BUCKET_FIELD_RF}
        attr_values: dict[str, Any] = {
            ":now": {"N": str(now_ms if rf_ms is None else rf_ms)},
            ":expected_rf": {"N": str(expected_rf)},
        }

        # Handle TTL
        if ttl_seconds is not None:
            attr_names["#ttl"] = "ttl"
            if ttl_seconds > 0:
                # SET ttl to new value
                set_parts.append("#ttl = :ttl_val")
                attr_values[":ttl_val"] = {"N": str(schema.calculate_ttl(now_ms, ttl_seconds))}
            else:
                # REMOVE ttl (entity has custom limits, should persist)
                remove_parts.append("#ttl")

        # This write is the materialisation the fast path's `vu` gate waits
        # on, so the same pass that moves `tk` and `rf` restamps the boundary
        # (#222 §2.1). `vu` is SET here and must therefore never join
        # `remove_parts`: SET and REMOVE on one attribute in a single
        # UpdateExpression is the ValidationException #488 hit.
        if vu is not None:
            set_parts.append("#vu = :vu")
            attr_names["#vu"] = schema.BUCKET_FIELD_VU
            attr_values[":vu"] = {"N": str(vu)}
        elif clear_vu:
            # Nothing on the item is scheduled, so there is no boundary to
            # gate on and the stamp must go. Without this an unscheduled
            # bucket that the #468 fan-out stamped `vu = 0` would fail the
            # fast-path condition on *every* future acquire — permanently
            # demoted to the 3-round-trip slow path, since the fan-out's
            # forced pass is the only thing that can clear it and this is that
            # pass. SET and REMOVE are mutually exclusive here by
            # construction, never both in one expression (#488).
            remove_parts.append("#vu")
            attr_names["#vu"] = schema.BUCKET_FIELD_VU

        # The owner's `cascade` / `parent_id`, read from its META this pass
        # (#684). The fast path decides whether to debit the parent from these
        # denormalised stamps, so a stamp a child wrote for its parent's item,
        # or an older version left wrong, must be repaired here. A few bytes on
        # a write that happens anyway. `cascade` is a reserved word: aliased.
        # With the owner's parent generation (ADR-150): the stamp carries it,
        # and is pinned on not lowering it, so a pass that read META before a
        # move cannot put the old parent back after the move's fan-out. A lost
        # pin fails the write like a lost `rf` lock, and the acquire takes the
        # consumption-only retry, which stamps no owner.
        pgen_pinned = False
        if owner is not None:
            owner_cascade, owner_parent = owner
            set_parts.append("#ocs = :ocs")
            attr_names["#ocs"] = "cascade"
            attr_values[":ocs"] = {"BOOL": owner_cascade}
            attr_names["#opid"] = "parent_id"
            if owner_parent is not None:
                set_parts.append("#opid = :opid")
                attr_values[":opid"] = {"S": owner_parent}
            else:
                remove_parts.append("#opid")
            if owner_pgen is not None:
                set_parts.append("#opg = :opg")
                attr_names["#opg"] = schema.BUCKET_FIELD_PGEN
                attr_values[":opg"] = {"N": str(owner_pgen)}
                pgen_pinned = True
                if owner_pinc is not None:
                    set_parts.append("#opi = :opi")
                    attr_names["#opi"] = schema.BUCKET_FIELD_PINC
                    attr_values[":opi"] = {"S": owner_pinc}

        # ADR-140 duration window rollover. Monotonic counters, not the limit
        # name, mirroring the #487 stale-limit REMOVE aliases (`#stale{i}_{j}`):
        # `NAME_PATTERN` allows `-` and `.` in a limit name, and an
        # `ExpressionAttributeNames` *value* may legally contain either --
        # what cannot is a raw name appearing as a path segment directly in
        # the `UpdateExpression` *text*, where `.` parses as a document-path
        # separator and `-` as subtraction. The alias (`#ws{i}`) sidesteps
        # that by keeping the expression text itself free of the raw name;
        # only the alias *value*, substituted by DynamoDB, carries it.
        # `sorted` only to keep the expression deterministic for tests.
        for i, (name, (ws, rsa)) in enumerate(sorted((windows or {}).items())):
            attr_names[f"#ws{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_WS)
            attr_names[f"#rsa{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_RSA)
            set_parts.append(f"#ws{i} = :ws{i}")
            set_parts.append(f"#rsa{i} = :rsa{i}")
            attr_values[f":ws{i}"] = {"N": str(ws)}
            attr_values[f":rsa{i}"] = {"N": str(rsa)}

        # #640: the window-applied marker, one per window limit on the write.
        # Positional tokens (`#wa{i}`), disjoint from `#ws{i}` / `#wl{i}`.
        for i, (name, applied_ws) in enumerate(sorted((applied_windows or {}).items())):
            attr_names[f"#wa{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_WA)
            set_parts.append(f"#wa{i} = :wa{i}")
            attr_values[f":wa{i}"] = {"N": str(applied_ws)}

        rolled = windows or {}
        lengths = sorted((n, v) for n, v in (window_lengths or {}).items() if n not in rolled)
        for i, (name, rsa) in enumerate(lengths):
            attr_names[f"#wl{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_RSA)
            set_parts.append(f"#wl{i} = :wl{i}")
            attr_values[f":wl{i}"] = {"N": str(rsa)}

        # Never while a raise holds the item (ADR-156): its pins would break.
        guard, guard_names, guard_values = schema.raise_guard(now_ms)
        condition_parts: list[str] = ["#rf = :expected_rf", guard]
        attr_names.update(guard_names)
        attr_values.update(guard_values)
        soft_aliases: dict[str, str] = {}
        if pgen_pinned and owner_pinc is not None:
            # Same incarnation only: this pass read META eventually
            # consistently, so it may hold a deleted predecessor's record and
            # must never overwrite another incarnation's stamp. A bucket a
            # predecessor left behind fails this pin; the lease then confirms
            # with one consistent read and claims it (`restamp_owner_if_current`).
            condition_parts.append(
                "(attribute_not_exists(#opi) OR (#opi = :opi AND "
                "(attribute_not_exists(#opg) OR #opg <= :opg)))"
            )
        elif pgen_pinned:
            condition_parts.append("(attribute_not_exists(#opg) OR #opg <= :opg)")

        # Tokens come from the loop index, never the limit name (#634):
        # `NAME_PATTERN` allows `.` and `-`, and neither is legal in an
        # `ExpressionAttributeNames` key or an `ExpressionAttributeValues`
        # placeholder. Only the alias *value* carries the real attribute name,
        # so the stored schema is unchanged. Alphanumeric only, no `_`, which
        # is safe under the strictest reading of the placeholder rule and
        # cannot collide with the `#ws{i}` / `#rsa{i}` / `#wl{i}` tokens above.
        for i, name in enumerate(consumed):
            c = consumed[name]
            r = refill_amounts.get(name, 0)
            tk_delta = r - c  # refill minus consumption

            tk_alias = f"#bt{i}"
            tc_alias = f"#bc{i}"
            tk_val = f":bd{i}"
            tc_val = f":bcd{i}"

            attr_names[tk_alias] = schema.bucket_attr(name, schema.BUCKET_FIELD_TK)
            attr_names[tc_alias] = schema.bucket_attr(name, schema.BUCKET_FIELD_TC)
            attr_values[tk_val] = {"N": str(tk_delta)}
            attr_values[tc_val] = {"N": str(c)}

            add_parts.append(f"{tk_alias} {tk_val}")
            add_parts.append(f"{tc_alias} {tc_val}")

            # Guard against concurrent speculative consumption draining tk.
            # Speculative writes modify tk without touching rf, so the rf lock
            # alone can't detect them. Ensure tk can absorb the net decrease.
            # A soft limit has no floor (#467): one the caller trusts is
            # omitted, and every other admits on the item's own soft stamp.
            floor = max(0, c - r)
            if floor > 0 and name not in soft_trusted:
                floor_val = f":bf{i}"
                soft_alias = f"#bo{i}"
                attr_values[floor_val] = {"N": str(floor)}
                attr_values[":bnow"] = {"N": str(now_ms)}
                attr_names[soft_alias] = schema.bucket_attr(name, schema.BUCKET_FIELD_SOFT)
                soft_aliases[name] = soft_alias
                # Only a live stamp waives the floor (ADR-151 decision 8).
                condition_parts.append(f"({soft_alias} > :bnow OR {tk_alias} >= {floor_val})")

            # A raise computed from the read must not stack on a credit that
            # landed since: speculative debits only lower `tk`, so `tk` above
            # the read means a refund or release moved it (#730).
            if r > 0 and read_tokens is not None and name in read_tokens:
                attr_values[f":bk{i}"] = {"N": str(read_tokens[name])}
                condition_parts.append(f"{tk_alias} <= :bk{i}")

        # #818: fill instants, written exactly from the read. Positional
        # tokens (`#zf{i}`, `#zc{i}`, ...), disjoint from the rest.
        for i, (name, write) in enumerate(sorted((fill_instants or {}).items())):
            attr_names[f"#zf{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_FI)
            attr_names[f"#zc{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_TC)
            attr_names[f"#zp{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_CP)
            attr_names[f"#za{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_RA)
            attr_names[f"#zr{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_RP)
            attr_values[f":zc{i}"] = {"N": str(write.consumed_milli)}
            attr_values[f":zp{i}"] = {"N": str(write.capacity_milli)}
            attr_values[f":za{i}"] = {"N": str(write.refill_amount_milli)}
            attr_values[f":zr{i}"] = {"N": str(write.refill_period_ms)}
            add_parts.append(f"#zc{i} :zc{i}")
            if write.pair is not None:
                # ADR-154's pair, chosen from the read (#820): exact on the
                # item it lands on, and an admission in between keeps it valid.
                pair = write.pair
                attr_values[f":zs{i}"] = {"N": str(pair.stamp)}
                if pair.side is fill_instant.Side.FULL:
                    attr_values[f":zv{i}"] = {"N": str(pair.stamp + pair.span)}
                    set_parts.append(f"#zf{i} = :zv{i}")
                    condition_parts.append(f"#zf{i} < :zs{i}")
                else:
                    attr_values[f":zd{i}"] = {"N": str(pair.span)}
                    add_parts.append(f"#zf{i} :zd{i}")
                    if pair.upper is None:
                        condition_parts.append(f"#zf{i} >= :zs{i}")
                    else:
                        attr_values[f":zu{i}"] = {"N": str(pair.upper)}
                        condition_parts.append(f"#zf{i} BETWEEN :zs{i} AND :zu{i}")
                condition_parts.append(f"#zp{i} = :zp{i} AND #za{i} = :za{i} AND #zr{i} = :zr{i}")
                continue
            attr_values[f":zf{i}"] = {"N": str(write.fill_instant)}
            set_parts.append(f"#zf{i} = :zf{i}")
            if write.read_fill_instant is not None:
                attr_values[f":zfr{i}"] = {"N": str(write.read_fill_instant)}
                condition_parts.append(f"#zf{i} = :zfr{i}")
            else:
                # A conversion (#818): the `tk` it was computed from is still
                # there, and no other writer converted it first.
                if write.read_tokens_milli is None:
                    raise ValueError(f"a conversion of {name!r} needs the tk it read")
                attr_names[f"#zt{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_TK)
                attr_values[f":ztr{i}"] = {"N": str(write.read_tokens_milli)}
                condition_parts.append(f"attribute_not_exists(#zf{i}) AND #zt{i} = :ztr{i}")
                remove_parts.append(f"#zt{i}")
            condition_parts.append(f"#zp{i} = :zp{i} AND #za{i} = :za{i} AND #zr{i} = :zr{i}")
        if expressed is not None:
            xi, read_xi = expressed
            attr_names["#zxi"] = schema.BUCKET_FIELD_XI
            attr_values[":zxi"] = {"N": str(xi)}
            set_parts.append("#zxi = :zxi")
            if read_xi is None:
                condition_parts.append("attribute_not_exists(#zxi)")
            else:
                attr_values[":zxir"] = {"N": str(read_xi)}
                condition_parts.append("#zxi = :zxir")
        if pin_shard_count_equal is not None:
            attr_names["#zsc"] = "shard_count"
            attr_values[":zsc"] = {"N": str(pin_shard_count_equal)}
            # A missing `shard_count` reads as 1, as the other count pins say.
            condition_parts.append(
                "(attribute_not_exists(#zsc) OR #zsc = :zsc)"
                if pin_shard_count_equal == 1
                else "#zsc = :zsc"
            )

        # #467: re-stamp each limit's soft-ness from config read fresh on this
        # pass. Positional tokens (`#bs{k}`), disjoint from the rest.
        # One alias per attribute: a name the floor above already aliased
        # reuses it rather than declaring a second alias for the same path.
        # Pinned on the stamp as read (ADR-151 decision 4): `:bsr{k}`.
        for k, (name, deadline) in enumerate(sorted((soft_stamps or {}).items())):
            alias = soft_aliases.get(name)
            if alias is None:
                alias = f"#bs{k}"
                attr_names[alias] = schema.bucket_attr(name, schema.BUCKET_FIELD_SOFT)
            if deadline is not None:
                set_parts.append(f"{alias} = :bs{k}")
                attr_values[f":bs{k}"] = {"N": str(deadline)}
            else:
                remove_parts.append(alias)
            if soft_reads is not None and name in soft_reads:
                read = soft_reads[name]
                if read is None:
                    condition_parts.append(f"attribute_not_exists({alias})")
                else:
                    attr_values[f":bsr{k}"] = schema.stamp_value(read)
                    condition_parts.append(f"{alias} = :bsr{k}")

        # #311, ADR-151 decision 4: the item's bypass stamp follows config read
        # uncached on this pass, pinned on the stamp as read.
        if bypass_stamp is not None:
            deadline, read = bypass_stamp
            attr_names["#byp"] = schema.BUCKET_FIELD_BYPASS
            if deadline is not None:
                set_parts.append("#byp = :byp")
                attr_values[":byp"] = {"N": str(deadline)}
            else:
                remove_parts.append("#byp")
            if read is None:
                condition_parts.append("attribute_not_exists(#byp)")
            else:
                attr_values[":bypr"] = schema.stamp_value(read)
                condition_parts.append("#byp = :bypr")

        # #633: limits missing from this existing item are seeded in full.
        seeded_tz: str | None = None
        for j, (name, state) in enumerate(sorted((seeds or {}).items())):
            tz, overrides = self._explicit_schedule_attrs(state)
            seeded_tz = seeded_tz or tz
            fields = {
                **self._limit_item_attrs(state, include_window=False),
                **{field: {"S": compact} for field, compact in overrides.items()},
            }
            for field, value in fields.items():
                alias = f"#s{_SEED_TOKEN[field]}{j}"
                placeholder = f":s{_SEED_TOKEN[field]}{j}"
                attr_names[alias] = schema.bucket_attr(name, field)
                attr_values[placeholder] = value
                set_parts.append(f"{alias} = {placeholder}")
            if state.fill_instant is None:
                condition_parts.append(
                    f"(attribute_not_exists(#sp{j}) OR attribute_not_exists(#st{j}))"
                )
            else:
                # Seeded as a fill instant (#818): missing means neither form
                # is there beside `cp`.
                attr_names[f"#st{j}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_TK)
                condition_parts.append(
                    f"(attribute_not_exists(#sp{j}) OR "
                    f"(attribute_not_exists(#st{j}) AND attribute_not_exists(#sz{j})))"
                )
        # ADR-145 I3: a reset or roll on this write re-grants its quota at the
        # item's count. Positional tokens (`#gc{i}`), disjoint from the rest.
        for i, (name, count) in enumerate(sorted((grant_counts or {}).items())):
            attr_names[f"#gc{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_GC)
            set_parts.append(f"#gc{i} = :gc{i}")
            attr_values[f":gc{i}"] = {"N": str(count)}
        # ADR-149: positional tokens (`#tu{i}`), disjoint from the rest.
        for i, name in enumerate(sorted(cleared_top_ups)):
            attr_names[f"#tu{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_TU)
            remove_parts.append(f"#tu{i}")
        if pin_shard_count is not None:
            attr_names["#pinsc"] = "shard_count"
            attr_values[":pinsc"] = {"N": str(pin_shard_count)}
            condition_parts.append("(attribute_not_exists(#pinsc) OR #pinsc <= :pinsc)")
        if pin_vu and (vu is not None or clear_vu):
            # `vu` as it was read. A limit-change fan-out rewrites `cp`/`ra`/`rp`
            # and stamps `vu = 0` without moving `rf`, so the `rf` lock alone
            # let this write erase a stamp that landed after the read, and the
            # fast path spent a balance above the new limit (#701). A lost pin
            # falls to the consumption-only retry, which leaves `vu` alone.
            if expected_vu is None:
                condition_parts.append("attribute_not_exists(#vu)")
            else:
                attr_values[":evu"] = {"N": str(expected_vu)}
                condition_parts.append("#vu = :evu")
        if seeded_tz is not None:
            # One zone per item (§4.1). Every limit written by this pass was
            # resolved from one config level, which `set_limits()` holds to a
            # single zone, so the seed's zone is the item's.
            set_parts.append("#stz = :stz")
            attr_names["#stz"] = schema.BUCKET_FIELD_SCHED_TZ
            attr_values[":stz"] = {"S": seeded_tz}

        if count_separately:
            add_parts.append("#wct :wct")
            attr_names["#wct"] = schema.bucket_attr(wcu, schema.BUCKET_FIELD_TC)
            attr_values[":wct"] = {"N": str(WCU_WRITE_MILLI)}

        # Build update expression
        update_expr = f"SET {', '.join(set_parts)}"
        if add_parts:
            update_expr += f" ADD {', '.join(add_parts)}"
        if remove_parts:
            update_expr += f" REMOVE {', '.join(remove_parts)}"

        return {
            "Update": {
                "TableName": self.table_name,
                "Key": {
                    "PK": {
                        "S": schema.pk_bucket(self._namespace_id, entity_id, resource, shard_id)
                    },
                    "SK": {"S": schema.sk_state()},
                },
                "UpdateExpression": update_expr,
                "ConditionExpression": " AND ".join(condition_parts),
                "ExpressionAttributeNames": attr_names,
                "ExpressionAttributeValues": attr_values,
                # The failure image says whether an owner pin was lost to
                # another incarnation (ADR-150). Free: it rides on the error.
                **(
                    {"ReturnValuesOnConditionCheckFailure": "ALL_OLD"}
                    if pgen_pinned and owner_pinc is not None
                    else {}
                ),
            }
        }

    def build_composite_retry(
        self,
        entity_id: str,
        resource: str,
        consumed: dict[str, int],
        shard_id: int = 0,
        seeds: dict[str, BucketState] | None = None,
        soft_trusted: frozenset[str] = frozenset(),
        period_guards: dict[str, tuple[int | None, int | None]] | None = None,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        """Build an UpdateItem for the retry write path (ADR-115 path 3).

        Lost optimistic lock — skip refill, only consume.
        ADD tk:(-consumed), tc:consumed for each limit.
        CONDITION: tk >= consumed per limit (prevent negative on acquire).

        ``ReturnValuesOnConditionCheckFailure=ALL_OLD``: a failure here is a
        rejection, and the lease reports it from the item's real balance rather
        than from the in-memory state that just proved stale (#633). Free — the
        image rides on the failure response.

        Args:
            seeds: Limit name -> state of a limit missing from the item (#633),
                exactly as passed to :meth:`build_composite_normal`. The lock
                that write lost may have been lost to a writer that does not
                seed (the aggregator), so the limit can still be missing here:
                ``tk`` is written as ``if_not_exists(tk, :seed) - :c`` under
                ``attribute_not_exists(tk) OR tk >= :c``, and every parameter
                as ``if_not_exists``. A limit another writer seeded first is
                therefore debited, never re-seeded.
            soft_trusted: As for :meth:`build_composite_normal` (#467): these
                soft limits carry no balance condition, only that the item
                carries their ``cp`` and ``tk``; every other limit's condition
                admits on the item's own soft stamp while it is live at
                ``now_ms`` — and only beside the limit's ``cp`` and ``tk``
                (#771). Either way a limit missing from the item is never
                debited onto a balance nothing granted. A soft seed carries none either —
                its soft-ness came from config read uncached on this pass. The
                retry never writes a stamp, so an expired one admits nothing
                here.
            now_ms: The instant a soft stamp's deadline is judged against
                (ADR-151 decision 8); None reads the clock.
            period_guards: Limit name -> ``(reset_edge_ms, window_start_ms)``
                for each quota the lost write was to reset, roll or open
                (#743). The retry debits the item's balance as it stands, so it
                must only do so once that period has been applied: a calendar
                quota requires ``rf >= reset_edge_ms`` (a reset pass stamps
                ``rf`` at or past the edge), a session quota
                ``b_{name}_wa = window_start_ms``. Otherwise it would spend the
                previous period's balance and leave the reset pending, so the
                next pass grants a full allowance again.
        """
        add_parts: list[str] = []
        set_parts: list[str] = []
        condition_parts: list[str] = []
        attr_names: dict[str, str] = {}
        attr_values: dict[str, Any] = {}
        guards = period_guards or {}
        stamp_now = self._now_ms() if now_ms is None else now_ms
        # Never while a raise holds the item (ADR-156): a `tk` it converts is
        # pinned, and this write would break the pin.
        guard, guard_names, guard_values = schema.raise_guard(stamp_now)
        condition_parts.append(guard)
        attr_names.update(guard_names)
        attr_values.update(guard_values)

        # Index-derived tokens, never the limit name (#634); see
        # `build_composite_normal`.
        for i, name in enumerate(consumed):
            if seeds and name in seeds:
                continue
            c = consumed[name]
            tk_alias = f"#bt{i}"
            tc_alias = f"#bc{i}"
            tk_neg_val = f":bd{i}"
            tc_val = f":bcd{i}"
            tk_threshold = f":bf{i}"

            attr_names[tk_alias] = schema.bucket_attr(name, schema.BUCKET_FIELD_TK)
            attr_names[tc_alias] = schema.bucket_attr(name, schema.BUCKET_FIELD_TC)
            attr_values[tk_neg_val] = {"N": str(-c)}
            attr_values[tc_val] = {"N": str(c)}
            attr_values[tk_threshold] = {"N": str(c)}

            add_parts.append(f"{tk_alias} {tk_neg_val}")
            add_parts.append(f"{tc_alias} {tc_val}")
            # A soft quota's period guard is waived like its balance floor
            # (review D7): never a guard on a trusted soft limit, and a live
            # stamp waives it otherwise. A soft limit is never a reason to
            # reject (ADR-151 decision 1).
            waiver = ""
            cp_alias = f"#be{i}"
            attr_names[cp_alias] = schema.bucket_attr(name, schema.BUCKET_FIELD_CP)
            if name in soft_trusted:
                del attr_values[tk_threshold]
                edge, window_start = None, None
                # No balance condition, but never onto a limit the item does
                # not carry: a lost create's ADD lands on the winner's item,
                # which may lack it (#771 review). The write fails instead
                # and the acquire re-plans.
                condition_parts.append(
                    f"(attribute_exists({cp_alias}) AND attribute_exists({tk_alias}))"
                )
            else:
                soft_alias = f"#bo{i}"
                attr_names[soft_alias] = schema.bucket_attr(name, schema.BUCKET_FIELD_SOFT)
                attr_values[":bnow"] = {"N": str(stamp_now)}
                # The stamp waives the balance only beside the limit's `cp`
                # and `tk`, as on the fast path (#744): a limit the item does
                # not carry yet, and that this retry cannot seed (a quota,
                # window or schedule), would otherwise be ADDed onto nothing —
                # a `tk` with no ADR-145 `gc` that no later pass seeds (#771).
                # The write fails instead and the acquire re-plans.
                condition_parts.append(
                    f"({tk_alias} >= {tk_threshold} OR ({soft_alias} > :bnow AND "
                    f"attribute_exists({cp_alias}) AND attribute_exists({tk_alias})))"
                )
                waiver = f"{soft_alias} > :bnow OR "
                edge, window_start = guards.get(name, (None, None))
            if edge is not None:
                attr_names["#prf"] = schema.BUCKET_FIELD_RF
                attr_values[f":pe{i}"] = {"N": str(edge)}
                condition_parts.append(f"({waiver}#prf >= :pe{i})")
            if window_start is not None:
                attr_names[f"#pw{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_WA)
                attr_values[f":pw{i}"] = {"N": str(window_start)}
                condition_parts.append(f"({waiver}#pw{i} = :pw{i})")

        seeded_tz: str | None = None
        for j, (name, state) in enumerate(sorted((seeds or {}).items())):
            c = consumed.get(name, 0)
            tz, overrides = self._explicit_schedule_attrs(state)
            seeded_tz = seeded_tz or tz
            fields = {
                **self._limit_item_attrs(state),
                **{field: {"S": compact} for field, compact in overrides.items()},
            }
            # The starting share before this acquire's consumption, which the
            # expression subtracts itself so that a limit seeded by another
            # writer in the meantime is debited rather than overwritten.
            fields[schema.BUCKET_FIELD_TK] = {"N": str(state.tokens_milli + c)}
            for field, value in fields.items():
                alias = f"#s{_SEED_TOKEN[field]}{j}"
                placeholder = f":s{_SEED_TOKEN[field]}{j}"
                attr_names[alias] = schema.bucket_attr(name, field)
                attr_values[placeholder] = value
                if field == schema.BUCKET_FIELD_TC:
                    attr_values[placeholder] = {"N": str(c)}
                    add_parts.append(f"{alias} {placeholder}")
                elif field == schema.BUCKET_FIELD_TK and c:
                    set_parts.append(f"{alias} = if_not_exists({alias}, {placeholder}) - :sq{j}")
                else:
                    set_parts.append(f"{alias} = if_not_exists({alias}, {placeholder})")
            if c:
                attr_values[f":sq{j}"] = {"N": str(c)}
                if not state.soft:
                    condition_parts.append(f"(attribute_not_exists(#st{j}) OR #st{j} >= :sq{j})")
        if seeded_tz is not None:
            set_parts.append("#stz = if_not_exists(#stz, :stz)")
            attr_names["#stz"] = schema.BUCKET_FIELD_SCHED_TZ
            attr_values[":stz"] = {"S": seeded_tz}

        clauses = []
        if set_parts:
            clauses.append(f"SET {', '.join(set_parts)}")
        if add_parts:
            clauses.append(f"ADD {', '.join(add_parts)}")
        update: dict[str, Any] = {
            "TableName": self.table_name,
            "Key": {
                "PK": {"S": schema.pk_bucket(self._namespace_id, entity_id, resource, shard_id)},
                "SK": {"S": schema.sk_state()},
            },
            "UpdateExpression": " ".join(clauses),
            "ExpressionAttributeNames": attr_names,
            "ExpressionAttributeValues": attr_values,
            "ReturnValuesOnConditionCheckFailure": "ALL_OLD",
        }
        if condition_parts:
            update["ConditionExpression"] = " AND ".join(condition_parts)
        return {"Update": update}

    def build_composite_adjust(
        self,
        entity_id: str,
        resource: str,
        deltas: dict[str, int],
        shard_id: int = 0,
        ceilings: dict[str, CreditCeiling] | None = None,
        trim: bool = False,
        pin: CreditPin | None = None,
        *,
        tokens: bool = True,
        counter: bool = True,
    ) -> dict[str, Any]:
        """Build an UpdateItem for the adjust write path (ADR-115 path 4).

        An ``ADD`` for post-hoc correction. Can go negative by design.
        Positive delta = consumed more (subtract tokens, add to counter).
        Negative delta = consumed less (add tokens, subtract from counter).

        A credit is **self-trimming** (#680, #721). With ``ceilings`` (limit name
        -> ``CreditCeiling``), every credited limit that has one is conditioned
        on ``tk <= ceiling - credit``: the credit lands only if the balance
        stays at or below the ceiling. The ceiling is the caller's, computed
        from a state that may be stale, so the condition also pins everything
        that state's ceiling was computed from and that a write can lower: the
        limit's stored ``cp``, ``gc`` and schedule overrides, and, from
        ``pin``, the item's ``shard_count``, ``vu`` and item-level schedule
        strings (each ``None`` = absent). When the condition
        fails — a reset edge, a refill to capacity, a doubling, a re-grant, a
        changed limit — the caller re-issues the credit with ``trim=True``: the
        same ``ADD`` plus ``SET vu = 0`` in one write. A debit, or a credit with
        no known ceiling, carries no ceiling condition.

        Every adjust is conditioned on ``attribute_exists(PK)``: an ``ADD`` on
        an item that is gone (swept by TTL, deleted) would create a stub with no
        parameters, which the speculative path then rejects forever. A failed
        condition on a write with no other term therefore means the item is
        gone, and the caller treats the adjustment as done.

        Every refund, release, rollback and speculative compensation is built
        here, so the shard's cached state is forgotten here (ADR-147): tokens
        this process gives back must not be hidden by its own cache.

        Every credit whose ceiling carries a ``generation`` is also pinned on
        it, in the first write, the trimmed one and a ``tc``-only one (ADR-157,
        #858): a refund must not land on a bucket that replaced the one its
        debit was made on. One item, one generation, so one term.

        ``tokens=False`` writes ``tc`` only — a bypassed lease's adjustment,
        release or rollback, which never debited ``tk`` (#311).
        ``counter=False`` writes ``tk`` only — the refund of an enforce-shaped
        write that landed on a bypassed bucket, whose consumption stays counted.
        """
        self._rejection_cache.forget(self._namespace_id, entity_id, resource, shard_id)
        add_parts: list[str] = []
        condition_parts: list[str] = ["attribute_exists(PK)"]
        attr_names: dict[str, str] = {}
        attr_values: dict[str, Any] = {}
        ceilings = ceilings or {}
        ceiling_terms = False

        # Index-derived tokens, never the limit name (#634); see
        # `build_composite_normal`.
        for i, (name, delta) in enumerate(deltas.items()):
            if delta == 0:
                continue
            tk_alias = f"#bt{i}"
            tc_alias = f"#bc{i}"
            tk_val = f":bd{i}"
            tc_val = f":bcd{i}"

            # delta > 0 means consumed more: subtract from tk, add to tc
            if tokens:
                attr_names[tk_alias] = schema.bucket_attr(name, schema.BUCKET_FIELD_TK)
                attr_values[tk_val] = {"N": str(-delta)}
                add_parts.append(f"{tk_alias} {tk_val}")
            if counter:
                attr_names[tc_alias] = schema.bucket_attr(name, schema.BUCKET_FIELD_TC)
                attr_values[tc_val] = {"N": str(delta)}
                add_parts.append(f"{tc_alias} {tc_val}")

            # The ceiling and period terms bound a `tk` credit, and the ceiling
            # term names `#bt{i}`: a `tc`-only write (``tokens=False``, a
            # bypassed lease's adjustment) has neither, and needs neither — a
            # counter credit moves no balance and can admit nothing (review D6).
            if tokens and delta < 0 and not trim and name in ceilings:
                ceiling_terms = True
                condition_parts += _credit_limit_terms(
                    i, name, delta, ceilings[name], attr_names, attr_values
                )
            credited = delta < 0 and name in ceilings
            generation = ceilings[name].generation if credited else None
            if generation is not None and "#sg" not in attr_names:
                # In both writes, with or without a balance: a credit never
                # lands on the item that replaced its debit's (ADR-157, #858).
                condition_parts.append(schema.generation_pin(generation, attr_names, attr_values))
            period = ceilings[name].quota_period if tokens and credited else None
            if period is not None:
                # In both writes: a quota credit lands only in its debit's period.
                condition_parts += _credit_period_terms(i, name, period, attr_names, attr_values)

        if not add_parts:
            # Nothing to adjust
            return {}

        update_expr = f"ADD {', '.join(add_parts)}"
        if trim:
            # `vu = 0` fails the speculative condition, so the next acquire takes
            # the slow path, which clamps every limit to its ceiling under the
            # `rf` lock and clears `vu` again (#222 Task 13). In the same write
            # as the credit, so no fast path can spend the excess in between.
            attr_names["#vu"] = schema.BUCKET_FIELD_VU
            attr_values[":vuz"] = {"N": "0"}
            update_expr = f"SET #vu = :vuz {update_expr}"

        if ceiling_terms and pin is not None:
            # A doubling lowers every share without touching a limit's
            # attributes; a schedule change or a slow pass re-stamps `vu`
            # (a reset re-stamps a quota's next edge). Pinning `vu`, not `rf`:
            # `rf` moves on every refill (the aggregator's included), which the
            # `tk` bound already covers, and stays put for a writer whose clock
            # lags the stored `rf` (it stamps `max(now, rf)`).
            shard_count, vu, item_sched = pin
            attr_names["#bsc"] = "shard_count"
            attr_values[":bsc"] = {"N": str(shard_count)}
            condition_parts.append(
                # An item written before sharding carries no count: it is 1.
                "(attribute_not_exists(#bsc) OR #bsc = :bsc)" if shard_count == 1 else "#bsc = :bsc"
            )
            attr_names["#bvu"] = schema.BUCKET_FIELD_VU
            if vu is None:
                condition_parts.append("attribute_not_exists(#bvu)")
            else:
                attr_values[":bvu"] = {"N": str(vu)}
                condition_parts.append("#bvu = :bvu")
            # The item-level schedule every limit without an override inherits.
            for code, field, raw in zip(
                ("s", "r", "z"),
                (
                    schema.BUCKET_FIELD_SCHED,
                    schema.BUCKET_FIELD_RSCHED,
                    schema.BUCKET_FIELD_SCHED_TZ,
                ),
                item_sched,
                strict=True,
            ):
                attr_names[f"#bi{code}"] = field
                condition_parts.append(_pin_string(f"#bi{code}", f":bi{code}", raw, attr_values))

        update: dict[str, Any] = {
            "TableName": self.table_name,
            "Key": {
                "PK": {"S": schema.pk_bucket(self._namespace_id, entity_id, resource, shard_id)},
                "SK": {"S": schema.sk_state()},
            },
            "UpdateExpression": update_expr,
            "ExpressionAttributeNames": attr_names,
            "ExpressionAttributeValues": attr_values,
            "ConditionExpression": " AND ".join(condition_parts),
        }
        return {"Update": update}

    async def _update_stamp(self, client: Any, **kwargs: Any) -> Any:
        """``UpdateItem`` of a stamp, which the SDK may send again (#731).

        See :func:`_resendable` for what counts as a stamp.
        """
        with _resendable():
            return await client.update_item(**kwargs)

    async def _update_item_retrying_conflict(
        self, client: Any, *, stamp: bool = False, **kwargs: Any
    ) -> Any:
        """``UpdateItem``, retried with full jitter on a transaction conflict (#724).

        A send refused with a conflict did not apply, so sending again is safe
        for any write, conditional or not. The last attempt's error, a conflict
        included, propagates; every other error propagates on the first one.
        ``stamp`` leaves an unknown outcome to the SDK's retries as well
        (:func:`_resendable`, #731). The conflict may then answer the SDK's
        second send of a stamp whose first one landed, and each attempt here is
        a new call that counts its sends from zero, so a re-send seen on an
        earlier attempt is carried onto the error raised (:func:`_was_resent`).
        """
        resent = False
        attempt = 0
        while True:
            try:
                if stamp:
                    return await self._update_stamp(client, **kwargs)
                return await client.update_item(**kwargs)
            except ClientError as e:
                if resent:
                    metadata = cast(dict[str, Any], e.response).setdefault("ResponseMetadata", {})
                    metadata["RetryAttempts"] = max(1, metadata.get("RetryAttempts", 0))
                resent = resent or (stamp and _sent_twice(e))
                if attempt == _ITEM_CONFLICT_MAX_RETRIES or not _is_item_transaction_conflict(e):
                    raise
                delay = _conflict_backoff_s(attempt)
                logger.debug(
                    "TransactionConflictException on UpdateItem (attempt %d/%d), retrying in %.3fs",
                    attempt + 1,
                    _ITEM_CONFLICT_MAX_RETRIES,
                    delay,
                )
                await asyncio.sleep(delay)
                attempt += 1

    async def _put_item_retrying_conflict(self, client: Any, **kwargs: Any) -> Any:
        """``PutItem``, retried with full jitter on a transaction conflict (#724).

        The ``PutItem`` twin of :meth:`_update_item_retrying_conflict`: a
        conflict means the write did not apply, so re-sending is safe.
        """
        for attempt in range(_ITEM_CONFLICT_MAX_RETRIES):
            try:
                return await client.put_item(**kwargs)
            except ClientError as e:
                if not _is_item_transaction_conflict(e):
                    raise
                delay = _conflict_backoff_s(attempt)
                logger.debug(
                    "TransactionConflictException on PutItem (attempt %d/%d), retrying in %.3fs",
                    attempt + 1,
                    _ITEM_CONFLICT_MAX_RETRIES,
                    delay,
                )
                await asyncio.sleep(delay)
        return await client.put_item(**kwargs)

    def build_bypass_consume(
        self,
        entity_id: str,
        resource: str,
        consumed: dict[str, int],
        shard_id: int = 0,
        *,
        bypass_until_ms: int,
    ) -> dict[str, Any]:
        """The slow path's write for a bypassed existing bucket (#311, ADR-151 §4).

        ``ADD tc`` per limit and the renewed stamp, nothing else: no ``tk``
        debit, no refill, no ``rf`` advance, no reset or window roll, so lifting
        the bypass needs no reset and leaves no debt. Conditioned on the item
        carrying a ``bypass`` stamp, whatever its deadline: a bypass cleared
        since this pass read config fails here, and the acquire is planned
        again, enforced. Only a pass that read bypass config uncached builds
        this write, so it is also the stamp's renewal (ADR-151 decision 8).
        Positional tokens (``#bc{i}``).

        Args:
            consumed: Limit name -> consumption, millitokens.
            bypass_until_ms: The stamp's new deadline, at most T after this
                pass's uncached config read.
        """
        add_parts: list[str] = []
        names: dict[str, str] = {"#byp": schema.BUCKET_FIELD_BYPASS}
        values: dict[str, Any] = {":byp": {"N": str(bypass_until_ms)}}
        for i, (name, amount) in enumerate(consumed.items()):
            names[f"#bc{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_TC)
            values[f":bcd{i}"] = {"N": str(amount)}
            add_parts.append(f"#bc{i} :bcd{i}")
        expression = "SET #byp = :byp"
        if add_parts:
            expression += f" ADD {', '.join(add_parts)}"
        update: dict[str, Any] = {
            "TableName": self.table_name,
            "Key": {
                "PK": {"S": schema.pk_bucket(self._namespace_id, entity_id, resource, shard_id)},
                "SK": {"S": schema.sk_state()},
            },
            "UpdateExpression": expression,
            "ConditionExpression": "attribute_exists(PK) AND attribute_exists(#byp)",
            "ExpressionAttributeNames": names,
            "ExpressionAttributeValues": values,
            # The image tells a cleared bypass from a replaced bucket (#858).
            "ReturnValuesOnConditionCheckFailure": "ALL_OLD",
        }
        return {"Update": update}

    def build_stamp_fix(
        self,
        entity_id: str,
        resource: str,
        shard_id: int = 0,
        *,
        bypass: tuple[int | None, int | None] | None = None,
        soft: dict[str, tuple[int | None, int | None]] | None = None,
    ) -> dict[str, Any]:
        """A rejected slow pass's stamp correction (ADR-151 decisions 4 and 8).

        The stamps only: ``SET`` a deadline or ``REMOVE``, for ``bypass`` and
        each ``b_{name}_soft``, as the config this pass read uncached says.
        Nothing else on the item moves (no ``tk``, ``tc``, ``rf`` or ``vu``),
        so it admits nothing. Each stamp is pinned on its value as read, so a
        fan-out or another pass that changed it since wins and this is a no-op.
        Positional tokens (``#xb``, ``#xo{i}``).

        Args:
            bypass: ``(deadline, read)``: the deadline to set, None to remove;
                the deadline read off the item, None when it carried none.
            soft: Limit name -> ``(deadline, read)``, as for ``bypass``.
        """
        set_parts: list[str] = []
        remove_parts: list[str] = []
        conditions = ["attribute_exists(PK)"]
        names: dict[str, str] = {}
        values: dict[str, Any] = {}
        stamps: list[tuple[str, str, str, tuple[int | None, int | None]]] = []
        if bypass is not None:
            stamps.append(("#xb", ":xb", ":xbr", bypass))
            names["#xb"] = schema.BUCKET_FIELD_BYPASS
        for i, (name, plan) in enumerate(sorted((soft or {}).items())):
            stamps.append((f"#xo{i}", f":xo{i}", f":xr{i}", plan))
            names[f"#xo{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_SOFT)
        for alias, value, pin, (deadline, read) in stamps:
            if deadline is not None:
                set_parts.append(f"{alias} = {value}")
                values[value] = {"N": str(deadline)}
            else:
                remove_parts.append(alias)
            if read is None:
                conditions.append(f"attribute_not_exists({alias})")
            else:
                values[pin] = schema.stamp_value(read)
                conditions.append(f"{alias} = {pin}")
        expression = []
        if set_parts:
            expression.append(f"SET {', '.join(set_parts)}")
        if remove_parts:
            expression.append(f"REMOVE {', '.join(remove_parts)}")
        update: dict[str, Any] = {
            "TableName": self.table_name,
            "Key": {
                "PK": {"S": schema.pk_bucket(self._namespace_id, entity_id, resource, shard_id)},
                "SK": {"S": schema.sk_state()},
            },
            "UpdateExpression": " ".join(expression),
            "ConditionExpression": " AND ".join(conditions),
            "ExpressionAttributeNames": names,
        }
        if values:
            update["ExpressionAttributeValues"] = values
        return {"Update": update}

    async def fix_bucket_stamps(
        self,
        entity_id: str,
        resource: str,
        shard_id: int = 0,
        *,
        bypass: tuple[int | None, int | None] | None = None,
        soft: dict[str, tuple[int | None, int | None]] | None = None,
    ) -> bool:
        """Write :meth:`build_stamp_fix`; False when a pin no longer matched.

        Called by a slow pass about to raise ``RateLimitExceeded``, which
        otherwise writes nothing: an expired stamp config no longer backs then
        kept every rejection on the slow path until refill (review E1). The
        shard's cached state is forgotten once it lands (ADR-147), so the next
        fast rejection is remembered from the corrected item. Any error other
        than a lost pin propagates.
        """
        if bypass is None and not soft:
            return False
        update = self.build_stamp_fix(entity_id, resource, shard_id, bypass=bypass, soft=soft)
        client = await self._get_client()
        try:
            await self._update_item_retrying_conflict(client, stamp=True, **update["Update"])
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            return False
        finally:
            self._forget_written_bucket(update)
        return True

    async def transact_write(
        self, items: list[dict[str, Any]], client_request_token: str | None = None
    ) -> dict[str, Any] | None:
        """Execute a write, using single-item API when possible to halve WCU cost.

        Returns the item's ``ALL_NEW`` attributes for a single-item update
        (free on ``UpdateItem``; a refund pins the image, #721), else ``None``.

        A multi-item transaction is idempotent for ten minutes under its
        ``ClientRequestToken``: an SDK re-send of one whose reply was lost is
        answered without being applied again, instead of failing its own
        conditions. botocore fills in a fresh token for every call that omits
        one; pass ``client_request_token`` only to choose it, and never reuse
        one with a different payload. A single item goes out as a plain
        ``UpdateItem`` / ``PutItem`` / ``DeleteItem``, which takes no token: a
        bucket write among those is not re-sent when its outcome is unknown
        (``_stop_ambiguous_resend``, #731).
        """
        if not items:
            return None

        client = await self._get_client()

        if len(items) == 1:
            item = items[0]
            if "Put" in item:
                await client.put_item(**item["Put"])
            elif "Update" in item:
                response = await client.update_item(**{"ReturnValues": "ALL_NEW", **item["Update"]})
                attributes = response.get("Attributes")
                return attributes if isinstance(attributes, dict) else None
            elif "Delete" in item:
                await client.delete_item(**item["Delete"])
            else:
                await client.transact_write_items(TransactItems=items)
        elif client_request_token is not None:
            await client.transact_write_items(
                TransactItems=items, ClientRequestToken=client_request_token
            )
        else:
            await client.transact_write_items(TransactItems=items)
        return None

    async def write_each(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Write items independently without cross-item atomicity (1 WCU each).

        Each item is dispatched as a single PutItem, UpdateItem, or DeleteItem
        call. Use for unconditional writes (e.g., ADD adjustments) where partial
        success is acceptable.

        Returns one entry per item: the ``Attributes`` an UpdateItem returned
        (non-empty only when the item asked for ``ReturnValues``), else ``{}``.
        """
        if not items:
            return []

        client = await self._get_client()

        results: list[dict[str, Any]] = []
        for item in items:
            response: dict[str, Any] = {}
            try:
                if "Put" in item:
                    await client.put_item(**item["Put"])
                elif "Update" in item:
                    # Refunds, compensation and adjustments: an item a
                    # transaction is writing is contention, never a reason to
                    # fail the acquire or lose a refund (#724), so the write
                    # is retried.
                    response = await self._update_item_retrying_conflict(client, **item["Update"])
                elif "Delete" in item:
                    await client.delete_item(**item["Delete"])
            finally:
                # Also when it raised: a write whose reply was lost may have
                # landed (#731), and a cached state must not hide its tokens.
                self._forget_written_bucket(item)
            results.append(response.get("Attributes", {}))
        return results

    def _forget_written_bucket(self, item: dict[str, Any]) -> None:
        """Forget a bucket shard's cached state once a write to it landed (ADR-147).

        Refunds, releases, rollbacks and compensation all reach DynamoDB here.
        ``build_composite_adjust`` already forgets when the write is built; a
        state an acquire stored between build and landing would otherwise hide
        the returned tokens for up to the TTL.
        """
        op = item.get("Put") or item.get("Update") or item.get("Delete") or {}
        key = op.get("Key") or op.get("Item") or {}
        pk = key.get("PK", {}).get("S", "")
        if "/BUCKET#" not in pk:
            return
        try:
            namespace_id, entity_id, resource, shard_id = schema.parse_bucket_pk(pk)
        except ValueError:
            return
        self._rejection_cache.forget(namespace_id, entity_id, resource, shard_id)

    async def speculative_consume(
        self,
        entity_id: str,
        resource: str,
        consume: dict[str, int],
        ttl_seconds: int | None = None,
        shard_id: int | None = None,
        now_ms: int | None = None,
        avoid_shards: frozenset[int] = frozenset(),
        avoid_parent_shards: frozenset[int] = frozenset(),
        write_budget: fill_instant.WriteBudget | None = None,
    ) -> SpeculativeResult:
        """Attempt speculative UpdateItem with condition check.

        Checks entity cache for cascade metadata. If cache hit + cascade,
        issues child+parent UpdateItems concurrently via asyncio.gather
        and returns nested parent_result.

        When ``shard_id`` is explicitly provided, targets that shard directly
        without cascade logic (used for shard retry).

        Args:
            entity_id: Entity owning the bucket
            resource: Resource name
            consume: Amount per limit (tokens, not milli)
            ttl_seconds: TTL in seconds from now, or None for no TTL change
            shard_id: Explicit shard to target (skips random selection and
                cascade logic). None means auto-select from entity cache.
            now_ms: The caller's "now" (issue #430). The limiter passes the
                same reading it used for its own refill math, so one logical
                ``acquire()`` observes one instant: the ``ttl`` stamp, the
                TTL-expiry guard and the caller's decision all agree. None
                reads the clock once here, for callers outside an acquire.
            avoid_shards: Child shards the rejection cache knows are short
                (ADR-147); the child shard is drawn among the others.
            avoid_parent_shards: The same for the parent's shards on the
                parallel cascade write (ADR-147 phase 2, decision 4).
            write_budget: The writes the whole acquire may still send on items
                storing fill instants (ADR-154): a multi-resource acquire passes
                one shared by every resource. None starts one for this call,
                shared by a cascade's child and parent.

        Returns:
            SpeculativeResult with:
            - On cache hit + cascade + both succeed: parent_result populated
            - On cache miss or non-cascade: parent_result is None
            - On failure: old_buckets from ALL_OLD (or None if bucket missing)
        """
        if now_ms is None:
            now_ms = self._now_ms()
        # Every write of this call draws on one budget (ADR-154): a cascade's
        # child and parent, and every resource of a multi-resource acquire
        # when the limiter passes one. Carried in a context variable, which
        # the concurrent child and parent writes inherit as asyncio tasks and
        # are handed when the sync twin runs them on workers.
        token = _WRITE_BUDGET.set(
            write_budget if write_budget is not None else fill_instant.WriteBudget()
        )
        try:
            return await self._speculative_consume_scoped(
                entity_id,
                resource,
                consume,
                ttl_seconds,
                shard_id,
                now_ms,
                avoid_shards,
                avoid_parent_shards,
            )
        finally:
            _WRITE_BUDGET.reset(token)

    async def _speculative_consume_scoped(
        self,
        entity_id: str,
        resource: str,
        consume: dict[str, int],
        ttl_seconds: int | None,
        shard_id: int | None,
        now_ms: int,
        avoid_shards: frozenset[int],
        avoid_parent_shards: frozenset[int],
    ) -> SpeculativeResult:
        """:meth:`speculative_consume`'s body, inside the acquire's write budget."""

        # Explicit shard_id: direct single-shard consume (shard retry path)
        if shard_id is not None:
            return await self._speculative_consume_single(
                entity_id,
                resource,
                consume,
                ttl_seconds,
                shard_id=shard_id,
                now_ms=now_ms,
            )

        # Check entity cache for parallel cascade opportunity (issue #318)
        cache_key = (self._namespace_id, entity_id)
        cache_entry = self._entity_cache.get(cache_key)

        # `avoid` only when there is something to avoid, so a select_shard that
        # predates it (a test double, a subclass) keeps working unchanged.
        if avoid_shards:
            effective_shard_id, _shard_count = self.select_shard(
                entity_id, resource, avoid=avoid_shards
            )
        else:
            effective_shard_id, _shard_count = self.select_shard(entity_id, resource)

        if cache_entry is not None:
            entity_cascade, parent_id_cached, shards_cached = cache_entry
            # This resource's own policy when an item has shown it (ADR-146);
            # the entity-wide flag is only the guess for a resource not yet
            # seen, and the item the write returns overrules either.
            cascade_cached = self._cascade_cache.get(
                (self._namespace_id, entity_id, resource), entity_cascade
            )
            if cascade_cached and parent_id_cached:
                child_result: SpeculativeResult
                parent_result: SpeculativeResult
                # The parent shards independently of the child (issue #474):
                # its shard comes from the parent's own cached shard_count.
                # Defaulting to shard 0 kept every warm-path cascade write on
                # parent shard 0 — the unmitigated hot partition write
                # sharding exists to protect (GHSA-76rv, issue #116) — and
                # disagreed with the slow path, which draws from that count.
                if avoid_parent_shards:
                    parent_shard_id, _parent_count = self.select_shard(
                        parent_id_cached, resource, avoid=avoid_parent_shards
                    )
                else:
                    parent_shard_id, _parent_count = self.select_shard(parent_id_cached, resource)
                # Two requests, and either can raise after the other landed
                # (#870). Each reports its own outcome, so neither is dropped
                # with the other's error, and a debit known to have landed is
                # listed for the caller to refund.
                landed = _LANDED_DEBITS.get()
                budget = _WRITE_BUDGET.get()

                async def one(target: str, shard: int) -> SpeculativeResult | Exception:
                    # The sync twin can run this on a pool thread or a
                    # greenlet, which does not inherit the caller's context:
                    # hand it the ledger, so a write that lists itself finds
                    # it there too (#869), and the acquire's one write budget
                    # (ADR-154), or each write would draw on a budget of its
                    # own.
                    ledger = _LANDED_DEBITS.set(landed)
                    shared = _WRITE_BUDGET.set(budget)
                    try:
                        outcome = await self._speculative_consume_single(
                            target, resource, consume, ttl_seconds, shard_id=shard, now_ms=now_ms
                        )
                    except Exception as exc:
                        return exc
                    finally:
                        _WRITE_BUDGET.reset(shared)
                        _LANDED_DEBITS.reset(ledger)
                    if outcome.success and landed is not None:
                        landed.append((target, outcome))
                    return outcome

                child_outcome, parent_outcome = await asyncio.gather(
                    one(entity_id, effective_shard_id),
                    one(parent_id_cached, parent_shard_id),
                )
                raised = [
                    outcome
                    for outcome in (child_outcome, parent_outcome)
                    if isinstance(outcome, Exception)
                ]
                if raised:
                    raise _first_refused(raised)
                assert isinstance(child_outcome, SpeculativeResult)
                assert isinstance(parent_outcome, SpeculativeResult)
                child_result, parent_result = child_outcome, parent_outcome
                if parent_result.success:
                    # A failure learns inside _speculative_consume_single; a
                    # success must too, or the parent's cached count never
                    # grows and every later draw lands back on shard 0.
                    #
                    # No `meta`: the parent's shard N>0 was most likely created
                    # by a *child's* cascade slow path, which denormalizes only
                    # the acquiring entity's own flags and so stamps the parent
                    # cascade=False / parent_id=None. Passing that as meta
                    # would downgrade the parent's cache entry, and the next
                    # acquire(parent) would silently stop debiting the
                    # grandparent (the cache has no TTL). Without meta this
                    # still grows the count on an entry that already exists.
                    self._learn_shard_count(
                        parent_id_cached,
                        resource,
                        parent_result.shard_count,
                        sgen=parent_result.sgen,
                    )
                if child_result.success:
                    self._learn_shard_count(
                        entity_id,
                        resource,
                        child_result.shard_count,
                        meta=(child_result.cascade, child_result.parent_id),
                        pgen=child_result.pgen,
                        pinc=child_result.pinc,
                        sgen=child_result.sgen,
                    )
                if self._stamp_is_outdated(entity_id, child_result.pinc, child_result.pgen):
                    # A shard the move's fan-out has not reached yet (ADR-150):
                    # its stamp is older than the cache's, so the parent this
                    # path debited is the right one, and nothing is refunded.
                    child_result.cascade = cascade_cached
                    child_result.parent_id = parent_id_cached
                elif not child_result.success:
                    # A failure image (ALL_OLD) carries the item's own stamp,
                    # and a stamp with a parent_id is this resource's policy
                    # (ADR-146): keep it, so an exhausted child whose policy
                    # does not cascade is judged as such (no parent outranks
                    # it, and the child-only shard retry stays open). With no
                    # image (a missing bucket) or a pre-#684 stamp, the cache's
                    # answer stands, and so does its parent.
                    #
                    # A stamp with a parent generation is a policy too, even
                    # with no parent (ADR-150: a move to no parent), and its
                    # parent is the item's, which a move can make differ from
                    # the one this path wrote to (`debited_parent_id`, below,
                    # which the caller compensates if that write landed). The
                    # image already taught the cache the item's parent, for the
                    # next call.
                    if not child_result.stamp_is_policy:
                        child_result.cascade = cascade_cached
                        child_result.parent_id = parent_id_cached
                child_result.parent_result = parent_result
                # The parent this path debited, which after a move the item's
                # `parent_id` can contradict (ADR-150): the limiter refunds it.
                child_result.debited_parent_id = parent_id_cached
                return child_result

        # Cache miss or non-cascade: single UpdateItem
        result = await self._speculative_consume_single(
            entity_id,
            resource,
            consume,
            ttl_seconds,
            shard_id=effective_shard_id,
            now_ms=now_ms,
        )
        if result.success:
            self._learn_shard_count(
                entity_id,
                resource,
                result.shard_count,
                meta=(result.cascade, result.parent_id),
                pgen=result.pgen,
                pinc=result.pinc,
                sgen=result.sgen,
            )
        if cache_entry is not None and self._stamp_is_outdated(entity_id, result.pinc, result.pgen):
            # An older stamp than the cache's (ADR-150): the cached owner is
            # the one to cascade to, not the one a not-yet-restamped shard names.
            result.cascade = self._cascade_cache.get(
                (self._namespace_id, entity_id, resource), cache_entry[0]
            )
            result.parent_id = cache_entry[1]
        return result

    async def _speculative_consume_single(
        self,
        entity_id: str,
        resource: str,
        consume: dict[str, int],
        ttl_seconds: int | None = None,
        shard_id: int = 0,
        now_ms: int | None = None,
    ) -> SpeculativeResult:
        """One speculative write on one shard, in the shape bypass calls for (#311).

        A pair this process has seen stamped ``bypass`` is written in the
        bypass shape (``tc`` and ``wcu`` only, conditioned on the stamp). If
        that write finds the stamp gone, the bypass was cleared: the cache
        forgets the pair and the request is written again in the enforce
        shape (one failed write, once). An enforce-shaped write that lands on a
        bypassed bucket is admitted by the stamp, refunded (``tk`` only, 1
        WCU, once per process per pair) and the pair is learned (ADR-151
        §3.2). Every other case is exactly today's single write.
        """
        if now_ms is None:
            now_ms = self._now_ms()
        key = (self._namespace_id, entity_id, resource)
        if key in self._bypass_cache:
            result = await self._speculative_consume_once(
                entity_id,
                resource,
                consume,
                ttl_seconds,
                shard_id,
                now_ms,
                bypass_shape=True,
            )
            # An expired stamp (SCHEDULE_BOUNDARY) goes straight to the slow
            # path, which renews or removes it (ADR-151 decision 8): an
            # enforce-shaped write would fail on the same deadline. So does a
            # #724 CONTENTION: nothing was written and there is no image, so
            # nothing says the bypass was cleared, and a second write on the
            # same busy item would only collide again (review D8). Nor does an
            # UNDECIDED: a raise holds the shard, or it is a sibling of another
            # generation than shard 0's (#858), and an enforce-shaped write
            # would be refused the same way.
            if (
                result.success
                or result.bypassed
                or result.failure_reason
                in (
                    SpeculativeFailureReason.BUCKET_MISSING,
                    SpeculativeFailureReason.SCHEDULE_BOUNDARY,
                    SpeculativeFailureReason.CONTENTION,
                    SpeculativeFailureReason.UNDECIDED,
                )
            ):
                return result
        result = await self._speculative_consume_once(
            entity_id,
            resource,
            consume,
            ttl_seconds,
            shard_id,
            now_ms,
            bypass_shape=False,
        )
        if result.success and result.bypassed:
            # The shard the write landed on: a sibling a collapse retired sends
            # the request to shard 0 (`_recover_sibling`).
            await self._refund_bypassed_debit(entity_id, resource, consume, result.shard_id, result)
        return result

    async def _refund_bypassed_debit(
        self,
        entity_id: str,
        resource: str,
        consume: dict[str, int],
        shard_id: int,
        result: SpeculativeResult,
    ) -> None:
        """Give back the ``tk`` an enforce-shaped write debited from a bypassed bucket.

        ``tk`` only: the consumption was real and stays counted in ``tc``. The
        credit trims itself like any other (``lease.write_credit``, #721): a
        reset edge or a refill to capacity landing after the debit would
        otherwise lift the balance above the ceiling — spendable once the
        bypass is lifted — and a quota reset in between would put the old
        period's refund in the new period's allowance (review D6). Its ceilings
        and pins come from the debit's ``ALL_NEW`` image. A failed refund is
        logged and leaves the debit (under-admission, never over).

        Only a legacy item (no ``xi``) can owe one. On an item storing fill
        instants today's write is refused (``attribute_not_exists(xi)``) and
        the fill-instant write that follows is bypass-shaped once its image
        shows the stamp, debiting nothing, quotas included; an enforce-shaped
        one never lands on a stamped item. A credit there would mint a
        quota's tokens, or create a ``tk`` beside a fill instant.
        """
        from .lease import credit_ceilings, credit_image, write_credit

        if any(state.stored_expressed_ms is not None for state in result.buckets):
            return
        deltas = {name: -(amount * 1000) for name, amount in consume.items()}
        image = credit_image(result.buckets)
        ceilings = credit_ceilings(
            [(b.limit_name, b) for b in result.buckets], deltas, self._now_ms(), image, image
        )
        try:
            await write_credit(
                self,
                entity_id,
                resource,
                deltas,
                shard_id,
                ceilings,
                image.pin if image is not None else None,
                counter=False,
            )
        except Exception as exc:
            # The entity id is routinely an API key; never log it, nor the
            # error's text or a traceback, which can quote the item (#893).
            logger.warning(
                "bypass refund failed for resource=%s shard=%d (%s)",
                resource,
                shard_id,
                write_errors.failure_codes(exc),
            )
            return
        for state in result.buckets:
            state.tokens_milli += consume.get(state.limit_name, 0) * 1000

    def _stale_sibling(
        self, key: tuple[str, str, str], shard_id: int, item: dict[str, Any]
    ) -> bool:
        """Whether ``item`` is a shard N>0 of another generation than the one known (#858).

        Only shard 0 says which generation a bucket is in (ADR-157). A sibling
        carrying any other one, newer or older, is not this bucket's shard: an
        orphan a collapse has not deleted, or an item that replaced it. Its
        image is not written to and teaches this process nothing. A process
        that knows no generation for the bucket has not asked shard 0 yet, so
        no sibling agrees with it: unknown is not generation 0.

        So is a sibling carrying a collapse's fence (#859), whatever its
        generation: it is retired, and shard 0 says whether the collapse has
        flipped yet.
        """
        return shard_id != 0 and (
            schema.collapse_fenced(item) or _stamped_sgen(item) != self._bucket_generations.get(key)
        )

    async def _recover_sibling(
        self,
        entity_id: str,
        resource: str,
        consume: dict[str, int],
        ttl_seconds: int | None,
        shard_id: int,
        now_ms: int,
        item: dict[str, Any],
        *,
        bypass_shape: bool,
        recovered: bool,
    ) -> SpeculativeResult:
        """Decide a request whose sibling shard disagrees with the generation known (#858).

        Shard 0 is read again (:meth:`refresh_bucket_generation`, 1 RCU), since
        the disagreement may be this process's own stale cache. Then, with the
        request's own clock reading and write budget:

        - the sibling carries shard 0's generation after all, shard 0 still
          counts it and no collapse has closed it: the write is sent to it
          again;
        - shard 0 is now a single shard (a collapse landed, and the sibling is
          the orphan it has not deleted yet): the write goes to shard 0;
        - anything else, or a second disagreement in one request
          (``recovered``): nothing is written and the answer is ``UNDECIDED``,
          the contended 429, marked ``stale`` so a caller probing for another
          shard keeps the answer it already has.

        A write sent again keeps the caller's ``bypass_shape``: the caller
        reads the result as that shape's.
        """
        key = (self._namespace_id, entity_id, resource)
        target: int | None = None
        if not recovered:
            count = await self.refresh_bucket_generation(entity_id, resource)
            if (
                _stamped_sgen(item) == self._bucket_generations.get(key)
                and shard_id < count
                and not schema.collapse_fenced(item)
            ):
                target = shard_id
            elif count == 1:
                target = 0
        if target is not None:
            return await self._speculative_consume_once(
                entity_id,
                resource,
                consume,
                ttl_seconds,
                target,
                now_ms,
                bypass_shape=bypass_shape,
                recovered=True,
            )
        result = self._image_result(
            item,
            self._deserialize_composite_bucket(item),
            shard_id,
            success=False,
            reason=SpeculativeFailureReason.UNDECIDED,
        )
        result.stale = True
        return result

    async def _speculative_consume_once(
        self,
        entity_id: str,
        resource: str,
        consume: dict[str, int],
        ttl_seconds: int | None,
        shard_id: int,
        now_ms: int,
        *,
        bypass_shape: bool,
        recovered: bool = False,
    ) -> SpeculativeResult:
        """Issue a single speculative UpdateItem on a bucket shard.

        In addition to consuming the application-level limits, this method
        auto-consumes 1 WCU (1000 millitokens) from the ``wcu`` infrastructure
        limit and includes ``wcu tk >= 1000`` in the condition expression.

        Args:
            entity_id: Entity owning the bucket.
            resource: Resource name.
            consume: Amount per limit (tokens, not milli).
            ttl_seconds: TTL in seconds, or None for no TTL change.
            shard_id: Target shard index (default 0).
            now_ms: The caller's "now" (issue #430). Every clock-derived part
                of the write — the ``ttl`` stamp, the ``#ttl > :now_epoch``
                expiry guard and the ``#vu > :vu_now`` schedule-window guard
                (#222) — is derived from this one value.
            bypass_shape: Write the bypass shape (#311): ``ADD tc`` per limit
                and the ``wcu`` debit, no ``tk`` term and no ``vu`` guard,
                conditioned on the item's ``bypass`` stamp. Otherwise every
                balance term (and the ``vu`` guard) also admits on the stamp,
                so an enforce-shaped write on a bypassed bucket never fails.

        Returns:
            SpeculativeResult with shard_id and shard_count populated, and
            ``bypassed`` when the image carries the stamp.
        """
        # The acquire's write budget (ADR-154), set by `speculative_consume`.
        budget = _WRITE_BUDGET.get() or fill_instant.WriteBudget()
        # An item this process has seen storing fill instants is written by
        # ADR-154's two writes, chosen from that image (#819).
        fill_key = (self._namespace_id, entity_id, resource, shard_id)
        bypass_key = (self._namespace_id, entity_id, resource)
        if shard_id and bypass_key not in self._bucket_generations:
            # A sibling, and this process has never learned the bucket's
            # generation: shard 0 is asked first (1 RCU, once), so no sibling
            # is written, or read as generation 0, on a guess (#858).
            await self.learn_bucket_generation(entity_id, resource)
        cached = self._fill_images.get(fill_key)
        if cached is not None and self._stale_sibling(bypass_key, shard_id, cached.item):
            # A sibling's image from another generation than the one known
            # (ADR-157, #858): never written from.
            return await self._recover_sibling(
                entity_id,
                resource,
                consume,
                ttl_seconds,
                shard_id,
                now_ms,
                cached.item,
                bypass_shape=bypass_shape,
                recovered=recovered,
            )
        if cached is not None:
            decided = await self._speculative_consume_fill(
                entity_id,
                resource,
                consume,
                ttl_seconds,
                shard_id,
                now_ms,
                cached.item,
                fresh=False,
                budget=budget,
                bypass_shape=bypass_shape,
                recovered=recovered,
            )
            if decided is not None:
                return decided
            # The cached image would have sent the request elsewhere unwritten;
            # it may be stale (the slow pass that fixed the item stores none),
            # so it was forgotten and today's write asks the item itself.
        client = await self._get_client()

        # Build ADD expression for each limit
        add_parts: list[str] = []
        condition_parts: list[str] = ["attribute_exists(PK)"]
        attr_names: dict[str, str] = {}
        attr_values: dict[str, Any] = {}

        # Tokens come from the loop index, never the limit name (#634): a
        # name `NAME_PATTERN` accepts may contain `.` or `-`, neither legal in
        # an alias or a placeholder. The alias values keep the real attribute
        # names. No `_` in these tokens, so none can collide with the fixed
        # `#wcu_tk` / `:neg_wcu` family below.
        for i, (limit_name, amount) in enumerate(consume.items()):
            amount_milli = amount * 1000
            tk_attr = schema.bucket_attr(limit_name, schema.BUCKET_FIELD_TK)
            tc_attr = schema.bucket_attr(limit_name, schema.BUCKET_FIELD_TC)
            tk_alias = f"#t{i}"
            tc_alias = f"#c{i}"
            neg_val = f":n{i}"
            pos_val = f":p{i}"
            thresh_val = f":h{i}"

            attr_names[tc_alias] = tc_attr
            attr_values[pos_val] = {"N": str(amount_milli)}
            add_parts.append(f"{tc_alias} {pos_val}")
            if bypass_shape:
                # Nothing is spent under bypass: `tc` counts the consumption,
                # `tk` is left exactly as it was (#311).
                continue
            attr_names[tk_alias] = tk_attr
            attr_values[neg_val] = {"N": str(-amount_milli)}
            attr_values[thresh_val] = {"N": str(amount_milli)}
            add_parts.append(f"{tk_alias} {neg_val}")
            # A soft limit (#467, ADR-151) is decided by the server: the item's
            # own `b_{name}_soft` stamp admits it without testing the balance,
            # while the ADD above still debits it — into debt if need be. The
            # client needs no knowledge of which limits are soft, so a stamp
            # changed elsewhere takes effect on the very next write. A soft
            # limit missing from the item fails both halves and goes to the
            # slow path, which seeds it (#633): the stamp admits only beside
            # the limit's `cp`, because a resource- or system-level soft
            # fan-out stamps every bucket, including one created before the
            # limit existed. On the stamp alone the ADD wrote a `tk` with no
            # `cp` that no reader sees, and the seed never ran (review D3). It
            # also needs the balance itself: the entity-level param sync
            # writes `cp` and the stamp but never `tk` (#633), so beside `cp`
            # alone the ADD created a balance nothing granted — no seed, no
            # ADR-145 `gc` — once anything cleared the sync's `vu = 0`
            # (#744 review, an `acquire(limits=...)` pass).
            soft_alias = f"#o{i}"
            soft_cp_alias = f"#oc{i}"
            attr_names[soft_alias] = schema.bucket_attr(limit_name, schema.BUCKET_FIELD_SOFT)
            attr_names[soft_cp_alias] = schema.bucket_attr(limit_name, schema.BUCKET_FIELD_CP)
            # A bypassed bucket admits on its stamp too (#311), so an enforce
            # shape guessed wrong is admitted and refunded, never rejected.
            # Either stamp admits only before its deadline (ADR-151 decision 8).
            condition_parts.append(
                f"(#byp > :vu_now OR ({soft_alias} > :vu_now AND attribute_exists("
                f"{soft_cp_alias}) AND attribute_exists({tk_alias})) OR "
                f"{tk_alias} >= {thresh_val})"
            )
            # An expired soft stamp is sent to the slow path to be renewed or
            # removed; without this, a limit with `tk >= c` would be debited
            # and the stamp never renewed or removed.
            condition_parts.append(
                f"(attribute_not_exists({soft_alias}) OR {soft_alias} > :vu_now)"
            )

        # The bound `now_ms` (#430) judges every stamp's deadline as well as
        # `vu`: one instant per write.
        attr_names["#byp"] = schema.BUCKET_FIELD_BYPASS
        attr_values[":vu_now"] = {"N": str(now_ms)}
        if bypass_shape:
            condition_parts.append("#byp > :vu_now")
        else:
            # An expired stamp is sent to the slow path to be renewed or
            # removed from config read uncached (ADR-151 decision 8). Without
            # this a stamp past its deadline on a bucket with `tk >= c` would
            # be debited silently and never renewed or removed.
            condition_parts.append("(attribute_not_exists(#byp) OR #byp > :vu_now)")

        # Add wcu infrastructure limit consumption (1 WCU = 1000 millitokens per write)
        wcu_tk_attr = schema.bucket_attr(schema.WCU_LIMIT_NAME, schema.BUCKET_FIELD_TK)
        wcu_tc_attr = schema.bucket_attr(schema.WCU_LIMIT_NAME, schema.BUCKET_FIELD_TC)
        attr_names["#wcu_tk"] = wcu_tk_attr
        attr_names["#wcu_tc"] = wcu_tc_attr
        wcu_milli = 1000  # 1 WCU = 1000 millitokens
        attr_values[":neg_wcu"] = {"N": str(-wcu_milli)}
        attr_values[":pos_wcu"] = {"N": str(wcu_milli)}
        attr_values[":thresh_wcu"] = {"N": str(wcu_milli)}
        add_parts.append("#wcu_tk :neg_wcu")
        add_parts.append("#wcu_tc :pos_wcu")
        condition_parts.append("#wcu_tk >= :thresh_wcu")

        update_expr = "ADD " + ", ".join(add_parts)

        # Handle TTL
        if ttl_seconds is not None:
            ttl_epoch = schema.calculate_ttl(now_ms, ttl_seconds)
            update_expr = f"SET #ttl = :ttl {update_expr}"
            attr_names["#ttl"] = "ttl"
            attr_values[":ttl"] = {"N": str(ttl_epoch)}

        # Reject expired-but-not-yet-deleted buckets (DynamoDB TTL is eventual)
        now_epoch = now_ms // 1000
        attr_names["#ttl"] = "ttl"
        attr_values[":now_epoch"] = {"N": str(now_epoch)}
        condition_parts.append("(attribute_not_exists(#ttl) OR #ttl > :now_epoch)")

        # Reject buckets stamped as disabled (ADR-125). The attribute is present
        # only when the bucket is effectively disabled, so this costs nothing on
        # the enabled path.
        attr_names["#disabled"] = schema.BUCKET_FIELD_DISABLED
        condition_parts.append("attribute_not_exists(#disabled)")

        # Never on an item storing fill instants (ADR-154, #818): every write
        # of one stamps `xi`, and this write debits `tk`, which such an item
        # does not hold for its dripping limits. Without the term a stray `tk`
        # beside a fill instant (an older writer's) would admit against it.
        # Only the slow path writes a fill instant until #819.
        attr_names["#xi"] = schema.BUCKET_FIELD_XI
        condition_parts.append("attribute_not_exists(#xi)")

        # A sibling only in the generation shard 0 taught (ADR-157, #858): one
        # carrying another is an orphan a collapse left or an item that
        # replaced the shard, and must not be debited. Shard 0 is not pinned:
        # it is the one item that says which generation the bucket is in.
        if shard_id:
            condition_parts.append(
                schema.generation_pin(
                    self._bucket_generations.get(bypass_key, 0), attr_names, attr_values
                )
            )

        # Never while a raise holds the item (ADR-156): a `tk` it converts is
        # pinned, and this write would break the pin.
        guard, guard_names, guard_values = schema.raise_guard(now_ms)
        condition_parts.append(guard)
        attr_names.update(guard_names)
        attr_values.update(guard_values)

        # Reject a bucket whose schedule window has closed (#222 §2.1). The
        # fast path cannot evaluate a schedule, so `vu` is a precomputed
        # instant: past it, `tk` was materialised under parameters that no
        # longer apply and only the slow path may spend it. Absent means "no
        # schedule, never expires", which is every bucket written before
        # scheduling existed — so this costs nothing on the unscheduled path.
        # Uses the bound `now_ms`; a fresh read here would re-introduce the
        # second clock reading #430 removed, and could straddle the boundary
        # the comparison is about.
        # Bypass spends nothing, so a passed boundary is irrelevant to it: the
        # bypass shape carries no `vu` guard, and the enforce shape's admits on
        # the stamp (#311).
        if not bypass_shape:
            attr_names["#vu"] = schema.BUCKET_FIELD_VU
            condition_parts.append("(#byp > :vu_now OR attribute_not_exists(#vu) OR #vu > :vu_now)")

        condition_expr = " AND ".join(condition_parts)

        try:
            # Retried on a transaction conflict (#724): a slow-path commit, a
            # quota move or a reset may be writing this item right now. A retry
            # re-sends the same `:vu_now` / `:now_epoch` deliberately: one
            # acquire, one instant (#430), and the retries add at most ~175 ms.
            response = await self._update_item_retrying_conflict(
                client,
                TableName=self.table_name,
                Key={
                    "PK": {
                        "S": schema.pk_bucket(self._namespace_id, entity_id, resource, shard_id)
                    },
                    "SK": {"S": schema.sk_state()},
                },
                UpdateExpression=update_expr,
                ConditionExpression=condition_expr,
                ExpressionAttributeNames=attr_names,
                ExpressionAttributeValues=attr_values,
                ReturnValues="ALL_NEW",
                ReturnValuesOnConditionCheckFailure="ALL_OLD",
            )

            # Success: deserialize ALL_NEW
            item = response["Attributes"]
            buckets = self._deserialize_composite_bucket(item)
            cascade = item.get("cascade", {}).get("BOOL", False)
            parent_id = item.get("parent_id", {}).get("S")
            shard_count = int(item.get("shard_count", {}).get("N", "1"))
            bypassed = self._learn_bypass(bypass_key, item, now_ms)
            self._remember_bucket_image(entity_id, resource, shard_id, item, buckets, shard_count)
            return SpeculativeResult(
                success=True,
                buckets=buckets,
                cascade=cascade,
                parent_id=parent_id,
                shard_id=shard_id,
                shard_count=shard_count,
                bypassed=bypassed,
                pgen=_stamped_pgen(item),
                pinc=_stamped_pinc(item),
                sgen=_stamped_sgen(item),
            )

        except ClientError as e:
            if _is_item_transaction_conflict(e):
                # Still contended after the retries: nothing was written and
                # there is no image to judge. Contention, not an outage — the
                # slow path reads the item and commits under its own lock and
                # transaction retry. Never `on_unavailable` (#724).
                return SpeculativeResult(
                    success=False,
                    shard_id=shard_id,
                    failure_reason=SpeculativeFailureReason.CONTENTION,
                )
            if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                old_item = cast(dict[str, Any] | None, e.response.get("Item"))
                if old_item and self._stale_sibling(bypass_key, shard_id, old_item):
                    # Not this bucket's shard (#858): its image teaches nothing.
                    return await self._recover_sibling(
                        entity_id,
                        resource,
                        consume,
                        ttl_seconds,
                        shard_id,
                        now_ms,
                        old_item,
                        bypass_shape=bypass_shape,
                        recovered=recovered,
                    )
                if old_item:
                    old_bypassed = self._learn_bypass(bypass_key, old_item, now_ms)
                    old_buckets = self._deserialize_composite_bucket(old_item)
                    old_shard_count = int(old_item.get("shard_count", {}).get("N", "1"))
                    self._remember_bucket_image(
                        entity_id, resource, shard_id, old_item, old_buckets, old_shard_count
                    )
                    # Denormalized on the item, so a failure knows whether this
                    # entity cascades even with a cold cache — a cascading child
                    # must never be admitted by a child-only shard retry.
                    old_cascade = old_item.get("cascade", {}).get("BOOL", False)
                    old_parent_id = old_item.get("parent_id", {}).get("S")
                    old_pgen = _stamped_pgen(old_item)
                    old_pinc = _stamped_pinc(old_item)
                    # Keep the cached shard_count current from the failure
                    # image so later draws cover every shard (issue #439); the
                    # image also carries cascade/parent_id, so a cold cache
                    # can be populated correctly rather than skipped.
                    self._learn_shard_count(
                        entity_id,
                        resource,
                        old_shard_count,
                        meta=(old_cascade, old_parent_id),
                        pgen=old_pgen,
                        pinc=old_pinc,
                        sgen=_stamped_sgen(old_item),
                    )

                    # Disabled wins over every other classification: retrying on
                    # another shard or doubling shards cannot help (ADR-125).
                    if old_item.get(schema.BUCKET_FIELD_DISABLED, {}).get("BOOL", False):
                        return SpeculativeResult(
                            success=False,
                            old_buckets=old_buckets,
                            cascade=old_cascade,
                            parent_id=old_parent_id,
                            shard_id=shard_id,
                            shard_count=old_shard_count,
                            pgen=old_pgen,
                            pinc=old_pinc,
                            failure_reason=SpeculativeFailureReason.DISABLED,
                        )

                    # A raise holds the shard (ADR-156): refused until it lands
                    # or lapses. Neither a rejection nor a reason to probe or
                    # double: the contended 429.
                    if schema.raise_deadline(old_item, now_ms) is not None:
                        return SpeculativeResult(
                            success=False,
                            old_buckets=old_buckets,
                            cascade=old_cascade,
                            parent_id=old_parent_id,
                            shard_id=shard_id,
                            shard_count=old_shard_count,
                            pgen=old_pgen,
                            pinc=old_pinc,
                            failure_reason=SpeculativeFailureReason.UNDECIDED,
                        )

                    # A `bypass` stamp, or a declared limit's soft stamp, at
                    # or past its deadline (ADR-151 decision 8): neither a
                    # rejection nor a cleared bypass,
                    # but a stamp to renew or remove from config read
                    # uncached, which only the slow path does. Routed like a
                    # closed schedule window — never a 429, never a shard
                    # retry — and checked before the cleared-bypass branch, so
                    # an expired stamp costs no second, enforce-shaped write.
                    expired_stamp = (
                        not old_bypassed and schema.BUCKET_FIELD_BYPASS in old_item
                    ) or (
                        # Only the enforce shape tests a soft stamp.
                        not bypass_shape
                        and any(
                            b.soft_until_ms is not None
                            and b.soft_until_ms <= now_ms
                            and b.limit_name in consume
                            for b in old_buckets
                        )
                    )
                    if expired_stamp:
                        return SpeculativeResult(
                            success=False,
                            old_buckets=old_buckets,
                            cascade=old_cascade,
                            parent_id=old_parent_id,
                            shard_id=shard_id,
                            shard_count=old_shard_count,
                            pgen=old_pgen,
                            pinc=old_pinc,
                            failure_reason=SpeculativeFailureReason.SCHEDULE_BOUNDARY,
                        )

                    # The bypass shape found no stamp: the bypass was cleared.
                    # Not a rejection; the caller writes again, enforced.
                    if bypass_shape and not old_bypassed:
                        return SpeculativeResult(
                            success=False,
                            old_buckets=old_buckets,
                            cascade=old_cascade,
                            parent_id=old_parent_id,
                            shard_id=shard_id,
                            shard_count=old_shard_count,
                            failure_reason=SpeculativeFailureReason.APP_LIMIT_EXHAUSTED,
                        )

                    # A closed schedule window outranks exhaustion (#222 §2.1):
                    # the limits that rejected this write are stale, and the
                    # new window may admit it. Must precede the exhausted
                    # checks, or a boundary reads as a rejection and the caller
                    # sees RateLimitExceeded against limits no longer in force
                    # — and a stale `wcu` reading would double shard_count at
                    # every boundary. Mirrors the condition exactly (`vu > now`
                    # passes), against the same bound `now_ms`. Except a
                    # `vu = 0` on a plain item, which only trims (#680's credit
                    # clamp, the param sync): it is judged as exhausted like any
                    # failure, so a rejection stays one failed write, and only
                    # a request refill would cover takes the slow pass that
                    # clears the stamp (pre-release review: every rejection
                    # cost +2 reads until something was admitted).
                    vu_raw = old_item.get(schema.BUCKET_FIELD_VU, {}).get("N")
                    # An item storing fill instants (ADR-154) refused this
                    # write on its `xi` guard: nothing was written, and the
                    # image is the truth to choose the two writes from, with
                    # the same `now_ms` (Theorem 3(b)). This write was the
                    # request's first.
                    if schema.BUCKET_FIELD_XI in old_item:
                        self._fill_images.store(fill_key, old_item)
                        budget.take()
                        decided = await self._speculative_consume_fill(
                            entity_id,
                            resource,
                            consume,
                            ttl_seconds,
                            shard_id,
                            now_ms,
                            old_item,
                            fresh=True,
                            budget=budget,
                            bypass_shape=bypass_shape,
                            recovered=recovered,
                        )
                        assert decided is not None  # a fresh image always decides
                        return decided
                    if (
                        not old_bypassed
                        and vu_raw is not None
                        and int(vu_raw) <= now_ms
                        and not vu_only_trims(int(vu_raw), old_buckets)
                    ):
                        return SpeculativeResult(
                            success=False,
                            old_buckets=old_buckets,
                            cascade=old_cascade,
                            parent_id=old_parent_id,
                            shard_id=shard_id,
                            shard_count=old_shard_count,
                            pgen=old_pgen,
                            pinc=old_pinc,
                            failure_reason=SpeculativeFailureReason.SCHEDULE_BOUNDARY,
                        )

                    # Classify failure reason (GHSA-76rv)
                    wcu_exhausted = any(
                        b.limit_name == schema.WCU_LIMIT_NAME and b.tokens_milli < 1000
                        for b in old_buckets
                    )
                    # A soft limit cannot have failed the condition (#467).
                    app_exhausted = any(
                        b.limit_name != schema.WCU_LIMIT_NAME
                        and b.fast_path_short(consume.get(b.limit_name, 0))
                        for b in old_buckets
                    )
                    if wcu_exhausted and app_exhausted:
                        reason = SpeculativeFailureReason.BOTH_EXHAUSTED
                    elif wcu_exhausted:
                        reason = SpeculativeFailureReason.WCU_EXHAUSTED
                    else:
                        reason = SpeculativeFailureReason.APP_LIMIT_EXHAUSTED

                    return SpeculativeResult(
                        success=False,
                        old_buckets=old_buckets,
                        cascade=old_cascade,
                        parent_id=old_parent_id,
                        shard_id=shard_id,
                        shard_count=old_shard_count,
                        failure_reason=reason,
                        bypassed=old_bypassed,
                        pgen=old_pgen,
                        pinc=old_pinc,
                    )
                else:
                    self._bypass_cache.discard(bypass_key)
                    return SpeculativeResult(
                        success=False,
                        shard_id=shard_id,
                        failure_reason=SpeculativeFailureReason.BUCKET_MISSING,
                    )
            raise

    def _image_result(
        self,
        item: dict[str, Any],
        states: list[BucketState],
        shard_id: int,
        *,
        success: bool,
        reason: SpeculativeFailureReason | None = None,
        bypassed: bool = False,
    ) -> SpeculativeResult:
        """A speculative result carrying ``item``'s owner stamps and shard count."""
        result = SpeculativeResult(
            success=success,
            cascade=item.get("cascade", {}).get("BOOL", False),
            parent_id=item.get("parent_id", {}).get("S"),
            shard_id=shard_id,
            shard_count=int(item.get("shard_count", {}).get("N", "1")),
            failure_reason=reason,
            bypassed=bypassed,
            pgen=_stamped_pgen(item),
            pinc=_stamped_pinc(item),
            sgen=_stamped_sgen(item),
        )
        if success:
            result.buckets = states
        else:
            result.old_buckets = states
        return result

    @staticmethod
    def _short_once_converted(
        states: list[BucketState],
        consume: dict[str, int],
        now_ms: int,
        vu_closed: bool,
    ) -> list[BucketState] | None:
        """The image as a slow pass would read it, when that pass would reject ``consume``.

        For an image holding a dripping ``tk``, judged as the slow pass would
        judge it (#867): each dripping ``tk`` is converted first, exactly
        (:func:`convert_to_fill_instant`, on copies), where a ``tk`` projection
        floors a shard's rate and reads less than the conversion gives (992
        for 1000 millitokens at 16 shards). The converted states are returned
        so the rejection reads the balance the rejection cache keeps
        (:meth:`_remember_bucket_image`).
        ``None`` when the request fits or only the slow pass can tell.

        With the item's ``vu`` closed, a quota's reset or a schedule's boundary
        may be pending, and only the slow pass applies one. So the request is
        short only when every requested limit drips with no schedule: nothing
        pending can raise those. Any other request is left to the slow path.
        """
        projected = [replace(state) for state in states]
        for state in projected:
            convert_to_fill_instant(state)
        if vu_closed and any(
            state.limit_name in consume and (not state.is_dripping_state or state.sched)
            for state in projected
        ):
            return None
        if would_refill_satisfy(projected, consume, now_ms)[0]:
            return None
        return projected

    def _learn_from_image(
        self,
        entity_id: str,
        resource: str,
        shard_id: int,
        item: dict[str, Any],
        states: list[BucketState],
        *,
        owner: bool,
    ) -> None:
        """What a speculative response teaches: the image and, from a failure, the owner.

        A success leaves the owner and shard count to the caller, as today's
        path does: a cascade parent's write is the child's acquire, and the
        parent's own metadata is learned from its own acquires.
        """
        shard_count = int(item.get("shard_count", {}).get("N", "1"))
        self._fill_images.store((self._namespace_id, entity_id, resource, shard_id), item)
        self._remember_bucket_image(entity_id, resource, shard_id, item, states, shard_count)
        if not owner:
            return
        self._learn_shard_count(
            entity_id,
            resource,
            shard_count,
            meta=(item.get("cascade", {}).get("BOOL", False), item.get("parent_id", {}).get("S")),
            pgen=_stamped_pgen(item),
            pinc=_stamped_pinc(item),
            sgen=_stamped_sgen(item),
        )

    async def _speculative_consume_fill(
        self,
        entity_id: str,
        resource: str,
        consume: dict[str, int],
        ttl_seconds: int | None,
        shard_id: int,
        now_ms: int,
        item: dict[str, Any] | None,
        *,
        fresh: bool,
        budget: fill_instant.WriteBudget,
        bypass_shape: bool = False,
        recovered: bool = False,
    ) -> SpeculativeResult | None:
        """The fast path on an item storing fill instants (ADR-154, #819).

        Each hard limit on the write, the reserved ``wcu`` included, gets one of
        ADR-154's two writes, chosen from ``item``: the not-full write
        (``ADD fi c·S·rp`` under ``t·ra ≤ fi ≤ t·ra + slack``) or the full write
        (``SET fi = t·ra + c·S·rp`` under ``fi < t·ra``), every one pinned on the
        parameters, schedule, shard count and expression instant it was computed
        against (ADR-155). ``fresh`` says ``item`` is a failed write's
        ``ALL_OLD``, the truth at that instant (Theorem 4 chooses from it); an
        image from the cache is a guess, which a utilisation estimate corrects
        (proofs §6). A failed write is retried from its own ``ALL_OLD`` with the
        same ``now_ms`` (Theorem 3(b)), until the request is admitted, past a
        limit's slack (rejected), or out of ``budget`` (``UNDECIDED``, the
        contended 429). A soft limit takes no part and is debited afterwards
        (:meth:`_debit_soft_fill`). A quota on the item keeps today's ``tk``
        terms. Anything the two writes cannot express goes to the slow path as
        ``SCHEDULE_BOUNDARY``: a closed window, a schedule boundary since the
        item's ``xi``, an expired stamp, a limit missing from the item, a
        requested limit that drips but still holds ``tk`` (#867; one a fresh
        image shows its refill cannot cover is ``APP_LIMIT_EXHAUSTED`` instead,
        as on any ``tk`` item: :meth:`_short_once_converted`).

        Returns None, writing nothing, when an image from the cache (not
        ``fresh``) would send the request anywhere but to a write (a route
        above, ``DISABLED``, a live raise marker): it is forgotten, and the
        caller sends today's write, whose failure returns the item as it is.
        A cached image is refreshed only by a fast-path write, so trusted here
        it could keep a shard off the fast path after the slow pass that fixed
        it, or answer 403 after another process lifted a disable.

        Every write is pinned on the bucket generation of the image it was
        chosen from (ADR-157, #858). A failed write whose ``ALL_OLD`` is a
        sibling of another generation than the one known is never retried
        from: :meth:`_recover_sibling` decides (``recovered`` says it already
        has, once, for this request), sending any write of its own in the
        caller's ``bypass_shape``.
        """
        client = await self._get_client()
        fill_key = (self._namespace_id, entity_id, resource, shard_id)
        bypass_key = (self._namespace_id, entity_id, resource)
        while True:
            if item is None:
                self._fill_images.forget(fill_key)
                return SpeculativeResult(
                    success=False,
                    shard_id=shard_id,
                    failure_reason=SpeculativeFailureReason.BUCKET_MISSING,
                )
            seen = item
            states = self._deserialize_composite_bucket(seen)
            by_name = {state.limit_name: state for state in states}
            boundary = SpeculativeFailureReason.SCHEDULE_BOUNDARY

            def _route(reason: SpeculativeFailureReason) -> SpeculativeResult | None:
                if not fresh:
                    # Decided from this process's cached image with no write:
                    # it may predate the slow pass, enable or raise that has
                    # changed the item since, and only a fast-path write
                    # refreshes it. Forget it; the caller asks the item.
                    self._fill_images.forget(fill_key)
                    return None
                return self._image_result(seen, states, shard_id, success=False, reason=reason)

            if item.get(schema.BUCKET_FIELD_DISABLED, {}).get("BOOL", False):
                return _route(SpeculativeFailureReason.DISABLED)
            if schema.raise_deadline(item, now_ms) is not None:
                # A raise holds the shard (ADR-156): every write it would send
                # is refused until the raise lands. The contended 429.
                return _route(SpeculativeFailureReason.UNDECIDED)
            if schema.BUCKET_FIELD_XI not in item:
                # No longer stored as fill instants: the slow path decides.
                self._fill_images.forget(fill_key)
                return _route(boundary)
            bypass_until = schema.decode_stamp(item.get(schema.BUCKET_FIELD_BYPASS))
            bypassed = bypass_until is not None and bypass_until > now_ms
            if bypass_until is not None and not bypassed:
                return _route(boundary)  # an expired stamp is renewed by the slow path
            vu_raw = item.get(schema.BUCKET_FIELD_VU, {}).get("N")
            vu_closed = (
                not bypassed
                and vu_raw is not None
                and int(vu_raw) <= now_ms
                and not vu_only_trims(int(vu_raw), states)
            )
            ttl_raw = item.get("ttl", {}).get("N")
            if ttl_raw is not None and int(ttl_raw) <= now_ms // 1000:
                return _route(boundary)
            if any(name not in by_name for name in consume):
                return _route(boundary)  # the slow path seeds it (#633)
            if not bypassed and any(
                (until := by_name[name].soft_until_ms) is not None and until <= now_ms
                for name in consume
            ):
                return _route(boundary)
            if not bypassed and any(
                by_name[name].fill_instant is None and by_name[name].is_dripping_state
                for name in consume
            ):
                # A limit that drips but still holds `tk`: a quota that a limit
                # change made a rate limit of the same name, whose balance the
                # change left as it was. Only the slow pass converts it (#818).
                # Debited here as a quota's `tk`, its write carries the `vu`
                # guard, which the change's `vu = 0` fails on every send until
                # the budget is spent: the contended 429, for good (#867).
                converted = (
                    self._short_once_converted(states, consume, now_ms, vu_closed)
                    if fresh
                    else None
                )
                if converted is not None:
                    # Short even with its refill counted: exhausted, as on any
                    # item still holding `tk`, so the limiter rejects at once
                    # or tries another shard. A slow pass that only rejects
                    # writes nothing: sent there, the shard would stay
                    # unconverted, pay the slow path's reads on every
                    # rejection and never let a sibling serve the request.
                    # The 429 reads the converted states, as the rejection
                    # cache does (`_remember_bucket_image`): the image's own
                    # floor a sharded refill.
                    return self._image_result(
                        seen,
                        converted,
                        shard_id,
                        success=False,
                        reason=SpeculativeFailureReason.APP_LIMIT_EXHAUSTED,
                    )
                return _route(boundary)
            xi = int(item[schema.BUCKET_FIELD_XI]["N"])

            hard: dict[str, int] = {}  # fill instants the admission write decides
            soft: dict[str, int] = {}  # fill instants debited after admission
            debited: dict[str, int] = {}  # limits still stored as `tk` (quotas)
            counted: dict[str, int] = {}  # `tc` this write adds
            for name, amount in consume.items():
                state = by_name[name]
                milli = amount * 1000
                if bypassed:
                    counted[name] = milli  # nothing is spent under bypass (#311)
                elif state.fill_instant is None:
                    debited[name] = milli
                    counted[name] = milli
                elif state.soft:
                    soft[name] = milli
                else:
                    hard[name] = milli
                    counted[name] = milli
            wcu = by_name.get(schema.WCU_LIMIT_NAME)
            if wcu is not None and wcu.fill_instant is not None:
                hard[schema.WCU_LIMIT_NAME] = 1000  # 1 WCU per write
                counted[schema.WCU_LIMIT_NAME] = 1000
            elif wcu is not None:
                debited[schema.WCU_LIMIT_NAME] = 1000
                counted[schema.WCU_LIMIT_NAME] = 1000
            if vu_closed and debited:
                # A quota's window has closed: only the slow pass re-materialises
                # it. A fill instant alone never waits on `vu` (ADR-155).
                return _route(boundary)
            for name in [*hard, *soft]:
                state = by_name[name]
                if state.sched:
                    crossed = schedule.next_boundary(state.sched, now_ms=xi)
                    if crossed is not None and crossed <= now_ms:
                        return _route(boundary)  # re-expressed by the slow path
            budget.add_limits((entity_id, resource, shard_id), len(hard))

            image = self._fill_images.get(fill_key)
            trusted = fresh or (
                image is not None and self._fill_images.age(image) < self._config_cache_ttl
            )
            writes: dict[str, fill_instant.Write] = {}
            short: set[str] = set()
            for name, milli in hard.items():
                state = by_name[name]
                assert state.fill_instant is not None
                # The parameters in force where the fill instant is expressed:
                # a lagging clock reads it at `xi`, as every reader does
                # (`bucket.fill_instant_at`). At its own clock, across a
                # boundary between the two, the stored value is scaled by
                # another window's refill amount and reads as full at that
                # window's ceiling.
                params = fill_params(state, max(now_ms, xi))
                if fill_instant.exceeds_share(milli, params):
                    if trusted:
                        short.add(name)  # no write can admit it
                        continue
                    # An untrusted image: a write that must fail refreshes it.
                    writes[name] = fill_instant.not_full_write(now_ms, milli, params)
                    continue
                planned = (
                    fill_instant.plan_retry(now_ms, milli, params, state.fill_instant)
                    if fresh
                    else fill_instant.plan_first(
                        now_ms,
                        milli,
                        params,
                        image=state.fill_instant,
                        utilisation_permille=self._fill_images.utilisation(fill_key, name),
                    )
                )
                if planned is None:
                    short.add(name)
                else:
                    writes[name] = planned
            if fresh:
                short |= {
                    name
                    for name, milli in debited.items()
                    if by_name[name].fast_path_short(milli // 1000)
                }
            if short:
                wcu_short = schema.WCU_LIMIT_NAME in short
                user_short = bool(short - {schema.WCU_LIMIT_NAME})
                reason = (
                    SpeculativeFailureReason.BOTH_EXHAUSTED
                    if wcu_short and user_short
                    else SpeculativeFailureReason.WCU_EXHAUSTED
                    if wcu_short
                    else SpeculativeFailureReason.APP_LIMIT_EXHAUSTED
                )
                return self._image_result(
                    item, states, shard_id, success=False, reason=reason, bypassed=bypassed
                )
            if not budget.take():
                return self._image_result(
                    item,
                    states,
                    shard_id,
                    success=False,
                    reason=SpeculativeFailureReason.UNDECIDED,
                    bypassed=bypassed,
                )

            request = self.build_fill_write(
                entity_id,
                resource,
                shard_id,
                {name: (write, by_name[name]) for name, write in writes.items()},
                counted,
                debited,
                now_ms=now_ms,
                ttl_seconds=ttl_seconds,
                expressed_ms=xi,
                shard_count=int(item.get("shard_count", {}).get("N", "1")),
                sgen=_stamped_sgen(item),
                item_sched=(
                    item.get(schema.BUCKET_FIELD_SCHED, {}).get("S"),
                    item.get(schema.BUCKET_FIELD_SCHED_TZ, {}).get("S"),
                ),
                bypassed=bypassed,
                soft_pins={name: by_name[name].soft_until_ms for name in soft},
            )
            try:
                response = await self._update_item_retrying_conflict(
                    client,
                    **request,
                    ReturnValues="ALL_NEW",
                    ReturnValuesOnConditionCheckFailure="ALL_OLD",
                )
            except ClientError as e:
                if _is_item_transaction_conflict(e):
                    return SpeculativeResult(
                        success=False,
                        shard_id=shard_id,
                        failure_reason=SpeculativeFailureReason.CONTENTION,
                    )
                if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise
                old_item = cast(dict[str, Any] | None, e.response.get("Item"))
                if old_item is not None and self._stale_sibling(bypass_key, shard_id, old_item):
                    # Not this bucket's shard (#858): its image teaches nothing.
                    return await self._recover_sibling(
                        entity_id,
                        resource,
                        consume,
                        ttl_seconds,
                        shard_id,
                        now_ms,
                        old_item,
                        bypass_shape=bypass_shape,
                        recovered=recovered,
                    )
                if old_item is not None:
                    old_states = {
                        s.limit_name: s for s in self._deserialize_composite_bucket(old_item)
                    }
                    self._learn_from_image(
                        entity_id,
                        resource,
                        shard_id,
                        old_item,
                        list(old_states.values()),
                        owner=True,
                    )
                    self._learn_bypass(bypass_key, old_item, now_ms)
                    for name in writes:
                        found = old_states.get(name)
                        if found is not None and found.fill_instant is not None:
                            self._fill_images.observe(
                                fill_key,
                                name,
                                found.fill_instant
                                >= fill_instant.stamp(
                                    now_ms,
                                    fill_params(found, max(now_ms, found.expressed_ms or now_ms)),
                                ),
                            )
                item, fresh = old_item, True
                continue

            new_item = response["Attributes"]
            new_states = self._deserialize_composite_bucket(new_item)
            self._learn_from_image(entity_id, resource, shard_id, new_item, new_states, owner=False)
            self._learn_bypass(bypass_key, new_item, now_ms)
            for name, write in writes.items():
                self._fill_images.observe(fill_key, name, write.side is fill_instant.Side.NOT_FULL)
            after_soft, soft_debited = new_states, frozenset[str]()
            if soft:
                try:
                    landed = await self._debit_soft_fill(
                        entity_id, resource, shard_id, soft, new_item
                    )
                except BaseException:
                    # Cancelled with the admitting write landed and the soft
                    # debit in flight (#869). This call will never return that
                    # write, so it is listed for the caller to refund, its
                    # soft debit as not known to have landed (#731).
                    admitted = self._image_result(
                        new_item, new_states, shard_id, success=True, bypassed=bypassed
                    )
                    admitted.soft_debits_lost = frozenset(soft)
                    _list_landed_debit(entity_id, admitted)
                    raise
                if landed is not None:
                    soft_states, soft_debited, followed = landed
                    if not followed:
                        after_soft = soft_states
                    else:
                        # The debit followed a collapse to shard 0 (ADR-157),
                        # another item. The result keeps this shard's image,
                        # the one a refund of the request is pinned on and
                        # follows the collapse from, with the debit applied to
                        # it: the balance `overdrawn` and a hard override read.
                        for state in new_states:
                            if state.limit_name in soft_debited:
                                settle(state, soft[state.limit_name] // 1000, now_ms)
            result = self._image_result(
                new_item, after_soft, shard_id, success=True, bypassed=bypassed
            )
            # Said, so that a refund never returns a debit that was not made.
            result.soft_debits_lost = frozenset(soft) - soft_debited
            return result

    async def _debit_soft_fill(
        self,
        entity_id: str,
        resource: str,
        shard_id: int,
        soft: dict[str, int],
        item: dict[str, Any],
    ) -> tuple[list[BucketState], frozenset[str], bool] | None:
        """Debit the soft limits of an admitted request (ADR-154, ADR-151).

        By ADR-155's debit pair (:meth:`debit_fill_instants`). It never
        rejects; given up after :data:`_SOFT_DEBIT_ATTEMPTS` attempts, or at
        once on an error out of the pair, it loses the reporting (``tc`` and
        the overdraw) and, for a request whose ``limits=`` override declares
        the limit hard, that request's debit (#871). Returns the states of
        the image the debit landed on, the limits it debited and whether that
        image is shard 0's, where the debit followed a collapse (ADR-157), or
        None when it is not known to have landed: given up, or failed, which
        includes a write whose reply was lost and that may have landed.
        """
        try:
            landed = await self._debit_fill_pair(
                entity_id,
                resource,
                shard_id,
                soft,
                item=item,
                attempts=_SOFT_DEBIT_ATTEMPTS,
                generation=None,
            )
        except Exception as exc:
            # The entity id is routinely an API key; never log it, nor the
            # error's text or a traceback, which can quote the item (#893).
            logger.warning(
                "soft debit failed for resource=%s shard=%d (%s)",
                resource,
                shard_id,
                write_errors.failure_codes(exc),
            )
            return None
        if landed is None:
            logger.warning(
                "soft debit given up for resource=%s shard=%d: its reporting is lost",
                resource,
                shard_id,
            )
        return landed

    async def debit_fill_instants(
        self,
        entity_id: str,
        resource: str,
        shard_id: int,
        debits: dict[str, int],
        *,
        item: dict[str, Any] | None = None,
        attempts: int | None = None,
        generation: int | None = None,
    ) -> list[BucketState] | None:
        """Debit fill instants with no admission test (ADR-155): ADR-154's debit pair.

        Each limit in ``debits`` (millitokens) gets the not-full write with no
        upper bound or the full write, so it records ``max(z, t) + c / r`` and
        may go into debt, retried from the failure image with a fresh stamp
        each time (with no admission test it needs no fixed one). A positive
        lease adjustment, or a soft limit's debit after admission. ``item`` is
        the image to start from: this process's cached image when omitted, or
        one read. A schedule boundary since the item's ``xi`` is first
        re-expressed by one pinned write (:meth:`_reexpress_item`).

        Returns the states of the image the debit landed on. A limit the item
        no longer stores as a fill instant (the item deleted or swept, the limit
        removed) is skipped, logged at debug: there is no debt to keep, since a
        recreated bucket starts from its own state (#839, as #721 skips an
        adjustment onto an item that is gone); the limits still held are
        debited, and with none left it returns None. Only the item decides
        that, never this process's cached image, which is read again first.
        With ``attempts`` it gives up after that many failed writes and returns
        None; without, a debit the item still holds is never given up —
        dropping it would forgive the debt — and raises
        ``RateLimiterUnavailable`` after :data:`_DEBIT_ATTEMPTS`, as a
        persistent backend error does (#682).

        Each write is pinned on the bucket generation of the image it was
        planned from (#858). A best-effort debit (``attempts`` with ``item``)
        whose bucket was replaced by one of another generation is given up:
        it belongs to the bucket that admitted the request.

        A debit for a shard N>0 that a collapse has closed or deleted is
        written to shard 0 instead (:meth:`_collapse_root`, ADR-157, #859):
        the collapse's flip takes the shard's balance in there, so the debt is
        kept; for a closed stray the flip does not count, shard 0 is charged
        as the drain would charge it (a best-effort debit, ``attempts``, is
        given up: its refund would have nowhere to go). A closed shard of
        another generation at the key is not the debt's own. ``generation``
        (v0.19.0) is the bucket generation the debt was made in, which tells a
        collapsed shard from one that was swept or replaced; without it the
        generation of the first image is used, and a shard already gone with
        no image is skipped as above.
        """
        landed = await self._debit_fill_pair(
            entity_id,
            resource,
            shard_id,
            debits,
            item=item,
            attempts=attempts,
            generation=generation,
        )
        return None if landed is None else landed[0]

    async def _debit_fill_pair(
        self,
        entity_id: str,
        resource: str,
        shard_id: int,
        debits: dict[str, int],
        *,
        item: dict[str, Any] | None,
        attempts: int | None,
        generation: int | None,
    ) -> tuple[list[BucketState], frozenset[str], bool] | None:
        """:meth:`debit_fill_instants`, saying also which limits it debited, and where.

        The second value names the limits the write that landed debited:
        ``debits`` less those skipped because the item no longer held them. The
        image cannot say it, since a limit skipped on one attempt can be back
        on the item by the one that lands. The third says the write landed on
        shard 0 behind a collapse, not on ``shard_id``.
        """
        client = await self._get_client()
        fill_key = (self._namespace_id, entity_id, resource, shard_id)
        current = item
        # Whether `current` is the item as it stood (the caller's, a read or a
        # write's image), not this process's cache, which may predate the slow
        # pass that seeded or converted a limit: only the item says it is gone.
        fresh = item is not None
        # Whether the debit moved to shard 0 behind a collapse (below).
        followed = False
        if current is None:
            cached = self._fill_images.get(fill_key)
            if cached is not None:
                current = cached.item
            else:
                current = await self._read_bucket_item(entity_id, resource, shard_id)
                fresh = True
        if generation is None and current is not None:
            generation = _stamped_sgen(current)
        for _attempt in range(attempts or _DEBIT_ATTEMPTS):
            if (
                shard_id != 0
                and generation is not None
                and (schema.collapse_fenced(current) or (current is None and fresh))
            ):
                # A collapse closed or deleted the shard (ADR-157): the flip
                # takes its balance into shard 0, and the debit is written
                # there. A closed shard of another generation at the key is
                # not the debit's own, which is gone: a best-effort debit
                # has nothing to follow then, and is not charged for a stray
                # either, since nothing would take its refund. A debit that
                # must be kept lands on whatever bucket is at the key (#858),
                # so behind a closed shard it is charged to shard 0.
                owed = attempts is None
                current = await self._collapse_root(
                    entity_id,
                    resource,
                    generation,
                    gone=current is None or (not owed and _stamped_sgen(current) != generation),
                    owed=owed,
                )
                shard_id, fresh = 0, True
                fill_key = (self._namespace_id, entity_id, resource, 0)
                followed = True
            if (
                attempts is not None
                and item is not None
                and current is not None
                and not followed
                and _stamped_sgen(current) != _stamped_sgen(item)
            ):
                # A best-effort debit belongs to the bucket that admitted the
                # request: one of another generation replaced it (#858).
                return None
            if await self._wait_out_raise(current):
                # A raise held the item (ADR-156): it has landed or lapsed by
                # now, and the item it left is read again.
                current = await self._read_bucket_item(entity_id, resource, shard_id)
                fresh = True
                continue
            by_name = self._held_fill_instants(current)
            if current is None or not by_name or any(name not in by_name for name in debits):
                if not fresh:
                    current = await self._read_bucket_item(entity_id, resource, shard_id)
                    fresh = True
                    continue
                debits = self._skip_gone_fill_debits(current, by_name, debits, resource, shard_id)
                if current is None or not debits:
                    return None
            t_ms = self._now_ms()
            xi = int(current[schema.BUCKET_FIELD_XI]["N"])
            if _crossed_a_boundary(current, by_name.values(), t_ms):
                current = await self._reexpress_item(entity_id, resource, shard_id, current, t_ms)
                fresh = True
                continue
            writes = {
                name: (
                    fill_instant.debit_write(
                        t_ms,
                        milli,
                        fill_params(by_name[name], max(t_ms, xi)),  # read at `xi`, as above
                        image=by_name[name].fill_instant,
                    ),
                    by_name[name],
                )
                for name, milli in debits.items()
            }
            request = self.build_fill_write(
                entity_id,
                resource,
                shard_id,
                writes,
                dict(debits),
                {},
                now_ms=t_ms,
                ttl_seconds=None,
                expressed_ms=xi,
                shard_count=int(current.get("shard_count", {}).get("N", "1")),
                sgen=_stamped_sgen(current),
                item_sched=(
                    current.get(schema.BUCKET_FIELD_SCHED, {}).get("S"),
                    current.get(schema.BUCKET_FIELD_SCHED_TZ, {}).get("S"),
                ),
                guards=False,
            )
            try:
                response = await self._update_item_retrying_conflict(
                    client,
                    **request,
                    ReturnValues="ALL_NEW",
                    ReturnValuesOnConditionCheckFailure="ALL_OLD",
                )
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise
                current = cast(dict[str, Any] | None, e.response.get("Item"))
                fresh = True
                continue
            new_item = response["Attributes"]
            self._fill_images.store(fill_key, new_item)
            self._rejection_cache.forget(self._namespace_id, entity_id, resource, shard_id)
            return self._deserialize_composite_bucket(new_item), frozenset(debits), followed
        if fresh:
            # The last write may have found the item gone or a limit removed.
            debits = self._skip_gone_fill_debits(
                current, self._held_fill_instants(current), debits, resource, shard_id
            )
        if attempts is not None or not debits:
            return None
        raise RateLimiterUnavailable(
            "a fill-instant debit could not land: the bucket kept changing under it",
            stack_name=self.stack_name,
            resource=resource,
        )

    def _held_fill_instants(self, item: dict[str, Any] | None) -> dict[str, BucketState]:
        """The limits ``item`` stores as fill instants, by name.

        Empty when the item is gone or carries no ``xi``.
        """
        if item is None or schema.BUCKET_FIELD_XI not in item:
            return {}
        return {
            state.limit_name: state
            for state in self._deserialize_composite_bucket(item)
            if state.fill_instant is not None
        }

    @staticmethod
    def _skip_gone_fill_debits(
        item: dict[str, Any] | None,
        held: dict[str, BucketState],
        debits: dict[str, int],
        resource: str,
        shard_id: int,
    ) -> dict[str, int]:
        """``debits`` less the limits ``item`` no longer holds as fill instants (#839).

        Each of those is skipped, logged at debug. The entity id is never
        logged: it is routinely an API key.
        """
        gone = sorted(name for name in debits if name not in held)
        if gone:
            logger.debug(
                "fill-instant debit skipped for %s: the bucket for resource=%s shard=%d %s",
                ", ".join(gone),
                resource,
                shard_id,
                "is gone" if item is None else "no longer holds it as a fill instant",
            )
        return {name: milli for name, milli in debits.items() if name in held}

    async def _wait_out_raise(self, item: dict[str, Any] | None) -> bool:
        """Sleep until the live raise marker on ``item`` lapses; False when there is none.

        A write that must land (a debit, a parameter sync, a reset) waits for a
        raise rather than fail (ADR-156): the raise is one transaction, done in
        far less than ``schema.RAISE_MARKER_MS``, the most this waits. A
        collapse's fence (ADR-157) never lapses, so it is never waited for.
        """
        now_ms = self._now_ms()
        deadline = schema.raise_deadline(item, now_ms)
        if deadline is None or schema.collapse_fenced(item):
            return False
        await asyncio.sleep(min(deadline - now_ms, schema.RAISE_MARKER_MS) / 1000)
        return True

    async def _read_bucket_item(
        self, entity_id: str, resource: str, shard_id: int
    ) -> dict[str, Any] | None:
        """One shard's item, strongly consistent, or None when it does not exist."""
        client = await self._get_client()
        response = await client.get_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(self._namespace_id, entity_id, resource, shard_id)},
                "SK": {"S": schema.sk_state()},
            },
            ConsistentRead=True,
        )
        return cast(dict[str, Any] | None, response.get("Item"))

    async def _reexpress_item(
        self,
        entity_id: str,
        resource: str,
        shard_id: int,
        item: dict[str, Any],
        now_ms: int,
    ) -> dict[str, Any] | None:
        """Re-express every fill instant on ``item`` at ``now_ms`` in one pinned write (ADR-155).

        Across every schedule boundary since the item's ``xi``: each window
        drips at its own rate and caps at its own ceiling. Form 3: computed
        from ``item`` and pinned on each fill instant, the parameters and
        ``xi`` as read, so a write landing in between fails it. Returns the
        item as it now stands (``ALL_NEW``, or the failure's ``ALL_OLD``).
        """
        client = await self._get_client()
        states = [s for s in self._deserialize_composite_bucket(item) if s.fill_instant is not None]
        xi = int(item[schema.BUCKET_FIELD_XI]["N"])
        names: dict[str, str] = {"#zxi": schema.BUCKET_FIELD_XI}
        values: dict[str, Any] = {":zxi": {"N": str(now_ms)}, ":zxir": {"N": str(xi)}}
        sets = ["#zxi = :zxi"]
        guard, guard_names, guard_values = schema.raise_guard(now_ms, through_fence=shard_id == 0)
        conditions = ["attribute_exists(PK)", "#zxi = :zxir", guard]
        # Never onto a bucket of another generation than the one read (#858).
        conditions.append(schema.generation_pin(_stamped_sgen(item), names, values))
        names.update(guard_names)
        values.update(guard_values)
        for i, state in enumerate(states):
            express_at(state, now_ms)
            names[f"#zf{i}"] = schema.bucket_attr(state.limit_name, schema.BUCKET_FIELD_FI)
            values[f":zf{i}"] = {"N": str(state.fill_instant)}
            values[f":zfr{i}"] = {"N": str(state.stored_fill_instant)}
            sets.append(f"#zf{i} = :zf{i}")
            conditions.append(f"#zf{i} = :zfr{i}")
            for token, field, value in (
                ("zp", schema.BUCKET_FIELD_CP, state.capacity_milli),
                ("za", schema.BUCKET_FIELD_RA, state.refill_amount_milli),
                ("zr", schema.BUCKET_FIELD_RP, state.refill_period_ms),
            ):
                names[f"#{token}{i}"] = schema.bucket_attr(state.limit_name, field)
                values[f":{token}{i}"] = {"N": str(value)}
                conditions.append(f"#{token}{i} = :{token}{i}")
        try:
            response = await self._update_item_retrying_conflict(
                client,
                TableName=self.table_name,
                Key={
                    "PK": {
                        "S": schema.pk_bucket(self._namespace_id, entity_id, resource, shard_id)
                    },
                    "SK": {"S": schema.sk_state()},
                },
                UpdateExpression="SET " + ", ".join(sets),
                ConditionExpression=" AND ".join(conditions),
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
                ReturnValues="ALL_NEW",
                ReturnValuesOnConditionCheckFailure="ALL_OLD",
            )
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            return cast(dict[str, Any] | None, e.response.get("Item"))
        return cast(dict[str, Any], response["Attributes"])

    def build_fill_write(
        self,
        entity_id: str,
        resource: str,
        shard_id: int,
        writes: dict[str, tuple[fill_instant.Write, BucketState]],
        counted: dict[str, int],
        debited: dict[str, int],
        *,
        now_ms: int,
        ttl_seconds: int | None,
        expressed_ms: int,
        shard_count: int,
        item_sched: tuple[str | None, str | None],
        sgen: int,
        bypassed: bool = False,
        guards: bool = True,
        soft_pins: dict[str, int | None] | None = None,
    ) -> dict[str, Any]:
        """Build one fill-instant write (ADR-154, ADR-155): the ``UpdateItem`` kwargs.

        ``writes`` names each fill instant this write moves, with the state it
        was computed from: the not-full write ``ADD fi :span`` under
        ``:stamp ≤ fi ≤ :upper`` (no upper bound for a debit), or the full
        write ``SET fi = :value`` under ``fi < :stamp``, each pinned on that
        state's stored ``cp`` / ``ra`` / ``rp`` and its own ``sched`` override.
        ``counted`` is the ``tc`` it adds per limit, ``debited`` the limits
        still stored as ``tk`` (quotas) it debits under today's terms. The item
        is pinned on its expression instant ``xi``, ``shard_count`` and the
        hoisted ``sched`` / ``sched_tz``. With ``guards`` (an admission) it
        carries today's guards: the item exists and is not expired, not
        disabled, its ``vu`` window open, and either no ``bypass`` stamp
        (enforce) or a live one (``bypassed``); a soft debit carries only the
        pins. ``soft_pins`` pins each soft limit the admission leaves out on
        the stamp it read, so one a fan-out removed since is decided as hard
        on the retry. ``sgen`` is the bucket generation of the image the write
        was chosen from (ADR-157, 0 for an item carrying none): the item is
        pinned on it, so the write never lands on an item that replaced that
        one (#858). Every token is positional (#634).
        """
        set_parts: list[str] = []
        add_parts: list[str] = []
        conditions: list[str] = ["attribute_exists(PK)"]
        names: dict[str, str] = {}
        values: dict[str, Any] = {}

        for i, (name, (write, state)) in enumerate(writes.items()):
            names[f"#zf{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_FI)
            values[f":zs{i}"] = {"N": str(write.stamp)}
            if write.side is fill_instant.Side.FULL:
                values[f":zv{i}"] = {"N": str(write.stamp + write.span)}
                set_parts.append(f"#zf{i} = :zv{i}")
                conditions.append(f"#zf{i} < :zs{i}")
            else:
                values[f":zd{i}"] = {"N": str(write.span)}
                add_parts.append(f"#zf{i} :zd{i}")
                if write.upper is None:
                    conditions.append(f"#zf{i} >= :zs{i}")
                else:
                    values[f":zu{i}"] = {"N": str(write.upper)}
                    conditions.append(f"#zf{i} BETWEEN :zs{i} AND :zu{i}")
            for token, field, value in (
                ("zp", schema.BUCKET_FIELD_CP, state.capacity_milli),
                ("za", schema.BUCKET_FIELD_RA, state.refill_amount_milli),
                ("zr", schema.BUCKET_FIELD_RP, state.refill_period_ms),
            ):
                names[f"#{token}{i}"] = schema.bucket_attr(name, field)
                values[f":{token}{i}"] = {"N": str(value)}
                conditions.append(f"#{token}{i} = :{token}{i}")
            names[f"#zh{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_SCHED)
            override = state.stored_sched_raw[0] if state.stored_sched_raw else None
            if override is None:
                conditions.append(f"attribute_not_exists(#zh{i})")
            else:
                values[f":zh{i}"] = {"S": override}
                conditions.append(f"#zh{i} = :zh{i}")
            if guards:
                # An expired soft stamp fails the write, so the slow path
                # renews or removes it (ADR-151 decision 8), as today's does.
                names[f"#zg{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_SOFT)
                values[":vu_now"] = {"N": str(now_ms)}
                conditions.append(f"(attribute_not_exists(#zg{i}) OR #zg{i} > :vu_now)")

        for j, (name, milli) in enumerate(counted.items()):
            names[f"#zc{j}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_TC)
            values[f":zc{j}"] = {"N": str(milli)}
            add_parts.append(f"#zc{j} :zc{j}")

        for k, (name, milli) in enumerate(debited.items()):
            names[f"#t{k}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_TK)
            values[f":n{k}"] = {"N": str(-milli)}
            values[f":h{k}"] = {"N": str(milli)}
            add_parts.append(f"#t{k} :n{k}")
            # A soft quota is admitted on its live stamp beside its `cp` and
            # `tk`, as on today's fast path (#467, ADR-151 decision 8).
            names[f"#o{k}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_SOFT)
            names[f"#oc{k}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_CP)
            values[":vu_now"] = {"N": str(now_ms)}
            conditions.append(
                f"((#o{k} > :vu_now AND attribute_exists(#oc{k}) AND attribute_exists(#t{k}))"
                f" OR #t{k} >= :h{k})"
            )
            conditions.append(f"(attribute_not_exists(#o{k}) OR #o{k} > :vu_now)")

        for m, (name, deadline) in enumerate((soft_pins or {}).items()):
            names[f"#zo{m}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_SOFT)
            if deadline is None:
                conditions.append(f"attribute_not_exists(#zo{m})")
            else:
                values[f":zo{m}"] = schema.stamp_value(deadline)
                conditions.append(f"#zo{m} = :zo{m}")

        names["#zxi"] = schema.BUCKET_FIELD_XI
        values[":zxi"] = {"N": str(expressed_ms)}
        conditions.append("#zxi = :zxi")
        names["#zsc"] = "shard_count"
        values[":zsc"] = {"N": str(shard_count)}
        conditions.append(
            "(attribute_not_exists(#zsc) OR #zsc = :zsc)" if shard_count == 1 else "#zsc = :zsc"
        )
        conditions.append(schema.generation_pin(sgen, names, values))
        # Never while a raise holds the item (ADR-156): its pins would break.
        # A debit that admits nothing passes a collapse's fence on shard 0
        # (ADR-157): the collapse's flip is pinned on what it moves.
        guard, guard_names, guard_values = schema.raise_guard(
            now_ms, through_fence=not guards and shard_id == 0
        )
        conditions.append(guard)
        names.update(guard_names)
        values.update(guard_values)
        for token, field, raw in (
            ("zis", schema.BUCKET_FIELD_SCHED, item_sched[0]),
            ("zit", schema.BUCKET_FIELD_SCHED_TZ, item_sched[1]),
        ):
            names[f"#{token}"] = field
            if raw is None:
                conditions.append(f"attribute_not_exists(#{token})")
            else:
                values[f":{token}"] = {"S": raw}
                conditions.append(f"#{token} = :{token}")

        if guards:
            names["#ttl"] = "ttl"
            values[":now_epoch"] = {"N": str(now_ms // 1000)}
            conditions.append("(attribute_not_exists(#ttl) OR #ttl > :now_epoch)")
            if ttl_seconds is not None:
                values[":ttl"] = {"N": str(schema.calculate_ttl(now_ms, ttl_seconds))}
                set_parts.append("#ttl = :ttl")
            names["#disabled"] = schema.BUCKET_FIELD_DISABLED
            conditions.append("attribute_not_exists(#disabled)")
            names["#byp"] = schema.BUCKET_FIELD_BYPASS
            values[":vu_now"] = {"N": str(now_ms)}
            if bypassed:
                conditions.append("#byp > :vu_now")
            else:
                conditions.append("attribute_not_exists(#byp)")
                if debited:
                    # Only for a quota's `tk` terms (its reset edges ride on
                    # `vu`): a fill instant is never pinned on `vu`, which quota
                    # writers also stamp (ADR-155). Its boundaries are caught by
                    # `xi` and the client's schedule evaluation instead.
                    names["#vu"] = schema.BUCKET_FIELD_VU
                    conditions.append("(attribute_not_exists(#vu) OR #vu > :vu_now)")

        expression = []
        if set_parts:
            expression.append("SET " + ", ".join(set_parts))
        if add_parts:
            expression.append("ADD " + ", ".join(add_parts))
        return {
            "TableName": self.table_name,
            "Key": {
                "PK": {"S": schema.pk_bucket(self._namespace_id, entity_id, resource, shard_id)},
                "SK": {"S": schema.sk_state()},
            },
            "UpdateExpression": " ".join(expression),
            "ConditionExpression": " AND ".join(conditions),
            "ExpressionAttributeNames": names,
            "ExpressionAttributeValues": values,
        }

    def build_fill_return(
        self,
        entity_id: str,
        resource: str,
        shard_id: int,
        returns: dict[str, tuple[int, BucketState]],
        *,
        expressed_ms: int,
        shard_count: int,
        counter: bool = True,
        now_ms: int | None = None,
        portions: dict[str, tuple[int, int | None]] | None = None,
    ) -> dict[str, Any]:
        """Build an exact return of fill-instant debits (ADR-155): ``UpdateItem`` kwargs.

        ``returns`` maps a limit to the millitokens returned and the state the
        debit was computed against. Each moves ``fi`` back by the debit's
        span, which is exact on every item with no balance condition: every
        fill instant before now reads as full, so the cap comes for free
        (proofs Lemma 3). ``tc`` goes back too unless ``counter`` is False. The
        write is pinned on the fill instant still existing, the state's stored
        ``cp`` / ``ra`` / ``rp``, the item's ``shard_count`` and its ``xi``: a
        span computed against other parameters would return the wrong amount,
        so a return that fails its pins is dropped (an under-admission). So is
        one that finds a live raise marker at ``now_ms`` (the clock when
        omitted, ADR-156): a raise in progress is pinned on every fill instant.
        It is also pinned on the bucket generation the states were read at
        (ADR-157, #858): a return never lands on the item that replaced the
        debit's own. States not read off an item carry none and pin nothing.

        ``portions`` is for a return spread over the shards its own was split
        into (#857, :meth:`_return_after_raise`). It maps a limit to the part
        this shard takes, in the fill instant's own units, in place of the
        whole return's span, and to the lowest fill instant the write may find,
        or None for no floor: below it, another return has taken the room the
        plan gave this shard. ``tc`` still goes back by the whole return.
        """
        add_parts: list[str] = []
        conditions: list[str] = ["attribute_exists(PK)"]
        names: dict[str, str] = {}
        values: dict[str, Any] = {}
        generation = _returns_generation(returns)
        if generation is not None:
            conditions.append(schema.generation_pin(generation, names, values))
        for i, (name, (milli, state)) in enumerate(returns.items()):
            # The parameters in force at the item's `xi`: the debit's, since
            # the write is pinned on that `xi` (a schedule may override `rp`).
            params = fill_params(state, expressed_ms)
            names[f"#zf{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_FI)
            units, floor = fill_instant.span(milli, params), None
            if portions is not None and name in portions:
                units, floor = portions[name]
            values[f":zd{i}"] = {"N": str(-units)}
            add_parts.append(f"#zf{i} :zd{i}")
            conditions.append(f"attribute_exists(#zf{i})")
            if floor is not None:
                values[f":zl{i}"] = {"N": str(floor)}
                conditions.append(f"#zf{i} >= :zl{i}")
            if counter:
                names[f"#zc{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_TC)
                values[f":zc{i}"] = {"N": str(-milli)}
                add_parts.append(f"#zc{i} :zc{i}")
            for token, field, value in (
                ("zp", schema.BUCKET_FIELD_CP, state.capacity_milli),
                ("za", schema.BUCKET_FIELD_RA, state.refill_amount_milli),
                ("zr", schema.BUCKET_FIELD_RP, state.refill_period_ms),
            ):
                names[f"#{token}{i}"] = schema.bucket_attr(name, field)
                values[f":{token}{i}"] = {"N": str(value)}
                conditions.append(f"#{token}{i} = :{token}{i}")
        names["#zxi"] = schema.BUCKET_FIELD_XI
        values[":zxi"] = {"N": str(expressed_ms)}
        conditions.append("#zxi = :zxi")
        names["#zsc"] = "shard_count"
        values[":zsc"] = {"N": str(shard_count)}
        conditions.append(
            "(attribute_not_exists(#zsc) OR #zsc = :zsc)" if shard_count == 1 else "#zsc = :zsc"
        )
        guard, guard_names, guard_values = schema.raise_guard(
            self._now_ms() if now_ms is None else now_ms, through_fence=shard_id == 0
        )
        conditions.append(guard)
        names.update(guard_names)
        values.update(guard_values)
        return {
            "TableName": self.table_name,
            "Key": {
                "PK": {"S": schema.pk_bucket(self._namespace_id, entity_id, resource, shard_id)},
                "SK": {"S": schema.sk_state()},
            },
            "UpdateExpression": "ADD " + ", ".join(add_parts),
            "ConditionExpression": " AND ".join(conditions),
            "ExpressionAttributeNames": names,
            "ExpressionAttributeValues": values,
        }

    async def return_fill_instants(
        self,
        entity_id: str,
        resource: str,
        shard_id: int,
        returns: dict[str, tuple[int, BucketState]],
        *,
        expressed_ms: int,
        shard_count: int,
        counter: bool = True,
        reserved: dict[str, int] | None = None,
    ) -> bool:
        """Return fill-instant debits exactly (:meth:`build_fill_return`).

        A return that loses its pins (another writer re-expressed or
        reparameterised the item since the debit) is rebuilt against the
        failure's image, its ``xi``, parameters and shard count, and re-sent, up
        to ``_RETURN_ATTEMPTS`` times (ADR-155). Only then, or when the item or
        the limit is gone, is it dropped: an under-admission, logged at debug.
        So is one whose item now belongs to another bucket generation
        (ADR-157, #858): the bucket was replaced, and the replacement never
        lent these tokens. The one generation change a return follows is a
        collapse of this very bucket (:func:`_follows_collapse`), whose shard 0
        still holds the debit. A return to a shard N>0 that the collapse has
        closed or deleted, or that a raise after the collapse created again,
        goes to shard 0 instead (:meth:`_collapse_root`, #859): the flip takes
        the shard's balance, the debit in it, in there. One for a closed stray
        the flip does not count is dropped with the stray's balance.

        A return that finds its shard split since the debit, at a higher
        ``shard_count`` than the one passed in, is spread over that shard and
        the shards split from it (:meth:`_return_after_raise`, #857): the raise
        left the shard at most one new share, so the room the debit made may
        now be on another. ``reserved`` is the caller's own debit per limit in
        millitokens, and the most of each return that may follow to another
        shard; a limit it does not name may follow whole.
        Returns whether it landed. Any other error is raised.
        """
        if not returns:
            return True
        generation = _returns_generation(returns)
        debit_count = shard_count
        client = await self._get_client()
        for _attempt in range(_RETURN_ATTEMPTS):
            request = self.build_fill_return(
                entity_id,
                resource,
                shard_id,
                returns,
                expressed_ms=expressed_ms,
                shard_count=shard_count,
                counter=counter,
            )
            request["ReturnValuesOnConditionCheckFailure"] = "ALL_OLD"
            image: dict[str, Any] | None = None
            refused = False
            try:
                await self._update_item_retrying_conflict(client, **request)
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise
                image = cast(dict[str, Any] | None, e.response.get("Item"))
                refused = True
            finally:
                # Also when it raised: a return whose reply was lost may have
                # landed (#731), and a cached state must not hide its tokens.
                if not refused:
                    self._rejection_cache.forget(self._namespace_id, entity_id, resource, shard_id)
            if not refused:
                return True
            if await self._wait_out_raise(image):
                # A raise held the item (ADR-156): rebuilt from what it left.
                image = await self._read_bucket_item(entity_id, resource, shard_id)
            if shard_id != 0 and generation is not None:
                if image is not None and _stamped_sgen(image) != generation:
                    # Another bucket's shard is at the key, closed or not.
                    # When the debit's bucket was collapsed and raised again
                    # since, the debit went to shard 0 with the shard's balance.
                    root = await self._collapse_root(
                        entity_id, resource, generation, gone=True, owed=False
                    )
                    if root is not None:
                        image, shard_id = root, 0
                elif image is None or schema.collapse_fenced(image):
                    # A collapse closed or deleted the shard (ADR-157): the
                    # flip takes its balance into shard 0, where the return goes.
                    image = await self._collapse_root(
                        entity_id, resource, generation, gone=image is None, owed=False
                    )
                    shard_id = 0
            if image and generation is not None and _stamped_sgen(image) != generation:
                if not _follows_collapse(image, shard_id, generation):
                    logger.debug("Fill-instant return dropped: the bucket was replaced")
                    return False
                generation = _stamped_sgen(image)
                # The collapse left one shard: a raise since then split all of it.
                debit_count = 1
            rebuilt = self._returns_against(image, returns)
            if rebuilt is None or image is None:
                logger.debug("Fill-instant return dropped: the item no longer carries it")
                return False
            returns, expressed_ms, shard_count = rebuilt
            if shard_count > debit_count:
                landed = await self._return_after_raise(
                    entity_id,
                    resource,
                    shard_id,
                    debit_count,
                    image,
                    {name: milli for name, (milli, _state) in returns.items()},
                    reserved,
                    counter=counter,
                )
                if landed is not None:
                    return landed
                # A collapse holds the bucket (ADR-157): sent again, whole,
                # to the shard, or to shard 0 when the collapse closed it.
        logger.debug("Fill-instant return dropped: its pins kept moving")
        return False

    async def _collapse_root(
        self, entity_id: str, resource: str, generation: int, *, gone: bool, owed: bool
    ) -> dict[str, Any] | None:
        """Shard 0's item, when a write to a shard N>0 of ``generation`` belongs there.

        A collapse closes the shards below its count with a fence, takes the
        balance of each one of its generation into shard 0 in its flip, then
        deletes them (ADR-157, #859). No request may move a closed shard's
        balance, so a refund or a debit for a lease on one is written to
        shard 0, where that balance ends up: the total is the same.

        ``gone`` says the write's own shard is not at the key: nothing is, or
        a shard of another generation (closed or not; a debit that must be
        kept is charged to whatever bucket is at the key, #858, so behind a
        closed shard it is never ``gone``). Only a shard 0
        recording the collapse of ``generation`` qualifies then: a shard swept,
        deleted or replaced otherwise has nothing to follow. Not ``gone``, the
        shard is there, closed: a shard 0 still at ``generation``, whose
        collapse has not flipped yet, qualifies too.

        A closed shard of a generation before shard 0's own is a stray the
        flip does not count: its balance is dropped with it, and the drain
        charges shard 0 only what it owes. So a debit that must be kept
        (``owed``) is charged to shard 0, and a refund, or a debit nothing
        would refund, has nowhere to go. Once the drain has deleted the stray
        it is ``gone``, and a debit for it is skipped (#906).
        None when the write has nowhere to go.
        """
        root = await self._read_bucket_item(entity_id, resource, 0)
        if root is None:
            return None
        if gone:
            return root if _follows_collapse(root, 0, generation) else None
        at = _stamped_sgen(root)
        if at <= generation:
            return root if at == generation else None
        # Shard 0 has moved on. Its flip counted the closed shard only when it
        # replaced that very generation; a shard 0 closed again is a later
        # collapse, whose walk closed the shard as a stray (#907: or the image
        # of the shard predates all of that, and its refund is dropped).
        counted = _follows_collapse(root, 0, generation) and not schema.collapse_fenced(root)
        return root if counted or owed else None

    async def _return_after_raise(
        self,
        entity_id: str,
        resource: str,
        shard_id: int,
        debit_count: int,
        image: dict[str, Any],
        returns: dict[str, int],
        reserved: dict[str, int] | None,
        *,
        counter: bool,
    ) -> bool | None:
        """Return debits made on ``shard_id`` when the bucket had ``debit_count`` shards (#857).

        ``image`` is the shard as a refused return found it, at a higher count.
        Each raise since the debit left the shard at most one new share and
        moved the rest of its balance to the shard it split off (ADR-156), so
        the room the debit made is spread over the shard and those shards. The
        shard takes what its room holds and the rest follows the raises' own
        order (``shard_return``), which leaves every shard as the raises would
        have left it had the debit never been made. ``tc`` goes back on the
        shard itself: only it counted the debit. The reserved ``wcu`` never
        follows (it is each partition's own budget), nor more of a limit than
        ``reserved`` names for it.

        Every part is an exact return (:meth:`build_fill_return`, ADR-155): an
        ``ADD`` pinned on its own item's ``xi``, parameters, shard count and
        generation, so a debit landing on any of the shards meanwhile does not
        refuse it. Each also needs the room the plan gave it to still be there.
        One shard is one ``UpdateItem``; more are one ``TransactWriteItems``,
        which lands whole or not at all. A plan refused because a raise, a
        re-expression or another return landed first is made again from a
        fresh read, up to ``_SPLIT_RETURN_ATTEMPTS`` times, then dropped (an
        under-admission). Any other error is raised and nothing is sent again:
        the outcome is unknown, and a return must never land twice (#731). The
        SDK's own re-send of the transaction carries its token, which DynamoDB
        answers without applying it again.

        A schedule boundary since a shard's ``xi`` is applied first
        (:meth:`_reexpress_item`), so every amount is in the units in force,
        and a raise in progress on the shard is waited out before either. A
        collapse of this very bucket landing under the plan is followed
        (:func:`_follows_collapse`), as :meth:`return_fill_instants` follows
        one: shard 0 still holds the debit.

        Nothing is spread over a bucket a collapse has closed (ADR-157, #859):
        no request moves a closed shard N>0, and the flip takes every one of
        them into shard 0. Nor from a shard N>0 that is gone or replaced,
        which a collapse may have deleted. Both are left to the caller, which
        sends the return whole and follows a collapse to shard 0.

        Returns whether it landed, or None when it is the caller's to send.
        """
        client = await self._get_client()
        generation = _stamped_sgen(image)
        current: dict[str, Any] | None = image
        for attempt in range(_SPLIT_RETURN_ATTEMPTS):
            if attempt:
                await asyncio.sleep(_conflict_backoff_s(min(attempt, _ITEM_CONFLICT_MAX_RETRIES)))
                current = await self._read_bucket_item(entity_id, resource, shard_id)
            if current is not None and _follows_collapse(current, shard_id, generation):
                # A collapse of this very bucket landed under the plan
                # (ADR-157): shard 0 still holds the debit, and any raise
                # since then split all of it.
                generation = _stamped_sgen(current)
                debit_count = 1
            if schema.collapse_fenced(current) or (
                shard_id != 0 and (current is None or _stamped_sgen(current) != generation)
            ):
                return None
            if current is None or _stamped_sgen(current) != generation:
                logger.debug("Fill-instant return dropped: the bucket was replaced")
                return False
            if await self._wait_out_raise(current):
                # A raise holds the shard (ADR-156), and refuses a
                # re-expression as it refuses a return: read what it leaves.
                continue
            now_ms = self._now_ms()
            count = shard_raise.stored_count(current)
            items = {shard_id: current}
            held = {shard_id: self._held_fill_instants(current)}
            owed = {name: milli for name, milli in returns.items() if name in held[shard_id]}
            if not owed:
                logger.debug("Fill-instant return dropped: the item no longer carries it")
                return False
            if _crossed_a_boundary(current, held[shard_id].values(), now_ms):
                await self._reexpress_item(entity_id, resource, shard_id, current, now_ms)
                continue
            follows = {
                name: 0
                if name == schema.WCU_LIMIT_NAME
                else min(milli, (reserved or {}).get(name, milli))
                for name, milli in owed.items()
            }
            own = {name: _fill_room(current, held[shard_id][name], now_ms) for name in owed}
            order = shard_return.fill_order(shard_id, debit_count, count)[:_SPLIT_RETURN_SHARDS]
            if len(order) > 1 and any(
                follows[name] and fill_instant.span(milli, own[name].params) > own[name].room
                for name, milli in owed.items()
            ):
                # The shard cannot hold all of it: read the shards split from it.
                for item in await self._batch_get_all(
                    [
                        {
                            "PK": {
                                "S": schema.pk_bucket(self._namespace_id, entity_id, resource, slot)
                            },
                            "SK": {"S": schema.sk_state()},
                        }
                        for slot in order[1:]
                    ],
                    consistent_read=True,
                    context="return after a raise",
                    resource=resource,
                ):
                    # One at another count or generation is not this bucket's.
                    if (
                        shard_raise.stored_count(item) == count
                        and _stamped_sgen(item) == generation
                    ):
                        slot = schema.parse_bucket_pk(item["PK"]["S"])[3]
                        items[slot] = item
                        held[slot] = self._held_fill_instants(item)
            marked = [item for item in items.values() if schema.raise_deadline(item, now_ms)]
            if marked:
                # A raise holds one of them (ADR-156): planned from what it leaves.
                await self._wait_out_raise(marked[0])
                continue
            stale = [
                slot
                for slot, item in items.items()
                if slot != shard_id
                and held[slot]
                and _crossed_a_boundary(item, held[slot].values(), now_ms)
            ]
            for slot in stale:
                await self._reexpress_item(entity_id, resource, slot, items[slot], now_ms)
            if stale:
                continue
            portions: dict[int, dict[str, tuple[int, int | None]]] = {shard_id: {}}
            for name, milli in owed.items():
                params = own[name].params
                rooms = {
                    slot: _fill_room(items[slot], held[slot][name], now_ms)
                    for slot in order
                    if slot in items and name in held[slot]
                }
                plan = shard_return.plan_return(
                    # A shard under other parameters counts in other units.
                    {slot: found.room for slot, found in rooms.items() if found.params == params},
                    shard_id,
                    fill_instant.span(milli, params),
                    fill_instant.span(follows[name], params),
                )
                for slot, units in plan.items():
                    kept = min(units, rooms[slot].room)
                    floor = rooms[slot].stamp + kept if kept else None
                    portions.setdefault(slot, {})[name] = (units, floor)
            writes = [
                self.build_fill_return(
                    entity_id,
                    resource,
                    slot,
                    {
                        name: (owed[name] if slot == shard_id else 0, held[slot][name])
                        for name in parts
                    },
                    expressed_ms=int(items[slot][schema.BUCKET_FIELD_XI]["N"]),
                    shard_count=count,
                    counter=counter and slot == shard_id,
                    now_ms=now_ms,
                    portions=parts,
                )
                for slot, parts in portions.items()
            ]
            refused = False
            try:
                if len(writes) == 1:
                    await self._update_item_retrying_conflict(client, **writes[0])
                else:
                    await client.transact_write_items(
                        TransactItems=[{"Update": write} for write in writes]
                    )
            except ClientError as e:
                lost_condition = (
                    e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"
                )
                if not lost_condition and not _is_lost_race(e):
                    raise
                refused = True
            finally:
                # Also when it raised: a return whose reply was lost may have
                # landed (#731), and a cached state must not hide its tokens.
                if not refused:
                    for slot in portions:
                        self._rejection_cache.forget(self._namespace_id, entity_id, resource, slot)
            if not refused:
                return True
        logger.debug("Fill-instant return dropped: the shards it was split over kept moving")
        return False

    def _returns_against(
        self,
        image: dict[str, Any] | None,
        returns: dict[str, tuple[int, BucketState]],
    ) -> tuple[dict[str, tuple[int, BucketState]], int, int] | None:
        """``returns`` rebuilt against the item as a failed return found it.

        Each limit the item still stores as a fill instant, with its parameters
        and the item's ``xi`` and shard count as they now stand; None when the
        item is gone or carries none of them.
        """
        if image is None or schema.BUCKET_FIELD_XI not in image:
            return None
        states = {state.limit_name: state for state in self._deserialize_composite_bucket(image)}
        rebuilt = {
            name: (milli, states[name])
            for name, (milli, _state) in returns.items()
            if name in states and states[name].fill_instant is not None
        }
        if not rebuilt:
            return None
        return (
            rebuilt,
            int(image[schema.BUCKET_FIELD_XI]["N"]),
            int(image.get("shard_count", {"N": "1"})["N"]),
        )

    def _learn_bypass(self, key: tuple[str, str, str], item: dict[str, Any], now_ms: int) -> bool:
        """Learn a pair's bypass mode from the item a write returned (#311).

        The item overrules the cache in both directions: a stamp teaches it,
        and an image without one makes it forget. The cache means "stamped",
        so it keeps a pair whose stamp has expired: the bypass-shaped write
        then fails on the deadline and the slow path renews or removes it
        (ADR-151 decision 8). The return value means **live**: stamped, and
        before its deadline at ``now_ms``.
        """
        deadline = schema.decode_stamp(item.get(schema.BUCKET_FIELD_BYPASS))
        if deadline is not None:
            self._bypass_cache.add(key)
        else:
            self._bypass_cache.discard(key)
        return deadline is not None and deadline > now_ms

    def _learn_shard_count(
        self,
        entity_id: str,
        resource: str,
        observed: int,
        *,
        meta: tuple[bool, str | None] | None = None,
        pgen: int | None = None,
        pinc: str | None = None,
        sgen: int | None = None,
    ) -> int:
        """Record an observed shard_count in the entity cache, monotonically.

        The cache never shrinks: a shard N>0 item can carry a stale, lower
        ``shard_count`` (propagation lag), and shard 0 itself can lag its
        siblings after a TTL re-create. Adopting a lower value would narrow
        the draw range and stamp the next client-created shard with the
        lowered count (issue #439). ``meta`` supplies ``(cascade, parent_id)``
        for a new entry; without it an unknown entity is left uncached.
        ``pgen`` / ``pinc`` are the parent generation and incarnation the same
        item carries (ADR-150), or None when it carries none. A stamp older
        than the newest this process has seen for the entity (same
        incarnation, lower generation: a shard a move's fan-out has not
        reached) leaves the cached owner alone and teaches no policy; any
        other stamp with a generation becomes the newest seen.

        ``sgen`` is the bucket generation the same item carries (ADR-157; 0 for
        an item with none), or None when the caller has no item. Within one
        generation the count is monotonic as above. A **newer** generation
        replaces the cached count, which may go down, and forgets this bucket's
        rejection and fill-instant images (they describe shards that may no
        longer exist); an **older** one is ignored, so a shard a collapse has
        not yet deleted cannot put the old count back.

        Returns:
            The count now cached (``observed`` when nothing was cached).
        """
        cache_key = (self._namespace_id, entity_id)
        replace = False
        if sgen is not None:
            gen_key = (self._namespace_id, entity_id, resource)
            known = self._bucket_generations.get(gen_key)
            if known is None or sgen > known:
                replace = known is not None
                self._bucket_generations[gen_key] = sgen
            elif sgen < known:
                entry = self._entity_cache.get(cache_key)
                return entry[2].get(resource, 1) if entry is not None else 1
        if meta is not None and pgen is not None:
            if self._stamp_is_outdated(entity_id, pinc, pgen):
                meta = None
            else:
                self._owner_stamp_cache[cache_key] = (pinc, pgen)
        entry = self._entity_cache.get(cache_key)
        if entry is None:
            if meta is None:
                return observed
            cascade, parent_id = meta
            shards: dict[str, int] = {}
        else:
            cascade, parent_id = meta if meta is not None else (entry[0], entry[1])
            shards = dict(entry[2])
        if replace:
            count = observed
            self._rejection_cache.forget_bucket(self._namespace_id, entity_id, resource)
            self._fill_images.forget_bucket(self._namespace_id, entity_id, resource)
        else:
            count = max(observed, shards.get(resource, 1))
        shards[resource] = count
        self._entity_cache[cache_key] = (cascade, parent_id, shards)
        if meta is not None and (meta[1] is not None or pgen is not None):
            # `meta` comes off this entity's own item for this resource, whose
            # `cascade` is the policy resolved for exactly that pair (ADR-146).
            # A stamp without `parent_id` is not one unless it carries a parent
            # generation (ADR-150, a move to no parent): an older version wrote
            # it for a parent from its child's view (#684), so it teaches nothing.
            self._cascade_cache[(self._namespace_id, entity_id, resource)] = meta[0]
        return count

    def _cache_owner_from_meta(self, entity_id: str, entity: Entity) -> None:
        """Teach the entity cache the owner a META record names, unless it is older (ADR-150).

        An eventually consistent META read can return a replica from before a
        move: the same incarnation at a lower parent generation than this
        process has already seen. Adopting it would put the old parent back,
        and the warm path would then debit the old parent, be overruled by the
        child's item and refund it (+2 WCU, never an over-admission). Such a
        read keeps the cached cascade and parent and records nothing; any
        other read replaces them and becomes the newest stamp seen. Shard
        counts are kept either way.
        """
        if self._stamp_is_outdated(entity_id, entity.incarnation, entity.parent_generation):
            return
        cache_key = (self._namespace_id, entity_id)
        shards = self._entity_cache.get(cache_key, (False, None, {}))[2]
        self._entity_cache[cache_key] = (entity.cascade, entity.parent_id, shards)
        self._owner_stamp_cache[cache_key] = (entity.incarnation, entity.parent_generation)

    def _stamp_is_outdated(self, entity_id: str, pinc: str | None, pgen: int | None) -> bool:
        """Whether an item's owner stamp is older than the newest seen (ADR-150).

        Older means the same incarnation and a lower parent generation. A
        stamp of another incarnation is not comparable, and is never older.
        """
        if pgen is None:
            return False
        newest = self._owner_stamp_cache.get((self._namespace_id, entity_id))
        return newest is not None and newest[0] == pinc and pgen < newest[1]

    def _remember_bucket_image(
        self,
        entity_id: str,
        resource: str,
        shard_id: int,
        item: dict[str, Any],
        buckets: list[BucketState],
        shard_count: int,
    ) -> None:
        """Keep the bucket state a speculative response showed (ADR-147).

        Free: the image rode on the response. ``vu``, the item's ``ttl`` and
        its ``disabled`` stamp ride along so the cache can refuse to reject
        from a state the slow path would re-materialise, recreate or answer
        with ``ResourceDisabled``.
        """
        if schema.BUCKET_FIELD_BYPASS in item:
            # A bypassed bucket is never rejected locally (#311): its balance
            # says nothing about admission. Keyed on the stamp being present,
            # live or not: an expired one goes to the slow path, and skipping
            # it here can only under-reject (ADR-151 decision 8).
            self._rejection_cache.forget(self._namespace_id, entity_id, resource, shard_id)
            return
        if schema.BUCKET_FIELD_XI in item and any(
            state.fill_instant is None and state.is_dripping_state for state in buckets
        ):
            # A dripping limit still held as `tk` on an item storing fill
            # instants: a quota that a limit change made a rate limit (#867).
            # Kept as the slow pass reads it, converted exactly, on copies: a
            # `tk` projection floors a sharded refill, and the cache would
            # steer a request off a shard that holds what it asks for.
            buckets = [replace(state) for state in buckets]
            for state in buckets:
                convert_to_fill_instant(state)
        vu_raw = item.get(schema.BUCKET_FIELD_VU, {}).get("N")
        ttl_raw = item.get("ttl", {}).get("N")
        self._rejection_cache.store(
            self._namespace_id,
            entity_id,
            resource,
            shard_id,
            buckets,
            shard_count=shard_count,
            vu_ms=int(vu_raw) if vu_raw is not None else None,
            ttl_epoch=int(ttl_raw) if ttl_raw is not None else None,
            disabled=item.get(schema.BUCKET_FIELD_DISABLED, {}).get("BOOL", False),
            # Only a stamp carrying `parent_id` is a policy (ADR-146, #684).
            cascades=bool(
                item.get("cascade", {}).get("BOOL", False) and item.get("parent_id", {}).get("S")
            ),
            parent_id=item.get("parent_id", {}).get("S"),
        )

    def select_shard(
        self,
        entity_id: str,
        resource: str,
        shard_id: int | None = None,
        shard_count: int | None = None,
        avoid: frozenset[int] = frozenset(),
    ) -> tuple[int, int]:
        """Pick the bucket shard an acquire should target (GHSA-76rv, issue #439).

        This is the only place a shard is drawn. The speculative fast path
        draws here, and the slow path reuses whatever shard the fast path
        already selected (passing it back as ``shard_id``) so a
        ``BUCKET_MISSING`` on shard N reads and creates shard N — never a
        second random draw that lands on shard 0 again.

        Selection is ``random.randrange(shard_count)`` from the cached
        shard_count, not a hash of the entity id: every call re-picks, which
        is what spreads one hot entity's writes across all of its shards.

        Args:
            entity_id: Entity owning the bucket.
            resource: Resource name.
            shard_id: Explicit shard to honour verbatim, or None to draw one.
            shard_count: Count observed by the caller (e.g. on a speculative
                failure image, which never updates the cache); None reads
                the entity cache.
            avoid: Shards the rejection cache knows cannot fit this request
                (ADR-147). The draw is uniform over the others; when every
                shard is in it the caller has already rejected, so it is
                ignored rather than leaving nothing to draw from.

        Returns:
            ``(shard_id, shard_count)`` with shard_count from the argument or
            the entity cache (1 when unknown).
        """
        if shard_count is None:
            cache_key = (self._namespace_id, entity_id)
            cache_entry = self._entity_cache.get(cache_key)
            shard_count = cache_entry[2].get(resource, 1) if cache_entry is not None else 1
        if shard_id is None:
            candidates = [s for s in range(shard_count) if s not in avoid] if avoid else []
            if candidates:
                shard_id = random.choice(candidates)
            else:
                shard_id = random.randrange(shard_count) if shard_count > 1 else 0
        return shard_id, shard_count

    async def bump_shard_count(self, entity_id: str, resource: str, current_count: int) -> int:
        """Double shard_count on shard 0 via conditional write.

        Shard 0 is the source of truth for shard_count. The conditional
        expression ``shard_count = :old`` prevents double-bumping when
        multiple clients race to double concurrently. Also updates the
        entity cache with the new shard_count.

        Args:
            entity_id: Entity owning the bucket.
            resource: Resource name.
            current_count: Current shard_count to double.

        Returns:
            The new shard_count (doubled), or — if another writer changed
            shard 0 first (ConditionalCheckFailedException) — shard 0's count
            read from the failed write's ALL_OLD image: larger after another
            client's doubling, so the loser draws from the new shard range
            instead of caching its stale count and landing back on the
            exhausted shard (issue #439), smaller after a collapse. The count this
            process already knows when the write is throttled, still
            conflicts after its retries or is refused at ``MAX_SHARD_COUNT``:
            the cached one when a bucket generation is known (larger after
            another doubling, smaller after a collapse), else the larger of
            it and ``current_count``. Nothing was doubled, and a warning is
            logged for a throttle (#885).

        The siblings are stamped in the bucket generation shard 0 doubled in
        (:meth:`_propagate_shard_count`, #876). A write to shard 0 whose
        outcome is unknown (no reply, a 5xx, or any error after the SDK sent
        it twice) is settled by one strongly consistent read of shard 0
        (1 RCU, #888): when it stores the new count the doubling is done, and
        the siblings are stamped; left unstamped they kept the old count and
        too large a share (1250 admitted against 1000).

        Raises:
            ClientError: Any other failure of the write. Inside ``acquire()``
                the limiter logs it and decides the request on the shard it
                has (#885), except an IAM denial, which ``acquire()`` raises
                as ``PermissionDenied`` under every mode (#751). A sibling
                stamp that is denied is raised too, once every sibling was
                tried (#888); any other failed stamp is logged. A denied
                re-send of a doubling that had landed is raised as well, once
                the siblings were stamped and the count learned.
        """
        cache_key = (self._namespace_id, entity_id)
        meta = None if cache_key in self._entity_cache else (False, None)
        generation: int | None = None
        # The generation to stamp the siblings in, when this call owns that.
        stamp_generation: int | None = None
        denied: Exception | None = None
        held = self._cached_bucket(entity_id, resource)
        if current_count >= schema.MAX_SHARD_COUNT:
            # Refused: the share per shard would fall below what a request
            # can use, and an exhausted shard must not drive doubling forever
            # (ADR-133). Warn once per (entity, resource); #475 adds a metric.
            if (entity_id, resource) not in self._shard_cap_warned:
                self._shard_cap_warned.add((entity_id, resource))
                # Deduplicated per (entity, resource), but the entity id is not
                # logged: entity ids are routinely API keys and must not be
                # written to logs in clear text (py/clear-text-logging-sensitive
                # -data). Per-entity attribution belongs on the metric in #475.
                logger.warning(
                    "shard_count for resource=%s is at MAX_SHARD_COUNT=%d; "
                    "refusing to double further",
                    resource,
                    schema.MAX_SHARD_COUNT,
                )
            if held[0] is not None:
                return held[1]  # shard 0 was not asked: see the last exit below
            return self._learn_shard_count(entity_id, resource, current_count, meta=meta)

        new_count = current_count * 2
        client = await self._get_client()
        # What the caller was handling when it called is not an error of these
        # writes (#891): a tool or a backend may call this from an `except`
        # block of its own. Inside acquire() the request's boundary stands.
        with _callers_errors_set_aside():
            try:
                response = await self._update_item_retrying_conflict(
                    client,
                    stamp=True,
                    TableName=self.table_name,
                    Key={
                        "PK": {"S": schema.pk_bucket(self._namespace_id, entity_id, resource, 0)},
                        "SK": {"S": schema.sk_state()},
                    },
                    UpdateExpression="SET shard_count = :new",
                    # Never while a collapse holds shard 0 closed or still has
                    # shards to drain (ADR-157, #859): the slots a doubling adds
                    # may still hold them.
                    ConditionExpression=(
                        "shard_count = :old AND attribute_not_exists(#dc)"
                        " AND (attribute_not_exists(#rx) OR #rx < :fence)"
                    ),
                    ExpressionAttributeNames={
                        "#dc": schema.BUCKET_FIELD_DRAIN_COUNT,
                        "#rx": schema.BUCKET_FIELD_RAISE,
                    },
                    ExpressionAttributeValues={
                        ":old": {"N": str(current_count)},
                        ":new": {"N": str(new_count)},
                        ":fence": {"N": str(schema.COLLAPSE_FENCE)},
                    },
                    # The item as doubled says which generation it doubled in.
                    ReturnValues="ALL_NEW",
                    ReturnValuesOnConditionCheckFailure="ALL_OLD",
                )
                effective_count = new_count
                stamp_generation = generation = _stamped_sgen(response.get("Attributes") or {})
            except ClientError as e:
                # A denial or an overflow behind a reply of any code is one, never
                # a lost race or a throttle (`_refusal_in`, #891).
                refusal = _refusal_in(e)
                code = e.response.get("Error", {}).get("Code")
                lost = refusal is None and code == "ConditionalCheckFailedException"
                # Any other error may hide a write that landed (#888).
                landed = (
                    None if lost else await self._doubling_landed(entity_id, resource, new_count, e)
                )
                if lost:
                    # Another writer changed shard 0 first: a doubling, or a
                    # collapse. Without an image keep what we knew.
                    winner = cast(dict[str, Any] | None, e.response.get("Item")) or {}
                    winner_count = int(winner.get("shard_count", {}).get("N", str(current_count)))
                    effective_count = winner_count
                    # The SDK may have sent this write twice (#731): when the first
                    # send landed and its reply was lost, the second fails on the
                    # count we wrote ourselves, and nobody else will update the
                    # siblings (1250 admitted against 1000). Their stamps are
                    # conditional, so doing it beside a real winner is a no-op.
                    if _was_resent(e) and winner_count == new_count:
                        stamp_generation = _stamped_sgen(winner)
                    if "shard_count" in winner:
                        # The image is shard 0's own answer, and shard 0 owns the
                        # count (#877): it is taken by the rule every consistent
                        # read of shard 0 follows (#882), never as the larger of
                        # it and the count handed in, which was read off an
                        # earlier image and put a collapsed bucket's count back.
                        # When the cache moved while the write was in flight, the
                        # image is learned like any other below: a newer
                        # generation replaces, an equal one only raises the count.
                        # Unless it still knows no generation: only a count moved,
                        # one no answer of shard 0 taught (a doubling that heard
                        # nothing learns the count it was handed), and learned
                        # beside it this image left that count cached under the
                        # generation it carries.
                        generation = _stamped_sgen(winner)
                        cached = self._cached_bucket(entity_id, resource)
                        self._settle_bucket_generation(
                            entity_id,
                            resource,
                            cached if cached[0] is None else held,
                            (winner_count, generation),
                        )
                elif landed is not None:
                    # Shard 0 stores the new count: the doubling is done.
                    effective_count = new_count
                    stamp_generation = generation = landed
                    # A re-send that was denied is still a denial (#751): raised
                    # below, once the siblings were tried and the count learned.
                    denied = refusal
                elif refusal is not None:
                    raise refusal
                elif _is_item_transaction_conflict(e):
                    # Shard 0 stayed contended through the retries (#724): skip
                    # this doubling rather than fail the acquire. The caller's slow
                    # path stays on the shard it has; the next wcu exhaustion
                    # doubles.
                    effective_count = current_count
                elif _is_throttled(e):
                    # Not a race, but it clears, and the bucket still works: keep
                    # the count, as a throttled raise does (#860). The doubling
                    # runs inside acquire(), which decides the request on the
                    # shard it has. Never the entity id: it is routinely an API key.
                    logger.warning(
                        "shard doubling for resource=%s throttled; left at %d",
                        resource,
                        current_count,
                    )
                    effective_count = current_count
                else:
                    raise
            except Exception as e:
                # No answer of DynamoDB's, or one behind a client wrapper's own error
                # of any class: shard 0 says whether the write landed (#888).
                refusal = _refusal_in(e)
                landed = await self._doubling_landed(entity_id, resource, new_count, e)
                if landed is None:
                    if refusal is not None:
                        raise refusal
                    raise
                effective_count = new_count
                stamp_generation = generation = landed
                # A client wrapper's own error can hold the re-send's denial (#887).
                denied = refusal

            if stamp_generation is not None:
                # We won the bump, so we own propagating the new count to the
                # shards that already exist (1..current_count-1). The aggregator's
                # Path 1 does this from the stream, but with --no-aggregator
                # nothing would, and a shard left on a stale lower count refills
                # to cp // stale_count — the shares then sum to more than the
                # limit (issue #439). Same conditional write, so whichever of us
                # gets there first wins and the other is a no-op.
                #
                # Outside the try above (#729): shard 0 has doubled, so the new
                # count is the truth whatever happens to a sibling stamp. Reading
                # a sibling's conflict as "doubling skipped" returned the old
                # count, sent the caller to the old shard range, and left the
                # other siblings unstamped (1251 admitted against 1000). Each
                # stamp retries its own conflicts; one that still fails is logged
                # and left to the next propagation or the aggregator.
                try:
                    await self._propagate_shard_count(
                        entity_id, resource, current_count, new_count, stamp_generation
                    )
                except Exception as exc:
                    if _refusal_in(exc) is not None:
                        # A missing permission does not heal, and the siblings
                        # stay on the old count for as long as it is missing:
                        # acquire() refuses it under every mode (#751, #888).
                        self._learn_shard_count(
                            entity_id, resource, effective_count, meta=meta, sgen=generation
                        )
                        raise
                    # Never the entity id: it is routinely an API key.
                    logger.warning(
                        "shard_count propagation to %d for resource=%s incomplete (%s)",
                        new_count,
                        resource,
                        write_errors.failure_codes(exc),
                    )

        if generation is None and self._cached_bucket(entity_id, resource)[0] is not None:
            # Nothing came back from shard 0, and this process knows the
            # bucket's generation (#882): the count this call was handed, read
            # off an image before the call or before another task learned a
            # collapse while the write was in flight, may be an earlier
            # generation's. Learned again with no generation, it put a
            # collapsed bucket's count back. The cached count stands.
            return self._cached_shard_count(entity_id, resource)
        # Update entity cache with new shard_count (monotonic within a generation)
        count = self._learn_shard_count(
            entity_id, resource, effective_count, meta=meta, sgen=generation
        )
        if denied is not None:
            raise denied
        return count

    async def _doubling_landed(
        self, entity_id: str, resource: str, new_count: int, error: Exception
    ) -> int | None:
        """The generation shard 0 stores ``new_count`` in, after a doubling that failed (#888).

        Asked only when ``error`` leaves the write's outcome unknown
        (:func:`_outcome_unknown`): one strongly consistent, projected read of
        shard 0 (1 RCU). None when the outcome is known, when shard 0 stores
        another count or is gone, or when it cannot be read: the write's own
        error then stands. A read IAM denies is raised instead (#751).
        """
        if not _outcome_unknown(error):
            return None
        try:
            stamp = await self._read_shard_0_stamp(entity_id, resource)
        except Exception as exc:
            refusal = _refusal_in(exc)
            if refusal is not None:
                # A missing permission does not heal (#751): were the write's
                # own error left to stand, acquire() would log it and carry on.
                raise refusal
            return None
        if stamp is None or stamp[0] != new_count:
            return None
        return stamp[1]

    async def raise_shards(self, entity_id: str, resource: str, current_count: int) -> int:
        """Raise a bucket holding a dripping limit from ``current_count`` to twice it (ADR-156).

        Replaces :meth:`bump_shard_count` for such a bucket, whose doubling
        let every shard keep its balance and created each new shard at a full
        share: up to 1.5x the limit across a doubling. Three steps:

        1. A raise marker with a deadline ``schema.RAISE_MARKER_MS`` out
           is stamped on every shard below ``current_count``, concurrently.
           Each write's ``ALL_NEW`` is this raise's strongly consistent read of
           that shard; one that finds no item marks the slot missing.
        2. :func:`shard_raise.plan_raise` builds one transaction from the
           images: every shard re-expressed at the new count, its balance
           above the new share moved into the shard it splits off, every new
           shard created with a full ``wcu``, ADR-150's owner check.
        3. The transaction is sent with a fresh ``ClientRequestToken``.

        Gives up, removing its own markers (best effort: one that cannot be
        removed lapses at its deadline), when another raise's marker is live,
        a shard already stores a larger count, the plan is empty, the
        transaction loses a race (a write the marker does not hold off landed,
        or the owner moved), or a marker write or the transaction is
        throttled, which is logged as a warning: the caller keeps the shard it
        has, and the next ``wcu`` exhaustion raises.
        Cost: ``current_count`` marker writes, then one transaction of at most
        ``2 × current_count`` items plus the check.

        Returns:
            The shard count now cached: the new count when the raise landed,
            the larger count a shard stores when another writer raised first,
            otherwise ``current_count``.

        Raises:
            ClientError: A marker write or the transaction failed for any
                other reason, once this raise's markers were removed (#860).
                That includes a cancellation with a ``ValidationError`` or
                ``ItemCollectionSizeLimitExceeded`` reason, and one that gives
                no reason. An IAM denial of a marker write on any shard is
                the one raised, whatever the others failed with (#887): the
                denial itself, also when it was behind a client wrapper's
                own error or a reply of another code, a throttle, a failed
                condition or a conflict included, on a marker write or the
                transaction (#891). A denial the caller of this method was
                handling when it called is not this raise's: an error that
                only has it as implicit context is classified by what it is.
            Exception: A marker write got no reply at all (a connection
                failure, not a ``ClientError``) and none was denied: raised
                as it is once the markers the other shards took were
                removed; its own marker, if it landed, lapses at its
                deadline. The same failure on the transaction, or an error
                out of the planner, propagates with the markers still set
                (#889).
        """
        # What the caller was handling when it called is not this raise's
        # (#891). A no-op inside acquire(), which set its own caller's aside.
        with _callers_errors_set_aside():
            cache_key = (self._namespace_id, entity_id)
            meta = None if cache_key in self._entity_cache else (False, None)
            if current_count >= schema.MAX_SHARD_COUNT:
                if (entity_id, resource) not in self._shard_cap_warned:
                    self._shard_cap_warned.add((entity_id, resource))
                    # Never the entity id: it is routinely an API key.
                    logger.warning(
                        "shard_count for resource=%s is at MAX_SHARD_COUNT=%d; "
                        "refusing to raise further",
                        resource,
                        schema.MAX_SHARD_COUNT,
                    )
                return self._learn_shard_count(entity_id, resource, current_count, meta=meta)

            client = await self._get_client()
            now_ms = self._now_ms()
            deadline_ms = now_ms + schema.RAISE_MARKER_MS
            marker = shard_raise.marker_write(deadline_ms, now_ms)

            def key(shard: int) -> dict[str, Any]:
                return {
                    "PK": {"S": schema.pk_bucket(self._namespace_id, entity_id, resource, shard)},
                    "SK": {"S": schema.sk_state()},
                }

            failed: list[Exception] = []

            async def stamp(shard: int) -> tuple[int, dict[str, Any] | None, int]:
                """``(shard, image, count)``: count is -1 for a shard this raise could not mark."""
                try:
                    response = await self._update_item_retrying_conflict(
                        client,
                        stamp=True,
                        TableName=self.table_name,
                        Key=key(shard),
                        ReturnValues="ALL_NEW",
                        ReturnValuesOnConditionCheckFailure="ALL_OLD",
                        **marker,
                    )
                except ClientError as e:
                    if _refusal_in(e) is not None:
                        # A denial or an overflow behind a reply of any code, a
                        # failed condition or a conflict included, is one (#891).
                        failed.append(e)
                        return shard, None, -1
                    if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                        held = cast(dict[str, Any] | None, e.response.get("Item"))
                        if not held:
                            return shard, None, 0  # no item at this slot
                        ours = held.get(schema.BUCKET_FIELD_RAISE, {}).get("N") == str(deadline_ms)
                        if ours and _was_resent(e):
                            # The marker an earlier send of this write left (#731):
                            # the image is the shard as it now stands under it.
                            return shard, held, shard_raise.stored_count(held)
                        return shard, None, -1
                    if _is_item_transaction_conflict(e):
                        return shard, None, -1
                    # Kept, not raised: raised here it would end the gather with
                    # the markers the other shards did take still set (#860).
                    failed.append(e)
                    return shard, None, -1
                except Exception as e:
                    # No reply at all (a connection error). Kept for the same
                    # reason, and so that it cannot end the gather ahead of an IAM
                    # denial on another shard (#887).
                    failed.append(e)
                    return shard, None, -1
                image = cast(dict[str, Any], response.get("Attributes") or {})
                return shard, image, shard_raise.stored_count(image)

            async def release(stamped: list[int]) -> None:
                undo = shard_raise.release_write(deadline_ms)

                async def one(shard: int) -> None:
                    try:
                        await self._update_stamp(
                            client, TableName=self.table_name, Key=key(shard), **undo
                        )
                    except Exception:
                        # Gone already, or lapses at its deadline. Best effort for
                        # any failure: raised from here it would replace the error
                        # the raise is giving up on, an IAM denial included (#887).
                        pass

                await asyncio.gather(*[one(shard) for shard in stamped])

            # A comprehension, not a pre-built list: the sync transformer needs
            # each call deferred into its own lambda (#666).
            results = await asyncio.gather(*[stamp(shard) for shard in range(current_count)])
            images = {shard: image for shard, image, _count in results}
            stamped = [shard for shard, image, _count in results if image is not None]
            seen = max([count for _shard, _image, count in results] + [current_count])

            async def give_up(error: ClientError) -> int:
                """Remove this raise's markers, then keep the count or raise ``error`` (#860)."""
                await release(stamped)
                refusal = _refusal_in(error)
                if refusal is not None:
                    raise refusal  # never a throttle or a lost race (`_refusal_in`)
                # Never the entity id in either message: it is routinely an API key.
                if _is_throttled(error):
                    # Not a race, but it clears, and the bucket still works. The
                    # raise runs inside acquire(), where a propagated throttle
                    # would read as an outage: ALLOW would admit with no limit and
                    # BLOCK would refuse. The caller's slow path decides the
                    # request on the shard it has instead.
                    logger.warning(
                        "shard raise for resource=%s throttled; left at %d", resource, seen
                    )
                elif _is_lost_race(error):
                    logger.debug(
                        "shard raise for resource=%s cancelled; left at %d", resource, seen
                    )
                else:
                    # A cancellation that is neither (a ValidationError, an item
                    # collection over its size limit, one that gives no reason),
                    # or another error altogether. Read as a lost race it failed
                    # on every attempt with nothing above debug in the log.
                    raise error
                return self._learn_shard_count(entity_id, resource, seen, meta=meta)

            if failed:
                # One error stands for them all (`_marker_failure_rank`).
                standing = min(failed, key=_marker_failure_rank)
                if isinstance(standing, ClientError):
                    return await give_up(standing)
                await release(stamped)  # no reply: nothing to classify
                raise _refusal_in(standing) or standing
            if any(count < 0 for _shard, _image, count in results) or seen > current_count:
                await release(stamped)
                return self._learn_shard_count(entity_id, resource, seen, meta=meta)
            plan = shard_raise.plan_raise(
                self.table_name,
                self._namespace_id,
                entity_id,
                resource,
                images,
                current_count,
                now_ms,
                deadline_ms,
            )
            if plan is None:
                await release(stamped)
                first = images.get(0)
                if first is not None and shard_raise.stored_count(first) < current_count:
                    # Shard 0 stores a lower count than this process believes: a
                    # collapse (ADR-157). Learn what it says now, authoritatively.
                    return await self.refresh_bucket_generation(entity_id, resource)
                return self._learn_shard_count(entity_id, resource, current_count, meta=meta)
            refused: ClientError | None = None
            try:
                await client.transact_write_items(
                    TransactItems=plan.transact_items, ClientRequestToken=secrets.token_hex(16)
                )
            except ClientError as e:
                refused = e
            if refused is not None:
                # Outside the handler: what `give_up` raises is not chained to
                # the reply it was read from.
                return await give_up(refused)
            for shard in range(current_count):
                self._fill_images.forget((self._namespace_id, entity_id, resource, shard))
            return self._learn_shard_count(entity_id, resource, plan.new_count, meta=meta)

    async def _propagate_shard_count(
        self, entity_id: str, resource: str, old_count: int, new_count: int, generation: int
    ) -> int:
        """Stamp ``new_count`` on the shards that already exist.

        Mirrors the aggregator's Path 1 (``processor.propagate_shard_count``)
        so write sharding is self-consistent without the aggregator: every
        shard must agree on ``shard_count`` because each refills toward
        ``capacity_milli // shard_count`` (issue #439). Shards
        ``old_count..new_count-1`` are not written here — they do not exist
        yet and are created with the current count by whoever draws them.

        The writes are independent single-item conditional updates issued
        concurrently. ``shard_count < :new`` makes each one idempotent and
        monotonic, so racing with the aggregator or another client is a no-op
        rather than a conflict.

        Each is also pinned on ``generation``, the bucket generation shard 0
        doubled in (ADR-157, #876; 0 also matches an item with no ``sgen``):
        a stamp held back across a collapse landed on a shard of the bucket
        that replaced it, which then stored a count shard 0 never held. A
        sibling of another generation is not this bucket's (#863): it is left
        as it is and not counted. One conditional write per sibling, no read.

        Every sibling is tried before a failure is raised, an IAM denial
        ahead of any other (#888): one stamp that cannot be written must not
        leave the rest on the old count.

        Returns:
            The number of shards actually updated.
        """
        if old_count <= 1:
            return 0
        client = await self._get_client()
        names: dict[str, str] = {}
        values: dict[str, Any] = {":new": {"N": str(new_count)}}
        condition = "shard_count < :new AND " + schema.generation_pin(generation, names, values)

        async def stamp(target_shard: int) -> int | Exception:
            try:
                # Retried on a transaction conflict (#729), like every other
                # single-item write on the acquire path.
                await self._update_item_retrying_conflict(
                    client,
                    stamp=True,
                    TableName=self.table_name,
                    Key={
                        "PK": {
                            "S": schema.pk_bucket(
                                self._namespace_id, entity_id, resource, target_shard
                            )
                        },
                        "SK": {"S": schema.sk_state()},
                    },
                    UpdateExpression="SET shard_count = :new",
                    ConditionExpression=condition,
                    ExpressionAttributeNames=names,
                    ExpressionAttributeValues=values,
                )
                return 1
            except ClientError as e:
                if _refusal_in(e) is not None:
                    return e  # a denial behind a reply of any code is one (#891)
                code = e.response.get("Error", {}).get("Code")
                if code == "ConditionalCheckFailedException":
                    # Already at or above the new count, or another generation's.
                    return 0
                if _is_item_transaction_conflict(e):
                    # Still contended after the retries: leave this sibling and
                    # stamp the rest, so one busy shard cannot stop the others
                    # (sync serial runs them one by one).
                    logger.warning("shard count stamp still contended; sibling left behind")
                    return 0
                return e
            except Exception as e:
                return e

        # A comprehension, not a pre-built list: the sync transformer rewrites
        # `gather(*[expr for x in it])` into `_run_in_executor(*[lambda x=x:
        # expr for x in it])`, which needs the call deferred into the lambda.
        results = await asyncio.gather(*[stamp(n) for n in range(1, old_count)])
        failures = [result for result in results if isinstance(result, Exception)]
        if failures:
            raise _first_refused(failures)
        return sum(result for result in results if isinstance(result, int))

    async def _propagate_window_start(
        self,
        entity_id: str,
        resource: str,
        shard_id: int,
        shard_count: int,
        windows: dict[str, tuple[int, int]],
    ) -> int:
        """Stamp a newly anchored duration window on the entity's other shards (ADR-140).

        Without it, shard A drawn at 20:00 and shard B at 20:03 anchor
        different windows and the entity's windows stagger — at which point
        "when does mine reset" has no honest answer: ``min(ws) + W``
        over-promises and ``max(ws) + W`` under-promises.

        Shaped like :meth:`_propagate_shard_count`: one conditional write per
        target, idempotent and monotonic. The condition is **not** "the
        sibling's ``ws`` is older" but "the sibling's window had already
        *ended* by the new start"::

            attribute_not_exists(ws) OR ws <= :open_floor
            :open_floor = new_ws - rsa * 1000

        which is exactly :meth:`RateLimiter._open_window_if_elapsed`'s rule
        (the window is half-open, ``[ws, ws + rsa)``, so it has elapsed at
        ``now`` iff ``ws + rsa <= now``) evaluated at ``new_ws``. A sibling
        moves only when it would itself have opened a window at that instant.
        What that buys:

        - **Idempotent.** Once stamped, ``new_ws <= new_ws - W`` is false.
        - **No double reset between concurrent openers.** Two clients crossing
          the boundary milliseconds apart each open a window on their own
          shard and each fan out. A plain ``ws < :new`` let the later value
          overwrite the earlier opener's own shard, whose ``rf`` is its own
          ``now`` — so ``ws > rf`` held and that shard reset a *second* time
          in one window (a moto repro admitted 15 against a quota of 10).
          Under the floor, both fan-outs no-op on the other's shard: the two
          shards stay staggered by the openers' few milliseconds until the
          next window, which is the whole residual cost.
        - **No drag-back from a delayed write.** A write carrying a stale
          ``ws`` has a floor below the stored start, and is rejected.
        - **Safe under ``--no-aggregator``.** The client owns this, exactly as
          :meth:`bump_shard_count` owns shard-count propagation.

        A sibling whose window is *longer* than ``rsa`` (the length was just
        raised) may not have elapsed by the floor and no-ops; it opens its own
        window when it does elapse, which is the pre-fan-out behaviour.

        The floor is ANDed with ``attribute_exists(wa) OR rf < :new``. A
        sibling carrying the window-applied marker (#640) applies a
        fanned-out window by reading ``ws > wa``, which no ``rf`` can mask, so
        it takes the window whatever its ``rf`` — including an ``rf`` a
        writer predating ADR-139 stamped forward from its own clock, which is
        why the marker exists. A sibling written before the marker applies it
        by reading ``ws > rf`` (``BucketState.window_rolled``'s fallback), so
        one whose ``rf`` is already at or past ``new_ws`` — an aggregator
        refill that landed after its old window ended, or a writer whose clock
        runs ahead — would take the new ``ws`` as *already applied* and carry
        its burnt balance through the whole new window. Left alone instead,
        its window stays ended and it opens its own when next drawn: one
        stagger, never an under-admission. Either way the floor guarantees
        the sibling's own window had ended by ``new_ws``, so it is owed
        exactly one fresh share.

        **It writes ``ws`` and never ``tk``**, which is the coherence argument.
        A fan-out cannot use ``ADD`` — it does not know each sibling's
        balance — and the blind ``SET`` it would otherwise need races the
        sibling's own slow path in both orderings: landing after, it clobbers
        the sibling's committed consumption; landing before, the sibling's
        ``rf`` lock still holds and its own ``ADD`` applies on top, leaving it
        at twice its share. Each sibling resets itself, under its own ``rf``
        lock, in the write it was going to make anyway: it reads ``ws > wa``
        (``BucketState.window_rolled``).

        ``rsa`` rides with ``ws``, as on every acquire-path write: a sibling
        created before its limit gained a window carries none, and the
        aggregator and a new shard's inheritance read only the item, so a
        ``ws`` alone would leave the window's end unknowable to them.

        ``vu = 0`` rides along too. The fast path is a pure ``ADD`` with no
        ceiling arithmetic, so without it a sibling whose ``vu`` still lies in
        the future (gated by a cron boundary, say) would keep spending its
        *old* window's balance against a bucket the entity has already
        rolled. The cost is one skipped aggregator refill per shard per
        rollover (#508's ``vu = :expected_vu`` pin sees the change).

        ``attribute_exists(PK)`` keeps a sibling that does not exist yet from
        being conjured as a half-item; whoever draws it creates it.

        One write per (sibling, limit) rather than one per sibling: two
        duration limits on one item can have different lengths and so roll at
        different instants, and an ANDed condition would no-op the whole
        write whenever one was not due — leaving the other staggered.

        A write that fails for any reason other than its condition is logged
        and counted as not landed rather than raised: under the serial and
        gevent sync strategies a raise would abandon the siblings not yet
        written (the portable ``_safe`` shape, #491). The caller was already
        admitted; a sibling left behind opens its own window later.

        Args:
            windows: Limit name -> ``(new_ws_ms, reset_after_seconds)``.

        Returns:
            The number of writes that applied. Zero, with no request issued,
            at ``shard_count == 1``: the cost is ``(S - 1) × L`` WCU per
            rollover, and nothing at all for an unsharded entity.
        """
        if shard_count <= 1 or not windows:
            return 0
        client = await self._get_client()

        async def stamp(target_shard: int, name: str, window: tuple[int, int]) -> int:
            new_ws, rsa = window
            try:
                await self._update_stamp(
                    client,
                    TableName=self.table_name,
                    Key={
                        "PK": {
                            "S": schema.pk_bucket(
                                self._namespace_id, entity_id, resource, target_shard
                            )
                        },
                        "SK": {"S": schema.sk_state()},
                    },
                    # `wtc` is a path copy of the consumption counter as the
                    # window lands (#640): the sibling's deferred roll charges
                    # everything spent after this instant to the new window.
                    UpdateExpression=(
                        "SET #ws = :new, #rsa = :rsa, #vu = :zero, #wtc = if_not_exists(#tc, :zero)"
                    ),
                    ConditionExpression=(
                        "attribute_exists(PK) AND (attribute_exists(#wa) OR #rf < :new)"
                        " AND (attribute_not_exists(#ws) OR #ws <= :open_floor)"
                    ),
                    # Aliases, not bare names: `NAME_PATTERN` allows `-` and
                    # `.` in a limit name, and `.` is a document-path
                    # separator in expression text.
                    ExpressionAttributeNames={
                        "#ws": schema.bucket_attr(name, schema.BUCKET_FIELD_WS),
                        "#rsa": schema.bucket_attr(name, schema.BUCKET_FIELD_RSA),
                        "#wa": schema.bucket_attr(name, schema.BUCKET_FIELD_WA),
                        "#wtc": schema.bucket_attr(name, schema.BUCKET_FIELD_WTC),
                        "#tc": schema.bucket_attr(name, schema.BUCKET_FIELD_TC),
                        "#vu": schema.BUCKET_FIELD_VU,
                        "#rf": schema.BUCKET_FIELD_RF,
                    },
                    ExpressionAttributeValues={
                        ":new": {"N": str(new_ws)},
                        ":rsa": {"N": str(rsa)},
                        ":open_floor": {"N": str(new_ws - rsa * 1000)},
                        ":zero": {"N": "0"},
                    },
                )
                return 1
            except Exception as e:
                code = (
                    e.response.get("Error", {}).get("Code") if isinstance(e, ClientError) else None
                )
                if code != "ConditionalCheckFailedException":
                    # The entity id is routinely an API key; never log it,
                    # nor the error's text or a traceback, which can quote
                    # the item (#893).
                    logger.warning(
                        "duration-window fan-out write failed for resource=%s shard=%d (%s)",
                        resource,
                        target_shard,
                        write_errors.failure_codes(e),
                    )
                return 0  # not due, absent, or failed: the sibling opens its own

        targets = [
            (n, name, window)
            for n in range(shard_count)
            if n != shard_id
            for name, window in sorted(windows.items())
        ]
        results = await asyncio.gather(*[stamp(*t) for t in targets])
        return sum(results)

    # -------------------------------------------------------------------------
    # Limit config operations
    # -------------------------------------------------------------------------

    @clears_rejection_cache
    async def set_limits(
        self,
        entity_id: str,
        limits: list[Limit],
        resource: str = schema.DEFAULT_RESOURCE,
        principal: str | None = None,
        *,
        disabled: bool | str | None = _PRESERVE_DISABLED,
        cascade: bool | None = _PRESERVE_CASCADE,
    ) -> None:
        """
        Store limit configs for an entity (composite format, ADR-114).

        All limits for an entity+resource are stored in a single composite item
        with SK '#CONFIG#{resource}'. This reduces cache-miss cost from N GetItem
        calls to 1 GetItem call.

        Args:
            entity_id: ID of the entity
            limits: List of Limit configurations to store
            resource: Resource name (defaults to "_default_")
            principal: Caller identity for audit logging
            disabled: Tri-state disabled flag. Defaults to preserving whatever
                value is already stored (this is a full-replace PutItem, so an
                explicit value must be passed to change it; see ADR-125).
                Passing an explicit value also fans out to existing buckets,
                exactly as `disable_entity()`/`enable_entity()` do.
                ``"bypass"`` bypasses the entity (#311): see
                `bypass_entity()`; gated at 0.17.0 like a soft limit.
            cascade: Tri-state cascade policy (ADR-146), preserved the same way.
                An explicit value is gated on the stack's version and fans out
                like `set_entity_cascade()`.

        Raises:
            VersionMismatchError: ``limits`` carries a ``reset_after`` limit
                and the stack's Lambdas predate it (#638), or an explicit
                ``cascade`` and they predate the cascade policy. Nothing is
                written.
        """
        client = await self._get_client()
        await self._require_reset_after_readers(limits)
        await self._require_soft_readers(limits)
        if disabled is not _PRESERVE_DISABLED:
            schema.encode_disabled(disabled)  # rejects an unknown value before any I/O
            if disabled == schema.DISABLED_BYPASS:
                await self._require_non_enforcing_readers()
        cascade_explicit = cascade is not _PRESERVE_CASCADE
        if cascade_explicit:
            await self._require_cascade_policy_readers()

        # Full-replace PutItem would drop `disabled` and `cascade`; preserve
        # them unless the caller passed an explicit value (ADR-125, ADR-146).
        # One read serves both.
        disabled_explicit = disabled is not _PRESERVE_DISABLED
        stored_disabled, stored_cascade = await self._get_entity_config_flags(entity_id, resource)
        if not disabled_explicit:
            disabled = stored_disabled
        if not cascade_explicit:
            cascade = stored_cascade

        # Build composite config item with all limits
        item: dict[str, Any] = {
            "PK": {"S": schema.pk_entity(self._namespace_id, entity_id)},
            "SK": {"S": schema.sk_config(resource)},
            "entity_id": {"S": entity_id},
            "resource": {"S": resource},
            "config_version": {"N": "1"},
            # GSI3 attributes for sparse indexing (entity config queries)
            "GSI3PK": {"S": schema.gsi3_pk_entity_config(self._namespace_id, resource)},
            "GSI3SK": {"S": schema.gsi3_sk_entity(entity_id)},
            # GSI4: namespace-scoped item discovery
            "GSI4PK": {"S": self._namespace_id},
            "GSI4SK": {"S": schema.pk_entity(self._namespace_id, entity_id)},
        }

        # Add l_* attributes for each limit
        self._serialize_composite_limits(limits, item)

        disabled_attr = schema.encode_disabled(disabled)
        if disabled_attr is not None:
            item[schema.CONFIG_FIELD_DISABLED] = disabled_attr
        cascade_attr = schema.encode_cascade(cascade)
        if cascade_attr is not None:
            item[schema.CONFIG_FIELD_CASCADE] = cascade_attr

        # Use transaction to atomically create config + increment registry (issue #288)
        # This prevents race conditions where concurrent creates both increment.
        # An entity config item is counted exactly when it carries GSI3PK: every
        # counting writer stamps it in the same transaction, and the provisioner
        # once wrote items with neither. Keying the create on GSI3PK rather than
        # PK counts such an item the first time it is rewritten here.
        try:
            await client.transact_write_items(
                TransactItems=[
                    {
                        "Put": {
                            "TableName": self.table_name,
                            "Item": item,
                            "ConditionExpression": "attribute_not_exists(GSI3PK)",
                        }
                    },
                    {
                        "Update": {
                            "TableName": self.table_name,
                            "Key": {
                                "PK": {"S": schema.pk_system(self._namespace_id)},
                                "SK": {"S": schema.sk_entity_config_resources()},
                            },
                            "UpdateExpression": (
                                "SET GSI4PK = if_not_exists(GSI4PK, :gsi4pk),"
                                " GSI4SK = if_not_exists(GSI4SK, :gsi4sk)"
                                " ADD #resource :one"
                            ),
                            "ExpressionAttributeNames": {"#resource": resource},
                            "ExpressionAttributeValues": {
                                ":one": {"N": "1"},
                                ":gsi4pk": {"S": self._namespace_id},
                                ":gsi4sk": {"S": schema.pk_system(self._namespace_id)},
                            },
                        }
                    },
                ]
            )
        except ClientError as e:
            if e.response["Error"]["Code"] == "TransactionCanceledException":
                # Check if cancellation was due to condition failure (UPDATE case)
                reasons = e.response.get("CancellationReasons", [])
                if reasons and reasons[0].get("Code") == "ConditionalCheckFailed":
                    # Config already exists - UPDATE case, just overwrite
                    await client.put_item(TableName=self.table_name, Item=item)
                else:
                    raise
            else:
                raise

        # Auto-evict from config cache so next resolve reads fresh config
        # (ADR-122). Strictly BEFORE the bucket sync: under the entity-wide
        # `_default_` scope that sync re-resolves per bucket resource, and a
        # stale cached `_default_` level would make it write the limits this
        # call just replaced (#487).
        self._config_cache.evict_entity(entity_id, resource)

        # Sync bucket static params if bucket exists (issue #294, #327)
        # Entity config = no TTL (bucket_ttl_refill_multiplier=0 → REMOVE ttl)
        await self._sync_bucket_params(entity_id, resource, limits, bucket_ttl_refill_multiplier=0)

        # An explicit `disabled` changes what resolve_disabled() answers, so the
        # denormalized bucket stamp has to follow it eagerly — same contract as
        # disable_entity()/enable_entity() (ADR-125). With the preserve sentinel
        # the stored value is unchanged, so no fan-out is needed.
        if disabled_explicit:
            effective = await self._access_stamp(entity_id, resource)
            fanout_resource = None if resource == schema.DEFAULT_RESOURCE else resource
            await self._fanout_entity(entity_id, fanout_resource, disabled=effective)
        if cascade_explicit:
            await self._fanout_cascade(entity_id=entity_id, resource=resource)

        # Log audit event
        await self._log_audit_event(
            action=AuditAction.LIMITS_SET,
            entity_id=entity_id,
            principal=principal,
            resource=resource,
            details={"limits": [limit.to_dict() for limit in limits]},
        )

    async def _sync_bucket_params(
        self,
        entity_id: str,
        resource: str,
        limits: list[Limit],
        bucket_ttl_refill_multiplier: int | None = None,
        stale_limit_names: set[str] | None = None,
    ) -> None:
        """Sync bucket static params when limits change (issue #294, #327).

        Updates capacity, refill_amount, refill_period, and TTL for
        existing buckets. Optionally removes stale limit attributes.
        Uses conditional update with attribute_exists(PK) to skip if
        bucket doesn't exist yet.

        Fans out to **every** shard of the (entity, resource), discovered via
        GSI3 like the ADR-125 disable fan-out. Keying only shard 0 left shards
        1..N-1 — created by the aggregator's Path 2 propagation or by the client
        slow path with ``--no-aggregator`` — enforcing the limits they were born
        with forever, and nothing detects the drift (issue #468, named residual
        of GHSA-w6c2-33wf-qfwf). The stored ``cp``/``ra``/``rp`` stay
        **undivided** on every shard: the per-shard share is derived at read
        time by ``BucketState.effective_*``, exactly as the aggregator's Path 2
        clone writes it. Cost is O(shards) WCU plus the KEYS_ONLY GSI3 queries,
        and the same narrow race ADR-125 documents applies: a bucket created by
        an acquire already in flight can be missed (mitigated, not eliminated,
        by the second discovery pass).

        Writes are issued **serially**, exactly like `_fanout_entity`. Under
        the entity-wide scope below the write set is O(resources x shards), not
        the <= MAX_SHARD_COUNT of one resource, so a single `asyncio.gather`
        over it would put thousands of concurrent `UpdateItem`s in flight on an
        admin call. Serial also makes an exact partial-progress count possible:
        the config item is already committed by the time this runs, so a
        failure part-way leaves the table half-applied and the operator needs
        to know how far it got. That is `FanoutIncomplete`, raised here for the
        same reason and with the same re-run-to-reconcile remedy as the ADR-125
        fan-out — each write is idempotent. The cost is up to MAX_SHARD_COUNT
        sequential round trips where #468 issued one concurrent batch; the
        disable fan-out already pays exactly that over exactly these buckets.

        ``_default_`` is the entity-WIDE config scope, not a resource, and a
        caller passing it means "every resource this entity has a bucket for".
        No bucket item can ever carry the GSI3SK ``BUCKET#_default_#``, so
        forwarding it to discovery matched zero items and the whole sync was a
        silent no-op — the exact ``_default_`` -> unscoped translation the
        ADR-125 disable fan-out performs a few lines below (issue #487).
        Discovery therefore widens, and because Entity(resource) outranks
        Entity(``_default_``), each discovered bucket is stamped from the
        limits resolved for its OWN resource rather than from the caller's,
        exactly as `_fanout_entity` re-resolves `disabled` per bucket. See
        `_resolved_bucket_param_update` for what that implies for TTL and for
        the caller's stale-name set.

        Args:
            entity_id: ID of the entity
            resource: Resource name, or `schema.DEFAULT_RESOURCE` for the
                entity-wide scope (every resource the entity has a bucket for)
            limits: New limit configurations. Under the entity-wide scope these
                are the caller's *directive*, not what gets written: each
                bucket is written from its own resolved limits.
            bucket_ttl_refill_multiplier: TTL behavior (issue #327):
                - None: Don't change TTL
                - 0: REMOVE ttl (entity has custom limits)
                - >0: SET ttl to (now + calculated_seconds)
                Ignored under the entity-wide scope, where the resolved level
                decides per bucket.
            stale_limit_names: Limit names to REMOVE from bucket (issue #327).
                Used when downgrading from entity config to defaults where
                the old config had limits not present in the new defaults.

        Raises:
            FanoutIncomplete: A write failed part-way through. Carries the
                number of bucket items already written and the underlying
                error; the config item is committed either way, so re-running
                the same call reconciles the remainder.
        """
        if not limits:
            return

        # `_default_` names no bucket: widen discovery and re-resolve per
        # bucket resource (#487). A real resource is an unambiguous directive.
        unscoped = resource == schema.DEFAULT_RESOURCE
        plans: dict[str, tuple[str, dict[str, str], dict[str, dict[str, Any]]]] = {}
        if not unscoped:
            # The caller just wrote these limits: the soft deadline counts
            # from now (ADR-151 decision 8).
            plans[resource] = self._build_bucket_param_update(
                limits,
                bucket_ttl_refill_multiplier,
                stale_limit_names,
                self._stamp_deadline(self._now_ms()),
            )

        # Two discovery passes, exactly like the ADR-125 disable fan-out: the
        # second catches a bucket created by an acquire that was already in
        # flight during the first.
        synced: set[str] = set()
        written = 0
        for _pass in range(2):
            for pk in await self._discover_entity_bucket_pks(
                entity_id, None if unscoped else resource
            ):
                if pk in synced:
                    continue
                if unscoped:
                    # Memoized per distinct resource, like `_fanout_entity`'s
                    # `effective_by_resource`: a 500-bucket entity spread over
                    # three resources resolves three times.
                    _ns, _eid, bucket_resource, _shard = schema.parse_bucket_pk(pk)
                    if bucket_resource not in plans:
                        plans[bucket_resource] = await self._resolved_bucket_param_update(
                            entity_id, bucket_resource, limits, stale_limit_names
                        )
                try:
                    if await self._sync_one_bucket_shard_from_plans(pk, plans):
                        written += 1
                except Exception as e:
                    # Config is already committed, so this is half-applied and
                    # nothing self-heals it. Report how far it got (ADR-125).
                    raise FanoutIncomplete(
                        written,
                        e,
                        resource=None if unscoped else resource,
                        entity_id=entity_id,
                        action="syncing",
                    ) from e
                synced.add(pk)

    async def _resolved_bucket_param_update(
        self,
        entity_id: str,
        bucket_resource: str,
        directive_limits: list[Limit],
        stale_limit_names: set[str] | None,
    ) -> tuple[str, dict[str, str], dict[str, dict[str, Any]]]:
        """Build one bucket's update from the limits resolved for ITS resource.

        Used only under the entity-wide (`_default_`) scope. The caller's
        limits are a directive for the level it wrote, and a resource with its
        own entity config outranks that level; writing the caller's limits
        everywhere would clobber the more specific config with the less
        specific one (issue #487).

        Two things follow from resolving per bucket:

        * **TTL follows the level that answered.** Entity-level limits mean the
          bucket persists, resource/system defaults mean it expires and is
          recreated with current params (#271, #296). One `set_limits` call can
          touch buckets resolving at different levels, so the multiplier cannot
          be fixed at the call site.
        * **The caller's stale names are intersected with the resolution.**
          `delete_limits` computes them against `_default_`'s own fallback, so
          a limit the *deleted* config declared may still be declared by a
          resource's own entity config. Removing it there would strip a
          configured limit — and SET and REMOVE on one attribute in a single
          expression is a DynamoDB ValidationException. Conversely a directive
          limit absent from this resource's resolution is stale *here* even
          though the caller did not name it.
        """
        # Taken before the resolution the soft stamps come from (decision 8).
        soft_until = self._stamp_deadline(self._now_ms())
        resolved, _on_unavailable, source = await self.resolve_limits(entity_id, bucket_resource)
        if not resolved:
            # Nothing applies anywhere any more. There is no correct value to
            # write, so leave the bucket alone — the same choice the delete
            # path makes when no fallback config exists at all.
            return "", {}, {}

        resolved_names = {limit.name for limit in resolved}
        stale = (set(stale_limit_names or ()) | {limit.name for limit in directive_limits}) - (
            resolved_names
        )
        entity_level = source in ("entity", "entity_default")
        multiplier = 0 if entity_level else self._bucket_ttl_refill_multiplier
        return self._build_bucket_param_update(resolved, multiplier, stale or None, soft_until)

    def _build_bucket_param_update(
        self,
        limits: list[Limit],
        bucket_ttl_refill_multiplier: int | None,
        stale_limit_names: set[str] | None,
        soft_until_ms: int | None = None,
    ) -> tuple[str, dict[str, str], dict[str, dict[str, Any]]]:
        """Build the SET/REMOVE UpdateExpression for one bucket item.

        Args:
            limits: Limits to stamp (stored undivided; the per-shard share is
                derived at read time by `BucketState.effective_*`)
            bucket_ttl_refill_multiplier: None leaves `ttl` alone, 0 REMOVEs it,
                >0 SETs it from the limits' max time-to-fill
            stale_limit_names: Limit names to strip from the bucket entirely
            soft_until_ms: The deadline a soft limit's stamp carries (ADR-151
                decision 8), at most T after the config these limits came
                from; None takes it from now.

        Returns:
            `(update_expr, expr_names, expr_values)`
        """
        # Build SET expression for static bucket params
        # Use numeric index for expression names since limit names can contain hyphens
        set_parts: list[str] = []
        remove_parts: list[str] = []
        expr_names: dict[str, str] = {}
        expr_values: dict[str, dict[str, Any]] = {}
        if soft_until_ms is None and any(limit.soft for limit in limits):
            soft_until_ms = self._stamp_deadline(self._now_ms())

        for i, limit in enumerate(limits):
            name = limit.name
            # Capacity (millitokens)
            cp_attr = schema.bucket_attr(name, schema.BUCKET_FIELD_CP)
            set_parts.append(f"#cp{i} = :cp{i}")
            expr_names[f"#cp{i}"] = cp_attr
            expr_values[f":cp{i}"] = {"N": str(limit.capacity * 1000)}

            # Refill amount (millitokens)
            ra_attr = schema.bucket_attr(name, schema.BUCKET_FIELD_RA)
            set_parts.append(f"#ra{i} = :ra{i}")
            expr_names[f"#ra{i}"] = ra_attr
            expr_values[f":ra{i}"] = {"N": str(limit.refill_amount * 1000)}

            # Refill period (milliseconds)
            rp_attr = schema.bucket_attr(name, schema.BUCKET_FIELD_RP)
            set_parts.append(f"#rp{i} = :rp{i}")
            expr_names[f"#rp{i}"] = rp_attr
            expr_values[f":rp{i}"] = {"N": str(limit.refill_period_seconds * 1000)}

            # Duration window length in seconds (ADR-139). SET where the
            # resolved limit has one, REMOVE where it does not. Absence means
            # "this limit has no duration window", full stop — there is no
            # item-level default to inherit, so this needs no
            # BUCKET_SCHED_NONE analogue (#541). A `rsa` left behind on a
            # limit converted back to a drip would keep the item
            # reconstructing as a quota forever.
            #
            # `ws` (window start) is deliberately NOT written here. A config
            # change is not a rollover, and stamping it would restart every
            # caller's window on an unrelated edit — the failure ADR-138
            # warned about for a window read off `vu`, and the reason
            # ADR-139 keeps the anchor in its own attribute rather than
            # deriving it there. The `vu = 0` this write already stamps
            # unconditionally (below) forces exactly one materialising pass,
            # which anchors a first window if none exists yet
            # (`_open_window_if_elapsed`'s `end is None` branch) or leaves an
            # existing one alone if it has not elapsed.
            rsa_attr = schema.bucket_attr(name, schema.BUCKET_FIELD_RSA)
            expr_names[f"#rsa{i}"] = rsa_attr
            if limit.reset_after_seconds is not None:
                set_parts.append(f"#rsa{i} = :rsa{i}")
                expr_values[f":rsa{i}"] = {"N": str(limit.reset_after_seconds)}
            else:
                remove_parts.append(f"#rsa{i}")

            # Soft-ness travels with the limit (#467, ADR-151): SET where the
            # resolved limit is soft, REMOVE where it is hard. Like `rsa`, no
            # item-level default exists, so absence means hard, full stop.
            soft_attr = schema.bucket_attr(name, schema.BUCKET_FIELD_SOFT)
            expr_names[f"#sft{i}"] = soft_attr
            if limit.soft:
                set_parts.append(f"#sft{i} = :sft{i}")
                expr_values[f":sft{i}"] = {"N": str(soft_until_ms)}
            else:
                remove_parts.append(f"#sft{i}")

        # Re-stamp both schedules (#222 §2.2, §3.6). The aggregator reads the
        # item and nothing else, so a bucket left holding a superseded `sched`
        # is refilled toward a ceiling the operator has already changed, and
        # one left holding a superseded `rsched` keeps resetting on a calendar
        # nobody asked for any more.
        encoded = self._encode_item_schedules(
            [(limit.name, limit.schedule, limit.reset_schedule) for limit in limits]
        )
        # `sched_tz` is shared by both tuples, so it is decided once, from
        # whether *anything* on the item is scheduled. Deciding it inside the
        # parameter branch would REMOVE it for a quota carrying only a reset —
        # and the stored `rsched` would then decode as UTC forever — or, worse,
        # SET and REMOVE it in one expression (#488).
        expr_names["#sched_tz"] = schema.BUCKET_FIELD_SCHED_TZ
        if encoded is None:
            tz, param, reset = None, None, None
            remove_parts.append("#sched_tz")
        else:
            tz, param, reset = encoded
            set_parts.append("#sched_tz = :sched_tz")
            expr_values[":sched_tz"] = {"S": tz}

        # Per-limit overrides are SET where a limit differs from the item
        # default and REMOVEd everywhere else — including on the scheduled
        # branch. Absence means "inherit the item default", so a limit that
        # used to carry its own schedule and now shares the default keeps
        # enforcing the superseded one forever unless its override is
        # stripped. A limit that now has *no* schedule is not in that class:
        # it gets `BUCKET_SCHED_NONE` SET rather than its override REMOVEd
        # (#541), because removing it would make it inherit the default
        # instead. Each alias lands in exactly one of the two lists, never
        # both (#488).
        for prefix, field, part in (
            ("sched", schema.BUCKET_FIELD_SCHED, param),
            ("rsched", schema.BUCKET_FIELD_RSCHED, reset),
        ):
            item_alias = f"#{prefix}"
            expr_names[item_alias] = field
            if part is None:
                overrides: dict[str, str] = {}
                remove_parts.append(item_alias)
            else:
                default_compact, overrides = part
                set_parts.append(f"{item_alias} = :{prefix}")
                expr_values[f":{prefix}"] = {"S": default_compact}
            for i, limit in enumerate(limits):
                alias = f"#l{prefix}{i}"
                expr_names[alias] = schema.bucket_attr(limit.name, field)
                compact = overrides.get(limit.name)
                if compact is None:
                    remove_parts.append(alias)
                else:
                    set_parts.append(f"{alias} = :l{prefix}{i}")
                    expr_values[f":l{prefix}{i}"] = {"S": compact}

        # Outside both branches, so it runs on EVERY fan-out, scheduled or
        # not: force exactly one materialising pass, which clamps any surplus
        # over a lowered ceiling before the fast path can spend it. #496 made
        # `refill_bucket` clamp on its early-return paths, but the speculative
        # fast path is a pure ADD with no cap maths, so nothing else trims a
        # bucket after a `set_limits` capacity shrink — this is what lets #222
        # subsume #469 completely rather than partially. Nesting it inside the
        # `if` above would leave every *unscheduled* entity exposed, which is
        # most of them. `#vu` is SET here and must therefore never join
        # `remove_parts` above: SET and REMOVE on one attribute in a single
        # UpdateExpression is the ValidationException #488 hit.
        set_parts.append("#vu = :vu_zero")
        expr_names["#vu"] = schema.BUCKET_FIELD_VU
        expr_values[":vu_zero"] = {"N": "0"}

        # Handle TTL update (issue #327)
        if bucket_ttl_refill_multiplier is not None:
            expr_names["#ttl"] = "ttl"
            if bucket_ttl_refill_multiplier > 0:
                ttl_seconds = schema.calculate_bucket_ttl_seconds(
                    limits, bucket_ttl_refill_multiplier
                )
                if ttl_seconds is not None:
                    now_ms = self._now_ms()
                    set_parts.append("#ttl = :ttl_val")
                    expr_values[":ttl_val"] = {"N": str(schema.calculate_ttl(now_ms, ttl_seconds))}
            else:
                # REMOVE ttl (entity has custom limits, bucket should persist)
                remove_parts.append("#ttl")

        # Handle stale limit attribute removal (issue #327)
        # Note: RF (last_refill_ms) is shared across all limits in a composite
        # bucket and must NOT be removed when individual limits are stale.
        #
        # Monotonic counters, NOT the stale name: `NAME_PATTERN` allows `-` and
        # `.` in a limit name and neither is legal in an expression attribute
        # alias (`.` is parsed as a document-path separator), so interpolating
        # the name builds an expression DynamoDB rejects with a
        # ValidationException — after the config item has already been written.
        # `sorted` only to keep the expression deterministic for tests.
        # The provisioner mirror does the same (`bucket_sync.py`).
        for i, stale_name in enumerate(sorted(stale_limit_names or ())):
            for j, field in enumerate(
                (
                    schema.BUCKET_FIELD_TK,
                    schema.BUCKET_FIELD_CP,
                    schema.BUCKET_FIELD_RA,
                    schema.BUCKET_FIELD_RP,
                    schema.BUCKET_FIELD_TC,
                    # A dropped limit's own schedule overrides go with it.
                    # Left behind they are orphan state that re-attaches the
                    # moment a limit of that name is configured again.
                    schema.BUCKET_FIELD_SCHED,
                    schema.BUCKET_FIELD_RSCHED,
                    # And its soft stamp (#467), for the same reason.
                    schema.BUCKET_FIELD_SOFT,
                    # And its fill instant (#818): left behind, a limit of that
                    # name configured again would read it against new
                    # parameters, and a smaller `ra` puts it decades ahead.
                    schema.BUCKET_FIELD_FI,
                )
            ):
                alias = f"#stale{i}_{j}"
                expr_names[alias] = schema.bucket_attr(stale_name, field)
                remove_parts.append(alias)

        # A limit that is now a quota keeps no fill instant (#818): a quota's
        # balance is `tk`, and a fill instant left beside it would re-attach,
        # against new parameters, if the name drips again. Positional tokens.
        for i, limit in enumerate(limit for limit in limits if limit.is_quota):
            expr_names[f"#zq{i}"] = schema.bucket_attr(limit.name, schema.BUCKET_FIELD_FI)
            remove_parts.append(f"#zq{i}")

        # Build update expression
        update_expr = f"SET {', '.join(set_parts)}"
        if remove_parts:
            update_expr += f" REMOVE {', '.join(remove_parts)}"
        return update_expr, expr_names, expr_values

    async def _sync_one_bucket_shard_from_plans(
        self,
        pk: str,
        plans: dict[str, tuple[str, dict[str, str], dict[str, dict[str, Any]]]],
    ) -> bool:
        """Apply the plan built for this bucket's own resource.

        Args:
            pk: Full bucket partition key (namespace- and shard-qualified)
            plans: Prepared updates keyed by resource; every discovered bucket's
                resource has an entry. An entry with an empty expression is
                skipped — nothing resolved for that resource, so there is no
                correct value to write.

        Returns:
            True if a bucket item was written.
        """
        _ns, _eid, bucket_resource, _shard = schema.parse_bucket_pk(pk)
        update_expr, expr_names, expr_values = plans[bucket_resource]
        if not update_expr:
            return False
        return await self._sync_one_bucket_shard(pk, update_expr, expr_names, expr_values)

    async def _sync_one_bucket_shard(
        self,
        pk: str,
        update_expr: str,
        expr_names: dict[str, str],
        expr_values: dict[str, dict[str, Any]],
        *,
        image: dict[str, Any] | None = None,
    ) -> bool:
        """Apply one shard's static-param update, tolerating a vanished shard.

        Args:
            pk: Full bucket partition key (namespace- and shard-qualified)
            update_expr: SET/REMOVE expression built by `_sync_bucket_params`
            expr_names: Expression attribute name aliases
            expr_values: Expression attribute values
            image: The item as the caller just read it, strongly consistent:
                the first write is built from it instead of from the image a
                refused write returns (1 RCU instead of 1 WCU).

        Returns:
            True if the item was written, False if the shard had vanished.
        """
        client = await self._get_client()
        # A shard storing fill instants is re-expressed in the same write, from
        # the parameters read to the ones written, pinned on that read (ADR-155,
        # `fill_sync`): today's write refuses one (`xi`) and returns its image.
        item = image
        if item is not None and await self._wait_out_raise(item):
            item = None  # a raise held the shard: its image is stale now
        for _attempt in range(_SYNC_ATTEMPTS):
            extended = (
                fill_sync.reexpression(item, update_expr, expr_names, expr_values, self._now_ms())
                if item is not None
                else None
            )
            if extended is None:
                request = {
                    "UpdateExpression": update_expr,
                    "ConditionExpression": "attribute_exists(PK) AND attribute_not_exists(#zsxi)",
                    "ExpressionAttributeNames": {**expr_names, "#zsxi": schema.BUCKET_FIELD_XI},
                    "ExpressionAttributeValues": expr_values,
                }
            else:
                expression, names, values, condition = extended
                request = {
                    "UpdateExpression": expression,
                    "ConditionExpression": condition,
                    "ExpressionAttributeNames": names,
                    "ExpressionAttributeValues": values,
                }
            try:
                await self._update_stamp(
                    client,
                    TableName=self.table_name,
                    Key={"PK": {"S": pk}, "SK": {"S": schema.sk_state()}},
                    ReturnValuesOnConditionCheckFailure="ALL_OLD",
                    **request,
                )
            except ClientError as e:
                if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                    raise
                item = cast(dict[str, Any] | None, e.response.get("Item"))
                if item is None:
                    # Bucket does not exist (yet, or any more: TTL can expire a
                    # shard between discovery and this write). Either way there
                    # is nothing to reconcile — a bucket created later is
                    # created with the current params.
                    return False
                if await self._wait_out_raise(item):
                    # A raise held the shard (ADR-156); its image is stale now.
                    # The plain write fails on the `xi` the raise left and
                    # returns the item to re-express from.
                    item = None
                continue
            return True
        raise RateLimiterUnavailable(
            "a bucket kept changing under its parameter sync",
            stack_name=self.stack_name,
        )

    async def reconcile_bucket_to_defaults(
        self,
        entity_id: str,
        resource: str,
        effective_limits: list[Limit],
        stale_limit_names: set[str] | None = None,
    ) -> None:
        """Reconcile bucket to effective defaults after config deletion (issue #327).

        Updates limit fields (cp, ra, rp) to match the new effective
        limits, sets TTL (since entity is now on defaults), and removes
        stale limit attributes that no longer exist in the effective config.

        No-op if bucket doesn't exist (uses attribute_exists(PK) condition).

        Args:
            entity_id: ID of the entity
            resource: Resource name
            effective_limits: The new effective limits (resource/system defaults)
            stale_limit_names: Limit names to REMOVE from bucket (limits that
                were in the deleted entity config but not in effective defaults)
        """
        await self._sync_bucket_params(
            entity_id,
            resource,
            effective_limits,
            bucket_ttl_refill_multiplier=self._bucket_ttl_refill_multiplier,
            stale_limit_names=stale_limit_names,
        )

    async def _cleanup_entity_config_registry(self, resource: str) -> None:
        """Remove resource from entity config registry if count <= 0.

        Called after decrementing to clean up zero/negative counts.
        Uses conditional REMOVE to avoid race conditions.
        """
        client = await self._get_client()

        try:
            await client.update_item(
                TableName=self.table_name,
                Key={
                    "PK": {"S": schema.pk_system(self._namespace_id)},
                    "SK": {"S": schema.sk_entity_config_resources()},
                },
                UpdateExpression="REMOVE #resource",
                ConditionExpression="#resource <= :zero",
                ExpressionAttributeNames={"#resource": resource},
                ExpressionAttributeValues={":zero": {"N": "0"}},
            )
        except ClientError as e:
            if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            # Count > 0, which is expected - nothing to clean up

    async def get_limits(
        self,
        entity_id: str,
        resource: str = schema.DEFAULT_RESOURCE,
    ) -> list[Limit]:
        """Get stored limit configs for an entity (composite format, ADR-114).

        Reads a single composite item with SK '#CONFIG#{resource}' containing
        all limits for the entity+resource pair.
        """
        client = await self._get_client()

        # ADR-105: Use eventually consistent reads for config (0.5 RCU vs 1 RCU)
        response = await client.get_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": schema.pk_entity(self._namespace_id, entity_id)},
                "SK": {"S": schema.sk_config(resource)},
            },
            ConsistentRead=False,
        )

        item = response.get("Item")
        if not item:
            return []

        return self._deserialize_composite_limits(item)

    async def get_entity_disabled(self, entity_id: str, resource: str) -> bool | str | None:
        """Read the ``disabled`` value from an entity config item.

        Returns:
            True or False when explicitly set, ``"bypass"`` for a bypass
            (#311), None when unset (inherit).
        """
        disabled, _cascade = await self._get_entity_config_flags(entity_id, resource)
        return disabled

    async def get_entity_cascade(self, entity_id: str, resource: str) -> bool | None:
        """Read the tri-state cascade policy from an entity config item (ADR-146).

        Returns:
            True or False when explicitly set, None when unset (inherit).
        """
        _disabled, cascade = await self._get_entity_config_flags(entity_id, resource)
        return cascade

    async def _get_entity_config_flags(
        self, entity_id: str, resource: str
    ) -> tuple[bool | str | None, bool | None]:
        """The tri-state `(disabled, cascade)` stored on an entity config item."""
        return await self._get_config_flags(
            schema.pk_entity(self._namespace_id, entity_id), schema.sk_config(resource)
        )

    async def _get_config_flags(self, pk: str, sk: str) -> tuple[bool | str | None, bool | None]:
        """The tri-state `(disabled, cascade)` stored on one config item.

        One read serves both, so a full-replace setter preserving them costs what
        preserving `disabled` alone did (ADR-125, ADR-146).
        """
        client = await self._get_client()
        response = await client.get_item(
            TableName=self.table_name,
            Key={"PK": {"S": pk}, "SK": {"S": sk}},
            ConsistentRead=False,
        )
        item = response.get("Item")
        if not item:
            return None, None
        return schema.decode_disabled(item), schema.decode_cascade(item)

    @clears_rejection_cache
    async def delete_limits(
        self,
        entity_id: str,
        resource: str = schema.DEFAULT_RESOURCE,
        principal: str | None = None,
    ) -> None:
        """
        Delete stored limit configs for an entity (composite format, ADR-114).

        Deletes the single composite config item for this entity+resource.

        Args:
            entity_id: ID of the entity
            resource: Resource name (defaults to "_default_")
            principal: Caller identity for audit logging
        """
        client = await self._get_client()

        # Does this config actually decide `disabled`? If not, deleting it
        # cannot change resolve_disabled()'s answer and the fan-out below is
        # pure waste (two GSI3 discovery passes, a resolve per entity and an
        # UpdateItem per bucket, all serial).
        #
        # This path deletes inside a TransactWriteItems, and transactions
        # return no old image on success — the per-item Delete shape only
        # offers ReturnValuesOnConditionCheckFailure. So it costs one
        # projected GetItem (1 RCU) to avoid a fan-out proportional to the
        # entity's bucket count. `disabled` is a DynamoDB reserved word,
        # hence the alias.
        #
        # Strongly consistent (#872): what this read finds is what the
        # fan-outs below are decided from, and a stale replica that had not
        # seen a `disabled` set a moment ago would skip the one that lifts it.
        existing = await client.get_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": schema.pk_entity(self._namespace_id, entity_id)},
                "SK": {"S": schema.sk_config(resource)},
            },
            ProjectionExpression="#disabled, #cascade",
            ExpressionAttributeNames={
                "#disabled": schema.CONFIG_FIELD_DISABLED,
                "#cascade": schema.CONFIG_FIELD_CASCADE,
            },
            ConsistentRead=True,
        )
        had_disabled = schema.CONFIG_FIELD_DISABLED in (existing.get("Item") or {})
        # The same question for the cascade policy (ADR-146), from the same read.
        had_cascade = schema.CONFIG_FIELD_CASCADE in (existing.get("Item") or {})

        config_key = {
            "PK": {"S": schema.pk_entity(self._namespace_id, entity_id)},
            "SK": {"S": schema.sk_config(resource)},
        }
        # Use transaction to atomically delete config + decrement registry (issue #288)
        # This prevents double-decrement if delete_limits is called twice.
        # Only an item carrying GSI3PK was ever counted (see set_limits).
        counted = True
        try:
            await client.transact_write_items(
                TransactItems=[
                    {
                        "Delete": {
                            "TableName": self.table_name,
                            "Key": config_key,
                            "ConditionExpression": "attribute_exists(GSI3PK)",
                        }
                    },
                    {
                        "Update": {
                            "TableName": self.table_name,
                            "Key": {
                                "PK": {"S": schema.pk_system(self._namespace_id)},
                                "SK": {"S": schema.sk_entity_config_resources()},
                            },
                            "UpdateExpression": "ADD #resource :minus_one",
                            "ExpressionAttributeNames": {"#resource": resource},
                            "ExpressionAttributeValues": {":minus_one": {"N": "-1"}},
                        }
                    },
                ]
            )
        except ClientError as e:
            if e.response["Error"]["Code"] == "TransactionCanceledException":
                # Check if cancellation was due to condition failure (item doesn't exist)
                reasons = e.response.get("CancellationReasons", [])
                if not (reasons and reasons[0].get("Code") == "ConditionalCheckFailed"):
                    raise
            else:
                raise
            # Absent, or an item the provisioner wrote before it kept the
            # registry (no GSI3PK, never counted): delete that one alone.
            #
            # As a transaction of one, never a plain `DeleteItem` (#872). The
            # SDK re-sends a write whose reply it lost, and a re-sent
            # `DeleteItem` whose first send landed finds nothing: read as
            # "nothing to delete", the call returned before the fan-outs of a
            # delete that did happen. A re-sent transaction carries its
            # `ClientRequestToken`, so DynamoDB answers it as it answered the
            # first send, and success means this call deleted the item.
            try:
                await client.transact_write_items(
                    TransactItems=[
                        {
                            "Delete": {
                                "TableName": self.table_name,
                                "Key": config_key,
                                "ConditionExpression": (
                                    "attribute_exists(PK) AND attribute_not_exists(GSI3PK)"
                                ),
                            }
                        }
                    ]
                )
            except ClientError as fallback_error:
                if _cancellation_reasons(fallback_error) != {"ConditionalCheckFailed"}:
                    raise
                # Nothing to delete, another caller's delete landed first, or
                # a counted item appeared in between (a concurrent
                # set_limits) and this delete lost the race exactly as if it
                # had run first: no fan-out, no audit. Whichever it was, the
                # level may have changed under this process's cache, which
                # the caller resolves the fallback limits from.
                self._config_cache.evict_entity(entity_id, resource)
                return
            counted = False

        if counted:
            # Cleanup: remove registry attribute if count <= 0
            await self._cleanup_entity_config_registry(resource)

        # Auto-evict from config cache so next resolve reads fresh config (ADR-122)
        self._config_cache.evict_entity(entity_id, resource)

        # The deleted item is where this level's `disabled` lived, so removing
        # it can change resolve_disabled()'s answer in either direction. Re-stamp
        # so the denormalized bucket flag never contradicts the resolution
        # (ADR-125). Deleting the `_default_` config is an entity-wide change, so
        # it fans out unscoped and each bucket's own resource is re-resolved.
        # Only restamp when the deleted config was actually carrying a
        # `disabled` value; otherwise the resolution is unchanged and every
        # bucket already holds the right stamp. An explicit `disabled: false`
        # counts as present — dropping a carve-out re-disables the entity.
        if had_disabled:
            if resource == schema.DEFAULT_RESOURCE:
                await self._fanout_entity(entity_id, None, disabled=False)
            else:
                effective = await self._access_stamp(entity_id, resource)
                await self._fanout_entity(entity_id, resource, disabled=effective)
        # Likewise for a cascade policy this level was deciding (ADR-146).
        if had_cascade:
            await self._fanout_cascade(entity_id=entity_id, resource=resource)

        # Log audit event
        await self._log_audit_event(
            action=AuditAction.LIMITS_DELETED,
            entity_id=entity_id,
            principal=principal,
            resource=resource,
        )

    async def list_entities_with_custom_limits(
        self,
        resource: str,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> tuple[list[str], str | None]:
        """
        List all entities that have custom limit configurations for a resource.

        Uses GSI3 sparse index for efficient queries. Only entity-level configs
        have GSI3 attributes, so this query returns only entities with custom
        limits (not system or resource defaults).

        Args:
            resource: Resource to filter by (required).
            limit: Maximum number of entities to return. None for all.
            cursor: Pagination cursor from previous call. None for first page.

        Returns:
            Tuple of (entity_ids, next_cursor). next_cursor is None if no more results.
        """
        import base64
        import json

        client = await self._get_client()

        query_params: dict[str, Any] = {
            "TableName": self.table_name,
            "IndexName": schema.GSI3_NAME,
            "KeyConditionExpression": "GSI3PK = :pk",
            "ExpressionAttributeValues": {
                ":pk": {"S": schema.gsi3_pk_entity_config(self._namespace_id, resource)}
            },
        }

        if limit is not None:
            query_params["Limit"] = limit
        if cursor is not None:
            # Decode cursor (base64 encoded LastEvaluatedKey)
            query_params["ExclusiveStartKey"] = json.loads(base64.b64decode(cursor))

        response = await client.query(**query_params)

        entity_ids: list[str] = []
        for item in response.get("Items", []):
            entity_id = item.get("GSI3SK", {}).get("S")
            if entity_id:
                entity_ids.append(entity_id)

        # Encode next cursor if more results
        next_cursor: str | None = None
        if "LastEvaluatedKey" in response:
            next_cursor = base64.b64encode(
                json.dumps(response["LastEvaluatedKey"]).encode()
            ).decode()

        return entity_ids, next_cursor

    async def list_resources_with_entity_configs(self) -> list[str]:
        """
        List all resources that have entity-level custom limit configs.

        Uses the entity config resources registry (wide column with ref counts)
        for efficient O(1) lookup. Returns resources with count > 0.

        Returns:
            Sorted list of resource names with at least one entity having custom limits
        """
        client = await self._get_client()

        # Read from entity config resources registry (single GetItem: 1 RCU)
        response = await client.get_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": schema.pk_system(self._namespace_id)},
                "SK": {"S": schema.sk_entity_config_resources()},
            },
            ConsistentRead=False,
        )

        # Extract resource names from numeric attributes (wide column pattern)
        item = response.get("Item", {})
        resources = []
        for attr_name, attr_value in item.items():
            # Skip key attributes
            if attr_name in ("PK", "SK"):
                continue
            # Include resources with count > 0
            count_str = attr_value.get("N")
            if count_str is not None and int(count_str) > 0:
                resources.append(attr_name)

        return sorted(resources)

    # -------------------------------------------------------------------------
    # Resource-level limit config operations (composite format, ADR-114)
    # -------------------------------------------------------------------------

    @clears_rejection_cache
    async def set_resource_defaults(
        self,
        resource: str,
        limits: list[Limit],
        principal: str | None = None,
        *,
        disabled: bool | str | None = _PRESERVE_DISABLED,
        cascade: bool | None = _PRESERVE_CASCADE,
    ) -> None:
        """
        Store default limit configs for a resource (composite format, ADR-114).

        All limits for a resource are stored in a single composite item
        with SK '#CONFIG'. This reduces cache-miss cost.

        Args:
            resource: Resource name
            limits: List of Limit configurations to store
            principal: Caller identity for audit logging
            disabled: Tri-state disabled flag. Defaults to preserving whatever
                value is already stored (this is a full-replace PutItem, so an
                explicit value must be passed to change it; see ADR-125).
                Passing an explicit value also fans out to existing buckets,
                exactly as `disable_resource()`/`enable_resource()` do.
                ``"bypass"`` bypasses the resource (#311): see
                `bypass_resource()`; gated at 0.17.0 like a soft limit.
            cascade: Tri-state cascade policy (ADR-146), preserved the same way.
                An explicit value is gated on the stack's version and fans out
                like `set_resource_cascade()`.

        A change to the limits reaches the resource's active buckets
        (ADR-153, #823): each bucket its defaults decide is read and written
        once (`_fanout_params`). Re-setting the same limits writes no bucket.
        Whether anything changed is read off the level before the write
        (strongly consistent, 1 RCU), so a write the SDK had to send twice
        still fans out (#872).

        Raises:
            VersionMismatchError: ``limits`` carries a ``reset_after`` limit
                and the stack's Lambdas predate it (#638), or an explicit
                ``cascade`` and they predate the cascade policy. Nothing is
                written.
            FanoutIncomplete: The config is written but a bucket write failed
                part-way; carries how many landed. Re-running reconciles.
        """
        validate_resource(resource)
        client = await self._get_client()
        await self._require_reset_after_readers(limits)
        await self._require_soft_readers(limits)
        if disabled is not _PRESERVE_DISABLED:
            schema.encode_disabled(disabled)  # rejects an unknown value before any I/O
            if disabled == schema.DISABLED_BYPASS:
                await self._require_non_enforcing_readers()
        cascade_explicit = cascade is not _PRESERVE_CASCADE
        if cascade_explicit:
            await self._require_cascade_policy_readers()

        # Full-replace PutItem would drop `disabled` and `cascade`; preserve
        # them unless the caller passed an explicit value (ADR-125, ADR-146).
        # One read serves both, and is what the limit fan-outs below are
        # predicted from (#872), so it is strongly consistent.
        disabled_explicit = disabled is not _PRESERVE_DISABLED
        before = await self._read_config_level(
            schema.pk_resource(self._namespace_id, resource), schema.sk_config()
        )
        stored_disabled = schema.decode_disabled(before) if before else None
        stored_cascade = schema.decode_cascade(before) if before else None
        if not disabled_explicit:
            disabled = stored_disabled
        if not cascade_explicit:
            cascade = stored_cascade

        # Build composite config item with all limits
        item: dict[str, Any] = {
            "PK": {"S": schema.pk_resource(self._namespace_id, resource)},
            "SK": {"S": schema.sk_config()},
            "resource": {"S": resource},
            "config_version": {"N": "1"},
            # GSI4: namespace-scoped item discovery
            "GSI4PK": {"S": self._namespace_id},
            "GSI4SK": {"S": schema.pk_resource(self._namespace_id, resource)},
        }

        # Add l_* attributes for each limit
        self._serialize_composite_limits(limits, item)

        disabled_attr = schema.encode_disabled(disabled)
        if disabled_attr is not None:
            item[schema.CONFIG_FIELD_DISABLED] = disabled_attr
        cascade_attr = schema.encode_cascade(cascade)
        if cascade_attr is not None:
            item[schema.CONFIG_FIELD_CASCADE] = cascade_attr

        # Single PutItem replaces any existing config for this resource. Only
        # a change needs existing buckets restamped (#467, #823): predicted
        # from the read above, to which the write's free old image can only
        # add. A write the SDK sent twice returns the first send's item as its
        # old image, which says nothing changed (#872).
        replaced = await client.put_item(
            TableName=self.table_name, Item=item, ReturnValues="ALL_OLD"
        )
        soft_changed, limits_changed, dropped = self._owed_fanouts(
            before, replaced.get("Attributes"), limits
        )

        # Add resource to the registry using atomic ADD operation
        await client.update_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": schema.pk_system(self._namespace_id)},
                "SK": {"S": schema.sk_resources()},
            },
            UpdateExpression=(
                "SET GSI4PK = if_not_exists(GSI4PK, :gsi4pk),"
                " GSI4SK = if_not_exists(GSI4SK, :gsi4sk)"
                " ADD resources :resource"
            ),
            ExpressionAttributeValues={
                ":resource": {"SS": [resource]},
                ":gsi4pk": {"S": self._namespace_id},
                ":gsi4sk": {"S": schema.pk_system(self._namespace_id)},
            },
        )

        # An explicit `disabled` changes what resolve_disabled() answers, so the
        # denormalized bucket stamp has to follow it eagerly — same contract as
        # disable_resource()/enable_resource() (ADR-125). With the preserve
        # sentinel the stored value is unchanged, so no fan-out is needed.
        if disabled_explicit:
            await self._fanout_resource(
                resource, disabled=disabled if disabled is not None else False
            )
        if cascade_explicit:
            await self.invalidate_config_cache()
            await self._fanout_cascade(resource=resource)
        # A resource-level change never reaches buckets otherwise (they take
        # new parameters at TTL, #271/#296), and left to TTL a soft -> hard
        # change would keep admitting without limit for seven reset periods
        # (ADR-151 §6.2). Change-only, so a routine set writes no buckets.
        if soft_changed:
            await self._fanout_soft(resource=resource, names=soft_changed)
        # Any other change reaches active buckets too (ADR-153, #823): left to
        # TTL it never reaches one used once per TTL period. Change-only.
        if limits_changed:
            await self._fanout_params(resource=resource, stale_limit_names=dropped)

        # Log audit event with special prefix
        await self._log_audit_event(
            action=AuditAction.LIMITS_SET,
            entity_id=f"$RESOURCE:{resource}",
            principal=principal,
            resource=resource,
            details={"limits": [limit.to_dict() for limit in limits]},
        )

    async def get_resource_defaults(
        self,
        resource: str,
    ) -> list[Limit]:
        """Get stored default limit configs for a resource (composite format, ADR-114).

        Reads a single composite item with SK '#CONFIG' containing all limits
        for the resource.
        """
        validate_resource(resource)
        client = await self._get_client()

        # ADR-105: Use eventually consistent reads for config (0.5 RCU vs 1 RCU)
        response = await client.get_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": schema.pk_resource(self._namespace_id, resource)},
                "SK": {"S": schema.sk_config()},
            },
            ConsistentRead=False,
        )

        item = response.get("Item")
        if not item:
            return []

        return self._deserialize_composite_limits(item)

    async def get_resource_disabled(self, resource: str) -> bool | str | None:
        """Read the ``disabled`` value from a resource config item.

        Returns:
            True or False when explicitly set, ``"bypass"`` for a bypass
            (#311), None when unset (inherit).
        """
        validate_resource(resource)
        disabled, _cascade = await self._get_resource_config_flags(resource)
        return disabled

    async def get_resource_cascade(self, resource: str) -> bool | None:
        """Read the tri-state cascade policy from a resource config item (ADR-146).

        Returns:
            True or False when explicitly set, None when unset (inherit).
        """
        validate_resource(resource)
        _disabled, cascade = await self._get_resource_config_flags(resource)
        return cascade

    async def _get_resource_config_flags(
        self, resource: str
    ) -> tuple[bool | str | None, bool | None]:
        """The tri-state `(disabled, cascade)` stored on a resource config item."""
        return await self._get_config_flags(
            schema.pk_resource(self._namespace_id, resource), schema.sk_config()
        )

    @clears_rejection_cache
    async def delete_resource_defaults(
        self,
        resource: str,
        principal: str | None = None,
    ) -> None:
        """
        Delete stored default limit configs for a resource (composite format, ADR-114).

        Deletes the single composite config item for this resource.

        Args:
            resource: Resource name
            principal: Caller identity for audit logging
        """
        validate_resource(resource)
        client = await self._get_client()

        # What the level holds before the delete decides which fan-outs below
        # are needed (#872). Read first, because the delete's own image cannot
        # be relied on: a `DeleteItem` the SDK sent twice returns no item,
        # which reads as "the level did not exist", and every bucket kept the
        # deleted level's limits and its `disabled` and cascade stamps.
        before = await self._read_config_level(
            schema.pk_resource(self._namespace_id, resource), schema.sk_config()
        )

        # Single DeleteItem removes the composite config. Its ALL_OLD image is
        # free, and can only add to what the read predicts: a value another
        # writer put on the level between the read and the delete.
        deleted = await client.delete_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": schema.pk_resource(self._namespace_id, resource)},
                "SK": {"S": schema.sk_config()},
            },
            ReturnValues="ALL_OLD",
        )
        seen = [before or {}, deleted.get("Attributes") or {}]
        had_disabled = any(schema.CONFIG_FIELD_DISABLED in item for item in seen)
        had_cascade = any(schema.CONFIG_FIELD_CASCADE in item for item in seen)
        soft_changed, limits_changed, dropped = self._owed_fanouts(
            before, deleted.get("Attributes"), []
        )

        # Remove resource from the registry using atomic DELETE operation
        await client.update_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": schema.pk_system(self._namespace_id)},
                "SK": {"S": schema.sk_resources()},
            },
            UpdateExpression="DELETE resources :resource",
            ExpressionAttributeValues={
                ":resource": {"SS": [resource]},
            },
        )

        # The deleted item is where the resource's `disabled` lived, so removing
        # it can change resolve_disabled()'s answer. With no level above resource
        # in the walk, the resource now resolves to "not disabled"; entities with
        # their own override are skipped by _fanout_resource and keep their stamp
        # (ADR-125).
        #
        # If the deleted item carried no `disabled` attribute at all, it was
        # never the deciding level, so the resolution is unchanged and every
        # bucket's stamp is already correct. Skipping is not an optimisation
        # guess: `had_disabled` is true when either the strongly consistent
        # read before the delete or the image of the item actually deleted
        # carried the attribute, so a value set in between is seen too. An
        # explicit `disabled: false` counts as present — removing a resource
        # level re-enable does change the resolution.
        if had_disabled:
            await self._fanout_resource(resource, disabled=False)
        # Likewise for a cascade policy the resource level was deciding (ADR-146).
        if had_cascade:
            await self._fanout_cascade(resource=resource)
        # A soft limit the deleted level was defining (#467): its buckets now
        # resolve elsewhere and must not keep a soft stamp nothing backs.
        if soft_changed:
            await self._fanout_soft(resource=resource, names=soft_changed)
        # Its buckets now take the system defaults (ADR-153, #823).
        if limits_changed:
            await self._fanout_params(resource=resource, stale_limit_names=dropped)

        # Log audit event
        await self._log_audit_event(
            action=AuditAction.LIMITS_DELETED,
            entity_id=f"$RESOURCE:{resource}",
            principal=principal,
            resource=resource,
        )

    async def list_resources_with_defaults(self) -> list[str]:
        """List all resources that have default limit configs from the resource registry."""
        client = await self._get_client()

        # Read from resource registry (single GetItem: 1 RCU)
        response = await client.get_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": schema.pk_system(self._namespace_id)},
                "SK": {"S": schema.sk_resources()},
            },
            ConsistentRead=False,
        )

        # Extract resources from the string set, or return empty list if registry doesn't exist
        item = response.get("Item", {})
        resources_set = item.get("resources", {}).get("SS", [])
        return sorted(resources_set)

    # -------------------------------------------------------------------------
    # System-level default config operations (composite format, ADR-114)
    # -------------------------------------------------------------------------

    @clears_rejection_cache
    async def set_system_defaults(
        self,
        limits: list[Limit],
        on_unavailable: OnUnavailableAction | None = None,
        principal: str | None = None,
    ) -> None:
        """
        Store system-wide default limits and config (composite format, ADR-114).

        All system limits and config (on_unavailable) are stored in a single
        composite item with SK '#CONFIG'. This reduces cache-miss cost.

        Args:
            limits: List of Limit configurations (apply to all resources)
            on_unavailable: Behavior when DynamoDB unavailable ("allow" or "block")
            principal: Caller identity for audit logging

        A change to the limits reaches every active bucket in the namespace
        that the system defaults decide (ADR-153, #823; `_fanout_params`).
        Whether anything changed is read off the level before the write
        (strongly consistent, 1 RCU), so a write the SDK had to send twice
        still fans out (#872).

        Raises:
            VersionMismatchError: ``limits`` carries a ``reset_after`` limit
                and the stack's Lambdas predate it (#638). Nothing is written.
            FanoutIncomplete: The config is written but a bucket write failed
                part-way; carries how many landed. Re-running reconciles.
        """
        client = await self._get_client()
        await self._require_reset_after_readers(limits)
        await self._require_soft_readers(limits)

        # Build composite config item with all limits + on_unavailable
        item: dict[str, Any] = {
            "PK": {"S": schema.pk_system(self._namespace_id)},
            "SK": {"S": schema.sk_config()},
            "config_version": {"N": "1"},
        }

        # Add on_unavailable if provided
        if on_unavailable is not None:
            item["on_unavailable"] = {"S": on_unavailable}

        # Add l_* attributes for each limit
        self._serialize_composite_limits(limits, item)

        # GSI4: namespace-scoped item discovery
        item["GSI4PK"] = {"S": self._namespace_id}
        item["GSI4SK"] = {"S": schema.pk_system(self._namespace_id)}

        # What the change-only fan-outs are predicted from (#872): the level
        # as it is before the write, which a re-sent write cannot change.
        before = await self._read_config_level(
            schema.pk_system(self._namespace_id), schema.sk_config()
        )

        # Single PutItem replaces any existing system config. Its free old
        # image can add to the prediction (a change made since the read) and
        # never takes from it.
        replaced = await client.put_item(
            TableName=self.table_name, Item=item, ReturnValues="ALL_OLD"
        )
        soft_changed, limits_changed, dropped = self._owed_fanouts(
            before, replaced.get("Attributes"), limits
        )
        if soft_changed:
            await self._fanout_soft(resource=None, names=soft_changed)
        if limits_changed:
            await self._fanout_params(resource=None, stale_limit_names=dropped)

        # Log audit event (ADR-106: use $SYSTEM for all system-level events)
        await self._log_audit_event(
            action=AuditAction.LIMITS_SET,
            entity_id="$SYSTEM",
            principal=principal,
            details={
                "limits": [limit.to_dict() for limit in limits],
                "on_unavailable": on_unavailable,
            },
        )

    async def get_system_defaults(self) -> tuple[list[Limit], OnUnavailableAction | None]:
        """
        Get system-wide default limits and config (composite format, ADR-114).

        Reads a single composite item with SK '#CONFIG' containing all limits
        and on_unavailable setting.

        Returns:
            Tuple of (limits, on_unavailable). on_unavailable may be None if not set.
        """
        client = await self._get_client()

        # ADR-105: Use eventually consistent reads for config (0.5 RCU vs 1 RCU)
        response = await client.get_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": schema.pk_system(self._namespace_id)},
                "SK": {"S": schema.sk_config()},
            },
            ConsistentRead=False,
        )

        item = response.get("Item")
        if not item:
            return [], None

        # Extract limits from composite attributes
        limits = self._deserialize_composite_limits(item)

        # Extract on_unavailable
        on_unavailable_attr = item.get("on_unavailable", {})
        on_unavailable: OnUnavailableAction | None = (
            cast(OnUnavailableAction, on_unavailable_attr.get("S"))
            if on_unavailable_attr and on_unavailable_attr.get("S")
            else None
        )

        return limits, on_unavailable

    @clears_rejection_cache
    async def delete_system_defaults(
        self,
        principal: str | None = None,
    ) -> None:
        """
        Delete all system-wide default limits and config (composite format, ADR-114).

        Deletes the single composite config item for system defaults.

        Args:
            principal: Caller identity for audit logging
        """
        client = await self._get_client()

        # The level before the delete: what the audit event names, and what
        # the fan-outs below are predicted from (#872). The delete's own image
        # cannot decide them alone: a `DeleteItem` the SDK sent twice returns
        # no item, which reads as "there were no system defaults".
        before = await self._read_config_level(
            schema.pk_system(self._namespace_id), schema.sk_config()
        )
        limits = self._deserialize_composite_limits(before) if before else []
        on_unavailable = cast(
            OnUnavailableAction | None,
            (before or {}).get("on_unavailable", {}).get("S") or None,
        )

        # Single DeleteItem removes the composite config
        deleted = await client.delete_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": schema.pk_system(self._namespace_id)},
                "SK": {"S": schema.sk_config()},
            },
            ReturnValues="ALL_OLD",
        )
        soft_changed, limits_changed, dropped = self._owed_fanouts(
            before, deleted.get("Attributes"), []
        )
        if soft_changed:
            await self._fanout_soft(resource=None, names=soft_changed)
        if limits_changed:
            await self._fanout_params(resource=None, stale_limit_names=dropped)

        # Log audit event (ADR-106: use $SYSTEM for all system-level events)
        await self._log_audit_event(
            action=AuditAction.LIMITS_DELETED,
            entity_id="$SYSTEM",
            principal=principal,
            details={
                "limits": [limit.name for limit in limits],
                "on_unavailable": on_unavailable,
            },
        )

    async def get_system_limits(self) -> list[Limit]:
        """Get system-wide default limits (without config).

        This is a convenience method that returns only the limits.
        Use get_system_defaults() to also get on_unavailable config.
        """
        limits, _ = await self.get_system_defaults()
        return limits

    # -------------------------------------------------------------------------
    # Provisioner state (declarative limits management, Issue #405)
    # -------------------------------------------------------------------------

    async def get_provisioner_state(self) -> dict[str, Any]:
        """Get the provisioner state record for this namespace.

        Returns:
            Dict with keys: managed_system, managed_resources, managed_entities,
            last_applied, applied_hash. Returns empty state if no record exists.
        """
        client = await self._get_client()
        result = await client.get_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": schema.pk_system(self._namespace_id)},
                "SK": {"S": schema.sk_provisioner()},
            },
        )
        item = result.get("Item")
        if not item:
            return {
                "managed_system": False,
                "managed_resources": [],
                "managed_entities": {},
                "last_applied": None,
                "applied_hash": None,
            }

        managed_entities: dict[str, list[str]] = {}
        raw_entities = item.get("managed_entities", {}).get("M", {})
        for entity_id, resources_attr in raw_entities.items():
            managed_entities[entity_id] = [r["S"] for r in resources_attr.get("L", [])]

        return {
            "managed_system": item.get("managed_system", {}).get("BOOL", False),
            "managed_resources": [r["S"] for r in item.get("managed_resources", {}).get("L", [])],
            "managed_entities": managed_entities,
            "last_applied": item.get("last_applied", {}).get("S"),
            "applied_hash": item.get("applied_hash", {}).get("S"),
        }

    async def put_provisioner_state(self, state: dict[str, Any]) -> None:
        """Write the provisioner state record for this namespace.

        Args:
            state: Dict with keys: managed_system, managed_resources,
                   managed_entities, last_applied, applied_hash.
        """
        client = await self._get_client()
        item: dict[str, Any] = {
            "PK": {"S": schema.pk_system(self._namespace_id)},
            "SK": {"S": schema.sk_provisioner()},
            "GSI4PK": {"S": self._namespace_id},
            "managed_system": {"BOOL": state["managed_system"]},
            "managed_resources": {"L": [{"S": r} for r in state["managed_resources"]]},
            "managed_entities": {
                "M": {
                    entity_id: {"L": [{"S": r} for r in resources]}
                    for entity_id, resources in state["managed_entities"].items()
                }
            },
            "last_applied": {"S": state["last_applied"]},
            "applied_hash": {"S": state["applied_hash"]},
        }
        await client.put_item(TableName=self.table_name, Item=item)

    # -------------------------------------------------------------------------
    # Audit retention configuration
    # -------------------------------------------------------------------------

    async def _write_audit_retention_config(self) -> None:
        """
        Write audit_retention_days to system config item.

        Uses atomic UpdateItem to avoid overwriting other system config fields.
        Called from ensure_infrastructure() after stack creation.
        """
        if self._stack_options is None:
            return
        client = await self._get_client()
        await client.update_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": schema.pk_system(self._namespace_id)},
                "SK": {"S": schema.sk_config()},
            },
            UpdateExpression="SET audit_retention_days = :ard",
            ExpressionAttributeValues={
                ":ard": {"N": str(self._stack_options.audit_retention_days)},
            },
        )
        # Update cache
        self._audit_retention_days_cache = self._stack_options.audit_retention_days

    async def _get_audit_retention_days(self) -> int:
        """
        Get audit retention days from system config or default.

        Returns cached value if available, otherwise reads from DynamoDB.
        Falls back to stack_options if available (saves DynamoDB call).
        Default is 90 days if not configured anywhere.
        """
        if self._audit_retention_days_cache is not None:
            return self._audit_retention_days_cache

        # Try to read from stack_options first (saves DynamoDB call)
        if self._stack_options is not None:
            self._audit_retention_days_cache = self._stack_options.audit_retention_days
            return self._audit_retention_days_cache

        # Read from DynamoDB system config
        client = await self._get_client()
        response = await client.get_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": schema.pk_system(self._namespace_id)},
                "SK": {"S": schema.sk_config()},
            },
            ConsistentRead=False,
        )

        item = response.get("Item", {})
        ard = item.get("audit_retention_days", {}).get("N")
        self._audit_retention_days_cache = int(ard) if ard else 90  # Default 90 days
        return self._audit_retention_days_cache

    # -------------------------------------------------------------------------
    # Version record operations
    # -------------------------------------------------------------------------

    async def get_version_record(self) -> dict[str, Any] | None:
        """
        Get the infrastructure version record.

        Returns:
            Version record with schema_version, lambda_version, etc.
            None if no version record exists.
        """
        client = await self._get_client()

        response = await client.get_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": schema.pk_system(schema.RESERVED_NAMESPACE)},
                "SK": {"S": schema.sk_version()},
            },
        )

        item = response.get("Item")
        if not item:
            return None

        result: dict[str, Any] = {}
        for key in (
            "schema_version",
            "lambda_version",
            "client_min_version",
            "updated_at",
            "updated_by",
        ):
            if key in item:
                result[key] = self._deserialize_value(item[key])
        return result

    async def ping(self) -> bool:
        """
        Check if the DynamoDB table is reachable.

        Performs a lightweight GetItem operation to verify connectivity.
        Does not verify the table is initialized or has valid data.

        Returns:
            True if the table is reachable, False otherwise.
        """
        try:
            client = await self._get_client()
            await client.get_item(
                TableName=self.table_name,
                Key={
                    "PK": {"S": schema.pk_system(schema.RESERVED_NAMESPACE)},
                    "SK": {"S": schema.sk_version()},
                },
            )
            return True
        except Exception:
            return False

    async def set_version_record(
        self,
        schema_version: str,
        lambda_version: str | None = None,
        client_min_version: str | None = None,
        updated_by: str | None = None,
    ) -> None:
        """
        Set the infrastructure version record.

        Args:
            schema_version: Current schema version (e.g., "1.0.0")
            lambda_version: Currently deployed Lambda version
            client_min_version: Minimum compatible client version. ``None``
                (the default) **keeps the stored minimum** — ``"0.0.0"`` only
                when there is none — so a Lambda deploy or upgrade never lowers
                a minimum a ``reset_after`` write raised (#638 C). Pass a value
                only to set the minimum deliberately.
            updated_by: Identifier of what performed the update
        """
        client = await self._get_client()
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        # Flat schema (v0.6.0+). Version record is table-level (one per table),
        # uses RESERVED_NAMESPACE. An UpdateItem rather than a PutItem so an
        # unspecified minimum is preserved atomically: if_not_exists keeps a
        # concurrent ratchet instead of racing a read-then-put.
        min_expr = ":min" if client_min_version is not None else "if_not_exists(#min, :min)"
        values: dict[str, Any] = {
            ":schema": {"S": schema_version},
            ":min": {"S": client_min_version or "0.0.0"},
            ":now": {"S": now},
            ":lambda": {"S": lambda_version} if lambda_version else {"NULL": True},
            ":by": {"S": updated_by} if updated_by else {"NULL": True},
            # GSI4: table-level item discovery via RESERVED_NAMESPACE
            ":gsi4pk": {"S": schema.RESERVED_NAMESPACE},
            ":gsi4sk": {"S": schema.pk_system(schema.RESERVED_NAMESPACE)},
        }
        await client.update_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": schema.pk_system(schema.RESERVED_NAMESPACE)},
                "SK": {"S": schema.sk_version()},
            },
            UpdateExpression=(
                "SET schema_version = :schema, #min = "
                + min_expr
                + ", updated_at = :now, lambda_version = :lambda, updated_by = :by,"
                " GSI4PK = :gsi4pk, GSI4SK = :gsi4sk"
            ),
            ExpressionAttributeNames={"#min": "client_min_version"},
            ExpressionAttributeValues=values,
        )

    # -------------------------------------------------------------------------
    # Audit logging operations
    # -------------------------------------------------------------------------

    def _generate_event_id(self) -> str:
        """Generate a unique event ID using ULID (monotonic, collision-free)."""
        return str(ULID())

    async def _log_audit_event(
        self,
        action: str,
        entity_id: str,
        principal: str | None = None,
        resource: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> AuditEvent:
        """
        Log an audit event to DynamoDB.

        Args:
            action: Type of action (see AuditAction constants)
            entity_id: ID of the entity affected
            principal: Caller identity who performed the action. If None,
                auto-detects from AWS STS caller identity (lazy cached).
            resource: Resource name for limit-related actions
            details: Additional action-specific details

        Returns:
            The created AuditEvent

        Raises:
            InvalidIdentifierError: If principal is invalid
        """
        event, item = await self._build_audit_item(action, entity_id, principal, resource, details)
        client = await self._get_client()
        await client.put_item(TableName=self.table_name, Item=item)
        return event

    async def _build_audit_item(
        self,
        action: str,
        entity_id: str,
        principal: str | None = None,
        resource: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> tuple[AuditEvent, dict[str, Any]]:
        """Build an audit event and its DynamoDB item, writing nothing.

        :meth:`_log_audit_event` puts it on its own; a reset or top-up puts it
        in the same transaction as the operation it records (ADR-149).
        """
        # Auto-detect principal from AWS caller identity if not provided
        if principal is None:
            principal = await self._get_caller_identity_arn()

        # Validate principal if provided (skip validation for ARNs from STS)
        # ARNs contain colons which would fail identifier validation
        # Only validate user-provided principals that aren't ARNs
        if principal is not None and not principal.startswith("arn:"):
            validate_identifier(principal, "principal")

        # Get TTL from system config (cached)
        audit_retention_days = await self._get_audit_retention_days()
        ttl_seconds = audit_retention_days * 86400

        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        event_id = self._generate_event_id()

        event = AuditEvent(
            event_id=event_id,
            timestamp=now,
            action=action,
            entity_id=entity_id,
            principal=principal,
            resource=resource,
            details=details or {},
        )

        # Build DynamoDB item (flat schema v0.6.0+)
        item: dict[str, Any] = {
            "PK": {"S": schema.pk_audit(self._namespace_id, entity_id)},
            "SK": {"S": schema.sk_audit(event_id)},
            "entity_id": {"S": entity_id},
            "event_id": {"S": event_id},
            "timestamp": {"S": now},
            "action": {"S": action},
            "principal": {"S": principal} if principal else {"NULL": True},
            "resource": {"S": resource} if resource else {"NULL": True},
            "details": {"M": self._serialize_map(details or {})},
            "ttl": {"N": str(schema.calculate_ttl(self._now_ms(), ttl_seconds))},
            # GSI4: namespace-scoped item discovery
            "GSI4PK": {"S": self._namespace_id},
            "GSI4SK": {"S": schema.pk_audit(self._namespace_id, entity_id)},
        }
        return event, item

    async def get_audit_events(
        self,
        entity_id: str,
        limit: int = 100,
        start_event_id: str | None = None,
    ) -> list[AuditEvent]:
        """
        Get audit events for an entity.

        Args:
            entity_id: ID of the entity to query
            limit: Maximum number of events to return
            start_event_id: Event ID to start after (for pagination)

        Returns:
            List of AuditEvent objects, ordered by most recent first
        """
        client = await self._get_client()

        query_args: dict[str, Any] = {
            "TableName": self.table_name,
            "KeyConditionExpression": "PK = :pk AND begins_with(SK, :sk_prefix)",
            "ExpressionAttributeValues": {
                ":pk": {"S": schema.pk_audit(self._namespace_id, entity_id)},
                ":sk_prefix": {"S": schema.SK_AUDIT},
            },
            "ScanIndexForward": False,  # Most recent first
            "Limit": limit,
        }

        if start_event_id:
            query_args["ExclusiveStartKey"] = {
                "PK": {"S": schema.pk_audit(self._namespace_id, entity_id)},
                "SK": {"S": schema.sk_audit(start_event_id)},
            }

        response = await client.query(**query_args)

        events = []
        for item in response.get("Items", []):
            event = self._deserialize_audit_event(item)
            if event:
                events.append(event)

        return events

    def _deserialize_audit_event(self, item: dict[str, Any]) -> AuditEvent | None:
        """Deserialize a DynamoDB item to AuditEvent (flat format only)."""
        if "action" not in item or "S" not in item.get("action", {}):
            return None

        details_raw = item.get("details", {})
        details = self._deserialize_map(details_raw.get("M", {})) if "M" in details_raw else {}
        principal = self._deserialize_value(item["principal"]) if "principal" in item else None
        resource = self._deserialize_value(item["resource"]) if "resource" in item else None
        return AuditEvent(
            event_id=item.get("event_id", {}).get("S", ""),
            timestamp=item.get("timestamp", {}).get("S", ""),
            action=item["action"]["S"],
            entity_id=item.get("entity_id", {}).get("S", ""),
            principal=principal,
            resource=resource,
            details=details,
        )

    # -------------------------------------------------------------------------
    # Usage snapshot operations
    # -------------------------------------------------------------------------

    async def get_usage_snapshots(
        self,
        entity_id: str | None = None,
        resource: str | None = None,
        window_type: str | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        limit: int = 100,
        next_key: dict[str, Any] | None = None,
    ) -> tuple[list[UsageSnapshot], dict[str, Any] | None]:
        """
        Query usage snapshots with filtering and pagination.

        Supports two query modes:
        1. Entity-scoped: Query by entity_id (uses primary key)
        2. Resource-scoped: Query by resource across all entities (uses GSI2)

        Args:
            entity_id: Entity to query (mutually exclusive for efficient queries)
            resource: Resource name filter (required if entity_id is None)
            window_type: Filter by window type ("hourly", "daily")
            start_time: Filter snapshots >= this timestamp (ISO format)
            end_time: Filter snapshots <= this timestamp (ISO format)
            limit: Maximum items to fetch from DynamoDB per page (default: 100)
            next_key: Pagination cursor from previous call

        Returns:
            Tuple of (snapshots, next_key). next_key is None if no more results.

        Raises:
            ValueError: If neither entity_id nor resource is provided

        Note:
            The ``limit`` parameter controls the DynamoDB query batch size.
            Client-side filters (window_type, start_time, end_time) are applied
            after fetching, so the returned count may be less than ``limit``.
            Use ``next_key`` to paginate through all matching results.
        """
        if entity_id is None and resource is None:
            raise ValueError("Either entity_id or resource must be provided")

        client = await self._get_client()
        snapshots: list[UsageSnapshot] = []

        if entity_id is not None:
            # Query by entity (primary key)
            key_condition = "PK = :pk AND begins_with(SK, :sk_prefix)"
            expression_values: dict[str, Any] = {
                ":pk": {"S": schema.pk_entity(self._namespace_id, entity_id)},
                ":sk_prefix": {"S": schema.SK_USAGE},
            }

            # If resource is also provided, narrow the SK prefix
            if resource:
                expression_values[":sk_prefix"] = {"S": f"{schema.SK_USAGE}{resource}#"}

            query_args: dict[str, Any] = {
                "TableName": self.table_name,
                "KeyConditionExpression": key_condition,
                "ExpressionAttributeValues": expression_values,
                "ScanIndexForward": False,  # Most recent first
                "Limit": limit,
            }

            if next_key:
                query_args["ExclusiveStartKey"] = next_key

            response = await client.query(**query_args)

        elif resource is not None:
            # Query by resource across entities (GSI2)
            key_condition = "GSI2PK = :pk AND begins_with(GSI2SK, :sk_prefix)"
            expression_values = {
                ":pk": {"S": schema.gsi2_pk_resource(self._namespace_id, resource)},
                ":sk_prefix": {"S": "USAGE#"},
            }

            query_args = {
                "TableName": self.table_name,
                "IndexName": schema.GSI2_NAME,
                "KeyConditionExpression": key_condition,
                "ExpressionAttributeValues": expression_values,
                "ScanIndexForward": False,  # Most recent first
                "Limit": limit,
            }

            if next_key:
                query_args["ExclusiveStartKey"] = next_key

            response = await client.query(**query_args)

        else:
            raise ValueError("Either entity_id or resource must be provided")

        # Deserialize and filter results
        for item in response.get("Items", []):
            snapshot = self._deserialize_usage_snapshot(item)
            if snapshot is None:
                continue

            # Apply filters
            if window_type and snapshot.window_type != window_type:
                continue
            if start_time and snapshot.window_start < start_time:
                continue
            if end_time and snapshot.window_start > end_time:
                continue

            snapshots.append(snapshot)

        # Get next pagination key
        returned_next_key = response.get("LastEvaluatedKey")

        return snapshots, returned_next_key

    async def get_usage_summary(
        self,
        entity_id: str | None = None,
        resource: str | None = None,
        window_type: str | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
    ) -> UsageSummary:
        """
        Aggregate usage across snapshots into a summary.

        Fetches all matching snapshots (auto-paginates internally) and computes:
        - Total consumption per limit type
        - Average consumption per snapshot per limit type
        - Time range of aggregated data

        Args:
            entity_id: Entity to query
            resource: Resource name filter
            window_type: Filter by window type ("hourly", "daily")
            start_time: Filter snapshots >= this timestamp (ISO format)
            end_time: Filter snapshots <= this timestamp (ISO format)

        Returns:
            UsageSummary with aggregated statistics

        Raises:
            ValueError: If neither entity_id nor resource is provided
        """
        # Collect all matching snapshots with auto-pagination
        all_snapshots: list[UsageSnapshot] = []
        next_key: dict[str, Any] | None = None

        while True:
            snapshots, next_key = await self.get_usage_snapshots(
                entity_id=entity_id,
                resource=resource,
                window_type=window_type,
                start_time=start_time,
                end_time=end_time,
                limit=1000,  # Larger batch for efficiency
                next_key=next_key,
            )
            all_snapshots.extend(snapshots)

            if next_key is None:
                break

            # Safety limit to prevent unbounded memory usage
            if len(all_snapshots) >= 10000:
                break

        # Aggregate statistics
        total: dict[str, int] = {}
        counts: dict[str, int] = {}
        min_window: str | None = None
        max_window: str | None = None

        for snapshot in all_snapshots:
            # Track time range
            if min_window is None or snapshot.window_start < min_window:
                min_window = snapshot.window_start
            if max_window is None or snapshot.window_start > max_window:
                max_window = snapshot.window_start

            # Sum counters
            for limit_name, value in snapshot.counters.items():
                total[limit_name] = total.get(limit_name, 0) + value
                counts[limit_name] = counts.get(limit_name, 0) + 1

        # Calculate averages
        average: dict[str, float] = {}
        for limit_name, sum_value in total.items():
            count = counts.get(limit_name, 1)
            average[limit_name] = sum_value / count if count > 0 else 0.0

        return UsageSummary(
            snapshot_count=len(all_snapshots),
            total=total,
            average=average,
            min_window_start=min_window,
            max_window_start=max_window,
        )

    def _deserialize_usage_snapshot(self, item: dict[str, Any]) -> UsageSnapshot | None:
        """
        Deserialize a DynamoDB item to UsageSnapshot.

        Snapshots use FLAT schema (no nested data.M) to support atomic ADD
        operations. See issue #168.
        """
        # Extract from flat schema (not nested data.M)
        entity_id = item.get("entity_id", {}).get("S", "")
        resource = item.get("resource", {}).get("S", "")
        window_type = item.get("window", {}).get("S", "")
        window_start = item.get("window_start", {}).get("S", "")

        if not entity_id or not resource or not window_start:
            return None

        # Calculate window_end based on window_type
        window_end = self._calculate_window_end(window_start, window_type)

        # Extract total_events
        total_events = int(item.get("total_events", {}).get("N", "0"))

        # Extract counters (dynamic limit names stored as top-level attributes)
        # Known non-counter fields to exclude
        excluded_keys = {
            "PK",
            "SK",
            "entity_id",
            "resource",
            "window",
            "window_start",
            "total_events",
            "GSI2PK",
            "GSI2SK",
            "ttl",
        }

        counters: dict[str, int] = {}
        overdrawn: dict[str, int] = {}
        for key, value in item.items():
            if key in excluded_keys:
                continue
            # Counter values are stored as numbers
            if "N" not in value:
                continue
            # `{limit}#od` counts the records that left a soft limit in debt
            # (#467). `#` cannot occur in a limit name, so it cannot collide.
            if key.endswith(schema.OVERDRAWN_COUNTER_SUFFIX):
                overdrawn[key[: -len(schema.OVERDRAWN_COUNTER_SUFFIX)]] = int(value["N"])
            else:
                counters[key] = int(value["N"])

        return UsageSnapshot(
            entity_id=entity_id,
            resource=resource,
            window_start=window_start,
            window_end=window_end,
            window_type=window_type,
            counters=counters,
            total_events=total_events,
            overdrawn=overdrawn,
        )

    def _calculate_window_end(self, window_start: str, window_type: str) -> str:
        """Calculate window end timestamp from start and type."""
        from datetime import datetime, timedelta

        try:
            # Parse ISO timestamp
            dt = datetime.fromisoformat(window_start.replace("Z", "+00:00"))

            if window_type == "hourly":
                end_dt = dt.replace(minute=59, second=59, microsecond=999999)
            elif window_type == "daily":
                end_dt = dt.replace(hour=23, minute=59, second=59, microsecond=999999)
            elif window_type == "monthly":
                # Last day of month
                if dt.month == 12:
                    end_dt = dt.replace(year=dt.year + 1, month=1, day=1) - timedelta(seconds=1)
                else:
                    end_dt = dt.replace(month=dt.month + 1, day=1) - timedelta(seconds=1)
            else:
                # Unknown window type - return window_start as window_end
                end_dt = dt

            return end_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except (ValueError, AttributeError):
            return window_start

    # -------------------------------------------------------------------------
    # Resource aggregation
    # -------------------------------------------------------------------------

    async def get_resource_buckets(
        self,
        resource: str,
        limit_name: str | None = None,
    ) -> list[BucketState]:
        """Get all buckets for a resource across all entities.

        With composite items, each GSI2 entry is one composite item per
        entity. Returns individual BucketStates, optionally filtered by limit_name.
        """
        client = await self._get_client()

        key_condition = "GSI2PK = :pk AND begins_with(GSI2SK, :sk_prefix)"
        expression_values: dict[str, Any] = {
            ":pk": {"S": schema.gsi2_pk_resource(self._namespace_id, resource)},
            ":sk_prefix": {"S": "BUCKET#"},
        }

        response = await client.query(
            TableName=self.table_name,
            IndexName=schema.GSI2_NAME,
            KeyConditionExpression=key_condition,
            ExpressionAttributeValues=expression_values,
        )

        buckets: list[BucketState] = []
        for item in response.get("Items", []):
            for bucket in self._deserialize_composite_bucket(item):
                if limit_name is None or bucket.limit_name == limit_name:
                    buckets.append(bucket)

        return buckets

    # -------------------------------------------------------------------------
    # Serialization helpers
    # -------------------------------------------------------------------------

    def _serialize_map(self, data: dict[str, Any]) -> dict[str, Any]:
        """Serialize a Python dict to DynamoDB map format."""
        result: dict[str, Any] = {}
        for key, value in data.items():
            if isinstance(value, str):
                result[key] = {"S": value}
            elif isinstance(value, bool):
                result[key] = {"BOOL": value}
            elif isinstance(value, int | float):
                result[key] = {"N": str(value)}
            elif isinstance(value, dict):
                result[key] = {"M": self._serialize_map(value)}
            elif isinstance(value, list):
                result[key] = {"L": [self._serialize_value(v) for v in value]}
            elif value is None:
                result[key] = {"NULL": True}
        return result

    def _serialize_value(self, value: Any) -> dict[str, Any]:
        """Serialize a single value to DynamoDB format."""
        if isinstance(value, str):
            return {"S": value}
        elif isinstance(value, bool):
            return {"BOOL": value}
        elif isinstance(value, int | float):
            return {"N": str(value)}
        elif isinstance(value, dict):
            return {"M": self._serialize_map(value)}
        elif isinstance(value, list):
            return {"L": [self._serialize_value(v) for v in value]}
        elif value is None:
            return {"NULL": True}
        return {"S": str(value)}

    def _deserialize_map(self, data: dict[str, Any]) -> dict[str, Any]:
        """Deserialize a DynamoDB map to Python dict."""
        result = {}
        for key, value in data.items():
            result[key] = self._deserialize_value(value)
        return result

    def _deserialize_value(self, value: dict[str, Any]) -> Any:
        """Deserialize a single DynamoDB value."""
        if "S" in value:
            return value["S"]
        elif "N" in value:
            num_str = value["N"]
            return int(num_str) if "." not in num_str else float(num_str)
        elif "BOOL" in value:
            return value["BOOL"]
        elif "M" in value:
            return self._deserialize_map(value["M"])
        elif "L" in value:
            return [self._deserialize_value(v) for v in value["L"]]
        elif "NULL" in value:
            return None
        return None

    def _deserialize_entity(self, item: dict[str, Any]) -> Entity:
        """Deserialize a DynamoDB item to Entity (flat format only)."""
        entity_id = item.get("entity_id", {}).get("S", "")
        name_val = item["name"].get("S") if "name" in item else None
        parent_val = self._deserialize_value(item["parent_id"]) if "parent_id" in item else None
        cascade_val = item.get("cascade", {}).get("BOOL", False)
        metadata_val = (
            self._deserialize_map(item["metadata"].get("M", {}))
            if "metadata" in item and "M" in item.get("metadata", {})
            else {}
        )
        created_val = item.get("created_at", {}).get("S")
        pgen_val = int(item.get(schema.ENTITY_FIELD_PGEN, {}).get("N", "0"))
        pinc_val = schema.entity_incarnation(item)

        return Entity(
            id=entity_id,
            name=name_val,
            parent_id=parent_val,
            cascade=cascade_val,
            metadata=metadata_val,
            created_at=created_val,
            parent_generation=pgen_val,
            incarnation=pinc_val,
        )

    def _deserialize_bucket(self, item: dict[str, Any]) -> BucketState:
        """Deserialize a DynamoDB item to BucketState (flat format only)."""
        # Counter is stored as FLAT top-level attribute.
        # None if not present (old bucket without counter). See issue #179.
        counter_attr = item.get("total_consumed_milli", {})
        total_consumed_milli = int(counter_attr["N"]) if "N" in counter_attr else None

        return BucketState(
            entity_id=item.get("entity_id", {}).get("S", ""),
            resource=item.get("resource", {}).get("S", ""),
            limit_name=item.get("limit_name", {}).get("S", ""),
            tokens_milli=int(item["tokens_milli"]["N"]),
            last_refill_ms=int(item.get("last_refill_ms", {}).get("N", "0")),
            capacity_milli=int(item.get("capacity_milli", {}).get("N", "0")),
            refill_amount_milli=int(item.get("refill_amount_milli", {}).get("N", "0")),
            refill_period_ms=int(item.get("refill_period_ms", {}).get("N", "0")),
            total_consumed_milli=total_consumed_milli,
        )

    def _decode_stored_schedule(
        self, attr_name: str, compact: str, tz: str, *, reset: bool = False
    ) -> tuple[schedule.ScheduleEntry, ...]:
        """Decode a stored schedule, or declare the limiter unavailable (#222 §6).

        A limiter that cannot determine which limit is in force is definitionally
        unavailable, and ``on_unavailable`` is the knob that already exists for
        that — under ``allow`` it degrades exactly the way the operator asked,
        under ``block`` it raises. The alternative, treating an unreadable
        schedule as *no* schedule, runs at the **base** limit: a parse error
        would then double a customer's limit when the schedule said ``0.5x``,
        and with ``vu`` left expired the bucket would be pinned to the slow path
        permanently.

        The parser keeps raising ``ValueError`` and is deliberately not touched.
        ``schedule.py`` is pure stdlib plus cronsim with no ``zae_limiter``
        imports, so that ``models`` can import it without a cycle and both
        Lambdas can vendor it; and the aggregator's ``_decode_schedule`` catches
        ``ValueError`` *specifically*, so raising an ``InfrastructureError``
        there would slip through that catch and re-arm the poison-pill failure
        core plan Task 14 fixed. Each boundary converts instead: the aggregator
        skips the bucket, and this is the client's conversion.

        The message carries the attribute name, the stored value, the timezone
        it was read in, and the parser's own message — which since #515 names
        which of three things happened: the value carries no version marker, it
        carries one this build cannot read (a newer client wrote it), or it is
        a same-version failure. Only the last is ambiguous between corruption
        and a mistake; ``_tokenise``'s structural discrimination applies there
        and remains a heuristic rather than a proof.
        """
        try:
            if reset:
                return schedule.decode_reset(compact, tz)
            return schedule.decode(compact, tz)
        except ValueError as exc:
            raise RateLimiterUnavailable(
                f"stored schedule in {attr_name} could not be decoded: {compact!r} ({tz}): {exc}",
                cause=exc,
                stack_name=self.stack_name,
            ) from exc

    def _decode_stored_window_int(self, attr_name: str, raw: str | None) -> int | None:
        """Parse a `b_{name}_ws` / `b_{name}_rsa` value, or declare the limiter
        unavailable (ADR-139).

        Same shape and reasoning as `_decode_stored_schedule`: unlike `sched`/
        `rsched`, `ws`/`rsa` have no grammar of their own -- they are bare `N`
        attributes, so DynamoDB legally stores a non-integral value like
        `"18000.5"` and `int()` itself can raise. Converting that to
        `RateLimiterUnavailable` (rather than letting a bare `ValueError`
        escape, or silently reading it as `None`) matters beyond the slow
        path: the ALL_OLD / ALL_NEW images behind the speculative path go
        through `_deserialize_composite_bucket`, which calls this, so an
        unguarded corruption there would raise out of a hot path with no
        indication of which attribute or item was at fault. `None` (the
        attribute is simply absent) is not corruption -- it is every bucket
        written before this attribute existed, and every `wcu` limit, which
        never carries one -- so it is returned, not raised.
        """
        if raw is None:
            return None
        try:
            return int(raw)
        except ValueError as exc:
            raise RateLimiterUnavailable(
                f"stored duration window in {attr_name} could not be decoded: {raw!r}: {exc}",
                cause=exc,
                stack_name=self.stack_name,
            ) from exc

    def _decode_stored_fill_int(self, attr_name: str, raw: str | None) -> int | None:
        """Parse a `b_{name}_fi` / `xi` value, or declare the limiter unavailable (#818).

        The same treatment `_decode_stored_window_int` gives a window: absent
        is not corruption (every item stored as `tk`), a non-integral value is.
        """
        if raw is None:
            return None
        try:
            return int(raw)
        except ValueError as exc:
            raise RateLimiterUnavailable(
                f"stored fill instant in {attr_name} could not be decoded: {raw!r}: {exc}",
                cause=exc,
                stack_name=self.stack_name,
            ) from exc

    def _deserialize_composite_bucket(self, item: dict[str, Any]) -> list[BucketState]:
        """Deserialize a composite DynamoDB item to a list of BucketStates.

        A composite bucket item stores all limits for an entity+resource in a
        single DynamoDB item. Per-limit attributes use the prefix b_{name}_{field}
        with a shared rf (refill timestamp). See ADR-114.

        Both schedule tuples are decoded off the item (#222 §4.1) under the
        same item-level-default-plus-per-limit-override rule the aggregator
        applies, so the ``ALL_OLD`` / ``ALL_NEW`` images behind the speculative
        path carry the schedule that was in force for the write. Without them
        every fast-path ``LimitStatus`` reports the base capacity, flat, inside
        a window that has already halved it. The slow path keeps this
        ``state.sched`` for a dripping limit, whose fill instant is stored under
        it (``bucket.under_item_schedule``, #841), and gives a quota the
        schedule of the config it resolved (``_do_acquire``).
        """
        entity_id = item.get("entity_id", {}).get("S", "")
        resource = item.get("resource", {}).get("S", "")
        rf = int(item.get(schema.BUCKET_FIELD_RF, {}).get("N", "0"))
        # Carried so refill math uses this shard's effective share (ADR-133).
        # The reserved wcu limit is per-partition and stays undivided.
        shard_count = int(item.get("shard_count", {}).get("N", "1"))
        vu_raw = item.get(schema.BUCKET_FIELD_VU, {}).get("N")
        stored_vu = int(vu_raw) if vu_raw is not None else None
        # Present, live or not (ADR-151 decision 8): the deadline rides beside it.
        bypass_until = schema.decode_stamp(item.get(schema.BUCKET_FIELD_BYPASS))
        bypassed = bypass_until is not None

        # One hoisted zone for the whole item, covering both tuples (#222
        # §4.1). Absent on every item written before scheduling existed, where
        # UTC is harmless: it is only ever consulted alongside a compact
        # string, and those items carry none.
        raw_sched_tz = item.get(schema.BUCKET_FIELD_SCHED_TZ, {}).get("S")
        sched_tz = raw_sched_tz or "UTC"
        item_sched = item.get(schema.BUCKET_FIELD_SCHED, {}).get("S")
        item_rsched = item.get(schema.BUCKET_FIELD_RSCHED, {}).get("S")
        # Keyed by (compact, reset) rather than by limit: the item-level
        # default is shared by every limit that has no override of its own, so
        # a 20-limit item decodes it once.
        decoded: dict[tuple[str, bool], tuple[schedule.ScheduleEntry, ...]] = {}

        def _schedule_for(
            name: str, field: str, item_compact: str | None, reset: bool
        ) -> tuple[schedule.ScheduleEntry, ...]:
            """One limit's tuple: its own override if it has one, else the item default.

            Absence means "inherit the default" — the write side only emits
            `b_{name}_{field}` where a limit's encoding *differs* from it — so
            this is the exact inverse of `_encode_one_tuple`, and the same rule
            `processor._parse_bucket_record` applies.

            `BUCKET_SCHED_NONE` is the third reading (#541): an override that
            says "this limit has none of this kind", written for every
            unscheduled limit on an item that carries a default. Without it
            "unscheduled" and "same as the default" are one byte pattern, and
            an unscheduled limit sharing an item with a scheduled one inherits
            a window it never declared.
            """
            attr = schema.bucket_attr(name, field)
            override = item.get(attr, {}).get("S")
            if override == schema.BUCKET_SCHED_NONE:
                return ()
            compact = override or item_compact
            if not compact:
                return ()
            key = (compact, reset)
            if key not in decoded:
                # The attribute that actually carried the string, not the one
                # this limit would have used: an operator reading the message
                # has to know whether to repair the item default or one
                # limit's override.
                decoded[key] = self._decode_stored_schedule(
                    attr if override else field, compact, sched_tz, reset=reset
                )
            return decoded[key]

        # Discover limit names by scanning for b_{name}_tk attributes. A `tk`
        # with no `cp` beside it is not a limit: an older client's slow path
        # created exactly that (`ADD b_{name}_tk 0`) for a limit configured
        # after the item existed (#633), and zero-filling the missing
        # parameters turned every later read into a division by zero. Skipped,
        # the limit reads as missing, the slow path seeds it, and the seed's
        # `attribute_not_exists(cp)` guard overwrites the stray balance.
        #
        # A dripping limit stored as a fill instant (ADR-154, #818) carries
        # `b_{name}_fi` in place of `tk`, and is discovered by it the same way.
        # A `tk` beside an `fi` is ignored: the fill instant is the balance.
        limit_names: list[str] = []
        suffixes = (f"_{schema.BUCKET_FIELD_TK}", f"_{schema.BUCKET_FIELD_FI}")
        for attr_name in item:
            if not attr_name.startswith(schema.BUCKET_ATTR_PREFIX):
                continue
            for suffix in suffixes:
                if not attr_name.endswith(suffix):
                    continue
                name = attr_name[len(schema.BUCKET_ATTR_PREFIX) : -len(suffix)]
                if (
                    name
                    and name not in limit_names
                    and schema.bucket_attr(name, schema.BUCKET_FIELD_CP) in item
                ):
                    limit_names.append(name)
        stored_xi = self._decode_stored_fill_int(
            schema.BUCKET_FIELD_XI, item.get(schema.BUCKET_FIELD_XI, {}).get("N")
        )
        raise_until = self._decode_stored_fill_int(
            schema.BUCKET_FIELD_RAISE, item.get(schema.BUCKET_FIELD_RAISE, {}).get("N")
        )

        buckets: list[BucketState] = []
        for name in limit_names:

            def _get(field: str) -> int:
                attr = schema.bucket_attr(name, field)
                return int(item.get(attr, {}).get("N", "0"))

            tc_attr = item.get(schema.bucket_attr(name, schema.BUCKET_FIELD_TC), {})
            total_consumed = int(tc_attr["N"]) if "N" in tc_attr else None

            # ADR-139 duration window. A missing attribute (absent on every
            # item written before the window existed, and always absent on
            # `wcu`, which never carries one) decodes to `None`, exactly like
            # `total_consumed_milli` above for the same reason -- predating
            # the attribute is not corruption. A *present but non-integral*
            # value is corruption and is converted to `RateLimiterUnavailable`
            # by `_decode_stored_window_int`, the same treatment
            # `_decode_stored_schedule` gives a corrupt `sched`/`rsched`. This
            # matters beyond the slow path: the ALL_OLD / ALL_NEW images
            # behind the speculative path go through this function too, so
            # without it every fast-path status would report a quota with no
            # window, and with an unguarded `int()` a corrupt value would
            # raise a bare, undiagnosable `ValueError` from that hot path.
            ws_name = schema.bucket_attr(name, schema.BUCKET_FIELD_WS)
            window_start_ms = self._decode_stored_window_int(
                ws_name, item.get(ws_name, {}).get("N")
            )
            rsa_name = schema.bucket_attr(name, schema.BUCKET_FIELD_RSA)
            reset_after_seconds = self._decode_stored_window_int(
                rsa_name, item.get(rsa_name, {}).get("N")
            )
            # The window-applied marker (#640), decoded the same way: absent
            # on an item written before it, where `window_rolled` falls back
            # to `rf`.
            wa_name = schema.bucket_attr(name, schema.BUCKET_FIELD_WA)
            window_applied_ms = self._decode_stored_window_int(
                wa_name, item.get(wa_name, {}).get("N")
            )
            wtc_name = schema.bucket_attr(name, schema.BUCKET_FIELD_WTC)
            window_consumed_mark = self._decode_stored_window_int(
                wtc_name, item.get(wtc_name, {}).get("N")
            )
            # `b_{name}_gc` (ADR-145): absent on an item written before it,
            # where the caller reads `None` as "use the item's `shard_count`"
            # (design §9) — decoded here, not defaulted here.
            gc_name = schema.bucket_attr(name, schema.BUCKET_FIELD_GC)
            grant_count = self._decode_stored_window_int(gc_name, item.get(gc_name, {}).get("N"))
            # `b_{name}_tu` (ADR-149), decoded the same way: absent unless an
            # operator topped this quota shard up above its grant this period.
            tu_name = schema.bucket_attr(name, schema.BUCKET_FIELD_TU)
            topped_up = self._decode_stored_window_int(tu_name, item.get(tu_name, {}).get("N"))
            # `b_{name}_rn` (ADR-149): absent until an operator reset.
            rn_name = schema.bucket_attr(name, schema.BUCKET_FIELD_RN)
            reset_number = self._decode_stored_window_int(rn_name, item.get(rn_name, {}).get("N"))

            # `wcu` is never scheduled — it tracks partition write pressure,
            # not a user limit, and is the one limit `effective_params` must
            # not scale (a 0.5x window would halve the write ceiling on
            # exactly the hot buckets sharding exists to protect). The
            # aggregator reaches the same place by exempting it at each
            # consumer instead; doing it here keeps every client consumer of
            # `state.sched` — refill, ceiling, retry estimate — covered at
            # once. Mirrors `Limit._carrier` and `BucketState.for_wcu`, which
            # both set the tuples to `()` explicitly on the write side.
            is_wcu = name == schema.WCU_LIMIT_NAME
            sched = (
                () if is_wcu else _schedule_for(name, schema.BUCKET_FIELD_SCHED, item_sched, False)
            )
            reset_sched = (
                () if is_wcu else _schedule_for(name, schema.BUCKET_FIELD_RSCHED, item_rsched, True)
            )
            soft_until = (
                None
                if is_wcu
                else schema.decode_stamp(
                    item.get(schema.bucket_attr(name, schema.BUCKET_FIELD_SOFT))
                )
            )

            fi_name = schema.bucket_attr(name, schema.BUCKET_FIELD_FI)
            stored_fi = self._decode_stored_fill_int(fi_name, item.get(fi_name, {}).get("N"))

            state = BucketState(
                entity_id=entity_id,
                resource=resource,
                limit_name=name,
                tokens_milli=_get(schema.BUCKET_FIELD_TK),
                last_refill_ms=rf,
                capacity_milli=_get(schema.BUCKET_FIELD_CP),
                refill_amount_milli=_get(schema.BUCKET_FIELD_RA),
                refill_period_ms=_get(schema.BUCKET_FIELD_RP),
                total_consumed_milli=total_consumed,
                shard_count=1 if is_wcu else shard_count,
                sched=sched,
                reset_sched=reset_sched,
                window_start_ms=window_start_ms,
                reset_after_seconds=reset_after_seconds,
                window_applied_ms=window_applied_ms,
                window_consumed_mark_milli=window_consumed_mark,
                grant_count=grant_count,
                topped_up_milli=topped_up,
                reset_number=reset_number,
                stored_vu_ms=stored_vu,
                stored_vu_read=True,
                # `wcu` still gates under bypass: it protects the partition.
                bypass=bypassed and not is_wcu,
                bypass_until_ms=None if is_wcu else bypass_until,
                # #467: `wcu` is never soft, whatever an item says. Present,
                # live or not; the deadline rides beside it (decision 8).
                soft=soft_until is not None,
                soft_until_ms=soft_until,
                stored_item_sched_raw=(item_sched, item_rsched, raw_sched_tz),
                stored_sched_raw=(
                    item.get(schema.bucket_attr(name, schema.BUCKET_FIELD_SCHED), {}).get("S"),
                    item.get(schema.bucket_attr(name, schema.BUCKET_FIELD_RSCHED), {}).get("S"),
                ),
                fill_instant=stored_fi,
                expressed_ms=stored_xi if stored_fi is not None else None,
                stored_fill_instant=stored_fi,
                stored_expressed_ms=stored_xi,
                stored_generation=_stamped_sgen(item),
                raise_until_ms=raise_until,
            )
            if stored_fi is not None and not state.is_dripping_state:
                # Only a dripping limit has a fill instant: a quota's balance
                # is its `tk` (absent reads as 0, which can only under-admit
                # until its next reset). The param sync removes a fill instant
                # from a limit that became a quota; one left behind is ignored
                # rather than failing every read of the item.
                state.fill_instant = state.expressed_ms = state.stored_fill_instant = None
            elif stored_fi is not None:
                # The snapshot every raw reader sees: the balance at `rf`, as a
                # `tk` would hold it. Projections read the fill instant.
                state.tokens_milli = balance_milli_at(state, rf)
            buckets.append(state)

        return buckets

    # -------------------------------------------------------------------------
    # Composite limit config serialization (ADR-114 for configs)
    # -------------------------------------------------------------------------

    def _serialize_composite_limits(
        self,
        limits: list[Limit],
        base_item: dict[str, Any],
    ) -> dict[str, Any]:
        """Add limit attributes to a DynamoDB item for composite limit storage.

        A limit is stored as ``l_{name}_{field}``, or as ``w_{name}_{field}``
        when it carries ``reset_after`` (ADR-142, #640): readers predating
        ADR-139 discover limits by ``l_`` alone, so they keep enforcing the
        level's other limits rather than failing the whole level on a quota
        they cannot reconstruct. The prefix is a pure storage mapping, decided
        here and undone in :meth:`_deserialize_composite_limits`.

        Every config level is written with a full-replace ``PutItem``, so an
        attribute this method omits (an unscheduled limit's ``l_{name}_sched``,
        or ``sched_tz`` when nothing is scheduled) disappears from the stored
        item on its own — storage is override-not-merge and no explicit REMOVE
        is needed.

        Args:
            limits: List of Limit objects to serialize
            base_item: Base DynamoDB item to add attributes to (mutated in place)

        Returns:
            The modified base_item with the limit attributes added

        Raises:
            ValueError: if two scheduled limits disagree on timezone; it is
                hoisted to one item-level attribute (#222 §4.1).
        """
        # Raises before anything is written, so a rejected item is never
        # half-serialized into base_item.
        hoisted_tz = hoisted_schedule_timezone(limits)

        for limit in limits:
            name = limit.name
            windowed = limit.reset_after_seconds is not None

            def attr(field: str, name: str = name, windowed: bool = windowed) -> str:
                return schema.limit_attr(name, field, windowed=windowed)

            base_item[attr(schema.LIMIT_FIELD_CP)] = {"N": str(limit.capacity)}
            base_item[attr(schema.LIMIT_FIELD_RA)] = {"N": str(limit.refill_amount)}
            base_item[attr(schema.LIMIT_FIELD_RP)] = {"N": str(limit.refill_period_seconds)}
            if limit.schedule:
                compact, _tz = schedule.encode(limit.schedule)
                base_item[attr(schema.LIMIT_FIELD_SCHED)] = {"S": compact}
            # Without this leg a quota round-trips to `refill_amount=0` with no
            # reset, which `Limit.__post_init__` rejects — so the write poisons
            # the config item and every later read raises (#538).
            if limit.reset_schedule:
                compact, _tz = schedule.encode_reset(limit.reset_schedule)
                base_item[attr(schema.LIMIT_FIELD_RSCHED)] = {"S": compact}
            # ADR-139: the alternative spelling of the reset half — a window
            # anchored to the entity's own first use rather than a calendar
            # instant. Written only when the limit has one, exactly like
            # `rsched`. The full-replace PutItem is what makes removal free: a
            # limit re-written without a window loses the stored one with no
            # explicit REMOVE.
            if limit.reset_after_seconds is not None:
                base_item[attr(schema.LIMIT_FIELD_RSA)] = {"N": str(limit.reset_after_seconds)}
            # #467: written only for a soft limit, so a hard one is
            # byte-identical to before and the full-replace PutItem clears it.
            if limit.soft:
                base_item[attr(schema.LIMIT_FIELD_SOFT)] = {"BOOL": True}

        if hoisted_tz is not None:
            base_item[schema.CONFIG_FIELD_SCHED_TZ] = {"S": hoisted_tz}
        return base_item

    def _deserialize_composite_limits(self, item: dict[str, Any]) -> list[Limit]:
        """Deserialize limit attributes from a DynamoDB item to Limit objects.

        Discovers limit names by scanning for ``{prefix}{name}_cp`` under both
        config prefixes (:func:`schema.config_limit_names`): ``l_``, and the
        ``w_`` a ``reset_after`` limit is stored under (#640). Items written
        under ``l_`` with an ``l_{name}_rsa`` (unreleased v0.15 builds, before
        #640) read exactly as before; the next write of the level moves the
        limit to ``w_``, since every level is a full-replace ``PutItem``.

        A stored schedule that will not decode raises ``RateLimiterUnavailable``
        (#222 §6) and takes **the whole item** with it, not just its own limit.
        Returning the other limits would drop the unreadable one from the level
        entirely, and config precedence is per *level*, not per limit — a level
        that still defines anything wins outright — so the dropped limit would
        not fall back to the resource or system value, it would go unenforced.
        That is strictly worse than the over-admission this guard exists to
        prevent. It would also amplify: ``_sync_bucket_params`` resolves limits
        and stamps them onto every bucket, so a partial read would erase the
        limit from the items enforcing it. Both other readers of these
        attributes already fail at item granularity — the aggregator skips the
        whole bucket on one bad limit (``processor.try_refill_bucket``), and the
        provisioner's ``_decode_limits`` raises out of the whole item.

        Args:
            item: DynamoDB item with l_{name}_{field} attributes

        Returns:
            List of Limit objects reconstructed from composite attributes

        Raises:
            RateLimiterUnavailable: A stored schedule on this item cannot be
                decoded, or a limit carrying one — or a stored `rsa` duration
                window (ADR-139) — cannot be reconstructed from what is
                stored; or the item stores one limit under both prefixes, or
                a ``w_`` limit with no ``rsa`` (#640).
        """
        from datetime import timedelta

        try:
            limit_names = schema.config_limit_names(item)
        except ValueError as exc:
            raise RateLimiterUnavailable(
                f"stored limit config is corrupt: {exc}",
                cause=exc,
                stack_name=self.stack_name,
            ) from exc

        # One hoisted timezone for the whole item (#222 §4.1). Absent on items
        # written before schedules existed, and on items where nothing is
        # scheduled; UTC is then the harmless default, since it is only ever
        # consulted alongside a `sched` attribute.
        sched_tz = item.get(schema.CONFIG_FIELD_SCHED_TZ, {}).get("S") or "UTC"

        limits: list[Limit] = []
        for name, windowed in limit_names.items():

            def _get(field: str) -> int:
                attr = schema.limit_attr(name, field, windowed=windowed)
                return int(item.get(attr, {}).get("N", "0"))

            sched_name = schema.limit_attr(name, schema.LIMIT_FIELD_SCHED, windowed=windowed)
            rsched_name = schema.limit_attr(name, schema.LIMIT_FIELD_RSCHED, windowed=windowed)
            rsa_name = schema.limit_attr(name, schema.LIMIT_FIELD_RSA, windowed=windowed)
            sched_attr = item.get(sched_name, {}).get("S")
            rsched_attr = item.get(rsched_name, {}).get("S")
            rsa_attr = item.get(rsa_name, {}).get("N")
            soft = bool(
                item.get(
                    schema.limit_attr(name, schema.LIMIT_FIELD_SOFT, windowed=windowed), {}
                ).get("BOOL", False)
            )
            # All three decode independently — any one can be corrupt on its
            # own, and `rsched` / `rsa` are the only reset spellings a quota
            # carries (ADR-139: never both on the same limit).
            sched = (
                self._decode_stored_schedule(sched_name, sched_attr, sched_tz) if sched_attr else ()
            )
            reset_sched = (
                self._decode_stored_schedule(rsched_name, rsched_attr, sched_tz, reset=True)
                if rsched_attr
                else ()
            )
            # Unlike `sched`/`rsched`, `rsa` has no grammar of its own — it is
            # a bare `N`, so a DynamoDB attribute legally carries a
            # non-integral value like `"1.5"` and `int()` itself can raise.
            # The parse therefore has to sit *inside* the guarded region below
            # alongside the value-range failures `Limit.__post_init__` raises
            # (zero, negative, or over MAX_PERIOD_SECONDS) — pulling it out
            # would let a non-integral `rsa` escape as a bare `ValueError`
            # from get_limits()/resolve_limits() (#621).
            try:
                reset_after = timedelta(seconds=int(rsa_attr)) if rsa_attr is not None else None
                limits.append(
                    Limit(
                        name=name,
                        capacity=_get(schema.LIMIT_FIELD_CP),
                        refill_amount=_get(schema.LIMIT_FIELD_RA),
                        refill_period_seconds=_get(schema.LIMIT_FIELD_RP),
                        schedule=sched,
                        reset_schedule=reset_sched,
                        reset_after=reset_after,
                        soft=soft,
                    )
                )
            except ValueError as exc:
                # A schedule (or a duration window) can also defeat
                # reconstruction *after* it parses: a stored `rsched` beside a
                # positive stored rate, or a stored `rsa` <= 0, is rejected by
                # `Limit.__post_init__` (ADR-137: never both; ADR-139: a
                # duration must be a positive whole number of seconds). And a
                # duration window can fail to parse at all — a non-integral
                # `rsa` (e.g. `"1.5"`) raises out of `int()` itself, inside
                # this same guarded region, before `Limit.__post_init__` is
                # ever reached. Same class as a schedule decode failure — the
                # stored value leaves the limit undeterminable — so all of it
                # converts the same way, and for the same reason: "no
                # schedule" would silently run at the base limit. Culprit
                # membership for `rsa` is decided by `rsa_attr is not None`
                # (the attribute was present on the item), not by whether
                # `reset_after` parsed — that name may be unbound here if the
                # `int()` conversion above is what raised. Scoped to limits
                # that actually carry one of the three; an unscheduled limit
                # that will not reconstruct (a stored zero rate with no
                # reset, #538's shape) still surfaces as the ValueError it
                # has always been, since none of the three is involved in
                # deciding it.
                culprits = []
                if sched:
                    culprits.append(sched_name)
                if reset_sched:
                    culprits.append(rsched_name)
                if rsa_attr is not None:
                    culprits.append(f"{rsa_name}={rsa_attr!r}")
                if not culprits:
                    raise
                raise RateLimiterUnavailable(
                    f"stored limit {name!r} carries {', '.join(culprits)} but cannot be "
                    f"reconstructed: {exc}",
                    cause=exc,
                    stack_name=self.stack_name,
                ) from exc

        return limits

    # -------------------------------------------------------------------------
    # Config resolution (ADR-122)
    # -------------------------------------------------------------------------

    async def resolve_limits(
        self,
        entity_id: str,
        resource: str,
        disabled_out: dict[tuple[str, str], bool | str | None] | None = None,
        cascade_out: dict[tuple[str, str], bool | str | None] | None = None,
    ) -> tuple[list[Limit] | None, OnUnavailableAction | None, ConfigSource | None]:
        """Resolve effective limits using the four-level config hierarchy.

        Uses ConfigCache with batched fetch optimization. Falls back to
        sequential individual GetItem calls if batch resolution fails.

        Args:
            entity_id: Entity to resolve limits for
            resource: Resource being accessed
            disabled_out: Optional dict to receive the tri-state `disabled`
                value of each config level this call actually read from
                DynamoDB. The disable walk's levels are a subset of these, so
                a caller needing both can reuse this read rather than issuing
                an identical second BatchGetItem — see
                `resolve_disabled_from_fetched`. Levels served from the config
                cache are deliberately absent from the dict: they are not
                fresh, and the gate must never be answered from cache.
            cascade_out: The same, for the tri-state cascade policy (ADR-146);
                see `resolve_cascade_from_fetched`.

        Returns:
            Tuple of (limits, on_unavailable, config_source)
        """
        # Try batched resolution (1 BatchGetItem instead of up to 4 GetItem calls)
        if self.capabilities.supports_batch_operations:
            try:
                fetch_fn = self.batch_get_configs
                if disabled_out is not None or cascade_out is not None:
                    fetch_fn = functools.partial(
                        self.batch_get_configs, disabled_out=disabled_out, cascade_out=cascade_out
                    )
                return await self._config_cache.resolve_limits(
                    entity_id,
                    resource,
                    fetch_fn,
                )
            except Exception:
                logger.debug("Batched config resolution failed, falling back to sequential")

        # Sequential fallback (or non-batch backend)
        return await self._resolve_limits_sequential(entity_id, resource)

    async def _resolve_limits_sequential(
        self,
        entity_id: str,
        resource: str,
    ) -> tuple[list[Limit] | None, OnUnavailableAction | None, ConfigSource | None]:
        """Sequential fallback for resolve_limits().

        Queries each config level individually with caching.
        """
        # Entity-level config for specific resource
        entity_limits = await self._config_cache.get_entity_limits(
            entity_id,
            resource,
            self.get_limits,
        )
        if entity_limits:
            return entity_limits, None, "entity"

        # Entity-level _default_ config
        if resource != schema.DEFAULT_RESOURCE:
            entity_default_limits = await self._config_cache.get_entity_limits(
                entity_id,
                schema.DEFAULT_RESOURCE,
                self.get_limits,
            )
            if entity_default_limits:
                return entity_default_limits, None, "entity_default"

        # Resource-level defaults
        resource_limits = await self._config_cache.get_resource_defaults(
            resource,
            self.get_resource_defaults,
        )
        if resource_limits:
            return resource_limits, None, "resource"

        # System-level defaults (includes on_unavailable)
        system_limits, on_unavailable = await self._config_cache.get_system_defaults(
            self.get_system_defaults,
        )
        if system_limits:
            return system_limits, on_unavailable, "system"

        # Nothing found
        return None, on_unavailable, None

    async def resolve_on_unavailable(self) -> OnUnavailableAction:
        """Resolve on_unavailable from system config, with caching fallback.

        Returns the on_unavailable action from system config. Caches the
        value after first successful load so it's available as fallback
        when DynamoDB is unreachable. Defaults to "block" if no system
        config exists and no cached value is available.
        """
        try:
            _, on_unavailable = await self._config_cache.get_system_defaults(
                self.get_system_defaults,
            )
            if on_unavailable is not None:
                self._on_unavailable_cache = on_unavailable
                return on_unavailable
            # System config exists but on_unavailable not set — use cache or default
            if self._on_unavailable_cache is not None:
                return self._on_unavailable_cache
            return "block"
        except Exception:
            # DynamoDB unreachable — use cached value or default
            if self._on_unavailable_cache is not None:
                logger.warning(
                    "DynamoDB unavailable, using cached on_unavailable=%s",
                    self._on_unavailable_cache,
                )
                return self._on_unavailable_cache
            logger.warning("DynamoDB unavailable, defaulting on_unavailable=block")
            return "block"

    def resolve_disabled_from_fetched(
        self,
        entity_id: str,
        resource: str,
        fetched: dict[tuple[str, str], bool | str | None],
    ) -> tuple[bool, str | None] | None:
        """Answer the disable walk from a config fetch, or decline (ADR-125).

        `resolve_limits(disabled_out=...)` records the tri-state `disabled` of
        every level it actually read. The disable walk's levels are a subset of
        those, so when all of them were read in that same call, the walk can be
        evaluated here for free instead of issuing an identical second
        BatchGetItem.

        Returns None — meaning "the caller must call `resolve_disabled`" — if
        even one level is missing from `fetched`. A missing level is one the
        config cache served, and a cached value must never answer this gate:
        a first `acquire()` for an entity with no bucket yet would then be
        admitted on a stale `false`, and would go on to create an unstamped
        bucket that the already-finished fan-out will never stamp. That is
        permanent admission to a disabled resource, which is why
        `resolve_disabled` is uncached in the first place.

        Note the distinction this relies on: a level present in `fetched` with
        value None was genuinely read and has no explicit value (so the walk
        moves on); a level absent from `fetched` was not read at all.
        """
        walked = self._walk_fetched(entity_id, resource, fetched)
        if walked is None:
            return None
        value, level = walked
        # `"bypass"` is truthy and is the opposite of disabled (#311).
        return value is True, level

    def resolve_bypass_from_fetched(
        self,
        entity_id: str,
        resource: str,
        fetched: dict[tuple[str, str], bool | str | None],
    ) -> bool | None:
        """Whether the walk resolves to bypass, from a config fetch, or decline (#311).

        The `resolve_disabled_from_fetched` contract: None when any level of the
        walk was served from the config cache, which must never answer it.
        """
        walked = self._walk_fetched(entity_id, resource, fetched)
        if walked is None:
            return None
        return walked[0] == schema.DISABLED_BYPASS

    def resolve_cascade_from_fetched(
        self,
        entity_id: str,
        resource: str,
        fetched: dict[tuple[str, str], bool | str | None],
    ) -> tuple[bool | None, str | None] | None:
        """Answer the cascade-policy walk from a config fetch, or decline (ADR-146).

        The `resolve_disabled_from_fetched` contract, for `resolve_limits(
        cascade_out=...)`: None means "the caller must call `resolve_access`",
        because a level the config cache served must not answer it — a bucket
        created from a stale cached policy and then only ever hit on the fast
        path would keep it.

        Returns:
            `(policy, deciding_level)`; `policy` is None when no level sets it,
            meaning the entity's own META `cascade` applies.
        """
        walked = self._walk_fetched(entity_id, resource, fetched)
        if walked is None:
            return None
        policy, level = walked
        return (policy if isinstance(policy, bool) else None), level

    def limits_read_fresh(
        self,
        entity_id: str,
        resource: str,
        source: str | None,
        fetched: dict[tuple[str, str], bool | str | None],
    ) -> bool:
        """Did one config fetch read every level that decided these limits? (#467)

        ``fetched`` is the ``disabled_out`` of the same ``resolve_limits`` call:
        it holds exactly the config keys that call read from DynamoDB rather
        than from the config cache. The limits were read fresh when the level
        they came from (``source``) and every level of higher precedence were
        all read — a cached higher level could hide a newer definition. A
        limit's soft-ness rides with the limit (ADR-151), so a fresh read is
        the authority the slow path re-stamps ``b_{name}_soft`` from.
        """
        ns = self._namespace_id
        levels = [
            *self._walk_levels(entity_id, resource),
            ("system", (schema.pk_system(ns), schema.sk_config())),
        ]
        for level, key in levels:
            if key not in fetched:
                return False
            if level == source:
                return True
        return False

    async def resolve_soft_limits(self, entity_id: str, resource: str) -> dict[str, bool]:
        """Each resolved limit's soft-ness, read uncached (#467, ADR-151 §6.2).

        A bucket the slow path creates or seeds is stamped soft from here when
        the config cache served this pass's limits: a stale *soft* stamp is
        unbounded over-admission (soft -> hard on a bucket that then only ever
        takes the fast path), where a stale capacity is merely late. One
        ``BatchGetItem`` of the four config levels (2 RCU), paid only on a
        create or seed whose limits came from the cache.

        Returns:
            Limit name -> soft, for the limits the four-level resolution picks
            (the first level defining any). Empty when no level defines one.
        """
        _level, softness = await self._resolve_soft_levels(entity_id, resource)
        return softness

    def _walk_levels(self, entity_id: str, resource: str) -> list[tuple[str, tuple[str, str]]]:
        """The ADR-125 walk: entity(resource) -> entity(_default_) -> resource."""
        ns = self._namespace_id
        levels: list[tuple[str, tuple[str, str]]] = [
            ("entity", (schema.pk_entity(ns, entity_id), schema.sk_config(resource))),
        ]
        if resource != schema.DEFAULT_RESOURCE:
            levels.append(
                (
                    "entity_default",
                    (schema.pk_entity(ns, entity_id), schema.sk_config(schema.DEFAULT_RESOURCE)),
                )
            )
        levels.append(("resource", (schema.pk_resource(ns, resource), schema.sk_config())))
        return levels

    def _walk_fetched(
        self,
        entity_id: str,
        resource: str,
        fetched: dict[tuple[str, str], bool | str | None],
    ) -> tuple[bool | str | None, str | None] | None:
        """First explicit value along the walk, or None when a level was not read."""
        levels = self._walk_levels(entity_id, resource)
        if any(key not in fetched for _level, key in levels):
            return None
        return self._first_explicit(levels, fetched)

    @staticmethod
    def _first_explicit(
        levels: list[tuple[str, tuple[str, str]]],
        fetched: dict[tuple[str, str], bool | str | None],
    ) -> tuple[bool | str | None, str | None]:
        """The first level with an explicit value, or `(None, None)` when none sets one."""
        for level, key in levels:
            value = fetched[key]
            if value is not None:
                return value, level
        return None, None

    async def resolve_disabled(
        self,
        entity_id: str,
        resource: str,
    ) -> tuple[bool, str | None]:
        """Resolve the effective disabled state for an entity+resource (ADR-125).

        Walks entity(resource) -> entity(_default_) -> resource and returns the
        first level that sets `disabled` explicitly. This walk is independent of
        the limits walk in resolve_limits(): a level that sets `disabled` but
        defines no limits still decides the outcome, which is what lets an
        entity-level `disabled: false` re-admit one entity to a disabled resource.

        Deliberately uncached — see ADR-125. Called only on the slow path and by
        the eager fan-out, never on the speculative fast path.

        Args:
            entity_id: Entity to resolve for
            resource: Resource being accessed

        Returns:
            (effective_disabled, deciding_level) where deciding_level is
            "entity", "entity_default", "resource", or None if nothing set it.
        """
        access = await self.resolve_access(entity_id, resource)
        return access.disabled, access.disabled_level

    async def resolve_access(
        self,
        entity_id: str,
        resource: str,
        *,
        consistent_read: bool = False,
        include_limits: bool = False,
        include_system: bool = False,
    ) -> ConfigAccess:
        """Resolve `disabled` and the cascade policy from one uncached read.

        Both walks cover the same three config items (ADR-125, ADR-146), so a
        slow path that needs both — the parent of a cascade, or any level the
        config cache served — pays for one BatchGetItem, as it did for
        `disabled` alone. Never cached, for the reasons `resolve_disabled` gives.
        ``consistent_read`` is for a caller resolving a level it just wrote:
        the cascade fan-out (pre-release review: an eventually consistent read
        returned the old policy and the fan-out stamped every bucket with it).
        ``include_limits`` also returns each resolved limit's soft-ness in
        ``limit_soft`` (#467), resolved from the walk's own items: the slow
        path stamps a created or seeded bucket from it when the config cache
        served that pass's limits. ``include_system`` adds the system config
        item to the same batch (+0.5 RCU), for limits the cache resolved from
        the system level; without it a walk that defines no limit reads as
        all-hard, the safe direction.
        """
        disabled_fetched: dict[tuple[str, str], bool | str | None] = {}
        cascade_fetched: dict[tuple[str, str], bool | str | None] = {}
        levels = self._walk_levels(entity_id, resource)
        system_key = (schema.pk_system(self._namespace_id), schema.sk_config())
        read_keys = [key for _, key in levels] + (
            [system_key] if include_limits and include_system else []
        )

        # A withheld item is indistinguishable in the walk from a level that
        # sets no value, so a partial BatchGetItem would let an entity marked
        # `disabled: true` fall through and be ADMITTED. _batch_get_all retries
        # the remainder and refuses to answer rather than guess: returning
        # (False, None) here cannot be told apart by the caller from "nothing
        # is disabled".
        items = await self._batch_get_all(
            [{"PK": {"S": pk}, "SK": {"S": sk}} for pk, sk in read_keys],
            context=f"disabled state for {entity_id!r}/{resource!r}",
            entity_id=entity_id,
            resource=resource,
            consistent_read=consistent_read,
        )
        for _level, key in levels:
            disabled_fetched[key] = None
            cascade_fetched[key] = None
        by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for item in items:
            key = (item.get("PK", {}).get("S", ""), item.get("SK", {}).get("S", ""))
            by_key[key] = item
            if key == system_key:
                continue
            disabled_fetched[key] = schema.decode_disabled(item)
            cascade_fetched[key] = schema.decode_cascade(item)

        # Every level was just read, so neither walk can decline.
        disabled, disabled_level = self._first_explicit(levels, disabled_fetched)
        cascade_value, cascade_level = self._first_explicit(levels, cascade_fetched)
        cascade = cascade_value if isinstance(cascade_value, bool) else None
        limit_soft: dict[str, bool] | None = None
        if include_limits:
            limit_soft = {}
            for key in read_keys:
                found = by_key.get(key)
                limits = self._deserialize_composite_limits(found) if found else []
                if limits:
                    limit_soft = {limit.name: limit.soft for limit in limits}
                    break
        return ConfigAccess(
            # `"bypass"` is truthy and is the opposite of disabled (#311).
            disabled=disabled is True,
            disabled_level=disabled_level,
            cascade=cascade,
            cascade_level=cascade_level,
            limit_soft=limit_soft,
            bypass=disabled == schema.DISABLED_BYPASS,
        )

    async def _access_stamp(
        self, entity_id: str, resource: str, *, consistent_read: bool = False
    ) -> bool | str:
        """The bucket stamp the walk resolves to: True, False or ``"bypass"`` (#311)."""
        access = await self.resolve_access(entity_id, resource, consistent_read=consistent_read)
        return schema.DISABLED_BYPASS if access.bypass else access.disabled

    async def _stamp_bucket_disabled(
        self, pk: str, disabled: bool | str, bypass_until_ms: int | None = None
    ) -> None:
        """Stamp one bucket item with its resolved access mode (ADR-125, #311).

        ``disabled`` (ADR-125) and ``bypass`` (ADR-151) are each present only
        while the bucket is effectively in that mode, which keeps both fast-path
        guards cheap ``attribute_exists`` checks. One write sets the one and
        removes the other, so a bucket going from bypass to disabled gets both
        changes at once. A ``bypass`` stamp carries a deadline (ADR-151
        decision 8): past it the fast path sends the request to the slow path,
        which renews or removes it, so a bucket this fan-out misses keeps a
        stale stamp for at most T.

        Args:
            pk: Full bucket partition key (already namespace- and shard-qualified)
            disabled: True to stamp the bucket disabled, ``"bypass"`` to stamp
                it bypassed, False to clear both stamps.
            bypass_until_ms: The bypass stamp's deadline, at most T after the
                resolution that decided it; None takes it from now.
        """
        client = await self._get_client()
        kwargs: dict[str, Any] = {
            "TableName": self.table_name,
            "Key": {"PK": {"S": pk}, "SK": {"S": schema.sk_state()}},
            "ExpressionAttributeNames": {
                "#disabled": schema.BUCKET_FIELD_DISABLED,
                "#byp": schema.BUCKET_FIELD_BYPASS,
            },
            # Never resurrect a bucket that TTL or a delete removed.
            "ConditionExpression": "attribute_exists(PK)",
        }
        if disabled == schema.DISABLED_BYPASS:
            if bypass_until_ms is None:
                bypass_until_ms = self._stamp_deadline(self._now_ms())
            kwargs["UpdateExpression"] = "SET #byp = :until REMOVE #disabled"
            kwargs["ExpressionAttributeValues"] = {":until": {"N": str(bypass_until_ms)}}
        elif disabled:
            kwargs["UpdateExpression"] = "SET #disabled = :true REMOVE #byp"
            kwargs["ExpressionAttributeValues"] = {":true": {"BOOL": True}}
        else:
            kwargs["UpdateExpression"] = "REMOVE #disabled, #byp"

        try:
            await self._update_stamp(client, **kwargs)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            # Bucket vanished between discovery and stamp — nothing to disable.

    async def _discover_resource_bucket_pks(self, resource: str) -> list[tuple[str, str]]:
        """Find every bucket PK for a resource, across entities and shards.

        Uses GSI2 (GSI2PK={ns}/RESOURCE#{name}, GSI2SK begins_with BUCKET#),
        the same access pattern used for resource capacity aggregation.

        Returns:
            List of (bucket_pk, entity_id) tuples.
        """
        client = await self._get_client()
        results: list[tuple[str, str]] = []
        start_key: dict[str, Any] | None = None

        while True:
            params: dict[str, Any] = {
                "TableName": self.table_name,
                "IndexName": schema.GSI2_NAME,
                "KeyConditionExpression": "GSI2PK = :pk AND begins_with(GSI2SK, :sk)",
                "ExpressionAttributeValues": {
                    ":pk": {"S": schema.gsi2_pk_resource(self._namespace_id, resource)},
                    ":sk": {"S": "BUCKET#"},
                },
            }
            if start_key:
                params["ExclusiveStartKey"] = start_key
            response = await client.query(**params)
            for item in response.get("Items", []):
                pk = item.get("PK", {}).get("S", "")
                if not pk:
                    continue
                _ns, entity_id, _res, _shard = schema.parse_bucket_pk(pk)
                results.append((pk, entity_id))
            start_key = response.get("LastEvaluatedKey")
            if not start_key:
                break

        return results

    async def _discover_entity_bucket_pks(self, entity_id: str, resource: str | None) -> list[str]:
        """Find every bucket PK for an entity, optionally scoped to one resource.

        Uses GSI3 (GSI3PK={ns}/ENTITY#{id}, GSI3SK begins_with BUCKET#{resource}#),
        the KEYS_ONLY discovery index added for GHSA-76rv.

        Returns:
            List of bucket PKs.
        """
        client = await self._get_client()
        pks: list[str] = []
        start_key: dict[str, Any] | None = None
        sk_prefix = f"BUCKET#{resource}#" if resource else "BUCKET#"

        while True:
            params: dict[str, Any] = {
                "TableName": self.table_name,
                "IndexName": schema.GSI3_NAME,
                "KeyConditionExpression": "GSI3PK = :pk AND begins_with(GSI3SK, :sk)",
                "ExpressionAttributeValues": {
                    ":pk": {"S": schema.gsi3_pk_entity(self._namespace_id, entity_id)},
                    ":sk": {"S": sk_prefix},
                },
            }
            if start_key:
                params["ExclusiveStartKey"] = start_key
            response = await client.query(**params)
            for item in response.get("Items", []):
                pk = item.get("PK", {}).get("S", "")
                if pk:
                    pks.append(pk)
            start_key = response.get("LastEvaluatedKey")
            if not start_key:
                break

        return pks

    async def _bucket_items(
        self, entity_id: str, pks: Sequence[str], *, consistent_read: bool = False
    ) -> list[dict[str, Any]]:
        """The bucket items at ``pks`` that exist, one ``BatchGetItem`` per 100 keys."""
        keys = [{"PK": {"S": pk}, "SK": {"S": schema.sk_state()}} for pk in pks]
        items: list[dict[str, Any]] = []
        for start in range(0, len(keys), 100):
            items.extend(
                await self._batch_get_all(
                    keys[start : start + 100],
                    consistent_read=consistent_read,
                    context=f"quota shards for entity {entity_id!r}",
                    entity_id=entity_id,
                )
            )
        return items

    async def plan_quota_shard(
        self,
        entity_id: str,
        resource: str,
        limits: Sequence[Limit],
        shard_id: int,
        shard_count: int,
        now_ms: int,
    ) -> tuple[int, dict[str, QuotaGrant], list[QuotaDonorDebit]]:
        """Plan the grant of every quota in ``limits`` for shard ``shard_id`` (ADR-145).

        Decides per quota, with the pure ``models.plan_quota_grant``: a
        **move** off the current-period sibling covering this slot, or a fresh
        grant when none covers it. The count is the largest of ``shard_count``
        and every sibling's stored count, and each quota's share is its
        schedule-effective capacity at ``now_ms`` over that count. Writes
        nothing but the count raise below: the returned debits ride in the
        acquire's own transaction (I5), built by
        :meth:`build_quota_donor_debits`.

        **A move is planned from any view; a fresh grant only from a settled
        one.** The siblings are first read as the index lists them, eventually
        consistent (one GSI3 KEYS_ONLY query + one ``BatchGetItem``). A move
        planned from that view is safe whatever it missed: the donor's debit
        is pinned on the grant, balance, period and generation read, and it
        only moves tokens. A fresh grant creates allowance, and a view that
        missed a live donor (a shard the index has not listed yet, an image a
        replica has not got, or one from before a reset) would grant a share
        twice (#878). So before any fresh grant, and whenever the images and
        the generation this process knows do not all agree, the bucket is
        read again **strongly consistent, by key**: every shard the index
        listed and every slot below the count, shard 0 included (1 RCU per
        slot, absent ones too), and the plan is made from that read alone.

        **Shard 0 owns the count and the generation** (ADR-157). Its settled
        answer goes into the cache by :meth:`_settle_bucket_generation`. A
        sibling N>0 of another generation than the one then known is left out
        of the plan: it neither covers a slot nor donates (#858). A plan whose
        count is above the one shard 0 stores is not made:
        ``QuotaPlanLostError``, and the caller plans again from the cache,
        which now holds shard 0's answer (#877: a process holding the count
        from before a collapse). Before a fresh grant, a sibling N>0 still
        below the count has it raised (design §8 R5), with a legacy (no
        ``gc``) quota's grant size frozen at the count read. Shard 0 is never
        raised here.

        **The generation known when this returns is the one the plan was made
        on.** When it moved while the settled read or the count raise was in
        flight (another task learned a collapse, or a bucket re-created),
        that read describes a bucket this process no longer believes in, so
        the plan is made again, up to ``_QUOTA_PLAN_ATTEMPTS`` times, then
        ``QuotaPlanLostError(contended=True)`` (#880).

        Returns:
            ``(count, {quota_name: QuotaGrant}, debits)``. Grants and debits
            are empty when ``limits`` holds no quota or ``shard_count <= 1``
            (no sibling to read); a quota absent from the grants takes its full
            share.

        Raises:
            QuotaPlanLostError: The plan cannot be made on the bucket as it
                stands; nothing was debited.
        """
        quotas = [limit for limit in limits if limit.is_quota]
        if not quotas or shard_count <= 1:
            return shard_count, {}, []
        for _attempt in range(_QUOTA_PLAN_ATTEMPTS):
            plan = await self._plan_quota_shard_once(
                entity_id, resource, quotas, shard_id, shard_count, now_ms
            )
            if plan is not None:
                return plan
        raise QuotaPlanLostError(contended=True)

    async def _plan_quota_shard_once(
        self,
        entity_id: str,
        resource: str,
        quotas: Sequence[Limit],
        shard_id: int,
        shard_count: int,
        now_ms: int,
    ) -> tuple[int, dict[str, QuotaGrant], list[QuotaDonorDebit]] | None:
        """One attempt of :meth:`plan_quota_shard`; None when it must be made again."""
        key = (self._namespace_id, entity_id, resource)
        head_pk = schema.pk_bucket(self._namespace_id, entity_id, resource, 0)
        pks = await self._discover_entity_bucket_pks(entity_id, resource)
        items = await self._bucket_items(entity_id, pks)
        known = self._bucket_generations.get(key)
        generations = {_stamped_sgen(item) for item in items}
        if known is not None:
            generations.add(known)
        head = next((item for item in items if item["PK"]["S"] == head_pk), None)
        # Images and cache that do not all agree settle nothing: an image of
        # another generation may be an orphan's, a live shard's served late,
        # or this process's own stale belief. Nor do siblings that agree with
        # each other while nothing from shard 0, cached or read, names the
        # generation: an orphan alone in the listing funded a shard of the
        # bucket that replaced its own.
        if len(generations) == 1 and (known is not None or head is not None):
            if head is not None:
                # Learned from like every image of shard 0: the count only
                # grows, so a replica serving an older image narrows nothing.
                self._learn_shard_count(
                    entity_id, resource, self._stored_shard_count(head), sgen=_stamped_sgen(head)
                )
            plan = self._plan_quota_grants(
                items, quotas, shard_id, shard_count, self._bucket_generations.get(key), now_ms
            )
            if not plan.fresh and (head is None or plan.count <= self._stored_shard_count(head)):
                return plan.count, plan.grants, plan.debits
        held = self._cached_bucket(entity_id, resource)
        items = await self._settled_quota_shards(entity_id, resource, pks, shard_count)
        if self._cached_bucket(entity_id, resource) != held:
            # Another task learned a generation or a count while the read was
            # in flight (#880): the answer may describe the bucket before a
            # collapse, a re-creation or a raise. Planned from, with the newer
            # generation recorded as the plan's, it granted a share beside a
            # live donor; and with only the count moved the answer below
            # would be discarded, leaving a process that knew no generation
            # to plan across every generation it read (an orphan donated).
            return None
        head = next((item for item in items if item["PK"]["S"] == head_pk), None)
        if head is not None:
            self._settle_bucket_generation(
                entity_id, resource, held, (self._stored_shard_count(head), _stamped_sgen(head))
            )
        # No shard 0 (swept): the generation known stands.
        generation = self._bucket_generations.get(key)
        plan = self._plan_quota_grants(items, quotas, shard_id, shard_count, generation, now_ms)
        if head is not None and plan.count > self._stored_shard_count(head):
            # The caller's count, or a sibling's, is above the one shard 0
            # stores (#877): a count from before a collapse. Raising shard 0
            # to it undid the collapse and granted a share nobody was owed.
            raise QuotaPlanLostError()
        if plan.fresh:
            # Shard 0 holds the count already, or does not exist.
            lagging = sorted(
                sid for sid, count in plan.counts.items() if sid and count < plan.count
            )
            planned = {limit.name for limit in quotas}
            sizes = {sid: list(plan.sizes.get(sid, [])) for sid in lagging}
            for sid in lagging:
                # Every legacy quota the sibling carries is frozen, not only
                # the planned ones: an unfrozen one would read as granted at
                # the raised count, and a later plan would mint a slot it
                # still holds tokens for (design §9).
                sizes[sid].extend(self._legacy_quota_sizes(sid, plan.stored[sid], planned, now_ms))
            if lagging:
                await self._freeze_and_raise_shard_counts(
                    entity_id,
                    resource,
                    [(sid, sizes[sid], _stamped_sgen(plan.stored[sid])) for sid in lagging],
                    plan.count,
                )
                if self._bucket_generations.get(key) != generation:
                    # Another generation was learned while the raise was being
                    # written: the plan is made again, on that one.
                    return None
        return plan.count, plan.grants, plan.debits

    async def _settled_quota_shards(
        self, entity_id: str, resource: str, pks: Sequence[str], shard_count: int
    ) -> list[dict[str, Any]]:
        """Every shard a quota plan could draw on, strongly consistent, by key.

        The shards the index listed, and every slot below the larger of the
        caller's count and the one shard 0 stores (the highest stored count
        when shard 0 does not exist): the index is eventually consistent, so
        a live donor may not be listed yet (#878). 1 RCU per 4 KB of each
        item, and 1 RCU per slot that does not exist.
        """
        head_pk = schema.pk_bucket(self._namespace_id, entity_id, resource, 0)
        wanted = {
            *pks,
            *[
                schema.pk_bucket(self._namespace_id, entity_id, resource, slot)
                for slot in range(shard_count)
            ],
        }
        asked: set[str] = set()
        items: list[dict[str, Any]] = []
        while wanted - asked:
            batch = sorted(wanted - asked)
            asked.update(batch)
            items.extend(await self._bucket_items(entity_id, batch, consistent_read=True))
            head = next((item for item in items if item["PK"]["S"] == head_pk), None)
            # Shard 0 owns the count (ADR-157): an orphan storing a higher one
            # must not widen the read.
            top = (
                self._stored_shard_count(head)
                if head is not None
                else max((self._stored_shard_count(item) for item in items), default=1)
            )
            wanted.update(
                schema.pk_bucket(self._namespace_id, entity_id, resource, slot)
                for slot in range(top)
            )
        return items

    def _plan_quota_grants(
        self,
        items: Sequence[dict[str, Any]],
        quotas: Sequence[Limit],
        shard_id: int,
        shard_count: int,
        generation: int | None,
        now_ms: int,
    ) -> "_QuotaShardPlan":
        """The grants ``items`` give shard ``shard_id`` (ADR-145); pure, nothing is read.

        ``generation`` is the bucket generation known, or None when none is:
        a sibling N>0 carrying another is left out (ADR-157, #858). Shard 0
        says which generation the bucket is in, so it is never left out.
        """
        stored: dict[int, dict[str, Any]] = {}
        for item in items:
            sibling_id = schema.parse_bucket_pk(item["PK"]["S"])[3]
            if sibling_id == shard_id:
                continue
            if sibling_id == 0 or generation is None or _stamped_sgen(item) == generation:
                stored[sibling_id] = item
        counts = {sid: self._stored_shard_count(item) for sid, item in stored.items()}
        count = max([shard_count, *counts.values()])
        grants: dict[str, QuotaGrant] = {}
        debits: list[QuotaDonorDebit] = []
        # The grant size each sibling is read at, per quota it carries — the
        # stored `gc`, or a legacy item's inferred one (R7) — which is what a
        # raise freezes onto it.
        sizes: dict[int, list[tuple[str, int]]] = {}
        for limit in quotas:
            capacity_milli = schedule.effective_params(
                limit.capacity * 1000,
                0,
                limit.refill_period_seconds * 1000,
                limit.schedule,
                now_ms,
            )[0]
            siblings = [
                sibling
                for sibling in (
                    self._quota_sibling(sid, item, limit, now_ms, capacity_milli)
                    for sid, item in stored.items()
                )
                if sibling is not None
            ]
            for sibling in siblings:
                sizes.setdefault(sibling.shard_id, []).append((limit.name, sibling.grant_count))
            grant = plan_quota_grant(siblings, shard_id, count, capacity_milli // count)
            grants[limit.name] = grant
            if (
                grant.donor_shard is not None
                and grant.donor_grant_count is not None
                and grant.tokens_milli > 0
            ):
                debits.append(
                    self._donor_debit(
                        grant.donor_shard,
                        grant.donor_grant_count,
                        grant.tokens_milli,
                        limit,
                        stored[grant.donor_shard],
                        now_ms,
                    )
                )
        return _QuotaShardPlan(count, grants, debits, stored, counts, sizes)

    async def _freeze_and_raise_shard_counts(
        self,
        entity_id: str,
        resource: str,
        lagging: Sequence[tuple[int, Sequence[tuple[str, int]], int]],
        new_count: int,
    ) -> int:
        """Raise lagging siblings to ``new_count``, freezing their legacy grant size (R5).

        A quota on an item with no ``gc`` reads as granted at the item's
        ``shard_count`` (design §9). Raising that count alone would shrink the
        legacy grant's coverage to the new count, and a later plan would mint a
        slot the sibling still holds tokens for; it would also fail a planned
        donor debit's ``attribute_not_exists(gc) AND shard_count = :gc``
        branch. So the same write stamps ``gc = if_not_exists(gc, :g)`` for
        every planned quota the sibling carries, ``:g`` being the grant size
        the planner read it at — the count read, or smaller where a legacy
        balance showed a grant sized at a lower count (R7). The generic
        :meth:`_propagate_shard_count` is left alone.

        Each write is pinned on the bucket generation its sibling was read at
        (ADR-157, #863): the item a collapse or a re-creation put at the key
        since is another bucket's, and is neither raised nor frozen.

        Args:
            lagging: ``(shard_id, [(quota_name, grant_count), ...],
                generation)`` each, the generation the one the item was read at.
            new_count: The count to raise them to.

        Returns:
            The number of siblings actually updated.
        """
        client = await self._get_client()

        async def raise_one(
            shard_id: int, quota_grants: Sequence[tuple[str, int]], generation: int
        ) -> int:
            try:
                # Retried on a transaction conflict (#729); one that outlasts
                # the retries propagates, and the acquire answers it with the
                # contended 429.
                await self._update_item_retrying_conflict(
                    client,
                    stamp=True,
                    **self._build_quota_count_freeze(
                        entity_id, resource, shard_id, new_count, quota_grants, generation
                    ),
                )
                return 1
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                    # Already at or above the new count, or another generation's.
                    return 0
                raise

        # List comprehension over a single-name target, not a generator and not
        # a tuple target: the sync transformer only defers the call into a
        # lambda for `[expr for x in it]` (see _propagate_shard_count).
        results = await asyncio.gather(*[raise_one(*entry) for entry in lagging])
        return sum(results)

    def _build_quota_count_freeze(
        self,
        entity_id: str,
        resource: str,
        shard_id: int,
        new_count: int,
        quota_grants: Sequence[tuple[str, int]],
        generation: int,
    ) -> dict[str, Any]:
        """``SET shard_count = :new, gc = if_not_exists(gc, :g)`` per quota (#634 tokens).

        Under ``shard_count < :new`` and the item still carrying
        ``generation``, the bucket generation its caller read (ADR-157, #863).
        """
        names: dict[str, str] = {"#qsc": "shard_count"}
        sets = ["#qsc = :qnew"]
        values: dict[str, Any] = {":qnew": {"N": str(new_count)}}
        pin = schema.generation_pin(generation, names, values)
        for i, (name, grant_count) in enumerate(quota_grants):
            names[f"#qf{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_GC)
            values[f":qo{i}"] = {"N": str(grant_count)}
            sets.append(f"#qf{i} = if_not_exists(#qf{i}, :qo{i})")
        return {
            "TableName": self.table_name,
            "Key": {
                "PK": {"S": schema.pk_bucket(self._namespace_id, entity_id, resource, shard_id)},
                "SK": {"S": schema.sk_state()},
            },
            "UpdateExpression": "SET " + ", ".join(sets),
            "ConditionExpression": f"#qsc < :qnew AND {pin}",
            "ExpressionAttributeNames": names,
            "ExpressionAttributeValues": values,
        }

    async def repair_created_quota_shard(
        self,
        entity_id: str,
        resource: str,
        shard_id: int,
        created_count: int,
        quota_names: Sequence[str],
    ) -> bool:
        """Raise a quota shard this client just created, if a doubling overtook it (ADR-145).

        A create ``Put`` is guarded only by ``attribute_not_exists(PK)``, not by
        the count it planned at. Another client can double shard 0 between this
        client's plan and its ``Put``; that doubling's propagation finds no item
        at this shard and writes nothing, so the ``Put`` lands at the old count.
        The shard would then reset at the old count every period and cover the
        slots a shard created at the new count also covers — a recurring
        over-admission of one new share per period.

        So after the ``Put`` lands: one **strongly consistent** projected
        ``GetItem`` of shard 0's ``shard_count`` and generation (1 RCU), and,
        only when the count is higher, the grant-size freeze
        (:meth:`_build_quota_count_freeze`):
        ``SET shard_count = :new, gc = if_not_exists(gc, :old)`` under
        ``shard_count < :new`` and the created item carrying shard 0's
        generation (ADR-157, #863: an item of another one is not shard 0's
        bucket's, and its count is not shard 0's to raise). The current grant
        keeps the size it was planned at; the next reset grants at the new
        count. Shard 0 is never written.

        Returns:
            True when the created item was raised.
        """
        if shard_id == 0 or not quota_names:
            return False
        stamp = await self._read_shard_0_stamp(entity_id, resource)
        if stamp is None:
            return False
        current, generation = stamp
        if current <= created_count:
            return False
        client = await self._get_client()
        try:
            await self._update_stamp(
                client,
                **self._build_quota_count_freeze(
                    entity_id,
                    resource,
                    shard_id,
                    current,
                    [(name, created_count) for name in quota_names],
                    generation,
                ),
            )
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False  # Already raised by another writer, or another generation's
            raise
        return True

    @classmethod
    def _legacy_quota_sizes(
        cls, shard_id: int, item: dict[str, Any], skip: set[str], now_ms: int
    ) -> list[tuple[str, int]]:
        """``(name, grant_count)`` for every legacy quota ``item`` carries outside ``skip``.

        :func:`shard_raise.legacy_quota_sizes`, shared with the dripping-bucket
        raise (ADR-156), which freezes the same grant sizes.
        """
        return shard_raise.legacy_quota_sizes(item, skip, now_ms)

    @staticmethod
    def _stored_shard_count(item: dict[str, Any]) -> int:
        """An item's stored ``shard_count``; absent or corrupt (< 1) reads as 1."""
        return max(1, int(item.get("shard_count", {}).get("N", "1")))

    @classmethod
    def _quota_sibling(
        cls,
        shard_id: int,
        item: dict[str, Any],
        limit: Limit,
        now_ms: int,
        capacity_milli: int,
    ) -> QuotaSibling | None:
        """One sibling as the ADR-145 planner sees it; ``None`` if it lacks the quota.

        A sibling with no ``gc`` (a v0.14 item, or one written before the
        quota's first reset under ADR-145) reads as ``gc = its shard_count``
        (design §9) — unless its balance says otherwise (R7): a legacy item
        holding more than one share at that count was granted at a lower one,
        so its count is halved until the share covers what it holds. Broader
        coverage only ever turns a mint into a move, never the reverse. A
        corrupt ``gc < 1``, which would otherwise be a modulus of zero in the
        coverage test, reads as the stored count.
        """
        tk = item.get(schema.bucket_attr(limit.name, schema.BUCKET_FIELD_TK), {}).get("N")
        if tk is None:
            return None
        gc = item.get(schema.bucket_attr(limit.name, schema.BUCKET_FIELD_GC), {}).get("N")
        if gc is None:
            grant_count = cls._stored_shard_count(item)
            while grant_count > 1 and int(tk) > capacity_milli // grant_count:
                grant_count //= 2
        else:
            grant_count = int(gc)
            if grant_count < 1:
                grant_count = cls._stored_shard_count(item)
        ws = item.get(schema.bucket_attr(limit.name, schema.BUCKET_FIELD_WS), {}).get("N")
        wa = item.get(schema.bucket_attr(limit.name, schema.BUCKET_FIELD_WA), {}).get("N")
        rf = int(item.get("rf", {}).get("N", "0"))
        return QuotaSibling(
            shard_id=shard_id,
            tokens_milli=int(tk),
            grant_count=grant_count,
            current=quota_grant_is_current(
                limit,
                rf,
                int(ws) if ws is not None else None,
                int(wa) if wa is not None else None,
                now_ms,
            ),
        )

    @classmethod
    def _donor_debit(
        cls,
        donor_shard: int,
        donor_grant_count: int,
        tokens_milli: int,
        limit: Limit,
        donor: dict[str, Any],
        now_ms: int,
    ) -> QuotaDonorDebit:
        """The debit for a planned move, with the donor's current-period guard."""
        if limit.reset_after is not None:
            wa = donor.get(schema.bucket_attr(limit.name, schema.BUCKET_FIELD_WA), {}).get("N")
            guard_rf_ms = None
            guard_wa_ms = int(wa) if wa is not None else None
        else:
            guard_rf_ms = schedule.prev_reset_edge(limit.reset_schedule, now_ms)
            guard_wa_ms = None
        # A legacy donor (no `gc`) is matched on the count it actually stores,
        # which differs from `donor_grant_count` when that was inferred (R7).
        stored_gc = donor.get(schema.bucket_attr(limit.name, schema.BUCKET_FIELD_GC))
        return QuotaDonorDebit(
            shard_id=donor_shard,
            limit_name=limit.name,
            tokens_milli=tokens_milli,
            grant_count=donor_grant_count,
            guard_rf_ms=guard_rf_ms,
            guard_wa_ms=guard_wa_ms,
            legacy_shard_count=(cls._stored_shard_count(donor) if stored_gc is None else None),
            generation=_stamped_sgen(donor),
        )

    def build_quota_donor_debits(
        self, entity_id: str, resource: str, debits: Sequence[QuotaDonorDebit]
    ) -> list[dict[str, Any]]:
        """The donor side of each ADR-145 move, one ``Update`` per donor shard.

        ``ADD tk -x`` under: the donor still exists; still holds ``x``; its
        grant count is the one read (or absent and equal to its shard count —
        a v0.14 item, design §9); and its grant is still the current period
        (calendar ``rf >= edge``; session ``wa`` unchanged). Several quotas
        moving off one donor share one ``Update``: a transaction may touch an
        item once. Tokens are positional (#634). The write is pinned on the
        bucket generation the donor was read at (ADR-157, #858), so a move
        never debits the item that replaced its donor.
        """
        by_shard: dict[int, list[QuotaDonorDebit]] = {}
        for debit in debits:
            by_shard.setdefault(debit.shard_id, []).append(debit)
        items: list[dict[str, Any]] = []
        for shard, group in sorted(by_shard.items()):
            names: dict[str, str] = {"#qsc": "shard_count"}
            values: dict[str, dict[str, str]] = {}
            adds: list[str] = []
            conds: list[str] = ["attribute_exists(PK)"]
            for i, debit in enumerate(group):
                names[f"#qt{i}"] = schema.bucket_attr(debit.limit_name, schema.BUCKET_FIELD_TK)
                names[f"#qg{i}"] = schema.bucket_attr(debit.limit_name, schema.BUCKET_FIELD_GC)
                values[f":qx{i}"] = {"N": str(debit.tokens_milli)}
                values[f":qn{i}"] = {"N": str(-debit.tokens_milli)}
                values[f":qg{i}"] = {"N": str(debit.grant_count)}
                adds.append(f"#qt{i} :qn{i}")
                conds.append(f"#qt{i} >= :qx{i}")
                legacy = f":qg{i}"
                if debit.legacy_shard_count is not None:
                    legacy = f":ql{i}"
                    values[legacy] = {"N": str(debit.legacy_shard_count)}
                conds.append(
                    f"(#qg{i} = :qg{i} OR (attribute_not_exists(#qg{i}) AND #qsc = {legacy}))"
                )
                if debit.guard_rf_ms is not None:
                    names["#qrf"] = "rf"
                    values[f":qe{i}"] = {"N": str(debit.guard_rf_ms)}
                    conds.append(f"#qrf >= :qe{i}")
                if debit.guard_wa_ms is not None:
                    names[f"#qw{i}"] = schema.bucket_attr(debit.limit_name, schema.BUCKET_FIELD_WA)
                    values[f":qw{i}"] = {"N": str(debit.guard_wa_ms)}
                    conds.append(f"#qw{i} = :qw{i}")
            if group[0].generation is not None:
                conds.append(schema.generation_pin(group[0].generation, names, values))
            items.append(
                {
                    "Update": {
                        "TableName": self.table_name,
                        "Key": {
                            "PK": {
                                "S": schema.pk_bucket(
                                    self._namespace_id, entity_id, resource, shard
                                )
                            },
                            "SK": {"S": schema.sk_state()},
                        },
                        "UpdateExpression": "ADD " + ", ".join(adds),
                        "ConditionExpression": " AND ".join(conds),
                        "ExpressionAttributeNames": names,
                        "ExpressionAttributeValues": values,
                    }
                }
            )
        return items

    async def get_shard_window_starts(
        self,
        entity_id: str,
        resource: str,
        limit_names: list[str],
        shard_id: int = 0,
    ) -> dict[str, int]:
        """Read one shard's duration-window starts, to seed a shard being created (ADR-140).

        Shard 0 by default, because :meth:`bump_shard_count` already treats it
        as the source of truth for ``shard_count``. A created shard inherits
        ``ws`` verbatim and stamps it as applied (``wa = ws``, #640), so
        ``ws > wa`` is **false** on the new item and it does not immediately
        re-roll itself: it joins the
        window in progress rather than opening one. Whether the window read
        here is still *live* is the caller's decision, against the ``rsa`` of
        the config it resolved — this returns the stored start and nothing
        more.

        A **separate** read rather than an extra key in the create path's
        ``BatchGetItem``: that call returns a dict keyed by ``(entity_id,
        resource, limit_name)`` with no shard component, so shard 0 and shard N
        would collide on every key. **Strongly consistent**, so 1 RCU:
        DynamoDB charges a ``GetItem`` on the **full** item size, not on the
        projection, and bucket items stay inside the ~1 KB budget (#222 §4.2),
        well under the 4 KB a single strongly consistent RCU covers. The
        projection only trims the response. **Once per shard ever** (≤ 31 per
        (entity, resource), plus TTL recreations) on a path already priced at
        2.5 RCU + 2 WCU.

        Consistency is load-bearing, not a nicety. A shard is usually created
        right after a ``wcu`` doubling, which is usually right after shard 0
        was written — including the write that rolled its window. An eventually
        consistent read can return the *pre-roll* ``ws``, which looks ended, so
        the caller opens a fresh window at full share instead of taking the
        ADR-145 move from the window shard 0 just opened: measured at 15
        admitted against a quota of 10. The extra 0.5 RCU per shard creation
        is the whole price of closing that.

        A limit absent from the result has no window on that shard — either it
        carries none, or the shard has been swept. The caller then opens a fresh
        window, which is the degraded case ADR-139 records under Consequences
        and which idle-restarting makes correct rather than merely tolerable.

        Args:
            entity_id: Entity owning the bucket. On a **cascade** create this is
                the entity whose shard is being created — the parent for a
                parent shard, never the child. Parent and child windows are
                independent (ADR-139).
            resource: Resource name.
            limit_names: The limits to look for; only these attributes are
                projected, so the read stays a fraction of the item.
            shard_id: The shard to read. Defaults to 0.

        Returns:
            ``{limit_name: window_start_ms}`` for the limits whose ``ws`` is on
            the item.

        Raises:
            RateLimiterUnavailable: A stored ``ws`` is not an integer, the same
                treatment every other reader gives a corrupt window.
        """
        if not limit_names:
            return {}
        client = await self._get_client()
        # Aliases, not bare names: `bucket_attr` interpolates a limit name and
        # `NAME_PATTERN` allows `.`, a document-path separator.
        names = {
            f"#w{i}": schema.bucket_attr(name, schema.BUCKET_FIELD_WS)
            for i, name in enumerate(limit_names)
        }
        response = await client.get_item(
            TableName=self.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(self._namespace_id, entity_id, resource, shard_id)},
                "SK": {"S": schema.sk_state()},
            },
            ProjectionExpression=", ".join(names),
            ExpressionAttributeNames=names,
            # See the docstring: a stale pre-roll ws over-grants the new shard.
            ConsistentRead=True,
        )
        item = response.get("Item") or {}
        out: dict[str, int] = {}
        for i, name in enumerate(limit_names):
            attr = names[f"#w{i}"]
            ws = self._decode_stored_window_int(attr, item.get(attr, {}).get("N"))
            if ws is not None:
                out[name] = ws
        return out

    async def _fanout_resource(self, resource: str, disabled: bool | str) -> int:
        """Stamp every bucket for a resource, honoring per-entity overrides.

        An entity whose own config resolves to a different value than the
        resource-level one is skipped — that is what makes an entity-level
        `disabled: false` a carve-out from a disabled resource (ADR-125).

        Runs the discovery query twice: the second pass catches buckets created
        by an acquire that was already in flight during the first pass.

        Returns:
            Number of bucket items stamped.
        """
        stamped: set[str] = set()
        # Per entity: the resolved value, and the deadline a bypass stamp from
        # that resolution carries (ADR-151 decision 8), taken before the read.
        effective_by_entity: dict[str, tuple[bool | str, int]] = {}

        for _pass in range(2):
            for pk, entity_id in await self._discover_resource_bucket_pks(resource):
                if pk in stamped:
                    continue
                if entity_id not in effective_by_entity:
                    deadline = self._stamp_deadline(self._now_ms())
                    effective_by_entity[entity_id] = (
                        await self._access_stamp(entity_id, resource),
                        deadline,
                    )
                effective, deadline = effective_by_entity[entity_id]
                if effective != disabled:
                    # This entity overrides the resource-level value; leave it alone.
                    continue
                try:
                    await self._stamp_bucket_disabled(pk, disabled, deadline)
                except Exception as e:
                    # The config write already landed, so the change is half
                    # applied and nothing self-heals it (ADR-125). Report how
                    # far this got so the operator knows to re-run.
                    raise FanoutIncomplete(len(stamped), e, resource=resource) from e
                stamped.add(pk)

        return len(stamped)

    async def _fanout_entity(
        self, entity_id: str, resource: str | None, disabled: bool | str
    ) -> int:
        """Stamp every bucket for an entity (optionally scoped to one resource).

        When unscoped (`resource is None`), this is applying the entity's
        `_default_` directive across every resource the entity has a bucket
        for. A resource-specific override for this same entity (its own
        `set_limits(..., resource=<res>, disabled=...)`, or the resource's
        own `disabled` config) can outrank that `_default_` in
        `resolve_disabled`'s walk, exactly as an entity's own override
        outranks a resource-level fan-out in `_fanout_resource`. Each
        discovered bucket's own resource is therefore **re-resolved** and
        stamped with its OWN resolved value, and the `disabled` argument is
        ignored. Skipping the buckets whose resolution disagrees with the
        directive would be wrong for a *clear*: once the entity's
        `_default_` value is gone, a resource whose own config says the
        opposite becomes the deciding level, and its buckets must be
        restamped to that new value rather than left holding a stale one
        (ADR-125). When scoped to one resource, the caller's directive is
        unambiguous for every discovered bucket, so all buckets are stamped
        with `disabled` directly.

        Returns:
            Number of bucket items written.
        """
        stamped: set[str] = set()
        # Per resource: the resolved value and its stamp deadline (ADR-151
        # decision 8), taken before the read. A scoped call's directive was
        # resolved by its caller just before the fan-out began.
        effective_by_resource: dict[str, tuple[bool | str, int]] = {}
        directive_deadline = self._stamp_deadline(self._now_ms())

        for _pass in range(2):
            for pk in await self._discover_entity_bucket_pks(entity_id, resource):
                if pk in stamped:
                    continue
                target, deadline = disabled, directive_deadline
                if resource is None:
                    _ns, _eid, bucket_resource, _shard = schema.parse_bucket_pk(pk)
                    if bucket_resource not in effective_by_resource:
                        resolved_deadline = self._stamp_deadline(self._now_ms())
                        effective_by_resource[bucket_resource] = (
                            await self._access_stamp(entity_id, bucket_resource),
                            resolved_deadline,
                        )
                    target, deadline = effective_by_resource[bucket_resource]
                try:
                    await self._stamp_bucket_disabled(pk, target, deadline)
                except Exception as e:
                    # Half-applied: config written, only some buckets stamped.
                    # Nothing reconciles this on its own (ADR-125), so surface
                    # the count rather than leaving the operator guessing.
                    raise FanoutIncomplete(
                        len(stamped), e, resource=resource, entity_id=entity_id
                    ) from e
                stamped.add(pk)
        return len(stamped)

    async def _stamp_bucket_cascade(
        self,
        pk: str,
        cascade: bool,
        parent_id: str | None,
        pgen: int | None = None,
        pinc: str | None = None,
    ) -> bool:
        """Write one bucket's effective cascade policy and owner `parent_id` (ADR-146).

        The same pair the slow path's owner stamp writes (#684), so whichever
        writer runs last leaves a stamp the fast path can trust. With ``pgen``
        (the owner's parent generation, ADR-150) the stamp carries it and is
        conditioned on not lowering it: a stamp that loses means a newer move
        already stamped this bucket, and is skipped like a vanished bucket, so
        two concurrent moves converge on the later one on every bucket. With
        ``pinc`` (the owner's incarnation) a stamp of another incarnation never
        blocks it: a predecessor's generation is not comparable.

        Returns:
            Whether the bucket was stamped (False: gone, or a newer stamp).
        """
        client = await self._get_client()
        names = {"#c": "cascade", "#p": "parent_id"}  # `cascade` is a reserved word
        values: dict[str, Any] = {":c": {"BOOL": cascade}}
        sets = ["#c = :c"]
        condition = "attribute_exists(PK)"
        if parent_id is not None:
            sets.append("#p = :p")
            values[":p"] = {"S": parent_id}
        if pgen is not None:
            sets.append("#pg = :pg")
            names["#pg"] = schema.BUCKET_FIELD_PGEN
            values[":pg"] = {"N": str(pgen)}
            if pinc is not None:
                sets.append("#pi = :pi")
                names["#pi"] = schema.BUCKET_FIELD_PINC
                values[":pi"] = {"S": pinc}
                condition += " AND " + _owner_pin("#pi", "#pg", ":pi", ":pg")
            else:
                condition += " AND (attribute_not_exists(#pg) OR #pg <= :pg)"
        update = "SET " + ", ".join(sets) + ("" if parent_id is not None else " REMOVE #p")
        try:
            await self._update_stamp(
                client,
                TableName=self.table_name,
                Key={"PK": {"S": pk}, "SK": {"S": schema.sk_state()}},
                UpdateExpression=update,
                # Never resurrect a bucket that TTL or a delete removed.
                ConditionExpression=condition,
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
            )
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            # Bucket vanished between discovery and stamp, or a newer move
            # already stamped it — nothing to restamp either way.
            return False
        return True

    async def restamp_owner_if_current(
        self, entity_id: str, resource: str, shard_id: int, incarnation: str
    ) -> bool:
        """Claim a bucket stamped by another incarnation, if this one is current (ADR-150).

        The slow path's owner pin refuses another incarnation's stamp, because
        its META read is eventually consistent and may be a deleted
        predecessor's. When that pin is lost to another incarnation, one
        strongly consistent read of META (1 RCU) settles which is current: if
        it is ``incarnation``, the bucket is a predecessor's leftover and is
        restamped through the fan-out's write, which lets the current
        incarnation overwrite any other; if not, the caller read a stale
        record and the bucket is left alone.

        Returns:
            Whether the bucket was restamped.
        """
        owner = await self.get_entity(entity_id, consistent_read=True)
        if owner is None or owner.incarnation != incarnation:
            return False
        access = await self.resolve_access(entity_id, resource, consistent_read=True)
        cascade = effective_cascade(access.cascade, owner)
        return await self._stamp_bucket_cascade(
            schema.pk_bucket(self._namespace_id, entity_id, resource, shard_id),
            cascade,
            owner.parent_id,
            owner.parent_generation,
            owner.incarnation,
        )

    async def _read_config_level(self, pk: str, sk: str) -> dict[str, Any] | None:
        """One config level's item as stored now, read strongly consistently (#872).

        Taken before a resource- or system-level config write, it is what the
        write's bucket fan-outs are predicted from (:meth:`_owed_fanouts`): a
        read cannot be changed by the SDK sending the write twice, which the
        write's own ``ALL_OLD`` image can. Strongly consistent (1 RCU), since a
        stale replica would predict from a level an earlier call has already
        replaced. None when the level has no item.
        """
        client = await self._get_client()
        response = await client.get_item(
            TableName=self.table_name,
            Key={"PK": {"S": pk}, "SK": {"S": sk}},
            ConsistentRead=True,
        )
        return response.get("Item") or None

    def _owed_fanouts(
        self,
        before: dict[str, Any] | None,
        image: dict[str, Any] | None,
        limits: list[Limit],
    ) -> tuple[set[str], bool, set[str]]:
        """The limit fan-outs a config replace or delete owes its buckets (#872).

        ``before`` is the level as read before the write
        (:meth:`_read_config_level`), ``image`` the write's ``ALL_OLD``, and
        ``limits`` what the level holds afterwards (empty for a delete).
        Returns the names whose soft-ness changed (:meth:`_soft_changed`),
        whether anything else about a limit changed, and the names the write
        dropped (:meth:`_limits_changed`).

        The prediction from ``before`` stands whatever the image shows. The
        SDK re-sends a config write whose reply was lost, and the caller sees
        only the second reply: a re-sent ``PutItem`` returns the item the
        first send wrote ("nothing changed"), a re-sent ``DeleteItem`` returns
        nothing ("the level did not exist"). Decided from the image alone,
        such a call wrote the config and touched no bucket in use. The image
        only adds: a level another writer changed between the read and the
        write. Fanning out for a change that turns out not to be one is safe,
        since every fan-out writes each bucket from its live config.
        """
        soft = self._soft_changed(before, limits) | self._soft_changed(image, limits)
        predicted, predicted_dropped = self._limits_changed(before, limits)
        shown, shown_dropped = self._limits_changed(image, limits)
        return soft, predicted or shown, predicted_dropped | shown_dropped

    def _soft_changed(self, old_item: dict[str, Any] | None, limits: list[Limit]) -> set[str]:
        """Limit names whose soft-ness a config replace or delete changed (#467).

        ``old_item`` is the level as it was: the read taken before the write,
        or the write's ``ALL_OLD`` image (None when the level did not exist;
        ``_owed_fanouts`` asks about both, #872). A limit absent on either side
        counts as hard there, so
        dropping a soft limit, or adding one, is a change; a hard limit coming
        or going is not. An old image that will not deserialize is treated as
        having changed every limit it names, so the fan-out errs toward
        restamping.
        """
        new = {limit.name for limit in limits if limit.soft}
        if not old_item:
            return new
        try:
            old = {
                limit.name for limit in self._deserialize_composite_limits(old_item) if limit.soft
            }
        except Exception:
            old = set(schema.config_limit_names(old_item))
        return old ^ new

    def _limits_changed(
        self, old_item: dict[str, Any] | None, limits: list[Limit]
    ) -> tuple[bool, set[str]]:
        """Whether a config replace or delete changed any limit but its soft-ness (#823).

        ``old_item`` is the level as it was: the read taken before the write,
        or the write's ``ALL_OLD`` image (None when the level did not exist;
        ``_owed_fanouts`` asks about both, #872). Returns whether a limit was
        added, removed or changed in anything other than soft-ness
        (``_soft_changed`` covers that), and the names the write dropped. An
        old image that will not deserialize counts as changed, dropping every
        limit it names, so the fan-out errs toward writing.
        """
        new = {limit.name: replace(limit, soft=False) for limit in limits}
        if not old_item:
            return bool(new), set()
        try:
            old = {
                limit.name: replace(limit, soft=False)
                for limit in self._deserialize_composite_limits(old_item)
            }
        except Exception:
            return True, set(schema.config_limit_names(old_item)) - set(new)
        return old != new, set(old) - set(new)

    async def _resolve_soft_levels(
        self, entity_id: str, resource: str, *, consistent_read: bool = False
    ) -> tuple[str | None, dict[str, bool]]:
        """The level that decides this bucket's limits, and each one's soft-ness.

        One uncached ``BatchGetItem`` of the four config levels (#467). Returns
        ``(None, {})`` when no level defines a limit.
        """
        level, limits = await self._resolve_level_limits(
            entity_id, resource, consistent_read=consistent_read
        )
        return level, {limit.name: limit.soft for limit in limits}

    async def _resolve_level_limits(
        self, entity_id: str, resource: str, *, consistent_read: bool = False
    ) -> tuple[str | None, list[Limit]]:
        """The level that decides this bucket's limits, and those limits.

        One uncached ``BatchGetItem`` of the four config levels. Returns
        ``(None, [])`` when no level defines a limit.
        """
        ns = self._namespace_id
        levels = [
            *self._walk_levels(entity_id, resource),
            ("system", (schema.pk_system(ns), schema.sk_config())),
        ]
        items = await self._batch_get_all(
            [{"PK": {"S": pk}, "SK": {"S": sk}} for _, (pk, sk) in levels],
            consistent_read=consistent_read,
            context=f"soft limits for {entity_id!r}/{resource!r}",
            entity_id=entity_id,
            resource=resource,
        )
        by_key = {(item["PK"]["S"], item["SK"]["S"]): item for item in items}
        for level, key in levels:
            item = by_key.get(key)
            if item is None:
                continue
            limits = self._deserialize_composite_limits(item)
            if limits:
                return level, limits
        return None, []

    async def _discover_namespace_bucket_pks(self) -> list[str]:
        """Every bucket PK in this namespace (GSI4, ``GSI4SK begins_with BUCKET#``)."""
        client = await self._get_client()
        pks: list[str] = []
        start_key: dict[str, Any] | None = None
        while True:
            params: dict[str, Any] = {
                "TableName": self.table_name,
                "IndexName": schema.GSI4_NAME,
                "KeyConditionExpression": "GSI4PK = :pk AND begins_with(GSI4SK, :sk)",
                "ExpressionAttributeValues": {
                    ":pk": {"S": self._namespace_id},
                    ":sk": {"S": schema.BUCKET_PREFIX},
                },
            }
            if start_key:
                params["ExclusiveStartKey"] = start_key
            response = await client.query(**params)
            for item in response.get("Items", []):
                pk = item.get("PK", {}).get("S", "")
                if pk:
                    pks.append(pk)
            start_key = response.get("LastEvaluatedKey")
            if not start_key:
                break
        return pks

    async def _fanout_params(
        self, *, resource: str | None, stale_limit_names: set[str] | None = None
    ) -> int:
        """Bring active buckets to a resource- or system-level change (ADR-153, #823).

        Such a change used to reach a bucket only when its TTL expired, which
        an active bucket never does: every acquire re-stamps the TTL, so
        lowering a resource-level limit left every busy entity on the old one
        for good. Discovers every bucket the changed level can decide — GSI2
        for one resource, the namespace's GSI4 partition when ``resource`` is
        None (a system-level change) — and writes each from the limits
        resolved, read strongly consistent, for **its own** entity and
        resource, exactly as the entity-level param sync writes (#468, #487):
        ``cp`` / ``ra`` / ``rp``, schedules, soft stamps and TTL, each fill
        instant re-expressed from the parameters read to the ones written in a
        pinned write (ADR-155). Each bucket is read first (strongly consistent,
        1 RCU) and written once. Only the limits the item carries are written:
        one it does not carry yet is seeded by its next slow pass (#633), and
        writing its parameters beside a stray ``tk`` an older client left
        would make it read as spent. A bucket whose limits come from an entity
        level is left alone, its own sync owns it; so, under a system change,
        is one a resource level decides. Two discovery passes, as every
        fan-out (ADR-125).

        Args:
            resource: The resource whose defaults changed, or None for the
                system defaults.
            stale_limit_names: Limits the change dropped: removed from a bucket
                whose resolution no longer names them.

        Raises:
            FanoutIncomplete: A write failed part-way; carries how many landed.
                Every write is idempotent, so re-running reconciles the rest.

        Returns:
            Number of bucket items written.
        """
        await self.invalidate_config_cache()
        synced: set[str] = set()
        written = 0
        targets: dict[tuple[str, str], tuple[list[Limit], int] | None] = {}
        for _pass in range(2):
            if resource is not None:
                pks = [pk for pk, _eid in await self._discover_resource_bucket_pks(resource)]
            else:
                pks = await self._discover_namespace_bucket_pks()
            for pk in pks:
                if pk in synced:
                    continue
                _ns, eid, bucket_resource, _shard = schema.parse_bucket_pk(pk)
                key = (eid, bucket_resource)
                if key not in targets:
                    targets[key] = await self._default_limits(
                        eid, bucket_resource, changed_resource=resource
                    )
                target = targets[key]
                if target is not None:
                    limits, soft_until = target
                    try:
                        if await self._sync_default_bucket(
                            pk, limits, soft_until, stale_limit_names
                        ):
                            written += 1
                    except Exception as e:
                        raise FanoutIncomplete(
                            written, e, resource=resource, action="syncing"
                        ) from e
                synced.add(pk)
        return written

    async def _default_limits(
        self, entity_id: str, bucket_resource: str, *, changed_resource: str | None
    ) -> tuple[list[Limit], int] | None:
        """The limits a default-level change gives one bucket, and its soft deadline.

        None when an entity level decides the bucket's limits (its own sync
        owns it), when a resource level does under a system change, or when no
        level defines a limit any more (there is no correct value to write).
        """
        # Taken before the resolution the soft stamps come from (decision 8).
        soft_until = self._stamp_deadline(self._now_ms())
        level, resolved = await self._resolve_level_limits(
            entity_id, bucket_resource, consistent_read=True
        )
        if level in ("entity", "entity_default") or (
            changed_resource is None and level == "resource"
        ):
            return None
        if not resolved:
            return None
        return resolved, soft_until

    async def _sync_default_bucket(
        self, pk: str, limits: list[Limit], soft_until: int, stale: set[str] | None
    ) -> bool:
        """Read one bucket and write it the limits it carries (#823).

        Returns:
            True if the item was written; False if it had vanished or carries
            none of the limits and none of the dropped ones.
        """
        client = await self._get_client()
        response = await client.get_item(
            TableName=self.table_name,
            Key={"PK": {"S": pk}, "SK": {"S": schema.sk_state()}},
            ConsistentRead=True,
        )
        item = cast(dict[str, Any] | None, response.get("Item"))
        if item is None:
            return False

        def carries(name: str) -> bool:
            return schema.bucket_attr(name, schema.BUCKET_FIELD_CP) in item and (
                schema.bucket_attr(name, schema.BUCKET_FIELD_FI) in item
                or schema.bucket_attr(name, schema.BUCKET_FIELD_TK) in item
            )

        carried = [limit for limit in limits if carries(limit.name)]
        configured = {limit.name for limit in limits}
        dropped = {
            name
            for name in (stale or ())
            if name not in configured and schema.bucket_attr(name, schema.BUCKET_FIELD_CP) in item
        }
        if not carried and not dropped:
            return False
        update = self._build_bucket_param_update(
            carried, self._bucket_ttl_refill_multiplier, dropped or None, soft_until
        )
        return await self._sync_one_bucket_shard(pk, *update, image=item)

    async def _fanout_soft(self, *, resource: str | None, names: set[str]) -> int:
        """Restamp ``b_{name}_soft`` after a resource- or system-level change (#467).

        Discovers every bucket the changed level can decide — GSI2 for one
        resource, GSI4 for the whole namespace when ``resource`` is None (a
        system-level change) — and stamps each from the limits resolved, read
        strongly consistent, for **its own** entity and resource. A bucket whose
        limits come from either entity level is left alone: the entity's own
        param sync owns its stamps (ADR-151 §6.2). Two discovery passes, as for
        ``disabled`` (ADR-125). Each write is a ``SET``/``REMOVE`` of soft
        stamps under ``attribute_exists(PK)``: it moves no ``tk``, ``rf``,
        ``gc`` or ``shard_count``.

        Raises:
            FanoutIncomplete: A write failed part-way; carries how many landed.
                Every write is idempotent, so re-running reconciles the rest.

        Returns:
            Number of bucket items stamped.
        """
        await self.invalidate_config_cache()
        stamped: set[str] = set()
        resolved: dict[tuple[str, str], tuple[str | None, dict[str, bool]]] = {}
        # Per bucket key, the deadline its soft stamps carry: taken before the
        # resolution they come from (ADR-151 decision 8).
        deadlines: dict[tuple[str, str], int] = {}
        for _pass in range(2):
            if resource is not None:
                pks = [pk for pk, _eid in await self._discover_resource_bucket_pks(resource)]
            else:
                pks = await self._discover_namespace_bucket_pks()
            for pk in pks:
                if pk in stamped:
                    continue
                _ns, eid, bucket_resource, _shard = schema.parse_bucket_pk(pk)
                key = (eid, bucket_resource)
                if key not in resolved:
                    deadlines[key] = self._stamp_deadline(self._now_ms())
                    resolved[key] = await self._resolve_soft_levels(
                        eid, bucket_resource, consistent_read=True
                    )
                level, softness = resolved[key]
                # The changed level decides only buckets that resolve from it
                # or from below it: an entity override owns its stamps, and
                # under a system change so does a resource level.
                if level in ("entity", "entity_default") or (
                    resource is None and level == "resource"
                ):
                    continue
                targets = {name: softness.get(name, False) for name in names | set(softness)}
                try:
                    await self._stamp_bucket_soft(pk, targets, deadlines[key])
                except Exception as e:
                    raise FanoutIncomplete(len(stamped), e, resource=resource) from e
                stamped.add(pk)
        return len(stamped)

    async def _stamp_bucket_soft(
        self, pk: str, targets: dict[str, bool], soft_until_ms: int | None = None
    ) -> None:
        """SET or REMOVE ``b_{name}_soft`` on one bucket item (#467).

        Positional tokens (``#f{i}``, #634). A stamp for a limit the item does
        not carry is harmless: discovery needs the ``_tk``/``_cp`` pair. A
        stamp SET carries ``soft_until_ms`` (ADR-151 decision 8), the deadline
        from the resolution that decided it; None takes it from now.
        """
        client = await self._get_client()
        set_parts: list[str] = []
        remove_parts: list[str] = []
        names: dict[str, str] = {}
        values: dict[str, Any] = {}
        for i, (name, is_soft) in enumerate(sorted(targets.items())):
            names[f"#f{i}"] = schema.bucket_attr(name, schema.BUCKET_FIELD_SOFT)
            if is_soft:
                set_parts.append(f"#f{i} = :t")
            else:
                remove_parts.append(f"#f{i}")
        expr = []
        if set_parts:
            expr.append(f"SET {', '.join(set_parts)}")
            if soft_until_ms is None:
                soft_until_ms = self._stamp_deadline(self._now_ms())
            values[":t"] = {"N": str(soft_until_ms)}
        if remove_parts:
            expr.append(f"REMOVE {', '.join(remove_parts)}")
        params: dict[str, Any] = {
            "TableName": self.table_name,
            "Key": {"PK": {"S": pk}, "SK": {"S": schema.sk_state()}},
            "UpdateExpression": " ".join(expr),
            "ConditionExpression": "attribute_exists(PK)",
            "ExpressionAttributeNames": names,
        }
        if values:
            params["ExpressionAttributeValues"] = values
        try:
            await self._update_stamp(client, **params)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise

    async def _fanout_cascade(
        self, *, resource: str | None = None, entity_id: str | None = None
    ) -> int:
        """Restamp every bucket a cascade-policy change can reach (ADR-146).

        Scoped to one resource (a resource-level change, GSI2 discovery) or to
        one entity (GSI3 discovery; ``resource`` None or ``_default_`` means
        every resource of the entity). Every discovered bucket is stamped with
        the policy resolved for **its own** entity and resource, so a
        resource-level change never clobbers an entity override, and a clear
        restamps whatever level now decides. Two discovery passes, as for
        ``disabled`` (ADR-125): the second catches buckets an in-flight acquire
        created during the first. A bucket whose entity has no META record is
        skipped — the slow path does not stamp those either.

        Raises:
            FanoutIncomplete: A write failed part-way; carries how many landed.
                Every write is idempotent, so re-running reconciles the rest.

        Returns:
            Number of bucket items stamped — a bucket gone, or already carrying
            a newer stamp, is not counted.
        """
        stamped: set[str] = set()
        written = 0
        entities: dict[str, Entity | None] = {}
        targets: dict[tuple[str, str], tuple[bool, str | None, int, str] | None] = {}
        scope = None if resource == schema.DEFAULT_RESOURCE else resource

        for _pass in range(2):
            if entity_id is not None:
                pks = await self._discover_entity_bucket_pks(entity_id, scope)
            else:
                assert scope is not None
                pks = [pk for pk, _eid in await self._discover_resource_bucket_pks(scope)]
            for pk in pks:
                if pk in stamped:
                    continue
                _ns, eid, bucket_resource, _shard = schema.parse_bucket_pk(pk)
                key = (eid, bucket_resource)
                if key not in targets:
                    # Strongly consistent: the caller has just written the
                    # policy this resolves, and an eventually consistent read
                    # can return the old one. Every bucket would then be
                    # stamped with it, the fast path would trust the stamp,
                    # and nothing re-runs the fan-out (pre-release review).
                    if eid not in entities:
                        entities[eid] = await self.get_entity(eid, consistent_read=True)
                    owner = entities[eid]
                    access = await self.resolve_access(eid, bucket_resource, consistent_read=True)
                    targets[key] = (
                        None
                        if owner is None
                        else (
                            effective_cascade(access.cascade, owner),
                            owner.parent_id,
                            owner.parent_generation,
                            owner.incarnation,
                        )
                    )
                target = targets[key]
                if target is not None and target[1] is not None:
                    # This process already knows the new policy; teach the warm
                    # path rather than make it learn it from one mismatch.
                    self._cascade_cache[(self._namespace_id, eid, bucket_resource)] = target[0]
                if target is None:
                    continue
                try:
                    if await self._stamp_bucket_cascade(pk, *target):
                        written += 1
                except Exception as e:
                    raise FanoutIncomplete(written, e, resource=scope, entity_id=entity_id) from e
                stamped.add(pk)
        return written

    async def disable_resource(self, resource: str, principal: str | None = None) -> int:
        """Disable a resource for all entities without an explicit override (ADR-125).

        Writes config first, then eagerly stamps every existing bucket so the
        change takes effect on the speculative fast path immediately.

        Args:
            resource: Resource to disable
            principal: Caller identity for audit logging

        Returns:
            Number of bucket items stamped.
        """
        return await self._set_resource_disabled(resource, True, principal)

    async def enable_resource(self, resource: str, principal: str | None = None) -> int:
        """Explicitly enable a resource (stores `disabled: false`).

        Returns:
            Number of bucket items unstamped.
        """
        return await self._set_resource_disabled(resource, False, principal)

    async def clear_resource_disabled(self, resource: str, principal: str | None = None) -> int:
        """Remove the resource's explicit disabled value, reverting to inherit.

        Returns:
            Number of bucket items unstamped.
        """
        return await self._set_resource_disabled(resource, None, principal)

    async def bypass_resource(self, resource: str, principal: str | None = None) -> int:
        """Bypass a resource for every entity without an explicit override (#311).

        Every request is admitted and no limit's balance is debited, while
        consumption is still counted (``tc``, usage snapshots); only the
        reserved ``wcu`` limit still gates. Stored as ``disabled: "bypass"``,
        the fourth value of the ADR-125 walk, so an entity-level
        ``disabled: true`` still blocks that entity and an entity-level
        ``false`` still enforces it. Writes config, then stamps every existing
        bucket (``bypass``). ``clear_resource_disabled()`` lifts it.

        Raises:
            VersionMismatchError: the stack's Lambdas predate bypass (0.17.0).

        Returns:
            Number of bucket items stamped.
        """
        return await self._set_resource_disabled(resource, schema.DISABLED_BYPASS, principal)

    async def _set_resource_disabled(
        self, resource: str, value: bool | str | None, principal: str | None
    ) -> int:
        """Write the resource-level `disabled` config, then fan out to buckets.

        The config write is an UPSERT (no `ConditionExpression`) when setting an
        explicit value, mirroring `set_resource_defaults`'s attributes exactly
        (`resource`, `GSI4PK`, `GSI4SK`) via `if_not_exists` so a resource with no
        prior config item — the common case when running purely on system
        defaults — can still be disabled. Clearing back to "inherit" only makes
        sense against an item that already exists, so that branch keeps the
        `attribute_exists(PK)` guard and treats a missing item as a no-op rather
        than fabricating a stub with a bare REMOVE (ADR-125).
        """
        validate_resource(resource)
        schema.encode_disabled(value)  # rejects an unknown value before any I/O
        if value == schema.DISABLED_BYPASS:
            await self._require_non_enforcing_readers()

        # 1. Write config first, so any acquire starting from now resolves the
        #    new value on the slow path.
        await self._write_resource_config_flag(resource, schema.CONFIG_FIELD_DISABLED, value)

        await self.invalidate_config_cache()

        # 2. Fan out to existing buckets. For a clear, the effective value is
        #    whatever the resource now inherits, which with no system-level
        #    disable is always False.
        count = await self._fanout_resource(
            resource, disabled=value if value is not None else False
        )

        await self._log_audit_event(
            action=AuditAction.LIMITS_SET,
            entity_id=f"$RESOURCE:{resource}",
            principal=principal,
            resource=resource,
            details={"disabled": value, "buckets_stamped": count},
        )
        return count

    @clears_rejection_cache
    async def _write_resource_config_flag(
        self, resource: str, field: str, value: bool | str | None
    ) -> None:
        """Set or clear one tri-state flag on a resource config item (ADR-125, ADR-146).

        The config write is an UPSERT (no `ConditionExpression`) when setting an
        explicit value, mirroring `set_resource_defaults`'s attributes exactly
        (`resource`, `GSI4PK`, `GSI4SK`) via `if_not_exists` so a resource with no
        prior config item — the common case when running purely on system
        defaults — can still carry it. Clearing back to "inherit" only makes
        sense against an item that already exists, so that branch keeps the
        `attribute_exists(PK)` guard and treats a missing item as a no-op rather
        than fabricating a stub with a bare REMOVE.
        """
        client = await self._get_client()
        alias = f"#{field}"
        key = {
            "PK": {"S": schema.pk_resource(self._namespace_id, resource)},
            "SK": {"S": schema.sk_config()},
        }
        if value is None:
            try:
                await client.update_item(
                    TableName=self.table_name,
                    Key=key,
                    UpdateExpression=f"REMOVE {alias}",
                    ExpressionAttributeNames={alias: field},
                    ConditionExpression="attribute_exists(PK)",
                )
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise
                # No config item to clear — already effectively "inherit".
        else:
            # Upsert: create a minimal config item if none exists yet, mirroring
            # set_resource_defaults's attributes so the item is well-formed even
            # with no limits of its own (falls through to system defaults).
            await client.update_item(
                TableName=self.table_name,
                Key=key,
                UpdateExpression=(
                    f"SET {alias} = :v,"
                    " #resource = if_not_exists(#resource, :res),"
                    " GSI4PK = if_not_exists(GSI4PK, :gsi4pk),"
                    " GSI4SK = if_not_exists(GSI4SK, :gsi4sk)"
                ),
                ExpressionAttributeNames={
                    alias: field,
                    "#resource": "resource",
                },
                ExpressionAttributeValues={
                    ":v": schema.encode_disabled(value),
                    ":res": {"S": resource},
                    ":gsi4pk": {"S": self._namespace_id},
                    ":gsi4sk": {"S": schema.pk_resource(self._namespace_id, resource)},
                },
            )

            # Writing a resource config item means registering it, exactly as
            # set_resource_defaults does — #RESOURCES is what
            # list_resources_with_defaults() reads, so without this a resource
            # disabled while running on system defaults is invisible to the
            # only listing an operator has. `resources` is a String Set, so
            # re-adding an existing member is a no-op and this needs no
            # create-vs-update guard.
            await client.update_item(
                TableName=self.table_name,
                Key={
                    "PK": {"S": schema.pk_system(self._namespace_id)},
                    "SK": {"S": schema.sk_resources()},
                },
                UpdateExpression=(
                    "SET GSI4PK = if_not_exists(GSI4PK, :reg_gsi4pk),"
                    " GSI4SK = if_not_exists(GSI4SK, :reg_gsi4sk)"
                    " ADD resources :reg_resource"
                ),
                ExpressionAttributeValues={
                    ":reg_resource": {"SS": [resource]},
                    ":reg_gsi4pk": {"S": self._namespace_id},
                    ":reg_gsi4sk": {"S": schema.pk_system(self._namespace_id)},
                },
            )

    async def set_resource_cascade(
        self, resource: str, cascade: bool, principal: str | None = None
    ) -> int:
        """Set whether entities cascade to their parent on this resource (ADR-146).

        An entity-level policy for the resource, or the entity's own
        ``_default_`` policy, still outranks it. Writes config, then restamps
        every existing bucket of the resource (`_fanout_cascade`).

        Raises:
            VersionMismatchError: the stack's Lambdas predate the cascade policy.

        Returns:
            Number of bucket items stamped.
        """
        return await self._set_resource_cascade(resource, cascade, principal)

    async def clear_resource_cascade(self, resource: str, principal: str | None = None) -> int:
        """Remove the resource's cascade policy, reverting to inherit (ADR-146).

        Returns:
            Number of bucket items restamped.
        """
        return await self._set_resource_cascade(resource, None, principal)

    async def _set_resource_cascade(
        self, resource: str, value: bool | None, principal: str | None
    ) -> int:
        """Write the resource-level cascade policy, then fan out to buckets."""
        validate_resource(resource)
        await self._require_cascade_policy_readers()
        await self._write_resource_config_flag(resource, schema.CONFIG_FIELD_CASCADE, value)
        await self.invalidate_config_cache()
        count = await self._fanout_cascade(resource=resource)
        await self._log_audit_event(
            action=AuditAction.LIMITS_SET,
            entity_id=f"$RESOURCE:{resource}",
            principal=principal,
            resource=resource,
            details={"cascade": value, "buckets_stamped": count},
        )
        return count

    async def disable_entity(
        self,
        entity_id: str,
        resource: str | None = None,
        principal: str | None = None,
    ) -> int:
        """Disable an entity, for one resource or across all of them (ADR-125).

        Args:
            entity_id: Entity to disable
            resource: Resource to scope to. None targets the entity's
                `_default_` config, disabling it for every resource.
            principal: Caller identity for audit logging

        Returns:
            Number of bucket items written. When scoped to one resource,
            every written bucket is stamped `disabled=True`. When unscoped,
            `_fanout_entity` re-resolves and (re)writes each of the entity's
            buckets to its OWN resolved value (which may disagree with this
            call for a resource with its own override) — see
            `_fanout_entity` for why.
        """
        return await self._set_entity_disabled(entity_id, resource, True, principal)

    async def enable_entity(
        self,
        entity_id: str,
        resource: str | None = None,
        principal: str | None = None,
    ) -> int:
        """Explicitly enable an entity, overriding a disabled resource.

        Returns:
            Number of bucket items written. When scoped to one resource,
            every written bucket is unstamped (`disabled=False` removes the
            attribute). When unscoped, `_fanout_entity` re-resolves and
            (re)writes each of the entity's buckets to its OWN resolved
            value, which may disagree with this call — see `_fanout_entity`.
        """
        return await self._set_entity_disabled(entity_id, resource, False, principal)

    async def bypass_entity(
        self,
        entity_id: str,
        resource: str | None = None,
        principal: str | None = None,
    ) -> int:
        """Bypass an entity, for one resource or across all of them (#311).

        Every request the entity makes is admitted and no limit's balance is
        debited, while consumption is still counted; only the reserved ``wcu``
        limit still gates. An entity-level value outranks the resource's, so
        this re-admits one entity to a disabled resource as well. A bypass
        never extends to the entity's cascade parent, which resolves its own
        mode (ADR-151 §8). ``clear_entity_disabled()`` lifts it.

        Args:
            entity_id: Entity to bypass
            resource: Resource to scope to. None targets the entity's
                ``_default_`` config, bypassing it for every resource.
            principal: Caller identity for audit logging

        Raises:
            VersionMismatchError: the stack's Lambdas predate bypass (0.17.0).

        Returns:
            Number of bucket items written, as for ``disable_entity()``.
        """
        return await self._set_entity_disabled(
            entity_id, resource, schema.DISABLED_BYPASS, principal
        )

    async def clear_entity_disabled(
        self,
        entity_id: str,
        resource: str | None = None,
        principal: str | None = None,
    ) -> int:
        """Remove the entity's explicit disabled value, reverting to inherit.

        Returns:
            Number of bucket items restamped to match the inherited value.
        """
        return await self._set_entity_disabled(entity_id, resource, None, principal)

    async def _set_entity_disabled(
        self,
        entity_id: str,
        resource: str | None,
        value: bool | str | None,
        principal: str | None,
    ) -> int:
        target_resource = resource if resource is not None else schema.DEFAULT_RESOURCE
        schema.encode_disabled(value)  # rejects an unknown value before any I/O
        if value == schema.DISABLED_BYPASS:
            await self._require_non_enforcing_readers()
        await self._write_entity_config_flag(
            entity_id, target_resource, schema.CONFIG_FIELD_DISABLED, value
        )

        self._config_cache.evict_entity(entity_id, target_resource)

        # For an explicit value the effective state is that value. For a clear,
        # recompute what the entity now inherits.
        effective: bool | str
        if value is None:
            effective = await self._access_stamp(entity_id, target_resource)
        else:
            effective = value

        count = await self._fanout_entity(entity_id, resource, disabled=effective)

        await self._log_audit_event(
            action=AuditAction.LIMITS_SET,
            entity_id=entity_id,
            principal=principal,
            resource=target_resource,
            details={"disabled": value, "buckets_stamped": count},
        )
        return count

    @clears_rejection_cache
    async def _write_entity_config_flag(
        self, entity_id: str, target_resource: str, field: str, value: bool | str | None
    ) -> None:
        """Set or clear one tri-state flag on an entity config item (ADR-125, ADR-146)."""
        client = await self._get_client()
        alias = f"#{field}"
        key = {
            "PK": {"S": schema.pk_entity(self._namespace_id, entity_id)},
            "SK": {"S": schema.sk_config(target_resource)},
        }
        if value is None:
            try:
                await client.update_item(
                    TableName=self.table_name,
                    Key=key,
                    UpdateExpression=f"REMOVE {alias}",
                    ExpressionAttributeNames={alias: field},
                    ConditionExpression="attribute_exists(PK)",
                )
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise
                # No config item to clear — already effectively "inherit".
        else:
            # The entity may have no config item yet — create a minimal one so
            # the override is durable even with no entity-level limits.
            #
            # A created item has to be registered exactly the way set_limits
            # registers the equivalent one: GSI3 attributes so the sparse
            # index can see it, and +1 on #ENTITY_CONFIG_RESOURCES so the ref
            # count matches the number of live entity config items. Skipping
            # the increment leaves the count low, and a later delete_limits on
            # *any* entity drives it to zero and unregisters the resource
            # while other entities still hold configs for it.
            #
            # Updating an item that already exists must not increment again,
            # so the create is attempted under attribute_not_exists(PK) inside
            # a transaction and falls back to a plain update — the same
            # create-vs-update split set_limits uses.
            update_expression = (
                f"SET {alias} = :v,"
                " entity_id = if_not_exists(entity_id, :eid),"
                " #resource = if_not_exists(#resource, :res),"
                " GSI3PK = if_not_exists(GSI3PK, :gsi3pk),"
                " GSI3SK = if_not_exists(GSI3SK, :gsi3sk),"
                " GSI4PK = if_not_exists(GSI4PK, :ns),"
                " GSI4SK = if_not_exists(GSI4SK, :gsi4sk)"
            )
            names = {
                alias: field,
                "#resource": "resource",
            }
            values = {
                ":v": schema.encode_disabled(value),
                ":eid": {"S": entity_id},
                ":res": {"S": target_resource},
                ":gsi3pk": {"S": schema.gsi3_pk_entity_config(self._namespace_id, target_resource)},
                ":gsi3sk": {"S": schema.gsi3_sk_entity(entity_id)},
                ":ns": {"S": self._namespace_id},
                ":gsi4sk": {"S": schema.pk_entity(self._namespace_id, entity_id)},
            }
            try:
                await client.transact_write_items(
                    TransactItems=[
                        {
                            "Update": {
                                "TableName": self.table_name,
                                "Key": key,
                                "UpdateExpression": update_expression,
                                # Counted iff it carries GSI3PK (see set_limits):
                                # an uncounted older item is counted here too.
                                "ConditionExpression": "attribute_not_exists(GSI3PK)",
                                "ExpressionAttributeNames": names,
                                "ExpressionAttributeValues": values,
                            }
                        },
                        {
                            "Update": {
                                "TableName": self.table_name,
                                "Key": {
                                    "PK": {"S": schema.pk_system(self._namespace_id)},
                                    "SK": {"S": schema.sk_entity_config_resources()},
                                },
                                "UpdateExpression": (
                                    "SET GSI4PK = if_not_exists(GSI4PK, :reg_gsi4pk),"
                                    " GSI4SK = if_not_exists(GSI4SK, :reg_gsi4sk)"
                                    " ADD #reg_resource :one"
                                ),
                                "ExpressionAttributeNames": {"#reg_resource": target_resource},
                                "ExpressionAttributeValues": {
                                    ":one": {"N": "1"},
                                    ":reg_gsi4pk": {"S": self._namespace_id},
                                    ":reg_gsi4sk": {"S": schema.pk_system(self._namespace_id)},
                                },
                            }
                        },
                    ]
                )
            except ClientError as e:
                if e.response["Error"]["Code"] != "TransactionCanceledException":
                    raise
                reasons = e.response.get("CancellationReasons", [])
                if not (reasons and reasons[0].get("Code") == "ConditionalCheckFailed"):
                    raise
                # Config item already exists — update it without double-counting.
                await client.update_item(
                    TableName=self.table_name,
                    Key=key,
                    UpdateExpression=update_expression,
                    ExpressionAttributeNames=names,
                    ExpressionAttributeValues=values,
                )

    async def set_entity_cascade(
        self,
        entity_id: str,
        cascade: bool,
        resource: str | None = None,
        principal: str | None = None,
    ) -> int:
        """Set whether an entity cascades to its parent (ADR-146).

        Args:
            entity_id: Entity to configure.
            cascade: True to debit the parent on this entity's acquires.
            resource: Resource to scope to. None targets the entity's
                `_default_` config: every resource without its own policy.
            principal: Caller identity for audit logging.

        Raises:
            VersionMismatchError: the stack's Lambdas predate the cascade policy.

        Returns:
            Number of bucket items stamped, each with the policy resolved for
            its own resource.
        """
        return await self._set_entity_cascade(entity_id, resource, cascade, principal)

    async def clear_entity_cascade(
        self,
        entity_id: str,
        resource: str | None = None,
        principal: str | None = None,
    ) -> int:
        """Remove the entity's cascade policy, reverting to inherit (ADR-146).

        Returns:
            Number of bucket items restamped.
        """
        return await self._set_entity_cascade(entity_id, resource, None, principal)

    async def _set_entity_cascade(
        self,
        entity_id: str,
        resource: str | None,
        value: bool | None,
        principal: str | None,
    ) -> int:
        """Write an entity-level cascade policy, then fan out to its buckets."""
        target_resource = resource if resource is not None else schema.DEFAULT_RESOURCE
        await self._require_cascade_policy_readers()
        await self._write_entity_config_flag(
            entity_id, target_resource, schema.CONFIG_FIELD_CASCADE, value
        )
        self._config_cache.evict_entity(entity_id, target_resource)
        count = await self._fanout_cascade(entity_id=entity_id, resource=target_resource)
        await self._log_audit_event(
            action=AuditAction.LIMITS_SET,
            entity_id=entity_id,
            principal=principal,
            resource=target_resource,
            details={"cascade": value, "buckets_stamped": count},
        )
        return count

    # -------------------------------------------------------------------------
    # Reset and top-up of one (entity, resource) (ADR-149)
    # -------------------------------------------------------------------------

    @clears_rejection_cache
    async def reset_bucket(
        self,
        entity_id: str,
        resource: str,
        limits: Sequence[str] | None = None,
        principal: str | None = None,
        idempotency_key: str | None = None,
    ) -> BucketOperationResult:
        """Restore an entity's balance on one resource to its full share, now (ADR-149).

        Every shard of the (entity, resource) bucket gets one rf-locked,
        zero-consumption pass in **one transaction**: every limit on it is
        materialised as an acquire would (refill, pending reset edge, pending
        window roll), then each named limit is restored to its full share:

        - a dripping limit to its ceiling (debt is forgiven);
        - a calendar quota to its share, starting a new period;
        - a session quota's current window is marked ended, so the next
          admitted request opens a fresh one at its full share (the balance
          itself is left for that opener to restore).

        Nothing else changes: the consumption counter, ``disabled``,
        ``shard_count``, config, the parent's buckets and other resources are
        left alone, and every shard's next acquire takes one materialising
        pass. A bucket that does not exist yet is a no-op (the first acquire
        creates it at full share). Not gated by version.

        Args:
            entity_id: Entity whose balance to restore.
            resource: Resource to restore. One resource at a time.
            limits: Limit names to restore. ``None`` restores every limit
                resolved for the pair.
            principal: Caller identity for audit logging.
            idempotency_key: Names this operation (1-64 characters: letters,
                digits, ``.``, ``_``, ``:``, ``-``). A retry with the same key
                within three days is applied once and returns the first call's
                result, even when that call changed nothing (no bucket yet: it
                is recorded, result 0). **Without a key, an error from this call leaves the
                outcome unknown**: the reset may or may not have landed, and
                retrying it may apply it twice. One residual: if the
                entity is deleted and recreated *while* the call is in flight,
                its record carries the old incarnation and a retry under the
                new one is applied again, once. And a record made while the
                entity had no META record matches every incarnation, both
                ways: a call with no META reuses any record for the key (right
                after a ``delete_entity``, the deleted entity's), and a record
                written before META existed outlives a later delete and
                recreate (when ``delete_entity`` could not find it). Either
                way the call returns the old result and applies nothing: an
                under-grant, never an over-grant. Use a fresh key once the
                entity exists.

        Returns:
            The shards written and, per limit, the tokens restored.

        Raises:
            ValidationError: A name is not a limit configured for the pair, or
                no limit is configured at all.
            RateLimiterUnavailable: Another writer kept changing the bucket
                through every retry.
        """
        validate_identifier(entity_id, "entity_id")
        validate_resource(resource)
        _validate_principal(principal)
        _validate_idempotency_key(idempotency_key)
        requested = None if limits is None else dict.fromkeys(limits, 0)
        return await self._operate_on_bucket(
            bucket_ops.RESET, entity_id, resource, requested, principal, idempotency_key
        )

    @clears_rejection_cache
    async def top_up(
        self,
        entity_id: str,
        resource: str,
        amounts: dict[str, int],
        principal: str | None = None,
        idempotency_key: str | None = None,
    ) -> BucketOperationResult:
        """Add tokens to an entity's balance on one resource, now (ADR-149).

        ``amounts`` mirrors ``acquire(consume=...)``: limit name to whole
        tokens. Every shard of the bucket gets one rf-locked, zero-consumption
        pass in **one transaction**; a pending reset edge or window roll is
        applied first, in the same write, so the credit lands in the current
        period.

        - A **quota** gains exactly the amount, spread over its shards by
          the share of the allowance each one holds (``1 / gc``). Every
          token a shard gains is recorded as allowance topped up this period
          (``b_{name}_tu`` += its portion), whatever the shard held, and lasts
          until the next reset or window roll. That needs Lambdas at 0.17.0
          or later (an older aggregator clamps it away): the version is
          checked once per repository and ``client_min_version`` is raised
          to 0.17.0.
        - A **session** quota with no live window opens one now, so the
          purchase starts the session.
        - A **dripping** limit gains at most the room below its ceiling (a
          refund, not a purchase); the amount granted is returned.

        A plan upgrade is ``set_limits(...)`` with the new plan followed by
        ``top_up()`` of the difference. A bucket that does not exist yet is
        created on shard 0 holding its full share plus the quota top-up.

        Args:
            entity_id: Entity to credit.
            resource: Resource to credit.
            amounts: Whole tokens to add per limit name (each > 0).
            principal: Caller identity for audit logging.
            idempotency_key: Names this operation (1-64 characters: letters,
                digits, ``.``, ``_``, ``:``, ``-``) — a purchase id, say. A
                retry with the same key within three days is applied once and
                returns the first call's result, even when that call changed
                nothing (no bucket yet, or only dripping limits: it is
                recorded, result 0). **Without a key, an error
                from this call leaves the outcome unknown**: the tokens may or
                may not have been granted, and retrying may grant them twice. One residual: if the
                entity is deleted and recreated *while* the call is in flight,
                its record carries the old incarnation and a retry under the
                new one is applied again, once. And a record made while the
                entity had no META record matches every incarnation, both
                ways: a call with no META reuses any record for the key (right
                after a ``delete_entity``, the deleted entity's), and a record
                written before META existed outlives a later delete and
                recreate (when ``delete_entity`` could not find it). Either
                way the call returns the old result and applies nothing: an
                under-grant, never an over-grant. Use a fresh key once the
                entity exists.

        Returns:
            The shards written and, per limit, the tokens granted.

        Raises:
            ValidationError: An amount is not a positive integer, or a name is
                not a limit configured for the pair.
            VersionMismatchError: A quota top-up against Lambdas predating
                0.17.0.
            ResourceDisabled: The bucket does not exist yet and the resource is
                disabled for the entity.
            RateLimiterUnavailable: Another writer kept changing the bucket
                through every retry.
        """
        validate_identifier(entity_id, "entity_id")
        validate_resource(resource)
        _validate_principal(principal)
        _validate_idempotency_key(idempotency_key)
        if not amounts:
            raise ValidationError("amounts", "{}", "name at least one limit to top up")
        for name, amount in amounts.items():
            if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
                raise ValidationError(
                    "amounts", f"{name}={amount!r}", "each amount must be a positive integer"
                )
            if amount > schedule.MAX_TOKENS:
                raise ValidationError(
                    "amounts",
                    f"{name}={amount}",
                    f"each amount must be at most {schedule.MAX_TOKENS}",
                )
        return await self._operate_on_bucket(
            bucket_ops.TOP_UP, entity_id, resource, dict(amounts), principal, idempotency_key
        )

    async def _operate_on_bucket(
        self,
        operation: bucket_ops.Operation,
        entity_id: str,
        resource: str,
        requested: dict[str, int] | None,
        principal: str | None,
        idempotency_key: str | None = None,
    ) -> BucketOperationResult:
        """Read, plan and write a reset or top-up, retrying on a conflict (ADR-149 §4)."""
        resolved, _on_unavailable, source = await self._config_cache._resolve_limits_uncached(
            entity_id, resource, self.batch_get_configs
        )
        if not resolved:
            raise ValidationError(
                "resource", resource, f"no limits are configured for entity {entity_id!r}"
            )
        by_name = {limit.name: limit for limit in resolved}
        if requested is None:
            requested = dict.fromkeys(by_name, 0)
        unknown = sorted(name for name in requested if name not in by_name)
        if unknown:
            raise ValidationError(
                "limit",
                ", ".join(unknown),
                f"not a limit configured for {entity_id!r} on {resource!r} "
                f"(configured: {', '.join(sorted(by_name))})",
            )

        # One id per call, and one operation record per id, Put under
        # `attribute_not_exists(PK)` in the same transaction as the shard
        # writes: at most one transaction carrying this id can ever commit,
        # however its responses are lost or retried, and the record says
        # whether it did. A marker on the bucket items could not: a concurrent
        # reset or top-up overwrote it, a landed write read as unlanded and was
        # applied again (PR #720 review).
        operation_id = idempotency_key or str(ULID())
        # The entity's identity this operation belongs to (1 strongly consistent
        # read of META). A record written for an earlier incarnation of the
        # entity — deleted and recreated, its records left behind because the
        # shard-0 bucket that delete_entity finds them through had expired —
        # is not this entity's, and is read as absent and overwritten.
        # The same META also answers a create's cascade stamps (F4: once).
        meta = await self._get_item_consistent(
            schema.pk_entity(self._namespace_id, entity_id), schema.sk_meta()
        )
        # No META at all (buckets need none) is the legacy incarnation too.
        incarnation = (
            schema.entity_incarnation(meta) if meta is not None else schema.LEGACY_INCARNATION
        )
        entity = self._deserialize_entity(meta) if meta is not None else None
        if idempotency_key is not None:
            # A caller retry: the first call's record, when it landed, is the
            # answer (1 strongly consistent read, paid only with a key).
            recorded = await self._operation_record(
                entity_id, resource, operation_id, operation, incarnation
            )
            if recorded is not None:
                return recorded[0]  # audited by the call that wrote it
        # A random nonce per call, never the key: DynamoDB keeps a
        # ClientRequestToken for ten minutes and answers the same token with a
        # different payload with IdempotentParameterMismatchException, so a
        # token derived from the key made every second call with that key —
        # a caller retry, a concurrent duplicate — fail for ten minutes. The
        # operation record, not the token, is what handles caller retries.
        token = secrets.token_hex(12)
        last_error: Exception | None = None
        for attempt in range(_OPERATION_MAX_ATTEMPTS):
            if attempt:
                # A failed write may have landed: its record says so.
                recorded = await self._operation_record(
                    entity_id, resource, operation_id, operation, incarnation
                )
                if recorded is not None:
                    return recorded[0]  # audited in the transaction that wrote it
                # Full jitter, as the acquire's own transaction retry.
                await asyncio.sleep(random.uniform(0, _OPERATION_RETRY_BASE_DELAY * 2**attempt))
            now_ms = self._now_ms()
            shards, raw = await self._read_operation_shards(entity_id, resource, now_ms)
            held = next(
                (item for item in raw.values() if schema.raise_deadline(item, now_ms)), None
            )
            if held is not None:
                # A raise holds the bucket (ADR-156) and refuses this write:
                # wait for it to land or lapse, then read every shard again.
                await self._wait_out_raise(held)
                now_ms = self._now_ms()
                shards, raw = await self._read_operation_shards(entity_id, resource, now_ms)
            if not shards:
                if operation == bucket_ops.RESET:
                    result = BucketOperationResult(
                        entity_id, resource, 0, dict.fromkeys(requested, 0)
                    )
                else:
                    if attempt:
                        # The create pins the owner's META (ADR-150): a retry
                        # after a move or a recreate checks the META as it is
                        # now, or it would fail the same check every attempt.
                        # The record keeps the first read's incarnation.
                        meta = await self._get_item_consistent(
                            schema.pk_entity(self._namespace_id, entity_id), schema.sk_meta()
                        )
                        entity = self._deserialize_entity(meta) if meta is not None else None
                    try:
                        result, landed = await self._top_up_new_bucket(
                            entity_id,
                            resource,
                            resolved,
                            source,
                            requested,
                            now_ms,
                            operation_id,
                            token,
                            incarnation,
                            entity,
                            principal,
                            # Per attempt, like the shard write: the create is
                            # re-planned at a later instant, so one token across
                            # attempts would be an IdempotentParameterMismatch on
                            # every retry.
                            f"{token}-c{attempt}",
                        )
                    except Exception:
                        mine = await self._landed_by(
                            entity_id, resource, operation_id, operation, token, incarnation
                        )
                        if mine is None:
                            raise
                        return mine
                    if not landed:
                        continue  # lost the create race (or its response): re-read
                if result.shards or idempotency_key is None:
                    return result  # written (record and audit with it), or a plain no-op
                # P4 (round-6 review): a keyed call that writes nothing still
                # records itself, result 0, so a retry with its key after the
                # bucket appears returns this result instead of applying, and
                # the key-kind check holds. Same condition and incarnation rules.
                items = [
                    self.build_operation_record(
                        operation, operation_id, result, now_ms, token, incarnation
                    )
                ]
            else:
                top = max(shard.shard_count for shard in shards)
                lagging = [shard for shard in shards if shard.shard_count < top]
                if lagging:
                    # D7: plan at the highest stored count. A lagging shard is
                    # raised first, its legacy grant size frozen (R5), then the
                    # whole bucket is read again.
                    await self._freeze_and_raise_shard_counts(
                        entity_id,
                        resource,
                        [
                            (
                                shard.shard_id,
                                self._legacy_quota_sizes(
                                    shard.shard_id, raw[shard.shard_id], set(), now_ms
                                ),
                                _stamped_sgen(raw[shard.shard_id]),
                            )
                            for shard in lagging
                        ],
                        top,
                    )
                    continue
                plan = bucket_ops.plan_operation(operation, resolved, requested, shards, now_ms)
                if plan.raises_ceiling:
                    await self._require_top_up_readers()
                result = BucketOperationResult(entity_id, resource, len(plan.writes), plan.amounts)
                # At most MAX_SHARD_COUNT (32) shard writes + the record + the
                # audit event: 34 items, inside TransactWriteItems' 100.
                ttl = self._operation_ttl(resolved, source, now_ms)
                # ADR-136: an entity-level bucket carries no ttl. One left over
                # from when it ran on defaults is removed here, as acquire
                # does, so the item cannot be swept with the top-up in it.
                remove_ttl = source in ("entity", "entity_default")
                items = [
                    *(
                        self.build_bucket_operation(
                            entity_id, resource, write, ttl, remove_ttl=remove_ttl
                        )
                        for write in plan.writes
                    ),
                    self.build_operation_record(
                        operation,
                        operation_id,
                        result,
                        now_ms,
                        token,
                        incarnation,
                        splits=plan.splits,
                    ),
                ]
            # Every write carries its audit event, a keyed no-op's included
            # (zero amounts): the trail shows the call happened.
            items.append(await self._operation_audit(operation, result, principal))
            try:
                await self.transact_write(
                    items,
                    # Per attempt: a re-planned payload under the same token
                    # would be an IdempotentParameterMismatch.
                    client_request_token=f"{token}-{attempt}",
                )
            except ClientError as e:
                if _operation_retryable(e):
                    last_error = e
                    continue
                mine = await self._landed_by(
                    entity_id, resource, operation_id, operation, token, incarnation
                )
                if mine is None:
                    raise
                return mine
            except Exception:
                # Not a DynamoDB answer at all (a read timeout, a dropped
                # connection): the write may have landed. If this call's
                # own record is there, it did, audit event and all.
                mine = await self._landed_by(
                    entity_id, resource, operation_id, operation, token, incarnation
                )
                if mine is None:
                    raise
                return mine
            return result
        recorded = await self._operation_record(
            entity_id, resource, operation_id, operation, incarnation
        )
        if recorded is not None:
            return recorded[0]
        raise RateLimiterUnavailable(
            f"Could not {operation.replace('_', ' ')} the bucket: it kept changing through "
            f"{_OPERATION_MAX_ATTEMPTS} attempts",
            last_error,
            stack_name=self.stack_name,
            entity_id=entity_id,
            resource=resource,
        )

    async def _operation_audit(
        self,
        operation: bucket_ops.Operation,
        result: BucketOperationResult,
        principal: str | None,
    ) -> dict[str, Any]:
        """The ``Put`` of a reset or top-up's audit event, for its own transaction.

        Written with the shard writes and the operation record, so the grant
        and its audit commit or fail together: a write whose response was lost
        and that committed later is audited all the same, and a retry that
        finds the record writes no second event (ADR-149, round-6 review).
        """
        _event, item = await self._build_audit_item(
            action=(
                AuditAction.BUCKET_RESET
                if operation == bucket_ops.RESET
                else AuditAction.BUCKET_TOPPED_UP
            ),
            entity_id=result.entity_id,
            principal=principal,
            resource=result.resource,
            details={"amounts": dict(result.amounts), "shards": result.shards},
        )
        return {"Put": {"TableName": self.table_name, "Item": item}}

    def build_operation_record(
        self,
        operation: bucket_ops.Operation,
        operation_id: str,
        result: BucketOperationResult,
        now_ms: int,
        writer: str,
        incarnation: str,
        splits: dict[str, dict[int, int]] | None = None,
    ) -> dict[str, Any]:
        """Build the ``Put`` of a reset or top-up's operation record (ADR-149).

        ``splits`` (#820): how each named limit's amount went to each shard,
        stored as ``splits`` (limit -> shard id -> tokens) when given.

        One item per call, in the shard-0 bucket's partition, conditioned on
        ``attribute_not_exists(PK)`` and written in the same transaction as the
        shard writes: only one transaction carrying ``operation_id`` can ever
        commit. It stores the result, which a retry that finds it returns, and
        ``writer``, the writing call's nonce: a call audits only an operation
        its own transaction committed, never one a same-key duplicate did. It
        stores the entity's ``incarnation`` too, and may replace a record of
        an earlier incarnation (``ent`` differs), which reads as absent.
        ``"-"`` (no META) matches every incarnation on both sides: a record
        written with it is never replaced, and a call made with it never
        replaces one.
        """
        entity_id, resource = result.entity_id, result.resource
        return {
            "Put": {
                "TableName": self.table_name,
                "Item": {
                    "PK": {"S": schema.pk_bucket(self._namespace_id, entity_id, resource, 0)},
                    "SK": {"S": schema.sk_operation(operation_id)},
                    "entity_id": {"S": entity_id},
                    "resource": {"S": resource},
                    "operation": {"S": operation},
                    "writer": {"S": writer},
                    "ent": {"S": incarnation},
                    "shards": {"N": str(result.shards)},
                    "amounts": {"M": {name: {"N": str(n)} for name, n in result.amounts.items()}},
                    **(
                        {
                            "splits": {
                                "M": {
                                    name: {
                                        "M": {
                                            str(shard): {"N": str(n)}
                                            for shard, n in by_shard.items()
                                        }
                                    }
                                    for name, by_shard in splits.items()
                                }
                            }
                        }
                        if splits
                        else {}
                    ),
                    "ttl": {
                        "N": str(schema.calculate_ttl(now_ms, schema.OPERATION_RECORD_TTL_SECONDS))
                    },
                    "GSI4PK": {"S": self._namespace_id},
                    "GSI4SK": {"S": f"OP#{entity_id}#{resource}#{operation_id}"},
                },
                # Replaceable only when written for another incarnation. "-"
                # (no META) matches every incarnation on BOTH sides (see
                # `_operation_record`): a record written before the entity had
                # META is never replaced, and a caller that read no META never
                # replaces a record — else a same-key call that read META
                # before a create_entity overwrote the record of one that
                # landed after it and granted again (round-5 review).
                "ConditionExpression": (
                    "attribute_not_exists(PK) OR "
                    "(:ent <> :legacy AND #ent <> :ent AND #ent <> :legacy)"
                ),
                "ExpressionAttributeNames": {"#ent": "ent"},
                "ExpressionAttributeValues": {
                    ":ent": {"S": incarnation},
                    ":legacy": {"S": schema.LEGACY_INCARNATION},
                },
            }
        }

    async def _operation_record(
        self,
        entity_id: str,
        resource: str,
        operation_id: str,
        operation: bucket_ops.Operation,
        incarnation: str,
    ) -> tuple[BucketOperationResult, str | None] | None:
        """An operation's recorded result and writer, or None when it has not landed (ADR-149).

        Raises:
            ValidationError: the id names a different kind of operation (a
                caller reused an idempotency key for a reset and a top-up).
        """
        item = await self._get_item_consistent(
            schema.pk_bucket(self._namespace_id, entity_id, resource, 0),
            schema.sk_operation(operation_id),
        )
        if item is None:
            return None
        written_for = item.get("ent", {}).get("S")
        legacy = schema.LEGACY_INCARNATION
        if incarnation != legacy and written_for not in (incarnation, legacy):
            # Written for an earlier incarnation. "-" matches on both sides: a
            # record written before the entity had META is this entity's (an
            # operation retried across create_entity, round-4 review F1), and a
            # caller that read no META takes any record for the key (one that
            # read META before a concurrent create_entity, round-5 review). The
            # cost is that a caller with no META right after a delete gets the
            # old entity's result: an under-grant, never an over-grant.
            return None
        if item["operation"]["S"] != operation:
            raise ValidationError(
                "idempotency_key",
                operation_id,
                f"already used for a {item['operation']['S']} of this entity and resource",
            )
        return (
            BucketOperationResult(
                entity_id,
                resource,
                int(item["shards"]["N"]),
                {
                    name: int(value["N"])
                    for name, value in item.get("amounts", {}).get("M", {}).items()
                },
            ),
            item.get("writer", {}).get("S"),
        )

    async def _landed_by(
        self,
        entity_id: str,
        resource: str,
        operation_id: str,
        operation: bucket_ops.Operation,
        token: str,
        incarnation: str,
    ) -> BucketOperationResult | None:
        """This call's own recorded result, after an error that is not a lost race.

        A non-retryable error (a 5xx, a read timeout, a dropped connection)
        can follow a write that landed. Only a record this call wrote counts;
        when it is absent, or cannot be read, the caller re-raises the error.
        """
        try:
            recorded = await self._operation_record(
                entity_id, resource, operation_id, operation, incarnation
            )
        except Exception:
            # The caller re-raises its own error; a retry with the key finds
            # the record if the write landed (its audit event landed with it).
            return None
        if recorded is None or recorded[1] != token:
            return None
        return recorded[0]

    async def _get_item_consistent(self, pk: str, sk: str) -> dict[str, Any] | None:
        """One strongly consistent ``GetItem``."""
        client = await self._get_client()
        response = await client.get_item(
            TableName=self.table_name,
            Key={"PK": {"S": pk}, "SK": {"S": sk}},
            ConsistentRead=True,
        )
        item: dict[str, Any] | None = response.get("Item")
        return item

    async def _read_shard_items(
        self, entity_id: str, resource: str, *, probe_below_count: bool
    ) -> dict[int, dict[str, Any]]:
        """Every shard item of one (entity, resource) by shard id, strongly consistent.

        GSI3 discovery (scoped to the resource) is eventually consistent, so a
        bucket created just before the call can be missing from it. Shard 0 is
        therefore always read by key beside whatever the index listed (#791,
        ADR-149). With ``probe_below_count``, every slot below the highest
        stored ``shard_count`` the index did not list is probed by key too, in
        further round trips until nothing new turns up.
        """
        pks = set(await self._discover_entity_bucket_pks(entity_id, resource))
        pks.add(schema.pk_bucket(self._namespace_id, entity_id, resource, 0))
        raw: dict[int, dict[str, Any]] = {}
        probed: set[int] = set()
        while pks:
            keys = [{"PK": {"S": pk}, "SK": {"S": schema.sk_state()}} for pk in sorted(pks)]
            for start in range(0, len(keys), 100):
                for item in await self._batch_get_all(
                    keys[start : start + 100],
                    consistent_read=True,
                    context=f"buckets for entity {entity_id!r}",
                    entity_id=entity_id,
                    resource=resource,
                ):
                    raw[schema.parse_bucket_pk(item["PK"]["S"])[3]] = item
            if not probe_below_count:
                break
            probed |= {schema.parse_bucket_pk(pk)[3] for pk in pks}
            # Shard 0 owns the count (ADR-157). An orphan a collapse has not
            # deleted yet can store a higher one; probing up to it would read
            # slots that no longer exist, and an orphan must not widen the set.
            top = (
                self._stored_shard_count(raw[0])
                if 0 in raw
                else max((self._stored_shard_count(item) for item in raw.values()), default=1)
            )
            pks = {
                schema.pk_bucket(self._namespace_id, entity_id, resource, slot)
                for slot in range(top)
                if slot not in raw and slot not in probed
            }
        return raw

    async def _read_operation_shards(
        self, entity_id: str, resource: str, now_ms: int
    ) -> tuple[list[bucket_ops.ReadShard], dict[int, dict[str, Any]]]:
        """Every shard of the bucket, strongly consistent, with its raw item.

        GSI3 discovery is eventually consistent, so a shard created just before
        the call can be missing from it — and a reset that skipped it would
        leave it holding an old-period grant beside re-granted siblings. So
        shard 0 is always read by key, and every slot below the highest stored
        ``shard_count`` the index did not list is probed by key too.
        """
        raw = await self._read_shard_items(entity_id, resource, probe_below_count=True)
        if 0 in raw:
            # A shard a collapse retired and has not deleted yet (ADR-157,
            # #859) is not this bucket's: the flip took its balance in. It
            # carries an older generation than shard 0 (none counts as 0, so
            # a bucket written before v0.19.0 keeps every shard).
            generation = _stamped_sgen(raw[0])
            raw = {
                shard_id: item
                for shard_id, item in raw.items()
                if not shard_id or _stamped_sgen(item) >= generation
            }
        if any(schema.collapse_fenced(item) for item in raw.values()):
            # Closed by a collapse that has not flipped shard 0 yet: no write
            # that grants anything lands until it does.
            raise RateLimiterUnavailable(
                "a shard collapse of this bucket has not finished; run it again, then retry",
                stack_name=self.stack_name,
                entity_id=entity_id,
                resource=resource,
            )
        shards = [
            bucket_ops.ReadShard(
                shard_id=shard_id,
                shard_count=self._stored_shard_count(item),
                shard_count_stored="shard_count" in item,
                rf_ms=int(item.get(schema.BUCKET_FIELD_RF, {}).get("N", "0")),
                states={
                    state.limit_name: state for state in self._deserialize_composite_bucket(item)
                },
                legacy_grants=dict(self._legacy_quota_sizes(shard_id, item, set(), now_ms)),
            )
            for shard_id, item in sorted(raw.items())
        ]
        return shards, raw

    async def _top_up_new_bucket(
        self,
        entity_id: str,
        resource: str,
        resolved: list[Limit],
        source: ConfigSource | None,
        requested: dict[str, int],
        now_ms: int,
        operation_id: str,
        token: str,
        incarnation: str,
        entity: Entity | None,
        principal: str | None,
        request_token: str,
    ) -> tuple[BucketOperationResult, bool]:
        """D5: a top-up with no bucket creates shard 0 holding its share plus the quota top-up.

        A dripping limit is created full anyway, so it gains nothing and, when
        no quota is named, nothing is written. Returns the result and whether
        the create is known to have landed: False when its condition failed —
        another writer created the bucket first, this very create landed and
        its response was lost, or the owner's META moved since ``entity`` was
        read (ADR-150's check) — and the caller re-reads to tell which.
        """
        states = {
            limit.name: BucketState.from_limit(entity_id, resource, limit, now_ms)
            for limit in resolved
        }
        for state in states.values():
            # Created full like any other bucket's first shard (ADR-156): no
            # shard of it exists.
            express_created(state, now_ms)
        by_name = {limit.name: limit for limit in resolved}
        amounts = {
            name: amount if by_name[name].is_quota else 0 for name, amount in requested.items()
        }
        if not any(amounts.values()):
            return BucketOperationResult(entity_id, resource, 0, amounts), True
        # Before the read the stamps below come from (ADR-151 decision 8).
        stamp_deadline = self._stamp_deadline(now_ms)
        # Uncached, with each limit's soft-ness: a create takes its stamps from
        # config read uncached in that pass (ADR-151 decision 4), as the
        # acquire path's create does.
        access = await self.resolve_access(
            entity_id, resource, include_limits=True, include_system=True
        )
        if access.disabled:
            raise ResourceDisabled(
                entity_id=entity_id, resource=resource, level=access.disabled_level or "resource"
            )
        # Review D9: this create stamped neither, so a bypassed or soft bucket
        # created by a top-up enforced until a fan-out or a slow pass stamped it.
        limit_soft = access.limit_soft or {}
        for name, state in states.items():
            if limit_soft.get(name, False):
                state.soft = True
                state.soft_until_ms = stamp_deadline
        for name, amount in amounts.items():
            if amount:
                state = states[name]
                state.tokens_milli += amount * 1000
                state.topped_up_milli = amount * 1000
        await self._require_top_up_readers()
        ttl = self._operation_ttl(resolved, source, now_ms)
        ttl_seconds = None if ttl is None else ttl - now_ms // 1000
        create = self.build_composite_create(
            entity_id=entity_id,
            resource=resource,
            states=list(states.values()),
            now_ms=now_ms,
            ttl_seconds=ttl_seconds,
            cascade=effective_cascade(access.cascade, entity),
            parent_id=entity.parent_id if entity is not None else None,
            shard_id=0,
            shard_count=1,
            vu=bucket_ops.creation_vu(resolved, states, now_ms),
            rf_ms=now_ms,
            bypass_until_ms=stamp_deadline if access.bypass else None,
            pgen=entity.parent_generation if entity is not None else None,
            pinc=entity.incarnation if entity is not None else None,
            # The read found no shard: this shard 0 starts a bucket, and
            # opens its generation like any other such create (ADR-157).
            sgen=self.create_generation(entity_id, resource, 0, now_ms, created_empty=False),
        )
        result = BucketOperationResult(entity_id, resource, 1, amounts)
        try:
            await self.transact_write(
                [
                    create,
                    self.build_operation_record(
                        bucket_ops.TOP_UP, operation_id, result, now_ms, token, incarnation
                    ),
                    await self._operation_audit(bucket_ops.TOP_UP, result, principal),
                    # ADR-150: the owner stamps above came from this META read;
                    # a move or recreate since cancels the create (a retry
                    # re-reads META), like every other bucket create.
                    self.build_owner_check(
                        entity_id,
                        exists=entity is not None,
                        pgen=entity.parent_generation if entity is not None else None,
                        pinc=entity.incarnation if entity is not None else None,
                    ),
                ],
                client_request_token=request_token,
            )
        except ClientError as e:
            if not _operation_retryable(e):
                raise
            return result, False
        return result, True

    def _operation_ttl(
        self, resolved: list[Limit], source: ConfigSource | None, now_ms: int
    ) -> int | None:
        """The ``ttl`` (epoch seconds) a reset or top-up stamps, or None to leave it.

        A bucket on resource or system defaults carries a ``ttl`` (ADR-136),
        and a top-up that left it alone could be swept, purchase and all,
        before the period it was bought for ends (round-6 review, P3). So the
        write SETs the later of the acquire path's rule (``now`` + the slowest
        recovery x the multiplier) and the end of every quota's current
        period: a calendar quota's next reset edge, a session quota's window,
        which ends at most ``reset_after`` from ``now`` (a window a top-up
        opens, D4, included). An entity-level bucket carries no ``ttl`` and
        gets none; with the multiplier at 0 nothing is stamped either.
        """
        # None with the multiplier at 0 (TTL disabled).
        seconds = schema.calculate_bucket_ttl_seconds(resolved, self._bucket_ttl_refill_multiplier)
        if source in ("entity", "entity_default") or seconds is None:
            return None
        ttl = schema.calculate_ttl(now_ms, seconds)
        for limit in resolved:
            if limit.reset_after is not None:
                period_end_ms: int | None = now_ms + int(limit.reset_after.total_seconds() * 1000)
            elif limit.reset_schedule:
                period_end_ms = schedule.next_reset_edge(limit.reset_schedule, now_ms=now_ms)
            else:
                continue
            if period_end_ms is not None:
                ttl = max(ttl, -(-period_end_ms // 1000))
        return ttl

    async def list_over_sharded_buckets(
        self, threshold: int = schema.MAX_SHARD_COUNT
    ) -> list[tuple[str, str, int]]:
        """Every (entity, resource) in the namespace storing a shard count above ``threshold``.

        Returns ``(entity_id, resource, highest stored count)`` sorted by count,
        largest first. A bucket a pre-#745 aggregator walked past
        ``MAX_SHARD_COUNT`` is the target; the default threshold finds exactly
        those, since nothing this version writes exceeds it. A bucket whose
        collapse stopped part-way is listed whatever its count, which is how
        it is found again: a shard 0 still recording shards to drain (under
        the count the flip replaced), and any shard the collapse closed.

        Cost: a **table scan** filtered to this namespace's bucket items
        (DynamoDB reads, and bills, every item scanned; ~0.5 RCU per 4 KB
        eventually consistent). An operator tool, never on a request path.
        """
        client = await self._get_client()
        found: dict[tuple[str, str], int] = {}
        params: dict[str, Any] = {
            "TableName": self.table_name,
            "FilterExpression": (
                "begins_with(PK, :ns) AND SK = :sk"
                " AND (shard_count > :cap OR attribute_exists(#dc) OR #rx = :hold)"
            ),
            "ExpressionAttributeNames": {
                "#dc": schema.BUCKET_FIELD_DRAIN_COUNT,
                "#rx": schema.BUCKET_FIELD_RAISE,
            },
            "ExpressionAttributeValues": {
                ":ns": {"S": f"{self._namespace_id}/BUCKET#"},
                ":sk": {"S": schema.sk_state()},
                ":cap": {"N": str(threshold)},
                ":hold": {"N": str(schema.COLLAPSE_FENCE)},
            },
            "ProjectionExpression": "PK, shard_count, #dc",
        }
        while True:
            response = await client.scan(**params)
            for item in response.get("Items", []):
                _, entity_id, resource, _shard = schema.parse_bucket_pk(item["PK"]["S"])
                key = (entity_id, resource)
                stored = max(
                    int(item.get(name, {}).get("N", "1"))
                    for name in ("shard_count", schema.BUCKET_FIELD_DRAIN_COUNT)
                )
                found[key] = max(found.get(key, 0), stored)
            last = response.get("LastEvaluatedKey")
            if not last:
                break
            params["ExclusiveStartKey"] = last
        return sorted(
            ((entity_id, resource, count) for (entity_id, resource), count in found.items()),
            key=lambda row: (-row[2], row[0], row[1]),
        )

    @clears_rejection_cache
    async def collapse_shards(
        self,
        entity_id: str,
        resource: str,
        *,
        principal: str | None = None,
    ) -> ShardCollapseResult:
        """Collapse an over-sharded bucket back to one shard (ADR-157, #747, #859).

        A bucket the pre-#745 aggregator walked past ``MAX_SHARD_COUNT`` admits
        almost nothing and nothing lowered its ``shard_count``. This does:

        1. **Close.** Shard 0 and then every shard below its count are stamped
           with a marker that never lapses, 64 shards a transaction, so no request
           debits or credits a closed shard N>0 again and no shard is created
           meanwhile. A closed shard answers the contended 429: shard 0 from
           the first write, the whole bucket from the last shard closed until
           the flip. A limit change still reaches every shard.
        2. **Flip.** One write makes shard 0 the whole bucket
           (``shard_count = 1`` under a newer bucket generation) and reopens
           it, holding what every closed shard's dripping limits held, or
           owed, beside its own: the bucket's balance is the sum it had.
           ``wcu`` starts full, and each quota is **reset** (an operator
           reset, ADR-149): a fresh period at one shard. Every client that
           learns shard 0 learns the lower count, and no shard N>0 can be
           created beside it (the create is guarded on shard 0).
        3. **Drain.** The closed shards are deleted, up to 16 a transaction.
           A shard the flip did not count (one an older process recreated)
           loses its balance and has what it owes charged to shard 0.

        A quota's balance on a closed shard is dropped, so a quota can admit
        up to one extra allowance in the period the collapse runs.

        **A call that stops part-way must be run again**: it resumes where the
        last one stopped. Stopped before the flip, the bucket keeps answering
        429 until it is; stopped after, the bucket works and only its shard
        count cannot be raised until the drain is done. A lease opened before
        the collapse returns its tokens to shard 0. Processes older than the
        release that introduced this call can still recreate a closed shard at
        the count they cached: restart them first. The ADR-149 operation
        records are kept.

        Args:
            entity_id: Entity whose bucket to collapse.
            resource: Resource to collapse. One resource at a time.
            principal: Caller identity for audit logging.

        Returns:
            What was found and done; see :class:`ShardCollapseResult`.
            ``remaining`` above 0 means shards are still to delete: call again.

        Raises:
            VersionMismatchError: The stack's Lambdas predate the release.
            RateLimiterUnavailable: Another writer kept changing the bucket
                through every attempt, or the bucket carries more limits than
                one write can pin.
        """
        validate_identifier(entity_id, "entity_id")
        validate_resource(resource)
        _validate_principal(principal)
        await self._require_collapse_readers()
        client = await self._get_client()

        found = await self._fence_and_flip(entity_id, resource)
        root = await self._read_bucket_item(entity_id, resource, 0)
        if root is None:
            # No shard 0 (swept, or deleted): nothing to flip.
            # Shards an earlier collapse closed take no write again, so they
            # are removed rather than left beside the shard 0 created next.
            dropped, left = await self._drop_closed_shards(client, entity_id, resource)
            if dropped or left:
                await self._log_audit_event(
                    action=AuditAction.BUCKET_SHARDS_COLLAPSED,
                    entity_id=entity_id,
                    principal=principal,
                    resource=resource,
                    details={"from_count": 0, "drained": dropped, "remaining": left},
                )
            return ShardCollapseResult(entity_id, resource, 0, dropped, left)
        if found is None or shard_raise.stored_count(root) != 1:
            # Shard 0 was created, or replaced, between the two reads.
            raise self._collapse_interrupted(resource)
        # What shard 0 says now is authoritative: the generation the flip
        # stamped replaces any count this process cached.
        sgen = shard_lower.stored_generation(root)
        self._adopt_bucket_generation(entity_id, resource, 1, sgen)
        # A flip's drain, this call's or an earlier one's, finds every shard it
        # closed by key. With none pending only strays the index lists go.
        pending = schema.BUCKET_FIELD_DRAIN_COUNT in root
        drain_count = int(root[schema.BUCKET_FIELD_DRAIN_COUNT]["N"]) if pending else 1

        drained = 0
        kept: set[int] = set()
        busy: set[int] = set()
        # Shards this call read and sent to a drain transaction it did not see
        # commit. One gone at the next read was drained, by that transaction
        # (its reply lost) or by another run: counted.
        tried: set[int] = set()
        for pass_number in range(_COLLAPSE_PASSES):
            listed = {
                schema.parse_bucket_pk(pk)[3]
                for pk in await self._discover_entity_bucket_pks(entity_id, resource)
            }
            # By key on the first pass, and whatever a pass could not drain on
            # the next: GSI3 is eventually consistent, so it only adds to them.
            slots = (set(range(1, drain_count)) if pass_number == 0 else busy) | listed
            slots -= {0} | kept
            busy = set()
            if not slots:
                break
            ordered = sorted(slots)
            for start in range(0, len(ordered), _DRAIN_CHUNK):
                chunk = ordered[start : start + _DRAIN_CHUNK]
                images = await self._read_slots(entity_id, resource, chunk)
                ready: dict[int, dict[str, Any]] = {}
                for shard in chunk:
                    image = images.get(shard)
                    if image is not None and shard_lower.retired_by(image, sgen):
                        ready[shard] = image
                        continue
                    if image is not None:
                        kept.add(shard)  # the current generation's own shard
                    if shard in tried:
                        tried.discard(shard)
                        drained += 1
                if not ready:
                    continue
                if await self._drain_shards(entity_id, resource, list(ready.values()), sgen):
                    drained += len(ready)
                    tried -= ready.keys()
                else:
                    busy |= ready.keys()
                    tried |= ready.keys()
        if busy:
            # The last pass's transactions too: one that landed and was not
            # seen to (its reply lost, or another run got there) left its
            # shards gone, or replaced by the current generation's own, and
            # they are not still to drain.
            there = await self._read_slots(entity_id, resource, sorted(busy))
            still = {shard for shard, image in there.items() if shard_lower.retired_by(image, sgen)}
            drained += len(busy - still)
            busy = still
        if pending and not busy:
            await self._finish_drain(client, root, sgen)
        await self._log_audit_event(
            action=AuditAction.BUCKET_SHARDS_COLLAPSED,
            entity_id=entity_id,
            principal=principal,
            resource=resource,
            details={"from_count": found, "drained": drained, "remaining": len(busy)},
        )
        return ShardCollapseResult(entity_id, resource, found, drained, len(busy))

    def _collapse_interrupted(self, resource: str) -> RateLimiterUnavailable:
        """The error of a collapse the bucket kept changing under."""
        return RateLimiterUnavailable(
            "the bucket kept changing through every attempt of the collapse; run it again "
            "(a collapse that stopped before its flip leaves the bucket answering 429 until "
            "it is run again)",
            stack_name=self.stack_name,
            resource=resource,
        )

    async def _drop_closed_shards(
        self, client: Any, entity_id: str, resource: str
    ) -> tuple[int, int]:
        """Delete the shards a collapse closed, for a bucket whose shard 0 is gone.

        With no shard 0 what they hold or owe has nowhere to go: it is dropped
        with them, and the next request creates the bucket full. Left in
        place nothing would ever remove them, and that shard 0 would start
        empty beside them (ADR-156). Each transaction deletes up to
        ``_DRAIN_CHUNK`` of the closed shards the index lists and checks
        shard 0 is still absent: once it exists again, a collapse takes them
        in instead. Returns how many were deleted and how many were not (a
        transaction that loses a condition deletes nothing: they are left to
        the next run).
        """
        listed = sorted(
            {
                schema.parse_bucket_pk(pk)[3]
                for pk in await self._discover_entity_bucket_pks(entity_id, resource)
            }
            - {0}
        )
        if not listed:
            return 0, 0
        images = await self._read_slots(entity_id, resource, listed)
        closed = [image for image in images.values() if schema.collapse_fenced(image)]
        now_ms = self._now_ms()
        absent = {
            "ConditionCheck": {
                "TableName": self.table_name,
                "Key": self._shard_keys(entity_id, resource, [0])[0],
                "ConditionExpression": "attribute_not_exists(PK)",
            }
        }
        dropped = 0
        for start in range(0, len(closed), _DRAIN_CHUNK):
            chunk = closed[start : start + _DRAIN_CHUNK]
            deletes = [
                shard_lower.drain_delete(
                    self.table_name,
                    image,
                    shard_lower.stored_generation(image) + 1,
                    now_ms,
                    folded=True,
                )
                for image in chunk
            ]
            try:
                await client.transact_write_items(
                    TransactItems=[absent, *({"Delete": delete} for delete in deletes)]
                )
            except ClientError as e:
                if not _is_lost_race(e):
                    raise
                continue
            dropped += len(chunk)
        return dropped, len(closed) - dropped

    def _shard_keys(
        self, entity_id: str, resource: str, shards: Sequence[int]
    ) -> list[dict[str, Any]]:
        """The item keys of ``shards`` of one bucket."""
        return [
            {
                "PK": {"S": schema.pk_bucket(self._namespace_id, entity_id, resource, shard)},
                "SK": {"S": schema.sk_state()},
            }
            for shard in shards
        ]

    async def _read_slots(
        self, entity_id: str, resource: str, shards: Sequence[int]
    ) -> dict[int, dict[str, Any]]:
        """The items at ``shards`` of one bucket, strongly consistent, by shard (ADR-157)."""
        keys = self._shard_keys(entity_id, resource, shards)
        rows: list[dict[str, Any]] = []
        for start in range(0, len(keys), 100):  # one BatchGetItem's limit
            rows += await self._batch_get_all(
                keys[start : start + 100],
                consistent_read=True,
                context="collapse",
                entity_id=entity_id,
                resource=resource,
            )
        return {schema.parse_bucket_pk(row["PK"]["S"])[3]: row for row in rows}

    async def _fence_and_flip(self, entity_id: str, resource: str) -> int | None:
        """Close every shard and flip shard 0 to one shard (ADR-157, #859).

        Returns the shard count shard 0 stored when this call found it (1 when
        an earlier collapse already flipped it), or None when the bucket does
        not exist. A write that loses a condition (a raise, another collapse,
        a shard swept under the walk) is planned again from what is there; a
        run that finds shard 0 closed resumes the walk.
        """
        client = await self._get_client()
        found: int | None = None
        for attempt in range(_COLLAPSE_ATTEMPTS):
            root = await self._read_bucket_item(entity_id, resource, 0)
            if root is None:
                return None
            if not schema.collapse_fenced(root) and await self._wait_out_raise(root):
                continue  # a raise held shard 0: re-read what it left
            if found is None:
                # The count as first read: another run may flip it under this one.
                found = shard_raise.stored_count(root)
            try:
                if await self._close_and_flip(client, entity_id, resource, root):
                    return found
            except ClientError as e:
                code = e.response.get("Error", {}).get("Code")
                if code != "ConditionalCheckFailedException" and not _is_lost_race(e):
                    raise
            await asyncio.sleep(random.uniform(0, 0.05 * 2**attempt))
        raise self._collapse_interrupted(resource)

    def _planned_flip(
        self, entity_id: str, resource: str, root: dict[str, Any], siblings: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """The flip's ``Update`` for shard 0 as read (``root``, storing a count above 1).

        Raises:
            RateLimiterUnavailable: the write does not fit one expression.
        """
        plan = shard_lower.plan_flip(
            self.table_name, self._namespace_id, entity_id, resource, root, siblings, self._now_ms()
        )
        assert plan is not None  # the count read is above 1
        if shard_lower.oversized(plan.update):
            raise RateLimiterUnavailable(
                "the bucket carries more limits than one collapse write can pin",
                stack_name=self.stack_name,
                resource=resource,
            )
        return plan.update

    async def _close_and_flip(
        self, client: Any, entity_id: str, resource: str, root: dict[str, Any]
    ) -> bool:
        """One attempt at the close, the walk and the flip from shard 0 as read (``root``).

        True once shard 0 stores one shard. False when the caller must read
        again: a raise held a sibling (it was waited out), a shard without a
        fence kept turning up, or shard 0 was no longer the closed bucket
        this walked when the flip came. A lost condition raises
        ``ClientError``.

        Shard 0 is closed first (``shard_lower.close_root``, a marker that
        refuses every admission and every shard create), so nothing appears
        behind the walk. Its siblings of the same generation, or an earlier
        one, are then fenced ``shard_lower.FENCE_BATCH`` a transaction, each
        transaction checking shard 0 is still closed, until one strongly
        consistent read shows all of them fenced. That read is what the flip
        folds: no request debits or credits a fenced shard. A sibling of an
        earlier generation is a stray: closed with the rest, never folded, and
        removed by the drain. One of a later generation is not this bucket's:
        the walk neither closes nor counts it. Only slots below the count are
        walked; a stray at or above it is left to the drain.

        The flip must fit one expression, which is checked before the first
        write: found out after it, the bucket would stay closed for good.
        """
        count = shard_raise.stored_count(root)
        if count <= 1:
            return True  # already one shard: what an earlier flip closed is drained
        generation = shard_lower.stored_generation(root)
        if not schema.collapse_fenced(root):
            self._planned_flip(entity_id, resource, root, [])
            response = await self._update_stamp(
                client,
                **shard_lower.close_root(self.table_name, root, self._now_ms()),
                ReturnValues="ALL_NEW",
            )
            root = cast(dict[str, Any], response["Attributes"])
        for _ in range(_COLLAPSE_PASSES):
            images = await self._read_slots(entity_id, resource, range(1, count))
            # A shard of a later generation is another bucket's. One of an
            # earlier generation is a stray this collapse retires: closed with
            # the rest, so a client still on that generation stops spending on
            # it, but not counted by the flip.
            retiring = [
                image
                for _, image in sorted(images.items())
                if shard_lower.stored_generation(image) <= generation
            ]
            unfenced = [image for image in retiring if not schema.collapse_fenced(image)]
            if not unfenced:
                counted = [
                    image
                    for image in retiring
                    if shard_lower.stored_generation(image) == generation
                ]
                return await self._flip_closed(
                    client, entity_id, resource, count, generation, counted
                )
            for image in unfenced:
                if await self._wait_out_raise(image):
                    return False  # a raise held a sibling: plan again from what it left
            for start in range(0, len(unfenced), shard_lower.FENCE_BATCH):
                await self._fence(client, root, unfenced[start : start + shard_lower.FENCE_BATCH])
        return False

    async def _fence(self, client: Any, root: dict[str, Any], images: list[dict[str, Any]]) -> None:
        """Close one batch of siblings behind a check of the closed shard 0 (``root``).

        A transaction conflict (a request in flight on one of the shards, or
        another transaction checking shard 0) changed nothing the batch was
        planned from: it is sent again, with full jitter. A lost condition
        raises its ``ClientError``, and the caller reads the bucket again.
        """
        batch = shard_lower.fence_batch(self.table_name, root, images, self._now_ms())
        for attempt in range(_FLIP_ATTEMPTS):
            try:
                await client.transact_write_items(TransactItems=batch)
                return
            except ClientError as e:
                conflict = _is_item_transaction_conflict(e) or _cancellation_reasons(e) == {
                    "TransactionConflict"
                }
                if not conflict or attempt == _FLIP_ATTEMPTS - 1:
                    raise
            await asyncio.sleep(random.uniform(0, 0.025 * 2**attempt))

    async def _flip_closed(
        self,
        client: Any,
        entity_id: str,
        resource: str,
        count: int,
        generation: int,
        siblings: list[dict[str, Any]],
    ) -> bool:
        """Flip a closed shard 0 whose ``siblings`` are all fenced, folding them in.

        Shard 0 is closed to admissions but still takes the writes that admit
        nothing (a lease's return or debit, a parameter sync), and the flip is
        pinned on its balances, so each attempt plans from a fresh read of it:
        one round trip between the read and the write. The siblings are
        closed and are not read again. A transaction, so the SDK re-sends it
        under one token and it lands once.

        False, with nothing written, when shard 0 is gone, open, or at
        another count or generation than the walk closed: another run flipped
        it, or the bucket was replaced, and the caller reads again. The last
        lost attempt raises its ``ClientError``.
        """
        lost = 0
        while True:
            root = await self._read_bucket_item(entity_id, resource, 0)
            if (
                root is None
                or not schema.collapse_fenced(root)
                or shard_raise.stored_count(root) != count
                or shard_lower.stored_generation(root) != generation
            ):
                return False
            flip = self._planned_flip(entity_id, resource, root, siblings)
            try:
                await client.transact_write_items(TransactItems=[{"Update": flip}])
                return True
            except ClientError as e:
                lost += 1
                if lost == _FLIP_ATTEMPTS or not _is_lost_race(e):
                    raise
            await asyncio.sleep(random.uniform(0, 0.025 * 2**lost))

    async def _drain_shards(
        self, entity_id: str, resource: str, images: list[dict[str, Any]], sgen: int
    ) -> bool:
        """Delete retired shards (``images``, as read) in one transaction with shard 0.

        A shard the flip folded (``shard_lower.folded_by``) is only deleted.
        Any other was never counted: its balance is dropped, and what its
        dripping limits owe now (``shard_lower.fold_amounts``) is debited from
        shard 0 by ``shard_lower.stray_debit`` in the same transaction as a
        delete pinned on the image the debt was read from, so a debt is
        charged once or its shard stays. Shard 0 is pinned on being the bucket
        of generation ``sgen`` at one shard (ADR-157, #859, #874).

        True when it committed. False when it lost a condition or a conflict:
        nothing was written, and the caller reads the shards again. A
        transaction that only shard 0 refused (an admission landed since the
        read) is planned again from a fresh read of shard 0 first.
        """
        client = await self._get_client()
        for attempt in range(_COLLAPSE_ATTEMPTS):
            root = await self._read_bucket_item(entity_id, resource, 0)
            if (
                root is None
                or shard_lower.stored_generation(root) != sgen
                or shard_raise.stored_count(root) != 1
            ):
                return False  # shard 0 is no longer the bucket this drain belongs to
            now_ms = self._now_ms()
            debts: dict[str, int] = {}
            deletes: list[dict[str, Any]] = []
            for image in images:
                folded = shard_lower.folded_by(image, root)
                if not folded:
                    for name, milli in shard_lower.fold_amounts(image, now_ms).items():
                        if milli < 0:
                            debts[name] = debts.get(name, 0) - milli
                deletes.append(
                    shard_lower.drain_delete(self.table_name, image, sgen, now_ms, folded=folded)
                )
            action = shard_lower.stray_debit(self.table_name, root, debts, now_ms)
            if action is None:
                # A schedule boundary since shard 0's `xi`: re-expressed first.
                await self._reexpress_item(entity_id, resource, 0, root, now_ms)
                continue
            if any(shard_lower.oversized(write) for write in (*action.values(), *deletes)):
                raise RateLimiterUnavailable(
                    "the bucket carries more limits than one collapse write can pin",
                    stack_name=self.stack_name,
                    resource=resource,
                )
            try:
                await client.transact_write_items(
                    TransactItems=[action, *({"Delete": delete} for delete in deletes)]
                )
            except ClientError as e:
                if not _is_lost_race(e):
                    raise
                reasons = e.response.get("CancellationReasons") or []
                codes = [reason.get("Code") or "None" for reason in reasons]
                if codes and codes[0] != "None" and all(code == "None" for code in codes[1:]):
                    # Only shard 0 refused: it moved under the debit.
                    await asyncio.sleep(random.uniform(0, 0.025 * 2**attempt))
                    continue
                return False
            if debts:
                self._fill_images.forget((self._namespace_id, entity_id, resource, 0))
                self._rejection_cache.forget_bucket(self._namespace_id, entity_id, resource)
            return True
        return False

    async def _finish_drain(self, client: Any, root: dict[str, Any], sgen: int) -> None:
        """Clear a finished drain's record from shard 0, so its count can be raised again.

        A stamp: conditioned on shard 0 still being the collapsed bucket, and
        a second send, or a later run's, finds nothing to remove.
        """
        try:
            await self._update_stamp(
                client,
                TableName=self.table_name,
                Key={"PK": root["PK"], "SK": root["SK"]},
                UpdateExpression="REMOVE #dc",
                ConditionExpression="attribute_exists(PK) AND #sg = :g AND #sc = :one",
                ExpressionAttributeNames={
                    "#dc": schema.BUCKET_FIELD_DRAIN_COUNT,
                    "#sg": schema.BUCKET_FIELD_SGEN,
                    "#sc": "shard_count",
                },
                ExpressionAttributeValues={":g": {"N": str(sgen)}, ":one": {"N": "1"}},
            )
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise

    async def _require_collapse_readers(self) -> None:
        """Refuse a collapse the stack's readers would undo (ADR-157, ADR-141 gate).

        One strongly consistent ``GetItem`` of the version record and the
        ``client_min_version`` ratchet at the release that introduced the
        guarded shard create, so a client without it is refused at ``open()``.

        Raises:
            VersionMismatchError: the record is missing, or its
                ``lambda_version`` is unknown or predates the release.
        """
        from .version import MIN_READER_VERSION_FOR_COLLAPSE, collapse_refusal

        await self._require_readers(MIN_READER_VERSION_FOR_COLLAPSE, collapse_refusal)

    async def _require_top_up_readers(self) -> None:
        """Refuse a quota top-up above the plan the stack's readers would clamp (ADR-149).

        The ADR-141 gate at 0.17.0: one strongly consistent ``GetItem`` of the
        version record and the ``client_min_version`` ratchet, the first time
        per repository only; a pass is remembered.

        Raises:
            VersionMismatchError: the record is missing, or its
                ``lambda_version`` is unknown or predates 0.17.0.
        """
        if self._top_up_readers_proven:
            return
        from .version import MIN_READER_VERSION_FOR_TOP_UP, top_up_refusal

        await self._require_readers(MIN_READER_VERSION_FOR_TOP_UP, top_up_refusal)
        self._top_up_readers_proven = True

    def build_bucket_operation(
        self,
        entity_id: str,
        resource: str,
        write: bucket_ops.ShardWrite,
        ttl: int | None = None,
        *,
        remove_ttl: bool = False,
    ) -> dict[str, Any]:
        """Build one shard's rf-locked reset or top-up ``Update`` (ADR-149 §4.2).

        ``ADD`` a token delta per limit (never ``SET``: a fast-path debit landing
        between the read and the write is kept), ``SET rf`` monotonic, ``vu = 0``
        to force one materialising pass that clamps anything credited in
        between, plus the grant counts, windows, applied markers and top-ups the
        plan sets and the ``tu`` / ``wtc`` it removes. Conditioned on the
        ``rf`` and ``shard_count`` read; ``tc``, ``disabled`` and the owner
        stamps are never touched, and ``ttl`` only when one is given. The
        call's operation record rides in the same transaction (:meth:`build_operation_record`).

        Tokens are positional (#634): ``#ot``/``:ot`` deltas, ``#og``/``:og``
        grant counts, ``#ow``/``:ow`` + ``#or``/``:or`` windows, ``#oa``/``:oa``
        applied markers, ``#ou``/``:ou`` top-ups, ``#ox`` / ``#oy`` removals,
        ``#on``/``:on`` the calendar quota reset counters (``b_{name}_rn``),
        ``#ottl``/``:ottl`` the ``ttl`` (epoch seconds) when one is given: a
        bucket on resource or system defaults (:meth:`_operation_ttl`), or
        ``REMOVE #ottl`` with ``remove_ttl``: an entity-level bucket (ADR-136).
        Never both: the caller passes ``ttl`` only for a defaults bucket.
        """
        names: dict[str, str] = {"#rf": schema.BUCKET_FIELD_RF, "#vu": schema.BUCKET_FIELD_VU}
        values: dict[str, Any] = {
            ":rf": {"N": str(write.written_rf)},
            ":erf": {"N": str(write.expected_rf)},
            ":vu": {"N": "0"},
        }
        set_parts = ["#rf = :rf", "#vu = :vu"]
        add_parts: list[str] = []
        remove_parts: list[str] = []
        # Never while a raise holds the item (ADR-156): its pins would break.
        guard, guard_names, guard_values = schema.raise_guard(write.written_rf)
        conditions: list[str] = [guard]
        names.update(guard_names)
        values.update(guard_values)

        def attr(name: str, field: str) -> str:
            return schema.bucket_attr(name, field)

        for i, (name, delta) in enumerate(sorted(write.deltas.items())):
            names[f"#ot{i}"] = attr(name, schema.BUCKET_FIELD_TK)
            values[f":ot{i}"] = {"N": str(delta)}
            add_parts.append(f"#ot{i} :ot{i}")
        for i, (name, count) in enumerate(sorted(write.grant_counts.items())):
            names[f"#og{i}"] = attr(name, schema.BUCKET_FIELD_GC)
            values[f":og{i}"] = {"N": str(count)}
            set_parts.append(f"#og{i} = :og{i}")
        for i, (name, (ws, rsa)) in enumerate(sorted(write.windows.items())):
            names[f"#ow{i}"] = attr(name, schema.BUCKET_FIELD_WS)
            names[f"#or{i}"] = attr(name, schema.BUCKET_FIELD_RSA)
            values[f":ow{i}"] = {"N": str(ws)}
            values[f":or{i}"] = {"N": str(rsa)}
            set_parts += [f"#ow{i} = :ow{i}", f"#or{i} = :or{i}"]
        for i, (name, applied) in enumerate(sorted(write.applied_windows.items())):
            names[f"#oa{i}"] = attr(name, schema.BUCKET_FIELD_WA)
            values[f":oa{i}"] = {"N": str(applied)}
            set_parts.append(f"#oa{i} = :oa{i}")
        for i, (name, top_up) in enumerate(sorted(write.top_ups.items())):
            names[f"#ou{i}"] = attr(name, schema.BUCKET_FIELD_TU)
            values[f":ou{i}"] = {"N": str(top_up)}
            set_parts.append(f"#ou{i} = :ou{i}")
        for i, name in enumerate(sorted(write.cleared_top_ups)):
            names[f"#ox{i}"] = attr(name, schema.BUCKET_FIELD_TU)
            remove_parts.append(f"#ox{i}")
        for i, name in enumerate(sorted(write.cleared_window_marks)):
            names[f"#oy{i}"] = attr(name, schema.BUCKET_FIELD_WTC)
            remove_parts.append(f"#oy{i}")
        for i, name in enumerate(sorted(write.reset_numbers)):
            names[f"#on{i}"] = attr(name, schema.BUCKET_FIELD_RN)
            values[f":on{i}"] = {"N": "1"}
            add_parts.append(f"#on{i} :on{i}")

        if ttl is not None:
            names["#ottl"] = "ttl"
            values[":ottl"] = {"N": str(ttl)}
            set_parts.append("#ottl = :ottl")
        elif remove_ttl:
            names["#ottl"] = "ttl"
            remove_parts.append("#ottl")

        # Fill instants (ADR-155, #820): each SET to the value planned from the
        # read, pinned on that read and the parameters it is expressed against,
        # with `xi` stamped and pinned. Exact, so nothing landing in between can
        # be kept or lost: a write that moved one fails the transaction.
        for k, (name, (value, state)) in enumerate(sorted(write.fill_sets.items())):
            names[f"#of{k}"] = attr(name, schema.BUCKET_FIELD_FI)
            values[f":of{k}"] = {"N": str(value)}
            values[f":ob{k}"] = {"N": str(state.stored_fill_instant)}
            set_parts.append(f"#of{k} = :of{k}")
            conditions.append(f"#of{k} = :ob{k}")
            for token, field, pinned in (
                ("oc", schema.BUCKET_FIELD_CP, state.capacity_milli),
                ("oe", schema.BUCKET_FIELD_RA, state.refill_amount_milli),
                ("oh", schema.BUCKET_FIELD_RP, state.refill_period_ms),
            ):
                names[f"#{token}{k}"] = attr(name, field)
                values[f":{token}{k}"] = {"N": str(pinned)}
                conditions.append(f"#{token}{k} = :{token}{k}")
        if write.expressed is not None:
            xi, read_xi = write.expressed
            names["#oxi"] = schema.BUCKET_FIELD_XI
            values[":oxi"] = {"N": str(xi)}
            set_parts.append("#oxi = :oxi")
            if read_xi is None:
                conditions.append("attribute_not_exists(#oxi)")
            else:
                values[":oxir"] = {"N": str(read_xi)}
                conditions.append("#oxi = :oxir")

        names["#osc"] = "shard_count"
        if write.shard_count_stored:
            values[":osc"] = {"N": str(write.shard_count)}
            count_condition = "#osc = :osc"
        else:
            count_condition = "attribute_not_exists(#osc)"

        expression = f"SET {', '.join(set_parts)}"
        if add_parts:
            expression += f" ADD {', '.join(add_parts)}"
        if remove_parts:
            expression += f" REMOVE {', '.join(remove_parts)}"
        return {
            "Update": {
                "TableName": self.table_name,
                "Key": {
                    "PK": {
                        "S": schema.pk_bucket(
                            self._namespace_id, entity_id, resource, write.shard_id
                        )
                    },
                    "SK": {"S": schema.sk_state()},
                },
                "UpdateExpression": expression,
                "ConditionExpression": " AND ".join(["#rf = :erf", count_condition, *conditions]),
                "ExpressionAttributeNames": names,
                "ExpressionAttributeValues": values,
            }
        }

    @clears_rejection_cache
    async def invalidate_config_cache(self) -> None:
        """Invalidate all cached config entries (ADR-122)."""
        await self._config_cache.invalidate_async()
        self._on_unavailable_cache = None

    def get_cache_stats(self) -> CacheStats:
        """Get config cache performance statistics (ADR-122)."""
        stats = self._config_cache.get_stats()
        stats.local_rejections = self._rejection_cache.local_rejections
        return stats


# Type assertion: Repository implements RepositoryProtocol
# This is verified at type-check time by mypy, not at runtime
if TYPE_CHECKING:
    from .repository_protocol import RepositoryProtocol

    _: RepositoryProtocol = cast(Repository, None)
