"""Capacity consumption tests for documentation.

These tests validate the RCU/WCU claims in docs/performance.md by counting
the actual DynamoDB API calls made during each operation.

Run with:
    pytest tests/benchmark/test_capacity.py -v

Note: These tests use moto (mocked DynamoDB) to enable API call counting.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError

from tests.fixtures.balances import stored_fill_instant
from tests.fixtures.sharding import pinned_shard
from zae_limiter import Limit, RateLimitExceeded, SyncRateLimiter, fill_instant, schema
from zae_limiter.models import BucketState
from zae_limiter.schedule import ScheduleEntry
from zae_limiter.sync_repository import SyncRepository

pytestmark = pytest.mark.benchmark

# NOTE: Issue #133 optimized acquire() to use BatchGetItem instead of multiple GetItem calls.
# The three-tier limit resolution queries remain, but bucket reads are now batched.
# Config caching (#130) will further reduce the Query operations.
#
# NOTE: ADR-125 added a disabled gate to the slow path. Every slow-path acquire()
# pays one extra BatchGetItem with 3 keys (entity config, entity _default_ config,
# resource config) per entity it touches. The walk is deliberately uncached, so it
# is not folded into the config batch, and it is skipped entirely on the
# speculative fast path, where the guard is an attribute_not_exists on the bucket.


class TestCapacityConsumption:
    """Verify DynamoDB capacity consumption per operation.

    Each test validates the documented RCU/WCU costs for operations.
    The capacity_counter fixture tracks actual API calls.
    """

    def test_acquire_single_limit_capacity(self, sync_limiter, capacity_counter):
        """Verify: acquire() with single limit uses single-item API (issue #313).

        Expected calls (with META folded into BatchGetItem - issue #116):
        - 1 GetItem (version check)
        - 4 Query (three-tier limit resolution: entity, resource, system + parent check)
        - 1 BatchGetItem with 3 keys = disabled walk (ADR-125)
        - 1 BatchGetItem with 2 keys = entity META + 1 bucket
        - 1 PutItem (single-item optimization, halves WCU cost vs TransactWriteItems)

        Note: Query operations will be reduced by config caching (issue #130).
        """
        limits = [Limit.per_minute("rpm", 1_000_000)]

        with capacity_counter.counting():
            with sync_limiter.acquire(
                entity_id="cap-single",
                resource="api",
                limits=limits,
                consume={"rpm": 1},
            ):
                pass

        # Verify BatchGetItem optimization (issue #133 + #116)
        # Entity META + bucket reads folded into single BatchGetItem, preceded by
        # the slow-path disabled walk (ADR-125)
        assert len(capacity_counter.batch_get_item) == 2, (
            "Should have 2 BatchGetItem calls (disabled walk, META + bucket)"
        )
        assert capacity_counter.batch_get_item[0] == 3, (
            "First BatchGetItem should walk entity, entity _default_ and resource config"
        )
        assert capacity_counter.batch_get_item[1] == 2, (
            "Second BatchGetItem should fetch 1 bucket + 1 META"
        )
        # A create is pinned to its owner's META (ADR-150): the Put and a
        # ConditionCheck in one 2-item transaction, not the single-item PutItem.
        assert capacity_counter.put_item == 0, "A create is never a plain PutItem"
        assert capacity_counter.transact_write_items == [2], (
            "The create's Put and its META ConditionCheck, in one transaction"
        )

    @pytest.mark.parametrize("num_limits", [2, 3, 5])
    def test_acquire_multiple_limits_capacity(self, sync_limiter, capacity_counter, num_limits):
        """Verify: acquire() with N limits uses single BatchGetItem for composite bucket.

        Expected calls (with composite bucket items - ADR-114):
        - 1 GetItem (version check)
        - 4 Query (three-tier limit resolution + parent check)
        - 1 BatchGetItem with 3 keys = disabled walk (ADR-125)
        - 1 BatchGetItem with 2 keys = entity META + 1 composite bucket
        - 1 TransactWriteItems with 1 item (composite bucket with N limits)

        Note: With composite bucket items, all limits for the same entity/resource
        are stored in a single DynamoDB item, reducing both read and write costs.
        """
        limits = [Limit.per_minute(f"limit_{i}", 1_000_000) for i in range(num_limits)]
        consume = {f"limit_{i}": 1 for i in range(num_limits)}

        with capacity_counter.counting():
            with sync_limiter.acquire(
                entity_id=f"cap-multi-{num_limits}",
                resource="api",
                limits=limits,
                consume=consume,
            ):
                pass

        # Verify composite bucket optimization (ADR-114)
        # Entity META + 1 composite bucket (all limits in single item), preceded by
        # the slow-path disabled walk (ADR-125). Neither call grows with num_limits.
        assert len(capacity_counter.batch_get_item) == 2, (
            "Should have 2 BatchGetItem calls (disabled walk, META + composite bucket)"
        )
        assert capacity_counter.batch_get_item[0] == 3, (
            "First BatchGetItem should walk entity, entity _default_ and resource config"
        )
        assert capacity_counter.batch_get_item[1] == 2, (
            "Second BatchGetItem should fetch 1 composite bucket + 1 META"
        )
        # A create is pinned to its owner's META (ADR-150): the Put and a
        # ConditionCheck in one 2-item transaction, not the single-item PutItem.
        assert capacity_counter.put_item == 0, "A create is never a plain PutItem"
        assert capacity_counter.transact_write_items == [2], (
            "The create's Put and its META ConditionCheck, in one transaction"
        )

    def test_acquire_with_cascade_capacity(self, sync_limiter, capacity_counter):
        """Verify: acquire() with cascade uses 4 BatchGetItem calls.

        Expected calls (with META folded into BatchGetItem - issue #116):
        - GetItem for version check
        - Query for limit resolution
        - 1 BatchGetItem with 3 keys (child disabled walk, ADR-125)
        - 1 BatchGetItem with 2 keys (child META + child bucket)
        - 1 BatchGetItem with 3 keys (parent disabled walk, ADR-125)
        - 1 BatchGetItem with 1 key (parent bucket)
        - 1 TransactWriteItems with 2 items (child + parent buckets) = 2 WCUs

        The cascade path reads the child before the parent because the parent is
        only discovered after reading the child's META record. Each entity is
        gated on its own disabled state, so the walk runs once per entity.
        """
        # Setup hierarchy
        sync_limiter.create_entity("cap-cascade-parent", name="Parent")
        sync_limiter.create_entity(
            "cap-cascade-child", name="Child", parent_id="cap-cascade-parent", cascade=True
        )

        limits = [Limit.per_minute("rpm", 1_000_000)]

        # Reset counter after setup
        capacity_counter.reset()

        with capacity_counter.counting():
            with sync_limiter.acquire(
                entity_id="cap-cascade-child",
                resource="api",
                limits=limits,
                consume={"rpm": 1},
            ):
                pass

        # Verify two-phase BatchGetItem (issue #116), each phase gated by a
        # disabled walk for that entity (ADR-125)
        assert len(capacity_counter.batch_get_item) == 4, (
            "Should have 4 BatchGetItem calls "
            "(child disabled walk, child META+bucket, parent disabled walk, "
            "parent META+bucket)"
        )
        assert capacity_counter.batch_get_item[0] == 3, (
            "First BatchGetItem should walk the child's disabled config"
        )
        assert capacity_counter.batch_get_item[1] == 2, (
            "Second BatchGetItem should fetch child META + child bucket"
        )
        assert capacity_counter.batch_get_item[2] == 3, (
            "Third BatchGetItem should walk the parent's disabled config"
        )
        assert capacity_counter.batch_get_item[3] == 2, (
            "Fourth BatchGetItem should fetch parent META + parent bucket "
            "(#684: the parent's bucket is stamped with its own cascade/parent_id)"
        )
        assert len(capacity_counter.transact_write_items) == 1, "Should have 1 transaction"
        assert capacity_counter.transact_write_items[0] == 4, (
            "Transaction should carry 4 items (child + parent creates, and a META "
            "ConditionCheck for each, ADR-150)"
        )

    def test_acquire_with_stored_limits_capacity(self, sync_limiter, capacity_counter):
        """Verify: acquire(use_stored_limits=True) uses single-item API (issue #313).

        Expected calls (with META folded into BatchGetItem - issue #116, composite limits ADR-114):
        - GetItem for version lookup
        - 1 BatchGetItem with 3 keys = disabled walk (ADR-125)
        - 1 BatchGetItem with 2 keys = entity META + 1 bucket
        - 1 TransactWriteItems: the create's Put and a ConditionCheck on the
          entity's META (ADR-150: pinned to what the read returned)

        Note: When limits parameter is provided, config resolution is skipped
        (ADR-122: _resolve_limits short-circuits on explicit limits).
        """
        # Setup stored limits
        limits = [Limit.per_minute("rpm", 1_000_000)]
        sync_limiter.create_entity("cap-stored", name="Stored Limits Entity")
        sync_limiter.set_limits("cap-stored", limits)

        # Reset counter after setup
        capacity_counter.reset()

        with capacity_counter.counting():
            with sync_limiter.acquire(
                entity_id="cap-stored",
                resource="api",
                limits=limits,
                consume={"rpm": 1},
                use_stored_limits=True,
            ):
                pass

        # Verify BatchGetItem optimization (issue #133 + #116). The disabled walk
        # runs even when limits are passed explicitly: config resolution is
        # short-circuited, but the disabled gate is not (ADR-125).
        assert len(capacity_counter.batch_get_item) == 2, (
            "Should have 2 BatchGetItem calls (disabled walk, META + bucket)"
        )
        assert capacity_counter.batch_get_item[0] == 3, (
            "First BatchGetItem should walk entity, entity _default_ and resource config"
        )
        assert capacity_counter.batch_get_item[1] == 2, (
            "Second BatchGetItem should fetch 1 bucket + 1 META"
        )
        # A create is pinned to its owner's META (ADR-150): the Put and a
        # ConditionCheck in one 2-item transaction, not the single-item PutItem.
        assert capacity_counter.put_item == 0, "A create is never a plain PutItem"
        assert capacity_counter.transact_write_items == [2], (
            "The create's Put and its META ConditionCheck, in one transaction"
        )
        # Config resolution is skipped when limits are provided, and the
        # create is pinned in its own transaction (ADR-150): no read after it.
        assert capacity_counter.get_item == 1, "Should have 1 GetItem (version check only)"

    def test_acquire_batched_config_resolution_capacity(self, sync_limiter, capacity_counter):
        """Verify: acquire() without limits override uses BatchGetItem for configs (#298).

        Expected calls:
        - 1 GetItem (version check)
        - 1 BatchGetItem for config resolution (entity, entity_default, resource, system)
        - 1 BatchGetItem with 2 keys = entity META + 1 bucket
        - 1 TransactWriteItems: the create's Put and its META ConditionCheck
          (ADR-150)

        The config BatchGetItem replaces up to 4 sequential GetItem calls.

        The disable walk (ADR-125) does NOT add a fourth call here: its levels
        are a subset of the config levels, so when the config fetch actually
        read them — as on this cold path — the walk is answered from that same
        response. It reverts to its own BatchGetItem whenever any level came
        from the config cache instead, because a cached value must never
        answer the gate; see
        tests/unit/test_disable.py::TestDisabledWalkReusesTheConfigFetch.
        """
        # Setup entity with stored limits
        limits = [Limit.per_minute("rpm", 1_000_000)]
        sync_limiter.create_entity("cap-batch-config", name="Batch Config Entity")
        sync_limiter.set_limits("cap-batch-config", limits)

        # Reset counter after setup
        capacity_counter.reset()

        with capacity_counter.counting():
            with sync_limiter.acquire(
                entity_id="cap-batch-config",
                resource="api",
                consume={"rpm": 1},
            ):
                pass

        # Verify 2 BatchGetItem calls: configs (serving the disable walk too), buckets
        assert len(capacity_counter.batch_get_item) == 2, (
            "Should have 2 BatchGetItem calls (configs + buckets); the disable walk "
            "reuses the config fetch rather than repeating it (ADR-125)"
        )
        # Config batch fetches 3 keys: entity config, resource config, system config
        # (entity_default also fetched = 4 keys total)
        assert capacity_counter.batch_get_item[0] >= 3, (
            "First BatchGetItem should fetch config keys"
        )
        # Bucket batch fetches META + bucket
        assert capacity_counter.batch_get_item[1] == 2, (
            "Second BatchGetItem should fetch 1 bucket + 1 META"
        )
        # No sequential GetItem for config resolution
        assert capacity_counter.get_item == 1, "Should have only 1 GetItem (version check)"

    def test_available_check_capacity(self, sync_limiter, capacity_counter):
        """Verify: available() reads bucket state without writes.

        A sharded entity's balance is spread across its shards (GHSA-76rv), so
        available() discovers them through the KEYS_ONLY GSI3 index, scoped to
        the resource, and fetches the items it finds plus shard 0 by key
        (deduplicated, #791) — 1 Query + 1 strongly consistent BatchGetItem,
        never a per-shard GetItem — then sums. Still strictly read-only.
        """
        limits = [Limit.per_minute("rpm", 1_000_000)]

        # Setup: create a bucket first
        with sync_limiter.acquire(
            entity_id="cap-available",
            resource="api",
            limits=limits,
            consume={"rpm": 1},
        ):
            pass

        # Reset counter after setup
        capacity_counter.reset()

        with capacity_counter.counting():
            sync_limiter.available(
                entity_id="cap-available",
                resource="api",
                limits=limits,
            )

        # Verify read-only operation
        assert capacity_counter.query == 1, "GSI3 shard discovery should be a single Query"
        assert capacity_counter.batch_get_item == [1], (
            "Discovered shards should be fetched in one BatchGetItem; shard 0, "
            "listed by GSI3 and added by key, is read once"
        )
        assert capacity_counter.batch_get_consistent == [True], (
            "The bucket read is strongly consistent (#791): 1 RCU per item"
        )
        assert capacity_counter.total_wcus == 0, "available() should have no writes"

    def test_available_check_capacity_when_gsi3_lags(self, sync_limiter, capacity_counter):
        """Verify: a bucket GSI3 has not listed yet still costs one read (#791).

        GSI3 is eventually consistent, so right after the acquire that created
        the bucket the index can be empty. Shard 0 is read by key anyway: the
        same 1 Query + 1 BatchGetItem of 1 key (1 RCU, strongly consistent),
        where the index-only read issued no BatchGetItem and reported full
        capacity.
        """
        limits = [Limit.custom("rpm", 100, refill_amount=1, refill_period_seconds=3600)]

        with sync_limiter.acquire(
            entity_id="cap-available-lag",
            resource="api",
            limits=limits,
            consume={"rpm": 20},
        ):
            pass

        repo = sync_limiter._repository
        capacity_counter.reset()

        with (
            patch.object(repo, "_discover_entity_bucket_pks", return_value=[]),
            capacity_counter.counting(),
        ):
            available = sync_limiter.available(
                entity_id="cap-available-lag",
                resource="api",
                limits=limits,
            )

        assert available == {"rpm": 80}
        assert capacity_counter.batch_get_item == [1], "Shard 0 is read by key"
        assert capacity_counter.batch_get_consistent == [True]
        assert capacity_counter.get_item == 0
        assert capacity_counter.total_wcus == 0, "available() should have no writes"

    def test_available_check_capacity_without_a_bucket(self, sync_limiter, capacity_counter):
        """Verify: an entity that never acquired the resource pays the shard-0 read.

        1 Query (empty) + 1 BatchGetItem of shard 0's key, which does not
        exist (1 RCU strongly consistent; DynamoDB charges a read of an absent
        item). Full capacity is reported.
        """
        limits = [Limit.per_minute("rpm", 100)]

        with capacity_counter.counting():
            available = sync_limiter.available(
                entity_id="cap-available-none",
                resource="api",
                limits=limits,
            )

        assert available == {"rpm": 100}
        assert capacity_counter.query == 1
        assert capacity_counter.batch_get_item == [1]
        assert capacity_counter.total_wcus == 0

    @pytest.mark.parametrize("num_limits", [1, 2, 3])
    def test_available_check_multiple_limits_capacity(
        self, sync_limiter, capacity_counter, num_limits
    ):
        """Verify: available() read cost is independent of the limit count.

        All limits for an (entity, resource, shard) share one composite item
        (ADR-114), so shard discovery plus one BatchGetItem covers every limit:
        1 Query + 1 BatchGetItem of 1 item, whatever N is.
        """
        limits = [Limit.per_minute(f"limit_{i}", 1_000_000) for i in range(num_limits)]
        consume = {f"limit_{i}": 1 for i in range(num_limits)}

        # Setup: create buckets first
        with sync_limiter.acquire(
            entity_id=f"cap-avail-multi-{num_limits}",
            resource="api",
            limits=limits,
            consume=consume,
        ):
            pass

        # Reset counter after setup
        capacity_counter.reset()

        with capacity_counter.counting():
            sync_limiter.available(
                entity_id=f"cap-avail-multi-{num_limits}",
                resource="api",
                limits=limits,
            )

        # Verify read-only operation, O(1) in the number of limits
        assert capacity_counter.query == 1, "GSI3 shard discovery should be a single Query"
        assert capacity_counter.batch_get_item == [1], (
            f"{num_limits} limits share one composite item: 1 BatchGetItem of 1 key"
        )
        assert capacity_counter.total_wcus == 0, "available() should have no writes"

    def test_set_limits_capacity(self, sync_limiter, capacity_counter):
        """Verify: set_limits() = 1 WCU (composite) + 1 WCU (audit).

        Expected calls with composite limits (ADR-114):
        - 1 PutItem for composite config item (all limits in one item)
        - 1 PutItem for audit event

        Note: With composite limits, all limits are stored in a single #CONFIG
        item, reducing write cost from N WCUs to 1 WCU regardless of limit count.
        """
        limits = [
            Limit.per_minute("rpm", 1000),
            Limit.per_minute("tpm", 100000),
        ]

        sync_limiter.create_entity("cap-set-limits", name="Set Limits Entity")

        # Reset counter after setup
        capacity_counter.reset()

        with capacity_counter.counting():
            sync_limiter.set_limits("cap-set-limits", limits)

        # Verify capacity consumption with composite limits
        # TransactWriteItems: 1 composite config + 1 registry increment (issue #288)
        # PutItem: 1 audit event
        assert capacity_counter.transact_write_items == [2], (
            "Should transact 1 config + 1 registry increment"
        )
        assert capacity_counter.put_item == 1, "Should put 1 audit event"

    def test_delete_entity_capacity(self, sync_limiter, capacity_counter):
        """Verify: delete_entity() batches in 25-item chunks.

        Expected calls:
        - 2 Queries: 1 table query (entity items) + 1 GSI3 query (bucket items)
        - 1 Query per resource with a bucket, for its reset / top-up operation
          records (ADR-149), all issued at once
        - BatchWriteItem in chunks of 25 items

        For small entities (few items), only 1 BatchWriteItem call.
        """
        # Create entity with multiple items
        limits = [Limit.per_minute("rpm", 1_000_000)]
        sync_limiter.create_entity("cap-delete", name="Delete Test Entity")

        # Create multiple buckets to ensure multiple items
        for resource in ["api1", "api2", "api3"]:
            with sync_limiter.acquire(
                entity_id="cap-delete",
                resource=resource,
                limits=limits,
                consume={"rpm": 1},
            ):
                pass

        # Reset counter after setup
        capacity_counter.reset()

        with capacity_counter.counting():
            sync_limiter.delete_entity("cap-delete")

        # Verify capacity consumption
        assert capacity_counter.query == 2 + 3, (
            "Should have 2 Queries (entity items + GSI3 bucket discovery) "
            "+ 1 per resource for its operation records"
        )
        assert len(capacity_counter.batch_write_item) >= 1, "Should have at least 1 BatchWriteItem"
        # All items should be deleted in the batch
        assert sum(capacity_counter.batch_write_item) >= 1, "Should delete at least 1 item"

    def test_delete_entity_large_capacity(self, sync_limiter, capacity_counter):
        """Verify: delete_entity() with >25 items uses multiple batch calls.

        Creates 30+ items to verify 25-item chunking behavior.
        """
        # Create entity with many items (>25)
        limits = [Limit.per_minute("rpm", 1_000_000)]
        sync_limiter.create_entity("cap-delete-large", name="Large Delete Test Entity")

        # Create 30 buckets (more than 25-item batch limit)
        for i in range(30):
            with sync_limiter.acquire(
                entity_id="cap-delete-large",
                resource=f"api{i}",
                limits=limits,
                consume={"rpm": 1},
            ):
                pass

        # Reset counter after setup
        capacity_counter.reset()

        with capacity_counter.counting():
            sync_limiter.delete_entity("cap-delete-large")

        # Verify capacity consumption
        assert capacity_counter.query == 2 + 30, (
            "Should have 2 Queries (entity items + GSI3 bucket discovery) "
            "+ 1 per resource for its operation records"
        )
        # Should have at least 2 batch write calls (30 items / 25 per batch = 2 batches)
        assert len(capacity_counter.batch_write_item) >= 2, (
            "Should have at least 2 BatchWriteItem calls for >25 items"
        )
        # Verify each batch is at most 25 items
        for batch_size in capacity_counter.batch_write_item:
            assert batch_size <= 25, "Each batch should have at most 25 items"

    def test_single_entity_uses_single_item_api(self, sync_limiter, capacity_counter):
        """Verify: single-item optimization uses correct API per path (issue #313).

        With speculative writes (default-on, issue #315):
        - First acquire: speculative UpdateItem fails (missing bucket) → the slow
          path creates it: Put + META ConditionCheck in one transaction (ADR-150)
        - Second acquire: speculative UpdateItem succeeds (pre-committed, 0 RCU)
        - Cascade first acquire: speculative UpdateItem fails → TransactWriteItems fallback
        """
        limits = [Limit.per_minute("rpm", 1_000_000)]

        # --- Non-cascade: first acquire ---
        # Speculative UpdateItem fails (bucket missing) → fallback creates it
        with capacity_counter.counting():
            with sync_limiter.acquire(
                entity_id="single-api-test",
                resource="api",
                limits=limits,
                consume={"rpm": 1},
            ):
                pass

        assert capacity_counter.put_item == 0, "A create is never a plain PutItem (ADR-150)"
        assert capacity_counter.update_item == 1, "Speculative UpdateItem attempted before fallback"
        assert capacity_counter.transact_write_items == [2], (
            "The create's Put and its META ConditionCheck"
        )

        # --- Non-cascade: second acquire ---
        # Speculative UpdateItem succeeds (pre-committed, no read needed)
        capacity_counter.reset()

        with capacity_counter.counting():
            with sync_limiter.acquire(
                entity_id="single-api-test",
                resource="api",
                limits=limits,
                consume={"rpm": 1},
            ):
                pass

        assert capacity_counter.update_item == 1, "Speculative UpdateItem succeeds (pre-committed)"
        assert capacity_counter.put_item == 0, "Second acquire should not use PutItem"
        assert len(capacity_counter.transact_write_items) == 0, (
            "Single-item should not use TransactWriteItems"
        )

        # --- Cascade: first acquire ---
        # Speculative UpdateItem fails (child bucket missing) → TransactWriteItems fallback
        sync_limiter.create_entity("single-api-parent", name="Parent")
        sync_limiter.create_entity(
            "single-api-child", name="Child", parent_id="single-api-parent", cascade=True
        )
        capacity_counter.reset()

        with capacity_counter.counting():
            with sync_limiter.acquire(
                entity_id="single-api-child",
                resource="api",
                limits=limits,
                consume={"rpm": 1},
            ):
                pass

        assert len(capacity_counter.transact_write_items) == 1, (
            "Cascade fallback should use TransactWriteItems"
        )
        assert capacity_counter.transact_write_items[0] == 4, (
            "Cascade should create 2 items (child + parent), each with its META check"
        )
        assert capacity_counter.update_item == 1, (
            "Speculative UpdateItem attempted for child before fallback"
        )

    def test_adjust_uses_write_each(self, sync_limiter, capacity_counter):
        """Verify: adjust() uses write_each (independent UpdateItem calls).

        With speculative writes (default-on, issue #315):
        - Single entity: speculative UpdateItem (1) + adjust write_each (1) = 2 UpdateItem
        - Cascade: speculative child+parent (2 UpdateItem) + adjust write_each (2) = 4 UpdateItem

        write_each avoids TransactWriteItems for unconditional ADD adjustments,
        saving WCU cost (1 WCU per item vs 2 WCU per item in transactions).
        """
        limits = [Limit.per_minute("rpm", 1_000_000)]

        # --- Single entity: adjust dispatches 1 UpdateItem ---
        with sync_limiter.acquire(
            entity_id="adjust-single",
            resource="api",
            limits=limits,
            consume={"rpm": 1},
        ) as lease:
            pass  # pre-warm bucket

        capacity_counter.reset()

        with capacity_counter.counting():
            with sync_limiter.acquire(
                entity_id="adjust-single",
                resource="api",
                limits=limits,
                consume={"rpm": 1},
            ) as lease:
                lease.adjust(rpm=5)

        # Speculative UpdateItem (pre-committed) + adjustment write_each → UpdateItem
        assert capacity_counter.update_item == 2, (
            "Should have 2 UpdateItem calls (speculative commit + adjustment)"
        )
        assert len(capacity_counter.transact_write_items) == 0, (
            "Adjustment should not use TransactWriteItems"
        )

        # --- Cascade: adjust dispatches 2 independent UpdateItem calls ---
        sync_limiter.create_entity("adjust-parent", name="Parent")
        sync_limiter.create_entity(
            "adjust-child", name="Child", parent_id="adjust-parent", cascade=True
        )

        # Pre-warm buckets
        with sync_limiter.acquire(
            entity_id="adjust-child",
            resource="api",
            limits=limits,
            consume={"rpm": 1},
        ):
            pass

        capacity_counter.reset()

        with capacity_counter.counting():
            with sync_limiter.acquire(
                entity_id="adjust-child",
                resource="api",
                limits=limits,
                consume={"rpm": 1},
            ) as lease:
                lease.adjust(rpm=5)

        # Speculative: child UpdateItem (1) + parent UpdateItem (1) = 2
        # Adjustment: write_each → 2 independent UpdateItem calls
        assert capacity_counter.update_item == 4, (
            "Should have 4 UpdateItem calls (2 speculative + 2 adjustment)"
        )
        assert len(capacity_counter.transact_write_items) == 0, (
            "Speculative path avoids TransactWriteItems"
        )


class TestSpeculativeCapacity:
    """Verify DynamoDB capacity for speculative UpdateItem path (issue #315).

    Speculative acquire skips the BatchGetItem read round trip by attempting
    a conditional UpdateItem directly. On success, saves 1 RCU (0 reads).
    On failure with exhausted bucket, raises immediately (0 RCU, 1 WCU: the failed conditional).
    """

    def test_speculative_success_non_cascade(self, sync_limiter, capacity_counter):
        """Verify: speculative acquire with pre-warmed bucket uses 0 RCU for bucket reads.

        Expected calls (speculative path):
        - GetItem calls (version check + limit resolution)
        - 0 BatchGetItem (no bucket read — this is the savings!)
        - 1 UpdateItem (speculative consume with condition)
        - 0 PutItem, 0 TransactWriteItems
        """
        limits = [Limit.per_minute("rpm", 1_000_000)]

        # Pre-warm: normal path creates the bucket
        with sync_limiter.acquire(
            entity_id="spec-success",
            resource="api",
            limits=limits,
            consume={"rpm": 1},
        ):
            pass

        # Enable speculative writes
        sync_limiter._speculative_writes = True
        capacity_counter.reset()

        with capacity_counter.counting():
            with sync_limiter.acquire(
                entity_id="spec-success",
                resource="api",
                limits=limits,
                consume={"rpm": 1},
            ):
                pass

        # Key assertion: no BatchGetItem (speculative skips bucket read)
        assert len(capacity_counter.batch_get_item) == 0, (
            "Speculative path should not read buckets via BatchGetItem"
        )
        # Single UpdateItem for speculative consume
        assert capacity_counter.update_item == 1, (
            "Should have exactly 1 UpdateItem (speculative consume)"
        )
        assert capacity_counter.put_item == 0, "Speculative should not use PutItem"
        assert len(capacity_counter.transact_write_items) == 0, (
            "Speculative should not use TransactWriteItems"
        )

    def test_speculative_fast_rejection_zero_rcu(self, sync_limiter, capacity_counter):
        """Verify: fast rejection on exhausted bucket uses 0 RCU.

        When speculative UpdateItem fails and refill won't help, we raise
        RateLimitExceeded immediately using ALL_OLD data — no read round trip.

        Expected calls:
        - GetItem calls (version check + limit resolution)
        - 1 UpdateItem (condition fails, but API call still counted)
        - 0 BatchGetItem (no fallback to slow path)
        """
        from zae_limiter.exceptions import RateLimitExceeded

        limits = [Limit.per_minute("rpm", 100)]

        # Pre-warm and exhaust the bucket
        with sync_limiter.acquire(
            entity_id="spec-reject",
            resource="api",
            limits=limits,
            consume={"rpm": 100},
        ):
            pass

        # Enable speculative writes
        sync_limiter._speculative_writes = True
        capacity_counter.reset()

        with capacity_counter.counting():
            with pytest.raises(RateLimitExceeded):
                with sync_limiter.acquire(
                    entity_id="spec-reject",
                    resource="api",
                    limits=limits,
                    consume={"rpm": 50},
                ):
                    pass

        # Key assertion: no BatchGetItem (fast rejection, no slow path)
        assert len(capacity_counter.batch_get_item) == 0, (
            "Fast rejection should not fall back to BatchGetItem"
        )
        # The failed UpdateItem call is still counted
        assert capacity_counter.update_item == 1, "Should have 1 UpdateItem call (condition failed)"
        assert capacity_counter.put_item == 0, "Should not use PutItem"
        assert len(capacity_counter.transact_write_items) == 0, "Should not use TransactWriteItems"

    def test_soft_limit_in_debt_is_still_one_write_and_no_reads(
        self, sync_limiter, capacity_counter
    ):
        """#467: an exhausted soft limit is admitted without a read.

        The server decides soft-ness from the item's own stamp, so the client
        reads nothing to know it. A dripping soft limit is stored as a fill
        instant (#821) and takes no part in the admission write: it is debited
        by the unbounded pair after it (ADR-154), so 0 RCU + 2 WCU. The limit
        is stored config: only config stamps the bucket (ADR-151).
        """
        limits = [Limit.per_minute("rpm", 1_000_000), Limit.per_minute("tpm", 100, soft=True)]
        sync_limiter._repository.set_resource_defaults("api", limits)
        with sync_limiter.acquire(
            entity_id="spec-soft", resource="api", consume={"rpm": 1, "tpm": 100}
        ):
            pass
        sync_limiter._speculative_writes = True
        capacity_counter.reset()

        with capacity_counter.counting():
            with sync_limiter.acquire(
                entity_id="spec-soft", resource="api", consume={"rpm": 1, "tpm": 500}
            ) as lease:
                pass

        assert lease.overdrawn == ["tpm"]
        assert len(capacity_counter.batch_get_item) == 0
        assert capacity_counter.update_item == 2  # the admission, then the soft debit
        assert capacity_counter.put_item == 0
        assert len(capacity_counter.transact_write_items) == 0

    def test_a_soft_override_takes_the_slow_path_and_is_admitted(
        self, sync_limiter, capacity_counter
    ):
        """Review D11: an `acquire(limits=...)` override stamps nothing (it is
        not config), so the fast path would read its soft limit hard and
        reject on it. The request skips the fast path: one slow pass, admitted
        into debt."""
        limits = [Limit.per_minute("rpm", 1_000_000), Limit.per_minute("tpm", 100, soft=True)]
        with sync_limiter.acquire(
            entity_id="spec-soft-o", resource="api", limits=limits, consume={"rpm": 1, "tpm": 100}
        ):
            pass
        sync_limiter._speculative_writes = True
        capacity_counter.reset()

        with capacity_counter.counting():
            with sync_limiter.acquire(
                entity_id="spec-soft-o",
                resource="api",
                limits=limits,
                consume={"rpm": 1, "tpm": 500},
            ) as lease:
                pass

        assert lease.overdrawn == ["tpm"]
        # One write: the slow pass's commit (a one-item transaction is sent as
        # a plain UpdateItem), and no failed fast-path write before it.
        assert capacity_counter.update_item == 1
        assert len(capacity_counter.transact_write_items) == 0
        assert len(capacity_counter.batch_get_item) >= 1  # the slow pass read


class TestBypassCapacity:
    """#311: a bypassed bucket costs what any acquire does, warm."""

    def test_a_warm_bypassed_acquire_is_one_write_and_no_reads(
        self, sync_limiter, capacity_counter
    ):
        repo = sync_limiter._repository
        sync_limiter.set_resource_defaults("api", [Limit.per_minute("rpm", 1)])
        repo.bypass_resource("api")
        for _ in range(2):  # create; then the one refund that teaches the process
            with sync_limiter.acquire("byp", "api", consume={"rpm": 1}):
                pass
        sync_limiter._speculative_writes = True
        capacity_counter.reset()
        with capacity_counter.counting():
            with sync_limiter.acquire("byp", "api", consume={"rpm": 1}) as lease:
                pass
        assert lease.bypassed
        assert len(capacity_counter.batch_get_item) == 0
        assert capacity_counter.update_item == 1
        assert capacity_counter.put_item == 0
        assert len(capacity_counter.transact_write_items) == 0


class TestScheduledFastPathCapacity:
    """The load-bearing claim of #222: a schedule costs the fast path nothing.

    `vu` exists so the speculative condition can gate on a schedule without
    evaluating one. If a scheduled bucket ever reached config — or the
    aggregator's parse, or a shard discovery — the entire design would be a
    more expensive way to do what `set_limits` already does.
    """

    SCHEDULE = (ScheduleEntry(cron="* * * * *", tz="UTC", scale=0.5),)

    def test_future_vu_costs_no_reads(self, sync_limiter, capacity_counter):
        limits = [Limit.per_minute("rpm", 1_000_000).with_schedule(self.SCHEDULE)]
        # Warm the bucket, the entity cache and the config cache.
        with sync_limiter.acquire("vu-cap", "api", limits=limits, consume={"rpm": 1}):
            pass

        capacity_counter.reset()
        with capacity_counter.counting():
            with sync_limiter.acquire("vu-cap", "api", limits=limits, consume={"rpm": 1}):
                pass

        assert capacity_counter.get_item == 0, "fast path must not read config"
        assert capacity_counter.batch_get_item == [], "fast path must not batch-read"
        assert capacity_counter.query == 0, "fast path must not query"
        assert capacity_counter.update_item == 1, "one conditional UpdateItem, as unscheduled"

    def test_an_unscheduled_bucket_costs_exactly_the_same(self, sync_limiter, capacity_counter):
        """Discriminates the test above: the numbers are only meaningful if the
        unscheduled baseline they are being compared to is identical."""
        limits = [Limit.per_minute("rpm", 1_000_000)]
        with sync_limiter.acquire("vu-cap-base", "api", limits=limits, consume={"rpm": 1}):
            pass

        capacity_counter.reset()
        with capacity_counter.counting():
            with sync_limiter.acquire("vu-cap-base", "api", limits=limits, consume={"rpm": 1}):
                pass

        assert capacity_counter.get_item == 0
        assert capacity_counter.batch_get_item == []
        assert capacity_counter.query == 0
        assert capacity_counter.update_item == 1

    def test_the_fan_outs_forced_pass_costs_one_slow_acquire_not_every_one(
        self, sync_limiter, capacity_counter
    ):
        """A limit change forces no slow pass on a dripping bucket (#820, #821).

        The param sync re-expresses each fill instant to the new parameters
        exactly, and a fill instant is pinned on `xi`, never on `vu`, so the
        `vu = 0` the sync stamps demotes nothing: every later acquire stays on
        the fast path. The change cleared this process's image, so the first
        one sends the write an item storing fill instants refuses to learn it
        (+1 WCU); the next is one write."""
        sync_limiter.create_entity("vu-cap-fanout")
        sync_limiter.set_limits("vu-cap-fanout", [Limit.per_minute("rpm", 1_000_000)])
        with sync_limiter.acquire("vu-cap-fanout", "api", consume={"rpm": 1}):
            pass
        sync_limiter.set_limits("vu-cap-fanout", [Limit.per_minute("rpm", 500_000)])

        capacity_counter.reset()
        with capacity_counter.counting():
            with sync_limiter.acquire("vu-cap-fanout", "api", consume={"rpm": 1}):
                pass
        assert capacity_counter.batch_get_item == [], "no forced slow pass"
        assert capacity_counter.update_item == 2

        capacity_counter.reset()
        with capacity_counter.counting():
            with sync_limiter.acquire("vu-cap-fanout", "api", consume={"rpm": 1}):
                pass
        assert capacity_counter.batch_get_item == [], "and the next one is not"
        assert capacity_counter.update_item == 1


class TestDurationWindowCapacity:
    """The claim session quotas rest on (ADR-139, ADR-140): ``reset_after`` is a
    per-rollover cost, never a per-acquire one.

    Inside a live window the fast path is byte-identical to any other bucket's
    — 0 RCU + 1 WCU, no config read, no bucket read. A rollover costs exactly
    one ordinary slow pass plus the fan-out, ``(S - 1) × L`` conditional
    ``UpdateItem``s, and nothing extra at ``S = 1``.
    """

    RESOURCE = "gpt-4"
    WINDOW = timedelta(hours=5)
    WINDOW_MS = 5 * 3_600_000
    T0 = 1_757_000_000_000

    @staticmethod
    def _freeze(limiter, now_ms: int) -> None:
        limiter._repository._now_ms = lambda: now_ms

    @staticmethod
    def _counts(counter) -> dict:
        """Every counter, as a comparable snapshot."""
        return {
            "get_item": counter.get_item,
            "batch_get_item": list(counter.batch_get_item),
            "query": counter.query,
            "put_item": counter.put_item,
            "update_item": counter.update_item,
            "delete_item": counter.delete_item,
            "transact_write_items": list(counter.transact_write_items),
            "batch_write_item": list(counter.batch_write_item),
        }

    def _limits(self, window_limits: int) -> list[Limit]:
        return [
            Limit.quota(f"session{i}", 10_000, reset_after=self.WINDOW)
            for i in range(window_limits)
        ]

    def _seed(self, limiter, entity_id: str, shards: int, window_limits: int) -> None:
        """Anchor one window at ``T0`` and bring ``shards`` shards into it the
        way the real path does: shard 0 first, then doublings, then a draw of
        every new shard, which joins the window in progress."""
        repo = limiter._repository
        consume = {f"session{i}": 1 for i in range(window_limits)}
        limiter.set_limits(entity_id, self._limits(window_limits), resource=self.RESOURCE)
        self._freeze(limiter, self.T0)
        with limiter.acquire(entity_id, self.RESOURCE, consume=consume):
            pass
        count = 1
        while count < shards:
            count = repo.bump_shard_count(entity_id, self.RESOURCE, count)
        # A zero-token draw creates the shard without spending: the ADR-145
        # move grants at most one share per created shard, so a later shard
        # can legitimately start empty and would reject a one-token draw.
        nothing = dict.fromkeys(consume, 0)
        for shard in range(1, shards):
            with pinned_shard(shard), limiter.acquire(entity_id, self.RESOURCE, consume=nothing):
                pass

    @staticmethod
    def _force_slow_pass(limiter, entity_id: str, shard: int) -> None:
        """Close one shard's fast path without moving its window.

        ``vu = 0`` is exactly what the limit-change fan-out stamps (#468), so
        the next acquire on the shard is an ordinary materialising slow pass —
        the baseline a rollover is measured against.
        """
        repo = limiter._repository
        repo._get_client().update_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(repo._namespace_id, entity_id, "gpt-4", shard)},
                "SK": {"S": schema.sk_state()},
            },
            UpdateExpression="SET #vu = :zero",
            ExpressionAttributeNames={"#vu": schema.BUCKET_FIELD_VU},
            ExpressionAttributeValues={":zero": {"N": "0"}},
        )

    def test_inside_a_live_window_an_acquire_is_one_write_and_no_reads(
        self, sync_limiter, capacity_counter
    ):
        """0 RCU + 1 WCU per acquire, ten times over, with zero config reads."""
        sync_limiter.set_limits(
            "win-fast",
            [Limit.quota("session", 10_000, reset_after=self.WINDOW)],
            resource=self.RESOURCE,
        )
        # Warms the config cache and the entity cache, and anchors the window.
        with sync_limiter.acquire("win-fast", self.RESOURCE, consume={"session": 1}):
            pass

        capacity_counter.reset()
        with capacity_counter.counting():
            for _ in range(10):
                with sync_limiter.acquire("win-fast", self.RESOURCE, consume={"session": 1}):
                    pass

        assert capacity_counter.get_item == 0, "the fast path must not read config"
        assert capacity_counter.batch_get_item == [], "nor batch-read buckets"
        assert capacity_counter.query == 0
        assert capacity_counter.update_item == 10, "one conditional UpdateItem per acquire"
        assert capacity_counter.total_rcus == 0
        assert capacity_counter.total_wcus == 10

    def test_an_exhausted_window_rejects_for_free(self, sync_limiter, capacity_counter):
        """A rejection inside the window is the speculative fast rejection: the
        one failed conditional and nothing else. It writes nothing, which is
        also why it cannot move the window's anchor (ADR-139)."""
        sync_limiter.set_limits(
            "win-reject",
            [Limit.quota("session", 3, reset_after=self.WINDOW)],
            resource=self.RESOURCE,
        )
        with sync_limiter.acquire("win-reject", self.RESOURCE, consume={"session": 3}):
            pass

        capacity_counter.reset()
        with capacity_counter.counting():
            with pytest.raises(RateLimitExceeded):
                with sync_limiter.acquire("win-reject", self.RESOURCE, consume={"session": 1}):
                    pass

        assert self._counts(capacity_counter) == {
            "get_item": 0,
            "batch_get_item": [],
            "query": 0,
            "put_item": 0,
            "update_item": 1,
            "delete_item": 0,
            "transact_write_items": [],
            "batch_write_item": [],
        }

    @pytest.mark.parametrize(
        ("shards", "window_limits"),
        [(1, 1), (4, 1), (4, 2)],
        ids=["S=1,L=1", "S=4,L=1", "S=4,L=2"],
    )
    def test_a_rollover_costs_one_slow_pass_plus_the_fan_out(
        self, sync_limiter, capacity_counter, shards, window_limits
    ):
        """Measured, not asserted from the formula: the rollover's counters are
        the non-rolling slow pass's plus ``(S - 1) × L`` UpdateItems, and every
        other counter is identical."""
        entity_id = f"win-roll-{shards}-{window_limits}"
        consume = {f"session{i}": 1 for i in range(window_limits)}
        self._seed(sync_limiter, entity_id, shards, window_limits)
        drawn = min(1, shards - 1)  # a sibling holding a full moved share

        # Baseline: an identical slow pass on the same shard, window still live.
        self._force_slow_pass(sync_limiter, entity_id, drawn)
        self._freeze(sync_limiter, self.T0 + 1_000)
        capacity_counter.reset()
        with capacity_counter.counting(), pinned_shard(drawn):
            with sync_limiter.acquire(entity_id, self.RESOURCE, consume=consume):
                pass
        baseline = self._counts(capacity_counter)

        # The rollover: the same shard, past the window's end. The baseline
        # pass re-stamped `vu` at that end, so this is a boundary demotion.
        self._freeze(sync_limiter, self.T0 + self.WINDOW_MS + 100)
        capacity_counter.reset()
        with capacity_counter.counting(), pinned_shard(drawn):
            with sync_limiter.acquire(entity_id, self.RESOURCE, consume=consume):
                pass
        rollover = self._counts(capacity_counter)

        fan_out = (shards - 1) * window_limits
        assert rollover == {**baseline, "update_item": baseline["update_item"] + fan_out}
        # The slow pass itself, pinned so a change to it is visible here too:
        # the failed speculative UpdateItem, the uncached disabled walk
        # (ADR-125), META + bucket, and the one rf-locked write.
        assert baseline == {
            "get_item": 0,
            "batch_get_item": [3, 2],
            "query": 0,
            "put_item": 0,
            "update_item": 2,
            "delete_item": 0,
            "transact_write_items": [],
            "batch_write_item": [],
        }

        # And the fan-out landed: every shard is on the one new window.
        repo = sync_limiter._repository
        client = repo._get_client()
        starts = set()
        for shard in range(shards):
            item = client.get_item(
                TableName=repo.table_name,
                Key={
                    "PK": {"S": schema.pk_bucket(repo._namespace_id, entity_id, "gpt-4", shard)},
                    "SK": {"S": schema.sk_state()},
                },
            )["Item"]
            for i in range(window_limits):
                starts.add(int(item[schema.bucket_attr(f"session{i}", "ws")]["N"]))
        assert starts == {self.T0 + self.WINDOW_MS + 100}


class TestLimitAddedToExistingBucketCapacity:
    """#633: seeding a limit added after its bucket existed is a one-off cost.

    The seed rides the slow pass the fast path's failed condition already
    routes to — the same reads, and the one rf-locked ``UpdateItem`` it would
    have written anyway, now carrying the missing limit's attributes. After it
    the fast path is back to 0 RCU + 1 WCU. A quota added to a *sharded* entity
    additionally reads its siblings once (ADR-145: a seed is funded by a move or an
    uncovered slot's grant, never minted over a covering sibling), and a
    session quota reads shard 0's window once (ADR-140).
    """

    T0 = 1_757_000_000_000

    @staticmethod
    def _counts(counter) -> dict:
        return {
            "get_item": counter.get_item,
            "batch_get_item": list(counter.batch_get_item),
            "query": counter.query,
            "put_item": counter.put_item,
            "update_item": counter.update_item,
            "transact_write_items": list(counter.transact_write_items),
        }

    def _item_then(self, sync_limiter, entity_id, new_limits):
        repo = sync_limiter._repository
        repo._now_ms = lambda: self.T0
        repo.set_resource_defaults("api", [Limit.per_minute("rpm", 1_000_000)])
        with sync_limiter.acquire(entity_id, "api", consume={"rpm": 1}):
            pass
        repo.set_resource_defaults("api", new_limits)
        repo.invalidate_config_cache()
        # Warm the config cache so only the acquire itself is counted.
        sync_limiter._resolve_limits(entity_id, "api", None)

    def test_the_seed_is_the_slow_pass_write_and_the_fast_path_returns(
        self, sync_limiter, capacity_counter
    ):
        limits = [Limit.per_minute("rpm", 1_000_000), Limit.per_minute("tpm", 1_000_000)]
        self._item_then(sync_limiter, "seed-cap", limits)

        capacity_counter.reset()
        with capacity_counter.counting():
            with sync_limiter.acquire("seed-cap", "api", consume={"rpm": 1, "tpm": 1}):
                pass
        # The failed speculative UpdateItem, the disabled walk, META + bucket,
        # and one rf-locked write that seeds `tpm` — no retry, no extra read.
        assert self._counts(capacity_counter) == {
            "get_item": 0,
            "batch_get_item": [3, 2],
            "query": 0,
            "put_item": 0,
            "update_item": 2,
            "transact_write_items": [],
        }

        capacity_counter.reset()
        with capacity_counter.counting():
            with sync_limiter.acquire("seed-cap", "api", consume={"rpm": 1, "tpm": 1}):
                pass
        assert self._counts(capacity_counter) == {
            "get_item": 0,
            "batch_get_item": [],
            "query": 0,
            "put_item": 0,
            "update_item": 1,
            "transact_write_items": [],
        }

    def test_a_session_quota_on_a_sharded_entity_reads_once_more(
        self, sync_limiter, capacity_counter
    ):
        """Two shards: the seed adds the sibling read (1 Query + 1 BatchGetItem),
        shard 0's strongly consistent window read (1 GetItem) and, no sibling
        covering its slot, the strongly consistent read of every slot a fresh
        grant is planned from (1 BatchGetItem, 1 RCU a slot, #878), once."""
        session = Limit.quota("session", 10, reset_after=timedelta(hours=5))
        repo = sync_limiter._repository
        repo._now_ms = lambda: self.T0
        rpm = Limit.per_minute("rpm", 1_000_000)
        repo.set_resource_defaults("api", [rpm])
        for shard_id in (0, 1):
            state = BucketState.from_limit("seed-shard", "api", rpm, self.T0, shard_count=2)
            repo.transact_write(
                [
                    repo.build_composite_create(
                        "seed-shard", "api", [state], self.T0, shard_id=shard_id, shard_count=2
                    )
                ]
            )
        repo._entity_cache[(repo._namespace_id, "seed-shard")] = (False, None, {"api": 2})
        # A process that learned the count from shard 0 learned its generation
        # with it; one that had not would read shard 0 once first (#858).
        repo._bucket_generations[(repo._namespace_id, "seed-shard", "api")] = 0
        repo.set_resource_defaults("api", [rpm, session])
        repo.invalidate_config_cache()
        sync_limiter._resolve_limits("seed-shard", "api", None)

        capacity_counter.reset()
        with capacity_counter.counting(), pinned_shard(1):
            with sync_limiter.acquire("seed-shard", "api", consume={"session": 1}):
                pass
        counts = self._counts(capacity_counter)
        assert counts["get_item"] == 1, "shard 0's window, strongly consistent"
        assert counts["query"] == 1 and counts["batch_get_item"] == [3, 2, 2, 2], (
            "the sibling read a quota seed takes on a sharded entity, and the"
            " settled read of both slots before its fresh grant"
        )
        # The failed speculative write (refused on `xi`: its image lacks the
        # limit, which sends the request to the slow path at once rather than
        # to a probe of the other shard, ADR-154), the seed, and the fan-out of
        # the window it opened to shard 0.
        assert counts["update_item"] == 3


class TestQuotaGrantCapacity:
    """ADR-145 guards: the quota grant record costs nothing on the fast path,
    and a shard creation funded by a move is one extra read and one 2-item
    transaction — never a clamp per sibling (the #587 reclaim it replaced).
    """

    T0 = 1_757_000_000_000
    QUOTA = Limit.quota("rpd", 1000, cron="0 0 * * *")

    @staticmethod
    def _counts(counter) -> dict:
        return {
            "get_item": counter.get_item,
            "batch_get_item": list(counter.batch_get_item),
            "query": counter.query,
            "put_item": counter.put_item,
            "update_item": counter.update_item,
            "transact_write_items": list(counter.transact_write_items),
        }

    def test_the_fast_path_on_a_quota_is_one_write_and_no_reads(
        self, sync_limiter, capacity_counter
    ):
        sync_limiter._repository._now_ms = lambda: self.T0
        sync_limiter.set_limits("q-fast", [self.QUOTA], resource="api")
        with sync_limiter.acquire("q-fast", "api", consume={"rpd": 1}):
            pass

        capacity_counter.reset()
        with capacity_counter.counting():
            with sync_limiter.acquire("q-fast", "api", consume={"rpd": 1}):
                pass
        assert self._counts(capacity_counter) == {
            "get_item": 0,
            "batch_get_item": [],
            "query": 0,
            "put_item": 0,
            "update_item": 1,
            "transact_write_items": [],
        }

    def test_a_shard_created_by_a_move_is_one_read_and_one_transaction(
        self, sync_limiter, capacity_counter
    ):
        """Shard 0 holds the whole quota at count 1; after a doubling, shard 1
        is created by moving half of it: the sibling read (1 Query + 1
        BatchGetItem) and one transaction carrying the create, the donor
        debit and the owner's META check (ADR-150). The only UpdateItem is
        the fast path's failed attempt on the missing shard — no clamp of
        any sibling. The one GetItem is the stale-count repair's strongly
        consistent read of shard 0's ``shard_count`` after the create lands
        (design §8 R7); it finds no lag here, so it writes nothing."""
        repo = sync_limiter._repository
        repo._now_ms = lambda: self.T0
        sync_limiter.set_limits("q-move", [self.QUOTA], resource="api")
        with sync_limiter.acquire("q-move", "api", consume={"rpd": 0}):
            pass
        assert repo.bump_shard_count("q-move", "api", 1) == 2
        sync_limiter._resolve_limits("q-move", "api", None)

        capacity_counter.reset()
        with capacity_counter.counting(), pinned_shard(1):
            with sync_limiter.acquire("q-move", "api", consume={"rpd": 1}):
                pass
        counts = self._counts(capacity_counter)
        assert counts == {
            # The repair's consistent read of shard 0's count (1 RCU).
            "get_item": 1,
            # The disabled walk, META + bucket, and the siblings the GSI3
            # query found (one key per existing shard: just shard 0 here).
            "batch_get_item": [3, 2, 1],
            "query": 1,
            "put_item": 0,
            "update_item": 1,
            # The create, the donor debit, and the META check (ADR-150).
            "transact_write_items": [3],
        }, counts


class TestMultiResourceCapacity:
    """Verify DynamoDB capacity for one acquire over several resources (ADR-148).

    The #674 shape: ``search`` cascades to the organisation, ``budget`` is per
    user and does not. Warm caches, so every resource takes the fast path.
    """

    @staticmethod
    def _setup(sync_limiter, budget_capacity=1_000_000):
        repo = sync_limiter._repository
        repo.set_resource_defaults("search", [Limit.per_minute("rpm", 1_000_000)])
        repo.set_resource_defaults("budget", [Limit.per_minute("weekly", budget_capacity)])
        repo.set_resource_cascade("budget", False)
        repo.create_entity("org")
        repo.create_entity("user", parent_id="org", cascade=True)

    @staticmethod
    def _acquire(sync_limiter, weekly=1):
        with sync_limiter.acquire(
            "user", "search", {"rpm": 1}, also={"budget": {"weekly": weekly}}
        ):
            pass

    def test_all_admitted_on_the_fast_path_is_three_wcu(self, sync_limiter, capacity_counter):
        """Case 1: 0 RCU, 3 WCU — one UpdateItem per bucket item, nothing else."""
        self._setup(sync_limiter)
        for _ in range(2):  # create the buckets, then warm the entity cache
            self._acquire(sync_limiter)
        capacity_counter.reset()

        with capacity_counter.counting():
            self._acquire(sync_limiter)

        assert capacity_counter.update_item == 3  # user/search, org/search, user/budget
        assert capacity_counter.batch_get_item == []
        assert capacity_counter.get_item == 0
        assert capacity_counter.query == 0
        assert capacity_counter.put_item == 0
        assert capacity_counter.transact_write_items == []

    def test_the_exit_reconcile_is_one_write_per_item(self, sync_limiter, capacity_counter):
        """Case 2: adjusting every resource on exit is 3 independent UpdateItems
        (ADR-148 D7), no transaction: 3 to admit + 3 to reconcile."""
        self._setup(sync_limiter)
        for _ in range(2):
            self._acquire(sync_limiter)
        capacity_counter.reset()

        with capacity_counter.counting():
            with sync_limiter.acquire(
                "user", "search", {"rpm": 1}, also={"budget": {"weekly": 1}}
            ) as lease:
                lease.adjust(rpm=1)
                lease.resource("budget").adjust(weekly=1)

        assert capacity_counter.update_item == 6
        assert capacity_counter.transact_write_items == []
        assert capacity_counter.batch_get_item == []

    def test_a_resource_the_rejection_cache_knows_is_short_costs_nothing(
        self, sync_limiter, capacity_counter
    ):
        """Case 3: 0 RCU, 0 WCU, no round trip at all."""
        self._setup(sync_limiter, budget_capacity=2)
        for _ in range(2):  # the second fast-path write leaves budget at 0
            self._acquire(sync_limiter)
        capacity_counter.reset()

        with capacity_counter.counting():
            with pytest.raises(RateLimitExceeded):
                self._acquire(sync_limiter)

        assert capacity_counter.total_rcus == 0
        assert capacity_counter.total_wcus == 0


class TestFillInstantCapacity:
    """What each write of a dripping limit costs once it is a fill instant (#825).

    ADR-154's two fast-path writes, ADR-155's exact debits and operations,
    ADR-156's raise and #823's resource-level fan-out, counted on one bucket
    holding a 1,000,000/min limit on resource defaults. The clock is frozen,
    so every count below is exact and none depends on how fast the run is.
    Every number in a docstring was measured on this branch, then pinned.
    """

    T0 = 1_757_000_000_000
    RPM = Limit.per_minute("rpm", 1_000_000)
    ZERO = {
        "get_item": 0,
        "batch_get_item": [],
        "batch_get_consistent": [],
        "query": 0,
        "put_item": 0,
        "update_item": 0,
        "delete_item": 0,
        "transact_write_items": [],
        "batch_write_item": [],
    }

    @staticmethod
    def _counts(counter) -> dict:
        return {
            "get_item": counter.get_item,
            "batch_get_item": list(counter.batch_get_item),
            "batch_get_consistent": list(counter.batch_get_consistent),
            "query": counter.query,
            "put_item": counter.put_item,
            "update_item": counter.update_item,
            "delete_item": counter.delete_item,
            "transact_write_items": list(counter.transact_write_items),
            "batch_write_item": list(counter.batch_write_item),
        }

    def _bucket(self, sync_limiter, entity_id, limits=None, consume=None) -> None:
        """Create ``entity_id``'s bucket at ``T0`` on resource defaults.

        The slow path's commit keeps the item it wrote as this process's
        image (#821), so the next request on the shard is planned from the
        truth: one acquire is all the warming a prediction needs.
        """
        repo = sync_limiter._repository
        repo._now_ms = lambda: self.T0
        repo.set_resource_defaults("api", limits or [self.RPM])
        with sync_limiter.acquire(entity_id, "api", consume=consume or {"rpm": 1}):
            pass

    @staticmethod
    @contextmanager
    def _update_outcomes(repo) -> Iterator[list[str | None]]:
        """Each UpdateItem's outcome, in order: None when it landed, else its error code."""
        client = repo._get_client()
        original = client.update_item
        outcomes: list[str | None] = []

        def recording(*args, **kwargs):
            try:
                response = original(*args, **kwargs)
            except ClientError as e:
                outcomes.append(e.response["Error"]["Code"])
                raise
            outcomes.append(None)
            return response

        client.update_item = recording
        try:
            yield outcomes
        finally:
            client.update_item = original

    @staticmethod
    def _item(repo, entity_id: str, shard: int = 0) -> dict:
        return repo._get_client().get_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(repo._namespace_id, entity_id, "api", shard)},
                "SK": {"S": schema.sk_state()},
            },
            ConsistentRead=True,
        )["Item"]

    def test_a_predicted_admission_is_one_write_and_no_read(self, sync_limiter, capacity_counter):
        """Measured: 0 reads, 1 UpdateItem (landed) = 0 RCU + 1 WCU.

        The image is the truth (this process is the only writer), so the side
        ``plan_first`` picks for ``rpm`` and ``wcu`` is the side the item is on.
        """
        repo = sync_limiter._repository
        self._bucket(sync_limiter, "fi-predicted")

        capacity_counter.reset()
        with capacity_counter.counting(), self._update_outcomes(repo) as outcomes:
            with sync_limiter.acquire("fi-predicted", "api", consume={"rpm": 1}):
                pass

        assert outcomes == [None]
        assert self._counts(capacity_counter) == {**self.ZERO, "update_item": 1}

    @pytest.mark.parametrize("shard", [0, 1])
    def test_an_admission_and_its_rollback_are_one_write_each(
        self, sync_limiter, capacity_counter, shard
    ):
        """Measured: 0 reads, 1 UpdateItem to enter and 1 to roll back = 0 RCU + 1 WCU each.

        Each write is conditioned on the bucket generation it was planned at
        (#858): one more term of the same write, on shard 0 and on a sibling,
        never a read of shard 0.
        """
        repo = sync_limiter._repository
        entity = f"fi-generation-{shard}"
        self._bucket(sync_limiter, entity)
        assert repo.raise_shards(entity, "api", 1) == 2
        with pinned_shard(shard), sync_limiter.acquire(entity, "api", consume={"rpm": 1}):
            pass  # this process has seen the shard

        capacity_counter.reset()
        with capacity_counter.counting(), self._update_outcomes(repo) as outcomes:
            with pytest.raises(RuntimeError, match="abort"), pinned_shard(shard):
                with sync_limiter.acquire(entity, "api", consume={"rpm": 1}):
                    entered = self._counts(capacity_counter)
                    raise RuntimeError("abort")

        assert entered == {**self.ZERO, "update_item": 1}
        assert outcomes == [None, None]
        assert self._counts(capacity_counter) == {**self.ZERO, "update_item": 2}

    @pytest.mark.parametrize(
        ("width", "before", "spent", "reads", "transaction"),
        [(2, 600_000, 300_000, [], []), (2, 1, 600_000, [1], [2]), (8, 1, 950_000, [7], [8])],
    )
    def test_a_rollback_after_a_raise_follows_the_split(
        self, sync_limiter, capacity_counter, width, before, spent, reads, transaction
    ):
        """Measured: the refused return, then one write per shard the refund lands on (#857).

        The lease's debit was made at one shard and the bucket was raised to
        ``width`` while it was open, so the return pinned on a count of 1 is
        refused (1 WCU, its ``ALL_OLD`` the read). A refund the shard has room
        for (it was below its new share before the lease) is then one
        ``UpdateItem``: 0 RCU + 2 WCU. One it cannot hold reads
        the shards split from it strongly consistently (1 RCU each, one
        ``BatchGetItem``) and lands as one transaction with an ``Update`` per
        shard it reaches (2 WCU each): 1 RCU + 5 WCU at two shards, 7 RCU +
        17 WCU at eight when it reaches them all.
        """
        repo = sync_limiter._repository
        entity = f"fi-split-return-{width}-{spent}"
        self._bucket(sync_limiter, entity, consume={"rpm": before})

        with capacity_counter.counting(), self._update_outcomes(repo) as outcomes:
            with pytest.raises(RuntimeError, match="abort"):
                with sync_limiter.acquire(entity, "api", consume={"rpm": spent}):
                    count = 1
                    while count < width:
                        assert repo.raise_shards(entity, "api", count) == 2 * count
                        count *= 2
                    capacity_counter.reset()
                    del outcomes[:]
                    raise RuntimeError("abort")

        landed = [] if transaction else [None]
        assert outcomes == ["ConditionalCheckFailedException", *landed]
        assert self._counts(capacity_counter) == {
            **self.ZERO,
            "update_item": len(outcomes),
            "batch_get_item": reads,
            "batch_get_consistent": [True for _ in reads],
            "transact_write_items": transaction,
        }

    def test_a_misprediction_is_one_more_write_and_no_read(self, sync_limiter, capacity_counter):
        """Measured: 0 reads, 2 UpdateItems (the first refused) = 0 RCU + 2 WCU.

        This process's image is the create at ``T0``, so at ``T1 = T0 + 60 s``
        it shows ``rpm`` and ``wcu`` full and plans the full write
        (``fi < stamp``). Another process admitted a request at ``T1`` first,
        so neither is full: the full write is refused, its ``ALL_OLD`` plans
        the not-full write with the same stamp, and that one lands. Both
        debits are on the item exactly.
        """
        repo = sync_limiter._repository
        self._bucket(sync_limiter, "fi-miss")
        t1 = self.T0 + 60_000
        repo._now_ms = lambda: t1
        other_repo = SyncRepository.open(stack="test-rate-limits", parallel_mode="serial")
        other_repo._now_ms = lambda: t1
        with SyncRateLimiter(repository=other_repo) as other:
            with other.acquire("fi-miss", "api", consume={"rpm": 1}):
                pass

            capacity_counter.reset()
            with capacity_counter.counting(), self._update_outcomes(repo) as outcomes:
                with sync_limiter.acquire("fi-miss", "api", consume={"rpm": 1}):
                    pass

        assert outcomes == ["ConditionalCheckFailedException", None]
        assert self._counts(capacity_counter) == {**self.ZERO, "update_item": 2}
        params = fill_instant.ShardParams(1_000_000_000, 1_000_000_000, 60_000, 1)
        item = self._item(repo, "fi-miss")
        assert stored_fill_instant(item, "rpm") == (
            fill_instant.stamp(t1, params) + 2 * fill_instant.span(1000, params)
        )
        assert int(item[schema.bucket_attr("rpm", schema.BUCKET_FIELD_TC)]["N"]) == 3000

    def test_a_soft_dripping_limit_is_one_more_write(self, sync_limiter, capacity_counter):
        """Measured: 0 reads, 2 UpdateItems (both landed) = 0 RCU + 2 WCU.

        A soft fill instant takes no part in the admission write; the
        unbounded debit pair debits it afterwards, planned from the
        admission's ``ALL_NEW`` (ADR-154, ADR-151).
        """
        repo = sync_limiter._repository
        limits = [self.RPM, Limit.per_minute("tpm", 1_000_000, soft=True)]
        self._bucket(sync_limiter, "fi-soft", limits, {"rpm": 1, "tpm": 1})

        capacity_counter.reset()
        with capacity_counter.counting(), self._update_outcomes(repo) as outcomes:
            with sync_limiter.acquire("fi-soft", "api", consume={"rpm": 1, "tpm": 1}):
                pass

        assert outcomes == [None, None]  # the admission, then the soft debit
        assert self._counts(capacity_counter) == {**self.ZERO, "update_item": 2}

    def test_lease_consume_is_one_write_when_called(self, sync_limiter, capacity_counter):
        """Measured: 1 UpdateItem to enter, +1 at ``consume()``, +0 at exit.

        Since #822 ``consume()`` is admitted when called, the same predicted
        fast-path write as the acquire, and never written again at exit.
        """
        self._bucket(sync_limiter, "fi-consume")

        capacity_counter.reset()
        with capacity_counter.counting():
            with sync_limiter.acquire("fi-consume", "api", consume={"rpm": 1}) as lease:
                entered = capacity_counter.update_item
                lease.consume(rpm=1)
                called = capacity_counter.update_item

        assert (entered, called) == (1, 2)
        assert lease.consumed == {"rpm": 2}
        assert self._counts(capacity_counter) == {**self.ZERO, "update_item": 2}

    def test_a_positive_adjustment_is_one_write_at_exit(self, sync_limiter, capacity_counter):
        """Measured: 1 UpdateItem to enter, +0 at ``adjust()``, +1 at exit.

        A positive adjustment of a fill instant is ADR-155's debit pair,
        unbounded, planned from the cached image: one write, no read.
        """
        self._bucket(sync_limiter, "fi-adjust")

        capacity_counter.reset()
        with capacity_counter.counting():
            with sync_limiter.acquire("fi-adjust", "api", consume={"rpm": 1}) as lease:
                lease.adjust(rpm=5)
                adjusted = capacity_counter.update_item

        assert adjusted == 1
        assert self._counts(capacity_counter) == {**self.ZERO, "update_item": 2}

    @pytest.mark.parametrize("shards", [1, 2], ids=["S=1", "S=2"])
    def test_reset_and_top_up_are_one_transaction_of_s_plus_two(
        self, sync_limiter, capacity_counter, shards
    ):
        """Measured, identical for ``reset_bucket`` and ``top_up`` (ADR-149, #820):

        - 1 GetItem: the owner's META, strongly consistent;
        - 1 BatchGetItem of 4 config keys (entity, entity ``_default_``,
          resource, system), uncached and eventually consistent;
        - 1 GSI3 Query, then 1 strongly consistent BatchGetItem of the S shards;
        - 1 TransactWriteItems of S + 2 items: each shard's ``Update``, the
          operation record and the audit event.

        S = 1: BatchGetItem ``[4, 1]``, transaction ``[3]``; S = 2: ``[4, 2]``
        and ``[4]``. No UpdateItem, PutItem or retry.
        """
        repo = sync_limiter._repository
        self._bucket(sync_limiter, "fi-ops")
        if shards == 2:
            assert repo.raise_shards("fi-ops", "api", 1) == 2
        expected = {
            **self.ZERO,
            "get_item": 1,
            "batch_get_item": [4, shards],
            "batch_get_consistent": [False, True],
            "query": 1,
            "transact_write_items": [shards + 2],
        }

        capacity_counter.reset()
        with capacity_counter.counting():
            assert repo.reset_bucket("fi-ops", "api").shards == shards
        assert self._counts(capacity_counter) == expected

        capacity_counter.reset()
        with capacity_counter.counting():
            assert repo.top_up("fi-ops", "api", {"rpm": 10}).shards == shards
        assert self._counts(capacity_counter) == expected

    @pytest.mark.parametrize("start", [1, 16], ids=["1->2", "16->32"])
    def test_a_raise_is_s_markers_and_one_transaction(self, sync_limiter, capacity_counter, start):
        """Measured (ADR-156), from S to 2S shards: S marker UpdateItems, whose
        ``ALL_NEW`` is the raise's read (no read call), then one
        TransactWriteItems of 2S + 1 items (S ``Update``s, S ``Put``s, one owner
        ``ConditionCheck``).

        1 -> 2: 1 UpdateItem + ``[3]`` = 7 WCU. 16 -> 32: 16 UpdateItems +
        ``[33]`` = 82 WCU. (The walk 1 -> 32 is 7 + 12 + 22 + 42 + 82 = 165 WCU.)
        """
        repo = sync_limiter._repository
        self._bucket(sync_limiter, "fi-raise")
        count = 1
        while count < start:
            count = repo.raise_shards("fi-raise", "api", count)
        assert count == start

        capacity_counter.reset()
        with capacity_counter.counting():
            assert repo.raise_shards("fi-raise", "api", start) == 2 * start

        assert self._counts(capacity_counter) == {
            **self.ZERO,
            "update_item": start,
            "transact_write_items": [2 * start + 1],
        }

    @pytest.mark.parametrize("shards", [2, 8, 32], ids=["S=2", "S=8", "S=32"])
    def test_a_collapse_is_a_close_a_flip_and_one_drain_per_sixteen_shards(
        self, sync_limiter, capacity_counter, shards
    ):
        """Measured (ADR-157, #859), a bucket from S shards back to one.

        - 4 strongly consistent GetItems: the 0.19.0 gate's version record
          (once per repository, with the ``client_min_version`` ratchet's
          UpdateItem), shard 0 before it is closed, shard 0 again for the
          flip, and once more for the bucket generation.
        - 2 strongly consistent BatchGetItems of the S - 1 other slots: the
          one that finds them open, and the one showing every one closed,
          which is what the flip takes in (1 RCU a shard each).
        - 1 transaction of S items: a check on shard 0 and a fence per other
          shard. Then the flip, a transaction of one item.
        - 2 GSI3 discovery Queries: the drain's first pass and the pass that
          finds nothing left.
        - Per 16 shards drained: a strongly consistent GetItem of shard 0, a
          strongly consistent BatchGetItem of the chunk's shards, and one
          transaction, a check on shard 0 and a Delete per shard.
        - 3 UpdateItems (the ratchet, the stamp closing shard 0, and the write
          clearing its drain record) and the audit event's PutItem.

        ``4S + 4 + 2 * ceil((S - 1) / 16)`` WCU: 14 at S = 2, 38 at 8, 136 at 32.
        """
        repo = sync_limiter._repository
        self._bucket(sync_limiter, "fi-collapse")
        count = 1
        while count < shards:
            count = repo.raise_shards("fi-collapse", "api", count)
        assert count == shards

        capacity_counter.reset()
        with capacity_counter.counting():
            result = repo.collapse_shards("fi-collapse", "api")
        assert result.drained == shards - 1 and result.remaining == 0
        chunks = [min(16, shards - 1 - at) for at in range(0, shards - 1, 16)]
        assert self._counts(capacity_counter) == {
            **self.ZERO,
            "get_item": 4 + len(chunks),
            "batch_get_item": [shards - 1, shards - 1, *chunks],
            "batch_get_consistent": [True] * (2 + len(chunks)),
            "query": 2,
            "put_item": 1,
            "update_item": 3,
            "transact_write_items": [shards, 1, *(1 + chunk for chunk in chunks)],
        }
        written = 2 * (shards + 1 + sum(1 + chunk for chunk in chunks)) + 4
        assert written == 4 * shards + 4 + 2 * len(chunks)

    @pytest.mark.parametrize(
        ("entities", "shards"), [(1, 1), (3, 1), (1, 2)], ids=["E=1,S=1", "E=3,S=1", "E=1,S=2"]
    )
    def test_a_resource_level_change_fans_out_per_bucket(
        self, sync_limiter, capacity_counter, entities, shards
    ):
        """Measured (#823), ``set_resource_defaults`` over E entities x S shards.

        Re-setting the same limits writes no bucket: 1 GetItem (the level as
        stored, strongly consistent: its flags, and what the fan-outs are
        predicted from, #872), 2 PutItems (the config and its audit event),
        1 UpdateItem (the ``#RESOURCES`` registry). A change adds, on top of
        that:

        - 2 GSI2 Queries, the two discovery passes;
        - 1 strongly consistent BatchGetItem of 4 config keys per (entity,
          resource), however many shards it has;
        - per bucket, 1 strongly consistent GetItem and 1 UpdateItem (its fill
          instant re-expressed in the pinned write, ADR-155), no retry.

        E=1,S=1: 2 GetItem, ``[4]``, 2 UpdateItem. E=3,S=1: 4, ``[4, 4, 4]``,
        4. E=1,S=2: 3, ``[4]``, 3.
        """
        repo = sync_limiter._repository
        for i in range(entities):
            self._bucket(sync_limiter, f"fi-fan-{i}")
            if shards == 2:
                assert repo.raise_shards(f"fi-fan-{i}", "api", 1) == 2

        capacity_counter.reset()
        with capacity_counter.counting():
            repo.set_resource_defaults("api", [self.RPM])
        baseline = self._counts(capacity_counter)
        assert baseline == {**self.ZERO, "get_item": 1, "put_item": 2, "update_item": 1}

        capacity_counter.reset()
        with capacity_counter.counting():
            repo.set_resource_defaults("api", [Limit.per_minute("rpm", 500_000)])
        buckets = entities * shards
        assert self._counts(capacity_counter) == {
            **baseline,
            "get_item": baseline["get_item"] + buckets,
            "batch_get_item": [4] * entities,
            "batch_get_consistent": [True] * entities,
            "query": 2,
            "update_item": baseline["update_item"] + buckets,
        }
        cp = schema.bucket_attr("rpm", schema.BUCKET_FIELD_CP)
        for i in range(entities):
            for shard in range(shards):
                item = self._item(repo, f"fi-fan-{i}", shard)
                assert int(item[cp]["N"]) == 500_000_000
