//! Drive the real retry loop with the SDK transport and paused Tokio time.
use super::*;
use crate::{
    Limit, blocking,
    dynamo::faults::{client, script},
};
use serde_json::{Value, json};
use std::sync::atomic::{AtomicUsize, Ordering::SeqCst};

const NOW: i64 = 1_800_000_000_000;

struct Frozen;
impl ClientContext for Frozen {
    fn now_ms(&self) -> Result<i64> {
        Ok(NOW)
    }
}

fn request() -> Request {
    Request::new("api", [("tokens", 1)]).with_limits([Limit::per_minute("tokens", 10)])
}

fn limiter(client: Client) -> RateLimiter {
    RateLimiter::new(client, "limits", "ns")
        .unwrap()
        .with_context(Frozen)
}

fn empty_bucket() -> Value {
    json!({
        "PK":{"S":"ns/BUCKET#child#api#0"}, "SK":{"S":"#STATE"},
        "rf":{"N":NOW.to_string()}, "xi":{"N":NOW.to_string()}, "cascade":{"BOOL":false},
        "b_tokens_cp":{"N":"10000"}, "b_tokens_ra":{"N":"10000"}, "b_tokens_rp":{"N":"60000"},
        "b_tokens_fi":{"N":((NOW+60_000)*10_000).to_string()}
    })
}

// Resolve only requested keys. Returning an unexpected row on a second read
// would mask missing strong reads after a conditional failure.
fn batch(request: &Value, rows: &[Value]) -> (u16, Value) {
    let table = &request["RequestItems"]["limits"];
    assert_eq!(table["ConsistentRead"], true);
    let version = json!({
        "PK":{"S":"_/SYSTEM#"}, "SK":{"S":"#VERSION"},
        "schema_version":{"S":"0.11.0"}, "lambda_version":{"S":env!("CARGO_PKG_VERSION")}
    });
    let items: Vec<_> = table["Keys"]
        .as_array()
        .unwrap()
        .iter()
        .filter_map(|key| {
            rows.iter()
                .chain([&version])
                .find(|r| r["PK"] == key["PK"] && r["SK"] == key["SK"])
        })
        .collect();
    (200, json!({"Responses":{"limits":items}}))
}

fn read_only(rows: Vec<Value>) -> Client {
    client(move |op, req| {
        assert_eq!(op, "BatchGetItem");
        batch(&req, &rows)
    })
}

#[test]
fn absent_or_already_resized_buckets_need_no_write() {
    let sync = blocking::RateLimiter::new(read_only(vec![]), "limits", "ns").unwrap();
    assert_eq!(sync.collapse_shards("child", "api").unwrap(), 0);
    let mut row = empty_bucket();
    row["shard_count"] = json!({"N":"2"});
    let sync = blocking::RateLimiter::new(read_only(vec![row]), "limits", "ns").unwrap();
    assert_eq!(sync.raise_shards_from("child", "api", Some(1)).unwrap(), 2);
}

#[tokio::test]
async fn reject_invalid_requests_before_table_access() {
    let sdk = client(|op, _| panic!("unexpected call to {op}"));
    for ns in ["", "_", "a/b", "x#y"] {
        assert!(matches!(
            RateLimiter::new(sdk.clone(), "limits", ns),
            Err(Error::Invalid(_))
        ));
    }
    let limiter = limiter(sdk);
    for requests in [
        vec![],
        vec![request(); 17],
        vec![Request::new("api", crate::Amounts::new())],
    ] {
        assert!(matches!(
            limiter.acquire_many("child", requests).await,
            Err(Error::Invalid(_))
        ));
    }
}

#[tokio::test]
async fn an_inactive_namespace_cannot_be_used_even_with_a_valid_id() {
    for status in ["deleted", "purging"] {
        let (sdk, calls) = script(
            "GetItem",
            [(
                200,
                json!({"Item":{"status":{"S":status},"namespace_id":{"S":"ns"}}}),
            )],
        );
        assert!(
            matches!(RateLimiter::connect(sdk, "limits", "default").await, Err(Error::Invalid(s)) if s == "inactive namespace")
        );
        assert_eq!(calls.try_recv().unwrap()["ConsistentRead"], true);
    }
}

#[tokio::test]
async fn self_parent_and_unknown_limit_never_reach_a_debit() {
    let meta = json!({"PK":{"S":"ns/ENTITY#child"}, "SK":{"S":"#META"}, "cascade":{"BOOL":true}, "parent_id":{"S":"child"}});
    let config = json!({"PK":{"S":"ns/ENTITY#child"}, "SK":{"S":"#CONFIG#api"}, "l_tokens_cp":{"N":"10"}, "l_tokens_ra":{"N":"10"}, "l_tokens_rp":{"N":"60"}});
    let bad_parent = limiter(read_only(vec![meta, empty_bucket()]));
    assert!(matches!(
        bad_parent.acquire("child", request()).await,
        Err(Error::Corrupt(_))
    ));
    let unknown = limiter(read_only(vec![config, empty_bucket()]));
    assert!(
        matches!(unknown.acquire("child",Request::new("api",[("other",1)])).await,Err(Error::Invalid(s)) if s == "unknown limit other")
    );
}

#[tokio::test]
async fn unrelated_parent_limits_are_excluded_from_the_attempt() {
    let mut parent = empty_bucket();
    parent["PK"] = json!({"S":"ns/BUCKET#parent#api#0"});
    let limiter = limiter(read_only(vec![
        empty_bucket(),
        parent,
        json!({"PK":{"S":"ns/ENTITY#child"}, "SK":{"S":"#META"}, "cascade":{"BOOL":true}, "parent_id":{"S":"parent"}}),
        json!({"PK":{"S":"ns/ENTITY#child"}, "SK":{"S":"#CONFIG#api"}, "l_tokens_cp":{"N":"10"}, "l_tokens_ra":{"N":"10"}, "l_tokens_rp":{"N":"60"}}),
        json!({"PK":{"S":"ns/ENTITY#parent"}, "SK":{"S":"#CONFIG#api"}, "l_other_cp":{"N":"20"}, "l_other_ra":{"N":"20"}, "l_other_rp":{"N":"60"}}),
    ]));
    let Err(Error::Exceeded(statuses)) = limiter
        .acquire("child", Request::new("api", [("tokens", 1)]))
        .await
    else {
        panic!("child must be rejected")
    };
    assert_eq!(statuses.len(), 1);
    assert_eq!(statuses[0].entity_id, "child");
}

#[tokio::test(start_paused = true)]
async fn a_persistent_resize_guard_is_never_bypassed_to_obtain_diagnostics() {
    let mut row = empty_bucket();
    row["rx"] = json!({"N":(NOW+1000).to_string()});
    let reads = Arc::new(AtomicUsize::new(0));
    let counter = reads.clone();
    let limiter = limiter(client(move |op, req| {
        assert_eq!(op, "BatchGetItem");
        let reply = batch(&req, std::slice::from_ref(&row));
        if reply.1["Responses"]["limits"]
            .as_array()
            .unwrap()
            .contains(&row)
        {
            counter.fetch_add(1, SeqCst);
        }
        reply
    }));
    let Err(Error::AdmissionContended(statuses)) = limiter.acquire("child", request()).await else {
        panic!("expected contention")
    };
    assert_eq!(reads.load(SeqCst), 25); // 24 attempts and one diagnostic read
    assert_eq!(statuses.len(), 1);
    let status = &statuses[0];
    assert_eq!((status.requested, status.available_milli), (1, 0));
    assert!(!status.exceeded);
    assert_eq!(status.retry_after_ms, Some(100));
}

#[tokio::test(start_paused = true)]
async fn a_rejected_debit_can_only_remove_the_exact_expired_bypass_it_read() {
    let mut row = empty_bucket();
    row["bypass"] = json!({"N":(NOW-1).to_string()});
    let writes = Arc::new(AtomicUsize::new(0));
    let counter = writes.clone();
    let limiter = limiter(client(move |op, req| {
        if op == "BatchGetItem" {
            return batch(&req, std::slice::from_ref(&row));
        }
        assert_eq!(op, "UpdateItem");
        let name = req["UpdateExpression"]
            .as_str()
            .unwrap()
            .strip_prefix("REMOVE ")
            .unwrap();
        assert_eq!(req["ExpressionAttributeNames"][name], "bypass");
        let cond = req["ConditionExpression"].as_str().unwrap();
        let token = cond
            .split_once(&format!("{name} = "))
            .unwrap()
            .1
            .split_whitespace()
            .next()
            .unwrap();
        assert_eq!(req["ExpressionAttributeValues"][token], row["bypass"]);
        match counter.fetch_add(1, SeqCst) {
            0 => (400, json!({"__type":"ConditionalCheckFailedException"})),
            1 => (400, json!({"__type":"TransactionConflictException"})),
            2 => (200, json!({"Attributes":empty_bucket()})),
            _ => panic!("replayed a successful cleanup"),
        }
    }));
    let Err(Error::Exceeded(statuses)) = limiter.acquire("child", request()).await else {
        panic!("expected rejection")
    };
    assert!(statuses[0].exceeded);
    assert_eq!(writes.load(SeqCst), 3);
}

#[test]
fn cache_rejects_bad_deadlines_and_reinterpreted_balances() {
    let limiter = limiter(read_only(vec![]));
    let mut target = Target::resolve("ns", "child", &request(), &Records::new()).unwrap();
    target.item.insert("b_wcu_tk".into(), n(0));
    assert!(limiter.hot(&target).unwrap());
    assert!(!Frozen.wcu_hot("child", "api", 0, 0).unwrap());
    target.item.insert("vu".into(), s("invalid"));
    limiter.remember(Image {
        shards: vec![target],
        cached_at: Instant::now(),
        valid_until: i64::MAX,
    });
    assert!(limiter.cached("child", &request(), NOW).is_none());

    let old = Item::from([
        ("ttl".into(), n(42)),
        ("sgen".into(), n(1)),
        ("b_tokens_fi".into(), n(10)),
    ]);
    let mut predicted = old.clone();
    predicted.insert("ttl".into(), n(43));
    let mut actual = predicted.clone();
    actual.insert("b_tokens_fi".into(), n(20));
    assert!(reusable_image(&old, &actual, &predicted));
    for (field, value) in [("ttl", 44), ("sgen", 2)] {
        let mut changed = actual.clone();
        changed.insert(field.into(), n(value));
        assert!(!reusable_image(&old, &changed, &predicted));
    }
}

#[tokio::test(start_paused = true)]
async fn multi_resource_admission_retries_only_known_conflicts_as_one_transaction() {
    for ambiguous in [false, true] {
        let mut api = empty_bucket();
        api["b_tokens_fi"] = json!({"N":(NOW*10_000).to_string()});
        let mut other = api.clone();
        other["PK"] = json!({"S":"ns/BUCKET#child#budget#0"});
        let rows = [api, other];
        let calls = Arc::new(Mutex::new(Vec::new()));
        let seen = calls.clone();
        let limiter = limiter(client(move |op, req| {
            if op == "BatchGetItem" {
                return batch(&req, &rows);
            }
            assert_eq!(op, "TransactWriteItems");
            let actions = req["TransactItems"].as_array().unwrap();
            assert_eq!(actions.len(), 2);
            for (update, row) in actions.iter().zip(&rows) {
                assert_eq!(update["Update"]["Key"]["PK"], row["PK"]);
            }
            seen.lock().unwrap().push(req);
            if ambiguous {
                (500, json!({"__type":"InternalServerError"}))
            } else {
                (
                    400,
                    json!({"__type":"TransactionCanceledException",
                    "CancellationReasons":[{"Code":"None"},{"Code":"TransactionConflict"}]}),
                )
            }
        }));
        let mut second = request();
        second.resource = "budget".into();
        let result = limiter.acquire_many("child", vec![request(), second]).await;
        let calls = calls.lock().unwrap();
        if ambiguous {
            // Only the SDK can retry, using the same idempotency token and body.
            assert!(matches!(result, Err(Error::Backend(_))));
            assert_eq!(calls.len(), 2);
            assert!(calls[0]["ClientRequestToken"].is_string());
            assert_eq!(calls[0], calls[1]);
        } else {
            let Err(Error::AdmissionContended(statuses)) = result else {
                panic!("lost attempted charges")
            };
            assert_eq!(calls.len(), 24);
            assert_eq!(statuses.len(), 2);
            assert!(
                statuses
                    .iter()
                    .all(|s| !s.exceeded && s.requested == 1 && s.retry_after_ms == Some(100))
            );
            assert_eq!(statuses[0].resource, "api");
            assert_eq!(statuses[1].resource, "budget");
        }
    }
}

#[tokio::test]
async fn a_root_created_between_lookup_and_discovery_supplies_the_new_width_and_generation() {
    let mut root = empty_bucket();
    root["shard_count"] = json!({"N":"2"});
    root["sgen"] = json!({"N":"7"});
    let mut sibling = root.clone();
    sibling["PK"] = json!({"S":"ns/BUCKET#child#api#1"});
    sibling["b_tokens_fi"] = json!({"N":(NOW*10_000).to_string()});
    let published = std::sync::atomic::AtomicBool::new(false);
    let limiter = limiter(client(move |op, req| match op {
        "BatchGetItem" if !published.load(SeqCst) => batch(&req, &[]),
        "Query" => {
            assert_eq!(req["IndexName"], "GSI3");
            assert!(!published.swap(true, SeqCst));
            // Only the new root has propagated to the index. Its strongly
            // read width must still lead to a read of the other live slot.
            (200, json!({"Items":[{"PK":root["PK"],"SK":root["SK"]}]}))
        }
        "BatchGetItem" => batch(&req, &[root.clone(), sibling.clone()]),
        _ => panic!("unexpected {op} while checking a newly published family"),
    }));
    let statuses = limiter.check("child", request()).await.unwrap();
    assert_eq!(statuses.len(), 1);
    assert_eq!(statuses[0].available_milli, 5000);
    assert!(!statuses[0].exceeded);
}

struct ChooseSibling;
impl ClientContext for ChooseSibling {
    fn now_ms(&self) -> Result<i64> {
        Ok(NOW)
    }
    fn select_shard(
        &self,
        _: &str,
        _: &str,
        count: usize,
        _: i64,
        _: (bool, Option<&str>),
    ) -> Result<usize> {
        Ok(usize::from(count > 1))
    }
}

fn family(width: usize) -> [Value; 2] {
    let mut root = empty_bucket();
    root["shard_count"] = json!({"N":width.to_string()});
    root["sgen"] = json!({"N":"7"});
    let mut sibling = root.clone();
    sibling["PK"] = json!({"S":"ns/BUCKET#child#api#1"});
    sibling["b_tokens_fi"] = json!({"N":(NOW*10_000).to_string()});
    [root, sibling]
}

#[tokio::test(start_paused = true)]
async fn a_warm_generation_mismatch_gets_one_strong_refresh_and_no_second_write() {
    let reads = Arc::new(AtomicUsize::new(0));
    let writes = Arc::new(AtomicUsize::new(0));
    let (get, put) = (reads.clone(), writes.clone());
    let rows = family(2);
    let mut replaced = rows.clone();
    replaced[1]["sgen"] = json!({"N":"8"});
    let sdk = client(move |op, req| match op {
        "BatchGetItem" => {
            get.fetch_add(1, SeqCst);
            batch(
                &req,
                if put.load(SeqCst) >= 3 {
                    &replaced
                } else {
                    &rows
                },
            )
        }
        "UpdateItem" => {
            assert_eq!(req["Key"]["PK"], rows[1]["PK"]);
            match put.fetch_add(1, SeqCst) {
                i @ 0..=1 => {
                    let mut image = rows[1].clone();
                    image["b_tokens_fi"] =
                        json!({"N":(NOW*10_000 + 120_000_000*(i as i64+1)).to_string()});
                    (200, json!({"Attributes":image}))
                }
                2 => (
                    400,
                    json!({"__type":"ConditionalCheckFailedException","Item":replaced[1]}),
                ),
                _ => panic!("wrote to a shard inconsistent with its root"),
            }
        }
        _ => panic!("unexpected {op}"),
    });
    let limiter = limiter(sdk).with_context(ChooseSibling);
    limiter
        .acquire("child", request())
        .await
        .unwrap()
        .commit()
        .await
        .unwrap();
    reads.store(0, SeqCst);
    limiter
        .acquire("child", request())
        .await
        .unwrap()
        .commit()
        .await
        .unwrap();
    assert_eq!(reads.load(SeqCst), 0);
    assert_eq!(writes.load(SeqCst), 2);
    let Err(Error::AdmissionContended(statuses)) = limiter.acquire("child", request()).await else {
        panic!("a stale sibling must reject admission")
    };
    assert_eq!(reads.load(SeqCst), 3); // shared version, tenant policy, then family
    assert_eq!(writes.load(SeqCst), 3);
    assert_eq!(statuses.len(), 1);
    assert_eq!((statuses[0].shard_id, statuses[0].requested), (1, 1));
    assert_eq!(statuses[0].retry_after_ms, Some(100));
    assert!(!statuses[0].exceeded);
    assert!(limiter.cached("child", &request(), NOW).is_none());
}

#[tokio::test(start_paused = true)]
async fn cold_mismatches_and_permanent_collapse_markers_have_bounded_reads() {
    for (width, slot, attr, value) in [
        (2, 1, "sgen", Some(8)),
        (2, 1, "sgen", None),
        (2, 1, "shard_count", Some(4)),
        (64, 1, "shard_count", Some(32)),
        (64, 1, "rx", Some(COLLAPSE_FENCE)),
        (64, 0, "rx", Some(COLLAPSE_FENCE)),
    ] {
        let mut rows = family(width);
        if let Some(value) = value {
            rows[slot][attr] = json!({"N":value.to_string()});
        } else {
            rows[slot].as_object_mut().unwrap().remove(attr);
        }
        let reads = Arc::new(AtomicUsize::new(0));
        let get = reads.clone();
        let sdk = client(move |op, req| {
            assert_eq!(op, "BatchGetItem");
            get.fetch_add(1, SeqCst);
            batch(&req, &rows)
        });
        let limiter = limiter(sdk).with_context(ChooseSibling);
        let Err(Error::AdmissionContended(statuses)) = limiter.acquire("child", request()).await
        else {
            panic!("unexpected outcome for {width}/{slot} {attr}={value:?}")
        };
        assert_eq!(reads.load(SeqCst), if slot == 0 { 4 } else { 6 });
        assert_eq!(statuses.len(), 1);
        assert_eq!(statuses[0].requested, 1);
        assert_eq!(statuses[0].retry_after_ms, Some(100));
        assert!(!statuses[0].exceeded);
    }
}

#[tokio::test(start_paused = true)]
async fn a_cold_mismatch_cleared_on_the_next_read_can_still_admit() {
    let reads = Arc::new(AtomicUsize::new(0));
    let get = reads.clone();
    let rows = family(2);
    let mut stale = rows.clone();
    stale[1]["sgen"] = json!({"N":"6"});
    let sdk = client(move |op, req| match op {
        "BatchGetItem" => batch(
            &req,
            if get.fetch_add(1, SeqCst) < 3 {
                &stale
            } else {
                &rows
            },
        ),
        "UpdateItem" => {
            assert_eq!(get.load(SeqCst), 6);
            assert_eq!(req["Key"]["PK"], rows[1]["PK"]);
            (200, json!({"Attributes":rows[1]}))
        }
        _ => panic!("unexpected {op}"),
    });
    let limiter = limiter(sdk).with_context(ChooseSibling);
    let lease = limiter.acquire("child", request()).await.unwrap();
    assert_eq!(lease.consumed("api")["tokens"], 1);
    lease.commit().await.unwrap();
    assert_eq!(reads.load(SeqCst), 6);
}
