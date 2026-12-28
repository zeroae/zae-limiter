"""Tests for the session start hook that installs zae (``scripts/install_zae.py``, #949).

Each test runs the command ``.claude/settings.json`` declares, in a real clone, against a
stand-in ``claude`` on the ``PATH``. The stand-in answers as Claude Code 2.1.358 did when
its ``plugin`` commands were tried by hand: ``install`` fails until the marketplace is
added, and ``list`` names the installs of every project, not only this one.
"""

from __future__ import annotations

import json
import os
import runpy
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

_REPO = Path(__file__).resolve().parents[2]

_FAKE_CLAUDE = f"""#!{sys.executable}
import json, os, subprocess, sys
from pathlib import Path

state = Path(os.environ["CLAUDE_CONFIG_DIR"], "state.json")
data = json.loads(state.read_text())
args = sys.argv[1:]
code = 0
if args[:2] == ["plugin", "list"]:
    print(json.dumps(data["plugins"]))
elif args[:3] == ["plugin", "marketplace", "add"]:
    settings = json.loads(Path(".claude/settings.json").read_text())
    known = settings["extraKnownMarketplaces"]["zeroae"]["source"]["repo"]
    if data["network"] == "down":
        sys.exit("Failed to add marketplace: Could not resolve host: github.com")
    if data["network"] == "stalled":
        # git keeps the pipe open after claude itself is killed
        subprocess.run(["sleep", "20"])
    data["marketplace"] = args[3] == known
elif args[:3] == ["plugin", "install", "zae@zeroae"] and data["marketplace"]:
    scope = args[args.index("--scope") + 1]
    data["plugins"].append(
        {{"id": "zae@zeroae", "scope": scope, "enabled": True, "projectPath": os.getcwd()}}
    )
else:
    print("Plugin not found in marketplace", file=sys.stderr)
    code = 1
state.write_text(json.dumps(data))
sys.exit(code)
"""


class Machine:
    """One person's computer: a clone of the repo and a Claude Code configuration."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.config = root / "config"
        self.config.mkdir()
        self.state = self.config / "state.json"
        self.state.write_text(json.dumps({"network": "up", "marketplace": False, "plugins": []}))
        bin_dir = root / "bin"
        bin_dir.mkdir()
        (bin_dir / "claude").write_text(_FAKE_CLAUDE)
        (bin_dir / "claude").chmod(0o755)
        self.env = {
            **{k: v for k, v in os.environ.items() if k != "CI" and not k.startswith("GIT_")},
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "CLAUDE_CONFIG_DIR": str(self.config),
        }
        self.clone = self.new_clone("clone")

    def git(self, *args: str, cwd: Path) -> None:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run(["git", *identity, *args], cwd=cwd, env=self.env, check=True)

    def new_clone(self, name: str) -> Path:
        clone = self.root / name
        for path in (".claude/settings.json", "scripts/install_zae.py"):
            (clone / path).parent.mkdir(parents=True)
            shutil.copy(_REPO / path, clone / path)
        self.git("init", "-q", cwd=clone)
        self.git("add", ".", cwd=clone)
        self.git("commit", "-q", "-m", "c", cwd=clone)
        return clone

    def start_session(self, checkout: Path | None = None) -> dict[str, Any]:
        """Run the hook as Claude Code does, and return what it told the session."""
        checkout = checkout or self.clone
        settings = json.loads((checkout / ".claude/settings.json").read_text())
        [hook] = [
            hook
            for group in settings["hooks"]["SessionStart"]
            for hook in group["hooks"]
            if "install_zae" in hook["command"]
        ]
        done = subprocess.run(
            ["bash", "-c", hook["command"]],
            input='{"hook_event_name": "SessionStart", "source": "startup"}',
            cwd=checkout,
            env={**self.env, "CLAUDE_PROJECT_DIR": str(checkout)},
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        return json.loads(done.stdout) if done.stdout else {}

    def set_network(self, network: str) -> None:
        """``up``, ``down`` (fails at once) or ``stalled`` (connects, then never answers)."""
        data = json.loads(self.state.read_text())
        self.state.write_text(json.dumps({**data, "network": network}))

    def already_has(self, **plugin: Any) -> None:
        """Record an install made before the session."""
        data = json.loads(self.state.read_text())
        data["plugins"].append({"id": "zae@zeroae", "enabled": True, **plugin})
        self.state.write_text(json.dumps(data))

    def installs(self) -> list[tuple[str, str]]:
        plugins = json.loads(self.state.read_text())["plugins"]
        return [(plugin["scope"], plugin.get("projectPath", "")) for plugin in plugins]


@pytest.fixture
def machine(tmp_path: Path) -> Machine:
    return Machine(tmp_path)


def test_a_first_session_installs_zae_and_says_what_to_do_next(machine: Machine) -> None:
    told = machine.start_session()

    assert machine.installs() == [("project", str(machine.clone))]
    assert "zae" in told["systemMessage"]
    assert "now installed" in told["systemMessage"]
    assert "Start a new session" in told["systemMessage"]
    context = told["hookSpecificOutput"]
    assert context["hookEventName"] == "SessionStart"
    assert "start a new session" in context["additionalContext"]


def test_a_session_after_the_install_says_nothing(machine: Machine) -> None:
    machine.start_session()

    assert machine.start_session() == {}
    assert machine.installs() == [("project", str(machine.clone))]


def test_an_install_in_another_clone_does_not_count(machine: Machine) -> None:
    machine.start_session()
    other = machine.new_clone("other")

    assert "Start a new session" in machine.start_session(other)["systemMessage"]
    assert machine.installs()[-1] == ("project", str(other))


def test_a_person_who_installed_zae_for_themselves_is_told_nothing(machine: Machine) -> None:
    machine.already_has(scope="user")

    assert machine.start_session() == {}
    assert machine.installs() == [("user", "")]


def test_an_install_covers_every_worktree_of_the_clone(machine: Machine) -> None:
    worktree = machine.root / "worktree"
    machine.git("worktree", "add", "-q", str(worktree), "-b", "topic", cwd=machine.clone)
    machine.already_has(scope="project", projectPath=str(worktree))

    assert machine.start_session(machine.clone) == {}
    assert machine.start_session(worktree) == {}


def test_an_install_from_a_deleted_worktree_does_not_count(machine: Machine) -> None:
    worktree = machine.root / "worktree"
    machine.git("worktree", "add", "-q", str(worktree), "-b", "topic", cwd=machine.clone)
    machine.already_has(scope="project", projectPath=str(worktree))
    shutil.rmtree(worktree)

    assert "Start a new session" in machine.start_session()["systemMessage"]


def test_without_a_network_the_person_gets_the_commands_to_run(machine: Machine) -> None:
    machine.set_network("down")

    told = machine.start_session()

    commands = (
        "claude plugin marketplace add zeroae/skills --scope project && "
        "claude plugin install zae@zeroae --scope project"
    )
    assert commands in told["systemMessage"]
    assert commands in told["hookSpecificOutput"]["additionalContext"]


def test_without_a_network_a_session_that_has_zae_says_nothing(machine: Machine) -> None:
    machine.start_session()
    machine.set_network("down")

    assert machine.start_session() == {}


def test_a_stalled_network_does_not_hold_the_session(
    machine: Machine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.set_network("stalled")
    for name, value in {**machine.env, "CLAUDE_PROJECT_DIR": str(machine.clone)}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("CI", raising=False)
    hook = runpy.run_path(str(machine.clone / "scripts/install_zae.py"))
    monkeypatch.setitem(hook["main"].__globals__, "LIMIT_SECONDS", 1)

    started = time.monotonic()
    hook["main"]()

    assert time.monotonic() - started < 10
    assert "claude plugin install" in json.loads(capsys.readouterr().out)["systemMessage"]


def test_without_a_claude_command_only_claude_is_asked_to_look(machine: Machine) -> None:
    (machine.root / "bin" / "claude").write_text("#!/bin/sh\nexit 127\n")

    told = machine.start_session()

    assert "systemMessage" not in told  # the clone may well have zae
    assert "lists no `zae:` skills" in told["hookSpecificOutput"]["additionalContext"]


def test_a_person_who_turned_zae_off_here_is_left_alone(machine: Machine) -> None:
    (machine.clone / ".claude/settings.local.json").write_text(
        json.dumps({"enabledPlugins": {"zae@zeroae": False}})
    )

    assert machine.start_session() == {}
    assert machine.installs() == []


def test_turning_zae_off_in_the_main_checkout_covers_its_worktrees(machine: Machine) -> None:
    # `claude plugin disable --scope local` writes there, whichever checkout it runs in
    worktree = machine.root / "worktree"
    machine.git("worktree", "add", "-q", str(worktree), "-b", "topic", cwd=machine.clone)
    (machine.clone / ".claude/settings.local.json").write_text(
        json.dumps({"enabledPlugins": {"zae@zeroae": False}})
    )

    assert machine.start_session(worktree) == {}
    assert machine.installs() == []


def test_a_ci_job_is_left_alone(machine: Machine) -> None:
    machine.env["CI"] = "true"

    assert machine.start_session() == {}
    assert machine.installs() == []
