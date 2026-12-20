//! Faults enter after SDK request serialization. Production deserialization,
//! error classification, retry settings and condition builders stay in play.
use super::*;
use aws_sdk_dynamodb::config::{Credentials, Region, timeout::TimeoutConfig};
use aws_smithy_http_client::test_util::{NeverClient, infallible_client_fn};
use serde_json::{Value, json};
use std::sync::{Mutex, mpsc};

fn config() -> Builder {
    Builder::new()
        .behavior_version_latest()
        .region(Region::new("us-east-1"))
        .credentials_provider(Credentials::new("test", "test", None, None, "test"))
        // Exercise the per-operation override that prevents replaying UpdateItem.
        .retry_config(RetryConfig::standard().with_max_attempts(2))
}

pub(crate) fn client(
    handler: impl Fn(&str, Value) -> (u16, Value) + Send + Sync + 'static,
) -> Client {
    let transport = infallible_client_fn(move |req| {
        let target = req.headers()["x-amz-target"].to_str().unwrap();
        let op = target.strip_prefix("DynamoDB_20120810.").unwrap();
        let body = serde_json::from_slice(req.body().bytes().unwrap()).unwrap();
        let (status, reply) = handler(op, body);
        http::Response::builder()
            .status(status)
            .header("content-type", "application/x-amz-json-1.0")
            .body(reply.to_string())
            .unwrap()
    });
    Client::from_conf(config().http_client(transport).build())
}

/// One reply per attempt. Fail immediately on an unexpected call.
pub(crate) fn script(
    op: &'static str,
    replies: impl IntoIterator<Item = (u16, Value)>,
) -> (Client, mpsc::Receiver<Value>) {
    let replies = Mutex::new(
        replies
            .into_iter()
            .collect::<std::collections::VecDeque<_>>(),
    );
    let (sender, receiver) = mpsc::channel();
    let client = client(move |actual, request| {
        assert_eq!(actual, op);
        sender.send(request).unwrap();
        replies
            .lock()
            .unwrap()
            .pop_front()
            .expect("unexpected SDK retry")
    });
    (client, receiver)
}

fn store(client: Client) -> Store {
    Store {
        client,
        table: "limits".into(),
        ns: "ns".into(),
    }
}

fn target() -> Target {
    let request =
        crate::Request::new("api", [("rpm", 1)]).with_limits([crate::Limit::per_minute("rpm", 2)]);
    Target::resolve("ns", "user", &request, &Records::new()).unwrap()
}

#[tokio::test(start_paused = true)]
async fn batch_retry_keeps_the_processed_rows_and_strongly_reads_only_pending_keys() {
    let first = json!({"PK":{"S":"ns/one"},"SK":{"S":"#STATE"}});
    let second = json!({"PK":{"S":"ns/two"},"SK":{"S":"#STATE"}});
    let (client, calls) = script(
        "BatchGetItem",
        [
            (
                200,
                json!({
                    "Responses": {"limits": [first]},
                    "UnprocessedKeys": {"limits": {"Keys": [second]}}
                }),
            ),
            (
                200,
                json!({
                    "Responses": {"limits": [second]},
                    "UnprocessedKeys": {"limits": {"Keys": []}}
                }),
            ),
        ],
    );
    let a = ("ns/one".into(), "#STATE".into());
    let b = ("ns/two".into(), "#STATE".into());
    let rows = store(client)
        .read([a.clone(), b.clone(), b.clone()])
        .await
        .unwrap();
    assert_eq!(
        rows,
        Records::from([(a.clone(), key(&a)), (b.clone(), key(&b))])
    );
    let calls = calls.try_iter().collect::<Vec<_>>();
    assert_eq!(calls.len(), 2);
    let initial = &calls[0]["RequestItems"]["limits"];
    assert_eq!(initial["ConsistentRead"], true);
    let keys = initial["Keys"].as_array().unwrap();
    assert_eq!(keys.len(), 2);
    assert!(keys.contains(&first) && keys.contains(&second));
    assert_eq!(
        calls[1]["RequestItems"]["limits"],
        json!({"Keys":[second],"ConsistentRead":true})
    );
}

#[tokio::test(start_paused = true)]
async fn persistent_unprocessed_keys_never_look_like_a_missing_bucket() {
    let pending =
        json!({"UnprocessedKeys":{"limits":{"Keys":[{"PK":{"S":"ns/one"},"SK":{"S":"#STATE"}}]}}});
    let (client, calls) = script("BatchGetItem", vec![(200, pending); 5]);
    let error = store(client)
        .read([("ns/one".into(), "#STATE".into())])
        .await
        .unwrap_err();
    assert!(matches!(error, Error::Backend(message) if message.contains("unprocessed")));
    assert_eq!(calls.try_iter().count(), 5);
}

#[tokio::test]
async fn never_infer_the_width_from_a_partial_discovery_page() {
    let (client, calls) = script(
        "Query",
        [(
            200,
            json!({
                "Items":[{"PK":{"S":"ns/BUCKET#user#api#1"}}],
                "LastEvaluatedKey":{"PK":{"S":"ns/BUCKET#user#api#1"},"SK":{"S":"#STATE"}}
            }),
        )],
    );
    let error = store(client).discover(&target()).await.unwrap_err();
    assert!(matches!(error, Error::Unsupported(_)));
    assert_eq!(calls.try_recv().unwrap()["IndexName"], "GSI3");
}

fn put(id: &str) -> TransactWriteItem {
    TransactWriteItem::builder()
        .put(
            Put::builder()
                .table_name("limits")
                .item("PK", s(id))
                .item("SK", s("#STATE"))
                .build()
                .unwrap(),
        )
        .build()
}

#[tokio::test]
async fn only_a_known_cancellation_cause_permits_retry() {
    for (causes, retry) in [
        (
            json!([{"Code":"TransactionConflict"},{"Code":"None"}]),
            true,
        ),
        (json!([{},{"Code":"ConditionalCheckFailed"}]), true),
        (
            json!([{"Code":"ConditionalCheckFailed"},{"Code":"ValidationError"}]),
            false,
        ),
        (json!([{"Code":"UnknownCause"},{"Code":"None"}]), false),
        (json!([]), false),
        (json!([{},{"Code":"None"}]), false),
    ] {
        let (client, calls) = script(
            "TransactWriteItems",
            [(
                400,
                json!({
                    "__type":"TransactionCanceledException", "CancellationReasons": causes
                }),
            )],
        );
        let outcome = store(client)
            .transact(vec![put("ns/one"), put("ns/two")])
            .await;
        if retry {
            assert!(matches!(outcome, Ok(Outcome::Conflict(None))), "{causes}");
        } else {
            assert!(matches!(outcome, Err(Error::Backend(_))), "{causes}");
        }
        assert_eq!(calls.try_iter().count(), 1);
    }
}

#[tokio::test(start_paused = true)]
async fn update_timeout_does_not_retry_a_possibly_committed_debit() {
    let transport = NeverClient::new();
    let timeout = TimeoutConfig::builder()
        .operation_attempt_timeout(std::time::Duration::from_secs(1))
        .build();
    let db = store(Client::from_conf(
        config()
            .http_client(transport.clone())
            .timeout_config(timeout)
            .build(),
    ));
    let amounts = crate::Amounts::from([("rpm".into(), 1)]);
    let key = bucket_key("ns", "user", "api");
    assert!(matches!(
        db.try_tokens(&key, &amounts, 1000).await,
        Err(Error::Backend(_))
    ));
    assert_eq!(transport.num_calls(), 1);
}

#[tokio::test(start_paused = true)]
async fn transaction_retry_reuses_its_idempotency_token() {
    let (client, calls) = script(
        "TransactWriteItems",
        [
            (500, json!({"__type":"InternalServerError"})),
            (200, json!({})),
        ],
    );
    let plan = Plan::build("ns", target(), &crate::Amounts::new(), 1000, false).unwrap();
    assert!(matches!(
        store(client).write(&[plan]).await,
        Ok(Outcome::Applied(None))
    ));
    let calls = calls.try_iter().collect::<Vec<_>>();
    assert_eq!(calls.len(), 2);
    assert!(calls[0]["ClientRequestToken"].is_string());
    assert_eq!(calls[0], calls[1]);
}

#[tokio::test]
async fn collapse_checks_the_owner_and_pins_absent_slots_in_the_same_transaction() {
    let (client, calls) = script("TransactWriteItems", [(200, json!({}))]);
    let mut root = target();
    root.meta.insert("pgen".into(), n(7));
    let plan = Plan::build("ns", root, &crate::Amounts::new(), 1000, false).unwrap();
    let mut missing = target();
    missing.shard = ShardCount::new(2).unwrap().slot(1).unwrap();
    assert!(matches!(
        store(client).collapse(&plan, &[missing]).await,
        Ok(Outcome::Applied(None))
    ));
    let request = calls.try_recv().unwrap();
    let actions = request["TransactItems"].as_array().unwrap();
    assert_eq!(actions.len(), 3);
    let owner = &actions[0]["ConditionCheck"];
    assert_eq!(owner["Key"]["SK"]["S"], "#META");
    assert!(
        owner["ExpressionAttributeValues"]
            .as_object()
            .unwrap()
            .values()
            .any(|v| v == &json!({"N":"7"}))
    );
    assert_eq!(actions[1]["Put"]["Item"]["PK"]["S"], "ns/BUCKET#user#api#0");
    assert_eq!(
        actions[1]["Put"]["ConditionExpression"],
        "attribute_not_exists(PK)"
    );
    assert_eq!(
        actions[2]["Delete"]["Key"]["PK"]["S"],
        "ns/BUCKET#user#api#1"
    );
    assert_eq!(
        actions[2]["Delete"]["ConditionExpression"],
        "attribute_not_exists(PK)"
    );
    assert!(
        actions[2]["Delete"]
            .get("ExpressionAttributeNames")
            .is_none()
    );
}

#[tokio::test]
async fn transactions_accept_exactly_one_hundred_actions_but_never_send_more() {
    let (client, calls) = script("TransactWriteItems", [(200, json!({}))]);
    let db = store(client);
    let actions = |n| (0..n).map(|i| put(&format!("ns/item{i}"))).collect();
    assert!(matches!(
        db.transact(actions(100)).await,
        Ok(Outcome::Applied(None))
    ));
    assert_eq!(
        calls.try_recv().unwrap()["TransactItems"]
            .as_array()
            .unwrap()
            .len(),
        100
    );
    assert!(matches!(
        db.transact(actions(101)).await,
        Err(Error::Invalid(_))
    ));
}

#[tokio::test]
async fn reject_oversize_expressions_before_dispatch() {
    assert!(checked_expression("x".repeat(4096)).is_ok());
    assert!(matches!(
        checked_expression("x".repeat(4097)),
        Err(Error::Unsupported(_))
    ));
    let db = store(client(|op, _| panic!("oversized {op} reached the wire")));
    let mut t = target();
    t.item = t.create("ns", 1000);
    let mut plan = Plan::build("ns", t, &crate::Amounts::new(), 1000, false).unwrap();
    plan.names = (0..100).map(|i| format!("limit{i}")).collect();
    assert!(matches!(
        db.write(&[plan]).await,
        Err(Error::Unsupported(_))
    ));
    let amounts: crate::Amounts = (0..100).map(|i| (format!("limit{i}"), 1)).collect();
    let key = bucket_key("ns", "user", "api");
    assert!(matches!(
        db.try_tokens(&key, &amounts, 1000).await,
        Err(Error::Unsupported(_))
    ));
    let credits = amounts.into_keys().map(|name| (name, 1)).collect();
    assert!(matches!(
        db.drain(&target(), &[], credits, true).await,
        Err(Error::Unsupported(_))
    ));
    let mut existing = target();
    existing
        .item
        .extend((0..400).map(|i| (format!("b_limit{i}_tk"), n(1))));
    assert!(matches!(
        db.delete_and_fold(vec![], &[existing]).await,
        Err(Error::Unsupported(_))
    ));
}
