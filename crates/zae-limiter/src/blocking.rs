//! Blocking clients share a Tokio runtime. Use the top-level async API
//! inside a Tokio task.
use crate::{Amounts, Error, Request, Result, Status};
use aws_sdk_dynamodb::Client;
use std::sync::OnceLock;
use tokio::runtime::{Builder, Handle, Runtime};

/// Drive an SDK setup future or a limiter operation from a synchronous thread.
pub fn block_on<T>(task: impl Future<Output = Result<T>>) -> Result<T> {
    if Handle::try_current().is_ok() {
        return Err(Error::Invalid(
            "use the async API inside a Tokio runtime".into(),
        ));
    }
    static RUNTIME: OnceLock<std::io::Result<Runtime>> = OnceLock::new();
    RUNTIME
        .get_or_init(|| {
            Builder::new_multi_thread()
                .worker_threads(2)
                .enable_all()
                .build()
        })
        .as_ref()
        .map_err(crate::dynamo::backend)?
        .block_on(task)
}

/// Synchronous facade over the same async engine, connections and shard cache.
#[derive(Clone)]
pub struct RateLimiter(pub(crate) crate::RateLimiter);

impl From<crate::RateLimiter> for RateLimiter {
    fn from(inner: crate::RateLimiter) -> Self {
        Self(inner)
    }
}

impl RateLimiter {
    pub fn new(
        client: Client,
        table: impl Into<String>,
        namespace_id: impl Into<String>,
    ) -> Result<Self> {
        crate::RateLimiter::new(client, table, namespace_id).map(Self)
    }
    pub fn connect(client: Client, table: impl Into<String>, namespace: &str) -> Result<Self> {
        block_on(crate::RateLimiter::connect(client, table, namespace)).map(Self)
    }
    pub fn acquire(&self, entity: &str, request: Request) -> Result<Lease> {
        block_on(self.0.acquire(entity, request)).map(Lease)
    }
    pub fn acquire_many(&self, entity: &str, requests: Vec<Request>) -> Result<Lease> {
        block_on(self.0.acquire_many(entity, requests)).map(Lease)
    }
    pub fn check(&self, entity: &str, request: Request) -> Result<Vec<Status>> {
        block_on(self.0.check(entity, request))
    }
    pub fn speculative_consume(
        &self,
        entity: &str,
        resource: &str,
        amounts: Amounts,
    ) -> Result<crate::SpeculativeResult> {
        block_on(self.0.speculative_consume(entity, resource, amounts))
    }
    pub fn raise_shards(&self, entity: &str, resource: &str) -> Result<usize> {
        block_on(self.0.raise_shards(entity, resource))
    }
    pub fn raise_shards_from(
        &self,
        entity: &str,
        resource: &str,
        expected: Option<usize>,
    ) -> Result<usize> {
        block_on(self.0.raise_shards_from(entity, resource, expected))
    }
    pub fn collapse_details(&self, entity: &str, resource: &str) -> Result<crate::Resize> {
        block_on(self.0.collapse_details(entity, resource))
    }
    pub fn collapse_shards(&self, entity: &str, resource: &str) -> Result<usize> {
        block_on(self.0.collapse_shards(entity, resource))
    }
}

#[must_use = "commit adjustments or explicitly roll back the reservation"]
pub struct Lease(crate::Lease);
impl Lease {
    pub fn statuses(&self) -> impl Iterator<Item = &Status> {
        self.0.statuses()
    }
    pub fn consumed(&self, resource: &str) -> Amounts {
        self.0.consumed(resource)
    }
    pub fn consume(&mut self, resource: &str, amounts: Amounts) -> Result<()> {
        block_on(self.0.consume(resource, amounts))
    }
    pub fn adjust(&mut self, resource: &str, amounts: Amounts) -> Result<()> {
        self.0.adjust(resource, amounts)
    }
    pub fn release(&mut self, resource: &str, amounts: Amounts) -> Result<()> {
        self.0.release(resource, amounts)
    }
    pub fn commit(self) -> Result<()> {
        block_on(self.0.commit())
    }
    pub fn rollback(self) -> Result<()> {
        block_on(self.0.rollback())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn shared_runtime_does_not_nest() {
        assert_eq!(block_on(async { Ok(1) }).unwrap(), 1);
        assert!(matches!(
            block_on(async { block_on(async { Ok(()) }) }),
            Err(Error::Invalid(_))
        ));
    }
}
