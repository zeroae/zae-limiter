---
name: release
description: "Prepare a release in its own milestone, publish it on the owner's sign-off, and check what a user gets."
disable-model-invocation: true
---

You have been asked to release this repo, with a version or without one. Merged work shows each change was written and reviewed. It does not show that one commit is fit to publish, or that what was published works. This skill pins one **candidate** (the commit that gets the tag), runs every **gate** on it, publishes it only when the owner signs off, and gets **evidence** of what a user gets.

How this repo releases is described in `docs/agents/release.md`, the release doc: its versions and release notes, its own gates, how it publishes, what a user gets, and the tracker operations a release needs.

## Steps

1. **Find the release, or open it.** A release has a milestone of its own, titled by its version (`v1.3.0`), with what the release is for as its description. Take the version you were given, or propose the one the release doc works out from what merged since the last tag, and have the owner confirm it. Find that milestone, or open it. The **release issue** is the milestone's overview issue: open it when there is none, assigned to whoever drives the release. It holds the release's whole state under four headings, added below any text it already has:

   ```markdown
   ## Release

   Candidate: `<full sha>` on `<default branch>`, after `<previous tag>`.

   ## Ships

   <each feature in the range, by name and link, or "Fixes only">

   ## Upgrade

   <what a user must do to move from the previous version, or "Nothing", with the reason>

   ## Gates

   | Gate | Result | Evidence |
   |---|---|---|
   | <gate> | passes | <run link, or the command and the line that shows it>, on `<sha>` |
   | <gate> | fails | <what it showed>; passing needs <what> |
   ```

   Write it in plain language, to `unslop`'s rules. An issue that already has the headings is a release an earlier run started: keep what it holds, and go on from step 2, or from step 7 when the version's tag is on the remote.

2. **Pin the candidate.** Fetch, and write the default branch's head under Release, with the tag before it. The **range** is every commit after that tag, up to the candidate. A candidate an earlier run pinned stays. It moves to the new head only when work the release waits for merged after it, a gate needs the head, or the owner asks.

3. **List what ships, and place it.** Find the pull request behind each first-parent commit of the range. Under Ships, list each issue of type Feature one of them closed. Then put in the release's milestone:
   - each of those pull requests whose milestone is empty;
   - each **unplaced** issue one of them closed: an issue whose milestone is empty all the way up its parents.

   Work that has a milestone stays in it. When one names another release, report it and move nothing.

4. **Run the gates on the candidate.** Three gates hold in every repo, and the release doc lists this repo's own:
   - **Blockers**: nothing the release waits for is open. It waits for every other open issue in its milestone, and every open issue linked as blocking the release issue.
   - **CI**: every check run on the candidate has concluded, and each one passed, was skipped, or is one the release doc calls advisory.
   - **Upgrade**: the Upgrade section is written from a read of the whole range, for the changes the release doc says a user must be told about.

   Evidence is a run or a command on the candidate itself. A run on another commit is not evidence, and neither is a merged pull request. A gate has one of three results: **passes**, **fails**, or **not run** (no evidence could be got; say why). Run once more a gate that failed for a reason outside the code. A gate that reads the tracker (Blockers, and any the release doc adds) runs every time, because the tracker changes while the candidate stays. Of the others, keep each row that passes for this candidate and run the rest. Replace the table whole.

5. **A gate that fails becomes a ticket.** Open one ticket for each failing gate that has none open, under the release issue and in its milestone, unassigned: the gate, the evidence, and what passing looks like. Do not fix it here. The Blockers gate fails on issues that already exist, so it gets no ticket: list them, and the owner says which ones the release waits for and which move to another milestone. The release stays open, and you report that it cannot be published yet, naming what it waits for. A gate that is "not run" does not become a ticket: it goes to the owner in the next step.

6. **Ask for sign-off, and wait.** When no gate fails, ask whoever started the session (the owner, or an agent driving the work for them) one question that stands alone: the version, the candidate, the Gates table, any gate not run, the Upgrade section, the release notes as the release doc prints them, what publishing does, that a published version is never replaced, and "Publish <version> from <sha>?". Sign-off is the owner's decision: mark the question "for the owner", and never sign off yourself. An agent caller takes it to the owner. Sign-off is a yes to this question about this candidate, so one given before the question was asked is asked again. Any other answer is work the release waits for (step 5) or a new candidate (step 2). Record the yes as a comment on the release issue, naming who signed off and the candidate; a release that already carries one for this candidate is signed off.

7. **On sign-off, publish, once.** When the version's tag is not on the remote, publish the candidate exactly as the release doc says. Watch every workflow the tag starts to its end. Run once more a job that failed for a reason outside the code. Any other failure becomes a ticket outside this milestone, and its fix ships as the next version: a published tag stays where it is.

8. **Get evidence of what a user gets.** For each thing the release doc says a user gets, get it from the published release itself, and write the results on the release issue as one comment, in the Gates table's columns. One that fails becomes a ticket for the next version.

9. **Close the release.** Open one ticket for each follow-up the release doc names. Then close the release issue, with a comment naming the tag, its workflow runs and who signed off, and close the milestone.
