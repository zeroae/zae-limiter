//! Differential test of the actual DynamoDB writes. A frozen clock means
//! the oracle needs only signed addition, independent of the shard layout.
use proptest::{
    prelude::*,
    test_runner::{Config, RngSeed, TestRunner},
};
use std::sync::atomic::{AtomicUsize, Ordering};
use uuid::Uuid;
use zae_limiter::{ClientContext, Error, Limit, RateLimiter, Request, Result, blocking};

#[derive(Debug)]
enum Step {
    Spend(i64, i64, i64),
    Adjust(i64, i64),
    Abort {
        initial: i64,
        extra: i64,
        split: bool,
    },
    Reject(bool),
    Raise,
    Collapse,
}

fn steps() -> impl Strategy<Value = Vec<Step>> {
    prop::collection::vec(
        prop_oneof![
            3 => (0..16i64, 0..12i64, 0..5i64).prop_map(|(a,b,c)| Step::Spend(a,b,c)),
            1 => (1..80i64, 0..25i64).prop_map(|(a,b)| Step::Adjust(a,b)),
            3 => (1..14i64, 0..6i64, any::<bool>()).prop_map(|(initial,extra,split)| Step::Abort { initial, extra, split }),
            2 => any::<bool>().prop_map(Step::Reject),
            2 => Just(()).prop_map(|_| Step::Raise),
            1 => Just(()).prop_map(|_| Step::Collapse),
        ],
        5..13,
    )
}

struct Frozen {
    version: String,
    draw: AtomicUsize,
}
impl ClientContext for Frozen {
    fn now_ms(&self) -> Result<i64> {
        Ok(1_800_000_000_000)
    }
    fn reader_version(&self) -> &str {
        &self.version
    }
    fn select_shard(
        &self,
        _: &str,
        _: &str,
        width: usize,
        _: i64,
        _: (bool, Option<&str>),
    ) -> Result<usize> {
        // Replay the same sequence of non-root draws on every shrink.
        Ok(self.draw.fetch_add(1, Ordering::Relaxed) % width)
    }
}

fn api(capacity: i64, tokens: i64, calls: i64) -> Request {
    Request::new("api", [("tokens", tokens), ("calls", calls)]).with_limits([
        Limit::per_day("tokens", capacity),
        Limit::quota("calls", 32, 3600),
    ])
}

fn budget(units: i64) -> Request {
    Request::new("budget", [("units", units)]).with_limits([Limit::per_hour("units", 50)])
}

fn balances(client: &blocking::RateLimiter, entity: &str, capacity: i64) -> Result<[i128; 3]> {
    let mut values = client.check(entity, api(capacity, 0, 0))?;
    values.extend(client.check(entity, budget(0))?);
    Ok(["tokens", "calls", "units"].map(|name| {
        values
            .iter()
            .find(|s| s.limit.name == name)
            .unwrap()
            .available_milli
    }))
}

#[test]
#[ignore = "run by the wheel interoperability suite on a disposable DynamoDB Local table"]
fn generated_histories_conserve_every_millitoken() -> Result<()> {
    let (client, table) = super::local_table();
    let version = std::env::var("ZAE_TEST_READER_VERSION")
        .unwrap_or_else(|_| env!("CARGO_PKG_VERSION").to_owned());
    let limiter = blocking::block_on(RateLimiter::connect(client, table, "default"))?;
    let mut config = Config::default();
    // Keep the network suite short and reproducible. Honor proptest's
    // normal overrides for longer runs and replaying a different seed.
    if std::env::var_os("PROPTEST_CASES").is_none() {
        config.cases = 20;
    }
    if config.rng_seed == RngSeed::Random {
        config.rng_seed = RngSeed::Fixed(0x5aae_2026);
    }
    TestRunner::new(config)
        .run(
            &(17..100i64, any::<bool>(), steps()),
            |(capacity, speculative, history)| {
                // Shrinks must always replay against pristine rows, never the previous attempt.
                let entity = format!("trace-{}", Uuid::new_v4());
                let client: blocking::RateLimiter = limiter
                    .clone()
                    .with_context(Frozen {
                        version: version.clone(),
                        draw: AtomicUsize::new(0),
                    })
                    .with_speculative_writes(speculative)
                    .into();
                client
                    .acquire_many(&entity, vec![api(capacity, 0, 0), budget(0)])?
                    .commit()?;
                let mut ledger = [capacity, 32, 50];
                let mut width = 1;
                for step in history {
                    match step {
                        Step::Spend(a, b, c) => {
                            let result =
                                client.acquire_many(&entity, vec![api(capacity, a, b), budget(c)]);
                            match result {
                                Ok(lease) => {
                                    // An aggregate may include another slot's debt. On a
                                    // single slot, admission must never create debt.
                                    if width == 1 {
                                        prop_assert!(
                                            [a, b, c]
                                                .into_iter()
                                                .zip(ledger)
                                                .all(|(debit, available)| debit == 0
                                                    || debit <= available)
                                        );
                                    }
                                    lease.commit()?;
                                    for (balance, debit) in ledger.iter_mut().zip([a, b, c]) {
                                        *balance -= debit;
                                    }
                                }
                                Err(Error::Exceeded(statuses)) => {
                                    // Multiple required limits must fit on the same slot.
                                    prop_assert!(statuses.iter().any(|s| s.exceeded));
                                    if width == 1 {
                                        prop_assert!(
                                            [a, b, c]
                                                .into_iter()
                                                .zip(ledger)
                                                .any(|(n, available)| n > 0 && n > available)
                                        );
                                    }
                                }
                                Err(error) => return Err(error.into()),
                            }
                        }
                        Step::Adjust(a, b) => {
                            let mut lease = client.acquire(&entity, api(capacity, 0, 0))?;
                            lease.adjust(
                                "api",
                                [("tokens".into(), a), ("calls".into(), b)].into(),
                            )?;
                            lease.commit()?;
                            ledger[0] -= a;
                            ledger[1] -= b;
                        }
                        Step::Abort {
                            initial,
                            extra,
                            split,
                        } => {
                            let result = client.acquire(&entity, api(capacity, initial, 1));
                            match result {
                                Ok(mut lease) => {
                                    if split && width < 32 {
                                        width *= 2;
                                        prop_assert_eq!(
                                            client.raise_shards(&entity, "api")?,
                                            width
                                        );
                                    }
                                    match lease.consume("api", [("tokens".into(), extra)].into()) {
                                        Ok(()) | Err(Error::Exceeded(_)) => (),
                                        Err(error) => return Err(error.into()),
                                    }
                                    // Buffered adjustments must be discarded, never refunded.
                                    lease.adjust("api", [("tokens".into(), 11)].into())?;
                                    lease.rollback()?;
                                }
                                Err(Error::Exceeded(_)) => (),
                                Err(error) => return Err(error.into()),
                            }
                        }
                        Step::Reject(second_resource) => {
                            let requests = if second_resource {
                                vec![api(capacity, 1, 1), budget(51)]
                            } else {
                                vec![budget(1), api(capacity, 1, 33)]
                            };
                            prop_assert!(matches!(
                                client.acquire_many(&entity, requests),
                                Err(Error::Exceeded(_))
                            ));
                        }
                        Step::Raise if width < 32 => {
                            prop_assert_eq!(client.raise_shards(&entity, "api")?, width * 2);
                            width *= 2;
                        }
                        Step::Raise => (),
                        Step::Collapse => {
                            prop_assert_eq!(client.collapse_shards(&entity, "api")?, 1);
                            // Only a real collapse grants a new quota period.
                            if width > 1 {
                                ledger[1] = 32;
                            }
                            width = 1;
                        }
                    }
                    prop_assert_eq!(
                        balances(&client, &entity, capacity)?,
                        ledger.map(|n| i128::from(n) * 1000),
                        "after {:?}",
                        step
                    );
                }
                Ok(())
            },
        )
        .unwrap();
    Ok(())
}
