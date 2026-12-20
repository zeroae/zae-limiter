//! Python's version-one parameter schedules. Match UTC instants in the
//! declared zone, including both occurrences of a repeated local minute.
use chrono::DateTime;
use chrono_tz::Tz;

use crate::{
    Error, Limit, Result, Window,
    calendar::{Calendar, Pattern},
    model::{MAX_PERIOD, MAX_TOKENS},
};

const MINUTE: i64 = 60_000;
const WEEK: i64 = 7 * 24 * 60 * MINUTE;

#[derive(Clone, Debug, PartialEq, Eq)]
enum Modifier {
    Scale(i64),
    Absolute(Option<i64>, Option<i64>, Option<i64>),
}

/// A parameter window. The first matching entry wins.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ScheduleEntry {
    pattern: Pattern,
    modifier: Modifier,
    encoded: String,
}

impl ScheduleEntry {
    /// Set capacity and refill proportionally. 500 per mille halves both.
    pub fn scale(cron: &str, per_mille: i64) -> Result<Self> {
        Self::decode(&format!("{}s{per_mille}", &Calendar::encode(cron)?[1..]))
    }
    /// Supply any combination of capacity, refill amount and period in seconds.
    pub fn absolute(
        cron: &str,
        capacity: Option<i64>,
        refill: Option<i64>,
        period: Option<i64>,
    ) -> Result<Self> {
        let mut body = Calendar::encode(cron)?[1..].to_owned();
        for (tag, value) in [('c', capacity), ('a', refill), ('p', period)] {
            if let Some(v) = value {
                body.push_str(&format!("{tag}{v}"));
            }
        }
        Self::decode(&body)
    }
    fn decode(body: &str) -> Result<Self> {
        let invalid = || Error::Invalid(format!("invalid parameter schedule entry {body}"));
        let split = body.find(['s', 'c', 'a', 'p']).ok_or_else(invalid)?;
        let (cron, mut modifiers) = body.split_at(split);
        let mut values = [None; 4];
        while !modifiers.is_empty() {
            let i = "scap"
                .find(modifiers.chars().next().ok_or_else(invalid)?)
                .ok_or_else(invalid)?;
            modifiers = &modifiers[1..];
            let end = modifiers
                .find(|c: char| !c.is_ascii_digit())
                .unwrap_or(modifiers.len());
            let v = modifiers[..end].parse::<i64>().map_err(|_| invalid())?;
            if values[i].is_some()
                || !(1..=[1_000_000_000, MAX_TOKENS, MAX_TOKENS, MAX_PERIOD][i]).contains(&v)
            {
                return Err(invalid());
            }
            values[i] = Some(v);
            modifiers = &modifiers[end..];
        }
        let modifier = match values {
            [Some(v), None, None, None] => Modifier::Scale(v),
            [None, c, a, p] => Modifier::Absolute(c, a, p),
            _ => return Err(invalid()),
        };
        Ok(Self {
            pattern: Pattern::parse(cron)?,
            modifier,
            encoded: body.to_owned(),
        })
    }

    fn apply(&self, base: Params) -> Params {
        match self.modifier {
            Modifier::Scale(scale) => {
                // Match the Python wire reader's int(milli * (scale / 1000)).
                // No balance or fill instant is ever converted to floating point.
                let scaled = |v: i128| ((v as f64 * (scale as f64 / 1000.)) as i128).max(1);
                Params {
                    cp: scaled(base.cp),
                    ra: if base.ra == 0 { 0 } else { scaled(base.ra) },
                    ..base
                }
            }
            Modifier::Absolute(c, a, p) => Params {
                cp: c.map_or(base.cp, |v| v as i128 * 1000),
                ra: if base.ra == 0 {
                    0
                } else {
                    a.map_or(base.ra, |v| v as i128 * 1000)
                },
                rp: p.map_or(base.rp, |v| v as i128 * 1000),
            },
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Schedule {
    zone: Tz,
    entries: Vec<ScheduleEntry>,
    compact: String,
}

impl Schedule {
    pub fn new(timezone: &str, entries: impl IntoIterator<Item = ScheduleEntry>) -> Result<Self> {
        let entries: Vec<_> = entries.into_iter().collect();
        if entries.is_empty() {
            return Err(Error::Invalid("empty parameter schedule".into()));
        }
        let compact = format!(
            "1{}",
            entries
                .iter()
                .map(|e| e.encoded.as_str())
                .collect::<Vec<_>>()
                .join(";")
        );
        let zone = timezone
            .parse()
            .map_err(|_| Error::Invalid(format!("invalid timezone {timezone}")))?;
        Ok(Self {
            zone,
            entries,
            compact,
        })
    }
    pub fn decode(compact: &str, timezone: &str) -> Result<Self> {
        let body = compact.strip_prefix('1').ok_or_else(|| {
            Error::Invalid(format!(
                "unsupported schedule encoding version {}",
                compact.chars().next().unwrap_or('?')
            ))
        })?;
        Self::new(
            timezone,
            body.split(';')
                .map(ScheduleEntry::decode)
                .collect::<Result<Vec<_>>>()?,
        )
    }
    pub fn compact(&self) -> &str {
        &self.compact
    }
    pub fn timezone(&self) -> &str {
        self.zone.name()
    }
    fn active(&self, ms: i64) -> Result<Option<usize>> {
        let t = DateTime::from_timestamp_millis(ms)
            .ok_or(Error::Overflow)?
            .with_timezone(&self.zone);
        Ok(self.entries.iter().position(|e| e.pattern.matches(&t)))
    }

    // An artificial checkpoint is safe: the fast path may close early but
    // never stays open past a real change. The next pass resumes from xi.
    pub(crate) fn boundary(&self, from: i64, until: i64) -> Result<Option<i64>> {
        if self.entries[0].pattern.always() {
            return Ok(None);
        }
        let current = self.active(from)?;
        let mut t = from - from.rem_euclid(MINUTE) + MINUTE;
        while t <= until {
            if self.active(t)? != current {
                return Ok(Some(t));
            }
            t += MINUTE;
        }
        Ok(None)
    }
    pub(crate) fn deadline(&self, now: i64) -> Result<i64> {
        let until = now.checked_add(WEEK).ok_or(Error::Overflow)?;
        Ok(self.boundary(now, until)?.unwrap_or(until))
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct Params {
    pub cp: i128,
    pub ra: i128,
    pub rp: i128,
}

impl Limit {
    pub fn with_schedule(mut self, schedule: Schedule) -> Result<Self> {
        self.schedule = Some(schedule);
        self.validate()?;
        Ok(self)
    }
    pub(crate) fn base(&self) -> Params {
        let (amount, period) = match self.window {
            Window::Rate { amount, seconds } => (amount, seconds),
            _ => (0, 1),
        };
        Params {
            cp: self.capacity as i128 * 1000,
            ra: amount as i128 * 1000,
            rp: period as i128 * 1000,
        }
    }
    pub(crate) fn effective(&self, ms: i64) -> Result<Params> {
        let base = self.base();
        if let Some(schedule) = &self.schedule
            && let Some(i) = schedule.active(ms)?
        {
            return Ok(schedule.entries[i].apply(base));
        }
        Ok(base)
    }

    pub(crate) fn recovery(&self) -> i128 {
        let base = self.base();
        let seconds = |p: Params| (p.cp * p.rp + p.ra * 1000 - 1) / (p.ra * 1000);
        let mut horizon = seconds(base);
        if let Some(schedule) = &self.schedule {
            for e in &schedule.entries {
                horizon = horizon.max(seconds(e.apply(base)));
            }
        }
        horizon
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::fill::Fill;
    use crate::schema::{Item, n};

    #[test]
    fn ordered_overrides_and_encoding() {
        let entries = [
            ScheduleEntry::absolute("15 0 * * 4", Some(20), Some(3), Some(2)).unwrap(),
            ScheduleEntry::scale("* * * * *", 500).unwrap(),
        ];
        let schedule = Schedule::new("UTC", entries).unwrap();
        assert_eq!(schedule.compact(), "1m15h0w4c20a3p2;s500");
        assert_eq!(
            schedule,
            Schedule::decode(schedule.compact(), "UTC").unwrap()
        );
        let limit = Limit::per_minute("requests", 60)
            .with_schedule(schedule)
            .unwrap();
        assert_eq!(
            limit.effective(0).unwrap(),
            Params {
                cp: 30000,
                ra: 30000,
                rp: 60000
            }
        );
        assert_eq!(
            limit.effective(15 * MINUTE).unwrap(),
            Params {
                cp: 20000,
                ra: 3000,
                rp: 2000
            }
        );
        assert!(Schedule::decode("2s500", "UTC").is_err());
        assert!(Schedule::decode("1m5s100c2", "UTC").is_err());
        assert!(Schedule::decode("1m5p0", "UTC").is_err());
        assert!(Schedule::new("UTC", []).is_err());
        assert!(Schedule::decode("1m*m5s500", "UTC").is_err());
    }

    #[test]
    fn idle_shard_crosses_both_edges_and_predicts_retry() {
        let schedule =
            Schedule::new("UTC", [ScheduleEntry::scale("1 * * * *", 500).unwrap()]).unwrap();
        let limit = Limit::custom("x", 1000, 1, 1)
            .with_schedule(schedule)
            .unwrap();
        // At epoch both shards are empty. 60s at 1/s, 60s at 0.5/s,
        // then another 2s at 1/s yields 92 tokens across the two.
        let item = Item::from([("xi".into(), n(0)), ("b_x_fi".into(), n(1_000_000_000))]);
        let pair = crate::partition::ShardCount::new(2).unwrap();
        let (start, _) = Fill::project(&limit, &item, pair, 0, false).unwrap();
        assert_eq!(start.retry(&limit, 46000, 0).unwrap(), Some(122000));
        let (end, changed) = Fill::project(&limit, &item, pair, 122000, false).unwrap();
        assert!(changed);
        assert_eq!(end.balance(122000).unwrap(), 46000 * end.unit());
    }

    #[test]
    fn dst_repeat_is_two_windows_and_a_skipped_hour_is_absent() {
        let local = Schedule::new(
            "America/New_York",
            [ScheduleEntry::scale("30 1 * * *", 500).unwrap()],
        )
        .unwrap();
        let utc = |s| DateTime::parse_from_rfc3339(s).unwrap().timestamp_millis();
        let first = utc("2026-11-01T05:30:00Z");
        let second = utc("2026-11-01T06:30:00Z");
        assert_eq!(local.deadline(first - 1).unwrap(), first);
        assert_eq!(local.deadline(first + MINUTE).unwrap(), second);
        let gap = Schedule::new(
            "America/New_York",
            [ScheduleEntry::scale("* 2 * * *", 500).unwrap()],
        )
        .unwrap();
        assert_eq!(
            gap.deadline(utc("2026-03-08T06:00:00Z")).unwrap(),
            utc("2026-03-09T06:00:00Z")
        );
    }
}
