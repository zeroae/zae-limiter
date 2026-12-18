"""Cross-client collapse races against DynamoDB Local, with real conditional writes."""

from uuid import uuid4

import pytest

from zae_limiter import Limit, RateLimitExceeded, SyncRateLimiter, SyncRepository, native, schema

NOW = 1_850_000_000_000
RPM = Limit.per_minute("rpm", 640)


def spend(client, key, amount):
    with client.acquire(*key, {"rpm": amount}, limits=[RPM]) as lease:
        return lease.entries[0]._shard_id


@pytest.fixture
def reader(repo):
    other = SyncRepository.connect(
        stack=repo.stack_name, region=repo.region, endpoint_url=repo.endpoint_url
    )
    try:
        other._now_ms = lambda: NOW
        select = other.select_shard

        def last_slot(*args, **kwargs):
            _, width = select(*args, **kwargs)
            return width - 1, width

        other.select_shard = last_slot
        yield other
    finally:
        other.close()


@pytest.mark.parametrize("rust_reader", [False, True])
def test_paused_python_drain_rejects_a_cached_sibling(repo, reader, monkeypatch, rust_reader):
    monkeypatch.setattr(repo, "_now_ms", lambda: NOW)
    key = (uuid4().hex, "api")
    owner = SyncRateLimiter(repository=repo)
    spend(owner, key, 4)
    assert repo.raise_shards(*key, 1) == 2
    stale = native.SyncRateLimiter(reader) if rust_reader else SyncRateLimiter(repository=reader)
    spend(SyncRateLimiter(repository=reader), key, 0)
    assert reader.refresh_bucket_generation(*key) == 2
    assert spend(stale, key, 5) == 1
    assert spend(stale, key, 1) == 1
    old = repo._read_bucket_item(*key, 1)

    def stop_before_delete(*args):
        raise InterruptedError

    with monkeypatch.context() as patch:
        patch.setattr(repo, "_drain_shard", stop_before_delete)
        with pytest.raises(InterruptedError):
            repo.collapse_shards(*key)

    assert repo._read_bucket_item(*key, 0)["shard_count"] == {"N": "1"}
    closed = {**old, "rx": {"N": str(schema.COLLAPSE_FENCE)}}
    assert repo._read_bucket_item(*key, 1) == closed
    # The stale client's first write targets the sibling. It can only pay
    # on the authoritative root, even after an ordinary resize lock would expire.
    reader._now_ms = lambda: NOW + 3 * schema.RAISE_MARKER_MS
    assert spend(stale, key, 3) == 0
    assert repo._read_bucket_item(*key, 1) == closed
    assert repo.collapse_shards(*key).drained == 1
    assert repo._read_bucket_item(*key, 1) is None
    assert repo._read_bucket_item(*key, 0)["b_rpm_tc"] == {"N": "7000"}


@pytest.mark.parametrize("use_rust", [False, True])
def test_changed_sibling_rejects_warm_admission_with_bounded_reads(
    repo, reader, monkeypatch, use_rust
):
    monkeypatch.setattr(repo, "_now_ms", lambda: NOW)
    key = (uuid4().hex, "api")
    owner = SyncRateLimiter(repository=repo)
    spend(owner, key, 1)
    assert repo.raise_shards(*key, 1) == 2
    spend(SyncRateLimiter(repository=reader), key, 0)
    assert reader.refresh_bucket_generation(*key) == 2
    client = native.SyncRateLimiter(reader) if use_rust else SyncRateLimiter(repository=reader)
    assert spend(client, key, 1) == 1
    assert spend(client, key, 1) == 1
    item = {**repo._read_bucket_item(*key, 1), "sgen": {"N": str(NOW + 1)}}
    repo._get_client().put_item(TableName=repo.table_name, Item=item)
    calls = []
    if use_rust:
        client._engine.record_requests(True)
    else:
        sdk = reader._get_client()
        send = sdk._make_api_call

        def trace(op, args):
            calls.append(op)
            return send(op, args)

        monkeypatch.setattr(sdk, "_make_api_call", trace)
    with pytest.raises(RateLimitExceeded) as error:
        spend(client, key, 1)
    assert error.value.contended
    if use_rust:
        calls = [op for op, _ in client._engine.record_requests(False)]
        assert calls == ["update_item"] + ["batch_get_item"] * 3
    else:
        assert calls == ["UpdateItem", "GetItem"]
    assert repo._read_bucket_item(*key, 1) == item


@pytest.mark.parametrize("rust_refund", [False, True])
@pytest.mark.parametrize("rust_collapse", [False, True])
def test_refund_follows_a_real_collapse(repo, reader, monkeypatch, rust_refund, rust_collapse):
    monkeypatch.setattr(repo, "_now_ms", lambda: NOW)
    key = (uuid4().hex, "api")
    owner = SyncRateLimiter(repository=repo)
    spend(owner, key, 4)
    assert repo.raise_shards(*key, 1) == 2
    spend(SyncRateLimiter(repository=reader), key, 0)
    assert reader.refresh_bucket_generation(*key) == 2
    client = native.SyncRateLimiter(reader) if rust_refund else SyncRateLimiter(repository=reader)
    with pytest.raises(InterruptedError):
        with client.acquire(*key, {"rpm": 10}, limits=[RPM]) as lease:
            assert lease.entries[0]._shard_id == 1
            if rust_collapse:
                assert native.SyncRateLimiter(repo).collapse_shards(*key) == 1
            else:
                assert repo.collapse_shards(*key).drained == 1
            assert repo._read_bucket_item(*key, 0)["collapsed_from"] == {"N": str(NOW)}
            assert repo._read_bucket_item(*key, 1) is None
            raise InterruptedError
    assert owner.check_availability(*key, limits=[RPM]).available == {"rpm": 636}


@pytest.mark.parametrize("rust_resume", [False, True])
@pytest.mark.parametrize("lost", ["preparation", "flip", "first_transfer"])
def test_lost_collapse_response_recovers_once(repo, monkeypatch, rust_resume, lost):
    monkeypatch.setattr(repo, "_now_ms", lambda: NOW)
    key = (uuid4().hex, "api")
    owner = SyncRateLimiter(repository=repo)
    spend(owner, key, 0)
    base = repo._read_bucket_item(*key, 0)
    sdk = repo._get_client()
    for slot, balance in [(0, 4), (1, 3), (127, 2)]:
        lag = (640 - balance * 128) * 1000 * 60_000
        item = {
            **base,
            "PK": {"S": schema.pk_bucket(repo.namespace_id, *key, slot)},
            "GSI2SK": {"S": schema.gsi2_sk_bucket(key[0], slot)},
            "GSI3SK": {"S": schema.gsi3_sk_bucket(key[1], slot)},
            "shard_count": {"N": "128"},
            "b_rpm_fi": {"N": str(NOW * 640_000 + lag)},
        }
        sdk.put_item(TableName=repo.table_name, Item=item)
    send = sdk.transact_write_items

    def lost_response(**kwargs):
        result = send(**kwargs)
        if any("Delete" in action for action in kwargs["TransactItems"]):
            phase = "first_transfer"
        elif repo._read_bucket_item(*key, 0)["shard_count"] == {"N": "1"}:
            phase = "flip"
        else:
            phase = "preparation"
        if phase == lost:
            raise InterruptedError
        return result

    with monkeypatch.context() as patch:
        patch.setattr(sdk, "transact_write_items", lost_response)
        with pytest.raises(InterruptedError):
            repo.collapse_shards(*key)
    root = repo._read_bucket_item(*key, 0)
    if lost == "preparation":
        assert root["shard_count"] == {"N": "128"}
        assert root["sgen"] == {"N": str(NOW)}
        assert (
            root["rx"] == repo._read_bucket_item(*key, 1)["rx"] == {"N": str(schema.COLLAPSE_FENCE)}
        )
        assert "rx" not in repo._read_bucket_item(*key, 127)
        assert (
            schema.raise_deadline(root, NOW + 10 * schema.RAISE_MARKER_MS) == schema.COLLAPSE_FENCE
        )
    else:
        assert root["shard_count"] == {"N": "1"}
        assert root["drain_count"] == {"N": "128"}
        assert repo._read_bucket_item(*key, 127)["rx"] == {"N": str(schema.COLLAPSE_FENCE)}
        assert (repo._read_bucket_item(*key, 1) is None) == (lost == "first_transfer")
        assert repo.raise_shards(*key, 1) == 1
    pending = 1 if lost == "first_transfer" else 2
    if rust_resume:
        assert native.SyncRateLimiter(repo)._engine.collapse_shards(*key) == (128, 1, pending)
    else:
        assert repo.collapse_shards(*key).drained == pending
    root = repo._read_bucket_item(*key, 0)
    assert root["shard_count"] == {"N": "1"}
    assert {"rx", "drain_count", "drain_at"}.isdisjoint(root)
    assert repo._read_bucket_item(*key, 1) is repo._read_bucket_item(*key, 127) is None
    assert owner.check_availability(*key, limits=[RPM]).available == {"rpm": 9}
