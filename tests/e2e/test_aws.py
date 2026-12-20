"""End-to-end integration tests against real AWS.

These tests run against actual AWS services and validate:
- Full CloudFormation stack lifecycle
- Lambda aggregator processing
- CloudWatch alarm states
- DLQ monitoring

IMPORTANT: These tests require:
1. Valid AWS credentials with permissions for:
   - CloudFormation (create/delete stacks)
   - DynamoDB (full access)
   - Lambda (create/update/delete)
   - CloudWatch (describe alarms, get metrics)
   - SQS (receive messages)
   - IAM (create roles)
2. The --run-aws pytest flag

To run:
    pytest tests/e2e/test_aws.py --run-aws -v

WARNING: These tests create real AWS resources and may incur charges.
Resources are cleaned up after tests, but verify via AWS Console.
"""

import asyncio
import contextlib
import time
import warnings
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio

from tests.fixtures.balances import balance_milli, stored_fill_instant
from tests.fixtures.names import IAM_NAME_FORMAT, PERMISSION_BOUNDARY, iam_name
from zae_limiter import Limit, RateLimiter, Repository, ScheduleEntry, StackOptions
from zae_limiter.models import BucketState
from zae_limiter.schema import WCU_LIMIT_NAME

pytestmark = [pytest.mark.aws, pytest.mark.e2e]

# Additional markers for test filtering:
# - slow: Tests with significant wait times (>30s sleeps)
# - monitoring: Tests that verify CloudWatch alarms, metrics, DLQ
# - snapshots: Tests that verify usage snapshot creation
#
# Usage:
#   pytest tests/e2e/test_aws.py --run-aws -v                    # Run all
#   pytest tests/e2e/test_aws.py --run-aws -v -m "not slow"      # Skip slow tests
#   pytest tests/e2e/test_aws.py --run-aws -v -m "not monitoring"  # Skip monitoring tests


# AWS-specific fixtures that don't depend on localstack_endpoint


@pytest.fixture
def aws_cloudwatch_client():
    """CloudWatch client for real AWS."""
    import boto3

    return boto3.client("cloudwatch", region_name="us-east-1")


@pytest.fixture
def aws_sqs_client():
    """SQS client for real AWS."""
    import boto3

    return boto3.client("sqs", region_name="us-east-1")


@pytest.fixture
def aws_lambda_client():
    """Lambda client for real AWS."""
    import boto3

    return boto3.client("lambda", region_name="us-east-1")


class TestE2EAWSFullWorkflow:
    """E2E tests against real AWS."""

    @pytest_asyncio.fixture(scope="class", loop_scope="class")
    async def aws_limiter(self, unique_name_class):
        """
        Create RateLimiter with full stack on real AWS.

        Uses unique name for isolation. Class-scoped to share stack across tests.
        """
        stack_options = StackOptions(
            enable_aggregator=True,
            enable_alarms=True,
            snapshot_windows="hourly",
            usage_retention_days=1,  # Minimum for cost
            lambda_timeout=60,
            lambda_memory=256,
            permission_boundary=PERMISSION_BOUNDARY,
            role_name_format=IAM_NAME_FORMAT,
            policy_name_format=IAM_NAME_FORMAT,
        )

        repo = await (
            Repository.builder()
            .stack(unique_name_class)
            .region("us-east-1")
            .stack_options(stack_options)
            .build()
        )
        limiter = RateLimiter(repository=repo)

        yield limiter

        # Clean up stack after test completes
        await repo.delete_stack()

    @pytest.mark.asyncio(loop_scope="class")
    async def test_complete_aws_workflow(self, aws_limiter):
        """
        Complete E2E workflow on real AWS.

        Steps:
        1. Create hierarchical entities
        2. Set and use rate limits
        3. Wait for aggregator processing
        4. Verify operations complete successfully
        """
        # Create entities
        await aws_limiter.create_entity("aws-parent", name="AWS Parent Org")
        await aws_limiter.create_entity(
            "aws-child",
            name="AWS Child Key",
            parent_id="aws-parent",
            cascade=True,
        )

        # Per day, not per minute: 100/min refills ~1.7 tokens a second, more than
        # five acquires with half-second sleeps consume on real AWS, so the bucket
        # read full again (`assert 100 < 100`). 100/day refills ~0.001 a second.
        limits = [Limit.per_day("rpd", 100)]
        await aws_limiter.set_limits("aws-parent", limits)

        # Use rate limiting
        for _ in range(5):
            async with aws_limiter.acquire(
                entity_id="aws-child",
                resource="api",
                limits=limits,
                consume={"rpd": 1},
            ):
                await asyncio.sleep(0.5)  # Small delay

        # Verify available tokens: 5 consumed, refill under one token
        available = await aws_limiter.available(
            entity_id="aws-child",
            resource="api",
            limits=limits,
        )
        assert 95 <= available["rpd"] <= 96, available

    @pytest.mark.asyncio(loop_scope="class")
    async def test_role_has_permission_boundary(self, aws_limiter, unique_name_class):
        """Verify the Lambda role was created with permission boundary and custom name."""
        import boto3

        iam = boto3.client("iam", region_name="us-east-1")

        # IAM_NAME_FORMAT produces iam_name(f"{name}-aggr")
        # The {} is replaced with the component name: {name}-aggr (ADR-116)
        expected_role_name = iam_name(f"{unique_name_class}-aggr")

        role = iam.get_role(RoleName=expected_role_name)

        assert role["Role"]["RoleName"] == expected_role_name
        assert role["Role"]["PermissionsBoundary"]["PermissionsBoundaryArn"] == (
            PERMISSION_BOUNDARY
        )

    @pytest.mark.asyncio(loop_scope="class")
    @pytest.mark.slow
    @pytest.mark.monitoring
    async def test_cloudwatch_alarm_states(
        self, aws_limiter, aws_cloudwatch_client, unique_name_class
    ):
        """
        Verify CloudWatch alarms are in expected states.

        After normal operation, all alarms should be in OK or INSUFFICIENT_DATA state.
        """
        # Do some normal operations first
        await aws_limiter.create_entity("alarm-test-user")
        limits = [Limit.per_minute("rpm", 100)]

        async with aws_limiter.acquire(
            entity_id="alarm-test-user",
            resource="api",
            limits=limits,
            consume={"rpm": 1},
        ):
            pass

        # Wait for CloudWatch to stabilize
        await asyncio.sleep(60)

        # Check alarm states - alarm names are based on stack name pattern
        stack_name = unique_name_class
        alarm_name_prefix = stack_name

        response = aws_cloudwatch_client.describe_alarms(
            AlarmNamePrefix=alarm_name_prefix,
            AlarmTypes=["MetricAlarm"],
        )

        alarms = response.get("MetricAlarms", [])

        # Verify alarms exist (at least some should be created)
        if alarms:
            # Check states (should be OK or INSUFFICIENT_DATA, not ALARM)
            for alarm in alarms:
                state = alarm["StateValue"]
                assert state in ["OK", "INSUFFICIENT_DATA"], (
                    f"Alarm {alarm['AlarmName']} in unexpected state: {state}"
                )

    @pytest.mark.asyncio(loop_scope="class")
    @pytest.mark.slow
    @pytest.mark.monitoring
    async def test_dlq_is_empty(self, aws_limiter, aws_sqs_client, unique_name_class):
        """
        Verify Dead Letter Queue has no messages after normal operation.

        A non-empty DLQ indicates Lambda processing failures.
        """
        # Do some operations
        await aws_limiter.create_entity("dlq-test-user")
        limits = [Limit.per_minute("rpm", 100)]

        for _ in range(3):
            async with aws_limiter.acquire(
                entity_id="dlq-test-user",
                resource="api",
                limits=limits,
                consume={"rpm": 1},
            ):
                pass

        # Wait for stream processing
        await asyncio.sleep(30)

        # Get DLQ URL
        dlq_name = f"{unique_name_class}-aggregator-dlq"
        try:
            response = aws_sqs_client.get_queue_url(QueueName=dlq_name)
            dlq_url = response["QueueUrl"]

            # Check for messages
            msg_response = aws_sqs_client.receive_message(
                QueueUrl=dlq_url,
                MaxNumberOfMessages=1,
                WaitTimeSeconds=5,
            )

            messages = msg_response.get("Messages", [])
            assert len(messages) == 0, f"DLQ has {len(messages)} messages"
        except aws_sqs_client.exceptions.QueueDoesNotExist:
            # Queue might not exist if aggregator disabled
            pass

    @pytest.mark.asyncio(loop_scope="class")
    @pytest.mark.slow
    @pytest.mark.monitoring
    async def test_lambda_metrics(self, aws_limiter, aws_cloudwatch_client, unique_name_class):
        """
        Query Lambda metrics to verify aggregator is working.

        Checks:
        - Invocations > 0 (Lambda is being triggered)
        - Errors = 0 (no failures)
        """
        # Generate traffic to trigger Lambda
        await aws_limiter.create_entity("metrics-test-user")
        limits = [Limit.per_minute("rpm", 100)]

        for _ in range(10):
            async with aws_limiter.acquire(
                entity_id="metrics-test-user",
                resource="api",
                limits=limits,
                consume={"rpm": 1},
            ):
                pass

        # Wait for Lambda invocations and metrics
        await asyncio.sleep(120)  # CloudWatch metrics have delay

        function_name = f"{unique_name_class}-aggregator"
        end_time = datetime.now(UTC)
        start_time_epoch = time.time() - 300  # Last 5 minutes
        start_time = datetime.fromtimestamp(start_time_epoch, tz=UTC)

        # Query Invocations metric
        response = aws_cloudwatch_client.get_metric_statistics(
            Namespace="AWS/Lambda",
            MetricName="Invocations",
            Dimensions=[
                {"Name": "FunctionName", "Value": function_name},
            ],
            StartTime=start_time,
            EndTime=end_time,
            Period=60,
            Statistics=["Sum"],
        )

        datapoints = response.get("Datapoints", [])
        if datapoints:
            total_invocations = sum(dp["Sum"] for dp in datapoints)
            assert total_invocations > 0, "Lambda should have been invoked"

        # Query Errors metric
        response = aws_cloudwatch_client.get_metric_statistics(
            Namespace="AWS/Lambda",
            MetricName="Errors",
            Dimensions=[
                {"Name": "FunctionName", "Value": function_name},
            ],
            StartTime=start_time,
            EndTime=end_time,
            Period=60,
            Statistics=["Sum"],
        )

        datapoints = response.get("Datapoints", [])
        if datapoints:
            total_errors = sum(dp["Sum"] for dp in datapoints)
            assert total_errors == 0, f"Lambda had {total_errors} errors"


class TestE2EAWSUsageSnapshots:
    """Tests for usage snapshot verification on real AWS."""

    @pytest_asyncio.fixture(scope="class", loop_scope="class")
    async def aws_limiter_with_snapshots(self, unique_name_class):
        """Create RateLimiter configured for snapshot testing. Class-scoped to share stack."""
        stack_options = StackOptions(
            enable_aggregator=True,
            enable_alarms=False,  # Faster for snapshot tests
            snapshot_windows="hourly,daily",
            usage_retention_days=1,
            permission_boundary=PERMISSION_BOUNDARY,
            role_name_format=IAM_NAME_FORMAT,
            policy_name_format=IAM_NAME_FORMAT,
        )

        repo = await (
            Repository.builder()
            .stack(unique_name_class)
            .region("us-east-1")
            .stack_options(stack_options)
            .build()
        )
        limiter = RateLimiter(repository=repo)

        yield limiter

        await repo.delete_stack()

    @pytest.mark.asyncio(loop_scope="class")
    @pytest.mark.slow
    @pytest.mark.snapshots
    async def test_usage_snapshots_created(
        self,
        aws_limiter_with_snapshots,
        aws_cloudwatch_client,
        aws_lambda_client,
        unique_name_class,
    ):
        """
        Verify Lambda aggregator creates usage snapshots.

        This test:
        1. Creates the bucket, then keeps consuming tokens (DynamoDB stream events)
        2. Polls DynamoDB for usage records between writes (90s timeout)
        3. On timeout, checks Lambda invocations for diagnostics
        4. Validates snapshot structure
        """
        from tests.fixtures.polling import (
            check_lambda_invocations,
            poll_for_snapshots,
            wait_for_event_source_mapping,
        )

        # Wait for Event Source Mapping to be enabled before generating traffic
        # The ESM may still be in "Creating" or "Enabling" state after stack creation
        function_name = f"{unique_name_class}-aggregator"
        esm_enabled = await wait_for_event_source_mapping(
            aws_lambda_client,
            function_name,
            max_seconds=60,
        )

        assert esm_enabled, (
            f"Event Source Mapping for {function_name} did not become enabled within 60s"
        )

        # Use unique entity per test run to avoid conflicts with shared stack
        import uuid

        entity_id = f"snapshot-test-{uuid.uuid4().hex[:8]}"
        await aws_limiter_with_snapshots.create_entity(entity_id)

        # Use limits designed for reliable snapshot capture in tests.
        #
        # IMPORTANT: See issue #179 for a known design limitation with high TPM limits.
        #
        # Key insight: DynamoDB stream records capture OldImage (before write) and
        # NewImage (after write). The aggregator calculates:
        #   tokens_delta = old_tokens - new_tokens = consumed - refilled_since_last_read
        #
        # If refill >= consumed during the operation's round-trip time, delta <= 0
        # and the record is skipped. With realistic 10M TPM and ~100ms latency:
        #   refill = 100ms * (10M / 60000ms) = 16,667 tokens
        #   Need to consume >> 16,667 tokens per operation for positive delta.
        #
        # For testing, we use lower TPM (100K) so smaller consumption values work:
        #   refill = 100ms * (100K / 60000ms) = 167 tokens
        #   Consuming 1,000 tokens ensures positive delta: 1000 - 167 = 833 (captured!)
        #
        # Note: This is a known limitation (#179). The snapshot feature does not reliably
        # capture usage when refill_rate > consumption_rate / operation_latency.
        # A proposed fix is to track gross consumption in a separate counter.
        limits = [
            Limit.per_minute("rpm", 10000),  # 10K requests per minute
            Limit.per_minute("tpm", 100_000),  # 100K TPM for reliable test capture
        ]

        async def consume_once() -> None:
            async with aws_limiter_with_snapshots.acquire(
                entity_id=entity_id,
                resource="api",
                limits=limits,
                consume={"rpm": 1, "tpm": 1000},  # 1K tokens >> 167 refill per 100ms
            ):
                pass

        # The ESM filter only captures MODIFY events on bucket records, so create the
        # bucket first (INSERT); every later acquire is a MODIFY that triggers the Lambda.
        await consume_once()

        # Write before every poll rather than in one burst: the ESM can report Enabled
        # 20s or more before it reads the stream, and it starts at LATEST, so a burst
        # that lands in that window is never delivered however long we wait (#249).
        try:
            items = await poll_for_snapshots(
                aws_limiter_with_snapshots,
                entity_id=entity_id,
                max_seconds=90,
                initial_interval=5.0,
                max_interval=5.0,
                generate_traffic=consume_once,
            )
        except TimeoutError:
            # Diagnostic: Check Lambda invocations to help debug the failure
            # Note: CloudWatch metrics have 1-2 minute delay, so check last 5 minutes
            invocations = check_lambda_invocations(
                aws_cloudwatch_client,
                function_name,
                lookback_seconds=300,
            )
            if invocations == -1:
                invocations_msg = "CloudWatch metrics unavailable"
            else:
                invocations_msg = str(invocations)
            pytest.fail(
                f"No usage snapshots found after 90s. "
                f"Lambda {function_name} invocations in last 5 min: {invocations_msg}. "
                f"Check DynamoDB Streams configuration and Lambda logs."
            )

        # Should have at least hourly snapshot
        assert len(items) > 0, "No usage snapshots found"

        # Validate snapshot structure (flat schema per issue #168)
        for item in items:
            # Snapshots use a flat schema (not nested data.M) for atomic upserts
            assert "window" in item, "Snapshot should have window"
            assert "resource" in item, "Snapshot should have resource"
            assert "total_events" in item, "Snapshot should have total_events"


class TestE2EAWSRateLimiting:
    """Additional rate limiting tests for real AWS."""

    @pytest_asyncio.fixture(scope="class", loop_scope="class")
    async def aws_limiter_minimal(self, unique_name_class):
        """Create RateLimiter with minimal stack for faster tests. Class-scoped to share stack."""
        stack_options = StackOptions(
            enable_aggregator=False,
            enable_alarms=False,
            usage_retention_days=1,
            permission_boundary=PERMISSION_BOUNDARY,
            role_name_format=IAM_NAME_FORMAT,
            policy_name_format=IAM_NAME_FORMAT,
        )

        repo = await (
            Repository.builder()
            .stack(unique_name_class)
            .region("us-east-1")
            .stack_options(stack_options)
            .build()
        )
        limiter = RateLimiter(repository=repo)

        yield limiter

        await repo.delete_stack()

    @pytest.mark.asyncio(loop_scope="class")
    async def test_high_throughput_operations(self, aws_limiter_minimal):
        """
        Test high throughput rate limiting operations.

        Verifies the system handles rapid sequential operations correctly.
        """
        await aws_limiter_minimal.create_entity("throughput-user")

        # Per day, not per minute: 1000/min refills ~16.7 tokens a second, more than
        # 50 sequential round trips to DynamoDB consume, so the bucket read full
        # again (`1000 < 1000`). 1000/day refills ~0.01 a second.
        limits = [Limit.per_day("rpd", 1000)]

        # Rapid operations
        for _ in range(50):
            async with aws_limiter_minimal.acquire(
                entity_id="throughput-user",
                resource="api",
                limits=limits,
                consume={"rpd": 1},
            ):
                pass

        available = await aws_limiter_minimal.available(
            entity_id="throughput-user",
            resource="api",
            limits=limits,
        )
        # 50 consumed; allow a token of refill over the test's runtime
        assert 950 <= available["rpd"] <= 951, available

    @pytest.mark.asyncio(loop_scope="class")
    async def test_multiple_resources(self, aws_limiter_minimal):
        """
        Test rate limiting across multiple resources.

        Each resource should have independent limits.
        """
        await aws_limiter_minimal.create_entity("multi-resource-user")

        limits = [Limit.per_minute("rpm", 100)]

        # Consume on different resources
        async with aws_limiter_minimal.acquire(
            entity_id="multi-resource-user",
            resource="gpt-3.5-turbo",
            limits=limits,
            consume={"rpm": 10},
        ):
            pass

        async with aws_limiter_minimal.acquire(
            entity_id="multi-resource-user",
            resource="gpt-4",
            limits=limits,
            consume={"rpm": 20},
        ):
            pass

        # Verify independent limits
        # Note: With 100 rpm, refill rate is ~1.67 tokens/second
        # Allow tolerance for refill during network round trips
        gpt35_available = await aws_limiter_minimal.available(
            entity_id="multi-resource-user",
            resource="gpt-3.5-turbo",
            limits=limits,
        )
        gpt4_available = await aws_limiter_minimal.available(
            entity_id="multi-resource-user",
            resource="gpt-4",
            limits=limits,
        )

        # Each resource should have consumed tokens independently
        assert gpt35_available["rpm"] < 100, "gpt-3.5-turbo should have consumed tokens"
        assert gpt4_available["rpm"] < 100, "gpt-4 should have consumed tokens"
        # gpt-4 consumed more (20 vs 10), so should have fewer available
        # But with refill, we can only reliably check they're both under the limit
        assert gpt35_available["rpm"] <= 95, "gpt-3.5-turbo should have consumed at least 5 tokens"
        assert gpt4_available["rpm"] <= 90, "gpt-4 should have consumed at least 10 tokens"


class TestE2EAWSXRayTracingEnabled:
    """Tests for X-Ray tracing when enabled."""

    @pytest.fixture
    def aws_xray_client(self):
        """X-Ray client for real AWS."""
        import boto3

        return boto3.client("xray", region_name="us-east-1")

    @pytest_asyncio.fixture(scope="class", loop_scope="class")
    async def aws_limiter_with_tracing(self, unique_name_class):
        """Create RateLimiter with X-Ray tracing enabled. Class-scoped to share stack."""
        stack_options = StackOptions(
            enable_aggregator=True,
            enable_tracing=True,
            enable_alarms=False,  # Faster for tracing tests
            usage_retention_days=1,
            permission_boundary=PERMISSION_BOUNDARY,
            role_name_format=IAM_NAME_FORMAT,
            policy_name_format=IAM_NAME_FORMAT,
        )

        repo = await (
            Repository.builder()
            .stack(unique_name_class)
            .region("us-east-1")
            .stack_options(stack_options)
            .build()
        )
        limiter = RateLimiter(repository=repo)

        yield limiter

        await repo.delete_stack()

    @pytest.mark.asyncio(loop_scope="class")
    async def test_lambda_tracing_enabled(
        self, aws_limiter_with_tracing, aws_lambda_client, unique_name_class
    ):
        """
        Verify Lambda function has Active tracing when enabled.

        Checks:
        - TracingConfig.Mode is 'Active'
        """
        function_name = f"{unique_name_class}-aggregator"

        response = aws_lambda_client.get_function_configuration(FunctionName=function_name)

        assert response["TracingConfig"]["Mode"] == "Active", (
            f"Expected TracingConfig.Mode='Active', got '{response['TracingConfig']['Mode']}'"
        )

    @pytest.mark.asyncio(loop_scope="class")
    async def test_iam_role_has_xray_permissions(self, aws_limiter_with_tracing, unique_name_class):
        """
        Verify IAM role has X-Ray permissions when tracing is enabled.

        Checks:
        - XRayAccess policy exists
        - xray:PutTraceSegments permission exists
        - xray:PutTelemetryRecords permission exists
        """
        import boto3

        iam = boto3.client("iam", region_name="us-east-1")
        role_name = iam_name(f"{unique_name_class}-aggr")

        # Get inline policies
        response = iam.list_role_policies(RoleName=role_name)
        policy_names = response.get("PolicyNames", [])

        assert "XRayAccess" in policy_names, (
            f"XRayAccess policy not found. Found policies: {policy_names}"
        )

        # Get policy document
        policy_response = iam.get_role_policy(RoleName=role_name, PolicyName="XRayAccess")
        policy_doc = policy_response["PolicyDocument"]
        statements = policy_doc["Statement"]

        assert len(statements) > 0, "XRayAccess policy should have statements"

        # Verify X-Ray policy structure
        xray_statement = statements[0]
        assert xray_statement.get("Effect") == "Allow", "XRayAccess should have Effect=Allow"
        assert xray_statement.get("Resource") == "*", "X-Ray requires Resource='*'"

        # Verify X-Ray actions
        actions = xray_statement.get("Action", [])
        assert "xray:PutTraceSegments" in actions, "Missing xray:PutTraceSegments"
        assert "xray:PutTelemetryRecords" in actions, "Missing xray:PutTelemetryRecords"

    @pytest.mark.asyncio(loop_scope="class")
    @pytest.mark.slow
    @pytest.mark.xfail(
        reason="Requires X-Ray SDK instrumentation in Lambda (see #194)",
        strict=False,
    )
    async def test_xray_traces_created(
        self, aws_limiter_with_tracing, aws_lambda_client, aws_xray_client, unique_name_class
    ):
        """
        Verify X-Ray traces are created when Lambda is invoked.

        Steps:
        1. Generate rate limiting traffic (triggers Lambda via DynamoDB stream)
        2. Poll X-Ray service for trace data (with retry)
        3. Verify trace structure includes Lambda segment and DynamoDB subsegments

        Note: This test is marked xfail because DynamoDB subsegments require
        aws-xray-sdk instrumentation in the Lambda handler. See issue #194.
        """
        import json
        import uuid
        from datetime import timedelta

        from tests.fixtures.polling import wait_for_event_source_mapping

        function_name = f"{unique_name_class}-aggregator"

        # Wait for Event Source Mapping to be enabled
        esm_enabled = await wait_for_event_source_mapping(
            aws_lambda_client, function_name, max_seconds=60
        )
        assert esm_enabled, f"ESM for {function_name} did not become enabled"

        # Generate traffic to trigger Lambda
        entity_id = f"xray-test-{uuid.uuid4().hex[:8]}"
        await aws_limiter_with_tracing.create_entity(entity_id)

        limits = [Limit.per_minute("rpm", 100)]

        # Phase 1: Create buckets (INSERT events - not captured by ESM filter)
        async with aws_limiter_with_tracing.acquire(
            entity_id=entity_id,
            resource="api",
            limits=limits,
            consume={"rpm": 1},
        ):
            pass

        await asyncio.sleep(5)  # Wait for stream to stabilize

        # Phase 2: Generate MODIFY events (captured by ESM filter, triggers Lambda)
        for _ in range(3):
            async with aws_limiter_with_tracing.acquire(
                entity_id=entity_id,
                resource="api",
                limits=limits,
                consume={"rpm": 1},
            ):
                pass

        # Poll for X-Ray traces with exponential backoff
        # X-Ray traces can take 30-120 seconds to become queryable
        trace_summaries = []
        max_attempts = 12  # 12 attempts * 15s = 180s max wait
        for _attempt in range(max_attempts):
            await asyncio.sleep(15)

            end_time = datetime.now(UTC)
            start_time = end_time - timedelta(minutes=5)

            filter_expr = f'service(id(name: "{function_name}", type: "AWS::Lambda::Function"))'
            response = aws_xray_client.get_trace_summaries(
                StartTime=start_time,
                EndTime=end_time,
                FilterExpression=filter_expr,
            )

            trace_summaries = response.get("TraceSummaries", [])
            if trace_summaries:
                break

        assert len(trace_summaries) > 0, (
            f"No X-Ray traces found for {function_name} after {max_attempts * 15}s. "
            "Ensure Lambda was invoked and X-Ray is properly configured."
        )

        # Get detailed trace data for the first trace
        trace_id = trace_summaries[0]["Id"]
        trace_response = aws_xray_client.batch_get_traces(TraceIds=[trace_id])
        traces = trace_response.get("Traces", [])

        assert len(traces) > 0, f"No trace data for trace ID {trace_id}"

        # Verify trace structure
        trace = traces[0]
        segments = trace.get("Segments", [])
        assert len(segments) > 0, "Trace has no segments"

        # Parse segment documents (they're JSON strings)
        segment_docs = [json.loads(seg["Document"]) for seg in segments]

        # Verify we have a Lambda segment
        lambda_segments = [
            seg for seg in segment_docs if seg.get("origin") == "AWS::Lambda::Function"
        ]
        assert len(lambda_segments) > 0, "No Lambda segment found in trace"

        # Verify Lambda segment has our function name
        lambda_seg = lambda_segments[0]
        assert function_name in lambda_seg.get("name", ""), (
            f"Lambda segment name doesn't match function: {lambda_seg.get('name')}"
        )

        # Collect all subsegments (including nested ones)
        def collect_subsegments(segment):
            """Recursively collect all subsegments."""
            subsegments = []
            for sub in segment.get("subsegments", []):
                subsegments.append(sub)
                subsegments.extend(collect_subsegments(sub))
            return subsegments

        all_subsegments = []
        for seg in segment_docs:
            all_subsegments.extend(collect_subsegments(seg))

        # Verify we have AWS SDK subsegments
        aws_subsegments = [sub for sub in all_subsegments if sub.get("namespace") == "aws"]
        assert len(aws_subsegments) > 0, (
            "No AWS SDK subsegments found - DynamoDB calls should be traced"
        )

        # Verify DynamoDB-specific subsegments exist
        dynamodb_subsegments = [
            sub
            for sub in aws_subsegments
            if "DynamoDB" in sub.get("name", "") or "dynamodb" in sub.get("name", "").lower()
        ]
        subsegment_names = [s.get("name") for s in aws_subsegments]
        assert len(dynamodb_subsegments) > 0, (
            f"No DynamoDB subsegments found. AWS subsegments: {subsegment_names}"
        )


class TestE2EAWSXRayTracingDisabled:
    """Tests for X-Ray tracing when disabled."""

    @pytest_asyncio.fixture(scope="class", loop_scope="class")
    async def aws_limiter_without_tracing(self, unique_name_class):
        """Create RateLimiter with X-Ray tracing disabled (default). Class-scoped to share stack."""
        stack_options = StackOptions(
            enable_aggregator=True,
            enable_tracing=False,  # Explicitly disabled
            enable_alarms=False,
            usage_retention_days=1,
            permission_boundary=PERMISSION_BOUNDARY,
            role_name_format=IAM_NAME_FORMAT,
            policy_name_format=IAM_NAME_FORMAT,
        )

        repo = await (
            Repository.builder()
            .stack(unique_name_class)
            .region("us-east-1")
            .stack_options(stack_options)
            .build()
        )
        limiter = RateLimiter(repository=repo)

        yield limiter

        await repo.delete_stack()

    @pytest.mark.asyncio(loop_scope="class")
    async def test_lambda_tracing_disabled(
        self, aws_limiter_without_tracing, aws_lambda_client, unique_name_class
    ):
        """
        Verify Lambda function has PassThrough tracing when disabled.

        Checks:
        - TracingConfig.Mode is 'PassThrough'
        """
        function_name = f"{unique_name_class}-aggregator"

        response = aws_lambda_client.get_function_configuration(FunctionName=function_name)

        assert response["TracingConfig"]["Mode"] == "PassThrough", (
            f"Expected TracingConfig.Mode='PassThrough', got '{response['TracingConfig']['Mode']}'"
        )

    @pytest.mark.asyncio(loop_scope="class")
    async def test_iam_role_no_xray_permissions_when_disabled(
        self, aws_limiter_without_tracing, unique_name_class
    ):
        """
        Verify IAM role does NOT have X-Ray permissions when tracing is disabled.

        Checks:
        - XRayAccess policy does NOT exist
        """
        import boto3

        iam = boto3.client("iam", region_name="us-east-1")
        role_name = iam_name(f"{unique_name_class}-aggr")

        # Get inline policies
        response = iam.list_role_policies(RoleName=role_name)
        policy_names = response.get("PolicyNames", [])

        assert "XRayAccess" not in policy_names, (
            f"XRayAccess policy should NOT exist when tracing disabled. Found: {policy_names}"
        )


@pytest.mark.rust_calls(speculative_consume=1)
class TestE2EAWSSpeculativeConsume:
    """E2E tests for speculative_consume() against real AWS DynamoDB.

    Validates that DynamoDB condition expressions, ReturnValues=ALL_NEW, and
    ReturnValuesOnConditionCheckFailure=ALL_OLD work correctly on real AWS
    (not emulated). These tests complement the LocalStack integration tests
    in tests/integration/test_repository.py.
    """

    @pytest_asyncio.fixture(scope="class", loop_scope="class")
    async def aws_repo(self, unique_name_class):
        """Repository with minimal stack on real AWS. Class-scoped to share stack."""
        stack_options = StackOptions(
            enable_aggregator=False,
            enable_alarms=False,
            usage_retention_days=1,
            permission_boundary=PERMISSION_BOUNDARY,
            role_name_format=IAM_NAME_FORMAT,
            policy_name_format=IAM_NAME_FORMAT,
        )

        repo = await (
            Repository.builder()
            .stack(unique_name_class)
            .region("us-east-1")
            .stack_options(stack_options)
            .build()
        )
        yield repo

        # The builder created a whole CloudFormation stack, so delete the stack:
        # `delete_table()` dropped only the table and leaked the stack and its
        # IAM resources on every AWS run.
        try:
            await repo.delete_stack()
        except Exception as e:
            warnings.warn(f"Stack cleanup failed: {e}", ResourceWarning, stacklevel=2)
        await repo.close()

    @pytest.mark.asyncio(loop_scope="class")
    async def test_speculative_success_single_limit(self, aws_repo, monkeypatch):
        """Speculative consume succeeds when bucket has enough tokens."""
        repo = aws_repo
        await repo.create_entity("spec-entity-1")

        limit = Limit.per_minute("rpm", 100)
        now_ms = int(time.time() * 1000)
        # Hold the clock: a fill instant's balance moves with it (#821).
        monkeypatch.setattr(repo, "_now_ms", lambda: now_ms)
        state = BucketState.from_limit("spec-entity-1", "api", limit, now_ms)
        put_item = repo.build_composite_create("spec-entity-1", "api", [state], now_ms)
        await repo.transact_write([put_item])

        result = await repo.speculative_consume(
            entity_id="spec-entity-1",
            resource="api",
            consume={"rpm": 1},
        )

        assert result.success is True
        user_buckets = [b for b in result.buckets if b.limit_name != WCU_LIMIT_NAME]
        assert len(user_buckets) == 1
        assert user_buckets[0].entity_id == "spec-entity-1"
        assert user_buckets[0].limit_name == "rpm"
        assert user_buckets[0].tokens_milli == 99_000

    @pytest.mark.asyncio(loop_scope="class")
    async def test_speculative_success_multi_limit(self, aws_repo, monkeypatch):
        """Speculative consume succeeds with multiple limits (AND condition)."""
        repo = aws_repo
        await repo.create_entity("spec-entity-2")

        rpm_limit = Limit.per_minute("rpm", 100)
        tpm_limit = Limit.per_minute("tpm", 10_000)
        now_ms = int(time.time() * 1000)
        # Hold the clock: a fill instant's balance moves with it (#821).
        monkeypatch.setattr(repo, "_now_ms", lambda: now_ms)
        rpm_state = BucketState.from_limit("spec-entity-2", "api", rpm_limit, now_ms)
        tpm_state = BucketState.from_limit("spec-entity-2", "api", tpm_limit, now_ms)
        put_item = repo.build_composite_create(
            "spec-entity-2", "api", [rpm_state, tpm_state], now_ms
        )
        await repo.transact_write([put_item])

        result = await repo.speculative_consume(
            entity_id="spec-entity-2",
            resource="api",
            consume={"rpm": 1, "tpm": 500},
        )

        assert result.success is True
        user_buckets = [b for b in result.buckets if b.limit_name != WCU_LIMIT_NAME]
        assert len(user_buckets) == 2
        bucket_map = {b.limit_name: b for b in user_buckets}
        assert bucket_map["rpm"].tokens_milli == 99_000
        assert bucket_map["tpm"].tokens_milli == 9_500_000

    @pytest.mark.asyncio(loop_scope="class")
    async def test_speculative_success_returns_total_consumed(self, aws_repo):
        """ALL_NEW response includes total_consumed_milli counter."""
        repo = aws_repo
        await repo.create_entity("spec-entity-tc")

        limit = Limit.per_minute("rpm", 100)
        now_ms = int(time.time() * 1000)
        state = BucketState.from_limit("spec-entity-tc", "api", limit, now_ms)
        put_item = repo.build_composite_create("spec-entity-tc", "api", [state], now_ms)
        await repo.transact_write([put_item])

        result1 = await repo.speculative_consume(
            entity_id="spec-entity-tc", resource="api", consume={"rpm": 3}
        )
        assert result1.success is True
        rpm1 = next(b for b in result1.buckets if b.limit_name == "rpm")
        assert rpm1.total_consumed_milli == 3_000

        result2 = await repo.speculative_consume(
            entity_id="spec-entity-tc", resource="api", consume={"rpm": 7}
        )
        assert result2.success is True
        rpm2 = next(b for b in result2.buckets if b.limit_name == "rpm")
        assert rpm2.total_consumed_milli == 10_000

    @pytest.mark.asyncio(loop_scope="class")
    async def test_speculative_failure_insufficient_tokens(self, aws_repo):
        """Condition fails and ALL_OLD returns pre-failure bucket state."""
        repo = aws_repo
        await repo.create_entity("spec-entity-3")

        limit = Limit.per_minute("rpm", 10)
        now_ms = int(time.time() * 1000)
        state = BucketState.from_limit("spec-entity-3", "api", limit, now_ms)
        put_item = repo.build_composite_create("spec-entity-3", "api", [state], now_ms)
        await repo.transact_write([put_item])

        result = await repo.speculative_consume(
            entity_id="spec-entity-3",
            resource="api",
            consume={"rpm": 20},
        )

        assert result.success is False
        assert result.old_buckets is not None
        user_old = [b for b in result.old_buckets if b.limit_name != WCU_LIMIT_NAME]
        assert len(user_old) == 1
        assert user_old[0].limit_name == "rpm"
        assert user_old[0].tokens_milli == 10_000

    @pytest.mark.asyncio(loop_scope="class")
    async def test_speculative_failure_multi_limit_one_exhausted(self, aws_repo):
        """ANY limit failing rejects the whole write (tokens untouched)."""
        repo = aws_repo
        await repo.create_entity("spec-entity-4")

        rpm_limit = Limit.per_minute("rpm", 100)
        tpm_limit = Limit.per_minute("tpm", 5)
        now_ms = int(time.time() * 1000)
        rpm_state = BucketState.from_limit("spec-entity-4", "api", rpm_limit, now_ms)
        tpm_state = BucketState.from_limit("spec-entity-4", "api", tpm_limit, now_ms)
        put_item = repo.build_composite_create(
            "spec-entity-4", "api", [rpm_state, tpm_state], now_ms
        )
        await repo.transact_write([put_item])

        result = await repo.speculative_consume(
            entity_id="spec-entity-4",
            resource="api",
            consume={"rpm": 1, "tpm": 10},
        )

        assert result.success is False
        assert result.old_buckets is not None
        user_old = [b for b in result.old_buckets if b.limit_name != WCU_LIMIT_NAME]
        assert len(user_old) == 2
        bucket_map = {b.limit_name: b for b in user_old}
        assert bucket_map["rpm"].tokens_milli == 100_000
        assert bucket_map["tpm"].tokens_milli == 5_000

    @pytest.mark.asyncio(loop_scope="class")
    async def test_speculative_failure_bucket_missing(self, aws_repo):
        """Missing bucket returns old_buckets=None (no ALL_OLD)."""
        repo = aws_repo
        await repo.create_entity("spec-entity-5")

        result = await repo.speculative_consume(
            entity_id="spec-entity-5",
            resource="api",
            consume={"rpm": 1},
        )

        assert result.success is False
        assert result.old_buckets is None

    @pytest.mark.asyncio(loop_scope="class")
    async def test_speculative_success_returns_cascade_and_parent(self, aws_repo):
        """ALL_NEW includes denormalized cascade and parent_id."""
        repo = aws_repo
        await repo.create_entity("spec-child", parent_id="spec-parent", cascade=True)

        limit = Limit.per_minute("rpm", 100)
        now_ms = int(time.time() * 1000)
        state = BucketState.from_limit("spec-child", "api", limit, now_ms)
        put_item = repo.build_composite_create(
            "spec-child",
            "api",
            [state],
            now_ms,
            cascade=True,
            parent_id="spec-parent",
        )
        await repo.transact_write([put_item])

        result = await repo.speculative_consume(
            entity_id="spec-child",
            resource="api",
            consume={"rpm": 1},
        )

        assert result.success is True
        assert result.cascade is True
        assert result.parent_id == "spec-parent"

    @pytest.mark.asyncio(loop_scope="class")
    async def test_speculative_success_no_cascade(self, aws_repo):
        """ALL_NEW correctly reports cascade=False."""
        repo = aws_repo
        await repo.create_entity("spec-nocascade")

        limit = Limit.per_minute("rpm", 100)
        now_ms = int(time.time() * 1000)
        state = BucketState.from_limit("spec-nocascade", "api", limit, now_ms)
        put_item = repo.build_composite_create(
            "spec-nocascade",
            "api",
            [state],
            now_ms,
            cascade=False,
        )
        await repo.transact_write([put_item])

        result = await repo.speculative_consume(
            entity_id="spec-nocascade",
            resource="api",
            consume={"rpm": 1},
        )

        assert result.success is True
        assert result.cascade is False
        assert result.parent_id is None

    @pytest.mark.asyncio(loop_scope="class")
    async def test_speculative_preserves_bucket_fields(self, aws_repo, monkeypatch):
        """ALL_NEW returns all fields needed for BucketState reconstruction."""
        repo = aws_repo
        await repo.create_entity("spec-fields")

        limit = Limit.per_minute("rpm", 150)
        now_ms = int(time.time() * 1000)
        # Hold the clock: a fill instant's balance moves with it (#821).
        monkeypatch.setattr(repo, "_now_ms", lambda: now_ms)
        state = BucketState.from_limit("spec-fields", "api", limit, now_ms)
        put_item = repo.build_composite_create("spec-fields", "api", [state], now_ms)
        await repo.transact_write([put_item])

        result = await repo.speculative_consume(
            entity_id="spec-fields",
            resource="api",
            consume={"rpm": 5},
        )

        assert result.success is True
        bucket = next(b for b in result.buckets if b.limit_name == "rpm")
        assert bucket.entity_id == "spec-fields"
        assert bucket.resource == "api"
        assert bucket.limit_name == "rpm"
        assert bucket.capacity_milli == 150_000
        assert bucket.refill_amount_milli == 150_000
        assert bucket.refill_period_ms == 60_000
        assert bucket.tokens_milli == 150_000 - 5_000  # capacity - consumed

    @pytest.mark.asyncio(loop_scope="class")
    async def test_speculative_drain_then_fail(self, aws_repo, monkeypatch):
        """Sequential draining until condition fails."""
        repo = aws_repo
        await repo.create_entity("spec-drain")

        limit = Limit.per_minute("rpm", 10)
        now_ms = int(time.time() * 1000)
        # Hold the clock: a fill instant's balance moves with it (#821).
        monkeypatch.setattr(repo, "_now_ms", lambda: now_ms)
        state = BucketState.from_limit("spec-drain", "api", limit, now_ms)
        put_item = repo.build_composite_create("spec-drain", "api", [state], now_ms)
        await repo.transact_write([put_item])

        for expected_remaining in [7_000, 4_000, 1_000]:
            result = await repo.speculative_consume(
                entity_id="spec-drain", resource="api", consume={"rpm": 3}
            )
            assert result.success is True
            rpm_bucket = next(b for b in result.buckets if b.limit_name == "rpm")
            assert rpm_bucket.tokens_milli == expected_remaining

        result = await repo.speculative_consume(
            entity_id="spec-drain", resource="api", consume={"rpm": 3}
        )
        assert result.success is False
        assert result.old_buckets is not None
        rpm_old_bucket = next(b for b in result.old_buckets if b.limit_name == "rpm")
        assert rpm_old_bucket.tokens_milli == 1_000


@pytest.mark.rust_calls(acquire=1)
class TestE2EAWSFillInstants:
    """Exercise conditional writes, refunds, schedules and shard changes on real DynamoDB.

    Freeze the bucket clock for exact balance checks. The request recorder
    observes either SDK, and strong reads verify the resulting table state.
    """

    RESOURCE = "api"
    RPM = Limit.per_minute("rpm", 1_000)

    @pytest_asyncio.fixture(scope="class", loop_scope="class")
    async def fill_repo(self, unique_name_class):
        """A minimal stack: no aggregator, so nothing else writes the buckets."""
        repo = await (
            Repository.builder()
            .stack(unique_name_class)
            .region("us-east-1")
            .enable_aggregator(False)
            .enable_provisioner(False)
            .enable_alarms(False)
            .usage_retention_days(1)
            .permission_boundary(PERMISSION_BOUNDARY)
            .role_name_format(IAM_NAME_FORMAT)
            .policy_name_format(IAM_NAME_FORMAT)
            .build()
        )
        yield repo

        try:
            await repo.delete_stack()
        except Exception as e:
            warnings.warn(f"Stack cleanup failed: {e}", ResourceWarning, stacklevel=2)
        await repo.close()

    @classmethod
    async def _item(cls, repo: Repository, entity_id: str, shard: int = 0) -> dict[str, Any]:
        """The raw bucket item, read strongly consistently."""
        from zae_limiter import schema

        client = await repo._get_client()
        response = await client.get_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(repo._namespace_id, entity_id, cls.RESOURCE, shard)},
                "SK": {"S": schema.sk_state()},
            },
            ConsistentRead=True,
        )
        return dict(response["Item"])

    @staticmethod
    @contextlib.contextmanager
    def _recording(
        limiter: Any, client: Any, calls: list[tuple[str, str | None]]
    ) -> Iterator[None]:
        """Record every data call on ``client``: its name, and its error code or None."""
        from botocore.exceptions import ClientError

        names = (
            "get_item",
            "batch_get_item",
            "query",
            "put_item",
            "update_item",
            "transact_write_items",
        )
        originals = {name: getattr(client, name) for name in names}

        def wrap(name: str) -> Any:
            original = originals[name]

            async def call(*args: Any, **kwargs: Any) -> Any:
                try:
                    response = await original(*args, **kwargs)
                except ClientError as e:
                    calls.append((name, e.response["Error"]["Code"]))
                    raise
                calls.append((name, None))
                return response

            return call

        native = getattr(limiter, "_native_client", None)
        if native is not None:
            native._engine.record_requests(True)
        for name in names:
            setattr(client, name, wrap(name))
        try:
            yield
        finally:
            if native is not None:
                calls.extend(native._engine.record_requests(False))
            for name, original in originals.items():
                setattr(client, name, original)

    @pytest.mark.asyncio(loop_scope="class")
    async def test_a_misprediction_lands_on_the_second_write(
        self, fill_repo, unique_name_class, monkeypatch
    ):
        """The cached image says full, another process made it not full: two
        writes, the first refused, the second admitted, both debits exact."""
        from tests.fixtures.balances import balance_milli, stored_fill_instant
        from zae_limiter import fill_instant, schema

        repo = fill_repo
        entity_id = "fi-miss"
        t0 = int(time.time() * 1000)
        t1 = t0 + 60_000
        monkeypatch.setattr(repo, "_now_ms", lambda: t0)
        await repo.set_limits(entity_id, [self.RPM], resource=self.RESOURCE)
        limiter = RateLimiter(repository=repo)
        # The create: this process keeps the item it wrote as its image (#821).
        async with limiter.acquire(entity_id, self.RESOURCE, consume={"rpm": 1}):
            pass

        # Another process admits one request at T1, after which the bucket is
        # not full; this process's image, from T0, says it is.
        other = await Repository.connect("default", stack=unique_name_class, region="us-east-1")
        try:
            monkeypatch.setattr(other, "_now_ms", lambda: t1)
            async with RateLimiter(repository=other).acquire(
                entity_id, self.RESOURCE, consume={"rpm": 1}
            ):
                pass
        finally:
            await other.close()

        monkeypatch.setattr(repo, "_now_ms", lambda: t1)
        calls: list[tuple[str, str | None]] = []
        with self._recording(limiter, await repo._get_client(), calls):
            async with limiter.acquire(entity_id, self.RESOURCE, consume={"rpm": 1}) as lease:
                pass

        # The full write refused, the not-full write planned from its ALL_OLD
        # admitted; no read (ADR-154).
        assert calls == [
            ("update_item", "ConditionalCheckFailedException"),
            ("update_item", None),
        ]
        assert lease.consumed == {"rpm": 1}
        item = await self._item(repo, entity_id)
        params = fill_instant.ShardParams(1_000_000, 1_000_000, 60_000, 1)
        # The other process's full write at T1, then this process's not-full one.
        assert stored_fill_instant(item, "rpm") == (
            fill_instant.stamp(t1, params) + 2 * fill_instant.span(1000, params)
        )
        assert int(item[schema.bucket_attr("rpm", schema.BUCKET_FIELD_TC)]["N"]) == 3_000
        assert balance_milli(repo, item, "rpm", t1) == 998_000

    @pytest.mark.asyncio(loop_scope="class")
    @pytest.mark.rust_calls(acquire=3, rollback=1)
    @pytest.mark.parametrize(
        "limit",
        [RPM, Limit.quota("rpd", 1_000, cron="0 0 * * *")],
        ids=["rate", "quota"],
    )
    async def test_rollback_is_one_update_without_a_read(
        self, fill_repo: Repository, monkeypatch: pytest.MonkeyPatch, limit: Limit
    ) -> None:
        """Aborting a warm lease returns only its debit in one UpdateItem."""
        repo = fill_repo
        entity_id = f"fi-refund-{limit.name}"
        now = int(time.time() * 1000)
        monkeypatch.setattr(repo, "_now_ms", lambda: now)
        await repo.set_limits(entity_id, [limit], resource=self.RESOURCE)
        limiter = RateLimiter(repository=repo)
        async with limiter.acquire(entity_id, self.RESOURCE, consume={limit.name: 100}):
            pass

        calls: list[tuple[str, str | None]] = []
        client = await repo._get_client()
        with contextlib.ExitStack() as trace, pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire(entity_id, self.RESOURCE, consume={limit.name: 400}):
                item = await self._item(repo, entity_id)
                assert balance_milli(repo, item, limit.name, now) == 500_000
                # Start after the debit and keep recording through the lease's __aexit__.
                trace.enter_context(self._recording(limiter, client, calls))
                raise RuntimeError("abort")

        assert calls == [("update_item", None)]
        item = await self._item(repo, entity_id)
        assert balance_milli(repo, item, limit.name, now) == 900_000
        assert int(item[f"b_{limit.name}_tc"]["N"]) == 100_000

        # Spend the entire restored balance without a read or a failed prediction.
        calls.clear()
        with self._recording(limiter, client, calls):
            async with limiter.acquire(entity_id, self.RESOURCE, consume={limit.name: 900}):
                pass
        assert calls == [("update_item", None)]
        assert balance_milli(repo, await self._item(repo, entity_id), limit.name, now) == 0

    @pytest.mark.asyncio(loop_scope="class")
    @pytest.mark.rust_calls(acquire=4)
    async def test_scheduled_rate_clamps_then_resumes_single_writes(
        self, fill_repo: Repository, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A cached full-rate image must expire exactly when the half-rate minute begins."""
        repo = fill_repo
        entity_id = "fi-scheduled-rate"
        hour = (int(time.time()) // 3600 + 1) * 3_600_000
        now = hour + 59_999
        monkeypatch.setattr(repo, "_now_ms", lambda: now)
        limit = self.RPM.with_schedule((ScheduleEntry("1 * * * *", scale=0.5),))
        await repo.set_limits(entity_id, [limit], resource=self.RESOURCE)
        limiter = RateLimiter(repository=repo)
        async with limiter.acquire(entity_id, self.RESOURCE, consume={"rpm": 100}):
            pass
        assert int((await self._item(repo, entity_id))["vu"]["N"]) == hour + 60_000

        now = hour + 60_000
        async with limiter.acquire(entity_id, self.RESOURCE, consume={"rpm": 490}):
            pass
        item = await self._item(repo, entity_id)
        assert balance_milli(repo, item, "rpm", now) == 10_000
        assert int(item["b_rpm_cp"]["N"]) == 1_000_000
        assert int(item["vu"]["N"]) == hour + 120_000

        now += 1_200  # 10 more tokens at 500/min
        calls: list[tuple[str, str | None]] = []
        with self._recording(limiter, await repo._get_client(), calls):
            async with limiter.acquire(entity_id, self.RESOURCE, consume={"rpm": 20}):
                pass
        assert calls == [("update_item", None)]
        assert balance_milli(repo, await self._item(repo, entity_id), "rpm", now) == 0

        now = hour + 120_000  # 58.8 s at half rate earns 490 before the ceiling rises.
        async with limiter.acquire(entity_id, self.RESOURCE, consume={"rpm": 490}):
            pass
        assert balance_milli(repo, await self._item(repo, entity_id), "rpm", now) == 0

    @pytest.mark.asyncio(loop_scope="class")
    @pytest.mark.rust_calls(acquire=2, check=1)
    async def test_scheduled_refill_and_retry_across_idle_windows(
        self, fill_repo: Repository, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A retry forecast and the eventual debit must agree across overlapping windows."""
        from zae_limiter import RateLimitExceeded

        repo = fill_repo
        entity_id = "fi-idle-windows"
        # 09:00 in New York in January. Keep test TTLs ahead of DynamoDB's real clock.
        start = datetime(datetime.now(UTC).year + 1, 1, 15, 14, tzinfo=UTC)
        now = int(start.timestamp() * 1000)
        monkeypatch.setattr(repo, "_now_ms", lambda: now)
        zone = "America/New_York"
        limit = Limit.custom("rpm", 1_000, 1, 1).with_schedule(
            (
                ScheduleEntry(
                    "1 9 * * *", tz=zone, capacity=200, refill_amount=3, refill_period_seconds=2
                ),
                ScheduleEntry("1-2 9 * * *", tz=zone, scale=0.5),
            )
        )
        await repo.set_limits(entity_id, [limit], resource=self.RESOURCE)
        limiter = RateLimiter(repository=repo)
        async with limiter.acquire(entity_id, self.RESOURCE, consume={"rpm": 1_000}):
            pass

        # 60 at base, 90 under the first matching entry, 30 at half rate, 2 at base.
        needed = {"rpm": 182}
        check = await limiter.check_availability(entity_id, self.RESOURCE, needed=needed)
        assert not check.allowed
        # Python rounds an exact wait up by 1 ms. Rust returns the first admissible ms.
        assert 182 <= check.retry_after_seconds <= 182.001
        now += 181_999
        with pytest.raises(RateLimitExceeded) as denied:
            async with limiter.acquire(entity_id, self.RESOURCE, consume=needed):
                pass
        assert not denied.value.contended
        assert int((await self._item(repo, entity_id))["b_rpm_tc"]["N"]) == 1_000_000

        now += 1
        async with limiter.acquire(entity_id, self.RESOURCE, consume=needed):
            pass
        item = await self._item(repo, entity_id)
        assert balance_milli(repo, item, "rpm", now) == 0
        assert int(item["b_rpm_tc"]["N"]) == 1_182_000

    @pytest.mark.asyncio(loop_scope="class")
    @pytest.mark.rust_calls(acquire=4)
    async def test_scheduled_quota_replenishes_only_at_reset(
        self, fill_repo: Repository, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Lowering the ceiling trims a quota. Raising it cannot restore spent tokens."""
        repo = fill_repo
        entity_id = "fi-scheduled-quota"
        hour = (int(time.time()) // 3600 + 1) * 3_600_000
        now = hour
        monkeypatch.setattr(repo, "_now_ms", lambda: now)
        quota = Limit.quota("q", 100, cron="2 * * * *").with_schedule(
            (ScheduleEntry("1-2 * * * *", capacity=50),)
        )
        await repo.set_limits(entity_id, [quota], resource=self.RESOURCE)
        limiter = RateLimiter(repository=repo)
        # Minute 1 clamps to 50, minute 2 resets to 50, minute 3 only lifts the ceiling.
        for minute, debit, remaining in [(0, 10, 90), (1, 20, 30), (2, 10, 40), (3, 10, 30)]:
            now = hour + minute * 60_000
            async with limiter.acquire(entity_id, self.RESOURCE, consume={"q": debit}):
                pass
            item = await self._item(repo, entity_id)
            assert int(item["b_q_tk"]["N"]) == remaining * 1_000, minute
            assert int(item["b_q_cp"]["N"]) == 100_000

    @pytest.mark.asyncio(loop_scope="class")
    @pytest.mark.rust_calls(raise_shards=1)
    async def test_a_raise_from_one_to_two_conserves_the_balance(self, fill_repo, monkeypatch):
        """Shard 0 keeps its new share, shard 1 holds the rest: not a milli
        token minted or lost (ADR-156)."""
        from tests.fixtures.balances import balance_milli
        from zae_limiter import schema

        repo = fill_repo
        entity_id = "fi-raise"
        t0 = int(time.time() * 1000)
        monkeypatch.setattr(repo, "_now_ms", lambda: t0)  # nothing refills
        await repo.set_limits(entity_id, [self.RPM], resource=self.RESOURCE)
        async with RateLimiter(repository=repo).acquire(
            entity_id, self.RESOURCE, consume={"rpm": 300}
        ):
            pass
        before = balance_milli(repo, await self._item(repo, entity_id), "rpm", t0)
        assert before == 700_000

        assert await repo.raise_shards(entity_id, self.RESOURCE, 1) == 2

        items = [await self._item(repo, entity_id, shard) for shard in (0, 1)]
        balances = [balance_milli(repo, item, "rpm", t0) for item in items]
        assert sum(balances) == before
        assert balances == [500_000, 200_000]  # min(b, C/2) stays, the rest moves
        assert all(int(item["shard_count"]["N"]) == 2 for item in items)
        assert all(schema.BUCKET_FIELD_RAISE not in item for item in items)

    @pytest.mark.asyncio(loop_scope="class")
    @pytest.mark.rust_calls(raise_shards=2, rollback=1)
    async def test_rollback_after_a_raise_restores_the_balance(self, fill_repo, monkeypatch):
        """A refund may have to reach two new shards in the same transaction."""
        repo = fill_repo
        entity_id = "fi-rollback"
        now = int(time.time() * 1000)
        monkeypatch.setattr(repo, "_now_ms", lambda: now)
        await repo.set_limits(entity_id, [self.RPM], resource=self.RESOURCE)
        limiter = RateLimiter(repository=repo)
        async with limiter.acquire(entity_id, self.RESOURCE, consume={"rpm": 100}):
            pass
        with pytest.raises(RuntimeError, match="abort"):
            async with limiter.acquire(entity_id, self.RESOURCE, consume={"rpm": 400}):
                assert await repo.raise_shards(entity_id, self.RESOURCE, 1) == 2
                assert await repo.raise_shards(entity_id, self.RESOURCE, 2) == 4
                raise RuntimeError("abort")
        items = [await self._item(repo, entity_id, shard) for shard in range(4)]
        assert sum(balance_milli(repo, item, "rpm", now) for item in items) == 900_000
        assert [int(item["b_rpm_tc"]["N"]) for item in items] == [100_000, 0, 0, 0]

    async def _over_shard(self, repo: Repository, entity_id: str, count: int) -> None:
        """Store ``entity_id``'s one-shard bucket as a pre-#745 aggregator left it:
        ``count`` full shards, each storing that count, with no bucket generation."""
        from tests.fixtures.balances import full_fill_instant
        from zae_limiter import schema

        client = await repo._get_client()
        first = await self._item(repo, entity_id)
        first.pop(schema.BUCKET_FIELD_SGEN, None)
        xi = int(first[schema.BUCKET_FIELD_XI]["N"])
        cp, ra, rp = (
            int(first[schema.bucket_attr("rpm", field)]["N"])
            for field in (schema.BUCKET_FIELD_CP, schema.BUCKET_FIELD_RA, schema.BUCKET_FIELD_RP)
        )
        full = {"N": str(full_fill_instant(xi, cp, ra, rp, count))}
        puts = [
            {
                "PutRequest": {
                    "Item": {
                        **first,
                        "PK": {
                            "S": schema.pk_bucket(
                                repo._namespace_id, entity_id, self.RESOURCE, shard
                            )
                        },
                        "GSI2SK": {"S": schema.gsi2_sk_bucket(entity_id, shard)},
                        "GSI3SK": {"S": schema.gsi3_sk_bucket(self.RESOURCE, shard)},
                        "shard_count": {"N": str(count)},
                        schema.bucket_attr("rpm", schema.BUCKET_FIELD_FI): full,
                    }
                }
            }
            for shard in range(count)
        ]
        for start in range(0, count, 25):
            pending = {repo.table_name: puts[start : start + 25]}
            for attempt in range(8):
                response = await client.batch_write_item(RequestItems=pending)
                pending = response.get("UnprocessedItems") or {}
                if not pending:
                    break
                await asyncio.sleep(0.1 * 2**attempt)
            assert not pending, "could not seed the over-sharded bucket"

    async def _stored_shards(self, repo: Repository, entity_id: str) -> int:
        """How many bucket items the entity has, read strongly consistently."""
        client = await repo._get_client()
        found = 0
        params: dict[str, Any] = {
            "TableName": repo.table_name,
            "ConsistentRead": True,
            "FilterExpression": "begins_with(PK, :p) AND SK = :s",
            "ExpressionAttributeValues": {
                ":p": {"S": f"{repo._namespace_id}/BUCKET#{entity_id}#"},
                ":s": {"S": "#STATE"},
            },
            "Select": "COUNT",
        }
        while True:
            response = await client.scan(**params)
            found += response["Count"]
            if not response.get("LastEvaluatedKey"):
                return found
            params["ExclusiveStartKey"] = response["LastEvaluatedKey"]

    @pytest.mark.asyncio(loop_scope="class")
    @pytest.mark.rust_calls(collapse_shards=1)
    async def test_a_collapse_under_a_running_client_keeps_every_token(
        self, fill_repo, unique_name_class
    ):
        """2048 shards to one while a client that cached 2048 keeps spending (ADR-157, #747).

        Race cached admissions against the transactions that retire the old
        shards and transfer their balances. With one token of refill an hour,
        the final balance must account for every successful admission.
        """
        from tests.fixtures.balances import balance_milli
        from zae_limiter import RateLimitExceeded, schema

        repo = fill_repo
        entity_id = "fi-collapse"
        shards, share = 2_048, 100
        capacity = shards * share
        slow = Limit.custom("rpm", capacity=capacity, refill_amount=1, refill_period_seconds=3_600)
        await repo.set_limits(entity_id, [slow], resource=self.RESOURCE)
        async with RateLimiter(repository=repo).acquire(
            entity_id, self.RESOURCE, consume={"rpm": 1}
        ):
            pass
        await self._over_shard(repo, entity_id, shards)
        assert await self._stored_shards(repo, entity_id) == shards

        # A second process, with its own caches, that believes in 2048 shards.
        stale = await Repository.connect("default", stack=unique_name_class, region="us-east-1")
        spent = 0
        contended = 0
        stop = asyncio.Event()
        limiter = RateLimiter(repository=stale)

        async def keep_spending() -> None:
            nonlocal spent, contended
            while not stop.is_set():
                try:
                    async with limiter.acquire(entity_id, self.RESOURCE, consume={"rpm": 1}):
                        spent += 1
                except RateLimitExceeded as e:
                    assert e.contended, e.as_dict()
                    contended += 1

        try:
            async with limiter.acquire(entity_id, self.RESOURCE, consume={"rpm": 1}):
                spent += 1
            key = (stale._namespace_id, entity_id)
            # It finds shard 0 missing from its cache, then learns the stored count.
            while stale._entity_cache[key][2].get(self.RESOURCE) != shards:
                async with limiter.acquire(entity_id, self.RESOURCE, consume={"rpm": 1}):
                    spent += 1

            spenders = [asyncio.create_task(keep_spending()) for _ in range(8)]
            before_collapse = spent
            started = time.monotonic()
            result = await repo.collapse_shards(entity_id, self.RESOURCE)
            elapsed = time.monotonic() - started
            during = spent - before_collapse
            # The client goes on spending on the bucket that is left.
            after_collapse = spent
            await asyncio.sleep(2)
            stop.set()
            await asyncio.gather(*spenders)
        finally:
            stop.set()
            await stale.close()

        print(
            f"collapse of {shards} shards: {elapsed:.2f} s; client spent {during} during, "
            f"{spent - after_collapse} after; {contended} contended"
        )
        assert (result.from_count, result.drained, result.remaining) == (shards, shards - 1, 0)
        assert during > 0 and spent > after_collapse
        assert stale._entity_cache[key][2][self.RESOURCE] == 1
        assert await self._stored_shards(repo, entity_id) == 1

        item = await self._item(repo, entity_id)
        assert item["shard_count"] == {"N": "1"}
        assert int(item[schema.BUCKET_FIELD_SGEN]["N"]) > 0
        held = balance_milli(repo, item, "rpm", int(time.time() * 1000))
        # Floors cost under a millitoken a shard; the refill is a token an hour.
        expected = (capacity - spent) * 1_000
        assert expected - 2 * shards <= held <= expected + 1_000, (held, expected, spent)


class TestE2EAWSProvisioner:
    """E2E tests for declarative limits provisioner against real AWS DynamoDB.

    Tests the handler functions directly against a real DynamoDB table.
    The provisioner handler uses boto3 sync clients internally, so we call
    the handler functions directly rather than invoking through Lambda.
    """

    @pytest_asyncio.fixture(scope="class", loop_scope="class")
    async def aws_provisioner_repo(self, unique_name_class):
        """Create a minimal stack for provisioner testing. Class-scoped to share stack."""
        stack_options = StackOptions(
            enable_aggregator=False,
            enable_alarms=False,
            usage_retention_days=1,
            permission_boundary=PERMISSION_BOUNDARY,
            role_name_format=IAM_NAME_FORMAT,
            policy_name_format=IAM_NAME_FORMAT,
        )

        repo = await (
            Repository.builder()
            .stack(unique_name_class)
            .region("us-east-1")
            .stack_options(stack_options)
            .build()
        )

        yield repo

        await repo.delete_stack()
        await repo.close()

    # NOTE: test_provisioner_cfn_event_lifecycle passes NamespaceId directly.
    # The handler resolves namespace name -> ID when NamespaceId is absent,
    # but these tests exercise the direct-handler path (no CFN stack).

    @pytest.mark.asyncio(loop_scope="class")
    async def test_provisioner_full_lifecycle(self, aws_provisioner_repo):
        """Full provisioner lifecycle: apply → verify → modify → verify → delete.

        Exercises the handler against real AWS DynamoDB to validate:
        - Provisioner state persistence (#PROVISIONER record)
        - Create/update/delete operations on config records
        - Compatibility with Repository API for readback
        """
        from zae_limiter_provisioner.handler import _handle_cli

        repo = aws_provisioner_repo
        table_name = repo.table_name
        namespace_id = repo._namespace_id

        # Step 1: Apply initial manifest
        manifest_v1 = {
            "namespace": "default",
            "system": {
                "on_unavailable": "block",
                "limits": {"rpm": {"capacity": 1000}},
            },
            "resources": {
                "gpt-4": {"limits": {"tpm": {"capacity": 50000}}},
                "claude-3": {"limits": {"rpm": {"capacity": 500}}},
            },
            "entities": {
                "user-premium": {
                    "resources": {
                        "gpt-4": {"limits": {"rpm": {"capacity": 2000}}},
                    },
                },
            },
        }
        event_v1 = {
            "action": "apply",
            "table_name": table_name,
            "namespace_id": namespace_id,
            "manifest": manifest_v1,
        }
        r1 = _handle_cli(event_v1, None)
        assert r1["status"] == "applied"
        assert r1["created"] == 4  # system + 2 resources + 1 entity
        assert r1["errors"] == []

        # Verify via Repository API
        system_limits, on_unavailable = await repo.get_system_defaults()
        assert on_unavailable == "block"
        assert any(lim.name == "rpm" and lim.capacity == 1000 for lim in system_limits)

        gpt4_limits = await repo.get_resource_defaults("gpt-4")
        assert any(lim.name == "tpm" and lim.capacity == 50000 for lim in gpt4_limits)

        entity_limits = await repo.get_limits("user-premium", "gpt-4")
        assert any(lim.name == "rpm" and lim.capacity == 2000 for lim in entity_limits)

        # Step 2: Plan the same manifest: everything matches the table
        plan_event = {**event_v1, "action": "plan"}
        plan_result = _handle_cli(plan_event, None)
        assert plan_result["status"] == "planned"
        assert plan_result["changes"] == []
        assert plan_result["unchanged"] == 4

        # Step 3: Modify manifest (update gpt-4, remove claude-3, add entity)
        manifest_v2 = {
            "namespace": "default",
            "system": {
                "on_unavailable": "allow",
                "limits": {"rpm": {"capacity": 2000}},
            },
            "resources": {
                "gpt-4": {"limits": {"tpm": {"capacity": 100000}}},
            },
            "entities": {
                "user-premium": {
                    "resources": {
                        "gpt-4": {"limits": {"rpm": {"capacity": 3000}}},
                    },
                },
            },
        }
        event_v2 = {
            "action": "apply",
            "table_name": table_name,
            "namespace_id": namespace_id,
            "manifest": manifest_v2,
        }
        r2 = _handle_cli(event_v2, None)
        assert r2["status"] == "applied"
        assert r2["deleted"] == 1  # claude-3 removed
        assert r2["updated"] == 3  # system + gpt-4 + entity
        assert r2["errors"] == []

        # Verify updated values
        system_limits2, on_unavailable2 = await repo.get_system_defaults()
        assert on_unavailable2 == "allow"
        assert any(lim.name == "rpm" and lim.capacity == 2000 for lim in system_limits2)

        gpt4_limits2 = await repo.get_resource_defaults("gpt-4")
        assert any(lim.name == "tpm" and lim.capacity == 100000 for lim in gpt4_limits2)

        # Verify claude-3 was deleted
        claude_limits = await repo.get_resource_defaults("claude-3")
        assert claude_limits == []

        # Step 4: Empty manifest deletes everything
        manifest_empty = {"namespace": "default"}
        event_empty = {
            "action": "apply",
            "table_name": table_name,
            "namespace_id": namespace_id,
            "manifest": manifest_empty,
        }
        r3 = _handle_cli(event_empty, None)
        assert r3["status"] == "applied"
        assert r3["deleted"] == 3  # system + gpt-4 + entity

        # Verify everything is gone
        system_limits3, _ = await repo.get_system_defaults()
        assert system_limits3 == []

    @pytest.mark.asyncio(loop_scope="class")
    async def test_provisioner_cfn_event_lifecycle(self, aws_provisioner_repo):
        """CFN Create → Update → Delete lifecycle against real AWS."""
        from zae_limiter_provisioner.handler import _handle_cfn

        repo = aws_provisioner_repo
        table_name = repo.table_name
        namespace_id = repo._namespace_id

        # CFN Create
        cfn_create = {
            "RequestType": "Create",
            "ResourceProperties": {
                "TableName": table_name,
                "NamespaceId": namespace_id,
                "Namespace": "default",
                "Resources": {
                    "gpt-4": {
                        "Limits": {"rpm": {"Capacity": 750}},
                    },
                },
            },
        }
        r1 = _handle_cfn(cfn_create, None)
        assert r1["created"] == 1
        assert r1["errors"] == []

        # Verify via Repository API
        limits = await repo.get_resource_defaults("gpt-4")
        assert any(lim.name == "rpm" and lim.capacity == 750 for lim in limits)

        # CFN Update (add system, update gpt-4)
        cfn_update = {
            "RequestType": "Update",
            "ResourceProperties": {
                "TableName": table_name,
                "NamespaceId": namespace_id,
                "Namespace": "default",
                "System": {
                    "Limits": {"rpm": {"Capacity": 5000}},
                },
                "Resources": {
                    "gpt-4": {
                        "Limits": {"rpm": {"Capacity": 1500}},
                    },
                },
            },
        }
        r2 = _handle_cfn(cfn_update, None)
        assert r2["created"] == 1  # system is new
        assert r2["updated"] == 1  # gpt-4 updated
        assert r2["errors"] == []

        # CFN Delete — removes all managed items
        cfn_delete = {
            "RequestType": "Delete",
            "ResourceProperties": {
                "TableName": table_name,
                "NamespaceId": namespace_id,
                "Namespace": "default",
            },
        }
        r3 = _handle_cfn(cfn_delete, None)
        assert r3["deleted"] == 2  # system + gpt-4

        # Verify everything is gone
        system_limits, _ = await repo.get_system_defaults()
        assert system_limits == []
        gpt4_limits = await repo.get_resource_defaults("gpt-4")
        assert gpt4_limits == []


class TestE2EAWSProvisionerCFNStack:
    """True E2E test exercising Custom::ZaeLimiterLimits via CloudFormation.

    Deploys a main stack with the provisioner Lambda, uploads real provisioner
    code, then creates/updates/deletes a second CloudFormation stack that uses
    Custom::ZaeLimiterLimits. This validates the full CFN custom resource
    lifecycle: CFN -> Lambda -> DynamoDB.
    """

    @pytest_asyncio.fixture(scope="class", loop_scope="class")
    async def cfn_provisioner_stack(self, unique_name_class):
        """Deploy main stack with provisioner Lambda and upload code.

        The provisioner Lambda is enabled by default in the CFN template.
        After stack creation, we upload the real provisioner code so CFN
        custom resource invocations execute real logic instead of the
        placeholder Lambda.
        """
        import boto3 as boto3_sync

        from zae_limiter.infra.stack_manager import StackManager

        repo = await (
            Repository.builder()
            .stack(unique_name_class)
            .region("us-east-1")
            .enable_aggregator(False)
            .enable_alarms(False)
            .usage_retention_days(1)
            .permission_boundary(PERMISSION_BOUNDARY)
            .role_name_format(IAM_NAME_FORMAT)
            .policy_name_format(IAM_NAME_FORMAT)
            .build()
        )

        # Upload real provisioner code to the Lambda function
        async with StackManager(repo.stack_name, repo.region, repo.endpoint_url) as manager:
            deploy_result = await manager.deploy_provisioner_code()
            assert deploy_result["status"] == "deployed"

        # Get provisioner Lambda ARN from stack outputs
        cfn = boto3_sync.client("cloudformation", region_name="us-east-1")
        outputs = cfn.describe_stacks(StackName=unique_name_class)["Stacks"][0].get("Outputs", [])
        provisioner_arn = None
        for output in outputs:
            if output["OutputKey"] == "ProvisionerFunctionArn":
                provisioner_arn = output["OutputValue"]
                break

        assert provisioner_arn is not None, (
            f"ProvisionerFunctionArn not found in stack {unique_name_class} outputs"
        )

        yield {
            "repo": repo,
            "stack_name": unique_name_class,
            "provisioner_arn": provisioner_arn,
        }

        # Cleanup: delete the tenant stack first (a no-op if the test deleted it),
        # then main. StackManager.delete_stack retries a DELETE_FAILED once (#812).
        tenant_stack = f"{unique_name_class}-limits"
        async with StackManager(repo.stack_name, repo.region, repo.endpoint_url) as manager:
            await manager.delete_stack(tenant_stack)

        await repo.delete_stack()
        await repo.close()

    @pytest.mark.asyncio(loop_scope="class")
    async def test_cfn_custom_resource_lifecycle(self, cfn_provisioner_stack):
        """Full CFN custom resource lifecycle: Create → Update → Delete.

        Deploys a second CloudFormation stack containing a
        Custom::ZaeLimiterLimits resource. CloudFormation invokes the
        provisioner Lambda which writes limits to DynamoDB. Verifies data
        through the Repository API at each step.
        """
        import json

        import boto3 as boto3_sync

        repo = cfn_provisioner_stack["repo"]
        main_stack = cfn_provisioner_stack["stack_name"]
        provisioner_arn = cfn_provisioner_stack["provisioner_arn"]
        tenant_stack = f"{main_stack}-limits"

        cfn = boto3_sync.client("cloudformation", region_name="us-east-1")

        # --- Step 1: Create stack with Custom::ZaeLimiterLimits ---
        template_v1 = {
            "AWSTemplateFormatVersion": "2010-09-09",
            "Description": "E2E test: declarative limits via CFN custom resource",
            "Resources": {
                "TenantLimits": {
                    "Type": "Custom::ZaeLimiterLimits",
                    "Properties": {
                        "ServiceToken": provisioner_arn,
                        "TableName": main_stack,
                        "Namespace": "default",
                        "System": {
                            "OnUnavailable": "block",
                            "Limits": {
                                "rpm": {"Capacity": 1000},
                            },
                        },
                        "Resources": {
                            "gpt-4": {
                                "Limits": {
                                    "tpm": {"Capacity": 50000},
                                },
                            },
                        },
                    },
                },
            },
        }

        cfn.create_stack(
            StackName=tenant_stack,
            TemplateBody=json.dumps(template_v1),
        )
        waiter = cfn.get_waiter("stack_create_complete")
        waiter.wait(
            StackName=tenant_stack,
            WaiterConfig={"Delay": 5, "MaxAttempts": 120},
        )

        # Verify stack created successfully
        stack_info = cfn.describe_stacks(StackName=tenant_stack)["Stacks"][0]
        assert stack_info["StackStatus"] == "CREATE_COMPLETE"

        # Verify limits via Repository API
        await repo.invalidate_config_cache()
        system_limits, on_unavailable = await repo.get_system_defaults()
        assert on_unavailable == "block"
        assert any(lim.name == "rpm" and lim.capacity == 1000 for lim in system_limits)

        gpt4_limits = await repo.get_resource_defaults("gpt-4")
        assert any(lim.name == "tpm" and lim.capacity == 50000 for lim in gpt4_limits)

        # --- Step 2: Update stack (modify limits) ---
        template_v2 = {
            "AWSTemplateFormatVersion": "2010-09-09",
            "Description": "E2E test: declarative limits via CFN custom resource (v2)",
            "Resources": {
                "TenantLimits": {
                    "Type": "Custom::ZaeLimiterLimits",
                    "Properties": {
                        "ServiceToken": provisioner_arn,
                        "TableName": main_stack,
                        "Namespace": "default",
                        "System": {
                            "OnUnavailable": "allow",
                            "Limits": {
                                "rpm": {"Capacity": 2000},
                            },
                        },
                        "Resources": {
                            "gpt-4": {
                                "Limits": {
                                    "tpm": {"Capacity": 100000},
                                },
                            },
                            "claude-3": {
                                "Limits": {
                                    "rpm": {"Capacity": 500},
                                },
                            },
                        },
                    },
                },
            },
        }

        cfn.update_stack(
            StackName=tenant_stack,
            TemplateBody=json.dumps(template_v2),
        )
        update_waiter = cfn.get_waiter("stack_update_complete")
        update_waiter.wait(
            StackName=tenant_stack,
            WaiterConfig={"Delay": 5, "MaxAttempts": 120},
        )

        # Verify updated limits
        await repo.invalidate_config_cache()
        system_limits2, on_unavailable2 = await repo.get_system_defaults()
        assert on_unavailable2 == "allow"
        assert any(lim.name == "rpm" and lim.capacity == 2000 for lim in system_limits2)

        gpt4_limits2 = await repo.get_resource_defaults("gpt-4")
        assert any(lim.name == "tpm" and lim.capacity == 100000 for lim in gpt4_limits2)

        claude3_limits = await repo.get_resource_defaults("claude-3")
        assert any(lim.name == "rpm" and lim.capacity == 500 for lim in claude3_limits)

        # --- Step 3: Delete stack (removes all managed limits) ---
        from zae_limiter.infra.stack_manager import StackManager

        async with StackManager(main_stack, repo.region, repo.endpoint_url) as manager:
            await manager.delete_stack(tenant_stack)

        # Verify all managed limits removed
        await repo.invalidate_config_cache()
        system_limits3, _ = await repo.get_system_defaults()
        assert system_limits3 == [], "System limits should be deleted after stack deletion"

        gpt4_limits3 = await repo.get_resource_defaults("gpt-4")
        assert gpt4_limits3 == [], "gpt-4 limits should be deleted after stack deletion"

        claude3_limits2 = await repo.get_resource_defaults("claude-3")
        assert claude3_limits2 == [], "claude-3 limits should be deleted after stack deletion"

    @pytest.mark.asyncio(loop_scope="class")
    async def test_provisioner_lambda_can_stamp_a_live_bucket(self, cfn_provisioner_stack):
        """The provisioner Lambda must be able to fan out over existing buckets.

        This is the only test in the suite that exercises the disable
        fan-out under the provisioner's real IAM role. It matters because
        `fanout.stamp_bucket` is the sole `update_item` call in
        `src/zae_limiter_provisioner/`, and `ProvisionerRole` originally
        granted only GetItem/PutItem/DeleteItem/Query -- so the call was an
        AccessDeniedException in production while every existing test passed.

        Nothing else catches it:

        - `TestE2EAWSProvisioner` and `tests/integration/test_provisioner.py`
          call `_handle_cli` in-process with the *test's* credentials, so
          `ProvisionerRole` is never assumed no matter how real the table is.
        - LocalStack cannot help either: `ENFORCE_IAM` is Pro-gated, and on
          community edition a role missing an action still performs it
          (verified against 4.14 -- the flag is accepted and ignored).
        - `tests/unit/test_cfn_iam_parity.py::TestProvisionerRoleParity`
          guards the grant statically, but only against the template text.

        So the role is only genuinely enforced here, invoking the deployed
        Lambda on real AWS. The fan-out also needs a bucket to find: with an
        empty table `stamp_bucket` is never reached and the invocation
        succeeds regardless of the policy, which is exactly how the gap
        survived. Hence the `acquire()` before the invoke.

        Asserts, in order: the invocation carried no FunctionError (an
        AccessDenied surfaces as an unhandled error, not a bad status code),
        the live bucket actually got stamped, and `#PROVISIONER` was written
        -- the last one because `_handle_cli` writes state *after* the
        fan-out, so a throwing fan-out leaves managed state behind the
        config items that were already applied.
        """
        import json

        import boto3 as boto3_sync

        repo = cfn_provisioner_stack["repo"]
        main_stack = cfn_provisioner_stack["stack_name"]

        # A bucket must exist before the apply, or the fan-out finds nothing
        # to stamp and never reaches update_item.
        limiter = RateLimiter(repository=repo)
        await repo.set_resource_defaults("gpt-4o", [Limit.per_minute("rpm", 1000)])
        async with limiter.acquire("fanout-user", "gpt-4o", {"rpm": 1}):
            pass

        buckets = await repo.get_buckets("fanout-user", resource="gpt-4o")
        assert buckets, "bucket must exist before the apply for the fan-out to have work"

        payload = {
            "action": "apply",
            "table_name": main_stack,
            "namespace_id": repo._namespace_id,
            "manifest": {
                "namespace": "default",
                "resources": {
                    "gpt-4o": {"disabled": True, "limits": {"rpm": {"capacity": 1000}}},
                },
            },
        }

        lambda_client = boto3_sync.client("lambda", region_name="us-east-1")
        response = lambda_client.invoke(
            FunctionName=f"{main_stack}-limits-provisioner",
            InvocationType="RequestResponse",
            Payload=json.dumps(payload).encode(),
        )
        body = json.loads(response["Payload"].read())

        assert "FunctionError" not in response, (
            f"provisioner Lambda raised while fanning out over a live bucket: {body}. "
            f"An AccessDeniedException here means ProvisionerRole is missing a "
            f"DynamoDB action that src/zae_limiter_provisioner/ calls."
        )
        assert body["status"] == "applied", body
        assert body["errors"] == [], body

        # The fan-out reached the live bucket under the Lambda's own role.
        await repo.invalidate_config_cache()
        assert await repo.get_resource_disabled("gpt-4o") is True

        # And the handler got past the fan-out to persist its state.
        state = await repo.get_provisioner_state()
        assert state is not None, (
            "#PROVISIONER missing -- the handler aborted during fan-out, leaving "
            "managed state out of step with the config items it had already written"
        )
        assert "gpt-4o" in state.get("managed_resources", [])

    @pytest.mark.asyncio(loop_scope="class")
    async def test_provisioner_lambda_keeps_the_list_registries(
        self, cfn_provisioner_stack, unique_namespace
    ):
        """Limits applied by the deployed Lambda show up in every list command (#797).

        The list commands do not scan config items: `resource list`, `entity
        list-resources` and `entity list --with-custom-limits` read the
        ``#RESOURCES`` set, the ``#ENTITY_CONFIG_RESOURCES`` counts and GSI3,
        which the provisioner never wrote, so a manifest's limits were
        enforced and listed nowhere.

        Only this test runs the fix under real conditions:

        - **Real IAM.** Entity writes became ``TransactWriteItems``, which #797
          says the role's per-item actions authorize; a missing grant is an
          ``AccessDeniedException`` only the deployed Lambda can raise.
        - **Real transaction conflicts.** The apply's config writes run on a
          thread pool, and every counted transaction updates the one
          registry item; DynamoDB cancels concurrent ones on it, moto never
          does. Unserialized, a 640-entity apply lost 134 creates. 48
          entities on 8 workers is enough to collide.

        A namespace of its own keeps the other tests' managed state out of it,
        and lets it run more than once on one stack.
        """
        import json

        import boto3 as boto3_sync

        repo = cfn_provisioner_stack["repo"]
        main_stack = cfn_provisioner_stack["stack_name"]
        await repo.register_namespace(unique_namespace)
        scoped = await repo.namespace(unique_namespace)
        # `.`, `/` and `:` are legal in a resource name, illegal in expression text.
        resources = ["reg-model", "vendor/reg.model:v1"]
        lambda_client = boto3_sync.client("lambda", region_name="us-east-1")

        def apply(entities: int) -> dict:
            manifest = {
                "namespace": unique_namespace,
                "resources": {r: {"limits": {"rpm": {"capacity": 500}}} for r in resources},
                "entities": {
                    f"reg-user-{i:02d}": {
                        "resources": {resources[i % 2]: {"limits": {"rpm": {"capacity": 100 + i}}}}
                    }
                    for i in range(entities)
                },
            }
            response = lambda_client.invoke(
                FunctionName=f"{main_stack}-limits-provisioner",
                InvocationType="RequestResponse",
                Payload=json.dumps(
                    {
                        "action": "apply",
                        "table_name": main_stack,
                        "namespace_id": scoped._namespace_id,
                        "manifest": manifest,
                    }
                ).encode(),
            )
            body = json.loads(response["Payload"].read())
            assert "FunctionError" not in response, body
            assert body["status"] == "applied", body
            assert body["errors"] == [], body
            return body

        async def listed() -> tuple[list[str], list[str], dict[str, list[str]]]:
            entities = {}
            for r in resources:
                names, _cursor = await scoped.list_entities_with_custom_limits(r)
                entities[r] = sorted(names)
            return (
                sorted(await scoped.list_resources_with_defaults()),
                sorted(await scoped.list_resources_with_entity_configs()),
                entities,
            )

        async def settles_to(expected: tuple, timeout_s: float = 30.0) -> None:
            """All three lists read eventually consistent data (two `GetItem`s
            with `ConsistentRead=False` and a GSI3 query), so poll until they
            match rather than asserting on the first read after the apply."""
            deadline = time.monotonic() + timeout_s
            seen = await listed()
            while seen != expected and time.monotonic() < deadline:
                await asyncio.sleep(1)
                seen = await listed()
            assert seen == expected, f"lists did not settle within {timeout_s:.0f} s"

        # An initial apply: 2 resources and 48 entity levels, every entity
        # write a counted transaction on the one registry item.
        body = apply(48)
        assert body["created"] == 2 + 48
        await settles_to(
            (
                sorted(resources),
                sorted(resources),
                {
                    r: sorted(f"reg-user-{i:02d}" for i in range(48) if resources[i % 2] == r)
                    for r in resources
                },
            )
        )

        # Keeping only the first entity unlists the rest, and its resource's
        # count reaching zero drops the other resource from the entity list.
        body = apply(1)
        assert body["deleted"] == 47
        await settles_to(
            (
                sorted(resources),
                ["reg-model"],
                {"reg-model": ["reg-user-00"], "vendor/reg.model:v1": []},
            )
        )


class TestE2EAWSEmptyExportRegression:
    """Regression coverage for issue #445: empty CloudFormation exports.

    CloudFormation refuses to create an export whose value is empty or
    whitespace-only and rolls the whole stack back. Two Outputs used to carry
    unconditional ``Export:`` blocks over parameters that default to ``''``,
    so *every* deploy that omitted ``--permission-boundary`` (and/or
    ``--role-name-format``) ended in ``ROLLBACK_COMPLETE``.

    LocalStack does not enforce the empty-export rule, so only a real-AWS test
    can catch a regression here. Every other class in this file passes all
    three IAM flags -- which is precisely why the bug went unnoticed.
    """

    @staticmethod
    def _describe(stack_name: str) -> dict:
        import boto3

        cfn = boto3.client("cloudformation", region_name="us-east-1")
        return cfn.describe_stacks(StackName=stack_name)["Stacks"][0]

    @pytest_asyncio.fixture(scope="class", loop_scope="class")
    async def stack_without_iam_config(self, unique_name_class):
        """A stack deployed with no permission boundary and no role name format.

        Mirrors ``zae-limiter deploy --name x --region us-east-1
        --no-aggregator --no-iam``, which used to roll back with
        ``Cannot export output PermissionBoundaryArn``.
        """
        repo = await (
            Repository.builder()
            .stack(unique_name_class)
            .region("us-east-1")
            .create_iam(False)
            .enable_aggregator(False)
            .enable_provisioner(False)
            .enable_alarms(False)
            .build()
        )

        yield repo

        await repo.delete_stack()

    @pytest.mark.asyncio(loop_scope="class")
    async def test_deploy_without_iam_config_reaches_create_complete(
        self, stack_without_iam_config, unique_name_class
    ):
        """The default, undecorated deploy must actually finish."""
        stack = self._describe(unique_name_class)

        assert stack["StackStatus"] == "CREATE_COMPLETE", (
            f"stack ended in {stack['StackStatus']}; a ROLLBACK_COMPLETE here means "
            "an Output exports an empty value again (issue #445) -- check "
            "`aws cloudformation describe-stack-events` for 'must not be empty'"
        )

        outputs = {o["OutputKey"] for o in stack.get("Outputs", [])}
        assert "PermissionBoundaryArn" not in outputs
        assert "RoleNameFormat" not in outputs


class TestE2EAWSBoundaryWithoutRoleNameFormat:
    """Issue #445, second failure mode: boundary set but no role name format.

    Supplying only ``--permission-boundary`` used to roll back with
    ``Cannot export output RoleNameFormat``. Managed policies still carry the
    ``PowerUserPB-`` prefix so ``iam:CreatePolicy`` is permitted under the
    ``AWSPowerUserAccess`` SSO permission set (see
    ``.claude/rules/aws-testing.md``); IAM *roles* are left uncreated, which is
    what lets ``role_name_format`` stay unset.
    """

    @pytest_asyncio.fixture(scope="class", loop_scope="class")
    async def stack_with_boundary_only(self, unique_name_class):
        repo = await (
            Repository.builder()
            .stack(unique_name_class)
            .region("us-east-1")
            .permission_boundary(PERMISSION_BOUNDARY)
            .policy_name_format(IAM_NAME_FORMAT)
            .create_iam_roles(False)
            .enable_aggregator(False)
            .enable_provisioner(False)
            .enable_alarms(False)
            .build()
        )

        yield repo

        await repo.delete_stack()

    @pytest.mark.asyncio(loop_scope="class")
    async def test_boundary_without_role_name_format_reaches_create_complete(
        self, stack_with_boundary_only, unique_name_class
    ):
        stack = TestE2EAWSEmptyExportRegression._describe(unique_name_class)

        assert stack["StackStatus"] == "CREATE_COMPLETE", (
            f"stack ended in {stack['StackStatus']}; a ROLLBACK_COMPLETE here means "
            "RoleNameFormat is exporting an empty value again (issue #445)"
        )

        outputs = {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}
        # The boundary is set, so its export is emitted; the format is not.
        assert outputs["PermissionBoundaryArn"] == PERMISSION_BOUNDARY
        assert "RoleNameFormat" not in outputs


class TestE2EAWSAcquirePolicies:
    """The template's acquire policies can run ``acquire()`` (#750, ADR-152).

    AWS authorises each ``Put`` / ``Update`` inside ``TransactWriteItems`` by
    the underlying ``dynamodb:PutItem`` / ``dynamodb:UpdateItem`` action, not
    by ``TransactWriteItems``. Before ADR-152 the acquire-only policy granted
    neither and the namespace-scoped one lacked ``PutItem``, so a principal
    holding only one of them could not write a bucket. moto and LocalStack do
    not evaluate IAM, so only a real-AWS test can see it.

    Each test runs as a principal holding **only** the policy under test and
    walks every write ``acquire()`` makes: a bucket create (``Put`` plus the
    owner's ``ConditionCheck``), the speculative ``UpdateItem``, an adjustment
    ``UpdateItem``, a fast rejection, and a cascade that creates the parent's
    bucket in the same transaction. ``on_unavailable=BLOCK`` turns a denied
    write into ``RateLimiterUnavailable`` rather than a silent admission.
    """

    RESOURCE = "api"

    @pytest_asyncio.fixture(scope="class", loop_scope="class")
    async def acquire_policy_stack(self, unique_name_class):
        """A stack with the optional IAM roles, no aggregator and no provisioner."""
        repo = await (
            Repository.builder()
            .stack(unique_name_class)
            .region("us-east-1")
            .enable_aggregator(False)
            .enable_provisioner(False)
            .enable_alarms(False)
            .usage_retention_days(1)
            .create_iam_roles(True)
            .permission_boundary(PERMISSION_BOUNDARY)
            .role_name_format(IAM_NAME_FORMAT)
            .policy_name_format(IAM_NAME_FORMAT)
            .build()
        )

        yield repo

        try:
            await repo.delete_stack()
        except Exception as e:
            warnings.warn(f"Stack cleanup failed: {e}", ResourceWarning, stacklevel=2)
        await repo.close()

    @staticmethod
    def _outputs(stack_name: str) -> dict[str, str]:
        import boto3

        cfn = boto3.client("cloudformation", region_name="us-east-1")
        stack = cfn.describe_stacks(StackName=stack_name)["Stacks"][0]
        return {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}

    @staticmethod
    def _caller_partition_and_account() -> tuple[str, str]:
        """Read the partition and account off the caller's ARN, never hardcoded."""
        import boto3

        arn = boto3.client("sts", region_name="us-east-1").get_caller_identity()["Arn"]
        parts = arn.split(":")
        return parts[1], parts[4]

    async def _seed(self, admin_repo: Repository, namespace: str) -> str:
        """Register ``namespace`` and give ``api`` an ``rpm`` of 2 per day there.

        Per day, so the third request is rejected deterministically however
        long the test takes. Entities are created with the caller's (admin)
        credentials: the policies under test do not cover entity management.
        """
        namespace_id = await admin_repo.register_namespace(namespace)
        repo = await admin_repo.namespace(namespace)
        await repo.set_resource_defaults(self.RESOURCE, [Limit.per_day("rpm", 2)])
        await repo.create_entity("solo")
        await repo.create_entity("parent")
        await repo.create_entity("child", parent_id="parent", cascade=True)
        return namespace_id

    @staticmethod
    def _assume(role_arn: str, *, timeout: float = 60.0) -> dict[str, str]:
        """Assume ``role_arn``, retrying while a new role propagates through IAM."""
        import boto3
        from botocore.exceptions import ClientError

        sts = boto3.client("sts", region_name="us-east-1")
        deadline = time.monotonic() + timeout
        while True:
            try:
                creds = sts.assume_role(RoleArn=role_arn, RoleSessionName="zael-e2e-750")[
                    "Credentials"
                ]
                return {
                    "AWS_ACCESS_KEY_ID": creds["AccessKeyId"],
                    "AWS_SECRET_ACCESS_KEY": creds["SecretAccessKey"],
                    "AWS_SESSION_TOKEN": creds["SessionToken"],
                }
            except ClientError as e:
                if e.response["Error"]["Code"] != "AccessDenied" or time.monotonic() > deadline:
                    raise
                time.sleep(3)

    @staticmethod
    def _become(monkeypatch, credentials: dict[str, str]) -> None:
        """Make the assumed role the only credentials a new session can find.

        ``Repository.connect()`` takes no credentials, so they go through the
        environment, and the profile goes with them so nothing else is found.
        """
        monkeypatch.delenv("AWS_PROFILE", raising=False)
        monkeypatch.delenv("AWS_DEFAULT_PROFILE", raising=False)
        for key, value in credentials.items():
            monkeypatch.setenv(key, value)

    @staticmethod
    async def _connect(stack: str, namespace: str, *, timeout: float = 60.0) -> Repository:
        """Connect as the assumed role, retrying while a fresh grant propagates.

        ``connect()`` only reads, which every acquire policy has always
        allowed, so a retry here waits out IAM propagation without masking a
        denied write.
        """
        deadline = time.monotonic() + timeout
        while True:
            try:
                return await Repository.connect(
                    namespace,
                    stack=stack,
                    region="us-east-1",
                    # Every rejection must reach DynamoDB, not the local cache.
                    rejection_cache_ttl=0,
                )
            except Exception:
                if time.monotonic() > deadline:
                    raise
                await asyncio.sleep(3)

    async def _exercise(self, stack: str, namespace: str) -> None:
        from zae_limiter import OnUnavailable, RateLimitExceeded

        block = OnUnavailable.BLOCK
        repo = await self._connect(stack, namespace)
        try:
            limiter = RateLimiter(repository=repo)

            # First acquire on a fresh entity: the speculative UpdateItem misses,
            # the slow path creates the bucket (Put + the owner's ConditionCheck).
            async with limiter.acquire(
                "solo", self.RESOURCE, consume={"rpm": 1}, on_unavailable=block
            ):
                pass

            # Second: the speculative UpdateItem lands, then an adjustment
            # UpdateItem on exit. The bucket ends at 2 - 1 - 1 - 1 = -1.
            async with limiter.acquire(
                "solo", self.RESOURCE, consume={"rpm": 1}, on_unavailable=block
            ) as lease:
                await lease.adjust(rpm=1)

            # Third: a fast rejection, never RateLimiterUnavailable.
            with pytest.raises(RateLimitExceeded):
                async with limiter.acquire(
                    "solo", self.RESOURCE, consume={"rpm": 1}, on_unavailable=block
                ):
                    pass

            # A cascading child's first acquire creates its own bucket and the
            # parent's in one transaction.
            async with limiter.acquire(
                "child", self.RESOURCE, consume={"rpm": 1}, on_unavailable=block
            ):
                pass
        finally:
            await repo.close()

    @pytest.mark.asyncio(loop_scope="class")
    async def test_app_role_with_acq_can_acquire(
        self, acquire_policy_stack, unique_name_class, monkeypatch
    ):
        """The stack's app role (AcquireOnlyPolicy only) runs every acquire() write."""
        namespace = "acq-policy"
        await self._seed(acquire_policy_stack, namespace)

        role_arn = self._outputs(unique_name_class)["AppRoleArn"]
        assert role_arn.endswith(":role/" + iam_name(f"{unique_name_class}-app"))

        self._become(monkeypatch, self._assume(role_arn))
        await self._exercise(unique_name_class, namespace)

    @pytest.mark.asyncio(loop_scope="class")
    async def test_role_with_ns_acq_can_acquire(
        self, acquire_policy_stack, unique_name_class, monkeypatch
    ):
        """A role holding only NamespaceAcquirePolicy runs every acquire() write.

        The stack creates no namespace-scoped role, so the test makes one,
        tagged with the namespace id the policy's ``LeadingKeys`` condition
        reads, and deletes it afterwards.
        """
        import json

        import boto3

        namespace = "ns-acq-policy"
        namespace_id = await self._seed(acquire_policy_stack, namespace)

        policy_arn = self._outputs(unique_name_class)["NamespaceAcquirePolicyArn"]
        partition, account = self._caller_partition_and_account()

        iam = boto3.client("iam")
        role_name = iam_name(f"{unique_name_class}-nsacq")
        assert len(role_name) <= 64
        iam.create_role(
            RoleName=role_name,
            PermissionsBoundary=PERMISSION_BOUNDARY,
            AssumeRolePolicyDocument=json.dumps(
                {
                    "Version": "2012-10-17",
                    "Statement": [
                        {
                            "Effect": "Allow",
                            "Principal": {"AWS": f"arn:{partition}:iam::{account}:root"},
                            "Action": "sts:AssumeRole",
                        }
                    ],
                }
            ),
            Tags=[{"Key": "zael_namespace_id", "Value": namespace_id}],
        )
        try:
            iam.attach_role_policy(RoleName=role_name, PolicyArn=policy_arn)
            role_arn = f"arn:{partition}:iam::{account}:role/{role_name}"

            self._become(monkeypatch, self._assume(role_arn))
            await self._exercise(unique_name_class, namespace)
        finally:
            try:
                iam.detach_role_policy(RoleName=role_name, PolicyArn=policy_arn)
            finally:
                iam.delete_role(RoleName=role_name)


class TestE2EAWSResetAndTopUp:
    """Reset and top-up under each managed policy, on real IAM (ADR-149, #470).

    moto and LocalStack evaluate no IAM and ignore ``ClientRequestToken``, so
    only real AWS shows which policies can run these operations and that a
    retried call is applied once. Each test runs as a principal holding
    **only** the policy under test: the stack's admin role (``full``), a
    namespace-scoped role (``ns-full``) and the stack's app role (``acq``).
    Each starts the stack's ``client_min_version`` at 0.0.0, so its first
    quota top-up has to ratchet it: that write targets the version record in
    the reserved namespace, outside a namespace-scoped grant.
    """

    RESOURCE = "budget"
    CAL = Limit.quota("cal", 10, cron="0 0 * * *")

    @pytest_asyncio.fixture(scope="class", loop_scope="class")
    async def reset_policy_stack(self, unique_name_class):
        """A stack with the optional IAM roles, no aggregator and no provisioner."""
        repo = await (
            Repository.builder()
            .stack(unique_name_class)
            .region("us-east-1")
            .enable_aggregator(False)
            .enable_provisioner(False)
            .enable_alarms(False)
            .usage_retention_days(1)
            .create_iam_roles(True)
            .permission_boundary(PERMISSION_BOUNDARY)
            .role_name_format(IAM_NAME_FORMAT)
            .policy_name_format(IAM_NAME_FORMAT)
            .build()
        )

        yield repo

        try:
            await repo.delete_stack()
        except Exception as e:
            warnings.warn(f"Stack cleanup failed: {e}", ResourceWarning, stacklevel=2)
        await repo.close()

    async def _seed(self, admin_repo: Repository, namespace: str) -> str:
        """Register ``namespace``, give ``budget`` a daily quota of 10 there,
        and start the stack's client minimum at 0.0.0, as the caller (admin)."""
        from zae_limiter import __version__
        from zae_limiter.version import get_schema_version

        namespace_id = await admin_repo.register_namespace(namespace)
        repo = await admin_repo.namespace(namespace)
        await repo.set_resource_defaults(self.RESOURCE, [self.CAL])
        await repo.create_entity("solo")
        await repo.create_entity("fresh")
        await admin_repo.set_version_record(
            schema_version=get_schema_version(),
            lambda_version=__version__,
            client_min_version="0.0.0",
        )
        return namespace_id

    @staticmethod
    async def _admitted(limiter: RateLimiter, entity_id: str, resource: str) -> int:
        from zae_limiter import OnUnavailable, RateLimitExceeded

        n = 0
        while n < 50:
            try:
                async with limiter.acquire(
                    entity_id, resource, consume={"cal": 1}, on_unavailable=OnUnavailable.BLOCK
                ):
                    pass
            except RateLimitExceeded:
                return n
            n += 1
        return n

    async def _exercise(self, stack: str, namespace: str) -> None:
        """Reset, top up, top up a missing bucket, and retry a keyed top-up."""
        repo = await TestE2EAWSAcquirePolicies._connect(stack, namespace)
        try:
            limiter = RateLimiter(repository=repo)
            assert await self._admitted(limiter, "solo", self.RESOURCE) == 10

            reset = await repo.reset_bucket("solo", self.RESOURCE)
            assert reset.shards == 1
            assert await self._admitted(limiter, "solo", self.RESOURCE) == 10

            # The first quota top-up passes the 0.17.0 gate and ratchets the
            # stack's client minimum (a write to the reserved namespace).
            topped = await repo.top_up("solo", self.RESOURCE, {"cal": 5})
            assert topped.amounts == {"cal": 5}
            assert await self._admitted(limiter, "solo", self.RESOURCE) == 5

            # No bucket yet: the top-up creates shard 0 with the owner's
            # ConditionCheck (ADR-150), the share plus the purchase.
            created = await repo.top_up("fresh", self.RESOURCE, {"cal": 3})
            assert (created.shards, created.amounts) == (1, {"cal": 3})

            # The same key twice is applied once, on real ClientRequestToken rules.
            first = await repo.top_up("fresh", self.RESOURCE, {"cal": 2}, idempotency_key="k-1")
            again = await repo.top_up("fresh", self.RESOURCE, {"cal": 2}, idempotency_key="k-1")
            assert again.amounts == first.amounts == {"cal": 2}
            assert await self._admitted(limiter, "fresh", self.RESOURCE) == 10 + 3 + 2
        finally:
            await repo.close()

    async def _shard0_items(self, entity_id: str, repo: Repository) -> tuple[list, list]:
        """The entity's shard-0 bucket on RESOURCE and the operation records
        beside it, read strongly consistently from the base table."""
        from zae_limiter import schema

        client = await repo._get_client()
        pk = schema.pk_bucket(repo._namespace_id, entity_id, self.RESOURCE, 0)
        response = await client.query(
            TableName=repo.table_name,
            KeyConditionExpression="PK = :pk",
            ExpressionAttributeValues={":pk": {"S": pk}},
            ConsistentRead=True,
        )
        items = response["Items"]
        buckets = [i for i in items if i["SK"]["S"] == schema.sk_state()]
        records = [i for i in items if i["SK"]["S"].startswith(schema.SK_OPERATION_PREFIX)]
        return buckets, records

    async def _system_soft(self, stack: str, namespace: str) -> None:
        """A system-level soft change reaches a bucket on system defaults.

        Its fan-out discovers the namespace's buckets on GSI4, whose partition
        key is the bare namespace id: a namespace-scoped grant matching only
        ``{id}/*`` let the config write land and then denied the query
        (review D4).
        """
        repo = await TestE2EAWSAcquirePolicies._connect(stack, namespace)
        try:
            await repo.set_system_defaults([Limit.per_minute("rpm", 5)])
            limiter = RateLimiter(repository=repo)
            async with limiter.acquire("solo", "other", consume={"rpm": 1}):
                pass
            await repo.set_system_defaults([Limit.per_minute("rpm", 5, soft=True)])
            (state,) = await repo.get_buckets("solo", "other")
            assert state.limit_name == "rpm" and state.soft
        finally:
            await repo.close()

    @pytest.mark.asyncio(loop_scope="class")
    async def test_admin_role_with_full_can_reset_and_top_up(
        self, reset_policy_stack, unique_name_class, monkeypatch
    ):
        """The stack's admin role (FullAccessPolicy only) runs every operation."""
        namespace = "full-policy"
        await self._seed(reset_policy_stack, namespace)
        outputs = TestE2EAWSAcquirePolicies._outputs(unique_name_class)
        role_arn = outputs["AdminRoleArn"]

        TestE2EAWSAcquirePolicies._become(monkeypatch, TestE2EAWSAcquirePolicies._assume(role_arn))
        await self._exercise(unique_name_class, namespace)

    @pytest.mark.asyncio(loop_scope="class")
    async def test_role_with_ns_full_can_reset_and_top_up(
        self, reset_policy_stack, unique_name_class, monkeypatch
    ):
        """A role holding only NamespaceFullAccessPolicy runs every operation in
        its namespace, the gate's ratchet in the reserved namespace included.

        The stack creates no namespace-scoped role, so the test makes one,
        tagged with the namespace id the policy's ``LeadingKeys`` condition
        reads, and deletes it afterwards.
        """
        import json

        import boto3

        namespace = "ns-full-policy"
        namespace_id = await self._seed(reset_policy_stack, namespace)

        policy_arn = TestE2EAWSAcquirePolicies._outputs(unique_name_class)[
            "NamespaceFullAccessPolicyArn"
        ]
        partition, account = TestE2EAWSAcquirePolicies._caller_partition_and_account()

        iam = boto3.client("iam")
        role_name = iam_name(f"{unique_name_class}-nsfull")
        assert len(role_name) <= 64
        iam.create_role(
            RoleName=role_name,
            PermissionsBoundary=PERMISSION_BOUNDARY,
            AssumeRolePolicyDocument=json.dumps(
                {
                    "Version": "2012-10-17",
                    "Statement": [
                        {
                            "Effect": "Allow",
                            "Principal": {"AWS": f"arn:{partition}:iam::{account}:root"},
                            "Action": "sts:AssumeRole",
                        }
                    ],
                }
            ),
            Tags=[{"Key": "zael_namespace_id", "Value": namespace_id}],
        )
        try:
            iam.attach_role_policy(RoleName=role_name, PolicyArn=policy_arn)
            role_arn = f"arn:{partition}:iam::{account}:role/{role_name}"

            TestE2EAWSAcquirePolicies._become(
                monkeypatch, TestE2EAWSAcquirePolicies._assume(role_arn)
            )
            await self._exercise(unique_name_class, namespace)
            await self._system_soft(unique_name_class, namespace)

            # delete_entity deletes with BatchWriteItem, which ns-full lacked
            # before #742: the entity, its bucket and its operation records.
            # "fresh" holds a bucket on RESOURCE and the keyed top-up's record.
            repo = await TestE2EAWSAcquirePolicies._connect(unique_name_class, namespace)
            try:
                buckets, records = await self._shard0_items("fresh", repo)
                assert buckets and records, "nothing for the delete to prove"
                await repo.delete_entity("fresh")
                assert await repo.get_entity("fresh", consistent_read=True) is None
                assert await self._shard0_items("fresh", repo) == ([], [])
            finally:
                await repo.close()
        finally:
            try:
                iam.detach_role_policy(RoleName=role_name, PolicyArn=policy_arn)
            finally:
                iam.delete_role(RoleName=role_name)

    @pytest.mark.asyncio(loop_scope="class")
    async def test_app_role_with_acq_cannot_reset_or_top_up(
        self, reset_policy_stack, unique_name_class, monkeypatch
    ):
        """The stack's app role (AcquireOnlyPolicy only) acquires, but cannot
        reset or top up (#756): the acquire policies write bucket items only,
        so the operation's audit ``Put`` and its record are refused, and the
        whole transaction with them."""
        from zae_limiter.limiter import _access_denied_in

        namespace = "acq-policy"
        await self._seed(reset_policy_stack, namespace)
        role_arn = TestE2EAWSAcquirePolicies._outputs(unique_name_class)["AppRoleArn"]

        TestE2EAWSAcquirePolicies._become(monkeypatch, TestE2EAWSAcquirePolicies._assume(role_arn))
        repo = await TestE2EAWSAcquirePolicies._connect(unique_name_class, namespace)
        try:
            limiter = RateLimiter(repository=repo)
            assert await self._admitted(limiter, "solo", self.RESOURCE) == 10
            for operation in (
                repo.reset_bucket("solo", self.RESOURCE),
                repo.top_up("solo", self.RESOURCE, {"cal": 5}),
            ):
                with pytest.raises(Exception) as refused:
                    await operation
                assert _access_denied_in(refused.value) is not None, refused.value
        finally:
            await repo.close()


class TestE2EAWSMultiResourceAndMove:
    """Multi-resource acquire, moving an entity, bypass and soft limits on real
    IAM (ADR-148 #675, ADR-150 #677, ADR-151 #311 / #467).

    LocalStack runs these features but evaluates no IAM, so only real AWS
    shows that each runs as a principal holding **only** the managed policy
    meant for it: an application role holding ``acq`` or ``ns-acq`` acquires
    (the merged slow-path transaction with the owner ``ConditionCheck`` and an
    ADR-145 donor debit included), an admin holding ``full`` or ``ns-full``
    moves an entity, and ``acq`` cannot. Each test has its own namespace on
    one class-scoped stack; buckets are read back raw, strongly consistently,
    with the caller's credentials.
    """

    # An annual quota: no reset edge lands while a test runs.
    BUDGET = Limit.quota("daily", 100, cron="0 0 1 1 *")

    @pytest_asyncio.fixture(scope="class", loop_scope="class")
    async def move_policy_stack(self, unique_name_class: str) -> AsyncIterator[Repository]:
        """A stack with the optional IAM roles, no aggregator and no provisioner."""
        repo = await (
            Repository.builder()
            .stack(unique_name_class)
            .region("us-east-1")
            .enable_aggregator(False)
            .enable_provisioner(False)
            .enable_alarms(False)
            .usage_retention_days(1)
            .create_iam_roles(True)
            .permission_boundary(PERMISSION_BOUNDARY)
            .role_name_format(IAM_NAME_FORMAT)
            .policy_name_format(IAM_NAME_FORMAT)
            .build()
        )

        yield repo

        try:
            await repo.delete_stack()
        except Exception as e:
            warnings.warn(f"Stack cleanup failed: {e}", ResourceWarning, stacklevel=2)
        await repo.close()

    # -- helpers ---------------------------------------------------------------

    @staticmethod
    async def _item(
        repo: Repository, entity_id: str, resource: str, shard: int = 0
    ) -> dict[str, Any]:
        """The raw bucket item, read strongly consistently ({} when missing)."""
        from zae_limiter import schema

        client = await repo._get_client()
        response = await client.get_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(repo._namespace_id, entity_id, resource, shard)},
                "SK": {"S": schema.sk_state()},
            },
            ConsistentRead=True,
        )
        return dict(response.get("Item", {}))

    @staticmethod
    def _n(item: dict[str, Any], attr: str) -> int:
        return int(item[attr]["N"]) if attr in item else 0

    async def _tc(self, repo: Repository, entity_id: str, resource: str, limit: str) -> int:
        """Shard 0's consumption counter for ``limit``, in tokens."""
        return self._n(await self._item(repo, entity_id, resource), f"b_{limit}_tc") // 1000

    @staticmethod
    @contextlib.contextmanager
    def _namespace_role(
        stack: str, suffix: str, policy_output: str, namespace_id: str
    ) -> Iterator[dict[str, str]]:
        """Credentials for a role holding only the stack's ``policy_output``
        policy, tagged with ``namespace_id`` for its ``LeadingKeys`` condition.
        The role is deleted on exit."""
        import json

        import boto3

        policy_arn = TestE2EAWSAcquirePolicies._outputs(stack)[policy_output]
        partition, account = TestE2EAWSAcquirePolicies._caller_partition_and_account()
        iam = boto3.client("iam")
        role_name = iam_name(f"{stack}-{suffix}")
        assert len(role_name) <= 64
        iam.create_role(
            RoleName=role_name,
            PermissionsBoundary=PERMISSION_BOUNDARY,
            AssumeRolePolicyDocument=json.dumps(
                {
                    "Version": "2012-10-17",
                    "Statement": [
                        {
                            "Effect": "Allow",
                            "Principal": {"AWS": f"arn:{partition}:iam::{account}:root"},
                            "Action": "sts:AssumeRole",
                        }
                    ],
                }
            ),
            Tags=[{"Key": "zael_namespace_id", "Value": namespace_id}],
        )
        try:
            iam.attach_role_policy(RoleName=role_name, PolicyArn=policy_arn)
            yield TestE2EAWSAcquirePolicies._assume(
                f"arn:{partition}:iam::{account}:role/{role_name}"
            )
        finally:
            try:
                iam.detach_role_policy(RoleName=role_name, PolicyArn=policy_arn)
            finally:
                iam.delete_role(RoleName=role_name)

    @staticmethod
    def _stack_role(stack: str, output: str) -> dict[str, str]:
        """Credentials for one of the stack's own roles (``AppRoleArn``, ...)."""
        outputs = TestE2EAWSAcquirePolicies._outputs(stack)
        return TestE2EAWSAcquirePolicies._assume(outputs[output])

    @staticmethod
    async def _as(
        monkeypatch: pytest.MonkeyPatch,
        credentials: dict[str, str],
        stack: str,
        namespace: str,
    ) -> Repository:
        """A repository holding only ``credentials``. A repository connected
        earlier keeps the credentials it was connected with."""
        TestE2EAWSAcquirePolicies._become(monkeypatch, credentials)
        return await TestE2EAWSAcquirePolicies._connect(stack, namespace)

    # -- 1. multi-resource acquire (ADR-148) -------------------------------------

    async def _seed_family(self, stack_repo: Repository, namespace: str) -> tuple[str, Repository]:
        """``search`` cascades from ``user`` to ``org``; ``budget`` is a
        per-user quota that does not cascade. Returns the namespace id and an
        admin repository (the caller's credentials) scoped to it."""
        namespace_id = await stack_repo.register_namespace(namespace)
        admin = await stack_repo.namespace(namespace)
        await admin.set_resource_defaults("search", [Limit.per_day("rpm", 1000)])
        await admin.set_resource_defaults("budget", [self.BUDGET])
        await admin.set_resource_cascade("budget", False)
        await admin.create_entity("org")
        await admin.create_entity("user", parent_id="org", cascade=True)
        return namespace_id, admin

    async def _multi_resource(self, admin: Repository, stack: str, namespace: str) -> None:
        """Run as the principal whose credentials are in the environment."""
        from zae_limiter import OnUnavailable, RateLimitExceeded

        repo = await TestE2EAWSAcquirePolicies._connect(stack, namespace)
        try:
            limiter = RateLimiter(repository=repo)

            async def acquire(budget: int) -> None:
                async with limiter.acquire(
                    "user",
                    "search",
                    {"rpm": 1},
                    also={"budget": {"daily": budget}},
                    on_unavailable=OnUnavailable.BLOCK,
                ):
                    pass

            async def ledger() -> tuple[int, int, int]:
                return (
                    await self._tc(admin, "user", "search", "rpm"),
                    await self._tc(admin, "org", "search", "rpm"),
                    await self._tc(admin, "user", "budget", "daily"),
                )

            # First acquire: no bucket exists, so every part takes the slow
            # path and all three buckets are created in ONE transaction, with
            # the owner ConditionChecks for user and org (ADR-150).
            await acquire(1)
            assert await ledger() == (1, 1, 1)
            # Second: every part on the fast path.
            await acquire(1)
            assert await ledger() == (2, 2, 2)
            assert await self._item(admin, "org", "budget") == {}  # budget does not cascade

            # All or none: budget rejects, so search (child and parent) is refunded.
            with pytest.raises(RateLimitExceeded) as rejected:
                await acquire(1000)
            assert {s.resource for s in rejected.value.violations} == {"budget"}
            assert await ledger() == (2, 2, 2)

            # ADR-145 move: shard 0 holds the whole quota at count 1, then the
            # count doubles. The first draw on shard 1 creates it, funded by a
            # donor debit off shard 0 in the same transaction as the create.
            assert await admin.bump_shard_count("user", "budget", 1) == 2
            admitted = 2
            for _ in range(40):
                await acquire(1)
                admitted += 1
                if await self._item(admin, "user", "budget", 1):
                    break
            else:
                pytest.fail("shard 1 was never drawn")

            shard0 = await self._item(admin, "user", "budget", 0)
            shard1 = await self._item(admin, "user", "budget", 1)
            assert self._n(shard1, "b_daily_gc") == 2
            # Funded with one share at count 2, then debited by the acquire.
            assert self._n(shard1, "b_daily_tk") == (self.BUDGET.capacity // 2 - 1) * 1000
            # Conserved: what both shards hold plus what was admitted is the quota.
            held = self._n(shard0, "b_daily_tk") + self._n(shard1, "b_daily_tk")
            assert held == (self.BUDGET.capacity - admitted) * 1000
            spent = self._n(shard0, "b_daily_tc") + self._n(shard1, "b_daily_tc")
            assert spent == admitted * 1000
            assert (await ledger())[:2] == (admitted, admitted)
        finally:
            await repo.close()

    @pytest.mark.asyncio(loop_scope="class")
    async def test_app_role_with_acq_runs_a_multi_resource_acquire(
        self,
        move_policy_stack: Repository,
        unique_name_class: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The stack's app role (AcquireOnlyPolicy only)."""
        namespace = "mr-acq"
        _, admin = await self._seed_family(move_policy_stack, namespace)
        TestE2EAWSAcquirePolicies._become(
            monkeypatch, self._stack_role(unique_name_class, "AppRoleArn")
        )
        await self._multi_resource(admin, unique_name_class, namespace)

    @pytest.mark.asyncio(loop_scope="class")
    async def test_role_with_ns_acq_runs_a_multi_resource_acquire(
        self,
        move_policy_stack: Repository,
        unique_name_class: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A role holding only NamespaceAcquirePolicy, tagged with the namespace."""
        namespace = "mr-ns-acq"
        namespace_id, admin = await self._seed_family(move_policy_stack, namespace)
        with self._namespace_role(
            unique_name_class, "mrnsacq", "NamespaceAcquirePolicyArn", namespace_id
        ) as credentials:
            TestE2EAWSAcquirePolicies._become(monkeypatch, credentials)
            await self._multi_resource(admin, unique_name_class, namespace)

    # -- 2. set_parent (ADR-150) -------------------------------------------------

    async def _seed_orgs(self, stack_repo: Repository, namespace: str) -> tuple[str, Repository]:
        namespace_id = await stack_repo.register_namespace(namespace)
        admin = await stack_repo.namespace(namespace)
        await admin.set_resource_defaults("search", [Limit.per_day("rpm", 1000)])
        for org in ("org-a", "org-b"):
            await admin.create_entity(org)
        await admin.create_entity("user", parent_id="org-a", cascade=True)
        return namespace_id, admin

    async def _move(
        self,
        monkeypatch: pytest.MonkeyPatch,
        admin: Repository,
        stack: str,
        namespace: str,
        mover_credentials: dict[str, str],
    ) -> None:
        """An app process (``acq``) learns ``org-a``; the mover moves ``user``
        to ``org-b``; the app's next acquire debits ``org-b``, not ``org-a``."""
        app = await self._as(monkeypatch, self._stack_role(stack, "AppRoleArn"), stack, namespace)
        try:
            limiter = RateLimiter(repository=app)
            for _ in range(2):  # cold, then warm: org-a is cached
                async with limiter.acquire("user", "search", {"rpm": 1}):
                    pass

            mover = await self._as(monkeypatch, mover_credentials, stack, namespace)
            try:
                assert await mover.set_parent("user", "org-b") == 1
                deadline = time.monotonic() + 30
                while True:  # GSI1 is eventually consistent
                    children_b = {e.id for e in await mover.get_children("org-b")}
                    children_a = {e.id for e in await mover.get_children("org-a")}
                    if "user" in children_b and "user" not in children_a:
                        break
                    assert time.monotonic() < deadline, (children_a, children_b)
                    await asyncio.sleep(1)
            finally:
                await mover.close()

            orgs = ("org-a", "org-b")
            assert [await self._tc(admin, o, "search", "rpm") for o in orgs] == [2, 0]
            async with limiter.acquire("user", "search", {"rpm": 1}):
                pass
            # org-a was debited on the stale cache, then refunded on the same call.
            assert [await self._tc(admin, o, "search", "rpm") for o in orgs] == [2, 1]
            entity = await admin.get_entity("user", consistent_read=True)
            assert entity is not None and entity.parent_id == "org-b"
        finally:
            await app.close()

    @pytest.mark.asyncio(loop_scope="class")
    async def test_admin_role_with_full_can_set_parent(
        self,
        move_policy_stack: Repository,
        unique_name_class: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The stack's admin role (FullAccessPolicy only) moves the entity."""
        namespace = "mv-full"
        _, admin = await self._seed_orgs(move_policy_stack, namespace)
        await self._move(
            monkeypatch,
            admin,
            unique_name_class,
            namespace,
            self._stack_role(unique_name_class, "AdminRoleArn"),
        )

    @pytest.mark.asyncio(loop_scope="class")
    async def test_role_with_ns_full_can_set_parent(
        self,
        move_policy_stack: Repository,
        unique_name_class: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A role holding only NamespaceFullAccessPolicy moves the entity."""
        namespace = "mv-ns-full"
        namespace_id, admin = await self._seed_orgs(move_policy_stack, namespace)
        with self._namespace_role(
            unique_name_class, "mvnsfull", "NamespaceFullAccessPolicyArn", namespace_id
        ) as credentials:
            await self._move(monkeypatch, admin, unique_name_class, namespace, credentials)

    @pytest.mark.asyncio(loop_scope="class")
    async def test_app_role_with_acq_cannot_set_parent(
        self,
        move_policy_stack: Repository,
        unique_name_class: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A move writes the entity's META record, outside ``*/BUCKET#*`` (#756)."""
        from zae_limiter.limiter import _access_denied_in

        namespace = "mv-acq"
        _, admin = await self._seed_orgs(move_policy_stack, namespace)
        app = await self._as(
            monkeypatch,
            self._stack_role(unique_name_class, "AppRoleArn"),
            unique_name_class,
            namespace,
        )
        try:
            with pytest.raises(Exception) as refused:
                await app.set_parent("user", "org-b")
            assert _access_denied_in(refused.value) is not None, refused.value
        finally:
            await app.close()
        entity = await admin.get_entity("user", consistent_read=True)
        assert entity is not None and entity.parent_id == "org-a"

    # -- 3. bypass and soft (ADR-151) --------------------------------------------

    @pytest.mark.asyncio(loop_scope="class")
    async def test_bypass_and_soft_on_real_buckets(
        self,
        move_policy_stack: Repository,
        unique_name_class: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """``full`` sets bypass and soft limits; ``acq`` acquires against them."""
        from zae_limiter import OnUnavailable, RateLimitExceeded
        from zae_limiter.lease import Lease

        stack = unique_name_class
        namespace = "np-acq"
        await move_policy_stack.register_namespace(namespace)
        raw = await move_policy_stack.namespace(namespace)

        full = await self._as(
            monkeypatch, self._stack_role(stack, "AdminRoleArn"), stack, namespace
        )
        app = await self._as(monkeypatch, self._stack_role(stack, "AppRoleArn"), stack, namespace)
        try:
            limiter = RateLimiter(repository=app)

            async def acquire(resource: str, consume: dict[str, int]) -> Lease:
                async with limiter.acquire(
                    "u", resource, consume, on_unavailable=OnUnavailable.BLOCK
                ) as lease:
                    return lease

            # Bypass: a limit of 2 per day, one spent before the bypass.
            await full.set_resource_defaults("api", [Limit.per_day("rpm", 2)])
            await acquire("api", {"rpm": 1})
            spent = stored_fill_instant(await self._item(raw, "u", "api"), "rpm")
            assert await full.bypass_resource("api") == 1
            for _ in range(5):
                assert (await acquire("api", {"rpm": 1})).bypassed is True
            item = await self._item(raw, "u", "api")
            assert self._n(item, "b_rpm_tc") == 6_000  # every request counted
            # The balance untouched: a dripping limit is a fill instant (#821).
            assert stored_fill_instant(item, "rpm") == spent
            assert self._n(item, "bypass") > raw._now_ms()  # a live deadline

            # Clearing it removes the stamp, so the limit is enforced at once.
            assert await full.clear_resource_disabled("api") == 1
            assert "bypass" not in await self._item(raw, "u", "api")
            assert (await acquire("api", {"rpm": 1})).bypassed is False
            with pytest.raises(RateLimitExceeded):
                await acquire("api", {"rpm": 1})
            item = await self._item(raw, "u", "api")
            assert self._n(item, "b_rpm_tc") == 7_000
            assert balance_milli(raw, item, "rpm", raw._now_ms()) < 1_000

            # Soft: tpm is debited into debt; a hard rpm rejection lists it as passed.
            await full.set_resource_defaults(
                "meter", [Limit.per_day("rpm", 100), Limit.per_day("tpm", 10, soft=True)]
            )
            for _ in range(3):
                lease = await acquire("meter", {"rpm": 1, "tpm": 8})
            assert lease.overdrawn == ["tpm"]
            item = await self._item(raw, "u", "meter")
            assert self._n(item, "b_tpm_tc") == 24_000
            assert balance_milli(raw, item, "tpm", raw._now_ms()) < -10_000
            assert self._n(item, "b_tpm_soft") > raw._now_ms()

            with pytest.raises(RateLimitExceeded) as rejected:
                await acquire("meter", {"rpm": 500, "tpm": 1})
            assert [s.limit_name for s in rejected.value.violations] == ["rpm"]
            (tpm,) = [s for s in rejected.value.passed if s.limit_name == "tpm"]
            assert tpm.limit.soft is True
        finally:
            await app.close()
            await full.close()


class TestE2EAWSUpgradeAppliesTemplate:
    """``zae-limiter upgrade`` brings a stack deployed by v0.16.0 up to this
    template, so its managed policies grant the v0.17.0 actions (#752).

    The stack is created from the v0.16.0 template, read from the ``v0.16.0``
    tag (``git fetch --tags`` if missing), and stamped as running v0.16.0
    Lambdas. It has no aggregator, provisioner or alarms, so it holds only the
    table and the managed policies. ``plain`` is what an operator runs and
    ``force`` the same steps with ``--force``: the template, then the (absent)
    Lambda pushes, the version record and the tags.
    """

    POLICY_ACTIONS = {"dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:ConditionCheckItem"}

    @staticmethod
    def _v0160_template() -> str:
        import subprocess
        from pathlib import Path

        try:
            return subprocess.run(
                ["git", "show", "v0.16.0:src/zae_limiter/infra/cfn_template.yaml"],
                check=True,
                capture_output=True,
                text=True,
                cwd=Path(__file__).resolve().parent,
            ).stdout
        except (OSError, subprocess.CalledProcessError) as e:
            pytest.fail(f"needs the v0.16.0 tag (git fetch --tags): {e}")

    @staticmethod
    def _acquire_policy_actions(stack: str) -> set[str]:
        import boto3

        cfn = boto3.client("cloudformation", region_name="us-east-1")
        outputs = cfn.describe_stacks(StackName=stack)["Stacks"][0].get("Outputs", [])
        arn = next(o["OutputValue"] for o in outputs if o["OutputKey"] == "AcquireOnlyPolicyArn")
        iam = boto3.client("iam", region_name="us-east-1")
        version = iam.get_policy(PolicyArn=arn)["Policy"]["DefaultVersionId"]
        document = iam.get_policy_version(PolicyArn=arn, VersionId=version)["PolicyVersion"][
            "Document"
        ]
        actions: set[str] = set()
        for statement in document["Statement"]:
            listed = statement.get("Action", [])
            actions.update([listed] if isinstance(listed, str) else listed)
        return actions

    @pytest.mark.parametrize("flags", [(), ("--force",)], ids=["plain", "force"])
    def test_upgrade_grants_the_v0170_actions(self, unique_name, flags):
        import contextlib
        from unittest.mock import patch

        import boto3
        from click.testing import CliRunner

        from zae_limiter.cli import cli
        from zae_limiter.infra.stack_manager import StackManager
        from zae_limiter.version import get_schema_version

        old_template = self._v0160_template()
        stack_options = StackOptions(
            enable_aggregator=False,
            enable_provisioner=False,
            enable_alarms=False,
            permission_boundary=PERMISSION_BOUNDARY,
            role_name_format=IAM_NAME_FORMAT,
            policy_name_format=IAM_NAME_FORMAT,
        )

        async def create() -> None:
            with patch.object(StackManager, "_load_template", return_value=old_template):
                repo = await (
                    Repository.builder()
                    .stack(unique_name)
                    .region("us-east-1")
                    .stack_options(stack_options)
                    .build()
                )
            try:
                # What a v0.16.0 deploy leaves behind.
                await repo.set_version_record(
                    schema_version=get_schema_version(), lambda_version="0.16.0"
                )
            finally:
                await repo.close()

        async def delete() -> None:
            async with StackManager(unique_name, "us-east-1") as manager:
                await manager.delete_stack(unique_name)

        # What CloudFormation said the change would do, for the record (#752).
        # Absent before the fix, when there is no change set to describe.
        seen: list[dict] = []
        original = getattr(StackManager, "_describe_change_set", None)

        async def record(self, client, change_set_id, stack_name):
            described = await original(self, client, change_set_id, stack_name)
            seen.extend(c.get("ResourceChange", {}) for c in described.get("Changes", []))
            return described

        try:
            asyncio.run(create())
            before = self._acquire_policy_actions(unique_name)
            assert not self.POLICY_ACTIONS <= before, "the stack was not created from v0.16.0"

            spy = (
                patch.object(StackManager, "_describe_change_set", record)
                if original
                else contextlib.nullcontext()
            )
            with spy:
                result = CliRunner().invoke(
                    cli, ["upgrade", "--name", unique_name, "--region", "us-east-1", *flags]
                )
            print(result.output)
            for change in seen:
                print(
                    "change set:",
                    change.get("Action"),
                    change.get("LogicalResourceId"),
                    change.get("ResourceType"),
                    "Replacement",
                    change.get("Replacement"),
                )

            assert result.exit_code == 0, result.output
            after = self._acquire_policy_actions(unique_name)
            assert self.POLICY_ACTIONS <= after, sorted(after)
            cfn = boto3.client("cloudformation", region_name="us-east-1")
            status = cfn.describe_stacks(StackName=unique_name)["Stacks"][0]["StackStatus"]
            assert status == "UPDATE_COMPLETE"
        finally:
            asyncio.run(delete())
