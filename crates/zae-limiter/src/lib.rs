#![doc = include_str!("../README.md")]
#![forbid(unsafe_code)]

pub mod blocking;
mod calendar;
mod dynamo;
mod engine;
mod fill;
mod lease;
mod model;
mod partition;
mod plan;
mod schedule;
mod schema;
mod shards;
pub use shards::Resize;
mod speculative;
pub use schedule::{Schedule, ScheduleEntry};
pub use speculative::{SpeculativeFailure, SpeculativeResult};

pub use engine::{ClientContext, RateLimiter};
pub use lease::Lease;
pub use model::{Amounts, Error, Limit, Request, Result, Status, Window};
