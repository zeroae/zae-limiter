use std::collections::{BTreeMap, HashMap};

use crate::{
    Amounts, Error, RateLimiter, Request, Result, Status, Window,
    dynamo::{Outcome, SingleWrite, Store, backoff},
    fill::Fill,
    model::check_amount,
    plan::Plan,
    schema::*,
    shards::COLLAPSE_FENCE,
};

struct Charge {
    target: Target,
    statuses: Vec<Status>,
}

impl From<Plan> for Charge {
    fn from(plan: Plan) -> Self {
        Self {
            target: Target {
                item: plan.next,
                ..plan.target
            },
            statuses: plan.statuses,
        }
    }
}

/// Admission has already landed. Commit applies only the buffered adjustments.
/// Rollback refunds admission and successful additional consumption. Dropping
/// the lease makes no network calls and discards buffered adjustments.
#[must_use = "commit adjustments or explicitly roll back the reservation"]
pub struct Lease {
    limiter: RateLimiter,
    entity: String,
    requests: Vec<Request>,
    charges: Vec<Charge>,
    initial: usize,
    adjustments: BTreeMap<String, Amounts>,
}

impl Lease {
    pub(crate) fn new(
        limiter: RateLimiter,
        entity: &str,
        requests: Vec<Request>,
        plans: Vec<Plan>,
    ) -> Self {
        Self {
            limiter,
            entity: entity.into(),
            requests,
            initial: plans.len(),
            charges: plans.into_iter().map(Into::into).collect(),
            adjustments: BTreeMap::new(),
        }
    }

    pub fn statuses(&self) -> impl Iterator<Item = &Status> {
        self.charges.iter().flat_map(|p| &p.statuses)
    }

    pub fn consumed(&self, resource: &str) -> Amounts {
        let mut totals = self.adjustments.get(resource).cloned().unwrap_or_default();
        for s in self
            .statuses()
            .filter(|s| s.entity_id == self.entity && s.resource == resource)
        {
            *totals.entry(s.limit.name.clone()).or_default() += s.requested;
        }
        totals
    }

    fn declared(&self, resource: &str, amounts: &Amounts, signed: bool) -> Result<&Request> {
        let req = self
            .requests
            .iter()
            .find(|r| r.resource == resource)
            .ok_or_else(|| Error::Invalid(format!("undeclared resource {resource}")))?;
        for (k, v) in amounts {
            check_amount(*v, signed)?;
            if !req.consume.contains_key(k) {
                return Err(Error::Invalid(format!("undeclared limit {k}")));
            }
        }
        Ok(req)
    }

    /// Immediately admit an additional debit. A refusal leaves the lease open.
    pub async fn consume(&mut self, resource: &str, amounts: Amounts) -> Result<()> {
        let mut req = self.declared(resource, &amounts, false)?.clone();
        if amounts.values().all(|v| *v == 0) {
            return Ok(());
        }
        req.consume = amounts;
        let plans = self.limiter.execute(&self.entity, &[req]).await?;
        self.charges.extend(plans.into_iter().map(Charge::from));
        Ok(())
    }

    /// Stage signed deltas. Positive amounts may create debt.
    pub fn adjust(&mut self, resource: &str, amounts: Amounts) -> Result<()> {
        self.declared(resource, &amounts, true)?;
        let mut deltas = self.adjustments.get(resource).cloned().unwrap_or_default();
        for (k, v) in amounts {
            let delta = deltas.entry(k).or_default();
            *delta += v;
            check_amount(*delta, true)?;
        }
        self.adjustments.insert(resource.into(), deltas);
        Ok(())
    }

    pub fn release(&mut self, resource: &str, mut amounts: Amounts) -> Result<()> {
        self.declared(resource, &amounts, false)?;
        for v in amounts.values_mut() {
            *v = -*v;
        }
        self.adjust(resource, amounts)
    }

    pub async fn commit(self) -> Result<()> {
        self.finish(false).await
    }
    pub async fn rollback(self) -> Result<()> {
        self.finish(true).await
    }

    /// An ordinary rollback already has the post-admission image. Its
    /// balances can be predictions, so use them only through a guarded plan.
    /// A relative return is independent of intervening debits. Quota balances
    /// and any schedule conversions instead require an exact match.
    async fn try_rollback(&self, charge: &Charge) -> Result<bool> {
        let now = self.limiter.context.now_ms()?;
        let returns: Amounts = charge
            .statuses
            .iter()
            .filter(|s| s.requested != 0 && s.resets_at_ms.is_none_or(|end| end > now))
            .map(|s| (s.limit.name.clone(), -s.requested))
            .collect();
        if returns.is_empty() {
            return Ok(true);
        }
        let mut target = charge.target.clone();
        // WCU belongs to the physical write, never to the lease. Pinning
        // its moving balance would lose every race with another admission.
        target.item.remove("b_wcu_fi");
        let store = &self.limiter.store;
        let plan = Plan::build(&store.ns, target, &returns, now, true)?;
        // Only a definite conditional rejection or transaction conflict can
        // fall through to the strong read. Never replay a lost response.
        match store.write_image(&plan).await? {
            SingleWrite::Applied(item) => {
                self.limiter.remember_refund(&charge.target, item);
                Ok(true)
            }
            SingleWrite::Rejected(_) | SingleWrite::Contended => {
                self.limiter
                    .forget(&charge.target.entity, &charge.target.resource);
                Ok(false)
            }
        }
    }

    async fn finish(self, rollback: bool) -> Result<()> {
        if !rollback && self.adjustments.values().flatten().all(|(_, v)| *v == 0) {
            return Ok(());
        }
        let charges = if rollback {
            &self.charges[..]
        } else {
            &self.charges[..self.initial]
        };
        if rollback
            && let [charge] = charges
            && self.try_rollback(charge).await?
        {
            return Ok(());
        }
        let store = &self.limiter.store;
        let root_key = |t: &Target| bucket_key(&store.ns, &t.entity, &t.resource);
        'retry: for attempt in 0..24 {
            let rows = store
                .read(
                    charges
                        .iter()
                        .flat_map(|c| [c.target.key(&store.ns), root_key(&c.target)]),
                )
                .await?;
            let now = self.limiter.context.now_ms()?;
            let mut returns = Vec::new();
            let mut grouped: HashMap<Key, (Target, Amounts)> = HashMap::new();
            for charge in charges {
                let target = &charge.target;
                let old = &target.item;
                let root = rows.get(&root_key(target)).ok_or(Error::LeaseExpired)?;
                let generation = optional(root, "sgen")?.unwrap_or(0);
                let previous = optional(old, "sgen")?.unwrap_or(0);
                // A raise preserves the debit on its physical shard. A
                // collapse moves every rate balance onto the new root.
                let collapsed = generation > previous
                    && optional(root, "collapsed_from")? == Some(previous)
                    && count(root)? == ShardCount::ONE;
                if generation != previous && !collapsed {
                    return Err(Error::LeaseExpired);
                }
                let shard = if collapsed { 0 } else { target.shard.id() };
                let k = shard_key(&store.ns, &target.entity, &target.resource, shard);
                let row = rows.get(&k).ok_or(Error::LeaseExpired)?;
                if old.get("pinc") != row.get("pinc") {
                    return Err(Error::LeaseExpired);
                }
                let width = count(row)?;
                let held = optional(row, "rx")?;
                let inconsistent = width != count(root)?
                    || optional(row, "sgen")?.unwrap_or(0) != generation
                    || held == Some(COLLAPSE_FENCE)
                    || optional(root, "rx")? == Some(COLLAPSE_FENCE);
                // A batch can straddle a resize. Refresh once before
                // declining to settle on a detached or frozen source.
                if inconsistent && attempt != 0 {
                    return Err(Error::Contended);
                }
                if inconsistent || held.is_some_and(|end| end > now) {
                    backoff(attempt).await;
                    continue 'retry;
                }
                let shard = width.slot(shard)?;
                let (current, amounts) = grouped.entry(k).or_insert_with(|| {
                    (
                        Target {
                            item: row.clone(),
                            shard,
                            generation,
                            ..target.clone()
                        },
                        Amounts::new(),
                    )
                });
                if current.bypass != target.bypass {
                    return Err(Error::LeaseExpired);
                }
                for status in &charge.statuses {
                    let name = &status.limit.name;
                    let delta = if rollback {
                        -status.requested
                    } else {
                        self.adjustments
                            .get(&target.resource)
                            .and_then(|d| d.get(name))
                            .copied()
                            .unwrap_or(0)
                    };
                    if delta == 0 {
                        continue;
                    }
                    let attr = |suffix: &str| format!("b_{name}_{suffix}");
                    if !row.contains_key(&attr("cp"))
                        || (matches!(status.limit.window, Window::Rate { .. })
                            && !row.contains_key(&attr("fi")))
                    {
                        return Err(Error::LeaseExpired);
                    }
                    if !matches!(status.limit.window, Window::Rate { .. }) {
                        // Never move a previous period's debit or credit into a new grant.
                        if collapsed
                            || status.resets_at_ms.is_some_and(|end| now >= end)
                            || ["ws", "wa", "rn", "rsa", "rsched"]
                                .iter()
                                .any(|f| old.get(&attr(f)) != row.get(&attr(f)))
                            || old.get("rsched") != row.get("rsched")
                        {
                            continue;
                        }
                    }
                    if delta < 0
                        && !collapsed
                        && !target.bypass
                        && width > target.shard.count()
                        && matches!(status.limit.window, Window::Rate { .. })
                    {
                        returns.push(SplitReturn {
                            original: target,
                            name,
                            milli: i128::from((-delta).min(status.requested)) * 1000,
                        });
                    }
                    let entry = amounts.entry(name.clone()).or_default();
                    *entry = entry.checked_add(delta).ok_or(Error::Overflow)?;
                }
            }
            let mut plans = Vec::new();
            for (_, (target, amounts)) in grouped {
                if amounts.values().any(|v| *v != 0) {
                    self.limiter.forget(&target.entity, &target.resource);
                    plans.push(Plan::build(&store.ns, target, &amounts, now, true)?);
                }
            }
            // Settle narrower lineages before broader ones when consume()
            // and the initial admission straddle more than one doubling.
            returns.sort_by_key(|r| std::cmp::Reverse(r.original.shard.count()));
            for refund in returns {
                match refund.distribute(store, &mut plans, now).await {
                    Err(Error::Contended) => {
                        backoff(attempt).await;
                        continue 'retry;
                    }
                    result => result?,
                }
            }
            match store.write(&plans).await? {
                Outcome::Applied(_) => return Ok(()),
                Outcome::Conflict(_) => backoff(attempt).await,
            }
        }
        Err(Error::Contended)
    }
}

/// A split keeps credit up to the parent's new share. The unfilled space
/// corresponding to an earlier debit can therefore be in a descendant.
struct SplitReturn<'a> {
    original: &'a Target,
    name: &'a str,
    milli: i128,
}

impl SplitReturn<'_> {
    async fn distribute(&self, store: &Store, plans: &mut Vec<Plan>, now: i64) -> Result<()> {
        let original = self.original.shard;
        let key = self.original.key(&store.ns);
        let source = plans
            .iter()
            .position(|p| p.target.key(&store.ns) == key)
            .ok_or(Error::LeaseExpired)?;
        let plan = &plans[source];
        let slot = plan.target.shard;
        let count = slot.count();
        let limit = decode_limits(&plan.next, true)?
            .remove(self.name)
            .ok_or(Error::LeaseExpired)?;
        if !matches!(limit.window, Window::Rate { .. }) {
            return Err(Error::LeaseExpired);
        }
        let (fill, _) = Fill::project(&limit, &plan.next, count, now, false)?;
        let stamp = fill.stamp(now)?;
        // Only the part already clipped by the source ceiling is movable.
        // Bound it by the actual return: idle time is never a credit.
        let mut surplus = stamp
            .checked_sub(fill.z)
            .ok_or(Error::Overflow)?
            .max(0)
            .min(self.milli.checked_mul(fill.unit()).ok_or(Error::Overflow)?);
        if surplus == 0 {
            return Ok(());
        }
        let mut recipients = Vec::new();
        for id in 0..count.get() {
            let candidate = count.slot(id)?;
            if slot != candidate && slot.covers(candidate, original.count()) {
                let key = shard_key(
                    &store.ns,
                    &self.original.entity,
                    &self.original.resource,
                    id,
                );
                recipients.push((candidate, key));
            }
        }
        let mut rows = store
            .read(recipients.iter().map(|(_, k)| k.clone()))
            .await?;
        let fi = format!("b_{}_fi", self.name);
        for (shard, key) in recipients {
            let existing = plans.iter().position(|p| p.target.key(&store.ns) == key);
            let Some(item) = rows.remove(&key) else {
                continue;
            };
            let owner = &plans[source].target;
            if optional(&item, "sgen")? != optional(&owner.item, "sgen")?
                || item.get("pinc") != owner.item.get("pinc")
                || crate::schema::count(&item)? != count
                || optional(&item, "rx")?.is_some_and(|deadline| deadline > now)
            {
                return Err(Error::Contended);
            }
            // A refund and an additional consume can touch the same physical
            // item. Coalesce them to keep one transaction action per key.
            let mut candidate = None;
            let destination = if let Some(i) = existing {
                &mut plans[i]
            } else {
                let target = Target {
                    shard,
                    item,
                    ..owner.clone()
                };
                candidate.insert(Plan::build(&store.ns, target, &Amounts::new(), now, true)?)
            };
            if decode_limits(&destination.next, true)?.get(self.name) != Some(&limit) {
                return Err(Error::LeaseExpired);
            }
            let z = number(&destination.next, &fi)?;
            let moved = surplus.min(z.checked_sub(stamp).ok_or(Error::Overflow)?.max(0));
            if moved == 0 {
                continue;
            }
            // Converting both movements to pinned assignments prevents a
            // concurrent spend from absorbing the same return twice. Only
            // the source's usage counter records the refund.
            destination.moves.remove(&fi);
            destination.next.insert(fi.clone(), n(z - moved));
            if let Some(plan) = candidate {
                plans.push(plan);
            }
            let origin = &mut plans[source];
            origin.moves.remove(&fi);
            let next = number(&origin.next, &fi)?
                .checked_add(moved)
                .ok_or(Error::Overflow)?;
            origin.next.insert(fi.clone(), n(next));
            surplus -= moved;
            if surplus == 0 {
                break;
            }
        }
        Ok(())
    }
}
