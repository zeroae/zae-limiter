//! Normal resizes fit one transaction. Oversized legacy buckets drain in batches.
//! Normal admissions still update just the selected shard.
use crate::{
    Amounts, ClientContext, Error, Result, Window,
    dynamo::{Outcome, Store, backoff},
    fill::Fill,
    partition::QuotaTransfer,
    plan::Plan,
    schema::*,
};
use std::collections::{BTreeMap, HashMap};

// Shared with Python schema.COLLAPSE_FENCE. Old slots must never reopen.
pub(crate) const COLLAPSE_FENCE: i64 = i64::MAX;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Resize {
    pub from_count: usize,
    pub count: usize,
    pub drained: usize,
}
impl Resize {
    pub(crate) fn unchanged(count: usize) -> Self {
        Self {
            from_count: count,
            count,
            drained: 0,
        }
    }
}

impl Store {
    pub async fn legacy_slot(&self, mut root: Target, id: usize) -> Result<Target> {
        let width = root.shard.count();
        if id != 0 {
            root.shard = width.slot(id)?;
            let key = root.key(&self.ns);
            let row = self
                .read([key.clone()])
                .await?
                .remove(&key)
                .ok_or(Error::Contended)?;
            if count(&row)? != width || optional(&row, "sgen")?.unwrap_or(0) != root.generation {
                return Err(Error::Contended);
            }
            root.item = row;
        }
        Ok(root)
    }

    /// Resolve missing shard zero through GSI3, then read the actual balances
    /// strongly. No slot beyond the current root's generation may be recreated.
    pub async fn shards(&self, mut root: Target) -> Result<Vec<Target>> {
        if root.item.is_empty() {
            let keys = self.discover(&root).await?;
            if keys.is_empty() {
                return Ok(vec![root]);
            }
            let discovered = self.read(keys).await?;
            if let Some(row) = discovered.get(&root.key(&self.ns)) {
                root.item = row.clone();
                root.shard = count(row)?.root();
                root.generation = optional(row, "sgen")?.unwrap_or(0);
            } else {
                for row in discovered.values() {
                    let id = string(row, "PK")
                        .and_then(|k| k.rsplit('#').next()?.parse::<usize>().ok())
                        .ok_or_else(|| Error::Corrupt("shard PK".into()))?;
                    if id >= ShardCount::MAX.get() {
                        return Err(Error::Unsupported("legacy over-sharded bucket".into()));
                    }
                    let inferred = ShardCount::new((id + 1).next_power_of_two() as i64)?;
                    root.shard = root.shard.count().max(count(row)?).max(inferred).root();
                    root.generation = root.generation.max(optional(row, "sgen")?.unwrap_or(0));
                }
            }
        }
        let width = root.shard.count();
        if width == ShardCount::ONE {
            return Ok(vec![root]);
        }
        let mut rows = self
            .read((0..width.get()).map(|id| shard_key(&self.ns, &root.entity, &root.resource, id)))
            .await?;
        let mut result = Vec::with_capacity(width.get());
        for id in 0..width.get() {
            let mut t = root.clone();
            t.shard = width.slot(id)?;
            t.item = rows.remove(&t.key(&self.ns)).unwrap_or_default();
            if !t.item.is_empty() {
                if optional(&t.item, "sgen")?.unwrap_or(0) != root.generation
                    || (id == 0 && count(&t.item)? != width)
                    || count(&t.item)? > width
                {
                    return Err(Error::Contended);
                }
            } else {
                t.empty_rates = true;
            }
            result.push(t);
        }
        Ok(result)
    }

    /// Normalize legacy counts and session anchors as one guarded move.
    /// Only an admission may distribute existing credit to a missing slot.
    pub async fn ready(
        &self,
        mut shards: Vec<Target>,
        now: i64,
        write: bool,
    ) -> Result<Vec<Target>> {
        if shards.len() == 1 || !needs_repair(&shards, now)? {
            return Ok(shards);
        }
        // A quota-only doubling publishes the count before the new rows
        // exist. Keep the old allowances in place until a missing slot is
        // actually drawn. An expired session still needs its normal fan-out.
        if write
            && !shards[0].item.is_empty()
            && shards.iter().any(|t| t.item.is_empty())
            && shards[0]
                .limits
                .values()
                .all(|l| !matches!(l.window, Window::Rate { .. }))
            && !needs_repair(shards.iter().filter(|t| !t.item.is_empty()), now)?
        {
            return Ok(shards);
        }
        if !write {
            // A read reports the slots as they stand. Simulating a transfer
            // from a live donor can strand a whole token in two fractions.
            shards.retain(|t| !t.item.is_empty());
            if shards.is_empty() {
                return Err(Error::Contended);
            }
        }
        let mut plans = materialize(&self.ns, &shards, now, false)?;
        // Publish the new anchor on all live siblings. Each shard applies
        // its own grant under its next debit, just like Python's fan-out.
        // wtc preserves spends racing the application of a pending window.
        for plan in &mut plans {
            let old = &plan.target.item;
            for (name, limit) in &plan.target.limits {
                let ws = format!("b_{name}_ws");
                let tk = format!("b_{name}_tk");
                if !matches!(limit.window, Window::After(_))
                    || !old.contains_key(&tk)
                    || old.get(&ws) == plan.next.get(&ws)
                {
                    continue;
                }
                let wa = format!("b_{name}_wa");
                let applied = optional(old, &wa)?.or(optional(old, &ws)?).unwrap_or(0);
                plan.next.insert(wa, n(applied));
                let tc = old
                    .get(&format!("b_{name}_tc"))
                    .cloned()
                    .unwrap_or_else(|| n(0));
                plan.next.insert(format!("b_{name}_wtc"), tc);
                for suffix in ["tk", "tu", "gc"] {
                    let attr = format!("b_{name}_{suffix}");
                    if let Some(value) = old.get(&attr) {
                        plan.next.insert(attr, value.clone());
                    } else {
                        plan.next.remove(&attr);
                    }
                }
                plan.next.insert("vu".into(), n(0));
            }
        }
        if write && matches!(self.write(&plans).await?, Outcome::Conflict(_)) {
            return Err(Error::Contended);
        }
        Ok(plans
            .into_iter()
            .map(|p| Target {
                item: p.next,
                ..p.target
            })
            .collect())
    }

    pub async fn resize(
        &self,
        root: Target,
        collapse: bool,
        context: &dyn ClientContext,
    ) -> Result<Resize> {
        let width = root.shard.count();
        if root.item.contains_key("drain_count") || width > ShardCount::MAX {
            if !collapse {
                return Ok(Resize::unchanged(width.get()));
            }
            return self.collapse_legacy(root, context).await;
        }
        let mut shards = self.shards(root).await?;
        let count = shards.len();
        if shards.iter().all(|t| t.item.is_empty()) {
            return Err(Error::Invalid("bucket does not exist".into()));
        }
        if (collapse && count == 1) || (!collapse && count >= ShardCount::MAX.get()) {
            return Ok(Resize::unchanged(count));
        }
        let now = context.now_ms()?;
        let deadline = now.checked_add(2000).ok_or(Error::Overflow)?;
        if matches!(
            self.mark(&shards, now, deadline).await?,
            Outcome::Conflict(_)
        ) {
            return Err(Error::Contended);
        }
        let result = self
            .resize_marked(&mut shards, deadline, collapse, context)
            .await;
        if result.is_err() {
            // Preserve the original failure. Expiry is the fallback if the
            // cleanup itself fails or the caller cancels the future.
            let _ = self.unmark(&shards, deadline).await;
        }
        result.map(|new_count| Resize {
            from_count: count,
            count: new_count,
            drained: if collapse {
                shards[1..].iter().filter(|t| !t.item.is_empty()).count()
            } else {
                0
            },
        })
    }

    // A legacy bucket cannot fit in one transaction. Publish the smaller
    // width once, then pair each credit with the deletion of its exact source
    // images. The flip instant and old width survive interruption. A retry
    // skips already deleted rows, even after an ambiguous network failure.
    async fn collapse_legacy(
        &self,
        mut root: Target,
        context: &dyn ClientContext,
    ) -> Result<Resize> {
        let (width, at) = if let Some(old) = optional(&root.item, "drain_count")? {
            let width = ShardCount::new(old)?;
            if width <= ShardCount::MAX || root.shard.count() != ShardCount::ONE {
                return Err(Error::Corrupt("inconsistent pending collapse".into()));
            }
            (width, int(&root.item, "drain_at")?)
        } else {
            let width = root.shard.count();
            let mut plan = legacy_flip(&self.ns, &root, context.now_ms()?)?;
            self.fence_and_flip(&mut plan, context.now_ms()?).await?;
            root.item = plan.next;
            let at = int(&root.item, "drain_at")?;
            root.shard = ShardCount::ONE.root();
            root.generation = int(&root.item, "sgen")?;
            (width, at)
        };
        let limits = decode_limits(&root.item, true)?;
        let expressed = int(&root.item, "xi")?;
        let mut drained = 0;
        const BATCH: usize = 64;
        for start in (1..width.get()).step_by(BATCH) {
            let end = (start + BATCH).min(width.get());
            for attempt in 0..24 {
                if attempt != 0 {
                    backoff(attempt).await;
                }
                let keys =
                    (start..end).map(|id| shard_key(&self.ns, &root.entity, &root.resource, id));
                let mut rows = self.read(keys).await?;
                let mut others = Vec::new();
                let mut totals = HashMap::<String, i128>::new();
                for id in start..end {
                    let mut t = root.clone();
                    t.shard = width.slot(id)?;
                    let Some(row) = rows.remove(&t.key(&self.ns)) else {
                        continue;
                    };
                    if optional(&row, "sgen")?.unwrap_or(0) >= root.generation {
                        return Err(Error::Contended);
                    }
                    if let Some(until) = optional(&row, "rx")?
                        && until != COLLAPSE_FENCE
                        && until > context.now_ms()?
                    {
                        return Err(Error::Contended);
                    }
                    let old_width = count(&row)?;
                    // Project each source under its own parameters. A stale
                    // slot can predate a fan-out or a schedule change while
                    // a previous drain was interrupted.
                    for (name, old_limit) in decode_limits(&row, true)? {
                        if !matches!(old_limit.window, Window::Rate { .. }) {
                            continue;
                        }
                        let limit = limits
                            .get(&name)
                            .filter(|l| matches!(l.window, Window::Rate { .. }))
                            .ok_or_else(|| {
                                Error::Unsupported(format!("missing root rate {name}"))
                            })?;
                        let (fill, _) = Fill::project(&old_limit, &row, old_width, at, true)?;
                        let params = limit.effective(expressed)?;
                        // A narrower source can hold more than one share at
                        // the old root width. Convert units without capping
                        // credit until it reaches the width-one destination.
                        let credit = fill.balance_in_units(at, params.rp * width.divisor())?;
                        let amount = totals.entry(name).or_default();
                        *amount = amount.checked_add(credit).ok_or(Error::Overflow)?;
                    }
                    t.item = row;
                    others.push(t);
                }
                let last = end == width.get();
                if others.is_empty() && !last {
                    break;
                }
                for total in totals.values_mut() {
                    *total = total.div_euclid(width.divisor());
                }
                match self.drain(&root, &others, totals, last).await? {
                    Outcome::Applied(_) => {
                        drained += others.len();
                        break;
                    }
                    Outcome::Conflict(_) if attempt < 23 => continue,
                    Outcome::Conflict(_) => return Err(Error::Contended),
                }
            }
        }
        Ok(Resize {
            from_count: width.get(),
            count: 1,
            drained,
        })
    }

    async fn resize_marked(
        &self,
        held: &mut [Target],
        deadline: i64,
        collapse: bool,
        context: &dyn ClientContext,
    ) -> Result<usize> {
        let count = held.len();
        // Refresh every image *after* the marker landed, including owner and
        // policy stamps which can change even while the marker is live.
        let mut rows = self.read(held.iter().map(|t| t.key(&self.ns))).await?;
        let mut at = context.now_ms()?;
        for t in held.iter_mut() {
            let next = rows.remove(&t.key(&self.ns)).unwrap_or_default();
            if t.item.is_empty() != next.is_empty()
                || t.item.get("shard_count") != next.get("shard_count")
                || t.item.get("sgen") != next.get("sgen")
                || (!next.is_empty() && optional(&next, "rx")? != Some(deadline))
            {
                return Err(Error::Contended);
            }
            at = at
                .max(optional(&next, "xi")?.unwrap_or(0))
                .max(optional(&next, "rf")?.unwrap_or(0));
            t.item = next;
        }
        let mut plans = materialize(&self.ns, held, at, true)?;
        if context.now_ms()? >= deadline {
            return Err(Error::Contended);
        }
        let outcome = if collapse {
            fold(&mut plans, at)?;
            self.collapse(&plans[0], &held[1..]).await?
        } else {
            split(&self.ns, &mut plans, at)?;
            self.write(&plans).await?
        };
        match outcome {
            Outcome::Applied(_) => Ok(if collapse { 1 } else { count * 2 }),
            Outcome::Conflict(_) => Err(Error::Contended),
        }
    }
}

/// Plan the donor transfer and the first debit as a single DynamoDB write.
/// Untouched slots keep their coverage and incur no creation or debit.
pub(crate) fn seed_quota(
    ns: &str,
    shards: &[Target],
    selected: &Target,
    amounts: &Amounts,
    now: i64,
) -> Result<(Plan, Vec<Plan>)> {
    let mut live: Vec<_> = shards
        .iter()
        .filter(|t| !t.item.is_empty())
        .cloned()
        .collect();
    live.push(selected.clone());
    let mut donors = materialize(ns, &live, now, false)?;
    let mut seed = donors.pop().ok_or(Error::Contended)?;
    let projected = Target {
        item: seed.next,
        ..selected.clone()
    };
    let debit = Plan::build(ns, projected, amounts, now, false)?;
    // The new slot is still a conditional Put. Its prior balance only
    // existed in the transfer plan, so no relative update can target it.
    seed.next = debit.next;
    seed.statuses = debit.statuses;
    seed.wcu_short = debit.wcu_short;
    Ok((seed, donors))
}

fn needs_repair<'a>(shards: impl IntoIterator<Item = &'a Target>, now: i64) -> Result<bool> {
    let mut starts = BTreeMap::new();
    for t in shards {
        if t.item.is_empty() || count(&t.item)? != t.shard.count() {
            return Ok(true);
        }
        for (name, limit) in &t.limits {
            if matches!(limit.window, Window::Rate { .. }) {
                continue;
            }
            if !t.item.contains_key(&format!("b_{name}_tk")) {
                return Ok(true);
            }
            if let Window::After(seconds) = limit.window {
                let Some(ws) = optional(&t.item, &format!("b_{name}_ws"))? else {
                    return Ok(true);
                };
                if ws.saturating_add(seconds * 1000) <= now
                    || starts.insert(name, ws).is_some_and(|old| old != ws)
                {
                    return Ok(true);
                }
            }
        }
    }
    Ok(false)
}

// All readers of a session join its newest live anchor. On rollover every
// shard receives only its current share. A pending Python fan-out's wtc
// snapshot accounts for writes between the fan-out and the materialization.
fn materialize(ns: &str, shards: &[Target], now: i64, marked: bool) -> Result<Vec<Plan>> {
    let mut limits = shards[0].limits.clone();
    for t in shards {
        for (name, l) in decode_limits(&t.item, true)? {
            limits.entry(name).or_insert(l);
        }
    }
    let mut anchors = BTreeMap::new();
    for (name, l) in &limits {
        if let Window::After(seconds) = l.window {
            let mut latest = 0;
            for t in shards {
                latest = latest.max(optional(&t.item, &format!("b_{name}_ws"))?.unwrap_or(0));
            }
            if latest.saturating_add(seconds * 1000) <= now {
                latest = now;
            }
            anchors.insert(name, latest);
        }
    }
    let mut plans = Vec::new();
    for t in shards {
        let mut work = t.clone();
        work.limits = limits.clone();
        let old = &mut work.item;
        if !old.is_empty() {
            if marked {
                old.remove("rx");
            }
            let before = count(old)?;
            for (name, l) in &limits {
                if let Some(&start) = anchors.get(name) {
                    let ws = format!("b_{name}_ws");
                    if optional(old, &ws)? != Some(start) {
                        old.insert(ws, n(start));
                        old.insert(format!("b_{name}_wa"), n(start - 1));
                        old.remove(&format!("b_{name}_wtc"));
                    }
                }
                if !matches!(l.window, Window::Rate { .. }) {
                    let tk = format!("b_{name}_tk");
                    let gc = format!("b_{name}_gc");
                    if old.contains_key(&tk) && !old.contains_key(&gc) {
                        let grant = before.legacy_grant(l.effective(now)?.cp, number(old, &tk)?);
                        old.insert(gc, n(grant.divisor()));
                    }
                } else if before != t.shard.count() && old.contains_key(&format!("b_{name}_cp")) {
                    let (mut fill, _) = Fill::project(l, &t.item, before, now, false)?;
                    fill.rebase(fill.params, t.shard.count(), now)?;
                    old.insert(format!("b_{name}_fi"), n(fill.z));
                    old.remove(&format!("b_{name}_tk"));
                    old.insert("xi".into(), n(now));
                }
            }
            old.insert("shard_count".into(), n(t.shard.count().divisor()));
            old.insert("sgen".into(), n(t.generation));
        }
        let mut plan = Plan::build(ns, work, &Amounts::new(), now, false)?;
        for (name, &start) in &anchors {
            plan.next.insert(format!("b_{name}_ws"), n(start));
            plan.next.insert(format!("b_{name}_wa"), n(start));
            if let Window::After(seconds) = limits[*name].window {
                let end = start.checked_add(seconds * 1000).ok_or(Error::Overflow)?;
                let vu = optional(&plan.next, "vu")?.unwrap_or(end).min(end);
                plan.next.insert("vu".into(), n(vu));
            }
        }
        plan.target = t.clone();
        plan.moves.clear();
        plan.names = limits.keys().cloned().collect();
        plans.push(plan);
    }

    // A coarser current grant covers all slots congruent to its ID modulo
    // gc. Transfer from the closest donor. Every donor and recipient is
    // pinned in the same transaction, including zero-balance donors.
    for (name, limit) in &limits {
        if matches!(limit.window, Window::Rate { .. }) {
            continue;
        }
        let tk = format!("b_{name}_tk");
        let gc = format!("b_{name}_gc");
        for id in 0..plans.len() {
            if shards[id].item.contains_key(&tk) {
                continue;
            }
            let mut best = None;
            for (i, donor) in plans.iter().enumerate() {
                if i == id || !shards[i].item.contains_key(&tk) {
                    continue;
                }
                let slot = donor.target.shard;
                let grant = slot.count().grant(int(&donor.next, &gc)?)?;
                if slot.covers(shards[id].shard, grant) && best.is_none_or(|(g, _)| grant > g) {
                    best = Some((grant, i));
                }
            }
            if let Some((_, donor)) = best {
                let balance = number(&plans[donor].next, &tk)?;
                let transfer = QuotaTransfer::new(balance, number(&plans[id].next, &tk)?)?;
                plans[donor].next.insert(tk.clone(), n(transfer.remaining));
                plans[id].next.insert(tk.clone(), n(transfer.moved));
            }
        }
    }
    // A legacy donor's inferred grant is a local calculation. A sibling
    // repair must not migrate that donor or change how Python reads it.
    if !marked {
        for plan in &mut plans {
            for name in limits.keys() {
                let gc = format!("b_{name}_gc");
                if plan.target.item.contains_key(&format!("b_{name}_tk"))
                    && !plan.target.item.contains_key(&gc)
                {
                    plan.next.remove(&gc);
                }
            }
        }
    }
    Ok(plans)
}

fn split(ns: &str, plans: &mut Vec<Plan>, now: i64) -> Result<()> {
    let old = plans.len();
    for id in 0..old {
        let parent = &mut plans[id];
        let mut child = parent.target.clone();
        child.shard = parent.target.shard.split_off()?;
        child.item.clear();
        let mut row = parent.next.clone();
        for (k, v) in child.create(ns, now) {
            if k == "PK" || k.starts_with("GSI") || k == "shard_count" {
                row.insert(k, v);
            }
        }
        for (name, l) in decode_limits(&parent.next, true)? {
            if matches!(l.window, Window::Rate { .. }) {
                let (fill, _) =
                    Fill::project(&l, &parent.next, parent.target.shard.count(), now, false)?;
                let (left, right) = fill.split(now)?;
                parent.next.insert(format!("b_{name}_fi"), n(left.z));
                row.insert(format!("b_{name}_fi"), n(right.z));
            } else {
                let tk = format!("b_{name}_tk");
                let balance = number(&parent.next, &tk)?;
                let transfer =
                    QuotaTransfer::new(balance, child.shard.count().share(l.effective(now)?.cp))?;
                parent.next.insert(tk.clone(), n(transfer.remaining));
                row.insert(tk, n(transfer.moved));
                row.insert(format!("b_{name}_gc"), n(child.shard.count().divisor()));
                row.remove(&format!("b_{name}_tu"));
                row.remove(&format!("b_{name}_wtc"));
            }
            row.insert(format!("b_{name}_tc"), n(0));
        }
        parent
            .next
            .insert("shard_count".into(), n(child.shard.count().divisor()));
        parent.next.insert("rf".into(), n(now));
        row.insert("rf".into(), n(now));
        parent.next.insert("xi".into(), n(now));
        row.insert("xi".into(), n(now));
        row.insert("b_wcu_cp".into(), n(1_000_000));
        row.insert("b_wcu_ra".into(), n(1_000_000));
        row.insert("b_wcu_rp".into(), n(1000));
        row.insert("b_wcu_fi".into(), n(i128::from(now) * 1_000_000));
        row.insert("b_wcu_tc".into(), n(0));
        plans.push(Plan {
            target: child,
            next: row,
            moves: HashMap::new(),
            names: Vec::new(),
            check_owner: true,
            wcu_short: false,
            statuses: Vec::new(),
        });
    }
    Ok(())
}

pub(crate) fn legacy_flip(ns: &str, root: &Target, now: i64) -> Result<Plan> {
    let at = now
        .max(int(&root.item, "rf")?)
        .max(optional(&root.item, "xi")?.unwrap_or(0));
    let held = optional(&root.item, "rx")? == Some(COLLAPSE_FENCE);
    let mut plans = materialize(ns, std::slice::from_ref(root), at, held)?;
    fold(&mut plans, at)?;
    let mut plan = plans.remove(0);
    plan.next
        .insert("drain_count".into(), n(root.shard.count().divisor()));
    plan.next.insert("drain_at".into(), n(at));
    Ok(plan)
}

// Operator collapse resets quotas, folds all debt and credit at the same
// instant and changes generation. At the supported counts it fits one commit.
fn fold(plans: &mut [Plan], now: i64) -> Result<()> {
    let count = plans[0].target.shard.count();
    let mut row = plans[0].next.clone();
    for (name, l) in decode_limits(&row, true)? {
        if matches!(l.window, Window::Rate { .. }) {
            let mut total = 0i128;
            for p in plans.iter() {
                let (fill, _) = Fill::project(&l, &p.next, count, now, false)?;
                total = total
                    .checked_add(fill.balance(now)?)
                    .ok_or(Error::Overflow)?;
            }
            let mut fill = Fill {
                z: 0,
                params: l.effective(now)?,
                shards: ShardCount::ONE,
            };
            fill.set_balance(total.div_euclid(count.divisor()), now)?;
            row.insert(format!("b_{name}_fi"), n(fill.z));
        } else {
            row.insert(format!("b_{name}_tk"), n(l.effective(now)?.cp));
            row.insert(format!("b_{name}_gc"), n(1));
            row.remove(&format!("b_{name}_tu"));
            row.remove(&format!("b_{name}_wtc"));
            match l.window {
                Window::After(_) => {
                    row.insert(format!("b_{name}_ws"), n(now));
                    row.insert(format!("b_{name}_wa"), n(now));
                }
                Window::Calendar { .. } => {
                    let rn = format!("b_{name}_rn");
                    let reset = optional(&row, &rn)?
                        .unwrap_or(0)
                        .checked_add(1)
                        .ok_or(Error::Overflow)?;
                    row.insert(rn, n(reset));
                }
                _ => unreachable!(),
            }
        }
    }
    let generation = plans[0]
        .target
        .generation
        .checked_add(1)
        .ok_or(Error::Overflow)?
        .max(now);
    row.insert("sgen".into(), n(generation));
    row.insert("collapsed_from".into(), n(plans[0].target.generation));
    row.insert("shard_count".into(), n(1));
    row.insert("xi".into(), n(now));
    row.insert("rf".into(), n(now));
    row.insert("vu".into(), n(0));
    row.insert("b_wcu_fi".into(), n(i128::from(now) * 1_000_000));
    plans[0].next = row;
    Ok(())
}
