"""Main RateLimiter implementation."""

import asyncio
import contextlib
import logging
import random
import warnings
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from .repository_protocol import RepositoryProtocol, SpeculativeResult

from .bucket import (
    adopt_fill_instant,
    adopt_schedule,
    apply_consume,
    calculate_available,
    credit_back,
    declared_statuses,
    express_created,
    settle,
    try_consume,
    under_item_schedule,
    window_end_in_force,
    would_refill_satisfy,
)
from .config_cache import ConfigSource
from .exceptions import (
    IAM_DOCS_URL,
    PermissionDenied,
    RateLimiterUnavailable,
    RateLimitExceeded,
    ResourceDisabled,
    ValidationError,
    VersionMismatchError,
)
from .fill_instant import WriteBudget
from .lease import (
    _CONTENTION_RETRY_AFTER_S,
    BypassLostError,
    FillInstantLostError,
    Lease,
    LeaseEntry,
    OwnerStampLostError,
    PeriodNotAppliedError,
    QuotaMoveLostError,
    SeedNotAppliedError,
    ShardGuardLostError,
    _contention_rejection,
    _is_transaction_conflict,
    _stamp_deadline,
    check_amounts,
    credit_ceilings,
    credit_image,
    known_generation,
    read_off_another_generation,
    settle_rejected_siblings,
    write_credit,
)
from .models import (
    AuditEvent,
    Availability,
    BucketState,
    Entity,
    EntityCapacity,
    Limit,
    LimiterInfo,
    LimitStatus,
    OnUnavailableAction,
    QuotaDonorDebit,
    QuotaGrant,
    ResourceCapacity,
    StackOptions,
    UsageSnapshot,
    UsageSummary,
    effective_cascade,
    quota_grant_is_current,
    validate_identifier,
    validate_resource,
)
from .repository import (
    Repository,
    _access_denied_in,
    _callers_errors_set_aside,
    _first_refused,
    _handled_errors,
    _overflow_in,
    _refusal_in,
    landed_debits,
)
from .repository_protocol import QuotaPlanLostError, SpeculativeFailureReason
from .schedule import (
    effective_params,
    next_boundary,
    prev_reset_edge,
    retry_after_with_schedule,
)
from .schema import DEFAULT_RESOURCE, WCU_LIMIT_NAME
from .write_errors import failure_codes as _failure_codes

_UNSET: Any = object()  # sentinel for detecting explicitly-passed deprecated params

logger = logging.getLogger(__name__)

#: The two :data:`~.config_cache.ConfigSource` members that mean "the entity's
#: own configuration": the per-resource level and the entity-wide ``_default_``
#: level (ADR-136).
_ENTITY_CONFIG_SOURCES: frozenset[str] = frozenset({"entity", "entity_default"})

#: Who decides a limit's soft-ness on one slow pass (#467, ADR-151). See
#: ``RateLimiter._soft_authority``.
_SOFT_FROM_OVERRIDE = "override"
_SOFT_FROM_CONFIG = "config"
_SOFT_FROM_ITEM = "item"
#: The most resources one ``acquire()`` may debit: the primary plus ``also``
#: (ADR-148). Each resource is at most two bucket items in the slow path's one
#: ``TransactWriteItems`` (its own and a cascade parent's), so 16 leaves room
#: under DynamoDB's 100-item limit for ADR-145 donor debits.
MAX_ACQUIRE_RESOURCES = 16

#: DynamoDB's ``TransactWriteItems`` item limit. A multi-resource slow path
#: whose plan would exceed it is re-planned without quota moves (ADR-148).
_MAX_TRANSACT_ITEMS = 100

#: A parent shard the fast path hands the slow path: ``(parent_id, shard)``,
#: the parent the fast path wrote to and the shard it found missing or a wcu
#: doubling added. The parent travels with the shard because after a move
#: (ADR-150) the slow path can read another parent from META, and a shard of
#: the old parent means nothing there.
_ParentHint = tuple[str, int]

#: One resource the multi-resource fast path could not settle, with the hints
#: it hands the slow path: ``(resource, consume, shard, shard_count,
#: parent_hint)`` — see :meth:`RateLimiter._try_speculative_acquire`.
_SlowPart = tuple[str, dict[str, int], int | None, int | None, _ParentHint | None]


def _commits_when_rejected(entries: list[LeaseEntry]) -> bool:
    """Whether a rejected pass still writes, with nothing consumed (``_commit_rejected_moves``).

    An ADR-145 quota move, which must not be lost, or a shard created empty
    (ADR-156), which must exist to refill.
    """
    return any(entry._donor_debit is not None or entry._created_empty for entry in entries)


def _is_custom_config(config_source: str | None) -> bool:
    """Whether limits from ``config_source`` are the entity's own (ADR-136).

    Decides bucket TTL: a bucket whose limits resolve from **either** entity
    level is custom and must persist indefinitely; only the resource and system
    levels (and an explicit ``limits`` override) leave it ephemeral, which is
    also how those levels propagate parameter changes, since they do not fan
    out. Kept in one place so the call sites cannot drift apart again (#489).
    """
    return config_source in _ENTITY_CONFIG_SOURCES


def _speculative_entries(
    result: "SpeculativeResult", consume: dict[str, int], *, owner: bool
) -> list[LeaseEntry]:
    """The lease entries of one speculative write that landed, from its ``ALL_NEW``.

    Keyed on membership in ``consume``, not on the amount. An estimate of 0 is
    legitimate ("this limit is in play, I'll reconcile the cost afterwards")
    and still needs a ``LeaseEntry``, or every later adjust()/consume()/
    release() against it is a silent no-op. A limit the caller never named
    stays out, which also keeps the reserved ``wcu`` infrastructure limit
    (carried in ``result.buckets`` but never in ``consume``) out of the lease.

    ``owner`` says the write was the acquiring entity's own, whose entries
    carry its item's cascade stamps; a parent's, debited by its child's
    acquire, carry none. Each entry records whether its soft debit is known
    to have landed, so one that is not never counts toward what a refund may
    send to another shard after a raise (#857).
    """
    return [
        LeaseEntry(
            entity_id=state.entity_id,
            resource=state.resource,
            limit=Limit.from_bucket_state(state),
            state=state,
            consumed=consume[state.limit_name],
            _shard_id=result.shard_id,
            _cascade=result.cascade if owner else False,
            _parent_id=result.parent_id if owner else None,
            _bypass=result.bypassed,
            _debit_lost=state.limit_name in result.soft_debits_lost,
        )
        for state in result.buckets
        if state.limit_name in consume
    ]


def _item_overrules_debited_parent(result: "SpeculativeResult") -> bool:
    """Whether the child's item says the warm path's parent write was wrong.

    The warm parallel path debits the parent the entity cache guessed. The
    child's own item is the authority on both whether this resource cascades
    (ADR-146) and to which parent (ADR-150): when its stamp is a policy and it
    either does not cascade or names a different parent from the one debited,
    that debit must be refunded.
    """
    if not result.stamp_is_policy:
        return False
    if not (result.cascade and result.parent_id):
        return True
    return result.debited_parent_id is not None and result.debited_parent_id != result.parent_id


def _waived_against_override(lease: "Lease", limits: "list[Limit] | None") -> bool:
    """A fast-path admission a hard ``limits=`` override forbids (#467, review F1).

    The fast path waives a limit's balance on the item's live soft stamp, which
    config wrote; an override is not config, so it cannot take part in that
    decision. Under the balance condition a successful debit always leaves
    ``tk >= 0``, so a limit the override declares hard sitting below zero after
    the write — on the child or a cascade parent, bypass aside — was admitted
    only by the stamp. Free to tell: the lease's states are the write's
    ``ALL_NEW`` image.
    """
    hard = {limit.name for limit in limits or () if not limit.soft}
    return any(
        entry.limit.name in hard and not entry._bypass and entry.state.tokens_milli < 0
        for entry in lease.entries
    )


def _failed_only_on_its_stamp(result: "SpeculativeResult", consume: dict[str, int]) -> bool:
    """Whether a speculative failure image shows the request would have fit.

    The write lost a condition other than its balances: in practice a
    ``vu = 0`` that only trims (#679's credit clamp, or the param sync),
    which the repository classifies as exhausted so a rejection stays one
    write. The bucket needs a slow pass on **this** shard to clear the stamp;
    another shard cannot do it.

    A declared limit's balance is judged exactly as the repository's failure
    classification judges it (:meth:`BucketState.fast_path_short`): a soft
    limit or a bypassed bucket is admitted on its stamp, so a soft limit in
    debt cannot have failed the write (#741 review).
    """
    if not result.old_buckets:
        return False
    for bucket in result.old_buckets:
        if bucket.limit_name == WCU_LIMIT_NAME:
            if bucket.tokens_milli < 1000:
                return False
        elif bucket.fast_path_short(consume.get(bucket.limit_name, 0)):
            return False
    names = {b.limit_name for b in result.old_buckets}
    return all(name in names for name in consume)


def _slow_path_needs_this_parent_shard(
    parent_result: "SpeculativeResult", consume: dict[str, int]
) -> bool:
    """Whether the slow path must use the parent shard the fast path wrote to.

    A shard the fast path found **missing** is created where it looked
    (issue #474). A shard whose ``vu`` closed its fast path — a closed window
    (``SCHEDULE_BOUNDARY``) or a trimming ``vu = 0`` read as exhausted — is
    re-materialised there (#741): the stamp is per shard (#680's credit clamp,
    a session-window fan-out), and only a slow pass on that shard clears it.
    For a cron boundary every shard crossed at once, so pinning the drawn
    shard, itself a uniform draw, costs nothing either.

    An **exhausted** shard is never pinned: every shard holds its own share
    and ADR-134 re-picks on every call, so a re-draw can admit where the drawn
    shard could not — and pinning a wcu-exhausted one would send the slow
    path's writes straight back onto the hot partition.
    """
    reason = parent_result.failure_reason
    if reason in (
        SpeculativeFailureReason.BUCKET_MISSING,
        SpeculativeFailureReason.SCHEDULE_BOUNDARY,
    ):
        return True
    return (
        parent_result.shard_count > 1
        and reason == SpeculativeFailureReason.APP_LIMIT_EXHAUSTED
        and _failed_only_on_its_stamp(parent_result, consume)
    )


def _reader_window_end(limit: Limit, bucket: BucketState) -> int | None:
    """When a read-only view should treat ``bucket``'s duration window as over (ADR-139).

    The item's ``ws`` paired with the **later** of two lengths: the resolved
    config's ``reset_after`` and the item's own ``rsa``. The two disagree only
    after an operator changes a resource- or system-level ``reset_after``,
    which never fans out (#271/#296), and in either direction the later end is
    the one ``acquire()`` is actually still enforcing:

    - **Lengthened** (item short, config long): the slow path pairs ``ws``
      with the config length — ``_do_acquire`` overwrites the item's ``rsa``
      before ``_open_window_if_elapsed`` reads it — so the window runs to the
      config end.
    - **Shortened** (item long, config short): the item's ``vu`` was stamped
      from the old, longer end, so the fast path keeps rejecting until it.
      Reporting the shorter config end would show "restored" while the next
      ``acquire()`` still fast-rejects — the display contradicting the
      limiter, which is the thing :meth:`RateLimiter.check_availability`
      exists to prevent.

    Erring late costs a display that says "not yet" slightly too long; erring
    early promises tokens that are not there. ``None`` for a bucket with no
    window.
    """
    if bucket.window_start_ms is None:
        return None
    ends = [
        bucket.window_start_ms + seconds * 1000
        for seconds in (limit.reset_after_seconds, bucket.reset_after_seconds)
        if seconds is not None
    ]
    return max(ends) if ends else None


class OnUnavailable(Enum):
    """Behavior when DynamoDB is unavailable."""

    ALLOW = "allow"  # Allow requests
    BLOCK = "block"  # Block requests


def _undecided_rejection(
    buckets: "list[BucketState] | None", consume: dict[str, int], now_ms: int
) -> RateLimitExceeded:
    """The contended 429 for a request the fill-instant writes left undecided (ADR-154).

    One status per declared limit on the images it holds, none exceeded, each
    waiting ``_CONTENTION_RETRY_AFTER_S`` (#724): the request was overtaken,
    not short. Nothing it asked for is debited.
    """
    statuses = [
        replace(status, exceeded=False, retry_after_seconds=_CONTENTION_RETRY_AFTER_S)
        for status in declared_statuses(buckets or [], consume, now_ms)
    ]
    return RateLimitExceeded(statuses, contended=True)


class RateLimiter:
    """
    Async rate limiter backed by DynamoDB.

    Implements token bucket algorithm with support for:
    - Multiple limits per entity/resource
    - Two-level hierarchy (parent/child entities)
    - Cascade mode (consume from entity + parent)
    - Stored limit configs
    - Usage analytics

    Example (new API - preferred):
        from zae_limiter import RateLimiter, Repository, StackOptions

        repo = Repository(
            name="my-app",
            region="us-east-1",
            stack_options=StackOptions(),
        )
        limiter = RateLimiter(repository=repo)

    Example (old API - deprecated):
        limiter = RateLimiter(
            name="my-app",
            region="us-east-1",
            stack_options=StackOptions(),
        )
    """

    def __init__(
        self,
        # New API (preferred)
        repository: "RepositoryProtocol | None" = None,
        # Old API (deprecated in v0.5.0, removed in v1.0.0)
        name: str | None = None,
        region: str | None = None,
        endpoint_url: str | None = None,
        stack_options: StackOptions | None = None,
        # Deprecated business logic config (now on Repository)
        on_unavailable: "OnUnavailable | Any" = _UNSET,
        auto_update: "bool | Any" = _UNSET,
        bucket_ttl_refill_multiplier: "int | Any" = _UNSET,
        # Business logic config (not deprecated)
        speculative_writes: bool = True,
    ) -> None:
        """
        Initialize the rate limiter.

        Args:
            repository: Repository instance (new API, preferred).
                Pass a Repository or any RepositoryProtocol implementation.
            name: DEPRECATED. Use ``Repository(name=...)`` instead.
            region: DEPRECATED. Use ``Repository(region=...)`` instead.
            endpoint_url: DEPRECATED. Use ``Repository(endpoint_url=...)`` instead.
            stack_options: DEPRECATED. Use ``Repository(stack_options=...)`` instead.
            on_unavailable: DEPRECATED. Use ``set_system_defaults(on_unavailable=...)``
                or pass ``on_unavailable=`` to ``acquire()`` instead.
            auto_update: DEPRECATED. Use ``Repository.builder(...).auto_update().build()``
                instead.
            bucket_ttl_refill_multiplier: DEPRECATED. Use
                ``Repository.builder(...).bucket_ttl_multiplier().build()`` instead.
            speculative_writes: Enable speculative UpdateItem fast path.
                When True, acquire() tries a speculative write first, falling
                back to the full read-write path only when needed.

        Raises:
            ValueError: If both repository and name/region/endpoint_url/stack_options
                are provided.
        """
        from .naming import normalize_name

        # Emit deprecation warnings for deprecated params
        if on_unavailable is not _UNSET:
            warnings.warn(
                "on_unavailable constructor parameter is deprecated. "
                "Use set_system_defaults(on_unavailable=...) or "
                "acquire(on_unavailable=...) instead. "
                "This will be removed in v1.0.0.",
                DeprecationWarning,
                stacklevel=2,
            )
        if auto_update is not _UNSET:
            warnings.warn(
                "auto_update constructor parameter is deprecated. "
                "Use Repository.builder(...).auto_update(True).build() instead. "
                "This will be removed in v1.0.0.",
                DeprecationWarning,
                stacklevel=2,
            )
        if bucket_ttl_refill_multiplier is not _UNSET:
            warnings.warn(
                "bucket_ttl_refill_multiplier constructor parameter is deprecated. "
                "Use Repository.builder(...).bucket_ttl_multiplier(7).build() instead. "
                "This will be removed in v1.0.0.",
                DeprecationWarning,
                stacklevel=2,
            )

        # Check for conflicting parameters
        old_params_provided = any(
            p is not None for p in (name, region, endpoint_url, stack_options)
        )

        if repository is not None and old_params_provided:
            raise ValueError(
                "Cannot specify both 'repository' and 'name'/'region'/'endpoint_url'/"
                "'stack_options'. Use Repository(...) to configure data access."
            )

        if repository is not None:
            # New API: use provided repository
            self._repository = repository
        elif old_params_provided:
            # Old API: emit deprecation warning
            warnings.warn(
                "Passing name/region/endpoint_url/stack_options directly to "
                "RateLimiter is deprecated. Use Repository(...) instead. "
                "This will be removed in v1.0.0.",
                DeprecationWarning,
                stacklevel=2,
            )
            effective_name = name if name is not None else "limiter"
            self._repository = Repository(
                name=normalize_name(effective_name),
                region=region,
                endpoint_url=endpoint_url,
                stack_options=stack_options,
            )
        else:
            # No-args constructor: backward compatible but deprecated
            warnings.warn(
                "RateLimiter() without a repository argument is deprecated. "
                "Use RateLimiter(repository=Repository(...)) instead. "
                "This will be removed in v1.0.0.",
                DeprecationWarning,
                stacklevel=2,
            )
            self._repository = Repository(name=normalize_name("limiter"))

        # Forward deprecated business-logic params to the internally-created repo
        if repository is None:
            assert isinstance(self._repository, Repository)
            repo = self._repository
            if bucket_ttl_refill_multiplier is not _UNSET:
                repo._bucket_ttl_refill_multiplier = bucket_ttl_refill_multiplier
            if on_unavailable is not _UNSET:
                repo._on_unavailable_cache = on_unavailable.value

        self._initialized = False

        # Speculative writes fast path (issue #315)
        self._speculative_writes = speculative_writes

    @property
    def name(self) -> str:
        """DEPRECATED. Use ``repository.stack_name`` instead."""
        warnings.warn(
            "RateLimiter.name is deprecated. "
            "Use repository.stack_name instead. "
            "This will be removed in v1.0.0.",
            DeprecationWarning,
            stacklevel=2,
        )
        return self._repository.stack_name

    @property
    def stack_name(self) -> str:
        """DEPRECATED. Use ``repository.stack_name`` instead."""
        warnings.warn(
            "RateLimiter.stack_name is deprecated. "
            "Use repository.stack_name instead. "
            "This will be removed in v1.0.0.",
            DeprecationWarning,
            stacklevel=2,
        )
        return self._repository.stack_name

    @property
    def table_name(self) -> str:
        """DEPRECATED. Use ``repository.stack_name`` instead."""
        warnings.warn(
            "RateLimiter.table_name is deprecated. "
            "Use repository.stack_name instead. "
            "This will be removed in v1.0.0.",
            DeprecationWarning,
            stacklevel=2,
        )
        return self._repository.stack_name

    @staticmethod
    def _datetime_to_iso(dt: datetime) -> str:
        """Convert datetime to ISO 8601 UTC string.

        Handles both timezone-aware and naive datetimes:
        - Timezone-aware: Converted to UTC, formatted as ISO 8601
        - Naive: Assumed to be UTC, formatted with 'Z' suffix

        Args:
            dt: Datetime to convert

        Returns:
            ISO 8601 formatted UTC timestamp (e.g., "2024-01-01T14:00:00Z")
        """
        from datetime import UTC

        if dt.tzinfo is not None:
            # Convert to UTC if timezone-aware
            utc_dt = dt.astimezone(UTC)
            return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        else:
            # Assume naive datetime is UTC
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    @classmethod
    async def list_deployed(
        cls,
        region: str | None = None,
        endpoint_url: str | None = None,
    ) -> list[LimiterInfo]:
        """
        List all deployed rate limiter instances in a region.

        This is a class method that discovers existing deployments without
        requiring an initialized RateLimiter instance. It queries CloudFormation
        for stacks tagged with ``ManagedBy=zae-limiter``.

        Args:
            region: AWS region (default: use boto3 defaults)
            endpoint_url: CloudFormation endpoint (for LocalStack)

        Returns:
            List of LimiterInfo objects describing deployed instances.
            Sorted by user-friendly name. Excludes deleted stacks.

        Example:
            # Discover all limiters in us-east-1
            limiters = await RateLimiter.list_deployed(region="us-east-1")
            for limiter in limiters:
                if limiter.is_healthy:
                    print(f"✓ {limiter.user_name}: {limiter.version}")
                elif limiter.is_failed:
                    print(f"✗ {limiter.user_name}: {limiter.stack_status}")

        Raises:
            ClientError: If CloudFormation API call fails
        """
        from .infra.discovery import InfrastructureDiscovery

        async with InfrastructureDiscovery(region=region, endpoint_url=endpoint_url) as discovery:
            return await discovery.list_limiters()

    async def _ensure_initialized(self) -> None:
        """Ensure infrastructure exists."""
        if self._initialized:
            return

        # If repository was built via builder, infra already handled
        if getattr(self._repository, "_builder_initialized", False):
            self._initialized = True
            return

        # Repository owns infrastructure config - it will no-op if not configured
        await self._repository.ensure_infrastructure()

        self._initialized = True

    async def close(self) -> None:
        """Close the underlying connections."""
        await self._repository.close()

    async def __aenter__(self) -> "RateLimiter":
        await self._ensure_initialized()
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()

    async def is_available(self, timeout: float = 1.0) -> bool:
        """
        Check if the rate limiter backend (DynamoDB) is reachable.

        Performs a lightweight health check without requiring initialization.
        This method never raises exceptions - it returns False on any error.

        Args:
            timeout: Maximum time in seconds to wait for response (default: 1.0)

        Returns:
            True if DynamoDB table is reachable, False otherwise.

        Example:
            limiter = RateLimiter(name="my-app", region="us-east-1")
            if await limiter.is_available():
                async with limiter.acquire(...) as lease:
                    ...
            else:
                # Handle degraded mode
                pass
        """
        try:
            return await asyncio.wait_for(self._repository.ping(), timeout=timeout)
        except (TimeoutError, Exception):
            return False

    # -------------------------------------------------------------------------
    # Entity management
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
            name: Human-readable name (defaults to entity_id)
            parent_id: Parent entity ID (None for root/project entities)
            cascade: If True, acquire() will also consume from parent entity
            metadata: Additional metadata to store
            principal: Caller identity for audit logging (optional)

        Returns:
            The created Entity

        Raises:
            EntityExistsError: If entity already exists
        """
        await self._ensure_initialized()
        return await self._repository.create_entity(
            entity_id=entity_id,
            name=name,
            parent_id=parent_id,
            cascade=cascade,
            metadata=metadata,
            principal=principal,
        )

    async def get_entity(self, entity_id: str) -> Entity | None:
        """Get an entity by ID."""
        await self._ensure_initialized()
        return await self._repository.get_entity(entity_id)

    async def delete_entity(
        self,
        entity_id: str,
        principal: str | None = None,
    ) -> None:
        """
        Delete an entity and all its related data.

        Args:
            entity_id: ID of the entity to delete
            principal: Caller identity for audit logging (optional)

        Raises:
            RateLimiterUnavailable: DynamoDB kept some deletes unprocessed
                after the retries. What was deleted is audited, and calling
                ``delete_entity`` again finishes the rest.
        """
        await self._ensure_initialized()
        await self._repository.delete_entity(entity_id, principal=principal)

    async def get_children(self, parent_id: str) -> list[Entity]:
        """Get all children of a parent entity."""
        await self._ensure_initialized()
        return await self._repository.get_children(parent_id)

    async def set_parent(
        self,
        entity_id: str,
        parent_id: str | None,
        *,
        principal: str | None = None,
    ) -> int:
        """
        Move an entity to a new parent, or to no parent (ADR-150).

        Takes effect on the next acquire in every process: the entity's bucket
        items are restamped, and a process whose cache still names the old
        parent learns the new one from the item on its next call, refunding
        the old parent. Consumption already charged to the old parent, including
        by leases open across the move, stays there. Whether the entity debits
        the new parent follows its cascade policy (ADR-146) or its own
        ``cascade`` flag, which a move does not change.

        Args:
            entity_id: Entity to move.
            parent_id: The new parent, which must exist, or None for no parent.
            principal: Caller identity for audit logging (optional).

        Returns:
            Number of bucket items restamped.

        Raises:
            ValidationError: The move would make the entity its own ancestor.
            EntityNotFoundError: The entity or the new parent does not exist.
            VersionMismatchError: The stack's Lambdas predate parent moves.
            FanoutIncomplete: The move landed but restamping stopped part-way;
                repeating the call finishes it.
        """
        await self._ensure_initialized()
        return await self._repository.set_parent(entity_id, parent_id, principal=principal)

    async def get_audit_events(
        self,
        entity_id: str,
        limit: int = 100,
        start_event_id: str | None = None,
    ) -> list[AuditEvent]:
        """
        Get audit events for an entity.

        Retrieves security audit events logged for administrative operations
        on the specified entity, ordered by most recent first.

        Args:
            entity_id: ID of the entity to query
            limit: Maximum number of events to return (default: 100)
            start_event_id: Event ID to start after (for pagination)

        Returns:
            List of AuditEvent objects, ordered by most recent first

        Example:
            events = await limiter.get_audit_events("proj-1")
            for event in events:
                print(f"{event.timestamp}: {event.action} by {event.principal}")
        """
        await self._ensure_initialized()
        return await self._repository.get_audit_events(
            entity_id=entity_id,
            limit=limit,
            start_event_id=start_event_id,
        )

    # -------------------------------------------------------------------------
    # Usage snapshots
    # -------------------------------------------------------------------------

    async def get_usage_snapshots(
        self,
        entity_id: str | None = None,
        resource: str | None = None,
        window_type: str | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        limit: int = 100,
        next_key: dict[str, Any] | None = None,
    ) -> tuple[list[UsageSnapshot], dict[str, Any] | None]:
        """
        Query usage snapshots for historical consumption data.

        Usage snapshots are created by the aggregator Lambda from DynamoDB
        stream events. They track token consumption per entity/resource
        within time windows (hourly, daily).

        Supports two query modes:
        1. Entity-scoped: Provide entity_id (optionally with resource filter)
        2. Resource-scoped: Provide resource to query across all entities

        Args:
            entity_id: Entity to query (uses primary key)
            resource: Resource name filter (required if entity_id is None)
            window_type: Filter by window type ("hourly", "daily")
            start_time: Filter snapshots >= this timestamp
            end_time: Filter snapshots <= this timestamp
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

        Example:
            # Get hourly snapshots for an entity
            snapshots, cursor = await limiter.get_usage_snapshots(
                entity_id="user-123",
                resource="gpt-4",
                window_type="hourly",
                start_time=datetime(2024, 1, 1),
                end_time=datetime(2024, 1, 31),
            )
            for snap in snapshots:
                print(f"{snap.window_start}: {snap.counters}")

            # Paginate through results
            while cursor:
                more, cursor = await limiter.get_usage_snapshots(
                    entity_id="user-123",
                    next_key=cursor,
                )
        """
        await self._ensure_initialized()

        # Convert datetime to ISO strings for repository
        # Note: Naive datetimes are assumed to be UTC
        start_str = self._datetime_to_iso(start_time) if start_time else None
        end_str = self._datetime_to_iso(end_time) if end_time else None

        return await self._repository.get_usage_snapshots(
            entity_id=entity_id,
            resource=resource,
            window_type=window_type,
            start_time=start_str,
            end_time=end_str,
            limit=limit,
            next_key=next_key,
        )

    async def get_usage_summary(
        self,
        entity_id: str | None = None,
        resource: str | None = None,
        window_type: str | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
    ) -> UsageSummary:
        """
        Get aggregated usage summary across multiple snapshots.

        Fetches all matching snapshots and computes total and average
        consumption statistics. Useful for billing, reporting, and
        capacity planning.

        Args:
            entity_id: Entity to query
            resource: Resource name filter (required if entity_id is None)
            window_type: Filter by window type ("hourly", "daily")
            start_time: Filter snapshots >= this timestamp
            end_time: Filter snapshots <= this timestamp

        Returns:
            UsageSummary with total and average consumption per limit type

        Raises:
            ValueError: If neither entity_id nor resource is provided

        Example:
            summary = await limiter.get_usage_summary(
                entity_id="user-123",
                resource="gpt-4",
                window_type="hourly",
                start_time=datetime(2024, 1, 1),
                end_time=datetime(2024, 1, 31),
            )
            print(f"Total tokens: {summary.total.get('tpm', 0)}")
            print(f"Average per hour: {summary.average.get('tpm', 0.0):.1f}")
            print(f"Snapshots: {summary.snapshot_count}")
        """
        await self._ensure_initialized()

        # Convert datetime to ISO strings for repository
        # Note: Naive datetimes are assumed to be UTC
        start_str = self._datetime_to_iso(start_time) if start_time else None
        end_str = self._datetime_to_iso(end_time) if end_time else None

        return await self._repository.get_usage_summary(
            entity_id=entity_id,
            resource=resource,
            window_type=window_type,
            start_time=start_str,
            end_time=end_str,
        )

    # -------------------------------------------------------------------------
    # Rate limiting
    # -------------------------------------------------------------------------

    @asynccontextmanager
    async def acquire(
        self,
        entity_id: str,
        resource: str,
        consume: dict[str, int],
        limits: list[Limit] | None = None,
        use_stored_limits: bool = False,
        on_unavailable: OnUnavailable | None = None,
        *,
        also: dict[str, dict[str, int]] | None = None,
    ) -> AsyncIterator[Lease]:
        """
        Acquire rate limit capacity.

        Limits are resolved automatically from stored config using four-tier
        hierarchy: Entity > Entity Default > Resource > System. Pass ``limits`` to override.

        Cascade behavior is controlled by the entity's ``cascade`` flag, set at
        entity creation time via ``create_entity(cascade=True)``. When enabled,
        acquire() automatically consumes from both the entity and its parent.

        Several resources can be debited in one acquire, all or none
        (ADR-148): name the extra ones in ``also``. Each resolves its own
        limits, ``disabled`` flag, cascade policy, shards and quota grants
        exactly as a single-resource acquire does. When any resource is
        rejected, disabled or unavailable, every debit the acquire wrote is
        refunded before the exception reaches the caller. The yielded lease
        covers every resource: its own ``adjust()``, ``consume()``,
        ``release()`` and ``consumed`` act on ``resource``, and
        ``lease.resource(name)`` reaches each of the others.

        Args:
            entity_id: Entity to acquire capacity for
            resource: Resource being accessed (e.g., "gpt-4")
            consume: Amounts to consume by limit name, each >= 0 (return
                capacity with ``lease.release()``)
            limits: Override stored config with explicit limits (optional).
                Cannot be combined with ``also``.
            use_stored_limits: DEPRECATED - limits are now always resolved from
                stored config. This parameter will be removed in v1.0.
            on_unavailable: Override default on_unavailable behavior
            also: Further resources to debit in the same acquire, mapping each
                resource name to its amounts by limit name (optional). At most
                ``MAX_ACQUIRE_RESOURCES - 1`` entries, none naming
                ``resource``.

        Yields:
            Lease for managing additional consumption

        An ``Exception`` raised in the block rolls the lease back. A
        cancellation (``asyncio.CancelledError``; ``KeyboardInterrupt`` or
        gevent's ``Timeout`` in the sync API) is not one (#869): arriving
        before the lease is yielded, the debits known to have landed are
        returned, best effort (a write still in flight may land and is not);
        arriving inside the block, the consumption stays, nothing is written
        at the exit and the lease is closed, since work cancelled midway has
        probably used its tokens already.

        Raises:
            RateLimitExceeded: If any limit would be exceeded. With ``also``,
                carries a status for every declared limit of every resource
                the decision evaluated, each tagged with its resource.
            ResourceDisabled: If the resource — or, with ``also``, any of the
                resources — is disabled. Outranks ``RateLimitExceeded``.
            RateLimiterUnavailable: If DynamoDB unavailable and BLOCK; and,
                under every mode, if a computed fill instant would leave
                DynamoDB's exact integer range (#824), as for an IAM denial.
            ValidationError: If no limits configured at any level, an amount
                in ``consume`` or ``also`` is negative or above
                ``MAX_TOKENS`` (10**15, before any I/O, #824), or ``also`` is
                invalid (a bad or repeated resource name, too many resources,
                or combined with ``limits``)
            VersionMismatchError: If ``limits`` carries a ``reset_after`` limit
                and the stack's Lambdas predate it (#638). Never subject to
                ``on_unavailable``.
        """
        # What the caller is handling as it calls (an `except` block around
        # this acquire) is not the limiter's own error (#891). Read before
        # anything is raised or handled here.
        outside = _handled_errors()
        degraded = False

        # Before any I/O: a bad `also` is the caller's error (ADR-148).
        parts = self._acquire_parts(resource, consume, limits, also)

        await self._ensure_initialized()

        # Deprecation warning for use_stored_limits
        if use_stored_limits:
            warnings.warn(
                "use_stored_limits is deprecated and will be removed in v1.0. "
                "Limits are now always resolved from stored config (Entity > Resource > System). "
                "Pass limits parameter as override if needed.",
                DeprecationWarning,
                stacklevel=2,
            )

        # Resolve on_unavailable mode
        mode = await self._resolve_on_unavailable(on_unavailable)

        # Acquire the lease (this may fail due to rate limit or infrastructure)
        try:
            # The caller's own errors are set aside for the admission only,
            # never across the `yield` below (#891).
            with _callers_errors_set_aside(outside):
                # #638: an override carrying `reset_after` is written onto the
                # bucket by the slow path, where a pre-v0.15 aggregator over-admits
                # it. The pre-check is here, not in the backend, so a backend is
                # only asked when an override actually carries one — getattr,
                # because the override is caller input not yet validated. Inside
                # the `try` so a failed version read is a backend error like any
                # other (RateLimiterUnavailable, or a degraded lease that writes
                # nothing under ALLOW); a refusal itself is re-raised below.
                if limits is not None and any(
                    getattr(limit, "reset_after", None) is not None for limit in limits
                ):
                    await self._repository.require_reset_after_readers(limits)

                # Several resources, all or none (ADR-148): arrives committed, and
                # refunded whole if anything failed.
                if len(parts) > 1:
                    lease = await self._acquire_resources(entity_id, parts)
                else:
                    lease = await self._admit_one(entity_id, resource, consume, limits)

                # Write initial consumption to DynamoDB before yielding (Issue
                # #309). No-op for speculative leases (already committed by
                # UpdateItem). Inside this `try` so a backend error from the
                # slow path's commit surfaces exactly as one from the fast path
                # does -- `RateLimiterUnavailable`, or a degraded lease under
                # ALLOW -- rather than as a raw `ClientError` that bypasses
                # `on_unavailable` (#634). The commit is a single write, so a
                # failure that DynamoDB answered wrote nothing. One it did not
                # answer may have landed (#731): the lease is dropped without a
                # refund either way, since refunding a debit that did not land
                # would mint tokens. Its consumption-only retry still raises
                # `RateLimitExceeded`, which the clause below passes through.
                # A slow-path lease arrives committed already (`_slow_acquire`);
                # this is then a no-op.
                await lease._commit_initial()
        except (
            RateLimitExceeded,
            ValidationError,
            ResourceDisabled,
            VersionMismatchError,
            Warning,
        ):
            # `Warning`: under warnings-as-errors (-W error, or a
            # simplefilter("error")) the FutureWarnings this module emits
            # (Issue #455) are raised as exceptions. They are the caller's
            # signal, not a backend outage, and must never be turned into
            # RateLimiterUnavailable or swallowed by a degraded lease.
            raise
        except Exception as e:
            with _callers_errors_set_aside(outside):
                self._raise_unless_allowed(e, mode, entity_id, resource)
            degraded = True

        # Not kept for the life of the lease, which can outlive the caller's
        # `except` block: the caller's error holds its traceback and frames.
        # The no-op lease is yielded out here for the same reason: inside the
        # handler above, the backend's error would stay alive with it, and
        # the caller's error behind that.
        outside.clear()
        if degraded:
            # `degraded` exempts it from declared-scope validation (Issue
            # #455): it has no entries by design.
            yield Lease(repository=self._repository, degraded=True)
            return

        # Lease committed - manage the context. The lease-level methods act on
        # the primary resource; the others through `lease.resource()`.
        lease._bind_resources(tuple(name for name, _amounts in parts))

        async def admit(target: str, amounts: dict[str, int]) -> Lease | None:
            """A `consume()` call (ADR-153, #822): admitted as `acquire()` admits."""
            override = limits if target == resource else None
            # As in `acquire()`: what the caller of `consume()` is handling
            # is not this call's error (#891).
            with _callers_errors_set_aside(_handled_errors()):
                try:
                    inner = await self._admit_one(entity_id, target, amounts, override)
                    await inner._commit_initial()
                    return inner
                except (
                    RateLimitExceeded,
                    ValidationError,
                    ResourceDisabled,
                    VersionMismatchError,
                    Warning,
                ):
                    raise
                except Exception as e:
                    self._raise_unless_allowed(e, mode, entity_id, target)
                    return None

        lease._admit = admit
        try:
            yield lease
            await lease._commit_adjustments()
        except Exception:
            await lease._rollback()
            raise
        except BaseException:
            # A cancellation inside the block keeps its consumption and writes
            # nothing (#869); the lease is closed all the same.
            lease._close_keeping_consumption()
            raise

    async def _admit_one(
        self,
        entity_id: str,
        resource: str,
        consume: dict[str, int],
        limits: list[Limit] | None,
    ) -> Lease:
        """One resource's request admitted: the speculative write, else the slow path.

        Shared by ``acquire()`` and a lease's ``consume()`` (#822). The lease
        it returns is committed (a speculative write) or ready to commit.
        """
        lease: Lease | None = None
        # Shard the fast path selected, and the shard_count it observed on
        # the failure image; the slow path must read and create that same
        # shard, sized by that count, rather than draw again from a cache
        # a failed speculative write never updates (issue #439).
        slow_path_shard: int | None = None
        slow_path_shard_count: int | None = None
        slow_path_parent_shard: _ParentHint | None = None

        # Try speculative fast path first (issue #315). Not when a `limits=`
        # override declares a soft limit this request consumes (#467,
        # review D11): an override is not config, so no bucket carries its
        # stamp, and the fast path — child and cascade parent — would read
        # that limit hard and reject on it. The slow path trusts the
        # override for every entity it plans.
        if self._speculative_writes and not any(
            limit.soft and limit.name in consume for limit in limits or ()
        ):
            (
                lease,
                slow_path_shard,
                slow_path_shard_count,
                slow_path_parent_shard,
            ) = await self._try_speculative_acquire(
                entity_id=entity_id,
                resource=resource,
                consume=consume,
                use_rejection_cache=limits is None,
                overridden=limits is not None,
            )
            if lease is not None and _waived_against_override(lease, limits):
                # The other half of D11 (review F1): the write was admitted
                # on a config soft stamp for a limit this override declares
                # hard. Refund it and let the slow path, which trusts the
                # override, decide.
                await lease._rollback()
                lease, slow_path_shard, slow_path_shard_count = None, None, None
                slow_path_parent_shard = None

        # Fall back to slow path if speculative didn't succeed
        if lease is None:
            lease = await self._slow_acquire(
                entity_id=entity_id,
                resource=resource,
                limits_override=limits,
                consume=consume,
                shard_id=slow_path_shard,
                shard_count=slow_path_shard_count,
                parent_hint=slow_path_parent_shard,
            )
        return lease

    def _raise_unless_allowed(
        self, error: Exception, mode: OnUnavailable, entity_id: str, resource: str
    ) -> None:
        """Map a backend error: raise it as the caller sees it, or return under ALLOW."""
        # A missing IAM permission is not an outage (#751): it never heals,
        # and the denied write is the one that would create the bucket, so
        # ALLOW would admit every later call with no limit, silently. It is
        # raised under every mode, before ALLOW can degrade.
        # A value past DynamoDB's exact integer range (ADR-154, #824) is not
        # an outage either: it never heals, and ALLOW would admit unlimited.
        overflow = _overflow_in(error)
        if overflow is not None:
            raise RateLimiterUnavailable(
                f"{overflow} -- refused under every on_unavailable mode",
                cause=error,
                stack_name=self._repository.stack_name,
                entity_id=entity_id,
                resource=resource,
            ) from error
        denied = _access_denied_in(error)
        if denied is not None:
            message = denied.response.get("Error", {}).get("Message") or str(denied)
            raise PermissionDenied(
                f"{message} -- acquire() needs the IAM actions listed at {IAM_DOCS_URL}",
                cause=error,
                stack_name=self._repository.stack_name,
                entity_id=entity_id,
                resource=resource,
            ) from error
        if mode != OnUnavailable.ALLOW:
            raise RateLimiterUnavailable(
                str(error),
                cause=error,
                stack_name=self._repository.stack_name,
                entity_id=entity_id,
                resource=resource,
            ) from error

    async def _try_speculative_acquire(
        self,
        entity_id: str,
        resource: str,
        consume: dict[str, int],
        use_rejection_cache: bool = True,
        prechecked: tuple[frozenset[int], frozenset[int]] | None = None,
        write_budget: WriteBudget | None = None,
        *,
        overridden: bool,
    ) -> tuple[Lease | None, int, int | None, _ParentHint | None]:
        """Try the speculative fast path for acquire (issue #315).

        Repository checks its own entity cache (issue #318) and issues
        parallel child+parent UpdateItems when cache hit + cascade.

        Returns:
            ``(lease, shard_id, shard_count)``. ``lease`` is the pre-committed
            Lease when the speculative write succeeded, or None when the slow
            path is needed (refill would help, bucket missing, or config
            changed). ``shard_id`` is the child shard the slow path must then
            target: the shard that reported ``BUCKET_MISSING``, one whose
            ``vu`` closed its fast path (``SCHEDULE_BOUNDARY``, or a write that
            failed only on a trimming ``vu = 0``, #741) — the drawn shard or a
            probed one — or a brand-new shard after wcu-driven doubling;
            ``shard_count`` is the count
            observed on the failure image (or after the bump), which the slow
            path must use to size and stamp a shard it creates — a failed
            speculative write never updates the entity cache (issue #439).
            The fourth element is the parent shard the slow path should target
            (:data:`_ParentHint`), or None; see
            :func:`_slow_path_needs_this_parent_shard` for which parent shards
            are pinned. All three are meaningless when
            ``lease`` is not None.

        ``use_rejection_cache`` is False when the caller passed ``limits=``:
        the cached states describe the stored parameters, not an override.
        ``prechecked`` is the ``(avoid, avoid_parent)`` answer of
        :meth:`_rejection_precheck` taken by the caller, which then skips it.
        ``write_budget`` is a multi-resource acquire's shared budget for the
        fill-instant writes (ADR-154), passed on only when given.
        ``overridden`` is True when the caller passed ``limits=``: a cascade
        parent the fast path could not debit is then left to the full slow
        path, the only one that plans the parent from the override (#886).
        Required, so that no route into the fast path can leave it out.

        Raises:
            RateLimitExceeded: If the bucket is truly exhausted (refill
                wouldn't help). Saves 1 RCU vs the slow path; raised with no
                DynamoDB call at all when the rejection cache already shows
                every shard short (ADR-147).
        """
        now_ms = self._repository._now_ms()

        # Shards the last state seen says cannot fit this request (ADR-147).
        # Raises here, with no write, when that is every shard. A
        # multi-resource acquire checks every resource before any write and
        # hands the answer in as `prechecked` (ADR-148).
        avoid: frozenset[int] = frozenset()
        avoid_parent: frozenset[int] = frozenset()
        if prechecked is not None:
            avoid, avoid_parent = prechecked
        elif use_rejection_cache:
            avoid, avoid_parent = await self._rejection_precheck(
                entity_id, resource, consume, now_ms
            )

        # Repository handles cache check and parallel writes (issue #318).
        # The steering arguments go only to a repository whose cache produced
        # them, so a backend without a rejection cache never receives them.
        # Each set is passed only when non-empty, so a repository that predates
        # one of them (a subclass, a test double) keeps working.
        steering: dict[str, Any] = {}
        if avoid:
            steering["avoid_shards"] = avoid
        if avoid_parent:
            steering["avoid_shards"] = avoid
            steering["avoid_parent_shards"] = avoid_parent
        if write_budget is not None:
            steering["write_budget"] = write_budget
        result = await self._speculative_write(
            entity_id,
            resource,
            consume,
            return_soft_of=entity_id if overridden else None,
            now_ms=now_ms,
            **steering,
        )

        if not result.success:
            # A parent shard the fast path found MISSING pins the slow path, so
            # it is created where the fast path looked (issue #474), and so
            # does one whose `vu` closed its fast path, so the stamp is cleared
            # where it is (#741). An exhausted one must not: see
            # `_slow_path_needs_this_parent_shard`.
            #
            # The hint names the parent the fast path wrote to — the cached one
            # on the warm path, which a move can make differ from the parent
            # the slow path reads from META (ADR-150).
            written_parent = result.debited_parent_id or result.parent_id
            parent_hint = (
                (written_parent, result.parent_result.shard_id)
                if result.parent_result is not None
                and written_parent is not None
                and _slow_path_needs_this_parent_shard(result.parent_result, consume)
                else None
            )

            # Child failed — check if parent was also tried (parallel path)
            if result.parent_result is not None and result.parent_result.success:
                debited = result.debited_parent_id or result.parent_id
                assert debited is not None  # set by repository cache path
                await self._compensate_speculative(
                    debited,
                    resource,
                    consume,
                    result.parent_result.shard_id,
                    result.parent_result.buckets,
                    bypassed=result.parent_result.bypassed,
                )

            # Disabled: no shard retry or doubling can help (ADR-125).
            if result.failure_reason == SpeculativeFailureReason.DISABLED:
                raise ResourceDisabled(entity_id=entity_id, resource=resource, level="bucket")

            # The parallel cascade path issues both writes at once, so both can
            # fail — and a disabled parent has to outrank whatever the child
            # failed on. Falling through with the child's reason reports
            # RateLimitExceeded, whose retry_after_seconds invites a retry that
            # will hit the same disabled parent every time. Nothing was consumed
            # from the child here (its conditional write failed too), so unlike
            # the parent-succeeded branch above there is nothing to compensate.
            # Only when the child cascades on this resource (ADR-146): the
            # parallel write followed the cache's guess, and a child whose own
            # stamp says it does not cascade is not answerable to that parent.
            # Nor to one it has been moved away from (ADR-150): the parallel
            # write went to the cached parent, and when the item names another
            # one this falls through to the child's own failure.
            if (
                result.cascade
                and result.parent_result is not None
                and result.parent_result.failure_reason == SpeculativeFailureReason.DISABLED
                and result.debited_parent_id in (None, result.parent_id)
            ):
                assert result.parent_id is not None  # set by repository cache path
                raise ResourceDisabled(
                    entity_id=result.parent_id, resource=resource, level="bucket"
                )

            # The fill-instant writes kept being overtaken until the request's
            # write budget ran out (ADR-154, Theorem 3(c)): answered as
            # contended (#724), never by the slow path, which would only meet
            # the same contention under a lock. Nothing was debited here; a
            # parent the parallel write debited was compensated above.
            if result.failure_reason == SpeculativeFailureReason.UNDECIDED:
                raise _undecided_rejection(result.old_buckets, consume, now_ms)

            # Shard doubling: if wcu exhausted, double shard_count and update
            # cache — but only once the acquire is going to proceed, exactly as
            # the cascade parent path does (issue #474, `_handle_nested_parent_
            # failure`). `BOTH_EXHAUSTED` means a declared limit is drained too,
            # so this may be on its way to a RateLimitExceeded; doubling there
            # is a pure side effect (nothing creates or reads the shard it hands
            # back) and one doubling per rejection walks an entity sitting at
            # its limit to MAX_SHARD_COUNT, shrinking every shard's share for
            # good (issue #480). A plain `WCU_EXHAUSTED` passes the gate by
            # construction — `consume` never names wcu, so the declared limits
            # are all satisfiable — which keeps the GHSA-76rv mitigation and
            # ADR-133's wcu-refill route intact: see
            # `test_wcu_exhaustion_with_room_to_admit_still_doubles` and
            # `test_exhausted_wcu_that_would_refill_does_not_double`.
            if result.failure_reason in (
                SpeculativeFailureReason.WCU_EXHAUSTED,
                SpeculativeFailureReason.BOTH_EXHAUSTED,
            ):
                self._check_speculative_failure(result, consume, now_ms)
                new_shard, new_count = await self._shard_after_wcu_exhaustion(
                    entity_id, resource, result, now_ms
                )
                return None, new_shard, new_count, parent_hint

            # A sharded bucket whose write failed only on its stamp (a trimming
            # `vu = 0`: #679's credit clamp, or the param sync) needs the
            # slow path on this same shard, the only pass that clears it. The
            # retry below would send it elsewhere, and the stamped shard would
            # keep failing every fast-path write that draws it.
            if (
                result.shard_count > 1
                and result.failure_reason == SpeculativeFailureReason.APP_LIMIT_EXHAUSTED
                and _failed_only_on_its_stamp(result, consume)
            ):
                return None, result.shard_id, result.shard_count, parent_hint

            # Shard retry: if multi-shard and app limit exhausted, try another shard
            if (
                result.shard_count > 1
                and result.failure_reason == SpeculativeFailureReason.APP_LIMIT_EXHAUSTED
            ):
                if result.cascade:
                    # A speculative retry is a child-only write: accepting its
                    # lease would admit the child past the parent's limit (the
                    # parent's parallel debit was compensated above, or never
                    # attempted). Fast-reject from the child's image when a
                    # refill would not help (0 reads, as for any other
                    # exhausted bucket); otherwise hand an untried shard to the
                    # slow path, which commits child + parent in one transaction.
                    self._check_speculative_failure(result, consume, now_ms)
                    untried = [s for s in range(result.shard_count) if s != result.shard_id]
                    roomy = [s for s in untried if s not in avoid]
                    return None, random.choice(roomy or untried), result.shard_count, parent_hint
                retry_result, slow_path_shard = await self._retry_on_other_shard(
                    entity_id,
                    resource,
                    consume,
                    ttl_seconds=None,
                    result=result,
                    now_ms=now_ms,
                    avoid=avoid,
                )
                if retry_result is not None:
                    return retry_result, result.shard_id, result.shard_count, parent_hint
                if slow_path_shard is not None:
                    # A probed shard the fast path could not settle: one the
                    # entity is entitled to but that does not exist yet (issue
                    # #439), or one past its schedule boundary (#222). Either
                    # way the slow path goes there rather than fast-rejecting
                    # on the drained shard's balance.
                    return None, slow_path_shard, result.shard_count, parent_hint

            self._check_speculative_failure(result, consume, now_ms)
            # BUCKET_MISSING has no image to read a shard_count from; let the
            # slow path fall back to the entity cache in that case.
            # CONTENTION (#724) has no image either.
            observed_count = (
                None
                if result.failure_reason
                in (SpeculativeFailureReason.BUCKET_MISSING, SpeculativeFailureReason.CONTENTION)
                else result.shard_count
            )
            return None, result.shard_id, observed_count, parent_hint

        # Child succeeded — build entries from ALL_NEW
        entries = _speculative_entries(result, consume, owner=True)

        # The child's own item overrules the cache (ADR-146): the parallel path
        # debited the parent on the cache's guess, but this resource's policy,
        # stamped on the item, says it does not cascade. Refund the parent and
        # keep a child-only lease. Once per (process, entity, resource): the
        # write just taught the cache the item's policy.
        #
        # The item also overrules the cache on WHICH parent (ADR-150): after a
        # move, a process whose cache predates it debited the old parent. That
        # debit is refunded too, and the parent the item names is debited by
        # the sequential write below, which is the cold path's. Once per
        # (process, entity): the write just taught the cache the item's parent.
        #
        # Only a stamp carrying `parent_id` or a parent generation is a policy:
        # the owner stamp always writes both. `cascade=False` with neither is a
        # bucket an older version created for a parent from its child's view
        # (#684); trusting it would stop the cascade, so the cache's answer
        # stands, as before.
        if result.parent_result is not None and _item_overrules_debited_parent(result):
            parent_result = result.parent_result
            if parent_result.success and parent_result.buckets:
                try:
                    await self._compensate_speculative(
                        parent_result.buckets[0].entity_id,
                        resource,
                        consume,
                        parent_result.shard_id,
                        parent_result.buckets,
                        bypassed=parent_result.bypassed,
                    )
                except BaseException:
                    # Cancelled while the parent's refund was in flight (#869):
                    # that refund is left as it is, sent once, and the child's
                    # debit, which landed, goes back.
                    await self._refund_fast_debit(
                        entity_id, resource, consume, result, return_soft=overridden
                    )
                    raise
            result.parent_result = None
            # Refunded: from here on the only parent this call can debit is
            # the item's. Every later use (the parent-only acquire, a disabled
            # parent's 403, a wcu doubling) must name it, never the old one.
            result.debited_parent_id = None

        # Handle parent result from parallel path (issue #318)
        if result.parent_result is not None:
            if result.parent_result.success:
                entries.extend(_speculative_entries(result.parent_result, consume, owner=False))
            else:
                # The parent shard the fast path judged (or the new one a wcu
                # doubling added) is where the slow path must look: a missing
                # shard is created there, and an existing one is debited there.
                nested, parent_hint = await self._handle_nested_parent_failure(
                    entity_id, resource, consume, result, now_ms, overridden=overridden
                )
                return nested, result.shard_id, result.shard_count, parent_hint
        elif result.cascade and result.parent_id:
            # Cache miss cascade — sequential parent speculative. One item, the
            # parent's: an explicit shard (the parent's own count, #474) routes
            # to the single-item write, which never cascades. Without it the
            # call ran its own cascade check on the PARENT's cache entry and
            # also debited the grandparent, outside this lease — never
            # reconciled, never refunded. The grandparent is the parent's own
            # acquires' business.
            parent_id = result.parent_id
            try:
                parent_result = await self._speculative_write(
                    parent_id,
                    resource,
                    consume,
                    shard_id=self._repository.select_shard(parent_id, resource)[0],
                    now_ms=now_ms,
                )
            except BaseException:
                # The child's write has landed (#870): give its tokens back
                # before the parent's error, or a cancellation that arrived
                # during its write (#869), propagates. The parent's own
                # outcome is unknown, so it gets no refund (#731).
                await self._refund_fast_debit(
                    entity_id, resource, consume, result, return_soft=overridden
                )
                raise

            if parent_result.success:
                entries.extend(_speculative_entries(parent_result, consume, owner=False))
            else:
                # Identical handling to the warm parallel path, which is what
                # `_handle_nested_parent_failure` is: the first acquire of an
                # entity is just as able to find the parent's shard missing or
                # hot, and it must spread, hint and compensate the same way
                # (issue #474). The nested result is the contract that handler
                # reads, so hand the sequential one over on the same field.
                result.parent_result = parent_result
                nested, parent_hint = await self._handle_nested_parent_failure(
                    entity_id, resource, consume, result, now_ms, overridden=overridden
                )
                return nested, result.shard_id, result.shard_count, parent_hint

        # Build pre-committed lease
        lease = Lease(
            repository=self._repository,
            entries=entries,
        )
        lease._initial_committed = True
        for entry in entries:
            entry._initial_consumed = entry.consumed
        return lease, result.shard_id, result.shard_count, None

    async def _rejection_precheck(
        self,
        entity_id: str,
        resource: str,
        consume: dict[str, int],
        now_ms: int,
    ) -> tuple[frozenset[int], frozenset[int]]:
        """Consult the rejection cache for one resource before any write (ADR-147).

        Returns:
            ``(avoid, avoid_parent)``: the child shards and the parent shards
            the last state seen says cannot fit ``consume``.

        Raises:
            RateLimitExceeded: With no DynamoDB call, when the cache already
                knows the server would reject.
        """
        try:
            avoid = frozenset(self._known_short_shards(entity_id, resource, consume, now_ms)[0])
        except RateLimitExceeded:
            # A local rejection does no I/O, so without this a caller that
            # retries a 429 at once never hands control back: every other
            # task on the event loop (or thread, or greenlet) stalls until
            # the cached state expires (#704: 2 of ~200 ticks, 1 s gaps).
            await asyncio.sleep(0)
            raise
        avoid_parent = frozenset(
            self._known_short_parent_shards(entity_id, resource, consume, now_ms)
        )
        return avoid, avoid_parent

    async def _handle_nested_parent_failure(
        self,
        entity_id: str,
        resource: str,
        consume: dict[str, int],
        result: "SpeculativeResult",
        now_ms: int,
        *,
        overridden: bool,
    ) -> tuple[Lease | None, _ParentHint | None]:
        """Handle parent failure from nested SpeculativeResult (issue #318).

        Child succeeded speculatively (result.success=True).
        Parent failed (result.parent_result.success=False).
        Decides whether to compensate child and fall back, try parent-only
        slow path, or fast-reject. A request carrying a ``limits=`` override
        (``overridden``) never takes the parent-only slow path (#886): its
        child is refunded and the full slow path plans both. Every refund of
        such a request's child returns a soft-stamped limit's debit too, when
        it landed (#890).

        Returns:
            ``(lease, parent_hint)``. ``lease`` is set when the parent-only
            slow path succeeded, None when the full slow path is needed.
            ``parent_hint`` is the parent shard the slow path must target, with
            the parent it belongs to (:data:`_ParentHint`) — one the
            speculative write found MISSING, one whose ``vu`` closed its fast
            path (``SCHEDULE_BOUNDARY``, or a failure only on a trimming
            ``vu = 0``, #741), or the brand-new shard a wcu-driven doubling
            added — and None when the slow path is free to draw its own, which
            it must be for an exhausted shard (issue #474).

        Raises:
            RateLimitExceeded: If parent is truly exhausted.
        """
        assert result.parent_result is not None  # caller checks this
        # The parent the nested write went to: on the warm path the cached one
        # (ADR-150), which the item names too unless the caller refunded it.
        parent_id = result.debited_parent_id or result.parent_id
        assert parent_id is not None  # set by repository cache path
        parent_result = result.parent_result
        parent_shard = parent_result.shard_id
        parent_shard_count = parent_result.shard_count
        # Same rule as the child-failure branch: a MISSING parent shard, or
        # one whose `vu` closed its fast path, pins the slow path to it; an
        # exhausted one does not (`_slow_path_needs_this_parent_shard`). A wcu
        # bump below replaces this with the shard the doubling added, which
        # nothing else will create.
        parent_hint: _ParentHint | None = (
            (parent_id, parent_shard)
            if _slow_path_needs_this_parent_shard(parent_result, consume)
            else None
        )

        async def refund_child() -> None:
            """Return what the child's fast-path write debited."""
            # An override enforces every limit it lets the fast path debit
            # (review D11), whatever the item's soft stamp says: a debit
            # left on one is a second charge once the slow path debits it,
            # or a charge for a request that is rejected.
            await self._refund_fast_debit(
                entity_id, resource, consume, result, return_soft=overridden
            )

        # Disabled wins over every other classification: no refill or slow-path
        # retry can help (ADR-125). The child's speculatively consumed tokens
        # must be returned before the exception propagates.
        if parent_result.failure_reason == SpeculativeFailureReason.DISABLED:
            await refund_child()
            raise ResourceDisabled(entity_id=parent_id, resource=resource, level="bucket")

        # A parent still undecided when the budget ran out (ADR-154) refunds
        # the child, as any failed parent write does (ADR-146), and the
        # request is answered as contended (#724).
        if parent_result.failure_reason == SpeculativeFailureReason.UNDECIDED:
            await refund_child()
            raise _undecided_rejection(
                [*result.buckets, *(parent_result.old_buckets or [])], consume, now_ms
            )

        # A closed schedule window on the parent is not a rejection either
        # (#222 §2.1), and unlike the child path there is no shared helper to
        # short-circuit: the `would_refill_satisfy` gate below would judge the
        # parent against parameters that no longer apply and raise
        # RateLimitExceeded on a window that may have just been widened. Take
        # the same route a parent image this path cannot use already takes —
        # give the child's tokens back and hand the whole acquire to the slow
        # path, which re-materialises parent and child together. The parent
        # shard is pinned (`parent_hint` above): a cron boundary is crossed by
        # every shard at once, but a `vu = 0` is stamped on one shard (#680's
        # credit clamp, a session-window fan-out), and only a slow pass on
        # that shard clears it (#741). The drawn shard was a uniform draw, so
        # pinning it concentrates nothing.
        if parent_result.failure_reason is SpeculativeFailureReason.SCHEDULE_BOUNDARY:
            await refund_child()
            return None, parent_hint

        if parent_result.old_buckets is None:
            await refund_child()
            return None, parent_hint

        parent_names = {b.limit_name for b in parent_result.old_buckets}
        if not all(name in parent_names for name in consume):
            await refund_child()
            return None, parent_hint

        would_help, parent_statuses = would_refill_satisfy(
            parent_result.old_buckets, consume, now_ms
        )
        if not would_help:
            await refund_child()
            child_statuses = declared_statuses(result.buckets, consume, now_ms)
            raise RateLimitExceeded(child_statuses + parent_statuses)

        # Only now that the acquire is going to proceed may the parent's wcu
        # exhaustion spread it, exactly as the child path spreads a hot child
        # (issue #474) — nothing bumped the parent before, so a high-fanout
        # parent never left shard 0. Doubling above the `would_help` gate would
        # be a pure side effect: the shard it hands back is never created or
        # read, and one doubling per rejection walks a parent sitting at its
        # limit to MAX_SHARD_COUNT, shrinking every shard's share for good.
        if parent_result.failure_reason in (
            SpeculativeFailureReason.WCU_EXHAUSTED,
            SpeculativeFailureReason.BOTH_EXHAUSTED,
        ):
            try:
                parent_shard, parent_shard_count = await self._shard_after_wcu_exhaustion(
                    parent_id, resource, parent_result, now_ms
                )
            except BaseException:
                # The raise or doubling failed, with an error acquire() refuses
                # under every mode (#868), or was cancelled (#869), and the
                # child is already debited (#865): give its tokens back before
                # the error propagates.
                await refund_child()
                raise
            if parent_shard != parent_result.shard_id:
                # The doubling drew from range(old_count, new_count), so this
                # shard does not exist yet: a parent-only attempt could only
                # resolve limits, read a miss and return None. Hand the child
                # straight to the full slow path, which creates it.
                await refund_child()
                return None, (parent_id, parent_shard)

        if overridden:
            # The parent-only attempt plans the parent from its stored config,
            # never from a `limits=` override (#886): a limit only the override
            # declares was not debited on the parent, and a parent with no
            # stored config failed the request with a ValidationError. The full
            # slow path plans child and parent from the override.
            await refund_child()
            return None, parent_hint

        # Refill would help — build child entries for parent-only slow path
        entries = _speculative_entries(result, consume, owner=True)

        try:
            parent_lease = await self._try_parent_only_acquire(
                parent_id,
                resource,
                consume,
                entries,
                parent_shard,
                parent_shard_count,
            )
        except BaseException:
            # A cancellation too (#869): the request was never admitted.
            await refund_child()
            raise

        if parent_lease is not None:
            return parent_lease, parent_hint

        await refund_child()
        return None, parent_hint

    async def _shard_after_wcu_exhaustion(
        self,
        entity_id: str,
        resource: str,
        result: "SpeculativeResult",
        now_ms: int,
    ) -> tuple[int, int]:
        """Pick the shard to fall back to after a ``wcu`` exhaustion.

        Used for the child and, since issue #474, for a cascade parent as well:
        a hot cascade parent has to spread off its shard exactly like a hot
        child, or every one of its children keeps hammering the same partition.

        A raise or doubling that fails does not decide the request (#868): it
        is logged as an error and the slow path gets the shard it has. Since
        #860 a raise fails for good on anything but a lost race or a throttle,
        and out of ``acquire()`` that read as an outage: ALLOW admitted on a
        degraded lease, which debits nothing, and BLOCK refused a bucket that
        still works.

        Returns:
            ``(shard_id, shard_count)`` for the slow path — the same shard when
            the exhaustion is not a hot partition or the split failed,
            otherwise one of the shards the doubling just added, with the new
            count.

        Raises:
            Exception: Only a failed split ``acquire()`` refuses under every
                mode: an IAM denial (#751) or a fill-instant overflow (#824).
                Neither heals, so neither is left to the slow path.
        """
        # An exhausted wcu whose refill would already restore it is not a hot
        # partition — nobody refills wcu on the fast path, and without the
        # aggregator nobody refills it at all. Take the slow path on this shard
        # (it refills wcu, ADR-133) rather than doubling toward
        # MAX_SHARD_COUNT on a stale balance.
        wcu_state = next(
            (b for b in result.old_buckets or [] if b.limit_name == WCU_LIMIT_NAME),
            None,
        )
        if wcu_state is not None and try_consume(wcu_state, 1, now_ms).success:
            return result.shard_id, result.shard_count
        if wcu_state is not None and not self._wcu_shard_is_hot(
            entity_id, resource, result.shard_id, wcu_state
        ):
            return result.shard_id, result.shard_count
        # A bucket holding a dripping limit is raised whole, its balance moved
        # into the shards it creates (ADR-156); any other keeps ADR-133's lazy
        # doubling. A backend without the raise doubles.
        raise_shards = getattr(self._repository, "raise_shards", None)
        try:
            if raise_shards is not None and any(
                b.limit_name != WCU_LIMIT_NAME and b.is_dripping_state
                for b in result.old_buckets or []
            ):
                new_count = await raise_shards(entity_id, resource, result.shard_count)
            else:
                new_count = await self._repository.bump_shard_count(
                    entity_id, resource, result.shard_count
                )
        except Exception as error:
            if _refusal_in(error) is not None:
                raise
            # Never the entity id: it is routinely an API key.
            logger.error(
                "shard split for resource=%s failed (%s); "
                "the request is decided on the shard it has",
                resource,
                _failure_codes(error),
            )
            return result.shard_id, result.shard_count
        # Send the slow path to a shard that is not the hot one: one of the
        # shards the doubling just added — created by the raise, or by the
        # slow path itself (issue #439). Both return the winner's count when
        # another writer raised first, so this range is new either way; only a
        # raise that gave up or a vanished shard 0 leaves nothing to add.
        if new_count > result.shard_count:
            return random.randrange(result.shard_count, new_count), new_count
        return result.shard_id, new_count

    def _wcu_shard_is_hot(
        self, entity_id: str, resource: str, shard_id: int, wcu_state: BucketState
    ) -> bool:
        """Whether a shard whose ``wcu`` reads spent is really taking too many writes (#848).

        A ``wcu`` fill instant runs 1 ms past the clock of whoever wrote last,
        and its whole range is one second, so a request whose clock reading
        lags that write by a second (another host's clock, or this request
        stalled while a concurrent one landed) reads it spent, and no reading
        of the fill instant can tell that from a hot shard: one request a
        minute walked a bucket to 32 shards. The shard's admitted-write counter
        moves with no clock, so the split needs it to show writes arriving
        near the partition's ceiling, timed on this process's own monotonic
        clock (``FillImageCache.is_wcu_hot``). Until that can be measured the
        request takes the slow path on its shard, which neither debits nor
        rejects on ``wcu``. A ``wcu`` still stored as ``tk`` (an item written
        before v0.18), or a backend without the image cache, keeps the
        balance's verdict.
        """
        images = getattr(self._repository, "_fill_images", None)
        if wcu_state.fill_instant is None or images is None:
            return True
        key = (self._repository.namespace_id, entity_id, resource, shard_id)
        return bool(images.is_wcu_hot(key, wcu_state.total_consumed_milli))

    def _shortfall(
        self,
        cache: Any,
        namespace_id: str,
        entity_id: str,
        resource: str,
        consume: dict[str, int],
        now_ms: int,
    ) -> tuple[dict[int, list[LimitStatus]], dict[int, list[LimitStatus]], int]:
        """Project one bucket's cached shards to now (ADR-147).

        Each cached state is projected by ``would_refill_satisfy``, the same
        arithmetic a speculative failure's fast rejection uses, so a shard
        counts as short exactly when a write to it would come back as a fast
        rejection had nothing else touched it since. A state that lacks a
        declared limit is unknown (the slow path seeds it, #633), and only
        declared limits count, so a ``wcu``-only shortfall is never one.

        Returns:
            ``(short, statuses, shard_count)``: the statuses of each short
            shard, the statuses of every shard that could be judged, and the
            shard count — the larger of the entity cache's and the counts the
            cached states carry, so a cold or stale entity cache never makes
            the shards we know about look like all of them (decision 4).
        """
        views = cache.views(namespace_id, entity_id, resource, now_ms)
        if not views:
            return {}, {}, 1
        _, shard_count = self._repository.select_shard(entity_id, resource)
        shard_count = max(
            [shard_count] + [b.shard_count for buckets in views.values() for b in buckets]
        )
        short: dict[int, list[LimitStatus]] = {}
        judged: dict[int, list[LimitStatus]] = {}
        for shard, buckets in views.items():
            if shard >= shard_count:
                continue
            names = {b.limit_name for b in buckets}
            if not all(name in names for name in consume):
                continue
            fits, statuses = would_refill_satisfy(buckets, consume, now_ms)
            judged[shard] = statuses
            if not fits:
                short[shard] = statuses
        return short, judged, shard_count

    @staticmethod
    def _soonest(by_shard: dict[int, list[LimitStatus]]) -> list[LimitStatus]:
        """The statuses of the shard that fits soonest."""
        return min(
            by_shard.values(),
            key=lambda st: max((s.retry_after_seconds for s in st), default=0.0),
        )

    def _cached_parent(
        self, cache: Any, namespace_id: str, entity_id: str, resource: str, now_ms: int
    ) -> str | None:
        """The parent this child's **own trusted** cached state cascades to (ADR-147 phase 2).

        Only a cached state inside the age cap counts. Neither the entity-wide
        flag in ``_entity_cache`` (another resource's policy can supply it,
        ADR-146) nor ``_cascade_cache`` (never expired or cleared) may decide
        it: a policy changed elsewhere would then be believed with no bound,
        and since a local rejection writes nothing, nothing would relearn it
        (phase-2 review). A child known disabled has no parent here.
        """
        parent_id = cache.parent_of(namespace_id, entity_id, resource, now_ms)
        return str(parent_id) if parent_id else None

    def _known_short_shards(
        self,
        entity_id: str,
        resource: str,
        consume: dict[str, int],
        now_ms: int,
    ) -> tuple[set[int], int]:
        """Shards the last state seen says cannot fit ``consume`` now (ADR-147).

        Raises ``RateLimitExceeded`` with no DynamoDB call when the server's
        answer is already known to be a rejection:

        - every shard of the bucket is known short, and the bucket does not
          cascade — or it does and a trusted parent state shows the parent is
          not disabled, since a disabled parent's 403 outranks the child's 429
          (phase 2, decision 3). Reports the child shard that fits soonest;
        - the bucket cascades (learned from its own stamp) and every shard of
          the parent is known short (decision 2). Reports the child's statuses,
          when it has a cached state, then the parent shard that fits soonest.

        The cache only ever rejects: a shard not known short is written to.

        Returns:
            ``(short_shards, shard_count)`` for the child.
        """
        cache = getattr(self._repository, "_rejection_cache", None)
        if cache is None or not cache.enabled:
            return set(), 1
        namespace_id = getattr(self._repository, "_namespace_id", None)
        if namespace_id is None:
            return set(), 1
        short, judged, shard_count = self._shortfall(
            cache, namespace_id, entity_id, resource, consume, now_ms
        )
        parent_id = self._cached_parent(cache, namespace_id, entity_id, resource, now_ms)
        if (
            short
            and len(short) == shard_count
            and (
                parent_id is None
                # Known not disabled: a trusted enabled state, and no cached
                # shard of any age stamped disabled — a disable that stopped
                # part-way leaves shards the server would answer with 403.
                or (
                    cache.views(namespace_id, parent_id, resource, now_ms)
                    and not cache.known_disabled(namespace_id, parent_id, resource)
                )
            )
        ):
            cache.record_local_rejection()
            raise RateLimitExceeded(self._soonest(short))
        if parent_id is not None:
            parent_short, _, parent_count = self._shortfall(
                cache, namespace_id, parent_id, resource, consume, now_ms
            )
            if parent_short and len(parent_short) == parent_count:
                cache.record_local_rejection()
                child = self._soonest(judged) if judged else []
                raise RateLimitExceeded(child + self._soonest(parent_short))
        return set(short), shard_count

    def _known_short_parent_shards(
        self,
        entity_id: str,
        resource: str,
        consume: dict[str, int],
        now_ms: int,
    ) -> set[int]:
        """Parent shards known short, for steering the parallel parent write.

        Empty unless this child's own bucket says it cascades (decision 1).
        """
        cache = getattr(self._repository, "_rejection_cache", None)
        namespace_id = getattr(self._repository, "_namespace_id", None)
        if cache is None or not cache.enabled or namespace_id is None:
            return set()
        parent_id = self._cached_parent(cache, namespace_id, entity_id, resource, now_ms)
        if parent_id is None:
            return set()
        parent_short, _, _ = self._shortfall(
            cache, namespace_id, parent_id, resource, consume, now_ms
        )
        return set(parent_short)

    async def _speculative_write(
        self,
        entity_id: str,
        resource: str,
        consume: dict[str, int],
        *,
        return_soft_of: str | None = None,
        **options: Any,
    ) -> "SpeculativeResult":
        """``speculative_consume``, refunding what it landed when it does not return.

        A call that raises has no result to report a landed debit in: one
        write of the parallel cascade pair raised after the other landed
        (#870), or the call was cancelled with a write landed and another in
        flight (#869). Each such debit is refunded here, best effort, before
        the error propagates. A write that raised or was still in flight is
        not: its own outcome is unknown (#731). ``return_soft_of`` names the
        entity whose soft debits a refund returns too (#890).
        """
        with landed_debits() as landed:
            try:
                return await self._repository.speculative_consume(
                    entity_id=entity_id, resource=resource, consume=consume, **options
                )
            except BaseException:
                for debited_id, debit in landed:
                    await self._refund_fast_debit(
                        debited_id,
                        resource,
                        consume,
                        debit,
                        return_soft=debited_id == return_soft_of,
                    )
                raise

    async def _refund_fast_debit(
        self,
        entity_id: str,
        resource: str,
        consume: dict[str, int],
        result: "SpeculativeResult",
        *,
        return_soft: bool,
    ) -> None:
        """Return what one landed fast-path write debited, best effort.

        ``result`` is that write's own successful result. A soft debit not
        known to have landed (a lost reply counts) is left out whole:
        returned when it was never made, it would mint the request's tokens
        (#890). ``return_soft`` as for :meth:`_compensate_speculative`.
        """
        debited = {
            name: amount for name, amount in consume.items() if name not in result.soft_debits_lost
        }
        if not debited:
            return
        await self._compensate_speculative(
            entity_id,
            resource,
            debited,
            result.shard_id,
            result.buckets,
            bypassed=result.bypassed,
            return_soft=return_soft,
        )

    async def _compensate_speculative(
        self,
        entity_id: str,
        resource: str,
        consume: dict[str, int],
        shard_id: int,
        buckets: "list[BucketState] | None" = None,
        bypassed: bool = False,
        return_soft: bool = False,
    ) -> None:
        """Compensate a speculative write by adding consumed tokens back.

        The credit must land on the shard the speculative debit hit
        (GHSA-76rv): crediting shard 0 leaves the debited shard short and
        mints tokens on a shard that served nothing. A bypassed write debited
        no tokens (#311), so only its ``tc`` is taken back.

        ``buckets`` is the debit's ``ALL_NEW`` image. Its ceilings make the
        credit self-trimming (#721): a reset edge or a refill to capacity that
        landed after the debit cannot lift the balance above the ceiling where
        another process's fast path would spend it.

        Best-effort, like ``Lease._rollback``: a refund that fails — a
        transaction conflict that outlasted its retries (#724), or any other
        write error — is logged and swallowed, and the caller goes on to its
        429 or slow path exactly as if it had landed. Raising here reached
        ``on_unavailable``: a degraded lease (no limiting) against an exhausted
        parent under ALLOW, ``RateLimiterUnavailable`` under BLOCK. A refund
        must never turn a rejection into an admission; a lost one costs the
        entity the tokens of one request.
        """
        consume_all = consume
        # A fill instant the debit moved goes back by its exact return
        # (ADR-155): no balance condition, pinned on what it was computed
        # against. A soft one is left unless the caller knows its debit landed
        # and asks for it (`return_soft`): it was debited after admission, by
        # a write that may have given up, and for a request without an
        # override only its reporting is at stake.
        fill = {
            b.limit_name: b
            for b in buckets or ()
            if b.fill_instant is not None
            and (return_soft or not b.soft)
            and b.limit_name in consume
        }
        if fill and not bypassed:
            consume = {name: amount for name, amount in consume.items() if name not in fill}
            first = next(iter(fill.values()))
            try:
                await self._repository.return_fill_instants(
                    entity_id,
                    resource,
                    shard_id,
                    {name: (consume_all[name] * 1000, state) for name, state in fill.items()},
                    expressed_ms=first.stored_expressed_ms or 0,
                    shard_count=first.shard_count,
                )
            except Exception as exc:
                logger.warning(
                    "Fill-instant compensation failed for resource=%s shard=%d; "
                    "the debit stands (%s)",
                    resource,
                    shard_id,
                    type(exc).__name__,
                )
            if not consume:
                return
        deltas = {name: -(amount * 1000) for name, amount in consume.items()}
        # The debit's image is the item as of that write: a speculative debit
        # moves none of what is pinned, so a later writer that did fails the
        # pin (#721). `credit_image` skips `wcu`, which always reads as one
        # shard and would fail the pin on every sharded entity.
        image = credit_image(buckets or ())
        ceilings = credit_ceilings(
            [(b.limit_name, b) for b in buckets or ()],
            deltas,
            self._repository._now_ms(),
            image,
            image,
        )
        pin = image.pin if image is not None else None
        try:
            await write_credit(
                self._repository,
                entity_id,
                resource,
                deltas,
                shard_id,
                ceilings,
                pin,
                **({"tokens": False} if bypassed else {}),
            )
        except Exception as exc:
            # The entity id is not logged: entity ids are routinely API keys.
            logger.warning(
                "Speculative compensation failed for resource=%s shard=%d; the debit stands (%s)",
                resource,
                shard_id,
                type(exc).__name__,
            )

    @staticmethod
    def _check_speculative_failure(
        result: "SpeculativeResult",
        consume: dict[str, int],
        now_ms: int,
    ) -> None:
        """Check a failed speculative result and raise if truly exhausted.

        Raises RateLimitExceeded if refill won't help (fast rejection).
        Returns normally if slow path should be attempted.
        """
        if result.old_buckets is None:
            return

        # A closed schedule window is never a rejection (#222 §2.1). The image
        # reports `tk` materialised under parameters that no longer apply, so
        # `would_refill_satisfy` would be answering the wrong question — and
        # answering it "no" raises RateLimitExceeded against a limit the new
        # window may have just raised. Only the slow path can re-materialise.
        if result.failure_reason is SpeculativeFailureReason.SCHEDULE_BOUNDARY:
            return

        bucket_names = {b.limit_name for b in result.old_buckets}
        if not all(name in bucket_names for name in consume):
            return

        would_help, statuses = would_refill_satisfy(result.old_buckets, consume, now_ms)
        if not would_help:
            raise RateLimitExceeded(statuses)

    _MAX_SHARD_RETRIES = 2

    async def _retry_on_other_shard(
        self,
        entity_id: str,
        resource: str,
        consume: dict[str, int],
        ttl_seconds: int | None,
        result: "SpeculativeResult",
        now_ms: int,
        avoid: frozenset[int] = frozenset(),
    ) -> "tuple[Lease | None, int | None]":
        """Retry speculative consume on untried shards (GHSA-76rv shard retry).

        When application limits are exhausted on one shard, other shards may
        still have available tokens (since capacity is divided across shards).
        This method picks random untried shards up to ``_MAX_SHARD_RETRIES``.

        Args:
            entity_id: Entity owning the bucket
            resource: Resource name
            consume: Amount per limit (tokens, not milli)
            ttl_seconds: TTL in seconds from now, or None for no TTL change
            result: The failed SpeculativeResult from the initial shard
            now_ms: The acquire's single clock reading (issue #430), carried
                on so a retry does not observe a different instant than the
                attempt that sent it here
            avoid: Shards the rejection cache knows are short (ADR-147).
                Probing one costs a failed write (1 WCU) to learn what the
                cache already says, so they count as tried.

        Returns:
            ``(lease, slow_path_shard)``. ``lease`` is set if a retry on
            another shard succeeded. Otherwise ``slow_path_shard`` is the
            first shard a retry found the fast path cannot settle — one that
            does not exist yet (``BUCKET_MISSING``, issue #439), one whose
            schedule window has closed (``SCHEDULE_BOUNDARY``, #222 §2.1), or
            one that would have fit but for a trimming ``vu = 0`` (#741) —
            so the slow path creates or re-materialises it there instead of
            fast-rejecting on the drained shard that sent us here. Probing
            stops at the first such shard. None if every retried shard was
            simply exhausted or no untried shards remain. Never called when
            the first shard's stamp says the resource cascades; a retried
            shard whose own stamp says so is handed to the slow path too.
        """
        tried_shards = {result.shard_id} | avoid
        shard_count = result.shard_count
        slow_path_shard: int | None = None

        for _ in range(self._MAX_SHARD_RETRIES):
            untried = [s for s in range(shard_count) if s not in tried_shards]
            if not untried:
                break
            new_shard = random.choice(untried)
            tried_shards.add(new_shard)

            retry = await self._speculative_write(
                entity_id,
                resource,
                consume,
                ttl_seconds=ttl_seconds,
                shard_id=new_shard,
                now_ms=now_ms,
            )
            # The shard the answer is about: a sibling a collapse retired sends
            # the write to shard 0 instead (#858).
            new_shard = retry.shard_id
            tried_shards.add(new_shard)
            if retry.success and retry.cascade and retry.parent_id:
                # This shard's own stamp says the resource cascades (ADR-146):
                # shards of one (entity, resource) can disagree while a policy
                # change fans out, and the stamp that let us retry child-only
                # was the first shard's. A child-only lease here would skip the
                # parent, so undo the debit and let the slow path commit child
                # and parent together on this shard.
                await self._compensate_speculative(
                    entity_id, resource, consume, new_shard, retry.buckets, bypassed=retry.bypassed
                )
                slow_path_shard = new_shard
                break
            if retry.success:
                return (
                    self._build_lease_from_speculative(entity_id, resource, consume, retry),
                    None,
                )
            if retry.failure_reason == SpeculativeFailureReason.UNDECIDED:
                if retry.stale:
                    # A sibling of another generation than shard 0's (#858):
                    # not a shard of this bucket, so it has no say. The answer
                    # the first shard gave stands unless another shard admits.
                    continue
                # Overtaken until its budget ran out (ADR-154): contended,
                # like an undecided first shard.
                raise _undecided_rejection(retry.old_buckets, consume, now_ms)
            if retry.failure_reason in (
                SpeculativeFailureReason.BUCKET_MISSING,
                SpeculativeFailureReason.SCHEDULE_BOUNDARY,
                SpeculativeFailureReason.CONTENTION,
            ):
                # Probing further shards costs 1 RT + 1 WCU each; a missing
                # shard is one the slow path will create with a fresh share,
                # and a boundary-expired one is a shard the slow path will
                # re-materialise. A contended one (#724) is one the slow
                # path reads and commits under its own conflict retry. All
                # are "the fast path cannot settle this,
                # but the slow path can" — falling through to the caller's
                # fast rejection instead would reject on the first shard's
                # stale balance while this one was about to be refilled.
                slow_path_shard = new_shard
                break
            if retry.failure_reason == SpeculativeFailureReason.APP_LIMIT_EXHAUSTED and (
                _failed_only_on_its_stamp(retry, consume)
            ):
                # The probe would have fit: it failed only on a trimming
                # `vu = 0` (#680's credit clamp), which reads as exhausted. Only
                # a slow pass on this shard clears the stamp (#741); probing on
                # would leave it, and with nothing left to probe the acquire
                # was rejected on the first shard while this one had room.
                slow_path_shard = new_shard
                break
        return None, slow_path_shard

    def _build_lease_from_speculative(
        self,
        entity_id: str,
        resource: str,
        consume: dict[str, int],
        result: "SpeculativeResult",
    ) -> "Lease":
        """Build a pre-committed Lease from a successful speculative result.

        Args:
            entity_id: Entity owning the bucket
            resource: Resource name
            consume: Amount per limit that was consumed
            result: Successful SpeculativeResult with ALL_NEW buckets
        """
        entries = _speculative_entries(result, consume, owner=True)
        # Mirror the sibling speculative path exactly: the UpdateItem has
        # already persisted the initial consumption, so mark it committed —
        # but via _initial_committed, not _committed. Both Lease.adjust() and
        # Lease._rollback() short-circuit on _committed, which would make
        # adjustments raise LeaseExpiredError and silently skip compensation
        # for tokens this path has already consumed. Seeding
        # _initial_consumed is part of the same contract: without it
        # _commit_adjustments() would re-write the initial consumption as a
        # delta and double-count it.
        lease = Lease(
            entries=entries,
            repository=self._repository,
        )
        lease._initial_committed = True
        for entry in entries:
            entry._initial_consumed = entry.consumed
        return lease

    @staticmethod
    def _warn_unknown_limits(
        consume: dict[str, int],
        limits: list[Limit],
        resource: str,
        *,
        config_source: str,
        stacklevel: int,
    ) -> frozenset[str]:
        """Report keys in ``consume`` that name no configured limit (Issue #455).

        Returns the unknown keys so the lease can skip them in its own
        declared-scope check: they were reported here with the right advice.

        Such a key is dropped at admission (nothing gates it), after which
        every ``lease.adjust()`` on it would warn "not declared in consume" —
        pointing at the wrong fix, since the caller did declare it. Close it
        at the boundary where the declaration is made. Warning only, same
        staging as the rest of #455: ``FutureWarning`` now, ``ValidationError``
        in v1.0.0. The fast path cannot see this (an unknown key makes the
        speculative write fail and fall back), so the slow-path check covers
        both paths.

        Compared against every limit the acquire can gate: the acquiring
        entity's own limits plus, when cascading, the parent's. Either side
        may track a subset of the other (per-user rpm on the child, org-level
        tpm on the parent, or a parent on rpm only); a key known to either
        side is not unknown and must not warn.

        Args:
            stacklevel: Frames from this helper to the ``acquire()`` caller;
                the ``with``/``async with`` context-manager machinery adds one.
                The single call site is ``_do_acquire``, which counts them.
        """
        configured = sorted(limit.name for limit in limits)
        unknown = sorted(set(consume) - set(configured))
        if not unknown:
            return frozenset()
        if config_source == "override":
            where = "not in the `limits` override passed to acquire()"
            listing = "override limits"
        else:
            where = "not configured for this resource"
            listing = "configured limits"
        # The text deliberately carries no entity id or resource name: the
        # warnings registry is keyed on (text, category, lineno), so per-entity
        # text would add a registry entry per entity and defeat the default
        # once-per-location filter — a warning storm. The resource goes to the
        # log; the entity id does not, because entity ids are routinely API keys
        # and must not be written to logs in clear text.
        warnings.warn(
            f"acquire() names limit(s) {unknown} that are {where}; {listing}: {configured}. "
            "Unknown keys are ignored. This becomes a ValidationError in v1.0.0.",
            FutureWarning,
            stacklevel=stacklevel,
        )
        logger.warning(
            "acquire(): unknown limit key(s) %s for resource %r (%s: %s)",
            unknown,
            resource,
            listing,
            configured,
        )
        return frozenset(unknown)

    @staticmethod
    def _apply_reset_edge(limit: Limit, state: BucketState, now_ms: int) -> bool:
        """Restore the balance if a calendar reset edge was crossed (#222 §3.6).

        Detection is **backwards**: "was there a rising edge since this item was
        last refilled?", not "is a reset due?". That makes idle buckets correct
        for free — a bucket idle from 18:00 to 09:00 has its ``rf`` sitting at
        18:00, and the 09:00 pass sees the missed midnight and applies it then.
        Two missed midnights apply once, because setting the balance to the
        capacity is idempotent.

        The comparison is strictly ``>``: the pass that applies a reset stamps
        ``rf`` at or after the edge, so ``>=`` would re-fire on every later
        request and refund everything spent since — an unbounded quota.

        The target is the **shard's share** of the capacity *in force at*
        ``now_ms``: ``reset_target_milli`` applies the parameter schedule
        and then divides by ``shard_count``. Resetting every shard to the
        undivided capacity would multiply the entity's quota by ``shard_count``.

        Must be called **before** :meth:`_admit_limit`, so the restored balance
        gates the request that crossed the edge rather than the one after it.
        Mutates ``state`` in place and returns whether it did;
        ``_original_tokens_milli`` and ``_original_rf_ms`` must already have
        been captured, because they are the *stored* values the ``ADD`` delta
        and the ``rf`` lock are built from. ``tc`` is never touched: the
        counter has to stay monotonic (``.claude/rules/design-validation.md``),
        which is what makes this safer than #471's ``reset_bucket()``.
        """
        if not limit.reset_schedule:
            return False
        edge = prev_reset_edge(limit.reset_schedule, now_ms)
        if edge is None or edge <= state.last_refill_ms:
            return False
        state.tokens_milli = state.reset_target_milli(now_ms)
        # ADR-145 I3: the reset re-grants this shard at the item's count; the
        # commit stamps it as `b_{name}_gc` on the same rf-locked write.
        state.grant_count = state.shard_count
        # ADR-149: a top-up above the grant belongs to the period just ended.
        state.topped_up_milli = None
        return True

    @staticmethod
    def _apply_window_roll(
        limit: Limit, state: BucketState, now_ms: int, *, opened: bool = False
    ) -> bool:
        """Restore the balance if a duration window has been rolled (ADR-140).

        :meth:`_apply_reset_edge` with the backwards cron scan replaced by an
        attribute read (:attr:`BucketState.window_rolled`, ``ws > wa`` since
        #640, ``ws > rf`` on an item without the marker), and
        every property that one was designed for carries over verbatim:

        - **Idempotent.** It is a set, not an add, so two shards applying the
          same ``ws``, or one shard seeing it on two successive passes,
          converge.
        - **Idle buckets are correct for free.** A shard idle across three
          window boundaries applies one roll on wake, because ``ws`` holds only
          the *current* window's start.
        - **Strictly ``>``.** The pass that applies the roll stamps ``rf`` at or
          after ``ws``, so ``>=`` would re-fire on every later request and
          refund everything spent since — an unbounded quota.
        - **Per shard, to the shard's share.** ``reset_target_milli``
          applies the parameter schedule and then divides by ``shard_count``.
          Resetting every shard to the undivided capacity would multiply the
          entity's quota by ``shard_count``.
        - **``tc`` untouched**, so the consumption counter stays monotonic.

        The *anchoring* of a new window is **not** here. This applies a window
        another writer (or an earlier pass) already opened. Opening one is
        :meth:`_open_window_if_elapsed`, which runs immediately before this and
        mutates the same ``state``; the caller passes ``opened=True`` when it
        did, and the reset is then **unconditional**. ``ws > wa`` is the rule
        for a shard that *sees* a window another writer opened; the opener
        applies its own reset under its own ``rf`` lock (ADR-140). Gating the
        opener on it too would fail on an unmarked item whenever another
        writer's clock
        stamped ``rf`` after this client's ``now``: the window would be anchored
        over the dead window's leftovers, and because ``rf >= ws`` after the
        commit, ``ws > rf`` would never hold again — the entity held to those
        leftovers for a whole new window. Nudging ``ws`` past ``rf`` instead is
        wrong the other way: the reset would re-fire after the commit and
        refund everything spent in between.

        Must be called **before** :meth:`_admit_limit`, so the restored balance
        gates the request that crossed the boundary rather than the one after
        it. Mutates ``state`` in place and returns whether it did;
        ``_original_tokens_milli`` and ``_original_rf_ms`` must already have
        been captured, because they are the *stored* values the ``ADD`` delta
        and the ``rf`` lock are built from.
        """
        if limit.reset_after is None or not (opened or state.window_rolled):
            return False
        # An opener restores the full share. A pending roll restores the share
        # less what was spent since the fan-out's snapshot (#640), so debits
        # made while it was pending are charged, not forgiven.
        state.tokens_milli = (
            state.reset_target_milli(now_ms) if opened else state.window_roll_target_milli(now_ms)
        )
        # The balance now reflects this window; the commit stamps the same
        # value as `b_{name}_wa` (#640, `lease._applied_windows`).
        state.window_applied_ms = state.window_start_ms
        # ADR-145 I3: the roll re-grants this shard at the item's count.
        state.grant_count = state.shard_count
        # ADR-149: a top-up above the grant belongs to the period just ended.
        state.topped_up_milli = None
        return True

    @staticmethod
    def _open_window_if_elapsed(limit: Limit, state: BucketState, now_ms: int) -> int | None:
        """Anchor a new duration window when the current one has elapsed (ADR-139).

        Idle-restarting, not tiling: the new window starts at ``now_ms`` — the
        first use after expiry — rather than at ``ws_old + rsa``. Anchoring to
        the old end would be a fixed grid offset by the first-ever use, which
        cannot express "go idle long enough and your window restarts", the
        thing anchoring to the entity is *for*.

        The window is half-open, ``[ws, ws + rsa)``: its end instant already
        belongs to the next window, which is also the instant ``vu`` stops
        admitting fast-path writes.

        A limit with no window, or one whose window has not elapsed, is left
        alone — which is how "exhaustion inside the current window does not
        move the anchor" is enforced: an exhausted quota is still inside its
        window, so nothing here fires and :meth:`_admit_limit` rejects against
        the balance on disk. A pass that *does* open a window but is then
        rejected writes nothing (write-on-enter invariant 1), so the anchor
        moves only when a request is admitted and committed — with one
        accepted exception: a rejected pass that carries an ADR-145 move is
        committed with nothing consumed (:meth:`_commit_rejected_moves`), so
        the move is never lost, and a window it opened is anchored with it.
        That needs a shard being created or seeded with a quota whose donor
        is another shard, so it happens at most once per such shard and never
        on a hammered, exhausted one.

        A bucket carrying ``rsa`` but **no** ``ws`` (a shard stamped before its
        limit gained a window, e.g. by the param sync) opens its first window
        here. A client-created bucket never lacks one, since
        ``BucketState.from_limit`` stamps it at creation.

        Mutates ``state`` in place. Returns the new ``ws`` when it opened one,
        so the caller can stamp it; ``None`` otherwise.
        """
        if limit.reset_after is None or state.reset_after_seconds is None:
            return None
        end = state.window_end_ms
        if end is not None and now_ms < end:
            return None
        state.window_start_ms = now_ms
        return now_ms

    @staticmethod
    def _materialisation_stamps(
        limit: Limit, state: BucketState, now_ms: int
    ) -> tuple[int | None, int | None]:
        """``(vu, next reset edge)`` for one limit at one clock reading (#222, ADR-139).

        ``vu`` is the minimum of the futures that invalidate the materialised
        ``tk``: the next parameter change, the next reset edge, and — since
        ADR-139 — the end of the current duration window. All three are
        boundaries past which the fast path must not spend tokens minted under
        conditions no longer in force.

        The window member is what keeps the speculative condition
        byte-identical. An elapsed window makes ``vu <= now``, the pre-existing
        ``(attribute_not_exists(vu) OR vu > :now)`` term fails, the failure
        classifies as ``SCHEDULE_BOUNDARY``, and the limiter routes it to the
        slow path — the only place that re-materialises, and therefore the only
        place that anchors. No new condition term, no new expression value, no
        config read on the fast path. Read the window end off ``state``
        **after** :meth:`_open_window_if_elapsed` has run, so a pass that just
        anchored a new window stamps ``vu`` at the *new* window's end. Only the
        resolved ``limit`` decides whether a window is in force; a stale
        ``ws``/``rsa`` left on the item by a limit that no longer has one does
        not vote.

        A limit carrying a ``reset_schedule`` and **no** ``schedule`` is
        the daily-quota shape, and it must still produce a ``vu``: without one
        the speculative condition never fails, the slow path never runs, and the
        reset fires only when something unrelated forces a materialising pass.

        The reset half is returned separately because the commit needs the two
        apart. ``_commit_initial()`` takes a *second* clock reading a round trip
        later, and only a reset edge crossed in that gap can invalidate the
        reset decision taken here — a parameter boundary crossed in the same gap
        is handled by ``vu <= rf`` forcing one extra pass, which for a reset is
        not enough (the next pass would compare the edge against an ``rf`` that
        has already moved past it).

        Both halves are computed here rather than through one
        ``next_boundary(schedule, reset_schedule, ...)`` call so that neither
        cron scan runs twice.
        """
        param_ms = next_boundary(limit.schedule, now_ms=now_ms) if limit.schedule else None
        reset_ms = (
            next_boundary((), limit.reset_schedule, now_ms=now_ms) if limit.reset_schedule else None
        )
        window_ms = state.window_end_ms if limit.reset_after is not None else None
        candidates = [b for b in (param_ms, reset_ms, window_ms) if b is not None]
        return (min(candidates) if candidates else None), reset_ms

    def _soft_authority(
        self,
        entity_id: str,
        resource: str,
        limits_override: list[Limit] | None,
        config_source: str,
        fetched: dict[tuple[str, str], bool | str | None],
    ) -> str:
        """Which source decides each limit's soft-ness on this slow pass (#467).

        ``_SOFT_FROM_OVERRIDE``: the caller passed ``acquire(limits=...)`` and
        its limits are what this pass enforces. ``_SOFT_FROM_CONFIG``: the
        config fetch read every deciding level fresh, so config is the
        authority and the write re-stamps the item from it. ``_SOFT_FROM_ITEM``:
        the config cache served the limits, so an existing limit is judged by
        the item's own ``b_{name}_soft`` stamp — the one the fast path and every
        fan-out keep current — and a created or seeded one by an uncached read.
        """
        if limits_override is not None:
            return _SOFT_FROM_OVERRIDE
        if self._repository.limits_read_fresh(entity_id, resource, config_source, fetched):
            return _SOFT_FROM_CONFIG
        return _SOFT_FROM_ITEM

    @staticmethod
    def _admit_limit(
        entity_id: str,
        resource: str,
        limit: Limit,
        state: BucketState,
        consume: dict[str, int],
        now_ms: int,
    ) -> tuple[LimitStatus | None, int]:
        """Slow-path admission for one resolved limit (Issue #455).

        Declared (named in ``consume``): ``try_consume`` gates admission even
        at amount 0 — it fails when the bucket is in debt, so a declared
        zero-estimate limit waits for refill to clear an earlier overdraw.
        That is what declaring it means. On success the state is updated in
        place. Returns ``(status, consumed)``.

        Undeclared: refill only, so the composite write stays complete. It
        never gates admission — not even when in debt, matching the fast
        path, whose condition covers declared limits only — and never appears
        in ``RateLimitExceeded``. Returns ``(None, 0)``.
        """
        if limit.name not in consume:
            settle(state, 0, now_ms)
            return None, 0

        amount = consume[limit.name]
        result = try_consume(state, amount, now_ms)
        status = LimitStatus(
            entity_id=entity_id,
            resource=resource,
            limit_name=limit.name,
            # The shard holds only its share, and only the window in force
            # scales it, so that is what is reported (#475, #222 §3.5);
            # identity only when the bucket is unsharded and unscheduled.
            limit=limit.per_shard(state.report_shard_count, now_ms, state.report_top_up_milli),
            available=result.available,
            requested=amount,
            exceeded=not result.success,
            retry_after_seconds=result.retry_after_seconds,
            # Read after `_open_window_if_elapsed` (the caller runs it first),
            # so a rejection at a boundary reports the window just opened,
            # not the one that elapsed (ADR-139).
            resets_at_ms=window_end_in_force(limit, state, now_ms),
        )
        if not result.success:
            return status, 0

        apply_consume(state, result)
        # Update consumption counter if initialized (issue #179)
        if state.total_consumed_milli is not None and amount > 0:
            state.total_consumed_milli += amount * 1000
        return status, amount

    @staticmethod
    def _wcu_carrier(
        entity_id: str,
        resource: str,
        buckets: dict[tuple[str, str, str], BucketState],
        now_ms: int,
        shard_id: int,
        shard_count: int,
        has_custom_config: bool,
    ) -> LeaseEntry | None:
        """Carry an existing ``wcu`` bucket through the lease, refill only.

        The fast path never refills ``wcu`` and without the aggregator nothing
        else does, so an idle shard would stay "exhausted" and drive doubling
        (ADR-133). Treated exactly like an undeclared limit: refilled from its
        stored ra/rp, written back under the shared rf lock, never gated,
        never a LimitStatus, never visible through the lease.
        """
        state = buckets.get((entity_id, resource, WCU_LIMIT_NAME))
        if state is None:
            return None
        adopt_fill_instant(state)
        original_tk, original_rf = state.tokens_milli, state.last_refill_ms
        settle(state, 0, now_ms)
        return LeaseEntry(
            entity_id=entity_id,
            resource=resource,
            limit=Limit._carrier(state),
            state=state,
            consumed=0,
            _original_tokens_milli=original_tk,
            _original_rf_ms=original_rf,
            _has_custom_config=has_custom_config,
            _declared=False,
            _shard_id=shard_id,
            _shard_count=shard_count,
        )

    @classmethod
    def _item_limit_carriers(
        cls,
        entity_id: str,
        resource: str,
        item_states: list[BucketState],
        resolved: set[str],
        configured: list[Limit],
        now_ms: int,
        shard_id: int,
        shard_count: int,
        has_custom_config: bool,
        anchor: bool = True,
    ) -> list[LeaseEntry]:
        """Carry the configured limits an ``acquire(limits=...)`` override does not name (#744).

        The override replaces the configured limits for this request only, so
        the pass resolves none of the item's other limits, yet its rf-locked
        write stamps the item-level ``rf``. A limit left out of that write
        loses whatever was owed to it between the stored ``rf`` and now: a
        calendar quota's reset edge (the next pass reads ``prev_reset_edge(now)
        <= rf`` and never applies it), a session quota's elapsed window, a
        dripping limit's refill. Its next boundary is also missing from the
        item's ``vu``, so the fast path spends its stale balance past the edge.

        Each such limit is materialised exactly as a pass without the override
        would materialise it as an undeclared limit: the **configured**
        ``Limit`` (``configured``, the entity's resolved config) supplies the
        schedule, the reset schedule and the window length, and the item
        supplies the state. Reading a quota's off the item instead let a
        resource- or system-level change that never fanned out to buckets
        (daily to monthly) go on resetting daily on every override pass — 31
        admitted in a month configured for 10. A dripping limit is the
        exception, as on every slow pass: it keeps its item's schedule, under
        which its fill instant is stored (``under_item_schedule``, #841). A
        limit on the item that config no longer has is skipped, as such a pass
        skips it.

        The steps are the slow path's for an undeclared limit: open an
        elapsed window, apply a pending reset or roll (a quota re-granted at
        the item's count, ADR-145 I3; the commit stamps ``gc`` under the
        ``shard_count`` pin, I4), refill, and vote the next boundary into
        ``vu``. Never declared, never gated, never a status, consumption 0.

        ``anchor=False`` on a rejected pass, whose only write is a quota move
        committed with nothing consumed (:meth:`_commit_rejected_moves`): an
        ended window is then left for the next admitted pass to open, rather
        than anchored by a request that never named the limit and was
        rejected. Nothing is lost by waiting — whether a window has ended is
        read off ``ws + rsa``, not ``rf`` — and its stale end votes ``vu <=
        now``, so the next acquire takes the slow path that opens it.
        """
        config = {limit.name: limit for limit in configured}
        carriers: list[LeaseEntry] = []
        for state in item_states:
            if state.limit_name in resolved or state.limit_name not in config:
                continue
            # The item's own soft stamp decides, as on a pass served from the
            # config cache: nothing is consumed, so nothing is restamped.
            limit = replace(config[state.limit_name], soft=state.soft)
            # What `_do_acquire` attaches to an existing state: a dripping
            # limit's schedule from its item (#841), anything else's from config.
            limit = under_item_schedule(limit, state)
            adopt_schedule(state, limit.schedule, now_ms)
            state.reset_sched = limit.reset_schedule
            stored_rsa = state.reset_after_seconds
            state.reset_after_seconds = limit.reset_after_seconds
            adopt_fill_instant(state)
            original_tk, original_rf = state.tokens_milli, state.last_refill_ms
            stored_top_up = state.topped_up_milli is not None
            window_end = state.window_end_ms
            left_unopened = (
                not anchor
                and limit.reset_after is not None
                and state.reset_after_seconds is not None
                and (window_end is None or now_ms >= window_end)
            )
            new_ws = cls._open_window_if_elapsed(limit, state, now_ms) if anchor else None
            reset_applied = cls._apply_reset_edge(limit, state, now_ms)
            roll_applied = cls._apply_window_roll(limit, state, now_ms, opened=new_ws is not None)
            settle(state, 0, now_ms)
            boundary_ms, reset_edge_ms = cls._materialisation_stamps(limit, state, now_ms)
            if left_unopened:
                # The window this pass declined to open still has to be opened
                # by the next one, so `vu` must not outlive now: an item with
                # no `ws` yet votes nothing of its own (review F1).
                boundary_ms = now_ms if boundary_ms is None else min(boundary_ms, now_ms)
            carriers.append(
                LeaseEntry(
                    entity_id=entity_id,
                    resource=resource,
                    limit=limit,
                    state=state,
                    consumed=0,
                    _original_tokens_milli=original_tk,
                    _original_rf_ms=original_rf,
                    _has_custom_config=has_custom_config,
                    _declared=False,
                    _shard_id=shard_id,
                    _shard_count=shard_count,
                    _boundary_ms=boundary_ms,
                    _reset_edge_ms=reset_edge_ms,
                    _window_start_ms=new_ws,
                    _window_end_ms=window_end_in_force(limit, state, now_ms),
                    _stored_reset_after_seconds=stored_rsa,
                    _granted=limit.is_quota and (reset_applied or roll_applied),
                    _stored_top_up=stored_top_up,
                )
            )
        return carriers

    async def _try_parent_only_acquire(
        self,
        parent_id: str,
        resource: str,
        consume: dict[str, int],
        child_entries: list[LeaseEntry],
        parent_shard: int,
        parent_shard_count: int,
    ) -> Lease | None:
        """Attempt parent-only slow path after child speculative succeeded.

        Reads parent buckets, resolves limits, does refill + try_consume,
        and writes parent via single-item UpdateItem. Returns a Lease combining
        child's speculative entries with parent's slow-path entries.

        Args:
            parent_shard: The parent shard the speculative write hit — the
                one whose ALL_OLD image the "refill would help" decision was
                made on. Reused verbatim rather than drawn again (GHSA-76rv).
            parent_shard_count: shard_count observed on that image.

        Returns None if parent acquire fails (caller should compensate child).
        """
        now_ms = self._repository._now_ms()
        # Before the config read a soft restamp comes from (ADR-151 decision 8).
        parent_stamp_deadline = self._repository._stamp_deadline(now_ms)

        # Resolve parent limits. The fetch also records the parent's cascade
        # policy (ADR-146) when it actually read config; served from the config
        # cache it declines, and this write then leaves the bucket's cascade
        # stamp as it is rather than pay a read for it here (the full slow path
        # and the policy fan-out keep the stamp current).
        fetched_cascade: dict[tuple[str, str], bool | str | None] = {}
        parent_limits, parent_config_source = await self._resolve_limits(
            parent_id, resource, None, cascade_out=fetched_cascade
        )
        parent_policy = self._repository.resolve_cascade_from_fetched(
            parent_id, resource, fetched_cascade
        )
        # The fetch records the same keys for `cascade_out` as for
        # `disabled_out`, so it also says whether the limits were read fresh
        # (#467): every bucket here exists, so a cached pass simply trusts the
        # items' own soft stamps.
        parent_soft_authority = self._soft_authority(
            parent_id, resource, None, parent_config_source, fetched_cascade
        )
        # No unknown-key check here: the declaration in `consume` is about the
        # child. A parent tracking a subset of the child's limits is a valid
        # configuration; keys with no parent limit are simply not applied.

        # The parent's META rides in the same BatchGetItem (+0.5 RCU) so its
        # bucket carries the parent's own cascade / parent_id (#684).
        parent_entity, parent_buckets = await self._fetch_entity_and_buckets(
            parent_id, resource, parent_shard
        )

        # Process parent buckets: refill + try_consume
        parent_entries: list[LeaseEntry] = []
        statuses: list[LimitStatus] = []
        has_custom_config = _is_custom_config(parent_config_source)

        for limit in parent_limits:
            bucket_key = (parent_id, resource, limit.name)
            existing = parent_buckets.get(bucket_key)
            if existing is None:
                # Parent bucket missing for this limit — can't proceed
                return None
            if existing.bypass:
                # A bypassed parent (#311) is written bypass-shaped, which only
                # the full slow path decides, from config read uncached.
                return None
            if existing.soft_until_ms is not None and parent_soft_authority != _SOFT_FROM_CONFIG:
                # A soft stamp is never the authority (ADR-151 decision 8): the
                # full slow path reads the parent's soft-ness uncached and
                # renews or removes it.
                return None

            # See `_do_acquire`: a dripping limit keeps its item's schedule
            # (#841), under which its fill instant is stored; a quota's comes
            # from the resolved config.
            limit = under_item_schedule(limit, existing)
            adopt_schedule(existing, limit.schedule, now_ms)
            # And the reset schedule, from config: `try_consume` reads it to
            # decide whether a reset edge beats the drip in a rejection's
            # `retry_after_seconds` (#222 §7). Without it a quota's rejection
            # would quote a drip that ADR-137 says does not exist.
            existing.reset_sched = limit.reset_schedule
            # And the duration window's length (ADR-139), from config for the
            # same reason: a resource- or system-level `reset_after` never
            # fans out, so an item created before it was configured carries no
            # `rsa`, and without this its window would never open.
            stored_rsa = existing.reset_after_seconds
            existing.reset_after_seconds = limit.reset_after_seconds
            # Soft-ness (#467): config when read fresh, else the item's stamp.
            if parent_soft_authority == _SOFT_FROM_CONFIG:
                existing.soft = limit.soft
            limit = replace(limit, soft=existing.soft)

            adopt_fill_instant(existing)
            original_tk = existing.tokens_milli
            original_rf = existing.last_refill_ms
            # A top-up (ADR-149) a reset or roll below ends; see `_do_acquire`.
            parent_stored_top_up = existing.topped_up_milli is not None

            # The second, easily-missed reset seam. A cascading child whose own
            # bucket is fine but whose parent crossed a reset edge would be
            # rejected on the parent without this. Every bucket here exists by
            # construction — the method returns None above when one is missing
            # — so there is no `is_new` case to guard (#222 §3.6).
            #
            # A duration window is the same seam (ADR-139). The parent anchors
            # its own window, independently of the child's: this reads the
            # parent's `ws` off the parent's item and nothing else.
            parent_new_ws = self._open_window_if_elapsed(limit, existing, now_ms)
            parent_reset = self._apply_reset_edge(limit, existing, now_ms)
            parent_rolled = self._apply_window_roll(
                limit, existing, now_ms, opened=parent_new_ws is not None
            )
            # ADR-145 I3/I4: a reset or roll re-granted this quota shard, so
            # the commit stamps `gc` and pins `shard_count` on the same write.
            parent_granted = limit.is_quota and (parent_reset or parent_rolled)

            status, consumed = self._admit_limit(
                parent_id, resource, limit, existing, consume, now_ms
            )
            if status is not None:
                statuses.append(status)

            # The parent schedules independently of the child: this is a
            # different item, so it gets its own `vu` from its own limits
            # (#222 §2.2).
            parent_boundary_ms, parent_reset_edge_ms = self._materialisation_stamps(
                limit, existing, now_ms
            )

            # Every resolved limit gets an entry so _commit_initial() persists
            # refill for all of them; only the declared ones are adjustable
            # through the lease (Issue #455).
            parent_entries.append(
                LeaseEntry(
                    entity_id=parent_id,
                    resource=resource,
                    limit=limit,
                    state=existing,
                    consumed=consumed,
                    _original_tokens_milli=original_tk,
                    _original_rf_ms=original_rf,
                    _has_custom_config=has_custom_config,
                    _declared=status is not None,
                    _shard_id=parent_shard,
                    _shard_count=parent_shard_count,
                    _cascade=(
                        effective_cascade(parent_policy[0], parent_entity)
                        if parent_policy is not None
                        else False
                    ),
                    _parent_id=parent_entity.parent_id if parent_entity else None,
                    _stamp_owner=parent_entity is not None and parent_policy is not None,
                    _parent_generation=(parent_entity.parent_generation if parent_entity else None),
                    _parent_incarnation=(parent_entity.incarnation if parent_entity else None),
                    _boundary_ms=parent_boundary_ms,
                    _reset_edge_ms=parent_reset_edge_ms,
                    _window_start_ms=parent_new_ws,
                    _window_end_ms=window_end_in_force(limit, existing, now_ms),
                    _stored_reset_after_seconds=stored_rsa,
                    _granted=parent_granted,
                    _soft_trusted=parent_soft_authority == _SOFT_FROM_CONFIG,
                    _soft_restamp=parent_soft_authority == _SOFT_FROM_CONFIG,
                    _stamp_deadline_ms=parent_stamp_deadline,
                    _stored_top_up=parent_stored_top_up,
                )
            )

        carrier = self._wcu_carrier(
            parent_id,
            resource,
            parent_buckets,
            now_ms,
            parent_shard,
            parent_shard_count,
            has_custom_config,
        )
        parent_carriers = [carrier] if carrier is not None else []

        # Check for violations
        violations = [s for s in statuses if s.exceeded]
        if violations:
            return None

        # Write parent only via _commit_initial on a parent-only lease
        all_entries = list(child_entries) + parent_entries
        lease = Lease(
            repository=self._repository,
            entries=all_entries,
        )
        # Mark child entries as already committed (speculative write succeeded)
        for entry in child_entries:
            entry._initial_consumed = entry.consumed
        # Commit only parent entries
        parent_lease = Lease(
            repository=self._repository,
            entries=parent_entries,
            _carriers=parent_carriers,
        )
        try:
            await parent_lease._commit_initial()
        except RateLimitExceeded:
            return None

        # Mark the full lease as committed
        lease._initial_committed = True
        for entry in parent_entries:
            entry._initial_consumed = entry.consumed
        return lease

    async def _slow_acquire(
        self,
        entity_id: str,
        resource: str,
        limits_override: list[Limit] | None,
        consume: dict[str, int],
        shard_id: int | None = None,
        shard_count: int | None = None,
        parent_hint: _ParentHint | None = None,
    ) -> Lease:
        """The slow path and its initial commit, re-planned once on a lost move.

        A commit carrying an ADR-145 quota move whose conditions fail — the
        donor spent, reset or regranted since the read, or a conflict that
        outlasted its retries — rolls back whole, donor untouched, and raises
        `QuotaMoveLostError`. The plan is then stale, so the whole pass is re-read
        and re-planned once (design §6 step 6). After a second loss the shard
        gets 0 this time: the pass is planned once more with moves disabled,
        so no donor debit rides and the commit is an ordinary one — admitted
        against a zero balance, or `RateLimitExceeded`. Never
        `RateLimiterUnavailable`, which under ALLOW would admit without limit.
        Nothing was written by either lost attempt.

        When the second loss was to write conflicts, a rejection caused only
        by the slot's zero grant is the contended 429 (#724): the table was
        busy, the quota is not spent, so the caller is told to retry shortly
        rather than at the next reset edge.
        """

        async def plan_and_commit(disable_moves: bool, moves_contended: bool = False) -> Lease:
            nonlocal shard_id, shard_count
            period_redone = False
            owner_reread = False
            fill_reread = False
            disable_bypass = False
            while True:
                try:
                    lease = await self._do_acquire(
                        entity_id=entity_id,
                        resource=resource,
                        limits_override=limits_override,
                        consume=consume,
                        shard_id=shard_id,
                        shard_count=shard_count,
                        parent_hint=parent_hint,
                        disable_moves=disable_moves,
                        moves_contended=moves_contended,
                        consistent_owner=owner_reread or fill_reread,
                        disable_bypass=disable_bypass,
                    )
                    await lease._commit_initial()
                    return lease
                except BypassLostError:
                    # The bypass was cleared since this pass read config
                    # (#311): nothing was written; plan it again, enforced.
                    if disable_bypass:  # pragma: no cover
                        raise AssertionError("an enforced plan carries no bypass write") from None
                    disable_bypass = True
                except (PeriodNotAppliedError, SeedNotAppliedError, FillInstantLostError) as lost:
                    # The retry found a quota period nobody has applied (#743),
                    # or a limit the item does not carry yet and the retry
                    # cannot seed (#771), or a write of fill instants lost its
                    # pins (#818): redo the pass once from a fresh read,
                    # which applies or seeds it. A second loss stands as the
                    # rejection it was raised as — for a seed or a fill instant
                    # the contended 429. Never a period for a soft quota: its
                    # guard is waived (review D7).
                    if period_redone:
                        raise
                    period_redone = True
                    # A fill instant has no consumption-only retry, which
                    # stamps no owner (ADR-150). Its pins may have been lost to
                    # an owner stamp a stale META replica disagreed with, so
                    # the redo reads META strongly consistently. Its own flag:
                    # a lost META check still gets its redo.
                    fill_reread = isinstance(lost, FillInstantLostError)
                    if fill_reread:
                        # Concurrent passes lose to each other; the write pair
                        # does not. Only when it cannot decide is the pass
                        # planned again.
                        redo = await self._redo_lost_fill_instants(
                            entity_id, [(resource, consume)], limits_override
                        )
                        if redo is not None:
                            return redo[0]
                except OwnerStampLostError as lost:
                    # A bucket this pass created lost its META check: the
                    # owner moved since the read (ADR-150). Nothing was
                    # written; redo the pass once from a strongly consistent
                    # read, which stamps (and cascades to) the new parent. A
                    # second loss stands as the contended 429 it was raised as.
                    if owner_reread:
                        raise
                    owner_reread = True
                    if isinstance(lost, ShardGuardLostError):
                        # The shard this pass drew may not exist any more
                        # (ADR-157): the cache now holds shard 0's count, so
                        # draw again from it.
                        shard_id, shard_count = None, None

        try:
            return await plan_and_commit(False)
        except QuotaMoveLostError:
            pass  # stale plan: re-read and re-plan once
        try:
            return await plan_and_commit(False)
        except QuotaMoveLostError as lost:
            # The loss that sends the slot to 0. A first loss to contention
            # followed by a donor spent since is a genuinely spent donor.
            moves_contended = lost.contended
        # Lost twice: this pass grants the covered slot nothing and carries no
        # move (design §6 step 6), so the commit cannot lose one again — it
        # admits against a zero balance or is rejected, never unavailable.
        return await plan_and_commit(True, moves_contended)

    # -------------------------------------------------------------------------
    # Multi-resource acquire (ADR-148)
    # -------------------------------------------------------------------------

    @staticmethod
    def _acquire_parts(
        resource: str,
        consume: dict[str, int],
        limits: list[Limit] | None,
        also: dict[str, dict[str, int]] | None,
    ) -> list[tuple[str, dict[str, int]]]:
        """The ``(resource, consume)`` parts of one acquire, primary first (ADR-148).

        Validated before any I/O. An empty or absent ``also`` is a
        single-resource acquire, on today's path.

        Raises:
            ValidationError: For a negative amount in ``consume`` or any
                ``also`` entry, or one above ``MAX_TOKENS``, a bad resource
                name, the primary resource named in ``also``, more than
                ``MAX_ACQUIRE_RESOURCES`` resources, or ``also`` combined with
                ``limits``.
        """
        # A negative amount is an `ADD +x` whose `tk >= -x` condition always
        # holds: it mints tokens (review M1: one `{"rpm": -50}` acquire, then
        # 30 admitted against rpm=10). Returning capacity is `release()`.
        for part, amounts in [(resource, consume), *(also or {}).items()]:
            negative = sorted(name for name, amount in amounts.items() if amount < 0)
            if negative:
                raise ValidationError(
                    "consume",
                    ", ".join(negative),
                    f"amounts must be >= 0 (resource {part!r}); use lease.release() to "
                    "return capacity",
                )
            # Past MAX_TOKENS a fill instant leaves DynamoDB's exact range (#824).
            check_amounts(amounts, "consume")
        if not also:
            return [(resource, consume)]
        # A list of limits names no resource, so it cannot say which of the
        # resources it overrides; guessing is how a budget gets the wrong
        # limit (decision D8).
        if limits is not None:
            raise ValidationError(
                "also",
                ", ".join(also),
                "cannot be combined with limits=; a limits override has no resource",
            )
        if 1 + len(also) > MAX_ACQUIRE_RESOURCES:
            raise ValidationError(
                "also",
                ", ".join(also),
                f"at most {MAX_ACQUIRE_RESOURCES} resources per acquire, got {1 + len(also)}",
            )
        validate_resource(resource)
        for name in also:
            validate_resource(name)
        # DynamoDB rejects two operations on one item in a transaction, and a
        # resource debited twice would be a different request anyway.
        if resource in also:
            raise ValidationError(
                "also", resource, "names the primary resource; each resource appears once"
            )
        return [(resource, consume), *also.items()]

    async def _acquire_resources(
        self,
        entity_id: str,
        parts: list[tuple[str, dict[str, int]]],
    ) -> Lease:
        """Debit several resources for one entity, all or none (ADR-148).

        1. Every resource is checked against the rejection cache before any
           write; one known short rejects with no DynamoDB call.
        2. The fast path runs for every resource at once
           (:meth:`_try_speculative_acquire`, unchanged: its own shard retry,
           cascade write and parent refund).
        3. Resources it admitted keep their debit (decision D3); the ones it
           could not settle are planned and committed together in one
           transaction (:meth:`_slow_acquire_resources`).
        4. Any rejection, disable or error refunds every debit that landed
           before it propagates.

        Returns:
            One committed lease covering every resource.
        """
        validate_identifier(entity_id, "entity_id")
        landed: list[Lease] = []
        slow_parts: list[_SlowPart] = []

        if self._speculative_writes:
            landed_so_far: list[Lease] = []
            now_ms = self._repository._now_ms()
            prechecks: list[tuple[str, dict[str, int], tuple[frozenset[int], frozenset[int]]]] = []
            for resource, consume in parts:
                prechecks.append(
                    (
                        resource,
                        consume,
                        await self._rejection_precheck(entity_id, resource, consume, now_ms),
                    )
                )

            # One write budget for every resource (ADR-154): its cap counts
            # every resource's limits, so one resource overtaken longer than
            # the rest can use what they did not need.
            budget = WriteBudget()

            async def _attempt(
                resource: str,
                consume: dict[str, int],
                avoid: tuple[frozenset[int], frozenset[int]],
            ) -> tuple[Lease | None, int, int | None, _ParentHint | None] | Exception:
                try:
                    outcome = await self._try_speculative_acquire(
                        entity_id=entity_id,
                        resource=resource,
                        consume=consume,
                        prechecked=avoid,
                        write_budget=budget,
                        # `limits=` beside `also` is refused at the boundary (D8).
                        overridden=False,
                    )
                except Exception as exc:
                    return exc
                # Recorded the moment it lands: a cancellation of the gather
                # below discards every outcome, and these debits are written.
                if outcome[0] is not None:
                    landed_so_far.append(outcome[0])
                return outcome

            try:
                outcomes = await asyncio.gather(
                    *[_attempt(resource, consume, avoid) for resource, consume, avoid in prechecks]
                )
            except BaseException:
                await self._refund(landed_so_far)
                raise
            errors: list[Exception] = []
            for (resource, consume), outcome in zip(parts, outcomes, strict=True):
                if isinstance(outcome, Exception):
                    errors.append(outcome)
                    continue
                part_lease, shard, shard_count, parent_shard = outcome
                if part_lease is not None:
                    landed.append(part_lease)
                else:
                    slow_parts.append((resource, consume, shard, shard_count, parent_shard))
            if errors:
                # Refund first: nothing below may leave a debit behind.
                await self._refund(landed)
                # ResourceDisabled outranks a 429 whatever the order (ADR-148),
                # but a disabled resource with no bucket yet is only found by
                # the slow path, which a fast-path error skips: ask it here,
                # and only when there is a 429 to outrank. One uncached read
                # per part, paid on this error path alone.
                if any(isinstance(error, RateLimitExceeded) for error in errors) and not any(
                    isinstance(error, ResourceDisabled) for error in errors
                ):
                    disabled = await self._find_disabled(
                        entity_id, [part[0] for part in slow_parts]
                    )
                    if disabled is not None:
                        errors.append(disabled)
                raise self._combined_error(errors, landed)
        else:
            slow_parts = [(resource, consume, None, None, None) for resource, consume in parts]

        if slow_parts:
            try:
                slow_lease, unknown = await self._slow_acquire_resources(entity_id, slow_parts)
            except RateLimitExceeded as exc:
                await self._refund(landed)
                if not landed:
                    raise
                # The resources the fast path admitted were evaluated too.
                raise RateLimitExceeded(
                    exc.statuses + self._admitted_statuses(landed), contended=exc.contended
                ) from exc
            except BaseException:
                await self._refund(landed)
                raise
            landed.append(slow_lease)
        else:
            unknown = {}

        lease = Lease(
            repository=self._repository,
            entries=[entry for part in landed for entry in part.entries],
            _unknown_keys=unknown.get(parts[0][0], frozenset()),
            _unknown_keys_by_resource=unknown,
            compute_images=False,
        )
        lease._initial_committed = True
        return lease

    async def _slow_acquire_resources(
        self, entity_id: str, slow_parts: list[_SlowPart]
    ) -> tuple[Lease, dict[str, frozenset[str]]]:
        """Plan the resources the fast path could not settle; commit them together.

        Each part is planned by :meth:`_do_acquire`, as a single-resource slow
        path would plan it, and the plans are committed in **one**
        ``TransactWriteItems`` with their ADR-145 donor debits. A plan whose
        items would exceed DynamoDB's limit is re-planned without moves (an
        under-admission, never a failure); a lost move re-plans every part
        once, then once more without moves, exactly as :meth:`_slow_acquire`.

        When a part is rejected or disabled, the other parts' planned quota
        moves are committed with nothing consumed (ADR-145 I5), and nothing
        else is written.

        Returns:
            ``(lease, unknown)``: the committed lease, and each resource's
            ``consume`` keys that named no configured limit (Issue #455).
        """

        async def _plan(
            part: _SlowPart,
            disable_moves: bool,
            moves_contended: bool,
            reread: bool,
            enforced: frozenset[str],
            fill_reread: bool,
        ) -> Lease | Exception:
            resource, consume, shard, shard_count, parent_hint = part
            try:
                return await self._do_acquire(
                    entity_id=entity_id,
                    resource=resource,
                    limits_override=None,
                    consume=consume,
                    shard_id=shard,
                    shard_count=shard_count,
                    parent_hint=parent_hint,
                    disable_moves=disable_moves,
                    moves_contended=moves_contended,
                    consistent_owner=reread or fill_reread,
                    disable_bypass=resource in enforced,
                )
            except Exception as exc:
                return exc

        async def plan_and_commit(
            disable_moves: bool,
            moves_contended: bool = False,
            redone: bool = False,
            reread: bool = False,
            enforced: frozenset[str] = frozenset(),
            fill_reread: bool = False,
        ) -> tuple[Lease, dict[str, frozenset[str]]]:
            nonlocal slow_parts
            # One name per part keeps the sync twin's lambda on one line (#513).
            outcomes = await asyncio.gather(
                *[
                    _plan(part, disable_moves, moves_contended, reread, enforced, fill_reread)
                    for part in slow_parts
                ]
            )
            planned = [outcome for outcome in outcomes if isinstance(outcome, Lease)]
            errors = [outcome for outcome in outcomes if not isinstance(outcome, Lease)]
            if errors and not reread and any(isinstance(e, ShardGuardLostError) for e in errors):
                # A part planned a shard (and wrote its empty create) from a
                # count a collapse has lowered (ADR-157): the cache now holds
                # shard 0's, so every part draws again, once.
                slow_parts = [(r, c, None, None, h) for r, c, _s, _n, h in slow_parts]
                return await plan_and_commit(
                    disable_moves, moves_contended, redone, True, enforced, fill_reread
                )
            if errors:
                # Built first: committing a move zeroes the plan's consumption,
                # and the statuses report what each part was admitted with.
                error = self._combined_error(errors, planned)
                # A rejected part committed its own moves already; the parts
                # that planned fine must not lose theirs either (ADR-145).
                for plan in planned:
                    if _commits_when_rejected(plan.entries):
                        # The error above is the answer: a guard lost here
                        # only means this plan's shard is gone (ADR-157).
                        with contextlib.suppress(ShardGuardLostError):
                            await self._commit_rejected_moves(plan.entries, plan._carriers)
                    else:
                        # Never committed: its stamps are corrected alone, as
                        # the rejected part's own pass corrected its (E1).
                        await self._fix_rejected_stamps(plan.entries, self._repository._now_ms())
                raise error
            # Without moves a plan is at most 2 bucket items per resource, plus
            # at most 2 META checks (the entity and its parent, ADR-150), so
            # MAX_ACQUIRE_RESOURCES keeps the re-plan under the limit.
            if not disable_moves and self._transaction_items(planned) > _MAX_TRANSACT_ITEMS:
                return await plan_and_commit(
                    True, moves_contended, redone, reread, enforced, fill_reread
                )
            marks = [plan._cache_mark for plan in planned]
            lease = Lease(
                repository=self._repository,
                entries=[entry for plan in planned for entry in plan.entries],
                _carriers=[carrier for plan in planned for carrier in plan._carriers],
                _cache_mark=None if None in marks else min(m for m in marks if m is not None),
            )
            try:
                await lease._commit_initial()
            except BypassLostError as lost:
                # A part's bypass was cleared between its config read and this
                # commit (#311, review D5). Nothing was written; re-plan the
                # parts that lost it enforced, as `_slow_acquire` re-plans its
                # pass. Left to propagate, it reached `acquire()`'s generic
                # handler, which under ALLOW admitted without any limit. Only
                # those parts: a resource still bypassed stays bypassed rather
                # than being debited, and possibly rejecting the whole acquire,
                # for another's clear (review M3). The set only grows, so the
                # re-plans are bounded by the number of parts.
                grown = enforced | (lost.resources or frozenset(part[0] for part in slow_parts))
                if grown == enforced:  # pragma: no cover
                    raise AssertionError("an enforced part carries no bypass write") from None
                return await plan_and_commit(
                    disable_moves, moves_contended, redone, reread, grown, fill_reread
                )
            except (PeriodNotAppliedError, SeedNotAppliedError, FillInstantLostError) as lost:
                # The retry found a quota period nobody has applied (#743),
                # or a limit no part's item carries yet that the retry cannot
                # seed (#771), or a write of fill instants lost its pins
                # (#818): redo the pass once from a fresh read, which applies
                # or seeds it. A second loss stands as the rejection it was
                # raised as. A lost fill instant redoes it with META read
                # strongly consistently, as `_slow_acquire` does (ADR-150).
                if redone:
                    raise
                if isinstance(lost, FillInstantLostError):
                    # Through the write pair first, as `_slow_acquire` does.
                    redo = await self._redo_lost_fill_instants(
                        entity_id, [(part[0], part[1]) for part in slow_parts], None
                    )
                    if redo is not None:
                        merged = Lease(
                            repository=self._repository,
                            entries=[entry for part_lease in redo for entry in part_lease.entries],
                            compute_images=False,
                        )
                        merged._initial_committed = True
                        return merged, {
                            part[0]: plan._unknown_keys
                            for part, plan in zip(slow_parts, planned, strict=True)
                        }
                return await plan_and_commit(
                    disable_moves,
                    moves_contended,
                    True,
                    reread,
                    enforced,
                    isinstance(lost, FillInstantLostError),
                )
            except OwnerStampLostError as lost:
                # A bucket this commit created lost its META check: an owner
                # moved since the read (ADR-150). Nothing was written; re-plan
                # every part once from a strongly consistent read. A second
                # loss stands as the contended 429 it was raised as.
                if reread:
                    raise
                if isinstance(lost, ShardGuardLostError):
                    # A shard a part drew may be gone (ADR-157): every part
                    # draws again from the refreshed cache.
                    slow_parts = [(r, c, None, None, h) for r, c, _s, _n, h in slow_parts]
                return await plan_and_commit(
                    disable_moves, moves_contended, redone, True, enforced, fill_reread
                )
            unknown = {
                part[0]: plan._unknown_keys for part, plan in zip(slow_parts, planned, strict=True)
            }
            return lease, unknown

        try:
            return await plan_and_commit(False)
        except QuotaMoveLostError:
            pass  # stale plan: re-read and re-plan once
        try:
            return await plan_and_commit(False)
        except QuotaMoveLostError as lost:
            # The loss that sends the slot to 0: one to contention is a busy
            # donor, not a spent one (#724), exactly as in `_slow_acquire`.
            moves_contended = lost.contended
        return await plan_and_commit(True, moves_contended)

    @staticmethod
    def _transaction_items(planned: list[Lease]) -> int:
        """Items one commit of these plans sends: bucket items, donor debits, META checks."""
        buckets = {
            (entry.entity_id, entry.resource, entry._shard_id)
            for plan in planned
            for entry in (*plan.entries, *plan._carriers)
        }
        # One donor debit per donor shard, however many quotas move off it.
        donors = {
            (entry.entity_id, entry.resource, entry._donor_debit.shard_id)
            for plan in planned
            for entry in plan.entries
            if entry._donor_debit is not None
        }
        # One META check per owner whose bucket the commit creates (ADR-150).
        owners = {
            entry.entity_id
            for plan in planned
            for entry in plan.entries
            if entry._is_new and entry._owner_read
        }
        # One shard-0 guard per (entity, resource) whose shard N>0 it creates
        # (ADR-157); one merged into a donor write is counted too, an upper bound.
        guards = {
            (entry.entity_id, entry.resource)
            for plan in planned
            for entry in plan.entries
            if entry._is_new and entry._shard_id > 0
        }
        return len(buckets) + len(donors) + len(owners) + len(guards)

    async def _find_disabled(self, entity_id: str, resources: list[str]) -> ResourceDisabled | None:
        """The first ``ResourceDisabled`` among resources the fast path left (ADR-148).

        Each resource's own level, then its parent's when it cascades there.

        A failed read stops the search and answers None: the caller keeps the
        error it already had rather than replacing a 429 with a backend error.
        """
        try:
            for resource in resources:
                access = await self._repository.resolve_access(entity_id, resource)
                if access.disabled:
                    return ResourceDisabled(
                        entity_id=entity_id,
                        resource=resource,
                        level=access.disabled_level or "resource",
                    )
                if access.cascade is False:
                    continue
                # The slow path would gate the parent too (ADR-125, ADR-146):
                # its 403 outranks the child's 429 for a resource with no
                # bucket yet, exactly as in a single-resource acquire. Read
                # strongly consistently: after a move (ADR-150) an eventually
                # consistent read can still name the old parent.
                entity = await self._repository.get_entity(entity_id, consistent_read=True)
                if entity is None or not effective_cascade(access.cascade, entity):
                    continue
                parent_id = entity.parent_id
                assert parent_id is not None  # effective_cascade is False without one
                parent_access = await self._repository.resolve_access(parent_id, resource)
                if parent_access.disabled:
                    return ResourceDisabled(
                        entity_id=parent_id,
                        resource=resource,
                        level=parent_access.disabled_level or "resource",
                    )
        except Exception:
            return None
        return None

    async def _redo_lost_fill_instants(
        self,
        entity_id: str,
        parts: list[tuple[str, dict[str, int]]],
        limits: list[Limit] | None,
    ) -> list[Lease] | None:
        """Retry a slow pass whose fill-instant write lost, through ADR-154's pair.

        The slow pass's write is pinned on what it read (``rf``, ``xi``, each
        fill instant), so concurrent passes on one bucket serialise and a
        loser's re-plan loses again; with no consumption-only retry for a fill
        instant (#818) a burst that all missed the fast path — a new bucket, a
        schedule boundary, a ``vu = 0`` stamp — got mostly contended 429s.
        ADR-154's two writes commute with concurrent debits, so the loser asks
        them first, from a fresh image and with its own write budget. A genuine
        exhaustion raises as a fast rejection would. Not with
        ``speculative_writes=False``: those writes trust the item's own owner
        stamps, which that caller asked the slow path to check.

        Returns:
            One committed lease per part, or None when any part needs the slow
            path again (a boundary, a missing shard, a part the override
            forbids). Whatever landed is then refunded and the caller re-plans.
        """
        if not self._speculative_writes or (
            limits is not None
            and any(
                limit.soft and limit.name in consume for _, consume in parts for limit in limits
            )
        ):
            # The fast path would read an override's soft limit hard (review D11).
            return None
        budget = WriteBudget()
        landed: list[Lease] = []

        async def _attempt(resource: str, consume: dict[str, int]) -> Lease | None | Exception:
            try:
                outcome = await self._try_speculative_acquire(
                    entity_id=entity_id,
                    resource=resource,
                    consume=consume,
                    use_rejection_cache=False,
                    write_budget=budget,
                    overridden=limits is not None,
                )
            except Exception as exc:
                return exc
            # Recorded the moment it lands, as `_acquire_resources` does.
            if outcome[0] is not None:
                landed.append(outcome[0])
            return outcome[0]

        try:
            outcomes = await asyncio.gather(*[_attempt(name, amounts) for name, amounts in parts])
        except BaseException:
            await self._refund(landed)
            raise
        errors = [outcome for outcome in outcomes if isinstance(outcome, Exception)]
        if errors:
            await self._refund(landed)
            raise self._combined_error(errors, [])
        leases = [outcome for outcome in outcomes if isinstance(outcome, Lease)]
        if len(leases) < len(parts) or any(_waived_against_override(x, limits) for x in leases):
            await self._refund(landed)
            return None
        return leases

    async def _refund(self, leases: list[Lease]) -> None:
        """Refund every debit these committed leases wrote, concurrently (ADR-148).

        Best effort, like any rollback: a failed refund is logged, never
        raised over the exception that caused it.
        """
        entries = [entry for lease in leases for entry in lease.entries]
        if not entries:
            return
        refund = Lease(repository=self._repository, entries=entries, compute_images=False)
        refund._initial_committed = True
        await refund._rollback()

    def _admitted_statuses(self, leases: list[Lease]) -> list[LimitStatus]:
        """The passed statuses of resources admitted on the way to a rejection.

        From each declared entry's state as admitted: the ``ALL_NEW`` image of
        a fast-path write, or the planned state of a slow-path one.
        """
        now_ms = self._repository._now_ms()
        return [
            LimitStatus(
                entity_id=entry.entity_id,
                resource=entry.resource,
                limit_name=entry.limit.name,
                limit=entry.limit.per_shard(
                    entry.state.report_shard_count, now_ms, entry.state.report_top_up_milli
                ),
                available=calculate_available(entry.state, now_ms),
                requested=entry.consumed,
                exceeded=False,
                retry_after_seconds=0.0,
                resets_at_ms=window_end_in_force(entry.limit, entry.state, now_ms),
            )
            for lease in leases
            for entry in lease.entries
            if entry._declared
        ]

    def _combined_error(self, errors: list[Exception], admitted: list[Lease]) -> Exception:
        """The one exception a multi-resource acquire raises (ADR-148).

        ``ResourceDisabled`` outranks ``RateLimitExceeded``, which outranks
        anything else. Every rejection's statuses are combined with the
        passed statuses of the resources admitted meanwhile, so
        ``retry_after_seconds`` is the wait until every resource can admit.
        Among the rest, an IAM denial or a fill-instant overflow outranks any
        other error, whichever of the two comes first (review M4, #887):
        returned behind, say, a throttle on another resource, it would reach
        ``on_unavailable=ALLOW`` as an outage and admit the call unlimited,
        where ``acquire()`` refuses both under every mode (#751, #824). The
        denial or overflow is returned itself, not the error it was found
        behind (#891).
        """
        for error in errors:
            if isinstance(error, ResourceDisabled):
                return error
        rejections = [error for error in errors if isinstance(error, RateLimitExceeded)]
        if rejections:
            statuses = [status for error in rejections for status in error.statuses]
            # Contended only when every rejection was: a real violation
            # anywhere makes the combined 429 an ordinary one (#724).
            return RateLimitExceeded(
                statuses + self._admitted_statuses(admitted),
                contended=all(error.contended for error in rejections),
            )
        return _first_refused(errors)

    async def _do_acquire(
        self,
        entity_id: str,
        resource: str,
        limits_override: list[Limit] | None,
        consume: dict[str, int],
        shard_id: int | None = None,
        shard_count: int | None = None,
        parent_hint: _ParentHint | None = None,
        disable_moves: bool = False,
        disable_bypass: bool = False,
        moves_contended: bool = False,
        consistent_owner: bool = False,
    ) -> Lease:
        """Internal acquire implementation (the slow path).

        Args:
            disable_bypass: Plan every entity enforced (#311), after a
                bypass-shaped write found its stamp gone (``BypassLostError``).
            consistent_owner: Re-read every owner's META strongly consistently
                (+1 RCU each). The re-plan after a bucket create was cancelled
                by its META check (ADR-150): the eventually consistent read
                that planned it may return the same stale record again.
            disable_moves: The third attempt after two lost ADR-145 moves
                (design §6 step 6): a quota whose slot a sibling covers gets 0
                this time instead of a move, and no donor debit rides. Only
                under-admits, for the rest of the period at most.
            moves_contended: With ``disable_moves``, the move was lost to
                write conflicts (#724). A rejection whose every violation is a
                limit zeroed here is then the contended 429, not an exhausted
                one.
            shard_id: Child shard the speculative fast path selected, so this
                path reads and — if missing — creates that same shard
                (issue #439). None draws one from the cached shard_count.
            shard_count: The shard_count the fast path observed on its failure
                image, used to size and stamp a shard created here. None
                falls back to the entity cache.
            parent_hint: Parent shard the fast path found missing (or a wcu
                doubling added), or whose ``vu`` closed its fast path (a
                closed window, or a trimming ``vu = 0``, #741), with the
                parent it belongs to, so it is created or re-materialised
                where the fast path looked rather than re-drawn. Used
                only when that parent is the one this pass reads from META: a
                move (ADR-150) makes the fast path's parent a stale guess.
        """
        # Validate inputs at API boundary
        validate_identifier(entity_id, "entity_id")
        validate_resource(resource)

        # Before any read: the lease records what its write leaves only if no
        # shard of the bucket was forgotten since (ADR-147, #700 review).
        rejection_cache = getattr(self._repository, "_rejection_cache", None)
        cache_mark = rejection_cache.mark() if rejection_cache is not None else None

        now_ms = self._repository._now_ms()
        # (entity, limit) slots `disable_moves` granted 0 instead of a move.
        zeroed: set[tuple[str, str]] = set()
        # The deadline every stamp this pass writes carries (ADR-151 decision
        # 8): taken before any config read, so it is at most T after the read
        # that justifies the stamp.
        stamp_deadline = self._repository._stamp_deadline(now_ms)

        # The shard is part of a bucket's identity (GHSA-76rv). Resolve it
        # once here and carry it through the read, the LeaseEntry and the
        # write, so the slow path never silently collapses back onto shard 0.
        child_shard, child_shard_count = self._slow_path_shard(
            entity_id, resource, shard_id, shard_count
        )
        entity_shards: dict[str, tuple[int, int]] = {entity_id: (child_shard, child_shard_count)}

        # Phase 1: Resolve child limits, then fetch child META + child buckets
        # in a single BatchGetItem call (no separate get_entity round trip).
        # The disable walk's levels are a subset of the config levels, so let
        # the config fetch hand back what it actually read (ADR-125).
        fetched_disabled: dict[tuple[str, str], bool | str | None] = {}
        fetched_cascade: dict[tuple[str, str], bool | str | None] = {}
        child_limits, child_config_source = await self._resolve_limits(
            entity_id, resource, limits_override, fetched_disabled, fetched_cascade
        )

        # Slow path gate (ADR-125). Covers first acquire — no bucket exists yet,
        # so the fast-path guard cannot fire — and every fallback path.
        #
        # Reuse the config fetch only when it genuinely read every level of the
        # walk; otherwise those levels came from the config cache and must not
        # answer this gate. See Repository.resolve_disabled_from_fetched. The
        # cascade policy (ADR-146) walks the same levels under the same rule, so
        # one uncached read answers both when the fetch cannot.
        # Who decides each limit's soft-ness on this pass (#467, ADR-151):
        # the caller's override, config read fresh, or — when the config cache
        # served the limits — the bucket item's own stamp, with a created or
        # seeded limit's soft-ness read uncached.
        soft_authority: dict[str, str] = {
            entity_id: self._soft_authority(
                entity_id, resource, limits_override, child_config_source, fetched_disabled
            )
        }
        uncached_soft: dict[str, dict[str, bool] | None] = {}
        resolved = self._repository.resolve_disabled_from_fetched(
            entity_id, resource, fetched_disabled
        )
        policy = self._repository.resolve_cascade_from_fetched(entity_id, resource, fetched_cascade)
        # Bypass (#311) is the same walk's fourth value, so the same fresh
        # read answers it; never the config cache.
        bypass_mode: dict[str, bool] = {
            entity_id: bool(
                self._repository.resolve_bypass_from_fetched(entity_id, resource, fetched_disabled)
            )
        }
        if resolved is None or policy is None:
            # The same uncached read carries the soft-ness a create or seed is
            # stamped from, so a cached pass pays no second round trip for it;
            # only limits resolved from the system level add its item (+0.5 RCU).
            access = await self._repository.resolve_access(
                entity_id,
                resource,
                include_limits=soft_authority[entity_id] == _SOFT_FROM_ITEM,
                include_system=child_config_source == "system",
            )
            resolved = (access.disabled, access.disabled_level)
            policy = (access.cascade, access.cascade_level)
            uncached_soft[entity_id] = access.limit_soft
            bypass_mode[entity_id] = access.bypass
        disabled, level = resolved
        if disabled:
            raise ResourceDisabled(
                entity_id=entity_id, resource=resource, level=level or "resource"
            )

        entity, child_buckets = await self._fetch_entity_and_buckets(
            entity_id, resource, child_shard
        )
        if consistent_owner:
            entity = await self._repository.get_entity(entity_id, consistent_read=True)

        # Determine cascade: the resolved policy for this resource, falling back
        # to the entity's META flag when nothing sets one (ADR-146).
        entity_ids = [entity_id]
        # Each item's owner as read from META this pass (#684); the write
        # stamps an item with its owner's cascade policy and parent_id.
        owners: dict[str, Entity | None] = {entity_id: entity}
        cascades: dict[str, bool] = {entity_id: effective_cascade(policy[0], entity)}
        existing_buckets: dict[tuple[str, str, str], BucketState] = dict(child_buckets)
        entity_limits: dict[str, list[Limit]] = {entity_id: child_limits}
        # Track config source per entity (for TTL calculation, issue #271)
        entity_config_sources: dict[str, str] = {entity_id: child_config_source}

        if entity is not None and entity.parent_id and cascades[entity_id]:
            parent_id = entity.parent_id
            entity_ids.append(parent_id)

            # Slow path gate for the parent (ADR-125), same reasoning as the
            # child gate above: no parent bucket should be fetched or created
            # once the parent is disabled. The same read gives the parent's own
            # cascade policy, which its bucket is stamped with (ADR-146).
            # Phase 2: Resolve parent limits (config, never a bucket read) so
            # the gate's uncached read can carry their soft-ness too (#467).
            # The parent resolves its own soft-ness (ADR-151 §8): a child's
            # soft limit never relaxes its parent's.
            parent_fetched: dict[tuple[str, str], bool | str | None] = {}
            parent_limits, parent_config_source = await self._resolve_limits(
                parent_id, resource, limits_override, parent_fetched
            )
            soft_authority[parent_id] = self._soft_authority(
                parent_id, resource, limits_override, parent_config_source, parent_fetched
            )
            parent_access = await self._repository.resolve_access(
                parent_id,
                resource,
                include_limits=soft_authority[parent_id] == _SOFT_FROM_ITEM,
                include_system=parent_config_source == "system",
            )
            uncached_soft[parent_id] = parent_access.limit_soft
            # The parent resolves its own mode: a child's bypass never relaxes it.
            bypass_mode[parent_id] = parent_access.bypass
            if parent_access.disabled:
                raise ResourceDisabled(
                    entity_id=parent_id,
                    resource=resource,
                    level=parent_access.disabled_level or "resource",
                )
            entity_limits[parent_id] = parent_limits
            entity_config_sources[parent_id] = parent_config_source
            # The parent shards independently of the child (GHSA-76rv). The
            # fast path's hint applies only to the parent it wrote to: after a
            # move that is the old one, and its shard number — sized by the
            # old parent's count — would create a shard of the new parent at a
            # count that never covered it, with a fresh quota grant (ADR-150).
            hinted = (
                parent_hint[1] if parent_hint is not None and parent_hint[0] == parent_id else None
            )
            entity_shards[parent_id] = self._slow_path_shard(parent_id, resource, hinted)
            # The parent's META rides in the same BatchGetItem (+0.5 RCU): its
            # bucket is stamped with the parent's OWN cascade / parent_id, which
            # its own fast path decides from. Stamping the child's view (no
            # cascade) stopped a middle entity reaching its parent (#684).
            parent_entity, parent_buckets = await self._fetch_entity_and_buckets(
                parent_id, resource, entity_shards[parent_id][0]
            )
            if consistent_owner:
                parent_entity = await self._repository.get_entity(parent_id, consistent_read=True)
            owners[parent_id] = parent_entity
            cascades[parent_id] = effective_cascade(parent_access.cascade, parent_entity)
            existing_buckets.update(parent_buckets)

        # Unknown-key check (Issue #455) against every limit this acquire can
        # gate: the child's, plus the parent's when cascading. Entity config
        # replaces rather than merges, so a child pinned to [rpm] under a
        # parent on [rpm, tpm] still has tpm gated and consumed on the parent
        # — a key known to either side of the cascade is not unknown.
        known_limits = [limit for eid in entity_ids for limit in entity_limits[eid]]
        # helper -> here -> plan_and_commit -> _slow_acquire -> _admit_one ->
        # acquire -> __aenter__ -> caller
        unknown_keys = self._warn_unknown_limits(
            consume,
            known_limits,
            resource,
            config_source=child_config_source,
            stacklevel=8,
        )

        # Process buckets and build lease entries
        entries: list[LeaseEntry] = []
        carriers: list[LeaseEntry] = []
        # The item limits an override pass carries (#744), built once the
        # pass knows whether it writes and whether it is rejected: (entity,
        # item states, override names, shard, shard count, custom config).
        to_carry: list[tuple[str, list[BucketState], set[str], int, int, bool]] = []
        statuses: list[LimitStatus] = []

        for eid in entity_ids:
            eid_shard, eid_shard_count = entity_shards[eid]
            owner = owners.get(eid)
            # Whether the bucket *item* exists on this shard. Decided from
            # everything read off it — the reserved `wcu` and limits no longer
            # configured included — not from the resolved limits alone: an
            # item can exist while holding none of them (every limit replaced
            # at the config level), and a create `Put` against it could only
            # lose its `attribute_not_exists(PK)` race to itself (#633).
            item_states = [
                state for (b_eid, _res, _name), state in existing_buckets.items() if b_eid == eid
            ]
            any_existing = bool(item_states)
            if (
                not any_existing
                and eid_shard == 0
                and eid_shard_count <= 1
                and any(not limit.is_quota for limit in entity_limits[eid])
            ):
                # A missing shard 0 is created full only when no shard of its
                # bucket exists (ADR-156). This client knows of no other shard,
                # but one may live while shard 0 was swept by its TTL: ask.
                siblings = getattr(self._repository, "sibling_shard_count", None)
                found = await siblings(eid, resource) if siblings is not None else None
                if found is not None:
                    eid_shard_count = found
                    entity_shards[eid] = (eid_shard, found)
            # Bypass (#311) needs both the uncached config and, for an existing
            # item, its stamp: a stamp alone may be stale (a clear whose fan-out
            # has not reached it yet, or missed it), and config alone may be
            # ahead of a fan-out still stamping. Either missing means enforce.
            # This pass then makes the stamp agree with the config it read
            # (ADR-151 decision 4): the enforced write SETs a missing stamp or
            # REMOVEs one config no longer backs, pinned on the stamp as read,
            # so a stale stamp cannot outlive the next slow pass. A stamp config
            # no longer backs is cleared from the states, so nothing below
            # treats them as bypassed.
            # A stamp present on the item counts whatever its deadline: the
            # bypassed write renews it (ADR-151 decision 8).
            config_bypass = bypass_mode.get(eid, False)
            stamp_read = next(
                (s.bypass_until_ms for s in item_states if s.bypass_until_ms is not None), None
            )
            eid_bypass = config_bypass and not disable_bypass
            if any_existing:
                eid_bypass = eid_bypass and stamp_read is not None
            wanted = stamp_deadline if config_bypass else None
            bypass_restamp = (
                (wanted, stamp_read)
                if any_existing and not eid_bypass and (wanted, stamp_read) != (None, None)
                else None
            )
            if not eid_bypass:
                for state in item_states:
                    state.bypass = False
            elif any_existing:
                # `tc` only, on the limits declared and present: no refill,
                # reset, window or seed. A limit added while bypassed is seeded
                # by the first enforced pass (ADR-151 §4, §7).
                for limit in entity_limits[eid]:
                    existing = existing_buckets.get((eid, resource, limit.name))
                    if existing is None or limit.name not in consume:
                        continue
                    entries.append(
                        LeaseEntry(
                            entity_id=eid,
                            resource=resource,
                            limit=replace(limit, soft=existing.soft),
                            state=existing,
                            consumed=consume[limit.name],
                            _shard_id=eid_shard,
                            _shard_count=eid_shard_count,
                            _bypass=True,
                            _bypass_until_ms=stamp_deadline,
                        )
                    )
                continue
            # A limit configured after the item was created is missing from it
            # and is *seeded* on this pass's write, per limit (#633): newness
            # is a property of the limit, not of the item. Its `rf` lock value
            # is the item's, and its share is taken at the item's shard count
            # — the one every sibling limit on it already refills against —
            # or the cached one where that has already moved further.
            item_rf = item_states[0].last_refill_ms if item_states else now_ms
            seed_shard_count = max(
                [eid_shard_count]
                + [s.shard_count for s in item_states if s.limit_name != WCU_LIMIT_NAME]
            )
            missing = (
                [
                    limit
                    for limit in entity_limits[eid]
                    if (eid, resource, limit.name) not in existing_buckets
                ]
                if any_existing
                else []
            )
            # ADR-145: a quota being created or seeded on a sharded entity
            # takes its share by a **move** off the current-period sibling
            # covering its slot, or a fresh grant when none covers it. The
            # donor debit rides in this acquire's own transaction (I5). Costs
            # 1 GSI3 KEYS_ONLY query + 1 BatchGetItem, plus a strongly
            # consistent read of every slot below the count before a fresh
            # grant (#878), paid only here — once per shard creation or seed,
            # for a resource that actually carries a quota, and never on the
            # speculative fast path. The count is the largest of the cached
            # one and the item's own (`seed_shard_count` already folds in the
            # item's); the planner raises it further to any sibling's, and
            # makes no plan above the count shard 0 stores (#877).
            quota_needing = (
                [limit for limit in missing if limit.is_quota]
                if any_existing
                else [limit for limit in entity_limits[eid] if limit.is_quota]
            )
            plan_count = seed_shard_count if any_existing else eid_shard_count
            try:
                grant_count, grants, donor_debits = (
                    await self._repository.plan_quota_shard(
                        eid, resource, quota_needing, eid_shard, plan_count, now_ms
                    )
                    if quota_needing and plan_count > 1
                    else (plan_count, {}, [])
                )
            except Exception as exc:
                lost = exc if isinstance(exc, QuotaPlanLostError) else None
                if lost is None and not _is_transaction_conflict(exc):
                    raise
                # The grant-size freeze on a lagging sibling kept conflicting
                # (#729), or the bucket kept changing generation while the
                # plan read it (#880): the table is busy, nothing was debited.
                # A short 429, never `on_unavailable`, which under ALLOW
                # admits unlimited. A real violation already found (the
                # child's, when this is the parent) outranks "busy": its wait
                # is the true one, and a 0.1 s retry would only re-pay this
                # planning at 10 Hz. Stop here and let the ordinary rejection
                # below report it.
                if any(status.exceeded for status in statuses):
                    break
                contention = self._planning_contention(
                    eid,
                    resource,
                    entity_limits[eid],
                    consume,
                    existing_buckets,
                    now_ms,
                    statuses,
                    plan_count,
                )
                if lost is not None and not lost.contended:
                    # Planned at a count above the one shard 0 stores (#877:
                    # a collapse this process had not seen). The cache now
                    # holds shard 0's answer: a lost shard guard, so the pass
                    # is planned again on a shard drawn from it.
                    raise ShardGuardLostError(contention.statuses, contended=True) from exc
                raise contention from exc
            if disable_moves:
                # Only a slot whose donor held tokens to move: one whose donor
                # was already empty gets 0 because the quota is spent, and its
                # rejection is the ordinary exhausted 429, not contention.
                zeroed |= {
                    (eid, name)
                    for name, grant in grants.items()
                    if grant.donor_shard is not None and grant.tokens_milli > 0
                }
                grants = {
                    name: (
                        grant
                        if grant.donor_shard is None
                        else QuotaGrant(donor_shard=None, tokens_milli=0)
                    )
                    for name, grant in grants.items()
                }
                donor_debits = []
            debit_for = {debit.limit_name: debit for debit in donor_debits}
            # The generation the plan kept or left out siblings by (ADR-157,
            # #858), read as the plan returns, before this pass awaits again:
            # the commit plans again when it is no longer the one known, or
            # not the one shard 0 was read at.
            plan_generation = (
                known_generation(self._repository, eid, resource)
                if quota_needing and plan_count > 1
                else None
            )
            if any_existing:
                seed_shard_count = grant_count
            else:
                # The created item is stamped at the count its grants were
                # sized at, so its reset target and its `gc` agree.
                eid_shard_count = grant_count
            seed_ws = await self._seed_window_starts(eid, resource, missing, seed_shard_count)
            # A create or seed is stamped soft from config read uncached this
            # pass (ADR-151 §6.2): when the cache served the limits, read the
            # soft-ness again, uncached. So is an item carrying a soft stamp:
            # the stamp may be one a fan-out missed, so it is never the
            # authority, and this pass renews or removes it from config read
            # uncached (decisions 4 and 8). An item with no stamp and a cached
            # pass pays nothing.
            fresh_soft: dict[str, bool] = {}
            soft_stamped = any(state.soft_until_ms is not None for state in item_states)
            restamp_soft = soft_authority[eid] == _SOFT_FROM_ITEM and soft_stamped
            if soft_authority[eid] == _SOFT_FROM_ITEM and (
                missing or not any_existing or soft_stamped
            ):
                carried = uncached_soft.get(eid)
                fresh_soft = (
                    carried
                    if carried is not None
                    else await self._repository.resolve_soft_limits(eid, resource)
                )

            # The window a shard being created joins, read off shard 0 with
            # `eid`'s own read — on a cascade that is the parent's, never the
            # child's (ADR-139). Empty unless a shard N>0 is being created.
            sibling_ws = await self._sibling_window_starts(
                eid, resource, entity_limits[eid], eid_shard, any_existing
            )

            for limit in entity_limits[eid]:
                # Get existing bucket from batch result or create new one
                bucket_key = (eid, resource, limit.name)
                existing = existing_buckets.get(bucket_key)
                created_anchor: int | None = None
                stored_rsa: int | None = None
                seed = existing is None and any_existing
                donor: QuotaDonorDebit | None = None
                if seed:
                    is_new = True
                    # Missing from an item that exists (#633): seeded at its
                    # per-shard, schedule-effective starting share, exactly as
                    # a create would start it — a quota by an ADR-145 move off
                    # the sibling covering its slot, a session quota joining
                    # shard 0's live window (ADR-140). The same rules
                    # `from_limit` and the create path apply below, taken at
                    # the item's shard count. A joined window that has ended
                    # owes a fresh allowance: no move rides (design §5).
                    inherited_ws = seed_ws.get(limit.name)
                    window_live: bool | None = None
                    if inherited_ws is not None and limit.reset_after_seconds is not None:
                        window_live = inherited_ws + limit.reset_after_seconds * 1000 > now_ms
                    state = BucketState.from_limit(
                        eid,
                        resource,
                        limit,
                        now_ms,
                        shard_count=seed_shard_count,
                        starting_tokens_milli=self._granted_tokens(limit, grants, window_live),
                    )
                    if window_live is not False:
                        donor = debit_for.get(limit.name)
                    if window_live:
                        state.window_start_ms = inherited_ws
                    # A seed that opens its own window on a sharded entity
                    # anchors the entity's next one, so it fans out like a
                    # rollover — the rule a created shard N>0 follows.
                    created_anchor = (
                        state.window_start_ms
                        if limit.reset_after is not None
                        and not window_live
                        and seed_shard_count > 1
                        else None
                    )
                elif existing is None:
                    is_new = True
                    # A new shard of a sharded *dripping* bucket is built at
                    # its per-shard share here; `express_created` below then
                    # empties it when other shards of its bucket exist
                    # (ADR-156). Stored cp/ra stay undivided.
                    #
                    # A quota is the exception: it never drips, so a fresh
                    # share would be net-new allowance nothing reclaims before
                    # the next reset edge (#587). It takes its share by an
                    # ADR-145 move off the sibling covering its slot, which
                    # conserves the entity-wide spendable total exactly, or a
                    # fresh grant when no current-period sibling covers it.
                    #
                    # A shard created mid-window joins the window in progress
                    # rather than opening its own (ADR-140): `from_limit`
                    # stamps `ws = now_ms`, right for the FIRST shard and
                    # wrong for every later one, since an entity whose shards
                    # each opened their own window has no single
                    # `resets_at_ms`. Only a window still live at `now_ms`
                    # is joined — the half-open `[ws, ws + rsa)` rule
                    # `_open_window_if_elapsed` applies, with `rsa` from the
                    # config just resolved. Inheriting an ended one would
                    # force an immediate re-roll.
                    #
                    # An ended window means the entity is owed a fresh
                    # allowance, so the shard opens its own at full share
                    # instead of taking a move: its siblings' balances
                    # belong to the window that ended, and each restores its
                    # own share when it next rolls. Taking a move there
                    # would leave this shard holding the dead window's
                    # leftovers for the whole of the new one.
                    inherited_ws = sibling_ws.get(limit.name)
                    window_live = None
                    if inherited_ws is not None and limit.reset_after_seconds is not None:
                        window_live = inherited_ws + limit.reset_after_seconds * 1000 > now_ms
                    state = BucketState.from_limit(
                        eid,
                        resource,
                        limit,
                        now_ms,
                        shard_count=eid_shard_count,
                        starting_tokens_milli=self._granted_tokens(limit, grants, window_live),
                    )
                    if window_live is not False:
                        donor = debit_for.get(limit.name)
                    if window_live:
                        state.window_start_ms = inherited_ws
                    # A shard N>0 that opens its own window (shard 0's has
                    # ended, or shard 0 carries none) anchors the entity's
                    # next window, so it fans out like a rollover: otherwise
                    # shard 0 later anchors a window of its own at t', the
                    # fan-out leaves this shard alone, and the entity runs two
                    # phases. Only siblings whose window has ended move. The
                    # live-inherit case and a shard-0 create never fan out.
                    created_anchor = (
                        state.window_start_ms
                        if eid_shard != 0
                        and not any_existing
                        and limit.reset_after is not None
                        and not window_live
                        else None
                    )
                else:
                    is_new = False
                    state = existing
                    # A dripping limit is read, debited and written under the
                    # schedule stored on its item, never the config's (#841):
                    # its fill instant is scaled by that schedule's refill
                    # amount and every other reader reads it under the item's,
                    # so config cached before a change (or a bucket the change
                    # missed) would store one read as full, or as a vast debt.
                    # The limit carries that schedule from here, so `vu`, the
                    # statuses and the lease follow it too. A change reaches
                    # the item through its fan-out, as capacity and refill do
                    # (ADR-153). A quota takes config's: its `tk` is an amount.
                    limit = under_item_schedule(limit, state)
                    adopt_schedule(state, limit.schedule, now_ms)
                    # The reset schedule travels with it. `try_consume` reads
                    # it for the rejection estimate (#222 §7), so a bucket that
                    # carried `sched` alone would report a quota's wait as the
                    # drip ADR-137 gives it — which is none.
                    state.reset_sched = limit.reset_schedule
                    # The duration window's length travels with them (ADR-139).
                    # Config is the fresher source, and it is the *only* source
                    # for an item created before a resource- or system-level
                    # `reset_after` was configured: those levels never fan out
                    # (#271/#296), so the item carries no `rsa` and its window
                    # would never open. `ws` stays the item's — it is state,
                    # not config. The item's own length is kept aside so the
                    # commit can re-stamp it when the config has changed.
                    stored_rsa = state.reset_after_seconds
                    state.reset_after_seconds = limit.reset_after_seconds

                # Soft-ness (#467): from the authority this pass trusts. A
                # status reports what admission decided, so the limit carried
                # into the lease agrees with the state.
                if soft_authority[eid] != _SOFT_FROM_ITEM:
                    soft = limit.soft
                elif existing is None or restamp_soft:
                    soft = fresh_soft.get(limit.name, False)
                else:
                    soft = existing.soft  # no stamp on the item: hard
                state.soft = soft
                if limit.soft != soft:
                    limit = replace(limit, soft=soft)
                if existing is None:
                    # A created or seeded limit is stamped with this pass's
                    # deadline (ADR-151 decision 8); an override is not config,
                    # so its soft-ness is trusted for this write but stamped
                    # on nothing. An existing state keeps the deadline it was
                    # read with: the restamp is pinned on it.
                    state.soft_until_ms = (
                        stamp_deadline
                        if soft and soft_authority[eid] != _SOFT_FROM_OVERRIDE
                        else None
                    )

                # A dripping limit is converted to a fill instant here (#818),
                # or created as one, before anything
                # moves it: the write converts the item, pinned on the `tk` and
                # `rf` read. A shard created while others of its bucket exist
                # (a slot a TTL swept, or one no raise created) starts empty
                # (ADR-156): a raise creates every shard it adds, funded from
                # its parent, and a full one here would add a share nothing
                # paid for. A limit seeded on an existing item starts full.
                created_empty = existing is None and (
                    not any_existing and (eid_shard != 0 or eid_shard_count > 1)
                )
                if existing is None:
                    express_created(state, now_ms, empty=created_empty)
                else:
                    adopt_fill_instant(state)
                # Capture original values before try_consume modifies them (ADR-115)
                original_tk = state.tokens_milli
                # Whether the item carries a top-up (ADR-149) the reset or roll
                # below would end: the commit then REMOVEs `b_{name}_tu`.
                stored_top_up = state.topped_up_milli is not None
                # A seeded limit locks on the item's `rf`, never on the
                # synthetic `now` its fresh state carries: that value can
                # never match, and with the seed sorted first every write fell
                # to the consumption-only retry and no refill was credited
                # again (#633).
                original_rf = item_rf if seed else state.last_refill_ms

                # A calendar reset edge crossed since this item was last
                # refilled restores the balance *before* admission, so a
                # request arriving just after midnight is gated against the
                # restored quota rather than the burnt one (#222 §3.6). A
                # brand-new bucket starts at its full share already and has no
                # stored `rf` an edge could be compared against.
                #
                # A duration window elapsed since the last use is the same seam
                # (ADR-139): anchor the new window at this reading, then restore
                # the balance under `ws > rf`. Exhaustion inside the window
                # moves nothing — `_open_window_if_elapsed` fires only past the
                # window's end — and a pass that anchors and is then rejected
                # writes nothing (write-on-enter invariant 1), unless it carries
                # an ADR-145 move: `_commit_rejected_moves` then commits it with
                # nothing consumed, and the anchor lands with the move.
                new_ws: int | None = created_anchor
                granted = False
                if not is_new:
                    new_ws = self._open_window_if_elapsed(limit, state, now_ms)
                    reset_applied = self._apply_reset_edge(limit, state, now_ms)
                    roll_applied = self._apply_window_roll(
                        limit, state, now_ms, opened=new_ws is not None
                    )
                    # ADR-145 I3/I4: a reset or roll re-granted this quota
                    # shard at the item's count; `_commit_initial` stamps `gc`
                    # and pins `shard_count` on the same rf-locked write.
                    granted = limit.is_quota and (reset_applied or roll_applied)

                if eid_bypass:
                    # A bucket created under bypass (#311): funded exactly as an
                    # enforced create (ADR-145 grants included), nothing debited,
                    # consumption counted, and no session window opened.
                    status = None
                    consumed = consume.get(limit.name, 0)
                    if state.total_consumed_milli is not None:
                        state.total_consumed_milli += consumed * 1000
                    state.window_start_ms = None
                    new_ws = None
                else:
                    status, consumed = self._admit_limit(
                        eid, resource, limit, state, consume, now_ms
                    )
                if status is not None:
                    statuses.append(status)

                # Determine if entity has custom config for TTL (Issue #271)
                has_custom_config = _is_custom_config(entity_config_sources.get(eid))

                # Same `now_ms` that drove `effective_params` for the refill
                # above and the reset decision before it, deliberately not the
                # later reading `_commit_initial()` takes: if a boundary falls
                # in between, this `vu` lands at or before the item's `rf` and
                # the next acquire re-materialises, whereas a boundary computed
                # at commit time would point past the window just entered and
                # leave the fast path spending pre-boundary tokens for a whole
                # window.
                boundary_ms, reset_edge_ms = self._materialisation_stamps(limit, state, now_ms)
                if eid_bypass and limit.reset_after is not None:
                    # A session quota created under bypass has no window yet
                    # (#311). `vu = 0` sends the first enforced pass, once the
                    # bypass is lifted, to the slow path, which opens it; the
                    # bypass shape carries no `vu` guard, so nothing changes
                    # while the bypass stands.
                    boundary_ms = 0

                # Every resolved limit gets an entry: _commit_initial() needs
                # them all to create the composite bucket and to credit refill
                # when it advances the shared `rf`. Only limits the caller
                # named in `consume` are declared, i.e. visible and adjustable
                # through the lease — the same rule the fast path applies
                # when it filters result.buckets (Issue #455).
                entries.append(
                    LeaseEntry(
                        entity_id=eid,
                        resource=resource,
                        limit=limit,
                        state=state,
                        consumed=consumed,
                        _original_tokens_milli=original_tk,
                        _original_rf_ms=original_rf,
                        _is_new=is_new and not any_existing,
                        _seed=seed,
                        _has_custom_config=has_custom_config,
                        _shard_id=eid_shard,
                        _shard_count=eid_shard_count,
                        _cascade=cascades.get(eid, False),
                        _parent_id=owner.parent_id if owner else None,
                        _stamp_owner=owner is not None,
                        _parent_generation=owner.parent_generation if owner else None,
                        _parent_incarnation=owner.incarnation if owner else None,
                        _owner_read=True,
                        _declared=status is not None,
                        _boundary_ms=boundary_ms,
                        _reset_edge_ms=reset_edge_ms,
                        _window_start_ms=new_ws,
                        _window_end_ms=window_end_in_force(limit, state, now_ms),
                        _stored_reset_after_seconds=stored_rsa,
                        # A create or seed of a quota is a grant (ADR-145 I3):
                        # it carries `gc` at the count it was sized at.
                        _granted=granted or (is_new and limit.is_quota),
                        _donor_debit=donor,
                        _plan_generation=plan_generation,
                        _created_empty=created_empty and state.fill_instant is not None,
                        _soft_trusted=soft_authority[eid] != _SOFT_FROM_ITEM or restamp_soft,
                        _soft_restamp=soft_authority[eid] == _SOFT_FROM_CONFIG or restamp_soft,
                        _stamp_deadline_ms=stamp_deadline,
                        _bypass=eid_bypass,
                        _bypass_until_ms=stamp_deadline if eid_bypass else None,
                        _bypass_restamp=bypass_restamp,
                        _stored_top_up=stored_top_up,
                    )
                )

            carrier = self._wcu_carrier(
                eid,
                resource,
                existing_buckets,
                now_ms,
                eid_shard,
                eid_shard_count,
                _is_custom_config(entity_config_sources.get(eid)),
            )
            if carrier is not None:
                carriers.append(carrier)
            override_names = {limit.name for limit in entity_limits[eid]}
            if limits_override is not None and any(
                s.limit_name not in override_names and s.limit_name != WCU_LIMIT_NAME
                for s in item_states
            ):
                # The override resolved none of the item's other limits, but
                # this pass advances the item's `rf` all the same (#744). An
                # item carrying only the override's limits has nothing to
                # carry, and pays no config read.
                to_carry.append(
                    (
                        eid,
                        item_states,
                        override_names,
                        eid_shard,
                        eid_shard_count,
                        _is_custom_config(entity_config_sources.get(eid)),
                    )
                )

        # Check for any violations
        violations = [s for s in statuses if s.exceeded]
        # A rejected pass writes an rf-locked item only to commit a quota move.
        writes = not violations or _commits_when_rejected(entries)
        for eid, item_states, override_names, shard, count, custom in to_carry if writes else ():
            # Carried as configured, so the config is read — through the
            # config cache, as any pass without the override reads it.
            configured, _, _ = await self._repository.resolve_limits(eid, resource)
            # A rejected pass's write (a quota move's, below) must not anchor a
            # window for a limit the request never named (#744 review V3).
            carriers += self._item_limit_carriers(
                eid,
                resource,
                item_states,
                override_names,
                configured or [],
                now_ms,
                shard,
                count,
                custom,
                anchor=not violations,
            )
        if violations:
            stray: set[str] = set()
            try:
                # A short sibling of another generation than shard 0's quotes
                # a balance that is not this bucket's (#863): contended, or
                # planned again, as its commit would have been.
                stray = await settle_rejected_siblings(
                    self._repository, entries, {v.entity_id for v in violations}, now_ms
                )
                if stray:
                    # Another entity's rejection stands: the 429 quotes no
                    # balance read off a shard that is not its bucket's.
                    statuses = [s for s in statuses if s.entity_id not in stray]
                    violations = [v for v in violations if v.entity_id not in stray]
            except RateLimitExceeded:
                raise
            except Exception as exc:
                refusal = _refusal_in(exc)
                if refusal is not None:
                    # A missing permission does not heal: acquire() refuses
                    # it under every mode (#751).
                    raise refusal
                # The rejection stands: a backend error here would let
                # on_unavailable=ALLOW admit a request that was rejected.
                # Never the entity id: it is routinely an API key. Nor the
                # error itself, whose text can quote the item (#893).
                logger.warning(
                    "A rejected pass's shards on resource %r could not be checked (%s)",
                    resource,
                    _failure_codes(exc),
                )
            if _commits_when_rejected(entries):
                # The move's rf-locked write carries this pass's stamps too.
                await self._commit_rejected_moves(entries, carriers)
            else:
                await self._fix_rejected_stamps(entries, now_ms)
            if moves_contended and all((v.entity_id, v.limit_name) in zeroed for v in violations):
                # Short only because a busy donor's move was given up (#724):
                # nothing is debited, and the quota is not spent. Nothing of
                # a shard that is not its bucket's is quoted here either.
                raise _contention_rejection(
                    [e for e in entries if e.entity_id not in stray], now_ms, consume
                )
            raise RateLimitExceeded(statuses)

        return Lease(
            repository=self._repository,
            entries=entries,
            _carriers=carriers,
            _unknown_keys=unknown_keys,
            _cache_mark=cache_mark,
        )

    def _slow_path_shard(
        self,
        entity_id: str,
        resource: str,
        shard_id: int | None = None,
        shard_count: int | None = None,
    ) -> tuple[int, int]:
        """The shard the slow path reads and, if missing, creates (GHSA-76rv, #439).

        :meth:`Repository.select_shard`, except that an explicit shard at or
        past the count is never honoured: a bucket created there would be
        stamped with a count that does not include it, so no sibling's grant
        covers its slot and a quota would get a fresh share on top of the
        entity's allowance (ADR-145 I8). It is re-drawn instead. The shards
        the fast path hands over always fit: an ADR-133 create's shard was
        drawn from the count the slow path reads, and a wcu doubling's from
        ``range(old, new)`` with ``new`` passed as the count.
        """
        shard, count = self._repository.select_shard(entity_id, resource, shard_id, shard_count)
        if shard_id is not None and shard >= count:
            shard, count = self._repository.select_shard(entity_id, resource, None, shard_count)
        return shard, count

    async def _fetch_entity_and_buckets(
        self,
        entity_id: str,
        resource: str,
        shard_id: int,
    ) -> tuple[Entity | None, dict[tuple[str, str, str], BucketState]]:
        """
        Fetch entity metadata and its composite bucket in a single call.

        With composite items (ADR-114), one item per (entity_id, resource,
        shard) contains all limits. Uses batch_get_entity_and_buckets if the
        backend supports batch operations, otherwise falls back to separate
        calls. The shard is the one the acquire selected (issue #439).
        """
        if self._repository.capabilities.supports_batch_operations:
            # Composite key: one item per (entity_id, resource, shard)
            bucket_keys = [(entity_id, resource, shard_id)]
            result: tuple[
                Entity | None, dict[tuple[str, str, str], BucketState]
            ] = await self._repository.batch_get_entity_and_buckets(entity_id, bucket_keys)
            return result

        # Fallback: sequential calls
        entity = await self._repository.get_entity(entity_id)
        buckets = await self._repository.get_buckets(entity_id, resource, shard_id)
        bucket_dict: dict[tuple[str, str, str], BucketState] = {
            (b.entity_id, b.resource, b.limit_name): b for b in buckets
        }
        return entity, bucket_dict

    @staticmethod
    def _planning_contention(
        entity_id: str,
        resource: str,
        limits: list[Limit],
        consume: dict[str, int],
        existing: dict[tuple[str, str, str], BucketState],
        now_ms: int,
        prior: list[LimitStatus],
        plan_count: int,
    ) -> RateLimitExceeded:
        """The contended 429 for a conflict during quota planning (#729).

        ``prior`` holds the statuses already gathered on this pass — the
        child's, when the conflict is on the cascade parent — none of them a
        violation (the caller raises the ordinary 429 otherwise). They are
        reported first, as everywhere else, ahead of this level's.

        Each limit is narrowed with ``Limit.per_shard`` like every other
        status (#475): at the shard count of the state already read, as
        ``_admit_limit`` does, and for a slot with no state (a quota being
        planned) at ``plan_count``, the count this acquire was planning it at
        — the share it would have been given, never an undivided capacity.

        Raised before any lease entry exists, so the statuses come from the
        resolved limits: one per limit named in ``consume``, none exceeded,
        each waiting ``_CONTENTION_RETRY_AFTER_S``. ``available`` is the stored
        balance where the item has one; a slot still being planned has none.

        When no resolved limit is named in ``consume`` — a cascade parent whose
        limits share no name with the request — every resolved limit is
        reported, requesting ``consume.get(name, 0)``. An empty list made the
        constructor raise ``ValueError``, which reached ``on_unavailable``: a
        degraded lease under ALLOW (#729).
        """
        reported = [limit for limit in limits if limit.name in consume] or limits
        statuses = []
        for limit in reported:
            state = existing.get((entity_id, resource, limit.name))
            if state is not None:
                # A dripping limit's window is its item's, as on the pass (#841).
                limit = under_item_schedule(limit, state)
            statuses.append(
                LimitStatus(
                    entity_id=entity_id,
                    resource=resource,
                    limit_name=limit.name,
                    limit=limit.per_shard(
                        state.report_shard_count if state is not None else plan_count,
                        now_ms,
                        state.report_top_up_milli if state is not None else 0,
                    ),
                    available=state.tokens_milli // 1000 if state is not None else 0,
                    requested=consume.get(limit.name, 0),
                    exceeded=False,
                    retry_after_seconds=_CONTENTION_RETRY_AFTER_S,
                )
            )
        return RateLimitExceeded([*prior, *statuses], contended=True)

    async def _commit_rejected_moves(
        self, entries: list[LeaseEntry], carriers: list[LeaseEntry]
    ) -> None:
        """Commit a rejected pass's quota moves and empty creates with nothing consumed.

        A pass that planned a move is rejected on some limit: the move is
        still written, in the same transaction as the created or seeded shard
        it funds, so the recipient keeps what was moved to it. Every limit
        admitted in memory has its debit undone first — nothing a rejected
        request asked for is ever debited (write-on-enter invariant 1). The
        rf-locked write also applies any reset the pass saw pending and
        advances `rf`, which is what the #633 standalone persist could not do
        (the 1300 case). A shard created empty (ADR-156) is written the same
        way: left unwritten, it would never exist to refill, and every request
        drawn to it would be rejected again.

        Best effort, and never a reason to fail differently: the move is one
        atomic transaction, so if it does not land — a lost condition, a
        conflict, a backend error — nothing was written, no token is lost,
        and the next pass re-plans it. The caller raises `RateLimitExceeded`
        regardless; surfacing a backend error here instead would let
        `on_unavailable=ALLOW` admit a request that was rejected.
        """
        for entry in entries:
            if entry.consumed:
                # A bypassed entry (#311) only counted its consumption: its
                # balance was never debited, so crediting it back mints tokens
                # beside the move (ADR-145 I1, review D2).
                if not entry._bypass:
                    credit_back(entry.state, entry.consumed)
                if entry.state.total_consumed_milli is not None:
                    entry.state.total_consumed_milli -= entry.consumed * 1000
                entry.consumed = 0
        try:
            await Lease(
                repository=self._repository, entries=entries, _carriers=carriers
            )._commit_initial()
        except ShardGuardLostError:
            # The shard this pass created (empty) was planned from a count a
            # collapse has since lowered (ADR-157): the caller re-plans, which
            # beats a rejection quoted from a shard that no longer exists.
            raise
        except Exception as exc:
            # Never the entity id: it is routinely an API key
            # (py/clear-text-logging-sensitive-data). Nor the error itself,
            # whose text can quote the item (#893): its type and codes.
            logger.warning(
                "A rejected pass's quota move on resource %r was not written (%s)",
                entries[0].resource,
                _failure_codes(exc),
            )

    async def _fix_rejected_stamps(self, entries: list[LeaseEntry], now_ms: int) -> None:
        """Correct the stamps a rejected pass would have written (ADR-151, review E1).

        A rejection writes nothing, so the restamp an rf-locked write carries
        (D16, decisions 4 and 8) never lands: an expired stamp config no
        longer backs kept every later request on the slow path — a failed
        fast-path write, the reads and the uncached walk per rejection — until
        refill admitted one, up to a day for a calendar quota. Here each
        existing item whose stamps disagree with what this pass decided from
        config read uncached gets one stamp-only write: a stamp config no
        longer backs is removed, a missing one config wants is set, an expired
        one config still backs is renewed. A live stamp config agrees with is
        left alone. Nothing a rejected request asked for is written, so it
        admits nothing (write-on-enter invariant 1).

        Best effort, like :meth:`_commit_rejected_moves`: the rejection stands
        whatever happens here.
        """
        fix = getattr(self._repository, "fix_bucket_stamps", None)
        if fix is None:
            return
        plans: dict[
            tuple[str, str, int],
            tuple[tuple[int | None, int | None] | None, dict[str, tuple[int | None, int | None]]],
        ] = {}

        def _stale(deadline: int | None, read: int | None) -> bool:
            if deadline is None or read is None:
                return deadline != read
            return read <= now_ms  # config backs it; renew only once expired

        for entry in entries:
            if entry._is_new or entry._seed:
                continue  # nothing on the item to correct
            if read_off_another_generation(self._repository, entry):
                continue  # not shard 0's bucket's (#863): never written
            key = (entry.entity_id, entry.resource, entry._shard_id)
            bypass, soft = plans.get(key, (None, {}))
            if entry._bypass:
                # Admitted bypassed while another level rejected: the bypassed
                # write would have renewed the stamp.
                plan = (entry._bypass_until_ms, entry.state.bypass_until_ms)
                if plan[0] is not None and _stale(*plan):
                    bypass = plan
            elif entry._bypass_restamp is not None and _stale(*entry._bypass_restamp):
                bypass = entry._bypass_restamp
            if entry._soft_restamp:
                wanted = _stamp_deadline(entry, now_ms, self._repository)
                plan = (wanted if entry.state.soft else None, entry.state.soft_until_ms)
                if _stale(*plan):
                    soft[entry.limit.name] = plan
            plans[key] = (bypass, soft)

        for (entity_id, resource, shard_id), (bypass, soft) in plans.items():
            if bypass is None and not soft:
                continue
            try:
                if not await fix(entity_id, resource, shard_id, bypass=bypass, soft=soft or None):
                    logger.debug("A stamp correction on resource %r lost its pin", resource)
            except Exception as exc:
                # Never the entity id: it is routinely an API key
                # (py/clear-text-logging-sensitive-data). Nor the error
                # itself, whose text can quote the item (#893).
                logger.warning(
                    "A rejected pass's stamp correction on resource %r was not written (%s)",
                    resource,
                    _failure_codes(exc),
                )

    @staticmethod
    def _granted_tokens(
        limit: Limit, grants: dict[str, QuotaGrant], window_live: bool | None
    ) -> int | None:
        """What a quota being created or seeded starts with (ADR-145).

        ``None`` — the full share — for a dripping limit, for a quota the
        planner returned no grant for (it read no siblings: nothing to cover
        the slot), and for a session quota whose joined window has ended (a
        fresh allowance, design §5). Otherwise the planned grant: a move's
        amount, or a fresh share.
        """
        if window_live is False:
            return None
        grant = grants.get(limit.name)
        return None if grant is None else grant.tokens_milli

    async def _sibling_window_starts(
        self,
        entity_id: str,
        resource: str,
        limits: list[Limit],
        shard_id: int,
        any_existing: bool,
    ) -> dict[str, int]:
        """The duration windows a shard about to be created would join (ADR-140).

        Reads shard 0's ``ws`` for every limit carrying a ``reset_after``, via
        :meth:`Repository.get_shard_window_starts`. Whether each window is still
        live is decided by the caller against the ``rsa`` it resolved.

        Returns ``{}`` — costing nothing — in each case that cannot need it:

        * a bucket item already exists on the shard being acquired, so nothing
          is being created;
        * the shard being created **is** shard 0, which has no sibling to
          inherit from: it is the source of truth, and a shard 0 being created
          is either the entity's first bucket or a TTL recreation, both of which
          rightly open a new window; or
        * no resolved limit carries a duration window.

        Args:
            entity_id: Entity whose shard is about to be created. On a cascade
                this is the parent for the parent's shard — parent and child
                anchor independently (ADR-139).
            resource: Resource the acquire is for.
            limits: Limits resolved for this entity and resource.
            shard_id: The shard about to be created.
            any_existing: Whether a bucket item already exists on that shard.

        Returns:
            ``{limit_name: window_start_ms}`` as stored on shard 0.
        """
        if any_existing or shard_id == 0:
            return {}
        window_limits = [limit.name for limit in limits if limit.reset_after is not None]
        if not window_limits:
            return {}
        return await self._repository.get_shard_window_starts(entity_id, resource, window_limits)

    async def _seed_window_starts(
        self,
        entity_id: str,
        resource: str,
        missing: list[Limit],
        shard_count: int,
    ) -> dict[str, int]:
        """The duration windows a session quota being seeded would join (#633, ADR-140).

        The seed counterpart of :meth:`_sibling_window_starts`: one strongly
        consistent read of shard 0's ``ws``, once per (bucket, new session
        limit). On a sharded entity the read covers shard 0 itself too — a
        sibling's rollover fan-out may already have stamped a ``ws`` on it for
        a limit it does not carry yet. Unsharded, there is nothing to join and
        nothing is read: the seed opens its window at ``now``.
        """
        if shard_count <= 1:
            return {}
        window_limits = [limit.name for limit in missing if limit.reset_after is not None]
        if not window_limits:
            return {}
        return await self._repository.get_shard_window_starts(entity_id, resource, window_limits)

    async def _fetch_buckets(
        self,
        entity_ids: list[str],
        resource: str,
        shard_id: int,
    ) -> dict[tuple[str, str, str], BucketState]:
        """
        Fetch composite buckets for entity/resource pairs on one shard.

        With composite items (ADR-114), each (entity_id, resource, shard) is
        one DynamoDB item containing all limits. Uses batch_get_buckets if the
        backend supports it, otherwise falls back to sequential calls.

        Args:
            entity_ids: List of entity IDs to fetch buckets for
            resource: Resource name
            shard_id: Shard to read for every entity (issue #439)

        Returns:
            Dict mapping (entity_id, resource, limit_name) to BucketState.
            Missing buckets are not included in the result.
        """
        # Use batch operation if backend supports it (issue #133)
        if self._repository.capabilities.supports_batch_operations:
            # Composite key: one item per (entity_id, resource, shard)
            bucket_keys: list[tuple[str, str, int]] = [
                (eid, resource, shard_id) for eid in entity_ids
            ]
            batch_result: dict[
                tuple[str, str, str], BucketState
            ] = await self._repository.batch_get_buckets(bucket_keys)
            return batch_result

        # Fallback: sequential get_buckets calls
        result: dict[tuple[str, str, str], BucketState] = {}
        for eid in entity_ids:
            buckets = await self._repository.get_buckets(eid, resource, shard_id)
            for bucket in buckets:
                key = (bucket.entity_id, bucket.resource, bucket.limit_name)
                result[key] = bucket
        return result

    async def _resolve_limits(
        self,
        entity_id: str,
        resource: str,
        limits_override: list[Limit] | None,
        disabled_out: dict[tuple[str, str], bool | str | None] | None = None,
        cascade_out: dict[tuple[str, str], bool | str | None] | None = None,
    ) -> tuple[list[Limit], ConfigSource | Literal["override"]]:
        """
        Resolve limits using four-tier hierarchy.

        Delegates to repository.resolve_limits() for config resolution (ADR-122).

        Hierarchy: Entity > Entity Default > Resource > System > Override.

        Args:
            entity_id: Entity to resolve limits for
            resource: Resource being accessed
            limits_override: Optional override limits (from limits parameter)

        Returns:
            Tuple of (limits, config_source) where config_source is one of:
            - "entity": Entity-level config for specific resource
            - "entity_default": Entity-level _default_ config
            - "resource": Resource-level defaults
            - "system": System-level defaults
            - "override": Override parameter provided

        Raises:
            ValidationError: If no limits found at any level and no override provided
        """
        # Try override parameter first (skip repository call)
        if limits_override is not None:
            return limits_override, "override"

        # Delegate to repository (ADR-122)
        limits, _, config_source = await self._repository.resolve_limits(
            entity_id,
            resource,
            disabled_out,
            cascade_out,
        )

        if limits is not None and config_source is not None:
            return limits, config_source

        # No limits found anywhere
        raise ValidationError(
            field="limits",
            value=f"entity={entity_id}, resource={resource}",
            reason=(
                f"No limits configured for entity '{entity_id}' and resource '{resource}'. "
                "Configure limits at entity (resource-specific or _default_), resource, "
                "or system level, or provide limits parameter."
            ),
        )

    async def _resolve_on_unavailable(
        self,
        on_unavailable_param: OnUnavailable | None,
    ) -> OnUnavailable:
        """
        Resolve on_unavailable behavior: Parameter > System Config (cached).

        Delegates system config lookup to repository.resolve_on_unavailable() (#333).

        Args:
            on_unavailable_param: Optional per-call override

        Returns:
            Resolved OnUnavailable enum value
        """
        if on_unavailable_param is not None:
            return on_unavailable_param

        on_unavailable_action = await self._repository.resolve_on_unavailable()
        return OnUnavailable(on_unavailable_action)

    @staticmethod
    def _readable_balance(bucket: BucketState, limit: Limit | None, now_ms: int) -> int:
        """One shard's balance as a *reader* should see it (#222 §3.6, §7).

        `check_availability` writes nothing, so a bucket that crossed a reset
        edge and has not been touched by a request since still holds the burnt
        balance on disk — the slow path applies the edge at admission time
        (`_apply_reset_edge`), and nothing has admitted yet. Reporting the disk
        value makes the display read "0 remaining, resets at midnight
        tomorrow" while the very next `acquire()` restores the quota
        immediately.

        Computed per **shard**, not per limit name: a sharded entity can have
        some shards past the edge and some not, and collapsing that to "the
        limit is pending" would report the whole entity restored on the
        strength of one stale shard.

        The reset schedule comes from the resolved config rather than from
        `bucket.reset_sched`, because the `rf` it is compared against lives on
        the item — the same pairing `_apply_reset_edge` uses on the slow path,
        so the two agree by construction. Costs one backwards cron scan per
        shard, and only for a limit that actually carries a reset.
        """
        if limit is not None and limit.reset_schedule:
            edge = prev_reset_edge(limit.reset_schedule, now_ms)
            if edge is not None and edge > bucket.last_refill_ms:
                return bucket.reset_target_milli(now_ms) // 1000
        # A duration window is the same seam (ADR-139), at the same per-shard
        # granularity, and it has two ways to be stale on disk:
        #
        # - **This shard's window is over** (or it never had one — a shard the
        #   param sync stamped with `rsa` alone). The next `acquire()` on it
        #   opens a fresh window and restores the balance
        #   (`_open_window_if_elapsed`, then `_apply_window_roll(opened=True)`).
        # - **It received a rollover fan-out it has not applied yet.** The
        #   fan-out moves `ws` and never `tk`, so the shard holds a new window
        #   start beside a burnt balance until it is drawn — and the next
        #   `acquire()` on it restores the quota immediately. This is the case
        #   a reader would omit, and it asks the one shared predicate
        #   (`BucketState.window_rolled`) rather than restating `ws > rf`.
        #
        # The window's end pairs the item's `ws` with the later of the
        # config's length and the item's `rsa` (`_reader_window_end` says
        # why), so this view never reports a shard restored while `acquire()`
        # would still reject on it.
        if limit is not None and limit.reset_after is not None:
            end = _reader_window_end(limit, bucket)
            if end is None or now_ms >= end:
                return bucket.reset_target_milli(now_ms) // 1000
            if bucket.window_rolled:
                # A pending roll restores the share less what the shard spent
                # since the fan-out landed (#640), never more.
                return bucket.window_roll_target_milli(now_ms) // 1000
        return calculate_available(bucket, now_ms)

    async def check_availability(
        self,
        entity_id: str,
        resource: str,
        needed: dict[str, int] | None = None,
        limits: list[Limit] | None = None,
    ) -> Availability:
        """
        Check available capacity and wait time in a single read (issue #472).

        Answers both "how much is left?" and "how long until I can proceed?"
        for every resolved limit, from one config resolution and one bucket
        read taken at one instant.

        **Why one call rather than two.** Calling :meth:`available` and
        :meth:`time_until_available` back to back is two reads at two instants,
        and they can disagree: tokens refill in between, and each discovers the
        entity's shards separately. A display built from the pair can render
        "0 remaining, available now" or "47 remaining, wait 0s". Both are lies
        a user acts on. Everything on the returned :class:`Availability` is
        derived from a single snapshot stamped with ``checked_at_ms``, so the
        numbers cannot contradict each other.

        Limits are resolved using four-tier hierarchy: Entity > Entity Default >
        Resource > System, and the level that supplied them is reported as
        :attr:`Availability.config_source` (``"entity"``, ``"entity_default"``,
        ``"resource"`` or ``"system"``), from the same resolution as the
        numbers. A ``limits`` argument overrides stored config outright: it is
        used whatever is stored, no level is read, and ``config_source`` is
        ``None``.

        Consumes nothing and writes nothing. This is a read; it is not a
        pre-flight check for :meth:`acquire`. Deciding with it and then calling
        ``acquire()`` is TOCTOU and costs an extra read — ``acquire()`` already
        answers "may I proceed, and if not when" in 1 WCU, with no read even on
        a fast rejection, via ``RateLimitExceeded.retry_after_seconds``. Use
        this when the answer is *displayed* rather than acted on.

        **Sharding.** A sharded entity's balance is spread across its shards
        (GHSA-76rv), so this sums every shard, exactly as :meth:`available`
        and ``get_resource_capacity()`` do, and computes the wait against the
        summed refill rate. The reported ``limit`` is therefore the undivided
        configured limit, not one shard's share — unlike the per-shard
        statuses in ``RateLimitExceeded`` (#475), which describe the one shard
        a rejection happened on. Known limitation, inherited from #475: a
        *single* request larger than ``capacity // shard_count`` is
        unadmittable on every shard even while the entity is under its
        configured limit, so ``acquire()`` can reject an amount this call
        reports as available.

        **Schedules.** Everything reported is the value in force at
        ``checked_at_ms``, not the stored base (#222 §7): the ceiling comes
        from ``effective_params``, so a ``scale: 0.5`` window reports 500 and
        not 1000, and the wait walks forward across boundaries instead of
        dividing by the rate that happens to apply right now. A limit with a
        ``reset_schedule`` reports the wait to its next edge — for a daily
        quota, whose ``refill_amount`` is 0 by ADR-137, that is the only finite
        answer there is. A bucket that crossed a reset edge and has not been
        written to since reports the balance the next ``acquire()`` will
        restore, per shard, rather than the burnt one still on disk.

        **A bucket created just now is seen (#791).** Shards are discovered
        through GSI3, which is eventually consistent, so shard 0 is also read
        by key and the read is strongly consistent: an ``acquire()`` that just
        created the bucket is reflected rather than reported as full capacity.
        A just-created shard N>0 the index has not listed yet is left out of
        the sum (under-reporting by that shard's balance, never more than the
        entity holds).

        Cost: 1 GSI3 query (KEYS_ONLY, scoped to the resource) + 1 strongly
        consistent ``BatchGetItem`` of the resource's shards plus shard 0 (1 RCU
        each), plus config resolution (free on a cache hit), regardless of
        limit count. A limit carrying a ``reset_schedule`` adds one backwards cron
        scan per shard and the forward walk adds up to eight per exceeded
        limit; an unscheduled limit adds neither.

        Args:
            entity_id: Entity to check
            resource: Resource to check
            needed: Required amounts by limit name. Omit to ask only about
                current availability (`retry_after_seconds` is then 0.0);
                pass e.g. ``{"rpm": 1}`` for "when may I make one more
                request". Keys naming no resolved limit are ignored.
            limits: Override limits (optional). When given they are used
                instead of stored config, and ``config_source`` is ``None``.

        Returns:
            Availability carrying one :class:`LimitStatus` per resolved limit,
            the config level they came from, and the derived aggregate verdict
            and countdown.

        Raises:
            ValidationError: If no limits found at any level and no override provided

        Example:
            ```python
            check = await limiter.check_availability(
                entity_id="key-abc",
                resource="gpt-4",
                needed={"rpm": 1, "tpm": 500},
            )
            for status in check.statuses:
                render(status.limit_name, status.available, status.retry_after_seconds)
            render_source(check.config_source)  # e.g. "resource"
            ```
        """
        await self._ensure_initialized()
        now_ms = self._repository._now_ms()

        needed = needed or {}

        # Resolve limits using four-tier hierarchy. The level they came from
        # is reported beside them (None for a `limits=` override), so a
        # display's label and numbers come from this one resolution.
        resolved_limits, source = await self._resolve_limits(entity_id, resource, limits)
        config_source: ConfigSource | None = None if source == "override" else source

        resolved_by_name = {limit.name: limit for limit in resolved_limits}

        # Every shard of this (entity, resource) (GHSA-76rv); shard 0 alone
        # holds at most capacity // N. `get_bucket_shards` reads shard 0 by key
        # beside the GSI3 discovery, so a bucket the index has not listed yet
        # is not reported as full capacity (#791).
        buckets = await self._resource_bucket_shards(entity_id, resource)
        totals: dict[str, int] = {}
        # The latest live duration-window end per limit name (ADR-139). The
        # rollover fan-out keeps every shard on one window, so there is one
        # honest `resets_at_ms` — but shards can still be staggered: by
        # milliseconds when two openers race, or by longer when one missed
        # the fan-out. `max` is the conservative "whole quota back" instant: a
        # lagging shard cannot report the window ending sooner than it does.
        # An end at or before `now` is dropped, because that shard's allowance
        # is back on its next acquire (`_readable_balance` reports it so), and
        # a shard with no window contributes nothing for the same reason.
        window_ends: dict[str, int] = {}
        bypassed = False
        # Allowance topped up above the plan this period (ADR-149), per limit:
        # it raises the clamp below, or a purchase would be hidden from the
        # display. Only a shard whose period is current counts — a pending
        # reset or roll clears it on the next acquire.
        top_ups: dict[str, int] = {}
        for bucket in buckets:
            # A live stamp only (ADR-151 decision 8): one past its deadline is
            # renewed or removed on the next acquire, from config.
            bypassed = bypassed or (
                bucket.bypass_until_ms is not None and bucket.bypass_until_ms > now_ms
            )
            name = bucket.limit_name
            limit_for_bucket = resolved_by_name.get(name)
            totals[name] = totals.get(name, 0) + self._readable_balance(
                bucket, limit_for_bucket, now_ms
            )
            if (
                bucket.topped_up_milli
                and limit_for_bucket is not None
                and limit_for_bucket.is_quota
                and quota_grant_is_current(
                    limit_for_bucket,
                    bucket.last_refill_ms,
                    bucket.window_start_ms,
                    bucket.window_applied_ms,
                    now_ms,
                )
            ):
                top_ups[name] = top_ups.get(name, 0) + bucket.topped_up_milli
            if limit_for_bucket is not None and limit_for_bucket.reset_after is not None:
                end = _reader_window_end(limit_for_bucket, bucket)
                if end is not None and end > now_ms:
                    window_ends[name] = max(end, window_ends.get(name, end))

        statuses: list[LimitStatus] = []
        for limit in resolved_limits:
            # The ceiling in force *now*, not the base: inside a `scale: 0.5`
            # window `limit.capacity` is twice what any acquire would admit,
            # and both the clamp and the no-bucket branch below reported it.
            # These two sites work from the config-resolved `Limit`, so no
            # amount of `BucketState` conversion reaches them (#222 §7).
            eff_cp, _eff_ra, _eff_rp = effective_params(
                limit.capacity * 1000,
                limit.refill_amount * 1000,
                limit.refill_period_seconds * 1000,
                limit.schedule,
                now_ms,
            )
            ceiling = max(1, (eff_cp + top_ups.get(limit.name, 0)) // 1000)
            if limit.name in totals:
                available = min(totals[limit.name], ceiling)
            else:
                # No bucket yet: the first acquire creates it at the capacity
                # in force now, not at the base.
                available = ceiling
            requested = needed.get(limit.name, 0)
            # A soft limit is reported, never a reason to wait (#467): its
            # `available` may be negative, and `overdrawn` says so. Nor is
            # anything under a live bypass stamp (#311, review D12): acquire()
            # admits every request then, so `allowed` must not say otherwise.
            exceeded = requested > 0 and available < requested and not limit.soft and not bypassed

            resets_at_ms = window_ends.get(limit.name)
            wait = 0.0
            if exceeded and limit.reset_after is not None:
                # A duration window: the balance comes back in one lump at the
                # window's end and never drips (ADR-137), so that is the wait.
                # No live end means every shard's allowance is back on its next
                # acquire — `available` already says so — and the wait is 0.
                if resets_at_ms is not None:
                    wait = (resets_at_ms - now_ms) / 1000.0
            elif exceeded:
                # Derive the wait from the same `available` that is reported,
                # so the two numbers on screen can never disagree.
                #
                # Shards are summed above, so the walk is handed the undivided
                # base with the default `shard_count=1` — the sum of the shares
                # *is* the undivided rate, modulo flooring, which is also why
                # #475's floored-share fallback is not needed here.
                wait = retry_after_with_schedule(
                    deficit_milli=(requested - available) * 1000,
                    cp_milli=limit.capacity * 1000,
                    ra_milli=limit.refill_amount * 1000,
                    rp_ms=limit.refill_period_seconds * 1000,
                    sched=limit.schedule,
                    reset_sched=limit.reset_schedule,
                    now_ms=now_ms,
                )

            statuses.append(
                LimitStatus(
                    entity_id=entity_id,
                    resource=resource,
                    limit_name=limit.name,
                    limit=limit,
                    available=available,
                    requested=requested,
                    exceeded=exceeded,
                    retry_after_seconds=wait,
                    resets_at_ms=resets_at_ms,
                )
            )

        return Availability(
            entity_id=entity_id,
            resource=resource,
            checked_at_ms=now_ms,
            statuses=statuses,
            bypassed=bypassed,
            config_source=config_source,
        )

    async def _resource_bucket_shards(self, entity_id: str, resource: str) -> list[BucketState]:
        """Every shard bucket of one (entity, resource) for the non-consuming read.

        ``get_bucket_shards`` is an optional backend member (#791): a backend
        without it is read through ``get_buckets(entity_id)`` filtered to the
        resource, the pre-#791 discovery, which can miss a bucket its index has
        not listed yet.
        """
        get_shards = getattr(self._repository, "get_bucket_shards", None)
        if get_shards is not None:
            shards: list[BucketState] = await get_shards(entity_id, resource)
            return shards
        return [
            bucket
            for bucket in await self._repository.get_buckets(entity_id)
            if bucket.resource == resource
        ]

    async def available(
        self,
        entity_id: str,
        resource: str,
        limits: list[Limit] | None = None,
        use_stored_limits: bool = False,
    ) -> dict[str, int]:
        """
        Check available capacity without consuming.

        Limits are resolved using four-tier hierarchy: Entity > Entity Default > Resource > System.
        A `limits` argument overrides stored config outright.

        Sums every shard of the entity (GHSA-76rv). Can return negative values
        if the bucket is in debt.

        Thin wrapper over :meth:`check_availability`, which returns this and
        the wait time together from one read at one instant. Prefer it when
        you want both — asking here and there is two snapshots that can
        disagree.

        Args:
            entity_id: Entity to check
            resource: Resource to check
            limits: Override limits (optional, falls back to stored config)
            use_stored_limits: DEPRECATED - limits are now always resolved from
                stored config. This parameter will be removed in v1.0.

        Returns:
            Dict mapping limit_name -> available tokens

        Raises:
            ValidationError: If no limits found at any level and no override provided
        """
        # Deprecation warning for use_stored_limits
        if use_stored_limits:
            warnings.warn(
                "use_stored_limits is deprecated and will be removed in v1.0. "
                "Limits are now always resolved from stored config (Entity > Resource > System). "
                "Pass limits parameter as override if needed.",
                DeprecationWarning,
                stacklevel=2,
            )

        check = await self.check_availability(entity_id, resource, None, limits)
        return check.available

    async def time_until_available(
        self,
        entity_id: str,
        resource: str,
        needed: dict[str, int],
        limits: list[Limit] | None = None,
        use_stored_limits: bool = False,
    ) -> float:
        """
        Calculate seconds until requested capacity is available.

        Limits are resolved using four-tier hierarchy: Entity > Entity Default > Resource > System.
        A `limits` argument overrides stored config outright.

        The estimate is computed against the entity's total across every shard
        and the summed refill rate (GHSA-76rv), matching :meth:`available`.

        Thin wrapper over :meth:`check_availability`, which returns this and
        the available capacity together from one read at one instant. Prefer
        it when you want both, or when you want the wait per limit rather than
        the slowest one.

        Args:
            entity_id: Entity to check
            resource: Resource to check
            needed: Required amounts by limit name
            limits: Override limits (optional, falls back to stored config)
            use_stored_limits: DEPRECATED - limits are now always resolved from
                stored config. This parameter will be removed in v1.0.

        Returns:
            Seconds until available (0.0 if already available)

        Raises:
            ValidationError: If no limits found at any level and no override provided
        """
        # Deprecation warning for use_stored_limits
        if use_stored_limits:
            warnings.warn(
                "use_stored_limits is deprecated and will be removed in v1.0. "
                "Limits are now always resolved from stored config (Entity > Resource > System). "
                "Pass limits parameter as override if needed.",
                DeprecationWarning,
                stacklevel=2,
            )

        check = await self.check_availability(entity_id, resource, needed, limits)
        return check.retry_after_seconds

    # -------------------------------------------------------------------------
    # Stored limits management
    # -------------------------------------------------------------------------

    async def set_limits(
        self,
        entity_id: str,
        limits: list[Limit],
        resource: str = DEFAULT_RESOURCE,
        principal: str | None = None,
    ) -> None:
        """
        Store limit configs for an entity.

        Args:
            entity_id: Entity to set limits for
            limits: Limits to store
            resource: Resource these limits apply to (or _default_)
            principal: Caller identity for audit logging (optional)
        """
        await self._ensure_initialized()
        await self._repository.set_limits(entity_id, limits, resource, principal=principal)

    async def get_limits(
        self,
        entity_id: str,
        resource: str = DEFAULT_RESOURCE,
    ) -> list[Limit]:
        """
        Get stored limit configs for an entity.

        Args:
            entity_id: Entity to get limits for
            resource: Resource to get limits for

        Returns:
            List of stored limits (empty if none)
        """
        await self._ensure_initialized()
        return await self._repository.get_limits(entity_id, resource)

    async def delete_limits(
        self,
        entity_id: str,
        resource: str = DEFAULT_RESOURCE,
        principal: str | None = None,
    ) -> None:
        """
        Delete stored limit configs for an entity.

        Reconciles existing buckets to fallback config (resource/system
        defaults) by syncing limit fields, setting TTL, and removing
        stale limit attributes (issue #327).

        Args:
            entity_id: Entity to delete limits for
            resource: Resource to delete limits for
            principal: Caller identity for audit logging (optional)
        """
        await self._ensure_initialized()

        # Capture old entity limits before deletion (for stale detection)
        old_limits = await self._repository.get_limits(entity_id, resource)

        # Delete entity config (auto-evicts config cache, ADR-122)
        await self._repository.delete_limits(entity_id, resource, principal=principal)

        # Resolve effective fallback limits (entity config gone → resource/system)
        try:
            effective_limits, _ = await self._resolve_limits(
                entity_id, resource, limits_override=None
            )
        except ValidationError:
            # No fallback config — bucket left as-is (acceptance criterion #11)
            return

        # The fallback may have come from the config cache. A stale capacity is
        # merely late, but a stale *soft* stamp admits without limit, so the
        # soft-ness written to the buckets is read uncached (#467, ADR-151).
        fresh_soft = await self._repository.resolve_soft_limits(entity_id, resource)
        effective_limits = [
            replace(lim, soft=fresh_soft.get(lim.name, False)) for lim in effective_limits
        ]

        # Compute stale limit names (in old entity config but not in defaults)
        stale_names = {lim.name for lim in old_limits} - {lim.name for lim in effective_limits}

        # Reconcile bucket to effective defaults
        await self._repository.reconcile_bucket_to_defaults(
            entity_id,
            resource,
            effective_limits,
            stale_limit_names=stale_names if stale_names else None,
        )

    async def list_entities_with_custom_limits(
        self,
        resource: str,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> tuple[list[str], str | None]:
        """
        List all entities that have custom limit configurations.

        Uses GSI3 sparse index for efficient queries. Only entities with
        custom limits for the specified resource are returned.

        Args:
            resource: Resource to filter by.
            limit: Maximum number of entities to return. None for all.
            cursor: Pagination cursor from previous call.

        Returns:
            Tuple of (entity_ids, next_cursor). next_cursor is None if no more results.

        Example:
            # Get all entities with custom limits for gpt-4
            entities, cursor = await limiter.list_entities_with_custom_limits("gpt-4")
            for entity_id in entities:
                print(entity_id)

            # Paginate through results
            while cursor:
                more, cursor = await limiter.list_entities_with_custom_limits(
                    "gpt-4", cursor=cursor
                )
                entities.extend(more)
        """
        await self._ensure_initialized()
        return await self._repository.list_entities_with_custom_limits(resource, limit, cursor)

    async def list_resources_with_entity_configs(self) -> list[str]:
        """
        List all resources that have entity-level custom limit configurations.

        Uses the entity config resources registry for efficient O(1) lookup.

        Returns:
            Sorted list of resource names with at least one entity having custom limits

        Example:
            resources = await limiter.list_resources_with_entity_configs()
            for resource in resources:
                entities, _ = await limiter.list_entities_with_custom_limits(resource)
                print(f"{resource}: {len(entities)} entities with custom limits")
        """
        await self._ensure_initialized()
        return await self._repository.list_resources_with_entity_configs()

    # -------------------------------------------------------------------------
    # Resource-level defaults management
    # -------------------------------------------------------------------------

    async def set_resource_defaults(
        self,
        resource: str,
        limits: list[Limit],
        principal: str | None = None,
    ) -> None:
        """
        Store default limit configs for a resource.

        Resource defaults override system defaults for the specified resource.

        Args:
            resource: Resource name
            limits: Limits to store
            principal: Caller identity for audit logging (optional)
        """
        await self._ensure_initialized()
        await self._repository.set_resource_defaults(resource, limits, principal=principal)

    async def get_resource_defaults(
        self,
        resource: str,
    ) -> list[Limit]:
        """
        Get stored default limit configs for a resource.

        Args:
            resource: Resource name

        Returns:
            List of stored limits (empty if none)
        """
        await self._ensure_initialized()
        return await self._repository.get_resource_defaults(resource)

    async def delete_resource_defaults(
        self,
        resource: str,
        principal: str | None = None,
    ) -> None:
        """
        Delete stored default limit configs for a resource.

        Args:
            resource: Resource name
            principal: Caller identity for audit logging (optional)
        """
        await self._ensure_initialized()
        await self._repository.delete_resource_defaults(resource, principal=principal)

    async def list_resources_with_defaults(self) -> list[str]:
        """List all resources that have default limit configs."""
        await self._ensure_initialized()
        return await self._repository.list_resources_with_defaults()

    # -------------------------------------------------------------------------
    # System-level defaults management
    # -------------------------------------------------------------------------

    async def set_system_defaults(
        self,
        limits: list[Limit],
        on_unavailable: OnUnavailable | None = None,
        principal: str | None = None,
    ) -> None:
        """
        Store system-wide default limits and config.

        System defaults apply to ALL resources unless overridden at resource
        or entity level.

        Args:
            limits: Limits to store (apply globally to all resources)
            on_unavailable: Behavior when DynamoDB unavailable (optional)
            principal: Caller identity for audit logging (optional)
        """
        await self._ensure_initialized()
        on_unavailable_action: OnUnavailableAction | None = (
            on_unavailable.value if on_unavailable else None
        )
        await self._repository.set_system_defaults(
            limits, on_unavailable=on_unavailable_action, principal=principal
        )

    async def get_system_defaults(self) -> tuple[list[Limit], OnUnavailable | None]:
        """
        Get system-wide default limits and config.

        Returns:
            Tuple of (limits, on_unavailable). on_unavailable may be None if not set.
        """
        await self._ensure_initialized()
        limits, on_unavailable_action = await self._repository.get_system_defaults()
        on_unavailable = OnUnavailable(on_unavailable_action) if on_unavailable_action else None
        return limits, on_unavailable

    async def delete_system_defaults(
        self,
        principal: str | None = None,
    ) -> None:
        """
        Delete all system-wide default limits and config.

        Args:
            principal: Caller identity for audit logging (optional)
        """
        await self._ensure_initialized()
        await self._repository.delete_system_defaults(principal=principal)

    # -------------------------------------------------------------------------
    # Capacity queries
    # -------------------------------------------------------------------------

    async def get_resource_capacity(
        self,
        resource: str,
        limit_name: str,
        parents_only: bool = False,
    ) -> ResourceCapacity:
        """
        Get aggregated capacity for a resource across all entities.

        Args:
            resource: Resource to query
            limit_name: Limit name to query
            parents_only: If True, only include parent entities

        Returns:
            ResourceCapacity with aggregated data
        """
        await self._ensure_initialized()
        now_ms = self._repository._now_ms()

        buckets = await self._repository.get_resource_buckets(resource, limit_name)

        # Filter to parents only if requested
        if parents_only:
            parent_ids = set()
            for bucket in buckets:
                entity = await self._repository.get_entity(bucket.entity_id)
                if entity and entity.is_parent:
                    parent_ids.add(bucket.entity_id)
            buckets = [b for b in buckets if b.entity_id in parent_ids]

        # Group buckets by entity_id to deduplicate shards (GHSA-76rv).
        # Each shard stores full undivided capacity; available tokens are
        # distributed across shards.
        entity_buckets: dict[str, list[BucketState]] = {}
        for bucket in buckets:
            entity_buckets.setdefault(bucket.entity_id, []).append(bucket)

        entities: list[EntityCapacity] = []
        total_capacity = 0
        total_available = 0

        for entity_id, entity_bucket_list in entity_buckets.items():
            capacity = entity_bucket_list[0].capacity
            available = sum(calculate_available(b, now_ms) for b in entity_bucket_list)
            available = min(available, capacity)

            total_capacity += capacity
            total_available += available

            entities.append(
                EntityCapacity(
                    entity_id=entity_id,
                    capacity=capacity,
                    available=available,
                    utilization_pct=(
                        ((capacity - available) / capacity * 100) if capacity > 0 else 0
                    ),
                )
            )

        return ResourceCapacity(
            resource=resource,
            limit_name=limit_name,
            total_capacity=total_capacity,
            total_available=total_available,
            utilization_pct=(
                ((total_capacity - total_available) / total_capacity * 100)
                if total_capacity > 0
                else 0
            ),
            entities=entities,
        )
