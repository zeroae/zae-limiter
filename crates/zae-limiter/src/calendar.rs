//! The Python reset schedule is a union of rising edges, not cron job invocations.
//! In particular "0-5 9 * * *" resets once, at 09:00.
use chrono::{DateTime, Datelike, Timelike};
use chrono_tz::Tz;

use crate::{Error, Result};

const TAGS: &str = "mhDMw";
const MINUTE: i64 = 60_000;
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct Pattern {
    fields: [u64; 5],
    day_and: bool,
}
pub(crate) struct Calendar {
    zone: Tz,
    patterns: Vec<Pattern>,
}

fn invalid() -> Error {
    Error::Invalid("invalid numeric five-field cron pattern".into())
}

fn field(spec: &str, lo: u32, hi: u32) -> Result<u64> {
    let number = |s: &str| s.parse::<u32>().map_err(|_| invalid());
    let mut mask = 0;
    for part in spec.split(',') {
        let (range, step) = match part.split_once('/') {
            Some((range, step)) => (range, number(step)?),
            None => (part, 1),
        };
        let (a, b) = if range == "*" {
            (lo, hi)
        } else if let Some((a, b)) = range.split_once('-') {
            (number(a)?, number(b)?)
        } else {
            let a = number(range)?;
            (a, if part.contains('/') { hi } else { a })
        };
        if step == 0 || a < lo || b > hi || a > b {
            return Err(invalid());
        }
        for i in (a..=b).step_by(step as usize) {
            mask |= 1 << i;
        }
    }
    Ok(mask)
}

impl Pattern {
    pub(crate) fn parse(mut body: &str) -> Result<Self> {
        let mut parts = [None; 5];
        while !body.is_empty() {
            let tag = body.chars().next().ok_or_else(invalid)?;
            let i = TAGS.find(tag).ok_or_else(invalid)?;
            body = &body[1..];
            let end = body
                .find(|c: char| c.is_ascii_alphabetic())
                .unwrap_or(body.len());
            if end == 0 || parts[i].replace(&body[..end]).is_some() {
                return Err(invalid());
            }
            body = &body[end..];
        }
        let [m, h, d, month, w] = parts.map(|part| part.unwrap_or("*"));
        let days = field(w, 0, 7)?;
        Ok(Self {
            fields: [
                field(m, 0, 59)?,
                field(h, 0, 23)?,
                field(d, 1, 31)?,
                field(month, 1, 12)?,
                days | ((days & 1) << 7),
            ],
            day_and: d.starts_with('*') || w.starts_with('*'),
        })
    }
    pub(crate) fn always(&self) -> bool {
        self.fields
            == [
                (1 << 60) - 1,
                (1 << 24) - 1,
                (1 << 32) - 2,
                (1 << 13) - 2,
                255,
            ]
    }
    pub(crate) fn matches(&self, t: &DateTime<Tz>) -> bool {
        let [m, h, d, month, w] = self.fields;
        let dom = d & (1 << t.day()) != 0;
        let dow = w & (1 << t.weekday().number_from_monday()) != 0;
        m & (1 << t.minute()) != 0
            && h & (1 << t.hour()) != 0
            && month & (1 << t.month()) != 0
            && if self.day_and { dom && dow } else { dom || dow }
    }
}

impl Calendar {
    pub fn encode(cron: &str) -> Result<String> {
        let parts: Vec<_> = cron.split_whitespace().collect();
        if parts.len() != 5
            || parts.iter().any(|part| {
                part.chars()
                    .any(|c| !c.is_ascii_digit() && !"*,-/".contains(c))
            })
        {
            return Err(invalid());
        }
        let mut compact = "1".to_owned();
        for (tag, part) in TAGS.chars().zip(parts) {
            if part != "*" {
                compact.push(tag);
                compact.push_str(part);
            }
        }
        Ok(compact)
    }
    pub fn parse(compact: &str, timezone: &str) -> Result<Self> {
        let body = compact.strip_prefix('1').ok_or_else(invalid)?;
        let zone = timezone
            .parse()
            .map_err(|_| Error::Invalid(format!("invalid timezone {timezone}")))?;
        let patterns = body.split(';').map(Pattern::parse).collect::<Result<_>>()?;
        Ok(Self { zone, patterns })
    }

    /// Look forward from the last applied timestamp, even for an idle bucket.
    /// Walk UTC minutes so a skipped or repeated local minute has Python's meaning.
    pub fn next(&self, ms: i64) -> Result<i64> {
        let local = |ms| {
            DateTime::from_timestamp_millis(ms)
                .map(|t| t.with_timezone(&self.zone))
                .ok_or_else(invalid)
        };
        let mut at = ms
            .div_euclid(MINUTE)
            .checked_mul(MINUTE)
            .ok_or(Error::Overflow)?;
        let mut prev = local(at)?;
        for _ in 0..(366 * 24 * 60 * 8) {
            at += MINUTE;
            let now = local(at)?;
            if self
                .patterns
                .iter()
                .any(|p| p.matches(&now) && !p.matches(&prev))
            {
                return Ok(at);
            }
            prev = now;
        }
        Err(Error::Unsupported(
            "calendar has no reset within eight years".into(),
        ))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn compact_and_edges() {
        let compact = Calendar::encode("0-5 0 * * 1-5").unwrap();
        assert_eq!(compact, "1m0-5h0w1-5");
        let calendar = Calendar::parse(&compact, "UTC").unwrap();
        // Epoch Thursday, then Friday, then Monday.
        assert_eq!(calendar.next(0).unwrap(), 86400000);
        assert_eq!(calendar.next(86400000).unwrap(), 4 * 86400000);
        let ny = Calendar::parse("1m0h0", "America/New_York").unwrap();
        assert_eq!(ny.next(0).unwrap(), 5 * 3600000);
        assert!(Calendar::parse("1m60", "UTC").is_err());
    }

    #[test]
    fn steps_observe_rising_edges_and_reject_ambiguous_fields() {
        let calendar = Calendar::parse(&Calendar::encode("*/15 * * * *").unwrap(), "UTC").unwrap();
        assert_eq!(calendar.next(0).unwrap(), 15 * MINUTE);
        assert_eq!(calendar.next(15 * MINUTE).unwrap(), 30 * MINUTE);
        for invalid in ["1m", "1m5m2", "1m*/0", "1w8", "1m*m5"] {
            assert!(Calendar::parse(invalid, "UTC").is_err(), "{invalid}");
        }
        for invalid in ["0 0 * *", "0 0 * JAN *"] {
            assert!(Calendar::encode(invalid).is_err());
        }
    }

    #[test]
    fn impossible_calendar_stops_at_the_search_horizon() {
        let february_31 = Calendar::parse("1m0h0D31M2", "UTC").unwrap();
        assert!(matches!(february_31.next(0), Err(Error::Unsupported(_))));
    }
}
