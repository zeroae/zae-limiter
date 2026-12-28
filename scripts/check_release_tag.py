#!/usr/bin/env python3
"""Refuse a release tag that is not on ``main``, or that real AWS did not pass (#951).

The ``Release`` workflow runs this before it builds anything, so a refused tag uploads nothing
to PyPI and opens no release page. Run it by hand against any tag this clone has, with ``gh``
logged in:

    python scripts/check_release_tag.py v0.18.0

It makes two checks, and prints one message for each that fails (exit 1):

1. **The commit is on main**, as ``main`` is on the remote now.
2. **Real AWS passed on the commit**: it has an ``AWS E2E`` run that is completed, successful
   and ran the whole suite. A run started by a push or by a pull request's label takes no
   arguments, so it is always whole. A run started by hand can take ``pytest-args``, and
   GitHub's API does not return them, so the workflow puts them in the run's title. A run
   started by hand counts only when its title says it ran the whole suite.

What the script cannot find out refuses the tag too.

Known limits:

- GitHub runs the workflow file from the tagged commit. A tag on a commit older than this
  script, such as an old branch, starts the old ``Release`` workflow and skips both checks. A
  run started by hand on such a commit never counts, because its title says nothing. A commit
  off ``main`` that changes these checks runs its own version of them. ``/release`` tags a
  commit of ``main``, so it is not affected.
- A labelled pull request's run is listed under the pull request's head, but it tests that head
  merged into its base. The two hold the same files only when the head was up to date. A squash
  merge leaves the head out of ``main``, so the first check refuses a tag on it.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from typing import Any

RUNS = "repos/zeroae/zae-limiter/actions/workflows/aws-e2e.yml/runs"
MAIN_REFSPEC = "+refs/heads/main:refs/remotes/origin/main"

TAKE_NO_ARGUMENTS = {"push", "pull_request"}
"""The triggers of ``AWS E2E`` that always run the whole suite."""

WHOLE_SUITE = "AWS E2E (whole suite)"
PARTIAL = "AWS E2E (partial: "
"""Titles that ``run-name`` in ``.github/workflows/aws-e2e.yml`` gives a run started by hand."""


class RefusedError(Exception):
    """A check the tag does not pass. Its text is the message the release manager reads."""


class CommandError(Exception):
    """A command that gave no answer. Its text says why."""


def run(*command: str) -> str:
    try:
        done = subprocess.run(command, capture_output=True, text=True)
    except OSError as error:
        raise CommandError(str(error)) from error
    if done.returncode:
        raise CommandError(done.stderr.strip())
    return done.stdout


def on_main(tag: str, commit: str) -> str:
    """Pass a commit that ``main`` reaches. Any other is refused."""
    try:
        run("git", "fetch", "--quiet", "--no-tags", "origin", MAIN_REFSPEC)
    except CommandError as failed:
        raise RefusedError(
            f"GitHub cannot be asked for main, so it is not known whether {tag} (commit {commit}) "
            f"is on it. Check again once it answers. It said: {failed}"
        ) from failed
    if not run("git", "rev-list", "--max-count=1", commit, "^refs/remotes/origin/main"):
        return f"{tag} (commit {commit}) is on main."
    if run("git", "rev-parse", "--is-shallow-repository").strip() == "true":
        raise RefusedError(
            f"This clone holds only part of main's history, so it cannot tell whether {tag} is on "
            "main. Run `git fetch --unshallow`, then check again."
        )
    raise RefusedError(
        f"{tag} is commit {commit}, which is not on main. Delete the tag, on the remote too "
        f"(`git tag -d {tag} && git push origin :refs/tags/{tag}`), and tag a commit of main."
    )


def aws_passed(tag: str, commit: str) -> str:
    """Pass a commit that has an ``AWS E2E`` run that counts. Any other is refused."""
    going = False
    others = []
    for aws_run in aws_runs(tag, commit):
        reason = why_not_whole(aws_run)
        if reason is None and aws_run["status"] != "completed":
            going = True
            reason = f"still going ({aws_run['status']})"
        elif reason is None and aws_run["conclusion"] == "success":
            return f"AWS E2E passed on {tag} (commit {commit}): {aws_run['html_url']}"
        others.append(f"{aws_run['html_url']}: {reason or aws_run['conclusion']}")

    if going:
        advice = "One is still going. Wait for it instead of starting another."
    else:
        advice = f"Start one with `gh workflow run aws-e2e.yml --ref {tag}`."
    message = (
        f"No AWS E2E run counts for {tag} (commit {commit}). {advice} Once it is green, run the "
        f"refused Release run again: `gh run list --workflow release.yml --branch {tag}` shows its "
        "id, and `gh run rerun <id>` runs it. Pushing the tag again does nothing, because it is "
        "already on the remote."
    )
    raise RefusedError("\n  ".join([message, *(others or ["GitHub lists no run on this commit."])]))


def aws_runs(tag: str, commit: str) -> list[dict[str, Any]]:
    """Every ``AWS E2E`` run GitHub lists on ``commit``, whatever started it."""
    query = f"{RUNS}?head_sha={commit}&per_page=100"
    asked = f"GitHub cannot be asked whether AWS E2E passed on {tag} (commit {commit})."
    try:
        pages = json.loads(run("gh", "api", "--paginate", "--slurp", query))
        listed = [aws_run for page in pages for aws_run in page["workflow_runs"]]
        return [aws_run for aws_run in listed if aws_run["head_sha"] == commit]
    except CommandError as failed:
        raise RefusedError(f"{asked} Check again once it answers. It said: {failed}") from failed
    except (ValueError, KeyError, TypeError) as error:
        raise RefusedError(f"{asked} Its answer is not a list of runs: {error!r}") from error


def why_not_whole(aws_run: dict[str, Any]) -> str | None:
    """Why ``aws_run`` is not known to have run the whole suite, or None when it is."""
    title, event = aws_run["display_title"], aws_run["event"]
    if event in TAKE_NO_ARGUMENTS:
        return None
    by = event
    if event == "workflow_dispatch":
        if title == WHOLE_SUITE:
            return None
        if title.startswith(PARTIAL):
            return f"partial, its title is {title!r}"
        by = "hand"
    return f"started by {by}, and GitHub does not show whether it had pytest-args"


def report(refusal: str) -> None:
    """Print a refusal, in a workflow run as one annotation."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        refusal = "::error::" + refusal.replace("%", "%25").replace("\n", "%0A")
    print(refusal)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("tag", help="the tag to check, such as v1.2.3")
    tag = parser.parse_args(argv).tag
    try:
        commit = run("git", "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}").strip()
    except CommandError as failed:
        report(
            f"There is no tag {tag} in this clone ({failed}). Fetch it with "
            f"`git fetch origin refs/tags/{tag}:refs/tags/{tag}`."
        )
        return 1
    refused = False
    for check in (on_main, aws_passed):
        try:
            print(check(tag, commit))
        except RefusedError as refusal:
            report(str(refusal))
            refused = True
    return 1 if refused else 0


if __name__ == "__main__":
    sys.exit(main())
