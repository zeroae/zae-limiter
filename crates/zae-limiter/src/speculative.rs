//! The low-level, single-item fast path. Unlike acquire, this reports the
//! actual DynamoDB image to its caller and never creates a missing bucket.
use crate::{
    Amounts, Error, RateLimiter, Request, Result, dynamo::SingleWrite, model::validate_entity,
    plan::Plan, schema::*,
};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SpeculativeFailure {
    BucketMissing,
    Disabled,
    Contention,
    RefreshRequired,
    LimitExhausted,
    WcuExhausted,
    BothExhausted,
}

/// DynamoDB's ALL_NEW image on success or ALL_OLD on a conditional rejection.
#[derive(Debug)]
pub enum SpeculativeResult {
    Applied(Item),
    Rejected {
        reason: SpeculativeFailure,
        old: Option<Item>,
    },
}

impl RateLimiter {
    /// Attempt one bucket debit. The caller owns cascade routing and recovery
    /// from policy changes. Use acquire for a complete admission decision.
    pub async fn speculative_consume(
        &self,
        entity: &str,
        resource: &str,
        amounts: Amounts,
    ) -> Result<SpeculativeResult> {
        use SpeculativeFailure::*;
        validate_entity(entity)?;
        let request = Request::new(resource, amounts);
        request.validate()?;
        let amounts = &request.consume;
        if amounts.is_empty() {
            return Err(Error::Invalid("empty consumption".into()));
        }
        let now = self.context.now_ms()?;
        let key = bucket_key(&self.store.ns, entity, resource);
        // A cold client can spend stored tokens without knowing the limit.
        // For fill instants that same conditional write returns the parameters
        // to plan against, without a GetItem or a second clock reading.
        let mut outcome = self.store.try_tokens(&key, amounts, now).await?;
        let mut retries = 4;
        loop {
            let item = match outcome {
                SingleWrite::Applied(item) => return Ok(SpeculativeResult::Applied(item)),
                SingleWrite::Contended => {
                    return Ok(SpeculativeResult::Rejected {
                        reason: Contention,
                        old: None,
                    });
                }
                SingleWrite::Rejected(None) => {
                    return Ok(SpeculativeResult::Rejected {
                        reason: BucketMissing,
                        old: None,
                    });
                }
                SingleWrite::Rejected(Some(item)) => item,
            };
            let reject = |reason| {
                Ok(SpeculativeResult::Rejected {
                    reason,
                    old: Some(item.clone()),
                })
            };
            if item.contains_key("disabled") {
                return reject(Disabled);
            }
            if retries == 0 || optional(&item, "rx")?.is_some_and(|end| end > now) {
                return reject(Contention);
            }
            if optional(&item, "ttl")?.is_some_and(|end| end <= now / 1000)
                || optional(&item, "vu")?.is_some_and(|end| end <= now)
                || optional(&item, "bypass")?.is_some_and(|end| end <= now)
                || count(&item)? != ShardCount::ONE
            {
                return reject(RefreshRequired);
            }
            let mut limits = decode_limits(&item, true)?;
            if amounts.keys().any(|name| !limits.contains_key(name)) {
                return reject(RefreshRequired);
            }
            for (name, limit) in &mut limits {
                if let Some(end) = optional(&item, &format!("b_{name}_soft"))? {
                    if end <= now {
                        return reject(RefreshRequired);
                    }
                    limit.soft = true;
                }
            }
            let target = Target {
                entity: entity.into(),
                resource: resource.into(),
                limits,
                item: item.clone(),
                meta: Item::new(),
                explicit: true,
                permanent: !item.contains_key("ttl"),
                bypass: item.contains_key("bypass"),
                cascade: item.get("cascade") == Some(&Attr::Bool(true)),
                shard: ShardCount::ONE.root(),
                generation: optional(&item, "sgen")?.unwrap_or(0),
                empty_rates: false,
            };
            let mut plan = Plan::build(&self.store.ns, target, amounts, now, false)?;
            match (plan.statuses.iter().any(|s| s.exceeded), plan.wcu_short) {
                (true, true) => return reject(BothExhausted),
                (true, false) => return reject(LimitExhausted),
                (false, true) => return reject(WcuExhausted),
                _ => (),
            }
            // Never re-stamp an owner or extend a TTL without reading policy.
            // Expression::update pins these fields on the actual item.
            for field in ["parent_id", "cascade", "pgen", "pinc", "ttl"] {
                if let Some(value) = item.get(field) {
                    plan.next.insert(field.into(), value.clone());
                } else {
                    plan.next.remove(field);
                }
            }
            plan.check_owner = false;
            retries -= 1;
            outcome = self.store.write_image(&plan).await?;
        }
    }
}

#[cfg(test)]
mod faults;
