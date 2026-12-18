use std::collections::BTreeMap;

use crate::calendar::Calendar;

pub type Result<T> = std::result::Result<T, Error>;
/// Amounts at the API boundary are whole tokens. Only adjustments may be signed.
pub type Amounts = BTreeMap<String, i64>;
pub(crate) const MAX_TOKENS: i64 = 1_000_000_000_000_000;
pub(crate) const MAX_PERIOD: i64 = 1_000_000_000;
pub(crate) const MAX_NUMBER: i128 = 10_i128.pow(38) - 1;

#[derive(Debug, thiserror::Error)]
#[non_exhaustive]
pub enum Error {
    #[error("invalid request: {0}")]
    Invalid(String),
    #[error("rate limit exceeded")]
    Exceeded(Vec<Status>),
    #[error("resource {0} is disabled")]
    Disabled(String),
    #[error("concurrent writes prevented admission")]
    Contended,
    #[error("concurrent writes prevented admission")]
    AdmissionContended(Vec<Status>),
    #[error("unsupported bucket or configuration: {0}")]
    Unsupported(String),
    #[error("invalid DynamoDB record: {0}")]
    Corrupt(String),
    #[error("DynamoDB number out of range")]
    Overflow,
    #[error("DynamoDB request failed: {0}")]
    Backend(String),
    #[error("the bucket changed or disappeared during the lease")]
    LeaseExpired,
}

/// How the balance recovers. Calendar resets use the Python compact encoding.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Window {
    Rate { amount: i64, seconds: i64 },
    After(i64),
    Calendar { compact: String, timezone: String },
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Limit {
    pub name: String,
    pub capacity: i64,
    pub window: Window,
    pub soft: bool,
    pub schedule: Option<crate::Schedule>,
}

impl Limit {
    pub fn custom(name: impl Into<String>, capacity: i64, amount: i64, seconds: i64) -> Self {
        Self {
            name: name.into(),
            capacity,
            window: Window::Rate { amount, seconds },
            soft: false,
            schedule: None,
        }
    }
    pub fn per_second(name: impl Into<String>, rate: i64) -> Self {
        Self::custom(name, rate, rate, 1)
    }
    pub fn per_minute(name: impl Into<String>, rate: i64) -> Self {
        Self::custom(name, rate, rate, 60)
    }
    pub fn per_hour(name: impl Into<String>, rate: i64) -> Self {
        Self::custom(name, rate, rate, 3600)
    }
    pub fn per_day(name: impl Into<String>, rate: i64) -> Self {
        Self::custom(name, rate, rate, 86400)
    }
    pub fn quota(name: impl Into<String>, capacity: i64, reset_after_seconds: i64) -> Self {
        Self {
            name: name.into(),
            capacity,
            window: Window::After(reset_after_seconds),
            soft: false,
            schedule: None,
        }
    }
    /// A fixed calendar quota using numeric five-field cron and an IANA time zone.
    pub fn calendar(
        name: impl Into<String>,
        capacity: i64,
        cron: &str,
        timezone: &str,
    ) -> Result<Self> {
        let compact = Calendar::encode(cron)?;
        let limit = Self {
            name: name.into(),
            capacity,
            window: Window::Calendar {
                compact,
                timezone: timezone.into(),
            },
            soft: false,
            schedule: None,
        };
        limit.validate()?;
        Ok(limit)
    }
    /// A rejection describes what the selected physical shard can serve.
    pub(crate) fn share(
        &self,
        now: i64,
        shards: crate::partition::ShardCount,
        item: &crate::schema::Item,
    ) -> Result<Self> {
        let p = self.effective(now)?;
        let mut share = self.clone();
        let extra = crate::schema::optional(item, &format!("b_{}_tu", self.name))?.unwrap_or(0);
        let whole = |milli: i128| i64::try_from((milli / 1000).max(1)).map_err(|_| Error::Overflow);
        share.capacity = whole(shards.share(p.cp) + i128::from(extra))?.min(MAX_TOKENS);
        if matches!(self.window, Window::Rate { .. }) {
            share.window = Window::Rate {
                amount: whole(shards.share(p.ra))?.min(MAX_TOKENS),
                seconds: whole(p.rp)?,
            };
        }
        share.schedule = None;
        Ok(share)
    }

    pub fn soft(mut self) -> Self {
        self.soft = true;
        self
    }
    pub(crate) fn validate(&self) -> Result<()> {
        validate_name(&self.name, false)?;
        if !(1..=MAX_TOKENS).contains(&self.capacity) {
            return Err(Error::Invalid(format!(
                "invalid capacity for {}",
                self.name
            )));
        }
        match &self.window {
            Window::Rate { amount, seconds }
                if (1..=MAX_TOKENS).contains(amount) && (1..=MAX_PERIOD).contains(seconds) => {}
            Window::After(s) if (1..=MAX_PERIOD).contains(s) => (),
            Window::Calendar { compact, timezone } => {
                Calendar::parse(compact, timezone)?;
                if self
                    .schedule
                    .as_ref()
                    .is_some_and(|s| s.timezone() != timezone)
                {
                    return Err(Error::Invalid(
                        "both schedules must share a timezone".into(),
                    ));
                }
            }
            _ => {
                return Err(Error::Invalid(format!(
                    "invalid recovery for {}",
                    self.name
                )));
            }
        }
        Ok(())
    }
}

/// A resource and the limits to charge. Omitting limits selects stored configuration.
#[derive(Debug, Clone)]
pub struct Request {
    pub resource: String,
    pub consume: Amounts,
    pub limits: Option<Vec<Limit>>,
}

impl Request {
    pub fn new(
        resource: impl Into<String>,
        consume: impl IntoIterator<Item = (impl Into<String>, i64)>,
    ) -> Self {
        Self {
            resource: resource.into(),
            consume: consume.into_iter().map(|(n, v)| (n.into(), v)).collect(),
            limits: None,
        }
    }
    pub fn with_limits(mut self, limits: impl IntoIterator<Item = Limit>) -> Self {
        self.limits = Some(limits.into_iter().collect());
        self
    }
    pub(crate) fn validate(&self) -> Result<()> {
        validate_name(&self.resource, true)?;
        for (name, v) in &self.consume {
            validate_name(name, false)?;
            check_amount(*v, false)?;
        }
        if let Some(limits) = &self.limits {
            let mut seen = std::collections::HashSet::new();
            for limit in limits {
                limit.validate()?;
                if !seen.insert(&limit.name) {
                    return Err(Error::Invalid(format!("duplicate limit {}", limit.name)));
                }
            }
            if let Some(name) = self.consume.keys().find(|k| !seen.contains(k)) {
                return Err(Error::Invalid(format!("unknown limit {name}")));
            }
        }
        Ok(())
    }
}

/// Retain the fractional part of a millitoken until all shards are summed.
#[derive(Debug, Clone, Copy)]
pub(crate) struct ScaledBalance {
    pub units: i128,
    pub per_milli: i128,
}

impl ScaledBalance {
    pub fn milli(self) -> i128 {
        self.units.div_euclid(self.per_milli)
    }
    fn add(&mut self, other: Self) -> Result<()> {
        if self.per_milli != other.per_milli {
            return Err(Error::Corrupt("inconsistent shard refill periods".into()));
        }
        self.units = self.units.checked_add(other.units).ok_or(Error::Overflow)?;
        Ok(())
    }
}

#[derive(Debug, Clone)]
pub struct Status {
    pub shard_id: usize,
    pub entity_id: String,
    pub resource: String,
    pub limit: Limit,
    /// Sum of whole tokens on each shard, as reported by Python.
    pub available: i128,
    /// Aggregate balance rounded down once, including credit split across slots.
    pub available_milli: i128,
    pub(crate) balance: ScaledBalance,
    pub requested: i64,
    pub exceeded: bool,
    /// None when the request cannot ever fit within the configured capacity.
    pub retry_after_ms: Option<i128>,
    pub resets_at_ms: Option<i64>,
    pub bypassed: bool,
}

impl Status {
    pub(crate) fn add_shard(&mut self, shard: Self) -> Result<()> {
        self.balance.add(shard.balance)?;
        self.available_milli = self.balance.milli();
        self.available = self
            .available
            .checked_add(shard.available)
            .ok_or(Error::Overflow)?;
        self.exceeded &= shard.exceeded;
        self.retry_after_ms = self
            .retry_after_ms
            .into_iter()
            .chain(shard.retry_after_ms)
            .min();
        Ok(())
    }
}

pub(crate) fn check_amount(amount: i64, signed: bool) -> Result<()> {
    let lower = if signed { -MAX_TOKENS } else { 0 };
    if !(lower..=MAX_TOKENS).contains(&amount) {
        return Err(Error::Invalid(format!(
            "amount {amount} outside {lower}..={MAX_TOKENS}"
        )));
    }
    Ok(())
}

pub(crate) fn validate_entity(s: &str) -> Result<()> {
    if s.len() > 256
        || !s.as_bytes().first().is_some_and(u8::is_ascii_alphanumeric)
        || !s
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"_.-:@".contains(&c))
    {
        return Err(Error::Invalid(format!("invalid entity {s}")));
    }
    Ok(())
}
fn validate_name(s: &str, resource: bool) -> Result<()> {
    if s.len() > 64
        || !s.as_bytes().first().is_some_and(u8::is_ascii_alphabetic)
        || (!resource && s == "wcu")
        || !s.bytes().all(|c| {
            c.is_ascii_alphanumeric() || b"_.-".contains(&c) || resource && b"/:".contains(&c)
        })
    {
        return Err(Error::Invalid(format!("invalid name {s}")));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Schedule, ScheduleEntry};

    #[test]
    fn rate_convenience_periods_and_numeric_limits() {
        assert_eq!(Limit::per_hour("r", 5), Limit::custom("r", 5, 5, 3600));
        assert_eq!(Limit::per_day("r", 5), Limit::custom("r", 5, 5, 86_400));
        Limit::custom("r", MAX_TOKENS, MAX_TOKENS, MAX_PERIOD)
            .validate()
            .unwrap();
        for value in [0, MAX_TOKENS + 1] {
            assert!(Limit::custom("r", value, 1, 1).validate().is_err());
            assert!(Limit::custom("r", 1, value, 1).validate().is_err());
        }
        for seconds in [0, MAX_PERIOD + 1] {
            assert!(Limit::custom("r", 1, 1, seconds).validate().is_err());
            assert!(Limit::quota("q", 1, seconds).validate().is_err());
        }
        let entry = ScheduleEntry::scale("0 12 * * *", 500).unwrap();
        let schedule = Schedule::new("America/New_York", [entry]).unwrap();
        let daily = Limit::calendar("q", 10, "0 0 * * *", "UTC").unwrap();
        assert!(matches!(
            daily.with_schedule(schedule),
            Err(Error::Invalid(_))
        ));
    }

    #[test]
    fn entity_keys_and_explicit_consumption_must_be_unambiguous() {
        validate_entity(&"a".repeat(256)).unwrap();
        for entity in ["", "-bad", "a#b", &"a".repeat(257)] {
            assert!(matches!(validate_entity(entity), Err(Error::Invalid(_))));
        }
        let request = Request::new("api", [("x", 1)]);
        let limit = Limit::per_hour("x", 1);
        assert!(
            request
                .clone()
                .with_limits([limit.clone(), limit])
                .validate()
                .is_err()
        );
        assert!(
            request
                .with_limits([Limit::per_day("y", 1)])
                .validate()
                .is_err()
        );
    }

    #[test]
    fn incompatible_or_overflowing_shard_totals_are_rejected() {
        let mut total = ScaledBalance {
            units: i128::MAX,
            per_milli: 2,
        };
        let balance = ScaledBalance {
            units: 1,
            per_milli: 3,
        };
        assert!(matches!(total.add(balance), Err(Error::Corrupt(_))));
        assert!(matches!(
            total.add(ScaledBalance {
                per_milli: 2,
                ..balance
            }),
            Err(Error::Overflow)
        ));
        assert_eq!(total.units, i128::MAX);
    }
}
