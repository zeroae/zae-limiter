# Titles

A pull request's title is `type(area): Plain sentence`, as [zae's conventions](https://github.com/zeroae/skills/blob/main/plugins/zae/references/conventions.md) describe it. The format binds pull request titles, not every commit: a pull request is squash-merged, so its title becomes its one commit on `main` and its one changelog entry.

- `type` may also be `ci`, `style` or `revert`.
- `area` is one of the scopes `release-planning.md` lists under "Project Scopes".

## A Fix to Old Behaviour Gets Its Own Pull Request

When work uncovers a bug that **already existed** on `main`, fix it in its own pull request, titled `fix(area): …`. Keep it out of the `feat` pull request that exposed it, even when the task says "if you find a defect, fix it".

`git-cliff` builds the changelog from the commits on `main`, one entry per title, and cannot see issues. A fix folded into a feature is filed under **Features**, and a merged title cannot be changed. It happened in v0.14.0: the aggregator had been dividing the reserved `wcu` limit by `shard_count`, which cut the write ceiling of the very buckets sharding protects. The fix went in under `feat(aggregator): refill at the scheduled rate and re-stamp vu`, so a user with sharded buckets cannot learn from the release notes that the bug existed. The fix for #518 had its own `fix(models)` title in the same release, and is listed under **Bug Fixes**.
