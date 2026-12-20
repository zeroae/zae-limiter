//! Exact fill-instant arithmetic. Z = fill_time_ms * undivided_refill_milli.
//! The balance unit is 1 / (shard_count * period_ms) millitokens.
use crate::{Error, Limit, Result, model::MAX_NUMBER, schedule::Params, schema::*};

pub(crate) fn stored(x: i128) -> Result<i128> {
    if (-MAX_NUMBER..=MAX_NUMBER).contains(&x) {
        Ok(x)
    } else {
        Err(Error::Overflow)
    }
}

// floor(balance * to / from), splitting before multiplying to avoid overflow
// and rounding toward debt on a fractional conversion.
fn convert(balance: i128, from: i128, to: i128) -> Result<i128> {
    let fraction = balance
        .rem_euclid(from)
        .checked_mul(to)
        .ok_or(Error::Overflow)?
        / from;
    balance
        .div_euclid(from)
        .checked_mul(to)
        .and_then(|v| v.checked_add(fraction))
        .ok_or(Error::Overflow)
}

#[derive(Clone, Copy, Debug)]
pub(crate) struct Fill {
    pub z: i128,
    pub params: Params,
    pub shards: ShardCount,
}
impl Fill {
    pub fn stamp(self, t: i64) -> Result<i128> {
        stored(
            i128::from(t)
                .checked_mul(self.params.ra)
                .ok_or(Error::Overflow)?,
        )
    }
    pub fn unit(self) -> i128 {
        self.params.rp * self.shards.divisor()
    }
    pub fn capacity(self) -> i128 {
        self.params.cp * self.params.rp
    }
    pub fn balance(self, t: i64) -> Result<i128> {
        let lag = self
            .z
            .checked_sub(self.stamp(t)?)
            .ok_or(Error::Overflow)?
            .max(0);
        Ok(self.capacity() - lag)
    }
    /// Convert to the destination's units without capping at its per-shard capacity.
    pub(crate) fn balance_in_units(self, t: i64, to: i128) -> Result<i128> {
        convert(self.balance(t)?, self.unit(), to)
    }
    pub fn set_balance(&mut self, units: i128, t: i64) -> Result<()> {
        let debt = self
            .capacity()
            .checked_sub(units.min(self.capacity()))
            .ok_or(Error::Overflow)?;
        self.z = stored(self.stamp(t)?.checked_add(debt).ok_or(Error::Overflow)?)?;
        Ok(())
    }
    pub fn rebase(&mut self, params: Params, count: ShardCount, t: i64) -> Result<()> {
        let mut next = Self {
            params,
            shards: count,
            z: 0,
        };
        next.set_balance(self.balance_in_units(t, next.unit())?, t)?;
        *self = next;
        Ok(())
    }
    /// Split the surplus above the parent's new share. Debt stays with its owner.
    pub fn split(mut self, t: i64) -> Result<(Self, Self)> {
        let doubled = self.balance(t)?.checked_mul(2).ok_or(Error::Overflow)?;
        self.shards = self.shards.doubled()?;
        let mut child = self;
        self.set_balance(doubled, t)?;
        child.set_balance((doubled - self.capacity()).max(0), t)?;
        Ok((self, child))
    }

    /// Returns whether the write must pin the original balance (conversion
    /// or schedule change) instead of issuing a speculative relative debit.
    pub fn project(
        limit: &Limit,
        item: &Item,
        count: ShardCount,
        now: i64,
        empty: bool,
    ) -> Result<(Self, bool)> {
        let fi = format!("b_{}_fi", limit.name);
        let tk = format!("b_{}_tk", limit.name);
        let present = item.contains_key(&fi);
        let legacy = !present && item.contains_key(&tk);
        let rf = optional(item, "rf")?.unwrap_or(now);
        let mut expressed = if present {
            optional(item, "xi")?.unwrap_or(rf)
        } else if legacy {
            rf
        } else {
            now
        };
        let mut fill = Self {
            z: 0,
            params: limit.effective(expressed)?,
            shards: count,
        };
        if limit.name == "wcu" && item.contains_key("b_wcu_cp") {
            fill.params = Params {
                cp: number(item, "b_wcu_cp")?,
                ra: number(item, "b_wcu_ra")?,
                rp: number(item, "b_wcu_rp")?,
            };
            if [fill.params.cp, fill.params.ra, fill.params.rp]
                .iter()
                .any(|v| !(1..=1_000_000_000_000).contains(v))
            {
                return Err(Error::Corrupt("invalid WCU parameters".into()));
            }
        }
        if present {
            fill.z = number(item, &fi)?;
        } else if legacy {
            let balance = number(item, &tk)?
                .checked_mul(fill.unit())
                .ok_or(Error::Overflow)?;
            fill.set_balance(balance, expressed)?;
        } else {
            fill.set_balance(if empty { 0 } else { fill.capacity() }, now)?;
        }
        let mut changed = !present;
        if let Some(schedule) = &limit.schedule {
            while expressed < now {
                let Some(t) = schedule.boundary(expressed, now)? else {
                    break;
                };
                fill.rebase(limit.effective(t)?, count, t)?;
                expressed = t;
                changed = true;
            }
        }
        Ok((fill, changed))
    }

    pub fn retry(mut self, limit: &Limit, amount: i128, now: i64) -> Result<Option<i128>> {
        let mut at = now;
        // Bound the forecast for recurring windows. A real change always
        // takes precedence over a flat-rate estimate extending past it.
        for _ in 0..128 {
            let wanted = amount.checked_mul(self.unit()).ok_or(Error::Overflow)?;
            let deficit = wanted
                .checked_sub(self.balance(at)?)
                .ok_or(Error::Overflow)?;
            let wait = if wanted > self.capacity() {
                None
            } else {
                Some((deficit.max(0) + self.params.ra - 1) / self.params.ra)
            };
            let elapsed = i128::from(at - now);
            let Some(schedule) = &limit.schedule else {
                return Ok(wait.map(|w| w + elapsed));
            };
            let next = schedule.deadline(at)?;
            if let Some(w) = wait
                && w < i128::from(next - at)
            {
                return Ok(Some(w + elapsed));
            }
            at = next;
            self.rebase(limit.effective(at)?, self.shards, at)?;
        }
        Ok(None)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Schedule, ScheduleEntry};
    use proptest::prelude::*;

    proptest! {
        #[test]
        fn split_conserves_fractional_credit_and_debt(
            capacity in 1i64..=10_000, period in 1i64..=86_400,
            exponent in 0u32..5, fraction in -30_000i128..=10_000,
            now in 0i64..=4_000_000_000_000,
        ) {
            let mut bucket = Fill {
                z: 0,
                params: Limit::custom("r", capacity, 1, period).base(),
                shards: ShardCount::new(1 << exponent).unwrap(),
            };
            // Include sub-millitoken fractions and balances below minus one capacity.
            let before = (bucket.capacity() - 1) * fraction / 10_000;
            bucket.set_balance(before, now).unwrap();
            let (parent, child) = bucket.split(now).unwrap();
            let kept = parent.balance(now).unwrap();
            let moved = child.balance(now).unwrap();
            prop_assert_eq!(parent.unit(), 2 * bucket.unit());
            prop_assert_eq!(child.unit(), parent.unit());
            prop_assert_eq!(kept + moved, 2 * before);
            prop_assert!(moved >= 0 && moved <= child.capacity());
            prop_assert!(moved == 0 || kept == parent.capacity());
            prop_assert_eq!(kept.min(0), 2 * before.min(0));
        }

        #[test]
        fn scheduled_refill_matches_a_minute_by_minute_ledger(
            base in (1i64..=500, 1i64..=50, 1i64..=500),
            alternate in (1i64..=500, 1i64..=50, 1i64..=500),
            exponent in 0u32..=5, initial in -500_000i64..=500_000,
            minutes in 1i64..=10, tail in 0i64..60_000,
        ) {
            let (cp, ra, rp) = alternate;
            let entry = ScheduleEntry::absolute("*/2 * * * *", Some(cp), Some(ra), Some(rp)).unwrap();
            let rate = Limit::custom("r", base.0, base.1, base.2)
                .with_schedule(Schedule::new("UTC", [entry]).unwrap()).unwrap();
            let width = ShardCount::new(1 << exponent).unwrap();
            let item = Item::from([("rf".into(), n(0)), ("b_r_tk".into(), n(initial))]);
            let now = minutes * 60_000 + tail;
            let (actual, _) = Fill::project(&rate, &item, width, now, false).unwrap();

            // Hold the balance directly, with denominator width * period_ms.
            // Floor only when changing units, including for negative balances.
            let mut units = i128::from(initial) * width.divisor() * i128::from(rp) * 1000;
            let mut previous_period = rp;
            for minute in 0..=minutes {
                let (capacity, refill, period) = if minute % 2 == 0 { alternate } else { base };
                units = (units * i128::from(period)).div_euclid(i128::from(previous_period));
                let elapsed = if minute == minutes { tail } else { 60_000 };
                units += i128::from(elapsed * refill) * 1000;
                units = units.min(i128::from(capacity * period) * 1_000_000);
                previous_period = period;
            }
            prop_assert_eq!(actual.unit(), width.divisor() * i128::from(previous_period) * 1000);
            prop_assert_eq!(actual.balance(now).unwrap(), units);
        }
    }

    #[test]
    fn retry_forecast_stops_when_no_scheduled_share_can_serve_the_request() {
        let entry = ScheduleEntry::scale("*/2 * * * *", 500).unwrap();
        let rate = Limit::per_minute("r", 10)
            .with_schedule(Schedule::new("UTC", [entry]).unwrap())
            .unwrap();
        let (fill, _) = Fill::project(&rate, &Item::new(), ShardCount::ONE, 0, false).unwrap();
        assert_eq!(fill.retry(&rate, 10_001, 0).unwrap(), None);
        assert_eq!(fill.retry(&rate, 6_000, 0).unwrap(), Some(66_000));
    }

    #[test]
    fn retry_at_a_boundary_observes_the_new_capacity_first() {
        let entry = ScheduleEntry::scale("1 * * * *", 500).unwrap();
        let rate = Limit::per_minute("r", 10)
            .with_schedule(Schedule::new("UTC", [entry]).unwrap())
            .unwrap();
        let (empty, _) = Fill::project(&rate, &Item::new(), ShardCount::ONE, 0, true).unwrap();
        // An empty bucket would first fill at minute one, exactly when the
        // ceiling falls to five. At minute two it can start earning the rest.
        assert_eq!(empty.retry(&rate, 10_000, 0).unwrap(), Some(150_000));
        assert_eq!(empty.retry(&rate, 9_999, 0).unwrap(), Some(59_994));
    }

    #[test]
    fn corrupt_wcu_parameters_cannot_drive_refill_arithmetic() {
        let wcu = Limit::per_second("wcu", 1000);
        for key in ["b_wcu_cp", "b_wcu_ra", "b_wcu_rp"] {
            let mut item = Item::from([
                ("b_wcu_cp".into(), n(1_000_000)),
                ("b_wcu_ra".into(), n(1_000_000)),
                ("b_wcu_rp".into(), n(1000)),
            ]);
            item.insert(key.into(), n(0));
            assert!(matches!(
                Fill::project(&wcu, &item, ShardCount::ONE, 0, false),
                Err(Error::Corrupt(_))
            ));
        }
    }

    #[test]
    fn repeated_splits_preserve_sub_millitoken_balances_and_debt() {
        let params = Limit::custom("r", 7, 1, 3600).base();
        let mut parent = Fill {
            params,
            z: 0,
            shards: ShardCount::ONE,
        };
        for balance in [-8001, 0, 1001, parent.capacity() - 1, parent.capacity()] {
            parent.set_balance(balance, 1).unwrap();
            let mut slots = vec![parent];
            for width in [2, 4, 8, 16, 32] {
                slots = slots
                    .into_iter()
                    .flat_map(|s| {
                        let (a, b) = s.split(1).unwrap();
                        [a, b]
                    })
                    .collect();
                assert_eq!(
                    slots.iter().map(|s| s.balance(1).unwrap()).sum::<i128>(),
                    balance * width
                );
                assert!(slots.iter().skip(1).all(|s| s.balance(1).unwrap() >= 0));
            }
        }
    }
}
