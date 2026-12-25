"""Repository protocol for rate limiter data backends.

This module defines the RepositoryProtocol that all storage backends must implement.
The protocol uses Python's typing.Protocol with @runtime_checkable decorator,
enabling duck typing and isinstance() checks at runtime.

See ADR-108 for design rationale and ADR-109 for capability matrix.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from .config_cache import CacheStats, ConfigSource
    from .fill_instant import Write, WriteBudget
    from .models import (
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
        UsageSnapshot,
        UsageSummary,
    )


class SpeculativeFailureReason(Enum):
    """Classifies why a speculative write failed (GHSA-76rv).

    Used by the limiter to decide the recovery path without
    inspecting individual BucketState token values. DISABLED means the bucket
    is stamped disabled (ADR-125); the limiter must raise ResourceDisabled
    rather than retry or reshard.

    SCHEDULE_BOUNDARY means the item's ``vu`` (valid-until) has passed, so
    ``tk`` was last materialised under schedule parameters that no longer
    apply (#222 §2.1). The limiter must take the slow path to re-materialise
    — not retry on another shard (every shard crosses the same boundary, so
    it cannot help and would create a shard needlessly) and above all not
    fast-reject, which would report RateLimitExceeded against limits the new
    window may have already raised.

    CONTENTION means the write kept colliding with an in-flight DynamoDB
    transaction on the same item (``TransactionConflictException``, #724)
    after the repository's bounded retries. Nothing was written and there is
    no image. The limiter must take the slow path — never fast-reject (there
    is nothing to judge) and never treat it as the backend being unavailable.
    """

    APP_LIMIT_EXHAUSTED = "app_limit_exhausted"
    WCU_EXHAUSTED = "wcu_exhausted"
    BOTH_EXHAUSTED = "both_exhausted"
    BUCKET_MISSING = "bucket_missing"
    DISABLED = "disabled"
    SCHEDULE_BOUNDARY = "schedule_boundary"
    CONTENTION = "contention"
    # The fill-instant fast path's writes kept being overtaken until the
    # request's write budget ran out (ADR-154): answered as the contended 429.
    UNDECIDED = "undecided"


class QuotaPlanLostError(Exception):
    """A quota shard could not be planned on the bucket as it stands (internal, ADR-157).

    Raised by ``plan_quota_shard`` before anything is debited. Not exported:
    the limiter turns it into a rejection that only under-admits.

    ``contended`` False: the plan was asked at a count above the one shard 0
    stores, read strongly consistently (a collapse the caller had not seen).
    Shard 0 owns the count, so the plan is never made and shard 0 is never
    raised (#877); the cache holds shard 0's answer and the acquire plans
    again from it, as for a lost shard guard.

    ``contended`` True: the bucket's generation kept changing while its
    shards were being read (#880). The caller answers the contended 429.
    """

    def __init__(self, *, contended: bool = False) -> None:
        super().__init__(
            "quota plan lost: the bucket kept changing"
            if contended
            else "quota plan lost: shard 0 stores a lower count"
        )
        self.contended = contended


@dataclass(frozen=True)
class FillInstantWrite:
    """One dripping limit's fill instant on the slow path's rf-locked write (#818).

    The write SETs ``b_{name}_fi`` to ``fill_instant`` and ADDs
    ``consumed_milli`` to ``b_{name}_tc``. It is pinned on what the pass read:
    the stored fill instant, or, for a limit still stored as ``tk``, that
    ``tk`` (and no fill instant), which the write then REMOVEs; and the
    stored base ``cp``/``ra``/``rp`` the fill instant is expressed against.
    """

    fill_instant: int
    consumed_milli: int
    read_fill_instant: int | None
    read_tokens_milli: int | None
    capacity_milli: int
    refill_amount_milli: int
    refill_period_ms: int
    # ADR-154's not-full or full write that moves the read fill instant to
    # ``fill_instant`` (#820): sent instead of the pinned ``SET``, so an
    # admission landing in between does not fail it. None for a conversion or
    # a re-expression, which only the pinned ``SET`` expresses.
    pair: "Write | None" = None


@dataclass
class SpeculativeResult:
    """Result of a speculative UpdateItem attempt.

    Attributes:
        success: True if the speculative write succeeded.
        buckets: On success, deserialized BucketStates from ALL_NEW response.
            Includes the ``wcu`` infrastructure limit bucket state.
        cascade: On success, whether the entity has cascade enabled.
        parent_id: On success, the entity's parent_id (if any).
        old_buckets: On failure, deserialized BucketStates from ALL_OLD response.
            None if the bucket doesn't exist (first acquire).
        parent_result: On cache hit + cascade, nested parent SpeculativeResult
            from parallel UpdateItem. None for cache miss, non-cascade, or failure.
        shard_id: The shard index targeted by this speculative write.
        shard_count: The total shard count read from the bucket item. Used by
            the limiter to decide whether to retry on another shard or double
            shards when the ``wcu`` limit is exhausted.
        pgen: The parent generation stamped on the item (ADR-150), or None
            when the item carries none. A stamp with a generation is
            authoritative for ``cascade`` and ``parent_id`` even when it names
            no parent.
        pinc: The entity incarnation stamped beside ``pgen`` (ADR-150), or
            None. A generation compares only within one incarnation.
        debited_parent_id: On the warm parallel cascade path, the parent the
            nested write in ``parent_result`` went to: the cached parent, which
            the item's ``parent_id`` can contradict after a move (ADR-150).
            None when no parallel parent write was issued.
        stale: On an ``UNDECIDED`` failure, the shard is a sibling of another
            bucket generation than shard 0's (ADR-157, #858): nothing was
            written, and its image says nothing about this bucket.
        soft_debits_lost: On success, the request's soft fill instants whose
            debit, sent after admission (ADR-154), is not known to have
            landed: it gave up or failed (``buckets`` is then the image before
            it), or it skipped a limit the item no longer held (#839). A
            refund must leave these limits out: it would return a debit that
            was never made. Empty when every debit landed, and for a backend
            that debits every limit in its admission write.
    """

    success: bool
    buckets: "list[BucketState]" = field(default_factory=list)
    cascade: bool = False
    parent_id: str | None = None
    old_buckets: "list[BucketState] | None" = None
    parent_result: "SpeculativeResult | None" = None
    shard_id: int = 0
    shard_count: int = 1
    failure_reason: SpeculativeFailureReason | None = None
    # The image carries a **live** `bypass` stamp (#311), one before its
    # deadline (ADR-151 decision 8): on success nothing was spent (the write
    # was bypass-shaped, or an enforce-shaped write was refunded); on failure
    # the bucket is bypassed and the image must not be read as a rejection. An
    # expired stamp is never live: that failure is `SCHEDULE_BOUNDARY`.
    bypassed: bool = False
    pgen: int | None = None
    pinc: str | None = None
    sgen: int | None = None
    debited_parent_id: str | None = None
    stale: bool = False
    soft_debits_lost: frozenset[str] = frozenset()

    @property
    def stamp_is_policy(self) -> bool:
        """Whether the item's ``cascade`` / ``parent_id`` stamp can be trusted.

        A stamp carrying a parent generation is authoritative (ADR-150); one
        without is trusted only when it carries a ``parent_id`` (ADR-146: a
        ``cascade=False`` with no ``parent_id`` and no generation is a bucket an
        older version created for a parent from its child's view, #684).
        """
        return self.pgen is not None or self.parent_id is not None


#: Sentinel default for the tri-state ``disabled`` parameter (ADR-125).
#:
#: ``set_limits`` / ``set_resource_defaults`` do a full-replace write, which
#: would silently drop a stored ``disabled`` value. Defaulting to this sentinel
#: means "leave whatever is stored alone"; passing True/False/None sets, clears
#: or reverts it explicitly. It lives here rather than in repository.py so the
#: contract and its implementation share one object.
PRESERVE_DISABLED: Any = object()

#: Sentinel default for the tri-state ``cascade`` policy parameter (ADR-146),
#: for the same reason: the setters' full-replace write would drop it.
PRESERVE_CASCADE: Any = object()


@runtime_checkable
class RepositoryProtocol(Protocol):
    """
    Protocol for rate limiter data backends.

    All storage backends (DynamoDB, Redis, SQLite, In-Memory) must implement
    this protocol to work with RateLimiter. The protocol is divided into:

    - **Properties**: Backend identification and configuration
    - **Lifecycle**: Connection management
    - **Entity operations**: CRUD for rate-limited entities
    - **Bucket operations**: Token bucket state management
    - **Limit config**: Stored limit configurations at entity/resource/system level
    - **Version management**: Schema and Lambda version tracking
    - **Audit logging**: Security audit trail
    - **Usage snapshots**: Historical consumption tracking

    Example:
        # Custom backend implementation
        class MyBackend:
            @property
            def region(self) -> str | None:
                return "us-east-1"

            async def get_entity(self, entity_id: str) -> Entity | None:
                ...

        # Duck typing - no inheritance needed
        repo = MyBackend()
        assert isinstance(repo, RepositoryProtocol)  # True at runtime
    """

    # -------------------------------------------------------------------------
    # Properties
    # -------------------------------------------------------------------------

    @property
    def region(self) -> str | None:
        """AWS region (or None for local/in-memory backends)."""
        ...

    @property
    def endpoint_url(self) -> str | None:
        """Custom endpoint URL (e.g., LocalStack, local DynamoDB)."""
        ...

    @property
    def stack_name(self) -> str:
        """CloudFormation stack name."""
        ...

    @property
    def table_name(self) -> str:
        """DynamoDB table name (same as stack_name)."""
        ...

    @property
    def namespace_name(self) -> str:
        """The human-readable namespace name."""
        ...

    @property
    def namespace_id(self) -> str:
        """The opaque namespace ID used in DynamoDB keys."""
        ...

    @property
    def _bucket_ttl_refill_multiplier(self) -> int:
        """Multiplier for bucket TTL calculation (Issue #271)."""
        ...

    # -------------------------------------------------------------------------
    # Clock
    # -------------------------------------------------------------------------

    def _stamp_deadline(self, now_ms: int) -> int:
        """The deadline a ``bypass`` or soft stamp written now carries (ADR-151).

        At most this writer's ``stamp_ttl`` after ``now_ms``, which must be no
        later than the uncached config read that justifies the stamp.
        """
        ...

    def _now_ms(self) -> int:
        """Current time in epoch milliseconds — the token-bucket clock.

        Every millisecond-resolution read that feeds refill math, an ``rf``
        stamp or a bucket TTL goes through here — in the limiter, in the
        lease and inside the backend alike — which makes it the one seam a
        test patches to control that clock deterministically, with no
        sleeping and no patching of the global ``time`` module (which would
        also move moto's and botocore's clocks). Issue #430.

        **It is not the library's only clock.** ``config_cache`` measures its
        TTL in *seconds* against ``time.time()`` and is deliberately out of
        scope for #430. Advancing this seam therefore ages buckets but not
        cached config: a test that jumps an hour still resolves whatever
        limits the cache held before the jump, until the 60s wall-clock TTL
        expires or ``invalidate_config_cache()`` is called. A test that needs
        a *config* change to take effect at a controlled instant must
        invalidate the cache explicitly.

        **One instant per write, not per acquire.** A caller that reads the
        clock threads the value onward (see ``speculative_consume``'s
        ``now_ms``) so that a single speculative ``UpdateItem`` — its ``ttl``
        stamp, its TTL-expiry guard and the caller's admission decision —
        agrees on one instant. The slow path deliberately reads again: it
        runs after a ``BatchGetItem`` and then commits a transaction, and
        inheriting the fast path's instant across those round trips would
        stamp ``rf`` in the past and under-refill every bucket it writes. A
        full ``acquire()`` therefore observes:

        ===================================== ========
        Path                                  readings
        ===================================== ========
        Warm speculative fast path            1
        ``speculative_writes=False``          2
        Speculative miss, then the slow path  3
        ===================================== ========
        """
        ...

    @property
    def capabilities(self) -> "BackendCapabilities":
        """
        Declare which extended features this backend supports.

        Returns:
            BackendCapabilities instance with feature flags.

        Example:
            if repo.capabilities.supports_audit_logging:
                events = await repo.get_audit_events(entity_id)
        """
        ...

    async def namespace(
        self,
        name: str,
        *,
        on_unavailable: "OnUnavailableAction | None" = None,
        bucket_ttl_multiplier: int | None = None,
    ) -> "RepositoryProtocol":
        """Return a scoped repository for the given namespace.

        Args:
            name: Namespace name to resolve.
            on_unavailable: Override on_unavailable for this namespace.
            bucket_ttl_multiplier: Override bucket TTL multiplier.

        Returns:
            A repository scoped to the resolved namespace.

        Raises:
            NamespaceNotFoundError: If the namespace is not registered.
        """
        ...

    # -------------------------------------------------------------------------
    # Namespace registry (#369)
    # -------------------------------------------------------------------------

    async def register_namespace(self, namespace: str) -> str:
        """Register a namespace (idempotent). Returns the namespace_id."""
        ...

    async def register_namespaces(self, namespaces: list[str]) -> dict[str, str]:
        """Bulk-register namespaces. Returns ``{name: namespace_id}``."""
        ...

    async def get_namespace(self, namespace: str) -> dict[str, str] | None:
        """Get namespace details by name. Returns dict or ``None``."""
        ...

    async def list_namespaces(self) -> list[dict[str, str]]:
        """List active namespaces. Returns ``[{name, namespace_id, created_at}]``."""
        ...

    async def delete_namespace(self, namespace: str) -> None:
        """Soft-delete a namespace. No-op if not found."""
        ...

    async def recover_namespace(self, namespace_id: str) -> str:
        """Recover a deleted namespace. Returns the namespace name."""
        ...

    async def list_orphan_namespaces(self) -> list[dict[str, str]]:
        """List deleted namespaces. Returns ``[{namespace_id, namespace, deleted_at}]``."""
        ...

    async def purge_namespace(self, namespace_id: str) -> None:
        """Purge all data for a deleted namespace. No-op if not found."""
        ...

    # -------------------------------------------------------------------------
    # Lifecycle
    # -------------------------------------------------------------------------

    async def close(self) -> None:
        """
        Close the backend connection and release resources.

        Must be called when the repository is no longer needed.
        Safe to call multiple times.
        """
        ...

    async def ping(self) -> bool:
        """
        Check if the backend is reachable.

        Returns:
            True if the backend is accessible, False otherwise.
        """
        ...

    # -------------------------------------------------------------------------
    # Infrastructure management
    # -------------------------------------------------------------------------

    async def ensure_infrastructure(self) -> None:
        """
        Ensure backend infrastructure exists.

        For DynamoDB: Creates CloudFormation stack if stack_options was provided
        to the constructor.
        For other backends: May create required resources or be a no-op.

        Uses the options passed to the constructor. No-op if not provided.
        """
        ...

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
    ) -> "Entity":
        """
        Create a new entity.

        Args:
            entity_id: Unique identifier for the entity
            name: Human-readable name (defaults to entity_id)
            parent_id: Parent entity ID for hierarchical limits
            cascade: If True, acquire() will also consume from parent entity
            metadata: Additional key-value metadata
            principal: Caller identity for audit logging

        Returns:
            The created Entity

        Raises:
            EntityExistsError: If entity already exists
        """
        ...

    async def get_entity(self, entity_id: str, *, consistent_read: bool = False) -> "Entity | None":
        """
        Get an entity by ID.

        Args:
            entity_id: Entity identifier
            consistent_read: Read strongly consistently, for a caller that must
                see a write it just made

        Returns:
            Entity if found, None otherwise
        """
        ...

    async def delete_entity(
        self,
        entity_id: str,
        principal: str | None = None,
    ) -> None:
        """
        Delete an entity and all related records.

        Args:
            entity_id: Entity to delete
            principal: Caller identity for audit logging

        Raises:
            RateLimiterUnavailable: The backend could not delete every record.
                What was deleted is audited, and calling ``delete_entity``
                again finishes the rest.
        """
        ...

    async def get_children(self, parent_id: str) -> "list[Entity]":
        """
        Get all child entities of a parent.

        Args:
            parent_id: Parent entity ID

        Returns:
            List of child entities
        """
        ...

    async def set_parent(
        self,
        entity_id: str,
        parent_id: str | None,
        *,
        principal: str | None = None,
    ) -> int:
        """
        Move an entity to a new parent, or to no parent (ADR-150).

        Updates the entity's parent and makes every one of its bucket items
        name the new parent, so the next acquire debits it wherever the cascade
        policy (ADR-146) says the entity cascades. Consumption already charged
        to the old parent stays there.

        Args:
            entity_id: Entity to move.
            parent_id: The new parent, which must exist, or None for no parent.
            principal: Caller identity for audit logging.

        Returns:
            Number of bucket items restamped.

        Raises:
            ValidationError: The move would make the entity its own ancestor.
            EntityNotFoundError: The entity or the new parent does not exist.
            VersionMismatchError: The backend's readers predate parent moves.
            FanoutIncomplete: The move landed but restamping stopped part-way;
                repeating the call finishes it.
        """
        ...

    async def restamp_owner_if_current(
        self, entity_id: str, resource: str, shard_id: int, incarnation: str
    ) -> bool:
        """
        Claim a bucket stamped by another incarnation, if this one is current (ADR-150).

        The slow path's owner stamp only overwrites a stamp of its own
        incarnation, because its META read is eventually consistent and may be
        a deleted predecessor's. When that pin is lost to another incarnation,
        one strongly consistent META read settles it: if ``incarnation`` is
        current, the bucket is a predecessor's leftover and is restamped with
        the current owner (``cascade``, ``parent_id``, generation and
        incarnation), never lowering a newer stamp; if not, it is left alone.

        Args:
            entity_id: The bucket's owner.
            resource: The bucket's resource.
            shard_id: The bucket's shard.
            incarnation: The incarnation the caller's pass read.

        Returns:
            Whether the bucket was restamped.
        """
        ...

    # -------------------------------------------------------------------------
    # Bucket operations
    # -------------------------------------------------------------------------

    async def get_bucket(
        self,
        entity_id: str,
        resource: str,
        limit_name: str,
        shard_id: int = 0,
    ) -> "BucketState | None":
        """
        Get a token bucket by entity/resource/limit.

        Args:
            entity_id: Entity owning the bucket
            resource: Resource name (e.g., "gpt-4")
            limit_name: Limit name (e.g., "tpm", "rpm")

        Returns:
            BucketState if found, None otherwise
        """
        ...

    async def get_buckets(
        self,
        entity_id: str,
        resource: str | None = None,
        shard_id: int = 0,
    ) -> "list[BucketState]":
        """
        Get token buckets for an entity.

        When resource is specified, fetches the bucket at the given shard_id.
        When resource is None, uses GSI3 to discover all buckets across
        resources and shards.

        Args:
            entity_id: Entity owning the buckets
            resource: Resource name filter (None for all resources)
            shard_id: Shard to fetch when resource is specified

        Returns:
            List of bucket states
        """
        ...

    async def get_bucket_shards(self, entity_id: str, resource: str) -> "list[BucketState]":
        """
        Get every shard of one (entity, resource), including one created just now (#791).

        The read behind ``RateLimiter.check_availability()``. Must return a
        bucket written immediately before the call — on DynamoDB, shard 0 is
        read by key beside the eventually consistent GSI3 discovery, and the
        read is strongly consistent. Omits the reserved ``wcu`` limit.

        Optional: the limiter looks it up with ``getattr`` and, on a backend
        without it, falls back to ``get_buckets(entity_id)`` filtered to the
        resource.

        Args:
            entity_id: Entity owning the buckets
            resource: Resource name

        Returns:
            One bucket state per application limit per existing shard
        """
        ...

    async def get_or_create_bucket(
        self,
        entity_id: str,
        resource: str,
        limit: "Limit",
    ) -> "BucketState":
        """
        Get an existing bucket or create a new one with the given limit.

        This is the primary method for initializing token buckets. If a bucket
        exists, it is returned. If not, a new bucket is created with capacity
        set to the limit's capacity.

        Args:
            entity_id: Entity owning the bucket
            resource: Resource name (e.g., "gpt-4")
            limit: Limit configuration for the bucket

        Returns:
            Existing or newly created BucketState
        """
        ...

    # TODO(#260): Move batch_get methods to a capability-gated protocol.
    # Review all batch_get call sites for proper capability checks.

    async def batch_get_buckets(
        self,
        keys: list[tuple[str, str, int]],
    ) -> dict[tuple[str, str, str], "BucketState"]:
        """
        Batch get composite buckets in a single call.

        Args:
            keys: List of (entity_id, resource, shard_id) tuples. The shard
                is part of a bucket item's identity (GHSA-76rv); callers pass
                the shard the acquire selected rather than assuming shard 0.

        Returns:
            Dict mapping (entity_id, resource, limit_name) to BucketState.
        """
        ...

    async def batch_get_entity_and_buckets(
        self,
        entity_id: str,
        bucket_keys: list[tuple[str, str, int]],
    ) -> tuple["Entity | None", dict[tuple[str, str, str], "BucketState"]]:
        """
        Fetch entity metadata and composite buckets in a single call.

        Args:
            entity_id: Entity whose metadata to include
            bucket_keys: List of (entity_id, resource, shard_id) for composite
                buckets

        Returns:
            Tuple of (entity_or_none, bucket_dict).
        """
        ...

    def select_shard(
        self,
        entity_id: str,
        resource: str,
        shard_id: int | None = None,
        shard_count: int | None = None,
        avoid: frozenset[int] = frozenset(),
    ) -> tuple[int, int]:
        """
        Pick the bucket shard an acquire should target (GHSA-76rv, issue #439).

        Args:
            entity_id: Entity owning the bucket
            resource: Resource name
            shard_id: Explicit shard to honour verbatim, or None to draw one
                at random from the shard_count
            shard_count: Count the caller observed (a speculative failure
                image), or None to read the entity cache
            avoid: Shards known not to fit the request (ADR-147); the draw
                is uniform over the others. Passed only when non-empty.

        Returns:
            Tuple of (shard_id, shard_count) where shard_count is the given
            or cached value for this (entity, resource), defaulting to 1.
        """
        ...

    async def get_resource_buckets(
        self,
        resource: str,
        limit_name: str | None = None,
    ) -> "list[BucketState]":
        """
        Get all buckets for a resource across all entities.

        Used for capacity reporting and aggregation.

        Args:
            resource: Resource name
            limit_name: Optional filter by limit name

        Returns:
            List of bucket states
        """
        ...

    def build_bucket_put_item(
        self,
        state: "BucketState",
        ttl_seconds: int = 86400,
    ) -> dict[str, Any]:
        """
        Build a transaction item for upserting a bucket.

        This is a synchronous method used to build transaction payloads.

        Args:
            state: Bucket state to persist
            ttl_seconds: Time-to-live for the record

        Returns:
            Transaction item dict for use with transact_write
        """
        ...

    def build_owner_check(
        self, entity_id: str, *, exists: bool, pgen: int | None, pinc: str | None
    ) -> dict[str, Any]:
        """Build the ``ConditionCheck`` that pins a bucket create to its owner's META (ADR-150).

        A transaction item asserting the owner's META still holds the parent
        generation and incarnation the create read, or is still absent when
        ``exists`` is False. Rides in the create's own transaction, so a move
        landing between the read and the create cancels it.
        """
        ...

    def build_composite_create(
        self,
        entity_id: str,
        resource: str,
        states: "list[BucketState]",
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

        Args:
            entity_id: Entity owning the bucket
            resource: Resource name
            states: BucketState objects for each limit
            now_ms: Current timestamp in milliseconds
            ttl_seconds: TTL in seconds from now, or None to omit TTL
            cascade: Whether the entity has cascade enabled
            parent_id: The entity's parent_id (if any)
            vu: Valid-until stamp in epoch ms, or None to omit (#222 §2.1)
            rf_ms: The ``rf`` to stamp, or None for ``now_ms`` (ADR-140)
            bypass_until_ms: The ``bypass`` stamp's deadline for a bucket
                created under bypass (#311, ADR-151), or None to stamp none
            sgen: The bucket generation to stamp (ADR-157), or None to stamp
                none (the item then reads as generation 0). A custom backend
                must accept this keyword (v0.19.0).
            pgen: The owner's parent generation read with ``cascade`` /
                ``parent_id`` (ADR-150), or None to stamp none
            pinc: The owner's incarnation read with ``pgen``, or None
        """
        ...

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
        seeds: "dict[str, BucketState] | None" = None,
        pin_shard_count: int | None = None,
        applied_windows: dict[str, int] | None = None,
        grant_counts: dict[str, int] | None = None,
        owner: tuple[bool, str | None] | None = None,
        pin_vu: bool = False,
        expected_vu: int | None = None,
        soft_stamps: "dict[str, int | None] | None" = None,
        soft_trusted: frozenset[str] = frozenset(),
        owner_pgen: int | None = None,
        owner_pinc: str | None = None,
        read_tokens: dict[str, int] | None = None,
        cleared_top_ups: Sequence[str] = (),
        bypass_stamp: tuple[int | None, int | None] | None = None,
        soft_reads: dict[str, int | None] | None = None,
        fill_instants: "dict[str, FillInstantWrite] | None" = None,
        expressed: tuple[int, int | None] | None = None,
        pin_shard_count_equal: int | None = None,
        count_write: bool = False,
    ) -> dict[str, Any]:
        """Build an UpdateItem for the normal write path (ADR-115 path 2).

        ``fill_instants`` (#818): limits stored, or converted, as fill
        instants, written as :class:`FillInstantWrite` describes instead of by
        ``ADD tk``; a name here is in none of ``consumed``, ``refill_amounts``
        or ``read_tokens``. ``expressed`` is ``(xi, read)``: the expression
        instant the write stamps, pinned on the one read (absent when None).
        ``pin_shard_count_equal`` pins ``shard_count`` on the count the fill
        instants were computed at.

        ``count_write`` (#848, v0.18.1): ``ADD`` one write (1000 millitokens)
        to the reserved ``wcu`` limit's counter ``b_wcu_tc``, never its
        balance, so the counter a client splits a shard on counts slow-path
        writes too. A backend must accept the keyword; one that ignores it
        only under-counts, so a hot shard loaded through the slow path is split
        later.

        ``read_tokens`` (limit name -> ``tk`` as read) pins every limit whose
        refill delta is positive on ``tk <= :read``, so a credit landing
        between the read and the write fails the write rather than having the
        refill stack on it (#730).

        ``owner`` is ``(cascade, parent_id)`` from the item owner's META, read
        this pass: when given, both stamps are rewritten so the fast path's
        denormalised copy is repaired (#684). ``None`` leaves them as stored.
        ``owner_pgen`` is the owner's parent generation read with them
        (ADR-150): stamped beside them, and the write is pinned on not
        lowering it, so a pass that read META before a move cannot undo it.
        ``owner_pinc`` is the owner's incarnation: the pin passes over a stamp
        of another incarnation, whose generation is not comparable.

        ``pin_vu``: when the write sets or removes ``vu``, require it to still be
        ``expected_vu`` (absent when None), the value the caller read, so a
        limit-change fan-out's ``vu = 0`` stamped after the read survives (#701).

        Args:
            entity_id: Entity owning the bucket
            resource: Resource name
            consumed: Amount consumed per limit (millitokens)
            refill_amounts: Refill amount per limit (millitokens)
            now_ms: Current timestamp in milliseconds
            expected_rf: Expected refill timestamp for optimistic lock
            ttl_seconds: TTL behavior (None=no change, 0=remove, >0=set)
            vu: Valid-until stamp in epoch ms, or None to leave it untouched
            clear_vu: REMOVE `vu` rather than leaving it, for a pass that
                knows nothing on the item is scheduled (#222 §2.1)
            windows: Limit name -> ``(window_start_ms, reset_after_seconds)``
                (ADR-139). Only limits whose window rolled on this pass
                appear; ``None`` leaves every `ws` untouched. `ws` and `rsa`
                travel as one pair so neither is ever stamped alone.
            rf_ms: The ``rf`` to stamp, or None for ``now_ms``. The lock still
                compares against ``expected_rf`` (ADR-140)
            window_lengths: Limit name -> ``reset_after_seconds`` to stamp as
                ``rsa`` alone, where the configured length differs from the
                item's and the window did not move (ADR-139)
            seeds: Limit name -> state of a limit missing from this existing
                item (#633), SET in full on this write under
                ``attribute_not_exists(cp) OR attribute_not_exists(tk)``
                rather than ``ADD``ed. Must not also appear in ``consumed``.
            pin_shard_count: The count a quota seed's share, or a reset or
                roll's grant, was sized for; pins
                ``attribute_not_exists(shard_count) OR shard_count <= :sized``
                so a racing doubling cannot leave an oversized quota share for
                the fast path to spend (#633, ADR-145 I4).
            applied_windows: Limit name -> the window start the write leaves
                that limit's balance reflecting, stamped as ``b_{name}_wa``
                (#640) for every window limit on the write. The value read or
                opened, never a copy of the ``ws`` path.
            grant_counts: Limit name -> the shard count a quota reset or roll
                on this write re-granted it at, stamped as ``b_{name}_gc``
                (ADR-145 I3).
            bypass_stamp: ``(deadline, read)``: SET the item's ``bypass``
                stamp to ``deadline`` (REMOVE it when None) from bypass config
                read uncached on this pass, pinned on the deadline read
                (absent when None) (#311, ADR-151); ``None`` leaves it.
            soft_stamps: Limit name -> the ``b_{name}_soft`` deadline to SET,
                or None to REMOVE it, from limits read uncached (#467, ADR-151).
            soft_reads: Limit name -> the soft deadline read off the item
                (None when absent), pinning each stamp write in
                ``soft_stamps``.
        """
        ...

    def build_composite_retry(
        self,
        entity_id: str,
        resource: str,
        consumed: dict[str, int],
        shard_id: int = 0,
        seeds: "dict[str, BucketState] | None" = None,
        soft_trusted: frozenset[str] = frozenset(),
        period_guards: dict[str, tuple[int | None, int | None]] | None = None,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        """Build an UpdateItem for the retry write path (ADR-115 path 3).

        ``period_guards`` (limit name -> ``(reset_edge_ms, window_start_ms)``):
        for each quota the lost write was to reset, roll or open, the retry
        requires that period to be applied already (``rf >= edge``, or
        ``b_{name}_wa = window_start``), so it never spends the previous
        period's balance (#743).

        Must ask for ``ReturnValuesOnConditionCheckFailure=ALL_OLD``: the lease
        reports a failure here from the item's real balance (#633).

        Args:
            entity_id: Entity owning the bucket
            resource: Resource name
            consumed: Amount consumed per limit (millitokens)
            seeds: Limit name -> state of a limit still missing from the item
                (#633), written with ``if_not_exists`` so a limit another
                writer seeded first is debited, never re-seeded.
            now_ms: The instant a soft stamp's deadline is judged against
                (#467, ADR-151): a balance floor is waived only by a stamp
                live at it. None reads the clock.
        """
        ...

    def build_composite_adjust(
        self,
        entity_id: str,
        resource: str,
        deltas: dict[str, int],
        shard_id: int = 0,
        ceilings: "dict[str, CreditCeiling] | None" = None,
        trim: bool = False,
        pin: "CreditPin | None" = None,
        *,
        tokens: bool = True,
        counter: bool = True,
    ) -> dict[str, Any]:
        """Build an UpdateItem for the adjust write path (ADR-115 path 4).

        An ADD for post-hoc correction. Can go negative by design.

        ``tokens=False`` writes ``tc`` only (a bypassed lease, #311);
        ``counter=False`` writes ``tk`` only (a bypass refund).
        Positive delta = consumed more (subtract tokens, add to counter).
        Negative delta = consumed less (add tokens, subtract from counter).

        Args:
            entity_id: Entity owning the bucket
            resource: Resource name
            deltas: Delta per limit (millitokens, positive=consume, negative=release)
            ceilings: Limit name -> ``CreditCeiling``. Each credited limit
                named here is conditioned on its balance staying at or below
                the ceiling after the credit, and on the stored ``cp`` / ``gc``
                the ceiling was computed from (#721); a failed condition raises
                ``ConditionalCheckFailedException`` and the caller re-issues
                the credit with ``trim=True``.
            trim: Build the fallback: the same unconditional ADD plus
                ``SET vu = 0`` in one write, so the speculative fast path cannot
                spend a balance above the ceiling before a slow pass clamps it.
            pin: The item's (``shard_count``, ``vu``, item-level schedule
                strings) the ceilings were computed against (``None`` =
                absent), pinned beside them: a doubling, a schedule change or a
                reset may have lowered the real ceiling.
        """
        ...

    async def transact_write(
        self, items: list[dict[str, Any]], client_request_token: str | None = None
    ) -> dict[str, Any] | None:
        """
        Execute a write of one or more items.

        Single-item batches use the corresponding single-item API (PutItem,
        UpdateItem, or DeleteItem) to halve WCU cost. Multi-item batches use
        TransactWriteItems for atomicity.

        Args:
            items: List of transaction items from build_bucket_put_item
            client_request_token: Idempotency token for a multi-item
                transaction (ADR-149); ignored for a single item.

        A write must not be applied twice (#731): debits and refunds are
        ``ADD``s. A backend that re-sends a request whose outcome it does not
        know (no reply, a 5xx) must do so idempotently, as a
        ``TransactWriteItems`` is under its ``ClientRequestToken``, or raise
        instead, as the DynamoDB backend does for a single item.

        Returns:
            For a single-item update, the item's attributes after the write
            (``ALL_NEW``), which a later refund pins (#721); otherwise, or when
            a backend cannot say, ``None``.

        Raises:
            TransactionCanceledException: If multi-item transaction fails
            ConditionalCheckFailedException: If single-item condition fails
        """
        ...

    async def write_each(self, items: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
        """
        Write items independently without cross-item atomicity.

        Each item is dispatched as a single PutItem, UpdateItem, or DeleteItem
        call (1 WCU each). Use for unconditional writes (e.g., ADD adjustments)
        where partial success is acceptable.

        Args:
            items: List of items to write independently

        Returns:
            One entry per item: the attributes an UpdateItem returned (when the
            item asked for ``ReturnValues``), else an empty dict. A backend may
            return ``None``; no caller depends on the result.
        """
        ...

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
    ) -> "list[BucketState] | None":
        """Debit fill instants with no admission test: ADR-154's debit pair (ADR-155).

        Each limit in ``debits`` (millitokens) records ``max(z, t) + c / r``,
        retried with a fresh stamp until one lands. With ``attempts`` it is
        given up after that many failed writes (returns None); without, it
        raises ``RateLimiterUnavailable`` rather than drop the debt. A limit
        the item no longer stores as a fill instant (the item deleted or swept,
        the limit removed) has no debt to keep and is skipped; with none left
        it returns None (#839).

        ``generation`` (v0.19.0) is the bucket generation the debt was made in
        (ADR-157): a debit for a shard N>0 that a collapse of that generation
        closed or deleted is written to shard 0, where the shard's balance
        moves. The lease passes it; a backend with no shard collapse ignores it.
        """
        ...

    async def return_fill_instants(
        self,
        entity_id: str,
        resource: str,
        shard_id: int,
        returns: "dict[str, tuple[int, BucketState]]",
        *,
        expressed_ms: int,
        shard_count: int,
        counter: bool = True,
        reserved: dict[str, int] | None = None,
    ) -> bool:
        """Return fill-instant debits exactly (ADR-155, #819).

        ``returns`` maps a limit to the millitokens returned and the state the
        debit was computed against. Each fill instant moves back by the debit's
        span (``ADD b_{name}_fi -c·S·rp``, and ``tc`` back unless ``counter`` is
        False) with no balance condition, pinned on the fill instant existing,
        the state's stored ``cp`` / ``ra`` / ``rp``, ``shard_count`` and
        ``expressed_ms`` (the item's ``xi``). Returns False when a pin failed and
        the return was dropped (an under-admission).

        ``shard_count`` is the count the debit was made at. A return that finds
        its shard split since (ADR-156) is spread over that shard and the shards
        split from it (#857), since the raise may have moved the room the debit
        made. ``reserved`` maps a limit to the caller's own debit in
        millitokens, the most of its return that may land on another shard; a
        limit it does not name may follow whole. It counts only a debit known
        to have landed that every raise since split too: one made at or below
        ``shard_count`` in the same bucket generation (ADR-157), or, after a
        collapse of the bucket, on the one shard it left. A backend must
        accept the keyword from v0.19.0; one that never splits a shard can
        ignore it.
        """
        ...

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
        write_budget: "WriteBudget | None" = None,
    ) -> SpeculativeResult:
        """Attempt speculative UpdateItem with condition check.

        ``write_budget`` (ADR-154, #819): the writes the acquire may still send
        on items storing fill instants, shared by every resource of a
        multi-resource acquire; the limiter passes it only then.

        Issues an UpdateItem with ADD -consumed and condition
        ``attribute_exists(PK) AND tk >= consumed`` for each limit.
        Uses ``ReturnValuesOnConditionCheckFailure=ALL_OLD`` to return
        the current item state on failure.

        Args:
            entity_id: Entity owning the bucket
            resource: Resource name
            consume: Amount per limit (tokens, not milli)
            ttl_seconds: TTL in seconds from now, or None for no TTL change
            shard_id: Explicit shard to target (skips random selection and
                cascade logic). None means auto-select from entity cache.
            now_ms: The caller's "now" (issue #430), so one logical
                ``acquire()`` observes one instant. None reads the clock via
                ``_now_ms()`` once inside.
            avoid_shards: Shards the caller knows cannot fit the request
                (ADR-147); the shard is drawn among the others. Passed only
                when non-empty, and only by a limiter whose repository keeps a
                rejection cache, so a backend without one never receives it.
            avoid_parent_shards: The same for the parent's shards on a
                parallel cascade write (ADR-147 phase 2), on the same terms.

        Returns:
            SpeculativeResult with success flag and either:
            - On success: buckets, cascade, parent_id from ALL_NEW
            - On failure with ALL_OLD: old_buckets from ALL_OLD
            - On failure without ALL_OLD: old_buckets is None (bucket missing)
        """
        ...

    async def bump_shard_count(
        self,
        entity_id: str,
        resource: str,
        current_count: int,
    ) -> int:
        """Double shard_count on shard 0 via conditional write.

        Also updates the entity cache with the new shard_count.

        Args:
            entity_id: Entity owning the bucket
            resource: Resource name
            current_count: Expected current shard_count

        Returns:
            The new shard_count; the count shard 0 stores if another writer
            changed it first (larger after another client's doubling, smaller
            after a collapse); or the count already known (current_count, or
            the one the backend learned since) when nothing was doubled: the
            cap, a write that stayed contended, or a throttle, which is not raised
            (the caller is inside ``acquire()``, where it would read as an
            outage, #885). Any other failure is raised; ``acquire()`` logs it
            and decides the request on the shard it has, except an IAM
            denial, which it raises as ``PermissionDenied`` (#751).
        """
        ...

    async def _propagate_window_start(
        self,
        entity_id: str,
        resource: str,
        shard_id: int,
        shard_count: int,
        windows: dict[str, tuple[int, int]],
    ) -> int:
        """Stamp a newly anchored duration window on the entity's other shards (ADR-140).

        One conditional ``SET ws = :new, rsa = :rsa, vu = 0`` per (sibling,
        limit) under ``attribute_exists(PK) AND (attribute_not_exists(ws) OR
        ws <= :new - rsa)`` — a sibling moves only if its own window had ended
        by the new start, so two concurrent openers never re-reset each
        other's shard. Monotonic and idempotent, never touching ``tk``. Each sibling resets
        its own balance under its own ``rf`` lock the next time it
        materialises. Called by ``Lease._commit_initial()`` after a rollover
        write has persisted, which is why it sits on the protocol despite
        being private.

        Args:
            entity_id: Entity owning the shards
            resource: Resource the shards belong to
            shard_id: The writer's own shard, which is skipped
            shard_count: The entity's shard count for this resource
            windows: Limit name -> ``(new_ws_ms, reset_after_seconds)``

        Returns:
            The number of (shard, limit) writes that applied; 0 without any
            request at ``shard_count <= 1``.
        """
        ...

    async def plan_quota_shard(
        self,
        entity_id: str,
        resource: str,
        limits: Sequence["Limit"],
        shard_id: int,
        shard_count: int,
        now_ms: int,
    ) -> tuple[int, dict[str, "QuotaGrant"], list["QuotaDonorDebit"]]:
        """Plan the grant of every quota in ``limits`` for shard ``shard_id`` (ADR-145).

        Reads the siblings once and decides per quota a move off the
        current-period sibling covering this slot, or a fresh grant when none
        does (``models.plan_quota_grant``). The count is the largest of
        ``shard_count`` and every sibling's stored count; a lagging sibling
        has it raised before a fresh grant (design §8 R5). Writes nothing
        else: the debits ride in the acquire's own transaction.

        Args:
            entity_id: Entity owning the shards
            resource: Resource the shards belong to
            limits: The limits being created or seeded; non-quotas are ignored
            shard_id: The shard being created or seeded
            shard_count: The caller's shard count
            now_ms: The pass's clock reading

        Returns:
            ``(count, {quota_name: QuotaGrant}, debits)``; a quota absent from
            the grants takes its full share.
        """
        ...

    async def repair_created_quota_shard(
        self,
        entity_id: str,
        resource: str,
        shard_id: int,
        created_count: int,
        quota_names: Sequence[str],
    ) -> bool:
        """Raise a just-created quota shard whose count a doubling overtook (ADR-145).

        One strongly consistent read of shard 0's ``shard_count``; when it is
        higher than ``created_count``, the created item's count is raised with
        its current grant size frozen (``gc = if_not_exists(gc, :old)``).

        Returns:
            True when the created item was raised.
        """
        ...

    def build_quota_donor_debits(
        self, entity_id: str, resource: str, debits: Sequence["QuotaDonorDebit"]
    ) -> list[dict[str, Any]]:
        """The donor side of each ADR-145 move, one ``Update`` per donor shard.

        Conditioned on the donor still holding the tokens, still at the grant
        count read (or carrying none and at that shard count), and its grant
        still in the current period. Several quotas moving off one donor
        share one ``Update``.
        """
        ...

    async def get_shard_window_starts(
        self,
        entity_id: str,
        resource: str,
        limit_names: list[str],
        shard_id: int = 0,
    ) -> dict[str, int]:
        """Read one shard's duration-window starts, to seed a shard being created (ADR-140).

        A shard created mid-window joins the window in progress rather than
        opening its own, so the create path reads the ``ws`` it would inherit
        from shard 0 — the source of truth for ``shard_count`` already.

        The read must be **strongly consistent**: a stale pre-roll ``ws`` looks
        ended, and the caller would then grant the new shard a fresh full share
        instead of the ADR-145 move from the window shard 0 just opened.

        Args:
            entity_id: Entity whose shard is being created. On a cascade create
                this is the parent for the parent's shard, never the child.
            resource: Resource name
            limit_names: The limits to look for
            shard_id: The shard to read. Defaults to 0.

        Returns:
            ``{limit_name: window_start_ms}``. A limit absent from the result
            has no window on that shard, or the shard does not exist.
        """
        ...

    async def reconcile_bucket_to_defaults(
        self,
        entity_id: str,
        resource: str,
        effective_limits: "list[Limit]",
        stale_limit_names: set[str] | None = None,
    ) -> None:
        """Reconcile bucket to effective defaults after config deletion (issue #327).

        Updates limit fields to match effective limits, sets TTL, and removes
        stale limit attributes. No-op if bucket doesn't exist.

        Args:
            entity_id: Entity owning the bucket
            resource: Resource name
            effective_limits: New effective limits (resource/system defaults)
            stale_limit_names: Limit names to REMOVE from bucket
        """
        ...

    # -------------------------------------------------------------------------
    # Limit config operations
    # -------------------------------------------------------------------------

    async def set_limits(
        self,
        entity_id: str,
        limits: "list[Limit]",
        resource: str = "_default_",
        principal: str | None = None,
        *,
        disabled: "bool | str | None" = PRESERVE_DISABLED,
        cascade: "bool | None" = PRESERVE_CASCADE,
    ) -> None:
        """
        Store limit configs for an entity.

        Args:
            entity_id: Entity to configure
            limits: Limit configurations
            resource: Resource these limits apply to
            principal: Caller identity for audit logging
            cascade: Tri-state cascade policy (ADR-146); defaults to preserving
                the stored value. An explicit value fans out to buckets.
        """
        ...

    async def get_limits(
        self,
        entity_id: str,
        resource: str = "_default_",
    ) -> "list[Limit]":
        """
        Get stored limit configs for an entity.

        Args:
            entity_id: Entity to query
            resource: Resource to get limits for

        Returns:
            List of limits (empty if none configured)
        """
        ...

    async def delete_limits(
        self,
        entity_id: str,
        resource: str = "_default_",
        principal: str | None = None,
    ) -> None:
        """
        Delete stored limit configs for an entity.

        Args:
            entity_id: Entity to delete limits for
            resource: Resource to delete limits for
            principal: Caller identity for audit logging
        """
        ...

    async def list_entities_with_custom_limits(
        self,
        resource: str,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> tuple[list[str], str | None]:
        """
        List all entities that have custom limit configurations for a resource.

        Uses GSI3 sparse index for efficient queries.

        Args:
            resource: Resource to filter by (required).
            limit: Maximum number of entities to return. None for all.
            cursor: Pagination cursor from previous call. None for first page.

        Returns:
            Tuple of (entity_ids, next_cursor). next_cursor is None if no more results.
        """
        ...

    async def list_resources_with_entity_configs(self) -> list[str]:
        """
        List all resources that have entity-level custom limit configurations.

        Uses the entity config resources registry for efficient O(1) lookup.

        Returns:
            Sorted list of resource names with at least one entity having custom limits
        """
        ...

    # -------------------------------------------------------------------------
    # Resource-level defaults
    # -------------------------------------------------------------------------

    async def set_resource_defaults(
        self,
        resource: str,
        limits: "list[Limit]",
        principal: str | None = None,
        *,
        disabled: "bool | str | None" = PRESERVE_DISABLED,
        cascade: "bool | None" = PRESERVE_CASCADE,
    ) -> None:
        """
        Store default limits for a resource.

        Resource defaults apply to all entities accessing this resource
        unless overridden at the entity level.

        Args:
            resource: Resource name
            limits: Default limits
            principal: Caller identity for audit logging
        """
        ...

    async def get_resource_defaults(self, resource: str) -> "list[Limit]":
        """
        Get default limits for a resource.

        Args:
            resource: Resource name

        Returns:
            List of limits (empty if none configured)
        """
        ...

    async def delete_resource_defaults(
        self,
        resource: str,
        principal: str | None = None,
    ) -> None:
        """
        Delete default limits for a resource.

        Args:
            resource: Resource name
            principal: Caller identity for audit logging
        """
        ...

    async def list_resources_with_defaults(self) -> list[str]:
        """
        List all resources that have default limits configured.

        Returns:
            List of resource names
        """
        ...

    # -------------------------------------------------------------------------
    # System-level defaults
    # -------------------------------------------------------------------------

    async def set_system_defaults(
        self,
        limits: "list[Limit]",
        on_unavailable: "OnUnavailableAction | None" = None,
        principal: str | None = None,
    ) -> None:
        """
        Store system-wide default limits and config.

        System defaults apply to ALL resources unless overridden.

        Args:
            limits: Global default limits
            on_unavailable: Behavior when backend unavailable ("allow" or "block")
            principal: Caller identity for audit logging
        """
        ...

    async def get_system_defaults(self) -> "tuple[list[Limit], OnUnavailableAction | None]":
        """
        Get system-wide default limits and config.

        Returns:
            Tuple of (limits, on_unavailable). on_unavailable may be None.
        """
        ...

    async def delete_system_defaults(
        self,
        principal: str | None = None,
    ) -> None:
        """
        Delete all system-wide defaults.

        Args:
            principal: Caller identity for audit logging
        """
        ...

    # -------------------------------------------------------------------------
    # Version management
    # -------------------------------------------------------------------------

    async def get_version_record(self) -> dict[str, Any] | None:
        """
        Get the infrastructure version record.

        Returns:
            Version record with schema_version, lambda_version, etc.
            None if no version record exists.
        """
        ...

    async def require_reset_after_readers(self, limits: list["Limit"]) -> None:
        """Refuse ``reset_after`` limits the stack's Lambdas cannot read (#638).

        Called by ``acquire(limits=...)`` before anything is written. Free when
        no limit carries ``reset_after``, and free when the backend already
        knows its readers are new enough.

        Raises:
            VersionMismatchError: the readers predate ``reset_after``.
        """
        ...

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
                keeps the stored minimum (``"0.0.0"`` when there is none), so
                a deploy or upgrade never lowers it (#638).
            updated_by: Identifier of what performed the update
        """
        ...

    # -------------------------------------------------------------------------
    # Audit logging
    # -------------------------------------------------------------------------

    async def get_audit_events(
        self,
        entity_id: str,
        limit: int = 100,
        start_event_id: str | None = None,
    ) -> "list[AuditEvent]":
        """
        Get audit events for an entity.

        Args:
            entity_id: Entity to query
            limit: Maximum events to return
            start_event_id: Pagination cursor (event ID to start after)

        Returns:
            List of audit events, most recent first
        """
        ...

    # -------------------------------------------------------------------------
    # Usage snapshots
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
    ) -> "tuple[list[UsageSnapshot], dict[str, Any] | None]":
        """
        Query usage snapshots with filtering and pagination.

        Args:
            entity_id: Entity to query (uses primary key)
            resource: Resource filter (required if entity_id is None)
            window_type: Filter by "hourly" or "daily"
            start_time: Filter snapshots >= this timestamp (ISO format)
            end_time: Filter snapshots <= this timestamp (ISO format)
            limit: Maximum items per page
            next_key: Pagination cursor from previous call

        Returns:
            Tuple of (snapshots, next_key). next_key is None if no more results.

        Raises:
            ValueError: If neither entity_id nor resource is provided
        """
        ...

    async def get_usage_summary(
        self,
        entity_id: str | None = None,
        resource: str | None = None,
        window_type: str | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
    ) -> "UsageSummary":
        """
        Aggregate usage across snapshots into a summary.

        Args:
            entity_id: Entity to query
            resource: Resource filter
            window_type: Filter by "hourly" or "daily"
            start_time: Filter snapshots >= this timestamp
            end_time: Filter snapshots <= this timestamp

        Returns:
            UsageSummary with total, average, and time range

        Raises:
            ValueError: If neither entity_id nor resource is provided
        """
        ...

    # -------------------------------------------------------------------------
    # Config resolution (ADR-122)
    # -------------------------------------------------------------------------

    async def resolve_limits(
        self,
        entity_id: str,
        resource: str,
        disabled_out: "dict[tuple[str, str], bool | str | None] | None" = None,
        cascade_out: "dict[tuple[str, str], bool | str | None] | None" = None,
    ) -> "tuple[list[Limit] | None, OnUnavailableAction | None, ConfigSource | None]":
        """
        Resolve effective limits using the four-level config hierarchy.

        Resolution order (first non-empty wins):
        1. Entity-level config for this specific resource
        2. Entity-level ``_default_`` config (fallback for all resources)
        3. Resource-level defaults
        4. System-level defaults

        Backend implementations should use native caching and resolution
        strategies. For DynamoDB, this uses ConfigCache with batched fetch
        optimization.

        Args:
            entity_id: Entity to resolve limits for
            resource: Resource being accessed
            disabled_out: Optional dict receiving the tri-state ``disabled``
                of each config level this call actually read, so a caller
                needing the disable walk too can reuse the read rather than
                issuing a second, identical one (ADR-125). Levels served from
                a backend cache must be omitted — see
                ``resolve_disabled_from_fetched``.
            cascade_out: The same, for the tri-state cascade policy (ADR-146);
                see ``resolve_cascade_from_fetched``.

        Returns:
            Tuple of (limits, on_unavailable, config_source) where:
            - limits: Resolved limits or None if nothing found at any level
            - on_unavailable: System-level unavailability behavior (if any)
            - config_source: "entity", "entity_default", "resource", "system",
                or None if no config found
        """
        ...

    async def resolve_disabled(
        self,
        entity_id: str,
        resource: str,
    ) -> "tuple[bool, str | None]":
        """Resolve the effective disabled state for an entity+resource (ADR-125)."""
        ...

    async def resolve_access(
        self,
        entity_id: str,
        resource: str,
        *,
        consistent_read: bool = False,
        include_limits: bool = False,
        include_system: bool = False,
    ) -> "ConfigAccess":
        """Resolve ``disabled`` and the cascade policy from one uncached read (ADR-146).

        Both walks cover the same config items, so a backend answers them from
        one read. Never from cache, for the reasons ``resolve_disabled`` gives.
        ``consistent_read`` is for a caller resolving a level it just wrote.
        ``include_limits`` also returns each resolved limit's soft-ness in
        ``ConfigAccess.limit_soft`` from the same read (#467);
        ``include_system`` adds the system level to it.
        """
        ...

    def limits_read_fresh(
        self,
        entity_id: str,
        resource: str,
        source: str | None,
        fetched: "dict[tuple[str, str], bool | str | None]",
    ) -> bool:
        """Whether one config fetch read every level that decided the limits (#467).

        ``fetched`` is the ``disabled_out`` of that ``resolve_limits`` call. A
        fresh read is the authority the slow path re-stamps soft-ness from.
        """
        ...

    async def resolve_soft_limits(self, entity_id: str, resource: str) -> "dict[str, bool]":
        """Each resolved limit's soft-ness, read uncached (#467, ADR-151 §6.2).

        Used when the slow path creates or seeds a bucket from limits the
        config cache served: a created bucket's soft stamp must never be stale.
        """
        ...

    def resolve_cascade_from_fetched(
        self,
        entity_id: str,
        resource: str,
        fetched: "dict[tuple[str, str], bool | str | None]",
    ) -> "tuple[bool | None, str | None] | None":
        """Answer the cascade-policy walk from a config fetch, or decline (ADR-146).

        Returns ``(policy, deciding_level)``, ``policy`` None when no level sets
        it; or None when any level is absent from ``fetched``, meaning the
        caller must fall back to ``resolve_access``.
        """
        ...

    async def get_entity_disabled(self, entity_id: str, resource: str) -> "bool | str | None":
        """Read the tri-state disabled flag from an entity config item (ADR-125).

        Returns True/False when set explicitly, None when unset (inherit).
        In the contract because ``cli.py`` reads it directly.
        """
        ...

    async def get_resource_disabled(self, resource: str) -> "bool | str | None":
        """Read the tri-state disabled flag from a resource config item (ADR-125).

        Returns True/False when set explicitly, None when unset (inherit).
        In the contract because ``cli.py`` reads it directly.
        """
        ...

    def resolve_disabled_from_fetched(
        self,
        entity_id: str,
        resource: str,
        fetched: "dict[tuple[str, str], bool | str | None]",
    ) -> "tuple[bool, str | None] | None":
        """Answer the disable walk from a config fetch, or decline (ADR-125).

        Returns None when any level of the walk is absent from ``fetched``,
        meaning the caller must fall back to ``resolve_disabled``. A backend
        must never answer this gate from cached config: with no bucket yet,
        the fast-path guard cannot fire, so a stale value would admit an
        entity to a disabled resource and leave behind an unstamped bucket
        that the completed fan-out will never revisit.
        """
        ...

    def build_bypass_consume(
        self,
        entity_id: str,
        resource: str,
        consumed: dict[str, int],
        shard_id: int = 0,
        *,
        bypass_until_ms: int,
    ) -> dict[str, Any]:
        """The slow path's ``tc``-only write for a bypassed bucket (#311).

        Conditioned on the item carrying a ``bypass`` stamp (any deadline), so a
        bypass cleared since the pass read config fails the write rather than
        admitting unenforced. Renews the stamp to ``bypass_until_ms`` (ADR-151
        decision 8).
        """
        ...

    async def fix_bucket_stamps(
        self,
        entity_id: str,
        resource: str,
        shard_id: int = 0,
        *,
        bypass: tuple[int | None, int | None] | None = None,
        soft: dict[str, tuple[int | None, int | None]] | None = None,
    ) -> bool:
        """Correct a bucket's stamps before a slow-path rejection (ADR-151, review E1).

        ``SET`` or ``REMOVE`` ``bypass`` and each ``b_{name}_soft`` as config
        read uncached says, each given as ``(deadline, read)`` and pinned on
        ``read``; nothing else is written. False when a pin no longer matched.
        Optional: the limiter looks it up with ``getattr``, so a backend
        without it simply skips the correction.
        """
        ...

    def resolve_bypass_from_fetched(
        self,
        entity_id: str,
        resource: str,
        fetched: "dict[tuple[str, str], bool | str | None]",
    ) -> "bool | None":
        """Whether the walk resolves to bypass, from a config fetch, or decline (#311)."""
        ...

    async def disable_resource(self, resource: str, principal: str | None = None) -> int:
        """Disable a resource for all entities without an explicit override (ADR-125)."""
        ...

    async def bypass_resource(self, resource: str, principal: str | None = None) -> int:
        """Bypass a resource: admit everything, debit nothing, count usage (#311)."""
        ...

    async def enable_resource(self, resource: str, principal: str | None = None) -> int:
        """Explicitly enable a resource (stores `disabled: false`)."""
        ...

    async def clear_resource_disabled(self, resource: str, principal: str | None = None) -> int:
        """Remove the resource's explicit disabled value, reverting to inherit."""
        ...

    async def disable_entity(
        self,
        entity_id: str,
        resource: str | None = None,
        principal: str | None = None,
    ) -> int:
        """Disable an entity, for one resource or across all of them (ADR-125)."""
        ...

    async def enable_entity(
        self,
        entity_id: str,
        resource: str | None = None,
        principal: str | None = None,
    ) -> int:
        """Explicitly enable an entity, overriding a disabled resource."""
        ...

    async def bypass_entity(
        self,
        entity_id: str,
        resource: str | None = None,
        principal: str | None = None,
    ) -> int:
        """Bypass an entity, for one resource or across all of them (#311)."""
        ...

    async def clear_entity_disabled(
        self,
        entity_id: str,
        resource: str | None = None,
        principal: str | None = None,
    ) -> int:
        """Remove the entity's explicit disabled value, reverting to inherit."""
        ...

    async def get_resource_cascade(self, resource: str) -> "bool | None":
        """Read the tri-state cascade policy from a resource config item (ADR-146)."""
        ...

    async def get_entity_cascade(self, entity_id: str, resource: str) -> "bool | None":
        """Read the tri-state cascade policy from an entity config item (ADR-146)."""
        ...

    async def set_resource_cascade(
        self, resource: str, cascade: bool, principal: str | None = None
    ) -> int:
        """Set a resource's cascade policy and restamp its buckets (ADR-146)."""
        ...

    async def clear_resource_cascade(self, resource: str, principal: str | None = None) -> int:
        """Remove the resource's cascade policy, reverting to inherit (ADR-146)."""
        ...

    async def set_entity_cascade(
        self,
        entity_id: str,
        cascade: bool,
        resource: str | None = None,
        principal: str | None = None,
    ) -> int:
        """Set an entity's cascade policy, for one resource or all (ADR-146)."""
        ...

    async def clear_entity_cascade(
        self,
        entity_id: str,
        resource: str | None = None,
        principal: str | None = None,
    ) -> int:
        """Remove the entity's cascade policy, reverting to inherit (ADR-146)."""
        ...

    async def reset_bucket(
        self,
        entity_id: str,
        resource: str,
        limits: Sequence[str] | None = None,
        principal: str | None = None,
        idempotency_key: str | None = None,
    ) -> "BucketOperationResult":
        """Restore an entity's balance on one resource to its full share, now (ADR-149).

        Every shard, one rf-locked zero-consumption pass, one transaction; the
        named limits (all when None) back to their full share and a new period.
        """
        ...

    async def top_up(
        self,
        entity_id: str,
        resource: str,
        amounts: dict[str, int],
        principal: str | None = None,
        idempotency_key: str | None = None,
    ) -> "BucketOperationResult":
        """Add whole tokens per limit to an entity's balance on one resource, now (ADR-149).

        A quota gains exactly the amount (above its plan for this period, behind
        the 0.17.0 version gate); a dripping limit at most up to its ceiling.
        """
        ...

    async def resolve_on_unavailable(self) -> "OnUnavailableAction":
        """
        Resolve on_unavailable from system config, with caching fallback.

        Returns the on_unavailable action. Caches the value after first
        successful load for use as fallback when DynamoDB is unreachable.
        Defaults to "block" if no system config and no cached value.
        """
        ...

    async def invalidate_config_cache(self) -> None:
        """
        Invalidate all cached config entries.

        Backends with caching should evict all entries. Backends without
        caching (e.g., Redis with native TTL) should no-op.

        Call after modifying config to force immediate refresh.
        """
        ...

    def get_cache_stats(self) -> "CacheStats":
        """
        Get config cache performance statistics.

        Returns statistics for monitoring cache behavior:
        - hits: Cache hits (avoided backend reads)
        - misses: Cache misses (backend reads performed)
        - size: Current entry count
        - ttl: TTL in seconds

        Backends without caching should return zero-valued stats.

        Returns:
            CacheStats object with cache metrics
        """
        ...
