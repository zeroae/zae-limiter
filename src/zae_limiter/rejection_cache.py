"""Client-side rejection cache: the last bucket state seen (ADR-147, #695).

A conditional write whose condition is false still consumes write capacity, so a
fast rejection costs 1 WCU. Every speculative response already carries the whole
bucket state at no read cost (``ALL_NEW`` on success, ``ALL_OLD`` on failure).
This cache keeps it per (namespace, entity, resource, shard) so the limiter can
project it to "now" and reject a request that cannot fit without a DynamoDB call.

It may only ever be used to **reject** (and to steer a write away from a
shard known to be short). Admission always needs a successful conditional write
that the cache does not build, so the cache cannot over-admit; its only error is
a bounded under-admission (at most ``ttl_seconds``) when tokens return by a
route the projection cannot see — another process's refund, an admin raising a
limit. Phase 3, which admitted through a write built from a cached state, was
withdrawn before release: see ``docs/plans/2026-10-07-adr147-phase3-withdrawn.md``.

Plain synchronous code shared by ``Repository`` and ``SyncRepository``, and by
every ``namespace()`` scope of either. It takes no lock: each operation tolerates
a key that a concurrent caller (the sync thread pool) removed, so a race can
only lose an entry — one more DynamoDB call, never a wrong admit.
"""

import functools
import inspect
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar, cast

from .models import BucketState

_F = TypeVar("_F", bound=Callable[..., Any])


def clears_rejection_cache(method: _F) -> _F:
    """Clear the owner's rejection cache before **and after** an admin write.

    Before, so the write itself is never judged by a stale state; after (in a
    ``finally``), so a state an acquire stored while the write was in flight —
    one taken under the old parameters — does not outlive the call by up to
    the TTL. Works on both ``async def`` (``Repository``) and plain ``def``
    (the generated ``SyncRepository``) methods.
    """
    if inspect.iscoroutinefunction(method):

        @functools.wraps(method)
        async def async_wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
            _clear_caches(self)
            try:
                return await method(self, *args, **kwargs)
            finally:
                _clear_caches(self)

        return cast(_F, async_wrapper)

    @functools.wraps(method)
    def sync_wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        _clear_caches(self)
        try:
            return method(self, *args, **kwargs)
        finally:
            _clear_caches(self)

    return cast(_F, sync_wrapper)


def _clear_caches(owner: Any) -> None:
    """Clear the rejection cache, and the fill images where the owner keeps them (#819).

    A fill image is only ever a guess its write's pins check, but an admin
    write in this process should not leave one behind for the one decision an
    image takes without a write: a request larger than a shard's share.
    """
    owner._rejection_cache.clear()
    fill_images = getattr(owner, "_fill_images", None)
    if fill_images is not None:
        fill_images.clear()


def vu_only_trims(
    vu_ms: int | None, buckets: "list[BucketState] | tuple[BucketState, ...]"
) -> bool:
    """Whether a passed ``vu`` on this item can only lower its balances.

    ``vu = 0`` on an item with no schedule, reset or session window is the
    stamp of a credit above the ceiling (#680) or of a limit change (the param
    sync, which has already written the new settings onto the item). The
    re-materialising pass it forces only trims a balance to its ceiling, so a
    request that cannot fit before that pass cannot fit after it: such an item
    may be judged like any other, rather than forcing a slow pass for every
    rejection. A real timestamp, or any schedule, reset or window, can raise a
    balance (a new window, a reset edge, a scheduled capacity) and still needs
    the slow pass.
    """
    return vu_ms == 0 and all(
        not b.sched
        and not b.reset_sched
        and b.reset_after_seconds is None
        and b.window_start_ms is None
        for b in buckets
    )


#: Default trust window for an entry, in seconds (ADR-147 decision 3).
DEFAULT_REJECTION_CACHE_TTL = 1.0

#: Default maximum number of entries (ADR-147 decision 6).
DEFAULT_REJECTION_CACHE_SIZE = 10_000

_Key = tuple[str, str, str, int]
_BucketKey = tuple[str, str, str]


@dataclass(frozen=True)
class _Entry:
    buckets: tuple[BucketState, ...]
    shard_count: int
    vu_ms: int | None
    ttl_epoch: int | None
    disabled: bool
    stored_at: float
    cascades: bool = False
    parent_id: str | None = None


class RejectionCache:
    """The last bucket state seen per (namespace, entity, resource, shard)."""

    def __init__(
        self,
        ttl_seconds: float = DEFAULT_REJECTION_CACHE_TTL,
        max_entries: int = DEFAULT_REJECTION_CACHE_SIZE,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_seconds < 0:
            raise ValueError(f"rejection_cache_ttl must be >= 0, got {ttl_seconds}")
        if max_entries < 1:
            raise ValueError(f"rejection_cache_size must be >= 1, got {max_entries}")
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._clock = clock
        # Indexed by bucket so a lookup reads one small dict (its shards),
        # never the whole cache: `views` runs on every acquire. `_order` holds
        # every key, least recently stored first, for the size cap.
        self._buckets: dict[_BucketKey, dict[int, _Entry]] = {}
        self._order: dict[_Key, None] = {}
        # A running count of forgets and clears, and each bucket's latest, so
        # the slow path can tell whether a refund landed between its read and
        # its write (#700 review). Bounded like the entries; an evicted bucket
        # answers with the newest evicted count, which only skips a record.
        self._seq = 0
        self._forgotten: dict[_BucketKey, int] = {}
        self._evicted_seq = 0
        self._cleared_seq = 0
        self.local_rejections = 0

    @property
    def enabled(self) -> bool:
        return self.ttl_seconds > 0

    def __len__(self) -> int:
        return len(self._order)

    def store(
        self,
        namespace_id: str,
        entity_id: str,
        resource: str,
        shard_id: int,
        buckets: list[BucketState],
        *,
        shard_count: int,
        vu_ms: int | None,
        ttl_epoch: int | None,
        disabled: bool,
        cascades: bool = False,
        parent_id: str | None = None,
    ) -> None:
        """Remember the state a real DynamoDB response just showed.

        ``cascades`` is the item's own stamp (``cascade`` with a ``parent_id``):
        such a bucket must not be rejected locally, because the parent the
        server would also write can outrank the child's shortfall.
        """
        if not self.enabled:
            return
        bucket_key = (namespace_id, entity_id, resource)
        key = (namespace_id, entity_id, resource, shard_id)
        self._buckets.setdefault(bucket_key, {})[shard_id] = _Entry(
            buckets=tuple(buckets),
            shard_count=shard_count,
            vu_ms=vu_ms,
            ttl_epoch=ttl_epoch,
            disabled=disabled,
            stored_at=self._clock(),
            cascades=cascades,
            parent_id=parent_id,
        )
        # Re-insert so `_order` stays "least recently stored first".
        self._order.pop(key, None)
        self._order[key] = None
        while len(self._order) > self.max_entries:
            try:
                oldest = next(iter(self._order))
            except (StopIteration, RuntimeError):  # pragma: no cover - thread race
                break
            self._drop(oldest)

    def views(
        self,
        namespace_id: str,
        entity_id: str,
        resource: str,
        now_ms: int,
    ) -> dict[int, list[BucketState]]:
        """Bucket states that may be used to reject, keyed by shard.

        Leaves out every entry that cannot be trusted to answer "would this be
        rejected now?": older than the TTL, past its ``vu`` (the parameters may
        have changed), past its bucket TTL (the slow path recreates it full),
        or stamped disabled (``ResourceDisabled`` stays the server's answer).
        Reads only this bucket's shards, whatever the cache holds.
        """
        if not self.enabled:
            return {}
        shards = self._buckets.get((namespace_id, entity_id, resource))
        if not shards:
            return {}
        found: dict[int, list[BucketState]] = {}
        for shard_id, entry in list(shards.items()):
            if self._trusted(entry, now_ms) and not entry.disabled:
                found[shard_id] = list(entry.buckets)
        return found

    def _trusted(self, entry: _Entry, now_ms: int) -> bool:
        """Inside the age cap, before its ``vu`` and before its bucket TTL.

        The one test every read that leads to a local rejection applies, so
        each such decision is bounded by ``ttl_seconds``.
        """
        return not (
            entry.stored_at <= self._clock() - self.ttl_seconds
            or (
                entry.vu_ms is not None
                and entry.vu_ms <= now_ms
                and not vu_only_trims(entry.vu_ms, entry.buckets)
            )
            or (entry.ttl_epoch is not None and entry.ttl_epoch <= now_ms // 1000)
        )

    def cascades(self, namespace_id: str, entity_id: str, resource: str) -> bool:
        """Whether any cached shard of this bucket says it cascades to a parent."""
        shards = self._buckets.get((namespace_id, entity_id, resource)) or {}
        return any(entry.cascades for entry in list(shards.values()))

    def known_disabled(self, namespace_id: str, entity_id: str, resource: str) -> bool:
        """Whether any cached shard of this bucket is stamped ``disabled``.

        Such a bucket gets the server's 403, never a parent-driven 429, so the
        parent check and parent steering must not run for it (phase-2 review).
        """
        shards = self._buckets.get((namespace_id, entity_id, resource)) or {}
        return any(entry.disabled for entry in list(shards.values()))

    def parent_of(
        self, namespace_id: str, entity_id: str, resource: str, now_ms: int
    ) -> str | None:
        """The parent a **trusted** cached shard of this bucket cascades to, if any.

        Only a stamp carrying a ``parent_id`` counts (ADR-146, #684), and only
        from an entry that passes the same trust test as ``views``: a policy
        changed elsewhere is then believed for at most ``ttl_seconds``, the
        bound every other local rejection has (phase-2 review). None for a
        bucket known disabled, whose answer is the server's 403.
        """
        if not self.enabled or self.known_disabled(namespace_id, entity_id, resource):
            return None
        shards = self._buckets.get((namespace_id, entity_id, resource)) or {}
        for entry in list(shards.values()):
            if entry.cascades and entry.parent_id and self._trusted(entry, now_ms):
                return entry.parent_id
        return None

    def forget(self, namespace_id: str, entity_id: str, resource: str, shard_id: int) -> None:
        """Drop one shard's entry: tokens came back by a route we caused."""
        self._drop((namespace_id, entity_id, resource, shard_id))
        self._seq += 1
        key = (namespace_id, entity_id, resource)
        self._forgotten.pop(key, None)
        self._forgotten[key] = self._seq
        while len(self._forgotten) > self.max_entries:
            try:
                oldest = next(iter(self._forgotten))
                self._evicted_seq = max(self._evicted_seq, self._forgotten.pop(oldest))
            except (KeyError, StopIteration, RuntimeError):  # pragma: no cover - thread race
                break

    def forget_bucket(self, namespace_id: str, entity_id: str, resource: str) -> None:
        """Drop every shard entry of a bucket: a newer generation replaced them (ADR-157)."""
        shards = self._buckets.get((namespace_id, entity_id, resource)) or {}
        for shard_id in list(shards):
            self.forget(namespace_id, entity_id, resource, shard_id)

    def mark(self) -> int:
        """A point to ask :meth:`forgotten_since` about, taken before a slow-path read."""
        return self._seq

    def forgotten_since(self, namespace_id: str, entity_id: str, resource: str, mark: int) -> bool:
        """Whether any shard of this bucket was forgotten (or the cache cleared) after ``mark``.

        The slow path records the state its write left only when nothing was
        forgotten between its read and that write: a refund that landed in
        between is in the item but not in the state the write computed. A
        record evicted from the bounded history answers yes.
        """
        last = self._forgotten.get((namespace_id, entity_id, resource), self._evicted_seq)
        return max(last, self._cleared_seq) > mark

    def clear(self) -> None:
        """Drop every entry: an admin change may have moved any limit."""
        self._buckets.clear()
        self._order.clear()
        self._seq += 1
        self._cleared_seq = self._seq

    def _drop(self, key: _Key) -> None:
        """Remove one entry from both structures; a missing key is fine."""
        self._order.pop(key, None)
        shards = self._buckets.get(key[:3])
        if shards is not None:
            shards.pop(key[3], None)
            if not shards:
                self._buckets.pop(key[:3], None)

    def record_local_rejection(self) -> None:
        self.local_rejections += 1
