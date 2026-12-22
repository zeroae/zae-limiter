"""A config write the SDK sent twice still fans out (#872).

A resource- or system-level setter decided its bucket fan-outs from its own
write's ``ALL_OLD`` image. Config writes keep the SDK's retries (#731 guards
bucket writes only), so when the first send landed and its reply was lost,
botocore sent it again and the caller saw the second reply: a re-sent
``PutItem`` returns the item the first send wrote (old equals new, "nothing
changed"), a re-sent ``DeleteItem`` returns nothing ("the level did not
exist"). The call returned normally, the config item was right, and no bucket
in use was touched.

The fan-outs are now predicted from a strongly consistent read of the level
taken before the write, as the provisioner's are (#739 review finding 2). The
write's image can add to that prediction and never takes from it.

Each test lets the config write land, replaces its reply below the SDK's
retry loop (``tests/fixtures/lost_reply.py``) and reads the bucket.

Not a sync-generation source: the sync twin of every setter here is generated
from the same module.
"""

from typing import Any
from unittest.mock import patch

import pytest

from tests.fixtures.lost_reply import ReplyFaults, is_bucket
from zae_limiter import Limit, Repository, __version__, schema
from zae_limiter.version import get_schema_version

RESOURCE = "gpt-4"
OLD = Limit.per_minute("rpm", 1000)
NEW = Limit.per_minute("rpm", 10)
SOFT = Limit.per_minute("rpm", 1000, soft=True)


def is_config(body: dict[str, Any]) -> bool:
    """A single-item write of a config item (``SK = #CONFIG...``)."""
    key = body.get("Key") or body.get("Item") or {}
    return key.get("SK", {}).get("S", "").startswith(schema.sk_config())


FAULTS = [
    pytest.param({}, id="no-reply"),
    pytest.param({"status": 500}, id="500"),
]


def is_delete_alone(body: dict[str, Any]) -> bool:
    """A transaction of one ``Delete``: ``delete_limits`` on an uncounted item."""
    items = body.get("TransactItems") or []
    return len(items) == 1 and "Delete" in items[0]


@pytest.fixture
async def idempotent(limiter):
    """Faults on a client whose re-sent transactions DynamoDB answers by token."""
    faults = ReplyFaults(await limiter._repository._get_client(), idempotent_transactions=True)
    yield faults
    faults.restore()


@pytest.fixture
async def faults(limiter):
    faults = ReplyFaults(await limiter._repository._get_client())
    yield faults
    faults.restore()


async def _bucket(limiter, entity_id: str = "e1", resource: str = RESOURCE) -> dict[str, Any]:
    repo = limiter._repository
    client = await repo._get_client()
    reply = await client.get_item(
        TableName=repo.table_name,
        Key={
            "PK": {"S": schema.pk_bucket(repo._namespace_id, entity_id, resource, 0)},
            "SK": {"S": schema.sk_state()},
        },
        ConsistentRead=True,
    )
    return reply["Item"]


async def _use(limiter, entity_id: str = "e1", resource: str = RESOURCE) -> None:
    """Create the entity's bucket on ``resource`` from whatever config decides it."""
    async with limiter.acquire(entity_id, resource, {"rpm": 1}):
        pass


def _soft_stamped(item: dict[str, Any], name: str = "rpm") -> bool:
    return schema.bucket_attr(name, schema.BUCKET_FIELD_SOFT) in item


async def _current_lambdas(repo) -> None:
    """Stamp the stack's Lambdas as this build: the version gates on a soft
    limit (0.17.0) and on a cascade policy (0.16.0)."""
    await repo.set_version_record(schema_version=get_schema_version(), lambda_version=__version__)


def _params(item: dict[str, Any], name: str = "rpm") -> tuple[int, int, int]:
    return (
        int(item[f"b_{name}_cp"]["N"]),
        int(item[f"b_{name}_ra"]["N"]),
        int(item[f"b_{name}_rp"]["N"]),
    )


class TestAResentSetStillFansOut:
    @pytest.mark.parametrize("fault", FAULTS)
    async def test_a_resource_level_limit_change_reaches_its_buckets(
        self, limiter, faults, fault
    ) -> None:
        repo = limiter._repository
        await repo.set_resource_defaults(RESOURCE, [OLD])
        await _use(limiter)
        assert _params(await _bucket(limiter)) == (1_000_000, 1_000_000, 60_000)

        sent = faults.count("PutItem", is_config)
        faults.lose("PutItem", match=is_config, **fault)
        await repo.set_resource_defaults(RESOURCE, [NEW])

        assert faults.count("PutItem", is_config) == sent + 2  # sent, lost, sent again
        assert _params(await _bucket(limiter)) == (10_000, 10_000, 60_000)

    @pytest.mark.parametrize("fault", FAULTS)
    async def test_a_system_level_limit_change_reaches_its_buckets(
        self, limiter, faults, fault
    ) -> None:
        repo = limiter._repository
        await repo.set_system_defaults([OLD])
        await _use(limiter)
        assert _params(await _bucket(limiter)) == (1_000_000, 1_000_000, 60_000)

        sent = faults.count("PutItem", is_config)
        faults.lose("PutItem", match=is_config, **fault)
        await repo.set_system_defaults([NEW])

        assert faults.count("PutItem", is_config) == sent + 2
        assert _params(await _bucket(limiter)) == (10_000, 10_000, 60_000)

    @pytest.mark.parametrize(
        ("first", "then", "stamped"),
        [(OLD, SOFT, True), (SOFT, OLD, False)],
        ids=["hard-to-soft", "soft-to-hard"],
    )
    @pytest.mark.parametrize("level", ["resource", "system"])
    async def test_a_change_of_soft_ness_alone_restamps_its_buckets(
        self, limiter, faults, level, first, then, stamped
    ) -> None:
        repo = limiter._repository
        await _current_lambdas(repo)

        async def _set(limit: Limit) -> None:
            if level == "resource":
                await repo.set_resource_defaults(RESOURCE, [limit])
            else:
                await repo.set_system_defaults([limit])

        await _set(first)
        await _use(limiter)
        assert _soft_stamped(await _bucket(limiter)) is not stamped

        sent = faults.count("PutItem", is_config)
        faults.lose("PutItem", match=is_config)
        await _set(then)

        assert faults.count("PutItem", is_config) == sent + 2
        assert _soft_stamped(await _bucket(limiter)) is stamped


class TestAResentDeleteStillFansOut:
    async def test_a_resource_level_delete_lifts_its_disable_and_cascade_policy(
        self, limiter, faults
    ) -> None:
        """The deleted level decided both: its buckets were stamped ``disabled``
        and cascading. A re-sent ``DeleteItem`` returns no item, which read as
        "the level did not exist": every bucket kept the stamps, so the
        resource answered ``ResourceDisabled`` though nothing disabled it."""
        repo = limiter._repository
        await _current_lambdas(repo)
        await repo.create_entity("org")
        await repo.create_entity("e1", parent_id="org", cascade=False)
        await repo.set_resource_defaults(RESOURCE, [OLD], cascade=True)
        await _use(limiter)
        await repo.set_resource_defaults(RESOURCE, [OLD], disabled=True)
        stamped = await _bucket(limiter)
        assert stamped["disabled"] == {"BOOL": True}
        assert stamped["cascade"] == {"BOOL": True}

        faults.lose("DeleteItem", match=is_config)
        await repo.delete_resource_defaults(RESOURCE)

        assert faults.count("DeleteItem", is_config) == 2  # sent, lost, sent again
        after = await _bucket(limiter)
        assert "disabled" not in after
        assert after["cascade"] == {"BOOL": False}  # the entity's own flag again

    async def test_a_resource_level_delete_hands_its_buckets_the_system_limits(
        self, limiter, faults
    ) -> None:
        repo = limiter._repository
        await repo.set_system_defaults([NEW])
        await repo.set_resource_defaults(RESOURCE, [OLD])
        await _use(limiter)
        assert _params(await _bucket(limiter)) == (1_000_000, 1_000_000, 60_000)

        faults.lose("DeleteItem", match=is_config)
        await repo.delete_resource_defaults(RESOURCE)

        assert faults.count("DeleteItem", is_config) == 2
        assert _params(await _bucket(limiter)) == (10_000, 10_000, 60_000)

    async def test_a_system_level_delete_runs_its_soft_and_limit_fan_outs(
        self, limiter, faults
    ) -> None:
        """With the system level gone nothing decides the bucket's limits, so
        the limit fan-out has no value to write; it is still owed, and the
        test checks that it ran. The soft stamp the deleted level backed is
        what shows on the item."""
        repo = limiter._repository
        await _current_lambdas(repo)
        await repo.set_system_defaults([SOFT])
        await _use(limiter)
        assert _soft_stamped(await _bucket(limiter))

        faults.lose("DeleteItem", match=is_config)
        with patch.object(repo, "_fanout_params", wraps=repo._fanout_params) as limits_fanout:
            await repo.delete_system_defaults()

        assert faults.count("DeleteItem", is_config) == 2
        assert not _soft_stamped(await _bucket(limiter))
        limits_fanout.assert_awaited_once_with(resource=None, stale_limit_names={"rpm"})


class TestTheFanOutsStayChangeOnly:
    """The read predicts a change, it does not assume one: a set that changes
    nothing still writes no bucket, sent once or twice."""

    @pytest.mark.parametrize("lost", [False, True], ids=["sent-once", "sent-twice"])
    @pytest.mark.parametrize("level", ["resource", "system"])
    async def test_a_set_that_changes_nothing_writes_no_bucket(
        self, limiter, faults, level, lost
    ) -> None:
        repo = limiter._repository

        async def _set() -> None:
            if level == "resource":
                await repo.set_resource_defaults(RESOURCE, [OLD])
            else:
                await repo.set_system_defaults([OLD])

        await _set()
        await _use(limiter)
        before = await _bucket(limiter)
        faults.sends.clear()
        if lost:
            faults.lose("PutItem", match=is_config)

        await _set()

        assert faults.count("UpdateItem", is_bucket) == 0
        assert faults.count("Query") == 0  # no discovery either
        assert await _bucket(limiter) == before

    async def test_a_delete_of_a_level_that_is_not_there_writes_no_bucket(
        self, limiter, faults
    ) -> None:
        repo = limiter._repository
        await repo.set_system_defaults([OLD])
        await _use(limiter)
        faults.sends.clear()

        await repo.delete_resource_defaults(RESOURCE)

        assert faults.count("UpdateItem", is_bucket) == 0
        assert faults.count("Query") == 0


class TestTheImageAddsToThePrediction:
    """A level another writer changed between the read and the write: the read
    predicts nothing, the write's image shows the change, and it is fanned out."""

    async def test_a_change_landing_between_the_read_and_the_write_is_fanned_out(
        self, limiter, mock_dynamodb
    ) -> None:
        repo = limiter._repository
        await repo.set_resource_defaults(RESOURCE, [NEW])
        await _use(limiter)
        other = await Repository.open(stack="test-rate-limits")
        real = repo._read_config_level

        async def read_then_lose_the_race(pk: str, sk: str) -> dict[str, Any] | None:
            seen = await real(pk, sk)
            # Another writer replaces the level, and brings the bucket to it.
            await other.set_resource_defaults(RESOURCE, [OLD])
            return seen

        try:
            with patch.object(repo, "_read_config_level", read_then_lose_the_race):
                await repo.set_resource_defaults(RESOURCE, [NEW])  # what the read saw
        finally:
            await other.close()

        assert await repo.get_resource_defaults(RESOURCE) == [NEW]
        assert _params(await _bucket(limiter)) == (10_000, 10_000, 60_000)


class TestAnEntityLevelDelete:
    """``delete_limits`` already decides its fan-outs from a read taken before
    the delete. What a re-send could still hide was the delete itself."""

    async def _disabled_carve_out(self, limiter) -> None:
        repo = limiter._repository
        await repo.set_limits("e1", [OLD], resource=RESOURCE)
        await _use(limiter)
        await repo.set_limits("e1", [OLD], resource=RESOURCE, disabled=True)
        assert (await _bucket(limiter))["disabled"] == {"BOOL": True}

    async def _uncount(self, limiter) -> None:
        """Make the config item one an early provisioner wrote: no ``GSI3PK``."""
        repo = limiter._repository
        client = await repo._get_client()
        await client.update_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_entity(repo._namespace_id, "e1")},
                "SK": {"S": schema.sk_config(RESOURCE)},
            },
            UpdateExpression="REMOVE GSI3PK, GSI3SK",
        )

    async def test_a_resent_delete_of_an_uncounted_item_still_lifts_its_disable(
        self, limiter, idempotent
    ) -> None:
        """An entity config item an early provisioner wrote carries no
        ``GSI3PK`` and was deleted by a plain ``DeleteItem``. Sent twice, that
        returns no item: read as "nothing to delete", the call returned before
        its fan-outs, and the entity stayed disabled by a level that was gone.
        It is a one-item transaction now, which DynamoDB answers on a re-send
        from its ``ClientRequestToken``."""
        repo = limiter._repository
        await self._disabled_carve_out(limiter)
        await self._uncount(limiter)

        idempotent.lose("TransactWriteItems", match=is_delete_alone)
        await repo.delete_limits("e1", RESOURCE)

        assert idempotent.count("TransactWriteItems", is_delete_alone) == 2  # lost, sent again
        assert idempotent.count("DeleteItem", is_config) == 0
        assert "disabled" not in await _bucket(limiter)
        events = await repo.get_audit_events("e1")
        assert events[0].action == "limits_deleted"

    async def test_a_resent_delete_of_a_counted_item_still_lifts_its_disable(
        self, limiter, idempotent
    ) -> None:
        """The usual delete is a transaction too, with the registry's count."""
        repo = limiter._repository
        await self._disabled_carve_out(limiter)
        idempotent.sends.clear()

        idempotent.lose("TransactWriteItems")
        await repo.delete_limits("e1", RESOURCE)

        assert idempotent.count("TransactWriteItems") == 2
        assert "disabled" not in await _bucket(limiter)

    @pytest.mark.parametrize("throttled", [False, True], ids=["sent-once", "throttled-first"])
    async def test_a_delete_another_caller_won_is_not_audited_twice(
        self, limiter, idempotent, throttled
    ) -> None:
        """Two callers delete one counted item: the second's transaction is
        cancelled and its delete of an uncounted item finds nothing. That is
        another caller's delete, however often the SDK had to send this one:
        a first send that was throttled wrote nothing either."""
        repo = limiter._repository
        await repo.set_limits("e1", [OLD], resource=RESOURCE)
        if throttled:
            idempotent.lose(
                "TransactWriteItems",
                match=is_delete_alone,
                land=False,
                status=400,
                code="ProvisionedThroughputExceededException",
            )

        await self._delete_after_another_callers(limiter)

        assert idempotent.count("TransactWriteItems", is_delete_alone) == 1 + throttled
        deletes = [
            event.principal
            for event in await repo.get_audit_events("e1")
            if event.action == "limits_deleted"
        ]
        assert deletes == ["winner"]

    async def _delete_after_another_callers(self, limiter, *, through_limiter: bool = False):
        """Delete e1's limits, another process's delete landing after the read."""
        repo = limiter._repository
        other = await Repository.open(stack=repo.stack_name)
        client = await repo._get_client()
        read = client.get_item
        raced: list[bool] = []

        async def read_then_lose_the_race(**kwargs: Any) -> Any:
            reply = await read(**kwargs)
            if not raced and "ProjectionExpression" in kwargs:
                raced.append(True)
                await other.delete_limits("e1", RESOURCE, principal="winner")
            return reply

        try:
            with patch.object(client, "get_item", read_then_lose_the_race):
                if through_limiter:
                    await limiter.delete_limits("e1", RESOURCE, principal="loser")
                else:
                    await repo.delete_limits("e1", RESOURCE, principal="loser")
        finally:
            await other.close()
        assert raced

    async def test_a_delete_another_caller_won_forgets_the_cached_limits(self, limiter) -> None:
        """The process that lost still reconciles the bucket, from whatever
        its config cache holds. Returning before the eviction, that was the
        entity's limits the other caller had just deleted: the bucket went
        back to 1000 a minute under a default of 10."""
        repo = limiter._repository
        await repo.set_resource_defaults(RESOURCE, [NEW])
        await repo.set_limits("e1", [OLD], resource=RESOURCE)
        await _use(limiter)  # this process now caches the entity's limits
        assert _params(await _bucket(limiter))[0] == 1_000_000

        await self._delete_after_another_callers(limiter, through_limiter=True)

        assert _params(await _bucket(limiter))[0] == 10_000

    async def test_a_resent_delete_that_meets_a_new_config_still_lifts_its_disable(
        self, limiter, idempotent
    ) -> None:
        """The first send deletes the uncounted item and its reply is lost;
        another caller's ``set_limits`` writes a counted item before the second
        send. The delete happened all the same, and the new item carries no
        ``disabled``."""
        repo = limiter._repository
        await self._disabled_carve_out(limiter)
        await self._uncount(limiter)
        other = await Repository.open(stack=repo.stack_name)
        endpoint = (await repo._get_client())._endpoint
        send = endpoint._do_get_response

        async def set_before_the_second_send(request: Any, operation_model: Any, context: Any):
            if idempotent.count("TransactWriteItems", is_delete_alone) == 1:
                idempotent.sends.append(("set_limits", {}))
                await other.set_limits("e1", [OLD], resource=RESOURCE)
            return await send(request, operation_model, context)

        idempotent.lose("TransactWriteItems", match=is_delete_alone)
        endpoint._do_get_response = set_before_the_second_send
        try:
            await repo.delete_limits("e1", RESOURCE)
        finally:
            endpoint._do_get_response = send
            await other.close()

        sent = [name for name, body in idempotent.sends if name == "set_limits"]
        assert sent  # the other caller's write did land in between
        assert idempotent.count("TransactWriteItems", is_delete_alone) == 2
        assert await repo.get_limits("e1", RESOURCE) == [OLD]
        assert "disabled" not in await _bucket(limiter)

    async def test_deleting_limits_that_are_not_there_is_still_a_no_op(
        self, limiter, faults
    ) -> None:
        repo = limiter._repository
        await repo.set_resource_defaults(RESOURCE, [OLD])
        await _use(limiter)
        faults.sends.clear()

        await repo.delete_limits("e1", RESOURCE)

        assert faults.count("UpdateItem", is_bucket) == 0
        assert await repo.get_audit_events("e1") == []
