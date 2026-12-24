# Collapse over-sharded buckets (#747) — implementation plan

**Issue:** [#747](https://github.com/zeroae/zae-limiter/issues/747), milestone v1.0.0.
**Related:** #745 (stopped the runaway), #765 (manual runbook, v0.17.0), #848 (a clock lag still
raises the count on light traffic; its follow-on: swept shards come back empty), #840 (shard 0
created full beside siblings GSI3 has not listed yet).
**Status:** plan, owner decisions recorded (section 8); ADR-157 (Proposed) written; `design-validator` pass done, findings S1–S8 folded into 3.2–3.5. Next: PR 2 (`sgen` plumbing).

> **Changed by #859 (2026-12-22).** The flip, drain and fold described below (one `UpdateItem`,
> a `DeleteItem` per shard, then a separate return onto shard 0) lost a balance when a run
> stopped between a delete and the fold, and let undeleted shards admit beside shard 0's full
> rate. As built, the bucket is closed first (shard 0, then every shard below its count), one
> flip takes every closed balance of its generation in, and drain transactions delete the
> closed shards. ADR-157 and CLAUDE.md
> (Pre-Shard Buckets) describe the protocol; this plan is kept as the record of the first design.

## 1. What the issue asks, and what changed since it was filed

The issue was written against v0.16. Three things have moved since:

1. **Scope (owner comment, 2026-10-24).** v0.17.0 shipped only the manual runbook
   (`docs/operations/rate-limits.md#over-sharded-entities`: stop clients, delete every bucket
   item, restart). The command is still owed, and the comment names the reason: in the moto
   check, a client left running with a cached `shard_count` of 2048 recreated 20 shards at 2048.
   **The hard part of #747 is the client cache, not the deletion.**
2. **Fill instants (ADR-154/155/156, v0.18).** The issue's "dripping limits may simply restart
   each survivor at its new share; the refill clamp makes over-collection impossible" no longer
   holds: there is no refill clamp on a fill instant, and invariant 11 (ADR-153's bound) now
   covers dripping limits. ADR-156's raise conserves the total balance exactly, so the repair
   should too. It is the raise run backwards.
3. **Proposal (comment, 2026-12-14).** It adds a bucket generation token, "ask the table, not
   the cache" on `BUCKET_MISSING`, a guard on shard N > 0 creates, and a
   `Repository.reset_shards()` method with a CLI command. This plan keeps three of those parts
   (the generation, the guarded create, a library method with CLI parity) and changes two:

   | Proposal | This plan | Why |
   |---|---|---|
   | Random token; a different token **replaces** the cached count | **Monotonic** generation `sgen` (epoch ms, like ADR-150's `pgen`); only a **newer** one replaces the count, an older one is ignored | During a repair, old-generation shards still exist until they are deleted. With "different replaces", a client reading shard 0 (new token, count 1) and then an undeleted shard 1500 (old token, 2048) would flip back to 2048. That recreates the bug |
   | Delete every item, then recreate shard 0 full | Lower shard 0 **in place**, then drain each other shard into it, delete-with-`ALL_OLD` first | Delete-and-recreate grants up to one extra allowance and restarts every quota's period. It also depends on changing ADR-156's empty-create rule (Accepted). Draining keeps the balance exactly, which is what the issue's ADR-145 constraint asks for. It also makes pre-repair refunds legitimate rather than something to fence off (see 3.6) |

   The proposal's "on `BUCKET_MISSING`, run the sibling check whatever the cached count" fixes
   #848's follow-on (swept shards come back empty). That is a change to ADR-156 that #747 does
   not need. It stays in #848, coordinated with #840 (section 7).

## 2. Design summary

A **collapse** lowers one (entity, resource) bucket from `S` shards to **1** (decided; no
target-count option), keeping every dripping limit's total balance exactly and treating every
quota as an operator reset (ADR-149):

1. **Flip** shard 0 in one pinned write: `shard_count = 1`, `sgen = max(now, sgen + 1)`, its
   own dripping balances re-expressed at the new count, and each quota reset (section 3.3).
2. **Drain** every shard `i ≥ 1`: `DeleteItem` with `ReturnValues=ALL_OLD`, then fold each
   returned dripping balance onto shard 0 with an exact, pinned write. Quota balances on
   drained shards are dropped: the flip already reset the quota.
3. **Clients learn** the lower count from any item carrying a newer `sgen`. A stale client
   drawing a deleted shard is stopped by a `ConditionCheck` on shard 0 in its create
   transaction. It re-reads shard 0 and re-plans.

Order matters, and every failure point is safe:

- **Flip before drain.** Once shard 0 says 1, every upgraded client's create of shard
  `N ≥ 1` fails its guard, so drained shards are not recreated behind the drain.
- **Delete before fold.** The `ALL_OLD` image *is* the shard's final state, so no fence is
  needed on the drained shard. If the process dies between a delete and its fold, that shard's
  balance is lost: **under-admission, never over**.
- **Resumable.** A re-run finds shard 0 already at 1 and drains whatever shards `≥ 1`
  remain. A shard index at or above shard 0's count is an orphan by construction once the flip
  has landed.

## 3. Detailed design

### 3.1 Bucket generation `sgen` (new item attribute, `schema.BUCKET_FIELD_SGEN`)

- **Value:** epoch ms. Absent on every existing item, which reads as 0 (the oldest).
- **Written by:**
  - a fresh create of shard 0: `now_ms`;
  - a collapse flip: `max(now, stored + 1)`;
  - a create of shard N > 0: copied from the cached `sgen`, which the guard below pins equal to
    shard 0's;
  - an ADR-156 raise's `Put`s (copied from the parent, which already happens if the attribute is
    on the copy list in `shard_raise._new_shard`);
  - an aggregator Path 2 clone (copies shard 0's image).
- **Never written by:** the fast path, credits, returns, the param sync, fan-outs.
- **Client cache** (`Repository._learn_shard_count`): add `sgen=`, and keep a per-(ns, entity,
  resource) side cache of the newest generation seen (the `_owner_stamp_cache` pattern).
  - Newer generation: **replace** the cached count (it may go down). Forget that pair's
    rejection-cache entries (`RejectionCache.forget` for every shard ≥ the new count, or a new
    `forget_pair`) and its fill images (`FillImageCache`, the same).
  - Equal generation: `max`, as today (#439 rationale unchanged).
  - Older generation: ignore the count. This is what stops an undeleted shard from flipping the
    cache back.
- **Invariant 9** (entity cache has no expiry) gains a clause: a shard count is monotonic
  *within a bucket generation*. That clause is the new ADR's main content.

### 3.2 Guarded create of shard N > 0

The client's shard create (`build_composite_create` path in `lease._commit_initial`) already
runs in a transaction with ADR-150's owner `ConditionCheck`. It gains a guard on shard 0:

```
attribute_exists(PK) AND shard_count > :n AND (sgen = :g | attribute_not_exists(sgen))
AND (attribute_not_exists(rx) OR rx <= :now)
```

- **One operation per item (validator S1).** DynamoDB rejects a transaction with two
  operations on one item, and the ADR-145 donor `Update` for a new quota slot is often shard 0
  (slot 1 at `gc = 1` on the first doubling). When shard 0 is the donor, the guard terms are
  added to that `Update`'s own condition; otherwise a separate `ConditionCheck` is used. The
  guard also counts toward `_MAX_TRANSACT_ITEMS` in `_transaction_items`, so a multi-resource
  acquire plans it (D6 re-plan without moves already exists).
- **On cancellation by the guard:** one strongly consistent, projected `GetItem` of shard 0
  (`shard_count`, `sgen`; 1 RCU). **The re-read is authoritative (S6):** it replaces the
  cached count *and* `sgen`, whatever their order, so a client whose cached `sgen` is ahead of
  a re-created shard 0 cannot livelock. Then re-plan **once** on a shard drawn from the learned
  count (same shape as ADR-150's META re-plan).
- **A missing shard 0** cancels the create too. That is #840/#848 territory; the re-plan then
  creates shard 0 by today's rules.
- **A shard 0 created beside existing siblings inherits their generation (S6).**
  `sibling_shard_count` also returns the highest sibling's `sgen`; shard 0 stamps that, or `now`
  when it finds none. A TTL-swept shard 0 therefore never regresses clients' generation or
  strands its siblings.
- **Aggregator Path 2 and raises carry the same guard (S3).** A Path 2 clone's transaction
  gains the shard-0 guard against the **stream image's** count and `sgen`, so a late or
  redelivered record for an old doubling cannot resurrect a drained shard. `plan_raise` (client
  and aggregator) requires shard 0's stored count to **equal** the `old_count` it raises from,
  pinned with `sgen`, so a stale raise cannot re-raise a collapsed bucket.
- **Cost:** +2 WCU on every shard N > 0 create (once per shard), 0 on the hot path. A guard
  `ConditionCheck` locks shard 0 against concurrent fast-path writes: a conflict is retried
  like ADR-150's. Update the CLAUDE.md pricing line for "Client shard create".
- The quota repair (`repair_created_quota_shard`, R7) stays: the guard does not replace its
  overtaking-doubling case.

### 3.3 The flip (pure planner `zae_limiter/shard_lower.py`, beside `shard_raise.py`)

**The flip reads only shard 0** (S8). Dripping balances of other shards arrive through the
drain's `ALL_OLD` images and quotas are reset, so no all-shard read precedes it, and **no raise
marker fences shard 0**: once the flip lands, `shard_count = 1` blocks every create through the
3.2 guard, and a shard created before the flip is found by the drain. (A marker would add ~2 s
of contended 429s and could not outlast a 2048-slot read anyway.)

The planner is pure, like `plan_raise`, and takes `(shard 0 image, now)`. It returns one
`UpdateItem` for shard 0, pinned like ADR-155 on everything it read: each `b_{n}_fi` (or `tk`),
`cp`/`ra`/`rp`/`b_{n}_sched`, `xi`, `shard_count`, `sgen`, and the raise guard (a live raise
cancels it; wait it out with `_wait_out_raise`, then re-read).

- **`sgen` and `t_flip`:** `sgen = max(now, stored + 1)`. The flip also fixes `t_flip = now`,
  the instant every fold is evaluated at (3.4).
- **Dripping limits:** re-express shard 0's fill instant from share `C/S` to share `C` with the
  same balance (`fill_sync` re-expression, exact apart from floors toward the smaller balance;
  a debt is preserved).
- **`wcu`:** full. It is undivided and per-partition.
- **Quotas (owner decision: operator reset, not exact conservation):** each quota on shard 0
  is reset exactly as `reset_bucket` does (planned by the same `bucket_ops` helpers):
  - calendar: `tk` = the full share (`C // 1`), `gc = 1`, `ADD b_{q}_rn 1`, `tu` removed;
  - session: window ended and applied (`ws = wa = now − rsa·1000`), `wtc` removed, `tk`/`gc`/`tu`
    left to the next opener, as ADR-149 specifies.
  Shard 0 therefore starts a fresh period at count 1. The quota balances on the drained shards
  are discarded, not folded. **Cost, accepted and audited:** up to one extra allowance for the
  period in which the collapse runs, the same as the manual runbook. Pending refunds and moves
  into the old period are dropped by the changed `rn` / `ws` / `wa` (under-admission).
- **Retries:** a lost pin re-reads and re-plans (3 attempts, full jitter, then
  `RateLimiterUnavailable`, as `reset_bucket` does).

### 3.4 The drain, per shard `i ≥ 1`

Slots to delete: every `1 ≤ i < old_count` **by key** (an absent item deletes harmlessly and
returns no image, so the drain does not depend on GSI3, which is eventually consistent, and
entity-config buckets carry no TTL that would sweep a missed orphan), plus anything GSI3 lists
above that. A small pool, as the provisioner's `workers.WORKERS`; serial is too slow for 2048
slots, unbounded would throttle the partition being repaired.

1. `DeleteItem` with `ReturnValues=ALL_OLD`, conditioned on
   `(attribute_not_exists(sgen) OR sgen < :g)` where `:g` is the flip's new generation
   (S4): a shard a hot entity legitimately re-raised into existence after the flip (it carries
   the new generation) is **not** deleted. A live raise marker is waited out
   (`_wait_out_raise`). No condition on balances: the returned image is exact.
2. Fold the image onto shard 0:
   - **Dripping limit:** the image's balance **evaluated at `max(t_flip, image xi)`** (S2),
     capped at the image's share, as an exact return `ADD b_{n}_fi −b·rp` (the share at count
     1). Evaluating at `t_flip` keeps every debit up to the delete but excludes refill earned
     after the flip, which shard 0 already earns at the full rate; folding the balance at the
     delete's own time would double-count it (up to `min(r·D, C·(S−1)/S)` over a drain of
     duration `D`). Built with `build_fill_return(counter=False)` (S5), pinned on shard 0's
     parameters and re-sent from the failure's `ALL_OLD` up to `_RETURN_ATTEMPTS`. A return
     cannot lift a balance above capacity, so the total stays ≤ `C` by construction.
   - **Quota:** nothing; the flip reset it.
   - **`tc`:** never folded (`counter=False`). Usage snapshots are deltas per item and the
     aggregator ignores `REMOVE` records (`eventName != "MODIFY"`); a default return also does
     `ADD tc −amount`, which would make a negative `tc` delta on shard 0 (the #179 failure).
3. After one pass, re-discover by key and GSI3. A stale pre-upgrade client may have recreated a
   shard ≥ 1 with no `sgen` (it matches the delete condition). Loop up to N passes, then
   report what remains.

Cost: 1 WCU per slot deleted, plus 1 WCU per fold (a shard with nothing to fold, or holding
only quotas, skips its write).

### 3.5 Readers that must accept a lower count

- `Repository._learn_shard_count` and every call site (the fast path's `ALL_NEW`/`ALL_OLD`, the
  slow path's read, `bump_shard_count`) pass the item's `sgen`. **`bump_shard_count` adopts the
  winner's count when the winner's `sgen` is newer**: its `max(current, winner)` would
  otherwise keep a count above the truth.
- `limiter.py`'s draw from the added range (`randrange(old, new)`) stays guarded by
  `new_count > result.shard_count`; a shard id at or above a lowered count falls through to the
  guarded create and re-plans.
- Aggregator `propagate_shard_count`: a `MODIFY` where shard 0's count **decreased** is a no-op
  (it returns early when `new_count <= old_count`; test it). `REMOVE` records are ignored. The
  flip's own `MODIFY` triggers no proactive raise (`wcu` is full).
- **`_read_shard_items(probe_below_count=True)` takes `top` from shard 0's count, not the
  maximum over all items (S7).** An orphan storing 2048 would otherwise make `reset_bucket` /
  `top_up` mid-drain plan for 2048 shards and overflow their 34-item transaction. Items at an
  index ≥ shard 0's count are ignored by `check_availability`, `get_bucket_shards` consumers
  and `reset_bucket` / `top_up`.
- **Residual:** GSI2's resource capacity sums orphans during a drain (it has no per-entity
  shard 0 count to filter on). It is a display read, transient, and ends with the drain.
- `sibling_shard_count`: floored at shard 0's count when shard 0 exists; otherwise unchanged.

### 3.6 In-flight leases across a collapse

Checked by the `design-validator` pass (2026-12-14): the flip, delete-then-fold and generation
design holds for these interleavings; its findings S1–S8 are folded into 3.2–3.5.

These cases need to be checked against the proofs; the `design-validator` pass is for this:

- **Refund to a drained shard:** the item is gone, `attribute_exists(PK)` fails, and the refund
  is dropped (under-admission).
- **Refund or return to shard 0 of a debit made before the flip:** the debit was counted in the
  merged balance (the flip read it), so the refund is legitimate.
  - The `tk` credit's `shard_count` pin fails, so it goes to the trimmed write.
  - The fill-instant return's pin fails, so it is rebuilt from `ALL_OLD` at the new count.
  - Both are bounded by the ceiling. This is why draining is chosen over delete-and-recreate:
    with a recreated bucket the same refund would be minted.
- **Positive adjustment of a fill instant on a drained shard:** the item is gone, so it is
  skipped (#839). The debt is lost, which is an under-count of one request's overrun. Accepted,
  as #839 accepts it.

## 4. API, CLI, docs

### 4.1 Python API (`Repository` + generated `SyncRepository`; not on `RepositoryProtocol`)

```python
async def collapse_shards(
    self, entity_id: str, resource: str, *, principal: str | None = None
) -> ShardCollapseResult  # (entity_id, resource, from_count, drained, remaining)
```

- Finding over-sharded buckets is **CLI only** (owner decision; a recorded exception to the
  API/CLI parity rule): a paginated `Scan`, filter `SK = #STATE AND shard_count > :cap`,
  projection `PK, shard_count`, grouped per (entity, resource) and kept namespace-scoped through
  `begins_with(PK, :ns)` (check `ns-*` reach). It lives in `cli.py` or a private helper, not on
  `Repository`.
- `@clears_rejection_cache`. Writes an audit event `bucket_shards_collapsed` (from count,
  drained) through `_build_audit_item`, as ADR-149 does.
- Version gate (ADR-141 machinery): needs `lambda_version >=` the release (the aggregator must
  know `sgen`, and must not clone from a pre-flip image without copying it). Ratchet
  `client_min_version`, so that clients without the guarded create are refused at `open()`.
  **Hole, documented:** an already-running pre-release process can still recreate drained
  shards at its old count. The runbook says to restart processes older than the release.
- The ADR-149 operation records on shard 0's partition are **kept** (not deleted, unlike
  `delete_entity`). They are idempotency records with a 3-day TTL. Deleting them would let a
  reused key re-apply a top-up after the repair, which is an over-grant.

### 4.2 CLI (`cli.py`, API/CLI parity rule)

```bash
zae-limiter entity list-over-sharded [--threshold 32] [-N ns]
zae-limiter entity collapse-shards ENTITY_ID -r RESOURCE [--yes] [-N ns]
zae-limiter entity collapse-shards --all [--threshold 32] --yes   # scan, then collapse each
```

Both commands are write paths, so they use `cli._connect()` → `open()`.

### 4.3 Docs

- `docs/operations/rate-limits.md` "Over-sharded entities": replace the manual delete with the
  command. Keep "restart processes older than vX" as the one manual step. Keep the scan as the
  `list-over-sharded` command.
- `docs/cli.md`, `docs/api/repository.md`.
- CLAUDE.md:
  - Pre-Shard Buckets: replace "Nothing lowers a `shard_count` (#747)" with the collapse.
  - Writer table: the flip, the drain delete and the fold.
  - Pricing: the collapse cost, and +2 WCU on a shard N>0 create.
  - Invariant 9: the generation clause.
- New ADR (next number, **Proposed** until the release ships): "Collapsing over-sharded buckets
  and the bucket generation". It amends invariant 9 and extends ADR-156's raise marker to block
  shard creates. It supersedes nothing: ADR-156's empty-create rule is untouched.

## 5. Tests (maps to the acceptance criteria)

| Criterion | Test |
|---|---|
| Probe reproduction | `tests/unit/test_collapse_shards.py`: write `shard_count = 2048` on all shards of a `per_minute("rpm", 200)` bucket. 200 one-token acquires admit ≤ a few. `collapse_shards`. The next 200 admit up to capacity |
| **A running client recovers** (the gap the 2026-10-24 comment found) | Same test, with the limiter that cached 2048 **kept**: after the collapse it creates no shard ≥ 1 (assert the item count), and it admits up to capacity |
| Quota reset | A sharded calendar and a sharded session quota: after the collapse shard 0 holds the full share at `gc = 1`, `rn` bumped / window ended, and the drained balances are not folded |
| Dripping conservation | The balance summed before (each shard projected to `t`) equals shard 0's balance after, exactly (fill-instant integers). Concurrent fast-path debits interleaved between delete and fold, driven by patching the repository |
| I8 across a repair | `test_quota_conservation_fuzz.py`: add `collapse_shards` as a step, modelled like `reset_bucket` (it ends the period) |
| Invariant 11 | `test_admission_bound.py`: a collapse inside a window keeps `debited − returned ≤ C + R(w) + 2·r·s` |
| Crash safety | Inject a failure after each delete and after the flip. Assert under-admission only, then that a re-run finishes |
| Raise race | A raise landing between the fence and the flip cancels the flip; the re-plan succeeds |
| Drain refill (S2) | A drain of simulated duration D over a bucket at 1000 rpm: total admitted after the flip + drain never exceeds `C + R(w) + 2·r·s`; fold uses `t_flip` |
| Fold keeps usage (S5) | The fold writes no `tc` change on shard 0 (`counter=False`) |
| Re-raise mid-drain (S4) | A raise 1→2 after the flip survives the drain (the new shard carries the new generation) |
| Guard vs donor (S1) | A quota shard create whose donor is shard 0 builds a valid transaction (one operation per item) |
| Stale aggregator (S3) | A redelivered Path 2 record for an old doubling creates no shard; a stale raise on a collapsed bucket is refused |
| Swept shard 0 (S6) | A shard 0 recreated beside siblings carries their generation; a client whose cached `sgen` is ahead recovers from the guard cancel |
| Orphan readers (S7) | `reset_bucket` mid-drain with an orphan storing 2048 plans for shard 0's count |
| Generation rules | Unit tests on `_learn_shard_count`: newer replaces, equal maxes, older ignored. Caches forgotten |
| Guarded create | A stale client, a deleted shard: the create is cancelled, shard 0 re-read, re-planned on shard 0 |
| Aggregator | A `MODIFY` lowering shard 0's count: no propagation, no clone, no proactive raise. Path 2 clones copy `sgen` |
| Registry and tokens | Declare the flip, the drain delete, the dripping fold and the quota fold in `test_bucket_writer_registry.py` (raise marker: the flip and fold carry the guard; quota `tk`/`gc`: yes). Add every builder to `test_expression_tokens.py` |
| Capacity | `test_capacity.py`: fast path unchanged at 0 RCU + 1 WCU. Shard create +2 WCU. Collapse cost pinned for S = 64 |
| CLI | `tests/unit/test_cli.py` cases for both commands. One LocalStack e2e of the probe |

## 6. Work breakdown (PRs, in order)

1. **ADR (Proposed) + design-validator pass** on 3.3/3.4/3.6. The decision questions are in
   section 8.
2. **`sgen` plumbing**:
   - schema constant;
   - stamped on shard 0 creates, raise `Put`s and Path 2 clones;
   - `_learn_shard_count` generation rules, and cache forgetting.
   On its own this changes no behaviour, because nothing lowers a count yet. Regenerate the sync
   code.
3. **Guarded shard N>0 create**, with its re-plan (authoritative re-read), the donor-on-shard-0
   merge (S1), the transaction-size accounting, the aggregator Path 2 guard and the
   `plan_raise` equality + `sgen` pin (S3), a shard 0 inheriting its siblings' generation (S6),
   capacity tests and the pricing line. This lands before the collapse, so clients on the
   release are safe against it.
4. **`shard_lower.py` planner + `Repository.collapse_shards`**:
   - flip, drain, fold, audit;
   - version gate;
   - the conservation, fuzz, bound and crash tests.
5. **Reader fixes** (3.5) and the aggregator tests.
6. **CLI + docs + CLAUDE.md**, then the api-cli-parity and docs-updater agents.

Fixes to existing behaviour found on the way get their own `fix(scope):` commit (`commits.md`).

## 7. Interaction with #848 and #840

#848's follow-on (a long-running process creates every swept shard empty) and #840 (shard 0
created full beside unlisted siblings) are both about **creating** shards from a stale view. The
generation and the guarded create (PRs 2–3) are the foundation either fix needs: with them a
process can tell "my count is from an older bucket" apart from "siblings live". This plan does
not change ADR-156's empty-create rule. #848 can supersede that rule in its own ADR, on top of
`sgen`. #848's main fix (clock lag reading `wcu` as spent) is independent. It should land
before or with this work, since otherwise light-traffic entities keep walking back up to 32
after a collapse.

## 8. Owner decisions (2026-12-14)

1. **Target count: always collapse to 1.** No `--shards` option. A hot entity re-raises through
   ADR-156 by itself.
2. **Quotas: operator reset**, not exact conservation (3.3). Up to one extra allowance in the
   period of the collapse, audited, as the manual runbook already is. Dripping limits are still
   conserved exactly.
3. **Session-window stagger:** moot under decision 2 (no window balance is folded).
4. **Discovery (`list-over-sharded`, `--all`) is CLI only**, with `--yes` for the bulk
   collapse. The ADR records the parity exception. `collapse_shards` stays on the API, since
   the 2026-12-14 comment asks for a library method.

## 9. As built (#858, #859): what ADR-157 leaves out

ADR-157 is held to the 100-line format (ADR-000). This section keeps the mechanism and the
residuals it used to spell out. Sections 3.3-3.6 above describe the first design; CLAUDE.md
(Pre-Shard Buckets) is the reference for the code.

### 9.1 Writes check the generation (#858)

Each write an acquire or its lease makes to an existing bucket item is conditioned on the
generation of the item it was planned against, as one more term of that same write (#858):
the fast path's writes, the slow path's commit and its consumption-only retry, a lease's
refund (rollback, release, negative adjustment, and a bypassed lease's counter credit), the
debit of a soft limit after admission, and the donor's debit of an ADR-145 quota move, pinned
on the generation the plan read the donor at. A first write to shard 0, planned against no
image, carries no such term, since shard 0 is the item that defines the generation; a first
write to a sibling carries the generation the client knows, and a client that knows none
reads shard 0 before it writes a sibling. A create that loses its race debits the item that
won on that item's generation. A refund that finds another
generation at its key is dropped: that item replaced
the bucket the debit was made on and never lent the tokens. The one generation change a rate
limit's refund follows is a collapse of its own bucket: the flip records the generation it
replaced on shard 0 (`collapsed_from`), and shard 0 still holds the debit. Only shard 0 says
which generation a bucket is in. A shard N>0 carrying any other generation than the one the
client knows is not written and teaches the client nothing: the client reads shard 0 again,
sends the request to that shard if the two now agree, or to shard 0 if the bucket is down to
one shard, and otherwise answers the contended 429. When that sibling was only a probe for
another shard, the answer the first shard gave stands. A sibling of another generation
neither covers a slot nor donates in an ADR-145 quota plan. The plan's read of the shards is
eventually consistent, so an image of another generation may be a live shard's, served late:
when the images and the generation the client knows do not all agree, the plan reads each
shard the index listed, and shard 0, again, strongly consistent, takes the generation from
that answer of shard 0 (unless the client learned another while the read was in flight: then
the answer is the one out of date), and leaves out only a sibling that still disagrees. The
generation a plan was made on is kept with the pass. Its commit is planned again, once, when
the client no longer knows that generation (another task learned a newer one), when shard 0
was read at another, or when the commit's own read of shard 0 moves it. Every bucket of the
commit is settled before that is decided, so one new plan serves an entity whose resources
were all replaced together. The one sibling a generation is learned from is the highest one
found when shard 0 does not exist (the check before shard 0 is created beside others): there
is no shard 0 to ask, and the shard about to be created must join the siblings' generation. An item with no `sgen`, written before v0.19.0, counts as
generation 0.

### 9.2 The flip takes every balance in (#859)

The first build of #859 flipped shard 0 first and moved each closed shard's balance onto it in
the transaction that deleted the shard. From the flip on, shard 0 is the bucket: it refills at
the whole bucket's rate, is capped at the whole capacity, and takes every refund, reset, top-up
and limit change. A balance `c` added to it a time `Δ` later is counted twice wherever the
unsharded bucket would have been at capacity meanwhile. Subtracting the refill since the flip
(`c − min(c, R(Δ))`) closes only the refill case: review reproduced 1300 admitted against 1000
with a refund landing on shard 0 between the flip and the drain, 1499 with a reset and with a
top-up, and 1166 with a limit raised and restored. Shard 0 does not record enough to tell.

So the balances move in the flip itself, and for that the bucket is closed first:

1. **Close.** Shard 0 takes the fence (`shard_lower.close_root`, a stamp). It refuses every
   admission and, through the shard guard, every shard create, so nothing appears behind the
   walk. The siblings of shard 0's generation, or an earlier one, are then fenced 64 a
   transaction (`shard_lower.fence_batch`), each transaction checking shard 0 is still closed
   at the count and generation read, until one strongly consistent read of every slot below
   the count shows all of them fenced. No request debits or credits a fenced shard N>0, so
   that read stays what each shard holds (floored to a millitoken a shard). A sibling of an
   earlier generation is a stray: closed with the rest, so a client still on that generation
   stops spending on it (review round 3: 1500 against 1000 while it stayed open), but not
   taken in. A batch that meets only a transaction conflict (a request in flight on one of
   its shards) is sent again, up to 8 times. A round that fences something reads again; three
   rounds without a clean read end the attempt, and three attempts end the call (run it
   again).
2. **Flip.** One write on shard 0 (`shard_lower.plan_flip`), planned from a fresh read of it
   and the fenced images: `t_flip` is the latest of now and the instant any of them was
   expressed; each dripping limit of shard 0 is re-expressed there at one shard and takes in
   the sum of what the closed shards hold or owe (`fold_amounts`, signed): a balance as a
   credit capped at the capacity, a debt as owed from `max(z, t_flip)`, held to what an item
   can store. The same write sets the count, the new generation, `collapsed_from`,
   `drain_count`, resets the quotas and removes shard 0's fence. It is pinned on shard 0's
   count, generation, `xi` and each limit's balance and parameters as read (not the item's
   hoisted `sched` / `sched_tz`, #895), so a lease's refund or debit landing on the closed
   shard 0 in between re-plans it from a fresh read (`_flip_closed`, up to 8 times) without
   walking again.
3. **Drain.** The closed shards are deleted 16 a transaction behind a check that shard 0 is
   still the collapsed bucket. A shard is one the flip folded when it is fenced and carries the
   generation shard 0 records as `collapsed_from` (`shard_lower.folded_by`): its delete is
   pinned on the fence alone. Any other retired shard was not counted: its balance is dropped
   (its tokens were granted beside a bucket already holding the whole limit), and what it owes
   when the drain reads it is debited from shard 0 in the same transaction as a delete pinned
   on the image read (`stray_debit`, ADR-155's unbounded debit pair).

Nothing the flip counted moves after it (a stray's debt is debited as its drain deletes it), so
no write to shard 0 between the flip and the drain can count a balance twice, a run killed after the flip has lost nothing, and a drain whose reply is lost
(#874) has nothing left to apply. The cost is the window from the close to the flip, in which
shard 0 and each shard the walk has reached answer the contended 429 (the whole bucket, once
the walk is done). Sequential round trips in it: the close; the fences, one transaction per
64 shards; the siblings read twice, 100 a `BatchGetItem` (once to find what to fence, once to
see all of them closed); and shard 0's read and the flip. Six for a bucket of up to 65
shards, 77 at 2048 (the close, 32 fence transactions, 42 reads, a read and the flip).

Rejected: recording on shard 0 the fill instant the unsharded bucket would hold, which would
make a late move exact, because every admission on shard 0 would have to maintain it.

### 9.3 Size check before the first write (#859)

The flip is the one write whose size grows with the bucket's limits, and its expression does
not depend on the siblings (they change values, not terms). The collapse plans it from the
first read of shard 0 before anything is written and refuses a bucket whose flip would pass
4 KB of expression: found out after the close, the bucket would stay closed for good. A folded
shard's delete is one size. A stray's pinned delete or debit that does not fit raises, with the
bucket open and its drain record left.

### 9.4 Residuals

- From the close until the flip shard 0 and every shard already closed answer the contended
  429. A collapse that stops in that window leaves them so until it is run again, and a reset or top-up of a bucket
  with a closed shard is refused until then. The fence does not lapse by design: see the
  rejected timed marker below.
- A collapse costs about four write units a shard instead of one: every shard is written in
  one transaction to close it and in another to delete it.
- A refund sent to the closed shard 0 before the flip, or to shard 0 for a shard a raise after
  the collapse created again, is capped at shard 0's own share (under-admission).
- A parameter change passes the fence on every shard (review round 3): left alone, a closed
  shard kept refilling at the rate it was closed with until the flip, 253 admitted against 4
  a minute after a collapse stopped for a minute. The re-expression moves no balance. One
  that lands on a closed shard between the walk's last read and the flip is not seen by the
  flip, which takes that shard in as it read it: the sum is still capped at the capacity
  shard 0 then holds, so it is off by at most what that change would have trimmed from the
  shard or refilled it by. On a closed shard still stored as `tk` the plain write applies the
  new rate back to the shard's `rf`, as it does on any such item (#905; review round 4: 502
  spendable against 4).
- A lease on a pre-v0.18 `tk` item does not follow its shard to shard 0 (#896). A refund it
  lands on a closed shard after the flip's read is lost (under-admission); a positive
  adjustment lost the same way, or made for a shard already deleted, over-admits by its
  amount.
- The walk closes the slots below the count. A stray of an earlier generation at or above it
  (listed only by the index) stays open until the drain deletes it, admitting beside the
  bucket as it did before the collapse (review round 4: 1250 against 1000 either way).
- A lease on a stray the walk closed (an earlier generation) settles by the drain's rule: a
  debit is charged to shard 0, which over-charges when the stray still held a balance, and a
  refund is dropped, since the flip never counted what it would return to (review round 4:
  the debit was skipped, 500 left where 200 should be; the refund gave shard 0 300 it never
  lent). A best-effort debit (a soft limit's, after admission) is given up instead: charged,
  its refund would be dropped (review round 5: 200 where 500 should be). Once the drain has
  deleted the stray, a debit for it is skipped like one for any shard that is gone (#906).
- A closed shard of another generation at a lease's key is not the lease's own (a raise after
  the collapse created it, or the bucket was replaced): the lease's shard is gone, and its
  write follows only a shard 0 recording the collapse of its generation (review round 5: a
  refund dropped, 399 where 699 should be; a soft debit charged to a replacement bucket, 699
  where 999 should be). A debit that must be kept (a positive adjustment) is the exception:
  it lands on whatever bucket is at the key (#858), so behind a closed shard of another
  generation it is charged to shard 0 (review of the last two commits: skipped, 899 where 599
  should be). Once that shard is deleted the adjustment is skipped (#915). A refund whose
  image of its own closed shard predates the collapse finishing, a raise and a second close
  is dropped (#907).
- A soft limit's debit that follows a collapse to shard 0 leaves the lease on the image of
  the shard that admitted it, with the debit applied to that image, so `overdrawn` and a
  hard override read the debt (review round 5).
- Closed shards whose shard 0 is gone (deleted out of band, or swept by its TTL under a
  stopped collapse) are deleted by the next run with what they held or owed, and the next
  request creates the bucket full.
- A shard a process on an older build recreated, which a concurrent run fenced before the
  flip, is taken in and deleted like any closed shard.
- A dripping limit a closed shard carries and shard 0 does not is not taken in.
- A debt the flip takes in is held to the largest fill instant an item can store. Refusing it
  would leave the bucket closed for good.
- A shard an old process recreated beside a collapsed bucket carries no fence. A re-run drops
  its balance and charges shard 0 what it owes when the re-run reads it, so tokens it earned
  and spent in between are not charged again. A shard such a process creates between the
  walk's last read and the flip is not counted either, and goes the same way.
- A quota loses its held balance and starts a new period at one shard: up to one extra
  allowance in the period of the collapse, audited (ADR-149). The balance on a drained quota
  shard is not folded.
- A shard N>0 create costs 2 more WCU, once per shard, and counts one more item toward a
  transaction's 100-item limit.
- A process running a build without the guarded create can still recreate drained shards at
  its old count; the version gate refuses new ones, and the runbook says to restart old ones.
- Invariant 9 changes: a cached count is monotonic only within one generation.
- The generation check costs no capacity on a warm request: it is a condition term. A client
  whose sibling disagrees with the generation it knows pays one strongly consistent read of
  shard 0 (1 RCU) before it retries or answers contended.
- A refund dropped by the check is an under-admission of what it would have returned. That
  includes a quota's refund after a collapse (the quota was reset).
- A sibling a collapse closed still carries the generation a client with the old count knows.
  The fence, not the generation check, is what keeps writes off it.
- A positive lease adjustment is debited from whatever bucket is at the key when it lands
  (under-admission only), also when the same adjustment's credit is dropped, and two buckets
  created at one key in the same millisecond share a generation and are not told apart.
- `collapsed_from` records one generation. A bucket collapsed twice inside one open lease no
  longer names the generation that lease was debited in, and its refund is dropped
  (under-admission of one refund).
- A process that has not yet learned a bucket's generation pays one strongly consistent read
  of shard 0 (1 RCU, once per process and bucket) before its first write to a sibling.
  A quota plan that grants a fresh share, or whose images and known generation do not all
  agree, reads every shard the index listed and every slot below the count strongly
  consistently by key (1 RCU per 4 KB of each, 1 RCU per slot that does not exist; #878). A
  move is planned from the index's view and pays nothing more: its donor debit is pinned on
  what was read.
- Shard 0 owns the count (#877). A quota plan whose count, the caller's or a sibling's, is
  above the one shard 0 stores writes nothing and is made again from the cache; the count
  raise never writes shard 0. A shard 0 storing a lower count than siblings of its own
  generation is therefore no longer raised by a plan: a quota create or seed on it answers
  the contended 429 until `collapse_shards` repairs the bucket or a reset or top-up raises it.
  No writer of this build leaves a bucket that way.
- One rule settles every strongly consistent answer of shard 0 into the cache (#882): nothing
  changes when the cache no longer holds the generation and count it held when the read was
  sent; otherwise the answer replaces both, so the count can come down within one generation (a
  count shard 0 does not store creates no shard, and an unstamped shard 0 that replaced a
  pre-v0.19 bucket shares its generation 0). An image of the generation known still only grows
  the count. A plan during which another task learned a generation is made again, three times
  at most, then answered the contended 429 (#880), and the commit compares every plan's
  generation once more after its last read (#881).
- Every write of a shard count to a sibling is pinned on the generation it was computed in
  (#876, #863): a doubling's stamps, the count raise before a fresh grant or a reset, the
  created-shard repair, and the aggregator's stamp, freeze, donor debit and clone repair. A
  rejected slow pass settles its siblings against shard 0 before it answers, so a short
  sibling of another generation is never quoted as this bucket's balance. A sibling a
  collapse fenced still is, until the flip: it carries the generation the client knows.
- A doubling whose write to shard 0 ends with its outcome unknown reads shard 0 once and
  stamps the siblings when it stores the new count (#888). A raise in the same position
  leaves its marker to lapse.
- Discovery of over-sharded buckets is a table scan and lives in the CLI only, an exception to
  the API/CLI parity rule.

### 9.5 Alternatives ADR-157 no longer lists

#### A random token that replaces the cached count whenever it differs
Rejected because a shard not yet deleted still carries the old token, so a client reading it
after shard 0 would flip back to the high count.

#### Let a client accept any lower count it reads
Rejected because a shard N>0 can lag its siblings by propagation (#439), and adopting its lower
count narrows the draw range and stamps new shards with it.

#### Make shard 0's `shard_count` writable only through a fenced operator write
Rejected because it does not reach running clients, which never read shard 0 to learn the count.
