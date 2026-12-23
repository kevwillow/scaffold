# Rules for every sc1223 build

You work alone in a cloud session. Your brief, the spec it points to and this file are everything you know.

**Repo:** kevwillow/scaffold, PUBLIC. A desktop app that turns any command-line tool into a form, from a JSON schema. All app code is in `scaffold.py`, the bundled schemas are in `scaffold_data/tools/`.
**Commit author:** `git config user.name "Kev Wilson"` and `git config user.email kev@gurutechnology.services`.

## First, report your setup

Write `reports/sc1223-<task>.md`: a title, a blank line, `Status: WORKING` on line 3, then your exact model id and base commit. Commit and push it at once. If your model or base isn't what the brief says, set `Status: FAILED` and stop.

## How to work

- Skills: `kiss` for code, `prove-a-guard` for tests, `kev-voice` ("Code, docs and blurbs") for comments, descriptions and commits. If one is missing, say so and carry on. Skip steps that name codex, agy, opencode or a path that isn't here.
- Write the new check first and see it fail on the old code. Keep that output for the report. Never weaken or skip an existing test.
- Smallest change that works. No new dependency. Python 3.10 grammar. No `shell=True`, `eval`, `exec` or `os.system`. No network calls from the app.
- If you change a bundled schema: a preset or history entry a user saved on the old one must still load, and must not send something different without a word. So no argument that existed before changes to a type that refuses its old saved value (boolean to enum does: keep a boolean whose flag carries the value, such as `--sig-proxy=false`). Keep a deprecated flag that still works beside its replacement, with the schema's `deprecated` field set. Prove it: save presets with the old schemas, with defaults on, and load them on the new ones through `MainWindow`.
- Plain English comments that say why. One commit for the fix, one for its test.
- Don't read `scaffold.py` or `tests/test_functional.py` whole: grep for the function.
- Edit only the files your brief gives you. If you need another file, stop and say so in the report. Nobody touches `CHANGELOG.md`, the version, `.github/workflows`, `.github/dependabot.yml` or `.github/requirements`.
- If something needs a design choice the brief doesn't settle, leave it out and write down the options.
- Subagents where they help, at most 5, and they start none themselves. Give test runs to Haiku at low effort. If a permission check refuses something, don't try another way: write it down.

## Tests

Setup is CI's: `sudo apt-get update && sudo apt-get install -y --no-install-recommends libegl1 libgl1 libxkbcommon0 libfontconfig1 libdbus-1-3 iputils-ping`, then in a venv with Python 3.12 or newer `python -m pip install --require-hashes -r .github/requirements/test-py312.txt -r .github/requirements/qa.txt`. The suites are plain scripts, not pytest: `tests/test_smoke.py`, `test_security.py`, `test_preset_validation.py`, `test_examples.py`, `test_manual_verification.py`, `test_functional.py`. Run them with `QT_QPA_PLATFORM=offscreen PYTHONUTF8=1`.

While you work, run only what covers your change. Then one full run at the end, all at once in the background, each suite in its own copy of the tree (`git archive HEAD | tar x -C <dir>`) with its own `XDG_CONFIG_HOME` and `TMPDIR`:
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

Push after every step and before the full run, at least every 25 minutes: a silent session gets treated as stuck. When done, set line 3 to `Status: DONE`, then: the last code commit, each done-when line with its command and real output, the new check failing on the old code and passing on the new, test totals against the base, what you did not test, open questions, and a draft CHANGELOG line. Push, write a short final message and stop.
