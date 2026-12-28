# Releases: an annotated tag on `main`, published by the `Release` workflow

How zae-limiter releases, for the `release` skill. One release goes through one flow. A release run through the skill has no release branch and no release pull request. `CLAUDE.md` ("Releasing"), `.claude/rules/release-planning.md`, `/pr release` and `/release-prep` describe the older flow: where they say "release PR" or "release commit", read the release issue and the candidate.

## Conventions

- **Tags**: `git fetch origin --prune '+refs/tags/v*:refs/tags/v*'` makes the local `v*` tags the same as the remote's. Run it at the start of every run, and again right before you publish. A failed push leaves a tag that is only local and was never published; the version, the previous tag and the notes would all take it for a release. After the fetch, `git tag -l v<version>` prints the tag only when it is on the remote.
- **Version**: the tag is the version (`hatch-vcs`), so no file is edited. Tags are `v<major>.<minor>.<patch>`. `GITHUB_TOKEN=$(gh auth token) git-cliff --bumped-version` works out the next one from what merged since the last tag.
- **Previous tag**: `git describe --tags --abbrev=0 --match 'v*' <candidate>`.
- **Release notes**: `GITHUB_TOKEN=$(gh auth token) git-cliff <previous tag>..<candidate> --tag v<version> --strip header`. `cliff.toml` reads pull request data from GitHub, so `git-cliff` needs the token (without it: a 403), and the range ends in the full SHA (with `origin/main`: a 404). Use `uvx git-cliff` where `git-cliff` is not installed. The `Release` workflow builds the same notes from the tag, so they go in no file.
- **Publish**: run the fetch from **Tags**, then `git tag -a v<version> <candidate> -m "v<version>: <theme>"`, then `git push origin v<version>`. `<theme>` is the release issue's title after the version. The tag starts the `Release` workflow, which first refuses a tag that is not annotated, whose commit is not on `main`, or whose commit has no `AWS E2E` run that counts (**AWS E2E** under Gates), and says what to do about it. Then it builds the package, uploads it to PyPI and opens the GitHub release with the notes. The tag also starts the `Docs` workflow, which publishes the version's docs.
- **Watch**: `gh run list --branch v<version>` lists both workflows' runs.
- **Follow-ups**: a bot opens the version's pull request on `conda-forge/zae-limiter-feedstock`. One ticket follows it until it merges. It goes in no milestone, because this release's is about to close.

## Gates

The three every release has, as they read here:

- **Blockers**: the milestone is a version milestone. It also holds issues planned for the version that may not ship in it, so a long list is normal.
- **CI**: `codecov/project` is advisory. `.claude/rules/ci-signals.md` says how to read a red, cancelled or missing check.
- **Upgrade**: read the range for each of these, and write what a user must do:
  - `CURRENT_SCHEMA_VERSION` or a new `MIN_READER_VERSION_FOR_*` in `src/zae_limiter/version.py`. A gated write then refuses older clients.
  - IAM actions added in `src/zae_limiter/infra/cfn_template.yaml`. A custom role needs them, and `zae-limiter upgrade` applies the template.
  - Members or keywords added to `RepositoryProtocol`. A custom backend must accept them.
  - Names removed from `__all__` in `src/zae_limiter/__init__.py`, and CLI commands or flags removed.
  - A `!` or `BREAKING CHANGE:` in a commit.

This repo's own:

- **AWS E2E**: passes when the `AWS E2E` workflow has a successful run of the whole suite whose head SHA is the candidate. A run started by hand is the whole suite only when its title is `AWS E2E (whole suite)`: one started with `pytest-args` is titled `AWS E2E (partial: <arguments>)`. A candidate without one fails the gate, which is never "not run". Evidence: the run's link. A push to `main` starts a run, but a burst of merges tests only the newest commit. `gh workflow run aws-e2e.yml --ref main` starts one on `main`'s head: when that head is past the candidate, pin it as the candidate first.
- **conda-forge**: passes when `uv run python scripts/check_conda_forge.py` exits 0 in a checkout of the candidate. Evidence: the command and its exit code.
- **ADRs**: passes when no ADR that `rg -l '^\*\*Status:\*\* Proposed' docs/adr/` lists describes work in the range. Evidence: each one listed, with why it does not ship. One that ships fails the gate, and its ticket asks for `/adr accept <number>`. The rule is `.claude/rules/adr-rules.md` ("When to Accept"); the gate goes when that rule does.
- **Success criteria**: passes when every criterion the release issue listed before the skill added its headings is met, or it listed none. Evidence: one line per criterion.

## What a user gets

| What | Check |
|---|---|
| The package | `uvx --refresh --from "zae-limiter==<version>" zae-limiter --version` prints `zae-limiter, version <version>` |
| The release page | `gh release view v<version> --json name,body,assets` shows the notes, a wheel and an sdist |
| The docs | `https://zeroae.github.io/zae-limiter/versions.json` lists `<version>` with the alias `<major>.<minor>`. The alias `latest` is no check: the next push to `main` moves it to `dev` |

## Tracker operations

Used by `/release`. `R` is `repos/zeroae/zae-limiter`. Issues the skill opens follow [zae's conventions](https://github.com/zeroae/skills/blob/main/plugins/zae/references/conventions.md), whose "Issue types and milestones" says how to set the type.

- **Release milestone**: find it with `gh api $R/milestones --jq '.[] | select(.title=="v<version>") | "\(.number) \(.description)"'`. Open it with `gh api $R/milestones -f title="v<version>" -f description="<what the release is for>"`.
- **Release issue**: the milestone's open Epic, `gh api "$R/issues?milestone=<milestone number>&state=open&per_page=100" --jq '.[] | select(.type.name=="Epic") | "\(.number) \(.title)"'`. A new one is an Epic titled `v<version>: <theme>`.
- **First-parent commits of the range**: `git log --first-parent --format=%H <previous tag>..<candidate>`.
- **Pull request behind a commit**: `gh api $R/commits/<sha>/pulls --jq '.[] | "\(.number) \(.milestone.title // "none")"'`.
- **What a pull request closed**: `gh pr view <n> --json closingIssuesReferences --jq '.closingIssuesReferences[].number'`.
- **An issue's parent**: `gh api $R/issues/<n>/parent --jq '"\(.number) \(.milestone.title // "none")"'`. A 404 means it has none.
- **Place in the milestone**: `gh pr edit <n> --milestone "v<version>"`, or `gh issue edit <n> --milestone "v<version>"`.
- **Open blockers**: the milestone's open issues, `gh api --paginate "$R/issues?milestone=<milestone number>&state=open&per_page=100" --jq '.[] | select(.pull_request == null) | "\(.number) \(.title)"'`, and the open issues linked as blocking the release issue, `gh api $R/issues/<release issue>/dependencies/blocked_by --jq '.[] | select(.state=="open") | .number'`.
- **Blocker ticket**: `gh issue create --parent <release issue> --milestone "v<version>" --title "<title>" --body-file <file>`. It takes the type and title of the work it asks for.
