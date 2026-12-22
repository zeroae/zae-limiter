"""A write whose reply is lost is applied once, on LocalStack (#731).

The unit tests run on moto, which ignores ``ClientRequestToken`` and has to be
told to deduplicate a transaction. Here DynamoDB itself answers: a
``TransactWriteItems`` re-sent under its token must not be applied twice, and
a single-item bucket write must not be re-sent at all.
"""

import pytest

from tests.fixtures.lost_reply import ReplyFaults
from zae_limiter import Limit
from zae_limiter.exceptions import RateLimiterUnavailable
from zae_limiter.schema import pk_bucket, sk_state

RESOURCE = "gpt-4"
RATE = Limit.per_minute("rpm", 1000)
QUOTA = Limit.quota("rpd", 1000, cron="0 0 * * *")


def _is_bucket(body: dict) -> bool:
    key = body.get("Key") or body.get("Item") or {}
    return "/BUCKET#" in key.get("PK", {}).get("S", "")


def _commits_a_bucket(body: dict) -> bool:
    return any(_is_bucket(write) for item in body["TransactItems"] for write in item.values())


async def _consumed(repo, entity_id: str, name: str) -> int:
    client = await repo._get_client()
    item = await client.get_item(
        TableName=repo.table_name,
        Key={
            "PK": {"S": pk_bucket(repo._namespace_id, entity_id, RESOURCE, 0)},
            "SK": {"S": sk_state()},
        },
        ConsistentRead=True,
    )
    return int(item["Item"][f"b_{name}_tc"]["N"]) // 1000


@pytest.mark.integration
@pytest.mark.asyncio
class TestLostReplies:
    @pytest.mark.parametrize("limit", [RATE, QUOTA], ids=["rate", "quota"])
    async def test_a_debit_and_a_rollback_are_each_applied_once(
        self, localstack_limiter, unique_name, limit
    ):
        entity_id = f"lost-{limit.name}-{unique_name}"
        repo = localstack_limiter._repository
        await repo.set_limits(entity_id, [limit], resource=RESOURCE)
        for _ in range(2):
            async with localstack_limiter.acquire(entity_id, RESOURCE, {limit.name: 1}):
                pass
        faults = ReplyFaults(await repo._get_client())
        try:
            faults.lose("UpdateItem", match=_is_bucket)
            with pytest.raises(RateLimiterUnavailable):
                async with localstack_limiter.acquire(entity_id, RESOURCE, {limit.name: 10}):
                    pass
            assert faults.count("UpdateItem", _is_bucket) == 1
            assert await _consumed(repo, entity_id, limit.name) == 12

            with pytest.raises(RuntimeError, match="the work failed"):
                async with localstack_limiter.acquire(entity_id, RESOURCE, {limit.name: 5}):
                    faults.sends.clear()
                    faults.lose("UpdateItem", match=_is_bucket)
                    raise RuntimeError("the work failed")
            assert faults.count("UpdateItem", _is_bucket) == 1
            assert await _consumed(repo, entity_id, limit.name) == 12
        finally:
            faults.restore()

    @pytest.mark.parametrize("limit", [RATE, QUOTA], ids=["rate", "quota"])
    async def test_a_commit_re_sent_under_its_token_debits_once(
        self, localstack_limiter, unique_name, limit
    ):
        """A new bucket's commit is a transaction. Its reply is lost, the SDK
        sends it again with the same ``ClientRequestToken``, and DynamoDB
        answers without applying it: the acquire succeeds with one debit."""
        entity_id = f"token-{limit.name}-{unique_name}"
        repo = localstack_limiter._repository
        await repo.set_limits(entity_id, [limit], resource=RESOURCE)
        faults = ReplyFaults(await repo._get_client())
        try:
            faults.lose("TransactWriteItems", match=_commits_a_bucket)
            async with localstack_limiter.acquire(entity_id, RESOURCE, {limit.name: 10}) as lease:
                assert lease.consumed == {limit.name: 10}
            first, resent = faults.tokens(_commits_a_bucket)
            assert first is not None and first == resent
            assert await _consumed(repo, entity_id, limit.name) == 10
        finally:
            faults.restore()
