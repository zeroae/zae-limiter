//! A synchronous GIL-releasing bridge. The Python async adapter runs these
//! calls on worker threads so it can share the very same client and lease.
use aws_sdk_dynamodb::{Client, config::Region};
use std::collections::HashMap;
mod trace;
use pyo3::{create_exception, exceptions::PyException, prelude::*};
use trace::Trace;
use zae_limiter::{
    Amounts, Error, Limit, Request, Schedule, Status, Window,
    blocking::{Lease, RateLimiter, block_on},
};

create_exception!(_native, NativeError, PyException);

type Definition = (
    String,
    i64,
    i64,
    i64,
    Option<i64>,
    Option<String>,
    String,
    bool,
    Option<String>,
);
type Detail = (
    String,
    String,
    Definition,
    i128,
    i64,
    bool,
    Option<i128>,
    Option<i64>,
    bool,
    usize,
);
type Part = (String, Amounts, Option<Vec<Definition>>);

fn request((resource, consume, limits): Part) -> zae_limiter::Result<Request> {
    let limits = limits
        .map(|limits| {
            limits
                .into_iter()
                .map(
                    |(name, capacity, amount, seconds, after, reset, timezone, soft, schedule)| {
                        let schedule = schedule
                            .map(|s| Schedule::decode(&s, &timezone))
                            .transpose()?;
                        let window = match (after, reset) {
                            (Some(duration), _) => Window::After(duration),
                            (_, Some(compact)) => Window::Calendar { compact, timezone },
                            _ => Window::Rate { amount, seconds },
                        };
                        Ok(Limit {
                            name,
                            capacity,
                            window,
                            soft,
                            schedule,
                        })
                    },
                )
                .collect::<zae_limiter::Result<Vec<_>>>()
        })
        .transpose()?;
    Ok(Request {
        resource,
        consume,
        limits,
    })
}

fn detail(status: &Status) -> Detail {
    let l = &status.limit;
    let (amount, seconds, after, reset, tz) = match &l.window {
        Window::Rate { amount, seconds } => (*amount, *seconds, None, None, "UTC".into()),
        Window::After(s) => (0, 1, Some(*s), None, "UTC".into()),
        Window::Calendar { compact, timezone } => {
            (0, 1, None, Some(compact.clone()), timezone.clone())
        }
    };
    (
        status.entity_id.clone(),
        status.resource.clone(),
        (
            l.name.clone(),
            l.capacity,
            amount,
            seconds,
            after,
            reset,
            l.schedule.as_ref().map_or(tz, |s| s.timezone().into()),
            l.soft,
            l.schedule.as_ref().map(|s| s.compact().into()),
        ),
        status.available,
        status.requested,
        status.exceeded,
        status.retry_after_ms,
        status.resets_at_ms,
        status.bypassed,
        status.shard_id,
    )
}

fn translate(err: Error) -> PyErr {
    match err {
        Error::Exceeded(statuses) => {
            NativeError::new_err(("exceeded", statuses.iter().map(detail).collect::<Vec<_>>()))
        }
        Error::AdmissionContended(statuses) => NativeError::new_err((
            "admission_contended",
            statuses.iter().map(detail).collect::<Vec<_>>(),
        )),
        Error::Disabled(resource) => NativeError::new_err(("disabled", resource)),
        Error::Invalid(reason) => NativeError::new_err(("invalid", reason)),
        Error::LeaseExpired => NativeError::new_err(("expired", "lease expired")),
        Error::Contended => NativeError::new_err(("contended", err.to_string())),
        _ => NativeError::new_err(("unavailable", err.to_string())),
    }
}

// Python keeps a shared clock and sharding observations on the repository.
// These short callbacks never perform network I/O.
struct RepositoryContext(Py<PyAny>, String);
impl zae_limiter::ClientContext for RepositoryContext {
    fn reader_version(&self) -> &str {
        &self.1
    }
    fn now_ms(&self) -> zae_limiter::Result<i64> {
        Python::attach(|py| self.0.call_method0(py, "_now_ms")?.extract(py))
            .map_err(|e: PyErr| Error::Backend(e.to_string()))
    }
    fn select_shard(
        &self,
        entity: &str,
        resource: &str,
        count: usize,
        generation: i64,
        owner: (bool, Option<&str>),
    ) -> zae_limiter::Result<usize> {
        Python::attach(|py| {
            self.0
                .call_method1(
                    py,
                    "select_shard",
                    (entity, resource, count, generation, owner),
                )?
                .extract(py)
        })
        .map_err(|e: PyErr| Error::Backend(e.to_string()))
    }
    fn wcu_hot(
        &self,
        entity: &str,
        resource: &str,
        shard: usize,
        tc: i128,
    ) -> zae_limiter::Result<bool> {
        Python::attach(|py| {
            self.0
                .call_method1(py, "wcu_hot", (entity, resource, shard, tc))?
                .extract(py)
        })
        .map_err(|e: PyErr| Error::Backend(e.to_string()))
    }
}

#[pyclass(module = "zae_limiter._native", frozen)]
struct Engine(RateLimiter, Trace);

#[pymethods]
impl Engine {
    #[new]
    fn new(
        py: Python<'_>,
        table: String,
        namespace_id: String,
        region: Option<String>,
        endpoint: Option<String>,
        context: Py<PyAny>,
        speculative_writes: bool,
    ) -> PyResult<Self> {
        let version = py
            .import("zae_limiter")?
            .getattr("__version__")?
            .extract()?;
        py.detach(move || {
            let mut loader = aws_config::defaults(aws_config::BehaviorVersion::latest());
            if let Some(region) = region {
                loader = loader.region(Region::new(region));
            }
            let config = block_on(async { Ok(loader.load().await) })?;
            let trace = Trace::default();
            let mut builder =
                aws_sdk_dynamodb::config::Builder::from(&config).interceptor(trace.clone());
            if let Some(url) = endpoint {
                builder = builder.endpoint_url(url);
            }
            let engine = zae_limiter::RateLimiter::new(
                Client::from_conf(builder.build()),
                table,
                namespace_id,
            )?
            .with_context(RepositoryContext(context, version))
            .with_speculative_writes(speculative_writes);
            Ok(Self(engine.into(), trace))
        })
        .map_err(translate)
    }

    fn record_requests(&self, enabled: bool) -> Vec<(String, Option<String>)> {
        self.1.record(enabled)
    }

    fn acquire(&self, py: Python<'_>, entity: String, parts: Vec<Part>) -> PyResult<Reservation> {
        let requests = parts
            .into_iter()
            .map(request)
            .collect::<zae_limiter::Result<_>>()
            .map_err(translate)?;
        py.detach(|| self.0.acquire_many(&entity, requests))
            .map(|lease| Reservation(Some(lease), Vec::new(), HashMap::new()))
            .map_err(translate)
    }

    fn speculative_consume<'py>(
        &self,
        py: Python<'py>,
        entity: &str,
        resource: &str,
        amounts: Amounts,
    ) -> PyResult<(
        Option<&'static str>,
        Option<Bound<'py, pyo3::types::PyDict>>,
    )> {
        use aws_sdk_dynamodb::types::AttributeValue as Attr;
        use pyo3::types::PyDict;
        use zae_limiter::{SpeculativeFailure, SpeculativeResult};
        let result = py
            .detach(|| self.0.speculative_consume(entity, resource, amounts))
            .map_err(translate)?;
        let (reason, item) = match result {
            SpeculativeResult::Applied(row) => (None, Some(row)),
            SpeculativeResult::Rejected { reason, old } => (
                Some(match reason {
                    SpeculativeFailure::BucketMissing => "bucket_missing",
                    SpeculativeFailure::Disabled => "disabled",
                    SpeculativeFailure::Contention => "contention",
                    SpeculativeFailure::RefreshRequired => "schedule_boundary",
                    SpeculativeFailure::LimitExhausted => "app_limit_exhausted",
                    SpeculativeFailure::WcuExhausted => "wcu_exhausted",
                    SpeculativeFailure::BothExhausted => "both_exhausted",
                }),
                old,
            ),
        };
        let Some(item) = item else {
            return Ok((reason, None));
        };
        // The composite bucket codec uses only flat scalar attributes.
        let row = PyDict::new(py);
        for (key, value) in item {
            let field = PyDict::new(py);
            match value {
                Attr::S(v) => field.set_item("S", v)?,
                Attr::N(v) => field.set_item("N", v)?,
                Attr::Bool(v) => field.set_item("BOOL", v)?,
                _ => continue,
            }
            row.set_item(key, field)?;
        }
        Ok((reason, Some(row)))
    }

    #[pyo3(signature=(entity,resource,expected=None))]
    fn raise_shards(
        &self,
        py: Python<'_>,
        entity: &str,
        resource: &str,
        expected: Option<usize>,
    ) -> PyResult<usize> {
        py.detach(|| self.0.raise_shards_from(entity, resource, expected))
            .map_err(translate)
    }
    fn collapse_shards(
        &self,
        py: Python<'_>,
        entity: &str,
        resource: &str,
    ) -> PyResult<(usize, usize, usize)> {
        py.detach(|| self.0.collapse_details(entity, resource))
            .map(|r| (r.from_count, r.count, r.drained))
            .map_err(translate)
    }

    fn check(&self, py: Python<'_>, entity: String, part: Part) -> PyResult<Vec<Detail>> {
        let req = request(part).map_err(translate)?;
        let statuses = py
            .detach(|| self.0.check(&entity, req))
            .map_err(translate)?;
        Ok(statuses.iter().map(detail).collect())
    }
}

#[pyclass(module = "zae_limiter._native")]
struct Reservation(Option<Lease>, Vec<Detail>, HashMap<String, Amounts>);

impl Reservation {
    fn lease(&mut self) -> PyResult<&mut Lease> {
        self.0
            .as_mut()
            .ok_or_else(|| translate(Error::LeaseExpired))
    }
}

#[pymethods]
impl Reservation {
    fn consumed(&mut self, resource: &str) -> PyResult<Amounts> {
        Ok(match &self.0 {
            Some(lease) => lease.consumed(resource),
            None => self.2.get(resource).cloned().unwrap_or_default(),
        })
    }
    fn details(&mut self) -> PyResult<Vec<Detail>> {
        Ok(match &self.0 {
            Some(lease) => lease.statuses().map(detail).collect(),
            None => self.1.clone(),
        })
    }
    fn adjust(&mut self, resource: &str, amounts: Amounts) -> PyResult<()> {
        self.lease()?.adjust(resource, amounts).map_err(translate)
    }
    fn release(&mut self, resource: &str, amounts: Amounts) -> PyResult<()> {
        self.lease()?.release(resource, amounts).map_err(translate)
    }
    fn consume(&mut self, py: Python<'_>, resource: &str, amounts: Amounts) -> PyResult<()> {
        let lease = self.lease()?;
        py.detach(|| lease.consume(resource, amounts))
            .map_err(translate)
    }
    fn finish(&mut self, py: Python<'_>, rollback: bool) -> PyResult<()> {
        let lease = self
            .0
            .take()
            .ok_or_else(|| translate(Error::LeaseExpired))?;
        self.1 = lease.statuses().map(detail).collect();
        for status in lease.statuses() {
            self.2
                .entry(status.resource.clone())
                .or_insert_with(|| lease.consumed(&status.resource));
        }
        py.detach(|| {
            if rollback {
                lease.rollback()
            } else {
                lease.commit()
            }
        })
        .map_err(translate)
    }
}

#[pymodule]
mod _native {
    #[pymodule_export]
    use super::Engine;
    #[pymodule_export]
    use super::NativeError;
    #[pymodule_export]
    use super::Reservation;
}
