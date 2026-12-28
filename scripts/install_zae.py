#!/usr/bin/env python3
"""Install the zae plugin for this clone when it is missing (a SessionStart hook, #949).

``.claude/settings.json`` turns zae on, but Claude Code neither installs a plugin a project
turns on nor offers it, so a new contributor would work without it and never be told. This
hook installs it at project scope, which changes no file in the clone, and tells the person
and Claude to start a new session. A clone that has zae hears nothing.

It never fails the session: when the install fails, or is not done in ``LIMIT_SECONDS``, it
names the commands to run instead.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

PLUGIN = "zae@zeroae"
LIST = ["claude", "plugin", "list", "--json"]
# `install` alone fails in a new configuration: Claude Code may not have added the project's
# marketplace yet. Adding one it already has changes nothing, and fails when the person added it
# from another source (a URL, a local folder), which `install` accepts: so `install` decides.
ADD = ["claude", "plugin", "marketplace", "add", "zeroae/skills", "--scope", "project"]
INSTALL = ["claude", "plugin", "install", PLUGIN, "--scope", "project"]
BY_HAND = f"{' '.join(ADD)}; {' '.join(INSTALL)}"

# For the whole run. A session's first answer waits for its start hooks, and Claude Code's own
# limit on fetching a marketplace is two minutes for each of two attempts.
LIMIT_SECONDS = 30


def _run(command: list[str], folder: Path, deadline: float) -> str | None:
    """The command's output, or None when it is missing, fails or outlives the deadline."""
    try:
        process = subprocess.Popen(
            command,
            cwd=folder,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
    except OSError:
        return None
    try:
        output, _ = process.communicate(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        # The whole group: a git it started would hold the pipe open and keep us waiting.
        os.killpg(process.pid, signal.SIGTERM)
        process.communicate()
        return None
    return output if process.returncode == 0 else None


def _checkouts(project: Path) -> list[Path]:
    """The checkouts of this clone that still exist, the main one first."""
    listing = subprocess.run(
        ["git", "worktree", "list", "--porcelain"], cwd=project, capture_output=True, text=True
    )
    paths = [Path(line[9:]) for line in listing.stdout.splitlines() if line[:9] == "worktree "]
    return [path.resolve() for path in paths if path.exists()] or [project]


def _covers(plugin: dict[str, Any], checkouts: list[Path]) -> bool:
    """Whether this install loads here: one for the person, or one made in this clone.

    ``claude plugin list`` names the installs of every project, and an install made in one
    checkout of a clone loads in all of them.
    """
    if plugin["id"] != PLUGIN:
        return False
    path = plugin.get("projectPath")
    return path is None or Path(path).resolve() in checkouts


def _choice(settings: Path) -> bool | None:
    """Whether this settings file turns zae on or off, or None when it does not say."""
    try:
        choice: bool | None = json.loads(settings.read_text())["enabledPlugins"][PLUGIN]
    except (OSError, ValueError, KeyError):
        return None
    return choice


def _turned_off(checkouts: list[Path], project: Path) -> bool:
    """Whether the person turned zae off for themselves.

    Claude Code writes that to the main checkout, also from a worktree, and reads it first.
    """
    choices = [_choice(path / ".claude/settings.local.json") for path in (checkouts[0], project)]
    return next((choice for choice in choices if choice is not None), None) is False


def _install_folder(checkouts: list[Path], project: Path) -> Path:
    """The main checkout, since an install goes with the checkout it was made in.

    Not one whose own settings do not turn zae on (an older commit): the install would edit them.
    """
    return checkouts[0] if _choice(checkouts[0] / ".claude/settings.json") else project


def _tell(claude: str, person: str | None = None) -> None:
    message: dict[str, Any] = {
        "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": claude}
    }
    if person is not None:
        message["systemMessage"] = person
    print(json.dumps(message))


def main() -> None:
    project = Path(os.environ["CLAUDE_PROJECT_DIR"]).resolve()
    checkouts = _checkouts(project)
    # A CI job has no next session to start, and would repeat the message in its comments.
    if os.environ.get("CI") == "true" or _turned_off(checkouts, project):
        return
    deadline = time.monotonic() + LIMIT_SECONDS
    listing = _run(LIST, project, deadline)
    if listing is None:
        # Some apps run Claude Code without a `claude` command. zae may be here, so nothing is
        # shown to the person; Claude can see whether it is.
        _tell(
            "A session start hook could not check for the zae plugin, which this repo plans, "
            "builds and reviews with. If this session lists no `zae:` skills, begin your first "
            f"reply by asking the person to run `{BY_HAND}` and to start a new session."
        )
        return
    if any(_covers(plugin, checkouts) for plugin in json.loads(listing)):
        return
    folder = _install_folder(checkouts, project)
    _run(ADD, folder, deadline)
    if _run(INSTALL, folder, deadline) is not None:
        _tell(
            person="zae, the plugin this repo plans, builds and reviews with, was missing and is "
            "now installed for this clone. Start a new session before you begin work, so that it "
            "loads from the start.",
            claude="The zae plugin was missing when this session started, and a session start "
            "hook has just installed it for this clone. Begin your first reply by telling the "
            "person this, and to start a new session before they begin work, so that it loads "
            "from the start.",
        )
    else:
        _tell(
            person="zae, the plugin this repo plans, builds and reviews with, is missing and "
            "could not be installed. Check your network connection and start a new session to try "
            f"again, or run this in your clone to see what is wrong: {BY_HAND}",
            claude="The zae plugin is missing, and a session start hook could not install it, "
            "often for want of a network connection. Begin your first reply by telling the person "
            "this, and to check their connection and start a new session, which tries again, or "
            f"to run this in their clone to see what is wrong: {BY_HAND}",
        )


if __name__ == "__main__":
    main()
