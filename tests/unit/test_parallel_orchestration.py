"""`zae_limiter._parallel.run_parallel`: the sync limiter's and lease's executor (ADR-148)."""

import dataclasses
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

from zae_limiter import _parallel
from zae_limiter._parallel import run_parallel


def _thread_name() -> str:
    return threading.current_thread().name


class TestRunParallel:
    def test_one_function_runs_in_place(self):
        repo = SimpleNamespace(_parallel_mode="threadpool", _executor_fn=None)
        assert run_parallel(repo, [_thread_name]) == (threading.current_thread().name,)

    def test_the_repository_executor_is_used_when_it_has_one(self):
        calls = []

        def executor(funcs):
            calls.append(len(funcs))
            return [fn() for fn in funcs]

        repo = SimpleNamespace(_parallel_mode="serial", _executor_fn=executor)
        assert run_parallel(repo, [lambda: 1, lambda: 2]) == (1, 2)
        assert calls == [2]

    def test_a_repository_without_parallel_mode_runs_serially(self):
        # A test double answers every attribute; only instance attributes count.
        assert run_parallel(MagicMock(), [lambda: 1, lambda: 2]) == (1, 2)

    def test_an_object_without_instance_attributes_runs_serially(self):
        assert run_parallel(object(), [lambda: 1, lambda: 2]) == (1, 2)

    def test_threadpool_runs_on_the_orchestration_pool_not_the_caller(self):
        repo = SimpleNamespace(_parallel_mode="threadpool", _executor_fn=None)
        names = run_parallel(repo, [_thread_name, _thread_name])
        assert all(name.startswith("zae-limiter") for name in names)
        assert run_parallel(repo, [lambda: 1, lambda: 2]) == (1, 2)

    def test_a_gather_inside_orchestration_work_runs_in_place(self):
        """A nested gather never waits on the pool its caller holds a worker of."""
        repo = SimpleNamespace(_parallel_mode="threadpool", _executor_fn=None)

        def nested():
            outer = _thread_name()
            inner = run_parallel(repo, [_thread_name, _thread_name])
            return outer, inner

        (outer, inner), _ = run_parallel(repo, [nested, nested])
        assert inner == (outer, outer)

    def test_the_pool_is_created_once(self):
        assert _parallel._orchestration_pool() is _parallel._orchestration_pool()


def _fail_while_handling(inner: Exception):
    """A call that raises a wrapper, with no ``from``, while it handles ``inner``."""

    def fail() -> None:
        try:
            raise inner
        except Exception:
            raise RuntimeError("a wrapper raised while handling it")

    return fail


class TestAPooledErrorKeepsItsContext:
    """An error raised on a worker reaches the caller as it was raised (#891).

    ``Future.result()`` raises the worker's error again on the caller's
    thread. Python sets the ``__context__`` of whatever is raised to the
    error being handled there, so inside an ``except`` block the caller's
    error replaced the one the worker's error was raised while handling: an
    IAM denial held only as context was lost, and ``acquire()`` degraded.
    """

    def test_on_the_orchestration_pool(self):
        inner = ValueError("what the worker was handling")
        repo = SimpleNamespace(_parallel_mode="threadpool", _executor_fn=None)

        try:
            raise KeyError("what the caller is handling")
        except KeyError:
            try:
                run_parallel(repo, [_fail_while_handling(inner), lambda: 1])
            except RuntimeError as error:
                assert error.__context__ is inner
            else:
                raise AssertionError("the worker's error was not raised")

    def test_on_the_repositorys_own_pool(self):
        from zae_limiter.sync_repository import SyncRepository

        inner = ValueError("what the worker was handling")
        repo = SyncRepository(
            name="test",
            region="us-east-1",
            _skip_deprecation_warning=True,
            parallel_mode="threadpool",
        )
        try:
            try:
                raise KeyError("what the caller is handling")
            except KeyError:
                try:
                    repo._run_in_executor(_fail_while_handling(inner), lambda: 1)
                except RuntimeError as error:
                    assert error.__context__ is inner
                else:
                    raise AssertionError("the worker's error was not raised")
        finally:
            repo._cleanup_thread_pool()

    def test_an_error_with_no_context_takes_the_callers_as_before(self):
        repo = SimpleNamespace(_parallel_mode="threadpool", _executor_fn=None)

        def fail() -> None:
            raise RuntimeError("raised while handling nothing")

        try:
            raise KeyError("what the caller is handling")
        except KeyError as handled:
            try:
                run_parallel(repo, [fail, lambda: 1])
            except RuntimeError as error:
                assert error.__context__ is handled
            else:
                raise AssertionError("the worker's error was not raised")

    def test_an_error_that_refuses_assignment_keeps_its_context(self):
        """A frozen dataclass exception raises on ``error.__context__ = ...``."""

        @dataclasses.dataclass(frozen=True)
        class FrozenError(Exception):
            detail: str

        repo = SimpleNamespace(_parallel_mode="threadpool", _executor_fn=None)
        inner = ValueError("what the worker was handling")

        def fail() -> None:
            try:
                raise inner
            except ValueError:
                raise FrozenError("a wrapper raised while handling it")

        try:
            raise KeyError("what the caller is handling")
        except KeyError:
            try:
                run_parallel(repo, [fail, lambda: 1])
            except FrozenError as error:
                assert error.__context__ is inner
            else:
                raise AssertionError("the worker's error was not raised")
