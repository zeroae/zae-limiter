---
name: pr
description: Use when user says "/pr release" or needs to prepare a release.
allowed-tools: Bash(gh:*), Bash(git:*), Read, Grep, Glob, AskUserQuestion, Task(Explore)
user-invocable: true
context: fork
argument-hint: release [version]
---

# Release Pull Request

`/pr release [version]` opens the release preparation pull request of a version milestone. Read `release.md` and follow it.

With any other arguments, stop and say that this skill only prepares releases.
