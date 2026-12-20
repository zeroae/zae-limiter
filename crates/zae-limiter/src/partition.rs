//! The physical shard and the divisor of a quota grant can differ after a
//! raise. Keep both validated, and never construct a slot outside its bucket.
use crate::{Error, Result};

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub(crate) struct ShardCount(u16);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct Shard {
    id: u16,
    count: ShardCount,
}

impl ShardCount {
    pub const ONE: Self = Self(1);
    /// Creation cap. Older deployments could double beyond it.
    pub const MAX: Self = Self(32);
    pub const LEGACY_MAX: Self = Self(1 << 15);

    pub fn new(value: i64) -> Result<Self> {
        if !(1..=i64::from(Self::LEGACY_MAX.0)).contains(&value)
            || !(value as u16).is_power_of_two()
        {
            return Err(Error::Corrupt(format!("invalid shard count {value}")));
        }
        Ok(Self(value as u16))
    }

    pub fn get(self) -> usize {
        usize::from(self.0)
    }
    pub fn divisor(self) -> i128 {
        i128::from(self.0)
    }
    pub fn share(self, capacity_milli: i128) -> i128 {
        capacity_milli / self.divisor()
    }

    pub fn doubled(self) -> Result<Self> {
        if self >= Self::MAX {
            return Err(Error::Invalid("shard limit reached".into()));
        }
        Ok(Self(self.0 * 2))
    }
    pub fn root(self) -> Shard {
        Shard { id: 0, count: self }
    }
    pub fn slot(self, id: usize) -> Result<Shard> {
        if id >= self.get() {
            return Err(Error::Invalid("shard outside bucket".into()));
        }
        Ok(Shard {
            id: id as u16,
            count: self,
        })
    }

    // A quota granted at an earlier doubling still covers its descendants.
    pub fn grant(self, value: i64) -> Result<Self> {
        let old = Self::new(value)?;
        if old > self {
            return Err(Error::Corrupt(
                "quota grant exceeds current shard count".into(),
            ));
        }
        Ok(old)
    }

    pub fn legacy_grant(mut self, capacity: i128, remaining: i128) -> Self {
        while self > Self::ONE && remaining > self.share(capacity) {
            self.0 /= 2;
        }
        self
    }
}

impl Shard {
    pub fn id(self) -> usize {
        usize::from(self.id)
    }
    pub fn count(self) -> ShardCount {
        self.count
    }
    pub fn split_off(self) -> Result<Self> {
        self.count.doubled()?.slot(self.id() + self.count.get())
    }
    pub fn covers(self, other: Self, grant: ShardCount) -> bool {
        self.count == other.count && grant <= self.count && self.id % grant.0 == other.id % grant.0
    }
}

/// The two legs of one quota transfer. The donor alone keeps any debt.
pub(crate) struct QuotaTransfer {
    pub remaining: i128,
    pub moved: i128,
}
impl QuotaTransfer {
    pub fn new(balance: i128, share: i128) -> Result<Self> {
        if share < 0 {
            return Err(Error::Corrupt("negative quota share".into()));
        }
        let moved = balance.clamp(0, share);
        Ok(Self {
            remaining: balance - moved,
            moved,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use proptest::prelude::*;

    proptest! {
        #[test]
        fn funding_a_sequence_of_descendants_never_issues_new_allowance(
            capacity in 1i128..=1_000_000_000, used in 0i128..=1_500_000_000,
            draws in prop::collection::vec((0usize..32, 0i128..=1_000_000), 1..=31),
        ) {
            let mut balances = vec![capacity - used];
            let mut charged = used;
            for (draw, spend) in draws {
                let donor = draw % balances.len();
                balances[donor] -= spend;
                charged += spend;
                let before = balances[donor];
                let width = (balances.len() + 1).next_power_of_two();
                let share = capacity / width as i128;
                let transfer = QuotaTransfer::new(before, share).unwrap();
                balances[donor] = transfer.remaining;
                balances.push(transfer.moved);
                prop_assert_eq!(balances.iter().sum::<i128>() + charged, capacity);
                prop_assert_eq!(transfer.remaining.min(0), before.min(0));
                prop_assert!((0..=share).contains(&transfer.moved));
                prop_assert!(transfer.moved == share || transfer.remaining <= 0);
            }
        }
    }
    #[test]
    fn only_valid_doublings_and_slots_can_be_constructed() {
        for raw in -128..=256 {
            assert_eq!(
                ShardCount::new(raw).is_ok(),
                matches!(raw, 1 | 2 | 4 | 8 | 16 | 32 | 64 | 128 | 256)
            );
        }
        for raw in [1, 2, 4, 8, 16, 32] {
            let width = ShardCount::new(raw).unwrap();
            assert!(width.slot(width.get()).is_err());
            assert!(width.grant(raw * 2).is_err());
            for i in 0..width.get() {
                let parent = width.slot(i).unwrap();
                if width == ShardCount::MAX {
                    assert!(parent.split_off().is_err());
                    continue;
                }
                let child = parent.split_off().unwrap();
                let after = child.count().slot(i).unwrap();
                assert_eq!(child.id(), i + width.get());
                assert!(after.covers(child, width));
                assert!(!after.covers(child, child.count()));
            }
        }
    }

    #[test]
    fn legacy_widths_are_addressable_but_cannot_be_doubled() {
        for exp in 6..=15 {
            let raw = 1 << exp;
            let count = ShardCount::new(raw).unwrap();
            let last = count.get() - 1;
            assert_eq!(count.slot(last).unwrap().id(), last);
            assert!(count.slot(last + 1).is_err());
            assert!(count.doubled().is_err());
        }
        assert!(ShardCount::new(65_536).is_err());
    }

    #[test]
    fn a_quota_transfer_conserves_every_millitoken_including_debt() {
        for share in [0, 1, 499, 500, 501, 1000, 1_000_000] {
            for balance in -2048..=2048 {
                let transfer = QuotaTransfer::new(balance, share).unwrap();
                assert_eq!(transfer.remaining + transfer.moved, balance);
                assert!((0..=share).contains(&transfer.moved));
                assert_eq!(transfer.remaining.min(0), balance.min(0));
            }
        }
        assert!(QuotaTransfer::new(1, -1).is_err());
    }
}
