"""Where #848's write-rate gates still take a clock's word, or miss the load.

Review findings on the fix for #848 (zeroae/zae-limiter#849), each a test
that failed until it was resolved.

1. The aggregator's gate was a count, not a rate. One batch showing 50
   ``wcu`` writes passed it, and the event
   source mapping collects a batch for up to 5 s (``BatchSize: 100``,
   ``MaximumBatchingWindowInSeconds: 5``), so ten writes a second pass. With
   the writing client's clock a second ahead of the Lambda's, the fill instant
   then read spent and the bucket was raised. It is now a rate, timed on the
   stream's own stamps (``wcu_write_rate_floor``).

2. The client's rate is the admitted-write counter ``b_wcu_tc``. A host whose
   clock lags fails every fast-path write on ``wcu`` and takes the slow path,
   which moved no ``wcu`` counter, so its load was not measured: two hosts
   that together put a partition past its ceiling read as one host below the
   threshold, and the bucket was never split. The slow path's write now counts
   itself in ``b_wcu_tc`` (``build_composite_normal(count_write=True)``).
"""

from unittest.mock import MagicMock, patch

import boto3
import pytest
from boto3.dynamodb.types import TypeSerializer

from zae_limiter import Limit, RateLimiter, RateLimitExceeded, Repository, SyncRateLimiter
from zae_limiter.fill_images import WCU_HOT_WRITES_PER_SECOND
from zae_limiter_aggregator.processor import (
    WCU_PROACTIVE_MIN_WRITES_PER_SECOND,
    process_stream_records,
)

TABLE = "test-rate-limits"
RESOURCE = "sonnet"


def _shard_counts() -> list[int]:
    client = boto3.client("dynamodb", region_name="us-east-1")
    return sorted(
        int(item.get("shard_count", {}).get("N", "1"))
        for item in client.scan(TableName=TABLE)["Items"]
        if "BUCKET#" in item["PK"]["S"] and item["SK"]["S"] == "#STATE"
    )


class TestAggregatorCountsWritesNotARate:
    """Finding 1."""

    WRITES_PER_SECOND = 10
    BATCH_WINDOW_S = 6

    @staticmethod
    def _record(old: dict, new: dict, created_s: float) -> dict:
        ser = TypeSerializer()
        return {
            "eventName": "MODIFY",
            "dynamodb": {
                "ApproximateCreationDateTime": created_s,
                "OldImage": {k: ser.serialize(v) for k, v in old.items()},
                "NewImage": {k: ser.serialize(v) for k, v in new.items()},
            },
        }

    @pytest.mark.parametrize("client_ahead_ms", [0, 1_200])
    def test_ten_writes_a_second_is_not_a_hot_partition(
        self, sync_repository, client_ahead_ms
    ) -> None:
        """One client sends 10 requests a second for 6 s; the aggregator gets
        them as one batch and runs when the last one lands. The partition is at
        1% of its ceiling whatever the client's clock says: with the client
        1.2 s ahead of the Lambda (the second case) the bucket must still not
        be raised. The first case is the control, clocks agreeing."""
        repo = sync_repository
        t = [repo._now_ms()]  # the Lambda's clock, and DynamoDB's
        repo._now_ms = lambda: t[0] + client_ahead_ms
        limiter = SyncRateLimiter(repository=repo)
        repo.set_resource_defaults(RESOURCE, [Limit.per_minute("rpm", 1_000_000)])
        with limiter.acquire("u1", RESOURCE, {"rpm": 1}):
            pass  # creates the bucket
        table = boto3.resource("dynamodb", region_name="us-east-1").Table(TABLE)
        (key,) = [
            {"PK": i["PK"], "SK": i["SK"]}
            for i in table.scan()["Items"]
            if "BUCKET#" in str(i["PK"]) and i["SK"] == "#STATE"
        ]

        records = []
        writes = self.WRITES_PER_SECOND * self.BATCH_WINDOW_S
        # More writes than one second's worth at the threshold: a count passes.
        assert writes >= WCU_PROACTIVE_MIN_WRITES_PER_SECOND
        for _ in range(writes):
            t[0] += 1000 // self.WRITES_PER_SECOND
            old = table.get_item(Key=key)["Item"]
            with limiter.acquire("u1", RESOURCE, {"rpm": 1}):
                pass
            new = table.get_item(Key=key)["Item"]
            # One fast-path write.
            assert int(str(new["b_wcu_tc"])) - int(str(old["b_wcu_tc"])) == 1000
            records.append(self._record(old, new, t[0] / 1000))

        clock = MagicMock()
        clock.time.return_value = t[0] / 1000
        clock.perf_counter.return_value = 0.0
        with patch("zae_limiter_aggregator.processor.time_module", clock):
            process_stream_records(records, TABLE, windows=[])

        assert _shard_counts() == [1]


class TestClientRateMissesSlowPathLoad:
    """Finding 2."""

    PER_HOST_PER_SECOND = 400
    SECONDS = 3

    @staticmethod
    def _on_clock(repo, t: list[int], offset_ms: int = 0) -> None:
        repo._now_ms = lambda: t[0] + offset_ms
        repo._fill_images._clock = lambda: t[0] / 1000
        repo._rejection_cache._clock = lambda: t[0] / 1000

    @staticmethod
    async def _acquire(limiter: RateLimiter) -> str:
        try:
            async with limiter.acquire("u1", RESOURCE, {"rpm": 1}):
                return "ok"
        except RateLimitExceeded:
            return "rejected"

    async def test_two_hosts_past_the_ceiling_split_the_bucket(self, limiter) -> None:
        """Two gateways, A's clock 1.5 s ahead of B's, each send 400 requests a
        second for one user: 800 requests a second on one partition, and every
        one of B's costs a failed write plus a slow pass. Each host alone is
        below ``WCU_HOT_WRITES_PER_SECOND``; the partition is not. #848 asks
        that a hot partition still be raised."""
        assert self.PER_HOST_PER_SECOND < WCU_HOT_WRITES_PER_SECOND
        assert 2 * self.PER_HOST_PER_SECOND > WCU_HOT_WRITES_PER_SECOND
        a = limiter._repository
        b = await Repository.open(stack=TABLE)
        try:
            limiter_b = RateLimiter(repository=b)
            t = [a._now_ms()]
            self._on_clock(a, t, 1_500)
            self._on_clock(b, t)
            await a.set_resource_defaults(RESOURCE, [Limit.per_minute("rpm", 1_000_000)])
            outcomes = []
            step_us = 1_000_000 // self.PER_HOST_PER_SECOND
            for i in range(self.PER_HOST_PER_SECOND * self.SECONDS):
                outcomes += [await self._acquire(limiter), await self._acquire(limiter_b)]
                t[0] = t[0] - (i * step_us) // 1000 + ((i + 1) * step_us) // 1000
                if _shard_counts() != [1]:
                    break
        finally:
            await b.close()

        assert set(outcomes) == {"ok"}
        assert max(_shard_counts()) > 1
