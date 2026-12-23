# Review A1: `--summary` values and the dry run's run folder

**Job:** review. **Model:** claude-opus-5-6. **Risk of the change:** medium, a "don't run it" flag gets lost.
**Start from:** `git fetch --unshallow origin 2>/dev/null; git fetch origin && git switch -c claude/sc1223-A1-review origin/claude/sc1223-A1`. The base of the change is `fd2c97e`: `git diff fd2c97e origin/claude/sc1223-A1 -- . ':!reports'`.
**Rules:** `common-review.md` beside this file. Read it first and follow it. Your report is `reports/sc1223-A1-review.md`.
**Spec:** `git show 34a1ba6eaae43efb0728bf0698c6dc46ccd91d18:reports/sc1223-plan.md | sed -n '45,126p'` (after `git fetch origin claude/sc1223-plan`).

**The change should do two things and no more:** `--summary` refuses a missing, blank or flag-like value, so a forgotten path is a usage error and nothing runs. A dry run whose run folder can't be created says so, creates nothing and exits 1 (decided: it stops, as the real run does).

## Try hardest at

- Any way left for a command line with `--dry-run` in it to run a step for real. Every flag of `--run-cascade` that takes a value, in every order, with `=` forms if they are accepted.
- Dry run and real run disagreeing: a folder the dry run refuses and the real run would create, above all an existing folder that isn't writable, relative paths, `~`, symlinks, `..`, and a numbered folder. A dry run that refuses a good folder is a new bug.
- The check creating, touching or following something it shouldn't.
- Run the permission cases as a normal user: the shell is root.
- The GUI's own dry run, which shares `_start_run_folder`.
