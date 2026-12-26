# Local skills vs the `zae` plugin: inventory and sunset plan

Date: 2026-12-21. A research note: nothing on GitHub was changed to write it. Three repo
changes were made beside it, on the same branch: the `cliff.toml` rule, the deletion of the dead
components, and a local `release` skill with its repo doc (`docs/agents/release.md`, and one
line in `mkdocs.yml` that keeps it off the public site), each described under
[Decisions](#decisions-after-the-first-read).

**Question.** Which of zae-limiter's own `.claude/` skills can be retired in favour of the
`zae` plugin ([`zeroae/skills`](https://github.com/zeroae/skills/tree/main/plugins/zae), v0.39.0),
what does zae lack, and what does the move cost?

**Short answer.**

- Of the 13 local components (7 skills, 1 command, 5 agents), **3 were dead and are now deleted**, with
  nothing to replace them, and zae already covers the daily work of **4 skills** (`issue`, most
  of `pr`, `adr create`, `worktree`).
- **One capability has no zae counterpart: the release flow** (`release-prep` and `/pr release`).
  ADR audit and the milestone report are smaller gaps.
- The skills are the easy part. zae carries **conventions that contradict this repo's**: squash
  merges, titles without emoji, milestones that name an effort rather than a version, and ADRs
  that are accepted when built and deleted when superseded. zae defers to a repo's `CLAUDE.md`
  on all of them, so each is a decision rather than a blocker. Two of them break something
  concrete here if adopted unchanged (sections 4.1 and 4.3).
- No zeroae repo has yet moved from local `.claude/skills` to zae. zae-tunnel moved from the
  `foresight` plugin; zae-limiter would be the first of this kind.

Contents: [1 Verdicts](#1-verdicts) · [2 The two sets](#2-the-two-sets-at-a-glance) ·
[3 What gets replaced, side by side](#3-what-gets-replaced-side-by-side) ·
[4 Conventions to decide](#4-conventions-to-decide) · [5 Skill by skill](#5-skill-by-skill) ·
[6 Gaps worth filling in zae](#6-gaps-worth-filling-in-zae) · [7 Suggested order](#7-suggested-order) ·
[8 How a zae-only repo is set up](#8-how-a-zae-only-repo-is-set-up) · [9 Sources and limits](#9-sources-and-limits)

## Decisions on 2026-12-22

The owner ran `/zae:to-spec` on this note. These decisions replace the ones under
[Decisions after the first read](#decisions-after-the-first-read), and sections 1, 4.3 and 7,
wherever they differ. The work is four specs in the milestone
["Skills move to zae"](https://github.com/zeroae/zae-limiter/milestone/33), built in this order:

| Spec | Delivers | Builds on |
|---|---|---|
| [#901](https://github.com/zeroae/zae-limiter/issues/901) | zae is on from the repo's own settings. Issues, labels, titles and pull requests follow its conventions. The `issue` and `worktree` skills, the `pr` skill's view, create, edit and merge modes, and the `issue-skill` rule are deleted | Nothing. Built on this note's branch |
| [#902](https://github.com/zeroae/zae-limiter/issues/902) | `/release` is the only release flow. The `Release` workflow refuses a tag that is not on `main` or has no green AWS E2E run. Pull requests are squash-merged | #901 |
| [#903](https://github.com/zeroae/zae-limiter/issues/903) | zae's ADR rules. The `adr` skill, its agent and its disabled workflow are deleted, and so are ADRs 000, 012, 102, 103 and 119. The seven ADRs that named them are rewritten | #901 |
| [#904](https://github.com/zeroae/zae-limiter/issues/904) | The other 51 ADRs are rewritten into zae's format | #903 |

What changed from the text below:

- **The local skills do not "stay for now".** Each is deleted by the spec that replaces it.
  Only `release` stays local, until one release has gone through it.
- **The older release flow is deleted together with the move to squash**, with no wait for a
  first release through `/release`. Under squash its tag would sit on a commit outside `main`.
  Proof by one release gates only the move of the skill into zae. Section 7 had the older flow
  stay until proven.
- **`milestone` retires with the older release flow** (#902), since `release-prep` calls it.
  Section 7 listed it under two steps.
- **The `adr` skill is deleted whole.** Section 1 said "Keep a slim version".
- **All five retired ADRs are deleted** (000 and the four superseded ones), and **all 58 that
  remain are rewritten into zae's format**: seven in #903, 51 in #904. File names and numbers
  stay, and every label cited from code, tests or `CLAUDE.md` stays findable.
- **No `CODING_STANDARDS.md`.** One line in `CLAUDE.md` tells `zae:review` where the coding
  rules are.
- **Only `foresight@foresight-vendored` is turned off** in project settings. It is the one
  enabled plugin whose skills duplicate zae's.

A necessity review (one fresh agent, given only the problem and the list of behaviours) cut two
things: removing the `release/*` triggers from the workflows, which never fire once no release
branch is pushed, and deleting the four superseded ADRs. The owner kept the second.

Done on GitHub on 2026-12-22, by zae's labels script and `to-spec`: the `triage:`, `wayfinder:`
and `origin:` labels were made, `wontfix` was renamed `triage:wontfix`, the milestone was
opened, and the four specs were filed. The `area/` labels and the merge settings are unchanged
until #901 and #902 are built.

Left out of the four specs: moving `release` into zae; zae's own gaps (section 6); moving
existing issues out of version milestones; renaming ADR files; and a replacement for
`issue scan` and `issue verify --all`.

## Decisions after the first read

The owner answered section 4 on 2026-12-21. These replace the recommendations in 4.1, 4.2 and
4.3 and the order in section 7.

| Topic | Decision | What it needs |
|---|---|---|
| 4.1 Merging | **Squash**, as zae does | `cliff.toml` (done, below), the repo's merge settings, the release tag on `main`, one rule in `commits.md` |
| 4.2 Milestones | **A release has its own milestone. Every merged pull request is placed in it, and so is a merged ticket that has no milestone. Work that has a milestone is not moved** | A release skill, kept in this repo until it is proven, then moved to zae. Designed under [Releases](#releases) |
| 4.3 ADRs | **zae's rules** | No rename (below) |
| 4.4, 4.5 Titles and labels | **zae's** | No emoji in titles; `area/x` becomes `area:x` |
| The local skills | **They stay for now** | 35 files encode the old conventions and change with them |

### Squash

- **`cliff.toml`, changed.** The rule that skipped every subject ending in
  `(#N)` is now `{ field = "merge_commit", pattern = "true", skip = true }`: a merge commit is
  skipped for being one. Tested with git-cliff 2.14.2, the version `release.yml`'s action
  pins. v0.18.0, v0.18.1 and the unreleased range render byte for byte as before. In a
  simulated history holding one old-style merge and three squash merges, the old rule listed
  none of the squash commits and the new rule lists all three. Over the whole history the new
  rule lists 209 more entries, mostly v0.1.0 to v0.10.0, which were squash-merged, plus
  commits whose body held a line ending in `(#N)`. No changelog file is committed, so nothing
  published changes.
- **Repo settings.** Squash on, with the title from the pull request and the body from its
  description (today `COMMIT_OR_PR_TITLE` and `COMMIT_MESSAGES`); merge commits off.
- **The tag moves to `main`.** Tags sit on the release pull request's head today, which a
  merge commit keeps reachable from `main`. A squash does not. Tested: with the tag left on
  the head, `git describe` on `main` still answers the previous release, so hatch-vcs would
  number builds of `main` below the release just shipped, and the next release's notes repeat
  the release-prep entry.
- **The changelog gets coarser.** One line per pull request. v0.18.0 has 105 entries from 18
  pull requests, 28 of them under Bug Fixes; squashed, it has at most 18, with 8 under Bug Fixes.
  `.claude/rules/commits.md` says a fix to old behaviour gets its own commit; it becomes its
  own pull request.
- **Stacks.** A stack like the one that ended at #837 has to be rebased after each squash. zae's
  `implement-spec` avoids it by putting a spec's tickets in one pull request.

### Releases

**The reading this section is built on.** A release has a milestone of its own, titled by its
version. Work that already has a milestone is never moved into it. Merged work that has none
is placed in it when the release is prepared: the owner's later addition, worked out under
[Unplaced work](#unplaced-work). An earlier draft read the owner's first sentence the other
way round (a release lists the effort milestones it shipped). The owner said that was not what
was meant, and asked how zae would turn preparing and publishing a release into a skill.

The repo is already close. Its ten open milestones are titled by version and described by
theme, `v1.0.0` has an overview issue ([#49](https://github.com/zeroae/zae-limiter/issues/49)),
and `/release-prep` updates and closes that issue. What changes is what sits in the milestone
and where the checklist is kept.

| | Today | With the `release` skill |
|---|---|---|
| The release's home | Milestone `vX.Y.Z` | The same milestone |
| Its record | The milestone's Epic, plus the release pull request's checklist | One **release issue**: the milestone's overview issue, with the gates as a table |
| In the milestone | Every issue meant to ship, plus merged work filed into it during release prep | The release issue, its **blockers** (work that exists because of the release), and the **unplaced** work that merged: pull requests and tickets that had no milestone. Nothing that has a milestone is moved in |
| What ships | The issues in the milestone | Everything merged between the last tag and the candidate; `scripts/changelog` prints it |
| What it waits for | Open issues in the milestone | Blocked-by links from the release issue to specs that stay in their own milestones |
| Fixes found during prep | Commits on `release/X.Y.Z` | Blocker tickets, built with `/zae:implement` and merged like any other |
| Tag | On the release pull request's head | On a commit of `main`: the **candidate** |
| AWS e2e | On the release branch's push | A gate: a green `AWS E2E` run on the candidate's SHA. A push to `main` gives one. A burst of merges tests only the newest commit, so the workflow is dispatched when the candidate has none |
| ADRs | Accepted in the release pull request | Accepted when built (4.3); nothing to do at release |
| After the tag | Nothing written down | Evidence of what a user gets, then the issue and the milestone are closed |

A milestone that already holds open issues (`v1.0.0` holds 26) needs no migration. An open
issue in a release's milestone blocks that release, so the owner has it built or moves it out.
The skill works the same whether features later move to effort milestones or stay where they
are, so it does not wait on that decision.

#### Where it sits in zae's flow

A seventh step after Sharpen, Answer, Plan, Build, Ship and Close: **Release**. It is
user-only, like every skill that ends in a decision of the owner's. How much planning a
release needs follows the same ladder as any other work:

| The release | Start with |
|---|---|
| Nothing left to decide: a patch, a routine minor | `/release 0.18.2` (`/zae:release` once it moves) |
| One thing to settle first, such as the upgrade path of a breaking change | `/zae:grill-with-docs`, then a ticket under the release issue |
| An effort of its own: `v1.0.0` (API freeze, documentation, positioning) | `/zae:wayfinder`, with the release's milestone as the effort's milestone, then `to-spec` and `to-tickets`. `/release` once its specs are closed |

#### What one run does

The release issue holds the whole state, so a second run resumes where the first stopped.

1. **Find or open the release.** The milestone, then the release issue in it. With no version
   given, it proposes one from what merged and the owner confirms.
2. **Pin the candidate**: the commit that will get the tag, the head of `main`.
3. **List what ships, and place the unplaced.** The notes from `scripts/changelog`, as they
   are, and the specs named in the commits' Tracking lines. Then every merged pull request in
   the range that has no milestone, and every ticket one of them closed that belongs to none,
   goes into the release's milestone.
4. **Run every gate on the candidate.** Each gets one of three results, as `close-spec` gives
   a story: passes, fails, or not run. Evidence must name the candidate's SHA; a run on an
   older commit does not count.
5. **A gate that fails becomes a blocker ticket** under the release issue. The run stops and
   reports "not ready". When a blocker merges, the candidate moves and every gate runs again.
6. **Ask the owner to sign off, and wait.** One question: version, candidate, the gate table,
   the notes, and that a published version is never replaced.
7. **Publish, once**, by the repo's own publish step, and watch the release workflow to its end.
8. **Check what a user gets**: the version installed from the registry and run, the release
   page, the docs. Written on the release issue.
9. **Close** the release issue, then the milestone.

#### Unplaced work

The owner's addition: a ticket or pull request that merged with no milestone goes into the
release's milestone. It does not break "nothing is moved". An item has one milestone at most,
so placing one that has none takes it from nowhere.

- **It fills a gap zae leaves on purpose.** `triage` gives an issue that no spec's story needs
  "no milestone and no parent". Under zae that is every stray bug fix and chore. Without this
  rule they merge and stay nowhere.
- **Today it is a judgment call, and it gets skipped.** `/release-prep` step 5 says "Assign to
  milestone if appropriate". Of the 26 pull requests in the last three release ranges, 23 had
  a version milestone and 3 had none: two dependabot bumps
  ([#796](https://github.com/zeroae/zae-limiter/pull/796),
  [#847](https://github.com/zeroae/zae-limiter/pull/847)) and one chore
  ([#855](https://github.com/zeroae/zae-limiter/pull/855)). #796 shipped in `v0.18.0` and
  still has none. Every issue those 26 closed already had a milestone.
- **For a ticket, "has no milestone" must look past its own field.** zae means a milestone to
  hold an effort's "map and tickets, then its specs" (issue-tracker reference), and `triage`
  and `wayfinder` put the tickets they make in it. `to-tickets` does not: it makes each ticket
  a sub-issue of its spec and sets no milestone. A test on the field alone would place those
  tickets in the release and split them from their spec. So a ticket is unplaced only when its
  milestone is empty all the way up its parents.
- **For a pull request the field is enough, and under zae it is always empty.** zae's `pr`
  writes the effort as a `Milestone:` line in the body and sets no milestone on the pull
  request. So under zae this rule places every merged pull request in its release: issues
  carry the effort, pull requests carry the release. **Decided by the owner: place every
  merged pull request.** In this repo today, where `/pr` copies the linked issue's milestone,
  that is the three above. The narrower choice (only a pull request whose `Milestone:` line
  says `none` or is missing) was set aside: it needs every body read, and it leaves an
  effort's pull requests with no milestone at all.

What keeps it safe:

- The source is the commits between the last tag and the candidate, never a date.
- Only merged pull requests and the issues they closed are placed. An issue closed as not
  planned shipped nothing.
- A placed item is already closed, so it never counts against the Blockers gate. Blockers stay
  apart as the release issue's sub-issues.
- An item that names another release's milestone is reported, not moved.
- It runs on every pass of step 3, so a candidate that moves places what came with it.

#### What the repo supplies

The skill holds the process and the repo holds the facts. The facts are in
[`docs/agents/release.md`](../agents/release.md), the folder where zae looks for a repo's own
agent docs, the same way a repo can replace zae's issue-tracker doc today. The file is already
where zae will read it, so it does not move when the skill does. It can be one line pointing at
the contributor docs when they already say it, as zae-tunnel's
[`docs/develop.md`](https://github.com/zeroae/zae-tunnel/blob/main/docs/develop.md#L119-L162) does.

| What the doc names | For zae-limiter |
|---|---|
| Version | From the tag, by hatch-vcs. No file to change. In a repo that declares its version in a file (zae-tunnel's `Cargo.toml`), the change is the release's first blocker ticket |
| Gates | CI on the candidate. `AWS E2E` green on the candidate's SHA. `scripts/check_conda_forge.py`. No Proposed ADR describes shipped work, for as long as the repo's rule accepts ADRs at release time. The success criteria an older overview issue lists. The upgrade read: schema version, `client_min_version` ratchets, IAM actions, `RepositoryProtocol` |
| Publish | `git tag -a v<version> <candidate> -m "v<version>: <theme>"`, then `git push origin v<version>`. `release.yml` refuses a lightweight tag |
| Watch | `release.yml` (the build, PyPI by OIDC, the GitHub release) and `docs.yml` (the versioned site) |
| What a user gets | `uvx --refresh --from "zae-limiter==<version>" zae-limiter --version` prints the version (checked against 0.18.1). The GitHub release shows the notes and both built files. The docs site's `versions.json` lists the version |
| Follow-ups | The conda-forge feedstock's pull request, which is not waited for |

The gates that must never be skipped also belong in `release.yml`, which is how zae-tunnel
does it: its release workflow runs every pull request check on the tag and publishes nothing
after a failure. Here that is two jobs ahead of `build`: the tagged commit is on `main`, and
`AWS E2E` has a successful run on that SHA. The annotated-tag check is already there. The
skill then records what the workflow enforces.

#### What changes in zae, once the skill is proven

- `skills/release/SKILL.md`, moved from this repo with the edits listed under
  [The skill, kept locally](#the-skill-kept-locally), and its `agents/openai.yaml`.
- `README.md`: a row in the skills table, which the skills repo's own rules ask for.
- `references/release.md`: the default for a repo with no doc of its own. Version from the
  tag, notes from `scripts/changelog`, an annotated tag on the default branch, CI as the only
  gate beyond the three the skill always runs.
- `hooks/session_start.py`: a "Releases" section that a repo's `docs/agents/release.md`
  replaces, and `release` in the "Review and ship" list.
- `skills/what-now/SKILL.md`: a row in the table and a seventh step in the main flow, with
  the skill marked (u). `tests/test_what_now.py` fails until the map names it.
- `references/conventions.md`: two sentences. A milestone's title carries no number today; a
  release's milestone is titled by its version. And a pull request's milestone is the release
  it shipped in, set when the release is prepared, while the `Milestone:` line in its body
  keeps naming its effort.
- `references/issue-tracker.md`: two operations it lacks. Find a commit's pull request
  (`gh api repos/<owner>/<repo>/commits/<sha>/pulls`), and put a pull request in a milestone
  (`gh pr edit <n> --milestone "<title>"`).
- `skills/to-tickets/SKILL.md`, optional: put each ticket in its spec's milestone, as `triage`
  and `wayfinder` already do. The release skill walks a ticket's parents either way.

[skills#11](https://github.com/zeroae/skills/issues/11) plans the workflow side (reusable
release workflows). This skill is the tracker and owner side, and the two meet at the tag.

#### The skill, kept locally

Decided by the owner: the skill stays in this repo until it has proved itself, and only then
moves to `zeroae/skills`. It is written as two files:

- [`.claude/skills/release/SKILL.md`](../../.claude/skills/release/SKILL.md): the nine steps.
  It names nothing about zae-limiter, so it moves as it is.
- [`docs/agents/release.md`](../agents/release.md): this repo's version, notes command, gates,
  publish step, checks of what a user gets, follow-ups and tracker operations. `mkdocs.yml`
  leaves `docs/agents/` out of the public site, as it does `docs/plans/`.

It is user-only: `/release <version>`. Saying "prepare release" in chat still loads the older
`/release-prep`, which stays, with `/pr release` and `/milestone`, until this one is proven.
One release goes through one flow.

**It is written in the shape of zae's own skills.** The first version was not: it followed the
`writing-for-agents` reference but was not modelled on a real zae skill. It was rewritten with
[`close-spec`](https://github.com/zeroae/skills/blob/main/plugins/zae/skills/close-spec/SKILL.md)
as the model, since that is the other skill that gets evidence and waits for the owner:

| | zae's user-only skills | First version | Now |
|---|---|---|---|
| Frontmatter | `name`, one quoted line of `description`, `disable-model-invocation` | Also `argument-hint`, which only `handoff` has | The three keys |
| Opening | "You have been given ...", then what the skill gets and when it ends | The same | The same, in `close-spec`'s order: what merged work does not show, then what the skill does |
| Repo facts | One line pointing at a doc in `docs/agents/`. No skill folder holds a repo's facts | A file beside the skill, `this-repo.md`, cited as "(Gates)", "(Tracker)" | One line pointing at `docs/agents/release.md`, called "the release doc" the way zae says "the tracker doc" |
| Body | `## Steps`, each a bold sentence then prose | A reference section ahead of the steps, then the steps | `## Steps` only |
| Templates | Inside the step that writes them | In the reference section | Inside step 1 |
| How a step ends | In the prose. "Done when" is used by 3 of zae's 27 skills, once or twice each | "Done when ..." on all nine steps | In the prose |
| Resuming | Written into the step that may find earlier work (`implement-spec` step 3) | A rule above the steps | Written into step 1 |
| Results | Three, in bold: works, fails, not shown | passes, fails, not run | The same three, with `close-spec`'s rule for what counts as evidence |
| A failure | "A row that fails becomes a ticket ... Do not fix it here" | "A failing gate stops the run" | "A gate that fails becomes a ticket ... Do not fix it here" |
| Sign-off | "ask whoever started the session ... mark the question for the owner, and never sign off yourself" | A shorter wording of its own | `close-spec`'s wording. Its one difference is the owner's: no sign-off in advance |
| The repo doc | A title that sums it up, then named operations: "**Close**: `gh issue close ...`" | Sections of commands in code blocks | "Releases: an annotated tag on `main` ...", then named operations |
| Length | `close-spec` 43 lines, `implement-spec` 76 | 73 lines | 61 lines |

Seven words carry the process: candidate, range, gate, blocker, unplaced, evidence, sign-off.

What was checked:

- zae's own linter (`scripts/lint-skills.py`), run on a copy of the plugin with this skill
  added: 0 errors.
- The docs build: `docs/agents/` is not in the built site. The doc tests find no code example
  in it.
- Every read-only command in the release doc was run against the repo, and the install check
  against the published 0.18.1. Running them changed two things: `git-cliff` needs a GitHub
  token and a full SHA here, because `cliff.toml` reads pull request data, and the CI gate has
  to accept a skipped check.
- No release has been run through it. The commands that write (opening the milestone and
  issues, placing, tagging) were not run.

What the move to zae still needs, beside the list above:

| Local | In zae |
|---|---|
| Points at `docs/agents/release.md` only | Points at "the SessionStart context zae's hook adds, or `docs/agents/release.md`", and at the tracker doc the same way |
| No `agents/openai.yaml`: nothing here reads it | Five lines naming it `zae:release` for Codex, with `allow_implicit_invocation: false`. `tests/test_codex.py` checks that a user-only skill stays out of Codex's prompt |
| The repo's doc gives the notes command, `git-cliff` with a GitHub token | zae's default doc uses `scripts/changelog`, which passes no token today and so fails on this repo's `cliff.toml` once the unauthenticated rate limit is spent |
| The repo's doc holds every tracker operation a release needs | zae's issue-tracker reference takes the general ones (a commit's pull request, an issue's parent, a pull request's milestone), and the repo's doc keeps its own |

What the design settled, beyond the steps:

- A failing Blockers gate opens no new ticket: the open issues are the blockers, so the skill
  lists them and the owner says which the release waits for. That matters here, where
  `v0.19.0` holds 35 open issues.
- The release issue has a fourth heading, Upgrade, so the Upgrade gate has something to check.
- A pinned candidate stays, and moves only when work the release waits for merged after it, a
  gate needs the head, or the owner asks.
- The owner's yes is written on the release issue before anything is published.
- The notes are produced for the sign-off question, and stored nowhere.

Not done, and not needed to try it: the two hard gates in `release.yml`, and any change to
`CLAUDE.md` or the rules that describe the older flow. The release doc says how to read them
for a release run through this skill.

#### Decided

- **The milestone's title is the version** (`v0.19.0`). This repo's ten milestones stay as
  they are. zae's conventions need the one-sentence exception when the skill moves.
- **No sign-off in advance.** The owner is asked for each release, after its gates ran. An
  earlier go-ahead does not count.
- **Every merged pull request is placed** in its release's milestone, under
  [Unplaced work](#unplaced-work).
- **Local first**, above.

### ADRs

zae does not ask for a rename: "ADRs already in a repo under other names (`0001-slug.md`) keep
them. Link ADRs by their full file name, so both kinds sit side by side"
([`ADR-FORMAT.md`](https://github.com/zeroae/skills/blob/main/plugins/zae/skills/domain-modeling/ADR-FORMAT.md)).
A new ADR is named `<milestone>-<nnn>-<slug>.md`; ADR-145 stays ADR-145.

What does change:

- **Lifecycle.** Accepted when built, in the pull request that builds it, not at release.
- **Superseded ADRs are deleted.** Four today: 012, 102, 103, 119. Git keeps them.
- **The code is the source of truth and the ADR adds why.** This is the reverse of
  `.claude/rules/adr-rules.md` ("If there's a conflict between an ADR and the code, the code is
  wrong") and of what `/adr audit` enforces.
- **A plain `Status:` line** on new ADRs; the 63 here use `**Status:**`.

A rename, if wanted anyway: 63 files, about 340 links by file name (179 between ADRs, 52 in
`mkdocs.yml`, 8 in `CLAUDE.md`) and about 3,770 mentions by number (1,481 in `src`, 870 in
`tests`). zae-tunnel renamed 15 records and touched 108 files. `0000-NNN-slug.md` would keep
each number. The docs site is versioned with mike, so released versions keep their pages and
only `latest` and `dev` move.

### `issue scan`

It reads the open issues' `## Acceptance Criteria` checkboxes and flags vague wording against
eight patterns ("where beneficial", "as needed", "improved" with no number, "well-tested",
"reasonable", "properly"). It reports each with a suggested rewrite and lists the issues that
have no criteria. With `--fix` it asks about each and edits the issue body. Its patterns run
over today's 77 open issues flag 2 of 397 criteria (#178, #337); 21 issues have no such
section. zae asks for testable criteria when a ticket is written (`triage/AGENT-BRIEF.md`) and
has no sweep.

### The dead components

Deleted on 2026-12-21: eight files and the four lines of `issue/SKILL.md` that
named the ralph-loop mode. Nothing called them, and their job was finished or what they
depended on was gone.

- **`changelog` skill.** Its one command, `/changelog init`, sets up git-cliff in a repo that
  lacks it. Its bundled config is an older copy of `cliff.toml`.
- **`/agent` command**, with `Dockerfile.claude-agent` and `docker-compose.claude-agent.yml`
  at the repo root. It writes a one-off agent file for an issue and runs it in Docker.
  Unchanged since 2026-01-19; only the command refers to the two Docker files.
- **`refactor-150` agent.** Written for issue #150, closed 2026-01-25. It calls
  `/adr enforce`, a mode the `adr` skill does not have.
- **`issue ralph-loop` mode.** It wraps the `ralph-loop` plugin's command, and that plugin is
  enabled neither for the owner nor for the project.

## 1. Verdicts

| Local component | Size, last change | zae counterpart | Verdict |
|---|---|---|---|
| [`changelog`](https://github.com/zeroae/zae-limiter/tree/main/.claude/skills/changelog) | 139 lines, 2026-01-18 | `scripts/changelog` | **Deleted.** A one-time git-cliff setup that was done long ago |
| [`commands/agent.md`](https://github.com/zeroae/zae-limiter/blob/main/.claude/commands/agent.md) | 2026-01-19 | `implement`, `implement-spec` | **Deleted**, with its two Docker files. Calls `/adr enforce`, which does not exist |
| [`agents/refactor-150.md`](https://github.com/zeroae/zae-limiter/blob/main/.claude/agents/refactor-150.md) | 2026-01-19 | none needed | **Deleted.** Written for issue #150, closed 2026-01-25 |
| [`issue`](https://github.com/zeroae/zae-limiter/tree/main/.claude/skills/issue) | 1,178 lines, 2026-09-15 | `to-spec`, `to-tickets`, `triage`, `review`, `leaving-pr-comments`, the tracker reference | **Replace with zae.** Loses `verify` and `scan` as commands |
| [`pr`](https://github.com/zeroae/zae-limiter/tree/main/.claude/skills/pr): view, create, edit, merge | 751 lines, 2026-10-09 | `pr`, `implement`, `babysit-pr`, `receiving-code-review` | **Replace with zae.** The one merge check zae lacks is already in `.claude/rules/` |
| `pr release` and [`release-prep`](https://github.com/zeroae/zae-limiter/tree/main/.claude/skills/release-prep) | 175 lines + 2 files, 2026-10-09 | none | **Add to zae first.** Until then, one release doc |
| [`milestone`](https://github.com/zeroae/zae-limiter/tree/main/.claude/skills/milestone) | 136 lines, 2026-02-01 | `scripts/frontier`, GitHub's milestone page | **Retire** once milestones stop being versions (4.2) |
| [`adr`](https://github.com/zeroae/zae-limiter/tree/main/.claude/skills/adr): create | 328 lines, 2026-01-24 | `domain-modeling`, `grill-with-docs` | **Replace with zae**, keeping this repo's ADR lifecycle (4.3) |
| `adr`: audit, consistency, accept, supersede; `agents/adr-consistency.md` | same | partly `review` | **Keep a slim version** until zae has it |
| [`worktree`](https://github.com/zeroae/zae-limiter/tree/main/.claude/skills/worktree) | 331 lines, 2026-09-10 | `implement`; the harness's own worktree tools | **Retire.** Keep `scripts/new-worktree.sh` |
| `agents/api-cli-parity`, `design-validator`, `docs-updater` | January 2026 | none, by design | **Keep.** They check this codebase, not GitHub workflow |
| `.claude/rules/` (19 files) | 1,262 lines | zae defers to them | **Keep.** Delete `issue-skill.md`; edit two others |

After the move, `.claude/skills/` holds at most a slim `adr`.

## 2. The two sets at a glance

| | Local skills | `zae` plugin |
|---|---|---|
| What it is | 7 skills, 3,038 lines, written for this repo | 27 skills, 4 references, 4 scripts, shared by every zeroae repo |
| Shape | Commands with modes: `/issue create`, `/pr merge`, `/adr accept` | A flow: sharpen, spec, tickets, implement, review, close |
| Who starts a skill | Claude or the user. A rule requires Claude to use `/issue` and `/pr` | 10 of 27 are user-only: `to-spec`, `to-tickets`, `implement`, `implement-spec`, `triage`, `close-spec`, `wayfinder`, `grill-with-docs`, `handoff`, `wait-what` |
| Unit of work | A flat issue in a version milestone, with a "🎯" Epic per release | A spec (Feature) in an effort's milestone, split into Task sub-issues with native blocking links |
| Upkeep | Only here. `adr` has not changed since January, while 38 ADRs were added | One place for all repos, released often (0.39.0) |

**Pros of the local set**

- It holds lessons this repo paid for: `comment` mode exists because the old fallthrough would
  have overwritten an issue body; `merge` checks for closing keywords in commit messages;
  the release flow insists on an annotated tag and an AWS e2e run on the exact commit.
- It matches the tracker as it stands: version milestones, Epics, `area/` labels, gitmoji.
- One entry point per noun. `/issue create` handles any type and refuses to skip type or milestone.

**Cons of the local set**

- It has drifted. `issue ralph-loop` wraps a plugin that is not enabled. `commands/agent.md`
  and `agents/refactor-150.md` call a mode that does not exist. `changelog` is finished work.
  `worktree` retired four of its own six modes.
- It fights the plugin in every session today. `zae` is on at user level, its session hook says
  "check zae skills first", and `.claude/rules/issue-skill.md` says "always invoke `/issue` and
  `/pr`". Three skills answer "create a PR": local `pr`, `zae:pr` and `foresight:pr`.
- It stops at filing and merging. It has no review loop, no test-first build, no split of a
  feature into tickets, and no check that a finished feature works.
- It hardcodes `zeroae/zae-limiter`, so none of it helps another repo.

**Pros of zae**

- The whole path is covered, and each step hands the next one its input.
- Sub-issues and blocked-by links are native, so "what can I start?" is a query
  (`scripts/frontier`) rather than a table kept by hand in an Epic.
- A pull request must show evidence: tests seen failing first, counts, and what did not run.
- `review` fixes what it finds, up to five rounds, before a pull request opens.
- It yields to the repo: "A repo's own `CLAUDE.md` wins where it says otherwise"
  ([conventions](https://github.com/zeroae/skills/blob/main/plugins/zae/references/conventions.md)).

**Cons of zae**

- No release flow, no ADR audit, no milestone report.
- Its defaults contradict this repo's on merging, titles, milestones and ADRs (section 4).
- More of the flow waits for the user to type a command. Claude cannot start `implement` or
  `to-spec` by itself; it names the command and stops.
- `zae:pr` is a body template. There is no view, edit or merge command; those live inside
  `implement`, `implement-spec` and `babysit-pr`.
- There is no migration guide, and no repo has done this particular move before.

## 3. What gets replaced, side by side

Excerpts are quoted text, not images; each link opens the real page. Sizes were measured today.
The examples differ in how much work they describe, so read the shapes, not only the word counts.

### A feature request

| | Local `/issue create` | zae `to-spec`, then `to-tickets` |
|---|---|---|
| Example | [zae-limiter#853](https://github.com/zeroae/zae-limiter/issues/853) | Spec [ci-runner#64](https://github.com/zeroae/ci-runner/issues/64); ticket [ci-runner#66](https://github.com/zeroae/ci-runner/issues/66) |
| Title | `✨ Report which config level supplied check_availability's limits` | `Spec: A job saves and fetches its run's artifacts through the stack's own artifact store` |
| Type, milestone | Feature, `v0.19.0` | Feature, `Artifact store`; the ticket is a Task |
| Labels | `area/limiter` | `ready-for-agent` (now `triage:ready-for-agent`) |
| Sections | Problem or Use Case, Proposed Solution, Acceptance Criteria, Alternatives Considered | Spec: Delivers, Decisions it puts into practice, What's already in place, Problem Statement, Solution, User Stories, Implementation Decisions, Testing Decisions, Out of Scope. Ticket: Parent, What to build, Changes, Acceptance criteria |
| Size | 296 words, no sub-issues | Spec 2,566 words with 2 sub-issues; ticket 373 words with 1 native blocker |

The ticket is the unit that compares with a local issue, and it is about the same size. The
spec is new: nothing local records user stories or the decisions a feature puts into practice.

### A piece of work with several parts

| | Local Epic | zae effort |
|---|---|---|
| Example | [zae-limiter#816](https://github.com/zeroae/zae-limiter/issues/816) | Milestone `Artifact store` holding spec [ci-runner#64](https://github.com/zeroae/ci-runner/issues/64); for an effort still foggy, a map: [zae-tunnel#453](https://github.com/zeroae/zae-tunnel/issues/453) |
| How order is kept | A hand-written "Sub-issues (dependency order)" table and a "Sequencing" section, beside 9 native sub-issues | Native blocked-by links; `scripts/frontier` lists what is free to start |
| Also carries | Release notes for v0.18.0, success criteria | Nothing about a release |

### A pull request

| | Local `/pr create` | zae `pr`, through `implement` | zae `pr`, through `implement-spec` |
|---|---|---|---|
| Example | [zae-limiter#833](https://github.com/zeroae/zae-limiter/pull/833) | [zae-tunnel#448](https://github.com/zeroae/zae-tunnel/pull/448) | [ci-runner#67](https://github.com/zeroae/ci-runner/pull/67) |
| Title | `✨ feat(limiter): raise dripping buckets with a marker and one transaction` | `docs(cognito): The own pool's token lifetime and renewal after a person loses access are measured` | `feat(artifacts): A job saves and fetches its run's artifacts through the stack's own artifact store` |
| Sections | Summary, Deviations from the issue text, Follow-up commits, Acceptance criteria, Test plan | `Closes #NNN`, Summary, Ticket, Evidence, Tracking | `Closes #NNN #NNN #NNN`, Evidence, Ticket, Council review, Also built |
| Size | 2,282 words; 32 commits, history kept | 383 words | 1,154 words |
| Opens as | Draft | Ready for review | Draft while tickets land, ready after the review |

What zae's body adds, from zae-tunnel#448's Evidence section:

> Tests: `handbook` (54), `repository` (128), `records` (4), `standards` (5) pass; `pnpm lint`
> clean; the strict handbook builds. Not run: all of `pnpm test`, the Rust tests.

### A release

| | Local `/pr release` and `/release-prep` | zae |
|---|---|---|
| Example | [zae-limiter#851](https://github.com/zeroae/zae-limiter/pull/851), then [v0.18.1](https://github.com/zeroae/zae-limiter/releases/tag/v0.18.1) | No skill. [zae-tunnel v0.2.0](https://github.com/zeroae/zae-tunnel/releases/tag/v0.2.0) was cut by hand from [`docs/develop.md`](https://github.com/zeroae/zae-tunnel/blob/main/docs/develop.md#L119-L162) |
| Shape | `release/0.18.1` into `main`; a checklist of milestone status, code quality, backwards compatibility and documentation | A hand-written `release-notes/X.Y.Z.md` plus GitHub's generated notes |
| Gates it records | "AWS e2e suite passed on the release commit 1fe9674e…, 83 passed, 0 failed"; "No Proposed ADRs" | None written down as a checklist |

This is the row where moving to zae today would lose something real.

## 4. Conventions to decide

zae's rules are in [`references/conventions.md`](https://github.com/zeroae/skills/blob/main/plugins/zae/references/conventions.md)
and [`ADR-FORMAT.md`](https://github.com/zeroae/skills/blob/main/plugins/zae/skills/domain-modeling/ADR-FORMAT.md).

| | zae-limiter today | zae default | Recommendation |
|---|---|---|---|
| 4.1 Merging | Merge commits only; squash and rebase are off in the repo settings | "Every pull request is squash-merged" | **Keep merge commits** for the move, and say so in `CLAUDE.md` |
| 4.2 Milestones | A version (`v0.19.0`), with a theme as its description | An effort: a short name, no number or version | **Move to efforts**, one milestone at a time. The largest decision here |
| 4.3 ADRs | `NNN-slug.md`, `**Status:**`, accepted at release, immutable, superseded ones kept | `<milestone>-<nnn>-<slug>.md`, accepted when built, superseded ones deleted | **Keep this repo's**, stated in `CLAUDE.md` |
| 4.4 Titles | `✨ feat(scope): imperative, lowercase` | `feat(area): Plain sentence`, no emoji | Free choice; nothing breaks either way |
| 4.5 Labels | `area/cli` | `area:cli` | **Rename in place** |
| 4.6 Standards file | `.claude/rules/*.md` and `CLAUDE.md` | `review` looks for `CODING_STANDARDS.md` or `CONTRIBUTING.md` | **Add a short `CODING_STANDARDS.md`** that points at the rules |

**4.1 Merging.** This repo's `cliff.toml` skips every commit whose subject ends in `(#N)`. Its
comment says why: "Squash is disabled repo-wide, so every PR contributes both its branch
commits and a merge commit", and the merge subject would duplicate the entry (#459). A squash
commit's subject also ends in `(#N)`, so under squash the changelog would come out empty until
that rule is removed. `.claude/rules/commits.md` also depends on merge commits: a fix to old
behaviour gets its own commit so it lands under Bug Fixes. zae's `implement` merges by "the
method the repo documents", so keeping merge commits needs one line in `CLAUDE.md`.
One thing to watch in the pilot: zae assumes the pull request title is the changelog entry, so
nothing in it curates the commits in between. Here every `feat:` or `fix:` commit subject is a
changelog line (PR #833 carries 32 commits). The same `CLAUDE.md` line should cover a branch
that falls behind: `babysit-pr` rebases it, and `.claude/rules/ci-signals.md` says to merge
`origin/main` into it and never rebase.

**4.2 Milestones.** An issue has one milestone, so it cannot name both a version and an effort.
Every zae skill that touches a milestone assumes an effort: `to-spec` and `wayfinder` open one,
`close-spec` closes it after its last spec. The version in the title is read only by the local
skills being retired (`/pr create` for the base branch, `/milestone`, `/release-prep`,
`/pr release`); `release.yml` reads tags, and git-cliff reads commits. The descriptions are
already themes ("Alternative Backends", "Observability & Analytics"), so `v1.1.0` to `v1.4.0`
are one rename each, which keeps their issues. `v0.19.0` (20 open) and `v1.0.0` (26 open) are
mixed and need splitting. In all, 76 open issues sit in 10 open milestones, and the
`release-epic.yml` issue form asks for a version milestone. The cost: "what
ships in the next release" stops being a list in the tracker and becomes whatever merged since
the last tag. The other option, keeping version milestones and overriding zae in `CLAUDE.md`,
works against three skills at once and is the one I would avoid.

**4.3 ADRs.** There are 63 ADRs, published in the MkDocs navigation and cited by number
throughout `CLAUDE.md`. Renaming or deleting them breaks published links: zae-tunnel's rename
left the ADR links in its released 0.1.0 to 0.2.0 handbooks dead
([zae-tunnel#447](https://github.com/zeroae/zae-tunnel/pull/447)). zae already lets older names
stand. The lifecycle needs an explicit line, because two zae skills act on theirs:
`implement-spec` sets `Accepted` when the last ticket lands, and `review` of a whole spec
expects it. Here an early `Accepted` is costly: `.claude/rules/adr-rules.md` records four
immutability exceptions in one day for that reason.

**4.4 Titles.** zae bans emoji because release tools skip such commits. That does not apply
here: `cliff.toml` strips any leading non-letters, so it parses both forms, and all seven of
zae's types are in its list. Keeping gitmoji costs one line in `CLAUDE.md`; dropping it costs
nothing. On issue titles the emoji repeats the native issue type.

**4.5 Labels.** `gh label edit "area/cli" --name "area:cli"` keeps every issue's label. Eight
labels. List them in `docs/agents/labels.json` so `scripts/labels --apply` knows them; it adds
the `triage:`, `wayfinder:` and `origin:` families and deletes nothing. The issue form
`.github/ISSUE_TEMPLATE/task.yml` lists the old names and needs the same edit.

## 5. Skill by skill

### `issue`

Modes: view, create, update, comment, progress, verify, ralph-loop, scan.

zae has no single counterpart, on purpose. Its tracker contract is a reference that tells every
skill to call `gh` directly
([`issue-tracker.md`](https://github.com/zeroae/skills/blob/main/plugins/zae/references/issue-tracker.md)),
and the skills that write issues are `to-spec`, `to-tickets`, `triage`, `wayfinder`, and
`review` and `implement` for what they discover.

| Mode | Under zae |
|---|---|
| create | A feature: `to-spec`, then `to-tickets`. Someone else's report: `triage`. A finding during work: `review` or `implement` opens it. A one-off bug or chore: plain `gh issue create` by the reference |
| update, progress | Tickets close through `Closes #N`; progress is the parent's sub-issue count |
| comment | `leaving-pr-comments` |
| verify | `review` lists each acceptance criterion as met or not; `close-spec` writes evidence per user story |
| ralph-loop | `implement`: build test-first, review, fix, up to five rounds |
| scan | Nothing after the fact. `triage`'s agent brief requires "concrete, testable acceptance criteria" when the issue is written |

- **Gain:** specs, tickets with blocking links, a `Source:` line, assignment as the claim, a
  triage state on each incoming issue.
- **Lose:** `verify --all` as a command outside a review; `scan --fix`; the gate that refuses
  an issue without type and milestone, since the one-off path is plain `gh`.
- **Carry over:** nothing has to move. `create.md`'s "conversation mining" checklist is the
  part worth offering to zae (section 6).

### `pr`

| Mode | Under zae |
|---|---|
| create, edit | `zae:pr` writes title and body; `implement` or `implement-spec` opens it, assigned to you, with no reviewers |
| view, comments, reviews | `receiving-code-review` for findings; `babysit-pr` for CI and bots |
| merge | `implement` with "full send", or `babysit-pr` when asked. It pins the merge to the reviewed commit (`--match-head-commit`) |
| release | Nothing (see `release-prep`) |

- **Gain:** the Evidence section, a review before the pull request opens, a watcher through CI,
  and a merge held by a person's requested changes.
- **Lose:** the base branch chosen from the milestone's release branch; the issue's labels and
  milestone copied onto the pull request (zae writes Tracking lines in the body instead).
- **Carry over:** one merge check. `babysit-pr` already looks for new base commits that touch
  the pull request's files before it calls it ready, which is this repo's stale-green check.
  The scan for closing keywords in commit messages is not in zae; it stays in
  `.claude/rules/pull-request-workflow.md`. `gh pr merge` stays behind an ask in `settings.json`.

### `release-prep` and `pr release`

Two skills and two rules files describe one flow: milestone status, the diff since the last
tag, a backwards-compatibility check, ADR acceptance, the AWS e2e run on the exact commit, an
annotated tag on the release-prep commit.

- **zae today:** `scripts/changelog` prints the notes, and uses this repo's `cliff.toml`.
  Nothing else.
- **Pros of keeping:** these gates caught real failures (v0.16.0 shipped with a lightweight tag).
- **Cons of keeping:** it overlaps itself, and it leans on `/milestone` and version milestones.
- **Path:** the local `release` skill (written, under [Releases](#releases)) replaces both
  once a release has shipped through it. It then moves to zae as `zae:release`.

### `milestone`

A status report for a version: progress, open and closed tables, the Epic's narrative.

- **zae today:** `scripts/frontier` (what is free to start), `scripts/drift`, and GitHub's own
  milestone page. No written report.
- **Pros of keeping:** cheap to run (haiku, own context) and easy to read.
- **Cons of keeping:** its meaning is tied to version milestones, and it hardcodes the repo.
- **Path:** the version milestones stay, as each release's home. The report is replaced by the
  release issue's Blockers gate and `scripts/frontier`; retire the skill with `release-prep`.

### `adr`

| Mode | Under zae |
|---|---|
| create | `domain-modeling`, usually reached through `grill-with-docs` |
| review (format) | Nothing. zae's format is one paragraph and a `Status:` line; this repo's is `000-adr-format-standard.md` |
| audit (code against ADRs) | Partly. The domain reference asks every skill to flag a conflict with an ADR, and `review` of a spec checks the code against that spec's ADRs |
| consistency (ADR against ADR) | Nothing |
| accept, supersede | Different rules (4.3) |
| list | `ls docs/adr` |

- **Gain:** a bar for writing one at all (hard to reverse, surprising, a real trade-off), and
  ADRs written while the decision is being argued.
- **Lose:** audit and consistency as commands. Note the CI job that ran the audit is already
  off (`claude-adr-enforcer.yml.disabled`).
- **Path:** use `domain-modeling` to write. Cut the local skill to audit, consistency, accept
  and supersede, with the `adr-consistency` agent, until zae covers them.

### `worktree`

Two modes survive: a status table of every worktree's branch, pull request and CI state, and
`#<issue>`, which starts a branch for an issue.

- **zae today:** `implement <n>` claims the ticket and makes the branch; `implement-spec` runs
  its builders in worktrees of its own. Status comes from the harness.
- **Pros of keeping:** one table that says which worktrees are safe to remove.
- **Cons of keeping:** it names branches from the issue's emoji, and its own table already
  retired the other four modes.
- **Path:** retire it. The part that matters is not in the skill: a worktree needs its own
  venv (`scripts/new-worktree.sh`). Check in the pilot that `implement-spec`'s worktrees get one.

### `changelog`, `commands/agent.md`, `agents/refactor-150.md`

Dead, as the verdict table says. Deleting them needs no decision from section 4.

### The three codebase agents

`api-cli-parity`, `design-validator` and `docs-updater` check zae-limiter's own code and docs.
Five rules files and `CLAUDE.md` send work to them. zae has nothing like them and should not.

## 6. Gaps worth filling in zae

Ordered by what they unblock here. The local file that could seed each is named.

1. **A release skill**, `zae:release`: the design is under [Releases](#releases), and it is
   kept in this repo until it is proven.
   Gates run on the exact commit to be tagged, notes from `scripts/changelog`, the owner's
   sign-off, the publish step, and evidence of what a user gets. Driven by the repo's own
   release doc. Seed: `release-prep/SKILL.md`, `pr/release.md`, `pr/release-template.md`.
   Related: [skills#11](https://github.com/zeroae/skills/issues/11).
2. **A closing-keyword scan before a merge**, in `implement` and `babysit-pr`. GitHub closes
   an issue for any closing keyword next to its number, in a commit message as well as a
   body, even inside a denial. That is GitHub's behaviour, so every repo needs the scan.
   Seed: `.claude/rules/pull-request-workflow.md`.
3. **The ADR lifecycle as a repo's choice.** `implement-spec` and `review` assume "Accepted
   when built". A repo that accepts at release has to override two skills. Add an ADR conflict
   check to `review`'s Standards for any diff. Seed: `adr/audit.md`, `adr/consistency.md`.
4. **A word on merge commits in the conventions.** "Every pull request is squash-merged" sits
   beside `implement`'s "or the method the repo documents". Say what changes for such a repo:
   commit subjects become changelog lines.
5. **A path for one issue.** "File this bug" has no skill Claude can start; `triage` is
   user-only. Seed: `issue/create.md`.
6. **An effort report.** Counts, open specs, the frontier, claims gone stale. Seed: `milestone/`.
7. **Per-repo setup for builder worktrees.** Here that is `uv sync --all-extras`.

Open already: [skills#52](https://github.com/zeroae/skills/issues/52) (no security review when
a change touches a listed control) and [skills#36](https://github.com/zeroae/skills/issues/36)
(zae's pending work).

## 7. Suggested order

1. **Delete the dead parts.** Done: `changelog`, `commands/agent.md`, `agents/refactor-150.md`,
   `issue/ralph-loop.md`.
2. **Decide 4.1 to 4.5.**
3. **Set the repo up for zae.** In `.claude/settings.json`: register the marketplace, turn
   `zae@zeroae` on and `foresight` off, as zae-tunnel does. Add an "Agent skills" section to
   `CLAUDE.md` that lists only this repo's differences. Add `CODING_STANDARDS.md` and
   `docs/agents/labels.json`; rename the labels.
4. **Pilot one real piece of v0.19.0 work** through `to-spec`, `to-tickets`, `implement`,
   `review` and a pull request, with the local skills still present. Check three things: the
   builder worktree has a venv, `scripts/changelog` prints sensible lines for its commits, and
   the merge asks before it runs.
5. **Retire `issue`, `pr` (all but release), `worktree` and `milestone`.** Delete
   `.claude/rules/issue-skill.md`, fix the skill names in `adr-rules.md` and
   `release-planning.md`, and drop `Skill(issue)` and `Skill(milestone)` from the permissions.
6. **Release.** Ship one release through the local `release` skill. Then retire
   `release-prep`, `pr release` and `milestone`, and move the skill to zae. Its repo facts
   are already at `docs/agents/release.md`.
7. **ADRs.** Slim the local skill now; retire it when zae covers audit and consistency.

## 8. How a zae-only repo is set up

[zae-tunnel](https://github.com/zeroae/zae-tunnel) is the one verified example. Its `.claude/`
holds a single file:

```json
{
  "extraKnownMarketplaces": {
    "zeroae": { "source": { "source": "github", "repo": "zeroae/skills" } }
  },
  "enabledPlugins": {
    "zae@zeroae": true,
    "foresight@foresight-vendored": false,
    "superpowers@foresight-vendored": false,
    "mattpocock-skills@foresight-vendored": false
  }
}
```

Its [`CLAUDE.md` "Agent skills" section](https://github.com/zeroae/zae-tunnel/blob/main/CLAUDE.md#L21-L51)
names the plugin, then lists only what is its own: three labels, older milestone names, older
ADR numbering, its coding standards file, its security paths. It also has `CODING_STANDARDS.md`,
`GLOSSARY.md` and `docs/adr/`.

**The lesson from its move.** It first kept `docs/agents/issue-tracker.md` and
`triage-labels.md`. A repo file of that name replaces zae's reference whole, so everything the
repo file did not repeat was hidden from the session.
[zae-tunnel#446](https://github.com/zeroae/zae-tunnel/pull/446) deleted both and moved the
differences into `CLAUDE.md`. Do the same here: differences in `CLAUDE.md`, no override files.

Its history: [#432](https://github.com/zeroae/zae-tunnel/pull/432) adopted zae on 2026-12-14,
then #446, [#447](https://github.com/zeroae/zae-tunnel/pull/447) and
[#487](https://github.com/zeroae/zae-tunnel/pull/487).
[ci-runner](https://github.com/zeroae/ci-runner) has no `.claude/` at all, and its issues and
pull requests have zae's shape.

## 9. Sources and limits

- **Local set:** every file under `.claude/skills/`, `commands/`, `agents/` and `rules/` on
  `main` at `180f4405`; `git log` per path for sizes and dates.
- **zae:** the installed plugin at v0.39.0, the same version as `main` of `zeroae/skills`:
  the README, the four references, 13 of the 27 skills in full, the scripts and the session hook.
- **Other repos:** public ones only (zae-tunnel, ci-runner, actions, skills, countersign,
  claude-code, antt). No private repo was opened.
- **Checked here today:** the repo's merge settings, `cliff.toml`, milestones (10 open),
  open issues by type (76), ADR statuses (58 Accepted, 4 Superseded, 1 Proposed), labels, and
  each linked issue and pull request.
- **Not verified:** that ci-runner and actions use zae is inferred from the shape of their
  issues and pull requests, since neither has a `.claude/` folder. Whether `implement-spec`'s
  worktrees run this repo's session hook was not tested. How often `/adr audit` and
  `/issue scan` are actually used is unknown; the verdicts on them rest on file dates and on
  the disabled CI job.
