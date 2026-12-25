"""Every bucket write declares whether it writes a quota's ``tk`` or ``gc`` (ADR-145 I1/I3).

A quota's allowance is conserved only if every writer of a quota's balance
(``b_{q}_tk``) or grant count (``b_{q}_gc``) follows the ADR-145 rules: within a
period tokens only move, and ``gc`` is written only by a reset, roll, create or
seed. The way a new writer breaks that is by landing unnoticed, so this file
makes every one of them be named here, with what it writes.

Discovery is deliberately broad rather than clever:

- every ``Repository`` method named ``build_*`` / ``_build_*`` (the write
  builders, whether or not they issue the call themselves), and
- every ``Repository`` method, and every function of
  ``zae_limiter_aggregator.processor`` and of the provisioner's bucket writers
  (``bucket_sync``, ``fanout``), whose source issues a DynamoDB write (``update_item(``,
  ``put_item(``, ``delete_item(``, ``transact_write_items(``, or a
  ``"Update"`` / ``"Put"`` / ``"Delete"`` transaction item), or builds an
  ``UpdateExpression`` for someone else to issue.

That also sweeps in writers of config, audit and version items; they are
listed as ``NOT_BUCKET`` so the set stays exact. A new one fails
``test_every_writer_is_registered`` until someone decides which it is — and if
it writes a quota's ``tk`` or ``gc``, it must pass
``test_quota_conservation_fuzz.py`` and the ADR-145 acceptance tests, and
join ``test_expression_tokens.py``.

The generated ``SyncRepository`` mirrors ``Repository`` method for method and
is not listed separately.
"""

import inspect
import re
from datetime import timedelta
from typing import Any

from zae_limiter import Limit, Repository
from zae_limiter.models import BucketState, CreditCeiling, QuotaDonorDebit, QuotaPeriodPin
from zae_limiter.schema import BUCKET_FIELD_GC
from zae_limiter_aggregator import processor
from zae_limiter_provisioner import bucket_sync, fanout

NOT_BUCKET = None

# name -> (writes a quota's tk, writes a quota's gc), or NOT_BUCKET.
REPOSITORY = {
    # Builders.
    "build_bucket_put_item": (True, True),  # wraps build_composite_create
    "build_bucket_update_item": (True, False),  # legacy single-limit tk write
    "build_composite_create": (True, True),  # create: tk from a move or grant, gc = count
    "build_composite_normal": (True, True),  # rf-locked: reset/roll/seed stamp gc, pinned
    "build_composite_retry": (True, False),  # ADD only; never seeds a quota
    "build_composite_adjust": (True, False),  # adjust / rollback ADD; vu = 0 on trim (#721)
    "build_bypass_consume": (False, False),  # bypassed slow path: tc only (#311)
    "build_stamp_fix": (False, False),  # stamps only, before a rejection (ADR-151, E1)
    "build_bucket_operation": (True, True),  # reset / top-up (ADR-149): tk delta, gc, tu
    "build_operation_record": NOT_BUCKET,  # reset / top-up operation record (ADR-149)
    "build_quota_donor_debits": (True, False),  # the donor side of a move
    "_build_quota_count_freeze": (False, True),  # gc = if_not_exists(gc, :g) on a raise
    "_build_bucket_param_update": (False, False),  # param sync: cp/ra/rp/sched, vu = 0
    # Direct bucket writes.
    "_speculative_consume_once": (True, False),  # the fast path ADD; never gc
    # ADR-154's two writes (#819): a quota on the item keeps today's `tk` terms.
    "_speculative_consume_fill": (True, False),
    "build_fill_write": (True, False),
    # ADR-155 (#820): the debit pair (positive adjustments, soft limits) and
    # the pinned re-expression a boundary since `xi` needs first.
    "_debit_fill_pair": (False, False),
    "_reexpress_item": (False, False),
    "build_fill_return": (False, False),  # the exact return of a fill instant (ADR-155)
    "return_fill_instants": (False, False),
    # #857: a return whose shard was split since its debit, spread over that
    # shard and the shards split from it as exact returns in one transaction.
    "_return_after_raise": (False, False),
    # (bypass shape: tc only, #311)
    # ADR-156 (#821): marker, then one transaction re-expressing every shard
    # and creating the new ones with no quota; freezes a legacy quota's gc.
    "raise_shards": (False, True),
    # ADR-157 (#747, #859): the walk closes shard 0 and fences the other shards
    # (a marker, no balance; `_fence` sends each batch); the flip resets every
    # quota on shard 0 (tk, gc) and takes in the closed shards' dripping
    # balances; the drain deletes the shards, quotas included, charging shard 0
    # what a shard the flip did not count owes; the last write removes shard
    # 0's drain bookkeeping. Closed shards with no shard 0 are deleted.
    "_close_and_flip": (False, False),
    "_fence": (False, False),
    "_flip_closed": (True, True),
    "_drain_shards": (True, False),
    "_drop_closed_shards": (True, False),
    "_finish_drain": (False, False),
    "bump_shard_count": (False, False),  # shard_count on shard 0
    "_propagate_shard_count": (False, False),  # shard_count on siblings (R6 residual)
    "_freeze_and_raise_shard_counts": (False, True),  # the planner's raise, with the freeze
    "repair_created_quota_shard": (False, True),  # raise a create a doubling overtook, freeze
    "_propagate_window_start": (False, False),  # ws / rsa / vu / wtc, never tk
    "_stamp_bucket_disabled": (False, False),  # disabled flag
    "_stamp_bucket_cascade": (False, False),  # cascade + owner parent_id + pgen (ADR-146/150)
    "_stamp_bucket_soft": (False, False),  # b_{name}_soft SET/REMOVE (#467, ADR-151)
    "fix_bucket_stamps": (False, False),  # issues build_stamp_fix
    "_sync_one_bucket_shard": (False, False),  # issues _build_bucket_param_update
    "get_or_create_bucket": (True, True),  # legacy create via build_bucket_put_item
    "purge_namespace": (True, True),  # deletes whole items, buckets included
    # Executors: run builders registered above.
    "transact_write": NOT_BUCKET,
    "write_each": NOT_BUCKET,
    # Re-sends an UpdateItem its caller built, on a transaction conflict (#724).
    "_update_item_retrying_conflict": NOT_BUCKET,
    # Its PutItem twin, for an entity's META create (review P2).
    "_put_item_retrying_conflict": NOT_BUCKET,
    # Sends a stamp its caller built, leaving it to the SDK's retries (#731).
    "_update_stamp": NOT_BUCKET,
    # Config, registry, audit and version items.
    "_cleanup_entity_config_registry": NOT_BUCKET,
    "_initialize_version_record": NOT_BUCKET,
    "_log_audit_event": NOT_BUCKET,
    "_build_audit_item": NOT_BUCKET,  # the audit item _log_audit_event puts
    "_operation_audit": NOT_BUCKET,  # a reset / top-up's audit, in its transaction (ADR-149)
    "_register_namespace": NOT_BUCKET,
    "_require_readers": NOT_BUCKET,  # the version gate's client_min_version ratchet
    "_write_entity_config_flag": NOT_BUCKET,  # disabled / cascade on entity config
    "_write_resource_config_flag": NOT_BUCKET,  # disabled / cascade on resource config
    "_write_audit_retention_config": NOT_BUCKET,
    "create_entity": NOT_BUCKET,
    "_write_parent": NOT_BUCKET,  # META parent_id, GSI1 keys and pgen (ADR-150)
    "build_owner_check": NOT_BUCKET,  # ConditionCheck on META pinning a create (ADR-150)
    "build_shard_guard": NOT_BUCKET,  # shard 0 guard on a shard N>0 create (ADR-157)
    "delete_limits": NOT_BUCKET,
    "delete_namespace": NOT_BUCKET,
    "delete_resource_defaults": NOT_BUCKET,
    "delete_system_defaults": NOT_BUCKET,
    "put_provisioner_state": NOT_BUCKET,
    "recover_namespace": NOT_BUCKET,
    "set_limits": NOT_BUCKET,
    "set_resource_defaults": NOT_BUCKET,
    "set_system_defaults": NOT_BUCKET,
    "set_version_record": NOT_BUCKET,
}

AGGREGATOR = {
    "try_refill_bucket": (True, True),  # refill ADD; a reset / roll stamps gc, pinned
    "_donor_update_items": (True, False),  # the donor side of a Path 2 move
    "_clone_shard_guard": (False, False),  # ADR-157 guard on shard 0, merged into the donor
    "_quota_count_freeze": (False, True),  # Path 1 raising a legacy item freezes gc
    "_repair_quota_clones": (False, True),  # raise clones a doubling overtook, freeze
    "propagate_shard_count": (True, True),  # Path 1 raise + Path 2 clone transaction
    "try_proactive_shard": (False, False),  # shard_count on shard 0
    "raise_bucket_shards": (False, True),  # ADR-156's raise (#821), as raise_shards
    "update_snapshot": NOT_BUCKET,  # usage snapshot items
}

# The provisioner's bucket writers mirror the Repository's (its zip vendors only
# a stub of zae_limiter); its config writers are the applier's, not listed here.
PROVISIONER = {
    "build_bucket_param_update": (False, False),  # param sync plan: cp/ra/rp/sched, vu = 0
    "_update_one_shard": (False, False),  # that plan, fill instants re-expressed (#820)
    "stamp_bucket": (False, False),  # disabled / bypass stamp (ADR-125, #311)
    "stamp_bucket_cascade": (False, False),  # owner and cascade stamp (ADR-146)
    "stamp_bucket_soft": (False, False),  # soft stamp (#467)
}

_WRITE = re.compile(
    r"update_item\(|_update_item_retrying_conflict\(|_put_item_retrying_conflict\(|put_item\("
    r"|_update_stamp\("
    r"|delete_item\("
    r"|transact_write_items\("
    r'|"Update"\s*:|"Put"\s*:|"Delete"\s*:|"UpdateExpression"|UpdateExpression='
)


def _writes(fn) -> bool:
    return bool(_WRITE.search(inspect.getsource(fn)))


def _repository_writers() -> set[str]:
    found = set()
    for name, fn in inspect.getmembers(Repository, inspect.isfunction):
        if name.startswith(("build_", "_build_")) or _writes(fn):
            found.add(name)
    return found


def _aggregator_writers() -> set[str]:
    return {
        name
        for name, fn in inspect.getmembers(processor, inspect.isfunction)
        if fn.__module__ == processor.__name__ and (name.startswith("_build_") or _writes(fn))
    }


def _provisioner_writers() -> set[str]:
    return {
        name
        for module in (bucket_sync, fanout)
        for name, fn in inspect.getmembers(module, inspect.isfunction)
        if fn.__module__ == module.__name__
        and (name.startswith(("build_", "_build_")) or _writes(fn))
    }


def _message(kind: str, missing: set[str], stale: set[str]) -> str:
    return (
        f"{kind} writers changed. Unregistered: {sorted(missing)}; registered but gone: "
        f"{sorted(stale)}. Add each new writer with whether it writes a quota's tk or gc "
        "(ADR-145 I1/I3); a quota writer must also pass test_quota_conservation_fuzz.py "
        "and join test_expression_tokens.py."
    )


def test_every_repository_writer_is_registered():
    found = _repository_writers()
    assert found == set(REPOSITORY), _message(
        "Repository", found - set(REPOSITORY), set(REPOSITORY) - found
    )


def test_every_aggregator_writer_is_registered():
    found = _aggregator_writers()
    assert found == set(AGGREGATOR), _message(
        "Aggregator", found - set(AGGREGATOR), set(AGGREGATOR) - found
    )


def test_every_provisioner_bucket_writer_is_registered():
    found = _provisioner_writers()
    assert found == set(PROVISIONER), _message(
        "Provisioner", found - set(PROVISIONER), set(PROVISIONER) - found
    )


def test_the_fast_path_never_writes_gc():
    """I3: the speculative consume must stay 0 RCU + 1 WCU and blind to ``gc``."""
    for name in ("_speculative_consume_once", "_speculative_consume_fill", "build_fill_write"):
        assert REPOSITORY[name] == (True, False)
        source = inspect.getsource(getattr(Repository, name))
        assert "BUCKET_FIELD_GC" not in source
        assert "grant_count" not in source


def test_only_grant_writers_write_gc():
    """I3: ``gc`` is written only where a grant is sized — a reset or roll
    (normal path, aggregator refill), a create or seed (create, normal, Path 2
    clone), or the freeze that preserves an existing grant's size when an
    item's count is raised — a legacy sibling's, or a just-created shard's
    that a doubling overtook — or an operator reset (a collapse, ADR-157,
    resets each quota on shard 0 at one shard like ``reset_bucket``)."""
    gc_writers = {
        name for table in (REPOSITORY, AGGREGATOR) for name, v in table.items() if v and v[1]
    }
    assert gc_writers == {
        "build_bucket_put_item",
        "build_composite_create",
        "build_composite_normal",
        "build_bucket_operation",
        "_build_quota_count_freeze",
        "_freeze_and_raise_shard_counts",
        "repair_created_quota_shard",
        "raise_shards",
        "_flip_closed",
        "get_or_create_bucket",
        "purge_namespace",
        "try_refill_bucket",
        "_quota_count_freeze",
        "_repair_quota_clones",
        "propagate_shard_count",
        "raise_bucket_shards",
    }


# Every bucket writer and the raise marker (ADR-156, #821): ``True`` when its
# own write refuses a live marker (``schema.raise_guard``), the name of the
# guarded builder or writer it sends through, or why it need not refuse one.
# A raise is pinned on everything it read, so a writer that is not held off
# only cancels it; the hot ones are held off so a raise is not starved.
_PINNED = "not held off: the raise is pinned on what it writes, and cancels"
_NEVER_DRIPPING = "never on a bucket holding a dripping limit: the raise replaces it"
_QUOTA_ONLY = "moves only a quota's tk or gc, which the raise neither moves nor copies"
_CREATE = "a create under attribute_not_exists(PK): the raise creates its own shards"
RAISE_MARKER = {
    "build_bucket_put_item": _CREATE,
    "build_composite_create": _CREATE,
    "get_or_create_bucket": _CREATE,
    "build_bucket_update_item": "the legacy single-limit write, unused by acquire",
    "build_composite_normal": True,
    "build_composite_retry": True,
    "build_composite_adjust": _PINNED + " (a quota's tk, or a legacy dripping tk it converts)",
    "build_bypass_consume": "moves only tc, which the raise neither reads nor pins",
    "build_stamp_fix": _PINNED,
    "build_bucket_operation": True,
    "build_quota_donor_debits": _QUOTA_ONLY,
    "_build_quota_count_freeze": _PINNED + " (shard_count, only on a lagging sibling)",
    "_freeze_and_raise_shard_counts": _PINNED + " (shard_count, only on a lagging sibling)",
    "repair_created_quota_shard": _PINNED + " (shard_count, only on a created quota shard)",
    "_build_bucket_param_update": _PINNED + " (cp / ra / rp / schedules, on a tk item)",
    "_speculative_consume_once": True,
    "_speculative_consume_fill": "build_fill_write",
    "build_fill_write": True,
    "_debit_fill_pair": "build_fill_write",
    "_reexpress_item": True,
    "build_fill_return": True,
    "return_fill_instants": "build_fill_return",
    "_return_after_raise": "build_fill_return",
    "raise_shards": "the raise itself: its marker refuses another's",
    "_close_and_flip": "the close refuses a live marker (close_root)",
    "_fence": "each fence refuses a live marker (fence_batch)",
    "_flip_closed": "the flip is pinned on the collapse's own fence (plan_flip)",
    "_drain_shards": "each delete is pinned on the fence, or on no live marker (drain_delete)",
    "_drop_closed_shards": "each delete is pinned on the fence it read (drain_delete)",
    "_finish_drain": "removes only drain_count, which no raise reads while it is set",
    "bump_shard_count": _NEVER_DRIPPING,
    "_propagate_shard_count": _NEVER_DRIPPING,
    "_propagate_window_start": _QUOTA_ONLY + " (a session window's ws, and vu)",
    "_stamp_bucket_disabled": _PINNED,
    "_stamp_bucket_cascade": _PINNED,
    "_stamp_bucket_soft": _PINNED,
    "fix_bucket_stamps": _PINNED,
    "_sync_one_bucket_shard": "fill_sync.reexpression",
    "purge_namespace": "deletes the namespace's items",
    "try_refill_bucket": True,
    "_donor_update_items": _NEVER_DRIPPING,
    "_clone_shard_guard": _NEVER_DRIPPING,
    "_quota_count_freeze": _NEVER_DRIPPING,
    "_repair_quota_clones": _NEVER_DRIPPING,
    "propagate_shard_count": _NEVER_DRIPPING,
    "try_proactive_shard": _NEVER_DRIPPING + " (it calls raise_bucket_shards for one)",
    "raise_bucket_shards": "the raise itself: its marker refuses another's",
}


def _source(name: str) -> str:
    if name == "fill_sync.reexpression":
        from zae_limiter import fill_sync

        return inspect.getsource(fill_sync.reexpression)
    owner = processor if name in AGGREGATOR else Repository
    return inspect.getsource(getattr(owner, name))


def test_every_bucket_writer_declares_the_raise_marker():
    """ADR-156: each bucket writer refuses a live raise marker, or says why not."""
    writers = {
        name for table in (REPOSITORY, AGGREGATOR) for name, v in table.items() if v is not None
    }
    assert writers == set(RAISE_MARKER), (
        f"undeclared: {sorted(writers - set(RAISE_MARKER))}; "
        f"declared but gone: {sorted(set(RAISE_MARKER) - writers)}"
    )


def test_guarded_writers_carry_the_guard():
    """A writer declared ``True`` builds the guard; one naming another sends through it."""
    for name, declared in RAISE_MARKER.items():
        if declared is True:
            source = _source(name)
            assert "raise_guard(" in source or "#rx" in source, name
        elif declared in RAISE_MARKER or declared == "fill_sync.reexpression":
            assert declared.split(".")[-1] in _source(name), (name, declared)
            if declared in RAISE_MARKER:
                assert RAISE_MARKER[declared] is True, (name, declared)
            else:
                assert "raise_guard(" in _source(declared), declared


def test_the_aggregator_never_writes_a_bypass_or_soft_stamp():
    """ADR-151 decision 8: only a write built from a fresh config read may set
    or extend a stamp's deadline. The aggregator reads no config, so none of
    its writers names either stamp; a Path 2 clone copies them verbatim from
    shard 0's image (``dict(base_item)``), deadline included, and so can never
    extend one."""
    for name in AGGREGATOR:
        source = inspect.getsource(getattr(processor, name))
        for stamp in ("BUCKET_FIELD_BYPASS", "BUCKET_FIELD_SOFT", '"bypass"', "_soft"):
            assert stamp not in source, f"aggregator writer {name} names {stamp}"
    assert "dict(base_item)" in inspect.getsource(processor.propagate_shard_count)


# --- Behavioural: what the pure builders actually write -----------------------

CAL = Limit.quota("cal", 1000, cron="0 0 * * *")
SES = Limit.quota("ses", 10, reset_after=timedelta(hours=5))
RPM = Limit.per_minute("rpm", 100)
_GC_SUFFIX = f"_{BUCKET_FIELD_GC}"


def _repo() -> Repository:
    return Repository(name="registry", region="us-east-1", _skip_deprecation_warning=True)


def _quota_states() -> dict[str, BucketState]:
    return {
        limit.name: BucketState.from_limit("e", "r", limit, 2_000, 4) for limit in (CAL, SES, RPM)
    }


def _written(kwargs: dict[str, Any]) -> set[str]:
    """Attribute names the ``UpdateExpression`` writes — never the condition,
    which may *read* ``gc`` (a donor debit is guarded on it)."""
    names = kwargs.get("ExpressionAttributeNames", {})
    tokens = re.findall(r"#[A-Za-z0-9_]+", kwargs.get("UpdateExpression", ""))
    return {names[t] for t in tokens}


def _writes_gc(kwargs: dict[str, Any]) -> bool:
    return any(name.endswith(_GC_SUFFIX) for name in _written(kwargs))


def _non_gc_builds() -> dict[str, list[dict[str, Any]]]:
    """Every pure builder declared as not writing ``gc``, fed quota inputs."""
    repo = _repo()
    states = _quota_states()
    expr, names, values = repo._build_bucket_param_update([CAL, SES, RPM], 7, {"old", "cal"})
    return {
        "build_bucket_update_item": [
            repo.build_bucket_update_item("e", "r", "cal", 1_000, 2_000, shard_id=1)["Update"]
        ],
        # A quota is debited here but never seeded: the builder writes
        # whatever seeds it is handed (a quota seed would carry `gc`), and its
        # only caller hands it unscheduled rate limits alone — pinned by
        # `test_the_retry_is_never_handed_a_quota_seed`.
        "build_composite_retry": [
            repo.build_composite_retry(
                "e",
                "r",
                consumed={"cal": 1_000, "ses": 1_000, "rpm": 1_000},
                seeds={"rpm": states["rpm"]},
            )["Update"]
        ],
        "build_composite_adjust": [
            repo.build_composite_adjust("e", "r", deltas={"cal": 1_000, "ses": -1_000})["Update"],
            # The self-trimming credit and its fallback (#721).
            repo.build_composite_adjust(
                "e",
                "r",
                deltas={"cal": -1_000, "ses": -1_000},
                ceilings={"cal": CreditCeiling(5_000, 10_000, 2, ("1m0h0", None))},
                pin=(2, None, ("1h9-17s500", None, "UTC")),
            )["Update"],
            repo.build_composite_adjust("e", "r", deltas={"cal": -1_000, "ses": -1_000}, trim=True)[
                "Update"
            ],
            # A quota credit guarded on its period (#721).
            repo.build_composite_adjust(
                "e",
                "r",
                deltas={"cal": -1_000, "ses": -1_000},
                ceilings={
                    "cal": CreditCeiling(5_000, 10_000, 2, (None, None), True, QuotaPeriodPin(9)),
                    "ses": CreditCeiling(
                        5_000, 10_000, 2, (None, None), True, QuotaPeriodPin(window=(3, 3))
                    ),
                },
                trim=True,
            )["Update"],
        ],
        "build_quota_donor_debits": [
            item["Update"]
            for item in repo.build_quota_donor_debits(
                "e",
                "r",
                [
                    QuotaDonorDebit(0, "cal", 1_000, 2, 5, None),
                    QuotaDonorDebit(0, "ses", 1_000, 2, None, 7, legacy_shard_count=4),
                ],
            )
        ],
        "_build_bucket_param_update": [
            {
                "UpdateExpression": expr,
                "ExpressionAttributeNames": names,
                "ExpressionAttributeValues": values,
            }
        ],
        "_donor_update_items": [
            item["Update"]
            for item in processor._donor_update_items(
                "t", "ns", "e", "r", [QuotaDonorDebit(1, "cal", 500, 2, None, None)]
            )
        ],
    }


def test_builders_declared_without_gc_never_write_it():
    """I3, behaviourally: fed quota states and debits, no builder declared
    ``(_, False)`` writes an attribute ending in ``_gc``."""
    builds = _non_gc_builds()
    for name in builds:
        declared = REPOSITORY.get(name, AGGREGATOR.get(name))
        assert declared is not None and declared[1] is False, name
    offenders = {
        name: sorted(_written(kwargs))
        for name, items in builds.items()
        for kwargs in items
        if _writes_gc(kwargs)
    }
    assert not offenders, f"declared not to write gc, but do: {offenders}"


def test_the_gc_detector_sees_a_gc_write():
    """The check above is not vacuous: builders that do write ``gc`` trip it."""
    repo = _repo()
    normal = repo.build_composite_normal(
        entity_id="e",
        resource="r",
        consumed={"cal": 0},
        refill_amounts={},
        now_ms=2,
        expected_rf=1,
        grant_counts={"cal": 4},
        pin_shard_count=4,
    )["Update"]
    freeze = repo._build_quota_count_freeze("e", "r", 1, 4, [("cal", 2)], 0)
    aggregator_freeze = processor._quota_count_freeze({"PK": "p", "SK": "s"}, 4, [("cal", 2)], 0)
    assert _writes_gc(normal) and _writes_gc(freeze) and _writes_gc(aggregator_freeze)


def test_the_retry_is_never_handed_a_quota_seed():
    """`build_composite_retry` is declared ``(True, False)`` on its caller's
    contract: `Lease._commit_initial`'s consumption-only retry seeds a limit
    only if it carries no schedule, no reset schedule and no window — which
    every quota does (ADR-137). A quota's seed would stamp `gc` with no pin."""
    from zae_limiter import lease

    source = inspect.getsource(lease.Lease._commit_initial)
    for guard in (
        "not e.state.sched",
        "not e.state.reset_sched",
        "e.state.reset_after_seconds is None",
    ):
        assert guard in source, f"the retry's seed filter lost `{guard}`"
    for quota in (CAL, SES):
        state = BucketState.from_limit("e", "r", quota, 2_000, 4)
        assert state.reset_sched or state.reset_after_seconds is not None
