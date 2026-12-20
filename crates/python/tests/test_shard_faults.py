"""Race real client requests with a second writer on DynamoDB Local.

Only the client under test goes through the loopback proxy. Inject a competing
write just before DynamoDB evaluates a request, or lose a successful reply.
The second writer and every assertion use a separate direct connection.
"""

import json
from datetime import timedelta
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from zae_limiter import (
    LeaseExpiredError,
    Limit,
    RateLimiter,
    RateLimiterUnavailable,
    RateLimitExceeded,
    Repository,
    SyncRateLimiter,
    SyncRepository,
    ValidationError,
    _native,
    native,
    schema,
)

NOW = 1_850_000_000_000
RPM = Limit.per_minute("rpm", 640)


@pytest.fixture(scope="module")
def proxy(repo):
    upstream = urlsplit(repo.endpoint_url)
    assert upstream.hostname in {"127.0.0.1", "localhost"}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = self.rfile.read(int(self.headers["Content-Length"]))
            operation = self.headers["X-Amz-Target"].split(".")[-1]
            connection = HTTPConnection(upstream.hostname, upstream.port, timeout=10)
            try:
                server.before(operation, json.loads(body))
                connection.request("POST", "/", body, dict(self.headers))
                response = connection.getresponse()
                data = response.read()
                status = response.status
                if status == 200 and server.lose_reply(operation):
                    status, data = 500, b'{"__type":"InternalServerError"}'
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Content-Type", response.getheader("Content-Type"))
                self.end_headers()
                self.wfile.write(data)
            except Exception as exc:
                errors.append(exc)
                self.send_error(400)
            finally:
                connection.close()

        def log_message(self, *args):
            pass

    errors = []
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()
            if errors:
                raise errors[0]


def n(value):
    return {"N": str(value)}


class Bucket:
    def __init__(self, repo, proxy):
        self.repo = repo
        self.proxy = proxy
        self.key = (uuid4().hex, "api")
        self.rust = native.SyncRateLimiter(repo)
        self.rust._engine = _native.Engine(
            repo.table_name,
            repo.namespace_id,
            repo.region,
            f"http://127.0.0.1:{proxy.server_port}",
            native._Context(repo),
            True,
        )
        self.slot = 0
        self.calls = 0
        self.proxy.before = lambda *_: None
        self.proxy.lose_reply = lambda _: False

    def before(self, operation, action):
        def inject(name, request):
            if name == operation:
                self.calls += 1
                action(self.calls, request)

        self.proxy.before = inject

    def read(self, slot=0):
        return self.repo._read_bucket_item(*self.key, slot)

    def put(self, slot, item):
        pk = schema.pk_bucket(self.repo.namespace_id, *self.key, slot)
        self.repo._get_client().put_item(
            TableName=self.repo.table_name, Item={**item, "PK": {"S": pk}}
        )

    def delete(self, slot):
        item = self.read(slot)
        self.repo._get_client().delete_item(
            TableName=self.repo.table_name, Key={k: item[k] for k in ("PK", "SK")}
        )

    def reserve(self, amount=0):
        return self.rust._start(*self.key, {"rpm": amount}, [RPM], None)

    def raise_shards(self):
        return self.rust.raise_shards(*self.key)

    def collapse(self):
        return self.rust._engine.collapse_shards(*self.key)

    def balance(self, slot=0):
        item = self.read(slot)
        width = int(item["shard_count"]["N"])
        lag = max(0, int(item["b_rpm_fi"]["N"]) - NOW * 640_000)
        return (640_000 * 60_000 - lag) // (width * 60_000)

    def legacy(self, slots, width=64):
        """Store live shards with previous widths and balances in whole tokens."""
        self.reserve().finish(False)
        base = self.read()
        for slot, old_width, balance in [(0, width, 4), *slots]:
            lag = (640 - balance * old_width) * 1000 * 60_000
            self.put(
                slot,
                {
                    **base,
                    "shard_count": n(old_width),
                    "b_rpm_fi": n(NOW * 640_000 + lag),
                },
            )


@pytest.fixture
def bucket(repo, proxy, monkeypatch):
    bucket = Bucket(repo, proxy)
    monkeypatch.setattr(repo, "_now_ms", lambda: NOW)
    monkeypatch.setattr(repo, "select_shard", lambda *args, **kwargs: (bucket.slot, 0))
    return bucket


@pytest.mark.parametrize("rollback", [False, True])
def test_lost_update_reply_never_replays_a_committed_charge_or_refund(bucket, rollback):
    lease = bucket.reserve(7)
    if not rollback:
        lease.finish(False)
    bucket.before("UpdateItem", lambda *_: None)
    bucket.proxy.lose_reply = lambda op: op == "UpdateItem"
    with pytest.raises(RateLimiterUnavailable), native._errors(bucket.key[0]):
        if rollback:
            lease.finish(True)
        else:
            bucket.reserve(3)
    assert bucket.calls == 1
    if rollback:
        # The lease is spent even when its final result is unknown.
        with pytest.raises(LeaseExpiredError), native._errors(bucket.key[0]):
            lease.finish(True)
        assert bucket.calls == 1
    spent = 0 if rollback else 10_000
    assert bucket.balance() == 640_000 - spent
    assert bucket.read()["b_rpm_tc"] == n(spent)


def test_legacy_drain_preserves_a_narrower_shards_credit_and_debt(bucket):
    # This slot legitimately held 17 of its 20 tokens at width 32. Its
    # eventual share at width 64 is only 10. The destination is now width 1.
    bucket.legacy([(1, 32, 17), (2, 32, -3)])
    assert bucket.collapse() == (64, 1, 2)
    assert bucket.balance() == 18_000
    assert bucket.read(1) is bucket.read(2) is None


def test_legacy_drain_losing_a_write_counts_the_concurrent_spend_once(bucket):
    bucket.legacy([(1, 64, 9)])

    def spend(attempt, request):
        if attempt == 1:
            # The spend wins immediately before the transaction closes the slot.
            assert bucket.read()["shard_count"] == n(64)
            old = bucket.read(1)
            old["b_rpm_fi"] = n(int(old["b_rpm_fi"]["N"]) + 64 * 60_000 * 1000)
            old["b_rpm_tc"] = n(1000)
            bucket.put(1, old)

    bucket.before("TransactWriteItems", spend)
    assert bucket.collapse() == (64, 1, 1)
    assert bucket.calls == 2
    assert bucket.balance() == 12_000
    assert bucket.read(1) is None
    assert bucket.collapse() == (1, 1, 0)
    assert bucket.balance() == 12_000


def test_rust_consume_ignores_zero_but_rejects_undeclared_limits(bucket):
    lease = bucket.reserve(2)
    original = bucket.read()
    with pytest.raises(ValidationError, match="undeclared limit"), native._errors(bucket.key[0]):
        lease.consume("api", {"unknown": 1})
    lease.consume("api", {"rpm": 0})
    assert lease.consumed("api") == {"rpm": 2}
    assert bucket.read() == original
    lease.finish(False)


def test_rollback_wont_mix_bypassed_and_charged_spends(bucket):
    lease = bucket.reserve(3)
    bucket.repo.bypass_entity(bucket.key[0], resource="api", principal="test")
    lease.consume("api", {"rpm": 2})
    charged = bucket.read()
    assert "bypass" in charged
    with pytest.raises(LeaseExpiredError), native._errors(bucket.key[0]):
        lease.finish(True)
    assert bucket.read() == charged


@pytest.mark.parametrize("field", ["missing", "quota", "capacity"])
def test_refund_rejects_reconfigured_limits_atomically(bucket, field):
    lease = bucket.reserve(200)
    assert bucket.raise_shards() == 2
    slot = int(field == "capacity")
    row = bucket.read(slot)
    if field == "missing":
        del row["b_rpm_cp"]
    elif field == "quota":
        del row["b_rpm_fi"]
        row.update(
            b_rpm_ra=n(0),
            b_rpm_rp=n(1000),
            b_rpm_rsa=n(7200),
            b_rpm_ws=n(NOW),
            b_rpm_wa=n(NOW),
            b_rpm_tk=n(120_000),
            b_rpm_gc=n(2),
        )
    else:
        row["b_rpm_cp"] = n(641_000)
    bucket.put(slot, row)
    charged = bucket.read(), bucket.read(1)
    with pytest.raises(LeaseExpiredError), native._errors(bucket.key[0]):
        lease.finish(True)
    assert (bucket.read(), bucket.read(1)) == charged


@pytest.mark.parametrize(
    ("slot", "change"),
    [
        (0, {"rx": n(NOW + 1)}),
        (1, {"rx": n(NOW + 1)}),
        (1, {"shard_count": n(4)}),
        (1, {"sgen": n(NOW + 1)}),
        (1, {"pinc": {"S": "another-owner"}}),
    ],
)
def test_refund_retries_the_whole_read_on_transient_contention(bucket, slot, change):
    lease = bucket.reserve(200)
    assert bucket.raise_shards() == 2
    original = [bucket.read(i) for i in range(2)]
    bucket.put(slot, {**original[slot], **change})

    def restore(attempt, request):
        # Each attempt reads the source first, then any recipients.
        if attempt == 2 + slot:
            assert bucket.read(1 - slot) == original[1 - slot]
            bucket.put(slot, original[slot])

    bucket.before("BatchGetItem", restore)
    lease.finish(True)
    assert bucket.calls == 3 + slot
    assert [bucket.balance(i) for i in range(2)] == [320_000, 320_000]
    assert [bucket.read(i)["b_rpm_tc"] for i in range(2)] == [n(0), n(0)]


def test_refund_exhausts_retries_without_partial_credit(bucket):
    lease = bucket.reserve(200)
    assert bucket.raise_shards() == 2
    bucket.put(1, {**bucket.read(1), "rx": n(NOW + 1)})
    original = bucket.read(), bucket.read(1)
    bucket.before("BatchGetItem", lambda *_: None)
    with pytest.raises(RateLimiterUnavailable), native._errors(bucket.key[0]):
        lease.finish(True)
    assert bucket.calls == 2 * 24
    assert (bucket.read(), bucket.read(1)) == original


def test_refund_with_room_on_parent_does_not_move_credit(bucket):
    lease = bucket.reserve(100)
    assert bucket.raise_shards() == 2
    bucket.reserve(100).finish(False)
    recipient = bucket.read(1)
    lease.finish(True)
    assert bucket.balance() == 320_000
    assert bucket.read()["b_rpm_tc"] == n(100_000)
    assert bucket.read(1) == recipient


def test_refund_skips_missing_descendant_and_credits_a_live_one(bucket):
    lease = bucket.reserve(200)
    assert bucket.raise_shards() == 2
    assert bucket.raise_shards() == 4
    bucket.delete(1)
    lease.finish(True)
    assert bucket.read(1) is None
    assert [bucket.balance(i) for i in (0, 2, 3)] == [160_000] * 3
    assert bucket.read()["b_rpm_tc"] == n(0)


def test_refund_racing_a_second_split_replans_from_the_new_width(bucket):
    lease = bucket.reserve(200)
    assert bucket.raise_shards() == 2

    def split(attempt, request):
        if attempt == 1:
            assert native.SyncRateLimiter(bucket.repo).raise_shards(*bucket.key) == 4

    bucket.before("TransactWriteItems", split)
    lease.finish(True)
    assert bucket.calls == 2
    assert [bucket.balance(i) for i in range(4)] == [160_000] * 4
    assert [bucket.read(i)["b_rpm_tc"] for i in range(4)] == [n(0)] * 4


@pytest.mark.parametrize("change", [{"sgen": n(NOW + 1)}, {"shard_count": n(4)}])
def test_refund_waits_for_a_coherent_source_shard(bucket, change):
    bucket.reserve().finish(False)
    assert bucket.raise_shards() == 2
    bucket.slot = 1
    lease = bucket.reserve(10)
    original = bucket.read(1)
    bucket.put(1, {**original, **change})

    def restore(attempt, request):
        if attempt == 2:
            assert bucket.read(1)["b_rpm_tc"] == n(10_000)
            bucket.put(1, original)

    bucket.before("BatchGetItem", restore)
    lease.finish(True)
    assert bucket.calls == 2
    assert bucket.read(1)["sgen"] == bucket.read()["sgen"]
    assert bucket.read(1)["b_rpm_tc"] == n(0)
    assert bucket.balance(1) == 320_000


@pytest.mark.parametrize(
    "change", [{"rx": n(NOW + 4000)}, {"sgen": n(NOW + 1)}, {"shard_count": n(2)}]
)
def test_split_rejects_a_changed_marker_or_topology_after_marking(bucket, change):
    bucket.reserve(5).finish(False)
    original = bucket.read()

    def replace(attempt, request):
        row = bucket.read()
        if "rx" in row:
            bucket.put(0, {**row, **change})

    bucket.before("BatchGetItem", replace)
    with pytest.raises(RateLimiterUnavailable):
        bucket.raise_shards()
    assert bucket.read() == {**original, **change}
    assert bucket.read(1) is None


def test_split_loses_the_final_compare_and_swap(bucket):
    bucket.reserve(5).finish(False)
    original = bucket.read()

    def race(attempt, request):
        if attempt == 2:
            bucket.put(0, {**bucket.read(), "b_rpm_tc": n(6000)})

    bucket.before("TransactWriteItems", race)
    with pytest.raises(RateLimiterUnavailable):
        bucket.raise_shards()
    assert bucket.read() == {**original, "b_rpm_tc": n(6000)}
    assert bucket.read(1) is None


def test_interrupted_drain_retries_only_the_uncommitted_batch(bucket):
    bucket.legacy([(1, 128, 3), (127, 128, 2)], width=128)

    def race_last_batch(attempt, request):
        if any(
            a.get("Delete", {}).get("Key", {}).get("PK") == bucket.read(127)["PK"]
            for a in request["TransactItems"]
            if "Delete" in a
        ):
            assert bucket.read(1) is None
            assert bucket.read(127)["rx"] == n(schema.COLLAPSE_FENCE)
            bucket.put(127, {**bucket.read(127), "b_rpm_tc": n(attempt * 1000)})

    bucket.before("TransactWriteItems", race_last_batch)
    with pytest.raises(RateLimiterUnavailable):
        bucket.rust.collapse_shards(*bucket.key)
    assert bucket.calls == 2 + 1 + 24  # two fence batches, first drain, exhausted retries
    assert bucket.balance() == 7000
    assert bucket.read()["drain_count"] == n(128)
    assert bucket.read()["drain_at"] == n(NOW)
    assert bucket.read(127)["b_rpm_tc"] == n(27_000)
    bucket.proxy.before = lambda *_: None
    assert bucket.collapse() == (128, 1, 1)
    assert bucket.balance() == 9000
    assert bucket.read(127) is None
    assert {"drain_count", "drain_at"}.isdisjoint(bucket.read())
    assert bucket.collapse() == (1, 1, 0)
    assert bucket.balance() == 9000


@pytest.mark.parametrize(
    "change",
    [
        {"sgen": n(NOW + 1)},
        {"b_extra_cp": n(640_000), "b_extra_ra": n(640_000), "b_extra_rp": n(60_000)},
    ],
)
def test_drain_keeps_new_generation_and_unknown_rate_rows(bucket, change):
    bucket.legacy([(1, 64, 9)])
    row = {**bucket.read(1), **change}
    bucket.put(1, row)
    with pytest.raises(RateLimiterUnavailable):
        bucket.rust.collapse_shards(*bucket.key)
    if "sgen" in change:
        assert bucket.read(1) == row
        assert bucket.read()["shard_count"] == n(64)
    else:
        assert bucket.read(1) == {**row, "rx": n(schema.COLLAPSE_FENCE)}
        assert bucket.read()["drain_count"] == n(64)
    assert bucket.balance() == 4000


def test_legacy_drain_skips_old_session_grants_and_converts_rate_periods(bucket):
    bucket.legacy([(1, 64, 9)])
    row = bucket.read(1)
    row.update(
        b_session_cp=n(4000),
        b_session_ra=n(0),
        b_session_rp=n(1000),
        b_session_rsa=n(3600),
        b_session_tk=n(1000),
        b_session_ws=n(NOW),
        b_rpm_rp=n(30_000),
        b_rpm_fi=n(NOW * 640_000 + 64 * 30_000 * 1000),
    )
    bucket.put(1, row)
    assert bucket.collapse() == (64, 1, 1)
    assert bucket.balance() == 13_000
    assert not any(k.startswith("b_session_") for k in bucket.read())


def test_legacy_drain_losing_the_flip_does_not_delete_any_shard(bucket):
    bucket.legacy([(1, 64, 9)])
    source = bucket.read(1)
    competing = {**bucket.read(), "b_rpm_tc": n(1000)}
    bucket.before("TransactWriteItems", lambda *_: bucket.put(0, competing))
    with pytest.raises(RateLimiterUnavailable):
        bucket.rust.collapse_shards(*bucket.key)
    assert bucket.calls == 1
    assert bucket.read() == competing
    assert bucket.read(1) == source


def test_malformed_drain_marker_cannot_delete_a_normal_shard(bucket):
    bucket.reserve().finish(False)
    assert bucket.raise_shards() == 2
    bucket.put(0, {**bucket.read(), "drain_count": n(64), "drain_at": n(NOW)})
    original = bucket.read(), bucket.read(1)
    with pytest.raises(RateLimiterUnavailable, match="inconsistent pending collapse"):
        bucket.rust.collapse_shards(*bucket.key)
    assert (bucket.read(), bucket.read(1)) == original


def test_legacy_draw_retries_if_slot_has_a_different_width(bucket):
    bucket.legacy([(1, 32, 9)])
    assert bucket.raise_shards() == 64  # invalidate the original single-slot image
    bucket.slot = 1
    original = bucket.read(1)

    def redirect(attempt, request):
        keys = request["RequestItems"][bucket.repo.table_name]["Keys"]
        if len(keys) == 1 and keys[0]["PK"] == original["PK"]:
            bucket.slot = 0

    bucket.before("BatchGetItem", redirect)
    bucket.reserve(1).finish(False)
    assert bucket.read(1) == original
    assert bucket.balance() == 3000


def test_check_refuses_to_recreate_an_oversized_legacy_family(bucket):
    bucket.legacy([(63, 64, 9)])
    bucket.delete(0)
    original = bucket.read(63)
    with pytest.raises(RateLimiterUnavailable, match="legacy over-sharded bucket"):
        bucket.rust.check_availability(*bucket.key, limits=[RPM])
    assert bucket.read() is None
    assert bucket.read(63) == original


def test_configured_limit_cannot_split_a_nonexistent_bucket(bucket):
    bucket.repo.set_limits(bucket.key[0], [RPM], resource="api", principal="test")
    with pytest.raises(ValidationError, match="bucket does not exist"):
        bucket.raise_shards()
    assert bucket.read() is bucket.read(1) is None


@pytest.mark.parametrize("change", [{"sgen": n(NOW + 1)}, {"shard_count": n(4)}, None])
def test_check_rejects_an_inconsistent_or_disappearing_family(bucket, change):
    bucket.reserve(120).finish(False)
    assert bucket.raise_shards() == 2

    def replace(attempt, request):
        keys = request["RequestItems"][bucket.repo.table_name]["Keys"]
        if len(keys) == 2 and all(key["SK"] == {"S": "#STATE"} for key in keys):
            if change:
                bucket.put(1, {**bucket.read(1), **change})
            else:
                bucket.delete(1)
                bucket.delete(0)

    bucket.before("BatchGetItem", replace)
    with pytest.raises(RateLimiterUnavailable):
        bucket.rust.check_availability(*bucket.key, limits=[RPM])
    if change:
        assert all(bucket.read(1)[name] == value for name, value in change.items())
    else:
        assert bucket.read() is bucket.read(1) is None


def test_mixed_width_read_projects_credit_and_admission_repairs_it(bucket):
    bucket.reserve().finish(False)
    assert bucket.raise_shards() == 2
    assert bucket.raise_shards() == 4
    row = bucket.read(1)
    row.update(shard_count=n(2), b_rpm_fi=n(NOW * 640_000 + 220_000 * 2 * 60_000))
    bucket.put(1, row)
    assert bucket.rust.check_availability(*bucket.key, limits=[RPM]).available == {"rpm": 580}
    assert bucket.read(1) == row
    bucket.reserve(1).finish(False)
    assert bucket.read(1)["shard_count"] == n(4)
    assert [bucket.balance(i) for i in range(4)] == [159_000, 100_000, 160_000, 160_000]


@pytest.mark.parametrize("missing", ["tk", "ws"])
def test_session_repair_shares_one_grant_and_one_anchor(bucket, missing):
    limits = [RPM, Limit.quota("session", 100, reset_after=timedelta(hours=2))]
    bucket.rust._start(*bucket.key, {"session": 10}, limits, None).finish(False)
    assert bucket.raise_shards() == 2
    row = bucket.read(1)
    if missing == "tk":
        # The child predates the quota. Its donor still holds the whole balance.
        bucket.put(0, {**bucket.read(), "b_session_tk": n(90_000), "b_session_gc": n(1)})
        row = {k: v for k, v in row.items() if not k.startswith("b_session_")}
    else:
        del row["b_session_ws"]
    bucket.put(1, row)
    bucket.slot = 1
    bucket.rust._start(*bucket.key, {"session": 1}, limits, None).finish(False)
    assert [bucket.read(i)["b_session_ws"] for i in range(2)] == [n(NOW), n(NOW)]
    assert [bucket.read(i)["b_session_tk"] for i in range(2)] == [n(40_000), n(49_000)]
    assert [bucket.balance(i) for i in range(2)] == [320_000, 320_000]


@pytest.mark.parametrize("hot", [False, True])
def test_warm_wcu_exhaustion_requires_confirmation_before_a_split(bucket, monkeypatch, hot):
    bucket.reserve().finish(False)
    # Leave one WCU. A successful update will cache an exhausted image.
    bucket.put(0, {**bucket.read(), "b_wcu_fi": n((NOW + 999) * 1_000_000)})
    seen = []

    def confirm(key, counter):
        seen.append((key, counter))
        return hot

    monkeypatch.setattr(bucket.repo._fill_images, "is_wcu_hot", confirm)
    bucket.reserve(1).finish(False)
    assert not seen
    bucket.reserve(1).finish(False)
    assert seen == [((bucket.repo.namespace_id, *bucket.key, 0), 1000)]
    width = 2 if hot else 1
    assert bucket.read()["shard_count"] == n(width)
    assert sum(bucket.balance(i) for i in range(width)) == 638_000
    assert sum(int(bucket.read(i)["b_rpm_tc"]["N"]) for i in range(width)) == 2000


def test_concurrent_spend_during_legacy_quota_repair_is_counted_once(bucket):
    limits = [RPM, Limit.quota("session", 100, reset_after=timedelta(hours=2))]
    bucket.rust._start(*bucket.key, {"session": 10}, limits, None).finish(False)
    assert bucket.raise_shards() == 2
    # The older donor has no grant divisor, and still covers both slots.
    donor = {**bucket.read(), "b_session_tk": n(90_000)}
    del donor["b_session_gc"]
    bucket.put(0, donor)
    bucket.put(1, {k: v for k, v in bucket.read(1).items() if not k.startswith("b_session_")})

    def race(attempt, request):
        if attempt == 1:
            bucket.put(0, {**donor, "b_session_tk": n(89_000), "b_session_tc": n(11_000)})

    bucket.slot = 1
    bucket.before("TransactWriteItems", race)
    bucket.rust._start(*bucket.key, {"session": 1}, limits, None).finish(False)
    assert bucket.calls == 2
    assert "b_session_gc" not in bucket.read()
    assert [bucket.read(i)["b_session_tk"] for i in range(2)] == [n(39_000), n(49_000)]
    assert [bucket.read(i)["b_session_tc"] for i in range(2)] == [n(11_000), n(1000)]


def test_first_quota_on_an_existing_rate_family_allocates_one_grant(bucket):
    bucket.reserve(40).finish(False)
    assert bucket.raise_shards() == 2
    rates = [bucket.balance(i) for i in range(2)]
    limits = [RPM, Limit.quota("session", 100, reset_after=timedelta(hours=2))]
    # Neither slot has an older grant to donate. A rejected first draw may
    # initialize the window, but it must leave the entire allowance intact.
    bucket.slot = 1
    with pytest.raises(RateLimitExceeded):
        bucket.rust._start(*bucket.key, {"session": 51}, limits, None)
    assert [bucket.read(i)["b_session_tk"] for i in range(2)] == [n(50_000), n(50_000)]
    bucket.rust._start(*bucket.key, {"session": 3}, limits, None).finish(False)
    assert [bucket.read(i)["b_session_tk"] for i in range(2)] == [n(50_000), n(47_000)]
    assert [bucket.balance(i) for i in range(2)] == rates


def test_legacy_collapse_keeps_root_spend_before_the_first_fence(bucket):
    bucket.legacy([(1, 128, 3), (127, 128, 2)], width=128)

    def spend(attempt, _):
        if attempt == 1:
            row = bucket.read()
            row["b_rpm_fi"] = n(int(row["b_rpm_fi"]["N"]) + 128 * 60_000 * 1000)
            row["b_rpm_tc"] = n(1000)
            bucket.put(0, row)

    bucket.before("TransactWriteItems", spend)
    assert bucket.collapse() == (128, 1, 2)
    assert bucket.balance() == 8000
    assert bucket.read()["b_rpm_tc"] == n(1000)


@pytest.mark.asyncio
@pytest.mark.parametrize("rollback", [False, True])
@pytest.mark.parametrize("use_async", [False, True])
async def test_python_sdk_never_replays_an_ambiguous_update(bucket, rollback, use_async):
    settings = dict(
        stack=bucket.repo.stack_name,
        region=bucket.repo.region,
        endpoint_url=f"http://127.0.0.1:{bucket.proxy.server_port}",
    )

    def lose_next_reply():
        bucket.before("UpdateItem", lambda *_: None)
        bucket.proxy.lose_reply = lambda op: op == "UpdateItem" and bucket.calls == 1

    if use_async:
        repo = await Repository.connect(**settings)
        repo._now_ms = lambda: NOW
        client = RateLimiter(repository=repo)
        try:
            if rollback:
                with pytest.raises(RuntimeError, match="abort"):
                    async with client.acquire(*bucket.key, {"rpm": 7}, limits=[RPM]):
                        lose_next_reply()
                        raise RuntimeError("abort")
            else:
                async with client.acquire(*bucket.key, {"rpm": 7}, limits=[RPM]):
                    pass
                lose_next_reply()
                with pytest.raises(RateLimiterUnavailable):
                    async with client.acquire(*bucket.key, {"rpm": 3}, limits=[RPM]):
                        pytest.fail("the admission outcome was unknown")
        finally:
            await repo.close()
    else:
        repo = SyncRepository.connect(**settings)
        repo._now_ms = lambda: NOW
        client = SyncRateLimiter(repository=repo)
        try:
            if rollback:
                with pytest.raises(RuntimeError, match="abort"):
                    with client.acquire(*bucket.key, {"rpm": 7}, limits=[RPM]):
                        lose_next_reply()
                        raise RuntimeError("abort")
            else:
                with client.acquire(*bucket.key, {"rpm": 7}, limits=[RPM]):
                    pass
                lose_next_reply()
                with pytest.raises(RateLimiterUnavailable):
                    with client.acquire(*bucket.key, {"rpm": 3}, limits=[RPM]):
                        pytest.fail("the admission outcome was unknown")
        finally:
            repo.close()
    spent = 0 if rollback else 10_000
    assert bucket.calls == 1
    assert bucket.balance() == 640_000 - spent
    assert bucket.read()["b_rpm_tc"] == n(spent)
