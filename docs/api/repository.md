# Repository

The `Repository` class owns all DynamoDB data access and infrastructure management.
`RateLimiter` delegates data operations to the repository while owning business logic.

## Preferred Usage Pattern

```python
from zae_limiter import RateLimiter, Repository

# Open repository (auto-provisions if needed, recommended)
repo = await Repository.open()
limiter = RateLimiter(repository=repo)

# For explicit infrastructure provisioning, use builder:
repo = await Repository.builder().build()
limiter = RateLimiter(repository=repo)

# Infrastructure managed elsewhere (your own CloudFormation/Terraform/CDK):
repo = await Repository.connect("my-app")
limiter = RateLimiter(repository=repo)
```

See [ADR-108](../adr/108-repository-protocol.md) for the design rationale.

## Choosing an Entry Point

| Entry point | Provisions infrastructure? | Use when |
|-------------|---------------------------|----------|
| `Repository.open()` | Yes — deploys the stack, registers namespaces, updates the Lambda | Application code, prototyping, LocalStack dev |
| `Repository.builder().build()` | Yes — with custom options (permission boundaries, IAM naming, Lambda config) | Enterprise deployments |
| `Repository.connect()` | **No** — reads only, raises when anything is missing | Infrastructure owned by your own CloudFormation, Terraform, or CDK, or an application role that may only acquire |

!!! warning "An acquire-only role cannot set up a stack (v0.17.0)"
    Since v0.17.0 the acquire policies (`AcquireOnlyPolicy`, `NamespaceAcquirePolicy`)
    allow writes to rate-limit **buckets** only (ADR-152). `open()` writes more than that
    when there is something to set up: the first time it meets a stack or namespace
    (registering the namespace, writing the version record), and whenever the stack's
    Lambdas are older than the client (`auto_update`). Under an acquire-only role those
    writes fail with an access error.

    - **Set up and upgrade with an operator role** holding `FullAccessPolicy` /
      `NamespaceFullAccessPolicy`: `zae-limiter deploy`, `zae-limiter upgrade`,
      `zae-limiter namespace register`, or one `open()` run under that role.
    - **Have acquire-only applications call `connect()`**, which only reads. Once
      setup is done, `open()` also only reads, but it would try to update the Lambdas
      again after the next client upgrade.

### `Repository.connect()`

`connect()` binds to infrastructure that already exists and never writes to it.
It issues two reads — a namespace lookup and a version record read — and raises
rather than repairing anything it finds missing:

| Situation | `open()` | `connect()` |
|-----------|----------|-------------|
| Table missing | Deploys the stack | `InfrastructureNotFoundError` |
| Namespace unregistered | Registers it | `NamespaceNotFoundError` |
| Version record missing | Writes it | `InfrastructureNotFoundError` |
| Lambda version behind client | Updates the Lambda | `VersionMismatchError` |

```python
from zae_limiter import RateLimiter, Repository

# Stack, table, and namespaces are all deployed by your own template
repo = await Repository.connect("my-app")
limiter = RateLimiter(repository=repo)
```

Register namespaces ahead of time with `zae-limiter namespace register`, or
from a template, so `connect()` can resolve them. A `SyncRepository.connect()`
counterpart is available with the same signature.

## Repository

::: zae_limiter.repository.Repository
    options:
      show_root_heading: true
      show_source: false
      members_order: source
      heading_level: 3

## RepositoryProtocol

The `RepositoryProtocol` defines the interface for pluggable backends.
Implement this protocol to use a different storage backend (e.g., for testing).

!!! warning "Changed in v0.17.0: the adjust, normal and retry writes' contracts (#721)"
    A custom backend must accept `ceilings`, `trim` and `pin` on
    `build_composite_adjust` from v0.17.0. The lease and the limiter pass them on
    every refund — a rollback, a `release()`, a negative `adjust()` or a
    speculative compensation — so a backend that does not accept them raises
    `TypeError` there. It must also accept `read_tokens` on
    `build_composite_normal` and `period_guards` on `build_composite_retry`,
    described below.

    **Required of every adjust write**, whatever the keywords:

    - **The item must exist.** Fail the write (raise
      `ConditionalCheckFailedException`) when the bucket is gone. An
      unconditional credit onto a swept or deleted item creates a stub that
      rejects the entity forever.
    - **A quota credit stays in its debit's period.** For each credited limit
      whose `CreditCeiling.quota_period` is set, fail the write unless the period
      still holds — calendar: the item's `rf` is before `reset_edge_ms` and the
      reset-schedule strings in `reset_sched_raw` (item `rsched`, `sched_tz`, the
      limit's `rsched`) are still the item's; session: the limit's window start
      and applied marker equal `window`. An
      unconditional credit lands a refund of one period's debit in the next,
      which then admits more than its allowance. Applies to the `trim=True`
      write too.

    Expected for the protection a refund relies on:

    - `ceilings`: limit name → `CreditCeiling`. Condition each credited limit on
      its balance staying at or below `ceiling_milli` after the credit, and on the
      stored capacity, grant count and schedule overrides it was computed from.
      Raise `ConditionalCheckFailedException` when the condition fails.
    - `trim=True`: the fallback the caller sends after that failure. Apply the
      same credit (still subject to the two requirements above) and, in the same
      write, mark the bucket so the next acquire re-materialises it
      (`SET vu = 0` on DynamoDB).
    - `pin`: the item's (`shard_count`, `vu`, item-level schedule strings) as the
      ceiling saw them, held beside the ceilings.
    - `CreditCeiling.generation`: the bucket generation the debit was made in
      (ADR-157), or `None` for none. When set, fail the write unless the item
      still carries that generation (`sgen`; an item with none is generation 0),
      in the first write, the `trim=True` one and a `tokens=False` one alike. A
      credit onto an item that replaced the debit's bucket hands back tokens
      the replacement never lent.

    **`build_composite_normal(read_tokens=...)`**: limit name → the `tk` the
    slow pass read (millitokens). For every limit whose refill delta is
    positive — a drip, a reset, a roll, a window opened — fail the write
    unless the stored balance is still at or below that read. A refund or
    release landing between the read and the write moves neither `rf` nor
    `vu`, and an unpinned raise stacks on top of it. A trim (delta <= 0) is
    not pinned. A failure falls to the consumption-only retry, like a lost
    `rf` lock.

    **`build_composite_retry(period_guards=...)`**: limit name →
    `(reset_edge_ms, window_start_ms)`, one of the two set, for each quota the
    lost write was to reset, roll or open. Fail the retry unless that period
    has been applied on the item — calendar: `rf >= reset_edge_ms`; session:
    the limit's window-applied marker equals `window_start_ms` — and return the
    old image on that failure (`ALL_OLD`). The lease then re-plans once from a
    fresh read; a second loss is a rejection. Without the guard the retry
    spends the previous period's balance and leaves the reset pending, so the
    next pass grants a full allowance again.

    **`transact_write` now returns** the item's attributes after a single-item
    update (`ALL_NEW`), or `None`. A refund after the consumption-only retry
    takes its quota period from that image; a backend that returns `None`
    makes it fall back to the period the lease read, which can drop a refund
    after a reset raced the retry but never lands one in the wrong period.

    **Known gaps (not a backend's to close).** A resource- or system-level
    change reaches the bucket item through its fan-out (#823), but not one
    its discovery missed. There, a lowered schedule lets a refund land above
    the new ceiling until the next slow pass clamps it, and a reset-schedule
    change leaves the period guard following the lease's cron, so a reset
    under the new cron before the old edge can let the old period's refund
    land. Any reset-schedule change that reaches the item drops the in-flight
    quota refunds (one per open lease per change).

!!! warning "Changed in v0.17.0: moving an entity (ADR-150)"
    A custom backend must implement `set_parent`, `build_owner_check` and
    `restamp_owner_if_current`. The lease appends one `build_owner_check` item
    (a condition-only transaction item that writes nothing) per owner whose bucket
    a commit creates, after the bucket items and donor debits: it must fail the
    transaction, with a per-item cancellation reason, when the owner's META no
    longer holds the parent generation and incarnation the pass read (or now
    exists when the pass read none). The lease calls `restamp_owner_if_current`
    when the slow path's owner stamp lost its pin to another incarnation.

!!! warning "Changed in v0.17.0: soft limits and bypass (ADR-151)"
    A custom backend must implement `build_bypass_consume`,
    `resolve_bypass_from_fetched`, `resolve_soft_limits`, `limits_read_fresh`,
    `_stamp_deadline`, `bypass_resource` and `bypass_entity`, and accept the new
    keywords below; the limiter and the lease pass them on every slow pass, so a
    backend that does not raises `TypeError` there. `fix_bucket_stamps` is
    optional: the limiter skips it on a backend without it.

    - **Stamps are deadlines.** A bucket's `bypass` and `b_{name}_soft` hold an
      epoch-ms deadline. `speculative_consume` must admit a declared limit
      without testing its balance only while `b_{name}_soft` is live **and** the
      item carries the limit, or while `bypass` is live; fail an expired stamp as
      `SCHEDULE_BOUNDARY` (never a rejection); and report `bypassed` on its
      result. A bypassed bucket is debited nothing but still counts `tc` and
      `wcu`.
    - **`build_composite_create(bypass_until_ms=...)`** stamps `bypass` with that
      deadline; each state's `soft` / `soft_until_ms` stamps `b_{name}_soft`.
    - **`build_composite_normal(soft_stamps=, soft_reads=, soft_trusted=,
      bypass_stamp=)`**: SET each stamp to its deadline or REMOVE it, each pinned
      on the value read (`soft_reads`, the second element of `bypass_stamp`);
      waive a balance floor on a live soft stamp, and omit it for a
      `soft_trusted` limit.
    - **`build_composite_retry(soft_trusted=, now_ms=)`**: the same waivers on the
      consumption-only retry, for its balance floors and its quota period guards;
      it never writes a stamp except a seed's.
    - **`build_composite_adjust(tokens=False)`** writes `tc` only (a bypassed
      lease's adjustment); **`counter=False`** writes `tk` only (the bypass
      refund), still subject to the ceilings and period guards above.
    - **`resolve_access(include_limits=, include_system=)`** returns each limit's
      soft-ness, read uncached, in `ConfigAccess.limit_soft`; `bypass` is set
      when the deciding `disabled` value is `"bypass"`.
    - `get_resource_disabled` / `get_entity_disabled` may return `"bypass"`, and
      the setters accept `disabled="bypass"`: test `disabled is True`, never its
      truthiness.

!!! note "New in v0.17.1: `get_bucket_shards` (optional, #791)"
    `check_availability()`, `available()` and `time_until_available()` read an
    (entity, resource) through `get_bucket_shards(entity_id, resource)`, which
    must return a bucket written immediately before the call (the DynamoDB
    backend reads shard 0 by key beside its eventually consistent GSI3
    discovery, strongly consistent). It is optional: on a backend without it the
    limiter falls back to `get_buckets(entity_id)` filtered to the resource, as
    before, so an existing backend keeps working unchanged.

!!! warning "Changing in v0.18.0: fill instants (ADR-154, #818)"
    A dripping limit is stored as a fill instant, `b_{name}_fi`, in place of
    `b_{name}_tk` (`schema.BUCKET_FIELD_FI`), beside an item-level expression
    instant `xi`. A custom backend must decode one onto
    `BucketState.fill_instant` / `expressed_ms` (and `stored_fill_instant` /
    `stored_expressed_ms`, the values read), and accept
    **`build_composite_normal(fill_instants=, expressed=, pin_shard_count_equal=)`**:
    for each `FillInstantWrite`, SET `b_{name}_fi` and ADD `b_{name}_tc`, pinned
    on the fill instant read (or, for a conversion, on no fill instant and the
    `tk` read, which the write REMOVEs) and on the stored `cp` / `ra` / `rp`;
    SET `xi` pinned on the one read; pin `shard_count`. `speculative_consume`
    must refuse an item carrying `xi` (it holds no `tk` for its dripping limits)
    and report it as `SCHEDULE_BOUNDARY`; the repository's own fill-instant fast
    path (#819) then writes it, which a custom backend may leave to the slow
    path. `speculative_consume` also takes `write_budget=` (passed only by a
    multi-resource acquire) and may return `SpeculativeFailureReason.UNDECIDED`,
    the contended 429. A backend must implement `return_fill_instants`, the
    exact return of a fill instant (`ADD b_{name}_fi -c·S·rp` pinned on what the
    debit was computed against), which compensation and lease refunds call, and
    `debit_fill_instants`, ADR-154's debit pair with no upper bound, which a
    positive lease adjustment calls and which must never drop a debit while the
    item still holds the limit (#820). A debit whose item is gone (deleted,
    TTL-swept) or no longer holds the limit as a fill instant has no debt to
    keep: it is skipped, returning `None` when nothing is left to debit (#839).
    Every bucket created stores its dripping limits, the reserved `wcu`
    included, as fill instants (#821).

!!! warning "Changing in v0.18.1: the slow path counts its write (#848)"
    A custom backend must accept **`build_composite_normal(count_write=)`**.
    When true, ADD 1000 to the reserved `wcu` limit's counter `b_wcu_tc` and
    leave its balance alone: fold it into `wcu`'s `FillInstantWrite`
    `consumed_milli` when the write stores that fill instant, and skip it when
    `wcu` is written as `tk`. The client splits a shard on the write rate that
    counter shows, so a backend that ignores the keyword only under-counts: a
    partition loaded through the slow path is split later, never sooner.

!!! note "New in v0.18.0: `raise_shards` (optional, ADR-156, #821)"
    At `wcu` exhaustion the limiter raises a bucket holding a dripping limit
    through `raise_shards(entity_id, resource, current_count)`, which must
    double the count with the total balance conserved: a raise marker `rx` (a
    deadline) on every shard, then one transaction re-expressing each shard at
    the new count and creating the shard it splits off holding its balance above
    the new share (`zae_limiter.shard_raise.plan_raise` builds it from the items
    read). It returns the count now cached: the old count when the
    transaction lost a race (a lost condition or a conflict), or when a
    marker write or the transaction was throttled. Any other failure, such
    as a cancellation with a `ValidationError` reason or with no reason, is
    raised once the markers are removed (#860). The limiter logs it as an
    error, with the resource and never the entity id, and lets the slow path
    decide the request on the shard it has (#868); it does the same when
    `bump_shard_count` raises, which a throttled doubling does not: it keeps
    the count and logs a warning. Only an IAM denial or a fill-instant
    overflow still reaches `acquire()`, which refuses both under every
    `on_unavailable` mode; when several marker writes fail, a denial or an
    overflow is the error raised (#887), also beside one that got no reply,
    and also one behind another error, as its cause or as the error it was
    raised while handling (a client wrapper's own, or a throttled or
    lost-race reply): the denial or overflow itself is then raised, by
    `bump_shard_count` too. Only the raise's own errors are read: an
    error its caller was already handling when it called is set aside
    (#891), and `bump_shard_count` does the same. The removal is
    best effort: a marker that cannot be removed, or one left by a connection
    error, lapses at its deadline. Every
    write that moves a fill instant, `xi` or the shard count must refuse a
    live marker (`schema.raise_guard`). It is optional: on a backend without
    it the limiter calls `bump_shard_count`, as for a quota-only bucket.

!!! note "New in v0.19.0: writes check the bucket generation (ADR-157, #858)"
    A bucket item carries the generation `sgen` it belongs to (an item with
    none is generation 0), and the lease pins what it writes on the one it
    read, so nothing lands on an item that replaced the bucket at the same
    key. For a custom backend:

    - Decode the item's `sgen` onto `BucketState.stored_generation` (leave it
      `None` for a state not read off an item). The lease copies it into
      `CreditCeiling.generation` (above) and pins its commit on it.
    - `build_quota_donor_debits`: when `QuotaDonorDebit.generation` is set,
      fail the donor's write unless the item still carries that generation.
    - `build_composite_create` and `build_bypass_consume` should return the
      item on a failed condition (`ReturnValuesOnConditionCheckFailure`): the
      lease reads the generation of the item that won a create race, and tells
      a replaced bucket from a cleared bypass, from that image. A backend that
      returns none keeps working with fewer writes pinned.
    - `SpeculativeResult.stale` marks an `UNDECIDED` failure that wrote nothing
      because the shard carries another generation than shard 0. The limiter
      then keeps the answer an earlier shard gave.
    - `debit_fill_instants` takes `generation=`, the bucket generation the
      debt was made in, which the lease passes (#859). The DynamoDB backend
      uses it to write a debit for a shard a collapse closed or deleted to
      shard 0 instead. A backend with no shard collapse must accept the
      keyword and may ignore it.

    The lease's commit pins nothing on a backend without the generation cache
    (`_bucket_generations`).

!!! note "New in v0.19.0: `SpeculativeResult.soft_debits_lost` (#890)"
    A backend that debits a soft limit by a separate write after admission
    (ADR-154) names, in `soft_debits_lost` on a successful result, each soft
    limit whose debit it does not know to have landed: the write gave up or
    failed (also when its reply was lost, so the debit may in fact have
    landed), or it skipped a limit the item no longer held. The limiter
    leaves those limits out of the refund of a cascade child whose parent's
    write failed, balance and `tc` both: for a request carrying a `limits=`
    override that refund returns the child's soft debits with the rest, and
    one that was never made must not be returned. The default, an empty set,
    is right for a backend that debits every limit in the admission write.

!!! warning "Changing in v0.19.0: `return_fill_instants(reserved=)` (#857)"
    A custom backend must accept the keyword
    **`return_fill_instants(reserved=)`**, which a lease passes on every
    rollback, `release()` and negative `adjust()` of a fill instant. It maps a
    limit to the lease's own debit in millitokens: one known to have landed,
    made at or below `shard_count` in the same bucket generation or, after a
    collapse of the bucket, on the one shard it left. `shard_count` is the
    count the debit was made at. A raise (ADR-156) since then has left the shard at
    most one new share and moved the rest of its balance to the shard it split
    off, so a return sent to that shard alone is mostly capped away. A backend
    that raises shards should spread it over the shard and the shards split from
    it, all or nothing (`zae_limiter.shard_return` plans which shard takes what),
    returning the `tc` counter on the debit's own shard only. `reserved` is the
    most of a limit's return that may land on another shard, so a `release()`
    larger than the debit moves no more than the debit; a limit it does not name,
    or `None`, may follow whole. A backend that never splits a shard can ignore
    the keyword.

!!! warning "Changing in v0.19.0: a balance write is not re-sent when its outcome is unknown (#731)"
    Debits, refunds and adjustments add to or subtract from a balance, so a
    write that landed and is sent again is applied twice. The DynamoDB backend
    no longer lets the SDK re-send an `UpdateItem` / `PutItem` of a bucket item
    when the outcome is unknown (no reply, a 408 or a 5xx, or a reply whose
    body fails its checksum): the error is raised on the first attempt. A
    write that only stamps a bucket (a shard count, a disable, a limit's
    parameters) writes the same values when sent twice, or is refused, and
    keeps the SDK's retries. A multi-item `transact_write` is still re-sent,
    under its `ClientRequestToken`. A custom backend owes the same: re-send a write
    whose outcome it does not know only if the re-send cannot apply it again,
    and otherwise raise. The limiter treats the error as any backend error
    (see [A lost reply is not retried](../guide/unavailability.md#a-lost-reply-is-not-retried)).

::: zae_limiter.repository_protocol.RepositoryProtocol
    options:
      show_root_heading: true
      show_source: false
      members_order: source
      heading_level: 3
