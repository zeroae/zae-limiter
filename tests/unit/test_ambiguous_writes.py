"""A bucket write whose outcome is unknown is never sent twice (#731).

Refunds, debits and adjustments are `ADD`s: applied twice, a refund
over-admits and a debit under-admits. botocore re-sends a request whose reply
never arrived, or arrived as a 5xx, so a write that landed was applied again.
A single-item bucket write is now sent once when its outcome is unknown; a
multi-item transaction is re-sent under its `ClientRequestToken`, which
DynamoDB answers without applying it again. A stamp, which writes the same
values when sent twice or is refused, keeps the SDK's retries.

Each test lets a write land, replaces its reply below the SDK's retry loop
(`tests/fixtures/lost_reply.py`) and counts what reached DynamoDB.
"""

from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError

from tests.fixtures.lost_reply import ReplyFaults, commits_a_bucket, is_bucket
from zae_limiter import Limit, OnUnavailable, RateLimiter, SyncRateLimiter, schema, sync_repository
from zae_limiter.exceptions import RateLimiterUnavailable
from zae_limiter.repository import _mark_bucket_write, _resendable, _stop_ambiguous_resend

RATE = Limit.per_minute("rpm", 1000)
QUOTA = Limit.quota("rpd", 1000, cron="0 0 * * *")
LIMITS = {"rpm": RATE, "rpd": QUOTA}
# A refusal DynamoDB gives when a transaction is writing the item.
_CONFLICT = {"status": 400, "code": "TransactionConflictException"}


def _key(repo, shard=0):
    return {
        "PK": {"S": schema.pk_bucket(repo._namespace_id, "e", "r", shard)},
        "SK": {"S": schema.sk_state()},
    }


async def _bucket(limiter, shard=0):
    repo = limiter._repository
    client = await repo._get_client()
    reply = await client.get_item(
        TableName=repo.table_name, Key=_key(repo, shard), ConsistentRead=True
    )
    return reply["Item"]


async def _consumed(limiter, name):
    """The bucket's consumption counter for one limit, in tokens."""
    return int((await _bucket(limiter))[f"b_{name}_tc"]["N"]) // 1000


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
    # The write landed and answered 200, but the body fails its checksum:
    # the SDK re-sends on that as well.
    pytest.param({"corrupt": True}, id="bad-checksum"),
]


class TestSingleItemBucketWriteIsSentOnce:
    """The reproduction on #731: limit 1000, amount 10, the first write lands."""

    @pytest.mark.parametrize("fault", FAULTS)
    @pytest.mark.parametrize("name", ["rpm", "rpd"])
    async def test_a_speculative_debit_is_applied_once(self, limiter, faults, name, fault):
        before = await _warm(limiter, name)
        faults.sends.clear()
        faults.lose("UpdateItem", match=is_bucket, **fault)

        with pytest.raises(RateLimiterUnavailable):
            async with limiter.acquire("e", "r", {name: 10}):
                pass

        assert faults.count("UpdateItem", is_bucket) == 1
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
                faults.lose("UpdateItem", match=is_bucket, **fault)
                raise RuntimeError("the work failed")

        assert faults.count("UpdateItem", is_bucket) == 1
        assert await _consumed(limiter, name) == before

    @pytest.mark.parametrize("name", ["rpm", "rpd"])
    async def test_an_adjustment_is_applied_once(self, limiter, faults, name):
        before = await _warm(limiter, name)

        with pytest.raises(ReadTimeoutError):
            async with limiter.acquire("e", "r", {name: 10}) as lease:
                await lease.adjust(**{name: 5})
                faults.sends.clear()
                faults.lose("UpdateItem", match=is_bucket)

        assert faults.count("UpdateItem", is_bucket) == 1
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
                faults.lose("UpdateItem", match=is_bucket)

        assert faults.count("UpdateItem", is_bucket) == 1
        assert await _consumed(limiter, name) == before + 6

    @pytest.mark.parametrize("name", ["rpm", "rpd"])
    async def test_a_one_item_commit_is_applied_once(self, limiter, faults, name):
        """A slow-path commit of one item goes out as a plain `UpdateItem`,
        which takes no `ClientRequestToken`."""
        before = await _warm(limiter, name)
        slow = RateLimiter(repository=limiter._repository, speculative_writes=False)
        faults.sends.clear()
        faults.lose("UpdateItem", match=is_bucket)

        with pytest.raises(RateLimiterUnavailable):
            async with slow.acquire("e", "r", {name: 10}):
                pass

        assert faults.count("UpdateItem", is_bucket) == 1
        assert faults.count("TransactWriteItems") == 0
        assert await _consumed(limiter, name) == before + 10

    async def test_under_allow_the_request_is_admitted(self, limiter, faults):
        """The accepted cost: the debit landed, its reply was lost, and under
        `on_unavailable=allow` the caller is admitted on a degraded lease."""
        before = await _warm(limiter, "rpm")
        faults.lose("UpdateItem", match=is_bucket)

        async with limiter.acquire(
            "e", "r", {"rpm": 10}, on_unavailable=OnUnavailable.ALLOW
        ) as lease:
            assert lease.consumed == {}

        assert await _consumed(limiter, "rpm") == before + 10

    async def test_a_refund_whose_reply_is_lost_is_not_hidden_by_a_cached_state(
        self, limiter, faults
    ):
        """The refund may have landed, so the state cached before it is
        forgotten: the next request asks DynamoDB, which has the tokens."""
        await limiter.set_limits("e", [Limit.per_minute("rpm", 10)], resource="r")
        async with limiter.acquire("e", "r", {"rpm": 1}):
            pass

        with pytest.raises(RuntimeError, match="the work failed"):
            async with limiter.acquire("e", "r", {"rpm": 9}):
                faults.lose("UpdateItem", match=is_bucket)
                raise RuntimeError("the work failed")

        async with limiter.acquire("e", "r", {"rpm": 5}) as lease:
            assert lease.consumed == {"rpm": 5}


class TestWhatIsStillRetried:
    """Only a single-item bucket write with an unknown outcome is held back."""

    @pytest.mark.parametrize(
        "code", ["ProvisionedThroughputExceededException", "ThrottlingException"]
    )
    async def test_a_throttled_bucket_write_is_sent_again(self, limiter, faults, code):
        """A throttle is a refusal: nothing was written, so re-sending is safe."""
        before = await _warm(limiter, "rpm")
        faults.sends.clear()
        faults.lose("UpdateItem", match=is_bucket, status=400, code=code, land=False)

        async with limiter.acquire("e", "r", {"rpm": 10}):
            pass

        assert faults.count("UpdateItem", is_bucket) == 2
        assert await _consumed(limiter, "rpm") == before + 10

    async def test_a_config_write_is_sent_again(self, limiter, faults):
        """A config item is not a bucket item: its writes keep the SDK's retries."""
        faults.lose("PutItem")

        await limiter.set_limits("e", [RATE], resource="r")

        assert faults.count("PutItem") == 2
        assert await limiter.get_limits("e", resource="r") == [RATE]

    async def test_a_read_is_sent_again(self, limiter, faults):
        await _warm(limiter, "rpm")
        faults.sends.clear()
        faults.lose("GetItem", match=is_bucket)

        assert await _consumed(limiter, "rpm") == 2
        assert faults.count("GetItem", is_bucket) == 2


class TestAStampIsStillRetried:
    """A stamp sent twice changes nothing more, and its callers count on the retries.

    Without them one transient 5xx on a sibling's shard-count stamp left that
    shard on its old count, and so on too large a share, for good.
    """

    async def test_a_shard_count_stamp_that_got_a_500_is_sent_again(self, limiter, faults):
        await _warm(limiter, "rpm")
        repo = limiter._repository
        client = await repo._get_client()
        for shard in (0, 1):
            sibling = {**await _bucket(limiter), **_key(repo, shard), "shard_count": {"N": "2"}}
            await client.put_item(TableName=repo.table_name, Item=sibling)
        faults.sends.clear()
        faults.lose("UpdateItem", match=is_bucket, status=500, land=False)

        generation = int((await _bucket(limiter)).get("sgen", {"N": "0"})["N"])
        assert await repo._propagate_shard_count("e", "r", 2, 4, generation) == 1

        assert faults.count("UpdateItem", is_bucket) == 2
        assert (await _bucket(limiter, shard=1))["shard_count"] == {"N": "4"}

    async def test_a_limit_change_that_got_a_500_still_reaches_the_bucket(self, limiter, faults):
        await _warm(limiter, "rpm")
        faults.sends.clear()
        faults.lose("UpdateItem", match=is_bucket, status=500, land=False)

        await limiter.set_limits("e", [Limit.per_minute("rpm", 500)], resource="r")

        first, resent = [body for name, body in faults.sends if is_bucket(body)][:2]
        assert first == resent
        assert (await _bucket(limiter))["b_rpm_cp"] == {"N": "500000"}

    async def test_a_disable_stamp_whose_reply_is_lost_is_sent_again(self, limiter, faults):
        await _warm(limiter, "rpm")
        faults.sends.clear()
        faults.lose("UpdateItem", match=is_bucket)

        await limiter._repository.disable_entity("e", resource="r")

        assert faults.count("UpdateItem", is_bucket) == 2
        assert (await _bucket(limiter))["disabled"] == {"BOOL": True}

    async def test_a_doubling_whose_reply_is_lost_still_reaches_the_siblings(self, limiter, faults):
        """The re-send fails on the count our own first send wrote. Read as
        another client's doubling, nobody updated the siblings: 1250 admitted
        against 1000 the next day."""
        await _warm(limiter, "rpd")
        repo = limiter._repository
        client = await repo._get_client()
        for shard in (0, 1):
            sibling = {**await _bucket(limiter), **_key(repo, shard), "shard_count": {"N": "2"}}
            await client.put_item(TableName=repo.table_name, Item=sibling)
        faults.lose("UpdateItem", match=is_bucket)

        assert await repo.bump_shard_count("e", "r", 2) == 4

        assert (await _bucket(limiter, shard=1))["shard_count"] == {"N": "4"}

    async def test_a_doubling_another_client_won_costs_no_sibling_write(self, limiter, faults):
        await _warm(limiter, "rpd")
        repo = limiter._repository
        client = await repo._get_client()
        for shard, count in ((0, "4"), (1, "2")):
            sibling = {**await _bucket(limiter), **_key(repo, shard), "shard_count": {"N": count}}
            await client.put_item(TableName=repo.table_name, Item=sibling)
        faults.sends.clear()

        assert await repo.bump_shard_count("e", "r", 2) == 4

        assert faults.count("UpdateItem", is_bucket) == 1

    async def test_a_raise_marker_whose_reply_is_lost_does_not_stop_the_raise(
        self, limiter, faults
    ):
        """The re-send finds our own marker. Read as another raise's, the
        raise gave up and left the marker to refuse writes for 2 s."""
        await _warm(limiter, "rpm")
        faults.lose("UpdateItem", match=is_bucket)

        assert await limiter._repository.raise_shards("e", "r", 1) == 2

        assert schema.BUCKET_FIELD_RAISE not in await _bucket(limiter)

    async def test_a_doubling_is_recognised_across_a_conflict_retry(self, limiter, faults):
        """The SDK's re-send meets a transaction conflict, and our own retry of
        that is a new call that counts no re-send of its own."""
        await _warm(limiter, "rpd")
        repo = limiter._repository
        client = await repo._get_client()
        for shard in (0, 1):
            sibling = {**await _bucket(limiter), **_key(repo, shard), "shard_count": {"N": "2"}}
            await client.put_item(TableName=repo.table_name, Item=sibling)
        faults.lose("UpdateItem", match=is_bucket)
        faults.lose("UpdateItem", match=is_bucket, land=False, **_CONFLICT)

        assert await repo.bump_shard_count("e", "r", 2) == 4

        assert (await _bucket(limiter, shard=1))["shard_count"] == {"N": "4"}

    async def test_a_raise_marker_is_recognised_across_a_conflict_retry(self, limiter, faults):
        await _warm(limiter, "rpm")
        faults.lose("UpdateItem", match=is_bucket)
        faults.lose("UpdateItem", match=is_bucket, land=False, **_CONFLICT)

        assert await limiter._repository.raise_shards("e", "r", 1) == 2

        assert schema.BUCKET_FIELD_RAISE not in await _bucket(limiter)

    async def test_a_conflict_on_the_first_send_is_not_a_re_send(self, limiter, faults):
        """Nothing landed before the conflict, so a failed condition after it
        is another client's doubling: no sibling write."""
        await _warm(limiter, "rpd")
        repo = limiter._repository
        client = await repo._get_client()
        for shard, count in ((0, "4"), (1, "2")):
            sibling = {**await _bucket(limiter), **_key(repo, shard), "shard_count": {"N": count}}
            await client.put_item(TableName=repo.table_name, Item=sibling)
        faults.sends.clear()
        faults.lose("UpdateItem", match=is_bucket, land=False, **_CONFLICT)

        assert await repo.bump_shard_count("e", "r", 2) == 4

        assert faults.count("UpdateItem", is_bucket) == 2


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
        faults.lose("TransactWriteItems", match=commits_a_bucket)

        async with limiter.acquire("e", "r", {name: 10}) as lease:
            assert lease.consumed == {name: 10}

        first, resent = faults.tokens(commits_a_bucket)
        assert first is not None and first == resent
        assert await _consumed(limiter, name) == 10

    async def test_every_send_of_ours_has_its_own_token(self, limiter, faults):
        """A token is never reused with a different payload: only the SDK's
        re-send of one call shares it."""
        for entity in ("a", "b", "c"):
            await limiter.set_limits(entity, [RATE], resource="r")
            async with limiter.acquire(entity, "r", {"rpm": 1}):
                pass

        tokens = faults.tokens(commits_a_bucket)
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
    LOST = ReadTimeoutError(endpoint_url="https://dynamodb")

    @staticmethod
    def _request(params):
        context = {}
        _mark_bucket_write(params=params, context=context)
        return {"context": context}

    async def _decide(self, request, response=None, caught_exception=None):
        return await _stop_ambiguous_resend(
            request_dict=request,
            response=response,
            caught_exception=caught_exception,
            operation=SimpleNamespace(name="UpdateItem"),
            error_for=lambda code: ClientError,
        )

    async def test_a_lost_reply_raises_the_transport_error(self):
        with pytest.raises(ReadTimeoutError) as raised:
            await self._decide(self._request(self.BUCKET), caught_exception=self.LOST)
        assert raised.value is self.LOST

    @pytest.mark.parametrize("code", ["RequestTimeoutException", "PriorRequestNotComplete"])
    async def test_a_code_the_sdk_re_sends_on_leaves_the_outcome_unknown(self, code):
        """Whatever HTTP status carries it."""
        answer = SimpleNamespace(status_code=400), {"Error": {"Code": code, "Message": "x"}}
        with pytest.raises(ClientError) as raised:
            await self._decide(self._request(self.BUCKET), response=answer)
        assert raised.value.response["Error"]["Code"] == code
        assert raised.value.operation_name == "UpdateItem"

    async def test_an_event_with_neither_a_reply_nor_an_error_decides_nothing(self):
        assert await self._decide(self._request(self.BUCKET)) is None

    async def test_a_put_of_a_bucket_item_is_marked(self):
        put = {"Item": self.BUCKET["Key"]}
        with pytest.raises(ReadTimeoutError):
            await self._decide(self._request(put), caught_exception=self.LOST)

    async def test_another_item_is_left_to_the_sdk(self):
        assert await self._decide(self._request(self.CONFIG), caught_exception=self.LOST) is None

    async def test_an_entity_named_like_a_bucket_is_not_a_bucket(self):
        config = {"Key": {"PK": {"S": "ns/ENTITY#x/BUCKET#y"}, "SK": {"S": "#META"}}}
        assert await self._decide(self._request(config), caught_exception=self.LOST) is None

    async def test_only_the_stamp_itself_is_left_to_the_sdk(self):
        """Not a write started while the stamp is in flight, nor the next one."""
        with _resendable():
            stamp = self._request(self.BUCKET)
            started_meanwhile = self._request(self.BUCKET)
        assert await self._decide(stamp, caught_exception=self.LOST) is None
        for request in (started_meanwhile, self._request(self.BUCKET)):
            with pytest.raises(ReadTimeoutError):
                await self._decide(request, caught_exception=self.LOST)


class TestSyncClient:
    """The generated sync repository registers the same hook on boto3."""

    @pytest.fixture
    def faults(self, sync_limiter):
        faults = ReplyFaults(sync_limiter._repository._get_client(), idempotent_transactions=True)
        yield faults
        faults.restore()

    def _consumed(self, limiter):
        repo = limiter._repository
        item = repo._get_client().get_item(
            TableName=repo.table_name, Key=_key(repo), ConsistentRead=True
        )
        return int(item["Item"]["b_rpm_tc"]["N"]) // 1000

    def _warm(self, limiter):
        limiter.set_limits("e", [RATE], resource="r")
        for _ in range(2):
            with limiter.acquire("e", "r", {"rpm": 1}):
                pass
        return self._consumed(limiter)

    @pytest.mark.parametrize("fault", FAULTS)
    def test_a_speculative_debit_is_applied_once(self, sync_limiter, faults, fault):
        before = self._warm(sync_limiter)
        faults.sends.clear()
        faults.lose("UpdateItem", match=is_bucket, **fault)

        with pytest.raises(RateLimiterUnavailable):
            with sync_limiter.acquire("e", "r", {"rpm": 10}):
                pass

        assert faults.count("UpdateItem", is_bucket) == 1
        assert self._consumed(sync_limiter) == before + 10

    @pytest.mark.parametrize("fault", FAULTS)
    def test_a_rollback_is_applied_once(self, sync_limiter, faults, fault):
        before = self._warm(sync_limiter)

        with pytest.raises(RuntimeError, match="the work failed"):
            with sync_limiter.acquire("e", "r", {"rpm": 10}):
                faults.sends.clear()
                faults.lose("UpdateItem", match=is_bucket, **fault)
                raise RuntimeError("the work failed")

        assert faults.count("UpdateItem", is_bucket) == 1
        assert self._consumed(sync_limiter) == before

    def test_a_one_item_commit_is_applied_once(self, sync_limiter, faults):
        before = self._warm(sync_limiter)
        slow = SyncRateLimiter(repository=sync_limiter._repository, speculative_writes=False)
        faults.sends.clear()
        faults.lose("UpdateItem", match=is_bucket)

        with pytest.raises(RateLimiterUnavailable):
            with slow.acquire("e", "r", {"rpm": 10}):
                pass

        assert faults.count("UpdateItem", is_bucket) == 1
        assert self._consumed(sync_limiter) == before + 10

    def test_a_commit_whose_reply_is_lost_debits_once(self, sync_limiter, faults):
        sync_limiter.set_limits("e", [RATE], resource="r")
        faults.lose("TransactWriteItems", match=commits_a_bucket)

        with sync_limiter.acquire("e", "r", {"rpm": 10}) as lease:
            assert lease.consumed == {"rpm": 10}

        first, resent = faults.tokens(commits_a_bucket)
        assert first is not None and first == resent
        assert self._consumed(sync_limiter) == 10

    def test_a_throttled_bucket_write_is_sent_again(self, sync_limiter, faults):
        before = self._warm(sync_limiter)
        faults.sends.clear()
        faults.lose(
            "UpdateItem", match=is_bucket, status=400, code="ThrottlingException", land=False
        )

        with sync_limiter.acquire("e", "r", {"rpm": 10}):
            pass

        assert faults.count("UpdateItem", is_bucket) == 2
        assert self._consumed(sync_limiter) == before + 10

    def test_a_stamp_is_sent_again(self, sync_limiter, faults):
        self._warm(sync_limiter)
        faults.sends.clear()
        faults.lose("UpdateItem", match=is_bucket)

        sync_limiter._repository.disable_entity("e", resource="r")

        assert faults.count("UpdateItem", is_bucket) == 2

    def test_a_raise_marker_whose_reply_is_lost_does_not_stop_the_raise(self, sync_limiter, faults):
        """boto3 reports the re-send the same way."""
        self._warm(sync_limiter)
        faults.lose("UpdateItem", match=is_bucket)

        assert sync_limiter._repository.raise_shards("e", "r", 1) == 2

    def test_the_client_is_guarded_before_another_thread_can_take_it(
        self, sync_limiter, monkeypatch
    ):
        repo = sync_limiter._repository
        repo._client = None
        published_while_guarding = []
        guard = sync_repository._guard_bucket_writes

        def watched(client):
            published_while_guarding.append(repo._client)
            guard(client)

        monkeypatch.setattr(sync_repository, "_guard_bucket_writes", watched)
        repo._get_client()

        assert published_while_guarding == [None]
