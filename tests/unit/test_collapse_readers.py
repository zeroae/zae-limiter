"""Readers that must not be led by an orphan shard or an old count (ADR-157, #747)."""

from typing import Any
from unittest.mock import patch

from tests.unit.test_collapse_shards import _sharded
from tests.unit.test_shard_raise import (
    RESOURCE,
    clock,  # noqa: F401  (fixture)
)
from zae_limiter import schema


def _key(repo: Any) -> tuple[str, str, str]:
    return (repo._namespace_id, "e1", RESOURCE)


class TestBumpAdoptsACollapse:
    async def _stale_client(self, limiter, clock, known_gen: int) -> Any:  # noqa: F811
        """A repository whose caches predate a collapse that left shard 0 at 1."""
        repo = await _sharded(limiter, clock, 8)
        await repo.collapse_shards("e1", RESOURCE)
        cache_key = (repo._namespace_id, "e1")
        cascade, parent, shards = repo._entity_cache[cache_key]
        repo._entity_cache[cache_key] = (cascade, parent, {**shards, RESOURCE: 8})
        repo._bucket_generations[_key(repo)] = known_gen
        return repo

    async def test_a_newer_generation_lowers_the_cached_count(self, limiter, clock) -> None:  # noqa: F811
        repo = await self._stale_client(limiter, clock, known_gen=1)
        assert await repo.bump_shard_count("e1", RESOURCE, 8) == 1
        assert repo._entity_cache[(repo._namespace_id, "e1")][2][RESOURCE] == 1

    async def test_shard_0s_own_image_replaces_a_generation_cached_above_it(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        """The image a doubling loses to is shard 0's own answer (#877, #882): it
        is taken like a consistent read of shard 0, whatever was cached."""
        repo = await self._stale_client(limiter, clock, known_gen=2**60)
        assert await repo.bump_shard_count("e1", RESOURCE, 8) == 1
        assert repo._cached_bucket("e1", RESOURCE)[0] < 2**60

    async def test_without_a_known_generation_shard_0s_image_is_the_first_answer(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        repo = await self._stale_client(limiter, clock, known_gen=1)
        del repo._bucket_generations[_key(repo)]
        assert await repo.bump_shard_count("e1", RESOURCE, 8) == 1
        assert repo._entity_cache[(repo._namespace_id, "e1")][2][RESOURCE] == 1


class TestOrphansDoNotWidenAReadSet:
    async def test_an_orphan_storing_a_huge_count_is_not_probed_up_to(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        repo = await _sharded(limiter, clock, 4)
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(repo._namespace_id, "e1", RESOURCE, 3)},
                "SK": {"S": schema.sk_state()},
            },
            UpdateExpression="SET shard_count = :c",
            ExpressionAttributeValues={":c": {"N": "2048"}},
        )
        requested = 0
        original = repo._batch_get_all

        async def counting(keys, **kwargs):
            nonlocal requested
            requested += len(keys)
            return await original(keys, **kwargs)

        with patch.object(repo, "_batch_get_all", side_effect=counting):
            raw = await repo._read_shard_items("e1", RESOURCE, probe_below_count=True)

        assert sorted(raw) == [0, 1, 2, 3]
        assert requested <= 8

    async def test_a_reset_mid_drain_ignores_an_orphan(self, limiter, clock) -> None:  # noqa: F811
        repo = await _sharded(limiter, clock, 4)
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(repo._namespace_id, "e1", RESOURCE, 2)},
                "SK": {"S": schema.sk_state()},
            },
            UpdateExpression="SET shard_count = :c",
            ExpressionAttributeValues={":c": {"N": "2048"}},
        )
        result = await repo.reset_bucket("e1", RESOURCE)
        assert result.shards == 4


class TestListOverShardedBuckets:
    async def _store_count(self, repo: Any, shard: int, count: int) -> None:
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(repo._namespace_id, "e1", RESOURCE, shard)},
                "SK": {"S": schema.sk_state()},
            },
            UpdateExpression="SET shard_count = :c",
            ExpressionAttributeValues={":c": {"N": str(count)}},
        )

    async def test_it_lists_buckets_above_the_threshold_largest_first(
        self,
        limiter,
        clock,  # noqa: F811
    ) -> None:
        repo = await _sharded(limiter, clock, 4)
        assert await repo.list_over_sharded_buckets() == []
        assert await repo.list_over_sharded_buckets(2) == [("e1", RESOURCE, 4)]
        # An orphan storing more is reported under its own count, once.
        await self._store_count(repo, 3, 2048)
        assert await repo.list_over_sharded_buckets() == [("e1", RESOURCE, 2048)]

    async def test_it_pages_through_the_scan(self, limiter, clock) -> None:  # noqa: F811
        repo = await _sharded(limiter, clock, 4)
        client = await repo._get_client()
        original = client.scan
        calls = 0

        async def one_item_pages(**kwargs):
            nonlocal calls
            calls += 1
            response = await original(**kwargs)
            if calls == 1:
                response["LastEvaluatedKey"] = {
                    "PK": {"S": "x"},
                    "SK": {"S": schema.sk_state()},
                }
            return response

        with patch.object(client, "scan", side_effect=one_item_pages):
            assert await repo.list_over_sharded_buckets(2) == [("e1", RESOURCE, 4)]
        assert calls == 2
