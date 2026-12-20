"""Real SDK request counts and persisted balances during Rust settlement."""

from datetime import timedelta
from uuid import uuid4

import pytest

from zae_limiter import LeaseExpiredError, Limit, RateLimiterUnavailable, ScheduleEntry, native

NOW = 1_850_000_000_000


@pytest.fixture
def account(repo, monkeypatch):
    monkeypatch.setattr(repo, "_now_ms", lambda: NOW)
    return native.SyncRateLimiter(repo), (uuid4().hex, "chat")


@pytest.mark.parametrize("slot", [None, 0, 1])
def test_rollback_after_another_debit_needs_one_conditional_write(account, repo, monkeypatch, slot):
    rust, key = account
    limits = [Limit.per_minute("rpm", 100), Limit.per_day("tokens", 200)]
    charge = {"rpm": 3, "tokens": 7}
    if slot is not None:
        with rust.acquire(*key, {"rpm": 0}, limits=limits):
            pass
        assert rust.raise_shards(*key) == 2
        monkeypatch.setattr(repo, "select_shard", lambda *a, **kw: (slot, 2))
    lease = rust._start(*key, charge, limits, None)
    with rust.acquire(*key, {"rpm": 1, "tokens": 4}, limits=limits):
        pass
    rust._engine.record_requests(True)
    lease.finish(True)
    assert rust._engine.record_requests(False) == [("update_item", None)]
    assert rust.check_availability(*key, limits=limits).available == {"rpm": 99, "tokens": 196}
    source = repo._read_bucket_item(*key, slot or 0)
    assert source["b_rpm_tc"] == {"N": "1000"}
    assert source["b_tokens_tc"] == {"N": "4000"}


@pytest.mark.parametrize("replacement", ["sgen", "pinc", "missing_fill"])
def test_a_refund_cannot_recreate_a_missing_balance_or_credit_a_replacement(
    account, repo, replacement, monkeypatch
):
    monkeypatch.setattr(repo, "select_shard", lambda *a, **kw: (0, 2))
    rust, key = account
    limits = [Limit.per_minute("rpm", 100)]
    with rust.acquire(*key, {"rpm": 3}, limits=limits):
        pass
    assert rust.raise_shards(*key) == 2
    lease = rust._start(*key, {"rpm": 3}, limits, None)
    item = repo._read_bucket_item(*key, 0)
    if replacement == "sgen":
        item["sgen"] = {"N": str(NOW + 1)}
    elif replacement == "pinc":
        item["pinc"] = {"S": "replacement"}
    else:
        del item["b_rpm_fi"]
    repo._get_client().put_item(TableName=repo.table_name, Item=item)
    rust._engine.record_requests(True)
    with pytest.raises(LeaseExpiredError), native._errors(key[0]):
        lease.finish(True)
    assert rust._engine.record_requests(False) == [
        ("update_item", "ConditionalCheckFailedException"),
        ("batch_get_item", None),
    ]
    assert repo._read_bucket_item(*key, 0) == item


def test_a_quota_reset_during_work_keeps_the_new_grant_and_returns_only_rate_tokens(account, repo):
    rust, key = account
    limits = [
        Limit.per_minute("rpm", 100),
        Limit.quota("session", 5, reset_after=timedelta(hours=1)),
    ]
    lease = rust._start(*key, {"rpm": 3, "session": 2}, limits, None)
    item = repo._read_bucket_item(*key, 0)
    item["b_session_ws"] = item["b_session_wa"] = {"N": str(NOW + 1)}
    item["b_session_tk"] = {"N": "1000"}
    repo._get_client().put_item(TableName=repo.table_name, Item=item)
    rust._engine.record_requests(True)
    lease.finish(True)
    assert rust._engine.record_requests(False) == [
        ("update_item", "ConditionalCheckFailedException"),
        ("batch_get_item", None),
        ("update_item", None),
    ]
    updated = repo._read_bucket_item(*key, 0)
    assert updated["b_session_tk"] == item["b_session_tk"]
    assert updated["b_session_tc"] == item["b_session_tc"]
    assert updated["b_rpm_tc"] == {"N": "0"}


def test_one_write_refund_keeps_a_previously_exhausted_bucket_warm(account):
    rust, key = account
    limits = [
        Limit.per_minute("rpm", 1),
        Limit.quota("session", 1, reset_after=timedelta(hours=1)),
    ]
    amounts = {"rpm": 1, "session": 1}
    lease = rust._start(*key, amounts, limits, None)
    rust._engine.record_requests(True)
    lease.finish(True)
    with rust.acquire(*key, amounts, limits=limits):
        pass
    assert rust._engine.record_requests(False) == [("update_item", None), ("update_item", None)]


def test_return_after_window_expiry_cannot_reopen_or_credit_the_expired_window(
    account, repo, monkeypatch
):
    rust, key = account
    limits = [Limit.quota("session", 10, reset_after=timedelta(hours=1))]
    lease = rust._start(*key, {"session": 3}, limits, None)
    before = repo._read_bucket_item(*key, 0)
    monkeypatch.setattr(repo, "_now_ms", lambda: NOW + 3_600_000)
    rust._engine.record_requests(True)
    lease.finish(True)
    assert rust._engine.record_requests(False) == []
    assert repo._read_bucket_item(*key, 0) == before


@pytest.mark.parametrize("field, value", [("sgen", NOW + 1), ("shard_count", 4), ("rx", 2**63 - 1)])
def test_persistently_detached_or_frozen_source_gets_one_refresh(
    account, repo, monkeypatch, field, value
):
    rust, key = account
    limits = [Limit.per_minute("rpm", 100)]
    with rust.acquire(*key, {"rpm": 0}, limits=limits):
        pass
    assert rust.raise_shards(*key) == 2
    monkeypatch.setattr(repo, "select_shard", lambda *a, **kw: (1, 2))
    lease = rust._start(*key, {"rpm": 10}, limits, None)
    item = repo._read_bucket_item(*key, 1)
    item[field] = {"N": str(value)}
    repo._get_client().put_item(TableName=repo.table_name, Item=item)
    rust._engine.record_requests(True)
    with pytest.raises(RateLimiterUnavailable), native._errors(key[0]):
        lease.finish(True)
    assert rust._engine.record_requests(False) == [
        ("update_item", "ConditionalCheckFailedException"),
        ("batch_get_item", None),
        ("batch_get_item", None),
    ]
    assert repo._read_bucket_item(*key, 1) == item


def test_rollback_across_a_schedule_boundary_rebases_the_refund_once(account, repo, monkeypatch):
    rust, key = account
    start = NOW // 3_600_000 * 3_600_000
    now = start
    monkeypatch.setattr(repo, "_now_ms", lambda: now)
    limits = [
        Limit.custom("rpm", 3600, 1, 1).with_schedule(
            (ScheduleEntry("1 * * * *", refill_period_seconds=2),)
        )
    ]
    with rust.acquire(*key, {"rpm": 200}, limits=limits):
        pass
    lease = rust._start(*key, {"rpm": 700}, limits, None)
    now += 75_000
    rust._engine.record_requests(True)
    lease.finish(True)
    assert rust._engine.record_requests(False) == [("update_item", None)]
    # The other caller still owes 200 tokens less 60 at 1/s and 7.5 at 0.5/s.
    image = repo._read_bucket_item(*key, 0)
    assert image["b_rpm_fi"] == {"N": str(now * 1000 + 132_500 * 2000)}
    assert image["b_rpm_tc"] == {"N": "200000"}
    assert image["xi"] == {"N": str(now)}
