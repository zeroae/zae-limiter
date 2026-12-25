# Write-on-Enter Invariant (Issue #309)

## Rule

The `acquire()` context manager MUST write initial token consumption to DynamoDB **before** yielding the lease. Tokens must be immediately visible to concurrent callers.

## Required Flow

```python
# CORRECT: write on enter
lease = await self._do_acquire(...)  # READ: fetch buckets, try_consume locally
await lease._commit_initial()  # WRITE: persist consumption via transact_write()
try:
    yield lease  # User code runs here
    await lease._commit_adjustments()  # WRITE: adjustment deltas via write_each() (no-op if none)
except Exception:
    await lease._rollback()  # WRITE: compensating deltas via write_each()
    raise
except BaseException:
    lease._close_keeping_consumption()  # no write: a cancelled block keeps its consumption (#869)
    raise
```

## Prohibited Pattern

```python
# WRONG: write on exit (creates phantom consumption window)
try:
    yield lease  # User code runs with stale DynamoDB state
    await lease._commit()  # Other callers over-admitted during this window
except Exception:
    await lease._rollback()  # No-op rollback (nothing was written)
    raise
```

## Why

With write-on-exit, there is a window between enter and exit where:
- Tokens appear consumed locally but are NOT consumed in DynamoDB
- Concurrent callers see stale (higher) token counts and may over-admit
- The window grows with the duration of work inside the context manager

## Key Invariants

1. `RateLimitExceeded` is raised BEFORE any write of **consumption** — nothing a rejected request asked for is ever debited. Four documented writes may precede a rejection, and none admits anything. The first is the **ADR-145 quota move**, committed with nothing consumed: a pass that creates or seeds a quota shard whose slot a sibling covers plans a move off that sibling; if the acquire is then rejected, `RateLimiter._commit_rejected_moves` undoes every in-memory debit and commits the same transaction (recipient plus donor debit, every `consumed = 0`) so the moved tokens are not lost, then raises. If that commit fails, nothing was written (the transaction is atomic) and the rejection stands. The second is planning's own **count raise** (`Repository._freeze_and_raise_shard_counts`, design §8 R5): before a fresh grant, a sibling whose stored `shard_count` lags is raised to the planned count, freezing a legacy grant size onto it — no `tk` moves. The same freeze also runs after that move commit when it created a shard a racing doubling overtook (`Repository.repair_created_quota_shard`, design §8 R7): a count raise on the new shard, no `tk`. The third is the **stamp correction** (ADR-151 decisions 4 and 8, review E1): a pass that read config uncached and is rejected sends one stamp-only write per existing item whose `bypass` / `b_{name}_soft` stamps disagree with that config (`RateLimiter._fix_rejected_stamps` → `Repository.fix_bucket_stamps`), each pinned on its value as read — no `tk`, `tc`, `rf` or `vu`; skipped when a rejected move commit already carries the stamps; best effort, the rejection stands. The fourth is a **shard created empty** (ADR-156, #821): a dripping shard the slow path creates while others of its bucket exist starts empty, rejects the request, and is still written by the same commit with nothing consumed (`limiter._commits_when_rejected`), or it would never exist to refill and every request drawn to it would be rejected again. The pre-ADR-145 writes — the #587 reclaim clamp and the #633 `persist_seed` — no longer exist

   A **multi-resource acquire** (ADR-148) holds this at the end of the acquire, not at every
   instant. Its fast-path writes for every resource go out together, so a resource admitted
   while another is rejected (or disabled, or erroring) is debited and then refunded before the
   exception reaches the caller — visible to concurrent callers for up to two round trips. That
   can only under-admit them, the same accepted cost as the cascade fast rejection's child
   compensation. Its slow path commits every part in one transaction, so there nothing is
   written on a rejection except the parts' ADR-145 moves, committed with nothing consumed.
2. `_commit_initial()` writes all consumption (child + parent if cascade) atomically via `transact_write()`
3. `_commit_adjustments()` is a no-op when no `adjust()` or `release()` calls were made. `consume()` is not an adjustment (ADR-153, #822): each call is admitted as `acquire()` admits a request (the speculative write, else the slow path) and committed before it returns, so it holds this invariant itself. A rejected call debits nothing and leaves the lease open; a landed one is kept on the lease (`Lease._consumes`), refunded by `_rollback()`, never refunded once `_commit_adjustments()` has started (#682), and reported in `lease.consumed`. Deferring it to exit let two leases each pass against their own stale state (18 admitted against 10)
4. `_commit_adjustments()` and `_rollback()` use `write_each()` (independent single-item writes, 1 WCU each) since they produce ADD operations that do not require cross-item atomicity; the one exception is a fill instant's return whose shard was raised since its debit, spread over that shard and the shards split from it in one transaction when it reaches more than one (#857, `Repository._return_after_raise`); a credit is conditioned on staying within the ceiling and, failing that, re-issued with `vu = 0` in the same write (`lease.write_credit`, #721); every adjust requires the item to exist (a refund never creates a stub), and a quota credit lands only in its debit's period, else it is dropped
5. `_rollback()` restores only what `_commit_initial()` wrote, and **never runs once an adjustment commit has started** (#682). `_commit_adjustments()` runs after the caller's code finished, so the work happened: it marks the lease committed before its first write, and a write that fails leaves the items that landed with their adjustment and the rest with their initial consumption, then re-raises. Rolling back there refunded the initial consumption on top of an adjustment that had already landed
6. Rollback failure is logged but does not mask the original exception
7. An acquire cancelled **before its lease is yielded** refunds every debit known to have landed, then re-raises the cancellation unchanged (#869): the request was never admitted. The refund handlers on that path catch `BaseException` (`asyncio.CancelledError`; in the sync twin `KeyboardInterrupt` and gevent's `Timeout` / `GreenletExit`), and `_commit_initial()` rolls its own lease back when it is cancelled after its commit landed. A write still in flight is never refunded (#731). The handler around `yield lease` above catches `Exception` only, by decision (#869): a cancellation inside the lease body keeps its consumption and writes nothing at the exit, neither a rollback nor the block's adjustments, since work cancelled midway has probably used its tokens upstream already. A second handler closes the lease without writing (`Lease._close_keeping_consumption`), so it takes no `consume()` or adjustment afterwards
