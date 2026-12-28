"""Tests for the release gate (``scripts/check_release_tag.py``, #951).

Each test reads the exit code and the message a release manager gets. Git is real, in a
throwaway repository with its own ``origin``. GitHub is a ``gh`` put first on ``PATH``, which
answers in the shape GitHub answered on 2026-12-28.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_release_tag.py"

TAG = "v1.2.3"


def _load() -> ModuleType:
    """Import ``scripts/check_release_tag.py`` (not an installed package) by path."""
    spec = importlib.util.spec_from_file_location("zae_check_release_tag", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gate = _load()

FAKE_GH = """#!/bin/sh
case "$*" in
  *"repos/zeroae/zae-limiter/actions/workflows/aws-e2e.yml/runs?"*) ;;
  *) echo "gh: Not Found (HTTP 404)" >&2; exit 1 ;;
esac
cat "$FAKE_GH_DIR/stderr" >&2
cat "$FAKE_GH_DIR/stdout"
exit "$(cat "$FAKE_GH_DIR/exit")"
"""


class Release:
    """A repository with ``main`` and a side branch, and the AWS runs GitHub lists for it."""

    def __init__(self, tmp_path: Path) -> None:
        self.clone = tmp_path / "clone"
        self.gh = tmp_path / "gh"
        self.gh.mkdir()
        origin = tmp_path / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(origin), str(self.clone)], check=True)
        self.git("checkout", "-q", "-b", "main")
        self.commit("first")
        self.main = self.commit("second")
        self.git("push", "-q", "origin", "main")
        self.git("checkout", "-q", "-b", "side")
        self.side = self.commit("never merged")
        self.git("checkout", "-q", "main")
        self.lists()

    def git(self, *args: str) -> str:
        done = subprocess.run(
            ["git", *args], cwd=self.clone, check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    def commit(self, message: str) -> str:
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def tag(self, commit: str) -> None:
        self.git("tag", "-a", TAG, commit, "-m", f"{TAG}: a theme")

    def lists(self, *pages: list[dict[str, Any]]) -> None:
        """What ``gh api --paginate --slurp`` prints: one object for each page."""
        total = sum(len(page) for page in pages)
        answer = [{"total_count": total, "workflow_runs": page} for page in pages or ([],)]
        self.answers(json.dumps(answer))

    def answers(self, stdout: str, stderr: str = "", code: int = 0) -> None:
        for name, text in (("stdout", stdout), ("stderr", stderr), ("exit", str(code))):
            (self.gh / name).write_text(text)


@pytest.fixture
def release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Release:
    # A git hook that runs the tests sets GIT_DIR, which would point every call below at
    # this checkout. A CI run sets GITHUB_ACTIONS, which changes how a refusal is printed.
    for name in [name for name in os.environ if name.startswith("GIT")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "A Maintainer")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "maintainer@example.com")
    release = Release(tmp_path)
    fake = tmp_path / "bin" / "gh"
    fake.parent.mkdir()
    fake.write_text(FAKE_GH)
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_GH_DIR", str(release.gh))
    monkeypatch.chdir(release.clone)
    return release


def run(head_sha: str, **changes: Any) -> dict[str, Any]:
    """An ``AWS E2E`` run as GitHub lists it: a green one that a push to ``main`` started."""
    return {
        "id": 42713424972,
        "name": "AWS E2E",
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "head_sha": head_sha,
        "display_title": "chore: Something merged (#846)",
        "html_url": "https://github.com/zeroae/zae-limiter/actions/runs/42713424972",
        **changes,
    }


class TestAccepted:
    def test_a_commit_of_main_with_a_green_run_passes(self, release, capsys):
        release.tag(release.main)
        release.lists([run(release.main)])
        assert gate.main([TAG]) == 0
        out = capsys.readouterr().out
        assert release.main in out
        assert "https://github.com/zeroae/zae-limiter/actions/runs/42713424972" in out

    @pytest.mark.parametrize("title", ["fix: Something", "AWS E2E (partial: a title, not a run)"])
    def test_a_labelled_pull_request_counts_whatever_its_title(self, release, title):
        release.tag(release.main)
        release.lists([run(release.main, event="pull_request", display_title=title)])
        assert gate.main([TAG]) == 0

    def test_the_green_run_is_found_among_others_and_on_a_later_page(self, release):
        release.tag(release.main)
        release.lists(
            [run(release.main, conclusion="cancelled"), dispatched(release.main, "AWS E2E")],
            [run(release.side), run(release.main)],
        )
        assert gate.main([TAG]) == 0


class TestNotOnMain:
    def test_a_commit_that_is_not_on_main_is_refused(self, release, capsys):
        release.tag(release.side)
        release.lists([run(release.side)])
        assert gate.main([TAG]) == 1
        out = capsys.readouterr().out
        assert "not on main" in out
        assert f"git tag -d {TAG}" in out
        assert f"git push origin :refs/tags/{TAG}" in out
        assert "tag a commit of main" in out

    def test_main_is_read_from_the_remote(self, release):
        """A clone that last fetched before the merge must not say "delete the tag"."""
        release.tag(release.main)
        release.lists([run(release.main)])
        release.git("update-ref", "refs/remotes/origin/main", f"{release.main}^")
        assert gate.main([TAG]) == 0

    def test_a_local_branch_named_origin_main_is_not_main(self, release, capsys):
        """Git reads a bare ``origin/main`` as that branch before the remote's main."""
        release.tag(release.side)
        release.lists([run(release.side)])
        release.git("branch", "origin/main", release.side)
        assert gate.main([TAG]) == 1
        assert "not on main" in capsys.readouterr().out

    def test_a_shallow_clone_cannot_tell(self, release, capsys, monkeypatch, tmp_path):
        """Its history is cut off, so an older commit of main only looks unreachable."""
        release.tag(f"{release.main}^")
        release.git("push", "-q", "origin", TAG)
        shallow = tmp_path / "shallow"
        origin = f"file://{tmp_path / 'origin.git'}"
        release.git("clone", "-q", "--depth=1", "--no-single-branch", origin, str(shallow))
        monkeypatch.chdir(shallow)
        assert gate.main([TAG]) == 1
        out = capsys.readouterr().out
        assert "git fetch --unshallow" in out
        assert "Delete the tag" not in out


class TestNoRunThatCounts:
    def test_no_run_at_all(self, release, capsys):
        release.tag(release.main)
        assert gate.main([TAG]) == 1
        out = capsys.readouterr().out
        assert f"gh workflow run aws-e2e.yml --ref {TAG}" in out
        assert "run the refused Release run again" in out
        assert "gh run rerun" in out
        assert "Pushing the tag again does nothing" in out
        assert "not on main" not in out

    @pytest.mark.parametrize("conclusion", ["failure", "cancelled", "skipped", "timed_out"])
    def test_a_run_that_did_not_succeed(self, release, capsys, conclusion):
        """A pull request labelled with something else leaves a run that ends ``skipped``."""
        release.tag(release.main)
        release.lists([run(release.main, event="pull_request", conclusion=conclusion)])
        assert gate.main([TAG]) == 1
        out = capsys.readouterr().out
        assert f"gh workflow run aws-e2e.yml --ref {TAG}" in out
        assert f"42713424972: {conclusion}" in out

    @pytest.mark.parametrize("status", ["queued", "in_progress", "waiting", "pending"])
    def test_a_run_that_is_still_going_is_waited_for(self, release, capsys, status):
        release.tag(release.main)
        going = {"status": status, "conclusion": None}
        release.lists([run(release.main, **going), run(release.main, conclusion="failure")])
        assert gate.main([TAG]) == 1
        out = capsys.readouterr().out
        assert "Wait for it instead of starting another" in out
        assert "gh workflow run" not in out
        assert "run the refused Release run again" in out

    def test_a_green_run_on_another_commit(self, release, capsys):
        """The answer is not trusted to be filtered: GitHub ignores a parameter it does not know."""
        release.tag(release.main)
        release.lists([run(release.side)])
        assert gate.main([TAG]) == 1
        assert f"gh workflow run aws-e2e.yml --ref {TAG}" in capsys.readouterr().out


def dispatched(head_sha: str, title: str, **changes: Any) -> dict[str, Any]:
    """A run started by hand. A run with a ``run-name`` carries it as its name too."""
    return run(head_sha, event="workflow_dispatch", name=title, display_title=title, **changes)


class TestStartedByHand:
    def test_a_run_with_pytest_args_is_partial(self, release, capsys):
        release.tag(release.main)
        title = "AWS E2E (partial: -k TestE2EAWSRateLimiting)"
        release.lists([dispatched(release.main, title)])
        assert gate.main([TAG]) == 1
        out = capsys.readouterr().out
        assert "42713424972: partial" in out
        assert "-k TestE2EAWSRateLimiting" in out
        assert f"gh workflow run aws-e2e.yml --ref {TAG}" in out

    @pytest.mark.parametrize("title", ["AWS E2E", "AWS E2E (whole suite) of my branch"])
    def test_a_run_whose_arguments_cannot_be_told(self, release, capsys, title):
        """Every run started by hand before #951 is titled ``AWS E2E``, whatever it ran."""
        release.tag(release.main)
        release.lists([dispatched(release.main, title)])
        assert gate.main([TAG]) == 1
        out = capsys.readouterr().out
        assert "42713424972: started by hand" in out
        assert "does not show whether it had pytest-args" in out
        assert f"gh workflow run aws-e2e.yml --ref {TAG}" in out

    @pytest.mark.parametrize(
        "title", ["chore: Something", "AWS E2E (whole suite)", "AWS E2E (partial: -x)"]
    )
    def test_a_trigger_the_check_does_not_know(self, release, capsys, title):
        """A push and a label take no arguments. A trigger added later might.

        Only a run started by hand gets its title from ``run-name``. GitHub titles any other,
        often after a commit or a pull request, which can say anything.
        """
        release.tag(release.main)
        release.lists([run(release.main, event="schedule", display_title=title)])
        assert gate.main([TAG]) == 1
        assert "42713424972: started by schedule" in capsys.readouterr().out

    def test_a_run_shown_to_have_no_pytest_args_counts(self, release):
        release.tag(release.main)
        release.lists([dispatched(release.main, "AWS E2E (whole suite)")])
        assert gate.main([TAG]) == 0

    def test_a_partial_run_is_not_waited_for(self, release, capsys):
        """Once it is green it still would not count."""
        release.tag(release.main)
        going = {"status": "in_progress", "conclusion": None}
        release.lists([dispatched(release.main, "AWS E2E (partial: -x)", **going)])
        assert gate.main([TAG]) == 1
        out = capsys.readouterr().out
        assert f"gh workflow run aws-e2e.yml --ref {TAG}" in out
        assert "Wait for it" not in out


class TestBothChecksAnswer:
    def test_a_commit_off_main_without_a_run_gets_one_message_for_each(self, release, capsys):
        release.tag(release.side)
        assert gate.main([TAG]) == 1
        out = capsys.readouterr().out
        assert "not on main" in out
        assert f"gh workflow run aws-e2e.yml --ref {TAG}" in out


class TestGitHubCannotBeAsked:
    def test_gh_fails(self, release, capsys):
        release.tag(release.main)
        release.answers("", 'Get "https://api.github.com/": connection refused\n', code=1)
        assert gate.main([TAG]) == 1
        out = capsys.readouterr().out
        assert "GitHub cannot be asked" in out
        assert "connection refused" in out
        assert "gh workflow run" not in out

    @pytest.mark.parametrize(
        "answer",
        [
            "<html>502</html>",
            '{"message": "Bad gateway"}',
            "[{}]",
            '[{"workflow_runs": [{}]}]',
        ],
    )
    def test_an_answer_that_is_not_a_list_of_runs(self, release, capsys, answer):
        release.tag(release.main)
        release.answers(answer)
        assert gate.main([TAG]) == 1
        assert "GitHub cannot be asked" in capsys.readouterr().out

    def test_gh_is_not_installed(self, release, capsys, monkeypatch, tmp_path):
        release.tag(release.main)
        git = subprocess.run(["which", "git"], capture_output=True, text=True, check=True)
        only_git = tmp_path / "only-git"
        only_git.mkdir()
        (only_git / "git").symlink_to(git.stdout.strip())
        monkeypatch.setenv("PATH", str(only_git))
        assert gate.main([TAG]) == 1
        out = capsys.readouterr().out
        assert "GitHub cannot be asked" in out
        assert "'gh'" in out

    def test_main_cannot_be_fetched(self, release, capsys):
        """The clone's own copy of main is not used instead: it may be old."""
        release.tag(release.main)
        release.lists([run(release.main)])
        release.git("remote", "set-url", "origin", "/nowhere/origin.git")
        assert gate.main([TAG]) == 1
        out = capsys.readouterr().out
        assert "GitHub cannot be asked" in out
        assert "/nowhere/origin.git" in out
        assert "Delete the tag" not in out


def test_a_tag_this_clone_does_not_have(release, capsys):
    assert gate.main([TAG]) == 1
    out = capsys.readouterr().out
    assert f"no tag {TAG} in this clone" in out
    assert f"git fetch origin refs/tags/{TAG}:refs/tags/{TAG}" in out


def test_a_workflow_run_shows_each_refusal_as_one_annotation(release, capsys, monkeypatch):
    """GitHub reads an annotation to the end of its line, and ``%`` as an escape."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    release.tag(release.side)
    release.lists([dispatched(release.side, "AWS E2E (partial: -k 100%)")])
    assert gate.main([TAG]) == 1
    off_main, no_run = capsys.readouterr().out.splitlines()
    assert off_main.startswith(f"::error::{TAG} is commit {release.side}, which is not on main.")
    assert no_run.startswith("::error::No AWS E2E run counts")
    assert "%0A  https://github.com/" in no_run
    assert "-k 100%25)" in no_run


class TestTheWorkflowTheCheckReads:
    """``aws-e2e.yml`` and the script agree on what a green run means."""

    @pytest.fixture
    def workflow(self) -> dict[str, Any]:
        path = _SCRIPT.parents[1] / ".github" / "workflows" / "aws-e2e.yml"
        loaded: dict[str, Any] = yaml.safe_load(path.read_text())
        return loaded

    def test_a_run_started_by_hand_gets_the_titles_the_check_looks_for(self, workflow):
        assert f"'{gate.WHOLE_SUITE}'" in workflow["run-name"]
        assert f"format('{gate.PARTIAL}{{0}})', inputs.pytest-args)" in workflow["run-name"]

    def test_the_title_speaks_of_every_input_that_can_shorten_the_suite(self, workflow):
        """``run-benchmarks`` only adds a job. YAML reads the key ``on`` as True."""
        inputs = workflow[True]["workflow_dispatch"]["inputs"]
        assert set(inputs) == {"pytest-args", "run-benchmarks"}

    def test_no_run_ends_green_without_the_suite(self, workflow):
        """A label other than ``aws-e2e`` skips the suite. Any job left would end the run green."""
        for name, job in workflow["jobs"].items():
            needs = job.get("needs", [])
            needs = [needs] if isinstance(needs, str) else needs
            assert name == "e2e" or "e2e" in needs, f"{name} needs {needs}"
