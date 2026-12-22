"""A bucket write whose outcome is unknown is never sent twice (#731).

Refunds, debits and adjustments are `ADD`s: applied twice, a refund
over-admits and a debit under-admits. botocore re-sends a request whose reply
never arrived, or arrived as a 5xx, so a write that landed was applied again.
A single-item bucket write is now sent once when its outcome is unknown; a
multi-item transaction is re-sent under its `ClientRequestToken`, which
DynamoDB answers without applying it again.

Each test lets a write land, replaces its reply below the SDK's retry loop
(`tests/fixtures/lost_reply.py`) and counts what reached DynamoDB.
"""

from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError

from tests.fixtures.lost_reply import ReplyFaults
from zae_limiter import Limit, OnUnavailable, RateLimiter, SyncRateLimiter, schema
from zae_limiter.exceptions import RateLimiterUnavailable
from zae_limiter.repository import _mark_bucket_write, _stop_ambiguous_resend

RATE = Limit.per_minute("rpm", 1000)
QUOTA = Limit.quota("rpd", 1000, cron="0 0 * * *")
LIMITS = {"rpm": RATE, "rpd": QUOTA}


def _is_bucket(body):
    key = body.get("Key") or body.get("Item") or {}
    return "/BUCKET#" in key.get("PK", {}).get("S", "")


def _commits_a_bucket(body):
    """A `TransactWriteItems` that writes a bucket item: a lease commit."""
    return any(_is_bucket(write) for item in body["TransactItems"] for write in item.values())


async def _consumed(limiter, name, entity="e"):
    """The bucket's consumption counter for one limit, in tokens."""
    repo = limiter._repository
    client = await repo._get_client()
    item = await client.get_item(
        TableName=repo.table_name,
        Key={
            "PK": {"S": schema.pk_bucket(repo._namespace_id, entity, "r", 0)},
            "SK": {"S": schema.sk_state()},
        },
        ConsistentRead=True,
    )
    return int(item["Item"][f"b_{name}_tc"]["N"]) // 1000


async def _warm(limiter, name):
    """Create the bucket and let this process see it, so the next acquire is one write."""
    await limiter.set_limits("e", [LIMITS[name]], resource="r")
    for _ in range(2):
        async with limiter.acquire("e", "r", {name: 1}):
            pass
    return await _consumed(limiter, name)


@pytest.fixture
async def faults(limiter):
    client = await limiter._repository._get_client()
    faults = ReplyFaults(client)
    yield faults
    faults.restore()


FAULTS = [
    pytest.param({}, id="no-reply"),
    pytest.param({"status": 500}, id="500"),
    pytest.param({"status": 503, "code": "ServiceUnavailable"}, id="503"),
    pytest.param({"status": 408, "code": "RequestTimeout"}, id="408"),
]


class TestSingleItemBucketWriteIsSentOnce:
    """The reproduction on #731: limit 1000, amount 10, the first write lands."""

    @pytest.mark.parametrize("fault", FAULTS)
    @pytest.mark.parametrize("name", ["rpm", "rpd"])
    async def test_a_speculative_debit_is_applied_once(self, limiter, faults, name, fault):
        before = await _warm(limiter, name)
        faults.sends.clear()
        faults.lose("UpdateItem", match=_is_bucket, **fault)

        with pytest.raises(RateLimiterUnavailable):
            async with limiter.acquire("e", "r", {name: 10}):
                pass

        assert faults.count("UpdateItem", _is_bucket) == 1
        assert await _consumed(limiter, name) == before + 10

    @pytest.mark.parametrize("fault", FAULTS)
    @pytest.mark.parametrize("name", ["rpm", "rpd"])
    async def test_a_rollback_is_applied_once(self, limiter, faults, name, fault):
        """The acceptance test: a refund lands, its reply is lost, and the
        credit is applied exactly once."""
        before = await _warm(limiter, name)

        with pytest.raises(RuntimeError, match="the work failed"):
            async with limiter.acquire("e", "r", {name: 10}):
                assert await _consumed(limiter, name) == before + 10
                faults.sends.clear()
                faults.lose("UpdateItem", match=_is_bucket, **fault)
                raise RuntimeError("the work failed")

        assert faults.count("UpdateItem", _is_bucket) == 1
        assert await _consumed(limiter, name) == before

    @pytest.mark.parametrize("name", ["rpm", "rpd"])
    async def test_an_adjustment_is_applied_once(self, limiter, faults, name):
        before = await _warm(limiter, name)

        with pytest.raises(ReadTimeoutError):
            async with limiter.acquire("e", "r", {name: 10}) as lease:
                await lease.adjust(**{name: 5})
                faults.sends.clear()
                faults.lose("UpdateItem", match=_is_bucket)

        assert faults.count("UpdateItem", _is_bucket) == 1
        assert await _consumed(limiter, name) == before + 15

    @pytest.mark.parametrize("name", ["rpm", "rpd"])
    async def test_a_release_is_applied_once(self, limiter, faults, name):
        """A release is a refund written on exit: lost, it is not sent again,
        and the error reaches the caller as any failed adjustment does."""
        before = await _warm(limiter, name)

        with pytest.raises(ReadTimeoutError):
            async with limiter.acquire("e", "r", {name: 10}) as lease:
                await lease.release(**{name: 4})
                faults.sends.clear()
                faults.lose("UpdateItem", match=_is_bucket)

        assert faults.count("UpdateItem", _is_bucket) == 1
        assert await _consumed(limiter, name) == before + 6

    @pytest.mark.parametrize("name", ["rpm", "rpd"])
    async def test_a_one_item_commit_is_applied_once(self, limiter, faults, name):
        """A slow-path commit of one item goes out as a plain `UpdateItem`,
        which takes no `ClientRequestToken`."""
        before = await _warm(limiter, name)
        slow = RateLimiter(repository=limiter._repository, speculative_writes=False)
        faults.sends.clear()
        faults.lose("UpdateItem", match=_is_bucket)

        with pytest.raises(RateLimiterUnavailable):
            async with slow.acquire("e", "r", {name: 10}):
                pass

        assert faults.count("UpdateItem", _is_bucket) == 1
        assert faults.count("TransactWriteItems") == 0
        assert await _consumed(limiter, name) == before + 10

    async def test_under_allow_the_request_is_admitted(self, limiter, faults):
        """The accepted cost: the debit landed, its reply was lost, and under
        `on_unavailable=allow` the caller is admitted on a degraded lease."""
        before = await _warm(limiter, "rpm")
        faults.lose("UpdateItem", match=_is_bucket)

        async with limiter.acquire(
            "e", "r", {"rpm": 10}, on_unavailable=OnUnavailable.ALLOW
        ) as lease:
            assert lease.consumed == {}

        assert await _consumed(limiter, "rpm") == before + 10


class TestWhatIsStillRetried:
    """Only a single-item bucket write with an unknown outcome is held back."""

    @pytest.mark.parametrize(
        "code", ["ProvisionedThroughputExceededException", "ThrottlingException"]
    )
    async def test_a_throttled_bucket_write_is_sent_again(self, limiter, faults, code):
        """A throttle is a refusal: nothing was written, so re-sending is safe."""
        before = await _warm(limiter, "rpm")
        faults.sends.clear()
        faults.lose("UpdateItem", match=_is_bucket, status=400, code=code, land=False)

        async with limiter.acquire("e", "r", {"rpm": 10}):
            pass

        assert faults.count("UpdateItem", _is_bucket) == 2
        assert await _consumed(limiter, "rpm") == before + 10

    async def test_a_config_write_is_sent_again(self, limiter, faults):
        """A config item is a full-replace `PutItem`: the same item twice."""
        faults.lose("PutItem")

        await limiter.set_limits("e", [RATE], resource="r")

        assert faults.count("PutItem") == 2
        assert await limiter.get_limits("e", resource="r") == [RATE]

    async def test_a_read_is_sent_again(self, limiter, faults):
        await limiter.set_limits("e", [RATE], resource="r")
        faults.sends.clear()
        faults.lose("GetItem")

        assert await _warm(limiter, "rpm") == 2
        assert faults.count("GetItem") >= 2


class TestTransactionIsIdempotent:
    """The lease commit of more than one item is a `TransactWriteItems`."""

    @pytest.fixture
    async def faults(self, limiter):
        client = await limiter._repository._get_client()
        faults = ReplyFaults(client, idempotent_transactions=True)
        yield faults
        faults.restore()

    @pytest.mark.parametrize("name", ["rpm", "rpd"])
    async def test_a_commit_whose_reply_is_lost_debits_once(self, limiter, faults, name):
        """A new bucket's commit is its `Put` and the owner check. The re-send
        carries the same token, so DynamoDB answers it without applying it."""
        await limiter.set_limits("e", [LIMITS[name]], resource="r")
        faults.lose("TransactWriteItems", match=_commits_a_bucket)

        async with limiter.acquire("e", "r", {name: 10}) as lease:
            assert lease.consumed == {name: 10}

        first, resent = faults.tokens(_commits_a_bucket)
        assert first is not None and first == resent
        assert await _consumed(limiter, name) == 10

    async def test_every_send_of_ours_has_its_own_token(self, limiter, faults):
        """A token is never reused with a different payload: only the SDK's
        re-send of one call shares it."""
        for entity in ("a", "b", "c"):
            await limiter.set_limits(entity, [RATE], resource="r")
            async with limiter.acquire(entity, "r", {"rpm": 1}):
                pass

        tokens = faults.tokens(_commits_a_bucket)
        assert len(tokens) == 3 and None not in tokens
        assert len(set(tokens)) == 3


class TestTheRetryHook:
    """The hook stops a re-send by raising, which works on every botocore.

    botocore honours a `False` from a `needs-retry` handler only since 2026;
    before that it read `False` as "retry after 0 seconds", so a hook that
    returned it would re-send at once, and forever on a persistent 5xx.
    """

    BUCKET = {"Key": {"PK": {"S": "ns/BUCKET#e#r#0"}, "SK": {"S": "#STATE"}}}
    CONFIG = {"Item": {"PK": {"S": "ns/ENTITY#e"}, "SK": {"S": "#CONFIG#r"}}}
    OPERATION = SimpleNamespace(name="UpdateItem")

    def _request(self, params):
        context = {}
        _mark_bucket_write(params=params, context=context)
        return {"context": context}

    def _decide(self, params, response=None, caught_exception=None, attempts=1):
        return _stop_ambiguous_resend(
            request_dict=self._request(params),
            response=response,
            caught_exception=caught_exception,
            operation=self.OPERATION,
            attempts=attempts,
        )

    @staticmethod
    def _answer(status, code):
        return SimpleNamespace(status_code=status), {"Error": {"Code": code, "Message": "x"}}

    def test_a_lost_reply_raises_the_transport_error(self):
        error = ReadTimeoutError(endpoint_url="https://dynamodb")
        with pytest.raises(ReadTimeoutError) as raised:
            self._decide(self.BUCKET, caught_exception=error)
        assert raised.value is error

    @pytest.mark.parametrize(
        ("status", "code"),
        [
            (500, "InternalServerError"),
            (503, "ServiceUnavailable"),
            (408, "RequestTimeout"),
            (400, "RequestTimeoutException"),
        ],
    )
    def test_an_unknown_outcome_raises_the_service_error(self, status, code):
        with pytest.raises(ClientError) as raised:
            self._decide(self.BUCKET, response=self._answer(status, code), attempts=1)
        assert raised.value.response["Error"]["Code"] == code
        assert raised.value.operation_name == "UpdateItem"

    @pytest.mark.parametrize(
        ("status", "code"),
        [
            (200, None),
            (400, "ConditionalCheckFailedException"),
            (400, "ProvisionedThroughputExceededException"),
            (400, "ThrottlingException"),
            (400, "TransactionConflictException"),
        ],
    )
    def test_a_known_outcome_is_left_to_the_sdk(self, status, code):
        response = (
            (SimpleNamespace(status_code=status), {})
            if code is None
            else self._answer(status, code)
        )
        assert self._decide(self.BUCKET, response=response) is None

    def test_a_put_of_a_bucket_item_is_marked(self):
        put = {"Item": self.BUCKET["Key"]}
        with pytest.raises(ReadTimeoutError):
            self._decide(put, caught_exception=ReadTimeoutError(endpoint_url="https://d"))

    def test_another_item_is_left_to_the_sdk(self):
        error = ReadTimeoutError(endpoint_url="https://dynamodb")
        assert self._decide(self.CONFIG, caught_exception=error) is None
        assert self._decide(self.CONFIG, response=self._answer(500, "InternalServerError")) is None

    def test_an_entity_named_like_a_bucket_is_not_a_bucket(self):
        config = {"Key": {"PK": {"S": "ns/ENTITY#x/BUCKET#y"}, "SK": {"S": "#META"}}}
        error = ReadTimeoutError(endpoint_url="https://dynamodb")
        assert self._decide(config, caught_exception=error) is None


class TestSyncClient:
    """The generated sync repository registers the same hook on boto3."""

    def _consumed(self, limiter):
        repo = limiter._repository
        item = repo._get_client().get_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(repo._namespace_id, "e", "r", 0)},
                "SK": {"S": schema.sk_state()},
            },
            ConsistentRead=True,
        )
        return int(item["Item"]["b_rpm_tc"]["N"]) // 1000

    def _warm(self, limiter):
        limiter.set_limits("e", [RATE], resource="r")
        for _ in range(2):
            with limiter.acquire("e", "r", {"rpm": 1}):
                pass
        return self._consumed(limiter)

    @pytest.mark.parametrize("fault", FAULTS)
    def test_a_speculative_debit_is_applied_once(self, sync_limiter: SyncRateLimiter, fault):
        before = self._warm(sync_limiter)
        faults = ReplyFaults(sync_limiter._repository._get_client())
        faults.lose("UpdateItem", match=_is_bucket, **fault)

        with pytest.raises(RateLimiterUnavailable):
            with sync_limiter.acquire("e", "r", {"rpm": 10}):
                pass

        faults.restore()
        assert faults.count("UpdateItem", _is_bucket) == 1
        assert self._consumed(sync_limiter) == before + 10

    def test_a_rollback_is_applied_once(self, sync_limiter: SyncRateLimiter):
        before = self._warm(sync_limiter)
        faults = ReplyFaults(sync_limiter._repository._get_client())

        with pytest.raises(RuntimeError, match="the work failed"):
            with sync_limiter.acquire("e", "r", {"rpm": 10}):
                faults.sends.clear()
                faults.lose("UpdateItem", match=_is_bucket)
                raise RuntimeError("the work failed")

        faults.restore()
        assert faults.count("UpdateItem", _is_bucket) == 1
        assert self._consumed(sync_limiter) == before

    def test_a_throttled_bucket_write_is_sent_again(self, sync_limiter: SyncRateLimiter):
        before = self._warm(sync_limiter)
        faults = ReplyFaults(sync_limiter._repository._get_client())
        faults.lose(
            "UpdateItem", match=_is_bucket, status=400, code="ThrottlingException", land=False
        )

        with sync_limiter.acquire("e", "r", {"rpm": 10}):
            pass

        faults.restore()
        assert faults.count("UpdateItem", _is_bucket) == 2
        assert self._consumed(sync_limiter) == before + 10
