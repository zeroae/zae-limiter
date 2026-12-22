"""No log line on the acquire path can write an entity id (#893).

The entity id is routinely an API key, so it is never logged. Leaving it out
of the format string is not enough: a traceback (``exc_info=True``,
``logger.exception``) and an exception's own text both carry DynamoDB's
message, and DynamoDB quotes the item, whose key is
``{ns}/BUCKET#{entity_id}#{resource}#{shard}``. A log line says what failed
with :func:`zae_limiter.write_errors.failure_codes`: the error's type and
DynamoDB's codes.

The first test reads the source, the generated sync twins included, and
fails on the ways a log line here has leaked or plainly could: a traceback, a
handler's error, a name bound from it inside the handler, named by the handler
or not (assigned, unpacked, added to, looped over, or a formatted traceback
kept in a name), and an entity id passed by name. It is a guard, not a proof:
an error kept and logged after its handler, passed through a helper, or bound
some other way (a ``with``, a comprehension, an attribute or an item) is not
seen. The rest make each line that used to leak fail with an error quoting the
entity id.
"""

import ast
import logging
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import ClientError

import zae_limiter
from tests.unit.test_fill_instant_fast_path import RESOURCE, T0, Clock
from zae_limiter import Limit, RateLimiterUnavailable
from zae_limiter import lease as lease_module
from zae_limiter import limiter as limiter_module
from zae_limiter.lease import Lease

#: An entity id as a caller would use one: an API key.
SECRET = "sk-secret-key"

#: Every module a log line on the acquire path, a lease's exit or
#: ``delete_entity`` can come from, with its generated sync twin.
MODULES = (
    "repository.py",
    "lease.py",
    "limiter.py",
    "sync_repository.py",
    "sync_lease.py",
    "sync_limiter.py",
)
_LEVELS = {"debug", "info", "warning", "error", "exception", "critical", "log"}
#: The calls an exception may pass through on its way into a log line.
_SAFE = {"type", "failure_codes", "_failure_codes"}
#: Calls that format the error being handled, whatever they are passed.
_TRACEBACKS = {"format_exc", "format_exception", "exc_info"}
#: Names that hold an entity id.
_ENTITY_IDS = {"entity_id", "parent_id"}


def _quoting(code: str = "ValidationException", operation: str = "UpdateItem") -> ClientError:
    """An error whose text quotes the item, as DynamoDB's validation errors do."""
    return ClientError(
        {
            "Error": {
                "Code": code,
                "Message": f"The provided key ns/BUCKET#{SECRET}#{RESOURCE}#0 is not valid",
            }
        },
        operation,
    )


def _is_log_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _LEVELS
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "logger"
    )


def _called_name(call: ast.Call) -> str | None:
    func = call.func
    return func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)


def _yields_the_error(node: ast.AST) -> str | None:
    """The name of a call that returns the error being handled or its traceback."""
    if not isinstance(node, ast.Call):
        return None
    name = _called_name(node)
    if name in _TRACEBACKS:
        return name
    func = node.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        if (func.value.id, func.attr) == ("sys", "exception"):
            return name
    return None


def _raw(node: ast.AST) -> Iterator[ast.AST]:
    """``node`` and what is under it, short of what is reduced to a type or to codes."""
    if isinstance(node, ast.Call) and _called_name(node) in _SAFE:
        return
    if isinstance(node, ast.Attribute) and node.attr == "__class__":
        return
    yield node
    for child in ast.iter_child_nodes(node):
        yield from _raw(child)


def _passed_raw(node: ast.AST, names: set[str]) -> bool:
    """Whether one of ``names`` reaches ``node`` other than as its type or its codes."""
    return any(isinstance(part, ast.Name) and part.id in names for part in _raw(node))


def _bound(node: ast.AST) -> tuple[ast.AST | None, list[ast.expr]]:
    """What a statement binds names from, and the targets it binds."""
    if isinstance(node, ast.Assign):
        return node.value, node.targets
    if isinstance(node, ast.AnnAssign | ast.AugAssign | ast.NamedExpr):
        return node.value, [node.target]
    if isinstance(node, ast.For | ast.AsyncFor):
        return node.iter, [node.target]
    return None, []


def _holding_the_error(handler: ast.ExceptHandler) -> set[str]:
    """The handler's error, if it names it, and every name bound from it inside the handler."""
    names = {handler.name} if handler.name else set()
    while True:
        found = set()
        for node in ast.walk(handler):
            value, targets = _bound(node)
            if value is None:
                continue
            if _passed_raw(value, names) or any(map(_yields_the_error, _raw(value))):
                found |= {
                    name.id
                    for target in targets
                    for name in ast.walk(target)
                    if isinstance(name, ast.Name) and isinstance(name.ctx, ast.Store)
                }
        if found <= names:
            return names
        names |= found


def _leaks(source: str) -> list[str]:
    """Every log call in ``source`` that can carry an exception's text, by line."""
    tree = ast.parse(source)
    found = []
    for node in ast.walk(tree):
        if not _is_log_call(node):
            continue
        assert isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        if node.func.attr == "exception":
            found.append(f"line {node.lineno}: logger.exception() logs a traceback")
        if any(keyword.arg in ("exc_info", "stack_info") for keyword in node.keywords):
            found.append(f"line {node.lineno}: exc_info logs a traceback")
        for part in _raw(node):
            yields = _yields_the_error(part)
            if yields in _TRACEBACKS:
                found.append(f"line {node.lineno}: {yields}() logs a traceback")
            elif yields:
                found.append(f"line {node.lineno}: sys.{yields}() logs the error being handled")
        for part in ast.walk(node):
            named = part.id if isinstance(part, ast.Name) else getattr(part, "attr", None)
            if named in _ENTITY_IDS:
                found.append(f"line {node.lineno}: logs the entity id {named!r}")
    for handler in ast.walk(tree):
        if not isinstance(handler, ast.ExceptHandler):
            continue
        names = _holding_the_error(handler)
        who = repr(handler.name) if handler.name else "being handled"
        for node in ast.walk(handler):
            if _is_log_call(node) and _passed_raw(node, names):
                found.append(f"line {node.lineno}: logs the error {who} itself")
    return found


class TestTheSourceLogsNoExceptionText:
    @pytest.mark.parametrize("module", MODULES)
    def test_no_log_line_carries_a_traceback_or_an_errors_text(self, module) -> None:
        source = (Path(zae_limiter.__file__).parent / module).read_text()
        assert _leaks(source) == []

    @pytest.mark.parametrize(
        ("line", "why"),
        [
            ("logger.warning('x', exc_info=True)", "exc_info"),
            ("logger.exception('x')", "logger.exception"),
            ("logger.warning('x: %r', exc)", "the error 'exc' itself"),
            ("logger.warning('x: %s', str(exc))", "the error 'exc' itself"),
            ("logger.warning(f'x: {exc}')", "the error 'exc' itself"),
            ("logger.error('x', extra={'error': exc.response})", "the error 'exc' itself"),
            ("text = str(exc); logger.warning('x: %s', text)", "the error 'exc' itself"),
            ("code, text = 1, str(exc); logger.warning('x: %s', text)", "the error 'exc' itself"),
            ("text = ''; text += str(exc); logger.warning(text)", "the error 'exc' itself"),
            ("for arg in exc.args: logger.warning('x: %s', arg)", "the error 'exc' itself"),
            ("text = traceback.format_exc(); logger.warning(text)", "the error 'exc' itself"),
            ("logger.warning('x: %s', traceback.format_exc())", "format_exc() logs a traceback"),
            ("logger.warning('x: %s', sys.exception())", "exception() logs the error"),
            ("logger.warning('x for %s', entity_id)", "the entity id 'entity_id'"),
            ("logger.warning('x for %s', entry.parent_id)", "the entity id 'parent_id'"),
        ],
    )
    def test_the_check_sees_each_way_an_error_reaches_a_log_line(self, line, why) -> None:
        source = f"try:\n    pass\nexcept Exception as exc:\n    {line}\n"
        assert len(_leaks(source)) == 1 and why in _leaks(source)[0]

    @pytest.mark.parametrize(
        "line",
        [
            "text = traceback.format_exc(); logger.warning(text)",
            "err = sys.exception(); logger.warning('x: %s', err)",
            "_, err, _ = sys.exc_info(); logger.warning('x: %s', err)",
        ],
    )
    def test_the_check_sees_a_handler_that_does_not_name_its_error(self, line) -> None:
        source = f"try:\n    pass\nexcept Exception:\n    {line}\n"
        assert len(_leaks(source)) == 1 and "the error being handled" in _leaks(source)[0]

    @pytest.mark.parametrize(
        "line",
        [
            "logger.warning('x (%s)', type(exc).__name__)",
            "logger.warning('x (%s)', exc.__class__.__name__)",
            "logger.warning('x (%s)', failure_codes(exc))",
            "logger.warning('x (%s)', write_errors.failure_codes(exc))",
            "logger.error('x (%s)', _failure_codes(exc))",
            "logger.error('x (%s)', failure_codes(sys.exception()))",
            "logger.debug('x for resource=%s', resource)",
        ],
    )
    def test_the_check_allows_a_type_and_dynamodbs_codes(self, line) -> None:
        source = f"try:\n    pass\nexcept Exception as exc:\n    {line}\n"
        assert _leaks(source) == []


def _the_warning(caplog, said: str, *names: str) -> logging.LogRecord:
    """The one warning containing ``said``: it names ``names``, and never the entity."""
    records = [r for r in caplog.records if said in r.getMessage()]
    assert len(records) == 1, caplog.text
    record = records[0]
    assert record.levelname == "WARNING"
    assert record.exc_info is None and record.exc_text is None  # no traceback
    for name in names:
        assert name in record.getMessage()
    assert SECRET not in caplog.text
    return record


@pytest.fixture
def clock(limiter) -> Clock:
    clock = Clock(T0)
    limiter._repository._now_ms = lambda: clock.now
    return clock


class TestALogLineNeverQuotesTheEntity:
    """Each write below fails with DynamoDB quoting the item; the log names codes only."""

    async def test_a_soft_debit_that_fails(self, limiter, clock, caplog, monkeypatch) -> None:
        """The ticket's reproduction: ``acquire()`` for a soft dripping limit."""
        repo = limiter._repository
        await repo.set_limits(
            SECRET,
            [Limit.per_minute("rpm", 100), Limit.per_minute("tpm", 1000, soft=True)],
            resource=RESOURCE,
        )
        async with limiter.acquire(SECRET, RESOURCE, consume={"rpm": 1, "tpm": 1}):
            pass  # the slow path creates the bucket

        async def refused(*args: Any, **kwargs: Any) -> Any:
            raise _quoting()

        monkeypatch.setattr(repo, "_debit_fill_pair", refused)
        clock.now = T0 + 1_000
        with caplog.at_level("DEBUG", logger="zae_limiter"):
            async with limiter.acquire(SECRET, RESOURCE, consume={"rpm": 1, "tpm": 3}):
                pass
        _the_warning(
            caplog,
            "soft debit failed",
            f"resource={RESOURCE}",
            "shard=0",
            "ClientError ValidationException",
        )

    async def test_a_bypass_refund_that_fails(self, limiter, caplog, monkeypatch) -> None:
        async def refused(*args: Any, **kwargs: Any) -> Any:
            raise _quoting()

        monkeypatch.setattr(lease_module, "write_credit", refused)
        with caplog.at_level("DEBUG", logger="zae_limiter"):
            await limiter._repository._refund_bypassed_debit(
                SECRET, RESOURCE, {"rpm": 1}, 0, SimpleNamespace(buckets=[])
            )
        _the_warning(caplog, "bypass refund failed", "shard=0", "(ClientError ValidationException)")

    async def test_a_window_fan_out_write_that_fails(self, limiter, caplog, monkeypatch) -> None:
        repo = limiter._repository
        client = await repo._get_client()

        async def refused(**kwargs: Any) -> Any:
            raise _quoting()

        monkeypatch.setattr(client, "update_item", refused)
        with caplog.at_level("DEBUG", logger="zae_limiter"):
            written = await repo._propagate_window_start(
                SECRET, RESOURCE, shard_id=0, shard_count=2, windows={"session": (T0, 3600)}
            )
        assert written == 0
        _the_warning(caplog, "fan-out write failed", "shard=1", "(ClientError ValidationException)")

    async def test_an_incomplete_delete_that_cannot_be_audited(
        self, limiter, caplog, monkeypatch
    ) -> None:
        repo = limiter._repository
        await repo.create_entity(SECRET)

        async def one_left(keys: list[dict[str, Any]]) -> tuple[int, int]:
            return 1, 1

        async def refused(**kwargs: Any) -> Any:
            raise _quoting(operation="PutItem")

        monkeypatch.setattr(repo, "_batch_delete_all", one_left)
        monkeypatch.setattr(repo, "_log_audit_event", refused)
        with caplog.at_level("DEBUG", logger="zae_limiter"), pytest.raises(RateLimiterUnavailable):
            await repo.delete_entity(SECRET)
        _the_warning(
            caplog,
            "Could not audit an incomplete entity delete",
            "(ClientError ValidationException)",
        )

    def test_a_credit_whose_ceiling_cannot_be_checked(self, caplog, monkeypatch) -> None:
        def broken(*args: Any, **kwargs: Any) -> Any:
            raise ValueError(f"the bucket of {SECRET} holds no capacity")

        monkeypatch.setattr(lease_module, "credit_ceiling", broken)
        with caplog.at_level("DEBUG", logger="zae_limiter"):
            ceilings = lease_module.credit_ceilings(
                [("rpm", object())], {"rpm": -1}, T0, None, None
            )
        assert ceilings == {}
        _the_warning(caplog, "Could not check a credit against its ceiling", "(ValueError)")

    async def test_a_quota_shard_repair_that_fails(self, caplog) -> None:
        async def refused(*args: Any) -> Any:
            raise _quoting()

        lease = Lease(repository=SimpleNamespace(repair_created_quota_shard=refused))
        with caplog.at_level("DEBUG", logger="zae_limiter"):
            await lease._repair_created_quota_shards([(SECRET, RESOURCE, 1, 2, ["rpd"])])
        _the_warning(
            caplog,
            "quota shard count repair failed",
            f"resource={RESOURCE}",
            "shard=1",
            "(ClientError ValidationException)",
        )

    async def test_a_predecessors_bucket_that_cannot_be_claimed(self, caplog, monkeypatch) -> None:
        async def refused(*args: Any) -> Any:
            raise _quoting(operation="GetItem")

        key = (SECRET, RESOURCE, 0)
        entry = SimpleNamespace(_stamp_owner=True, _is_new=False, _parent_incarnation="new")
        monkeypatch.setattr(
            lease_module, "_retry_failure_images", lambda exc, keys: {key: {"pinc": {"S": "old"}}}
        )
        lease = Lease(repository=SimpleNamespace(restamp_owner_if_current=refused))
        with caplog.at_level("DEBUG", logger="zae_limiter"):
            assert await lease._claim_owner_stamps({key: [entry]}, RuntimeError()) is False
        _the_warning(
            caplog,
            "could not claim a predecessor's bucket",
            "shard=0",
            "(ClientError ValidationException)",
        )

    async def test_a_window_fan_out_that_fails(self, caplog) -> None:
        async def refused(*args: Any) -> Any:
            raise _quoting()

        lease = Lease(repository=SimpleNamespace(_propagate_window_start=refused))
        with caplog.at_level("DEBUG", logger="zae_limiter"):
            await lease._fan_out_windows({(SECRET, RESOURCE, 0, 2): {"session": (T0, 3600)}})
        _the_warning(
            caplog,
            "duration-window fan-out failed",
            f"resource={RESOURCE}",
            "(ClientError ValidationException)",
        )

    async def test_a_rejected_pass_whose_quota_move_is_not_written(
        self, limiter, caplog, monkeypatch
    ) -> None:
        class Refused:
            def __init__(self, **kwargs: Any) -> None:
                pass

            async def _commit_initial(self) -> None:
                raise _quoting(code="TransactionCanceledException", operation="TransactWriteItems")

        monkeypatch.setattr(limiter_module, "Lease", Refused)
        entry = SimpleNamespace(consumed=0, resource=RESOURCE)
        with caplog.at_level("DEBUG", logger="zae_limiter"):
            await limiter._commit_rejected_moves([entry], [])
        _the_warning(
            caplog,
            "quota move on resource",
            RESOURCE,
            "ClientError TransactionCanceledException",
        )

    async def test_a_rejected_pass_whose_stamp_correction_is_not_written(
        self, limiter, caplog, monkeypatch
    ) -> None:
        async def refused(*args: Any, **kwargs: Any) -> Any:
            raise _quoting()

        monkeypatch.setattr(limiter._repository, "fix_bucket_stamps", refused)
        entry = SimpleNamespace(
            _is_new=False,
            _seed=False,
            entity_id=SECRET,
            resource=RESOURCE,
            _shard_id=0,
            _bypass=False,
            _bypass_restamp=(T0 + 60_000, None),
            _soft_restamp=False,
        )
        with caplog.at_level("DEBUG", logger="zae_limiter"):
            await limiter._fix_rejected_stamps([entry], T0)
        _the_warning(
            caplog, "stamp correction on resource", RESOURCE, "ClientError ValidationException"
        )
