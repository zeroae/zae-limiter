//! All decisions here use one clock reading. The predicted image is only a
//! hint. Each movement includes the condition required on the actual balance.
use std::collections::{BTreeMap, HashMap};

use crate::{
    Amounts, Error, Limit, Result, Status, Window,
    calendar::Calendar,
    fill::{Fill, stored},
    model::{MAX_NUMBER, ScaledBalance},
    schema::*,
};

#[derive(Debug)]
pub enum Move {
    Full {
        stamp: i128,
        next: i128,
    },
    Add {
        delta: i128,
        min: Option<i128>,
        max: Option<i128>,
    },
}

#[derive(Debug)]
pub struct Plan {
    pub target: Target,
    pub next: Item,
    pub moves: HashMap<String, Move>,
    pub names: Vec<String>,
    pub check_owner: bool,
    pub wcu_short: bool,
    pub statuses: Vec<Status>,
}

struct Balance {
    amount: ScaledBalance,
    retry: Option<i128>,
    end: Option<i64>,
}

impl Plan {
    pub fn build(
        ns: &str,
        target: Target,
        amounts: &Amounts,
        now: i64,
        settling: bool,
    ) -> Result<Self> {
        let old = &target.item;
        if optional(old, "rx")?.is_some_and(|t| t > now) {
            return Err(Error::Contended);
        }
        if !settling && old.contains_key("disabled") {
            return Err(Error::Disabled(target.resource.clone()));
        }
        let mut limits = decode_limits(old, true)?;
        let mut next = if old.is_empty() {
            target.create(ns, now)
        } else {
            old.clone()
        };
        if !settling {
            target.stamp_owner(&mut next)?;
            if target.bypass {
                if !optional(old, "bypass")?.is_some_and(|t| t > now) {
                    next.insert("bypass".into(), n(now + 60_000));
                }
            } else {
                next.remove("bypass");
            }
            for (name, limit) in &target.limits {
                if let Some(existing) = limits.get_mut(name) {
                    // A fill instant only has meaning under the item's own parameters.
                    if existing.window != limit.window
                        || existing.capacity != limit.capacity
                        || existing.schedule != limit.schedule
                    {
                        return Err(Error::Unsupported(format!(
                            "configuration differs from stored {name}"
                        )));
                    }
                    existing.soft = limit.soft;
                } else {
                    limits.insert(name.clone(), limit.clone());
                }
            }
        }
        let check_owner = !settling
            && (old.is_empty()
                || ["pgen", "pinc", "parent_id", "cascade"]
                    .iter()
                    .any(|k| old.get(*k) != next.get(*k)));
        let mut plan = Self {
            target,
            next,
            moves: HashMap::new(),
            names: amounts.keys().cloned().collect(),
            check_owner,
            wcu_short: false,
            statuses: Vec::new(),
        };
        if !settling {
            plan.prepare(&limits, now)?;
        }
        let mut earliest = None;
        let mut rf = int(&plan.next, "rf")?;
        for (name, limit) in &limits {
            let charge = amounts.get(name).copied().unwrap_or(0);
            if settling && charge == 0 && !matches!(limit.window, Window::Rate { .. }) {
                continue;
            }
            if !settling && let Some(schedule) = &limit.schedule {
                let end = schedule.deadline(now)?;
                earliest = Some(earliest.map_or(end, |t: i64| t.min(end)));
            }
            let active = amounts.contains_key(name);
            let debit = if plan.target.bypass {
                0
            } else {
                i128::from(charge) * 1000
            };
            let bounded = !settling && !limit.soft && !plan.target.bypass && charge > 0;
            let info = match limit.window {
                Window::Rate { .. } => plan.rate(limit, debit, now, bounded)?,
                _ => plan.quota(limit, debit, now, bounded, settling, &mut rf)?,
            };
            if let Some(end) = info.end {
                earliest = Some(earliest.map_or(end, |t: i64| t.min(end)));
            }
            if active {
                plan.counter(name, i128::from(charge) * 1000)?;
                let available = info.amount.milli();
                plan.statuses.push(Status {
                    shard_id: plan.target.shard.id(),
                    entity_id: plan.target.entity.clone(),
                    resource: plan.target.resource.clone(),
                    limit: limit.clone(),
                    available: available.div_euclid(1000),
                    available_milli: available,
                    balance: info.amount,
                    requested: charge,
                    exceeded: bounded && available < debit,
                    retry_after_ms: info.retry,
                    resets_at_ms: info.end,
                    bypassed: plan.target.bypass,
                });
            }
        }
        // Python snapshots project the fill instant at rf. Changing its
        // units also advances rf, even on an adjustment or rollback.
        if plan.next.get("xi") != plan.target.item.get("xi") {
            if settling {
                // Settlement skips unrelated quotas. Never advance the
                // shared clock past an unapplied calendar reset or a
                // legacy session anchor that still relies on the old rf.
                let previous = rf;
                for (name, limit) in &limits {
                    match &limit.window {
                        Window::Calendar { compact, timezone }
                            if Calendar::parse(compact, timezone)?.next(previous)? <= now =>
                        {
                            plan.quota(limit, 0, now, false, false, &mut rf)?;
                        }
                        Window::After(_) => {
                            plan.next
                                .entry(format!("b_{name}_wa"))
                                .or_insert(n(previous));
                        }
                        _ => {}
                    }
                }
            }
            rf = rf.max(now);
        }
        plan.next.insert("rf".into(), n(rf));
        if !settling {
            if let Some(end) = earliest {
                plan.next.insert("vu".into(), n(end));
            } else {
                plan.next.remove("vu");
            }
            let wcu = if plan.target.item.is_empty() || amounts.is_empty() {
                0
            } else {
                1000
            };
            let info = plan.rate(&Limit::per_second("wcu", 1000), wcu, now, true)?;
            plan.wcu_short = info.amount.milli() < wcu;
            // WCU is a routing signal. A lagging clock must never deny
            // application tokens or deepen a spurious WCU deficit.
            if plan.wcu_short {
                plan.moves.remove("b_wcu_fi");
                let z = number(&plan.next, "b_wcu_fi")?;
                let period = number(&plan.next, "b_wcu_rp")?;
                plan.next.insert("b_wcu_fi".into(), n(z - wcu * period));
            } else {
                plan.counter("wcu", wcu)?;
            }
        }
        Ok(plan)
    }

    fn prepare(&mut self, limits: &BTreeMap<String, Limit>, now: i64) -> Result<()> {
        self.next.entry("xi".into()).or_insert(n(now));
        let mut recovery = 0_i128;
        let mut default = None;
        let mut param_default = None;
        for limit in limits.values() {
            let name = &limit.name;
            let stamp = format!("b_{name}_soft");
            if self.target.limits.contains_key(name) && !self.target.explicit {
                if limit.soft {
                    if !optional(&self.next, &stamp)?.is_some_and(|t| t > now) {
                        self.next.insert(stamp, n(now + 60_000));
                    }
                } else {
                    self.next.remove(&stamp);
                }
            }
            if let Some(schedule) = &limit.schedule {
                if string(&self.next, "sched_tz").is_some_and(|tz| tz != schedule.timezone()) {
                    return Err(Error::Invalid(
                        "scheduled limits must share a timezone".into(),
                    ));
                }
                self.next.insert("sched_tz".into(), s(schedule.timezone()));
                param_default.get_or_insert(schedule.compact());
            }
            let horizon = match &limit.window {
                Window::Rate { .. } => limit.recovery(),
                Window::After(seconds) => i128::from(*seconds),
                Window::Calendar { compact, timezone } => {
                    if string(&self.next, "sched_tz").is_some_and(|tz| tz != timezone) {
                        return Err(Error::Invalid(
                            "calendar limits need a shared timezone".into(),
                        ));
                    }
                    self.next.insert("sched_tz".into(), s(timezone));
                    default.get_or_insert(compact);
                    366 * 86400
                }
            };
            recovery = recovery.max(horizon);
        }
        if let Some(compact) = param_default {
            self.next.insert("sched".into(), s(compact));
            for limit in limits.values() {
                let attr = format!("b_{}_sched", limit.name);
                let own = limit.schedule.as_ref().map_or("-", |v| v.compact());
                if own == compact {
                    self.next.remove(&attr);
                } else {
                    self.next.insert(attr, s(own));
                }
            }
        }
        if let Some(compact) = default {
            self.next.insert("rsched".into(), s(compact));
            for limit in limits.values() {
                let attr = format!("b_{}_rsched", limit.name);
                match &limit.window {
                    Window::Calendar { compact: own, .. } if own == compact => {
                        self.next.remove(&attr);
                    }
                    Window::Calendar { compact: own, .. } => {
                        self.next.insert(attr, s(own));
                    }
                    _ => {
                        self.next.insert(attr, s("-"));
                    }
                }
            }
        }
        if self.target.permanent {
            self.next.remove("ttl");
        } else {
            self.next
                .insert("ttl".into(), n(i128::from(now / 1000) + 7 * recovery));
        }
        Ok(())
    }

    fn counter(&mut self, name: &str, delta: i128) -> Result<()> {
        let key = format!("b_{name}_tc");
        let value = if self.next.contains_key(&key) {
            number(&self.next, &key)?
        } else {
            0
        };
        self.next.insert(
            key.clone(),
            n(stored(value.checked_add(delta).ok_or(Error::Overflow)?)?),
        );
        self.moves.insert(
            key,
            Move::Add {
                delta,
                min: None,
                max: None,
            },
        );
        Ok(())
    }

    fn params(&mut self, name: &str, capacity: i128, amount: i128, period: i128) -> Result<()> {
        for (field, value) in [("cp", capacity), ("ra", amount), ("rp", period)] {
            let key = format!("b_{name}_{field}");
            if self.next.contains_key(&key) && number(&self.next, &key)? != value {
                return Err(Error::Corrupt(key));
            }
            self.next.insert(key, n(value));
        }
        self.next.entry(format!("b_{name}_tc")).or_insert(n(0));
        Ok(())
    }

    fn rate(&mut self, limit: &Limit, debit: i128, now: i64, bounded: bool) -> Result<Balance> {
        let name = &limit.name;
        let base = limit.base();
        let wcu = name == "wcu";
        if !wcu || !self.next.contains_key("b_wcu_cp") {
            self.params(name, base.cp, base.ra, base.rp)?;
        }
        let count = if wcu {
            ShardCount::ONE
        } else {
            self.target.shard.count()
        };
        let fi = format!("b_{name}_fi");
        // Read every limit under the same original xi, even during settlement.
        let old = &self.target.item;
        let (fill, changed) =
            Fill::project(limit, old, count, now, !wcu && self.target.empty_rates)?;
        let at = fill.stamp(now)?;
        let span = debit.checked_mul(fill.unit()).ok_or(Error::Overflow)?;
        let amount = ScaledBalance {
            units: fill.balance(now)?,
            per_milli: fill.unit(),
        };
        let retry = if bounded && amount.milli() < debit {
            fill.retry(limit, debit, now)?
        } else {
            Some(0)
        };
        if changed {
            self.next.remove(&format!("b_{name}_tk"));
            self.next
                .insert("xi".into(), n(now.max(optional(old, "xi")?.unwrap_or(0))));
        }
        if debit != 0 || changed {
            let z = if debit > 0 { fill.z.max(at) } else { fill.z };
            let next = stored(z.checked_add(span).ok_or(Error::Overflow)?)?;
            self.next.insert(fi.clone(), n(next));
            if !changed {
                let op = if debit > 0 && fill.z < at {
                    Move::Full { stamp: at, next }
                } else {
                    Move::Add {
                        delta: span,
                        // ADD creates a missing attribute. A refund must
                        // instead find a live fill instant and its result
                        // must stay within the stored numeric range.
                        min: Some(if debit > 0 { at } else { -MAX_NUMBER - span }),
                        max: if bounded {
                            Some(stored(at + fill.capacity() - span)?)
                        } else {
                            None
                        },
                    }
                };
                self.moves.insert(fi, op);
            }
        }
        Ok(Balance {
            amount,
            retry,
            end: None,
        })
    }

    fn quota(
        &mut self,
        limit: &Limit,
        debit: i128,
        now: i64,
        bounded: bool,
        settling: bool,
        rf: &mut i64,
    ) -> Result<Balance> {
        let name = &limit.name;
        let attr = |suffix: &str| format!("b_{name}_{suffix}");
        let cp = limit.effective(now)?.cp;
        let width = self.target.shard.count();
        let count = width.divisor();
        self.params(name, limit.base().cp, 0, 1000)?;
        let tk = attr("tk");
        let previous = int(&self.next, "rf")?;
        let seed = !self.next.contains_key(&tk);
        let mut pending = false;
        let (roll, end) = match &limit.window {
            Window::After(seconds) => {
                let start = optional(&self.next, &attr("ws"))?.unwrap_or(now);
                let applied = optional(&self.next, &attr("wa"))?.unwrap_or(previous);
                let duration = seconds * 1000;
                let elapsed = start.checked_add(duration).ok_or(Error::Overflow)? <= now;
                pending = !seed && start > applied && !elapsed;
                let anchor = if elapsed && !settling { now } else { start };
                if !settling {
                    self.next.insert(attr("rsa"), n(*seconds));
                    self.next.insert(attr("ws"), n(anchor));
                    self.next.insert(attr("wa"), n(anchor));
                }
                (
                    elapsed,
                    anchor.checked_add(duration).ok_or(Error::Overflow)?,
                )
            }
            Window::Calendar { compact, timezone } => {
                let calendar = Calendar::parse(compact, timezone)?;
                let edge = calendar.next(previous)?;
                (
                    edge <= now,
                    if edge <= now {
                        calendar.next(now)?
                    } else {
                        edge
                    },
                )
            }
            _ => unreachable!(),
        };
        let reset = seed || ((roll || pending) && !settling);
        if reset {
            if settling {
                return Err(Error::LeaseExpired);
            }
            *rf = (*rf).max(now);
            self.next.insert(attr("gc"), n(count));
            self.next.remove(&attr("tu"));
        }
        let raw = if reset {
            let spent = if pending && self.next.contains_key(&attr("wtc")) {
                number(&self.next, &attr("tc"))?
                    .checked_sub(number(&self.next, &attr("wtc"))?)
                    .ok_or(Error::Overflow)?
                    .max(0)
            } else {
                0
            };
            self.next.remove(&attr("wtc"));
            cp / count - spent
        } else {
            number(&self.next, &tk)?
        };
        let extra = if self.next.contains_key(&attr("tu")) {
            number(&self.next, &attr("tu"))?
        } else {
            0
        };
        let grant = match optional(&self.next, &attr("gc"))? {
            Some(v) => width.grant(v)?,
            None => {
                let grant = width.legacy_grant(cp, raw);
                self.next.insert(attr("gc"), n(grant.divisor()));
                grant
            }
        };
        if extra < 0 {
            return Err(Error::Corrupt(format!("invalid quota grant for {name}")));
        }
        // Python credits can temporarily exceed the grant under a closed vu
        // stamp. Trim under a tk pin before reopening the window for writers.
        let ceiling = stored(grant.share(cp).checked_add(extra).ok_or(Error::Overflow)?)?;
        let available = raw.min(ceiling);
        let next = stored(available.checked_sub(debit).ok_or(Error::Overflow)?)?;
        self.next.insert(
            tk.clone(),
            n(if debit < 0 { next.min(ceiling) } else { next }),
        );
        if !reset && raw == available && debit > 0 {
            self.moves.insert(
                tk,
                Move::Add {
                    delta: -debit,
                    min: Some(if bounded { debit } else { -MAX_NUMBER + debit }),
                    max: Some(ceiling),
                },
            );
        }
        let retry = if !bounded || available >= debit {
            Some(0)
        } else if debit > limit.effective(end)?.cp / count {
            None
        } else {
            Some(i128::from(end - now))
        };
        Ok(Balance {
            amount: ScaledBalance {
                units: available,
                per_milli: 1,
            },
            retry,
            end: Some(end),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Request, Schedule, ScheduleEntry};
    use proptest::prelude::*;

    fn target(limits: Vec<Limit>, item: Item) -> Target {
        let req = Request::new("model/v1", [("rpm", 1)]).with_limits(limits);
        let mut t = Target::resolve("ns", "key", &req, &Records::new()).unwrap();
        t.item = item;
        t
    }

    fn one(limit: Limit, old: Item, now: i64, amount: i64, settle: bool) -> Plan {
        let amounts = Amounts::from([(limit.name.clone(), amount)]);
        Plan::build("ns", target(vec![limit], old), &amounts, now, settle).unwrap()
    }

    // Evaluate the planned conditional update against a competing writer's value.
    fn apply(movement: &Move, actual: i128) -> Option<i128> {
        match *movement {
            Move::Full { stamp, next } => (actual < stamp).then_some(next),
            Move::Add { delta, min, max } => (min.is_none_or(|lo| actual >= lo)
                && max.is_none_or(|hi| actual <= hi))
            .then_some(actual + delta),
        }
    }

    proptest! {
        #[test]
        fn speculative_moves_recheck_real_credit_at_the_last_spendable_unit(
            tokens in 1i64..=50, spare in 0i64..=50, seconds in 1i64..=3600,
            shift in 0u32..=5, refill in 1i64..=100,
        ) {
            let width = 1i64 << shift;
            let capacity = (tokens + spare) * width;
            let mut bucket = target(vec![
                Limit::custom("r", capacity, refill, seconds),
                Limit::quota("q", capacity, 60),
            ], Item::new());
            bucket.shard = ShardCount::new(width).unwrap().root();
            bucket.item = Plan::build("ns", bucket.clone(), &Amounts::new(), 0, false).unwrap().next;
            let amounts = Amounts::from([("r".into(), tokens), ("q".into(), tokens)]);
            let now = 10_000;
            let stamp = i128::from(now * refill * 1000);
            let unit = i128::from(seconds * 1000 * width);
            let debit = i128::from(tokens * 1000);
            let ceiling = i128::from((tokens + spare) * 1000);

            // The first plan replaces an already full instant. The second has
            // to add to a live instant. A concurrent debit can change both.
            let full = Plan::build("ns", bucket.clone(), &amounts, now, false).unwrap();
            bucket.item.insert("b_r_fi".into(), n(stamp));
            let live = Plan::build("ns", bucket, &amounts, now, false).unwrap();
            for lag in [-1, 0, (ceiling - debit) * unit, (ceiling - debit) * unit + 1] {
                let actual = stamp + lag;
                let replaced = apply(&full.moves["b_r_fi"], actual);
                let added = apply(&live.moves["b_r_fi"], actual);
                let remaining = (ceiling - debit) * unit - lag.max(0);
                prop_assert_eq!(replaced.is_some(), lag < 0);
                prop_assert_eq!(added.is_some(), lag >= 0 && remaining >= 0);
                if let Some(new) = replaced.or(added) {
                    prop_assert_eq!(ceiling * unit - (new - stamp), remaining);
                }
            }
            for credit in [debit - 1, debit, ceiling, ceiling + 1] {
                let applied = apply(&live.moves["b_q_tk"], credit);
                prop_assert_eq!(applied, (debit..=ceiling).contains(&credit).then_some(credit - debit));
            }
            let refund = Plan::build("ns", live.target, &[("r".into(), -tokens)].into(), now, true).unwrap();
            let floor = -MAX_NUMBER + debit * unit;
            prop_assert_eq!(apply(&refund.moves["b_r_fi"], floor - 1), None);
            prop_assert_eq!(apply(&refund.moves["b_r_fi"], floor), Some(-MAX_NUMBER));
        }

        #[test]
        fn rate_decisions_match_an_exact_ledger_after_charges_refunds_and_idle_time(
            capacity in 1i64..=100, refill in 1i64..=30, seconds in 1i64..=120,
            shift in 0u32..=5,
            actions in prop::collection::vec((0i64..=30_000, -20i64..=40, any::<bool>()), 1..=32),
        ) {
            let rate = Limit::custom("r", capacity, refill, seconds);
            let width = ShardCount::new(1 << shift).unwrap();
            let mut bucket = target(vec![rate], Item::new());
            bucket.shard = width.root();
            let amounts = |x| Amounts::from([("r".into(), x)]);
            bucket.item = Plan::build("ns", bucket.clone(), &amounts(0), 0, false).unwrap().next;

            // Keep a direct balance in fractions of a millitoken. The implementation
            // stores only the instant the bucket will be full.
            let denominator = i128::from(seconds * 1000) * width.divisor();
            let ceiling = i128::from(capacity * seconds) * 1_000_000;
            let mut balance = ceiling;
            let mut consumed = 0;
            let mut now = 0;
            for (elapsed, amount, adjust) in actions {
                now += elapsed;
                let settling = adjust || amount < 0;
                let plan = Plan::build("ns", bucket.clone(), &amounts(amount), now, settling).unwrap();
                let status = &plan.statuses[0];
                let debit = i128::from(amount) * 1000 * denominator;
                balance = (balance + i128::from(elapsed * refill) * 1000).min(ceiling);
                prop_assert_eq!(status.available_milli, balance.div_euclid(denominator));
                prop_assert_eq!(status.available, balance.div_euclid(1000 * denominator));
                let denied = !settling && amount > 0 && debit > balance;
                prop_assert_eq!(status.exceeded, denied);
                if denied {
                    if debit > ceiling {
                        prop_assert_eq!(status.retry_after_ms, None);
                    } else {
                        let wait = status.retry_after_ms.unwrap();
                        let per_ms = i128::from(refill) * 1000;
                        prop_assert!(balance + (wait - 1) * per_ms < debit);
                        prop_assert!(balance + wait * per_ms >= debit);
                    }
                } else {
                    balance = (balance - debit).min(ceiling);
                    consumed += amount;
                    bucket.item = plan.next;
                }
                prop_assert_eq!(bucket.item.get("b_r_tc"), Some(&n(consumed * 1000)));
            }
        }

        #[test]
        fn session_grants_reset_only_on_the_first_admission_after_expiry(
            capacity in 1i64..=50, duration in 1i64..=30,
            actions in prop::collection::vec((0i64..=10_000, 0i64..=60), 1..=30),
        ) {
            let quota = Limit::quota("q", capacity, duration);
            let mut now = 0;
            let mut window = 0;
            let mut remaining = capacity;
            let mut spent = 0;
            let mut item = one(quota.clone(), Item::new(), now, 0, false).next;
            for (elapsed, debit) in actions {
                now += elapsed;
                let expired = now >= window + duration * 1000;
                let available = if expired { capacity } else { remaining };
                let plan = one(quota.clone(), item.clone(), now, debit, false);
                let status = &plan.statuses[0];
                prop_assert_eq!(status.available, i128::from(available));
                prop_assert_eq!(status.exceeded, debit > available);
                let start = if expired { now } else { window };
                prop_assert_eq!(status.resets_at_ms, Some(start + duration * 1000));
                if debit <= available {
                    window = start;
                    remaining = available - debit;
                    spent += debit;
                    item = plan.next;
                }
                prop_assert_eq!(&item["b_q_ws"], &n(window));
                prop_assert_eq!(&item["b_q_tk"], &n(remaining * 1000));
                prop_assert_eq!(&item["b_q_tc"], &n(spent * 1000));
            }
        }

        #[test]
        fn scheduled_calendar_quota_only_replenishes_on_a_reset(
            base in 1i64..=200, alternate in 1i64..=200, shift in 0u32..=5,
            actions in prop::collection::vec((0i64..=190_000, 0i64..=30), 1..=24),
        ) {
            let entry = ScheduleEntry::absolute("*/2 * * * *", Some(alternate), None, None).unwrap();
            let quota = Limit::calendar("q", base, "*/3 * * * *", "UTC").unwrap()
                .with_schedule(Schedule::new("UTC", [entry]).unwrap()).unwrap().soft();
            let mut bucket = target(vec![quota], Item::new());
            let width = 1i64 << shift;
            bucket.shard = ShardCount::new(width).unwrap().root();
            bucket.item = Plan::build("ns", bucket.clone(), &Amounts::new(), 0, false).unwrap().next;
            let mut remaining = alternate * 1000 / width;
            let mut now = 0;
            for (elapsed, debit) in actions {
                let previous_window = now / 180_000;
                now += elapsed;
                let window = now / 180_000;
                let capacity = if (now / 60_000) % 2 == 0 { alternate } else { base };
                let allowance = capacity * 1000 / width;
                remaining = if window != previous_window { allowance } else { remaining.min(allowance) };
                let amounts = Amounts::from([("q".into(), debit)]);
                let plan = Plan::build("ns", bucket.clone(), &amounts, now, false).unwrap();
                let status = &plan.statuses[0];
                prop_assert_eq!(status.available_milli, i128::from(remaining));
                prop_assert_eq!(status.resets_at_ms, Some((window + 1) * 180_000));
                prop_assert!(!status.exceeded);
                remaining -= debit * 1000;
                bucket.item = plan.next;
                prop_assert_eq!(&bucket.item["b_q_tk"], &n(remaining));
            }
        }
    }

    #[test]
    fn aggregate_credit_keeps_sub_millitokens_but_each_shard_spends_whole_tokens() {
        for width in [2, 4, 8, 16, 32] {
            let count = ShardCount::new(width).unwrap();
            let mut statuses = (0..count.get()).map(|id| {
                let mut t = target(vec![Limit::custom("rpm", 65, 1, 60)], Item::new());
                t.shard = count.slot(id).unwrap();
                let mut plan =
                    Plan::build("ns", t, &Amounts::from([("rpm".into(), 0)]), 1000, false).unwrap();
                plan.statuses.pop().unwrap()
            });
            let mut total = statuses.next().unwrap();
            for shard in statuses {
                total.add_shard(shard).unwrap();
            }
            assert_eq!(total.available, 64);
            assert_eq!(total.available_milli, 65_000);
        }
    }

    #[test]
    fn burst_refill_and_debt_are_exact() {
        let rate = Limit::custom("rpm", 10, 3, 2);
        let first = one(rate.clone(), Item::new(), 1000, 10, false);
        assert_eq!(number(&first.next, "b_rpm_fi").unwrap(), 23_000_000);
        let short = one(rate.clone(), first.next.clone(), 1666, 1, false);
        assert!(short.statuses[0].exceeded);
        assert_eq!(short.statuses[0].retry_after_ms, Some(1));
        let paid = one(rate.clone(), first.next, 1667, 1, false);
        assert!(!paid.statuses[0].exceeded);
        assert!(matches!(
            paid.moves["b_rpm_fi"],
            Move::Add {
                min: Some(_),
                max: Some(_),
                ..
            }
        ));
        let debt = one(rate.clone(), paid.next, 1667, 3, true);
        let read = one(rate.clone(), debt.next.clone(), 1667, 1, false);
        assert_eq!(read.statuses[0].available, -3);
        let idle = one(rate.clone(), debt.next, 50000, 10, false);
        assert!(matches!(idle.moves["b_rpm_fi"], Move::Full { .. }));
        assert_eq!(idle.statuses[0].available, 10);
        let impossible = one(rate, idle.next, 100000, 11, false);
        assert!(impossible.statuses[0].exceeded);
        assert_eq!(impossible.statuses[0].retry_after_ms, None);
    }

    #[test]
    fn legacy_conversion_does_not_forgive_debt() {
        let rate = Limit::per_second("rpm", 1);
        let mut row = one(rate.clone(), Item::new(), 5000, 0, false).next;
        row.remove("b_rpm_fi");
        row.insert("b_rpm_tk".into(), n(-2000));
        let upgrade = one(rate, row, 6000, 0, false);
        assert_eq!(upgrade.statuses[0].available, -1);
        assert_eq!(upgrade.next["b_rpm_fi"], n(8_000_000));
        assert!(!upgrade.next.contains_key("b_rpm_tk"));
    }

    #[test]
    fn duration_window_opens_on_use_and_resets_only_once() {
        let quota = Limit::quota("session", 4, 10);
        let first = one(quota.clone(), Item::new(), 123, 4, false);
        let short = one(quota.clone(), first.next.clone(), 10122, 1, false);
        assert_eq!(short.statuses[0].retry_after_ms, Some(1));
        let reopened = one(quota.clone(), first.next, 30200, 3, false);
        assert_eq!(reopened.next["b_session_ws"], n(30200));
        assert_eq!(reopened.next["b_session_wa"], n(30200));
        assert_eq!(reopened.next["vu"], n(40200));
        assert_eq!(reopened.next["b_session_tc"], n(7000));
        let same = one(quota, reopened.next, 30200, 2, false);
        assert_eq!(same.statuses[0].available, 1);
        assert!(same.statuses[0].exceeded);
    }

    #[test]
    fn stale_credit_cannot_be_spent_above_the_paid_allowance() {
        let quota = Limit::quota("session", 4, 60);
        let mut item = one(quota.clone(), Item::new(), 1000, 1, false).next;
        item.insert("b_session_tu".into(), n(2000));
        item.insert("b_session_tk".into(), n(9000));
        item.insert("vu".into(), n(0));
        let next = one(quota, item, 1001, 6, false);
        assert_eq!(next.statuses[0].available, 6);
        assert_eq!(next.next["b_session_tk"], n(0));
        assert!(!next.moves.contains_key("b_session_tk"));
    }

    #[test]
    fn crossing_a_rate_boundary_preserves_the_shared_calendar_reset() {
        let schedule =
            Schedule::new("UTC", [ScheduleEntry::scale("* 1 * * *", 500).unwrap()]).unwrap();
        let rate = Limit::per_minute("rpm", 1000)
            .with_schedule(schedule)
            .unwrap();
        let day = Limit::calendar("day", 10, "0 1 * * *", "UTC").unwrap();
        let initial = Plan::build(
            "ns",
            target(vec![rate.clone(), day], Item::new()),
            &Amounts::from([("rpm".into(), 1), ("day".into(), 8)]),
            1000,
            false,
        )
        .unwrap();
        let warm = one(rate.clone(), initial.next, 1050, 1, false);
        assert_eq!(warm.next["rf"], n(1000));
        assert_eq!(warm.next["xi"], n(1000));
        for settling in [false, true] {
            let edge = one(rate.clone(), warm.next.clone(), 3600000, 1, settling);
            assert_eq!(edge.next["xi"], n(3600000));
            assert_eq!(edge.next["rf"], n(3600000));
            assert_eq!(edge.next["b_day_tk"], n(10000));
            assert_eq!(edge.next["b_day_tc"], n(8000));
            assert_eq!(edge.statuses[0].available, 500);
        }
    }

    #[test]
    fn settlement_does_not_skip_a_pending_legacy_session_rollover() {
        let entry = ScheduleEntry::scale("1 * * * *", 500).unwrap();
        let rate = Limit::per_minute("rpm", 30)
            .with_schedule(Schedule::new("UTC", [entry]).unwrap())
            .unwrap();
        let session = Limit::quota("session", 4, 300);
        let mut old = Plan::build(
            "ns",
            target(vec![rate.clone(), session.clone()], Item::new()),
            &Amounts::from([("rpm".into(), 1), ("session".into(), 2)]),
            1000,
            false,
        )
        .unwrap()
        .next;
        // A fan-out advanced ws while this legacy shard still uses rf as its
        // applied anchor. One token was spent after the counter snapshot.
        old.remove("b_session_wa");
        old.insert("b_session_ws".into(), n(30_000));
        old.insert("b_session_wtc".into(), n(1000));
        let settled = one(rate, old, 60_001, 1, true);
        assert_eq!(settled.next["rf"], n(60_001));
        assert_eq!(settled.next["b_session_wa"], n(1000));
        let admitted = one(session, settled.next, 60_002, 3, false);
        assert_eq!(admitted.statuses[0].available, 3);
        assert_eq!(admitted.next["b_session_tk"], n(0));
        assert_eq!(admitted.next["b_session_wa"], n(30_000));
        assert!(!admitted.next.contains_key("b_session_wtc"));
    }

    #[test]
    fn legacy_quota_grant_is_inferred_without_trimming_undistributed_credit() {
        let quota = Limit::quota("q", 12, 60);
        let mut item = one(quota.clone(), Item::new(), 1000, 0, false).next;
        item.insert("shard_count".into(), n(4));
        item.insert("b_q_tk".into(), n(5500));
        item.remove("b_q_gc");
        let mut shard = target(vec![quota], item);
        shard.shard = ShardCount::new(4).unwrap().root();
        let amounts = Amounts::from([("q".into(), 1)]);
        let result = Plan::build("ns", shard.clone(), &amounts, 1001, false).unwrap();
        assert_eq!(result.next["b_q_gc"], n(2));
        assert_eq!(result.next["b_q_tk"], n(4500));
        shard.item.insert("b_q_tu".into(), n(-1));
        assert!(matches!(
            Plan::build("ns", shard.clone(), &amounts, 1001, false),
            Err(Error::Corrupt(_))
        ));
        shard.item.remove("b_q_tk");
        assert!(matches!(
            Plan::build("ns", shard, &amounts, 1001, true),
            Err(Error::LeaseExpired)
        ));
    }

    #[test]
    fn admissions_preserve_stamps_and_fail_closed_on_parameter_changes() {
        let limit = Limit::per_minute("rpm", 10);
        let amounts = Amounts::from([("rpm".into(), 1)]);
        let mut t = target(vec![limit], Item::new());
        t.bypass = true;
        let bypass = Plan::build("ns", t.clone(), &amounts, 1000, false).unwrap();
        assert_eq!(bypass.next["bypass"], n(61_000));
        assert!(bypass.statuses[0].bypassed);
        t.item = bypass.next;
        t.item.remove("b_wcu_tc");
        let warm = Plan::build("ns", t.clone(), &amounts, 2000, false).unwrap();
        assert_eq!(warm.next["bypass"], n(61_000));
        assert_eq!(warm.next["b_rpm_fi"], t.item["b_rpm_fi"]);
        assert_eq!(warm.next["b_wcu_tc"], n(1000));
        t.item.insert("disabled".into(), Attr::Bool(true));
        assert!(matches!(
            Plan::build("ns", t.clone(), &amounts, 2000, false),
            Err(Error::Disabled(_))
        ));
        t.item.remove("disabled");
        t.item.insert("b_rpm_cp".into(), n(12_000));
        assert!(matches!(
            Plan::build("ns", t, &amounts, 2000, false),
            Err(Error::Unsupported(_))
        ));

        let quota = Limit::quota("q", 4, 10);
        let mut old = one(quota.clone(), Item::new(), 1000, 1, false).next;
        old.insert("b_q_rp".into(), n(2000));
        assert!(matches!(
            Plan::build("ns", target(vec![quota], old), &Amounts::new(), 2000, false),
            Err(Error::Corrupt(field)) if field == "b_q_rp"
        ));
    }

    #[test]
    fn schedules_on_a_composite_bucket_must_share_one_zone() {
        let rate = |name: &str, zone: &str| {
            let entry = ScheduleEntry::scale("0 1 * * *", 500).unwrap();
            Limit::per_minute(name, 10)
                .with_schedule(Schedule::new(zone, [entry]).unwrap())
                .unwrap()
        };
        for other in [
            rate("b", "America/New_York"),
            Limit::calendar("b", 10, "0 1 * * *", "America/New_York").unwrap(),
        ] {
            let t = target(vec![rate("a", "UTC"), other], Item::new());
            assert!(matches!(
                Plan::build("ns", t, &Amounts::new(), 0, false),
                Err(Error::Invalid(_))
            ));
        }
    }

    #[test]
    fn calendar_reset_forgives_debt_and_expires_top_up() {
        let quota = Limit::calendar("day", 3, "0 0 * * *", "UTC")
            .unwrap()
            .soft();
        let mut first = one(quota.clone(), Item::new(), 86399000, 6, false).next;
        assert_eq!(first["b_day_tk"], n(-3000));
        first.insert("b_day_tu".into(), n(1000));
        let second = one(quota.clone(), first, 86400000, 2, false);
        assert_eq!(second.statuses[0].available, 3);
        assert!(!second.next.contains_key("b_day_tu"));
        assert_eq!(second.next["rf"], n(86400000));
        let third = one(quota, second.next, 86400001, 2, false);
        assert_eq!(third.statuses[0].available, 1);
        assert!(!third.statuses[0].exceeded);
    }

    #[test]
    fn config_precedence_and_mixed_units() {
        let req = Request::new("model", [("tokens", 1)]);
        let ks = keys("abc", "test", "model");
        let mut rows = Records::new();
        for i in (0..4).rev() {
            rows.insert(
                ks[i].clone(),
                Item::from([
                    ("l_tokens_cp".into(), n(i as i64 + 1)),
                    ("l_tokens_ra".into(), n(10)),
                    ("l_tokens_rp".into(), n(60)),
                    ("w_session_cp".into(), n(200)),
                    ("w_session_ra".into(), n(0)),
                    ("w_session_rp".into(), n(1)),
                    ("w_session_rsa".into(), n(300)),
                ]),
            );
            let target = Target::resolve("abc", "test", &req, &rows).unwrap();
            let p = Plan::build("abc", target, &req.consume, 1000, false).unwrap();
            assert_eq!(p.next["b_tokens_cp"], n((i as i64 + 1) * 1000));
            assert_eq!(p.next["b_tokens_rp"], n(60000));
            assert_eq!(p.next["b_session_rsa"], n(300));
            assert_eq!(p.next.contains_key("ttl"), i >= 2);
        }
    }

    #[test]
    fn bounds_and_reserved_names_fail_before_io() {
        for key in ["wcu", "a#b", "a/other", ""] {
            assert!(Request::new("model", [(key, 1)]).validate().is_err());
        }
        let max = crate::model::MAX_TOKENS;
        assert!(
            Request::new("model", [("rpm", max + 1)])
                .validate()
                .is_err()
        );
        assert!(Request::new("model", [("rpm", -1)]).validate().is_err());
        let huge = Limit::custom("rpm", max, max, crate::model::MAX_PERIOD);
        let first = one(huge.clone(), Item::new(), 1797479009774, max, false);
        let mut item = first.next;
        item.insert("b_rpm_fi".into(), n(MAX_NUMBER));
        let amounts = Amounts::from([("rpm".into(), 1)]);
        assert!(matches!(
            Plan::build(
                "ns",
                target(vec![huge], item),
                &amounts,
                1797479009774,
                true
            ),
            Err(Error::Overflow)
        ));
    }
}
