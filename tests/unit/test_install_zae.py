"""Tests for the session start hook that installs zae (``scripts/install_zae.py``, #949).

Each test runs the command ``.claude/settings.json`` declares, in a real clone, against a
stand-in ``claude`` on the ``PATH``. The stand-in answers as Claude Code 2.1.358 did when
its ``plugin`` commands were tried by hand: ``install`` fails until the marketplace is
added, and ``list`` names the installs of every project, not only this one.
"""

from __future__ import annotations

import json
import os
import re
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
    if data["marketplace"] not in (None, args[3]):
        sys.exit("Marketplace 'zeroae': its source doesn't match its extraKnownMarketplaces entry")
    if data["network"] == "down":
        sys.exit("Failed to add marketplace: Could not resolve host: github.com")
    if data["network"] == "stalled":
        # git keeps the pipe open after claude itself is killed
        subprocess.run(["sleep", "20"])
    data["marketplace"] = args[3] if args[3] == known else None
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
        self.state.write_text(json.dumps({"network": "up", "marketplace": None, "plugins": []}))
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

    def new_worktree(self) -> Path:
        worktree = self.root / "worktree"
        self.git("worktree", "add", "-q", str(worktree), "-b", "topic", cwd=self.clone)
        return worktree

    def hook(self, checkout: Path) -> dict[str, Any]:
        """The hook as the checkout's settings declare it."""
        settings = json.loads((checkout / ".claude/settings.json").read_text())
        [hook] = [
            hook
            for group in settings["hooks"]["SessionStart"]
            for hook in group["hooks"]
            if "install_zae" in hook["command"]
        ]
        return dict(hook)

    def start_session(
        self, checkout: Path | None = None, *, folder: Path | None = None
    ) -> dict[str, Any]:
        """Run the hook as Claude Code does, and return what it told the session.

        ``folder`` is the session's current one, when it left the root of its checkout.
        """
        checkout = checkout or self.clone
        done = subprocess.run(
            ["bash", "-c", self.hook(checkout)["command"]],
            input='{"hook_event_name": "SessionStart", "source": "startup"}',
            cwd=folder or checkout,
            env={**self.env, "CLAUDE_PROJECT_DIR": str(checkout)},
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        return json.loads(done.stdout) if done.stdout else {}

    def set(self, **state: str) -> None:
        """``network``: ``up``, ``down`` (fails at once) or ``stalled`` (never answers).

        ``marketplace``: where the person added ``zeroae`` from.
        """
        data = json.loads(self.state.read_text())
        self.state.write_text(json.dumps({**data, **state}))

    def set_zae(self, checkout: Path, value: bool) -> None:
        """What ``claude plugin enable|disable --scope local`` writes in a checkout."""
        settings = checkout / ".claude/settings.local.json"
        settings.write_text(json.dumps({"enabledPlugins": {"zae@zeroae": value}}))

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


@pytest.mark.parametrize("source", ["https://github.com/zeroae/skills", "/home/me/skills"])
def test_a_marketplace_added_from_another_source_serves_as_well(
    machine: Machine, source: str
) -> None:
    machine.set(marketplace=source)

    assert "now installed" in machine.start_session()["systemMessage"]
    assert machine.installs() == [("project", str(machine.clone))]


def test_a_person_who_installed_zae_for_themselves_is_told_nothing(machine: Machine) -> None:
    machine.already_has(scope="user")

    assert machine.start_session() == {}
    assert machine.installs() == [("user", "")]


def test_an_install_covers_every_worktree_of_the_clone(machine: Machine) -> None:
    worktree = machine.new_worktree()
    machine.already_has(scope="project", projectPath=str(worktree))

    assert machine.start_session(machine.clone) == {}
    assert machine.start_session(worktree) == {}


def test_a_first_session_in_a_worktree_installs_for_the_main_checkout(machine: Machine) -> None:
    worktree = machine.new_worktree()

    assert "now installed" in machine.start_session(worktree)["systemMessage"]

    assert machine.installs() == [("project", str(machine.clone))]
    shutil.rmtree(worktree)
    assert machine.start_session() == {}


def test_a_main_checkout_that_does_not_turn_zae_on_is_left_as_it_is(machine: Machine) -> None:
    # an install there would add zae to its tracked settings
    worktree = machine.new_worktree()
    (machine.clone / ".claude/settings.json").write_text("{}")

    machine.start_session(worktree)

    assert machine.installs() == [("project", str(worktree))]


def test_a_session_that_moved_to_a_subfolder_installs_for_the_clone(machine: Machine) -> None:
    assert (
        "now installed" in machine.start_session(folder=machine.clone / "scripts")["systemMessage"]
    )
    assert machine.installs() == [("project", str(machine.clone))]


def test_an_install_from_a_deleted_worktree_does_not_count(machine: Machine) -> None:
    worktree = machine.new_worktree()
    machine.already_has(scope="project", projectPath=str(worktree))
    shutil.rmtree(worktree)

    assert "Start a new session" in machine.start_session()["systemMessage"]


def test_without_a_network_the_person_gets_the_commands_to_run(machine: Machine) -> None:
    machine.set(network="down")

    told = machine.start_session()

    commands = (
        "claude plugin marketplace add zeroae/skills --scope project; "
        "claude plugin install zae@zeroae --scope project"
    )
    assert commands in told["systemMessage"]
    assert commands in told["hookSpecificOutput"]["additionalContext"]


def test_without_a_network_a_session_that_has_zae_says_nothing(machine: Machine) -> None:
    machine.start_session()
    machine.set(network="down")

    assert machine.start_session() == {}


def test_a_stalled_network_does_not_hold_the_session(machine: Machine) -> None:
    machine.set(network="stalled")
    script = machine.clone / "scripts/install_zae.py"
    source, limit = script.read_text(), re.compile(r"^LIMIT_SECONDS = (\d+)$", re.MULTILINE)
    [seconds] = limit.findall(source)
    assert int(seconds) < machine.hook(machine.clone)["timeout"]  # past it, nobody is told
    script.write_text(limit.sub("LIMIT_SECONDS = 1", source))

    started = time.monotonic()
    told = machine.start_session()

    assert time.monotonic() - started < 10
    assert "claude plugin install" in told["systemMessage"]


def test_without_a_claude_command_only_claude_is_asked_to_look(machine: Machine) -> None:
    tools = machine.root / "tools"
    tools.mkdir()
    for tool in ("bash", "git", "python3"):
        (tools / tool).symlink_to(shutil.which(tool) or tool)
    machine.env["PATH"] = str(tools)

    told = machine.start_session()

    assert "systemMessage" not in told  # the clone may well have zae
    assert "lists no `zae:` skills" in told["hookSpecificOutput"]["additionalContext"]


def test_a_person_who_turned_zae_off_here_is_left_alone(machine: Machine) -> None:
    machine.set_zae(machine.clone, False)

    assert machine.start_session() == {}
    assert machine.installs() == []


def test_turning_zae_off_in_the_main_checkout_covers_its_worktrees(machine: Machine) -> None:
    # `claude plugin disable --scope local` writes there, whichever checkout it runs in, and
    # Claude Code reads that file before the worktree's own
    worktree = machine.new_worktree()
    machine.set_zae(machine.clone, False)
    machine.set_zae(worktree, True)

    assert machine.start_session(worktree) == {}
    assert machine.installs() == []


def test_a_ci_job_is_left_alone(machine: Machine) -> None:
    machine.env["CI"] = "true"

    assert machine.start_session() == {}
    assert machine.installs() == []


def test_a_person_with_ci_set_to_false_is_not_a_ci_job(machine: Machine) -> None:
    machine.env["CI"] = "false"

    assert "now installed" in machine.start_session()["systemMessage"]
