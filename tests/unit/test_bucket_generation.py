"""Bucket generation rules for the client's cached shard count (ADR-157, #747)."""

from __future__ import annotations

import pytest

from zae_limiter import RateLimitExceeded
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


async def _shard0_key(repo, entity="e", resource="api"):
    from zae_limiter import schema

    return {
        "PK": {"S": schema.pk_bucket(repo._namespace_id, entity, resource, 0)},
        "SK": {"S": schema.sk_state()},
    }


async def _bucket_with_generation(limiter):
    """An entity with a bucket on resource defaults whose client has learned its generation."""
    from zae_limiter import Limit

    repo = limiter._repository
    await limiter.create_entity("e")
    await repo.set_resource_defaults("api", [Limit.per_minute("rpm", 100)])
    for _ in range(2):  # the second, fast-path response teaches the generation
        async with limiter.acquire("e", "api", {"rpm": 1}):
            pass
    return repo


class TestShardCreateGuard:
    async def test_a_create_planned_from_a_stale_count_recreates_nothing(self, limiter):
        """The guard cancels the create of a shard a collapse removed; the acquire re-plans."""
        from tests.fixtures.sharding import pinned_shard
        from zae_limiter import schema

        repo = await _bucket_with_generation(limiter)
        # This process still believes the bucket has 8 shards; shard 0 says 1.
        repo._learn_shard_count("e", "api", 8, meta=(False, None))
        assert _count(repo) == 8

        with pinned_shard(5):
            async with limiter.acquire("e", "api", {"rpm": 1}):
                pass

        client = await repo._get_client()
        gone = await client.get_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(repo._namespace_id, "e", "api", 5)},
                "SK": {"S": schema.sk_state()},
            },
        )
        assert "Item" not in gone
        assert _count(repo) == 1

    async def test_a_newer_generation_on_shard_zero_cancels_the_create(self, limiter):
        from tests.fixtures.sharding import pinned_shard
        from zae_limiter import schema

        repo = await _bucket_with_generation(limiter)
        key = await _shard0_key(repo)
        client = await repo._get_client()
        known = repo._bucket_generations[(repo._namespace_id, "e", "api")]
        await client.update_item(
            TableName=repo.table_name,
            Key=key,
            UpdateExpression="SET shard_count = :c, #g = :g",
            ExpressionAttributeNames={"#g": schema.BUCKET_FIELD_SGEN},
            ExpressionAttributeValues={":c": {"N": "8"}, ":g": {"N": str(known + 1000)}},
        )
        repo._learn_shard_count("e", "api", 8, meta=(False, None))

        # The guard cancels the create; the re-plan, from the refreshed cache,
        # creates shard 3 at the new generation. It starts empty (ADR-156), so
        # this request is the ordinary 429 of an empty shard.
        with pinned_shard(3), pytest.raises(RateLimitExceeded):
            async with limiter.acquire("e", "api", {"rpm": 1}):
                pass

        # Authoritative re-read: the newer generation replaced the cached one,
        # and the shard the re-plan created carries it.
        assert repo._bucket_generations[(repo._namespace_id, "e", "api")] == known + 1000
        made = await client.get_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(repo._namespace_id, "e", "api", 3)},
                "SK": {"S": schema.sk_state()},
            },
        )
        assert int(made["Item"][schema.BUCKET_FIELD_SGEN]["N"]) == known + 1000

    async def test_a_create_beside_a_live_shard_zero_still_goes_through(self, limiter):
        """Nothing changed: the guard passes and the shard is created as before."""
        from tests.fixtures.sharding import pinned_shard
        from zae_limiter import schema

        repo = await _bucket_with_generation(limiter)
        key = await _shard0_key(repo)
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key=key,
            UpdateExpression="SET shard_count = :c",
            ExpressionAttributeValues={":c": {"N": "8"}},
        )
        repo._learn_shard_count("e", "api", 8, meta=(False, None))

        # The shard starts empty beside a live shard 0 (ADR-156): a 429, written.
        with pinned_shard(5), pytest.raises(RateLimitExceeded):
            async with limiter.acquire("e", "api", {"rpm": 1}):
                pass

        made = await client.get_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(repo._namespace_id, "e", "api", 5)},
                "SK": {"S": schema.sk_state()},
            },
        )
        assert "Item" in made


class TestGuardMergedIntoADonorWrite:
    async def test_one_operation_per_item_and_the_terms_still_decide(self, limiter):
        """A donor on shard 0 carries the guard itself: a transaction touches an item once."""
        import pytest as _pytest
        from botocore.exceptions import ClientError

        from zae_limiter import schema
        from zae_limiter.lease import _shard_guards

        repo = await _bucket_with_generation(limiter)
        key = await _shard0_key(repo)
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key=key,
            UpdateExpression="SET shard_count = :c",
            ExpressionAttributeValues={":c": {"N": "4"}},
        )

        class _Entry:
            _is_new = True

        def donor_items():
            return [
                {
                    "Update": {
                        "TableName": repo.table_name,
                        "Key": key,
                        "UpdateExpression": "ADD #tc :one",
                        "ConditionExpression": "attribute_exists(PK)",
                        "ExpressionAttributeNames": {"#tc": "donor_probe"},
                        "ExpressionAttributeValues": {":one": {"N": "1"}},
                    }
                }
            ]

        # Created shard 2 of 4: the guard holds, the merged write lands.
        items = donor_items()
        guards, merged = _shard_guards(repo, [(("e", "api", 2), [_Entry()])], repo._now_ms(), items)
        assert guards == [] and merged == {("e", "api"): (2, merged[("e", "api")][1])}
        await client.transact_write_items(TransactItems=items)

        # Created shard 4 of 4: the guard fails, and the donor write with it.
        items = donor_items()
        _shard_guards(repo, [(("e", "api", 4), [_Entry()])], repo._now_ms(), items)
        with _pytest.raises(ClientError) as raised:
            await client.transact_write_items(TransactItems=items)
        assert raised.value.response["Error"]["Code"] == "TransactionCanceledException"
        assert schema.BUCKET_FIELD_SGEN  # the attribute the merged terms read


class TestMergedGuardLoss:
    async def test_the_cache_is_refreshed_and_the_loss_judged_from_shard_zero(self, limiter):
        from zae_limiter.lease import _merged_guard_lost

        repo = await _bucket_with_generation(limiter)
        key = await _shard0_key(repo)
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key=key,
            UpdateExpression="SET shard_count = :c",
            ExpressionAttributeValues={":c": {"N": "4"}},
        )
        known = repo._bucket_generations[(repo._namespace_id, "e", "api")]

        # Shard 2 of 4 at the generation known: shard 0 still says so.
        assert not await _merged_guard_lost(repo, {("e", "api"): (2, known)})
        # Shard 4 of 4: the count no longer covers it.
        assert await _merged_guard_lost(repo, {("e", "api"): (4, known)})
        # A generation the creator did not know.
        assert await _merged_guard_lost(repo, {("e", "api"): (2, known + 1)})


class TestSiblingGeneration:
    async def test_a_shard_zero_beside_siblings_joins_their_generation(self, limiter):
        """ADR-157 (S6): the sibling check teaches the generation the new shard 0 stamps."""
        from zae_limiter import schema

        repo = await _bucket_with_generation(limiter)
        client = await repo._get_client()
        ns = repo._namespace_id
        # A sibling at a newer generation than this process knows; no shard 0.
        item = await client.get_item(TableName=repo.table_name, Key=await _shard0_key(repo))
        sibling = dict(item["Item"])
        sibling["PK"] = {"S": schema.pk_bucket(ns, "e", "api", 1)}
        sibling["GSI3SK"] = {"S": schema.gsi3_sk_bucket("api", 1)}
        sibling["shard_count"] = {"N": "2"}
        sibling[schema.BUCKET_FIELD_SGEN] = {"N": "999999999999999"}
        await client.put_item(TableName=repo.table_name, Item=sibling)
        await client.delete_item(TableName=repo.table_name, Key=await _shard0_key(repo))

        assert await repo.sibling_shard_count("e", "api") == 2
        assert repo._bucket_generations[(ns, "e", "api")] == 999999999999999
        assert repo.create_generation("e", "api", 0, 1, created_empty=True) == 999999999999999


class TestRefreshBucketGeneration:
    async def test_a_missing_shard_zero_falls_back_to_one_shard(self, limiter):
        repo = await _bucket_with_generation(limiter)
        repo._learn_shard_count("e", "api", 8, meta=(False, None))
        client = await repo._get_client()
        await client.delete_item(TableName=repo.table_name, Key=await _shard0_key(repo))

        assert await repo.refresh_bucket_generation("e", "api") == 1
        assert _count(repo) == 1
        assert repo._bucket_generations[(repo._namespace_id, "e", "api")] == 0


class TestMultiResourceGuard:
    async def test_a_part_planned_from_a_stale_count_draws_again(self, limiter):
        from tests.fixtures.sharding import pinned_shard
        from zae_limiter import Limit, schema

        repo = await _bucket_with_generation(limiter)
        await repo.set_resource_defaults("budget", [Limit.per_minute("rpm", 100)])
        for _ in range(2):
            async with limiter.acquire("e", "api", {"rpm": 1}, also={"budget": {"rpm": 1}}):
                pass
        repo._learn_shard_count("e", "api", 8, meta=(False, None))

        with pinned_shard(5):
            async with limiter.acquire("e", "api", {"rpm": 1}, also={"budget": {"rpm": 1}}):
                pass

        client = await repo._get_client()
        gone = await client.get_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(repo._namespace_id, "e", "api", 5)},
                "SK": {"S": schema.sk_state()},
            },
        )
        assert "Item" not in gone
        assert _count(repo) == 1

    async def test_a_guard_lost_in_the_commit_redraws_every_part(self, limiter):
        """A loss raised by the merged commit itself re-plans every part once."""
        from unittest.mock import patch

        from zae_limiter import Limit
        from zae_limiter.lease import Lease, ShardGuardLostError

        repo = await _bucket_with_generation(limiter)
        await repo.set_resource_defaults("budget", [Limit.per_minute("rpm", 100)])
        real = Lease._commit_initial
        calls = []

        async def lose_once(self):
            calls.append(1)
            if len(calls) == 1:
                raise ShardGuardLostError(_statuses(self), contended=True)
            return await real(self)

        with patch.object(Lease, "_commit_initial", lose_once):
            async with limiter.acquire("e", "api", {"rpm": 1}, also={"budget": {"rpm": 1}}):
                pass
        assert len(calls) >= 2  # the loss, then the re-plan (and the leases' own no-op commits)


def _statuses(lease):
    from zae_limiter.lease import _contention_rejection

    return _contention_rejection(lease.entries, 0).statuses
