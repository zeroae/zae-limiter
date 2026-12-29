# ADR-140: The shards of a bucket share one session window

Status: Accepted

A session quota's window starts at the entity's own first use
([ADR-139](139-duration-reset-windows.md)). A busy bucket is split into shards, and each shard is an
item of its own with a share of the allowance ([ADR-133](133-client-shard-creation.md)). With a
reset schedule the shards agree without any message, because each reads the same clock and the same
cron. The start of a window is a stored value, so somebody has to tell the other shards.

The shards of a bucket share one window. If each shard had its own, no single answer to "when do I
get my allowance back" would be right, and for a session cap that answer is what a caller wants to
see.

The request that opens a window restores the share of its own shard in the same write. Then it
writes the new start to the other shards. It does not write a balance there, because it does not
know what they hold. A shard whose own window is still open does not take the new start. So when two
requests open a window at almost the same time on two shards, neither makes the other's shard
restore its share twice.

Each shard that takes the new start restores its own share when its balance is next brought up to
date. It does so once, however many windows have passed. The marker `wa` on the shard says which
window its balance belongs to, and a start newer than the marker means that the share is still to be
restored. The new start arrives together with a copy of the shard's counter of consumed tokens
(`wtc`). Tokens spent between then and the restore are taken off the share, so they count against
the new window. The aggregator restores a share in the same way, but it never opens a window.

The marker is needed because `rf`, the time at which the shard's balance was last brought up to
date, cannot say which window was applied. A client older than v0.15 sets `rf` from its own clock.
An item without the marker is still judged by `rf`. For its sake, no writer from v0.15 on moves `rf`
backward, or sets it before the start of the window that the item is in. Otherwise a client with a
slow clock would restore the share again on each request (#635).

When an enforced request creates another shard later, the client reads the window of shard 0 first.
When that window is still open, the new shard joins it. When it is over, or shard 0 has none, the
new shard opens a window, and the client tells the others. The read is strongly consistent, because
an older copy could show the window before, and the new shard would then get a full share on top of
the open window. What a shard that joins a window holds at first is decided in
[ADR-145](145-sharded-quota-conserves-allowance.md).

## Considered Options

- **A window for each shard, with nothing written to the others.** It would not admit more, but
  nobody could tell the caller one time for the reset.
- **The balance written together with the start.** The opener does not know what a shard holds.
  Setting the balance could erase what was just spent there, or give the shard its share twice.
- **A new start taken by each shard whose own start is older.** Two requests that open a window at
  almost the same time would reset each other's shard. In a test, a quota of 10 admitted 15.
- **`rf` alone to say that a window was applied.** We did this, and dropped it because the clock of
  a client older than v0.15 could make a shard restore its share twice in a window, or never.
- **The old balance set to zero when the new start arrives.** A positive `adjust()` can still leave
  a debt after that, and the restore would forgive it.
- **The end of the window stored, not its start.** The end depends on the duration too, so a stored
  end would be wrong once the duration had changed.

## Consequences

- Opening a window costs one more write for each other shard and session quota, and the next request
  on each of those shards can take the slow path. After that, a request inside the window costs what
  it costs on any other bucket. A bucket with one shard has no other shards to write to.
- Shards can have windows that start some milliseconds apart, after two requests opened one at
  almost the same time. A shard that the write did not reach opens its own window when it is next
  used. `check_availability()` reports the latest end.
