"""Tests for aggregator processor module."""

import json
import time
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from zae_limiter import fill_instant
from zae_limiter.schedule import ScheduleEntry, decode, decode_reset
from zae_limiter.schema import BUCKET_SCHED_NONE, COLLAPSE_FENCE, MAX_SHARD_COUNT
from zae_limiter_aggregator.processor import (
    WCU_PROACTIVE_MIN_WRITES_PER_SECOND,
    BucketRefillState,
    ConsumptionDelta,
    LimitRefillInfo,
    ProcessResult,
    StructuredLogger,
    _is_quota_limit,
    _parse_bucket_record,
    _quota_sibling_from_image,
    aggregate_bucket_states,
    calculate_snapshot_ttl,
    extract_deltas,
    get_window_end,
    get_window_key,
    process_stream_records,
    propagate_shard_count,
    try_proactive_shard,
    try_refill_bucket,
    update_snapshot,
)


def _refill_deltas(kwargs: dict) -> dict[str, int]:
    """Refill/reset deltas of one aggregator write, keyed by limit name.

    The write carries positional tokens (`#rt{i}` -> `b_{name}_tk`, `:rd{i}`),
    never the limit name (#634), so the name is read back off the alias value.
    """
    names = kwargs["ExpressionAttributeNames"]
    values = kwargs["ExpressionAttributeValues"]
    return {
        names[alias].removeprefix("b_").removesuffix("_tk"): values[f":rd{alias[3:]}"]
        for alias in names
        if alias.startswith("#rt")
    }


class TestConsumptionDelta:
    """Tests for ConsumptionDelta dataclass."""

    def test_dataclass_fields(self) -> None:
        """ConsumptionDelta stores all fields."""
        delta = ConsumptionDelta(
            namespace_id="a7x3kq",
            entity_id="entity-1",
            resource="gpt-4",
            limit_name="tpm",
            tokens_delta=5000,
            timestamp_ms=1704067200000,
        )

        assert delta.namespace_id == "a7x3kq"
        assert delta.entity_id == "entity-1"
        assert delta.resource == "gpt-4"
        assert delta.limit_name == "tpm"
        assert delta.tokens_delta == 5000
        assert delta.timestamp_ms == 1704067200000


class TestProcessResult:
    """Tests for ProcessResult dataclass."""

    def test_dataclass_fields(self) -> None:
        """ProcessResult stores all fields."""
        result = ProcessResult(
            processed_count=10,
            snapshots_updated=5,
            refills_written=3,
            errors=["error1", "error2"],
        )

        assert result.processed_count == 10
        assert result.snapshots_updated == 5
        assert result.refills_written == 3
        assert result.errors == ["error1", "error2"]


class TestExtractDeltas:
    """Tests for extract_deltas function (composite bucket format, ADR-114)."""

    def _make_record(
        self,
        sk: str = "#BUCKET#gpt-4",
        entity_id: str = "entity-1",
        rf: int = 1704067200000,
        limits: dict[str, tuple[int | None, int | None]] | None = None,
    ) -> dict:
        """Helper to create a composite bucket stream record.

        Args:
            sk: Sort key for the composite item.
            entity_id: Entity ID.
            rf: Shared refill timestamp (milliseconds).
            limits: Dict of limit_name -> (old_tc, new_tc) pairs.
                Defaults to {"tpm": (0, 5000000)} (5000 tokens consumed in millitokens).
                Use None values to omit the tc attribute from that image.
        """
        if limits is None:
            limits = {"tpm": (0, 5000000)}

        new_image: dict = {
            "PK": {"S": f"default/ENTITY#{entity_id}"},
            "SK": {"S": sk},
            "entity_id": {"S": entity_id},
            "rf": {"N": str(rf)},
        }
        old_image: dict = {
            "PK": {"S": f"default/ENTITY#{entity_id}"},
            "SK": {"S": sk},
            "entity_id": {"S": entity_id},
            "rf": {"N": str(rf - 1000)},
        }

        for name, (old_tc, new_tc) in limits.items():
            if new_tc is not None:
                new_image[f"b_{name}_tc"] = {"N": str(new_tc)}
            if old_tc is not None:
                old_image[f"b_{name}_tc"] = {"N": str(old_tc)}

        return {
            "eventName": "MODIFY",
            "dynamodb": {
                "NewImage": new_image,
                "OldImage": old_image,
            },
        }

    def test_valid_bucket_record_consumption(self) -> None:
        """Extract deltas from valid composite BUCKET record with consumption."""
        record = self._make_record(
            entity_id="test-entity",
            rf=1704067200000,
            limits={"tpm": (0, 5000000)},
        )

        deltas = extract_deltas(record)

        assert len(deltas) == 1
        delta = deltas[0]
        assert delta.namespace_id == "default"
        assert delta.entity_id == "test-entity"
        assert delta.resource == "gpt-4"
        assert delta.limit_name == "tpm"
        assert delta.tokens_delta == 5000000  # counter delta in millitokens
        assert delta.timestamp_ms == 1704067200000

    def test_valid_bucket_record_refund(self) -> None:
        """Extract negative delta when tokens are released (refund)."""
        record = self._make_record(
            limits={"tpm": (10000000, 5000000)},  # counter decreased
        )

        deltas = extract_deltas(record)

        assert len(deltas) == 1
        assert deltas[0].tokens_delta == -5000000  # negative = returned (millitokens)

    def test_multiple_limits_from_single_record(self) -> None:
        """Composite record with multiple limits produces multiple deltas."""
        record = self._make_record(
            entity_id="multi-limit",
            limits={
                "tpm": (0, 5000000),
                "rpm": (0, 1000),
            },
        )

        deltas = extract_deltas(record)

        assert len(deltas) == 2
        names = {d.limit_name for d in deltas}
        assert names == {"tpm", "rpm"}
        deltas_by_name = {d.limit_name: d for d in deltas}
        assert deltas_by_name["tpm"].tokens_delta == 5000000
        assert deltas_by_name["rpm"].tokens_delta == 1000

    def test_non_bucket_record_returns_empty(self) -> None:
        """Non-BUCKET records return empty list."""
        record = self._make_record(sk="#LIMIT#gpt-4#tpm")
        assert extract_deltas(record) == []

        record = self._make_record(sk="#META")
        assert extract_deltas(record) == []

        record = self._make_record(sk="#RESOURCE#gpt-4")
        assert extract_deltas(record) == []

    def test_zero_delta_returns_empty(self) -> None:
        """Zero tc delta (no consumption change) returns empty list."""
        record = self._make_record(
            limits={"tpm": (1000000, 1000000)},  # same counter = no consumption
        )
        assert extract_deltas(record) == []

    def test_empty_resource_returns_empty(self) -> None:
        """Empty resource in SK returns empty list."""
        record = self._make_record(sk="#BUCKET#")
        assert extract_deltas(record) == []

    def test_missing_counter_returns_empty(self) -> None:
        """Missing tc counter (no b_{name}_tc attributes) returns empty list."""
        # No limits at all → no tc attributes to discover
        record = self._make_record(limits={})
        assert extract_deltas(record) == []

    def test_partial_counter_returns_empty(self) -> None:
        """Partial counter (only one image has it) is skipped."""
        # Only new has counter (old doesn't)
        record = self._make_record(limits={"tpm": (None, 1000000)})
        assert extract_deltas(record) == []

        # Only old has counter (new doesn't, so attribute not discovered)
        record = self._make_record(limits={"tpm": (1000000, None)})
        assert extract_deltas(record) == []

    def test_missing_entity_id_returns_empty(self) -> None:
        """Missing entity_id returns empty list."""
        record = self._make_record()
        del record["dynamodb"]["NewImage"]["entity_id"]
        assert extract_deltas(record) == []

    def test_empty_entity_id_returns_empty(self) -> None:
        """Empty entity_id returns empty list."""
        record = self._make_record()
        record["dynamodb"]["NewImage"]["entity_id"]["S"] = ""
        assert extract_deltas(record) == []

    def test_missing_dynamodb_key(self) -> None:
        """Missing dynamodb key returns empty list."""
        record = {"eventName": "MODIFY"}
        assert extract_deltas(record) == []

    def test_missing_new_image(self) -> None:
        """Missing NewImage returns empty list."""
        record = {"eventName": "MODIFY", "dynamodb": {"OldImage": {}}}
        assert extract_deltas(record) == []


class TestGetWindowKey:
    """Tests for get_window_key function."""

    def test_hourly_window(self) -> None:
        """Hourly window truncates to hour."""
        # 2024-01-01 14:35:22 UTC
        ts_ms = int(datetime(2024, 1, 1, 14, 35, 22, tzinfo=UTC).timestamp() * 1000)
        assert get_window_key(ts_ms, "hourly") == "2024-01-01T14:00:00Z"

    def test_daily_window(self) -> None:
        """Daily window truncates to day."""
        ts_ms = int(datetime(2024, 1, 15, 18, 45, 0, tzinfo=UTC).timestamp() * 1000)
        assert get_window_key(ts_ms, "daily") == "2024-01-15T00:00:00Z"

    def test_monthly_window(self) -> None:
        """Monthly window truncates to first of month."""
        ts_ms = int(datetime(2024, 3, 25, 10, 0, 0, tzinfo=UTC).timestamp() * 1000)
        assert get_window_key(ts_ms, "monthly") == "2024-03-01T00:00:00Z"

    def test_unknown_window_raises(self) -> None:
        """Unknown window type raises ValueError."""
        ts_ms = int(datetime(2024, 1, 1, tzinfo=UTC).timestamp() * 1000)
        with pytest.raises(ValueError, match="Unknown window type"):
            get_window_key(ts_ms, "weekly")

    def test_midnight_boundary(self) -> None:
        """Test midnight boundary."""
        ts_ms = int(datetime(2024, 1, 1, 0, 0, 0, tzinfo=UTC).timestamp() * 1000)
        assert get_window_key(ts_ms, "hourly") == "2024-01-01T00:00:00Z"
        assert get_window_key(ts_ms, "daily") == "2024-01-01T00:00:00Z"

    def test_end_of_day(self) -> None:
        """Test end of day (23:59:59)."""
        ts_ms = int(datetime(2024, 1, 1, 23, 59, 59, tzinfo=UTC).timestamp() * 1000)
        assert get_window_key(ts_ms, "hourly") == "2024-01-01T23:00:00Z"
        assert get_window_key(ts_ms, "daily") == "2024-01-01T00:00:00Z"

    def test_year_boundary(self) -> None:
        """Test year boundary (Dec 31 -> Jan 1)."""
        ts_ms = int(datetime(2024, 12, 31, 23, 30, 0, tzinfo=UTC).timestamp() * 1000)
        assert get_window_key(ts_ms, "daily") == "2024-12-31T00:00:00Z"
        assert get_window_key(ts_ms, "monthly") == "2024-12-01T00:00:00Z"


class TestGetWindowEnd:
    """Tests for get_window_end function."""

    def test_hourly_window_end(self) -> None:
        """Hourly window ends at :59:59."""
        end = get_window_end("2024-01-01T14:00:00Z", "hourly")
        assert end == "2024-01-01T14:59:59Z"

    def test_daily_window_end(self) -> None:
        """Daily window ends at 23:59:59."""
        end = get_window_end("2024-01-15T00:00:00Z", "daily")
        assert end == "2024-01-15T23:59:59Z"

    def test_monthly_window_end_regular(self) -> None:
        """Monthly window ends at last second of month."""
        # January has 31 days
        end = get_window_end("2024-01-01T00:00:00Z", "monthly")
        assert end == "2024-01-31T23:59:59Z"

        # February 2024 (leap year) has 29 days
        end = get_window_end("2024-02-01T00:00:00Z", "monthly")
        assert end == "2024-02-29T23:59:59Z"

        # April has 30 days
        end = get_window_end("2024-04-01T00:00:00Z", "monthly")
        assert end == "2024-04-30T23:59:59Z"

    def test_monthly_window_december_year_rollover(self) -> None:
        """December monthly window correctly rolls to next year."""
        end = get_window_end("2024-12-01T00:00:00Z", "monthly")
        assert end == "2024-12-31T23:59:59Z"

    def test_unknown_window_returns_same(self) -> None:
        """Unknown window returns the input datetime."""
        end = get_window_end("2024-01-01T14:00:00Z", "unknown")
        assert end == "2024-01-01T14:00:00Z"


class TestCalculateSnapshotTtl:
    """Tests for calculate_snapshot_ttl function."""

    def test_returns_future_timestamp(self) -> None:
        """TTL is in the future."""
        now = int(time.time())
        ttl = calculate_snapshot_ttl(90)
        assert ttl > now
        assert ttl >= now + (90 * 86400) - 1  # Allow 1 second variance

    def test_different_ttl_days(self) -> None:
        """Different TTL days produce different results."""
        ttl_30 = calculate_snapshot_ttl(30)
        ttl_90 = calculate_snapshot_ttl(90)
        ttl_365 = calculate_snapshot_ttl(365)

        assert ttl_30 < ttl_90 < ttl_365
        assert ttl_90 - ttl_30 == 60 * 86400
        assert ttl_365 - ttl_90 == 275 * 86400


class TestUpdateSnapshot:
    """Tests for update_snapshot function using mocks.

    Note: moto doesn't fully support the combined SET + ADD update expression
    used by update_snapshot, so we use mocks to verify the correct parameters
    are passed to DynamoDB.
    """

    def test_calls_update_item_with_correct_keys(self) -> None:
        """Verifies update_item is called with correct PK/SK."""
        mock_table = MagicMock()
        delta = ConsumptionDelta(
            namespace_id="default",
            entity_id="entity-1",
            resource="gpt-4",
            limit_name="tpm",
            tokens_delta=5000000,
            timestamp_ms=int(datetime(2024, 1, 1, 14, 30, 0, tzinfo=UTC).timestamp() * 1000),
        )

        update_snapshot(mock_table, delta, "hourly", 90)

        mock_table.update_item.assert_called_once()
        call_kwargs = mock_table.update_item.call_args[1]
        assert call_kwargs["Key"]["PK"] == "default/ENTITY#entity-1"
        assert call_kwargs["Key"]["SK"] == "#USAGE#gpt-4#2024-01-01T14:00:00Z"

    def test_converts_millitokens_to_tokens(self) -> None:
        """Verifies millitokens are converted to tokens."""
        mock_table = MagicMock()
        delta = ConsumptionDelta(
            namespace_id="default",
            entity_id="entity-1",
            resource="gpt-4",
            limit_name="tpm",
            tokens_delta=5000000,  # 5000 tokens in millitokens
            timestamp_ms=int(datetime(2024, 1, 1, 14, 0, 0, tzinfo=UTC).timestamp() * 1000),
        )

        update_snapshot(mock_table, delta, "hourly", 90)

        call_kwargs = mock_table.update_item.call_args[1]
        assert call_kwargs["ExpressionAttributeValues"][":delta"] == 5000

    def test_sets_gsi2_keys(self) -> None:
        """Verifies GSI2 keys are set for resource aggregation."""
        mock_table = MagicMock()
        delta = ConsumptionDelta(
            namespace_id="default",
            entity_id="entity-1",
            resource="gpt-4",
            limit_name="tpm",
            tokens_delta=1000000,
            timestamp_ms=int(datetime(2024, 1, 1, 14, 0, 0, tzinfo=UTC).timestamp() * 1000),
        )

        update_snapshot(mock_table, delta, "hourly", 90)

        call_kwargs = mock_table.update_item.call_args[1]
        assert call_kwargs["ExpressionAttributeValues"][":gsi2pk"] == "default/RESOURCE#gpt-4"
        assert ":gsi2sk" in call_kwargs["ExpressionAttributeValues"]

    def test_sets_ttl(self) -> None:
        """Verifies TTL is set in the future."""
        mock_table = MagicMock()
        delta = ConsumptionDelta(
            namespace_id="default",
            entity_id="entity-1",
            resource="gpt-4",
            limit_name="tpm",
            tokens_delta=1000000,
            timestamp_ms=int(datetime(2024, 1, 1, 14, 0, 0, tzinfo=UTC).timestamp() * 1000),
        )

        update_snapshot(mock_table, delta, "hourly", 90)

        call_kwargs = mock_table.update_item.call_args[1]
        ttl = call_kwargs["ExpressionAttributeValues"][":ttl"]
        assert ttl > int(time.time())

    def test_update_expression_structure(self) -> None:
        """Verifies update expression has correct structure.

        Snapshots use a FLAT schema (no nested data map) to allow atomic upsert
        with ADD counters in a single DynamoDB call. This avoids the "overlapping
        document paths" error that occurs when trying to SET a map AND ADD to
        paths within it in the same expression.

        See: https://github.com/zeroae/zae-limiter/issues/168
        """
        mock_table = MagicMock()
        delta = ConsumptionDelta(
            namespace_id="default",
            entity_id="entity-1",
            resource="gpt-4",
            limit_name="tpm",
            tokens_delta=1000000,
            timestamp_ms=int(datetime(2024, 1, 1, 14, 0, 0, tzinfo=UTC).timestamp() * 1000),
        )

        update_snapshot(mock_table, delta, "hourly", 90)

        call_kwargs = mock_table.update_item.call_args[1]
        expr = call_kwargs["UpdateExpression"]

        # Check SET clause elements - flat top-level attributes with if_not_exists
        assert "entity_id = :entity_id" in expr
        assert "if_not_exists(#resource, :resource)" in expr
        assert "if_not_exists(#window, :window)" in expr
        assert "if_not_exists(#window_start, :window_start)" in expr
        assert "GSI2PK = :gsi2pk" in expr
        assert "GSI2SK = :gsi2sk" in expr

        # Check ADD clause elements - flat top-level counters
        assert "ADD #limit_name :delta" in expr
        assert "#total_events :one" in expr

    def test_expression_attribute_values(self) -> None:
        """Verifies expression attribute values for flat structure."""
        mock_table = MagicMock()
        delta = ConsumptionDelta(
            namespace_id="default",
            entity_id="entity-1",
            resource="gpt-4",
            limit_name="tpm",
            tokens_delta=1000000,
            timestamp_ms=int(datetime(2024, 1, 1, 14, 0, 0, tzinfo=UTC).timestamp() * 1000),
        )

        update_snapshot(mock_table, delta, "hourly", 90)

        call_kwargs = mock_table.update_item.call_args[1]
        values = call_kwargs["ExpressionAttributeValues"]

        assert values[":entity_id"] == "entity-1"
        assert values[":resource"] == "gpt-4"
        assert values[":window"] == "hourly"
        assert values[":window_start"] == "2024-01-01T14:00:00Z"
        assert values[":delta"] == 1000  # 1000000 millitokens / 1000
        assert values[":one"] == 1

    def test_expression_attribute_names(self) -> None:
        """Verifies expression attribute names for flat structure."""
        mock_table = MagicMock()
        delta = ConsumptionDelta(
            namespace_id="default",
            entity_id="entity-1",
            resource="gpt-4",
            limit_name="tpm",
            tokens_delta=1000000,
            timestamp_ms=int(datetime(2024, 1, 1, 14, 0, 0, tzinfo=UTC).timestamp() * 1000),
        )

        update_snapshot(mock_table, delta, "hourly", 90)

        call_kwargs = mock_table.update_item.call_args[1]
        attr_names = call_kwargs["ExpressionAttributeNames"]

        # Flat structure uses top-level attribute names (no #data prefix)
        assert attr_names["#resource"] == "resource"
        assert attr_names["#window"] == "window"
        assert attr_names["#window_start"] == "window_start"
        assert attr_names["#limit_name"] == "tpm"
        assert attr_names["#total_events"] == "total_events"
        assert attr_names["#ttl"] == "ttl"


class TestProcessStreamRecords:
    """Tests for process_stream_records function using mocks."""

    def _make_record(
        self,
        event_name: str = "MODIFY",
        sk: str = "#BUCKET#gpt-4",
        entity_id: str = "entity-1",
        limit_name: str = "tpm",
        old_tc: int | None = 0,
        new_tc: int | None = 5000000,  # 5000 tokens consumed in millitokens
        rf: int = 1704067200000,
    ) -> dict:
        """Helper to create a composite bucket stream record (ADR-114)."""
        new_image: dict = {
            "PK": {"S": f"default/ENTITY#{entity_id}"},
            "SK": {"S": sk},
            "entity_id": {"S": entity_id},
            "rf": {"N": str(rf)},
        }
        old_image: dict = {
            "PK": {"S": f"default/ENTITY#{entity_id}"},
            "SK": {"S": sk},
            "entity_id": {"S": entity_id},
            "rf": {"N": str(rf - 1000)},
        }

        # Add per-limit tc counter (composite format)
        if new_tc is not None:
            new_image[f"b_{limit_name}_tc"] = {"N": str(new_tc)}
        if old_tc is not None:
            old_image[f"b_{limit_name}_tc"] = {"N": str(old_tc)}

        return {
            "eventName": event_name,
            "dynamodb": {
                "NewImage": new_image,
                "OldImage": old_image,
            },
        }

    def test_empty_records(self) -> None:
        """Empty records list returns zero counts."""
        with patch("zae_limiter_aggregator.processor.boto3"):
            result = process_stream_records([], "test_table", ["hourly"])

        assert result.processed_count == 0
        assert result.snapshots_updated == 0
        assert result.errors == []

    def test_filters_non_modify_events(self) -> None:
        """Non-MODIFY events are ignored."""
        records = [
            self._make_record(event_name="INSERT"),
            self._make_record(event_name="REMOVE"),
        ]

        with patch("zae_limiter_aggregator.processor.boto3"):
            result = process_stream_records(records, "test_table", ["hourly"])

        assert result.processed_count == 2
        assert result.snapshots_updated == 0

    def test_processes_valid_modify_events(self) -> None:
        """Valid MODIFY events are processed."""
        records = [
            self._make_record(
                entity_id="e1",
                old_tc=0,
                new_tc=5000000,
            ),
            self._make_record(
                entity_id="e2",
                old_tc=0,
                new_tc=5000000,
            ),
        ]

        with patch("zae_limiter_aggregator.processor.boto3") as mock_boto:
            mock_table = MagicMock()
            mock_boto.resource.return_value.Table.return_value = mock_table

            result = process_stream_records(records, "test_table", ["hourly"])

        assert result.processed_count == 2
        assert result.snapshots_updated == 2  # 2 deltas * 1 window
        assert result.errors == []
        assert mock_table.update_item.call_count == 2

    def test_a_dripping_fill_instant_is_counted_and_never_refilled(self) -> None:
        """#821: a fill instant's usage still reaches the snapshot from `tc`; the
        aggregator writes nothing to the bucket, however spent it is."""
        p = fill_instant.ShardParams(100_000_000, 100_000_000, 60_000, 1)
        now = 1704067200000

        def image(tc: int, spent: int) -> dict:
            return {
                "PK": {"S": "default/BUCKET#e1#gpt-4#0"},
                "SK": {"S": "#STATE"},
                "entity_id": {"S": "e1"},
                "resource": {"S": "gpt-4"},
                "rf": {"N": str(now - 60_000)},
                "xi": {"N": str(now - 60_000)},
                "shard_count": {"N": "1"},
                "b_tpm_cp": {"N": "100000000"},
                "b_tpm_ra": {"N": "100000000"},
                "b_tpm_rp": {"N": "60000"},
                "b_tpm_fi": {"N": str(fill_instant.stamp(now, p) + fill_instant.span(spent, p))},
                "b_tpm_tc": {"N": str(tc)},
            }

        record = {
            "eventName": "MODIFY",
            "dynamodb": {"OldImage": image(0, 0), "NewImage": image(95_000_000, 95_000_000)},
        }
        with patch("zae_limiter_aggregator.processor.boto3") as mock_boto:
            mock_table = MagicMock()
            mock_boto.resource.return_value.Table.return_value = mock_table
            result = process_stream_records([record], "test_table", ["hourly"])

        assert result.errors == []
        assert result.snapshots_updated == 1
        assert result.refills_written == 0
        (call,) = mock_table.update_item.call_args_list  # the snapshot only
        assert "#STATE" not in str(call.kwargs["Key"])
        mock_table.meta.client.transact_write_items.assert_not_called()

    def test_multiple_windows(self) -> None:
        """Updates multiple window types."""
        records = [self._make_record()]

        with patch("zae_limiter_aggregator.processor.boto3") as mock_boto:
            mock_table = MagicMock()
            mock_boto.resource.return_value.Table.return_value = mock_table

            result = process_stream_records(records, "test_table", ["hourly", "daily"])

        assert result.snapshots_updated == 2  # 1 delta * 2 windows
        assert mock_table.update_item.call_count == 2

    def test_handles_extract_deltas_exception(self) -> None:
        """Handles exceptions during extract_deltas."""
        # Create a composite record with invalid tc counter value
        bad_record = {
            "eventName": "MODIFY",
            "dynamodb": {
                "NewImage": {
                    "PK": {"S": "default/ENTITY#entity"},
                    "SK": {"S": "#BUCKET#res"},
                    "entity_id": {"S": "entity"},
                    "rf": {"N": "1704067200000"},
                    "b_limit_tc": {"N": "not_a_number"},  # invalid counter
                },
                "OldImage": {
                    "PK": {"S": "default/ENTITY#entity"},
                    "SK": {"S": "#BUCKET#res"},
                    "entity_id": {"S": "entity"},
                    "rf": {"N": "1704067200000"},
                    "b_limit_tc": {"N": "0"},
                },
            },
        }

        with patch("zae_limiter_aggregator.processor.boto3"):
            result = process_stream_records([bad_record], "test_table", ["hourly"])

        assert result.processed_count == 1
        assert len(result.errors) == 1
        assert "Error processing record" in result.errors[0]

    def test_handles_update_snapshot_exception(self) -> None:
        """Handles exceptions during update_snapshot."""
        records = [self._make_record()]

        with patch("zae_limiter_aggregator.processor.boto3") as mock_boto:
            mock_table = MagicMock()
            mock_table.update_item.side_effect = Exception("DynamoDB error")
            mock_boto.resource.return_value.Table.return_value = mock_table

            result = process_stream_records(records, "test_table", ["hourly"])

        assert result.processed_count == 1
        assert len(result.errors) == 1
        assert "Error updating snapshot" in result.errors[0]

    def test_skips_zero_delta_records(self) -> None:
        """Records with zero tc delta are skipped."""
        records = [
            self._make_record(
                old_tc=1000000,
                new_tc=1000000,  # same counter = zero delta
            ),
        ]

        with patch("zae_limiter_aggregator.processor.boto3"):
            result = process_stream_records(records, "test_table", ["hourly"])

        assert result.processed_count == 1
        assert result.snapshots_updated == 0

    def test_mixed_valid_and_invalid_records(self) -> None:
        """Processes valid records even when some are invalid."""
        records = [
            # Valid: has tc counter with positive delta
            self._make_record(
                entity_id="valid",
                old_tc=0,
                new_tc=5000000,
            ),
            # Invalid: non-bucket SK (will return empty list)
            self._make_record(sk="#LIMIT#res#name"),
            # Invalid: zero tc delta
            self._make_record(
                old_tc=1000000,
                new_tc=1000000,
            ),
        ]

        with patch("zae_limiter_aggregator.processor.boto3") as mock_boto:
            mock_table = MagicMock()
            mock_boto.resource.return_value.Table.return_value = mock_table

            result = process_stream_records(records, "test_table", ["hourly"])

        assert result.processed_count == 3
        assert result.snapshots_updated == 1  # only one valid delta
        assert result.errors == []


class TestStructuredLogger:
    """Tests for StructuredLogger class."""

    def test_info_outputs_valid_json(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Info logs output valid JSON with required fields."""
        logger = StructuredLogger("test.module")
        logger.info("Test message", key="value", count=42)

        captured = capsys.readouterr()
        log_entry = json.loads(captured.out.strip())

        assert log_entry["level"] == "INFO"
        assert log_entry["logger"] == "test.module"
        assert log_entry["message"] == "Test message"
        assert log_entry["key"] == "value"
        assert log_entry["count"] == 42
        assert "timestamp" in log_entry

    def test_warning_with_exc_info(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Warning logs include exception traceback when exc_info=True."""
        logger = StructuredLogger("test.module")
        try:
            raise ValueError("Test error")
        except ValueError:
            logger.warning("An error occurred", exc_info=True, entity_id="test-entity")

        captured = capsys.readouterr()
        log_entry = json.loads(captured.out.strip())

        assert log_entry["level"] == "WARNING"
        assert log_entry["message"] == "An error occurred"
        assert log_entry["entity_id"] == "test-entity"
        assert "exception" in log_entry
        assert "ValueError: Test error" in log_entry["exception"]

    def test_debug_outputs_valid_json(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Debug logs output valid JSON."""
        logger = StructuredLogger("test.module")
        logger.debug("Debug message", resource="gpt-4", limit_name="tpm")

        captured = capsys.readouterr()
        log_entry = json.loads(captured.out.strip())

        assert log_entry["level"] == "DEBUG"
        assert log_entry["resource"] == "gpt-4"
        assert log_entry["limit_name"] == "tpm"

    def test_error_with_exc_info(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Error logs include exception traceback when exc_info=True."""
        logger = StructuredLogger("test.module")
        try:
            raise RuntimeError("Critical failure")
        except RuntimeError:
            logger.error("Critical error", exc_info=True)

        captured = capsys.readouterr()
        log_entry = json.loads(captured.out.strip())

        assert log_entry["level"] == "ERROR"
        assert "exception" in log_entry
        assert "RuntimeError: Critical failure" in log_entry["exception"]


class TestStructuredLoggingIntegration:
    """Integration tests for structured logging in processor functions."""

    def _make_record(
        self,
        event_name: str = "MODIFY",
        sk: str = "#BUCKET#gpt-4",
        entity_id: str = "entity-1",
        limit_name: str = "tpm",
        old_tc: int | None = 0,
        new_tc: int | None = 5000000,  # 5000 tokens consumed in millitokens
        rf: int = 1704067200000,
    ) -> dict:
        """Helper to create a composite bucket stream record (ADR-114)."""
        new_image: dict = {
            "PK": {"S": f"default/ENTITY#{entity_id}"},
            "SK": {"S": sk},
            "entity_id": {"S": entity_id},
            "rf": {"N": str(rf)},
        }
        old_image: dict = {
            "PK": {"S": f"default/ENTITY#{entity_id}"},
            "SK": {"S": sk},
            "entity_id": {"S": entity_id},
            "rf": {"N": str(rf - 1000)},
        }

        # Add per-limit tc counter (composite format)
        if new_tc is not None:
            new_image[f"b_{limit_name}_tc"] = {"N": str(new_tc)}
        if old_tc is not None:
            old_image[f"b_{limit_name}_tc"] = {"N": str(old_tc)}

        return {
            "eventName": event_name,
            "dynamodb": {
                "NewImage": new_image,
                "OldImage": old_image,
            },
        }

    def test_batch_processing_logs_start_and_end(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Logs batch start and completion with metrics."""
        records = [self._make_record()]

        with patch("zae_limiter_aggregator.processor.boto3") as mock_boto:
            mock_table = MagicMock()
            mock_boto.resource.return_value.Table.return_value = mock_table

            process_stream_records(records, "test_table", ["hourly"])

        captured = capsys.readouterr()
        lines = [line for line in captured.out.strip().split("\n") if line]

        # Should have at least: batch start, snapshot update debug, batch end
        assert len(lines) >= 2

        # Parse first and last INFO logs
        logs = [json.loads(line) for line in lines]
        info_logs = [log for log in logs if log["level"] == "INFO"]

        assert len(info_logs) >= 2
        start_log = info_logs[0]
        end_log = info_logs[-1]

        assert start_log["message"] == "Batch processing started"
        assert start_log["record_count"] == 1
        assert start_log["table_name"] == "test_table"

        assert end_log["message"] == "Batch processing completed"
        assert end_log["processed_count"] == 1
        assert "processing_time_ms" in end_log

    def test_error_logs_include_context(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Error logs include entity_id, resource, limit_name."""
        records = [self._make_record()]

        with patch("zae_limiter_aggregator.processor.boto3") as mock_boto:
            mock_table = MagicMock()
            mock_table.update_item.side_effect = Exception("DynamoDB error")
            mock_boto.resource.return_value.Table.return_value = mock_table

            process_stream_records(records, "test_table", ["hourly"])

        captured = capsys.readouterr()
        lines = [line for line in captured.out.strip().split("\n") if line]
        logs = [json.loads(line) for line in lines]
        warning_logs = [log for log in logs if log["level"] == "WARNING"]

        assert len(warning_logs) == 1
        warning_log = warning_logs[0]

        assert warning_log["entity_id"] == "entity-1"
        assert warning_log["resource"] == "gpt-4"
        assert warning_log["limit_name"] == "tpm"
        assert warning_log["window"] == "hourly"
        assert "exception" in warning_log

    def test_snapshot_update_logs_debug(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Successful snapshot updates are logged at DEBUG level."""
        records = [self._make_record()]

        with patch("zae_limiter_aggregator.processor.boto3") as mock_boto:
            mock_table = MagicMock()
            mock_boto.resource.return_value.Table.return_value = mock_table

            process_stream_records(records, "test_table", ["hourly"])

        captured = capsys.readouterr()
        lines = [line for line in captured.out.strip().split("\n") if line]
        logs = [json.loads(line) for line in lines]
        debug_logs = [log for log in logs if log["level"] == "DEBUG"]

        # Find the snapshot debug log (refill skip logs may also appear)
        snapshot_logs = [log for log in debug_logs if log["message"] == "Snapshot updated"]
        assert len(snapshot_logs) == 1
        debug_log = snapshot_logs[0]

        assert debug_log["entity_id"] == "entity-1"
        assert debug_log["resource"] == "gpt-4"
        assert debug_log["limit_name"] == "tpm"
        assert debug_log["window"] == "hourly"
        assert "window_key" in debug_log
        assert "tokens_delta" in debug_log


class TestAggregateBucketStates:
    """Tests for aggregate_bucket_states function."""

    def _make_bucket_record(
        self,
        entity_id: str = "entity-1",
        resource: str = "gpt-4",
        rf: int = 1704067200000,
        limits: dict[str, dict[str, int]] | None = None,
    ) -> dict:
        """Helper to create a composite bucket stream record with full config.

        Args:
            limits: Dict of limit_name -> {old_tc, new_tc, tk, cp, ra, rp}
        """
        if limits is None:
            limits = {
                "tpm": {
                    "old_tc": 0,
                    "new_tc": 5000000,
                    "tk": 95000000,
                    "cp": 100000000,
                    "ra": 100000000,
                    "rp": 60000,
                },
            }

        new_image: dict = {
            "PK": {"S": f"default/ENTITY#{entity_id}"},
            "SK": {"S": f"#BUCKET#{resource}"},
            "entity_id": {"S": entity_id},
            "rf": {"N": str(rf)},
        }
        old_image: dict = {
            "PK": {"S": f"default/ENTITY#{entity_id}"},
            "SK": {"S": f"#BUCKET#{resource}"},
            "entity_id": {"S": entity_id},
            "rf": {"N": str(rf - 1000)},
        }

        for name, fields in limits.items():
            if "new_tc" in fields:
                new_image[f"b_{name}_tc"] = {"N": str(fields["new_tc"])}
            if "old_tc" in fields:
                old_image[f"b_{name}_tc"] = {"N": str(fields["old_tc"])}
            for attr in ("tk", "cp", "ra", "rp"):
                if attr in fields:
                    new_image[f"b_{name}_{attr}"] = {"N": str(fields[attr])}

        return {
            "eventName": "MODIFY",
            "dynamodb": {"NewImage": new_image, "OldImage": old_image},
        }

    def test_single_record_single_limit(self) -> None:
        """Aggregates a single record with one limit."""
        records = [self._make_bucket_record()]
        states = aggregate_bucket_states(records)

        assert len(states) == 1
        key = ("default", "entity-1", "gpt-4", 0)
        assert key in states
        state = states[key]
        assert state.namespace_id == "default"
        assert state.entity_id == "entity-1"
        assert state.resource == "gpt-4"
        assert "tpm" in state.limits
        info = state.limits["tpm"]
        assert info.tc_delta == 5000000
        assert info.tk_milli == 95000000
        assert info.ra_milli == 100000000
        assert info.rp_ms == 60000

    def test_single_record_multiple_limits(self) -> None:
        """Aggregates a composite record with multiple limits."""
        records = [
            self._make_bucket_record(
                limits={
                    "tpm": {
                        "old_tc": 0,
                        "new_tc": 5000000,
                        "tk": 95000000,
                        "cp": 100000000,
                        "ra": 100000000,
                        "rp": 60000,
                    },
                    "rpm": {
                        "old_tc": 0,
                        "new_tc": 1000,
                        "tk": 999000,
                        "cp": 1000000,
                        "ra": 1000000,
                        "rp": 60000,
                    },
                },
            ),
        ]
        states = aggregate_bucket_states(records)

        assert len(states) == 1
        state = states[("default", "entity-1", "gpt-4", 0)]
        assert len(state.limits) == 2
        assert state.limits["tpm"].tc_delta == 5000000
        assert state.limits["rpm"].tc_delta == 1000

    def test_multiple_records_same_bucket_aggregates_deltas(self) -> None:
        """Multiple events for the same bucket accumulate tc deltas."""
        records = [
            self._make_bucket_record(
                rf=1704067200000,
                limits={
                    "tpm": {
                        "old_tc": 0,
                        "new_tc": 2000000,
                        "tk": 98000000,
                        "cp": 100000000,
                        "ra": 100000000,
                        "rp": 60000,
                    }
                },
            ),
            self._make_bucket_record(
                rf=1704067201000,
                limits={
                    "tpm": {
                        "old_tc": 2000000,
                        "new_tc": 5000000,
                        "tk": 95000000,
                        "cp": 100000000,
                        "ra": 100000000,
                        "rp": 60000,
                    }
                },
            ),
        ]
        states = aggregate_bucket_states(records)

        state = states[("default", "entity-1", "gpt-4", 0)]
        assert state.limits["tpm"].tc_delta == 5000000  # 2M + 3M
        # Last event's values
        assert state.limits["tpm"].tk_milli == 95000000
        assert state.rf_ms == 1704067201000

    def test_different_buckets_separate_keys(self) -> None:
        """Different entity+resource pairs get separate entries."""
        records = [
            self._make_bucket_record(entity_id="e1", resource="gpt-4"),
            self._make_bucket_record(entity_id="e2", resource="gpt-4"),
        ]
        states = aggregate_bucket_states(records)
        assert len(states) == 2
        assert ("default", "e1", "gpt-4", 0) in states
        assert ("default", "e2", "gpt-4", 0) in states

    def test_non_modify_events_skipped(self) -> None:
        """INSERT and REMOVE events are ignored."""
        record = self._make_bucket_record()
        record["eventName"] = "INSERT"
        states = aggregate_bucket_states([record])
        assert len(states) == 0

    def test_non_bucket_records_skipped(self) -> None:
        """Non-bucket SK records are ignored."""
        record = self._make_bucket_record()
        record["dynamodb"]["NewImage"]["SK"]["S"] = "#META"
        states = aggregate_bucket_states([record])
        assert len(states) == 0

    def test_missing_tc_counter_skips_limit(self) -> None:
        """Limits without tc counter in both images are skipped."""
        records = [
            self._make_bucket_record(
                limits={
                    "tpm": {
                        "tk": 95000000,
                        "cp": 100000000,
                        "ra": 100000000,
                        "rp": 60000,
                        # no old_tc or new_tc
                    }
                },
            ),
        ]
        states = aggregate_bucket_states(records)
        # Key created but no limits populated
        assert len(states) == 0 or len(states[("default", "entity-1", "gpt-4", 0)].limits) == 0


class TestTryRefillBucket:
    """Tests for try_refill_bucket function.

    Since ADR-156 (#821) a dripping limit is never refilled, trimmed or written
    here, so every write below comes from a quota's reset (`_quota_state`,
    with the calendar-reset tests further down).
    """

    def _make_state(
        self,
        namespace_id: str = "default",
        entity_id: str = "entity-1",
        resource: str = "gpt-4",
        rf_ms: int = 1704067200000,
        limits: dict[str, LimitRefillInfo] | None = None,
    ) -> BucketRefillState:
        """Helper to create a BucketRefillState."""
        if limits is None:
            limits = {
                "tpm": LimitRefillInfo(
                    tc_delta=5000000,
                    tk_milli=50000000,  # 50% of capacity
                    cp_milli=100000000,
                    ra_milli=100000000,  # 100k tokens/min
                    rp_ms=60000,
                ),
            }
        return BucketRefillState(
            namespace_id=namespace_id,
            entity_id=entity_id,
            resource=resource,
            rf_ms=rf_ms,
            limits=limits,
        )

    def test_a_dripping_limit_short_of_its_consumption_is_not_refilled(self) -> None:
        """ADR-156 (#821): no write, however far the projection falls short.

        This used to be the refill's whole job. Every write of a dripping limit
        is now exact (ADR-155), and the client reads a fill instant's balance at
        any instant, so there is nothing for the aggregator to top up.
        """
        mock_table = MagicMock()
        # Low tokens, high consumption, 5 seconds elapsed for refill
        state = self._make_state(
            rf_ms=1704067195000,  # 5s ago
            limits={
                "tpm": LimitRefillInfo(
                    tc_delta=20000000,  # consumed 20k tokens this window
                    tk_milli=5000000,  # only 5k tokens left
                    cp_milli=100000000,
                    ra_milli=100000000,  # 100k/min refill
                    rp_ms=60000,
                ),
            },
        )

        assert try_refill_bucket(mock_table, state, 1704067200000) is False
        mock_table.update_item.assert_not_called()

    @staticmethod
    def _wcu(tk_milli: int) -> LimitRefillInfo:
        return LimitRefillInfo(
            tc_delta=0, tk_milli=tk_milli, cp_milli=1_000_000, ra_milli=1_000_000, rp_ms=1000
        )

    def test_a_reset_that_moves_rf_writes_no_dripping_limit(self) -> None:
        """A quota's reset moves `rf`, and no dripping limit rides on it, `wcu` included.

        ADR-156 (#821) removed the drip top-up and the deferred `wcu` credit
        that rode beside it: neither limit is refilled here any more.
        """
        mock_table = MagicMock()
        state = _quota_state(reset_sched=DAILY_RESET)
        state.limits["tpm"] = LimitRefillInfo(
            tc_delta=20_000_000,
            tk_milli=5_000_000,
            cp_milli=100_000_000,
            ra_milli=100_000_000,
            rp_ms=60_000,
        )
        state.limits["wcu"] = self._wcu(150_000)

        assert try_refill_bucket(mock_table, state, WED_0030) is True

        kwargs = mock_table.update_item.call_args.kwargs
        assert set(_refill_deltas(kwargs)) == {"rpd"}
        written = set(kwargs["ExpressionAttributeNames"].values())
        assert not written & {"b_tpm_tk", "b_tpm_fi", "b_wcu_tk", "b_wcu_fi"}

    def test_wcu_alone_never_causes_a_write(self) -> None:
        """Neither `wcu` nor a full dripping limit is refilled (ADR-156), so no write."""
        mock_table = MagicMock()
        state = self._make_state(
            rf_ms=1704067195000,
            limits={
                "tpm": LimitRefillInfo(
                    tc_delta=1000000,
                    tk_milli=100000000,  # full
                    cp_milli=100000000,
                    ra_milli=100000000,
                    rp_ms=60000,
                ),
                "wcu": self._wcu(150_000),
            },
        )

        assert try_refill_bucket(mock_table, state, 1704067200000) is False
        mock_table.update_item.assert_not_called()

    def test_refill_skipped_when_tokens_sufficient(self) -> None:
        """No write when projected tokens >= consumption (nor, since ADR-156, when not)."""
        mock_table = MagicMock()
        # High tokens, low consumption
        state = self._make_state(
            rf_ms=1704067199000,  # 1s ago
            limits={
                "tpm": LimitRefillInfo(
                    tc_delta=1000000,  # consumed 1k tokens
                    tk_milli=90000000,  # 90k tokens remaining
                    cp_milli=100000000,
                    ra_milli=100000000,
                    rp_ms=60000,
                ),
            },
        )
        now_ms = 1704067200000

        result = try_refill_bucket(mock_table, state, now_ms)

        assert result is False
        mock_table.update_item.assert_not_called()

    def test_refill_skipped_when_no_elapsed_time(self) -> None:
        """Skips refill when no time has elapsed (no tokens to add)."""
        mock_table = MagicMock()
        state = self._make_state(rf_ms=1704067200000)
        now_ms = 1704067200000  # same as rf

        result = try_refill_bucket(mock_table, state, now_ms)

        assert result is False
        mock_table.update_item.assert_not_called()

    def test_conditional_check_failure_returns_false(self) -> None:
        """ConditionalCheckFailedException is caught and returns False."""
        mock_table = MagicMock()
        mock_table.update_item.side_effect = ClientError(
            {"Error": {"Code": "ConditionalCheckFailedException", "Message": ""}},
            "UpdateItem",
        )
        state = _quota_state(reset_sched=DAILY_RESET)

        result = try_refill_bucket(mock_table, state, WED_0030)

        assert result is False
        mock_table.update_item.assert_called_once()

    def test_other_client_error_re_raised(self) -> None:
        """Non-conditional ClientErrors are re-raised."""
        mock_table = MagicMock()
        mock_table.update_item.side_effect = ClientError(
            {"Error": {"Code": "ValidationException", "Message": "bad"}},
            "UpdateItem",
        )
        state = _quota_state(reset_sched=DAILY_RESET)

        with pytest.raises(ClientError):
            try_refill_bucket(mock_table, state, WED_0030)

    def test_empty_limits_returns_false(self) -> None:
        """Bucket with no limits returns False."""
        mock_table = MagicMock()
        state = self._make_state(limits={})

        result = try_refill_bucket(mock_table, state, 1704067200000)

        assert result is False
        mock_table.update_item.assert_not_called()

    def test_multiple_limits_single_update(self) -> None:
        """Multiple quotas due a reset produce a single UpdateItem."""
        mock_table = MagicMock()
        state = _quota_state(
            reset_sched=DAILY_RESET,
            limits={
                "rpd": LimitRefillInfo(
                    tc_delta=0, tk_milli=2_000_000, cp_milli=10_000_000, ra_milli=0, rp_ms=1_000
                ),
                "tpd": LimitRefillInfo(
                    tc_delta=0, tk_milli=10, cp_milli=1_000, ra_milli=0, rp_ms=1_000
                ),
            },
        )

        result = try_refill_bucket(mock_table, state, WED_0030)

        assert result is True
        # Single UpdateItem call for both limits
        mock_table.update_item.assert_called_once()
        call_kwargs = mock_table.update_item.call_args[1]
        update_expr = call_kwargs["UpdateExpression"]
        # Both limits should have ADD clauses, through positional aliases
        assert "#rt0 :rd0" in update_expr
        assert "#rt1 :rd1" in update_expr
        assert set(_refill_deltas(call_kwargs)) == {"rpd", "tpd"}

    def test_uses_add_not_set_for_tokens(self) -> None:
        """Verifies ADD is used for token deltas (commutative with speculative writes)."""
        mock_table = MagicMock()
        state = _quota_state(reset_sched=DAILY_RESET)

        try_refill_bucket(mock_table, state, WED_0030)

        call_kwargs = mock_table.update_item.call_args[1]
        update_expr = call_kwargs["UpdateExpression"]
        # Token update must use ADD (not SET) for commutativity
        assert "ADD #rt0 :rd0" in update_expr
        assert call_kwargs["ExpressionAttributeNames"]["#rt0"] == "b_rpd_tk"
        # rf uses SET (optimistic lock)
        assert "SET rf = :new_rf" in update_expr
        # The reset delta should be positive
        refill_delta = _refill_deltas(call_kwargs)["rpd"]
        assert refill_delta > 0

    def test_negative_tc_delta_skips_refill(self) -> None:
        """Negative tc delta (refund) means no consumption pressure, skip refill."""
        mock_table = MagicMock()
        state = self._make_state(
            rf_ms=1704067195000,
            limits={
                "tpm": LimitRefillInfo(
                    tc_delta=-5000000,  # tokens were returned
                    tk_milli=50000000,
                    cp_milli=100000000,
                    ra_milli=100000000,
                    rp_ms=60000,
                ),
            },
        )
        now_ms = 1704067200000

        result = try_refill_bucket(mock_table, state, now_ms)

        assert result is False
        mock_table.update_item.assert_not_called()

    def test_every_write_carries_the_raise_guard(self) -> None:
        """ADR-156: a raise pins every shard on what it read, so the refill write
        must not land while the raise's marker (`rx`, a deadline) is live."""
        mock_table = MagicMock()
        assert try_refill_bucket(mock_table, _quota_state(reset_sched=DAILY_RESET), WED_0030)

        kwargs = mock_table.update_item.call_args.kwargs
        assert " AND (attribute_not_exists(#rx) OR #rx <= :rxt)" in kwargs["ConditionExpression"]
        assert kwargs["ExpressionAttributeNames"]["#rx"] == "rx"
        assert kwargs["ExpressionAttributeValues"][":rxt"] == WED_0030

    def test_a_live_raise_marker_refuses_the_write_on_a_real_table(self, mock_dynamodb) -> None:
        """The marker holds the write off until its deadline, then is ignored."""
        table = _moto_table()
        _put_quota_shard(table, 0, tk=200_000, shard_count=1, rf=TUE_2300, rx=WED_0030 + 1)
        state = _quota_state(
            reset_sched=DAILY_RESET,
            namespace_id=MOVE_NS,
            entity_id=MOVE_ENTITY,
            resource=MOVE_RESOURCE,
        )
        state.limits["rpd"].tk_milli = 200_000
        state.limits["rpd"].cp_milli = 1_000_000

        assert try_refill_bucket(table, state, now_ms=WED_0030) is False
        assert _must(table, 0)["b_rpd_tk"] == 200_000
        # At the deadline the marker has lapsed.
        assert try_refill_bucket(table, state, now_ms=WED_0030 + 1) is True
        assert _must(table, 0)["b_rpd_tk"] == 1_000_000


class TestNegativeRefillDelta:
    """A dripping limit over its effective cap is left to the client (ADR-156, #821).

    The aggregator used to trim it with a negative delta (#222 §3.3, #469).
    Every write of a dripping limit is exact now (ADR-155) and the client's
    slow pass clamps it; a quota's reset still trims
    (`TestAggregatorAppliesResets`).
    """

    def test_a_dripping_surplus_is_not_trimmed(self) -> None:
        """A bucket holding more than its cap gets no write from the aggregator."""
        table = MagicMock()
        state = BucketRefillState(
            namespace_id="ns123",
            entity_id="user-1",
            resource="gpt-4",
            shard_count=1,
            rf_ms=1000,
            limits={
                "rpm": LimitRefillInfo(
                    tc_delta=10_000_000,  # busy bucket
                    tk_milli=900_000,
                    cp_milli=500_000,
                    ra_milli=500_000,
                    rp_ms=60_000,
                )
            },
        )
        assert try_refill_bucket(table, state, now_ms=1000) is False
        table.update_item.assert_not_called()

    def test_still_skips_when_nothing_to_do(self) -> None:
        table = MagicMock()
        state = BucketRefillState(
            namespace_id="ns123",
            entity_id="user-1",
            resource="gpt-4",
            shard_count=1,
            rf_ms=1000,
            limits={
                "rpm": LimitRefillInfo(
                    tc_delta=0,
                    tk_milli=500_000,
                    cp_milli=500_000,
                    ra_milli=500_000,
                    rp_ms=60_000,
                )
            },
        )
        assert try_refill_bucket(table, state, now_ms=1000) is False
        table.update_item.assert_not_called()


class TestProcessStreamRecordsRefill:
    """Tests for refill integration in process_stream_records.

    The write comes from a daily quota's reset: since ADR-156 (#821) a
    dripping limit is never refilled.
    """

    @staticmethod
    def _quota_record() -> dict:
        """A daily quota whose midnight edge falls between `rf` and the clock below."""
        return _sched_record(
            limits={"rpd": {"tk": 2_000_000, "cp": 10_000_000, "ra": 0, "rp": 1_000, "tc": 0}},
            rf_ms=TUE_2300,
            rsched=DAILY_RESET_COMPACT,
        )

    def test_refills_written_in_result(self) -> None:
        """ProcessResult includes refills_written count."""
        records = [self._quota_record()]

        with patch("zae_limiter_aggregator.processor.boto3") as mock_boto:
            mock_table = MagicMock()
            mock_boto.resource.return_value.Table.return_value = mock_table

            with patch("zae_limiter_aggregator.processor.time_module") as mock_time:
                mock_time.perf_counter.return_value = 0.0
                mock_time.time.return_value = WED_0030 / 1000

                result = process_stream_records(records, "test_table", ["hourly"])

        assert result.refills_written == 1

    def test_refill_error_captured_in_errors(self) -> None:
        """Errors during refill are logged but don't fail the batch."""
        records = [self._quota_record()]

        with patch("zae_limiter_aggregator.processor.boto3") as mock_boto:
            mock_table = MagicMock()
            # First call succeeds (snapshot), subsequent calls fail (refill)
            call_count = 0

            def side_effect(**kwargs):
                nonlocal call_count
                call_count += 1
                if "ConditionExpression" in kwargs:
                    raise Exception("DynamoDB error")

            mock_table.update_item.side_effect = side_effect
            mock_boto.resource.return_value.Table.return_value = mock_table

            with patch("zae_limiter_aggregator.processor.time_module") as mock_time:
                mock_time.perf_counter.return_value = 0.0
                mock_time.time.return_value = WED_0030 / 1000

                result = process_stream_records(records, "test_table", ["hourly"])

        assert result.refills_written == 0
        assert any("Error refilling bucket" in e for e in result.errors)


class TestNamespaceExtraction:
    """Tests for namespace ID extraction from stream record PKs (#367)."""

    def _make_record(
        self,
        pk: str = "a7x3kq/ENTITY#entity-1",
        sk: str = "#BUCKET#gpt-4",
        entity_id: str = "entity-1",
        rf: int = 1704067200000,
        limits: dict[str, tuple[int, int]] | None = None,
    ) -> dict:
        """Helper to create a stream record with a specific PK."""
        if limits is None:
            limits = {"tpm": (0, 5000000)}

        new_image: dict = {
            "PK": {"S": pk},
            "SK": {"S": sk},
            "entity_id": {"S": entity_id},
            "rf": {"N": str(rf)},
        }
        old_image: dict = {
            "PK": {"S": pk},
            "SK": {"S": sk},
            "entity_id": {"S": entity_id},
            "rf": {"N": str(rf - 1000)},
        }

        for name, (old_tc, new_tc) in limits.items():
            new_image[f"b_{name}_tc"] = {"N": str(new_tc)}
            old_image[f"b_{name}_tc"] = {"N": str(old_tc)}

        return {
            "eventName": "MODIFY",
            "dynamodb": {"NewImage": new_image, "OldImage": old_image},
        }

    def test_extract_namespace_from_pk(self) -> None:
        """_parse_bucket_record extracts namespace_id from PK."""
        record = self._make_record(pk="a7x3kq/ENTITY#user-123", entity_id="user-123")
        parsed = _parse_bucket_record(record)

        assert parsed is not None
        assert parsed.namespace_id == "a7x3kq"
        assert parsed.entity_id == "user-123"

    def test_pre_migration_record_returns_none(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Unprefixed PK (pre-migration) returns None and logs warning."""
        record = self._make_record(pk="ENTITY#user-123", entity_id="user-123")
        parsed = _parse_bucket_record(record)

        assert parsed is None

        captured = capsys.readouterr()
        logs = [json.loads(line) for line in captured.out.strip().split("\n") if line]
        warning_logs = [log for log in logs if log["level"] == "WARNING"]
        assert len(warning_logs) == 1
        assert "pre-migration" in warning_logs[0]["message"].lower()
        assert warning_logs[0]["pk"] == "ENTITY#user-123"

    def test_extract_deltas_propagates_namespace_id(self) -> None:
        """extract_deltas populates namespace_id on ConsumptionDelta."""
        record = self._make_record(pk="ns42/ENTITY#e1", entity_id="e1")
        deltas = extract_deltas(record)

        assert len(deltas) == 1
        assert deltas[0].namespace_id == "ns42"
        assert deltas[0].entity_id == "e1"

    def test_aggregate_bucket_states_propagates_namespace_id(self) -> None:
        """aggregate_bucket_states populates namespace_id on BucketRefillState."""
        records = [self._make_record(pk="nsabc/ENTITY#e1", entity_id="e1")]
        states = aggregate_bucket_states(records)

        assert len(states) == 1
        key = ("nsabc", "e1", "gpt-4", 0)
        assert key in states
        assert states[key].namespace_id == "nsabc"

    def test_cross_namespace_aggregation_independence(self) -> None:
        """Records from different namespaces aggregate independently."""
        records = [
            self._make_record(
                pk="ns1/ENTITY#user-1",
                entity_id="user-1",
                limits={"tpm": (0, 3000000)},
            ),
            self._make_record(
                pk="ns2/ENTITY#user-1",
                entity_id="user-1",
                limits={"tpm": (0, 7000000)},
            ),
        ]
        states = aggregate_bucket_states(records)

        assert len(states) == 2
        assert ("ns1", "user-1", "gpt-4", 0) in states
        assert ("ns2", "user-1", "gpt-4", 0) in states
        assert states[("ns1", "user-1", "gpt-4", 0)].limits["tpm"].tc_delta == 3000000
        assert states[("ns2", "user-1", "gpt-4", 0)].limits["tpm"].tc_delta == 7000000

    def test_update_snapshot_uses_namespaced_keys(self) -> None:
        """update_snapshot passes namespace_id to pk_entity and gsi2_pk_resource."""
        mock_table = MagicMock()
        delta = ConsumptionDelta(
            namespace_id="a7x3kq",
            entity_id="entity-1",
            resource="gpt-4",
            limit_name="tpm",
            tokens_delta=1000000,
            timestamp_ms=int(datetime(2024, 1, 1, 14, 0, 0, tzinfo=UTC).timestamp() * 1000),
        )

        update_snapshot(mock_table, delta, "hourly", 90)

        call_kwargs = mock_table.update_item.call_args[1]
        assert call_kwargs["Key"]["PK"] == "a7x3kq/ENTITY#entity-1"
        assert call_kwargs["ExpressionAttributeValues"][":gsi2pk"] == "a7x3kq/RESOURCE#gpt-4"

    def test_try_refill_bucket_uses_namespaced_key(self) -> None:
        """try_refill_bucket uses new bucket PK format (a quota's reset, ADR-156)."""
        mock_table = MagicMock()
        state = _quota_state(namespace_id="a7x3kq", entity_id="entity-1", reset_sched=DAILY_RESET)

        try_refill_bucket(mock_table, state, WED_0030)

        call_kwargs = mock_table.update_item.call_args[1]
        assert call_kwargs["Key"]["PK"] == "a7x3kq/BUCKET#entity-1#gpt-4#0"
        assert call_kwargs["Key"]["SK"] == "#STATE"

    def test_pre_migration_records_skipped_in_extract_deltas(self) -> None:
        """extract_deltas returns empty list for pre-migration records."""
        record = self._make_record(pk="ENTITY#user-123", entity_id="user-123")
        deltas = extract_deltas(record)
        assert deltas == []

    def test_pre_migration_records_skipped_in_aggregate(self) -> None:
        """aggregate_bucket_states skips pre-migration records."""
        records = [self._make_record(pk="ENTITY#user-123", entity_id="user-123")]
        states = aggregate_bucket_states(records)
        assert len(states) == 0


class TestNewBucketPKParsing:
    """Tests for _parse_bucket_record with new BUCKET PK scheme."""

    def _make_new_pk_record(
        self,
        pk: str = "ns1/BUCKET#user-1#gpt-4#0",
        sk: str = "#STATE",
        entity_id: str = "user-1",
        resource: str = "gpt-4",
        rf: int = 1704067200000,
        shard_count: int = 1,
        limits: dict[str, tuple[int, int]] | None = None,
    ) -> dict:
        """Helper to create a stream record with new BUCKET PK."""
        if limits is None:
            limits = {"rpm": (0, 1000)}

        new_image: dict = {
            "PK": {"S": pk},
            "SK": {"S": sk},
            "entity_id": {"S": entity_id},
            "rf": {"N": str(rf)},
            "shard_count": {"N": str(shard_count)},
        }
        old_image: dict = {
            "PK": {"S": pk},
            "SK": {"S": sk},
            "entity_id": {"S": entity_id},
            "rf": {"N": str(rf - 1000)},
            "shard_count": {"N": str(shard_count)},
        }

        for name, (old_tc, new_tc) in limits.items():
            new_image[f"b_{name}_tc"] = {"N": str(new_tc)}
            old_image[f"b_{name}_tc"] = {"N": str(old_tc)}
            # Add bucket config attrs
            new_image[f"b_{name}_tk"] = {"N": "100000000"}
            new_image[f"b_{name}_cp"] = {"N": "100000000"}
            new_image[f"b_{name}_ra"] = {"N": "100000000"}
            new_image[f"b_{name}_rp"] = {"N": "60000"}

        return {
            "eventName": "MODIFY",
            "dynamodb": {"NewImage": new_image, "OldImage": old_image},
        }

    def test_parse_bucket_record_new_pk(self) -> None:
        """Parser handles new BUCKET PK scheme."""
        record = self._make_new_pk_record()
        result = _parse_bucket_record(record)

        assert result is not None
        assert result.namespace_id == "ns1"
        assert result.entity_id == "user-1"
        assert result.resource == "gpt-4"
        assert result.shard_id == 0
        assert result.shard_count == 1

    def test_parse_bucket_record_new_pk_with_shards(self) -> None:
        """Parser extracts shard_id and shard_count from new PK."""
        record = self._make_new_pk_record(
            pk="ns1/BUCKET#user-1#gpt-4#2",
            shard_count=4,
        )
        result = _parse_bucket_record(record)

        assert result is not None
        assert result.shard_id == 2
        assert result.shard_count == 4

    def test_parse_bucket_record_reads_gc(self) -> None:
        """`b_{name}_gc` (ADR-145) parses into `ParsedBucketLimit.grant_count`."""
        record = self._make_new_pk_record(
            pk="ns1/BUCKET#user-1#gpt-4#1",
            shard_count=4,
            limits={"rpd": (0, 1000)},
        )
        record["dynamodb"]["NewImage"]["b_rpd_gc"] = {"N": "2"}
        parsed = _parse_bucket_record(record)

        assert parsed is not None
        assert parsed.limits["rpd"].grant_count == 2

    def test_parse_bucket_record_missing_gc_is_none(self) -> None:
        """No `b_{name}_gc` attribute decodes to `None` (item predates ADR-145)."""
        record = self._make_new_pk_record(limits={"rpd": (0, 1000)})
        parsed = _parse_bucket_record(record)

        assert parsed is not None
        assert parsed.limits["rpd"].grant_count is None

    def test_parse_bucket_record_old_pk_still_works(self) -> None:
        """Old ENTITY PK with #BUCKET# SK still parses (backwards compat)."""
        record = self._make_new_pk_record(
            pk="ns1/ENTITY#user-1",
            sk="#BUCKET#gpt-4",
        )
        result = _parse_bucket_record(record)

        assert result is not None
        assert result.namespace_id == "ns1"
        assert result.entity_id == "user-1"
        assert result.resource == "gpt-4"
        assert result.shard_id == 0
        assert result.shard_count == 1

    def test_aggregate_bucket_states_keys_by_shard(self) -> None:
        """Different shards for same (entity, resource) are aggregated separately."""
        records = [
            self._make_new_pk_record(
                pk="ns1/BUCKET#user-1#gpt-4#0",
                shard_count=2,
                limits={"rpm": (0, 1000)},
            ),
            self._make_new_pk_record(
                pk="ns1/BUCKET#user-1#gpt-4#1",
                shard_count=2,
                limits={"rpm": (0, 2000)},
            ),
        ]
        states = aggregate_bucket_states(records)
        assert ("ns1", "user-1", "gpt-4", 0) in states
        assert ("ns1", "user-1", "gpt-4", 1) in states
        assert len(states) == 2
        assert states[("ns1", "user-1", "gpt-4", 0)].shard_id == 0
        assert states[("ns1", "user-1", "gpt-4", 1)].shard_id == 1
        assert states[("ns1", "user-1", "gpt-4", 0)].shard_count == 2

    def test_try_refill_bucket_new_pk_and_effective_limits(self) -> None:
        """Refill uses new PK and resets a quota to capacity // shard_count.

        A quota's reset: since ADR-156 (#821) a dripping limit is never refilled.
        """
        mock_table = MagicMock()
        state = _quota_state(namespace_id="ns1", shard_count=2, reset_sched=DAILY_RESET)

        result = try_refill_bucket(mock_table, state, WED_0030)

        assert result is True
        call_kwargs = mock_table.update_item.call_args[1]
        # Verify new PK format
        assert call_kwargs["Key"]["PK"] == "ns1/BUCKET#user-1#gpt-4#0"
        assert call_kwargs["Key"]["SK"] == "#STATE"
        assert _refill_deltas(call_kwargs)["rpd"] == 10_000_000 // 2 - 2_000_000

    def test_extract_deltas_filters_wcu(self) -> None:
        """wcu limit deltas are excluded from usage snapshots."""
        record = self._make_new_pk_record(
            limits={"rpm": (0, 1000), "wcu": (0, 500)},
        )
        deltas = extract_deltas(record)
        limit_names = [d.limit_name for d in deltas]
        assert "rpm" in limit_names
        assert "wcu" not in limit_names

    def test_try_refill_bucket_old_pk_shard_0(self) -> None:
        """Refill for shard_count=1 (old format) uses new PK format."""
        mock_table = MagicMock()
        state = _quota_state(namespace_id="ns1", reset_sched=DAILY_RESET)

        result = try_refill_bucket(mock_table, state, WED_0030)

        assert result is True
        call_kwargs = mock_table.update_item.call_args[1]
        assert call_kwargs["Key"]["PK"] == "ns1/BUCKET#user-1#gpt-4#0"
        assert call_kwargs["Key"]["SK"] == "#STATE"


class TestTryProactiveShard:
    """Tests for try_proactive_shard function.

    Uses wcu token level (remaining / capacity) as the sharding signal.
    Triggers when tokens < 20% of capacity (WCU_PROACTIVE_THRESHOLD_LOW).
    """

    def _make_state(
        self,
        shard_id: int = 0,
        shard_count: int = 1,
    ) -> BucketRefillState:
        return BucketRefillState(
            namespace_id="ns1",
            entity_id="user-1",
            resource="gpt-4",
            shard_id=shard_id,
            shard_count=shard_count,
            rf_ms=1704067200000,
        )

    def test_triggers_at_low_token_level(self) -> None:
        """Proactive sharding triggers when wcu tokens < 20% of capacity."""
        mock_table = MagicMock()
        state = self._make_state()
        wcu_tk_milli = 150_000  # 15% remaining < 20% threshold
        wcu_capacity_milli = 1_000_000

        result = try_proactive_shard(mock_table, state, wcu_tk_milli, wcu_capacity_milli)

        assert result is True
        mock_table.update_item.assert_called_once()
        call_kwargs = mock_table.update_item.call_args[1]
        assert call_kwargs["Key"]["PK"] == "ns1/BUCKET#user-1#gpt-4#0"
        assert call_kwargs["ExpressionAttributeValues"][":new"] == 2
        # Never while a collapse holds shard 0 closed or has shards to drain (#859).
        assert call_kwargs["ConditionExpression"] == (
            "shard_count = :old AND attribute_not_exists(drain_count)"
            " AND (attribute_not_exists(rx) OR rx < :fence)"
        )
        assert call_kwargs["ExpressionAttributeValues"][":fence"] == COLLAPSE_FENCE

    def test_skips_above_threshold(self) -> None:
        """No sharding when wcu tokens >= 20% of capacity."""
        mock_table = MagicMock()
        state = self._make_state()
        wcu_tk_milli = 250_000  # 25% remaining >= 20% threshold
        wcu_capacity_milli = 1_000_000

        result = try_proactive_shard(mock_table, state, wcu_tk_milli, wcu_capacity_milli)

        assert result is False
        mock_table.update_item.assert_not_called()

    def test_skips_non_shard_0(self) -> None:
        """Only shard 0 can be bumped."""
        mock_table = MagicMock()
        state = self._make_state(shard_id=1, shard_count=2)

        result = try_proactive_shard(mock_table, state, 100_000, 1_000_000)

        assert result is False
        mock_table.update_item.assert_not_called()

    def test_conditional_check_failure_returns_false(self) -> None:
        """If another writer already bumped, silently skip."""
        mock_table = MagicMock()
        mock_table.update_item.side_effect = ClientError(
            {"Error": {"Code": "ConditionalCheckFailedException", "Message": ""}},
            "UpdateItem",
        )
        state = self._make_state()

        result = try_proactive_shard(mock_table, state, 100_000, 1_000_000)

        assert result is False

    def test_zero_capacity_skips(self) -> None:
        """Zero wcu capacity does not divide by zero."""
        mock_table = MagicMock()
        state = self._make_state()

        result = try_proactive_shard(mock_table, state, 100_000, 0)

        assert result is False
        mock_table.update_item.assert_not_called()

    def test_triggers_at_zero_tokens(self) -> None:
        """Proactive sharding triggers when wcu tokens are completely exhausted."""
        mock_table = MagicMock()
        state = self._make_state()

        result = try_proactive_shard(mock_table, state, 0, 1_000_000)

        assert result is True

    def test_boundary_at_exactly_20_percent(self) -> None:
        """At exactly 20% remaining, no sharding (threshold is strictly less than)."""
        mock_table = MagicMock()
        state = self._make_state()

        result = try_proactive_shard(mock_table, state, 200_000, 1_000_000)

        assert result is False
        mock_table.update_item.assert_not_called()

    def test_negative_tokens_triggers(self) -> None:
        """Negative tokens (overdrawn wcu) trigger sharding."""
        mock_table = MagicMock()
        state = self._make_state()

        result = try_proactive_shard(mock_table, state, -50_000, 1_000_000)

        assert result is True

    def test_one_millitoken_below_threshold(self) -> None:
        """Off-by-one: 19.9999% < 20% triggers sharding."""
        mock_table = MagicMock()
        state = self._make_state()

        result = try_proactive_shard(mock_table, state, 199_999, 1_000_000)

        assert result is True

    def test_doubles_shard_count_from_2(self) -> None:
        """Verify shard_count * 2 with existing count=2."""
        mock_table = MagicMock()
        state = self._make_state(shard_count=2)

        result = try_proactive_shard(mock_table, state, 100_000, 1_000_000)

        assert result is True
        call_kwargs = mock_table.update_item.call_args[1]
        assert call_kwargs["ExpressionAttributeValues"][":new"] == 4

    def test_never_doubles_at_max_shard_count(self) -> None:
        """At MAX_SHARD_COUNT the aggregator stops, exactly as the client does.

        It used to double to 64 here and keep going: its own write is a MODIFY
        of shard 0 still carrying the low wcu balance, so every invocation
        doubled again, without bound.
        """
        mock_table = MagicMock()
        state = self._make_state(shard_count=MAX_SHARD_COUNT)

        result = try_proactive_shard(mock_table, state, 0, 1_000_000)

        assert result is False
        mock_table.update_item.assert_not_called()

    def test_never_doubles_a_count_already_past_the_cap(self) -> None:
        """An item a runaway left at 2048 is not doubled again."""
        mock_table = MagicMock()
        state = self._make_state(shard_count=2048)

        assert try_proactive_shard(mock_table, state, 0, 1_000_000) is False
        mock_table.update_item.assert_not_called()

    def test_warns_on_reaching_max_shard_count(self, capsys) -> None:
        """The doubling that lands on the cap is written and warned about."""
        mock_table = MagicMock()
        state = self._make_state(shard_id=0, shard_count=MAX_SHARD_COUNT // 2)

        result = try_proactive_shard(mock_table, state, 100_000, 1_000_000)

        assert result is True
        call_kwargs = mock_table.update_item.call_args[1]
        assert call_kwargs["ExpressionAttributeValues"][":new"] == MAX_SHARD_COUNT
        captured = capsys.readouterr().out
        assert '"level": "WARNING"' in captured
        assert "MAX_SHARD_COUNT" in captured
        assert f'"shard_count": {MAX_SHARD_COUNT}' in captured

    def test_projects_the_stored_balance_to_now(self) -> None:
        """A low stored wcu balance whose refill has restored it is not hot.

        Nobody refills wcu on the fast path, so the stored value counts writes
        since the last materialising pass, not writes per second. The client
        projects it before doubling (`_shard_after_wcu_exhaustion`); so must
        the aggregator.
        """
        mock_table = MagicMock()
        state = self._make_state()  # rf_ms = 1704067200000

        result = try_proactive_shard(
            mock_table,
            state,
            100_000,
            1_000_000,
            wcu_refill_amount_milli=1_000_000,
            wcu_refill_period_ms=1000,
            now_ms=state.rf_ms + 2000,
        )

        assert result is False
        mock_table.update_item.assert_not_called()

    def test_projection_still_doubles_under_sustained_pressure(self) -> None:
        """Projected to an instant with too little refill, the balance is still low."""
        mock_table = MagicMock()
        state = self._make_state()

        result = try_proactive_shard(
            mock_table,
            state,
            0,
            1_000_000,
            wcu_refill_amount_milli=1_000_000,
            wcu_refill_period_ms=1000,
            now_ms=state.rf_ms + 100,  # +100 tokens of refill: 10%
        )

        assert result is True
        assert mock_table.update_item.call_args[1]["ExpressionAttributeValues"][":new"] == 2

    def test_batch_size_independent(self) -> None:
        """Token level is invariant to BatchSize (unlike tc_delta)."""
        mock_table = MagicMock()
        state = self._make_state()

        # With old tc_delta metric, BatchSize=100 could only reach 10%.
        # With token level, we check remaining tokens regardless of batch size.
        result = try_proactive_shard(mock_table, state, 100_000, 1_000_000)

        assert result is True  # 10% remaining < 20% threshold

    @staticmethod
    def _dripping(state: BucketRefillState) -> BucketRefillState:
        state.limits["rpm"] = LimitRefillInfo(
            tc_delta=0, tk_milli=0, cp_milli=1_000_000, ra_milli=1_000_000, rp_ms=60_000
        )
        return state

    def test_a_bucket_holding_a_dripping_limit_is_raised_not_doubled(self) -> None:
        """ADR-156 (#821): a dripping balance must move into the shards a raise
        creates, so the bucket goes through `raise_bucket_shards`, on a
        low-level client for the table's region and endpoint, and shard 0's
        count is never doubled in place."""
        table = MagicMock()
        table.name = "rate-limits"
        state = self._dripping(self._make_state(shard_count=2))
        with (
            patch("zae_limiter_aggregator.processor.boto3") as boto,
            patch("zae_limiter_aggregator.processor.raise_bucket_shards", return_value=4) as raise_,
        ):
            assert try_proactive_shard(table, state, 100_000, 1_000_000, now_ms=state.rf_ms)

        table.update_item.assert_not_called()
        meta = table.meta.client.meta
        boto.client.assert_called_once_with(
            "dynamodb", region_name=meta.region_name, endpoint_url=meta.endpoint_url
        )
        raise_.assert_called_once_with(
            boto.client.return_value, "rate-limits", "ns1", "user-1", "gpt-4", 2, state.rf_ms
        )

    def test_a_raise_that_does_not_land_reports_no_shard(self) -> None:
        """Another raise held a shard, or the transaction was cancelled: the
        count returned is no higher, and the client raises on its next `wcu`
        exhaustion."""
        table = MagicMock()
        state = self._dripping(self._make_state(shard_count=2))
        with (
            patch("zae_limiter_aggregator.processor.boto3"),
            patch("zae_limiter_aggregator.processor.raise_bucket_shards", return_value=2),
        ):
            assert not try_proactive_shard(table, state, 100_000, 1_000_000, now_ms=state.rf_ms)
        table.update_item.assert_not_called()

    def test_a_quota_only_bucket_still_doubles_shard_0(self) -> None:
        """Discriminates the tests above: a bucket with no dripping limit keeps
        ADR-133's doubling and ADR-145's lazy creation."""
        table = MagicMock()
        state = self._make_state(shard_count=2)
        state.limits["rpd"] = LimitRefillInfo(
            tc_delta=0,
            tk_milli=0,
            cp_milli=1_000_000,
            ra_milli=0,
            rp_ms=1_000,
            reset_sched=DAILY_RESET,
        )
        with patch("zae_limiter_aggregator.processor.raise_bucket_shards") as raise_:
            assert try_proactive_shard(table, state, 100_000, 1_000_000) is True
        raise_.assert_not_called()
        assert table.update_item.call_args.kwargs["ExpressionAttributeValues"][":new"] == 4

    @staticmethod
    def _with_wcu_burst(
        state: BucketRefillState, writes: int = 100, seconds: int = 1
    ) -> BucketRefillState:
        """The batch carried ``writes`` admitted writes on the shard, stamped
        across ``seconds`` whole seconds by the stream (#848)."""
        state.limits["wcu"] = LimitRefillInfo(
            tc_delta=writes * 1000,
            tk_milli=0,
            cp_milli=1_000_000,
            ra_milli=1_000_000,
            rp_ms=1000,
        )
        state.wcu_first_s = state.rf_ms // 1000
        state.wcu_last_s = state.wcu_first_s + seconds - 1
        return state

    def _raises(self, state: BucketRefillState) -> bool:
        now = state.rf_ms
        with patch("zae_limiter_aggregator.processor.raise_bucket_shards") as raise_:
            raised = try_proactive_shard(
                MagicMock(),
                state,
                0,
                1_000_000,
                now_ms=now,
                wcu_fill_instant=(now + 999) * 1_000_000,
                wcu_refill_amount_milli=1_000_000,
                wcu_refill_period_ms=1000,
            )
        return raised or raise_.called

    def test_a_count_spread_over_the_batch_window_is_no_rate(self) -> None:
        """#849 review: the event source collects a batch for up to 5 s, so 60
        writes in one batch can be ten a second. The rate is taken over the
        seconds the stream stamped them in, plus the second the stamps round
        away."""
        assert not self._raises(self._with_wcu_burst(self._make_state(), 60, seconds=6))
        assert not self._raises(self._with_wcu_burst(self._make_state(), 99, seconds=2))
        assert self._raises(self._with_wcu_burst(self._make_state(), 100, seconds=2))
        assert self._raises(self._with_wcu_burst(self._make_state(), 50, seconds=1))

    def test_a_write_the_stream_did_not_stamp_is_no_rate(self) -> None:
        state = self._with_wcu_burst(self._make_state())
        state.wcu_untimed = True
        assert not self._raises(state)

    def test_the_span_is_read_off_each_record_stamp(self) -> None:
        """Whole seconds, rounded down; a missing or garbled stamp measures nothing."""
        from zae_limiter_aggregator.processor import _note_wcu_write

        state = self._make_state()
        for stamp in (1_700_000_002.9, 1_700_000_000.2, "1700000001"):
            _note_wcu_write(state, {"dynamodb": {"ApproximateCreationDateTime": stamp}})
        assert (state.wcu_first_s, state.wcu_last_s, state.wcu_untimed) == (
            1_700_000_000,
            1_700_000_002,
            False,
        )
        for record in ({"dynamodb": {}}, {"dynamodb": {"ApproximateCreationDateTime": "x"}}):
            untimed = self._make_state()
            _note_wcu_write(untimed, record)
            assert untimed.wcu_untimed

    def test_a_spent_fill_instant_without_a_burst_is_a_lagging_clock(self) -> None:
        """#848: one write from a client whose clock runs a second ahead of
        this one leaves the same fill instant a burst does. Without the batch
        showing the writes, it is not a hot partition."""
        table = MagicMock()
        refill = {"wcu_refill_amount_milli": 1_000_000, "wcu_refill_period_ms": 1000}
        for writes in (0, 1, WCU_PROACTIVE_MIN_WRITES_PER_SECOND - 1):
            state = self._with_wcu_burst(self._make_state(), writes)
            now = state.rf_ms
            with patch("zae_limiter_aggregator.processor.raise_bucket_shards") as raise_:
                assert not try_proactive_shard(
                    table,
                    state,
                    0,
                    1_000_000,
                    now_ms=now,
                    wcu_fill_instant=(now + 999) * 1_000_000,
                    **refill,
                )
            raise_.assert_not_called()
        table.update_item.assert_not_called()

    def test_wcu_stored_as_a_fill_instant_is_read_exactly(self) -> None:
        """`wcu_fill_instant` is the balance read, and a `tk` beside it is
        ignored: 100 of 1000 tokens left at `now` doubles; a second later
        (`wcu` refills 1000/s) the same fill instant is full and does not."""
        table = MagicMock()
        state = self._with_wcu_burst(self._make_state())
        now = state.rf_ms
        refill = {"wcu_refill_amount_milli": 1_000_000, "wcu_refill_period_ms": 1000}
        # Fill instants are scaled by the refill amount: 900 ms of refill owed.
        z = (now + 900) * 1_000_000

        assert try_proactive_shard(
            table, state, 1_000_000, 1_000_000, now_ms=now, wcu_fill_instant=z, **refill
        )
        table.reset_mock()
        assert not try_proactive_shard(
            table, state, 0, 1_000_000, now_ms=now + 1_000, wcu_fill_instant=z, **refill
        )
        table.update_item.assert_not_called()


def _clone_items(table: MagicMock) -> list[dict]:
    """The items Path 2 cloned: each clone is its own transaction (ADR-150)."""
    return [
        item["Put"]["Item"]
        for call in table.meta.client.transact_write_items.call_args_list
        for item in call.kwargs["TransactItems"]
        if "Put" in item
    ]


def _cancelled(*codes: str) -> ClientError:
    """A cancelled clone transaction, with these per-item reasons."""
    return ClientError(
        {
            "Error": {"Code": "TransactionCanceledException", "Message": ""},
            "CancellationReasons": [{"Code": code} for code in codes],
        },
        "TransactWriteItems",
    )


class TestProactiveShardingFeedback:
    """The aggregator's own raise must not drive the next one without bound.

    `SET shard_count` on shard 0 is a MODIFY that still carries the low stored
    wcu balance, so each invocation used to read its own write and double
    again — 2048 and far beyond in production. Since ADR-156 (#821) a bucket
    holding a dripping limit is raised (`raise_bucket_shards`) rather than
    doubled, and the raise keeps shard 0's `wcu`, so its record carries the
    same low balance and must stop at the same cap. Real bucket items on moto,
    the aggregator fed the stream records its own writes produce.
    """

    TABLE = "test-rate-limits"

    def _shard0_after_traffic(self, sync_repository):
        import boto3

        from zae_limiter import Limit, SyncRateLimiter

        limiter = SyncRateLimiter(repository=sync_repository)
        limiter.create_entity("user-1")
        limiter.set_limits("user-1", [Limit.per_minute("rpm", 1_000_000)], resource="api")
        with limiter.acquire("user-1", "api", {"rpm": 1}):
            pass
        table = boto3.resource("dynamodb", region_name="us-east-1").Table(self.TABLE)
        key = {"PK": "", "SK": "#STATE"}
        key["PK"] = next(
            i["PK"] for i in table.scan()["Items"] if i["PK"].endswith("BUCKET#user-1#api#0")
        )
        # 850 fast-path writes since `xi`: each moves `wcu`'s fill instant one
        # token (`1000 milli × rp 1000 ms`) further out.
        table.update_item(
            Key=key,
            UpdateExpression="ADD b_wcu_fi :d, b_wcu_tc :c",
            ExpressionAttributeValues={":d": 850_000 * 1000, ":c": 850_000},
        )
        return table, key

    @staticmethod
    def _record(old: dict, new: dict, created_s: float | None = None) -> dict:
        from boto3.dynamodb.types import TypeSerializer

        ser = TypeSerializer()
        stream: dict = {
            "OldImage": {k: ser.serialize(v) for k, v in old.items()},
            "NewImage": {k: ser.serialize(v) for k, v in new.items()},
        }
        if created_s is not None:
            stream["ApproximateCreationDateTime"] = created_s
        return {"eventName": "MODIFY", "dynamodb": stream}

    def _run(self, table, key, now_s: float, invocations: int, sustained: bool = True) -> list[int]:
        """Feed the aggregator its own writes' records. ``sustained``: each
        batch also carries the 850 writes (#848: a fill-instant `wcu` is hot
        only when the batch shows them); otherwise only the first does."""
        counts = []
        prev = table.get_item(Key=key)["Item"]
        rec = self._record(self._burst_before(prev), prev, now_s)
        clock = MagicMock()
        clock.time.return_value = now_s
        clock.perf_counter.return_value = 0.0
        with patch("zae_limiter_aggregator.processor.time_module", clock):
            for _ in range(invocations):
                process_stream_records([rec], self.TABLE, windows=[])
                cur = table.get_item(Key=key)["Item"]
                counts.append(int(cur.get("shard_count", 1)))
                rec = self._record(self._burst_before(prev) if sustained else prev, cur, now_s)
                prev = cur
        return counts

    @staticmethod
    def _burst_before(image: dict) -> dict:
        """``image`` as it stood 850 writes earlier."""
        return {**image, "b_wcu_tc": image["b_wcu_tc"] - 850_000}

    def test_its_own_raise_does_not_feed_the_next(self, sync_repository) -> None:
        """#848: the raise moves no write counter, so its record is no burst."""
        table, key = self._shard0_after_traffic(sync_repository)
        xi_s = int(table.get_item(Key=key)["Item"]["xi"]) / 1000
        counts = self._run(table, key, now_s=xi_s, invocations=4, sustained=False)

        assert counts == [2, 2, 2, 2]

    def test_self_fed_doubling_stops_at_max_shard_count(self, sync_repository) -> None:
        table, key = self._shard0_after_traffic(sync_repository)
        # Clock frozen at `xi`, the instant `wcu`'s fill instant is expressed
        # at: the projection restores nothing, so only the cap can stop it.
        # Not `rf`, which a create stamps at commit, a moment after: under
        # load that gap alone refilled `wcu` past the threshold (#821).
        shard0 = table.get_item(Key=key)["Item"]
        xi_s, rf_ms = int(shard0["xi"]) / 1000, int(shard0["rf"])
        counts = self._run(table, key, now_s=xi_s, invocations=8)

        assert counts == [2, 4, 8, 16, 32, 32, 32, 32]
        items = [i for i in table.scan()["Items"] if "BUCKET#user-1#api#" in i["PK"]]
        assert len(items) == MAX_SHARD_COUNT
        assert all(int(i["shard_count"]) == MAX_SHARD_COUNT for i in items)
        # Each raise moved `rpm`'s balance into the shards it created, minting
        # none: read at `rf`, the instant every split was made at (never before
        # the item's own expression instant).
        params = fill_instant.ShardParams(1_000_000_000, 1_000_000_000, 60_000, MAX_SHARD_COUNT)
        now_ms = rf_ms
        units = sum(fill_instant.balance_units(int(i["b_rpm_fi"]), now_ms, params) for i in items)
        assert 1_000_000_000 - 1_000 <= units // params.units_per_milli <= 1_000_000_000

    def test_a_stale_low_balance_does_not_double_at_all(self, sync_repository) -> None:
        table, key = self._shard0_after_traffic(sync_repository)
        rf_s = int(table.get_item(Key=key)["Item"]["rf"]) / 1000

        # Two seconds after the last materialising pass, wcu (1000/s) is full.
        counts = self._run(table, key, now_s=rf_s + 2, invocations=3)

        assert counts == [1, 1, 1]


class TestRefillAtTheBatchsLatestShardCount:
    """A batch carrying a doubling resets shard 0 toward its new share.

    `aggregate_bucket_states` kept the first record's `shard_count` for a
    bucket and ignored a later record in the same batch that doubled it, so the
    refill topped shard 0 up to the whole capacity while shard 1 was created
    holding its own share: 765 + 500 = 1265 against a limit of 1000 until the
    next pass trimmed it. Real items on moto, the batch built from them.

    Since ADR-156 (#821) a dripping limit is neither refilled nor cloned, so the
    batch carries a daily quota whose reset is due. Read at the stale count,
    the reset is sized at the whole allowance and refused by its ADR-145 count
    pin, so shard 0 keeps last period's balance.
    """

    TABLE = "test-rate-limits"

    @staticmethod
    def _record(old: dict, new: dict, created_s: float | None = None) -> dict:
        from boto3.dynamodb.types import TypeSerializer

        ser = TypeSerializer()
        stream: dict = {
            "OldImage": {k: ser.serialize(v) for k, v in old.items()},
            "NewImage": {k: ser.serialize(v) for k, v in new.items()},
        }
        if created_s is not None:
            stream["ApproximateCreationDateTime"] = created_s
        return {"eventName": "MODIFY", "dynamodb": stream}

    def test_shards_never_exceed_the_limit_after_a_doubling_batch(self, sync_repository) -> None:
        import boto3

        from zae_limiter import Limit, SyncRateLimiter

        limiter = SyncRateLimiter(repository=sync_repository)
        limiter.create_entity("user-1")
        limiter.set_limits("user-1", [Limit.quota("rpd", 1000, cron="0 0 * * *")], resource="api")
        with limiter.acquire("user-1", "api", {"rpd": 1}):
            pass
        table = boto3.resource("dynamodb", region_name="us-east-1").Table(self.TABLE)
        pk = next(i["PK"] for i in table.scan()["Items"] if i["PK"].endswith("BUCKET#user-1#api#0"))
        key = {"PK": pk, "SK": "#STATE"}
        item0 = table.get_item(Key=key)["Item"]

        # Record 1: 899 more tokens spent on shard 0 (tk 100, 900 consumed).
        table.update_item(
            Key=key,
            UpdateExpression="ADD b_rpd_tk :d, b_rpd_tc :c",
            ExpressionAttributeValues={":d": -899_000, ":c": 899_000},
        )
        item1 = table.get_item(Key=key)["Item"]
        # Record 2: a client doubles shard 0 to 2 (no `rf`, no `tk` change).
        table.update_item(
            Key=key,
            UpdateExpression="SET shard_count = :n",
            ExpressionAttributeValues={":n": 2},
        )
        item2 = table.get_item(Key=key)["Item"]

        # 40 s past the next UTC midnight: the reset is due.
        midnight_ms = (int(item2["rf"]) // 86_400_000 + 1) * 86_400_000
        clock = MagicMock()
        clock.time.return_value = midnight_ms / 1000 + 40
        clock.perf_counter.return_value = 0.0
        with patch("zae_limiter_aggregator.processor.time_module", clock):
            result = process_stream_records(
                [self._record(item0, item1), self._record(item1, item2)],
                self.TABLE,
                windows=[],
            )
        assert result.errors == []

        shard0 = table.get_item(Key=key)["Item"]
        # Reset at the batch's latest count, and granted there (ADR-145 I3).
        assert (shard0["b_rpd_tk"], shard0["b_rpd_gc"]) == (500_000, 2)
        shards = [i for i in table.scan()["Items"] if "BUCKET#user-1#api#" in i["PK"]]
        assert len(shards) == 2  # shard 1 created by the propagation
        total_milli = sum(int(i["b_rpd_tk"]) for i in shards)
        assert total_milli <= 1000 * 1000, total_milli


class TestPropagateShardsCount:
    """Tests for propagate_shard_count function."""

    def _make_shard_change_record(
        self,
        pk: str = "ns1/BUCKET#user-1#gpt-4#0",
        sk: str = "#STATE",
        old_shard_count: int = 2,
        new_shard_count: int = 4,
    ) -> dict:
        """Helper to create a stream record with shard_count change."""
        return {
            "eventName": "MODIFY",
            "dynamodb": {
                "NewImage": {
                    "PK": {"S": pk},
                    "SK": {"S": sk},
                    "shard_count": {"N": str(new_shard_count)},
                },
                "OldImage": {
                    "PK": {"S": pk},
                    "SK": {"S": sk},
                    "shard_count": {"N": str(old_shard_count)},
                },
            },
        }

    def test_propagate_on_change(self) -> None:
        """When shard_count changes, propagate to other shards.

        Existing shards (1) get UpdateItem, new shards (2, 3) get PutItem.
        """
        mock_table = MagicMock()
        record = self._make_shard_change_record(
            old_shard_count=2,
            new_shard_count=4,
        )

        propagated = propagate_shard_count(mock_table, record)

        assert propagated == 3  # 1 updated + 2 created (not shard 0)
        # Existing shard 1 updated via UpdateItem
        update_pks = {c[1]["Key"]["PK"] for c in mock_table.update_item.call_args_list}
        assert "ns1/BUCKET#user-1#gpt-4#1" in update_pks
        assert "ns1/BUCKET#user-1#gpt-4#0" not in update_pks
        # New shards 2, 3 created via PutItem
        put_pks = {item["PK"] for item in _clone_items(mock_table)}
        assert "ns1/BUCKET#user-1#gpt-4#2" in put_pks
        assert "ns1/BUCKET#user-1#gpt-4#3" in put_pks

    def test_a_collapse_lowering_shard_zero_s_count_propagates_nothing(self) -> None:
        """A collapse (ADR-157) lowers shard 0's count: the stream record must not
        stamp the lower count onto siblings the drain is about to delete, nor
        clone shards the collapse removed."""
        mock_table = MagicMock()
        record = self._make_shard_change_record(old_shard_count=64, new_shard_count=1)

        assert propagate_shard_count(mock_table, record) == 0
        mock_table.update_item.assert_not_called()
        mock_table.put_item.assert_not_called()
        mock_table.meta.client.transact_write_items.assert_not_called()
        mock_table.get_item.assert_not_called()

    def test_a_removed_shard_zero_propagates_nothing(self) -> None:
        """A REMOVE record (TTL sweep, a delete) carries no new image."""
        mock_table = MagicMock()
        record = self._make_shard_change_record()
        record["eventName"] = "REMOVE"
        del record["dynamodb"]["NewImage"]

        assert propagate_shard_count(mock_table, record) == 0
        mock_table.update_item.assert_not_called()
        mock_table.meta.client.transact_write_items.assert_not_called()

    def test_a_count_above_max_shard_count_is_not_propagated(self) -> None:
        """A runaway count is never propagated: Path 1 and Path 2 write once per
        shard, so 2048 -> 4096 is ~4000 writes in one invocation, and past a few
        thousand the invocation times out and stalls the event source."""
        mock_table = MagicMock()
        record = self._make_shard_change_record(
            old_shard_count=MAX_SHARD_COUNT,
            new_shard_count=MAX_SHARD_COUNT * 2,
        )

        assert propagate_shard_count(mock_table, record) == 0
        mock_table.update_item.assert_not_called()
        mock_table.meta.client.transact_write_items.assert_not_called()
        mock_table.get_item.assert_not_called()

    def test_a_doubling_onto_max_shard_count_is_propagated(self) -> None:
        """The cap itself is a legal count."""
        mock_table = MagicMock()
        record = self._make_shard_change_record(
            old_shard_count=MAX_SHARD_COUNT // 2,
            new_shard_count=MAX_SHARD_COUNT,
        )

        assert propagate_shard_count(mock_table, record) == MAX_SHARD_COUNT - 1

    def test_no_change_no_propagation(self) -> None:
        """No propagation when shard_count unchanged."""
        mock_table = MagicMock()
        record = self._make_shard_change_record(
            old_shard_count=2,
            new_shard_count=2,
        )

        propagated = propagate_shard_count(mock_table, record)

        assert propagated == 0
        mock_table.update_item.assert_not_called()

    def test_conditional_prevents_downgrade(self) -> None:
        """Conditional write prevents overwriting a higher shard_count."""
        conditional_error = ClientError(
            {"Error": {"Code": "ConditionalCheckFailedException", "Message": ""}},
            "UpdateItem",
        )
        mock_table = MagicMock()
        mock_table.update_item.side_effect = conditional_error
        mock_table.meta.client.transact_write_items.side_effect = _cancelled(
            "ConditionalCheckFailed", "None"
        )
        record = self._make_shard_change_record(
            old_shard_count=2,
            new_shard_count=4,
        )

        propagated = propagate_shard_count(mock_table, record)

        assert propagated == 0  # All skipped

    def test_skips_non_shard_0(self) -> None:
        """Only propagates from shard 0."""
        mock_table = MagicMock()
        record = self._make_shard_change_record(
            pk="ns1/BUCKET#user-1#gpt-4#1",
            old_shard_count=2,
            new_shard_count=4,
        )

        propagated = propagate_shard_count(mock_table, record)

        assert propagated == 0
        mock_table.update_item.assert_not_called()

    def test_skips_non_bucket_pk(self) -> None:
        """Non-bucket PK returns 0."""
        mock_table = MagicMock()
        record = self._make_shard_change_record(
            pk="ns1/ENTITY#user-1",
        )

        propagated = propagate_shard_count(mock_table, record)

        assert propagated == 0
        mock_table.update_item.assert_not_called()

    @staticmethod
    def _rpd(tc: int = 0) -> dict:
        """A daily quota on shard 0's image, in wire format.

        The clone tests below carry a quota: since ADR-156 (#821) a bucket
        holding a dripping limit is raised, never propagated or cloned.
        """
        return {
            "rsched": {"S": DAILY_RESET_COMPACT},
            "sched_tz": {"S": "America/New_York"},
            "b_rpd_tk": {"N": "50000000"},
            "b_rpd_cp": {"N": "100000000"},
            "b_rpd_ra": {"N": "0"},
            "b_rpd_rp": {"N": "1000"},
            "b_rpd_tc": {"N": str(tc)},
        }

    @staticmethod
    def _no_parents() -> MagicMock:
        """A table storing no old shard: every quota slot is granted fresh."""
        table = MagicMock()
        table.get_item.return_value = {}
        return table

    def test_creates_full_items_for_new_shards(self) -> None:
        """New shards get full items cloned from shard 0's NewImage."""
        record = {
            "eventName": "MODIFY",
            "dynamodb": {
                "NewImage": {
                    "PK": {"S": "ns1/BUCKET#user-1#gpt-4#0"},
                    "SK": {"S": "#STATE"},
                    "shard_count": {"N": "4"},
                    "entity_id": {"S": "user-1"},
                    "GSI2PK": {"S": "ns1/RESOURCE#gpt-4"},
                    "GSI2SK": {"S": "BUCKET#user-1#0"},
                    "GSI3PK": {"S": "ns1/ENTITY#user-1"},
                    "GSI3SK": {"S": "BUCKET#gpt-4#0"},
                    "GSI4PK": {"S": "ns1"},
                    "GSI4SK": {"S": "BUCKET#user-1#gpt-4#0"},
                    **self._rpd(),
                    "b_wcu_tk": {"N": "1000000"},
                    "b_wcu_cp": {"N": "1000000"},
                    "b_wcu_ra": {"N": "1000000"},
                    "b_wcu_rp": {"N": "1000"},
                    "b_wcu_tc": {"N": "500"},
                    "cascade": {"BOOL": False},
                    "rf": {"N": "1000"},
                },
                "OldImage": {
                    "PK": {"S": "ns1/BUCKET#user-1#gpt-4#0"},
                    "SK": {"S": "#STATE"},
                    "shard_count": {"N": "2"},
                },
            },
        }
        mock_table = self._no_parents()
        propagated = propagate_shard_count(mock_table, record)

        # Shard 1 is EXISTING (update only), shards 2 and 3 are NEW (put)
        update_calls = mock_table.update_item.call_args_list
        clones = _clone_items(mock_table)

        assert len(update_calls) == 1  # shard 1
        stamp = update_calls[0].kwargs
        assert "#qsc < :qnew" in stamp["ConditionExpression"]
        assert stamp["ExpressionAttributeNames"]["#qsc"] == "shard_count"
        assert stamp["ExpressionAttributeValues"][":qnew"] == 4

        assert len(clones) == 2  # shards 2 and 3
        for item in clones:
            assert "GSI3PK" in item
            assert "GSI2PK" in item
            assert "b_rpd_tk" in item
            assert "b_wcu_tk" in item

        new_pks = {item["PK"] for item in clones}
        assert "ns1/BUCKET#user-1#gpt-4#2" in new_pks
        assert "ns1/BUCKET#user-1#gpt-4#3" in new_pks

        assert propagated == 3  # 1 updated + 2 created

    def test_existing_shards_not_put(self) -> None:
        """Existing shards get UpdateItem, not PutItem."""
        record = {
            "eventName": "MODIFY",
            "dynamodb": {
                "NewImage": {
                    "PK": {"S": "ns1/BUCKET#user-1#gpt-4#0"},
                    "SK": {"S": "#STATE"},
                    "shard_count": {"N": "4"},
                    "entity_id": {"S": "user-1"},
                    **self._rpd(),
                    "cascade": {"BOOL": False},
                    "rf": {"N": "1000"},
                },
                "OldImage": {
                    "PK": {"S": "ns1/BUCKET#user-1#gpt-4#0"},
                    "SK": {"S": "#STATE"},
                    "shard_count": {"N": "2"},
                },
            },
        }
        mock_table = self._no_parents()
        propagate_shard_count(mock_table, record)

        # Shard 1 is existing — UpdateItem, not PutItem
        update_pks = {c.kwargs["Key"]["PK"] for c in mock_table.update_item.call_args_list}
        assert "ns1/BUCKET#user-1#gpt-4#1" in update_pks

        put_pks = {item["PK"] for item in _clone_items(mock_table)}
        assert "ns1/BUCKET#user-1#gpt-4#1" not in put_pks

    def test_new_shard_skips_if_client_created(self) -> None:
        """The Put's attribute_not_exists(PK) skips client-created shards."""
        mock_table = self._no_parents()
        mock_table.meta.client.transact_write_items.side_effect = _cancelled(
            "ConditionalCheckFailed", "None"
        )
        record = {
            "eventName": "MODIFY",
            "dynamodb": {
                "NewImage": {
                    "PK": {"S": "ns1/BUCKET#user-1#gpt-4#0"},
                    "SK": {"S": "#STATE"},
                    "shard_count": {"N": "2"},
                    "entity_id": {"S": "user-1"},
                    **self._rpd(),
                    "cascade": {"BOOL": False},
                    "rf": {"N": "1000"},
                },
                "OldImage": {
                    "PK": {"S": "ns1/BUCKET#user-1#gpt-4#0"},
                    "SK": {"S": "#STATE"},
                    "shard_count": {"N": "1"},
                },
            },
        }

        propagated = propagate_shard_count(mock_table, record)
        assert propagated == 0  # Client already created it
        mock_table.meta.client.transact_write_items.assert_called_once()

    def test_new_shard_tokens_set_to_effective_capacity(self) -> None:
        """A quota clone no sibling's grant covers is granted the per-shard share."""
        record = {
            "eventName": "MODIFY",
            "dynamodb": {
                "NewImage": {
                    "PK": {"S": "ns1/BUCKET#user-1#gpt-4#0"},
                    "SK": {"S": "#STATE"},
                    "shard_count": {"N": "2"},
                    "entity_id": {"S": "user-1"},
                    **self._rpd(tc=5000),
                    "b_wcu_tk": {"N": "500000"},
                    "b_wcu_cp": {"N": "1000000"},
                    "b_wcu_ra": {"N": "1000000"},
                    "b_wcu_rp": {"N": "1000"},
                    "b_wcu_tc": {"N": "200"},
                    "cascade": {"BOOL": False},
                    "rf": {"N": "1000"},
                },
                "OldImage": {
                    "PK": {"S": "ns1/BUCKET#user-1#gpt-4#0"},
                    "SK": {"S": "#STATE"},
                    "shard_count": {"N": "1"},
                },
            },
        }
        mock_table = self._no_parents()
        propagate_shard_count(mock_table, record)

        clones = _clone_items(mock_table)
        assert len(clones) == 1  # shard 1 is new
        item = clones[0]

        # rpd tokens = effective capacity = 100000000 // 2 = 50000000, granted at 2
        assert item["b_rpd_tk"] == 50000000
        assert item["b_rpd_gc"] == 2
        # rpd tc reset to 0
        assert item["b_rpd_tc"] == 0
        # wcu tokens = full capacity (not divided) = 1000000
        assert item["b_wcu_tk"] == 1000000
        # wcu tc reset to 0
        assert item["b_wcu_tc"] == 0

    def test_a_bucket_holding_a_dripping_limit_is_left_to_the_raise(self) -> None:
        """ADR-156 (#821): neither Path 1 nor Path 2 touches such a bucket.

        A dripping balance must move into the shards a raise creates, and the
        raise writes every shard, existing and new, in one transaction: a
        count raised here, or a clone at a full share, would mint tokens.
        """
        record = self._make_shard_change_record(old_shard_count=2, new_shard_count=4)
        record["dynamodb"]["NewImage"].update(
            {
                "b_rpm_fi": {"N": "1000000000000000"},
                "b_rpm_cp": {"N": "1000000"},
                "b_rpm_ra": {"N": "1000000"},
                "b_rpm_rp": {"N": "60000"},
                "xi": {"N": "1000"},
            }
        )
        mock_table = MagicMock()

        assert propagate_shard_count(mock_table, record) == 0
        mock_table.update_item.assert_not_called()
        mock_table.get_item.assert_not_called()
        mock_table.meta.client.transact_write_items.assert_not_called()


# ---------------------------------------------------------------------------
# Scheduled limits (#222 §3.3, §5) — the aggregator evaluates the bucket item's
# own schedule, never config, and re-stamps `vu` on the same rf-locked write.
# ---------------------------------------------------------------------------

NY = ZoneInfo("America/New_York")
TUE_1400 = int(datetime(2026, 9, 15, 14, 0, tzinfo=NY).timestamp() * 1000)
# Business hours at half rate. The window closes at 18:00 local.
BUSINESS = (ScheduleEntry(cron="* 9-17 * * MON-FRI", tz="America/New_York", scale=0.5),)
BUSINESS_COMPACT = "1h9-17w1-5s500"
# The 14:00 hour at a quarter rate. Its window closes at 15:00 local — three
# hours *before* BUSINESS does, which is what makes it useful as an override.
HOUR_14 = (ScheduleEntry(cron="* 14 * * *", tz="America/New_York", scale=0.25),)
HOUR_14_COMPACT = "1h14s250"
# What comes back off the wire. `decode` normalises weekday names to numbers
# (Task 5), so `MON-FRI` round-trips as `1-5` — the same schedule, spelled
# canonically. Comparing against the literal above would be asserting that
# normalisation does not happen.
BUSINESS_DECODED = decode(BUSINESS_COMPACT, "America/New_York")
HOUR_14_DECODED = decode(HOUR_14_COMPACT, "America/New_York")


# A daily reset at 14:00 New York time, so its edge falls inside the minute
# `_sched_state` leaves stale. Since ADR-156 (#821) a quota's reset or roll is
# the only thing the refill writes — a dripping limit is never refilled — so
# the schedule and `vu` tests below reach the write through one.
DAILY_1400_RESET = (ScheduleEntry.reset(cron="0 14 * * *", tz="America/New_York"),)
DAILY_1400_RESET_COMPACT = "1m0h14"


def _sched_state(**kwargs) -> BucketRefillState:
    """A one-limit bucket, one minute stale: an empty daily quota due its 14:00 reset."""
    base = dict(
        namespace_id="ns123",
        entity_id="user-1",
        resource="gpt-4",
        rf_ms=TUE_1400 - 60_000,
        reset_sched=DAILY_1400_RESET,
        limits={
            "rpd": LimitRefillInfo(
                tc_delta=600_000,
                tk_milli=0,
                cp_milli=1_000_000,
                ra_milli=0,
                rp_ms=1_000,
            )
        },
    )
    limit_sched = kwargs.pop("limit_sched", None)
    limit_reset_sched = kwargs.pop("limit_reset_sched", None)
    base.update(kwargs)
    state = BucketRefillState(**base)
    # `_parse_bucket_record` resolves every limit against the item-level
    # default, so a real state never carries one only at the item level. Since
    # #541 `try_refill_bucket` reads `info.sched` alone — an empty tuple there
    # means the limit is *explicitly* unscheduled — so the helper has to seed
    # the per-limit copies the way the parser would.
    for name, info in state.limits.items():
        info.sched = (limit_sched or {}).get(name, state.sched)
        info.reset_sched = (limit_reset_sched or {}).get(name, state.reset_sched)
    return state


def _sched_record(
    *,
    limits: dict[str, dict[str, int]],
    rf_ms: int = TUE_1400 - 60_000,
    sched: str | None = None,
    sched_tz: str = "America/New_York",
    limit_sched: dict[str, str] | None = None,
    rsched: str | None = None,
    limit_rsched: dict[str, str] | None = None,
    vu_ms: int | None = None,
    shard_count: int = 1,
    entity_id: str = "user-1",
    resource: str = "gpt-4",
    namespace_id: str = "ns123",
) -> dict:
    """A MODIFY stream record for a composite bucket item."""
    pk = f"{namespace_id}/BUCKET#{entity_id}#{resource}#0"
    new_image: dict = {
        "PK": {"S": pk},
        "SK": {"S": "#STATE"},
        "entity_id": {"S": entity_id},
        "resource": {"S": resource},
        "rf": {"N": str(rf_ms)},
        "shard_count": {"N": str(shard_count)},
    }
    old_image: dict = {"PK": {"S": pk}, "SK": {"S": "#STATE"}}
    for name, fields in limits.items():
        for field, value in fields.items():
            if field == "old_tc":
                continue
            new_image[f"b_{name}_{field}"] = {"N": str(value)}
        old_image[f"b_{name}_tc"] = {"N": str(fields.get("old_tc", 0))}
    if sched is not None:
        new_image["sched"] = {"S": sched}
        new_image["sched_tz"] = {"S": sched_tz}
    for name, compact in (limit_sched or {}).items():
        new_image[f"b_{name}_sched"] = {"S": compact}
    if rsched is not None:
        new_image["rsched"] = {"S": rsched}
        new_image["sched_tz"] = {"S": sched_tz}
    for name, compact in (limit_rsched or {}).items():
        new_image[f"b_{name}_rsched"] = {"S": compact}
    if vu_ms is not None:
        new_image["vu"] = {"N": str(vu_ms)}
    return {"eventName": "MODIFY", "dynamodb": {"NewImage": new_image, "OldImage": old_image}}


class TestAggregatorRespectsSchedules:
    """A reset targets the scheduled ceiling: scale first, then divide.

    Since ADR-156 (#821) the aggregator refills no dripping limit, so a
    schedule reaches its write through a quota's reset target only.
    """

    def test_resets_to_the_scheduled_ceiling_not_the_base(self) -> None:
        """During a 0.5x window the reset restores 500_000, not the base 1_000_000."""
        table = MagicMock()
        assert try_refill_bucket(table, _sched_state(sched=BUSINESS), now_ms=TUE_1400) is True
        deltas = _refill_deltas(table.update_item.call_args.kwargs)
        assert deltas["rpd"] == 500_000

    def test_unscheduled_same_bucket_resets_to_the_base(self) -> None:
        """Discriminates the test above."""
        table = MagicMock()
        assert try_refill_bucket(table, _sched_state(), now_ms=TUE_1400) is True
        assert _refill_deltas(table.update_item.call_args.kwargs)["rpd"] == 1_000_000

    def test_outside_the_window_the_base_applies(self) -> None:
        """The schedule is a window, not a permanent scale: an instant no entry
        matches falls back to the base, exactly like the control."""
        table = MagicMock()
        sunday = int(datetime(2026, 9, 13, 14, 0, tzinfo=NY).timestamp() * 1000)
        state = _sched_state(sched=BUSINESS, rf_ms=sunday - 60_000)
        assert try_refill_bucket(table, state, now_ms=sunday) is True
        assert _refill_deltas(table.update_item.call_args.kwargs)["rpd"] == 1_000_000

    def test_scheduled_ceiling_is_per_shard(self) -> None:
        """Scale first, then divide by shard_count."""
        table = MagicMock()
        state = _sched_state(sched=BUSINESS, shard_count=2)
        assert try_refill_bucket(table, state, now_ms=TUE_1400) is True
        deltas = _refill_deltas(table.update_item.call_args.kwargs)
        assert deltas["rpd"] == 250_000  # (1_000_000 * 0.5) // 2

    def test_a_scale_down_trims_a_surplus(self) -> None:
        """A reset inside a 0.5x window over a full bucket must clamp, not sit
        on twice the scheduled ceiling (§3.3). A quota's reset: since ADR-156
        the aggregator trims no dripping limit."""
        table = MagicMock()
        state = _sched_state(sched=BUSINESS)
        state.limits["rpd"].tk_milli = 1_000_000
        assert try_refill_bucket(table, state, now_ms=TUE_1400) is True
        deltas = _refill_deltas(table.update_item.call_args.kwargs)
        assert deltas["rpd"] == -500_000

    def test_absolute_entries_override_capacity(self) -> None:
        """A `capacity` entry replaces the base outright."""
        table = MagicMock()
        sched = (ScheduleEntry(cron="* 9-17 * * MON-FRI", tz="America/New_York", capacity=200),)
        assert try_refill_bucket(table, _sched_state(sched=sched), now_ms=TUE_1400) is True
        deltas = _refill_deltas(table.update_item.call_args.kwargs)
        assert deltas["rpd"] == 200_000


class TestPerLimitScheduleOverride:
    """`b_{name}_sched` overrides the item-level default for that limit only."""

    # Two daily quotas due their 14:00 reset: since ADR-156 (#821) only a
    # quota's reset writes, so each limit's schedule shows in its reset target.
    LIMITS = {
        "rpd": {"tk": 0, "cp": 1_000_000, "ra": 0, "rp": 1_000, "tc": 600_000},
        "tpd": {"tk": 0, "cp": 1_000_000, "ra": 0, "rp": 1_000, "tc": 600_000},
    }

    def _state(self) -> BucketRefillState:
        record = _sched_record(
            limits=self.LIMITS,
            sched=BUSINESS_COMPACT,
            limit_sched={"rpd": HOUR_14_COMPACT},
            rsched=DAILY_1400_RESET_COMPACT,
        )
        states = aggregate_bucket_states([record])
        return next(iter(states.values()))

    def test_overridden_limit_uses_its_own_schedule(self) -> None:
        """rpd is on the 0.25x override, tpd on the 0.5x item default.

        Resetting rpd at the item default would grant it twice the tokens its
        own schedule allows — over-grant is the unsafe direction.
        """
        table = MagicMock()
        assert try_refill_bucket(table, self._state(), now_ms=TUE_1400) is True
        deltas = _refill_deltas(table.update_item.call_args.kwargs)
        assert deltas["rpd"] == 250_000
        assert deltas["tpd"] == 500_000

    def test_vu_is_the_earliest_boundary_on_the_item(self) -> None:
        """`vu` is one item-level attribute, so the earliest change anywhere on
        the item has to force the pass. The override's window closes at 15:00,
        three hours before the item default's 18:00."""
        table = MagicMock()
        state = self._state()
        state.vu_ms = TUE_1400 - 1
        assert try_refill_bucket(table, state, now_ms=TUE_1400) is True
        values = table.update_item.call_args.kwargs["ExpressionAttributeValues"]
        expected = int(datetime(2026, 9, 15, 15, 0, tzinfo=NY).timestamp() * 1000)
        assert values[":new_vu"] == expected


class TestAggregatorRestampsVu:
    """An expired `vu` is replaced in the same rf-locked write."""

    def test_expired_vu_is_replaced_with_the_next_boundary(self) -> None:
        table = MagicMock()
        state = _sched_state(sched=BUSINESS, vu_ms=TUE_1400 - 1)
        assert try_refill_bucket(table, state, now_ms=TUE_1400) is True
        expr = table.update_item.call_args.kwargs["UpdateExpression"]
        values = table.update_item.call_args.kwargs["ExpressionAttributeValues"]
        names = table.update_item.call_args.kwargs["ExpressionAttributeNames"]
        assert "#vu = :new_vu" in expr
        assert names["#vu"] == "vu"
        assert values[":new_vu"] == int(datetime(2026, 9, 15, 18, 0, tzinfo=NY).timestamp() * 1000)

    def test_future_vu_is_left_alone(self) -> None:
        table = MagicMock()
        state = _sched_state(sched=BUSINESS, vu_ms=TUE_1400 + 3_600_000)
        try_refill_bucket(table, state, now_ms=TUE_1400)
        assert ":new_vu" not in table.update_item.call_args.kwargs["ExpressionAttributeValues"]

    def test_restamp_is_conditioned_on_the_schedule_it_read(self) -> None:
        """The stream image can predate a fan-out that rewrote `sched` and set
        `vu = 0` *without touching rf*, so the rf lock alone does not catch it.
        Without this guard a stale image pushes `vu` back into the future and
        cancels the materialising pass `vu = 0` exists to force."""
        table = MagicMock()
        state = _sched_state(sched=BUSINESS, sched_compact=BUSINESS_COMPACT, vu_ms=TUE_1400 - 1)
        assert try_refill_bucket(table, state, now_ms=TUE_1400) is True
        kwargs = table.update_item.call_args.kwargs
        assert kwargs["ConditionExpression"] == (
            "rf = :expected_rf AND (attribute_not_exists(#rx) OR #rx <= :rxt)"
            " AND #vu = :expected_vu AND #rt0 <= :rk0"
            " AND (attribute_not_exists(#gqsc) OR #gqsc <= :gqpin)"
            " AND #sched = :expected_sched"
        )
        assert kwargs["ExpressionAttributeValues"][":expected_sched"] == BUSINESS_COMPACT
        assert kwargs["ExpressionAttributeNames"]["#sched"] == "sched"

    def test_a_write_without_a_restamp_carries_no_sched_guard(self) -> None:
        """Discriminates the test above: the `#sched` guard rides with the `vu`
        re-stamp only, so it cannot cost skipped writes on every other write.

        The `#vu` pin does ride on every write — that is #508, and it is the
        one thing that makes a pre-fan-out image detectable at all, since the
        fan-out moves `cp`/`ra`/`rp`/`sched` and `vu` but never `rf`."""
        table = MagicMock()
        state = _sched_state(sched=BUSINESS)
        assert try_refill_bucket(table, state, now_ms=TUE_1400) is True
        kwargs = table.update_item.call_args.kwargs
        # Plus the raise marker (ADR-156) and the reset's own pins: on the
        # balance it read (#730 R5) and on the count it granted at (ADR-145 I4).
        assert kwargs["ConditionExpression"] == (
            "rf = :expected_rf AND (attribute_not_exists(#rx) OR #rx <= :rxt)"
            " AND attribute_not_exists(#vu) AND #rt0 <= :rk0"
            " AND (attribute_not_exists(#gqsc) OR #gqsc <= :gqpin)"
        )
        assert "#sched" not in kwargs["ExpressionAttributeNames"]

    def test_the_vu_pin_matches_the_stamp_the_image_carried(self) -> None:
        """A `vu` present on the image is pinned by value, not by existence:
        the fan-out writes `vu = 0` over a *scheduled* bucket's live boundary
        too, and that must be just as detectable."""
        table = MagicMock()
        state = _sched_state(sched=BUSINESS, vu_ms=TUE_1400 + 3_600_000)
        assert try_refill_bucket(table, state, now_ms=TUE_1400) is True
        kwargs = table.update_item.call_args.kwargs
        assert "#vu = :expected_vu" in kwargs["ConditionExpression"]
        assert kwargs["ExpressionAttributeValues"][":expected_vu"] == TUE_1400 + 3_600_000

    @staticmethod
    def _with_fill_instant(xi_ms: int) -> BucketRefillState:
        """The quota above, due its reset, beside a 0.5x-scheduled dripping
        limit stored as a fill instant last expressed at ``xi_ms``."""
        state = _sched_state(sched=BUSINESS, vu_ms=TUE_1400 - 1, xi_ms=xi_ms)
        state.limits["rpm"] = LimitRefillInfo(
            tc_delta=0,
            tk_milli=0,
            cp_milli=1_000_000,
            ra_milli=1_000_000,
            rp_ms=60_000,
            sched=BUSINESS,
            fill_instant=xi_ms * 1_000_000 + 30_000_000_000,
        )
        return state

    def test_a_restamp_past_a_boundary_re_expresses_scheduled_fill_instants(self) -> None:
        """ADR-155 on the aggregator's write (#821): a fill instant is scaled by
        the refill amount its schedule put in force, so re-opening the fast path
        past a boundary crossed since `xi` re-expresses it at `now` in the same
        write, pinned on everything it was computed from."""
        xi = int(datetime(2026, 9, 15, 8, 59, tzinfo=NY).timestamp() * 1000)  # before 09:00
        table = MagicMock()
        state = self._with_fill_instant(xi)
        assert try_refill_bucket(table, state, now_ms=TUE_1400) is True

        kwargs = table.update_item.call_args.kwargs
        names, values = kwargs["ExpressionAttributeNames"], kwargs["ExpressionAttributeValues"]
        stored = state.limits["rpm"].fill_instant
        assert stored is not None
        expected, _last = fill_instant.re_express_across(
            stored, xi, TUE_1400, 1_000_000, 1_000_000, 60_000, BUSINESS, 1
        )
        assert (names["#xf0"], values[":xf0"]) == ("b_rpm_fi", expected)
        assert (names["#xxi"], values[":xxi"]) == ("xi", TUE_1400)
        assert "#xf0 = :xf0" in kwargs["UpdateExpression"]
        assert "#xxi = :xxi" in kwargs["UpdateExpression"]
        for pin in ("#xf0 = :xb0", "#xc0 = :xc0", "#xa0 = :xa0", "#xr0 = :xr0", "#xxi = :xxir"):
            assert f" AND {pin}" in kwargs["ConditionExpression"]
        assert (values[":xb0"], values[":xxir"]) == (stored, xi)

    def test_no_boundary_since_xi_re_expresses_nothing(self) -> None:
        """Discriminates the test above: `xi` is already inside the window."""
        table = MagicMock()
        state = self._with_fill_instant(TUE_1400 - 30_000)
        assert try_refill_bucket(table, state, now_ms=TUE_1400) is True
        kwargs = table.update_item.call_args.kwargs
        assert "#vu = :new_vu" in kwargs["UpdateExpression"]
        assert "#xf0" not in kwargs["ExpressionAttributeNames"]
        assert "#xxi" not in kwargs["ExpressionAttributeNames"]


class TestScheduleIsCarriedFromTheStreamImage:
    """`sched`, `sched_tz`, `b_{name}_sched` and `vu` survive parsing."""

    LIMITS = {"rpm": {"tk": 0, "cp": 1_000_000, "ra": 1_000_000, "rp": 60_000, "tc": 1}}

    def test_parse_decodes_item_and_limit_schedules(self) -> None:
        parsed = _parse_bucket_record(
            _sched_record(
                limits=self.LIMITS,
                sched=BUSINESS_COMPACT,
                limit_sched={"rpm": HOUR_14_COMPACT},
                vu_ms=TUE_1400 + 5,
            )
        )
        assert parsed is not None
        assert parsed.sched == BUSINESS_DECODED
        assert parsed.sched_compact == BUSINESS_COMPACT
        assert parsed.limits["rpm"].sched == HOUR_14_DECODED
        assert parsed.vu_ms == TUE_1400 + 5
        assert parsed.sched_error is None

    def test_limits_without_an_override_inherit_the_item_schedule(self) -> None:
        parsed = _parse_bucket_record(_sched_record(limits=self.LIMITS, sched=BUSINESS_COMPACT))
        assert parsed is not None
        assert parsed.limits["rpm"].sched == BUSINESS_DECODED

    def test_unscheduled_item_parses_to_empty(self) -> None:
        parsed = _parse_bucket_record(_sched_record(limits=self.LIMITS))
        assert parsed is not None
        assert parsed.sched == ()
        assert parsed.sched_compact is None
        assert parsed.vu_ms is None

    def test_aggregate_carries_the_schedule_through(self) -> None:
        states = aggregate_bucket_states(
            [
                _sched_record(
                    limits=self.LIMITS,
                    sched=BUSINESS_COMPACT,
                    limit_sched={"rpm": HOUR_14_COMPACT},
                    vu_ms=TUE_1400 - 1,
                )
            ]
        )
        state = next(iter(states.values()))
        assert state.sched == BUSINESS_DECODED
        assert state.sched_compact == BUSINESS_COMPACT
        assert state.vu_ms == TUE_1400 - 1
        assert state.limits["rpm"].sched == HOUR_14_DECODED


class TestUndecodableSchedule:
    """§6 — an unreadable schedule must not be silently treated as "no schedule"."""

    # A hot bucket beside an empty daily quota whose 14:00 reset is due, so an
    # aggregator that ignored the unreadable schedule would definitely write.
    # That is what makes the skip below observable rather than
    # indistinguishable from a bucket with nothing to do. The quota is what
    # writes: since ADR-156 (#821) the dripping `rpm` is never refilled.
    LIMITS = {
        "rpm": {"tk": 0, "cp": 1_000_000, "ra": 1_000_000, "rp": 60_000, "tc": 10_000_000},
        "rpd": {"tk": 0, "cp": 1_000_000, "ra": 0, "rp": 1_000, "tc": 0},
    }

    def _record(self, **kwargs) -> dict:
        return _sched_record(
            limits=self.LIMITS, limit_rsched={"rpd": DAILY_1400_RESET_COMPACT}, **kwargs
        )

    def test_parse_reports_rather_than_raises(self) -> None:
        """Raising here would abort the whole stream batch, snapshots included,
        and the record would retry until the stream stalled."""
        parsed = _parse_bucket_record(self._record(sched="this-is-not-a-schedule"))
        assert parsed is not None
        assert parsed.sched_error is not None
        assert parsed.limits["rpm"].tc_delta == 10_000_000  # usage data still usable

    def test_usage_deltas_are_still_extracted(self) -> None:
        deltas = extract_deltas(self._record(sched="1h99-nope"))
        assert [d.tokens_delta for d in deltas] == [10_000_000]

    def test_refill_is_skipped_entirely(self) -> None:
        """Refilling at the *base* rate would silently undo a scale-down."""
        table = MagicMock()
        states = aggregate_bucket_states([self._record(sched="this-is-not-a-schedule")])
        state = next(iter(states.values()))
        assert try_refill_bucket(table, state, now_ms=TUE_1400) is False
        table.update_item.assert_not_called()

    def test_an_undecodable_per_limit_override_also_skips(self) -> None:
        """The override is decoded separately from the item default, so it has
        its own way of being unreadable — and the same consequence."""
        table = MagicMock()
        states = aggregate_bucket_states(
            [self._record(sched=BUSINESS_COMPACT, limit_sched={"rpm": "not-a-schedule"})]
        )
        state = next(iter(states.values()))
        assert state.sched_error is not None
        assert "rpm schedule" in state.sched_error
        assert try_refill_bucket(table, state, now_ms=TUE_1400) is False
        table.update_item.assert_not_called()

    def test_a_readable_schedule_on_the_same_shape_does_refill(self) -> None:
        """Discriminates the test above."""
        table = MagicMock()
        states = aggregate_bucket_states([self._record(sched=BUSINESS_COMPACT)])
        assert try_refill_bucket(table, next(iter(states.values())), now_ms=TUE_1400) is True


class TestShardCloneRespectsSchedule:
    """Path 2 grants a new shard its share now, so it must be the scheduled one.

    A quota granted fresh (no stored sibling covers the slot): since ADR-156
    (#821) a bucket holding a dripping limit is raised, never cloned.
    """

    def _record(self, *, sched: str | None, limit_sched: dict | None = None) -> dict:
        record = _sched_record(
            limits={
                "rpd": {"tk": 500_000, "cp": 1_000_000, "ra": 0, "rp": 1_000, "tc": 0},
                "wcu": {"tk": 900_000, "cp": 1_000_000, "ra": 1_000_000, "rp": 1_000, "tc": 0},
            },
            sched=sched,
            limit_sched=limit_sched,
            limit_rsched={"rpd": DAILY_RESET_COMPACT},
            shard_count=2,
        )
        record["dynamodb"]["OldImage"]["shard_count"] = {"N": "1"}
        return record

    @staticmethod
    def _table() -> MagicMock:
        table = MagicMock()
        table.get_item.return_value = {}  # no stored parent: the slot is granted fresh
        return table

    def test_new_shard_starts_at_the_scheduled_share(self) -> None:
        """Granting the base share during a 0.5x window would hand the new
        shard twice what the schedule allows — and the clone carries shard 0's
        `vu`, which is in the future, so the fast path would spend it."""
        table = self._table()
        assert propagate_shard_count(table, self._record(sched=BUSINESS_COMPACT), TUE_1400) == 1
        item = _clone_items(table)[-1]
        assert item["b_rpd_tk"] == 250_000  # (1_000_000 * 0.5) // 2
        assert item["b_wcu_tk"] == 1_000_000  # per-partition, never divided or scaled

    def test_unscheduled_clone_starts_at_the_base_share(self) -> None:
        """Discriminates the test above."""
        table = self._table()
        assert propagate_shard_count(table, self._record(sched=None), TUE_1400) == 1
        assert _clone_items(table)[-1]["b_rpd_tk"] == 500_000

    def test_per_limit_override_is_honoured(self) -> None:
        table = self._table()
        record = self._record(sched=BUSINESS_COMPACT, limit_sched={"rpd": HOUR_14_COMPACT})
        assert propagate_shard_count(table, record, TUE_1400) == 1
        assert _clone_items(table)[-1]["b_rpd_tk"] == 125_000

    def test_undecodable_schedule_creates_no_shard(self) -> None:
        """A shard created at the wrong ceiling is worse than no shard: the
        client creates it on its slow path, where §6 applies."""
        table = self._table()
        assert propagate_shard_count(table, self._record(sched="not-a-schedule"), TUE_1400) == 0
        table.meta.client.transact_write_items.assert_not_called()


# ---------------------------------------------------------------------------
# Calendar resets (#222 §3.6) — the aggregator is the second materialising
# writer and must agree with the client about when an edge has been crossed.
# ---------------------------------------------------------------------------

DAILY_RESET = (ScheduleEntry.reset(cron="0 0 * * *", tz="America/New_York"),)
DAILY_RESET_COMPACT = "1m0h0"
# A reset with no edge between TUE_2300 and WED_0030: a quota between its edges.
SUNDAY_RESET = (ScheduleEntry.reset(cron="0 0 * * SUN", tz="America/New_York"),)

WED_0030 = int(datetime(2026, 9, 16, 0, 30, tzinfo=NY).timestamp() * 1000)
TUE_2300 = int(datetime(2026, 9, 15, 23, 0, tzinfo=NY).timestamp() * 1000)


def _quota_state(**kwargs) -> BucketRefillState:
    """A 10,000/day quota bucket, 2,000 tokens left, last refilled at 23:00.

    ``ra_milli=0`` is the quota shape ADR-137 mandates: a limit drips or
    resets, never both, so the stored rate is zero and ``rp_ms`` is the inert
    ``_QUOTA_REFILL_PERIOD_SECONDS``. That is what makes the reset the *only*
    thing that can write to this bucket — an unreset one yields no refill delta
    at all, whatever the consumption threshold does.
    """
    base = dict(
        namespace_id="ns123",
        entity_id="user-1",
        resource="gpt-4",
        rf_ms=TUE_2300,
        limits={
            "rpd": LimitRefillInfo(
                tc_delta=0,
                tk_milli=2_000_000,
                cp_milli=10_000_000,
                ra_milli=0,
                rp_ms=1_000,
            )
        },
    )
    limit_reset = kwargs.pop("limit_reset", None)
    limit_sched = kwargs.pop("limit_sched", None)
    base.update(kwargs)
    state = BucketRefillState(**base)
    # Seeded per limit for the same reason `_sched_state` is: since #541
    # `try_refill_bucket` reads `info.reset_sched` alone, because an empty
    # tuple there means "explicitly no reset" rather than "not populated".
    for name, info in state.limits.items():
        info.sched = (limit_sched or {}).get(name, state.sched)
        info.reset_sched = (limit_reset or {}).get(name, state.reset_sched)
    return state


class TestAggregatorAppliesResets:
    """The aggregator expresses a reset as the same delta the client writes."""

    def test_expresses_the_reset_as_an_add_to_the_effective_capacity(self) -> None:
        table = MagicMock()
        state = _quota_state(reset_sched=DAILY_RESET)
        assert try_refill_bucket(table, state, now_ms=WED_0030) is True
        deltas = _refill_deltas(table.update_item.call_args.kwargs)
        assert deltas["rpd"] == 10_000_000 - 2_000_000

    def test_the_same_bucket_without_a_reset_writes_nothing(self) -> None:
        """Discriminates the test above. A quota's stored rate is 0 (ADR-137),
        so `refill_bucket` yields no delta and there is nothing to write —
        the reset is the whole of this bucket's recovery."""
        table = MagicMock()
        assert try_refill_bucket(table, _quota_state(), now_ms=WED_0030) is False
        table.update_item.assert_not_called()

    def test_the_reset_bypasses_the_consumption_threshold(self) -> None:
        """Explicitly pinned, because the drip threshold was a `continue` on
        the positive branch (gone with the drip refill, ADR-156) and a reset is
        usually positive. A hot bucket has the largest tc_delta and is exactly
        where the aggregator, not the client, is the refiller — gating the
        reset behind the threshold would turn it off on the buckets it matters
        most for, the same defect §3.3 records for the negative clamp."""
        table = MagicMock()
        state = _quota_state(reset_sched=DAILY_RESET)
        state.limits["rpd"].tc_delta = 9_000_000  # far above anything refill yields
        assert try_refill_bucket(table, state, now_ms=WED_0030) is True

    def test_no_edge_since_rf_writes_nothing(self) -> None:
        """`rf` is already past midnight, so the edge is not new — the same
        `> rf` comparison, against the same stored `rf`, that the client makes."""
        table = MagicMock()
        state = _quota_state(reset_sched=DAILY_RESET, rf_ms=WED_0030 - 60_000)
        assert try_refill_bucket(table, state, now_ms=WED_0030) is False

    def test_an_edge_exactly_at_rf_does_not_re_fire(self) -> None:
        """`>` not `>=`, matching `RateLimiter._apply_reset_edge`. A client
        that applied the reset stamps `rf` *at* the edge when its clock reading
        was the edge itself; re-firing here would refund what it then spent."""
        table = MagicMock()
        midnight = int(datetime(2026, 9, 16, 0, 0, tzinfo=NY).timestamp() * 1000)
        state = _quota_state(reset_sched=DAILY_RESET, rf_ms=midnight)
        assert try_refill_bucket(table, state, now_ms=WED_0030) is False

    def test_the_reset_is_per_shard(self) -> None:
        table = MagicMock()
        state = _quota_state(reset_sched=DAILY_RESET, shard_count=4)
        assert try_refill_bucket(table, state, now_ms=WED_0030) is True
        deltas = _refill_deltas(table.update_item.call_args.kwargs)
        assert deltas["rpd"] == (10_000_000 // 4) - 2_000_000

    def test_the_reset_respects_a_concurrent_param_schedule(self) -> None:
        """Compute effective params first, then set the balance to the result."""
        table = MagicMock()
        night = (ScheduleEntry(cron="* 0-6 * * *", tz="America/New_York", scale=0.5),)
        state = _quota_state(reset_sched=DAILY_RESET, sched=night)
        assert try_refill_bucket(table, state, now_ms=WED_0030) is True
        deltas = _refill_deltas(table.update_item.call_args.kwargs)
        assert deltas["rpd"] == 5_000_000 - 2_000_000

    def test_the_reset_never_writes_tc(self) -> None:
        """`try_refill_bucket` writes only `tk` deltas and `rf`/`vu`. Pinned
        because a reset is the one refill big enough to tempt an implementer
        into 'fixing up' the counter."""
        table = MagicMock()
        state = _quota_state(reset_sched=DAILY_RESET)
        assert try_refill_bucket(table, state, now_ms=WED_0030) is True
        expr = table.update_item.call_args.kwargs["UpdateExpression"]
        assert "_tc" not in expr

    def test_a_balance_already_at_the_effective_capacity_writes_nothing(self) -> None:
        """A zero delta is not a write. The edge is real and new, but the
        balance is already where the reset would put it."""
        table = MagicMock()
        state = _quota_state(reset_sched=DAILY_RESET)
        state.limits["rpd"].tk_milli = 10_000_000
        assert try_refill_bucket(table, state, now_ms=WED_0030) is False

    def test_a_reset_trims_a_balance_above_the_effective_capacity(self) -> None:
        """A reset *sets* the balance, so a surplus left by a shrink is removed
        by the same expression that tops a deficit up — the negative-ADD shape
        the dripping clamp used before ADR-156."""
        table = MagicMock()
        state = _quota_state(reset_sched=DAILY_RESET, shard_count=4)
        state.limits["rpd"].tk_milli = 10_000_000
        assert try_refill_bucket(table, state, now_ms=WED_0030) is True
        deltas = _refill_deltas(table.update_item.call_args.kwargs)
        assert deltas["rpd"] == (10_000_000 // 4) - 10_000_000

    def test_wcu_is_exempt_from_the_item_level_reset(self) -> None:
        """`rsched` is item-level and applies to every limit by default, but
        `wcu` is the per-partition write ceiling, not a user limit — the same
        exemption `effective_params` already has.

        Discriminating: `wcu` carries the item's reset here, so only its
        exemption keeps it from being reset; it drips, and since ADR-156 a
        dripping limit is never refilled either.
        """
        table = MagicMock()
        state = _quota_state(
            reset_sched=DAILY_RESET,
            limits={
                "wcu": LimitRefillInfo(
                    tc_delta=0,
                    tk_milli=0,
                    cp_milli=1_000_000,
                    ra_milli=1_000_000,
                    rp_ms=60_000,
                )
            },
        )
        assert try_refill_bucket(table, state, now_ms=WED_0030) is False

    def test_a_per_limit_reset_override_beats_the_item_default(self) -> None:
        """`b_{name}_rsched` mirrors `b_{name}_sched`. The item-level default
        is Sunday-only and did not fire since `rf`; the per-limit override is
        daily and did."""
        table = MagicMock()
        state = _quota_state(
            reset_sched=(ScheduleEntry.reset(cron="0 0 * * SUN", tz="America/New_York"),),
            limit_reset={"rpd": DAILY_RESET},
        )
        assert try_refill_bucket(table, state, now_ms=WED_0030) is True

    def test_the_item_level_default_alone_does_not_fire_here(self) -> None:
        """Discriminates the override test: without it, the Sunday-only item
        default has no edge between Tuesday 23:00 and Wednesday 00:30."""
        table = MagicMock()
        state = _quota_state(
            reset_sched=(ScheduleEntry.reset(cron="0 0 * * SUN", tz="America/New_York"),),
        )
        assert try_refill_bucket(table, state, now_ms=WED_0030) is False

    def test_only_the_limit_carrying_the_reset_is_restored(self) -> None:
        """One item, one `rf`, two limits — the reset is decided per limit.

        `rph` drips, carries no reset of its own and the item has no default,
        so the write leaves it alone: since ADR-156 (#821) a dripping limit is
        never refilled here.
        """
        table = MagicMock()
        state = _quota_state(
            limit_reset={"rpd": DAILY_RESET},
            limits={
                "rpd": LimitRefillInfo(
                    tc_delta=0, tk_milli=0, cp_milli=10_000_000, ra_milli=0, rp_ms=1_000
                ),
                # Same ceiling, but a slow drip: the 90 minutes since `rf`
                # earned it 1,500,000, which is the client's to read.
                "rph": LimitRefillInfo(
                    tc_delta=5_000_000,
                    tk_milli=0,
                    cp_milli=10_000_000,
                    ra_milli=1_000_000,
                    rp_ms=3_600_000,
                ),
            },
        )
        assert try_refill_bucket(table, state, now_ms=WED_0030) is True
        deltas = _refill_deltas(table.update_item.call_args.kwargs)
        assert deltas["rpd"] == 10_000_000
        assert "rph" not in deltas  # neither a reset nor a drip

    def test_an_undecodable_schedule_still_skips_the_whole_bucket(self) -> None:
        """`sched_error` short-circuits before any reset logic runs. Refilling
        — or resetting — at the base would silently undo a scale-down (§6)."""
        table = MagicMock()
        state = _quota_state(reset_sched=DAILY_RESET, sched_error="rsched 'zzz': bad")
        assert try_refill_bucket(table, state, now_ms=WED_0030) is False

    def test_a_reset_only_item_gets_a_vu(self) -> None:
        """An expired `vu` is re-stamped from both tuples. With the parameter
        tuple alone a quota produces no boundary at all, `vu` is never
        refreshed, and the fast path stays demoted forever."""
        table = MagicMock()
        state = _quota_state(reset_sched=DAILY_RESET, vu_ms=WED_0030 - 1)
        assert try_refill_bucket(table, state, now_ms=WED_0030) is True
        values = table.update_item.call_args.kwargs["ExpressionAttributeValues"]
        assert values[":new_vu"] == int(datetime(2026, 9, 17, 0, 0, tzinfo=NY).timestamp() * 1000)


class TestAggregatorStampsTheGrantCount:
    """ADR-145 I3/I4/I7 on the refill write: a reset or roll re-grants at the
    item's count and records it; a quota's ceiling is ``C // gc``."""

    def test_calendar_reset_writes_gc_and_pins_the_count(self) -> None:
        table = MagicMock()
        state = _quota_state(reset_sched=DAILY_RESET, shard_count=4)
        assert try_refill_bucket(table, state, now_ms=WED_0030) is True
        kwargs = table.update_item.call_args.kwargs
        names, values = kwargs["ExpressionAttributeNames"], kwargs["ExpressionAttributeValues"]
        assert "#gq0 = :gq0" in kwargs["UpdateExpression"]
        assert names["#gq0"] == "b_rpd_gc"
        assert values[":gq0"] == 4
        assert names["#gqsc"] == "shard_count"
        assert values[":gqpin"] == 4
        assert "(attribute_not_exists(#gqsc) OR #gqsc <= :gqpin)" in kwargs["ConditionExpression"]

    def test_a_quota_the_write_does_not_reset_gets_no_gc(self) -> None:
        """A quota whose period this write does not end is not re-granted.

        Was "a drip top-up is not a re-grant": since ADR-156 (#821) every write
        comes from some quota's reset or roll, so the quota beside it is the
        one whose grant must stay untouched.
        """
        table = MagicMock()
        state = _quota_state(
            limits={
                "rpd": LimitRefillInfo(
                    tc_delta=0, tk_milli=0, cp_milli=10_000_000, ra_milli=0, rp_ms=1_000
                ),
                "rpw": LimitRefillInfo(
                    tc_delta=0, tk_milli=0, cp_milli=10_000_000, ra_milli=0, rp_ms=1_000
                ),
            },
            limit_reset={"rpd": DAILY_RESET, "rpw": SUNDAY_RESET},
        )
        assert try_refill_bucket(table, state, now_ms=WED_0030) is True
        names = table.update_item.call_args.kwargs["ExpressionAttributeNames"]
        assert [attr for attr in names.values() if attr.endswith("_gc")] == ["b_rpd_gc"]

    def test_a_reset_already_at_its_share_still_records_the_grant(self) -> None:
        """Another quota's reset forces the write, which moves ``rf`` past the
        edge and so applies this quota's reset too — at a zero delta. The grant
        it records is still the item's count."""
        table = MagicMock()
        state = _quota_state(reset_sched=DAILY_RESET, shard_count=2)
        state.limits["rpd"].tk_milli = 5_000_000  # already exactly its share
        state.limits["tpd"] = LimitRefillInfo(
            tc_delta=0,
            tk_milli=0,
            cp_milli=1_000_000,
            ra_milli=0,
            rp_ms=1_000,
            reset_sched=DAILY_RESET,
        )
        assert try_refill_bucket(table, state, now_ms=WED_0030) is True
        kwargs = table.update_item.call_args.kwargs
        assert "rpd" not in _refill_deltas(kwargs)
        assert kwargs["ExpressionAttributeNames"]["#gq0"] == "b_rpd_gc"
        assert kwargs["ExpressionAttributeValues"][":gq0"] == 2

    def test_window_roll_writes_gc(self) -> None:
        table = MagicMock()
        state = BucketRefillState(
            namespace_id="ns123",
            entity_id="user-1",
            resource="gpt-4",
            rf_ms=WS - 1,
            shard_count=2,
            limits={
                "session": LimitRefillInfo(
                    tc_delta=0,
                    tk_milli=0,
                    cp_milli=SESSION_CP,
                    ra_milli=0,
                    rp_ms=1_000,
                    window_start_ms=WS,
                    reset_after_seconds=RSA,
                    window_applied_ms=WS - 1,
                )
            },
        )
        assert try_refill_bucket(table, state, now_ms=WS + 1_000) is True
        kwargs = table.update_item.call_args.kwargs
        assert kwargs["ExpressionAttributeNames"]["#gq0"] == "b_session_gc"
        assert kwargs["ExpressionAttributeValues"][":gq0"] == 2
        assert kwargs["ExpressionAttributeValues"][":gqpin"] == 2

    def test_a_reset_that_read_a_lagging_count_fails_its_pin(self, mock_dynamodb) -> None:
        """Design §8 R5 end to end: the image says count 2, the item was since
        raised to 4. The reset would re-grant at 2 — covering a slot someone
        was just granted at 4 — so the write fails and is skipped."""
        table = _moto_table()
        _put_quota_shard(table, 0, tk=200_000, shard_count=4, b_rpd_gc=2, rf=TUE_2300)
        state = _quota_state(
            reset_sched=DAILY_RESET,
            shard_count=2,
            namespace_id=MOVE_NS,
            entity_id=MOVE_ENTITY,
            resource=MOVE_RESOURCE,
        )
        state.limits["rpd"].tk_milli = 200_000
        state.limits["rpd"].cp_milli = 1_000_000
        assert try_refill_bucket(table, state, now_ms=WED_0030) is False
        item = _must(table, 0)
        assert (item["b_rpd_tk"], item["b_rpd_gc"]) == (200_000, 2), "untouched"
        # Discriminator: at the count it read, the same write lands.
        table.update_item(
            Key={"PK": item["PK"], "SK": "#STATE"},
            UpdateExpression="SET shard_count = :two",
            ExpressionAttributeValues={":two": 2},
        )
        assert try_refill_bucket(table, state, now_ms=WED_0030) is True
        item = _must(table, 0)
        assert (item["b_rpd_tk"], item["b_rpd_gc"]) == (500_000, 2)

    def test_quota_ceiling_uses_the_grant_count(self) -> None:
        """A quota shard at count 4 holding 500 (of 1000) with ``gc = 2`` holds
        exactly the grant it was given for two slots: its ceiling is
        ``C // gc``, never ``C // shard_count`` (#637), so it is not over it.

        Observed through the ``vu`` re-stamp (#679), the one place a quota
        between its edges meets its ceiling here: read at ``C // 4`` it would
        sit above it and keep the fast path shut. Another quota's reset forces
        the write (since ADR-156 no dripping limit does)."""
        table = MagicMock()
        state = _quota_state(
            shard_count=4,
            vu_ms=WED_0030 - 1,
            limits={
                "rpd": LimitRefillInfo(
                    tc_delta=0,
                    tk_milli=500_000,
                    cp_milli=1_000_000,
                    ra_milli=0,
                    rp_ms=1_000,
                    grant_count=2,
                ),
                "tpd": LimitRefillInfo(
                    tc_delta=0, tk_milli=0, cp_milli=1_000_000, ra_milli=0, rp_ms=1_000
                ),
            },
            limit_reset={"rpd": SUNDAY_RESET, "tpd": DAILY_RESET},
        )
        assert try_refill_bucket(table, state, now_ms=WED_0030) is True
        kwargs = table.update_item.call_args.kwargs
        values = kwargs["ExpressionAttributeValues"]
        assert set(_refill_deltas(kwargs)) == {"tpd"}
        assert ":new_vu" in values
        assert (kwargs["ExpressionAttributeNames"]["#vq0"], values[":vq0"]) == ("b_rpd_tk", 500_000)


class TestQuotaSiblingFromImage:
    """``_quota_sibling_from_image`` applies ``Repository._quota_sibling``'s rules."""

    RULE = (DAILY_RESET, None)

    @staticmethod
    def _item(**attrs) -> dict:
        return {"rf": TUE_1400 - 60_000, "shard_count": 4, **attrs}

    def test_a_shard_without_the_quota_is_no_sibling(self) -> None:
        assert (
            _quota_sibling_from_image(1, self._item(), "rpd", self.RULE, 1_000_000, TUE_1400)
            is None
        )

    def test_a_legacy_item_is_read_at_the_count_its_balance_implies(self) -> None:
        """R7: stored count 4, but 600 of 1000 is more than one share at 4 or
        at 2, so the grant was sized at 1."""
        sibling = _quota_sibling_from_image(
            1, self._item(b_rpd_tk=600_000), "rpd", self.RULE, 1_000_000, TUE_1400
        )
        assert sibling is not None
        assert (sibling.grant_count, sibling.tokens_milli, sibling.current) == (1, 600_000, True)

    def test_a_corrupt_grant_count_reads_as_the_stored_count(self) -> None:
        sibling = _quota_sibling_from_image(
            1, self._item(b_rpd_tk=0, b_rpd_gc=0), "rpd", self.RULE, 1_000_000, TUE_1400
        )
        assert sibling is not None
        assert sibling.grant_count == 4


class TestAggregatorNeverDoubleResetsACalendarQuota:
    """(#635) `new_rf` never moves below the stored `rf`, so a slow-clock
    refill pass cannot un-apply a calendar reset another writer already
    committed. General form of `TestAggregatorRfNeverUnappliesAWindow`, for
    `reset_sched` rather than a duration window: `new_rf = max([now_ms,
    state.rf_ms] + ...)` is unconditional and does not special-case either
    recovery shape.
    """

    def test_a_slow_clock_pass_does_not_move_rf_before_the_edge(self) -> None:
        """A correct-clock writer already applied the midnight edge and
        stamped `rf` at WED_0030. A pass whose own clock reads TUE_2300 --
        before the edge itself -- must not stamp that `now` onto `rf`, or it
        erases the record that the edge was applied. A session window whose
        roll is pending forces the write (since ADR-156, #821, no dripping
        limit's clamp does), so the `rf` stamp is observable even though the
        quota itself yields no delta on its own."""
        table = MagicMock()
        state = _quota_state(
            rf_ms=WED_0030,
            limits={
                "rpd": LimitRefillInfo(
                    tc_delta=0, tk_milli=3_000_000, cp_milli=10_000_000, ra_milli=0, rp_ms=1_000
                ),
                # A fan-out moved this window on (`ws > wa`) without `rf`.
                "session": LimitRefillInfo(
                    tc_delta=0,
                    tk_milli=0,
                    cp_milli=10_000_000,
                    ra_milli=0,
                    rp_ms=1_000,
                    window_start_ms=TUE_2300 - 60_000,
                    reset_after_seconds=18_000,
                    window_applied_ms=TUE_2300 - 120_000,
                ),
            },
        )
        state.limits["rpd"].reset_sched = DAILY_RESET
        assert try_refill_bucket(table, state, now_ms=TUE_2300) is True
        values = table.update_item.call_args.kwargs["ExpressionAttributeValues"]
        assert values[":new_rf"] == WED_0030, "a slow-clock pass must not move rf before the edge"

    def test_the_next_correct_clock_pass_does_not_re_apply_the_edge(self) -> None:
        """Feed the `rf` the slow-clock pass above actually stamps back in as
        the stored `rf` for a later, correct-clock pass: the edge must not
        fire a second time. Pinned against `WED_0030` directly (rather than
        chained through the first test) so this test still fails on its own
        if the fix ever regresses to `new_rf = now_ms`."""
        table = MagicMock()
        state = _quota_state(reset_sched=DAILY_RESET, rf_ms=WED_0030)
        state.limits["rpd"].tk_milli = 5_000_000
        later = WED_0030 + 3_600_000  # still Wednesday, no edge since rf
        assert try_refill_bucket(table, state, now_ms=later) is False, (
            "no edge since rf: a bug here would refund the quota a second time"
        )


class TestResetSchedIsCarriedFromTheStreamImage:
    """`rsched` / `b_{name}_rsched` reach the refill state."""

    QUOTA = {"rpd": {"tc": 0, "tk": 2_000_000, "cp": 10_000_000, "ra": 0, "rp": 1_000}}

    def test_item_level_rsched_is_decoded(self) -> None:
        record = _sched_record(
            limits=self.QUOTA,
            rf_ms=TUE_2300,
            rsched=DAILY_RESET_COMPACT,
            sched_tz="America/New_York",
        )
        parsed = _parse_bucket_record(record)
        assert parsed is not None
        assert parsed.reset_sched == decode_reset(DAILY_RESET_COMPACT, "America/New_York")
        assert parsed.limits["rpd"].reset_sched == parsed.reset_sched

    def test_a_per_limit_rsched_overrides_the_item_default(self) -> None:
        record = _sched_record(
            limits=self.QUOTA,
            rf_ms=TUE_2300,
            rsched="1m0h0w0",  # Sunday only
            limit_rsched={"rpd": DAILY_RESET_COMPACT},
        )
        parsed = _parse_bucket_record(record)
        assert parsed is not None
        assert parsed.limits["rpd"].reset_sched == decode_reset(
            DAILY_RESET_COMPACT, "America/New_York"
        )
        assert parsed.reset_sched == decode_reset("1m0h0w0", "America/New_York")

    def test_no_rsched_leaves_both_tuples_empty(self) -> None:
        """Discriminates the two above: the overwhelming majority of items."""
        parsed = _parse_bucket_record(_sched_record(limits=self.QUOTA, rf_ms=TUE_2300))
        assert parsed is not None
        assert parsed.reset_sched == ()
        assert parsed.limits["rpd"].reset_sched == ()

    def test_an_undecodable_rsched_is_reported_not_raised(self) -> None:
        """Same rule as `sched`: raising inside the stream handler aborts the
        whole batch, snapshots included, and the record retries until the
        stream stalls."""
        record = _sched_record(limits=self.QUOTA, rsched="not-a-schedule")
        parsed = _parse_bucket_record(record)
        assert parsed is not None
        assert parsed.sched_error is not None
        assert parsed.reset_sched == ()

    def test_an_undecodable_per_limit_rsched_is_reported_not_raised(self) -> None:
        record = _sched_record(limits=self.QUOTA, limit_rsched={"rpd": "not-a-schedule"})
        parsed = _parse_bucket_record(record)
        assert parsed is not None
        assert parsed.sched_error is not None
        assert parsed.limits["rpd"].reset_sched == ()

    def test_the_reset_survives_aggregation_across_records(self) -> None:
        """`aggregate_bucket_states` keeps the last NewImage per key; the reset
        tuples ride along with `sched` rather than being dropped."""
        record = _sched_record(limits=self.QUOTA, rf_ms=TUE_2300, rsched=DAILY_RESET_COMPACT)
        states = aggregate_bucket_states([record, record])
        state = next(iter(states.values()))
        assert state.reset_sched == decode_reset(DAILY_RESET_COMPACT, "America/New_York")
        assert state.limits["rpd"].reset_sched == state.reset_sched


class TestAnUnscheduledLimitOnAScheduledItem:
    """#541: `BUCKET_SCHED_NONE` is an override meaning "this limit has none".

    Before it, "unscheduled" and "same as the item default" were both spelled
    as *absence* of `b_{name}_sched`, and the aggregator read every absence as
    inheritance. On a mixed item that runs both ways at once: a plain rate
    limit is refilled toward `0.5 x capacity` at `0.5 x` its rate, and it takes
    the quota's midnight reset — a hard SET of its balance on a calendar it
    never declared.
    """

    # Two empty daily quotas due their 14:00 reset, one inheriting the item's
    # 0.5x schedule and one marked as having none: the scheduled one resets to
    # 500_000, the marked one to its whole 1_000_000. Quotas because since
    # ADR-156 (#821) only a quota's reset writes.
    MIXED = {
        "rpd": {"tk": 0, "cp": 1_000_000, "ra": 0, "rp": 1_000, "tc": 600_000},
        "tpd": {"tk": 0, "cp": 1_000_000, "ra": 0, "rp": 1_000, "tc": 600_000},
    }

    def _record(self, **kwargs):
        return _sched_record(
            limits=self.MIXED,
            sched=BUSINESS_COMPACT,
            limit_sched={"tpd": BUCKET_SCHED_NONE},
            rsched=DAILY_1400_RESET_COMPACT,
            **kwargs,
        )

    def test_parse_reads_the_marker_as_no_schedule(self) -> None:
        parsed = _parse_bucket_record(self._record())
        assert parsed is not None
        assert parsed.sched == BUSINESS_DECODED  # the item default is unchanged
        assert parsed.limits["rpd"].sched == BUSINESS_DECODED  # inherits, as before
        assert parsed.limits["tpd"].sched == ()
        assert parsed.sched_error is None  # the marker is not a decode failure

    def test_the_marked_limit_resets_to_its_base(self) -> None:
        """The scheduled sibling resets to its 0.5x ceiling, the marked one to its base."""
        table = MagicMock()
        state = next(iter(aggregate_bucket_states([self._record()]).values()))
        assert try_refill_bucket(table, state, now_ms=TUE_1400) is True
        deltas = _refill_deltas(table.update_item.call_args.kwargs)
        assert deltas["rpd"] == 500_000
        assert deltas["tpd"] == 1_000_000

    def test_the_marked_limit_takes_no_reset_edge(self) -> None:
        """The direction the issue understates. `rsched` is one item-level
        attribute, so a quota sharing an item with a rate limit handed the rate
        limit its midnight reset — a hard SET of the balance, and the drip
        skipped on that pass."""
        table = MagicMock()
        record = _sched_record(
            limits={
                "rpd": {"tk": 2_000_000, "cp": 10_000_000, "ra": 0, "rp": 1_000, "tc": 0},
                "rpm": {"tk": 0, "cp": 1_000_000, "ra": 1_000_000, "rp": 60_000, "tc": 0},
            },
            rf_ms=TUE_2300,
            rsched=DAILY_RESET_COMPACT,
            limit_rsched={"rpm": BUCKET_SCHED_NONE},
        )
        state = next(iter(aggregate_bucket_states([record]).values()))
        assert try_refill_bucket(table, state, now_ms=WED_0030) is True
        deltas = _refill_deltas(table.update_item.call_args.kwargs)
        assert deltas["rpd"] == 10_000_000 - 2_000_000  # the quota does reset
        # ...and the empty rate limit is not set to its ceiling: it drips, and
        # a dripping limit is never written here (ADR-156).
        assert "rpm" not in deltas

    def test_a_cloned_shard_seeds_the_marked_limit_unscaled(self) -> None:
        """Path 2 grants a quota clone its share now, so an inherited 0.5x would
        halve an unscheduled limit's share for the life of the window."""
        table = MagicMock()
        table.get_item.return_value = {}  # no stored parent: each slot granted fresh
        record = _sched_record(
            limits={
                "rpd": {"tk": 500_000, "cp": 1_000_000, "ra": 0, "rp": 1_000, "tc": 0},
                "tpd": {"tk": 500_000, "cp": 1_000_000, "ra": 0, "rp": 1_000, "tc": 0},
            },
            sched=BUSINESS_COMPACT,
            limit_sched={"tpd": BUCKET_SCHED_NONE},
            rsched=DAILY_RESET_COMPACT,
            shard_count=2,
        )
        record["dynamodb"]["OldImage"]["shard_count"] = {"N": "1"}
        assert propagate_shard_count(table, record, TUE_1400) == 1
        item = _clone_items(table)[-1]
        assert item["b_rpd_tk"] == 250_000  # (1_000_000 * 0.5) // 2
        assert item["b_tpd_tk"] == 500_000  # 1_000_000 // 2, unscaled

    def test_the_marker_still_yields_the_items_vu(self) -> None:
        """`vu` is one item-level attribute, so the earliest boundary anywhere
        on the item still has to force a materialising pass — a marked limit
        contributes none of its own but must not suppress its siblings'."""
        table = MagicMock()
        state = next(iter(aggregate_bucket_states([self._record(vu_ms=TUE_1400 - 1)]).values()))
        assert try_refill_bucket(table, state, now_ms=TUE_1400) is True
        values = table.update_item.call_args.kwargs["ExpressionAttributeValues"]
        assert int(values[":new_vu"]) > TUE_1400


class TestABatchWithNoConsumptionStillReachesTheBucket:
    """A batch carrying no `tc` delta must still reset, clamp and re-stamp `vu`.

    `process_stream_records` used to return the moment `extract_deltas` came
    back empty. Usage aggregation was its only job when that short-circuit was
    written; proactive refill (#317), the negative clamp and the reset edge
    (#222), the `vu` re-stamp and proactive sharding all landed *below* it
    afterwards, and none of them reads a consumption delta.

    The batch that exposes it is the one the whole `vu = 0` design depends on:
    a `_sync_bucket_params` fan-out rewrites `cp`/`ra`/`sched` and stamps
    `vu = 0` **without touching `tc`**, so the record it puts on the stream
    carries an unchanged counter. The aggregator returned immediately, leaving
    the bucket above its new ceiling with `vu` expired and pinned to the client
    slow path until some client happened to acquire against it.
    """

    # Unchanged counter: `old_tc == new_tc`, exactly as a fan-out leaves it.
    # `tk` sits an order of magnitude above the freshly lowered `cp`. A daily
    # quota due its 14:00 reset, which is what writes since ADR-156 (#821): the
    # aggregator no longer clamps a dripping limit.
    SHRUNK = {
        "rpd": {
            "old_tc": 600_000,
            "tc": 600_000,
            "tk": 1_000_000,
            "cp": 100_000,
            "ra": 0,
            "rp": 1_000,
        }
    }

    def _record(self, **kwargs) -> dict:
        return _sched_record(
            limits=self.SHRUNK,
            rf_ms=TUE_1400 - 60_000,
            rsched=DAILY_1400_RESET_COMPACT,
            **kwargs,
        )

    @staticmethod
    def _run(records, now_ms):
        with patch("zae_limiter_aggregator.processor.boto3") as mock_boto:
            mock_table = MagicMock()
            mock_boto.resource.return_value.Table.return_value = mock_table
            with patch("zae_limiter_aggregator.processor.time_module") as mock_time:
                mock_time.perf_counter.return_value = 0.0
                mock_time.time.return_value = now_ms / 1000
                result = process_stream_records(records, "test_table", ["hourly"])
        return result, mock_table

    def test_the_reset_still_lands(self) -> None:
        result, table = self._run([self._record()], TUE_1400)

        assert result.refills_written == 1
        (call,) = table.update_item.call_args_list
        assert _refill_deltas(call.kwargs)["rpd"] == 100_000 - 1_000_000

    def test_vu_is_still_restamped(self) -> None:
        """The half that pins the bucket to the slow path when it is skipped."""
        record = self._record(sched=BUSINESS_COMPACT, vu_ms=0)
        result, table = self._run([record], TUE_1400)

        assert result.refills_written == 1
        (call,) = table.update_item.call_args_list
        assert "#vu = :new_vu" in call.kwargs["UpdateExpression"]
        # BUSINESS closes at 18:00 local, which is the next parameter change.
        assert call.kwargs["ExpressionAttributeValues"][":new_vu"] > TUE_1400

    def test_an_empty_batch_is_still_a_no_op(self) -> None:
        """The short-circuit's legitimate case: nothing to read, nothing to write."""
        result, table = self._run([], TUE_1400)
        assert (result.processed_count, result.refills_written) == (0, 0)
        table.update_item.assert_not_called()

    def test_one_malformed_record_does_not_poison_the_batch(self) -> None:
        """Reaching the bucket image on every batch means reaching malformed ones.

        `_parse_bucket_record` raises on an attribute it cannot read, and the
        short-circuit used to hide that from `aggregate_bucket_states` whenever
        the same record also broke `extract_deltas`. Out of this loop it would
        fail the invocation and the event source would redrive the same batch
        until it aged out.
        """
        good = self._record()
        bad = self._record(entity_id="user-2")
        bad["dynamodb"]["NewImage"]["b_rpd_tc"] = {"N": "not-a-number"}

        result, table = self._run([bad, good], TUE_1400)

        assert result.refills_written == 1
        (call,) = table.update_item.call_args_list
        assert "user-1" in call.kwargs["Key"]["PK"]


def _moto_table():
    """The moto table `_setup_moto_table_sync` creates, as a boto3 `Table`."""
    import boto3

    from .conftest import _setup_moto_table_sync

    _setup_moto_table_sync()
    return boto3.resource("dynamodb", region_name="us-east-1").Table("test-rate-limits")


MOVE_NS = "ns123"
MOVE_ENTITY = "user-1"
MOVE_RESOURCE = "gpt-4"


def _put_quota_shard(table, shard: int, *, tk: int, shard_count: int, **extra) -> None:
    """A bucket shard carrying the daily quota `rpd` (1,000/day) and `wcu`, native values."""
    item = {
        "PK": f"{MOVE_NS}/BUCKET#{MOVE_ENTITY}#{MOVE_RESOURCE}#{shard}",
        "SK": "#STATE",
        "entity_id": MOVE_ENTITY,
        "resource": MOVE_RESOURCE,
        "rf": TUE_1400 - 60_000,
        "shard_count": shard_count,
        "rsched": DAILY_RESET_COMPACT,
        "sched_tz": "America/New_York",
        "b_rpd_tk": tk,
        "b_rpd_cp": 1_000_000,
        "b_rpd_ra": 0,
        "b_rpd_rp": 1_000,
        "b_rpd_tc": 0,
        "b_wcu_tk": 900_000,
        "b_wcu_cp": 1_000_000,
        "b_wcu_ra": 1_000_000,
        "b_wcu_rp": 1_000,
        "b_wcu_tc": 0,
    }
    item.update(extra)
    table.put_item(Item={k: v for k, v in item.items() if v is not None})


def _doubling_record(table, old_count: int) -> dict:
    """Shard 0's MODIFY record for a doubling from ``old_count`` to its stored count."""
    import boto3

    # A plain client: `table.meta.client` shares the resource's serializer and
    # would return native values, where a stream record carries typed ones.
    raw = boto3.client("dynamodb", region_name="us-east-1").get_item(
        TableName=table.name,
        Key={
            "PK": {"S": f"{MOVE_NS}/BUCKET#{MOVE_ENTITY}#{MOVE_RESOURCE}#0"},
            "SK": {"S": "#STATE"},
        },
    )["Item"]
    old = dict(raw)
    old["shard_count"] = {"N": str(old_count)}
    return {"eventName": "MODIFY", "dynamodb": {"NewImage": raw, "OldImage": old}}


def _stored(table, shard: int) -> dict | None:
    key = {"PK": f"{MOVE_NS}/BUCKET#{MOVE_ENTITY}#{MOVE_RESOURCE}#{shard}", "SK": "#STATE"}
    return table.get_item(Key=key, ConsistentRead=True).get("Item")


def _must(table, shard: int) -> dict:
    item = _stored(table, shard)
    assert item is not None, f"shard {shard} was not created"
    return item


class TestQuotaShardCloneIsAMove:
    """ADR-145: Path 2 funds each clone from its parent, atomically.

    A quota never drips (ADR-137), so a clone created at ``C // shard_count``
    is allowance nothing reclaims before the next reset edge (#587). Since
    ADR-145 the clone is funded by a **move** off the current-period sibling
    whose grant covers its slot — its parent ``target % old_count`` — in one
    transaction with the clone's Put, and granted fresh only when nobody's
    grant covers the slot. No clamp, no greedy pool.
    """

    async def test_2_clone_of_an_unseeded_shard_zero_never_exceeds(self, limiter) -> None:
        """Design §10 test 2, a regression guard for the #642 1250 repro: shard
        1 is seeded with the quota at count 2 (a 500 grant covering slots 1
        and 3) and spends it; shard 0 never saw the quota; the aggregator
        doubles shard 0 to 4. Nothing may pay slot 3 again: over the whole
        period exactly the configured 1000 is admitted. The repro was closed
        by the client's seed rule (Task 7) — shard 0's image carries no quota,
        so Path 2 clones none — and this pins that the new Path 2 keeps it
        closed end to end.

        Shard 0 carries an hourly quota rather than a dripping limit: one would
        hand the doubling to ADR-156's raise (#821), never to Path 2."""
        import copy

        import boto3

        from tests.fixtures.windows import T0
        from tests.unit.test_limiter import _raw_bucket
        from zae_limiter import Limit, RateLimiter, RateLimitExceeded
        from zae_limiter.models import BucketState

        rph = Limit.quota("rph", 100_000, cron="0 * * * *")
        rpd = Limit.quota("rpd", 1_000, cron="0 0 * * *")
        repo = limiter._repository
        ns = repo._namespace_id
        eid = "clone"
        repo._now_ms = lambda: T0
        await repo.set_resource_defaults("gpt-4", [rph])
        for shard in (0, 1):
            state = BucketState.from_limit(eid, "gpt-4", rph, T0, shard_count=2)
            await repo.transact_write(
                [
                    repo.build_composite_create(
                        eid, "gpt-4", [state], T0, shard_id=shard, shard_count=2
                    )
                ]
            )
        await repo.set_resource_defaults("gpt-4", [rph, rpd])
        await repo.invalidate_config_cache()
        repo._entity_cache[(ns, eid)] = (False, None, {"gpt-4": 2})
        slow = RateLimiter(repository=repo, speculative_writes=False)
        repo._now_ms = lambda: T0 + 1_000
        admitted = 0
        # Shard 1 is seeded with the quota at count 2 and spends it all.
        with patch("zae_limiter.repository.random.randrange", return_value=1):
            async with slow.acquire(eid, "gpt-4", consume={"rpd": 500}):
                admitted += 500

        # The aggregator's proactive doubling of shard 0 (still without the
        # quota), then its stream record reaches Path 2.
        old = await _raw_bucket(repo, eid, "gpt-4", 0)
        assert "b_rpd_tk" not in old, "shard 0 must be unseeded for the repro"
        new = copy.deepcopy(old)
        new["shard_count"] = {"N": "4"}
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key={"PK": old["PK"], "SK": old["SK"]},
            UpdateExpression="SET shard_count = :n",
            ExpressionAttributeValues={":n": {"N": "4"}},
        )
        table = boto3.resource("dynamodb", region_name="us-east-1").Table(repo.table_name)
        record = {"eventName": "MODIFY", "dynamodb": {"OldImage": old, "NewImage": new}}
        assert propagate_shard_count(table, record, now_ms=T0 + 1_500) == 3

        repo._entity_cache[(ns, eid)] = (False, None, {"gpt-4": 4})
        repo._now_ms = lambda: T0 + 3_000
        for shard in (0, 1, 2, 3, 0, 1, 2, 3):
            while True:
                try:
                    with patch("zae_limiter.repository.random.randrange", return_value=shard):
                        async with slow.acquire(eid, "gpt-4", consume={"rpd": 1}):
                            admitted += 1
                except RateLimitExceeded:
                    break
        assert admitted == rpd.capacity, "the whole allowance, and not one token more"

    def test_clone_takes_its_share_from_its_parent_in_one_transaction(self, mock_dynamodb) -> None:
        """Shard 0 holds the whole 1000 at gc 1; count 1 -> 2. Shard 1 is
        created with 500 and shard 0 is left with 500, by one
        ``transact_write_items`` call carrying the Put, the donor Update and
        the owner's META check."""
        table = _moto_table()
        _put_quota_shard(table, 0, tk=1_000_000, shard_count=2, b_rpd_gc=1)
        real = table.meta.client.transact_write_items
        with patch.object(table.meta.client, "transact_write_items", side_effect=real) as transact:
            assert propagate_shard_count(table, _doubling_record(table, 1), TUE_1400) == 1
        assert transact.call_count == 1
        (items,) = [c.kwargs["TransactItems"] for c in transact.call_args_list]
        # The clone, its donor debit, and the owner's META check (ADR-150).
        assert [next(iter(item)) for item in items] == ["Put", "Update", "ConditionCheck"]
        clone = _stored(table, 1)
        assert clone is not None
        assert clone["b_rpd_tk"] == 500_000
        assert clone["b_rpd_gc"] == 2
        assert clone["b_wcu_tk"] == 1_000_000, "wcu is per-partition, never divided"
        parent = _stored(table, 0)
        assert parent is not None
        assert parent["b_rpd_tk"] == 500_000
        assert parent["b_rpd_gc"] == 1, "the donor keeps its grant record"

    def test_clone_move_that_fails_its_condition_is_skipped(self, mock_dynamodb, capsys) -> None:
        """The parent is spent between the read and the write: the donor's
        ``tk >= x`` fails, the whole transaction is cancelled (the donor
        untouched, no clone), and no exception escapes — the client creates
        the shard lazily later."""
        table = _moto_table()
        _put_quota_shard(table, 0, tk=1_000_000, shard_count=2, b_rpd_gc=1)
        real = table.meta.client.transact_write_items

        def spend_then_write(**kwargs):
            table.update_item(
                Key={"PK": f"{MOVE_NS}/BUCKET#{MOVE_ENTITY}#{MOVE_RESOURCE}#0", "SK": "#STATE"},
                UpdateExpression="SET b_rpd_tk = :spent",
                ExpressionAttributeValues={":spent": 100_000},
            )
            return real(**kwargs)

        with patch.object(
            table.meta.client, "transact_write_items", side_effect=spend_then_write
        ) as transact:
            assert propagate_shard_count(table, _doubling_record(table, 1), TUE_1400) == 0
        assert transact.call_count == 1
        assert _stored(table, 1) is None, "no clone: the client creates it lazily"
        parent = _stored(table, 0)
        assert parent is not None
        assert parent["b_rpd_tk"] == 100_000, "the cancelled debit left the donor alone"
        logged = [
            json.loads(line)
            for line in capsys.readouterr().out.splitlines()
            if line.startswith("{")
        ]
        (cancelled,) = [e for e in logged if e["message"].startswith("Clone transaction cancelled")]
        assert cancelled["resource"] == MOVE_RESOURCE
        assert cancelled["shard_id"] == 1
        assert cancelled["reasons"] == ["None", "ConditionalCheckFailed", "None"]
        assert "entity_id" not in cancelled

    def test_a_record_overtaken_by_a_later_doubling_clones_no_quota(
        self, mock_dynamodb, capsys
    ) -> None:
        """Stream lag across two doublings: shard 0 already stores count 4
        while the 1 -> 2 record is processed. A clone sized at 2 would cover
        slots a client may already have granted at 4, so no quota clone is
        pre-created and no donor is debited."""
        table = _moto_table()
        _put_quota_shard(table, 0, tk=1_000_000, shard_count=4, b_rpd_gc=1)
        record = _doubling_record(table, 1)
        record["dynamodb"]["NewImage"]["shard_count"] = {"N": "2"}
        with patch.object(table.meta.client, "transact_write_items") as transact:
            assert propagate_shard_count(table, record, TUE_1400) == 0
        transact.assert_not_called()
        assert _stored(table, 1) is None
        assert _must(table, 0)["b_rpd_tk"] == 1_000_000
        logged = [
            json.loads(line)
            for line in capsys.readouterr().out.splitlines()
            if line.startswith("{")
        ]
        (skip,) = [e for e in logged if e["message"].startswith("Quota clones skipped")]
        assert (skip["record_count"], skip["stored_count"]) == (2, 4)
        assert "entity_id" not in skip

    @pytest.mark.parametrize("after", [{"shard_count": 1}, {"sgen": 7}], ids=["count", "gen"])
    def test_a_clone_is_not_created_beside_a_collapsed_shard_zero(
        self, mock_dynamodb, after
    ) -> None:
        """ADR-157: a record for an old doubling cannot resurrect a drained shard."""
        table = _moto_table()
        _put_quota_shard(table, 0, tk=500_000, shard_count=2, b_rpd_gc=1)
        record = _doubling_record(table, 1)
        # A collapse lands after the stream image: shard 0 is lower, or newer.
        names = {f"#a{i}": key for i, key in enumerate(after)}
        table.update_item(
            Key={"PK": f"{MOVE_NS}/BUCKET#{MOVE_ENTITY}#{MOVE_RESOURCE}#0", "SK": "#STATE"},
            UpdateExpression="SET " + ", ".join(f"{n} = :{n[1:]}" for n in names),
            ExpressionAttributeNames=names,
            ExpressionAttributeValues={f":{n[1:]}": after[k] for n, k in names.items()},
        )
        assert propagate_shard_count(table, record, TUE_1400) == 0
        assert _stored(table, 1) is None

    def test_a_spent_parent_funds_nothing(self, mock_dynamodb) -> None:
        """#587 itself, under ADR-145: the parent's grant covers the clone's
        slot, so the clone gets what the parent holds, never a fresh share —
        and a parent holding nothing moves nothing, so no donor debit."""
        table = _moto_table()
        _put_quota_shard(table, 0, tk=0, shard_count=2, b_rpd_gc=1)
        real = table.meta.client.transact_write_items
        with patch.object(table.meta.client, "transact_write_items", side_effect=real) as transact:
            assert propagate_shard_count(table, _doubling_record(table, 1), TUE_1400) == 1
        (items,) = [c.kwargs["TransactItems"] for c in transact.call_args_list]
        # The clone, the ADR-157 guard on shard 0, the owner's META check.
        assert [next(iter(item)) for item in items] == ["Put", "ConditionCheck", "ConditionCheck"]
        clone = _stored(table, 1)
        assert clone is not None
        assert clone["b_rpd_tk"] == 0
        assert clone["b_rpd_gc"] == 2

    def test_a_parent_whose_grant_is_not_current_is_no_donor(self, mock_dynamodb) -> None:
        """A parent whose reset is pending (``rf`` before the last midnight)
        holds last period's allowance; it neither donates nor covers (design
        §5), so the clone's slot is granted a fresh share."""
        table = _moto_table()
        _put_quota_shard(
            table, 0, tk=1_000_000, shard_count=2, b_rpd_gc=1, rf=TUE_2300 - 86_400_000
        )
        assert propagate_shard_count(table, _doubling_record(table, 1), TUE_1400) == 1
        clone = _stored(table, 1)
        assert clone is not None
        assert clone["b_rpd_tk"] == 500_000
        parent = _stored(table, 0)
        assert parent is not None
        assert parent["b_rpd_tk"] == 1_000_000, "no move off a stale grant"

    def test_each_clone_is_funded_from_its_own_parent(self, mock_dynamodb) -> None:
        """Count 2 -> 4: clone 2 draws on shard 0 and clone 3 on shard 1, the
        parent ``target % old_count``; Path 1 raises shard 1 to 4."""
        table = _moto_table()
        _put_quota_shard(table, 0, tk=300_000, shard_count=4, b_rpd_gc=2)
        _put_quota_shard(table, 1, tk=400_000, shard_count=2, b_rpd_gc=2)
        assert propagate_shard_count(table, _doubling_record(table, 2), TUE_1400) == 3
        tokens = [_must(table, s)["b_rpd_tk"] for s in range(4)]
        assert tokens == [50_000, 150_000, 250_000, 250_000]
        assert sum(tokens) == 700_000, "a move conserves the balance"
        assert _must(table, 1)["shard_count"] == 4

    def test_a_legacy_parent_is_read_at_its_inferred_grant_and_frozen(self, mock_dynamodb) -> None:
        """A parent with no ``gc`` (v0.14-shaped, design §9) holding 400 at a
        stored count of 2 was granted at 2 (R7: 400 <= 1000 // 2), so it
        covers slot 3 and funds it. Path 1 freezes that grant size onto it
        (``gc = 2``) when it raises the count, and the debit's condition
        matches the frozen ``gc``."""
        table = _moto_table()
        _put_quota_shard(table, 0, tk=500_000, shard_count=4, b_rpd_gc=2)
        _put_quota_shard(table, 1, tk=400_000, shard_count=2)
        assert propagate_shard_count(table, _doubling_record(table, 2), TUE_1400) == 3
        shard_1 = _stored(table, 1)
        assert shard_1 is not None
        assert shard_1["b_rpd_gc"] == 2
        assert shard_1["shard_count"] == 4
        assert shard_1["b_rpd_tk"] == 150_000
        assert _must(table, 3)["b_rpd_tk"] == 250_000

    def test_a_move_onto_a_pending_reset_is_not_pre_created(self, mock_dynamodb) -> None:
        """R13: shard 0's reset is pending (``rf`` before last midnight) and it
        still carries tokens; shard 1 is current with ``gc = 2``. Doubling
        2 -> 4: clone 3 (parent 1, a move) would copy shard 0's stale ``rf``
        and reset over the moved tokens while shard 1 still covers slot 3, so
        it is not created and shard 1 is not debited. Clone 2 (parent 0,
        stale, so a fresh grant) is created as before."""
        table = _moto_table()
        stale_rf = TUE_2300 - 86_400_000
        _put_quota_shard(table, 0, tk=400_000, shard_count=4, b_rpd_gc=2, rf=stale_rf)
        _put_quota_shard(table, 1, tk=500_000, shard_count=2, b_rpd_gc=2)
        real = table.meta.client.transact_write_items
        with patch.object(table.meta.client, "transact_write_items", side_effect=real) as transact:
            assert propagate_shard_count(table, _doubling_record(table, 2), TUE_1400) == 2
        # Only clone 2, with no donor debit: no write for slot 3 at all.
        (items,) = [c.kwargs["TransactItems"] for c in transact.call_args_list]
        assert [next(iter(item)) for item in items] == ["Put", "ConditionCheck", "ConditionCheck"]
        assert items[0]["Put"]["Item"]["PK"].endswith("#2")
        assert _stored(table, 3) is None, "the client creates slot 3 lazily"
        assert _must(table, 1)["b_rpd_tk"] == 500_000, "no debit"
        clone = _must(table, 2)
        assert (clone["b_rpd_tk"], clone["b_rpd_gc"]) == (250_000, 4)
        assert _must(table, 0)["b_rpd_tk"] == 400_000

    def test_a_non_conditional_transaction_failure_propagates(self, mock_dynamodb) -> None:
        table = _moto_table()
        _put_quota_shard(table, 0, tk=1_000_000, shard_count=2, b_rpd_gc=1)
        error = ClientError(
            {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "no"}},
            "TransactWriteItems",
        )
        with patch.object(table.meta.client, "transact_write_items", side_effect=error):
            with pytest.raises(ClientError):
                propagate_shard_count(table, _doubling_record(table, 1), TUE_1400)

    def test_a_non_conditional_path_1_failure_propagates(self) -> None:
        table = self._mock_table()
        table.update_item.side_effect = ClientError(
            {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "no"}},
            "UpdateItem",
        )
        record = _sched_record(
            limits={"rpd": {"tk": 2_000, "cp": 10_000_000, "ra": 0, "rp": 1_000, "tc": 0}},
            limit_rsched={"rpd": DAILY_RESET_COMPACT},
            shard_count=4,
        )
        record["dynamodb"]["OldImage"]["shard_count"] = {"N": "2"}
        with pytest.raises(ClientError):
            propagate_shard_count(table, record, TUE_1400)

    @staticmethod
    def _mock_table() -> MagicMock:
        """A table with no stored parents: every quota slot is granted fresh."""
        table = MagicMock()
        table.get_item.return_value = {}
        return table

    def test_a_quota_beside_a_dripping_limit_is_left_to_the_raise(self) -> None:
        """A dripping limit on the item makes it ADR-156's to raise (#821), the
        quota with it: the raise plans the quota's new shards as ADR-145 does,
        so Path 1 / Path 2 read, write and clone nothing here."""
        table = self._mock_table()
        record = _sched_record(
            limits={
                "rpd": {"tk": 2_000, "cp": 10_000_000, "ra": 0, "rp": 1_000, "tc": 0},
                "rpm": {"tk": 0, "cp": 1_000_000, "ra": 1_000_000, "rp": 60_000, "tc": 0},
            },
            rsched=DAILY_RESET_COMPACT,
            limit_rsched={"rpm": BUCKET_SCHED_NONE},
            shard_count=2,
        )
        record["dynamodb"]["OldImage"]["shard_count"] = {"N": "1"}
        assert propagate_shard_count(table, record, TUE_1400) == 0
        table.get_item.assert_not_called()
        table.update_item.assert_not_called()
        table.meta.client.transact_write_items.assert_not_called()

    def test_a_zero_rate_without_a_reset_is_not_treated_as_a_quota(self) -> None:
        """A corrupt item (ADR-137 pairs the two), and starving it would be
        wrong for the one shape that is not a quota but reads like one."""
        table = self._mock_table()
        record = _sched_record(
            limits={"rpd": {"tk": 2_000, "cp": 10_000_000, "ra": 0, "rp": 1_000, "tc": 0}},
            shard_count=2,
        )
        record["dynamodb"]["OldImage"]["shard_count"] = {"N": "1"}
        assert propagate_shard_count(table, record, TUE_1400) == 1
        item = _clone_items(table)[-1]
        assert item["b_rpd_tk"] == 5_000_000
        assert "b_rpd_gc" not in item
        table.get_item.assert_not_called()

    def test_the_unscheduled_marker_blocks_inheriting_the_items_reset(self) -> None:
        """#541's marker means "this limit declares none", so it is not a quota
        however the item-level default reads."""
        table = self._mock_table()
        record = _sched_record(
            limits={"rpd": {"tk": 2_000, "cp": 10_000_000, "ra": 0, "rp": 1_000, "tc": 0}},
            rsched=DAILY_RESET_COMPACT,
            limit_rsched={"rpd": BUCKET_SCHED_NONE},
            shard_count=2,
        )
        record["dynamodb"]["OldImage"]["shard_count"] = {"N": "1"}
        assert propagate_shard_count(table, record, TUE_1400) == 1
        item = _clone_items(table)[-1]
        assert item["b_rpd_tk"] == 5_000_000
        assert "b_rpd_gc" not in item

    def test_a_per_limit_reset_makes_it_a_quota_without_an_item_default(self) -> None:
        """No parent stored, so the slot is granted fresh — as a quota, with
        its grant count."""
        table = self._mock_table()
        record = _sched_record(
            limits={"rpd": {"tk": 10_000_000, "cp": 10_000_000, "ra": 0, "rp": 1_000, "tc": 0}},
            limit_rsched={"rpd": DAILY_RESET_COMPACT},
            shard_count=2,
        )
        record["dynamodb"]["OldImage"]["shard_count"] = {"N": "1"}
        assert propagate_shard_count(table, record, TUE_1400) == 1
        item = _clone_items(table)[-1]
        assert item["b_rpd_tk"] == 5_000_000
        assert item["b_rpd_gc"] == 2

    def test_an_undecodable_reset_schedule_pre_creates_nothing(self) -> None:
        """The period test needs the reset schedule; one that will not decode
        leaves the shard to the client, as an undecodable parameter schedule
        already does."""
        table = self._mock_table()
        record = _sched_record(
            limits={"rpd": {"tk": 2_000, "cp": 10_000_000, "ra": 0, "rp": 1_000, "tc": 0}},
            limit_rsched={"rpd": "9zz"},
            shard_count=2,
        )
        record["dynamodb"]["OldImage"]["shard_count"] = {"N": "1"}
        assert propagate_shard_count(table, record, TUE_1400) == 0
        table.meta.client.transact_write_items.assert_not_called()


# ---------------------------------------------------------------------------
# Duration windows (ADR-140, #627) — the aggregator applies a window a client
# anchored and fanned out, reads it off the stream image, and never anchors or
# fans out one of its own.
# ---------------------------------------------------------------------------

# A 5-hour session window that opened at WS. Epoch values are arbitrary: an
# unscheduled item evaluates no cron, so nothing here depends on a calendar.
WS = 1_800_000_000_000
RSA = 18_000  # seconds
WINDOW_END = WS + RSA * 1000
SESSION_CP = 10_000_000


def _session_limit(**overrides: int) -> dict[str, int]:
    fields = {"tk": 0, "cp": SESSION_CP, "ra": 0, "rp": 1_000, "tc": 0, "ws": WS, "rsa": RSA}
    fields.update(overrides)
    return fields


def _rpm_limit(**overrides: int) -> dict[str, int]:
    """A dripping limit whose batch consumption outruns one period of refill."""
    fields = {"tk": 0, "cp": 1_000_000, "ra": 1_000_000, "rp": 60_000, "tc": 2_000_000}
    fields.update(overrides)
    return fields


def _day_quota(**overrides: int) -> dict[str, int]:
    """An empty daily quota; with a `limit_rsched` reset that is due, it forces the write.

    Since ADR-156 (#821) a quota's reset or roll is the only thing the refill
    writes, so a test whose subject is another part of that write needs one.
    """
    fields = {"tk": 0, "cp": 1_000_000, "ra": 0, "rp": 1_000, "tc": 0}
    fields.update(overrides)
    return fields


# Daily resets, stored form, in the item's zone (UTC unless it stamps one):
# 08:01 is a minute into the window that opens at WS (08:00 UTC); 14:01 a
# minute after TUE_1400.
RESET_0801_COMPACT = "1m1h8"
RESET_1401_COMPACT = "1m1h14"


def _window_state(record: dict) -> BucketRefillState:
    """Aggregate one real stream record, exactly as `process_stream_records` does."""
    states = aggregate_bucket_states([record])
    assert len(states) == 1
    return next(iter(states.values()))


def _session_record(*, rf_ms: int, **kwargs) -> dict:
    limits = kwargs.pop("limits", None) or {"session": _session_limit()}
    return _sched_record(limits=limits, rf_ms=rf_ms, **kwargs)


class TestWindowIsCarriedFromTheStreamImage:
    def test_parse_reads_the_window_off_the_image(self) -> None:
        parsed = _parse_bucket_record(_session_record(rf_ms=WS - 1))
        assert parsed is not None
        assert parsed.limits["session"].window_start_ms == WS
        assert parsed.limits["session"].reset_after_seconds == RSA

    def test_a_limit_without_a_window_parses_to_none(self) -> None:
        parsed = _parse_bucket_record(_session_record(rf_ms=0, limits={"rpm": _rpm_limit()}))
        assert parsed is not None
        assert parsed.limits["rpm"].window_start_ms is None
        assert parsed.limits["rpm"].reset_after_seconds is None

    def test_wcu_never_carries_a_window(self) -> None:
        """`rsched` is item-level and needed an explicit carve-out, or a user's
        midnight reset would hand `wcu` its per-partition write ceiling back at
        every edge. `ws` is per-limit, so the exemption is STRUCTURAL: no writer
        stamps one on `wcu`, and a session window beside it leaves it bare."""
        record = _session_record(
            rf_ms=WS - 1,
            limits={
                "session": _session_limit(),
                "wcu": {"tk": 1_000_000, "cp": 1_000_000, "ra": 1_000_000, "rp": 1_000, "tc": 0},
            },
        )
        parsed = _parse_bucket_record(record)
        assert parsed is not None
        assert parsed.limits["wcu"].window_start_ms is None
        assert parsed.limits["wcu"].reset_after_seconds is None

    def test_the_last_image_in_a_batch_wins(self) -> None:
        first = _session_record(rf_ms=WS - 1, limits={"session": _session_limit(ws=WS - 5)})
        second = _session_record(rf_ms=WS - 1)
        state = aggregate_bucket_states([first, second])[("ns123", "user-1", "gpt-4", 0)]
        assert state.limits["session"].window_start_ms == WS
        assert state.limits["session"].reset_after_seconds == RSA


class TestIsQuotaLimitRecognisesADurationWindow:
    """Reads the STREAM IMAGE, not a `Limit`, so it tests stored attributes. A
    duration quota misread as a dripping limit here would be minted a fresh
    share at shard-create time — #587 again, for this feature."""

    @staticmethod
    def _image(record: dict) -> dict:
        return record["dynamodb"]["NewImage"]

    def test_a_zero_rate_beside_an_rsa_is_a_quota(self) -> None:
        image = self._image(_session_record(rf_ms=WS))
        assert _is_quota_limit("session", image) is True

    def test_an_rsa_without_a_ws_is_still_a_quota(self) -> None:
        """The param sync stamps `rsa` before any window is anchored."""
        limit = _session_limit()
        del limit["ws"]
        image = self._image(_session_record(rf_ms=WS, limits={"session": limit}))
        assert _is_quota_limit("session", image) is True

    def test_an_rsa_beside_a_positive_rate_is_not(self) -> None:
        """The mirror corruption `Limit.__post_init__` rejects (ADR-137)."""
        image = self._image(_session_record(rf_ms=WS, limits={"session": _session_limit(ra=5)}))
        assert _is_quota_limit("session", image) is False

    def test_the_unscheduled_marker_does_not_hide_a_window(self) -> None:
        """A duration quota sharing an item with a calendar quota: the item's
        `rsched` default belongs to the calendar quota, so the duration quota
        is stamped with the #541 marker to block inheriting it. The marker
        speaks for its calendar reset only — it declares no window either way."""
        record = _session_record(
            rf_ms=WS,
            limits={
                "session": _session_limit(),
                "rpd": {"tk": 0, "cp": SESSION_CP, "ra": 0, "rp": 1_000, "tc": 0},
            },
            rsched=DAILY_RESET_COMPACT,
            limit_rsched={"session": BUCKET_SCHED_NONE},
        )
        image = self._image(record)
        assert _is_quota_limit("session", image) is True
        assert _is_quota_limit("rpd", image) is True

    def test_a_shard_clone_funds_the_duration_quota_by_a_move(self, mock_dynamodb) -> None:
        """The #587 guard end to end, on the shared item above, under ADR-145.
        The parent holds 2 of each quota, both grants current, so the clone
        takes exactly those 2 off it — not the 500 fresh share a dripping
        limit would get — and both moves ride one donor ``Update``."""
        table = _moto_table()
        _put_quota_shard(
            table,
            0,
            tk=2_000,
            shard_count=2,
            b_rpd_gc=1,
            rf=WS,
            b_session_tk=2_000,
            b_session_cp=1_000_000,
            b_session_ra=0,
            b_session_rp=1_000,
            b_session_tc=0,
            b_session_ws=WS,
            b_session_rsa=RSA,
            b_session_wa=WS,
            b_session_gc=1,
            b_session_rsched=BUCKET_SCHED_NONE,
        )
        real = table.meta.client.transact_write_items
        with patch.object(table.meta.client, "transact_write_items", side_effect=real) as transact:
            assert propagate_shard_count(table, _doubling_record(table, 1), WS + 1_000) == 1
        (items,) = [c.kwargs["TransactItems"] for c in transact.call_args_list]
        # The clone, its donor debit, and the owner's META check (ADR-150).
        assert [next(iter(item)) for item in items] == ["Put", "Update", "ConditionCheck"]
        clone = _must(table, 1)
        assert (clone["b_session_tk"], clone["b_rpd_tk"]) == (2_000, 2_000)
        assert (clone["b_session_gc"], clone["b_rpd_gc"]) == (2, 2)
        parent = _must(table, 0)
        assert (parent["b_session_tk"], parent["b_rpd_tk"]) == (0, 0)


class TestAggregatorRollsAWindow:
    """The aggregator applies a window it sees, as the client's `ws > rf` does."""

    @staticmethod
    def _write(table: MagicMock) -> dict:
        return table.update_item.call_args.kwargs

    def test_aggregator_rolls_an_elapsed_window(self) -> None:
        """`rf` before `ws` -> this shard has not applied the window. tk = 0,
        effective cp = 10_000_000 -> ADD +10_000_000. Evaluated BEFORE the
        accrual-rate guard: a duration quota's stored rate is 0 (ADR-137) and
        that guard would skip exactly the limits the feature exists for."""
        table = MagicMock()
        state = _window_state(_session_record(rf_ms=WS - 60_000, vu_ms=0))
        assert try_refill_bucket(table, state, now_ms=WS + 30_000) is True
        write = self._write(table)
        assert write["UpdateExpression"].endswith("ADD #wtk0 :wd0")
        assert write["ExpressionAttributeNames"]["#wtk0"] == "b_session_tk"
        assert write["ExpressionAttributeValues"][":wd0"] == SESSION_CP
        assert write["ExpressionAttributeValues"][":new_rf"] == WS + 30_000

    def test_the_roll_bypasses_the_consumption_threshold(self) -> None:
        """A hot bucket has the largest tc_delta and is where the aggregator,
        not the client, is the refiller."""
        table = MagicMock()
        state = _window_state(
            _session_record(rf_ms=WS - 1, limits={"session": _session_limit(tc=9_000_000)})
        )
        assert try_refill_bucket(table, state, now_ms=WS + 1) is True

    def test_the_roll_is_to_the_per_shard_share(self) -> None:
        table = MagicMock()
        state = _window_state(
            _session_record(
                rf_ms=WS - 1, limits={"session": _session_limit(tk=1_000)}, shard_count=2
            )
        )
        assert try_refill_bucket(table, state, now_ms=WS + 1) is True
        assert self._write(table)["ExpressionAttributeValues"][":wd0"] == SESSION_CP // 2 - 1_000

    def test_a_roll_trims_a_balance_above_the_share(self) -> None:
        table = MagicMock()
        state = _window_state(
            _session_record(
                rf_ms=WS - 1, limits={"session": _session_limit(tk=SESSION_CP)}, shard_count=2
            )
        )
        assert try_refill_bucket(table, state, now_ms=WS + 1) is True
        assert self._write(table)["ExpressionAttributeValues"][":wd0"] == -(SESSION_CP // 2)

    def test_an_applied_window_writes_nothing(self) -> None:
        """`rf` already past `ws`: the window is in the balance."""
        table = MagicMock()
        state = _window_state(_session_record(rf_ms=WS + 1))
        assert try_refill_bucket(table, state, now_ms=WS + 60_000) is False
        table.update_item.assert_not_called()

    def test_a_ws_exactly_at_rf_does_not_re_fire(self) -> None:
        """Strictly `>`, as `BucketState.window_rolled`: the pass that applies
        a roll stamps `rf` at `ws`, so `>=` would refund everything spent since."""
        table = MagicMock()
        state = _window_state(_session_record(rf_ms=WS))
        assert try_refill_bucket(table, state, now_ms=WS + 60_000) is False
        table.update_item.assert_not_called()

    def test_a_balance_already_at_the_share_writes_nothing(self) -> None:
        table = MagicMock()
        state = _window_state(
            _session_record(rf_ms=WS - 1, limits={"session": _session_limit(tk=SESSION_CP)})
        )
        assert try_refill_bucket(table, state, now_ms=WS + 1) is False
        table.update_item.assert_not_called()

    def test_an_rsa_without_a_ws_is_not_rolled(self) -> None:
        """No window has been anchored yet; opening one is the client's job."""
        limit = _session_limit()
        del limit["ws"]
        table = MagicMock()
        state = _window_state(_session_record(rf_ms=WS - 1, limits={"session": limit}))
        assert try_refill_bucket(table, state, now_ms=WS + 1) is False
        table.update_item.assert_not_called()

    def test_a_stale_ws_without_an_rsa_is_not_rolled(self) -> None:
        """The param sync REMOVEs `rsa` (never `ws`) when a limit loses its
        window; the start left behind is not a window in force."""
        limit = _session_limit()
        del limit["rsa"]
        table = MagicMock()
        state = _window_state(_session_record(rf_ms=WS - 1, limits={"session": limit}))
        assert try_refill_bucket(table, state, now_ms=WS + 1) is False
        table.update_item.assert_not_called()

    def test_a_limit_carrying_both_resets_keeps_the_calendar_branch(self) -> None:
        """Corrupt (`Limit` makes the two spellings exclusive): no edge since
        `rf`, so the calendar branch writes nothing, and the window is not
        allowed to reset the same balance under a second rule."""
        table = MagicMock()
        state = _window_state(
            _session_record(
                rf_ms=TUE_2300,
                limits={"session": _session_limit(ws=TUE_2300 + 1)},
                limit_rsched={"session": DAILY_RESET_COMPACT},
            )
        )
        assert try_refill_bucket(table, state, now_ms=TUE_2300 + 60_000) is False
        table.update_item.assert_not_called()

    def test_wcu_carrying_a_window_is_never_rolled(self) -> None:
        """No writer stamps one; a corrupt item must still not hand `wcu` its
        per-partition ceiling back."""
        table = MagicMock()
        wcu = {
            "tk": 0,
            "cp": 1_000_000,
            "ra": 1_000_000,
            "rp": 1_000,
            "tc": 0,
            "ws": WS,
            "rsa": RSA,
        }
        state = _window_state(_session_record(rf_ms=WS - 1, limits={"wcu": wcu}))
        # One millisecond of drip is 1_000 milli: the rate refill, not a roll.
        assert try_refill_bucket(table, state, now_ms=WS) is False
        table.update_item.assert_not_called()

    def test_a_limit_name_never_reaches_an_expression_token(self) -> None:
        """`NAME_PATTERN` allows `-` and `.`, neither legal in a token (#634
        made the refill and reset tokens positional too; the roll adds none)."""
        table = MagicMock()
        state = _window_state(_session_record(rf_ms=WS - 1, limits={"s.q-1": _session_limit()}))
        assert try_refill_bucket(table, state, now_ms=WS + 1) is True
        write = self._write(table)
        assert "s.q-1" not in write["UpdateExpression"]
        assert not any("s.q-1" in token for token in write["ExpressionAttributeValues"])
        assert write["ExpressionAttributeNames"]["#wtk0"] == "b_s.q-1_tk"

    def test_the_aggregator_does_not_fan_out(self) -> None:
        """It processes one bucket shard per stream record and would fan out
        once per shard per batch — S² writes rather than S. The client's
        fan-out plus the `ws > rf` rule already converges every shard; this is
        an optimisation on top. So one write, to this shard, and no `ws`."""
        table = MagicMock()
        state = _window_state(_session_record(rf_ms=WS - 1, shard_count=4, vu_ms=0))
        assert try_refill_bucket(table, state, now_ms=WS + 1) is True
        assert table.update_item.call_count == 1
        table.meta.client.transact_write_items.assert_not_called()
        write = self._write(table)
        assert write["Key"]["PK"] == "ns123/BUCKET#user-1#gpt-4#0"
        assert "_ws" not in write["UpdateExpression"]
        # `ws` is named only by the condition's pin, never by the update.
        written = {
            v
            for k, v in write["ExpressionAttributeNames"].items()
            if k in write["UpdateExpression"]
        }
        assert not any(v.endswith("_ws") for v in written)


class TestTheRollIsPinnedToTheWindowItRestores:
    """The `rf` and `vu` pins cannot tell two window fan-outs apart.

    A fan-out of the *next* window writes `SET ws, rsa, vu = 0`: `rf` is
    untouched and `vu` is rewritten to the same 0 the image carried. An
    aggregator whose clock runs behind would restore the dead window under an
    `rf` still below the new `ws`. Pinning `ws` refuses that write.
    """

    def test_a_roll_pins_the_ws_it_read(self) -> None:
        table = MagicMock()
        state = _window_state(_session_record(rf_ms=WS - 60_000, vu_ms=0))
        assert try_refill_bucket(table, state, now_ms=WS + 30_000) is True
        write = table.update_item.call_args.kwargs
        assert " AND #wws0 = :ews0" in write["ConditionExpression"]
        assert write["ExpressionAttributeNames"]["#wws0"] == "b_session_ws"
        assert write["ExpressionAttributeValues"][":ews0"] == WS

    def test_each_rolled_limit_carries_its_own_pin(self) -> None:
        table = MagicMock()
        record = _session_record(
            rf_ms=WS - 60_000,
            limits={"session": _session_limit(), "s.q-1": _session_limit(ws=WS + 5)},
        )
        assert try_refill_bucket(table, _window_state(record), now_ms=WS + 30_000) is True
        write = table.update_item.call_args.kwargs
        names = write["ExpressionAttributeNames"]
        values = write["ExpressionAttributeValues"]
        pins = {names[f"#wws{i}"]: values[f":ews{i}"] for i in range(2)}
        assert pins == {"b_session_ws": WS, "b_s.q-1_ws": WS + 5}
        assert "s.q-1" not in write["ConditionExpression"]

    def test_no_roll_carries_no_pin(self) -> None:
        """An applied window beside a calendar reset: nothing restored, nothing pinned.

        The reset forces the write; a drip top-up did before ADR-156 (#821).
        """
        table = MagicMock()
        record = _session_record(
            rf_ms=WS + 1_000,
            limits={"session": _session_limit(), "rpd": _day_quota()},
            limit_rsched={"rpd": RESET_0801_COMPACT},
        )
        assert try_refill_bucket(table, _window_state(record), now_ms=WS + 60_000) is True
        write = table.update_item.call_args.kwargs
        assert "#wws" not in write["ConditionExpression"]
        assert not any(k.startswith("#wws") for k in write["ExpressionAttributeNames"])

    def test_a_refused_pin_is_skipped_like_any_lost_lock(self) -> None:
        table = MagicMock()
        table.update_item.side_effect = ClientError(
            {"Error": {"Code": "ConditionalCheckFailedException", "Message": "ws moved"}},
            "UpdateItem",
        )
        state = _window_state(_session_record(rf_ms=WS - 60_000, vu_ms=0))
        assert try_refill_bucket(table, state, now_ms=WS + 30_000) is False


class TestAggregatorRfNeverUnappliesAWindow:
    """`rf` is stamped as the client stamps it (`lease._monotonic_rf`)."""

    def test_a_reset_beside_an_unapplied_window_applies_the_roll_too(self) -> None:
        """The Task 7 carry: the client's `_propagate_window_start` wrote
        `SET ws, rsa, vu = 0` on this sibling, and a calendar quota on the same
        item is due its reset. The one write that advances `rf` past `ws` must
        be the write that applies the roll, or the window is recorded as
        applied without its reset — the entity held to the dead window's
        leftovers for a whole window. (A drip top-up was that write before
        ADR-156, #821.)"""
        table = MagicMock()
        record = _session_record(
            rf_ms=WS - 60_000,
            limits={"session": _session_limit(), "rpd": _day_quota()},
            limit_rsched={"rpd": RESET_0801_COMPACT},
            vu_ms=0,
        )
        now = WS + 60_000
        assert try_refill_bucket(table, _window_state(record), now_ms=now) is True
        write = table.update_item.call_args.kwargs
        values = write["ExpressionAttributeValues"]
        deltas = _refill_deltas(write)
        assert values[":wd0"] == SESSION_CP
        assert deltas["rpd"] == 1_000_000
        assert values[":new_rf"] >= WS
        # The #508 pin still matches the fan-out's `vu = 0` ...
        assert values[":expected_vu"] == 0
        # ... and the re-stamp is the window's end, so the fast path resumes
        # inside the window and closes again when it does.
        assert values[":new_vu"] == WINDOW_END

    def test_an_aggregator_clock_behind_ws_stamps_rf_at_ws(self) -> None:
        """A client with a faster clock anchored the window. Stamping `rf =
        now` would leave `ws > rf`, and the next pass would reset again —
        refunding everything spent in between."""
        table = MagicMock()
        state = _window_state(_session_record(rf_ms=WS - 60_000))
        assert try_refill_bucket(table, state, now_ms=WS - 5_000) is True
        values = table.update_item.call_args.kwargs["ExpressionAttributeValues"]
        assert values[":wd0"] == SESSION_CP
        assert values[":new_rf"] == WS

    def test_an_aggregator_clock_behind_rf_never_moves_it_backward(self) -> None:
        """An applied window (`ws <= rf`): moving `rf` below `ws` would un-apply
        it. A second window, which a fan-out moved on without touching `rf`,
        rolls and so forces the write (a dripping limit's trim did before
        ADR-156, #821)."""
        table = MagicMock()
        record = _session_record(
            rf_ms=WS + 60_000,
            limits={
                "session": _session_limit(tk=5),
                "s2": _session_limit(ws=WS + 30_000, wa=WS),
            },
        )
        assert try_refill_bucket(table, _window_state(record), now_ms=WS - 1_000) is True
        write = table.update_item.call_args.kwargs
        assert write["ExpressionAttributeValues"][":new_rf"] == WS + 60_000
        # Only the moved-on window rolled; the applied one was left alone.
        assert write["ExpressionAttributeNames"]["#wtk0"] == "b_s2_tk"
        assert "#wtk1" not in write["ExpressionAttributeNames"]


class TestAnEndedUnappliedWindowIsLeftToTheClient:
    """`ws > rf` but the window has already closed at `now` (ruling 5).

    The client's next pass opens a *new* window and resets unconditionally.
    Restoring the dead window here would put an allowance on the item that the
    consumption-only retry (which stamps no `ws`) can spend before that pass,
    on top of the new window's full allowance. So the aggregator writes
    nothing to the item at all: advancing `rf` past `ws` would record the dead
    window as applied, and holding `rf` below it would double-credit the drip.
    """

    def test_the_whole_item_is_skipped(self) -> None:
        table = MagicMock()
        record = _session_record(
            rf_ms=WS - 60_000,
            limits={"session": _session_limit(), "rpm": _rpm_limit()},
            vu_ms=0,
        )
        assert try_refill_bucket(table, _window_state(record), now_ms=WINDOW_END) is False
        table.update_item.assert_not_called()

    def test_one_millisecond_before_the_end_it_still_rolls(self) -> None:
        """Half-open `[ws, ws + rsa)`: the end instant belongs to the next window."""
        table = MagicMock()
        state = _window_state(_session_record(rf_ms=WS - 60_000))
        assert try_refill_bucket(table, state, now_ms=WINDOW_END - 1) is True


class TestVuHonoursTheWindowEnd:
    """`_item_next_boundary` carries each window's end (ruling 3)."""

    def test_the_window_end_is_the_restamp_when_it_is_earliest(self) -> None:
        table = MagicMock()
        record = _session_record(
            rf_ms=WS + 1_000,
            limits={"session": _session_limit(), "rpd": _day_quota()},
            limit_rsched={"rpd": RESET_0801_COMPACT},
            vu_ms=WS,
        )
        assert try_refill_bucket(table, _window_state(record), now_ms=WS + 60_000) is True
        assert (
            table.update_item.call_args.kwargs["ExpressionAttributeValues"][":new_vu"] == WINDOW_END
        )

    def test_a_param_boundary_before_the_window_end_wins(self) -> None:
        """The `min` rule: HOUR_14's window closes at 15:00, well inside a
        window opened at 14:00 that runs five hours. The dripping `rpm` is not
        written (ADR-156), but its schedule still votes; a quota's 14:01 reset
        makes the write."""
        table = MagicMock()
        ws = TUE_1400
        record = _session_record(
            rf_ms=ws + 1_000,
            limits={"session": _session_limit(ws=ws), "rpm": _rpm_limit(), "rpd": _day_quota()},
            limit_sched={"rpm": HOUR_14_COMPACT},
            limit_rsched={"rpd": RESET_1401_COMPACT},
            vu_ms=ws,
        )
        # `_sched_record` stamps the zone only beside an item-level schedule.
        record["dynamodb"]["NewImage"]["sched_tz"] = {"S": "America/New_York"}
        assert try_refill_bucket(table, _window_state(record), now_ms=ws + 60_000) is True
        new_vu = table.update_item.call_args.kwargs["ExpressionAttributeValues"][":new_vu"]
        assert new_vu == ws + 3_600_000 < ws + RSA * 1000

    def test_an_ended_applied_window_keeps_the_fast_path_closed(self) -> None:
        """The window is in the balance but over: the next use must take the
        slow path and anchor. A quota's reset still lands, but `vu` is left
        where it was — a re-stamp past the end would let the fast path spend
        the dead window's balance."""
        table = MagicMock()
        ws = TUE_1400 - RSA * 1000 - 60_000  # the window closed at 13:59
        record = _session_record(
            rf_ms=ws + 1_000,
            limits={"session": _session_limit(ws=ws), "rpm": _rpm_limit(), "rpd": _day_quota()},
            # A scheduled neighbour whose own boundary (15:00) is in the
            # future: without the window's vote, that is what `vu` would get.
            limit_sched={"rpm": HOUR_14_COMPACT},
            limit_rsched={"rpd": DAILY_1400_RESET_COMPACT},
            vu_ms=ws + RSA * 1000,
        )
        record["dynamodb"]["NewImage"]["sched_tz"] = {"S": "America/New_York"}
        assert try_refill_bucket(table, _window_state(record), now_ms=TUE_1400) is True
        write = table.update_item.call_args.kwargs
        assert ":new_vu" not in write["ExpressionAttributeValues"]
        assert "#vu = :new_vu" not in write["UpdateExpression"]
        assert ":wd0" not in write["ExpressionAttributeValues"]

    def test_an_rsa_without_a_ws_keeps_the_fast_path_closed(self) -> None:
        """A window due to open on the next client pass, beside a scheduled
        limit whose own boundary is hours away."""
        limit = _session_limit()
        del limit["ws"]
        table = MagicMock()
        record = _session_record(
            rf_ms=TUE_1400 - 60_000,
            limits={"session": limit, "rpm": _rpm_limit(), "rpd": _day_quota()},
            limit_sched={"rpm": HOUR_14_COMPACT},
            limit_rsched={"rpd": DAILY_1400_RESET_COMPACT},
            vu_ms=0,
        )
        record["dynamodb"]["NewImage"]["sched_tz"] = {"S": "America/New_York"}
        assert try_refill_bucket(table, _window_state(record), now_ms=TUE_1400) is True
        assert ":new_vu" not in table.update_item.call_args.kwargs["ExpressionAttributeValues"]


class TestRefillWithDotsAndHyphensInLimitNames:
    """#634: the refill wrote `ADD b_rpm.v2_tk :rd_rpm.v2` inline, which DynamoDB
    (and moto) reject — `.` parses as a nested path, and neither `.` nor `-` is
    legal in a placeholder. The write is issued against a real moto table here,
    so an illegal token fails the test instead of being recorded by a mock."""

    def test_refill_and_reset_land_on_a_real_table(self, mock_dynamodb) -> None:
        import boto3

        client = boto3.client("dynamodb", region_name="us-east-1")
        client.create_table(
            TableName="t634",
            KeySchema=[
                {"AttributeName": "PK", "KeyType": "HASH"},
                {"AttributeName": "SK", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "PK", "AttributeType": "S"},
                {"AttributeName": "SK", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        record = _sched_record(
            limits={
                # Two daily quotas whose midnight edge falls inside the gap:
                # both reset (since ADR-156, #821, nothing else writes here).
                "rpm.v2": {"tk": 0, "cp": 1_000_000, "ra": 0, "rp": 1_000, "tc": 5_000_000},
                "req-min": {"tk": 2_000_000, "cp": 10_000_000, "ra": 0, "rp": 1_000, "tc": 0},
            },
            rf_ms=TUE_2300,
            rsched=DAILY_RESET_COMPACT,
        )
        client.put_item(TableName="t634", Item=record["dynamodb"]["NewImage"])
        state = next(iter(aggregate_bucket_states([record]).values()))
        table = boto3.resource("dynamodb", region_name="us-east-1").Table("t634")

        assert try_refill_bucket(table, state, WED_0030) is True

        item = client.get_item(
            TableName="t634",
            Key={"PK": record["dynamodb"]["NewImage"]["PK"], "SK": {"S": "#STATE"}},
        )["Item"]
        assert item["b_rpm.v2_tk"] == {"N": "1000000"}
        assert item["b_req-min_tk"] == {"N": "10000000"}
        assert item["rf"] == {"N": str(WED_0030)}


def _logged(capsys) -> list[dict]:
    return [
        json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")
    ]


class TestPathOneWhenTheSiblingReadFails:
    """I2 of the final review: the old siblings are read before Path 1, so a
    failed read used to propagate out of the handler and skip the shard-count
    propagation entirely. Path 1 now runs without the freeze and no quota
    clone is pre-created (the same shape as an undecodable schedule)."""

    def test_path_1_still_raises_every_lagging_shard(self, mock_dynamodb, capsys) -> None:
        table = _moto_table()
        _put_quota_shard(table, 0, tk=500_000, shard_count=4, b_rpd_gc=2)
        _put_quota_shard(table, 1, tk=400_000, shard_count=2)
        error = ClientError(
            {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "no"}},
            "GetItem",
        )
        with patch.object(table, "get_item", side_effect=error):
            assert propagate_shard_count(table, _doubling_record(table, 2), TUE_1400) == 1
        shard_1 = _must(table, 1)
        assert shard_1["shard_count"] == 4
        assert "b_rpd_gc" not in shard_1, "no freeze without the read"
        assert _stored(table, 2) is None and _stored(table, 3) is None, "no quota clone"
        (warning,) = [e for e in _logged(capsys) if e["message"].startswith("Sibling read failed")]
        assert warning["error_code"] == "ProvisionedThroughputExceededException"
        assert "entity_id" not in warning
        assert MOVE_ENTITY not in json.dumps(warning)

    def test_a_connection_error_is_swallowed_and_path_1_still_runs(
        self, mock_dynamodb, capsys
    ) -> None:
        """A ``BotoCoreError`` is not a ``ClientError``: it used to escape the
        sibling read, skip Path 1 and fail the whole stream batch."""
        table = _moto_table()
        _put_quota_shard(table, 0, tk=500_000, shard_count=4, b_rpd_gc=2)
        _put_quota_shard(table, 1, tk=400_000, shard_count=2)
        real_get = table.get_item

        def sibling_read_drops(**kwargs):
            if "ProjectionExpression" not in kwargs:
                raise EndpointConnectionError(endpoint_url="https://dynamodb.invalid")
            return real_get(**kwargs)

        with patch.object(table, "get_item", side_effect=sibling_read_drops):
            assert propagate_shard_count(table, _doubling_record(table, 2), TUE_1400) == 1
        shard_1 = _must(table, 1)
        assert shard_1["shard_count"] == 4
        assert "b_rpd_gc" not in shard_1, "no freeze without the read"
        assert _stored(table, 2) is None and _stored(table, 3) is None, "no quota clone"
        (warning,) = [e for e in _logged(capsys) if e["message"].startswith("Sibling read failed")]
        assert warning["error_type"] == "EndpointConnectionError"
        assert warning["resource"] == MOVE_RESOURCE
        assert "entity_id" not in warning
        assert MOVE_ENTITY not in json.dumps(warning)


class TestPathOneFreezesEveryLegacyQuota:
    """A lagging sibling can carry a legacy quota shard 0's image does not
    (seeded there, not on shard 0). Raising its count without freezing that
    quota's grant size would shrink its coverage (design §9), so Path 1
    freezes every legacy quota the sibling carries."""

    def test_a_quota_only_the_sibling_carries_is_frozen_too(self, mock_dynamodb) -> None:
        table = _moto_table()
        _put_quota_shard(table, 0, tk=500_000, shard_count=4, b_rpd_gc=2)
        # `rpw` (2,000/day, same item-level reset) only on shard 1, no `gc`,
        # holding 1,500: more than one share at count 2, so R7 infers count 1.
        _put_quota_shard(
            table,
            1,
            tk=400_000,
            shard_count=2,
            b_rpw_tk=1_500_000,
            b_rpw_cp=2_000_000,
            b_rpw_ra=0,
            b_rpw_rp=1_000,
            b_rpw_tc=0,
            # A rate limit beside it is never frozen.
            b_rpm_tk=1_000,
            b_rpm_cp=1_000_000,
            b_rpm_ra=1_000_000,
            b_rpm_rp=60_000,
            b_rpm_tc=0,
            b_rpm_rsched="-",
        )
        propagate_shard_count(table, _doubling_record(table, 2), TUE_1400)
        shard_1 = _must(table, 1)
        assert shard_1["shard_count"] == 4
        assert shard_1["b_rpd_gc"] == 2
        assert shard_1["b_rpw_gc"] == 1
        assert "b_rpm_gc" not in shard_1
        assert "b_wcu_gc" not in shard_1

    def test_legacy_quota_sizes_skips_gc_and_rate_limits(self) -> None:
        from zae_limiter_aggregator.processor import _legacy_quota_sizes

        item = {
            "shard_count": 4,
            "rsched": DAILY_RESET_COMPACT,
            "sched_tz": "America/New_York",
            "b_rpd_tk": 100_000,
            "b_rpd_cp": 1_000_000,
            "b_rpd_ra": 0,
            "b_rpd_rp": 1_000,
            "b_rpd_gc": 4,
            "b_rpw_tk": 100_000,
            "b_rpw_cp": 1_000_000,
            "b_rpw_ra": 0,
            "b_rpw_rp": 1_000,
            "b_rpw_sched": "not-a-schedule",
            "b_rpm_tk": 1,
            "b_rpm_cp": 1_000,
            "b_rpm_ra": 1_000,
            "b_rpm_rp": 1_000,
            "b_rpm_rsched": "-",
            "b_wcu_tk": 1,
            "b_wcu_cp": 1_000,
            "b_wcu_ra": 1_000,
            "b_wcu_rp": 1_000,
        }
        # rpw: undecodable schedule sizes against the base capacity; 100 <= 250.
        assert _legacy_quota_sizes(1, item, set(), TUE_1400) == [("rpw", 4)]
        assert _legacy_quota_sizes(1, item, {"rpw"}, TUE_1400) == []


class TestQuotaCloneOvertakenWhileCreated:
    """I1 of the final review, aggregator side: a client doubles shard 0 after
    Path 2 read the old shards, so the clones land at the record's count while
    shard 0 already stores a higher one. Each created clone is raised, its
    current grant frozen at the count it was created at."""

    def _race(self, table):
        real = table.meta.client.transact_write_items
        doubled: list[int] = []

        def client_doubles_first(**kwargs):
            if not doubled:
                doubled.append(1)
                table.update_item(
                    Key={"PK": f"{MOVE_NS}/BUCKET#{MOVE_ENTITY}#{MOVE_RESOURCE}#0", "SK": "#STATE"},
                    UpdateExpression="SET shard_count = :n",
                    ExpressionAttributeValues={":n": 8},
                )
            return real(**kwargs)

        return client_doubles_first

    def test_each_created_clone_is_raised_with_its_grant_frozen(self, mock_dynamodb) -> None:
        table = _moto_table()
        _put_quota_shard(table, 0, tk=1_000_000, shard_count=4, b_rpd_gc=1)
        with patch.object(table.meta.client, "transact_write_items", side_effect=self._race(table)):
            assert propagate_shard_count(table, _doubling_record(table, 2), TUE_1400) == 2
        for shard in (2, 3):
            clone = _must(table, shard)
            assert clone["shard_count"] == 8
            assert clone["b_rpd_gc"] == 4, "the current grant keeps its size"
            assert clone["b_rpd_tk"] == 250_000
        assert _must(table, 0)["shard_count"] == 8, "shard 0 is never written by the repair"

    def test_no_lag_reads_once_and_writes_nothing(self, mock_dynamodb) -> None:
        table = _moto_table()
        _put_quota_shard(table, 0, tk=1_000_000, shard_count=4, b_rpd_gc=1)
        with patch.object(table, "update_item", wraps=table.update_item) as update:
            propagate_shard_count(table, _doubling_record(table, 2), TUE_1400)
        # Path 1's attempt on the missing shard 1, and no repair write.
        assert update.call_count == 1
        assert _must(table, 2)["shard_count"] == 4

    def test_a_failed_repair_is_logged_and_swallowed(self, mock_dynamodb, capsys) -> None:
        table = _moto_table()
        _put_quota_shard(table, 0, tk=1_000_000, shard_count=4, b_rpd_gc=1)
        real_get = table.get_item

        def repair_read_fails(**kwargs):
            if "ProjectionExpression" in kwargs:
                raise ClientError(
                    {"Error": {"Code": "InternalServerError", "Message": "no"}}, "GetItem"
                )
            return real_get(**kwargs)

        with patch.object(table, "get_item", side_effect=repair_read_fails):
            assert propagate_shard_count(table, _doubling_record(table, 2), TUE_1400) == 2
        (warning,) = [
            e for e in _logged(capsys) if e["message"].startswith("Quota clone count repair")
        ]
        assert warning["error_code"] == "InternalServerError"
        assert "entity_id" not in warning

    def test_a_connection_error_on_the_read_is_logged_and_swallowed(
        self, mock_dynamodb, capsys
    ) -> None:
        """R19: a ``BotoCoreError`` is not a ``ClientError``; it must not escape
        ``propagate_shard_count`` and fail the stream batch."""
        table = _moto_table()
        _put_quota_shard(table, 0, tk=1_000_000, shard_count=4, b_rpd_gc=1)
        real_get = table.get_item

        def repair_read_drops(**kwargs):
            if "ProjectionExpression" in kwargs:
                raise EndpointConnectionError(endpoint_url="https://dynamodb.invalid")
            return real_get(**kwargs)

        with patch.object(table, "get_item", side_effect=repair_read_drops):
            assert propagate_shard_count(table, _doubling_record(table, 2), TUE_1400) == 2
        (warning,) = [
            e for e in _logged(capsys) if e["message"].startswith("Quota clone count repair")
        ]
        assert warning["error_type"] == "EndpointConnectionError"
        assert warning["resource"] == MOVE_RESOURCE
        assert warning["shard"] == 0
        assert "entity_id" not in warning
        assert MOVE_ENTITY not in str(warning)

    def test_a_connection_error_on_a_clone_write_is_logged_and_swallowed(
        self, mock_dynamodb, capsys
    ) -> None:
        table = _moto_table()
        _put_quota_shard(table, 0, tk=1_000_000, shard_count=4, b_rpd_gc=1)
        real_update = table.update_item

        def clone_write_drops(**kwargs):
            if kwargs["Key"]["PK"].endswith("#2"):
                raise EndpointConnectionError(endpoint_url="https://dynamodb.invalid")
            return real_update(**kwargs)

        with patch.object(table.meta.client, "transact_write_items", side_effect=self._race(table)):
            with patch.object(table, "update_item", side_effect=clone_write_drops):
                assert propagate_shard_count(table, _doubling_record(table, 2), TUE_1400) == 2
        (warning,) = [
            e for e in _logged(capsys) if e["message"].startswith("Quota clone count repair")
        ]
        assert warning["shard"] == 2
        assert warning["error_type"] == "EndpointConnectionError"
        assert "entity_id" not in warning
        assert _must(table, 2)["shard_count"] == 4, "the failed write left the clone alone"
        clone_3 = _must(table, 3)
        assert clone_3["shard_count"] == 8, "one clone's failure skips only that clone"
        assert clone_3["b_rpd_gc"] == 4

    def test_a_throttled_clone_write_is_logged_and_swallowed(self, mock_dynamodb, capsys) -> None:
        table = _moto_table()
        _put_quota_shard(table, 0, tk=1_000_000, shard_count=4, b_rpd_gc=1)
        real_update = table.update_item

        def clone_write_throttled(**kwargs):
            if kwargs["Key"]["PK"].endswith("#2"):
                raise ClientError(
                    {"Error": {"Code": "ProvisionedThroughputExceededException"}},
                    "UpdateItem",
                )
            return real_update(**kwargs)

        with patch.object(table.meta.client, "transact_write_items", side_effect=self._race(table)):
            with patch.object(table, "update_item", side_effect=clone_write_throttled):
                assert propagate_shard_count(table, _doubling_record(table, 2), TUE_1400) == 2
        (warning,) = [
            e for e in _logged(capsys) if e["message"].startswith("Quota clone count repair")
        ]
        assert warning["shard"] == 2
        assert warning["error_code"] == "ProvisionedThroughputExceededException"
        assert "entity_id" not in warning
        assert _must(table, 2)["shard_count"] == 4, "the failed write left the clone alone"
        assert _must(table, 3)["shard_count"] == 8, "one clone's failure skips only that clone"

    def test_a_clone_already_raised_is_left_alone(self, mock_dynamodb) -> None:
        table = _moto_table()
        _put_quota_shard(table, 0, tk=1_000_000, shard_count=4, b_rpd_gc=1)
        raced = self._race(table)

        def raise_clone_too(**kwargs):
            result = raced(**kwargs)
            put = kwargs["TransactItems"][0]["Put"]["Item"]
            table.update_item(
                Key={"PK": put["PK"], "SK": "#STATE"},
                UpdateExpression="SET shard_count = :n",
                ExpressionAttributeValues={":n": 16},
            )
            return result

        with patch.object(table.meta.client, "transact_write_items", side_effect=raise_clone_too):
            propagate_shard_count(table, _doubling_record(table, 2), TUE_1400)
        clone = _must(table, 2)
        assert clone["shard_count"] == 16
        assert clone["b_rpd_gc"] == 4


class TestNoReopeningAboveTheCeiling:
    """#679: the aggregator must not re-open the fast path over a balance above its ceiling.

    A credit above the ceiling stamps ``vu = 0`` so the next acquire takes the
    client slow path, which clamps. The aggregator skips a quota between its
    edges (no accrual rate, ADR-137); if it re-stamped ``vu`` to the next
    boundary while resetting another quota on the item, the fast path would
    spend the first one's excess. The other quota forces the write: since
    ADR-156 (#821) a dripping limit's refill no longer does.
    """

    def _calendar(self, quota_tk: int) -> dict:
        return _sched_record(
            limits={
                # Due its 14:00 reset, so this pass writes it.
                "f": _day_quota(),
                "q": {"tk": quota_tk, "cp": 100_000, "ra": 0, "rp": 1_000, "tc": 10_000},
            },
            rf_ms=TUE_1400 - 60_000,
            rsched=DAILY_RESET_COMPACT,
            limit_rsched={"f": DAILY_1400_RESET_COMPACT},
            vu_ms=0,
        )

    def _session(self, session_tk: int) -> dict:
        return _session_record(
            rf_ms=WS + 30_000,
            limits={"f": _day_quota(), "session": _session_limit(tk=session_tk, wa=WS)},
            limit_rsched={"f": RESET_0801_COMPACT},
            vu_ms=0,
        )

    @staticmethod
    def _restamped(record: dict, now_ms: int) -> bool:
        table = MagicMock()
        state = next(iter(aggregate_bucket_states([record]).values()))
        assert try_refill_bucket(table, state, now_ms=now_ms) is True  # `f` is reset
        return ":new_vu" in table.update_item.call_args.kwargs["ExpressionAttributeValues"]

    def test_a_calendar_quota_above_its_ceiling_keeps_the_gate_shut(self) -> None:
        assert self._restamped(self._calendar(quota_tk=590_000), TUE_1400) is False

    def test_a_calendar_quota_within_its_ceiling_reopens_the_gate(self) -> None:
        """Control: the same pass re-stamps ``vu`` when nothing is over its ceiling."""
        assert self._restamped(self._calendar(quota_tk=90_000), TUE_1400) is True

    def test_a_session_quota_above_its_ceiling_keeps_the_gate_shut(self) -> None:
        assert self._restamped(self._session(session_tk=SESSION_CP * 5), WS + 120_000) is False

    def test_a_session_quota_within_its_ceiling_reopens_the_gate(self) -> None:
        assert self._restamped(self._session(session_tk=SESSION_CP // 2), WS + 120_000) is True

    @staticmethod
    def _on_a_real_table(record: dict, credit_milli: int | None) -> tuple[bool, dict]:
        """Put the record's image, optionally credit the quota after it was captured, refill."""
        import boto3

        client = boto3.client("dynamodb", region_name="us-east-1")
        client.create_table(
            TableName="t681",
            KeySchema=[
                {"AttributeName": "PK", "KeyType": "HASH"},
                {"AttributeName": "SK", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "PK", "AttributeType": "S"},
                {"AttributeName": "SK", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        image = record["dynamodb"]["NewImage"]
        client.put_item(TableName="t681", Item=image)
        state = next(iter(aggregate_bucket_states([record]).values()))
        if credit_milli is not None:
            # The lease's credit lands after the image; its `vu = 0` changes nothing.
            client.update_item(
                TableName="t681",
                Key={"PK": image["PK"], "SK": image["SK"]},
                UpdateExpression="ADD #tk :c SET #vu = :zero",
                ExpressionAttributeNames={"#tk": "b_q_tk", "#vu": "vu"},
                ExpressionAttributeValues={":c": {"N": str(credit_milli)}, ":zero": {"N": "0"}},
            )
        table = boto3.resource("dynamodb", region_name="us-east-1").Table("t681")
        wrote = try_refill_bucket(table, state, now_ms=TUE_1400)
        item = client.get_item(TableName="t681", Key={"PK": image["PK"], "SK": image["SK"]})
        return wrote, item["Item"]

    def test_a_credit_landing_after_the_image_keeps_the_gate_shut(self, mock_dynamodb) -> None:
        """The race the `vu` pin cannot see: `vu` was already 0, the credit wrote 0 again."""
        wrote, item = self._on_a_real_table(self._calendar(quota_tk=90_000), credit_milli=500_000)
        assert wrote is False  # skipped as a lost race
        assert item["vu"] == {"N": "0"}
        assert item["b_q_tk"] == {"N": "590000"}  # left for the client slow pass to clamp

    def test_without_a_credit_the_real_item_is_reopened(self, mock_dynamodb) -> None:
        """Control on the same table: the pin passes and `vu` moves to the next reset."""
        wrote, item = self._on_a_real_table(self._calendar(quota_tk=90_000), credit_milli=None)
        assert wrote is True
        assert int(item["vu"]["N"]) > TUE_1400


class TestAggregatorKeepsTopUps:
    """ADR-149: the aggregator reads ``b_{name}_tu``, keeps it in a quota's
    ceiling, removes it with a reset or roll, and never clones it."""

    def test_parse_bucket_record_reads_tu(self) -> None:
        record = TestNewBucketPKParsing()._make_new_pk_record(limits={"rpd": (0, 1000)})
        record["dynamodb"]["NewImage"]["b_rpd_tu"] = {"N": "3000"}
        parsed = _parse_bucket_record(record)
        assert parsed is not None
        assert parsed.limits["rpd"].topped_up_milli == 3000

    def test_a_reset_removes_the_top_up(self) -> None:
        table = MagicMock()
        state = _quota_state(reset_sched=DAILY_RESET)
        state.limits["rpd"].topped_up_milli = 5_000
        assert try_refill_bucket(table, state, now_ms=WED_0030) is True
        kwargs = table.update_item.call_args.kwargs
        assert kwargs["UpdateExpression"].endswith(" REMOVE #tq0")
        assert kwargs["ExpressionAttributeNames"]["#tq0"] == "b_rpd_tu"

    def test_a_reset_without_a_top_up_removes_nothing(self) -> None:
        table = MagicMock()
        state = _quota_state(reset_sched=DAILY_RESET)
        assert try_refill_bucket(table, state, now_ms=WED_0030) is True
        assert "REMOVE" not in table.update_item.call_args.kwargs["UpdateExpression"]

    def test_a_purchase_above_the_grant_is_not_held_over_the_ceiling(self) -> None:
        """An expired `vu` is re-stamped only while every quota sits within its
        ceiling (#679); a purchase lifts that ceiling by `tu`. Another quota's
        00:30 reset forces the write (a drip top-up did before ADR-156, #821)."""
        table = MagicMock()
        state = _quota_state(reset_sched=DAILY_RESET, rf_ms=WED_0030 - 60_000)
        state.vu_ms = WED_0030 - 1
        state.limits["rpd"].tk_milli = 12_000_000  # 2,000 above C // 1
        state.limits["tpd"] = LimitRefillInfo(
            tc_delta=0,
            tk_milli=0,
            cp_milli=1_000_000,
            ra_milli=0,
            rp_ms=1_000,
            reset_sched=(ScheduleEntry.reset(cron="30 0 * * *", tz="America/New_York"),),
        )
        assert try_refill_bucket(table, state, now_ms=WED_0030) is True
        assert ":new_vu" not in table.update_item.call_args.kwargs["ExpressionAttributeValues"]
        state.limits["rpd"].topped_up_milli = 2_000_000
        assert try_refill_bucket(table, state, now_ms=WED_0030) is True
        values = table.update_item.call_args.kwargs["ExpressionAttributeValues"]
        assert values[":vq0"] == 12_000_000

    def test_a_clone_does_not_copy_the_top_up(self, mock_dynamodb) -> None:
        table = _moto_table()
        _put_quota_shard(table, 0, tk=1_300_000, shard_count=2, b_rpd_gc=1, b_rpd_tu=300_000)
        assert propagate_shard_count(table, _doubling_record(table, 1), TUE_1400) == 1
        clone = _must(table, 1)
        assert "b_rpd_tu" not in clone
        assert clone["b_rpd_tk"] == 500_000, "a move of at most one share"
        assert _must(table, 0)["b_rpd_tu"] == 300_000, "the purchase stays with its shard"
