"""What a failed DynamoDB write was: a lost race, a throttle, or something else.

A shard raise (ADR-156) and the writers around it must tell three failures
apart (#860): another writer got there first, which is no error at all;
DynamoDB throttled the write, which clears; and anything else, which fails the
same way on every attempt and so must never be logged as the first.

The client (``Repository.raise_shards``) and the aggregator
(``processor.raise_bucket_shards``, #866) classify with the functions here, so
the two cannot drift. Pure, and vendored into the aggregator's zip: this
module imports nothing from ``zae_limiter``.

:func:`failure_codes` is what a log line may say about a failed write. The
entity id is routinely an API key and is never logged, and DynamoDB's own
text can carry it: a bucket's key is ``{ns}/BUCKET#{entity_id}#{resource}#{shard}``,
and an error message, a cancellation reason or a traceback can quote the item
(#893).
"""

from botocore.exceptions import ClientError

# The cancellation reasons that mean another writer got to the items first
# (#860). DynamoDB also cancels a transaction that can never succeed (a
# `ValidationError`, an item collection over its size limit), and those are
# not a race.
# https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_TransactWriteItems.html#API_TransactWriteItems_Errors
LOST_RACE_REASONS = frozenset({"ConditionalCheckFailed", "TransactionConflict"})
# The reasons that mean the transaction was throttled: on an on-demand table
# or index, and on a provisioned one. Not a race either, but it clears.
THROTTLE_REASONS = frozenset({"ThrottlingError", "ProvisionedThroughputExceeded"})
# DynamoDB also reports a throttle on the call itself, under these error codes.
THROTTLE_CODES = frozenset(
    {"ThrottlingException", "ProvisionedThroughputExceededException", "RequestLimitExceeded"}
)
# A single-item write that lost to an in-flight transaction (#724). A
# `TransactWriteItems` reports the same collision as a cancellation reason.
_CONFLICT_CODE = "TransactionConflictException"


def _code(error: ClientError) -> str | None:
    """The error code DynamoDB put on the call, if any."""
    code = error.response.get("Error", {}).get("Code")
    return str(code) if code else None


def cancellation_reasons(error: ClientError) -> set[str]:
    """Why a ``TransactWriteItems`` was cancelled: its distinct reason codes.

    DynamoDB gives one reason per item, with the code ``"None"`` for an item
    that had no error; those are left out. Empty for any other error, and for
    a cancellation that names no reason.
    """
    if _code(error) != "TransactionCanceledException":
        return set()
    codes = [reason.get("Code") for reason in error.response.get("CancellationReasons") or []]
    return {str(code) for code in codes if code and code != "None"}


def is_lost_race(error: ClientError) -> bool:
    """Whether a failed write lost to another writer, and to nothing else.

    True for a conflict reported on the call, and for a cancellation whose
    every reason is a lost condition or a conflict. A cancellation that gives
    no reason is unexplained, so it is not one.
    """
    if _code(error) == _CONFLICT_CODE:
        return True
    reasons = cancellation_reasons(error)
    return bool(reasons) and reasons <= LOST_RACE_REASONS


def is_throttled(error: ClientError) -> bool:
    """Whether a failed write was throttled, and failed for nothing worse.

    True for a throttle reported on the call (an ``UpdateItem`` as much as a
    ``TransactWriteItems``), and for a cancellation with a throttle among its
    reasons whose other reasons, if any, are a lost race.
    """
    if _code(error) in THROTTLE_CODES:
        return True
    reasons = cancellation_reasons(error)
    return bool(reasons & THROTTLE_REASONS) and reasons <= THROTTLE_REASONS | LOST_RACE_REASONS


def was_resent(error: ClientError) -> bool:
    """Whether the SDK sent the request more than once before this answer (#731).

    A stamp keeps the SDK's retries, so a failed condition on a request that
    was re-sent may be failing on what an earlier send of the same request
    wrote, not on another writer's change.
    """
    return int(error.response.get("ResponseMetadata", {}).get("RetryAttempts", 0)) > 0


def failure_codes(error: BaseException) -> str:
    """What failed, for a log line: the error's type and DynamoDB's codes.

    Never its message or a traceback: the text is DynamoDB's own, and a
    cancellation reason can carry the item, whose key holds the entity id.
    """
    if not isinstance(error, ClientError):
        return type(error).__name__
    reasons = cancellation_reasons(error)
    return f"ClientError {_code(error) or 'Unknown'}" + (
        f" [{', '.join(sorted(reasons))}]" if reasons else ""
    )
