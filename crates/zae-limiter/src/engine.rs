use std::{
    collections::HashSet,
    num::NonZeroUsize,
    sync::{Arc, Mutex},
    time::{Instant, SystemTime, UNIX_EPOCH},
};

use aws_sdk_dynamodb::Client;
use lru::LruCache;

use crate::{
    Error, Lease, Request, Result, Status,
    dynamo::{Outcome, Store, backend, backoff},
    model::validate_entity,
    plan::Plan,
    schema::*,
    shards::COLLAPSE_FENCE,
};

pub(crate) fn now_ms() -> Result<i64> {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(backend)?
        .as_millis()
        .try_into()
        .map_err(|_| Error::Overflow)
}

/// Optional host inputs. The default uses the system clock and uniform draws.
/// Embedders can share their repository's clock, shard hints and WCU telemetry.
pub trait ClientContext: Send + Sync {
    /// An unreleased deployment matching this exact build supports its features.
    fn reader_version(&self) -> &str {
        env!("CARGO_PKG_VERSION")
    }
    fn now_ms(&self) -> Result<i64> {
        now_ms()
    }
    fn select_shard(
        &self,
        _entity: &str,
        _resource: &str,
        count: usize,
        _generation: i64,
        _owner: (bool, Option<&str>),
    ) -> Result<usize> {
        Ok(uuid::Uuid::new_v4().as_u128() as usize % count)
    }
    fn wcu_hot(&self, _entity: &str, _resource: &str, _shard: usize, _tc: i128) -> Result<bool> {
        Ok(false)
    }
}

struct DefaultContext;
impl ClientContext for DefaultContext {}

#[derive(Clone)]
struct Image {
    shards: Vec<Target>,
    cached_at: Instant,
    valid_until: i64,
}

enum Attempt {
    Applied(Vec<Plan>),
    // Keep the observed roots for contention diagnostics. A rejected write
    // already has its attempted statuses, but a cold read may fail before it
    // can even choose a slot.
    Inconsistent(Vec<Target>),
}

impl Image {
    fn valid(&self, now: i64) -> bool {
        // Policy deadlines use the bucket clock. Cache age must survive
        // clock corrections (and a virtual clock advancing in tests).
        now < self.valid_until && self.cached_at.elapsed().as_secs() < 60
    }
}

/// Cloneable client bound to one table and one opaque namespace ID.
#[derive(Clone)]
pub struct RateLimiter {
    pub(crate) context: Arc<dyn ClientContext>,
    speculative_writes: bool,
    pub(crate) store: Arc<Store>,
    anchors: Arc<Mutex<LruCache<Key, (i128, Instant)>>>,
    images: Arc<Mutex<LruCache<Key, Image>>>,
}

impl RateLimiter {
    /// Use a resolved namespace ID, e.g. Python's repository.namespace_id.
    pub fn new(
        client: Client,
        table: impl Into<String>,
        namespace_id: impl Into<String>,
    ) -> Result<Self> {
        let ns = namespace_id.into();
        if ns.is_empty() || ns == "_" || ns.contains(['#', '/']) {
            return Err(Error::Invalid("invalid namespace ID".into()));
        }
        Ok(Self {
            context: Arc::new(DefaultContext),
            speculative_writes: true,
            store: Arc::new(Store {
                client,
                table: table.into(),
                ns,
            }),
            anchors: Arc::new(Mutex::new(LruCache::new(NonZeroUsize::new(1024).unwrap()))),
            images: Arc::new(Mutex::new(LruCache::new(NonZeroUsize::new(1024).unwrap()))),
        })
    }

    pub fn with_context(mut self, context: impl ClientContext + 'static) -> Self {
        self.context = Arc::new(context);
        self
    }

    /// Disable cached predictions to strongly read and pin each balance.
    pub fn with_speculative_writes(mut self, enabled: bool) -> Self {
        self.speculative_writes = enabled;
        self
    }

    /// Look up a namespace by name in a provisioned table. Never creates infrastructure.
    pub async fn connect(
        client: Client,
        table: impl Into<String>,
        namespace: &str,
    ) -> Result<Self> {
        let table = table.into();
        let reply = client
            .get_item()
            .table_name(&table)
            .consistent_read(true)
            .key("PK", s("_/SYSTEM#"))
            .key("SK", s(format!("#NAMESPACE#{namespace}")))
            .send()
            .await
            .map_err(|e| backend(e.into_service_error()))?;
        let item = reply.item.unwrap_or_default();
        if matches!(string(&item, "status"), Some("deleted" | "purging")) {
            return Err(Error::Invalid("inactive namespace".into()));
        }
        let id = string(&item, "namespace_id")
            .ok_or_else(|| Error::Invalid(format!("unknown namespace {namespace}")))?;
        Self::new(client, table, id)
    }

    /// Reserve capacity immediately. Dropping a lease leaves its committed charges in place.
    pub async fn acquire(&self, entity: &str, request: Request) -> Result<Lease> {
        self.acquire_many(entity, vec![request]).await
    }

    /// Admit every resource and applicable parent in one DynamoDB transaction.
    pub async fn acquire_many(&self, entity: &str, requests: Vec<Request>) -> Result<Lease> {
        let plans = self.execute(entity, &requests).await?;
        Ok(Lease::new(self.clone(), entity, requests, plans))
    }

    /// Strongly read current balances without creating buckets, reserving tokens or opening a window.
    pub async fn check(&self, entity: &str, request: Request) -> Result<Vec<Status>> {
        validate_entity(entity)?;
        request.validate()?;
        let now = self.context.now_ms()?;
        let mut statuses = Vec::new();
        for root in self.resolve(entity, std::slice::from_ref(&request)).await? {
            let mut amounts = charges(&root, entity, &request)?;
            for name in root.limits.keys() {
                amounts.entry(name.clone()).or_default();
            }
            let shards = self.store.shards(root).await?;
            let shards = self.store.ready(shards, now, false).await?;
            let mut totals = std::collections::BTreeMap::<String, Status>::new();
            for shard in shards {
                let plan = Plan::build(&self.store.ns, shard, &amounts, now, false)?;
                for status in plan.statuses {
                    if let Some(total) = totals.get_mut(&status.limit.name) {
                        total.add_shard(status)?;
                    } else {
                        totals.insert(status.limit.name.clone(), status);
                    }
                }
            }
            statuses.extend(totals.into_values());
        }
        Ok(statuses)
    }

    /// Double a bucket's shard count (up to 32), conserving existing balances.
    pub async fn raise_shards(&self, entity: &str, resource: &str) -> Result<usize> {
        self.raise_shards_from(entity, resource, None).await
    }

    /// Do not double again if another writer already changed the observed width.
    pub async fn raise_shards_from(
        &self,
        entity: &str,
        resource: &str,
        expected: Option<usize>,
    ) -> Result<usize> {
        Ok(self.resize(entity, resource, false, expected).await?.count)
    }

    /// Return to one shard. Resets quotas and preserves aggregate rate balances.
    pub async fn collapse_shards(&self, entity: &str, resource: &str) -> Result<usize> {
        Ok(self.collapse_details(entity, resource).await?.count)
    }

    /// Report the original width and the number of rows actually removed.
    pub async fn collapse_details(&self, entity: &str, resource: &str) -> Result<crate::Resize> {
        self.resize(entity, resource, true, None).await
    }

    async fn resize(
        &self,
        entity: &str,
        resource: &str,
        collapse: bool,
        expected: Option<usize>,
    ) -> Result<crate::Resize> {
        validate_entity(entity)?;
        let mut req = Request::new(resource, crate::Amounts::new());
        req.validate()?;
        let ns = &self.store.ns;
        let keys = keys(ns, entity, resource);
        let rows = self
            .store
            .read(keys.iter().cloned().chain([version_key()]))
            .await?;
        check_version(&rows, &[])?;
        if collapse {
            check_collapse_version(&rows, self.context.reader_version())?;
            if !rows.contains_key(&keys[5]) {
                return Ok(crate::Resize::unchanged(0));
            }
        }
        // Explicit definitions need not have a configuration record. In
        // that case the bucket itself carries the authoritative parameters.
        let root = match Target::resolve(ns, entity, &req, &rows) {
            Err(Error::Invalid(_)) => {
                let row = rows
                    .get(&keys[5])
                    .ok_or_else(|| Error::Invalid("bucket does not exist".into()))?;
                req.limits = Some(decode_limits(row, true)?.into_values().collect());
                let mut t = Target::resolve(ns, entity, &req, &rows)?;
                t.permanent = !row.contains_key("ttl");
                t
            }
            result => result?,
        };
        self.forget(entity, resource);
        if expected.is_some_and(|old| old != root.shard.count().get()) {
            return Ok(crate::Resize::unchanged(root.shard.count().get()));
        }
        self.store
            .resize(root, collapse, self.context.as_ref())
            .await
    }

    pub(crate) fn forget(&self, entity: &str, resource: &str) {
        self.images
            .lock()
            .unwrap()
            .pop(&bucket_key(&self.store.ns, entity, resource));
    }

    /// A refund can make an exhausted shard spendable again. Reuse ALL_NEW
    /// only for the same policy and generation, without extending cache age.
    pub(crate) fn remember_refund(&self, target: &Target, item: Item) {
        let key = bucket_key(&self.store.ns, &target.entity, &target.resource);
        let mut cache = self.images.lock().unwrap();
        let Some(image) = cache.get_mut(&key) else {
            return;
        };
        if let Some(slot) = image.shards.get_mut(target.shard.id())
            && reusable_image(&slot.item, &item, &slot.item)
        {
            slot.item = item;
        } else {
            cache.pop(&key);
        }
    }

    fn cached(&self, entity: &str, req: &Request, now: i64) -> Option<Image> {
        let mut cache = self.images.lock().unwrap();
        let entry = cache.get(&bucket_key(&self.store.ns, entity, &req.resource))?;
        let t = &entry.shards[0];
        if !entry.valid(now)
            || t.cascade
            || t.explicit != req.limits.is_some()
            || req.limits.as_ref().is_some_and(|ls| {
                ls.len() != t.limits.len() || ls.iter().any(|l| t.limits.get(&l.name) != Some(l))
            })
            || req.consume.keys().any(|k| !t.limits.contains_key(k))
        {
            return None;
        }
        Some(entry.clone())
    }

    fn remember(&self, mut image: Image) {
        let root = &image.shards[0];
        if root.cascade || image.shards.iter().any(|s| s.item.is_empty()) {
            return;
        }
        for shard in &image.shards {
            for (k, v) in &shard.item {
                if k == "vu" || k == "bypass" || k.ends_with("_soft") {
                    let Ok(raw) = v.as_n() else {
                        return;
                    };
                    image.valid_until = image.valid_until.min(raw.parse().unwrap_or(0));
                }
            }
        }
        let key = bucket_key(&self.store.ns, &root.entity, &root.resource);
        self.images.lock().unwrap().put(key, image);
    }

    // Clock skew can make even a quiet shard's fill instant look exhausted.
    // Confirm pressure against this process's own monotonic clock.
    fn hot(&self, shard: &Target) -> Result<bool> {
        if !shard.item.contains_key("b_wcu_fi") {
            return Ok(shard.item.contains_key("b_wcu_tk"));
        }
        let tc = optional(&shard.item, "b_wcu_tc")?.unwrap_or(0) as i128;
        let mut anchors = self.anchors.lock().unwrap();
        let key = shard.key(&self.store.ns);
        if let Some(&(previous, then)) = anchors.get(&key) {
            let elapsed = then.elapsed().as_millis() as i128;
            if elapsed <= 2000 && tc >= previous {
                return Ok(elapsed >= 250 && tc - previous >= 500 * elapsed);
            }
        }
        anchors.put(key, (tc, Instant::now()));
        Ok(false)
    }

    async fn resolve(&self, entity: &str, requests: &[Request]) -> Result<Vec<Target>> {
        let ns = &self.store.ns;
        let rows = self
            .store
            .read(
                requests
                    .iter()
                    .flat_map(|r| keys(ns, entity, &r.resource))
                    .chain([version_key()]),
            )
            .await?;
        check_version(&rows, requests)?;
        let mut targets = Vec::new();
        let mut parents = Vec::new();
        for req in requests {
            let target = Target::resolve(ns, entity, req, &rows)?;
            if let Some(parent) = target.parent() {
                validate_entity(parent)?;
                if parent == entity {
                    return Err(Error::Corrupt("entity is its own parent".into()));
                }
                parents.push((parent.to_owned(), req));
            }
            targets.push(target);
        }
        if !parents.is_empty() {
            let rows = self
                .store
                .read(parents.iter().flat_map(|(p, r)| keys(ns, p, &r.resource)))
                .await?;
            for (parent, req) in parents {
                targets.push(Target::resolve(ns, &parent, req, &rows)?);
            }
        }
        Ok(targets)
    }

    pub(crate) async fn execute(&self, entity: &str, requests: &[Request]) -> Result<Vec<Plan>> {
        validate_entity(entity)?;
        let mut resources = HashSet::new();
        if !(1..=16).contains(&requests.len()) {
            return Err(Error::Invalid("expected 1..=16 resources".into()));
        }
        for req in requests {
            req.validate()?;
            if req.consume.is_empty() {
                return Err(Error::Invalid("empty consumption".into()));
            }
            if !resources.insert(&req.resource) {
                return Err(Error::Invalid("duplicate resource".into()));
            }
        }
        let mut hint = if self.speculative_writes && requests.len() == 1 {
            self.cached(entity, &requests[0], self.context.now_ms()?)
        } else {
            None
        };
        let mut raised = HashSet::new();
        let mut last = Error::Contended;
        let mut observed = None;
        for attempt in 0..24 {
            match self.attempt(entity, requests, &mut hint, &mut raised).await {
                Ok(Attempt::Applied(plans)) => return Ok(plans),
                // A split can land between reading shard zero and reading its
                // siblings. Allow one strong refresh. If this was already a
                // refresh after a failed write, do not reread the whole family.
                Ok(Attempt::Inconsistent(_)) if attempt == 0 => backoff(attempt).await,
                Ok(Attempt::Inconsistent(roots)) => {
                    observed = Some(roots);
                    break;
                }
                Err(error @ (Error::Contended | Error::AdmissionContended(_))) => {
                    if matches!(error, Error::AdmissionContended(_)) {
                        last = error;
                    }
                    if hint.is_none() || attempt > 1 {
                        backoff(attempt).await;
                    }
                }
                Err(error) => return Err(error),
            }
        }
        if matches!(last, Error::Contended) {
            // A persistent resize marker can prevent every attempt from
            // getting as far as a write. Report the observed root balances
            // for diagnostics only. Never write a plan made without its guard.
            let now = self.context.now_ms()?;
            let mut statuses = Vec::new();
            let roots = match observed {
                Some(roots) => roots,
                None => self.resolve(entity, requests).await?,
            };
            for mut root in roots {
                let req = requests
                    .iter()
                    .find(|r| r.resource == root.resource)
                    .unwrap();
                let amounts = charges(&root, entity, req)?;
                root.item.remove("rx");
                let plan = Plan::build(&self.store.ns, root, &amounts, now, false)?;
                statuses.extend(plan.statuses);
            }
            last = Error::AdmissionContended(statuses);
        }
        if let Error::AdmissionContended(statuses) = &mut last {
            for status in statuses {
                status.exceeded = false;
                status.retry_after_ms = Some(100);
            }
        }
        Err(last)
    }

    fn select(&self, root: &Target) -> Result<usize> {
        let width = root.shard.count();
        let id = self.context.select_shard(
            &root.entity,
            &root.resource,
            width.get(),
            root.generation,
            (root.cascade, string(&root.meta, "parent_id")),
        )?;
        Ok(width.slot(id)?.id())
    }

    async fn attempt(
        &self,
        entity: &str,
        requests: &[Request],
        hint: &mut Option<Image>,
        raised: &mut HashSet<Key>,
    ) -> Result<Attempt> {
        let now = self.context.now_ms()?;
        let image = hint.take().filter(|h| h.valid(now));
        let speculative = image.is_some();
        let families = match image {
            Some(image) => vec![image],
            None => {
                let mut families = Vec::new();
                let roots = self.resolve(entity, requests).await?;
                for root in &roots {
                    if optional(&root.item, "rx")? == Some(COLLAPSE_FENCE) {
                        return Ok(Attempt::Inconsistent(roots));
                    }
                    let width = root.shard.count();
                    let loaded = if width > ShardCount::MAX {
                        // A legacy bucket may span thousands of slots. Read
                        // only the chosen slot and never recreate a drained one.
                        let id = self.select(root)?;
                        self.store
                            .legacy_slot(root.clone(), id)
                            .await
                            .map(|s| vec![s])
                    } else {
                        self.store.shards(root.clone()).await
                    };
                    let shards = match loaded {
                        Err(Error::Contended) => return Ok(Attempt::Inconsistent(roots)),
                        result => result?,
                    };
                    for shard in &shards {
                        if optional(&shard.item, "rx")? == Some(COLLAPSE_FENCE) {
                            return Ok(Attempt::Inconsistent(roots));
                        }
                    }
                    // A conditional failure while repairing a coherent family
                    // still gets the ordinary transaction retry budget.
                    let shards = if width > ShardCount::MAX {
                        shards
                    } else {
                        self.store.ready(shards, now, true).await?
                    };
                    families.push(Image {
                        shards,
                        cached_at: Instant::now(),
                        valid_until: i64::MAX,
                    });
                }
                families
            }
        };
        let mut plans = Vec::new();
        let mut transfers = Vec::new();
        let mut resize = None;
        for family in &families {
            let shards = &family.shards;
            let root = &shards[0];
            let req = requests
                .iter()
                .find(|r| r.resource == root.resource)
                .unwrap();
            let amounts = charges(root, entity, req)?;
            if amounts.is_empty() {
                continue;
            }
            let start = if root.shard.count() > ShardCount::MAX {
                0
            } else {
                self.select(root)?
            };
            let mut best = None;
            for i in 0..shards.len() {
                let shard = &shards[(start + i) % shards.len()];
                let (plan, donors) = if shards.len() > 1 && shard.item.is_empty() {
                    crate::shards::seed_quota(&self.store.ns, shards, shard, &amounts, now)?
                } else {
                    (
                        Plan::build(&self.store.ns, shard.clone(), &amounts, now, false)?,
                        Vec::new(),
                    )
                };
                let short = plan.statuses.iter().any(|s| s.exceeded);
                if short && shard.empty_rates && !shard.item.is_empty() {
                    // A just-created dripping slot must start refilling
                    // where the draw landed, even if this pass is rejected.
                    best = Some((plan, donors));
                    break;
                }
                if !short {
                    if plan.wcu_short && speculative {
                        return Err(Error::Contended);
                    }
                    if plan.wcu_short
                        && root.shard.count() < ShardCount::MAX
                        && !root.item.contains_key("drain_count")
                        && !raised.contains(&root.key(&self.store.ns))
                    {
                        let tc = optional(&shard.item, "b_wcu_tc")?.unwrap_or(0) as i128;
                        if self.hot(shard)?
                            || self.context.wcu_hot(
                                &root.entity,
                                &root.resource,
                                shard.shard.id(),
                                tc,
                            )?
                        {
                            resize = Some(root.clone());
                            best = Some((plan, donors));
                            break;
                        }
                    }
                    if !plan.wcu_short {
                        best = Some((plan, donors));
                        break;
                    }
                }
                if !short || best.is_none() {
                    best = Some((plan, donors));
                }
            }
            let (mut plan, donors) = best.unwrap();
            transfers.extend(donors);
            if !self.speculative_writes {
                plan.moves.clear();
                plan.next
                    .insert("rf".into(), n(now.max(int(&plan.next, "rf")?)));
            }
            plans.push(plan);
        }
        if plans.iter().flat_map(|p| &p.statuses).any(|s| s.exceeded) {
            if speculative {
                return Err(Error::Contended);
            }
            // Removing an expired bypass stamp is independent of whether
            // this request can be paid. Never write the rejected debit.
            for plan in &mut plans {
                if !plan.target.bypass && plan.target.item.contains_key("bypass") {
                    plan.next = plan.target.item.clone();
                    plan.next.remove("bypass");
                    plan.moves.clear();
                    if matches!(
                        self.store.write(std::slice::from_ref(plan)).await?,
                        Outcome::Conflict(_)
                    ) {
                        return Err(Error::Contended);
                    }
                }
                for status in &mut plan.statuses {
                    status.limit =
                        status
                            .limit
                            .share(now, plan.target.shard.count(), &plan.target.item)?;
                }
            }
            return Err(Error::Exceeded(
                plans.into_iter().flat_map(|p| p.statuses).collect(),
            ));
        }
        if let Some(root) = resize {
            self.forget(&root.entity, &root.resource);
            let key = root.key(&self.store.ns);
            self.store
                .resize(root, false, self.context.as_ref())
                .await?;
            raised.insert(key);
            return Err(Error::Contended);
        }
        let mut cache = (self.speculative_writes
            && families.len() == 1
            && families[0].shards[0].shard.count() <= ShardCount::MAX
            && transfers.is_empty())
        .then(|| families.into_iter().next().unwrap());
        // Donor updates belong to this commit, never to the caller's lease.
        let charges = plans.len();
        plans.extend(transfers);
        match self.store.write(&plans).await? {
            Outcome::Applied(item) => {
                plans.truncate(charges);
                if let Some(mut image) = cache.take() {
                    let plan = &plans[0];
                    let slot = &mut image.shards[plan.target.shard.id()];
                    slot.item = item.unwrap_or_else(|| plan.next.clone());

                    // The write already landed. Cache maintenance must not
                    // turn it into an ambiguous error for the caller.
                    let _ = self.hot(slot);
                    for t in &mut image.shards {
                        t.empty_rates = false;
                    }
                    self.remember(image);
                }
                Ok(Attempt::Applied(plans))
            }
            Outcome::Conflict(item) => {
                for p in &plans {
                    self.forget(&p.target.entity, &p.target.resource);
                }
                if let (Some(mut image), Some(item)) = (cache, item) {
                    let slot = &mut image.shards[plans[0].target.shard.id()];
                    if reusable_image(&slot.item, &item, &plans[0].next) {
                        slot.item = item;
                        *hint = Some(image);
                    }
                }
                // A bounded retry budget was spent on known rejections.
                // Carry the attempted charges so fail-open policies cannot
                // accidentally treat contention as a backend outage.
                let statuses = plans
                    .into_iter()
                    .take(charges)
                    .flat_map(|p| p.statuses)
                    .collect();
                Err(Error::AdmissionContended(statuses))
            }
        }
    }
}

fn charges(target: &Target, entity: &str, request: &Request) -> Result<crate::Amounts> {
    let mut amounts = request.consume.clone();
    if target.entity == entity {
        if let Some(k) = amounts.keys().find(|k| !target.limits.contains_key(*k)) {
            return Err(Error::Invalid(format!("unknown limit {k}")));
        }
    } else {
        amounts.retain(|k, _| target.limits.contains_key(k));
    }
    Ok(amounts)
}

// An identical TTL refresh from a competing writer is also safe to reuse.
// Changes to policy, ownership or the interpretation of balances need a read.
fn reusable_image(old: &Item, new: &Item, predicted: &Item) -> bool {
    old.len() == new.len()
        && old.iter().all(|(k, v)| {
            new.get(k).is_some_and(|other| {
                v == other
                    || (k == "ttl" && predicted.get(k) == Some(other))
                    || k.starts_with("b_")
                        && ["_fi", "_tk", "_tc"]
                            .iter()
                            .any(|suffix| k.ends_with(suffix))
            })
        })
}

#[cfg(test)]
mod tests;
