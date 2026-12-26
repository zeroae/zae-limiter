# Release PR Mode

Create release preparation PRs for version milestones.

## Triggers

- `/pr release <version>` - Create release PR for specified version
- `/pr release` on a branch named `release/X.X.X` or `release/vX.X.X` - Take the version from the branch
- "release prep", "prepare release"

## Branch Detection

Without a version, take it from the current branch. On any other branch, ask for the version:

```bash
branch=$(git rev-parse --abbrev-ref HEAD)
if [[ "$branch" =~ ^release/v?([0-9]+\.[0-9]+\.[0-9]+)$ ]]; then
    version="${BASH_REMATCH[1]}"
    # Proceed with release mode using extracted version
fi
```

## Process

### 1. Extract Version

From branch name or argument:
- `release/0.5.0` → version `0.5.0`
- `release/v1.2.3` → version `1.2.3`
- `/pr release 0.5.0` → version `0.5.0`

### 2. Get Milestone Info

```bash
gh api repos/:owner/:repo/milestones --jq '.[] | select(.title == "v<version>" or .title == "<version>")'
```

Extract:
- Description (theme)
- Open/closed issue counts
- URL

### 3. Analyze Release Changes

Use an Explore agent to analyze commits since the last release:

```
Task(Explore): Analyze commits since the last release tag and:
- Categorize by type (features, fixes, docs, chores)
- Identify breaking changes (BREAKING CHANGE:, !, 💥)
- Summarize what each change does for the changelog
```

### 4. Check for Open Issues

```bash
gh issue list --milestone "v<version>" --state open --json number,title
```

### 5. Accept ADRs Shipping in This Release

ADRs are accepted at release time (`.claude/rules/adr-rules.md`). Find the Proposed ones:

```bash
rg -l '^\*\*Status:\*\* Proposed' docs/adr/
```

For each whose work ships in this release, run `/adr accept <number>` and include the status
transitions in the release PR. A release PR that leaves a Proposed ADR describing shipped code
is not ready — report it as a blocking open item.

### 5b. Run the AWS E2E Suite

A release is not ready until the AWS e2e suite passes on the commit being tagged
(`.claude/rules/release-planning.md`, "AWS End-to-End Run"):

```bash
AWS_PROFILE=zeroae-code/AWSPowerUserAccess uv run pytest -m aws --run-aws -v
```

Record the commit SHA, date and pass/fail counts in the release PR body. A failure is a
blocking open item.

### 6. Generate PR

Use template from [release-template.md](release-template.md).

**Release PRs must be created in draft mode** to allow for verification before merging.

```bash
gh pr create \
  --draft \
  --assignee @me \
  --title "chore(adr): Release prep v<version>" \
  --body "<generated-body>" \
  --milestone "v<version>"
```

### 7. Invoke Release-Prep Skill

After creating the PR, suggest running the `release-prep` skill for full verification:

```
Run `/release-prep <version>` for complete milestone verification.
```

### 8. Merge It with a Merge Commit

Once `/release-prep` reports it ready and the owner says to merge, mark it ready:

```bash
gh pr ready <number>
```

That starts a new round of checks. Wait for it to pass (`.claude/rules/ci-signals.md` says how to
read it), then merge. Other pull requests are squash-merged. This one is not:

```bash
gh pr merge <number> --merge
```

The release tag goes on this PR's head, the commit the AWS e2e run covered. A squash puts a new
commit on `main` and leaves the head outside `main`'s history. Builds of `main` would then be
numbered below the release, and the next release's notes would repeat this PR.

## Output

```
Release PR created: <url>

Version: v<version>
Theme: <milestone description>
Commits: <N> since <previous-tag>
Open issues: <N>
Breaking changes: <yes/no>
```
