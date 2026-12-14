"""Bucket generation rules for the client's cached shard count (ADR-157, #747)."""

from __future__ import annotations

import pytest

from zae_limiter.repository import Repository


@pytest.fixture
def repo():
    # The rules under test touch only in-memory caches: no table is needed.
    return Repository(name="gen-test", region="us-east-1", _skip_deprecation_warning=True)


def _count(repo: Repository, entity: str = "e", resource: str = "api") -> int:
    entry = repo._entity_cache.get((repo._namespace_id, entity))
    return entry[2].get(resource, 1) if entry is not None else 1


class TestLearnShardCountGenerations:
    def test_without_a_generation_the_count_only_grows(self, repo):
        meta = (False, None)
        repo._learn_shard_count("e", "api", 8, meta=meta)
        repo._learn_shard_count("e", "api", 4, meta=meta)
        assert _count(repo) == 8

    def test_equal_generation_is_monotonic(self, repo):
        meta = (False, None)
        repo._learn_shard_count("e", "api", 8, meta=meta, sgen=100)
        repo._learn_shard_count("e", "api", 4, meta=meta, sgen=100)
        assert _count(repo) == 8

    def test_an_item_without_a_generation_reads_as_zero(self, repo):
        meta = (False, None)
        repo._learn_shard_count("e", "api", 8, meta=meta, sgen=0)
        repo._learn_shard_count("e", "api", 16, meta=meta, sgen=0)
        assert _count(repo) == 16

    def test_a_newer_generation_replaces_the_count_downwards(self, repo):
        meta = (False, None)
        repo._learn_shard_count("e", "api", 2048, meta=meta, sgen=0)
        got = repo._learn_shard_count("e", "api", 1, meta=meta, sgen=500)
        assert got == 1
        assert _count(repo) == 1

    def test_an_older_generation_cannot_put_the_count_back(self, repo):
        meta = (False, None)
        repo._learn_shard_count("e", "api", 2048, meta=meta, sgen=0)
        repo._learn_shard_count("e", "api", 1, meta=meta, sgen=500)
        # A shard a collapse has not deleted yet still stores 2048 at generation 0.
        got = repo._learn_shard_count("e", "api", 2048, meta=meta, sgen=0)
        assert got == 1
        assert _count(repo) == 1

    def test_generations_are_per_resource(self, repo):
        meta = (False, None)
        repo._learn_shard_count("e", "api", 8, meta=meta, sgen=0)
        repo._learn_shard_count("e", "api", 1, meta=meta, sgen=500)
        repo._learn_shard_count("e", "other", 4, meta=meta, sgen=0)
        assert _count(repo, resource="other") == 4

    def test_a_newer_generation_forgets_the_buckets_cached_images(self, repo):
        meta = (False, None)
        ns = repo._namespace_id
        repo._learn_shard_count("e", "api", 4, meta=meta, sgen=0)
        repo._fill_images.store((ns, "e", "api", 3), {"PK": {"S": "x"}})
        repo._fill_images.store((ns, "e", "other", 3), {"PK": {"S": "y"}})
        repo._learn_shard_count("e", "api", 1, meta=meta, sgen=500)
        assert repo._fill_images.get((ns, "e", "api", 3)) is None
        assert repo._fill_images.get((ns, "e", "other", 3)) is not None

    def test_a_cold_cache_learns_without_forgetting(self, repo):
        repo._learn_shard_count("e", "api", 4, meta=(False, None), sgen=500)
        assert _count(repo) == 4


class TestCreateGeneration:
    def test_a_first_shard_zero_opens_a_generation_at_now(self, repo):
        assert repo.create_generation("e", "api", 0, 1234, created_empty=False) == 1234

    def test_a_shard_zero_created_beside_siblings_stamps_none(self, repo):
        assert repo.create_generation("e", "api", 0, 1234, created_empty=True) is None

    def test_another_shard_joins_the_known_generation(self, repo):
        repo._learn_shard_count("e", "api", 4, meta=(False, None), sgen=777)
        assert repo.create_generation("e", "api", 2, 1234, created_empty=True) == 777

    def test_another_shard_with_no_known_generation_stamps_none(self, repo):
        assert repo.create_generation("e", "api", 2, 1234, created_empty=True) is None


class TestCreatedItemCarriesTheGeneration:
    async def test_acquire_stamps_shard_zero_and_the_next_response_teaches_it(self, limiter):
        from zae_limiter import Limit, schema

        repo = limiter._repository
        await limiter.create_entity("e")
        await repo.set_resource_defaults("api", [Limit.per_minute("rpm", 100)])
        async with limiter.acquire("e", "api", {"rpm": 1}):
            pass
        # The client learns a generation from an item it reads, never from the
        # create it sent (that create may have lost a race): here, the next
        # fast-path response.
        async with limiter.acquire("e", "api", {"rpm": 1}):
            pass
        item = await repo._read_bucket_item("e", "api", 0)
        assert item is not None
        assert int(item[schema.BUCKET_FIELD_SGEN]["N"]) > 0
        assert repo._bucket_generations[(repo._namespace_id, "e", "api")] == int(
            item[schema.BUCKET_FIELD_SGEN]["N"]
        )
