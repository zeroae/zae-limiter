# Collapse over-sharded buckets (#747) — implementation plan

**Issue:** [#747](https://github.com/zeroae/zae-limiter/issues/747), milestone v1.0.0.
**Related:** #745 (stopped the runaway), #765 (manual runbook, v0.17.0), #848 (a clock lag still
raises the count on light traffic; its follow-on: swept shards come back empty), #840 (shard 0
created full beside siblings GSI3 has not listed yet).
**Status:** plan. Needs a new ADR (Proposed) and a `design-validator` pass before code.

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

A **collapse** lowers one (entity, resource) bucket from `S` shards to `S′` (default 1; any
power of two ≤ `MAX_SHARD_COUNT`), keeping the total balance:

1. **Flip** shard 0 in one pinned write: `shard_count = S′`, `sgen = max(now, sgen + 1)`, its
   own balance re-expressed at the new count, and each quota's grant widened to cover the slots
   no current-period sibling covers (section 3.3).
2. **Drain** every shard `i ≥ S′` (and, for `S′ > 1`, fold `i` into `i mod S′`): `DeleteItem`
   with `ReturnValues=ALL_OLD`, then fold the returned balance onto its survivor with an exact,
   pinned write (a fill-instant return form, or a quota move).
3. **Clients learn** the lower count from any item carrying a newer `sgen`. A stale client
   drawing a deleted shard is stopped by a `ConditionCheck` on shard 0 in its create
   transaction. It re-reads shard 0 and re-plans.

Order matters, and every failure point is safe:

- **Flip before drain.** Once shard 0 says `S′`, every upgraded client's create of shard
  `N ≥ S′` fails its guard, so drained shards are not recreated behind the drain.
- **Delete before fold.** The `ALL_OLD` image *is* the shard's final state, so no fence is
  needed on the drained shard. If the process dies between a delete and its fold, that shard's
  balance is lost: **under-admission, never over**.
- **Resumable.** A re-run finds shard 0 already at `S′` and drains whatever shards `≥ S′`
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
runs in a transaction with ADR-150's owner `ConditionCheck`. Add one more item, a
`ConditionCheck` on shard 0:

```
attribute_exists(PK) AND shard_count > :n AND (sgen = :g | attribute_not_exists(sgen))
```

- On cancellation by that check: one strongly consistent, projected `GetItem` of shard 0
  (`shard_count`, `sgen`; 1 RCU). Learn from it, and re-plan **once** on a shard drawn from the
  learned count. This is the same shape as ADR-150's META re-plan, and it can reuse its
  plumbing.
- A missing shard 0 also cancels the create. That is today's #840/#848 territory; the re-plan
  then creates shard 0 by today's rules.
- **Cost:** +2 WCU on every shard N > 0 create (once per shard, an admin-rate event), and 0 on
  the hot path. Update the CLAUDE.md pricing line for "Client shard create".
- The quota repair (`repair_created_quota_shard`, R7) reads shard 0's count after a create
  anyway. Keep it, because the guard does not replace R7's overtaking-doubling case.

### 3.3 The flip (pure planner `zae_limiter/shard_lower.py`, beside `shard_raise.py`)

The flip runs once, after reading every shard strongly consistently: GSI3 discovery plus every
slot below shard 0's stored count **by key**, as `_read_shard_items` does. 2048 slots is about
21 `BatchGetItem` calls and up to 2048 RCU, which is acceptable on an admin path.

The planner is pure, like `plan_raise`, and takes `(shard 0 image, sibling images, S′, now)`.
It returns one `UpdateItem` for shard 0, pinned like ADR-155 on everything it read: each
`b_{n}_fi` (or `tk`), `cp`/`ra`/`rp`/`b_{n}_sched`, `xi`, `shard_count`, the `rx` guard and
`sgen`.

- **Dripping limits:** re-express shard 0's fill instant from share `C/S` to share `C/S′` with
  the same balance (`fill_sync` re-expression with the count as the changed parameter). The
  siblings' balances arrive later, through the drain.
- **`wcu`:** full. It is undivided and per-partition.
- **Quotas (ADR-145):** shard 0 becomes `gc = S′` and covers every slot `≡ 0 (mod S′)`.
  - The slots of that class that no current-period sibling covers are still-grantable. Grant
    them to shard 0 in the flip, using the same per-slot amounts `plan_quota_grant` would give.
    Otherwise collapsing turns still-grantable into nothing (an under-admission that breaks I8).
  - Covered slots arrive through the drain as moves.
  - Materialise any pending reset or roll first, with the `bucket_ops` helpers that
    `reset_bucket` uses.
  - `tu` (ADR-149) on shard 0 stays. A drained shard's `tu` is added onto its survivor's `tu`, so
    the survivor's ceiling `C // gc + tu` can hold what it receives.
  - Session windows: shard 0 keeps its `ws`/`wa`. A drained shard's quota folds only if its
    window equals the survivor's applied window; otherwise it is dropped (see 4.2).
- **Raise race:** the flip carries the raise guard and pins `shard_count` as read. A raise that
  lands first cancels the flip, and the collapse re-reads and re-plans (3 attempts, then
  `RateLimiterUnavailable`, as `reset_bucket` does).
- **A race the read cannot see:** a client grants a fresh share to an uncovered slot between
  the read and the flip. Close it by making the flip's own read fence creates: first `SET rx` on
  shard 0 (ADR-156's marker, `ALL_NEW` as the read). The 3.2 guard also requires
  `attribute_not_exists(rx) OR rx <= :now` on shard 0, so creates fail while it is fenced. The
  flip then `REMOVE`s `rx`, pinned on it. While shard 0 is fenced, the entity answers contended
  429s for up to `RAISE_MARKER_MS` (2 s). It is already near-fully blocked, so that cost is
  acceptable.

### 3.4 The drain, per shard `i ≥ S′`

1. `DeleteItem` with `ReturnValues=ALL_OLD` and condition
   `attribute_not_exists(rx) OR rx <= :now`; a live raise is waited out with
   `_wait_out_raise`. No condition on balances: the returned image is exact whatever landed
   before it.
2. Fold the image onto survivor `i mod S′`:
   - **Dripping limit:** the balance at `t = max(now, image xi)`, capped at the image's share,
     as an exact return `ADD b_{n}_fi −b·S′·rp`. This reuses `build_fill_return`'s form with the
     survivor's pins, re-sent from the failure's `ALL_OLD` up to `_RETURN_ATTEMPTS`, like a
     return. A return cannot lift a balance above capacity, so the total stays ≤ `C` by
     construction.
   - **Quota:** if the image's period is current (`quota_period_is_current`) and its
     `ws`/`wa` matches the survivor's (for a session quota), `ADD b_{q}_tk +tk` and
     `ADD b_{q}_tu +tu`. Pin it on the survivor's `gc = S′` and on its period, like a donor
     debit in reverse. A non-current image's holding belongs to an ended period and is dropped.
   - **`tc`:** never folded. Usage snapshots are deltas per item, and the aggregator ignores
     `REMOVE` records (`processor.py`: `eventName != "MODIFY"`), so folding `tc` would
     double-count usage.
3. After one pass, re-discover. A stale pre-upgrade client may have recreated a shard ≥ `S′`.
   Loop up to N passes, then report what remains.

Parallelism: a small pool, as the provisioner's `workers.WORKERS` does. Serial is too slow for
2048 shards; unbounded concurrency would throttle the partition being repaired. The deletes
cost 1 WCU each, plus 1 WCU per fold (a shard with nothing to fold skips its write).

### 3.5 Readers that must accept a lower count

- `RateLimiter._learn_shard_count` call sites: the fast path's `ALL_NEW`/`ALL_OLD`, the slow
  path's read, and `bump_shard_count`'s winner. Each passes the item's `sgen`.
- Aggregator `propagate_shard_count`: a `MODIFY` where shard 0's count **decreased** must be a
  no-op. Path 1's `shard_count < :new` already refuses it and Path 2's range is empty, but add a
  test.
- Aggregator proactive sharding on the flip's own `MODIFY`: `wcu` is full after the flip, so it
  should not raise. Add a test.
- `check_availability` and `get_bucket_shards`: during a partial drain, orphans (index ≥ shard
  0's count) are summed. Filter them in `_read_shard_items` consumers: shard 0's stored count is
  already in hand there.
- `sibling_shard_count`: it can see an orphan's high count. Floor it at shard 0's count when
  shard 0 exists. In practice it is only asked when shard 0 is missing, so that case keeps
  today's behaviour.

### 3.6 In-flight leases across a collapse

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
    self, entity_id: str, resource: str, *, shard_count: int = 1, principal: str | None = None
) -> ShardCollapseResult  # (entity_id, resource, from_count, to_count, drained, remaining)

async def list_over_sharded_buckets(self, threshold: int = MAX_SHARD_COUNT) -> list[tuple[str, str, int]]
```

- `list_over_sharded_buckets`: a paginated `Scan`, filter `SK = #STATE AND shard_count > :cap`,
  projection `PK, shard_count`, grouped per (entity, resource) within the repository's
  namespace. Scan is in the read and full policies (check `ns-*` reach: the filter must stay
  namespace-scoped through `begins_with(PK, :ns)`).
- `@clears_rejection_cache`. Writes an audit event `bucket_shards_collapsed` (from, to,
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
zae-limiter entity collapse-shards ENTITY_ID -r RESOURCE [--shards 1] [--yes] [-N ns]
zae-limiter entity collapse-shards --all [--threshold 32] [--yes]   # scan, then collapse each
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
| Dripping conservation | The balance summed before (each shard projected to `t`) equals shard 0's balance after, exactly (fill-instant integers). Concurrent fast-path debits interleaved between delete and fold, driven by patching the repository |
| I8 across a repair | `test_quota_conservation_fuzz.py`: add `collapse_shards` as a step in the seeded sequences (it already drives `top_up` / `reset_bucket`) |
| Invariant 11 | `test_admission_bound.py`: a collapse inside a window keeps `debited − returned ≤ C + R(w) + 2·r·s` |
| Crash safety | Inject a failure after each delete and after the flip. Assert under-admission only, then that a re-run finishes |
| Raise race | A raise landing between the fence and the flip cancels the flip; the re-plan succeeds |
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
3. **Guarded shard N>0 create**, with its re-plan, capacity test and pricing line. This lands
   before the collapse, so clients on the release are safe against it.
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

## 8. Open decisions for the owner

1. **Target count.** The default is `S′ = 1`. If the entity is hot, it re-raises through
   ADR-156 at 5S + 2 WCU per step. Should `--shards` exist at all, or should we always collapse
   to 1?
2. **Exact quota conservation vs. an operator reset.** The plan conserves exactly (3.3/3.4).
   The simpler alternative treats the collapse as an ADR-149 operator reset for quotas: bump
   `b_{q}_rn`, `tk = C`, `gc = 1`, and drop the drained quota balances. That grants up to one
   extra allowance per period, is audited, and matches the v0.17 runbook. It is less code, but
   the issue explicitly asks for I1–I8 conservation.
3. **Session-window shards with mismatched windows** (millisecond stagger, ADR-140). Folding
   only matching windows drops a staggered shard's holding, which under-admits. Is that
   acceptable, or should the fold re-anchor?
4. **`list-over-sharded --all`** runs a full-table Scan. Keep it CLI-only behind `--yes`, or
   expose it as API too (parity says API too)?
