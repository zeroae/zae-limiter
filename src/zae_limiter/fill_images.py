"""Each shard's last image, for the fill-instant fast path (ADR-154, #819).

The fast path chooses, per hard limit, which of ADR-154's two writes to send:
the not-full write or the full write. It needs the item's parameters, schedule,
shard count and expression instant to compute either, and a guess at which side
of its clock reading the stored fill instant lies. Both come from the last image
this process saw of the shard (an ``ALL_NEW`` on success, an ``ALL_OLD`` on
failure), kept here with a per-limit estimate of how often a request finds the
bucket not full (proofs §6).

An image never decides an admission: every write is conditioned on the side it
claims and pinned on what it was computed from, so a stale image costs at most
a failed write, whose ``ALL_OLD`` replaces it. The one decision taken without a
write, rejecting a request larger than a shard's share, trusts only an image
younger than the config cache TTL, the bound ADR-153 gives configuration changes.

It also keeps, per shard, an anchor for the reserved ``wcu`` limit's write
rate (#848): the shard's admitted-write counter ``b_wcu_tc`` and this
process's monotonic clock when it was read. A ``wcu`` fill instant runs 1 ms
past the clock of whoever wrote last, so a reader whose clock reading lags that
write by a second (another host's clock, or a request that stalled while a
concurrent one landed) reads a quiet shard as spent, exactly as it reads a hot
one. The counter does not move with anyone's clock: a shard is hot only when
it shows writes arriving near the partition's ceiling.

Plain synchronous code shared by ``Repository`` and ``SyncRepository`` and by
every ``namespace()`` scope. It takes no lock: a race between the sync thread
pool's callers only loses an entry or an observation.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

DEFAULT_FILL_IMAGE_SIZE = 10_000

#: An observation moves the estimate by ``1 / 2**_EWMA_SHIFT`` of the way.
_EWMA_SHIFT = 3

_Key = tuple[str, str, str, int]  # (namespace, entity, resource, shard)

#: Admitted writes a second at which a shard whose ``wcu`` reads spent is
#: taken to be hot (#848). Half the partition's ceiling: a shard really
#: exhausting ``wcu`` admits close to 1000 a second, while a lagging clock
#: reading exhausts it at any rate at all.
WCU_HOT_WRITES_PER_SECOND = 500
#: An anchor older than this is replaced by the next observation.
WCU_RATE_WINDOW_S = 2.0
#: The shortest span a rate is measured over: shorter, a handful of writes
#: landing together reads as a hot partition.
WCU_RATE_MIN_SPAN_S = 0.25

_WCU_TC = "b_wcu_tc"


@dataclass
class FillImage:
    """One shard's last item, when it was stored, and its utilisation estimates."""

    item: dict[str, Any]
    stored_at: float
    utilisation: dict[str, int] = field(default_factory=dict)


class FillImageCache:
    """The last item seen per shard storing fill instants, bounded, oldest out."""

    def __init__(
        self,
        max_entries: int = DEFAULT_FILL_IMAGE_SIZE,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_entries < 1:
            raise ValueError(f"max_entries must be >= 1, got {max_entries}")
        self.max_entries = max_entries
        self._clock = clock
        self._images: dict[_Key, FillImage] = {}
        # (`b_wcu_tc` in milli, clock reading) per shard: where its rate is
        # measured from. Kept apart from the images, which `forget` and
        # `clear` drop for reasons that say nothing about the rate.
        self._wcu_anchors: dict[_Key, tuple[int, float]] = {}

    def __len__(self) -> int:
        return len(self._images)

    def get(self, key: _Key) -> FillImage | None:
        return self._images.get(key)

    def age(self, image: FillImage) -> float:
        """Seconds since ``image`` was stored."""
        return self._clock() - image.stored_at

    def store(self, key: _Key, item: dict[str, Any]) -> None:
        """Keep ``item`` as the shard's image; its utilisation estimates carry over."""
        previous = self._images.pop(key, None)
        self._images[key] = FillImage(
            item=item,
            stored_at=self._clock(),
            utilisation=previous.utilisation if previous is not None else {},
        )
        while len(self._images) > self.max_entries:
            self._images.pop(next(iter(self._images)), None)
        self._anchor_wcu(key, item)

    def _anchor_wcu(self, key: _Key, item: dict[str, Any]) -> None:
        """Start measuring the shard's write rate here, unless an anchor is live."""
        raw = item.get(_WCU_TC, {}).get("N")
        if raw is None:
            return
        tc, now = int(raw), self._clock()
        anchor = self._wcu_anchors.get(key)
        # A counter below the anchor is another item (swept and recreated).
        if anchor is None or now - anchor[1] > WCU_RATE_WINDOW_S or tc < anchor[0]:
            self._wcu_anchors.pop(key, None)
            self._wcu_anchors[key] = (tc, now)
            while len(self._wcu_anchors) > self.max_entries:
                self._wcu_anchors.pop(next(iter(self._wcu_anchors)), None)

    def wcu_write_rate(self, key: _Key, tc_milli: int) -> float | None:
        """Admitted writes a second on the shard, from its anchor to ``tc_milli`` now.

        ``None`` when there is no anchor, it is too young to measure over or too
        old to speak for now, or the counter went back (another item).
        """
        anchor = self._wcu_anchors.get(key)
        if anchor is None:
            return None
        span = self._clock() - anchor[1]
        if span < WCU_RATE_MIN_SPAN_S or span > WCU_RATE_WINDOW_S or tc_milli < anchor[0]:
            return None
        return (tc_milli - anchor[0]) / 1000 / span

    def is_wcu_hot(self, key: _Key, tc_milli: int | None) -> bool:
        """Whether a shard whose ``wcu`` reads spent is taking writes near its ceiling.

        False when the rate cannot be measured yet: the request takes the slow
        path on its shard, and the shard's next shortfall, a moment later if
        it really is hot, measures it from the anchor this one leaves.
        """
        if tc_milli is None:
            return False
        rate = self.wcu_write_rate(key, tc_milli)
        if rate is None:
            self._anchor_wcu(key, {_WCU_TC: {"N": str(tc_milli)}})
            return False
        return rate >= WCU_HOT_WRITES_PER_SECOND

    def forget(self, key: _Key) -> None:
        self._images.pop(key, None)

    def forget_bucket(self, namespace_id: str, entity_id: str, resource: str) -> None:
        """Drop every shard image of a bucket: a newer generation replaced them (ADR-157)."""
        for key in [k for k in list(self._images) if k[:3] == (namespace_id, entity_id, resource)]:
            self._images.pop(key, None)

    def observe(self, key: _Key, limit_name: str, not_full: bool) -> None:
        """Fold one finding, "the bucket was not full", into the limit's estimate."""
        image = self._images.get(key)
        if image is None:
            return
        target = 1000 if not_full else 0
        # From 0, the idle bucket: one finding moves it an eighth of the way,
        # so a single "not full" never makes a lightly used limit look busy.
        current = image.utilisation.get(limit_name, 0)
        image.utilisation[limit_name] = current + ((target - current) >> _EWMA_SHIFT)

    def utilisation(self, key: _Key, limit_name: str) -> int | None:
        """The limit's estimate in per mille, or ``None`` before any finding."""
        image = self._images.get(key)
        return None if image is None else image.utilisation.get(limit_name)

    def clear(self) -> None:
        self._images.clear()
