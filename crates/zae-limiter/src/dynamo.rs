//! DynamoDB is the concurrency boundary. Only retry a write known not to have landed.
use std::collections::{HashMap, HashSet};

use aws_sdk_dynamodb::{
    Client,
    config::{Builder, retry::RetryConfig},
    operation::{transact_write_items::TransactWriteItemsError, update_item::UpdateItemError},
    types::{
        ConditionCheck, Delete, KeysAndAttributes, Put, ReturnValue,
        ReturnValuesOnConditionCheckFailure, TransactWriteItem, Update,
    },
};
use uuid::Uuid;

use crate::{
    Error, Result,
    plan::{Move, Plan},
    schema::*,
};

#[derive(Default)]
struct Expression {
    names: HashMap<String, String>,
    values: Item,
    conditions: Vec<String>,
    sets: Vec<String>,
    adds: Vec<String>,
    removes: Vec<String>,
}

fn checked_expression(text: String) -> Result<String> {
    if text.len() > 4096 {
        return Err(Error::Unsupported(
            "too many attributes for a DynamoDB expression".into(),
        ));
    }
    Ok(text)
}

impl Expression {
    fn name(&mut self, attr: &str) -> String {
        let name = format!("#x{}", self.names.len());
        self.names.insert(name.clone(), attr.into());
        name
    }
    fn value(&mut self, value: Attr) -> String {
        let token = format!(":v{}", self.values.len());
        self.values.insert(token.clone(), value);
        token
    }
    fn pin(&mut self, attr: &str, old: &Item) -> String {
        let name = self.name(attr);
        let test = if let Some(v) = old.get(attr) {
            format!("{name} = {}", self.value(v.clone()))
        } else {
            format!("attribute_not_exists({name})")
        };
        self.conditions.push(test);
        name
    }
    fn movement(&mut self, attr: &str, op: &Move) {
        let name = self.name(attr);
        match *op {
            Move::Full { stamp, next } => {
                let stamp = self.value(n(stamp));
                let next = self.value(n(next));
                self.conditions.push(format!("{name} < {stamp}"));
                self.sets.push(format!("{name} = {next}"));
            }
            Move::Add { delta, min, max } => {
                if let Some(min) = min {
                    let min = self.value(n(min));
                    let test = if let Some(max) = max {
                        format!("{name} BETWEEN {min} AND {}", self.value(n(max)))
                    } else {
                        format!("{name} >= {min}")
                    };
                    self.conditions.push(test);
                }
                let amount = self.value(n(delta));
                self.adds.push(format!("{name} {amount}"));
            }
        }
    }
    fn update(mut self, table: &str, plan: &Plan) -> Result<Update> {
        let old = &plan.target.item;
        self.conditions.push("attribute_exists(PK)".into());
        // Pin the interpretation of every balance, including *absent* policy
        // attributes that a Python configuration fan-out might write in flight.
        let mut attrs: HashSet<&str> = [
            "shard_count",
            "sgen",
            "rx",
            "xi",
            "rf",
            "vu",
            "ttl",
            "sched",
            "rsched",
            "sched_tz",
            "pinc",
            "pgen",
            "parent_id",
            "cascade",
            "disabled",
            "bypass",
        ]
        .into_iter()
        .collect();
        for attr in old.keys().chain(plan.next.keys()) {
            if attr.starts_with("b_") || old.get(attr) != plan.next.get(attr) {
                attrs.insert(attr);
            }
        }
        let mut optional = Vec::new();
        for name in plan.names.iter() {
            for field in [
                "soft", "sched", "rsched", "rsa", "ws", "wa", "tu", "rn", "gc",
            ] {
                optional.push(format!("b_{name}_{field}"));
            }
        }
        attrs.extend(optional.iter().map(String::as_str));
        for attr in attrs {
            if let Some(op) = plan.moves.get(attr) {
                self.movement(attr, op);
                continue;
            }
            if !plan.moves.is_empty()
                && attr.ends_with("_tc")
                && old.get(attr) == plan.next.get(attr)
            {
                continue;
            }
            let name = self.pin(attr, old);
            if old.get(attr) == plan.next.get(attr) {
                continue;
            }
            if let Some(value) = plan.next.get(attr) {
                let v = self.value(value.clone());
                self.sets.push(format!("{name} = {v}"));
            } else {
                self.removes.push(name);
            }
        }
        let mut clauses = Vec::new();
        for (verb, terms) in [
            ("SET", &self.sets),
            ("ADD", &self.adds),
            ("REMOVE", &self.removes),
        ] {
            if !terms.is_empty() {
                clauses.push(format!("{verb} {}", terms.join(", ")));
            }
        }
        // An unchanged donor or shard zero still needs its pins in a repair.
        if clauses.is_empty() {
            let count = self.name("shard_count");
            let val = self.value(n(plan.target.shard.count().divisor()));
            clauses.push(format!("SET {count} = {val}"));
        }
        Update::builder()
            .table_name(table)
            .key("PK", old["PK"].clone())
            .key("SK", old["SK"].clone())
            .condition_expression(checked_expression(self.conditions.join(" AND "))?)
            .update_expression(checked_expression(clauses.join(" "))?)
            .set_expression_attribute_names(Some(self.names))
            .set_expression_attribute_values(Some(self.values))
            .build()
            .map_err(backend)
    }
}

pub struct Store {
    pub client: Client,
    pub table: String,
    pub ns: String,
}

// UpdateItem always requests ALL_NEW. A transaction conflict carries no
// image and must never be mistaken for a conditional miss on a missing key.
pub enum SingleWrite {
    Applied(Item),
    Rejected(Option<Item>),
    Contended,
}

pub enum Outcome {
    Applied(Option<Item>),
    Conflict(Option<Item>),
}

pub fn backend(e: impl std::fmt::Display) -> Error {
    Error::Backend(e.to_string())
}

impl Store {
    pub async fn discover(&self, target: &Target) -> Result<Vec<Key>> {
        let prefix = format!("BUCKET#{}#", target.resource);
        let reply = self
            .client
            .query()
            .table_name(&self.table)
            .index_name("GSI3")
            .key_condition_expression("GSI3PK = :pk AND begins_with(GSI3SK, :sk)")
            .expression_attribute_values(":pk", s(format!("{}/ENTITY#{}", self.ns, target.entity)))
            .expression_attribute_values(":sk", s(&prefix))
            .send()
            .await
            .map_err(|e| backend(e.into_service_error()))?;
        if reply.last_evaluated_key().is_some() {
            return Err(Error::Unsupported(
                "too many shards for one discovery page".into(),
            ));
        }
        reply
            .items()
            .iter()
            .map(|i| {
                Ok((
                    string(i, "PK")
                        .ok_or_else(|| Error::Corrupt("PK".into()))?
                        .into(),
                    "#STATE".into(),
                ))
            })
            .collect()
    }

    pub async fn read(&self, keys: impl IntoIterator<Item = Key>) -> Result<Records> {
        let unique: HashSet<_> = keys.into_iter().collect();
        // The namespace policy grants shared and tenant reads in separate
        // ForAllValues:LeadingKeys statements. Each batch needs one scope.
        let (shared, tenant): (Vec<_>, Vec<_>) =
            unique.into_iter().partition(|(pk, _)| pk.starts_with("_/"));
        let (shared, mut rows) =
            tokio::try_join!(self.read_scope(&shared), self.read_scope(&tenant))?;
        rows.extend(shared);
        Ok(rows)
    }

    async fn read_scope(&self, keys: &[Key]) -> Result<Records> {
        let mut rows = Records::new();
        for chunk in keys.chunks(100) {
            self.read_chunk(chunk, &mut rows).await?;
        }
        Ok(rows)
    }

    async fn read_chunk(&self, keys: &[Key], rows: &mut Records) -> Result<()> {
        let mut pending = KeysAndAttributes::builder()
            .consistent_read(true)
            .set_keys(Some(keys.iter().map(key).collect()))
            .build()
            .map_err(backend)?;
        for attempt in 0..5 {
            let reply = self
                .client
                .batch_get_item()
                .request_items(&self.table, pending)
                .send()
                .await
                .map_err(|e| backend(e.into_service_error()))?;
            for row in reply
                .responses
                .unwrap_or_default()
                .remove(&self.table)
                .unwrap_or_default()
            {
                let pk = string(&row, "PK").ok_or_else(|| Error::Corrupt("PK".into()))?;
                let sk = string(&row, "SK").ok_or_else(|| Error::Corrupt("SK".into()))?;
                rows.insert((pk.into(), sk.into()), row);
            }
            let Some(left) = reply
                .unprocessed_keys
                .unwrap_or_default()
                .remove(&self.table)
            else {
                return Ok(());
            };
            if left.keys().is_empty() {
                return Ok(());
            }
            // A retry must stay strongly consistent even if DynamoDB
            // returns only keys without the original read options.
            pending = left;
            pending.consistent_read = Some(true);
            backoff(attempt).await;
        }
        Err(Error::Backend("unprocessed keys after five reads".into()))
    }

    fn owner_check(&self, target: &Target) -> Result<TransactWriteItem> {
        let mut expr = Expression::default();
        if target.meta.is_empty() {
            expr.conditions.push("attribute_not_exists(PK)".into());
        } else {
            expr.conditions.push("attribute_exists(PK)".into());
            for field in ["pgen", "pinc", "created_at", "parent_id", "cascade"] {
                expr.pin(field, &target.meta);
            }
        }
        let check = ConditionCheck::builder()
            .table_name(&self.table)
            .key("PK", s(format!("{}/ENTITY#{}", self.ns, target.entity)))
            .key("SK", s("#META"))
            .condition_expression(expr.conditions.join(" AND "))
            .set_expression_attribute_names((!expr.names.is_empty()).then_some(expr.names))
            .set_expression_attribute_values((!expr.values.is_empty()).then_some(expr.values))
            .build()
            .map_err(backend)?;
        Ok(TransactWriteItem::builder().condition_check(check).build())
    }

    pub async fn write(&self, plans: &[Plan]) -> Result<Outcome> {
        if plans.is_empty() {
            return Ok(Outcome::Applied(None));
        }
        if plans.len() == 1 && !plans[0].check_owner && !plans[0].target.item.is_empty() {
            return Ok(match self.write_image(&plans[0]).await? {
                SingleWrite::Applied(item) => Outcome::Applied(Some(item)),
                SingleWrite::Rejected(old) => Outcome::Conflict(old),
                SingleWrite::Contended => Outcome::Conflict(None),
            });
        }
        let mut actions = Vec::new();
        let mut owners = HashSet::new();
        for plan in plans {
            if plan.check_owner && owners.insert(&plan.target.entity) {
                actions.push(self.owner_check(&plan.target)?);
            }
            let builder = TransactWriteItem::builder();
            actions.push(if plan.target.item.is_empty() {
                builder
                    .put(
                        Put::builder()
                            .table_name(&self.table)
                            .set_item(Some(plan.next.clone()))
                            .condition_expression("attribute_not_exists(PK)")
                            .build()
                            .map_err(backend)?,
                    )
                    .build()
            } else {
                builder
                    .update(Expression::default().update(&self.table, plan)?)
                    .build()
            });
        }
        self.transact(actions).await
    }

    // Reserve the entire old generation in one short-lived write. Do not
    // compare balances here: concurrent admissions must not starve the raise.
    pub async fn mark(&self, shards: &[Target], now: i64, deadline: i64) -> Result<Outcome> {
        let mut actions = Vec::new();
        for t in shards.iter().filter(|t| !t.item.is_empty()) {
            let mut e = Expression::default();
            e.pin("shard_count", &t.item);
            e.pin("sgen", &t.item);
            let update = Update::builder()
                .table_name(&self.table)
                .key("PK", t.item["PK"].clone())
                .key("SK", s("#STATE"))
                .update_expression("SET #rx = :end")
                .condition_expression(format!(
                    "attribute_exists(PK) AND (attribute_not_exists(#rx) OR #rx <= :now) AND {}",
                    e.conditions.join(" AND ")
                ))
                .set_expression_attribute_names(Some(e.names))
                .expression_attribute_names("#rx", "rx")
                .set_expression_attribute_values(Some(e.values))
                .expression_attribute_values(":now", n(now))
                .expression_attribute_values(":end", n(deadline))
                .build()
                .map_err(backend)?;
            actions.push(TransactWriteItem::builder().update(update).build());
        }
        self.transact(actions).await
    }

    // A completed resize already removed rx. A new owner may have acquired
    // a later deadline. Both cases must leave the current rows untouched.
    pub async fn unmark(&self, shards: &[Target], deadline: i64) -> Result<Outcome> {
        let mut actions = Vec::new();
        for t in shards.iter().filter(|t| !t.item.is_empty()) {
            let update = Update::builder()
                .table_name(&self.table)
                .set_key(Some(key(&t.key(&self.ns))))
                .update_expression("REMOVE #rx")
                .condition_expression("#rx = :held")
                .expression_attribute_names("#rx", "rx")
                .expression_attribute_values(":held", n(deadline))
                .build()
                .map_err(backend)?;
            actions.push(TransactWriteItem::builder().update(update).build());
        }
        self.transact(actions).await
    }

    pub async fn collapse(&self, root: &Plan, others: &[Target]) -> Result<Outcome> {
        let mut actions = Vec::new();
        if root.check_owner {
            actions.push(self.owner_check(&root.target)?);
        }
        if root.target.item.is_empty() {
            let put = Put::builder()
                .table_name(&self.table)
                .set_item(Some(root.next.clone()))
                .condition_expression("attribute_not_exists(PK)")
                .build()
                .map_err(backend)?;
            actions.push(TransactWriteItem::builder().put(put).build());
        } else {
            let update = Expression::default().update(&self.table, root)?;
            actions.push(TransactWriteItem::builder().update(update).build());
        }
        self.delete_and_fold(actions, others).await
    }

    /// A legacy family can be larger than a transaction. Close all its live
    /// slots before publishing the new generation. The first batch also closes
    /// shard zero, so a guarded create cannot fill a previously empty slot.
    /// Every batch checks the same root generation. Repeating a batch after
    /// interruption is safe, including when a previous reply was lost.
    pub async fn fence_and_flip(&self, plan: &mut Plan, now: i64) -> Result<()> {
        use crate::shards::COLLAPSE_FENCE;
        let width = plan.target.shard.count();
        let generation = plan.target.generation;
        const BATCH: usize = 64;
        if width.get() > BATCH + 1 {
            // Reject oversize expressions before committing a durable fence.
            Expression::default().update(&self.table, plan)?;
        }
        for start in (1..width.get()).step_by(BATCH) {
            let end = (start + BATCH).min(width.get());
            let keys: Vec<_> = (start..end)
                .map(|id| shard_key(&self.ns, &plan.target.entity, &plan.target.resource, id))
                .collect();
            // The first batch stops root admissions. Include its resulting
            // image in the next batch to keep any spend that won that race.
            let root = (start == BATCH + 1).then(|| plan.target.key(&self.ns));
            let mut rows = self.read(keys.iter().cloned().chain(root.clone())).await?;
            if let Some(key) = root {
                let row = rows.remove(&key).ok_or(Error::Contended)?;
                if optional(&row, "rx")? != Some(COLLAPSE_FENCE)
                    || optional(&row, "sgen")?.unwrap_or(0) != generation
                    || count(&row)? != width
                    || row.get("pinc") != plan.target.item.get("pinc")
                {
                    return Err(Error::Contended);
                }
                if row != plan.target.item {
                    plan.target.item = row;
                    *plan = crate::shards::legacy_flip(&self.ns, &plan.target, now)?;
                }
            }
            let mut actions = Vec::with_capacity(keys.len() + 2);
            let old = &plan.target.item;
            let update = if end == width.get() {
                if plan.check_owner {
                    actions.push(self.owner_check(&plan.target)?);
                }
                Expression::default().update(&self.table, plan)?
            } else {
                // The final update alone changes the width and removes rx.
                let mut e = Expression::default();
                for field in ["sgen", "shard_count", "pinc"] {
                    e.pin(field, old);
                }
                let rx = e.pin("rx", old);
                let fence = e.value(n(COLLAPSE_FENCE));
                Update::builder()
                    .table_name(&self.table)
                    .set_key(Some(key(&plan.target.key(&self.ns))))
                    .update_expression(format!("SET {rx} = {fence}"))
                    .condition_expression(e.conditions.join(" AND "))
                    .set_expression_attribute_names(Some(e.names))
                    .set_expression_attribute_values(Some(e.values))
                    .build()
                    .map_err(backend)?
            };
            actions.push(TransactWriteItem::builder().update(update).build());
            for k in keys {
                let action = TransactWriteItem::builder();
                let Some(row) = rows.get(&k) else {
                    // The first batch's read predates the root guard.
                    if start == 1 {
                        let absent = ConditionCheck::builder()
                            .table_name(&self.table)
                            .set_key(Some(key(&k)))
                            .condition_expression("attribute_not_exists(PK)")
                            .build()
                            .map_err(backend)?;
                        actions.push(action.condition_check(absent).build());
                    }
                    continue;
                };
                if optional(row, "sgen")?.unwrap_or(0) > generation
                    || optional(row, "rx")?.is_some_and(|t| t != COLLAPSE_FENCE && t > now)
                {
                    return Err(Error::Contended);
                }
                // Leave live balances free to change up to this very write.
                let update = Update::builder()
                    .table_name(&self.table)
                    .set_key(Some(key(&k)))
                    .update_expression("SET #rx = :hold")
                    .condition_expression("attribute_exists(PK) AND (attribute_not_exists(#g) OR #g <= :old) AND (attribute_not_exists(#rx) OR #rx <= :now OR #rx = :hold)")
                    .expression_attribute_names("#rx", "rx")
                    .expression_attribute_names("#g", "sgen")
                    .expression_attribute_values(":old", n(generation))
                    .expression_attribute_values(":now", n(now))
                    .expression_attribute_values(":hold", n(COLLAPSE_FENCE))
                    .build()
                    .map_err(backend)?;
                actions.push(action.update(update).build());
            }
            if matches!(self.transact(actions).await?, Outcome::Conflict(_)) {
                return Err(Error::Contended);
            }
            if end != width.get() {
                plan.target.item.insert("rx".into(), n(COLLAPSE_FENCE));
            }
        }
        Ok(())
    }

    /// Credits are relative to the live root. Pin their units and the
    /// generation, leaving concurrent admissions free to change fi and tc.
    pub async fn drain(
        &self,
        root: &Target,
        others: &[Target],
        totals: HashMap<String, i128>,
        last: bool,
    ) -> Result<Outcome> {
        let mut e = Expression::default();
        for field in [
            "shard_count",
            "sgen",
            "xi",
            "rx",
            "sched",
            "sched_tz",
            "drain_count",
            "drain_at",
        ] {
            e.pin(field, &root.item);
        }
        for (name, credit) in totals {
            for field in ["cp", "ra", "rp", "sched"] {
                e.pin(&format!("b_{name}_{field}"), &root.item);
            }
            let fi = e.name(&format!("b_{name}_fi"));
            e.conditions.push(format!("attribute_exists({fi})"));
            let delta = e.value(n(credit.checked_neg().ok_or(Error::Overflow)?));
            e.adds.push(format!("{fi} {delta}"));
        }
        let mut update = if last {
            "REMOVE drain_count, drain_at".to_owned()
        } else {
            let generation = e.value(root.item["sgen"].clone());
            format!("SET sgen = {generation}")
        };
        if !e.adds.is_empty() {
            update.push_str(&format!(" ADD {}", e.adds.join(", ")));
        }
        let root_update = Update::builder()
            .table_name(&self.table)
            .set_key(Some(key(&root.key(&self.ns))))
            .update_expression(checked_expression(update)?)
            .condition_expression(checked_expression(e.conditions.join(" AND "))?)
            .set_expression_attribute_names(Some(e.names))
            .set_expression_attribute_values(Some(e.values))
            .build()
            .map_err(backend)?;
        self.delete_and_fold(
            vec![TransactWriteItem::builder().update(root_update).build()],
            others,
        )
        .await
    }

    async fn delete_and_fold(
        &self,
        mut actions: Vec<TransactWriteItem>,
        others: &[Target],
    ) -> Result<Outcome> {
        for t in others {
            let mut e = Expression::default();
            for field in t.item.keys().filter(|k| k.starts_with("b_")) {
                e.pin(field, &t.item);
            }
            for field in ["rx", "xi", "rf", "sched", "sched_tz", "shard_count", "sgen"] {
                e.pin(field, &t.item);
            }
            let delete = Delete::builder()
                .table_name(&self.table)
                .set_key(Some(key(&t.key(&self.ns))))
                .condition_expression(if t.item.is_empty() {
                    "attribute_not_exists(PK)".into()
                } else {
                    checked_expression(e.conditions.join(" AND "))?
                })
                .set_expression_attribute_names((!t.item.is_empty()).then_some(e.names))
                .set_expression_attribute_values((!e.values.is_empty()).then_some(e.values))
                .build()
                .map_err(backend)?;
            actions.push(TransactWriteItem::builder().delete(delete).build());
        }
        self.transact(actions).await
    }

    async fn transact(&self, actions: Vec<TransactWriteItem>) -> Result<Outcome> {
        if actions.len() > 100 {
            return Err(Error::Invalid("transaction exceeds 100 actions".into()));
        }
        match self
            .client
            .transact_write_items()
            .set_transact_items(Some(actions))
            .client_request_token(Uuid::new_v4().to_string())
            .send()
            .await
        {
            Ok(_) => Ok(Outcome::Applied(None)),
            Err(e) => {
                let err = e.into_service_error();
                if let TransactWriteItemsError::TransactionCanceledException(ref cancel) = err {
                    // Successful siblings have no reason. Require positive
                    // evidence of a retryable failure before retrying.
                    let mut causes = cancel
                        .cancellation_reasons()
                        .iter()
                        .filter_map(|r| r.code())
                        .filter(|c| *c != "None")
                        .peekable();
                    if causes.peek().is_some()
                        && causes
                            .all(|c| matches!(c, "ConditionalCheckFailed" | "TransactionConflict"))
                    {
                        return Ok(Outcome::Conflict(None));
                    }
                }
                Err(backend(err))
            }
        }
    }

    pub async fn try_tokens(
        &self,
        bucket: &Key,
        amounts: &crate::Amounts,
        now: i64,
    ) -> Result<SingleWrite> {
        let mut e = Expression::default();
        for field in ["xi", "disabled", "bypass"] {
            let name = e.name(field);
            e.conditions.push(format!("attribute_not_exists({name})"));
        }
        for (field, op, limit) in [
            ("rx", "<=", now),
            ("vu", ">", now),
            ("ttl", ">", now / 1000),
            ("shard_count", "=", 1),
        ] {
            let name = e.name(field);
            let bound = e.value(n(limit));
            e.conditions.push(format!(
                "(attribute_not_exists({name}) OR {name} {op} {bound})"
            ));
        }
        for (name, tokens) in amounts
            .iter()
            .map(|(k, v)| (k.as_str(), *v))
            .chain([("wcu", 1)])
        {
            let debit = i128::from(tokens) * 1000;
            for suffix in ["fi", "soft"] {
                let attr = e.name(&format!("b_{name}_{suffix}"));
                e.conditions.push(format!("attribute_not_exists({attr})"));
            }
            e.movement(
                &format!("b_{name}_tk"),
                &Move::Add {
                    delta: -debit,
                    min: Some(debit),
                    max: None,
                },
            );
            e.movement(
                &format!("b_{name}_tc"),
                &Move::Add {
                    delta: debit,
                    min: None,
                    max: None,
                },
            );
        }
        let update = Update::builder()
            .table_name(&self.table)
            .set_key(Some(key(bucket)))
            .update_expression(checked_expression(format!("ADD {}", e.adds.join(", ")))?)
            .condition_expression(checked_expression(e.conditions.join(" AND "))?)
            .set_expression_attribute_names(Some(e.names))
            .set_expression_attribute_values(Some(e.values))
            .build()
            .map_err(backend)?;
        self.single(update).await
    }

    pub async fn write_image(&self, plan: &Plan) -> Result<SingleWrite> {
        debug_assert!(!plan.check_owner && !plan.target.item.is_empty());
        self.single(Expression::default().update(&self.table, plan)?)
            .await
    }

    async fn single(&self, u: Update) -> Result<SingleWrite> {
        // UpdateItem has no idempotency token. Never replay it after an ambiguous timeout.
        let reply = self
            .client
            .update_item()
            .table_name(u.table_name)
            .set_key(Some(u.key))
            .update_expression(u.update_expression)
            .set_condition_expression(u.condition_expression)
            .set_expression_attribute_names(u.expression_attribute_names)
            .set_expression_attribute_values(u.expression_attribute_values)
            .return_values(ReturnValue::AllNew)
            .return_values_on_condition_check_failure(ReturnValuesOnConditionCheckFailure::AllOld)
            .customize()
            .config_override(Builder::new().retry_config(RetryConfig::disabled()))
            .send()
            .await;
        match reply {
            Ok(v) => v
                .attributes
                .map(SingleWrite::Applied)
                .ok_or_else(|| Error::Corrupt("missing ALL_NEW image".into())),
            Err(e) => match e.into_service_error() {
                UpdateItemError::ConditionalCheckFailedException(failure) => {
                    Ok(SingleWrite::Rejected(failure.item))
                }
                UpdateItemError::TransactionConflictException(_) => Ok(SingleWrite::Contended),
                other => Err(backend(other)),
            },
        }
    }
}

pub async fn backoff(attempt: u32) {
    tokio::time::sleep(std::time::Duration::from_millis(2 << attempt.min(6))).await;
}

#[cfg(test)]
pub(crate) mod faults;
