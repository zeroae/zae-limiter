"""Run against the installed Maturin wheel and a local, shared DynamoDB."""

import asyncio
import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Barrier

import pytest

from zae_limiter import (
    LeaseExpiredError,
    Limit,
    RateLimiterUnavailable,
    RateLimitExceeded,
    Repository,
    ResourceDisabled,
    ScheduleEntry,
    SyncRateLimiter,
    ValidationError,
    __version__,
    native,
    schema,
)


def row(repo, entity, resource, shard=0):
    return (
        repo._get_client()
        .get_item(
            TableName=repo.table_name,
            Key={
                "PK": {"S": schema.pk_bucket(repo.namespace_id, entity, resource, shard)},
                "SK": {"S": schema.sk_state()},
            },
            ConsistentRead=True,
        )
        .get("Item")
    )


def session(amount):
    return Limit.quota("session", amount, reset_after=timedelta(hours=2))


@pytest.mark.skipif(not shutil.which("cargo"), reason="the standalone Rust clients need Cargo")
def test_public_rust_clients(repo):
    """Exercise the crate's own clock, shard draw and namespace lookup without PyO3."""
    key = ("public-clients", "chat")
    repo.set_limits(key[0], [session(32)], resource=key[1], principal="test")
    python = SyncRateLimiter(repository=repo)
    with python.acquire(*key, {"session": 1}):
        pass
    subprocess.run(
        ["cargo", "test", "--locked", "-p", "zae-limiter", "--test", "clients", "--", "--ignored"],
        cwd=Path(__file__).resolve().parents[3],
        env={
            **os.environ,
            "ZAE_TEST_TABLE": repo.table_name,
            "ZAE_TEST_READER_VERSION": __version__,
        },
        check=True,
    )
    assert python.check_availability(*key).available == {"session": 29}


@pytest.mark.parametrize("rust_first", [False, True])
def test_alternating_clients(repo, rust_first):
    entity = f"mixed-{rust_first}"
    limits = [Limit.per_day("api.calls", 8), session(3), Limit.quota("day", 6, cron="0 0 * * *")]
    python = SyncRateLimiter(repository=repo)
    rust = native.SyncRateLimiter(repository=repo)
    first, second = (rust, python) if rust_first else (python, rust)
    req = {"api.calls": 1, "session": 1, "day": 2}
    for limiter in (first, second, first):
        with limiter.acquire(entity, "model/v1", req, limits=limits) as lease:
            assert lease.consumed == req
    with pytest.raises(RateLimitExceeded) as failure:
        with second.acquire(entity, "model/v1", req, limits=limits):
            pytest.fail("quota should be exhausted")
    assert {s.limit_name for s in failure.value.violations} == {"session", "day"}
    assert failure.value.retry_after_seconds > 0
    item = row(repo, entity, "model/v1")
    assert item["b_api.calls_tc"] == {"N": "3000"}
    assert "b_api.calls_fi" in item and "b_api.calls_tk" not in item
    assert item["b_session_tk"] == {"N": "0"}
    assert item["b_session_ws"] == item["b_session_wa"]
    assert item["GSI4PK"]["S"] == repo.namespace_id
    assert item["GSI2SK"]["S"] == f"BUCKET#{entity}#0"
    for limiter in (python, rust):
        assert limiter.check_availability(entity, "model/v1", limits=limits).available == {
            "api.calls": 5,
            "session": 0,
            "day": 0,
        }


def test_lease_debt_immediate_consume_and_rollback(repo):
    rust = native.SyncRateLimiter(repo)
    python = SyncRateLimiter(repository=repo)
    limits = [Limit.per_day("tokens", 5), session(3)]
    key = ("debt", "model")
    assert rust.check_availability(*key, limits=limits).available["session"] == 3
    assert row(repo, *key) is None
    with pytest.raises(RuntimeError):
        with rust.acquire(*key, {"tokens": 0, "session": 1}, limits=limits) as lease:
            lease.consume(session=2)
            with pytest.raises(RateLimitExceeded):
                lease.consume(tokens=1, session=1)
            assert lease.consumed == {"tokens": 0, "session": 3}
            assert python.check_availability(*key, limits=limits).available["session"] == 0
            lease.adjust(tokens=9)
            raise RuntimeError("work failed")
    assert lease.consumed == {"tokens": 9, "session": 3}
    with pytest.raises(LeaseExpiredError):
        lease.adjust(tokens=1)
    assert row(repo, *key)["b_session_tc"] == {"N": "0"}
    with rust.acquire(*key, {"tokens": 0, "session": 3}, limits=limits) as lease:
        lease.adjust(tokens=9, session=2)
    with pytest.raises(LeaseExpiredError):
        lease.release(tokens=2)
    assert rust.check_availability(*key, limits=limits).available == {"tokens": -4, "session": -2}
    with pytest.raises(RateLimitExceeded):
        with python.acquire(*key, {"tokens": 1}, limits=limits):
            pytest.fail()
    with rust.acquire(*key, {"tokens": 0, "session": 0}, limits=limits) as lease:
        lease.release(tokens=50, session=50)
    assert rust.check_availability(*key, limits=limits).available == {"tokens": 5, "session": 3}


def test_cascade_and_multi_resource_are_atomic(repo):
    rust = native.SyncRateLimiter(repo)
    repo.create_entity("parent", principal="test")
    repo.create_entity("child", parent_id="parent", cascade=True, principal="test")
    repo.set_limits("parent", [session(3)], principal="test")
    repo.set_resource_defaults("budget", [session(5)], principal="test")
    repo.set_limits("child", [session(7)], "api", principal="test")
    with rust.acquire("child", "api", {"session": 2}, also={"budget": {"session": 1}}) as lease:
        assert lease.resources == ("api", "budget")
        lease.resource("budget").adjust(session=1)
    assert lease.consumed == {"session": 2}
    assert lease.resource("budget").consumed == {"session": 2}
    with pytest.raises(LeaseExpiredError):
        lease.resource("budget").consume(session=1)
    with pytest.raises(RateLimitExceeded) as exc:
        with rust.acquire("child", "api", {"session": 1}, also={"budget": {"session": 2}}):
            pytest.fail()
    assert exc.value.primary_violation.entity_id == "parent"
    for entity in ("parent", "child"):
        for resource in ("api", "budget"):
            assert row(repo, entity, resource)["b_session_tc"] == {"N": "2000"}
    with pytest.raises(ValueError):
        with rust.acquire("child", "api", {"session": 1}, also={"budget": {"session": 1}}):
            raise ValueError("cancel")
    assert row(repo, "child", "api")["b_session_tk"] == {"N": "5000"}
    assert row(repo, "child", "budget")["b_session_tk"] == {"N": "3000"}


def test_access_flags_and_isolation(repo):
    rust = native.SyncRateLimiter(repo)
    repo.set_limits("flags", [session(1)], principal="test")
    with rust.acquire("flags", "res", {"session": 1}):
        pass
    repo.disable_entity("flags", resource="res", principal="test")
    with pytest.raises(ResourceDisabled):
        with rust.acquire("flags", "res", {"session": 1}):
            pytest.fail()
    repo.bypass_entity("flags", resource="res", principal="test")
    with rust.acquire("flags", "res", {"session": 2}) as lease:
        assert lease.bypassed
    assert row(repo, "flags", "res")["b_session_tk"] == {"N": "0"}
    assert row(repo, "flags", "res")["b_session_tc"] == {"N": "3000"}
    tenant = native.SyncRateLimiter(repo.namespace("tenant"))
    with tenant.acquire("flags", "res", {"session": 1}, limits=[session(5)]):
        pass
    assert row(repo, "flags", "res")["b_session_tc"] == {"N": "3000"}


def test_concurrent_clients_cannot_overspend(repo):
    limits = [session(7), Limit.per_day("calls", 100)]
    clients = [native.SyncRateLimiter(repo) for _ in range(4)]

    def spend(i):
        try:
            with clients[i % 4].acquire("race", "model", {"session": 1, "calls": 1}, limits=limits):
                return True
        except RateLimitExceeded:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(spend, range(32))) == 7
    item = row(repo, "race", "model")
    assert item["b_session_tc"] == item["b_calls_tc"] == {"N": "7000"}


async def test_async_and_cancellation(repo):
    async_repo = await Repository.connect(
        stack=repo.table_name, region=repo.region, endpoint_url=repo.endpoint_url
    )
    try:
        rust = native.RateLimiter(async_repo)
        with pytest.raises(asyncio.CancelledError):
            async with rust.acquire("async", "model", {"session": 1}, limits=[session(5)]) as lease:
                await lease.consume(session=1)
                await lease.adjust(session=2)
                raise asyncio.CancelledError
        assert (await rust.check_availability("async", "model", limits=[session(5)])).available == {
            "session": 5
        }
    finally:
        await async_repo.close()


def test_failed_rollback_preserves_the_application_error(repo, caplog):
    rust = native.SyncRateLimiter(repo)
    key = ("replaced-owner", "chat")
    with pytest.raises(RuntimeError, match="work failed"):
        with rust.acquire(*key, {"session": 1}, limits=[session(5)]):
            replacement = {**row(repo, *key), "pinc": {"S": "new-owner"}}
            repo._get_client().put_item(TableName=repo.table_name, Item=replacement)
            raise RuntimeError("work failed")
    assert row(repo, *key) == replacement
    assert "rollback" in caplog.text.lower()
    assert key[0] not in caplog.text


async def test_failed_rollback_preserves_cancellation(repo, caplog):
    client = await Repository.connect(
        stack=repo.table_name, region=repo.region, endpoint_url=repo.endpoint_url
    )
    try:
        rust = native.RateLimiter(client)
        key = ("replaced-generation", "chat")
        with pytest.raises(asyncio.CancelledError):
            async with rust.acquire(*key, {"session": 1}, limits=[session(5)]):
                replacement = {**row(repo, *key), "sgen": {"N": "42"}}
                repo._get_client().put_item(TableName=repo.table_name, Item=replacement)
                raise asyncio.CancelledError
        assert row(repo, *key) == replacement
        assert "rollback" in caplog.text.lower()
    finally:
        await client.close()


def test_bad_inputs_and_sparse_bucket(repo, monkeypatch):
    rust = native.SyncRateLimiter(repo)
    for amount in (-1, 10**16):
        with pytest.raises(ValidationError):
            with rust.acquire("validation", "model", {"session": amount}, limits=[session(1)]):
                pytest.fail()
    assert row(repo, "validation", "model") is None
    with rust.acquire("sharded", "model", {"session": 1}, limits=[session(2)]):
        pass
    item = row(repo, "sharded", "model")
    item["shard_count"] = {"N": "2"}
    repo._get_client().put_item(TableName=repo.table_name, Item=item)
    # The cached single-slot image first has to lose its count pin.
    monkeypatch.setattr(
        repo, "select_shard", lambda *args, shard_count: (shard_count - 1, shard_count)
    )
    with rust.acquire("sharded", "model", {"session": 1}, limits=[session(2)]):
        pass
    with pytest.raises(RateLimitExceeded):
        with rust.acquire("sharded", "model", {"session": 1}, limits=[session(2)]):
            pytest.fail()
    for shard in range(2):
        assert row(repo, "sharded", "model", shard)["b_session_tk"] == {"N": "0"}


def test_new_quota_shard_is_funded_on_its_first_successful_draw(repo, monkeypatch):
    client = native.SyncRateLimiter(repo)
    entity = "first-draw"
    repo.set_limits(entity, [session(100)], resource="budget", principal="test")
    repo.set_limits(entity, [session(2)], resource="search", principal="test")
    with client.acquire(entity, "budget", {"session": 1}):
        pass
    assert repo.bump_shard_count(entity, "budget", 1) == 2
    draw = 0
    monkeypatch.setattr(
        repo, "select_shard", lambda e, r, **kw: (draw if r == "budget" else 0, kw["shard_count"])
    )
    with client.acquire(entity, "budget", {"session": 1}):
        pass
    assert row(repo, entity, "budget", 1) is None
    draw = 1
    with pytest.raises(RateLimitExceeded):
        with client.acquire(entity, "budget", {"session": 1}, also={"search": {"session": 3}}):
            pytest.fail()
    assert row(repo, entity, "budget", 1) is None
    assert row(repo, entity, "budget")["b_session_tk"] == {"N": "98000"}
    with client.acquire(entity, "budget", {"session": 1}, also={"search": {"session": 1}}):
        pass
    assert row(repo, entity, "budget")["b_session_tk"] == {"N": "48000"}
    assert row(repo, entity, "budget", 1)["b_session_tk"] == {"N": "49000"}


def test_missing_shard_zero_never_creates_an_extra_allowance(repo):
    rust = native.SyncRateLimiter(repo)
    limits = [session(5)]
    with rust.acquire("orphan", "api", {"session": 1}, limits=limits):
        pass
    sibling = row(repo, "orphan", "api")
    client = repo._get_client()
    client.delete_item(TableName=repo.table_name, Key={k: sibling[k] for k in ("PK", "SK")})
    for key in ("PK", "GSI2SK", "GSI3SK", "GSI4SK"):
        sibling[key]["S"] = sibling[key]["S"][:-1] + "1"
    sibling["shard_count"] = {"N": "2"}
    client.put_item(TableName=repo.table_name, Item=sibling)
    rust = native.SyncRateLimiter(repo)
    python = SyncRateLimiter(repository=repo)
    for limiter in (rust, python):
        assert limiter.check_availability("orphan", "api", limits=limits).available == {
            "session": 4
        }
    assert row(repo, "orphan", "api") is None
    # Materializing the missing slot moves 2.5 tokens from the donor. Both
    # readers see three whole tokens across the two slots, with four held.
    with rust.acquire("orphan", "api", {"session": 0}, limits=limits):
        pass
    for limiter in (rust, python):
        assert limiter.check_availability("orphan", "api", limits=limits).available == {
            "session": 3
        }
    assert sum(int(row(repo, "orphan", "api", i)["b_session_tk"]["N"]) for i in range(2)) == 4000
    with rust.acquire("orphan", "api", {"session": 1}, limits=limits):
        pass
    assert sum(int(row(repo, "orphan", "api", i)["b_session_tk"]["N"]) for i in range(2)) == 3000


def test_legacy_balance_and_foreign_attributes_survive(repo):
    rust = native.SyncRateLimiter(repo)
    limits = [Limit.per_day("input-tokens", 10)]
    with rust.acquire("legacy", "api", {"input-tokens": 1}, limits=limits):
        pass
    record = row(repo, "legacy", "api")
    del record["b_input-tokens_fi"]
    record["b_input-tokens_tk"] = {"N": "3000"}
    record["b_input-tokens_tc"] = {"N": "7000"}
    record["operator_note"] = {"S": "preserve"}
    repo._get_client().put_item(TableName=repo.table_name, Item=record)
    with rust.acquire("legacy", "api", {"input-tokens": 2}, limits=limits):
        pass
    after = row(repo, "legacy", "api")
    assert after["operator_note"] == record["operator_note"]
    assert after["b_input-tokens_tc"] == {"N": "9000"}
    assert "b_input-tokens_fi" in after and "b_input-tokens_tk" not in after
    assert rust.check_availability("legacy", "api", limits=limits).available == {"input-tokens": 1}


def test_return_cannot_credit_a_new_window(repo):
    rust = native.SyncRateLimiter(repo)
    with rust.acquire("roll", "api", {"session": 2}, limits=[session(5)]) as lease:
        item = row(repo, "roll", "api")
        # A reset won while the application was working.
        new_start = int(item["b_session_ws"]["N"]) + 1
        item["b_session_ws"] = item["b_session_wa"] = {"N": str(new_start)}
        item["b_session_tk"] = {"N": "1000"}
        repo._get_client().put_item(TableName=repo.table_name, Item=item)
        lease.release(session=2)
    assert row(repo, "roll", "api") == item


def test_soft_limit_and_hard_sibling(repo):
    rust = native.SyncRateLimiter(repo)
    repo.set_limits("soft", [Limit.per_hour("meter", 1, soft=True), session(1)], principal="test")
    with rust.acquire("soft", "api", {"meter": 4, "session": 1}) as lease:
        assert lease.overdrawn == ["meter"]
    with pytest.raises(RateLimitExceeded) as failure:
        with rust.acquire("soft", "api", {"meter": 5, "session": 1}):
            pytest.fail()
    assert [s.limit_name for s in failure.value.violations] == ["session"]
    assert row(repo, "soft", "api")["b_meter_tc"] == {"N": "4000"}


@pytest.mark.parametrize("rust_first", [True, False])
def test_schedules_across_clients(repo, rust_first):
    key = (f"scheduled-{rust_first}", "chat")
    tz = "America/New_York"
    entries = (ScheduleEntry("* * * * *", tz=tz, scale=0.5),)
    limits = [
        Limit.per_day("tokens", 12).with_schedule(entries),
        Limit.per_day("ordinary", 11),
        session(10).with_schedule((ScheduleEntry("* * * * *", tz=tz, capacity=4),)),
    ]
    rust = native.SyncRateLimiter(repo)
    python = SyncRateLimiter(repository=repo)
    first, second = (rust, python) if rust_first else (python, rust)
    for limiter in (first, second):
        with limiter.acquire(*key, {"tokens": 2, "ordinary": 1, "session": 1}, limits=limits):
            pass
    actual = row(repo, *key)
    assert actual["sched_tz"] == {"S": tz}
    assert actual["b_ordinary_sched"] == {"S": "-"}
    assert actual["b_tokens_cp"] == {"N": "12000"}
    assert rust.check_availability(*key, limits=limits).available == {
        "tokens": 2,
        "ordinary": 9,
        "session": 2,
    }
    with pytest.raises(RateLimitExceeded):
        with rust.acquire(*key, {"session": 3}, limits=limits):
            pytest.fail()


def test_resize_and_settlement(repo):
    key = ("resize", "chat")
    rust = native.SyncRateLimiter(repo)
    limits = [session(32), Limit.per_day("tokens", 64)]
    with rust.acquire(*key, {"tokens": 7, "session": 2}, limits=limits) as lease:
        for width in (2, 4, 8, 16, 32, 32):
            assert rust.raise_shards(*key) == width
            assert rust.check_availability(*key, limits=limits).available == {
                "tokens": 57,
                "session": 30,
            }
        lease.release(session=1)
    assert rust.check_availability(*key, limits=limits).available["session"] == 31
    with rust.acquire(*key, {"tokens": 1, "session": 1}, limits=limits) as lease:
        assert rust.collapse_shards(*key) == 1
        lease.release(tokens=1, session=1)
    assert rust.check_availability(*key, limits=limits).available == {"tokens": 57, "session": 32}
    assert row(repo, *key, 1) is None
    assert "rx" not in row(repo, *key)


def test_fractional_shares_match_python_and_recombine_at_collapse(repo, monkeypatch):
    key = ("uneven", "chat")
    monkeypatch.setattr(repo, "_now_ms", lambda: 1_800_000_000_000)
    rust = native.SyncRateLimiter(repo)
    python = SyncRateLimiter(repository=repo)
    limits = [Limit.per_day("tokens", 65)]
    with rust.acquire(*key, {"tokens": 0}, limits=limits):
        pass
    for width in (2, 4, 8, 16, 32):
        assert rust.raise_shards(*key) == width
        for client in (rust, python):
            assert client.check_availability(*key, limits=limits).available == {"tokens": 64}
    assert rust.collapse_shards(*key) == 1
    assert rust.check_availability(*key, limits=limits).available == {"tokens": 65}


def test_concurrent_sharded_admission(repo):
    key = ("many", "chat")
    clients = [native.SyncRateLimiter(repo) for _ in range(4)]
    limits = [session(16), Limit.per_day("tokens", 100)]
    with clients[0].acquire(*key, {"session": 0}, limits=limits):
        pass
    clients[0].raise_shards(*key)
    clients[0].raise_shards(*key)

    def spend(i):
        try:
            with clients[i % 4].acquire(*key, {"tokens": 1, "session": 1}, limits=limits):
                return True
        except RateLimitExceeded:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(spend, range(32))) == 16
    assert clients[0].check_availability(*key, limits=limits).available == {
        "session": 0,
        "tokens": 84,
    }


def test_debt_is_conserved_on_raise_and_collapse(repo):
    key = ("resize-debt", "chat")
    rust = native.SyncRateLimiter(repo)
    limits = [Limit.per_day("tokens", 4)]
    with rust.acquire(*key, {"tokens": 2}, limits=limits) as lease:
        lease.adjust(tokens=5)
    for op in (rust.raise_shards, rust.raise_shards, rust.collapse_shards):
        op(*key)
        assert rust.check_availability(*key, limits=limits).available["tokens"] == -3


def test_sharded_schedule_transitions_with_python_reader(repo, monkeypatch):
    key = ("transition", "chat")
    # Midnight UTC, followed by one half-rate minute and one double-rate minute.
    t0 = 1_800_000_000_000 // 86_400_000 * 86_400_000
    now = t0
    monkeypatch.setattr(repo, "_now_ms", lambda: now)
    rust = native.SyncRateLimiter(repo)
    python = SyncRateLimiter(repository=repo)
    limits = [
        Limit.custom("rpm", 1000, 1, 1).with_schedule(
            (
                ScheduleEntry("1 * * * *", scale=0.5),
                ScheduleEntry("2 * * * *", refill_amount=2, refill_period_seconds=1),
            )
        )
    ]
    with rust.acquire(*key, {"rpm": 1000}, limits=limits):
        pass
    assert row(repo, *key)["vu"] == {"N": str(t0 + 60_000)}
    assert rust.raise_shards(*key) == 2
    now = t0 + 70_000
    with pytest.raises(RateLimitExceeded) as caught:
        with rust.acquire(*key, {"rpm": 35}, limits=limits):
            pytest.fail()
    assert caught.value.violations[0].limit.capacity == 250
    assert caught.value.retry_after_seconds == 10
    now = t0 + 180_000
    for client in (rust, python):
        assert client.check_availability(*key, limits=limits).available == {"rpm": 210}
    with rust.acquire(*key, {"rpm": 105}, limits=limits):
        pass
    assert python.check_availability(*key, limits=limits).available == {"rpm": 105}


def test_settlement_crossing_both_rate_and_calendar_edges(repo, monkeypatch):
    key = ("settle-at-reset", "chat")
    start = 1_800_000_000_000 // 86_400_000 * 86_400_000
    now = start
    monkeypatch.setattr(repo, "_now_ms", lambda: now)
    rust = native.SyncRateLimiter(repo)
    limits = [
        Limit.per_minute("rpm", 1000).with_schedule((ScheduleEntry("* 1 * * *", scale=0.5),)),
        Limit.quota("early", 8, cron="30 0 * * *"),
        Limit.quota("daily", 10, cron="0 1 * * *"),
    ]
    with rust.acquire(*key, {"rpm": 1, "early": 8, "daily": 7}, limits=limits) as lease:
        now += 3600_000
        lease.adjust(rpm=2, early=1, daily=-1)
    record = row(repo, *key)
    assert record["rf"] == record["xi"] == {"N": str(now)}
    assert record["b_early_tk"] == {"N": "8000"}
    assert record["b_daily_tk"] == {"N": "10000"}
    for client in (rust, SyncRateLimiter(repository=repo)):
        assert client.check_availability(*key, limits=limits).available == {
            "rpm": 498,
            "early": 8,
            "daily": 10,
        }


async def test_concurrent_boundary_spends_once(repo, monkeypatch):
    client = await Repository.connect(
        stack=repo.table_name, region=repo.region, endpoint_url=repo.endpoint_url
    )
    try:
        start = (1_800_000_000_000 // 86_400_000) * 86_400_000
        now = start
        monkeypatch.setattr(client, "_now_ms", lambda: now)
        limiter = native.RateLimiter(client)
        key = ("edge-race", "chat")
        limit = Limit.per_minute("rpm", 1000).with_schedule(
            (ScheduleEntry("* 1 * * *", scale=0.5),)
        )
        await client.set_limits(key[0], [limit], resource=key[1], principal="test")
        async with limiter.acquire(*key, {"rpm": 1}):
            pass
        now += 3600_000

        async def spend():
            try:
                async with limiter.acquire(*key, {"rpm": 50}):
                    return True
            except RateLimitExceeded:
                return False

        assert sum(await asyncio.gather(*(spend() for _ in range(20)))) == 10
        assert row(repo, *key)["b_rpm_tc"] == {"N": "501000"}
        assert row(repo, *key)["rf"] == row(repo, *key)["xi"] == {"N": str(now)}
    finally:
        await client.close()


@pytest.mark.parametrize("width", [2, 4, 8, 16, 32])
@pytest.mark.parametrize("python_lease", [False, True])
def test_late_rollback_reaches_descendants_without_double_credit(
    repo, monkeypatch, width, python_lease
):
    key = (f"split-refund-{width}-{python_lease}", "chat")
    rust = native.SyncRateLimiter(repo)
    client = SyncRateLimiter(repository=repo) if python_lease else rust
    limits = [Limit.per_day("tokens", 64)]
    monkeypatch.setattr(repo, "_now_ms", lambda: 1_800_000_000_000)
    # A different caller consumed three tokens. The rollback must not
    # undo that debit or lose the seven returned by this caller.
    with rust.acquire(*key, {"tokens": 3}, limits=limits):
        pass
    with pytest.raises(RuntimeError, match="abort"):
        with client.acquire(*key, {"tokens": 7}, limits=limits):
            count = 1
            while count < width:
                count = rust.raise_shards(*key)
            raise RuntimeError("abort")
    assert rust.check_availability(*key, limits=limits).available == {"tokens": 61}
    assert sum(int(row(repo, *key, i)["b_tokens_tc"]["N"]) for i in range(width)) == 3000


def test_late_release_is_scoped_to_the_original_slot(repo, monkeypatch):
    key = ("split-release", "chat")
    rust = native.SyncRateLimiter(repo)
    limits = [Limit.per_day("tokens", 64)]
    monkeypatch.setattr(repo, "_now_ms", lambda: 1_800_000_000_000)
    with rust.acquire(*key, {"tokens": 10}, limits=limits):
        pass
    assert rust.raise_shards(*key) == 2
    monkeypatch.setattr(repo, "select_shard", lambda *args, **kwargs: (0, 2))
    with rust.acquire(*key, {"tokens": 7}, limits=limits) as lease:
        assert rust.raise_shards(*key) == 4
        lease.release(tokens=3)
    assert rust.check_availability(*key, limits=limits).available == {"tokens": 50}
    # Share 0's descendant is 2. Share 1 and its child must not receive credit.
    cells = [row(repo, *key, i) for i in range(4)]
    stamp = 1_800_000_000_000 * 64_000
    assert [(int(c["b_tokens_fi"]["N"]) - stamp) // (4 * 86400_000 * 1000) for c in cells] == [
        0,
        0,
        4,
        10,
    ]


def test_rollback_includes_a_consume_on_a_new_descendant(repo, monkeypatch):
    key = ("split-consume", "chat")
    rust = native.SyncRateLimiter(repo)
    limits = [Limit.per_day("tokens", 64)]
    monkeypatch.setattr(repo, "_now_ms", lambda: 1_800_000_000_000)
    with rust.acquire(*key, {"tokens": 3}, limits=limits):
        pass
    with pytest.raises(RuntimeError, match="abort"):
        with rust.acquire(*key, {"tokens": 7}, limits=limits) as lease:
            assert rust.raise_shards(*key) == 2
            monkeypatch.setattr(repo, "select_shard", lambda *a, **kw: (1, 2))
            lease.consume(tokens=4)
            assert row(repo, *key, 1)["b_tokens_tc"] == {"N": "4000"}
            raise RuntimeError("abort")
    # Slot 1 is both the destination of the first refund and the source of
    # the second. DynamoDB allows only one transaction action for that key.
    assert rust.check_availability(*key, limits=limits).available == {"tokens": 61}
    assert [int(row(repo, *key, i)["b_tokens_tc"]["N"]) for i in range(2)] == [3000, 0]


def test_a_timed_out_split_releases_only_its_own_markers(repo, monkeypatch):
    key = ("split-expiry", "chat")
    rust = native.SyncRateLimiter(repo)
    now = 1_800_000_000_000
    monkeypatch.setattr(repo, "_now_ms", lambda: now)
    with rust.acquire(*key, {"tokens": 3}, limits=[Limit.per_day("tokens", 64)]):
        pass
    before = row(repo, *key)
    # Let this client's marker expire after the guarded read, before commit.
    ticks = iter([now, now])
    monkeypatch.setattr(repo, "_now_ms", lambda: next(ticks, now + 2001))
    with pytest.raises(RateLimiterUnavailable):
        rust.raise_shards(*key)
    assert row(repo, *key) == before
    assert row(repo, *key, 1) is None
    held = {**before, "rx": {"N": str(now + 3000)}}
    repo._get_client().put_item(TableName=repo.table_name, Item=held)
    with pytest.raises(RateLimiterUnavailable):
        rust.raise_shards(*key)
    assert row(repo, *key) == held


def test_collapse_resets_calendar_quota_once(repo, monkeypatch):
    key = ("calendar-collapse", "chat")
    rust = native.SyncRateLimiter(repo)
    monkeypatch.setattr(repo, "_now_ms", lambda: 1_800_000_000_000)
    limits = [Limit.quota("daily", 20, cron="0 0 * * *")]
    with rust.acquire(*key, {"daily": 6}, limits=limits):
        pass
    assert rust.raise_shards(*key) == 2
    assert rust.check_availability(*key, limits=limits).available == {"daily": 14}
    reset = int(row(repo, *key).get("b_daily_rn", {"N": "0"})["N"])
    assert rust.collapse_shards(*key) == 1
    assert rust.collapse_shards(*key) == 1
    assert int(row(repo, *key)["b_daily_rn"]["N"]) == reset + 1
    assert rust.check_availability(*key, limits=limits).available == {"daily": 20}


def test_concurrent_refunds_after_a_split(repo, monkeypatch):
    key = ("refund-race", "chat")
    limits = [Limit.per_day("tokens", 64), session(32)]
    monkeypatch.setattr(repo, "_now_ms", lambda: 1_800_000_000_000)
    clients = [
        SyncRateLimiter(repository=repo) if i % 2 else native.SyncRateLimiter(repo)
        for i in range(8)
    ]
    gate = Barrier(len(clients), timeout=20)

    def refund(i):
        client = clients[i]
        with client.acquire(*key, {"tokens": 3, "session": 1}, limits=limits) as lease:
            gate.wait()
            if i == 0:
                assert client.raise_shards(*key) == 2
                assert client.raise_shards(*key) == 4
            gate.wait()
            lease.release(tokens=3, session=1)

    with ThreadPoolExecutor(max_workers=len(clients)) as pool:
        list(pool.map(refund, range(len(clients))))
    assert clients[0].check_availability(*key, limits=limits).available == {
        "tokens": 64,
        "session": 32,
    }
    for i in range(4):
        item = row(repo, *key, i)
        assert item["b_tokens_tc"] == item["b_session_tc"] == {"N": "0"}


@pytest.mark.parametrize(
    ("field", "value"), [("shard_count", 3), ("b_session_gc", 2), ("b_session_gc", 0)]
)
def test_invalid_shard_metadata_cannot_spend_or_resize(repo, field, value):
    key = (f"invalid-{field}-{value}", "model")
    rust = native.SyncRateLimiter(repo)
    with rust.acquire(*key, {"session": 1}, limits=[session(8)]):
        pass
    record = row(repo, *key)
    record[field] = {"N": str(value)}
    repo._get_client().put_item(TableName=repo.table_name, Item=record)
    with pytest.raises(RateLimiterUnavailable):
        with rust.acquire(*key, {"session": 1}, limits=[session(8)]):
            pytest.fail("corrupt topology admitted a request")
    with pytest.raises(RateLimiterUnavailable):
        rust.raise_shards(*key)
    assert row(repo, *key) == record
    assert row(repo, *key, 1) is None


@pytest.mark.parametrize("explicit", [True, False])
def test_virtual_minute_retries_on_all_old_without_a_read(repo, monkeypatch, explicit):
    key = (f"virtual-minute-{explicit}", "api")
    first = native.SyncRateLimiter(repo)
    second = native.SyncRateLimiter(repo)
    now = 1_800_000_000_000
    limits = [Limit.per_minute("rpm", 1000)]
    monkeypatch.setattr(repo, "_now_ms", lambda: now)
    if not explicit:
        repo.set_limits(key[0], limits, resource=key[1], principal="test")
        limits = None
    with first.acquire(*key, {"rpm": 1}, limits=limits):
        pass
    now += 60_000
    with second.acquire(*key, {"rpm": 1}, limits=limits):
        pass
    first._engine.record_requests(True)
    with first.acquire(*key, {"rpm": 1}, limits=limits) as lease:
        pass
    assert first._engine.record_requests(False) == [
        ("update_item", "ConditionalCheckFailedException"),
        ("update_item", None),
    ]
    assert lease.consumed == {"rpm": 1}
    assert row(repo, *key)["b_rpm_tc"] == {"N": "3000"}


def test_direct_speculation_reads_only_the_conditional_images(repo, monkeypatch):
    key = ("raw-speculation", "chat")
    rust = native.SyncRateLimiter(repo)
    monkeypatch.setattr(repo, "_now_ms", lambda: 1_800_000_000_000)
    limits = [Limit.per_minute("rpm", 2), Limit.per_minute("tpm", 5)]
    with rust.acquire(*key, {"rpm": 0, "tpm": 0}, limits=limits):
        pass
    engine = rust._engine
    engine.record_requests(True)
    reason, new = engine.speculative_consume(*key, {"rpm": 1, "tpm": 4})
    assert reason is None
    assert new["b_tpm_tc"] == {"N": "4000"}
    reason, old = engine.speculative_consume(*key, {"rpm": 1, "tpm": 2})
    assert reason == "app_limit_exhausted"
    assert new == old == row(repo, *key)
    assert engine.speculative_consume("absent-spec", "chat", {"rpm": 1}) == ("bucket_missing", None)
    calls = engine.record_requests(False)
    assert calls and all(name == "update_item" for name, _ in calls)
    assert sum(code is None for _, code in calls) == 1


def test_resume_legacy_collapse_preserves_debt_and_skips_deleted_shards(repo, monkeypatch):
    key = ("legacy-resume", "chat")
    rust = native.SyncRateLimiter(repo)
    at = 1_800_000_000_000
    monkeypatch.setattr(repo, "_now_ms", lambda: at)
    limits = [Limit.per_minute("rpm", 1280)]
    with rust.acquire(*key, {"rpm": 0}, limits=limits):
        pass
    base = row(repo, *key)
    width = 128
    # The first batch closes slot 1. The live marker in the second batch
    # must stop publication, leaving the first batch safe to resume.
    for slot, balance in [(0, 10), (1, 7), (127, -2)]:
        item = {
            **base,
            "PK": {"S": schema.pk_bucket(repo.namespace_id, *key, slot)},
            "shard_count": {"N": str(width)},
            "b_rpm_fi": {"N": str(at * 1_280_000 + (10 - balance) * 1000 * 60_000 * width)},
        }
        if slot == 127:
            item["rx"] = {"N": str(at + 1)}
        repo._get_client().put_item(TableName=repo.table_name, Item=item)
    with pytest.raises(RateLimiterUnavailable):
        rust.collapse_shards(*key)
    assert row(repo, *key, 1)["rx"] == {"N": str(schema.COLLAPSE_FENCE)}
    assert row(repo, *key, 127)["rx"] == {"N": str(at + 1)}
    assert row(repo, *key)["shard_count"] == {"N": "128"}
    assert rust.raise_shards(*key) == 128
    at += 1
    assert rust._engine.collapse_shards(*key) == (128, 1, 2)
    assert rust._engine.collapse_shards(*key) == (1, 1, 0)
    assert row(repo, *key, 127) is None
    assert "drain_count" not in row(repo, *key)
    assert "drain_at" not in row(repo, *key)
    assert rust.check_availability(*key, limits=limits).available == {"rpm": 15}


def test_held_shard_is_contention_even_under_fail_open(repo, monkeypatch):
    from zae_limiter import OnUnavailable

    key = ("held-shard", "api")
    rust = native.SyncRateLimiter(repo)
    at = 1_800_000_000_000
    monkeypatch.setattr(repo, "_now_ms", lambda: at)
    limits = [Limit.per_minute("rpm", 10)]
    with rust.acquire(*key, {"rpm": 1}, limits=limits):
        pass
    held = {**row(repo, *key), "rx": {"N": str(at + 2000)}}
    repo._get_client().put_item(TableName=repo.table_name, Item=held)
    with pytest.raises(RateLimitExceeded) as rejected:
        with rust.acquire(*key, {"rpm": 1}, limits=limits, on_unavailable=OnUnavailable.ALLOW):
            pytest.fail("contention produced a degraded lease")
    assert rejected.value.contended
    assert not rejected.value.violations
    assert rejected.value.retry_after_seconds == 0.1
    assert row(repo, *key) == held


@pytest.mark.parametrize(
    ("expected", "amount"),
    [
        ("disabled", {"tokens": 1}),
        ("contention", {"tokens": 1}),
        ("schedule_boundary", {"unknown": 1}),
        ("wcu_exhausted", {"tokens": 1}),
        ("both_exhausted", {"tokens": 11}),
    ],
)
def test_speculative_rejections_preserve_the_conditional_image(repo, monkeypatch, expected, amount):
    at = 1_800_000_000_000
    monkeypatch.setattr(repo, "_now_ms", lambda: at)
    key = (f"speculative-{expected}", "chat")
    rust = native.SyncRateLimiter(repo)
    with rust.acquire(*key, {"tokens": 0}, limits=[Limit.per_minute("tokens", 10)]):
        pass
    item = row(repo, *key)
    if expected == "disabled":
        item["disabled"] = {"BOOL": True}
    elif expected == "contention":
        item["rx"] = {"N": str(at + 1)}
    elif expected in ("wcu_exhausted", "both_exhausted"):
        # A full period of lag consumes the entire 1,000 WCU burst.
        item["b_wcu_fi"] = {"N": str((at + 1000) * 1_000_000)}
    # The public wire codec exposes flat scalars. Unknown nested metadata must survive.
    stored = {**item, "foreign": {"M": {"label": {"S": "preserve"}}}}
    repo._get_client().put_item(TableName=repo.table_name, Item=stored)
    rust._engine.record_requests(True)
    assert rust._engine.speculative_consume(*key, amount) == (expected, item)
    assert rust._engine.record_requests(False) == [
        ("update_item", "ConditionalCheckFailedException")
    ]
    assert row(repo, *key) == stored


def test_finished_reservation_preserves_entries_and_rejects_new_charges(repo):
    rust = native.SyncRateLimiter(repo)
    with rust.acquire(
        "finished", "chat", {"tokens": 1}, limits=[Limit.per_day("tokens", 10)]
    ) as lease:
        entries = lease.entries
        assert len(entries) == 1
    assert lease.entries == entries
    assert lease.consumed == {"tokens": 1}
    with pytest.raises(LeaseExpiredError):
        lease.adjust(tokens=1)


def test_python_shard_selector_error_cannot_charge_a_fallback_slot(repo, monkeypatch):
    key = ("broken-selector", "chat")
    rust = native.SyncRateLimiter(repo)
    limits = [Limit.per_minute("tokens", 10)]
    with rust.acquire(*key, {"tokens": 0}, limits=limits):
        pass
    before = row(repo, *key)

    def fail(*args, **kwargs):
        raise RuntimeError("injected shard selection failure")

    monkeypatch.setattr(repo, "select_shard", fail)
    with pytest.raises(RateLimiterUnavailable):
        with rust.acquire(*key, {"tokens": 1}, limits=limits):
            pytest.fail("unexpected admission after a shard selection error")
    assert row(repo, *key) == before


def test_native_constructor_rejects_the_reserved_namespace(repo):
    from zae_limiter import _native

    with pytest.raises(_native.NativeError) as exc:
        _native.Engine(repo.table_name, "_", repo.region, repo.endpoint_url, object(), True)
    assert exc.value.args == ("invalid", "invalid namespace ID")
