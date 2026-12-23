# Merge job for run sc1223

**Job:** merge. **Model:** claude-opus-5-6. You write no code. You may push `claude/sc1223-main`, and nobody else does while you work.
**Rules:** `common-build.md` beside this file, for the author, the test setup and the limits. Its other parts don't fit a merge. Your report is `reports/sc1223-M.md` on your own branch `claude/sc1223-M`, started from `origin/claude/sc1223-main`. It never goes into `claude/sc1223-main`.

First push the report with `Status: WORKING` on line 3 and your exact model id. If you aren't claude-opus-5-6, set `Status: FAILED` and stop.

You get the branches to merge in a message, each with the commit that passed review. More may come later, in new messages. For each one, in order:

1. `git fetch origin`, then work in a separate worktree on `claude/sc1223-main`. Merge exactly the commit you were given: `git merge --no-ff --no-commit <commit>`. If the branch has moved past it, stop and say so.
2. Leave out every `reports/sc1223-*` file: `git rm -rfq --ignore-unmatch reports` before you commit. `git diff --stat HEAD` must list only the task's own files.
3. Commit as `Merge <task>: <what it does, in plain words>`. If there is a conflict, resolve it only when both sides are plainly independent (two new test sections one after the other). Otherwise abort, push nothing and set `Status: WAITING` with the conflict.
4. Push `claude/sc1223-main` at once, without force, and push your report with the merge commit and `Status: TESTING`. The coordinator waits for this push.
5. Run everything in `common-build.md`, "Tests", on the merge commit. If anything fails that isn't one of the root-only skips, find out in one step whether the merge or the machine is the cause. If it's the merge, `git revert -m 1` it, push, and say what broke.
6. Write the totals next to the base's in your report, set `Status: DONE`, push, and stop.
