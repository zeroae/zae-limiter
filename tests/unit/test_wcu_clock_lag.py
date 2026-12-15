"""A lagging clock reading is not a hot partition (#848).

The reserved ``wcu`` limit is stored as a fill instant ``z`` (ADR-154): 1000
tokens refilling 1000 per second, so its whole range is one second, and every
write moves ``z`` 1 ms past the writer's own clock. A reader whose clock reading
lags the last write by about a second (another host's clock, or a request that
read the clock and then stalled while a concurrent one landed) saw ``wcu``
spent and raised the shard count: one request a minute walked a bucket to 8 and
then 32 shards, and the swept shards then came back empty (ADR-156), a 429 on
the first request after every idle period.

No reading of ``z`` can tell that from a hot shard: the fast path's writes are
bounded, so a hot shard's ``z`` also sits about a second past its writers'
clocks. The admitted-write counter ``b_wcu_tc`` moves with no clock, so a split
needs it to show writes near the partition's ceiling, timed on the process's own
monotonic clock (client) or within one stream batch (aggregator).
"""

from types import SimpleNamespace

import boto3
import pytest

from zae_limiter import Limit, RateLimiter, RateLimitExceeded, Repository
from zae_limiter.fill_images import (
    WCU_HOT_WRITES_PER_SECOND,
    WCU_RATE_MIN_SPAN_S,
    WCU_RATE_WINDOW_S,
    FillImageCache,
)

TABLE = "test-rate-limits"
RESOURCE = "sonnet"
LIMITS = [Limit.custom("rpm", 300, 300, 14400), Limit.per_minute("tpm", 100_000)]


def _shard_counts() -> list[int]:
    client = boto3.client("dynamodb", region_name="us-east-1")
    return sorted(
        int(item.get("shard_count", {}).get("N", "1"))
        for item in client.scan(TableName=TABLE)["Items"]
        if "BUCKET#" in item["PK"]["S"] and item["SK"]["S"] == "#STATE"
    )


async def _acquire(limiter: RateLimiter, consume: dict[str, int] | None = None) -> str:
    try:
        async with limiter.acquire("u1", RESOURCE, consume or {"rpm": 1, "tpm": 100}):
            return "ok"
    except RateLimitExceeded:
        return "rejected"


def _on_clock(repo, t: list[int], offset_ms: int = 0) -> None:
    """Drive the repository's bucket clock and its caches' monotonic clock from ``t``."""
    repo._now_ms = lambda: t[0] + offset_ms
    repo._fill_images._clock = lambda: t[0] / 1000
    repo._rejection_cache._clock = lambda: t[0] / 1000


class TestClientDoesNotSplitOnALaggingReading:
    @pytest.mark.parametrize("skew_ms", [1_200, 3_000, 30_000])
    async def test_two_gateways_with_skewed_clocks(self, limiter, skew_ms) -> None:
        """Gateway A's clock is ahead of gateway B's. Each sends one request a
        minute, the two landing together: B reads A's ``wcu`` fill instant ahead
        of its own clock. Before #848, 1.2 s split the bucket to 8 shards in 20
        minutes and 3 s to 32."""
        a = limiter._repository
        b = await Repository.open(stack=TABLE)
        try:
            limiter_b = RateLimiter(repository=b)
            t = [a._now_ms()]
            _on_clock(a, t, skew_ms)
            _on_clock(b, t)
            await a.set_resource_defaults(RESOURCE, LIMITS)
            outcomes = []
            for _ in range(20):
                outcomes += [await _acquire(limiter), await _acquire(limiter_b)]
                t[0] += 60_000
        finally:
            await b.close()
        assert outcomes == ["ok"] * 40
        assert _shard_counts() == [1]

    async def test_a_request_stalled_while_a_concurrent_one_landed(self, limiter) -> None:
        """One host, one clock. Request A reads the clock, then its write is
        delayed 5 s while request B for the same user starts and lands. A's
        write fails on ``wcu`` against its own reading."""
        repo = limiter._repository
        t = [repo._now_ms()]
        _on_clock(repo, t)
        await repo.set_resource_defaults(RESOURCE, LIMITS)
        assert await _acquire(limiter) == "ok"  # the bucket exists, its image cached
        t[0] += 60_000
        original = repo._update_item_retrying_conflict
        armed = [True]

        async def stall_then_write(*args, **kwargs):
            if armed[0]:
                armed[0] = False
                t[0] += 5_000
                assert await _acquire(limiter) == "ok"
            return await original(*args, **kwargs)

        repo._update_item_retrying_conflict = stall_then_write
        assert await _acquire(limiter) == "ok"
        assert not armed[0]
        assert _shard_counts() == [1]


async def test_a_hot_shard_is_still_split(limiter) -> None:
    """Discriminates the tests above, with real fast-path writes: requests all
    carrying one bucket-clock reading, landing 1 ms apart on this process's
    monotonic clock (1000 a second), exhaust ``wcu`` and split the bucket."""
    repo = limiter._repository
    frozen = repo._now_ms()
    repo._now_ms = lambda: frozen
    mono = [0.0]
    repo._fill_images._clock = lambda: mono[0]
    await repo.set_resource_defaults(RESOURCE, [Limit.per_minute("rpm", 1_000_000)])
    for _ in range(1_100):
        assert await _acquire(limiter, {"rpm": 1}) == "ok"
        mono[0] += 0.001
        if _shard_counts() != [1]:
            break
    assert max(_shard_counts()) == 2


class TestWriteRate:
    """``FillImageCache``'s rate, timed on its own clock."""

    KEY = ("ns", "u1", RESOURCE, 0)

    @staticmethod
    def _item(tc_writes: int) -> dict:
        return {"b_wcu_tc": {"N": str(tc_writes * 1000)}}

    @staticmethod
    def _cache(now: list[float]) -> FillImageCache:
        return FillImageCache(clock=lambda: now[0])

    def test_writes_near_the_ceiling_are_hot(self) -> None:
        now = [100.0]
        cache = self._cache(now)
        cache.store(self.KEY, self._item(0))
        now[0] += 1.0
        assert cache.wcu_write_rate(self.KEY, 900 * 1000) == pytest.approx(900)
        assert cache.is_wcu_hot(self.KEY, 900 * 1000)
        assert not cache.is_wcu_hot(self.KEY, (WCU_HOT_WRITES_PER_SECOND - 1) * 1000)

    def test_too_short_a_span_is_not_a_rate(self) -> None:
        """A handful of writes landing together is no partition at its ceiling."""
        now = [100.0]
        cache = self._cache(now)
        cache.store(self.KEY, self._item(0))
        now[0] += WCU_RATE_MIN_SPAN_S / 2
        assert cache.wcu_write_rate(self.KEY, 50 * 1000) is None
        assert not cache.is_wcu_hot(self.KEY, 50 * 1000)

    def test_an_old_anchor_is_replaced_not_trusted(self) -> None:
        now = [100.0]
        cache = self._cache(now)
        cache.store(self.KEY, self._item(0))
        now[0] += WCU_RATE_WINDOW_S + 1
        assert not cache.is_wcu_hot(self.KEY, 5_000 * 1000)  # re-anchors here
        now[0] += 1.0
        assert cache.wcu_write_rate(self.KEY, 5_100 * 1000) == pytest.approx(100)

    def test_a_live_anchor_is_kept_across_stores(self) -> None:
        """Every fast-path success stores an image; the anchor must survive
        them, or a busy shard would never be measured over a span."""
        now = [100.0]
        cache = self._cache(now)
        for writes in range(0, 1_000, 10):
            cache.store(self.KEY, self._item(writes))
            now[0] += 0.01
        assert cache.wcu_write_rate(self.KEY, 1_000 * 1000) == pytest.approx(1_000)

    def test_a_counter_that_went_back_is_another_item(self) -> None:
        now = [100.0]
        cache = self._cache(now)
        cache.store(self.KEY, self._item(5_000))
        now[0] += 1.0
        assert cache.wcu_write_rate(self.KEY, 10 * 1000) is None
        cache.store(self.KEY, self._item(10))  # swept and recreated: re-anchored
        now[0] += 1.0
        assert cache.wcu_write_rate(self.KEY, 10 * 1000) == 0

    def test_no_counter_is_never_hot(self) -> None:
        assert not FillImageCache().is_wcu_hot(self.KEY, None)

    def test_a_shard_never_seen_has_no_rate(self) -> None:
        assert FillImageCache().wcu_write_rate(self.KEY, 900 * 1000) is None

    def test_anchors_are_bounded_like_the_images(self) -> None:
        """The oldest anchor goes first once ``max_entries`` shards are measured."""
        now = [100.0]
        cache = FillImageCache(max_entries=2, clock=lambda: now[0])
        keys = [("ns", f"u{i}", RESOURCE, 0) for i in range(3)]
        for key in keys:
            cache.store(key, self._item(0))
        now[0] += 1.0
        assert cache.wcu_write_rate(keys[0], 900 * 1000) is None
        assert cache.wcu_write_rate(keys[2], 900 * 1000) == pytest.approx(900)

    def test_clear_keeps_the_rate(self) -> None:
        """An admin write clears the images (config may have changed); the
        rate says nothing about config."""
        now = [100.0]
        cache = self._cache(now)
        cache.store(self.KEY, self._item(0))
        cache.clear()
        now[0] += 1.0
        assert cache.wcu_write_rate(self.KEY, 800 * 1000) == pytest.approx(800)


class TestTheBalanceStillDecidesWithoutARate:
    """Where no rate can be measured, a short ``wcu`` is hot, as before #848."""

    @staticmethod
    def _wcu(fill_instant: int | None) -> SimpleNamespace:
        return SimpleNamespace(fill_instant=fill_instant, total_consumed_milli=0)

    async def test_a_wcu_stored_as_tokens(self, limiter) -> None:
        """An item written before v0.18 stores ``wcu`` as ``tk``, which the
        clock does not move: the balance is the measurement."""
        assert limiter._wcu_shard_is_hot("u1", RESOURCE, 0, self._wcu(None))

    async def test_a_backend_without_the_image_cache(self, limiter, monkeypatch) -> None:
        monkeypatch.delattr(limiter._repository, "_fill_images")
        assert limiter._wcu_shard_is_hot("u1", RESOURCE, 0, self._wcu(1))

    async def test_a_fill_instant_with_no_measurement_is_not_hot(self, limiter) -> None:
        assert not limiter._wcu_shard_is_hot("u1", RESOURCE, 0, self._wcu(1))


def test_sync_two_gateways_with_skewed_clocks(sync_repository) -> None:
    """The generated sync limiter takes the same decision."""
    from zae_limiter import SyncRateLimiter, SyncRepository

    a = sync_repository
    b = SyncRepository.open(stack=TABLE)
    try:
        limiter_a = SyncRateLimiter(repository=a)
        limiter_b = SyncRateLimiter(repository=b)
        t = [a._now_ms()]
        _on_clock(a, t, 3_000)
        _on_clock(b, t)
        a.set_resource_defaults(RESOURCE, LIMITS)
        for _ in range(20):
            for limiter in (limiter_a, limiter_b):
                with limiter.acquire("u1", RESOURCE, {"rpm": 1, "tpm": 100}):
                    pass
            t[0] += 60_000
    finally:
        b.close()
    assert _shard_counts() == [1]
