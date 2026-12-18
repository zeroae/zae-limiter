//! The real SDK parses both successful and failed conditional images here.
//! No read can hide a dropped ALL_OLD image or supply missing policy fields.
use super::*;
use crate::{ClientContext, dynamo::faults::script};
use serde_json::{Value, json};

const NOW: i64 = 1_000_000;

struct Frozen;
impl ClientContext for Frozen {
    fn now_ms(&self) -> Result<i64> {
        Ok(NOW)
    }
}

fn limiter(
    replies: impl IntoIterator<Item = (u16, Value)>,
) -> (RateLimiter, std::sync::mpsc::Receiver<Value>) {
    let (transport, calls) = script("UpdateItem", replies);
    let limiter = RateLimiter::new(transport, "limits", "ns")
        .unwrap()
        .with_context(Frozen);
    (limiter, calls)
}

fn bucket() -> Value {
    // Both buckets hold two tokens, one token refills per second.
    json!({
        "PK":{"S":"ns/BUCKET#user#api#0"}, "SK":{"S":"#STATE"},
        "rf":{"N":"1000000"}, "xi":{"N":"1000000"},
        "b_rpm_cp":{"N":"2000"}, "b_rpm_ra":{"N":"1000"}, "b_rpm_rp":{"N":"1000"},
        "b_rpm_fi":{"N":"1000000000"}, "b_rpm_tc":{"N":"0"},
        "b_wcu_cp":{"N":"2000"}, "b_wcu_ra":{"N":"1000"}, "b_wcu_rp":{"N":"1000"},
        "b_wcu_fi":{"N":"1000000000"}, "b_wcu_tc":{"N":"0"}
    })
}

fn rejected(image: Value) -> (u16, Value) {
    (
        400,
        json!({"__type":"ConditionalCheckFailedException", "Item":image}),
    )
}

async fn consume(limiter: &RateLimiter) -> Result<SpeculativeResult> {
    limiter
        .speculative_consume("user", "api", [("rpm".into(), 1)].into())
        .await
}

#[tokio::test]
async fn no_dynamo_request_for_empty_consumption() {
    let (limiter, _calls) = limiter([]);
    assert!(matches!(
        limiter
            .speculative_consume("user", "api", Amounts::new())
            .await,
        Err(Error::Invalid(_))
    ));
}

#[tokio::test]
async fn single_legacy_update_moves_both_counters_and_returns_the_actual_new_image() {
    let (limiter, calls) = limiter([(
        200,
        json!({"Attributes":{
            "b_rpm_tk":{"N":"4500"}, "b_rpm_tc":{"N":"21000"},
            "b_wcu_tk":{"N":"9000"}, "b_wcu_tc":{"N":"7000"}
        }}),
    )]);
    let SpeculativeResult::Applied(new) = consume(&limiter).await.unwrap() else {
        panic!("legacy debit rejected");
    };
    assert_eq!(new["b_rpm_tk"], n(4500));
    assert_eq!(new["b_rpm_tc"], n(21000));

    let request = calls.try_recv().unwrap();
    assert_eq!(request["ReturnValues"], "ALL_NEW");
    assert_eq!(request["ReturnValuesOnConditionCheckFailure"], "ALL_OLD");
    let condition = request["ConditionExpression"].as_str().unwrap();
    let names = request["ExpressionAttributeNames"].as_object().unwrap();
    let alias = |field: &str| names.iter().find(|(_, v)| *v == field).unwrap().0;
    for absent in [
        "xi",
        "disabled",
        "bypass",
        "b_rpm_fi",
        "b_rpm_soft",
        "b_wcu_fi",
    ] {
        assert!(condition.contains(&format!("attribute_not_exists({})", alias(absent))));
    }
    for (field, op, bound) in [
        ("rx", "<=", NOW),
        ("vu", ">", NOW),
        ("ttl", ">", NOW / 1000),
        ("shard_count", "=", 1),
    ] {
        let name = alias(field);
        let guard = format!("(attribute_not_exists({name}) OR {name} {op} ");
        let value = condition
            .split_once(&guard)
            .unwrap()
            .1
            .split_once(')')
            .unwrap()
            .0;
        assert_eq!(
            request["ExpressionAttributeValues"][value]["N"],
            bound.to_string()
        );
    }
    let adds = request["UpdateExpression"]
        .as_str()
        .unwrap()
        .strip_prefix("ADD ")
        .unwrap();
    let mut debits = Amounts::new();
    for term in adds.split(", ") {
        let (alias, value) = term.split_once(' ').unwrap();
        let attr = request["ExpressionAttributeNames"][alias].as_str().unwrap();
        let delta = request["ExpressionAttributeValues"][value]["N"]
            .as_str()
            .unwrap()
            .parse()
            .unwrap();
        debits.insert(attr.to_owned(), delta);
        if attr.ends_with("_tk") {
            assert!(condition.contains(&format!("{alias} >=")));
        }
    }
    assert_eq!(
        debits,
        Amounts::from([
            ("b_rpm_tk".into(), -1000),
            ("b_rpm_tc".into(), 1000),
            ("b_wcu_tk".into(), -1000),
            ("b_wcu_tc".into(), 1000),
        ])
    );
}

#[tokio::test]
async fn conditional_images_classify_access_boundary_and_capacity_failures() {
    use SpeculativeFailure::*;
    let empty = json!({"N":"1002000000"});
    for (fields, reason) in [
        (json!({"disabled":{"BOOL":true}}), Disabled),
        (json!({"rx":{"N":"1000001"}}), Contention),
        (json!({"vu":{"N":"1000000"}}), RefreshRequired),
        (json!({"ttl":{"N":"1000"}}), RefreshRequired),
        (json!({"bypass":{"N":"999999"}}), RefreshRequired),
        (json!({"shard_count":{"N":"2"}}), RefreshRequired),
        (json!({"b_rpm_soft":{"N":"1000000"}}), RefreshRequired),
        (json!({"b_rpm_fi": empty}), LimitExhausted),
        (json!({"b_wcu_fi": empty}), WcuExhausted),
        (json!({"b_rpm_fi": empty,"b_wcu_fi": empty}), BothExhausted),
    ] {
        let mut image = bucket();
        image
            .as_object_mut()
            .unwrap()
            .extend(fields.as_object().unwrap().clone());
        let (limiter, calls) = limiter([rejected(image)]);
        let SpeculativeResult::Rejected {
            reason: actual,
            old: Some(old),
        } = consume(&limiter).await.unwrap()
        else {
            panic!("lost conditional image for {fields}");
        };
        assert_eq!(actual, reason, "{fields}");
        assert_eq!(old["b_rpm_tc"], n(0));
        assert_eq!(calls.try_iter().count(), 1);
    }

    let (limiter, _calls) = limiter([rejected(bucket())]);
    assert!(matches!(
        limiter
            .speculative_consume("user", "api", [("missing".into(), 1)].into())
            .await
            .unwrap(),
        SpeculativeResult::Rejected {
            reason: RefreshRequired,
            old: Some(_)
        }
    ));
}

#[tokio::test]
async fn active_soft_stamp_allows_debt_but_remains_pinned() {
    let mut image = bucket();
    image["b_rpm_soft"] = json!({"N":"1000001"});
    image["b_rpm_fi"] = json!({"N":"1002000000"});
    image["ttl"] = json!({"N":"1001"});
    image["parent_id"] = json!({"S":"parent"});
    image["pinc"] = json!({"S":"owner"});
    image["pgen"] = json!({"N":"9"});
    image["cascade"] = json!({"BOOL":true});
    let (limiter, calls) = limiter([
        rejected(image),
        (200, json!({"Attributes":{"b_rpm_fi":{"N":"1003000000"}}})),
    ]);
    let SpeculativeResult::Applied(item) = consume(&limiter).await.unwrap() else {
        panic!("soft overdraft rejected");
    };
    assert_eq!(item["b_rpm_fi"], n(1_003_000_000));
    let write = calls.try_iter().nth(1).unwrap();
    let condition = write["ConditionExpression"].as_str().unwrap();
    let names = write["ExpressionAttributeNames"].as_object().unwrap();
    let alias = |field: &str| names.iter().find(|(_, v)| *v == field).unwrap().0;
    let update = write["UpdateExpression"].as_str().unwrap();
    for field in ["b_rpm_soft", "ttl", "parent_id", "pinc", "pgen", "cascade"] {
        let name = alias(field);
        assert!(condition.contains(&format!("{name} = ")));
        assert!(
            !update.split([',', ' ']).any(|token| token == name),
            "re-stamped {field}"
        );
    }
    assert!(condition.contains(&format!("{} >= ", alias("b_rpm_fi"))));
    assert!(condition.contains(&format!("{} BETWEEN ", alias("b_wcu_fi"))));
}

#[tokio::test]
async fn repeated_collisions_stop_after_four_replans_and_return_the_last_image() {
    let replies = (0..=4).map(|i| {
        let mut image = bucket();
        image["b_rpm_tc"] = json!({"N":(i*1000).to_string()});
        rejected(image)
    });
    let (limiter, calls) = limiter(replies);
    let SpeculativeResult::Rejected {
        reason: SpeculativeFailure::Contention,
        old: Some(old),
    } = consume(&limiter).await.unwrap()
    else {
        panic!("unexpected retry result")
    };
    assert_eq!(old["b_rpm_tc"], n(4000));
    assert_eq!(calls.try_iter().count(), 5);
}

#[tokio::test]
async fn distinguish_contention_from_a_missing_key_even_without_an_image() {
    for (code, expected) in [
        (
            "TransactionConflictException",
            SpeculativeFailure::Contention,
        ),
        (
            "ConditionalCheckFailedException",
            SpeculativeFailure::BucketMissing,
        ),
    ] {
        let (limiter, _calls) = limiter([(400, json!({"__type":code}))]);
        assert!(matches!(consume(&limiter).await.unwrap(),
            SpeculativeResult::Rejected{reason, old:None} if reason==expected));
    }
}

#[tokio::test(start_paused = true)]
async fn never_replay_an_ambiguous_write_or_fabricate_its_image() {
    let (limiter1, calls) = limiter([(500, json!({"__type":"InternalServerError"}))]);
    assert!(matches!(consume(&limiter1).await, Err(Error::Backend(_))));
    assert_eq!(calls.try_iter().count(), 1);
    let (limiter2, calls) = limiter([(200, json!({}))]);
    assert!(matches!(consume(&limiter2).await, Err(Error::Corrupt(_))));
    assert_eq!(calls.try_iter().count(), 1);
}
