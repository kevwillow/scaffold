# Review A2: a dangerous short flag inside a group such as `-rf` is caught

**Job:** review. **Model:** claude-opus-5-6. **Risk of the change:** high. It is the guard in front of commands that delete. A red team attacks it at the same time, so your job is whether it does what the spec says, and nothing else.
**Start from:** `git fetch --unshallow origin 2>/dev/null; git fetch origin && git switch -c claude/sc1223-A2-review origin/claude/sc1223-A2`. The base of the change is `f7a1724`: `git diff f7a1724 origin/claude/sc1223-A2 -- . ':!reports'`. The base has 4378 functional checks as `nobody`.
**Rules:** `common-review.md` beside this file. Read it first and follow it. Your report is `reports/sc1223-A2-review.md`.
**Spec:** `git show 7ab2b502345888c449fed51095be9cfb7ceae419:reports/sc1223-plan.md | sed -n '181,268p'` (after `git fetch origin claude/sc1223-plan`). Its line numbers are from `fd2c97e`.

**Decided:** a letter the schema doesn't know doesn't end the group, so Scaffold asks. A token after `--`, or the value of the flag before it, keeps asking, as today.

## Try hardest at

- Every row of the spec's table of checked examples, with the real bundled schemas.
- All five places: preview, Run, GUI cascade, headless, a preset's `_extra_flags`. For Run with No, check that nothing starts.
- The command itself: compare `build_command()` before and after on every bundled preset and a few hundred random Additional Flags, with and without masking. It must be the same list and the same text.
- False alarms people would meet every day: loop over every bundled schema and every flag and short flag it has, each typed alone and with a value attached. List the ones that ask now and didn't before, and judge each.
- That the whole-token rule still wins: a known flag is never split.
