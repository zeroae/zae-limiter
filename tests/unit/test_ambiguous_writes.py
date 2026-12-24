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
from botocore.exceptions import BotoCoreError, ClientError, ReadTimeoutError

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


def _doubles_shard_0(body):
    key = body.get("Key", {}).get("PK", {}).get("S", "")
    return key.endswith("#0") and body.get("UpdateExpression") == "SET shard_count = :new"


def _stamps_a_sibling(body):
    key = body.get("Key", {}).get("PK", {}).get("S", "")
    return (
        is_bucket(body)
        and not key.endswith("#0")
        and body.get("UpdateExpression") == "SET shard_count = :new"
    )


def _reads_shard_0(body):
    return body.get("Key", {}).get("PK", {}).get("S", "").endswith("/BUCKET#e#r#0")


async def _shards(limiter, count):
    """``count`` existing shards of the quota bucket, each storing that count."""
    await _warm(limiter, "rpd")
    repo = limiter._repository
    client = await repo._get_client()
    for shard in range(count):
        item = {**await _bucket(limiter), **_key(repo, shard), "shard_count": {"N": str(count)}}
        await client.put_item(TableName=repo.table_name, Item=item)
    repo._learn_shard_count("e", "r", count)
    return repo


async def _counts(limiter, shards):
    return [int((await _bucket(limiter, shard))["shard_count"]["N"]) for shard in range(shards)]


EVERY_SEND = 99
UNKNOWN = [
    pytest.param({"status": 500}, id="500"),
    pytest.param({"status": 503, "code": "ServiceUnavailable"}, id="503"),
    pytest.param({}, id="no-reply"),
]


@pytest.fixture
def no_backoff(monkeypatch):
    """The SDK's waits between its own re-sends, skipped."""
    import asyncio

    real = asyncio.sleep

    async def soon(_delay, *args, **kwargs):
        await real(0)

    monkeypatch.setattr(asyncio, "sleep", soon)


def _recoded(code: str):
    """A client wrapper's own ``ClientError``: a reply's code, and none of its metadata."""

    def raised() -> ClientError:
        return ClientError({"Error": {"Code": code}}, "UpdateItem")

    raised.__name__ = code
    return raised


async def _wrap_updates(repo, monkeypatch, wrapper) -> None:
    """A client wrapper that raises ``wrapper`` from each ``UpdateItem`` error."""
    client = await repo._get_client()
    update = client.update_item

    async def wrapping(**kwargs):
        try:
            return await update(**kwargs)
        except ClientError as exc:
            raise wrapper() from exc

    monkeypatch.setattr(client, "update_item", wrapping)


@pytest.mark.usefixtures("no_backoff")
class TestADoublingWhoseOutcomeStaysUnknown:
    """Shard 0's doubling landed and every send answered an error (#888).

    The re-send that fails on the count our own first send wrote is recognised
    (#731). When no send gets a reply that settles it, the error used to be
    raised before any sibling was stamped: shard 0 on the new count, every
    other shard on the old one and so on too large a share, 1250 admitted
    against 1000 the next day. One strongly consistent read of shard 0 now
    says whether the doubling landed.
    """

    @pytest.mark.parametrize("fault", UNKNOWN)
    async def test_the_siblings_are_stamped_at_once(self, limiter, faults, fault):
        repo = await _shards(limiter, 2)
        faults.sends.clear()
        faults.lose("UpdateItem", match=_doubles_shard_0, times=EVERY_SEND, **fault)

        assert await repo.bump_shard_count("e", "r", 2) == 4

        assert faults.count("GetItem", _reads_shard_0) == 1
        assert await _counts(limiter, 2) == [4, 4]
        assert repo._entity_cache[(repo._namespace_id, "e")][2]["r"] == 4

    async def test_a_conflict_that_outlasts_every_retry_of_a_re_send(self, limiter, faults):
        """The first send landed and lost its reply; every send after it met a
        transaction conflict. The doubling was skipped though shard 0 held the
        new count, and the sibling kept the old one."""
        repo = await _shards(limiter, 2)
        faults.lose("UpdateItem", match=_doubles_shard_0)
        faults.lose("UpdateItem", match=_doubles_shard_0, land=False, times=EVERY_SEND, **_CONFLICT)

        assert await repo.bump_shard_count("e", "r", 2) == 4

        assert await _counts(limiter, 2) == [4, 4]

    @pytest.mark.parametrize("fault", UNKNOWN)
    async def test_a_doubling_that_did_not_land_still_fails(self, limiter, faults, fault):
        repo = await _shards(limiter, 2)
        faults.sends.clear()
        faults.lose("UpdateItem", match=_doubles_shard_0, land=False, times=EVERY_SEND, **fault)

        with pytest.raises((ClientError, ReadTimeoutError)):
            await repo.bump_shard_count("e", "r", 2)

        assert faults.count("GetItem", _reads_shard_0) == 1
        assert faults.count("UpdateItem", _stamps_a_sibling) == 0
        assert await _counts(limiter, 2) == [2, 2]

    async def test_a_refusal_that_settles_the_outcome_costs_no_read(self, limiter, faults):
        repo = await _shards(limiter, 2)
        faults.sends.clear()
        faults.lose(
            "UpdateItem", match=_doubles_shard_0, land=False, status=400, code="ValidationException"
        )

        with pytest.raises(ClientError):
            await repo.bump_shard_count("e", "r", 2)

        assert faults.count("GetItem") == 0

    async def test_a_read_that_fails_leaves_the_error_as_it_was(self, limiter, faults):
        repo = await _shards(limiter, 2)
        faults.lose("UpdateItem", match=_doubles_shard_0, status=500, times=EVERY_SEND)
        faults.lose("GetItem", match=_reads_shard_0, status=500, land=False, times=EVERY_SEND)

        with pytest.raises(ClientError) as failure:
            await repo.bump_shard_count("e", "r", 2)

        assert failure.value.operation_name == "UpdateItem"

    @pytest.mark.parametrize("shards", [1, 2])
    async def test_a_re_send_that_is_denied_is_raised_once_settled(self, limiter, faults, shards):
        """The first send landed and answered a 500, the re-send was denied. With
        one shard there is no sibling stamp to meet the same denial, and the
        doubling returned as if nothing had been refused (#751)."""
        repo = await _shards(limiter, shards)
        faults.lose("UpdateItem", match=_doubles_shard_0, status=500)
        faults.lose(
            "UpdateItem",
            match=_doubles_shard_0,
            land=False,
            status=400,
            code="AccessDeniedException",
            times=EVERY_SEND,
        )

        with pytest.raises(ClientError) as failure:
            await repo.bump_shard_count("e", "r", shards)

        assert failure.value.response["Error"]["Code"] == "AccessDeniedException"
        assert await _counts(limiter, shards) == [2 * shards] * shards
        assert repo._entity_cache[(repo._namespace_id, "e")][2]["r"] == 2 * shards

    @pytest.mark.parametrize("wrapper", [BotoCoreError, RuntimeError])
    async def test_a_wrapper_s_own_error_is_settled_too(
        self, limiter, faults, monkeypatch, wrapper
    ):
        """A client wrapper may raise any class of its own; none of them is
        DynamoDB's answer, so shard 0 is asked. A plain ``RuntimeError`` skipped
        that, and the sibling kept the old count (``[4, 2]``)."""
        repo = await _shards(limiter, 2)
        faults.lose("UpdateItem", match=_doubles_shard_0, status=500, times=EVERY_SEND)
        await _wrap_updates(repo, monkeypatch, wrapper)

        assert await repo.bump_shard_count("e", "r", 2) == 4

        assert await _counts(limiter, 2) == [4, 4]

    @pytest.mark.parametrize(
        "wrapper",
        [
            BotoCoreError,
            RuntimeError,
            _recoded("ConditionalCheckFailedException"),
            _recoded("ThrottlingException"),
            _recoded("TransactionConflictException"),
        ],
    )
    async def test_a_denied_re_send_behind_a_wrapper_is_raised_too(
        self, limiter, faults, monkeypatch, wrapper
    ):
        """The same denial, raised from a client wrapper's own error (#887): the
        doubling settled it as a lost reply and returned as if nothing had been
        refused. A wrapper's own ``ClientError`` reads as a refusal of a write
        sent once, and only the denial behind it says the write was sent twice."""
        repo = await _shards(limiter, 2)
        faults.lose("UpdateItem", match=_doubles_shard_0, status=500)
        faults.lose(
            "UpdateItem",
            match=_doubles_shard_0,
            land=False,
            status=400,
            code="AccessDeniedException",
            times=EVERY_SEND,
        )
        await _wrap_updates(repo, monkeypatch, wrapper)

        with pytest.raises(ClientError) as failure:
            await repo.bump_shard_count("e", "r", 2)

        assert failure.value.response["Error"]["Code"] == "AccessDeniedException"
        assert repo._entity_cache[(repo._namespace_id, "e")][2]["r"] == 4
        assert await _counts(limiter, 2) == [4, 4]

    async def test_a_read_that_is_denied_is_raised(self, limiter, faults):
        """A missing permission does not heal (#751): it is not the write's error
        that stands, or ``acquire()`` would log it and carry on."""
        repo = await _shards(limiter, 2)
        faults.lose("UpdateItem", match=_doubles_shard_0, status=500, times=EVERY_SEND)
        faults.lose(
            "GetItem",
            match=_reads_shard_0,
            status=400,
            code="AccessDeniedException",
            land=False,
            times=EVERY_SEND,
        )

        with pytest.raises(ClientError) as failure:
            await repo.bump_shard_count("e", "r", 2)

        assert failure.value.operation_name == "GetItem"
        assert failure.value.response["Error"]["Code"] == "AccessDeniedException"

    async def test_the_next_period_admits_no_more_than_the_quota(self, limiter, faults):
        """The reproduction on #888, through ``acquire()``."""
        from tests.fixtures.sharding import drain_wcu, pinned_shard
        from zae_limiter import RateLimitExceeded

        repo = await _shards(limiter, 2)
        clock = {"now": repo._now_ms()}
        repo._now_ms = lambda: clock["now"]
        wcu = {
            name: value
            for name, value in (await _bucket(limiter)).items()
            if name.startswith("b_wcu_")
        }
        await drain_wcu(repo, "e", 0, resource="r")
        faults.lose("UpdateItem", match=_doubles_shard_0, status=500, times=EVERY_SEND)

        with pinned_shard(0):
            async with limiter.acquire("e", "r", {"rpd": 1}):
                pass

        faults.clear()
        assert (await _counts(limiter, 2)) == [4, 4]
        # Shard 0's write budget back, so the next day measures the quota alone.
        client = await repo._get_client()
        await client.put_item(TableName=repo.table_name, Item={**await _bucket(limiter), **wcu})
        repo._fill_images._wcu_anchors.clear()

        clock["now"] += 24 * 3_600_000
        admitted = 0
        for shard in range(4):
            for amount in (25, 1):
                while True:
                    try:
                        with pinned_shard(shard):
                            async with limiter.acquire("e", "r", {"rpd": amount}):
                                admitted += amount
                    except RateLimitExceeded:
                        break
        assert admitted <= QUOTA.capacity


#: What the caller was handling when it called in: a denial, but not the limiter's.
_CALLERS_OWN = ClientError(
    {"Error": {"Code": "AccessDeniedException", "Message": "the caller's own"}}, "GetObject"
)


@pytest.mark.usefixtures("no_backoff")
class TestADoublingInsideTheCallersHandler:
    """A caller handling a denial of its own is not refused for it (#891, #888).

    Python hangs what is being handled on every error raised meanwhile, so a
    doubling or a sibling's stamp that only lost its reply carried the
    caller's denial, and was raised as one: ``acquire()`` refused a request it
    had to admit.
    """

    @pytest.fixture(params=["bump", "acquire"])
    async def double(self, request, limiter):
        """Double ``e`` from two shards to four, directly or through ``acquire()``."""
        from tests.fixtures.sharding import drain_wcu, pinned_shard

        repo = await _shards(limiter, 2)

        async def bump():
            assert await repo.bump_shard_count("e", "r", 2) == 4

        async def acquire():
            with pinned_shard(0):
                async with limiter.acquire("e", "r", {"rpd": 1}):
                    pass

        if request.param == "acquire":
            await acquire()  # learns the shard count, so the next one doubles it
            await drain_wcu(repo, "e", 0, resource="r")
        return bump if request.param == "bump" else acquire

    async def test_a_doubling_whose_reply_is_lost(self, limiter, faults, double):
        faults.lose("UpdateItem", match=_doubles_shard_0, times=EVERY_SEND)

        try:
            raise _CALLERS_OWN
        except ClientError:
            await double()

        assert await _counts(limiter, 2) == [4, 4]

    async def test_a_sibling_stamp_whose_reply_is_lost(self, limiter, faults, double, caplog):
        faults.lose("UpdateItem", match=_stamps_a_sibling, land=False, times=EVERY_SEND)

        try:
            raise _CALLERS_OWN
        except ClientError:
            await double()

        assert await _counts(limiter, 2) == [4, 2]
        assert "shard_count propagation to 4" in caplog.text


@pytest.mark.usefixtures("no_backoff")
class TestADenialBehindAnotherReply:
    """A denial behind an error of any class or code is raised as itself (#891)."""

    @pytest.mark.parametrize("wrapper", [_recoded("ConditionalCheckFailedException"), RuntimeError])
    @pytest.mark.parametrize("denied", [_doubles_shard_0, _stamps_a_sibling])
    async def test_it_is_raised(self, limiter, faults, monkeypatch, wrapper, denied):
        repo = await _shards(limiter, 2)
        faults.lose(
            "UpdateItem", match=denied, land=False, status=400, code="AccessDeniedException"
        )
        await _wrap_updates(repo, monkeypatch, wrapper)

        with pytest.raises(ClientError) as denial:
            await repo.bump_shard_count("e", "r", 2)

        assert denial.value.response["Error"]["Code"] == "AccessDeniedException"
        doubled = denied is _stamps_a_sibling
        assert await _counts(limiter, 2) == [4 if doubled else 2, 2]


@pytest.mark.usefixtures("no_backoff")
class TestADeniedSiblingStamp:
    """A sibling's stamp that IAM refuses is raised, not logged (#888).

    Every failed stamp used to be one warning, so a missing permission left
    the siblings on the old count for good with nothing above a warning.
    """

    _DENIED = {"status": 400, "code": "AccessDeniedException", "land": False}

    async def test_it_is_raised_once_every_sibling_was_tried(self, limiter, faults):
        repo = await _shards(limiter, 4)
        faults.lose(
            "UpdateItem",
            match=lambda body: _stamps_a_sibling(body) and body["Key"]["PK"]["S"].endswith("#1"),
            **self._DENIED,
        )

        with pytest.raises(ClientError) as denial:
            await repo.bump_shard_count("e", "r", 4)

        assert denial.value.response["Error"]["Code"] == "AccessDeniedException"
        # Shard 0 doubled, and the stamps that were allowed landed.
        assert await _counts(limiter, 4) == [8, 4, 8, 8]
        assert repo._entity_cache[(repo._namespace_id, "e")][2]["r"] == 8

    @pytest.mark.parametrize("mode", [OnUnavailable.BLOCK, OnUnavailable.ALLOW])
    async def test_acquire_raises_permission_denied(self, limiter, faults, mode):
        from tests.fixtures.sharding import drain_wcu, pinned_shard
        from zae_limiter.exceptions import PermissionDenied

        repo = await _shards(limiter, 2)
        await drain_wcu(repo, "e", 0, resource="r")
        faults.lose("UpdateItem", match=_stamps_a_sibling, **self._DENIED)

        with pinned_shard(0), pytest.raises(PermissionDenied):
            async with limiter.acquire("e", "r", {"rpd": 1}, on_unavailable=mode):
                pass

    async def test_any_other_failed_stamp_is_still_a_warning(self, limiter, faults, caplog):
        repo = await _shards(limiter, 4)
        faults.lose(
            "UpdateItem",
            match=lambda body: _stamps_a_sibling(body) and body["Key"]["PK"]["S"].endswith("#1"),
            status=400,
            code="ValidationException",
            land=False,
        )

        assert await repo.bump_shard_count("e", "r", 4) == 8

        assert await _counts(limiter, 4) == [8, 4, 8, 8]
        assert "shard_count propagation to 8" in caplog.text

    async def test_a_stamp_with_no_reply_does_not_stop_the_others(self, limiter, faults, caplog):
        """A connection error is no ``ClientError``: the siblings after it are
        still stamped, and the doubling stands."""
        repo = await _shards(limiter, 4)
        faults.lose(
            "UpdateItem",
            match=lambda body: _stamps_a_sibling(body) and body["Key"]["PK"]["S"].endswith("#1"),
            land=False,
            times=EVERY_SEND,
        )

        assert await repo.bump_shard_count("e", "r", 4) == 8

        assert await _counts(limiter, 4) == [8, 4, 8, 8]
        assert "shard_count propagation to 8" in caplog.text

    async def test_a_stamp_with_no_reply_does_not_hide_a_denial(self, limiter, faults):
        """Raised at once, the first sibling's timeout was logged as the outcome
        of every stamp, and the denial on another sibling was never seen."""
        repo = await _shards(limiter, 4)
        faults.lose(
            "UpdateItem",
            match=lambda body: _stamps_a_sibling(body) and body["Key"]["PK"]["S"].endswith("#1"),
            land=False,
            times=EVERY_SEND,
        )
        faults.lose(
            "UpdateItem",
            match=lambda body: _stamps_a_sibling(body) and body["Key"]["PK"]["S"].endswith("#3"),
            **self._DENIED,
        )

        with pytest.raises(ClientError) as denial:
            await repo.bump_shard_count("e", "r", 4)

        assert denial.value.response["Error"]["Code"] == "AccessDeniedException"
        assert await _counts(limiter, 4) == [8, 4, 8, 4]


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

    def test_a_doubling_whose_outcome_stays_unknown_reaches_the_siblings(
        self, sync_limiter, faults, monkeypatch
    ):
        """#888, on the generated twin: shard 0 doubled and every send answered a 500."""
        import time

        monkeypatch.setattr(time, "sleep", lambda _delay: None)
        repo = sync_limiter._repository
        sync_limiter.set_limits("e", [QUOTA], resource="r")
        with sync_limiter.acquire("e", "r", {"rpd": 1}):
            pass
        client = repo._get_client()
        first = client.get_item(TableName=repo.table_name, Key=_key(repo))["Item"]
        for shard in (0, 1):
            item = {**first, **_key(repo, shard), "shard_count": {"N": "2"}}
            client.put_item(TableName=repo.table_name, Item=item)
        faults.lose("UpdateItem", match=_doubles_shard_0, status=500, times=EVERY_SEND)

        assert repo.bump_shard_count("e", "r", 2) == 4

        sibling = client.get_item(TableName=repo.table_name, Key=_key(repo, 1))["Item"]
        assert sibling["shard_count"] == {"N": "4"}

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
