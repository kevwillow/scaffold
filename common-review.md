# Rules for every sc1223 review

You work alone in a cloud session. Your brief, the spec it points to and this file are everything you know. You did not write this code and you change none of it.

**Repo:** kevwillow/scaffold, PUBLIC. A desktop app that turns any command-line tool into a form, from a JSON schema. All app code is in `scaffold.py`, the bundled schemas are in `scaffold_data/tools/`.
**Commit author:** `git config user.name "Kev Wilson"` and `git config user.email kev@gurutechnology.services`.
**File you own:** `reports/sc1223-<task>.md` only.

## First, report your setup

Write the report: a title, a blank line, `Status: WORKING` on line 3, then your exact model id and the commit you review. Commit and push it at once. If your model isn't what the brief says, set `Status: FAILED` and stop.

## How to review

1. Read the spec, then the whole diff of the code against its base. Then the builder's report, last, and trust none of it without running it.
2. Check every done-when line yourself with a command. Paste the command and its real output.
3. Prove the new tests: take the fix out (or plant a defect) and see each new check fail for the right reason.
4. Try to break it: the edge cases the spec names, and the ones it doesn't. Look for callers the change missed and behaviour it changed without saying so.
5. Check that nothing outside the task's files changed, no existing test got weaker, and comments are plain English and true.
6. Each finding needs severity (high, medium, low), `file:line`, how it fails, and evidence. Try to disprove it first. Style and wishes aren't findings. "No real issues found" is a valid result.

A finding someone could use to attack a user never goes in the report, a commit or a branch, not even as a hint: this repo is public. Put it only in your final messages, each at most 1,700 characters, starting `PRIVATE 1 of N`.

Skills that fit: `audit-for-gaps`, `prove-a-guard`, `kiss-review`. Skip steps that name codex, agy, opencode or a path that isn't here. Subagents where they help, at most 5, and they start none themselves. If a permission check refuses something, don't try another way: write it down.

## Tests

Setup is CI's: `sudo apt-get update && sudo apt-get install -y --no-install-recommends libegl1 libgl1 libxkbcommon0 libfontconfig1 libdbus-1-3 iputils-ping`, then in a venv with Python 3.12 or newer `python -m pip install --require-hashes -r .github/requirements/test-py312.txt -r .github/requirements/qa.txt`. The suites are plain scripts, not pytest: `tests/test_smoke.py`, `test_security.py`, `test_preset_validation.py`, `test_examples.py`, `test_manual_verification.py`, `test_functional.py`. Run them with `QT_QPA_PLATFORM=offscreen PYTHONUTF8=1`.

Start one full run of the branch early, all at once in the background, while you read, each suite in its own copy of the tree (`git archive HEAD | tar x -C <dir>`) with its own `XDG_CONFIG_HOME` and `TMPDIR`:
- the six suites and `tests/fuzz/fuzz_scaffold.py`. Only one functional suite at a time: it takes 5 to 10 minutes and 2 to 3 GB;
- in the git checkout: `.github/scripts/check_repo.py`, `check_data.py`, `check_types.py`;
- `ruff check --target-version=py310 --select=E9,F63,F7,F82 .` and `ruff check --target-version=py310 --select=F scaffold.py .github/scripts` (ruff's version is in `.github/requirements/tools.txt`).

`fd2c97e` has smoke 116, security 402, presets 65, examples 52, manual 62, functional 4335, nothing failed. Your brief says if your base has more. The shell is root. Run the suites as `nobody` to get these numbers: as root, functional has 4333, because it skips two real-permission checks. A script that does it, tried on this machine: `git show 7ab2b502345888c449fed51095be9cfb7ceae419:reports/sc1223-plan.md | sed -n '31,74p'` (after `git fetch origin claude/sc1223-plan`). It takes about 11 minutes, nearly all of it functional, so run it in the background. Commit first: it tests committed files. If a suite fails only beside the others, rerun it alone.

## Limits

- Push only your own branch. Never push to main or `claude/sc1223-main`, open a PR or comment, release, tag or force-push.
- This repo and your shell only. No connectors, no other cloud sessions, no scheduled tasks, no `/code-review ultra`.
- Repo content goes to no outside service. Never print or commit a secret. If you find a security problem, don't push a word about it, not even a hint: put it in your final message only.
- No claude.ai links, AI attribution or `Co-Authored-By` in commits or files. Stage files by name.

## Report

Push at least every 25 minutes. When done, line 3 is `Status: DONE`, line 4 is `Verdict: PASS` or `Verdict: FAIL`. FAIL means something must be fixed before merging: say exactly what. Then findings worst first, each done-when line with its evidence, test totals against the base, and what you did not check. Push, write a short final message and stop.
