# ADR-135: Scheduled limits are resolved at read time

Status: Accepted

Some limits must change with the hour, the day of the week or the calendar. Without schedules, an
operator needs a job that rewrites the limits at each change, and the old limit stays in force until
that job has run.

So a limit can carry a cron schedule. The schedule is copied onto the bucket item, beside the
limit's base values: its capacity, refill amount and refill period. Whoever reads the bucket works
out the values in force at that moment from the two. No job has to rewrite a bucket when a window
opens or closes, and an idle bucket costs nothing. The schedule never overwrites the base values, so
an operator can change them at any time and the schedule still applies to the new ones.

An entry says how the limit differs while the current minute matches its cron pattern. The first
entry that matches wins, and when none matches the base values are in force. A limit can also have a
reset schedule, which says when its whole allowance comes back.
[ADR-137](137-reset-replaces-drip.md) and [ADR-138](138-fixed-reset-windows-only.md) cover those.

The fast path reads no config for this, because the item has the schedule. When a window has opened
or closed since a shard was last brought up to date, an enforced request that spends the scheduled
limit there is sent to the slow path, which brings the shard up to date. A limit that drips refills
at the rate of each window it passed through. On the slow path, such a limit uses the schedule on
its item, and a quota uses the one in the config. A changed schedule is written to the buckets in
use, as any other change of a limit is ([ADR-153](153-admission-contract-for-dripping-limits.md)).

## Considered Options

- **A job in the stack that rewrites the limits at each change**, started by EventBridge. It would
  write to every affected bucket at each change, and the change would take effect only as punctually
  as the scheduler and the Lambda function run.
- **A schedule stored once, which the buckets refer to.** Each reader would need one more read to
  find it.
- **A schedule in the config alone.** The aggregator reads the bucket and no config, so it would not
  know the schedule.
- **The values in force stored on the bucket.** They would overwrite the base values, which are
  needed to work out the next window.
- **Cron entries that mark when a value changes, not when it holds.** The limit in force would then
  depend on which changes had already fired.
- **One timezone for a namespace, or UTC only.** A namespace can span regions, and business hours
  written in UTC move by an hour when the local clocks change.
- **A reset that deletes the bucket** (#471). The bucket's counter of consumed tokens would be lost
  with it, and usage snapshots are computed from that counter
  ([ADR-010](010-total-consumed-counter.md)).

## Consequences

- Nothing runs when a window opens or closes, so a bucket item read straight from the table can show
  the balance of an earlier window. `check_availability()` works out the current one.
- Both Lambda packages carry the timezone database, because the Lambda runtime may not have one.
