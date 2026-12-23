# sc1223: checked specs for seven Scaffold tasks

Status: DONE
Ready: A1, A2, A3, B1, B2, B3, D1

## Setup

- Model: claude-opus-5-6
- Base commit: fd2c97e449633a69d24d7f0f61582f6184128c94
- Shell is root: yes (uid 0)
- `ls ~/.claude/skills`:

```
audit-for-gaps
bug-hunt
debug-this
dispatch-a-role
kev-voice
kiss
kiss-debug
kiss-plan
kiss-review
prove-a-guard
red-team-a-subsystem
session-start-hook
synced
turn-economy
verify-work-landed
```

## Baseline on `fd2c97e`

| Suite | CI | Here, normal user | Here, root |
|---|---|---|---|
| smoke | 116 | 116 | 116 |
| security | 402 | 402 | 402 |
| preset validation | 65 | 65 | 65 |
| examples | 52 | 52 | 52 |
| manual | 62 | 62 | 62 |
| functional | 4335 | 4335 | 4333 |

Nothing failed. As root, functional has two checks fewer: it skips the real-permission parts (220f says so, and 274 runs one check instead of two). `check_repo.py`, `check_data.py` (573 files) and both ruff commands pass. The fuzz suite passes too (on the A1 to A3 prototype, 19 of 19, 8 seconds).

**Running them together works.** All six at once, each in its own copy, as root: 600 seconds in all, no failures. The five small ones take 1 to 13 seconds each, so the whole time is functional, which took 600 seconds as root and 646 as a normal user while other work ran. It grew to 3.6 GB of memory. The machine has 4 cores and 15 GB. Python is 3.13.18.

**How to run them here**

```
sudo apt-get update && sudo apt-get install -y --no-install-recommends libegl1 libgl1 libxkbcommon0 libfontconfig1 libdbus-1-3 iputils-ping
mkdir -p /opt/sc && python3 -m venv /opt/sc/venv
/opt/sc/venv/bin/python -m pip install --require-hashes -r .github/requirements/test-py312.txt -r .github/requirements/qa.txt
git archive HEAD > /opt/sc/tree.tar     # commit first: only committed files are tested
mkdir -p /opt/sc/run && chown nobody:nogroup /opt/sc/run
cat > /opt/sc/suites.sh <<'EOF'
#!/bin/bash
O=/opt/sc/run/$1; mkdir -p $O
for t in test_smoke test_security test_preset_validation test_examples test_manual_verification test_functional; do
 ( d=$O/$t; mkdir -p $d/tree $d/cfg $d/tmp; tar x -C $d/tree < /opt/sc/tree.tar; cd $d/tree
   export HOME=$d XDG_CONFIG_HOME=$d/cfg TMPDIR=$d/tmp QT_QPA_PLATFORM=offscreen PYTHONUTF8=1
   /opt/sc/venv/bin/python tests/$t.py > $O/$t.log 2>&1; echo "$t exit=$?" >> $O/summary.txt ) &
done; wait
EOF
chmod +x /opt/sc/suites.sh
runuser -u nobody -- /opt/sc/suites.sh run1     # over 10 minutes: run it in the background
grep -h "RESULTS\|^  FAIL" /opt/sc/run/run1/*.log
```

- The shell is root. Run the suites as `nobody` to get CI's numbers. `nobody` can't read a root-only scratch folder, so keep the venv and the copies in `/opt/sc`.
- `check_repo.py`, ruff and the other lint tools need their own venv with `.github/requirements/tools.txt`. `check_data.py` needs the PySide6 one.
- `check_data.py` reads `git ls-files`, so run it in a real checkout and not in an archive copy.
- Running `scaffold.py` from the checkout makes `tools/` and `cascades/` folders next to it. Git ignores them.

**Skills.** `kiss`, `audit-for-gaps` and `kev-voice` are all here. Their steps that name other models or files on Kev's own machine were skipped.

## Order

| Task | Owns | Can run beside |
|---|---|---|
| A1, then A2, then A3 | `scaffold.py`, `tests/test_functional.py`, and for A1 `tests/fuzz/fuzz_scaffold.py` | B1, B2, B3, D1 |
| B1 | docker, compose, buildx and ansible schemas, `check_data.py`, one line of `openclaw.json` | lane A, D1 |
| B2 and B3, after B1 | their own schemas and presets | each other, lane A, D1 |
| D1 | `SECURITY.md`, `README.md` Limitations | everything |

- B2 has to wait for B1: both touch `openclaw.json`, and B1's new check applies to B2's and B3's schemas.
- Lanes A and B share no file. Two behaviours cross over. Lane B adds `dangerous` marks, which A2 reads, so A2's test must not pin which bundled presets ask. Lane B edits integer fields, so A3's test must not pin how many have no `max`. Both specs say so.
- A `dangerous` mark added in lane B can make a preset or a headless cascade ask that didn't before. That comes from the mark, not from A2.
- Nobody owns `CHANGELOG.md` or `schema.md`. The coordinator adds the entries at the end, so the lanes don't collide there.

**Lane A was tried as a whole.** A prototype of A1, A2 and A3 together, in a copy, passed all six suites as a normal user (functional 4335 of 4335) with one existing test line changed: section 193f, see A3. The new sections 304 to 306 weren't written.

**Decisions.** Each spec names its design choices and the one picked. The ones worth a look before building: docker-compose's eleven top-level flags (B1), find's start folder (B3), leaving ssh `-o` and rsync `--rsh` unmarked (B3), and marking wget `--execute` (B2).

**Limits of the app that these tasks run into but don't fix**

- A schema can't put a flag between two words of a subcommand (`docker compose --file x up`).
- A schema can't put a positional first (`find PATH -name x`).
- Float fields have A3's bug too.

## A1. A forgotten `--summary` path can't turn a dry run into a real run

Status: ready. Both bugs reproduced on `fd2c97e`. Line numbers are from that commit.

**Goal.** `--summary` refuses a missing, blank or flag-like value, so `--run-cascade c.json --summary --dry-run` is a usage error instead of a real run. A dry run whose run folder can't be created says so and stops, as the real run does.

**What happens today**

- `scaffold.py --run-cascade c.json --summary --dry-run` runs the step for real, exits 0 and writes a summary file named `--dry-run`.
- `--summary ""` is accepted and no summary is written. Exit 0.
- `--dry-run --run-folder afile`, where `afile` is a file, prints `[dry run] Would run in: .../afile` and exits 0. The real run exits 1 with `Couldn't create the run folder`. The same goes for a folder below a file, a numbered folder under a file, a broken symlink and a name over 255 bytes.

**Files you own**

- `scaffold.py`
- `tests/test_functional.py`: new section 304, placed after section 303 and before the "Final cleanup" block at the end
- `tests/fuzz/fuzz_scaffold.py`: extend the two argument properties at lines 464 to 484

**Start from**

- `_parse_run_cascade_args`, `scaffold.py:7095`. The `--summary` branch is at 7193. The `--run-folder` branch right below it is the model.
- `CascadeDock._start_run_folder`, 10762. The dry-run branch is at 10787, and the `except (OSError, ValueError, RuntimeError)` below it already warns and returns False.
- `_next_run_number` (4411) and `_next_run_folder` (4426), used by both branches.
- `_on_run_chain` (10804) calls `_start_run_folder` and starts nothing when it returns False.
- Tests to copy: section 293 at `tests/test_functional.py:39863` (argument values, and `scaffold.main()` with a replaced `sys.argv`). Sections 290 (39448) and 291 (39687) cover the run folder.

**Behaviour you change**

- `--summary`: same rule as `--run-folder`: `not value.strip() or value.startswith("--")` is an error. Keep the message `--summary requires a path argument`. `-x.json` and `./--odd.json` stay valid.
- Dry run with a run folder that can't be created: it goes through the existing warning and returns False. Headless that means exit 1 and no step shown.

**Behaviour you rely on and must keep**

- The parser returns `({}, message)` on an error, and `main()` prints `Usage error: ...` and exits 1.
- `_start_run_folder` returns a bool, never raises, warns exactly once when it returns False, and leaves `_main_window._run_folder` as None after a dry run. Section 291d checks this with 600 hostile strings, half of them dry runs.
- A dry run creates nothing. Section 290e checks that a folder whose parents don't exist yet is still reported as `Would run in`, with exit 0.
- Order: captures and conditions are checked first, then variables are asked for, then the run folder.

**Design choice: stop, or warn and carry on?**

- Stop like the real run does (picked). README says a dry run "exits 0, 1 if the run can't start", and a run folder with a NUL in it already stops a numbered dry run this way.
- Print a note and still show the steps. Friendlier, but a script that checks the exit code would still be told all is well.

**How to check without creating anything.** Walk from the folder up to the first path that exists. This was tried and works:

- `path.stat()` raising `FileNotFoundError`: go up one, unless `path.is_symlink()`, which is a broken link that `mkdir` would trip over.
- Exists but isn't a folder: can't be created.
- Exists and is a folder: fine if it is the folder itself. If it is a parent, it also needs `os.access(path, os.W_OK | os.X_OK)`.
- Let any other `OSError` (name too long, not a directory) and the `ValueError` for a NUL reach the existing `except`.

It can't be exact. A read-only filesystem, Windows permissions and `/proc` can still say yes and then refuse. Say so in the docstring.

**Out of scope.** `--vars`, `--var`, `--loop` and `--run-cascade` with a forgotten value: checked, each already fails on its own. The second line, `scaffold: cascade has no step that can run`, that follows every "Cascade Not Started" message. `CHANGELOG.md` and `README.md`, which the coordinator owns.

**Done when**

- `--run-cascade c.json --summary --dry-run` exits 1 with the usage error, runs no step and creates no file.
- `--summary ""`, `--summary "   "`, `--summary --loop 2` and a trailing `--summary` give the same error.
- A dry run with an impossible run folder exits 1, names the folder on stderr, shows no `Would run in` and creates nothing. Check with and without `--number-runs`.
- `--summary out.json` still writes the summary, in a real run and in a dry run (a dry run writes one today).
- The new section fails on the old code and passes on the new.
- All six suites, `tests/fuzz/fuzz_scaffold.py`, `check_repo.py`, `check_data.py` and both ruff commands pass.

**Tests (section 304)**

- 304a: the bad values above through `_parse_run_cascade_args`, each `({}, "--summary requires a path argument")`.
- 304b: good values: `out.json`, `-x.json`, `./--odd.json`, ` spaced .json`.
- 304c: `scaffold.main()` with a cascade whose step writes a marker file. Exit 1, no marker, no file named `--dry-run`. This is the one that proves the bug.
- 304d: dry runs with a file as the folder, a folder below a file, a numbered folder under a file, and a possible one as the control. List the temp folder before and after.
- 304e: a parent without write permission. Skip it when `os.geteuid() == 0` and on Windows: root passes every permission check.
- Fuzz: after a successful parse, `summary_path` is None or is not blank and doesn't start with `--`. The token list already has `--summary`.

**Risk.** Medium. It changes what a command line does, but only for lines that were mistakes.

**Traps**

- `errno` isn't imported in `scaffold.py`. Ruff's F821 catches it, a dry run doesn't until it hits the error.
- Do the check inside the existing `try`. Outside it, a NUL raises out of `_on_run_chain`.
- On Windows a path below a file raises `FileNotFoundError`, not `NotADirectoryError`. The walk upwards then meets the file, so don't return early.
- An existing folder you can't write to is accepted by the real run (`mkdir(exist_ok=True)`), so don't refuse it unless a numbered folder has to be made in it.
- In a test, `main()` leaves its cascades in the user data folder. Use the suite's own settings and temp folders, as section 293 does.

## A2. A dangerous short flag inside a group such as `-rf` is caught

Status: ready. Starts after A1 is merged, so find the functions by name: the line numbers are from `fd2c97e`. Reproduced: with `-f` marked dangerous, `-f` gives `Force (--force)` and `-rf` gives nothing. `--run-cascade` ran a preset with `"_extra_flags": "-rf"` without `--allow-dangerous`. The CHANGELOG for 2.17.0 lists it as a known gap, so it can be discussed in public.

**Goal.** Typing `-rf` in Additional Flags, or saving it in a preset's `_extra_flags`, is treated like `-f` when `-f` is marked dangerous: red in the preview, a question on Run and in a GUI cascade, and a stop in a headless run without `--allow-dangerous`.

**Files you own**

- `scaffold.py`
- `tests/test_functional.py`: new section 305, after 304

**Start from**

- `ToolForm.build_command`, `scaffold.py:3251`. The part to change is under `# Extra flags at very end`, 3286 to 3297.
- `ToolForm.dangerous_summary`, 3343. It builds its text from `build_command(dangerous=...)`, so it needs no change.
- Everything else reads those two: `_update_preview` (14455), the Run question (14822), the cascade question and the headless stop (11738), and the `[dangerous]` mark of a dry run (12047). Fix it once in `build_command`.
- `_split_extra_flags` (80) and `get_extra_flags` (2891) make the tokens.
- Test to copy: section 273, `tests/test_functional.py:38061`. It has the tool, the red-token reader, the answer patch and both cascade paths.

**The rule**

1. Look at every non-positional argument in scope, global and current subcommand, not only the dangerous ones. Keep a list per flag, because a global and a subcommand argument can share one.
2. If the token, or the part before its first `=`, is a known flag or short flag, that decides it, as today. Never split it.
3. Otherwise, if it starts with one dash and has at least two characters after it, read the part before the first `=` letter by letter as `-x`:
   - a letter that is a dangerous flag marks the token;
   - a letter whose arguments all take a value ends the reading, because the rest is that value;
   - a letter the schema doesn't know doesn't end it. It may or may not take a value, so carry on and ask.
4. A letter that is dangerous and takes a value is marked first, then ends the reading.

Only `boolean` arguments take no value.

**Behaviour you change.** The `dangerous` list of `build_command` gets more entries for extra-flag tokens. A token with two dangerous letters adds two entries for the same index. `dangerous_summary` removes repeated names and the preview uses a set, so both cope.

**Behaviour you rely on and must keep**

- `build_command` returns the same command and display text as before, with and without `mask_passwords`.
- Each entry is `(arg, range of indices in cmd)`. The preview shifts the indices past an elevation prefix.
- `--forced` isn't `--force` (273a).

**Checked with a prototype of this rule**

| Tool | Text | Before | After |
|---|---|---|---|
| curl | `-sk`, `-ks` | nothing | Insecure |
| curl | `-ok`, `-osk` (`-o` takes a value) | nothing | nothing |
| docker container rm | `-vf`, `-fv` | nothing | Force |
| tar | `-xUf a`, `-Uxf a` | nothing | Unlink First |
| tar | `-xfU a` (`U` is the file name) | nothing | nothing |
| tshark | `-Xlua:x`, `-nX lua:x` | nothing | Extension Option |
| nmap | `-sS`, `-sSV`, `-T4`, `-PS22` | nothing | nothing |
| find | `-delete` | Delete | Delete |

All 191 bundled presets gave the same `dangerous_summary` before and after. Four ask, the same four. Only three bundled presets have `_extra_flags` at all: miller `count_by_column`, exiftool `document_privacy_fields_csv` and rsync `rsync_selective_copy_excludes`.

**Design choices**

- An unknown letter: carry on (picked), or stop. Stopping would miss `-rf` in any schema that doesn't list `-r`, which is the reported bug.
- A token after `--`, or the value of the flag before it (`-o -rf`): keep asking (picked). Today's whole-token check does the same, and a false alarm costs one click.

**Out of scope.** Anything but Additional Flags tokens that start with one dash. Schema files, `README.md`, `SECURITY.md` and `CHANGELOG.md`: tell the coordinator the known gap is closed.

**Done when**

- `-rf`, `-fr` and `-vf` are caught in the preview, on Run, in a GUI cascade, headless, and from a preset's `_extra_flags`.
- `-ofile` with a value-taking `-o` isn't caught, and neither is a known multi-letter flag such as `-sf`, even though it ends in a dangerous letter.
- No bundled preset starts asking because of the group rule.
- The new section fails on the old code and passes on the new.
- All six suites, `check_repo.py`, `check_data.py` and both ruff commands pass.

**Tests (section 305)**

- 305a: preview red tokens and summary for `-rf`, `-fr`, `-vf`, and for `-f=1`, `-rf=1`. Include `-r` in the schema, `-v` in the schema and `-z` in neither.
- 305b: not caught: `-ofile` with an `-o` that takes a value, `-sf` where the schema has a flag `-sf`, `-r`, `--rf`, `-`, `--`.
- 305c: a dangerous flag that takes a value, last in the group and with its value attached.
- 305d: `-f` in a subcommand is dangerous and the global `-f` takes a value: ask.
- 305e: Run with No starts nothing. A GUI cascade asks. Headless exits 2 without `--allow-dangerous` and runs with it.
- 305f: `build_command()` is the same with and without the `dangerous` list, and a masked password stays masked.
- 305g: loop over every bundled preset. For each token of its `_extra_flags`, assert that the group rule adds nothing that the whole-token rule didn't find.

**Risk.** High. It is the guard in front of commands that delete.

**Traps**

- Don't pin the list or number of bundled presets that ask. Lane B is adding `dangerous` marks to schemas at the same time, and that changes it for a good reason. 305g as written doesn't depend on it.
- Today's lookup holds only the dangerous arguments. If you keep it that way, `-ofile` and `-sf` give false alarms.
- Letters are case-sensitive: tar's `-U` is dangerous, `-u` is another flag.
- An argument's `flag` can itself be a single short flag (miller `-I`, tshark `-X`) with `short_flag` null. Look at both keys.

## A3. Whole-number fields take more than 999,999

Status: ready. Starts after A2 is merged, so find the functions by name: the line numbers are from `fd2c97e`. 377 bundled integer fields have no `max` (counted), hashcat `--skip` and `--limit` among them.

**Goal.** An integer field with no `max` takes values up to 2,147,483,646, and one with no `min` goes down to -2,147,483,646. The same holds for an integer cascade variable. A value past that is clamped with a warning.

**What happens today**

- A preset with 5,000,000 becomes 999,999, and nothing is printed.
- Typing `5000000` gives 500,000. The box refuses the seventh digit, so the command runs with the wrong number.
- Worse than the brief said: in a field with no `min` and no default, a preset of -1,000,000 lands on the hidden "unset" value and the flag disappears from the command, also without a word.
- `CascadeVariableDialog` stops at 999,999 too.

**Files you own**

- `scaffold.py`
- `tests/test_functional.py`: new section 306, plus one line of section 193f (see Traps)

**Start from**

- `SPINBOX_RANGE`, `scaffold.py:232`.
- `_build_numeric_spinbox`, 2567, used for integers and floats.
- `_UnsetSpinBox`, 1948: its `_start` makes a step up from blank land on 0.
- `_set_field_value`, 3093, integer branch from 3127. The clamp for values past 32 bits is at 3153.
- `CascadeVariableDialog._build_row`, 7749, `setRange(-999999, 999999)` at 7753.
- The integer limits in the validator, 843 to 855: a schema `min` must be above -2147483647 and a `max` below 2147483646.
- Tests that touch this: 185 (24516), 186 (validator limits), 193c to 193g (25369), 236f (32966), 242c (34348), 281 (38832), 295 (39991), and TEST A6 in `tests/test_manual_verification.py:397`.

**The change that was tried and works**

1. `SPINBOX_RANGE = 2**31 - 2`, used for integers. A new `FLOAT_SPINBOX_RANGE = 999999.0` for floats, so they stay as they are.
2. `_build_numeric_spinbox` picks one of the two by `integer_type`. The "unset" value then sits at -2147483647, which a 32-bit spin box can hold.
3. In `_set_field_value`, clamp and warn when the target is outside what the widget can hold, not only outside 32 bits. The lowest real value is `w.minimum() + 1` when the default is null. Without this, 2147483647 is clamped without a word and -2147483647 lands on "unset" and drops the flag.
4. The variable dialog uses `-SPINBOX_RANGE` to `SPINBOX_RANGE`.

**Behaviour you change.** The range of integer fields without a `max` or `min`, and the warning. Schemas, presets and the validator don't change.

**Behaviour you rely on and must keep**

- A schema `min` or `max` wins over the new range, and the warning still shows the schema range as `lo..hi` with `*` for a missing one.
- Blank fields send nothing. `get_field_value` reads the widget's minimum as "unset" only when the default is null.
- Section 185 T8 stays as it is: -1,000,000 and 1,000,000 with no bounds print no warning. It passes with the change, and now the values survive as well.
- `--var` and the variable dialog both go through `_set_field_value`, so there is no third place to fix.

**Checked with a prototype.** 1,000,000, 5,000,000 and 2,147,483,646, and -1,000,000 and -2,147,483,646, survive being set from a preset value. 5,000,000 survives typing and the variable dialog, and reaches the command. 2^31 and 2^40 clamp to 2,147,483,646 with a warning. A blank field sends nothing and a step up gives 0. The minimum width of the form is unchanged for all 66 bundled schemas. The window's minimum stays at 569 px for docker, hashcat, curl and nmap. A spin box's own size hint grows from 111 to 132 px and the variable dialog from 147 to 168 px.

**Float fields: same bug, not fixed here.** 5,000,000 in a float field with no `max` becomes 999,999.0 with no warning, and -1,000,000 with no `min` and no default drops the flag. 31 bundled float fields have no `max`, such as ffmpeg `-dts_error_threshold`, whose schema default of 108000 is fine. The task says to leave floats alone and report it. This is the report.

**Out of scope.** Floats. Values above 2,147,483,646: hashcat's `--skip` and `--limit` can be larger in real use, and a spin box can't hold them. Such a number can go in Additional Flags. `CHANGELOG.md` is the coordinator's.

**Done when**

- 1,000,000 and 5,000,000 survive typing, a preset, a cascade variable (dialog) and `--var`, and reach the command.
- A value past the limit is clamped and named on stderr, and the flag stays in the command.
- A field with a `max` or `min` behaves as before.
- Blank fields send nothing, and stepping up from blank lands on 0.
- The window at its minimum size is no wider. Smoke 5c and section 281 pass unchanged.
- The new section fails on the old code and passes on the new.
- All six suites, `check_repo.py`, `check_data.py` and both ruff commands pass.

**Tests (section 306)**

- 306a: typing. Select the text of the spin box's `QLineEdit` and use `QTest.keyClicks`. `setValue` alone doesn't show the bug a user sees.
- 306b: a preset file with 5,000,000 and with -1,000,000, for a null default and for a default of 5. Check the command, not just the widget.
- 306c: 2147483646, 2147483647, 2^31 and their negatives. Check the value, the warning and that the flag is still there.
- 306d: a schema with `min` 1 and `max` 100 clamps as before.
- 306e: the variable dialog, and `--run-cascade --var --n=5000000` with a tool that prints its arguments.
- 306f: blank sends nothing, one step up gives 0, and one step down from the lowest value gives blank.
- 306g: the form's `minimumSizeHint().width()` for a schema with an unbounded integer equals the same schema with `max` 999999.

**Risk.** Medium.

**Traps**

- Section 193c and TEST A6 compare an integer field with `scaffold.SPINBOX_RANGE`, and 193f compares a float field with the same constant. Keep the name for integers and 193c and A6 pass untouched. Then 193f must compare with the new float constant: that line is the only existing test that has to change. The other way round you would have to edit `test_manual_verification.py`, which isn't yours.
- Section 295 passes only if the clamp goes to `w.maximum()`, not to a number written out.
- Don't assert that 377 fields have no `max`. Lane B edits schemas at the same time.

## B1. docker, docker-compose, docker-buildx and the four ansible schemas

Status: ready. First in lane B. Can run beside A1, A2, A3 and D1. Everything below was checked on `fd2c97e` with docker CLI 29.10.1, compose v5.8.1, buildx v0.39.1 and ansible-core 2.22.1, on copies of the schemas.

**Goal.** An empty form sends only the program and the subcommand. Every flag in these seven schemas is one the tool accepts in the place Scaffold puts it. A new CI check refuses a bundled default inside someone's home folder.

**Files you own**

- `scaffold_data/tools/docker_test/docker.json`, `docker-compose.json`, `docker-buildx.json`
- `scaffold_data/tools/ansible/ansible.json`, `ansible-playbook.json`, `ansible-galaxy.json`, `ansible-vault.json`
- `.github/scripts/check_data.py`
- `scaffold_data/tools/openclaw.json`: one default only, `setup --workspace`. This was missing from the brief. The new check fails on it, so it has to change in the same commit. B2 owns the rest of that file and starts after you.

No bundled preset or cascade uses these tools, and openclaw has no presets, so no `_schema_hash` changes.

**What happens today**

- An empty docker form sends `--config /root/.docker --log-level info --tlscacert /root/.docker/ca.pem` and 21 more flags for `container run`. A normal user gets `permission denied` on root's config, and their own logins are ignored.
- All 27 docker-compose forms fail: `unknown flag: --ansi`. All 13 ansible-galaxy forms fail: `invalid choice: 'https://galaxy.ansible.com'`. Scaffold puts top-level arguments before the subcommand, and these tools want them later.
- docker `image build` fails on `--disable-content-trust`, which is gone. `container run` fails on a Linux daemon, because `--cpu-count` and `--cpu-percent` are for Windows.

**Steps**

1. Set all 79 defaults that aren't null or false to null: docker 41, compose 20, ansible 6, ansible-playbook 4, buildx 5, ansible-galaxy 3, ansible-vault 0. Put the tool's own default in each description. The tables below have both.
2. ansible-galaxy: move `--server`, `--api-key`, `--ignore-certs`, `--timeout` and `--verbose` from the top level into all 13 subcommands.
3. docker-buildx: remove the top-level `--builder` and add it to build, bake, imagetools create and imagetools inspect. The others that need it have it.
4. docker-compose: see the design choice.
5. Remove or replace the flags in "Flags the tools don't accept". Add from the "Missing" list what is worth it.
6. Mark the `dangerous` and `password` arguments listed below.
7. Name the version checked in each schema's `description`.
8. Add the check to `check_data.py`. Show it failing on the old docker.json first.

**Shared behaviour you rely on**

- `ToolForm.build_command` (`scaffold.py:3251`): top-level arguments, then the subcommand's words, then its arguments, then positionals, then Additional Flags.
- A preset that leaves a key out, or has it as null, gets the schema's default (`apply_values`, 3012). So a saved preset of a user changes with the new defaults.
- `scaffold.validate_tool` and `schema.md` for the format.
- Section 197 in `tests/test_functional.py` (25890).

**Shared behaviour you change.** `check_data.py` gets stricter for every bundled schema, which B2 and B3 have to pass.

**Design choice 1: docker-compose's top-level flags.** Eleven of the twelve (`--file`, `--project-name`, `--profile`, `--env-file`, `--project-directory`, `--parallel`, `--ansi`, `--progress`, `--compatibility`, `--all-resources`, `--no-ansi`) work only between `compose` and the next word: `docker compose --file x up`. The schema format can't say that, so filling in any of them makes the command fail.

- Remove the eleven, move `--dry-run` into the subcommands, and say in the tool's description that the project comes from the working folder or `COMPOSE_FILE` and `COMPOSE_PROJECT_NAME` (picked). Nothing that works today is lost, and the form stops offering fields that always fail.
- Only null `--ansi` and `--progress`, and leave the others in place. Smaller, but the broken fields stay.
- Teach Scaffold a second position for global flags. This is the real fix. It is a `scaffold.py` and format change, so it is a task of its own and not B1.

**Design choice 2: does `~` or `$HOME` count as a home folder in the check?** Yes (picked). Scaffold runs no shell and doesn't expand them, so the tool gets the characters `~/`. The other way is to look only for `/root`, `/home` and `C:\Users`, and then openclaw.json can stay as it is.

**Out of scope.** `scaffold.py`, `schema.md`, `README.md`, `CHANGELOG.md`, and openclaw beyond that one default. `schema.md:170` shows `ansible-galaxy --verbose role install`, which is a true example of Scaffold's order but a poor one once `--verbose` moves: tell the coordinator.

**Done when**

- All 119 empty forms (57 docker, 27 compose, 13 buildx, 13 galaxy, 7 vault, ansible, ansible-playbook) are only the program and the subcommand.
- Each of those commands, with `--help` added, is accepted by the real tool, and so is each changed or added flag.
- The new check fails on the old docker.json and passes on every schema.
- All six suites, `check_repo.py`, `check_data.py` and both ruff commands pass.

**Tests.** The new check is the regression test. Also run a loop, not committed, that builds a `scaffold.ToolForm` for each schema, picks each subcommand and prints `build_command()[0]`. Section 197 has to pass unchanged.

**Risk.** Medium. No bundled preset depends on these, but it touches 119 forms.

### Details

Versions and tools used:

| tool | version here | newest | checked against |
|---|---|---|---|
| docker CLI | 29.10.1 | 29.10.2 (download.docker.com, noble) | 29.10.1 |
| compose plugin | v5.8.1 | 5.8.1 (same repo) | v5.8.1 |
| buildx plugin | v0.39.1 | 0.39.1 (same repo) | v0.39.1 |
| ansible-core | 2.22.1, by pip | 2.22.1 (PyPI) | 2.22.1 |

- docker, compose and buildx are already installed. Help works without a daemon: `docker container run --help`, `docker compose up --help`, `docker buildx build --help`.
- Accept or reject test for one flag, no daemon: `docker container run --bogus --help` prints `unknown flag: --bogus`. A known flag prints the usage.
- Hidden and deprecated flags are not in `--help` but are still accepted. Use the test above, not grep on help.
- ansible: `python3 -m venv V && V/bin/pip install ansible-core`, then `V/bin/ansible-galaxy role install --help`.
- Source read: docker/cli v29.10.1, compose v5.8.1, buildx v0.39.1 from proxy.golang.org.
- To see what a default changes without a daemon, a small fake daemon on a unix socket was used that logs each API request (`DOCKER_HOST=unix://...`).

#### Every default

"same" means: no change seen. For run, ls, network create and volume create the API request was compared with and without the defaults and was identical (run without the two Windows flags). The other "same" rows come from help and source. All get null anyway, because the goal is an empty command.


##### docker.json: 41 defaults, 57 subcommands

`(global)`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--config` | `"/root/.docker"` | $DOCKER_CONFIG, else ~/.docker of the user | CHANGES. Root's own path. Non-root user: `open /root/.docker/config.json: permission denied`, own logins and contexts ignored | null |
| `--log-level` | `"info"` | info | same | null |
| `--tlscacert` | `"/root/.docker/ca.pem"` | ca.pem in $DOCKER_CERT_PATH, else in the config dir | CHANGES. Root's own path. Overrides DOCKER_CERT_PATH. With --tlsverify the client stops: `open /root/.docker/ca.pem: no such file` | null |
| `--tlscert` | `"/root/.docker/cert.pem"` | cert.pem, same rule | CHANGES, as --tlscacert | null |
| `--tlskey` | `"/root/.docker/key.pem"` | key.pem, same rule | CHANGES, as --tlscacert | null |

`container run`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--blkio-weight` | `0` | 0 | same | null |
| `--cpu-count` | `0` | 0 | BREAKS on a Linux daemon: `"--cpu-count" is only supported on a Docker daemon running on windows` | null |
| `--cpu-percent` | `0` | 0 | BREAKS on a Linux daemon, same error | null |
| `--cpu-period` | `0` | 0 | same | null |
| `--cpu-quota` | `0` | 0 | same | null |
| `--cpu-rt-period` | `0` | 0 | same | null |
| `--cpu-rt-runtime` | `0` | 0 | same | null |
| `--cpu-shares` | `0` | 0 | same | null |
| `--health-interval` | `"0s"` | 0s | same | null |
| `--health-retries` | `0` | 0 | same | null |
| `--health-start-interval` | `"0s"` | 0s | same | null |
| `--health-start-period` | `"0s"` | 0s | same | null |
| `--health-timeout` | `"0s"` | 0s | same | null |
| `--memory-swappiness` | `-1` | -1 | same | null |
| `--oom-score-adj` | `0` | 0 | same | null |
| `--pids-limit` | `0` | 0 | same | null |
| `--pull` | `"missing"` | missing | same | null |
| `--restart` | `"no"` | no | same | null |
| `--sig-proxy` | `true` | true | same. See off-switch note | null |

`container ls`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--last` | `-1` | -1 | same | null |

`container logs`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--tail` | `"all"` | all | same | null |

`container stop`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--time` | `10` | container's own StopTimeout (`run --stop-timeout`), else 10 s Linux | CHANGES. Sends `?t=10`, without it no t. Also deprecated: use --timeout | null |

`container restart`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--time` | `10` | as stop | CHANGES, as stop. Deprecated: use --timeout | null |

`container kill`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--signal` | `"KILL"` | not sent, daemon uses KILL | same result (sends `?signal=KILL`) | null |

`container commit`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--pause` | `true` | true | same request, but prints a deprecation warning. Replace flag by --no-pause | null |

`container attach`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--sig-proxy` | `true` | true | same. See off-switch note | null |

`image build`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--disable-content-trust` | `true` | flag is gone | BREAKS: `unknown flag: --disable-content-trust` (exit 125). Remove the argument | null |
| `--network` | `"default"` | default | same | null |
| `--rm` | `true` | ignored by BuildKit | no effect (source: ignoreBool) | null |

`image pull`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--disable-content-trust` | `true` | deprecated no-op | prints a warning. Remove the argument | null |

`image push`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--disable-content-trust` | `true` | deprecated no-op | prints a warning. Remove the argument | null |

`image history`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--human` | `true` | true | same. See off-switch note | null |

`network create`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--driver` | `"bridge"` | bridge | same | null |
| `--ipam-driver` | `"default"` | default | same | null |

`volume create`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--driver` | `"local"` | local | same | null |

`search`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--limit` | `25` | not sent, daemon picks 25 | same result | null |

No defaults (42): `container exec`, `container start`, `container rm`, `container pause`, `container unpause`, `container inspect`, `container cp`, `container diff`, `container export`, `container port`, `container prune`, `container rename`, `container stats`, `container top`, `container update`, `container wait`, `image ls`, `image rm`, `image tag`, `image inspect`, `image save`, `image load`, `image import`, `image prune`, `network ls`, `network rm`, `network inspect`, `network connect`, `network disconnect`, `network prune`, `volume ls`, `volume rm`, `volume inspect`, `volume prune`, `system df`, `system prune`, `system events`, `system info`, `login`, `logout`, `inspect`, `version`

##### docker-compose.json: 20 defaults, 27 subcommands

`(global)`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--ansi` | `"auto"` | auto, or COMPOSE_ANSI | BREAKS all 27: `unknown flag: --ansi` | null |
| `--progress` | `"auto"` | auto, or COMPOSE_PROGRESS | BREAKS all 27: `unknown flag: --progress` | null |

`compose up`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--timeout` | `10` | each service's stop_grace_period, else 10 s | CHANGES. Overrides stop_grace_period (source: GetTimeout returns nil unless the flag was given) | null |

`compose down`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--timeout` | `10` | each service's stop_grace_period, else 10 s | CHANGES. Overrides stop_grace_period (source: GetTimeout returns nil unless the flag was given) | null |

`compose build`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--progress` | `"auto"` | hidden, global flag | prints `--progress is a global compose flag, better use ...`. Remove the argument | null |

`compose run`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--interactive` | `true` | true | CHANGES. Sending it turns off the no-terminal check (run.go:203), so a TTY can be asked for when stdin is not a terminal. Scaffold's stdin is not one | null |

`compose exec`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--index` | `1` | 0 = lowest numbered running container | CHANGES. 1 filters on container 1 only; fails if just container 2 runs | null |
| `--interactive` | `true` | true (hidden flag) | same. See off-switch note | null |

`compose logs`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--tail` | `"all"` | all | same | null |

`compose ps`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--format` | `"table"` | psFormat from config.json, else table | CHANGES. Overrides the user's psFormat (ps.go:154) | null |
| `--orphans` | `true` | true | same. See off-switch note | null |

`compose stop`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--timeout` | `10` | each service's stop_grace_period, else 10 s | CHANGES. Overrides stop_grace_period (source: GetTimeout returns nil unless the flag was given) | null |

`compose restart`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--timeout` | `10` | each service's stop_grace_period, else 10 s | CHANGES. Overrides stop_grace_period (source: GetTimeout returns nil unless the flag was given) | null |

`compose kill`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--signal` | `"SIGKILL"` | SIGKILL | same | null |

`compose config`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--format` | `"yaml"` | yaml | same | null |

`compose images`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--format` | `"table"` | table | same | null |

`compose port`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--index` | `1` | 0, as exec | CHANGES, as exec | null |
| `--protocol` | `"tcp"` | tcp with a port, any without one | CHANGES. With no private port given, sending tcp hides udp mappings (port.go:55) | null |

`compose version`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--format` | `"pretty"` | pretty | same | null |

`compose ls`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--format` | `"table"` | table | same | null |

No defaults (12): `compose pull`, `compose push`, `compose start`, `compose pause`, `compose unpause`, `compose rm`, `compose cp`, `compose create`, `compose events`, `compose top`, `compose watch`, `compose wait`

##### docker-buildx.json: 5 defaults, 13 subcommands

`buildx build`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--network` | `"default"` | default | same | null |
| `--progress` | `"auto"` | auto, or BUILDKIT_PROGRESS | same: BUILDKIT_PROGRESS still wins over auto (printer.go:133) | null |

`buildx bake`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--progress` | `"auto"` | auto, or BUILDKIT_PROGRESS | same: BUILDKIT_PROGRESS still wins over auto (printer.go:133) | null |

`buildx ls`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--format` | `"table"` | table | same | null |

`buildx imagetools create`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--progress` | `"auto"` | auto, or BUILDKIT_PROGRESS | same: BUILDKIT_PROGRESS still wins over auto (printer.go:133) | null |

No defaults (10): `(global)`, `buildx create`, `buildx inspect`, `buildx rm`, `buildx stop`, `buildx use`, `buildx version`, `buildx prune`, `buildx du`, `buildx imagetools inspect`

##### ansible.json: 6 defaults, 0 subcommands

`(global)`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--module-name` | `"command"` | command, or ansible.cfg module_name | CHANGES. Overrides ansible.cfg | null |
| `--connection` | `"ssh"` | ssh, or ansible.cfg transport | CHANGES. Overrides ansible.cfg and ANSIBLE_TRANSPORT | null |
| `--become-method` | `"sudo"` | sudo, or ansible.cfg | CHANGES once Become is ticked. Overrides ansible.cfg | null |
| `--become-user` | `"root"` | none given = root, or ansible.cfg become_user | CHANGES once Become is ticked. Overrides ansible.cfg | null |
| `--forks` | `5` | 5, or ansible.cfg forks | CHANGES. Overrides ansible.cfg and ANSIBLE_FORKS | null |
| `--poll` | `15` | 15 | same here; ansible.cfg poll_interval would be overridden. Only sent with --background | null |

##### ansible-playbook.json: 4 defaults, 0 subcommands

`(global)`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--connection` | `"ssh"` | ssh, or ansible.cfg transport | CHANGES. Overrides ansible.cfg and ANSIBLE_TRANSPORT | null |
| `--become-method` | `"sudo"` | sudo, or ansible.cfg | CHANGES once Become is ticked. Overrides ansible.cfg | null |
| `--become-user` | `"root"` | none given = root, or ansible.cfg become_user | CHANGES once Become is ticked. Overrides ansible.cfg | null |
| `--forks` | `5` | 5, or ansible.cfg forks | CHANGES. Overrides ansible.cfg and ANSIBLE_FORKS | null |

##### ansible-galaxy.json: 3 defaults, 13 subcommands

`(global)`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--server` | `"https://galaxy.ansible.com"` | GALAXY_SERVER / GALAXY_SERVER_LIST in ansible.cfg or env, else https://galaxy.ansible.com | BREAKS all 13: `argument TYPE: invalid choice: 'https://galaxy.ansible.com'`. Would also skip the user's server_list (galaxy.py:689) | null |
| `--timeout` | `60` | 60, or ansible.cfg server_timeout | BREAKS all 13, same error | null |

`collection list`

| flag | schema default | tool's own default | sending it | verdict |
|---|---|---|---|---|
| `--format` | `"human"` | human | same | null |

No defaults (12): `role init`, `role install`, `role list`, `role remove`, `role info`, `role search`, `collection init`, `collection build`, `collection install`, `collection verify`, `collection publish`, `collection download`

##### ansible-vault.json: 0 defaults, 7 subcommands


No defaults (8): `(global)`, `create`, `encrypt`, `decrypt`, `edit`, `view`, `encrypt_string`, `rekey`

#### Proof for the edited copies

Each empty form command was run with `--help` at the end:

| schema | forms | rejected now | rejected with null defaults |
|---|---|---|---|
| docker | 57 | 1 (image build) | 0 |
| docker-compose | 27 | 27 | 0 |
| docker-buildx | 13 | 0 | 0 |
| ansible-galaxy | 13 | 13 | 0 |
| ansible | 1 | 0 | 0 |
| ansible-playbook | 1 | 0 | 0 |
| ansible-vault | 7 | 0 | 0 |

`container run` passes this test today, but fails against a daemon that reports Linux (shown with the fake daemon).


#### Global arguments in the wrong place

##### ansible-galaxy (schema-only fix, recommended for B1)

`--server`, `--api-key`, `--ignore-certs`, `--timeout` belong to each action. Checked: `ansible-galaxy role list --server https://galaxy.ansible.com --timeout 60` works, the same flags before `role` fail.
Move these four from top-level `arguments` into all 13 subcommands. Keep `password` on `--api-key` and `dangerous` on `--ignore-certs`.
Move `--verbose` too. Before the subcommand it is accepted but does nothing: `ansible-galaxy -vvv collection list` prints no debug lines, `ansible-galaxy collection list -vvv` does.

##### docker-compose

All 12 fail before `compose`, and 11 fail after the subcommand (`compose up --file x`). Only `--dry-run` is accepted there; `compose ls` accepts it but doesn't list it. Additional Flags go at the end, so they don't help. `"binary": "docker-compose"` is no way out: the Ubuntu package doesn't put it on PATH.

##### docker-buildx

Top-level `--builder` fails: `docker --builder foo buildx version` gives `unknown flag: --builder`. After the subcommand it is accepted everywhere.
inspect, rm, stop, prune and du already have their own `--builder`. Remove the top-level one and add it to build, bake, imagetools create, imagetools inspect.

##### docker

The 10 top-level flags of docker.json are in the right place.

#### Flags the tools don't accept, or no longer list

| schema, subcommand | flag | result |
|---|---|---|
| docker image build | --disable-content-trust | `unknown flag`. Remove |
| docker image pull, push | --disable-content-trust | deprecated no-op. Remove |
| docker container stop, restart | --time | deprecated. Replace with --timeout (-t) |
| docker container commit | --pause | deprecated. Replace with --no-pause |
| docker image build | --compress, --rm, --force-rm, --squash, --security-opt | hidden and ignored by BuildKit (seen in source) |
| docker image build | --cpu-period, --cpu-quota, --cpu-shares, --cpuset-cpus, --cpuset-mems, --isolation, --memory, --memory-swap | hidden, accepted. Effect not checked, except that --memory is stored as a "legacy resource" |
| docker volume create | --name | hidden, accepted |
| docker-compose (global) | --no-ansi | hidden, deprecated |
| compose build | --progress | hidden, prints a warning. Remove |
| compose build | --compress, --force-rm, --no-rm, --parallel | hidden, accepted |
| compose run, exec | --no-TTY | old name, still mapped to --no-tty |
| compose exec | --interactive | hidden, accepted |
| compose push | --ignore-push-failures | deprecated, use --ignore-missing |
| buildx build | --detach | `unknown flag`. Remove |
| buildx prune | --keep-storage | deprecated, use --reserved-space |
| ansible-galaxy role init | short flag -p for --init-path | `unrecognized arguments: -p`. Set short_flag to null |
| ansible-galaxy collection init | short flag -p for --init-path | parser has no -p. Set short_flag to null |

`--timeout` for stop and `--no-pause` were checked on 29.10.1 only. Which older docker first had them is unchecked, so name the version in the description.

Missing and worth having (short list):

- docker: image push/rm/save/load/inspect/history `--platform`; image build `--secret`, `--output`, `--push`, `--load`, `--progress`; run `--use-api-socket` (dangerous).
- compose: `--dry-run`; up/create `--yes`; run `--pull`, `--env-from-file`; start `--wait`; events `--since`, `--until`.
- buildx: prune `--reserved-space`, `--max-used-space`, `--min-free-space`; bake `--allow`, `--var`, `--list`; build `--check`, `--call`.
- ansible-galaxy: collection install `--upgrade`, `--keyring`, `--signature`, `--disable-gpg-verify` (dangerous), `--offline`, `--no-cache`; collection init and build `--force` (dangerous, overwrites).
- ansible-vault: encrypt, decrypt, encrypt_string `--output`; create, encrypt, edit, encrypt_string, rekey `--encrypt-vault-id`; encrypt_string `--prompt`, `--stdin-name`.


#### dangerous and password

Already dangerous: docker run/exec `--privileged`, run `--oom-kill-disable`, container rm / container prune / volume rm `--force`; compose exec `--privileged`; galaxy `--ignore-certs`, role init/install and collection install `--force`, role install `--force-with-deps`, role remove `ROLE`; vault decrypt `FILE`. Already password: docker login `--password`, galaxy `--api-key`.

To add, dangerous:

- docker: image prune, network prune, volume prune, system prune `--force`; volume prune `--all`; system prune `--all`, `--volumes`; image prune `--all`; image rm `--force`; container rm `--volumes`.
- docker run: `--cap-add`, `--security-opt`, `--device`. `--pid`, `--ipc`, `--userns`, `--uts`, `--network` and `--volume` can also open the host, but only with some values. Marking them warns on normal use, so leave them unmarked.
- compose: down `--volumes`, `--rmi`; rm `--force`, `--volumes`; up `--renew-anon-volumes`.
- buildx: prune `--force`, `--all`; rm `--force`, `--all-inactive`; build `--allow` (security.insecure, network.host).
- ansible, ansible-playbook: `--module-path` (loads code from that folder).

Password: ansible-vault encrypt_string `STRING` is the secret itself in plain text. It is a `string` today.

#### The home folder check

##### Hits in scaffold_data/tools

Defaults (the check fails on these five):

| file | argument | default |
|---|---|---|
| docker_test/docker.json | --config | `/root/.docker` |
| docker_test/docker.json | --tlscacert | `/root/.docker/ca.pem` |
| docker_test/docker.json | --tlscert | `/root/.docker/cert.pem` |
| docker_test/docker.json | --tlskey | `/root/.docker/key.pem` |
| openclaw.json | setup: --workspace | `~/.openclaw/workspace` |

Not defaults, so the check leaves them alone:

- Absolute home path in an example: volatility3.json `arguments[1].examples[1]` = `file:///home/analyst/cases/host01.lime`.
- `~` in examples: ansible-playbook `[28]` `staging@~/.vault_pass`; docker-buildx build `[27]` `id=mykey,src=~/.ssh/id_rsa`; find `[38]`; rsync `[81]`, `[90]`; scp `[1]` twice, `[20]`; ssh `[1]` three times, `[3]`; yt-dlp `[9]` twice, `[31]`, `[68]`, `[90]`.
- `~web[0-9]+` in ansible `[3]` and ansible-playbook `[1]` examples is an Ansible host pattern, not a path.
- `~`, `$HOME` or `%APPDATA%` in descriptions: duckdb `[5]` `[6]` `[35]`, exiftool `[0]`, gpg `[49]`, grype `[0]`, httpx `[104]`, miller `[106]`, openclaw `[0]` `[1]` and setup `[0]`, osqueryi `[17]`, syft `[0]`, trivy (4 times, `$HOME/.trivy/modules`), volatility3 `[6]`. These say where the tool looks. That is right.
- Presets: rsync/rsync_incremental_snapshot.json `SRC` = `/home/user/`, rsync/rsync_local_backup.json `SRC` = `/home/user/documents/`. Example paths, not defaults. Cascades: none.
- The schema format has no placeholder field.

##### Does `~` or $HOME count? Yes

Scaffold has one `expanduser` call (scaffold.py:10784, not in command building) and no `expandvars`. It runs no shell. So a default of `~/x` reaches the tool as the two characters `~/`. Whether openclaw expands it itself is unchecked. The check fails on it either way, and the only case is a path openclaw uses anyway by its own description.

##### Where arguments live

Only two places in all bundled JSON: top-level `arguments` and `subcommands[*].arguments`. Searched every file for the key. Subcommands don't nest.

No bundled default that is a list holds a path today. The check still looks inside lists (multi_enum).

##### The code

In `.github/scripts/check_data.py`:

1. `import re` after `import os`.
2. The regex and function go right under the "bundled tool schemas" heading, before `print("== Tool schemas")`.
3. One call in the loop, after the `_format` check and before `schemas[data["tool"]] = ...`. There the schema has passed validate_tool, so `flag` and `arguments` exist. `subcommands` may be missing or null.
4. One line in the module docstring: "- no bundled schema has a default inside someone's home folder".

```diff
diff --git a/.github/scripts/check_data.py b/.github/scripts/check_data.py
index 8dccfee..4121eb3 100644
--- a/.github/scripts/check_data.py
+++ b/.github/scripts/check_data.py
@@ -29,6 +29,7 @@ Run from the repo root:  python .github/scripts/check_data.py
 
 import json
 import os
+import re
 import subprocess
 import sys
 import tempfile
@@ -81,6 +82,30 @@ for name in tracked:
         fail(f"{name}: {e}")
 
 # --- bundled tool schemas -------------------------------------------------
+# A path inside somebody's home folder: /root, /home/NAME, /Users/NAME,
+# C:\Users\NAME (either slash, any case), and ~ or $HOME, which Scaffold
+# passes on unexpanded.
+HOME_PATH = re.compile(
+    r"(?<![\w.~-])(?:/var)?/root(?![\w.-])"
+    r"|(?<![\w.~/-])(?:(?:/mnt)?/[a-z]|[a-z]:)?[\\/]+(?:home|users)[\\/]+[^\\/\s]"
+    r"|(?:^|[\s=:,])~[\w.-]*(?:[\\/]|$)"
+    r"|\$(?:HOME\b|\{HOME\}|env:USERPROFILE\b)|%(?:USERPROFILE|HOMEPATH|APPDATA|LOCALAPPDATA)%",
+    re.IGNORECASE,
+)
+
+
+def check_home_defaults(name: str, data: dict) -> None:
+    """Fail for each default that points into a home folder."""
+    scopes = [("", data["arguments"])]
+    scopes += [(f"{sub['name']}: ", sub["arguments"]) for sub in data.get("subcommands") or []]
+    for scope, args in scopes:
+        for arg in args:
+            default = arg.get("default")
+            for value in default if isinstance(default, list) else [default]:
+                if isinstance(value, str) and HOME_PATH.search(value):
+                    fail(f"{name}: {scope}{arg['flag']} default {value!r} is inside a home folder")
+
+
 print("== Tool schemas")
 tools_dir = ROOT / "scaffold_data" / "tools"
 schemas: dict[str, dict] = {}
@@ -97,6 +122,7 @@ for path in sorted(tools_dir.rglob("*.json")):
         continue
     if data.get("_format") != "scaffold_schema":
         fail(f"{rel(path)}: _format is {data.get('_format')!r}, expected 'scaffold_schema'")
+    check_home_defaults(rel(path), data)
     schemas[data["tool"]] = scaffold.normalize_tool(data)
 if len(schemas) < 20:
     fail(f"only {len(schemas)} bundled schemas loaded; expected 20+")
```

Tested on 29 strings that must hit and 24 that must not. No misses, no false hits.

- Hit: `/root`, `/ROOT/x`, `/root:/x`, `/home/kev`, `/Users/kev/Library`, `C:\Users\k\x`, `c:/users/k`, `C:\\Users\\k`, `d:\USERS\k`, `\\?\C:\Users\k`, `/c/Users/k`, `/mnt/c/Users/k`, `file:///home/k/x`, `/var/root/x`, `-v ~/x:/y`, `src=~/.ssh/id`, `~kev/x`, `$HOME/x`, `${HOME}/x`, `%USERPROFILE%\x`, `$env:USERPROFILE/x`.
- No hit: `/rootfs`, `/root-ca.pem`, `/home`, `/srv/home/k`, `http://h/home/x`, `https://api/v1/users/7`, `~web[0-9]+`, `10~20`, `a~/b`, `$HOMEBREW_PREFIX/x`, `C:\ProgramData\x`.
- Known limits: `C:\Users\Public`, `/Users/Shared` and `/home/linuxbrew` also hit (none exist today). A network path like `\\server\Users\kev` does not.

Full check_data.py runs in a clone: today 5 problems (the five above). With the docker and ansible copies: 1 (openclaw). With openclaw nulled too: 0.

#### Tests

| test | what it needs from these files |
|---|---|
| tests/test_functional.py section 197 (25890 to 26010) | Loads every `docker_test/*.json` and openclaw.json. See below |
| tests/test_functional.py 32i (3156) | `glob`, not `rglob`: skips docker_test and ansible |
| tests/test_security.py 3bb (778) | Loads all schemas with rglob. No unsafe `validation` regex. No defaults |
| tests/test_security.py 495, 566, 1771 | Only the names "Ansible (Ad-Hoc)" and "Docker Compose" as strings. The files are not read |
| tests/test_functional.py section 48 (5400) | Uses tests/test_multiword_subcmd.json. The word docker is only a role name there |
| .github/scripts/check_data.py | validate_tool passes, `_format` right, 20 or more schemas in total |
| .github/scripts/check_repo.py | Nothing about schemas, docker, ansible or their number |

Section 197 checks no default. For each file it takes the first subcommand that has a non-positional `string`, `boolean` or `integer` argument, takes the first such argument, sets it and expects it back from a preset. Today that is:

| file | subcommand | argument | value set |
|---|---|---|---|
| docker-buildx.json | buildx build | --add-host (string) | `round_trip_marker_value` |
| docker-compose.json | compose up | --abort-on-container-exit (boolean) | True |
| docker.json | container run | --add-host (string) | `round_trip_marker_value` |
| openclaw.json | setup | --wizard (boolean) | True |

What must stay true: at least 2 files found (25908), folder name `docker_test`, each file loads. If the first such argument changes, an integer there must allow 42, and a string there must not be tied to another field. So don't put a moved flag like an integer with `max` below 42 first in `compose up`. No value needs to stay unchanged.

Ran section 197 alone with the edited copies: 13 passed, 0 failed, same as now. Also test_security.py 402 of 402 and test_preset_validation.py 65 of 65 with the edited copies and the new check. The full test_functional.py was not run.

#### Docs

- README.md:455 lists "ansible (4 tools)" and "docker (3 tools)". Only counts. No defaults.
- README.md 191, 305, 393 name docker and ansible-galaxy as examples. No defaults.
- schema.md 107 to 171: the docker example has its own JSON with `"default": null`. It does not mention real defaults.
- schema.md:170 shows `ansible-galaxy --verbose role install --force geerlingguy.docker`. It is right about Scaffold's order, but that --verbose does nothing in the real tool. If --verbose moves, change this example.
- CHANGELOG.md:219 and 2032 are history. Leave them.

#### Traps

- Off-switch: a Scaffold boolean sends the flag or nothing. With default true, unticking sends nothing and the tool still uses true. So `--sig-proxy`, `--human`, `--orphans`, `--interactive` can't be turned off today. Fix: type `enum`, choices `true` and `false`, separator `equals`, default null. `--sig-proxy=false`, `--human=false`, `--orphans=false`, `--interactive=false` were all accepted.
- `--restart` is an enum, so `on-failure:3` can't be entered.
- `--memory-swappiness` has min -1. Leave the min alone when the default becomes null, or a saved -1 is clamped.
- `--become-method`, `--become-user` (depends_on --become) and `--poll` (depends_on --background) don't show in the empty form, but were sent once the parent was on. Null them too.
- Descriptions must now carry the default, for example "Seconds to wait before killing (docker default: the container's own stop timeout, or 10)". For `--config`: "docker default: ~/.docker, or DOCKER_CONFIG".
- Presets a user saved from the old form may still hold `/root/.docker` and `--timeout 10`. They will also show the "schema changed" notice. Worth one line in the changelog.
- docker's help prints the current user's home as the default. The schema was made as root, which is how `/root` got in. Any new schema made that way has the same risk.

#### Unchecked or unreachable

- docs.docker.com: refused by the proxy (403). github.com/docker/cli/tags and api.github.com/repos/docker/compose: 403. Versions come from download.docker.com and proxy.golang.org instead.
- No real daemon was used. compose `stop_grace_period`, `--index`, `--protocol` and `--interactive` are from source, not from running containers.
- Windows and macOS docker were not tried.
- ansible flags were read from the real 2.22.1 parsers. No playbook was run against a host.

## B2. ffmpeg, yt-dlp, wget, pandoc, openclaw

Status: ready. After B1 (which touches one default in `openclaw.json` and adds a check to `check_data.py`), beside B3. Checked on `fd2c97e`.

**Goal.** Every flag in these five schemas is one the tool accepts where the form puts it. An empty form sends only the program (and subcommand). One simple job per tool, run from the command Scaffold builds, gives a correct file.

**Files you own.** `scaffold_data/tools/{ffmpeg,yt-dlp,wget,pandoc,openclaw}.json` and `scaffold_data/default_presets/{yt-dlp,wget,pandoc}/*.json`. ffmpeg and openclaw have no presets.

**Corrections to the brief**

- Risk is medium, not low to medium: ffmpeg needs its arguments reordered.
- Counts: ffmpeg sends 23 defaults (25 in the schema), yt-dlp 11 (13), pandoc 15, wget 3. openclaw has 8 in the schema.
- `schema_hash` (`scaffold.py:1063`) reads only flag names. Nulling a default, reordering, or marking `dangerous` leaves it alone. All 19 presets carry the placeholder `00000000`, so there is no hash work. Leave the placeholder.

**Biggest finds**

- ffmpeg: no conversion works from the form today. With only an input and an output filled in, the built command fails on 6.1.1 and 9.1 and writes no file. 22 options are for the input only, and the form sends them after `-i`, where ffmpeg refuses them.
- pandoc: every run fails on Ubuntu 24.04's 3.1.3, because two defaults it doesn't know are always sent.
- wget: the default `--read-timeout=900` comes after `--timeout` and wins, also in the bundled "Resume download" preset.
- yt-dlp: `--replace-in-metadata` and `--print-to-file` take several values, so the form can't send them.
- openclaw: `gateway --restart`, `channels list --no-usage` and `cron run --force` are gone, and `backup verify` lacks its required argument.

**Steps**

1. Null every default in the tables below. Put the tool's own default in the description.
2. ffmpeg: move the 22 input-only options above `-i` in `arguments`.
3. Remove, rename or fix the flags in each "Flag diff".
4. Mark the `dangerous` arguments listed. In every schema, a field that holds a token or a password becomes type `password`. The validator refuses `examples` on a `password` field, and presets never fill one in.
5. Fix the pandoc MathJax preset.
6. Name the version checked in each description, and say which flags older versions lack.
7. Add missing flags only if they matter.

**Shared behaviour you rely on**

- `ToolForm.build_command` (`scaffold.py:3251`) sends flags in schema order, then positionals, then Additional Flags. That is why the order in ffmpeg.json matters.
- A preset that leaves a key out gets the schema's default (`apply_values`, 3012).
- B1's check in `check_data.py`: no default inside a home folder, `~` included.
- The cascades `cascade_pandoc_dual_output` and `cascade_archive_playlist` use these presets. Keep the variables `INPUT` and `URL`.

**Shared behaviour you change.** New `dangerous` marks make Scaffold ask, and stop a headless cascade without `--allow-dangerous`. None of them is used by a bundled preset or cascade.

**Design choices**

- ffmpeg's five switches that are on by default (`-autorotate`, `-autoscale`, `-stats`, `-accurate_seek`, `-auto_conversion_filters`): once null, ticking them does nothing. Replace them with `-noautorotate` and so on (picked, tried on both versions), or drop them.
- yt-dlp's two flags with several values: remove them and name them in the description as something for Additional Flags (picked), or keep fields that always fail.
- Long lists of choices that go stale (openclaw `--auth-choice` and `--channel`): a string with examples (picked), or a list of 88 and more values.
- pandoc MathJax preset: `--mathjax` with a full URL works on old and new pandoc but warns from 3.11 (picked). `--math-method=mathjax` fails before 3.11.
- wget `--execute`: mark it `dangerous` (picked). The cost is that the harmless `robots=off` asks too.
- yt-dlp `--downloader`, pandoc `--pdf-engine` and `--defaults`: leave unmarked (picked), with a sentence in the description. They are part of normal use.

**Out of scope.** `scaffold.py`, tests, the cascade files, `README.md`, `CHANGELOG.md`. Several `-i` inputs in one ffmpeg form. If ffmpeg's number of arguments changes, tell the coordinator: `README.md:366` says 123.

**Done when**

- Each empty form is only the program (and subcommand).
- The jobs under "One simple job per tool" give a correct file from the built command.
- Both cascades dry-run with exit 0 and print the lines below without the default flags.
- The tool accepts each changed or added flag, shown by running it.
- All six suites, `check_repo.py`, `check_data.py` and both ruff commands pass.

**Tests.** No new test file: `tests/test_functional.py` belongs to lane A. The jobs, the dry runs and an uncommitted loop over the empty forms are the proof. Section 197 loads openclaw and has to pass unchanged.

**Risk.** Medium.

### Details

`repeatable` works only on booleans (scaffold.py:1146 and 2377). On a string it does nothing, so a form can send one `-i`, one `-map`, one `--header`, one `--metadata` and so on. More must go in Additional Flags.

#### Tools, versions, install commands

| Tool | On this machine | Newest upstream | Check against | Got here |
|---|---|---|---|---|
| ffmpeg | `/usr/bin/ffmpeg` 6.1.1-3ubuntu5, real binary | 9.1 (git tag n9.1) | 9.1, then 6.1.1 | both |
| pandoc | `/usr/bin/pandoc` 3.1.3, real binary | 3.15 (2026-12-16) | 3.15, then 3.1.3 | both |
| wget | `/usr/local/bin/wget`: shell wrapper that sets a newer OpenSSL, then execs `/usr/bin/wget` | 1.25.0 (gitlab gnuwget tag) | 1.25.0, then 1.21.4 | both |
| yt-dlp | not installed | 2026.12.12 (PyPI) | 2026.12.12 | yes |
| openclaw | not installed | 2026.12.18 (npm `latest`; `extended-stable` is 2026.11.34) | 2026.12.18 | yes |

- ffmpeg and pandoc are in `/usr/bin`, not `/usr/local/bin`. The wget is GNU Wget **1**, not wget2.
- wget2 2.1.0 (apt) also accepted the schema's flags in the same test, except that `--inet6-only` timed out against an IPv4 server.

Commands that work:

```
# ffmpeg 9.1, pandoc 3.15, wget 1.25.0, node 26 in one go (12 s)
curl -s -o mm.tar.bz2 https://conda.anaconda.org/conda-forge/linux-64/micromamba-2.10.0-1.tar.bz2
tar xjf mm.tar.bz2 bin/micromamba
MAMBA_ROOT_PREFIX=$PWD/mamba ./bin/micromamba create -y -n t -c conda-forge --override-channels \
    ffmpeg=9.1.0 pandoc=3.15 wget=1.25.0 nodejs=26
# yt-dlp
python3 -m venv ytv && ytv/bin/pip install "yt-dlp[default]"
# openclaw needs node >=24.16 <25 or >=26.1. The default node here is 22.24 and only warns.
PATH=/opt/node24/bin:$PATH npm install --prefix oc --ignore-scripts openclaw@2026.12.18
```


Docs and source that work:

- `ffmpeg -h full`; `https://raw.githubusercontent.com/FFmpeg/FFmpeg/n9.1/fftools/ffmpeg_opt.c`; same path for `doc/ffmpeg.texi`.
- `pandoc --help`; `https://raw.githubusercontent.com/jgm/pandoc/3.15/MANUAL.txt` and `changelog.md`.
- `wget --help`; `https://gitlab.com/gnuwget/wget/-/raw/v1.25.0/src/main.c` and `init.c`.
- `yt-dlp --help`, or import `yt_dlp.options.create_parser()` for exact defaults, arity and hidden flags.
- `openclaw <sub> --help`.
- `man` pages are stripped from this image.

#### ffmpeg (123 arguments)

##### Flag diff

Every flag exists in 9.1. None to remove for 9.1. (`-i` and `-sws_flags` aren't in the ffmpeg option table: `-i` is parsed apart, `-sws_flags` is a library option. Both work.)

6.1.1 doesn't know these. Say "needs a newer ffmpeg than 6.1" in each description:
`-drop_changed`, `-print_graphs`, `-print_graphs_file`, `-print_graphs_format`, `-filter_buffered_frames` (exit 8, "Unrecognized option"), and `-apply_cropping` as an ffmpeg option (exit 234).

##### Order: the main fix

ffmpeg 9.1's answer to each of the 22: "Option X cannot be applied to output url ... you are trying to apply an input option to an output file".

Move above `-i`:
`-sseof -stream_loop -display_rotation -display_hflip -display_vflip -autorotate -itsoffset -itsscale -dump_attachment -hwaccel -hwaccel_device -readrate -re -accurate_seek -discard -apply_cropping -reinit_filter -drop_changed -fix_sub_duration -canvas_size -guess_layout_max -isync`

A schema with this order and all defaults null was built, and each argument was run alone through a form-built command. On 9.1 all 22 then work. A `display_group` such as "Input options" would keep them together on the form without changing the order sent.

22 more are valid on either side of `-i` by the source, and the form can only send them to the output: `-f -c -vcodec -acodec -scodec -t -to -ss -r -s -pix_fmt -ar -ac -sample_fmt -channel_layout -vn -an -sn -dn -bitexact -bsf -tag`. Their descriptions say "before -i for input". The form can't do that, so fix the text. Duplicate flags are rejected by `validate_tool`, so there can't be a second `-f`.

##### Defaults: all 25 to null

| Flag | Sent | Tool default (n9.1 source) | Why null |
|---|---|---|---|
| `-autorotate` | on | on | input-only: fails after `-i`. On 6.1.1 it takes a value, so it swallows the next token |
| `-autoscale` | on | on | fails on 6.1.1 for the same reason |
| `-loglevel` | info | info | redundant |
| `-stats` | on | -1 (auto) | **changes output**: prints progress even at `-loglevel error` |
| `-stats_period` | 0.5 | 0.5 s | redundant; adds a log line |
| `-fps_mode` | auto | auto | redundant |
| `-enc_time_base` | 0 | unset, same as 0 | redundant |
| `-hwaccel` | none | none | input-only: fails. Also keeps `-hwaccel_device` enabled for nothing |
| `-readrate` | 0.0 | 0 | input-only: fails |
| `-accurate_seek` | on | on | input-only: fails |
| `-discard` | default | default | input-only: fails |
| `-apply_cropping` | all | all | input-only: fails; not in 6.1.1 |
| `-dts_delta_threshold` | 10.0 | 10 | redundant |
| `-dts_error_threshold` | 108000.0 | 3600*30 | redundant |
| `-max_error_rate` | 0.6667 | 2/3 | redundant, and rounded |
| `-reinit_filter` | 1 | -1 (on) | input-only: fails. **Also blocks `-drop_changed 1`**: "mutually exclusive", exit 234 |
| `-drop_changed` | 0 | 0 | input-only: fails; breaks every 6.1.1 run |
| `-frame_drop_threshold` | -1.1 | **0** in source; the manual says -1.1 | same effect in the code; redundant |
| `-copytb` | -1 | -1 | redundant |
| `-print_graphs_format` | json | json when unset | breaks 6.1.1 |
| `-auto_conversion_filters` | on | on | redundant |
| `-isync` | -1 | -1 | input-only: fails |
| `-filter_buffered_frames` | 0 | 0 | breaks 6.1.1 |
| `-passlogfile` (gated) | ffmpeg2pass | ffmpeg2pass | redundant |
| `-shortest_buf_duration` (gated) | 10.0 | 10 | redundant |

Five are "on by default" booleans, so once null their checkbox does nothing useful. Recommend replacing them with the off switch: `-noautorotate`, `-noautoscale`, `-nostats`, `-noaccurate_seek`, `-noauto_conversion_filters`. All five ran with exit 0 on both versions. This changes the hash; no preset uses ffmpeg.

##### Other text to fix

- `-map` example `0:v -map 0:a?` is sent as one token and fails: "Failed to set value". Remove it.
- `-metadata` example `title="My Title"` puts the quotes in the title. Use `title=My Title`.
- `-timestamp` is deprecated: ffmpeg says to set `creation_time` metadata.
- `-target vcd` failed with a 25 fps input on both versions; `pal-vcd` worked. Say to use a prefix.

##### Worth adding (short)

`-readrate_initial_burst`, `-readrate_catchup`, `-hwaccel_output_format`, `-filter` (per stream), `-preset` and `-crf` (x264 library options), `-nostdin`. The last three ran with exit 0 on both versions.

##### dangerous / password

Marked today: none. Add: `-y` (overwrites the output; same rule as gpg `--yes` and hayabusa `--clobber`). No password fields.

##### Presets, cascades, tests

None. test_functional.py:298 looks for `ffmpegv2.json`, which doesn't exist and is skipped. 16469-16490 only use the name in fake history. README.md:366 says "ffmpeg (123 arguments)": update it if the count changes.

#### yt-dlp (148 arguments)

##### Flag diff

Checked by importing the real option parser, then by running each flag against a local file.

| Flag | Problem | Do |
|---|---|---|
| `--replace-in-metadata` | takes 3 values; the form sends 1. "requires 3 arguments", exit 2 | remove, or say Additional Flags only |
| `--print-to-file` | takes 2 values; swallows the URL. "You must provide at least one URL", exit 2 | same |
| `--merge-output-format` choice `ogg` | "invalid merge output format", exit 2 | drop `ogg`; add `avi`, `mov`. It also takes lists such as `mp4/mkv`, so a string with examples fits better |
| `--add-header` | not a real option. Works only as an abbreviation of `--add-headers` | rename |
| `--fixup` choices | `ignore` missing | optional |

Accepted but hidden from `--help`: `--playlist-start`, `--playlist-end`, `--playlist-reverse`, `--break-on-reject`, `--geo-bypass`, `--geo-bypass-country`, `--geo-bypass-ip-block`, `--force-generic-extractor`, `--no-colors`, `--referer`. Mark `deprecated`. Replacements in help: `--playlist-items`, `--xff`, `--use-extractors`, `--color`, `--add-headers`, `--break-match-filters`.

##### Defaults: all 13 to null

Every value equals the tool's own, from `parser.defaults`. Sending them still overrides the user's config file.

| Flag | Sent | Tool default | Reason |
|---|---|---|---|
| `--output` | `%(title)s [%(id)s].%(ext)s` | same | **changes what runs**: overrides `-o` in yt-dlp.conf and disables `--compat-options filename`. Both shown |
| `--output-na-placeholder` | NA | NA | redundant |
| `--playlist-start` | 1 | 1 | hidden option |
| `--concurrent-fragments` | 1 | 1 | redundant |
| `--retries` | 10 | 10 | redundant |
| `--fragment-retries` | 10 | 10 | redundant |
| `--buffer-size` | 1024 | 1024 | redundant |
| `--audio-format` (gated) | best | best | redundant |
| `--audio-quality` (gated) | 5 | 5 | redundant |
| `--fixup` | detect_or_warn | None, treated as detect_or_warn | redundant |
| `--concat-playlist` | multi_video | multi_video | redundant |
| `--sponsorblock-api` | https://sponsor.ajay.app | same | redundant |
| `--extractor-retries` | 3 | 3 | redundant |

##### Worth adding (short)

`--js-runtimes` (YouTube needs a JavaScript runtime; only deno is on by default), `--remote-components`, `--impersonate`, `--download-sections`, `--xff`, `--color`, `--use-extractors`, `--ignore-config`, `--retry-sleep`.

##### dangerous / password

- Today dangerous: `--no-check-certificates`, `--prefer-insecure`. Password: `--password`, `--video-password`.
- Add dangerous: `--exec` (runs a shell command), `--force-overwrites` (overwrites files). Judgment call: `--downloader` (runs another program).
- If added: `--netrc-cmd`, `--plugin-dirs`, `--remote-components`, `--enable-file-urls` are dangerous; `--ap-password`, `--client-certificate-password` are passwords.
- Add password: `--twofactor`.
- `--password` without `--username` exits 2: give it `depends_on: --username`. `--username` alone asks for a password and dies with EOFError under Scaffold.

##### Presets (7)

`720p_max`, `audio_flac_lossless`, `best_quality_mp4`, `extract_audio_mp3`, `playlist_archiver`, `sponsorblock_clean`, `subtitles_only`. Every key is in the schema and is sent. Every one sets `--output` itself. With null defaults each loses the same 10 redundant flags and nothing else. None relies on a default.

#### wget (71 arguments)

##### Flag diff

None to remove. Each flag was run against a local server on 1.25.0 and 1.21.4. Only `--post-data` and `--post-file` failed, because python's server answers POST with 501. The `--help` of the two versions differs only in the version line. `--cookies=on|off` and `--proxy=on|off` aren't in help as such but are accepted (OPT_BOOLEAN in main.c).

`--secure-protocol` choices `SSLv2` and `SSLv3` are refused by both builds: "Your OpenSSL version does not support option". Keep them with a note, or drop them.

Text: `--random-wait` says 0 to 2 times wait. Help says 0.5 to 1.5 times.

##### Defaults: all 3 to null

| Flag | Sent | Tool default (init.c) | Reason |
|---|---|---|---|
| `--tries` | 20 | 20 | overrides `tries` in ~/.wgetrc |
| `--read-timeout` | 900 | 900 | **changes what runs**: sent after `--timeout`, so it wins. With `--timeout=2`: 2 s without it, still waiting after 20 s with it |
| `--level` | 5 | 5 | overrides .wgetrc. `--mirror` comes later and still wins |

##### Worth adding (short)

`--user`, `--password`, `--proxy-user`, `--proxy-password`, `--adjust-extension`, `--https-only`, `--max-redirect`, `--compression`, `--accept-regex`, `--reject-regex`, `--retry-connrefused`, `--restrict-file-names`, `--no-config`, `--ca-directory`, `--method`, `--body-data`, `--body-file`. Leave out `--ask-password`: it prompts.

##### dangerous / password

- Today dangerous: `--delete-after`, `--no-check-certificate`. Password: `--http-password`.
- Add dangerous: `--execute`. It takes any .wgetrc command: `-e use_askpass=PROG` ran PROG here, and it can turn off certificate checks. The cost is that `robots=off` then asks too.
- New password fields if added: `--password`, `--proxy-password`, `--ftp-password`.

##### Presets (5)

| Preset | Effect of null defaults |
|---|---|
| `resume_download` | loses `--read-timeout=900`, `--level=5`. **Behavior changes, for the better**: its 30 s timeout works |
| `background_download`, `mirror_website` | lose all 3 flags; same result |
| `download_pdfs`, `spider_check` | lose `--tries`, `--read-timeout`; same result |

`background_download` sends `--background`: wget detaches and exits 0 at once. Not run here, so what Stop does to it is unchecked.

#### pandoc (87 arguments)

##### Flag diff

All flags are in 3.15 help. Deprecated in 3.15, each prints a warning and still works:
`--mathjax`, `--mathml`, `--webtex`, `--katex`, `--gladtex` (use `--math-method=METHOD[:URL]`, new in 3.11), plus the five already marked. Mark these five `deprecated` and add `--math-method`.

3.1.3 (Ubuntu 24.04) refuses these with "Unknown option", exit 6. Put the version in the description:

| Flag | Since |
|---|---|
| `--lof`, `--lot` | 3.5 |
| `--figure-caption-position`, `--table-caption-position` | 3.4 |
| `--syntax-highlighting` | 3.8 |

`--pdf-engine` example `groff` is refused by 3.1.3 and accepted by 3.15.

##### Defaults: all 15 to null

On 3.15, html, docx, md, rst and tex output was byte-identical with and without them. (epub and ipynb differ on every run anyway, from random ids.) On 3.1.3 every run with them fails.

| Flag | Sent = tool default | Reason |
|---|---|---|
| `--figure-caption-position` | below | **breaks every run on pandoc before 3.4** |
| `--table-caption-position` | above | same |
| `--wrap` | auto | **changes what runs**: overrides a `--defaults` file. Shown with `wrap: none`: longest line 71 with the default sent, 167 without |
| `--columns` | 72 | overrides `--defaults` the same way |
| `--tab-stop` | 4 | same |
| `--track-changes` | accept | same |
| `--eol` | native | same |
| `--dpi` | 96 | same |
| `--toc-depth` | 3 | same |
| `--email-obfuscation` | none | same |
| `--reference-location` | document | same |
| `--markdown-headings` | atx | same |
| `--epub-title-page` | true | same |
| `--split-level` | 1 | same |
| `--ipynb-output` | best | same |

Only `--wrap` was run against a defaults file. The rest is by the same rule: `--defaults` comes earlier in the array, so later flags win.

##### Worth adding (short)

`--math-method` (3.11), `--link-images` (3.3), `--variable-json` (3.7), `--typst-input` (3.10), `--chunk-template`, `--epub-subdirectory`, `--html-q-tags`, `--listings`.

##### dangerous / password

- Today dangerous: `--no-check-certificate`. No passwords.
- Add dangerous: `--filter` (runs a program), `--lua-filter` (runs code), `--pdf-engine-opt` (its own example is `-shell-escape`). Judgment call: `--pdf-engine` and `--defaults` (a defaults file can name filters).
- No bundled preset or cascade uses any of these.

##### Presets (7)

| Preset | Note |
|---|---|
| `markdown_to_html_standalone` | **broken promise**: `"--mathjax": ""` is dropped because the value is empty, so no MathJax is asked for, though its description says so |
| the other 6 | every key is sent; null defaults change nothing in the result |

Fix for the MathJax one: `--mathjax` with a full URL works on both versions but warns on 3.11 and later. `--math-method=mathjax` fails before 3.11. The preset also sets `--embed-resources`, so pandoc may fetch the script; not tested. All of them sending `--figure-caption-position` today means none of the 7 works on 3.1.3 until the defaults are null.

`markdown_to_pdf` needs `pdflatex`. It isn't here. `apt-get install --no-install-recommends texlive-latex-recommended lmodern` is 18 packages, about 56 MB (simulated, not installed).

#### openclaw (70 subcommands, 213 arguments)

##### Flag diff

Method: `openclaw SUB --FLAG value --zzbogus`. The parser names the first option it doesn't know and nothing runs. All 70 subcommands exist.

| Schema entry | Result | Do |
|---|---|---|
| `gateway --restart` | "does not recognize option" | remove; `gateway restart` is a subcommand |
| `channels list --no-usage` | same | remove |
| `cron run --force` | same | remove; `--due` is the new opposite |
| `channels add --token` | unknown alone, accepted with `--channel telegram`: the channel plugin adds it | keep, `depends_on: --channel` |
| `backup verify` | "Missing required argument archive" | add a required `ARCHIVE` positional; without it the subcommand can't work |
| global `--update` | not in help, but live: it starts a real update and ignores the chosen subcommand | remove; `update` is a subcommand |
| `onboard --auth-choice` `openai-codex` | "Unknown --auth-choice" | remove |
| same, `minimax-api`, `minimax-api-lightning` | "no longer supported. Use minimax-global-api" | replace |

Lists that are out of date:

- `--auth-choice`: 88 new values. A string with examples is easier to keep right.
- `--channel` in `channels add/remove` and `agent`: about 19 new channels. Same advice.
- `gateway --auth`: add `none`, `trusted-proxy`.
- `--daemon-runtime` and `node install --runtime`: add `standalone`.
- `agent --thinking`: add `adaptive`, `max`, `ultra`, `persistent`. `onboard --flow`: add `import`.

Meaning changed: `setup` now chats or onboards, and needs a terminal. An untouched `setup` form exits 1: "Onboarding needs an interactive TTY". The old job needs `--baseline`, which the schema lacks.

`--tailscale-reset-on-exit` (onboard, gateway) is accepted but hidden from help.

##### Defaults: all 8 to null

| Entry | Sent | Tool default | Reason |
|---|---|---|---|
| `setup --workspace` | `~/.openclaw/workspace` | the profile's own folder | **changes what runs**: with `--dev`, the dev profile gets the main profile's workspace. Shown |
| `channels login --channel` | whatsapp | auto when one is configured | **changes what runs**: it offered to install the WhatsApp plugin |
| `onboard --secret-input-mode` | plaintext | plaintext | redundant |
| `onboard --reset-scope` (gated) | config+creds+sessions | not in help as a value; `--reset` text describes the same scope | deletes data, so the user should pick it |
| `channels add --account` | default | default | redundant |
| `channels remove --account` | default | default | redundant |
| `channels logs --channel` | all | all | redundant |
| `channels logs --lines` | 200 | 200 | redundant |

##### Worth adding (short)

`setup --baseline`, `onboard --accept-risk` (required with `--non-interactive`), `doctor --fix`, `doctor --lint`, `message send --channel` and `--media`, `agent --agent` and `--model`, `plugins install --force`, `backup create --output`, `sandbox recreate --all`, `update --dry-run`.

##### dangerous / password

Marked `dangerous` today: none.

- dangerous: `onboard --reset`; `gateway --reset`, `gateway --force` (kills what holds the port); `channels remove --delete`; `reset --scope`, `reset --yes`; `uninstall --state`, `--workspace`, `--app`, `--all`, `--service`, `--yes`; `agents delete ID` and `--force`; `cron rm ID`; `plugins install SOURCE` (loads code); `secrets audit --allow-exec`, `secrets apply --allow-exec` (run provider commands); `dns setup --apply` (sudo, restarts a service). `reset` with no flags is interactive.
- password: every field that holds a token or a password. Check each one: they aren't all typed that way today.

##### Tests

Section 197 (test_functional.py:25893) uses the first subcommand with a non-positional string, boolean or integer. That is `setup --wizard` today (`--workspace` is a directory, so it's skipped). It passes with the plan above if `setup` stays first and `--wizard` stays a plain boolean. If `--baseline` goes in front it becomes the tested flag, which is also fine. Don't put a flag with `depends_on` first in `setup`: it would be disabled and the round trip fails.

#### Tests that constrain all five

| Where | Rule |
|---|---|
| test_functional.py:3153 (32i), 33983 (238i) | every bundled schema validates |
| test_functional.py:25766 (195h) | a preset hash must match unless it is `00000000` |
| test_functional.py:27535 (202J), test_preset_validation.py:284 | every preset key must exist in the schema with the right type. A renamed or removed flag used by a preset fails here |
| test_functional.py:27855 (204) | no string value that looks like a list |
| test_functional.py:39146 (286) | a cascade step fed a file has no recursion option |
| test_functional.py:39185 (287) | only presets with `_tool`. These 19 have none. Adding `_tool` makes their descriptions subject to it |
| test_functional.py:24990 (188d) | both cascade files must exist |

No test asserts a default value of these five schemas. 
Presets are copied into a user's folder once and never overwritten. A fixed preset reaches new users only.

#### Cascades: the before picture

Setup (own home, config and working folder):

```
D=<new dir>; mkdir -p $D/{tree,home,cfg,cwd}
(cd <repo> && git archive HEAD | tar x -C $D/tree)
export QT_QPA_PLATFORM=offscreen PYTHONUTF8=1 HOME=$D/home XDG_CONFIG_HOME=$D/cfg; cd $D/cwd
PY=<venv>/bin/python; C=$D/tree/scaffold_data/default_cascades
```

**pandoc**: variable `INPUT`. `$PY $D/tree/scaffold.py --run-cascade $C/cascade_pandoc_dual_output.json --dry-run --var INPUT=in.md`, exit 0:

```
[dry run] step 1 (pandoc): pandoc --from=markdown --to=pdf --output=output.pdf --tab-stop=4 --track-changes=accept --standalone --variable=geometry:margin=1in --eol=native --dpi=96 --wrap=auto --columns=72 --toc --toc-depth=3 --email-obfuscation=none --reference-location=document --markdown-headings=atx --figure-caption-position=below --table-caption-position=above --number-sections --epub-title-page=true --split-level=1 --ipynb-output=best in.md
[dry run] step 2 (pandoc): pandoc --from=markdown --to=docx --output=output.docx --tab-stop=4 --track-changes=accept --standalone --eol=native --dpi=96 --wrap=auto --columns=72 --toc --toc-depth=3 --email-obfuscation=none --reference-location=document --markdown-headings=atx --figure-caption-position=below --table-caption-position=above --epub-title-page=true --split-level=1 --ipynb-output=best in.md
[dry run] Dry run complete: 2 step(s) shown, nothing was run
```

**playlist**: variable `URL`. `$PY $D/tree/scaffold.py --run-cascade $C/cascade_archive_playlist.json --dry-run --var URL=http://127.0.0.1:8931/feed.xml`, exit 0:

```
[dry run] step 1 (yt-dlp): yt-dlp --output '%(playlist)s/%(playlist_index)03d - %(title)s.%(ext)s' --output-na-placeholder NA --no-overwrites --playlist-start 1 --yes-playlist --download-archive archive.txt --concurrent-fragments 1 --retries 10 --fragment-retries 10 --buffer-size 1024 --embed-thumbnail --embed-metadata --fixup detect_or_warn --ignore-errors --concat-playlist multi_video --sponsorblock-api https://sponsor.ajay.app --extractor-retries 3 http://127.0.0.1:8931/feed.xml
[dry run] step 2 (yt-dlp): yt-dlp --output %(title)s.%(ext)s --output-na-placeholder NA --playlist-start 1 --concurrent-fragments 1 --retries 10 --fragment-retries 10 --buffer-size 1024 --extract-audio --audio-format mp3 --audio-quality 0 --embed-thumbnail --embed-metadata --fixup detect_or_warn --concat-playlist multi_video --sponsorblock-api https://sponsor.ajay.app --extractor-retries 3 http://127.0.0.1:8931/feed.xml
[dry run] Dry run complete: 2 step(s) shown, nothing was run
```

- Without the variable: `scaffold: missing required cascade variables: INPUT` (or `URL`), exit 1.
- A dry run doesn't need the tool on PATH: yt-dlp wasn't on it.
- Real pandoc run: exit 2, "'pdflatex' not found", step 1 exited 47, so step 2 never ran.
- Real playlist run against a local RSS feed: exit 0, with `My List/001 - One.mp4`, `002 - Two.mp4`, `One.mp3`, `Two.mp3`, `archive.txt`.
- Marking a flag these presets use as dangerous would stop the cascade without `--allow-dangerous`. None of the flags proposed above is used by them.

Expected after: the same lines minus the default flags.

#### One simple job per tool

Fixtures: make them with plain ffmpeg, outside Scaffold. A lavfi job **can't** be built by the form: `-f lavfi` lands after `-i`, so ffmpeg looks for a file named `testsrc=...` (exit 254), before and after the fix.

```
ffmpeg -y -f lavfi -i testsrc=d=2:s=320x240:r=25 -f lavfi -i sine=d=2 -shortest in.mp4
ffmpeg -y -f lavfi -i sine=d=2 in.wav
python -m http.server 8931 --bind 127.0.0.1    # serving clip.mp4 (a copy of in.mp4) and file.bin
```

| Tool | Fields | Today | With null defaults | Check |
|---|---|---|---|---|
| ffmpeg | `-i=in.wav`, `OUTPUT=out.mp3` | **fails**, no file, 9.1 and 6.1.1 | works on both | ffprobe: mp3, about 2.04 s |
| ffmpeg | `-i=in.mp4`, `OUTPUT=o.mp4` | **fails** | works on both | h264 320x240, 50 frames, plus aac |
| ffmpeg, order | add `-stream_loop=1` or `-hwaccel=none` | fails | fails until reordered | output exists |
| pandoc | `INPUT=in.md`, `--output=o.html` and `o.docx`, `--standalone` | 3.15 works; **3.1.3 fails** | works on both | title and heading in the file |
| wget | `URL=http://127.0.0.1:8931/file.bin`, `--output-document=got.bin` | works | works | `cmp` with the source |
| yt-dlp | `URL=http://127.0.0.1:8931/clip.mp4` | works | works | `clip [clip].mp4`, same md5 as the source |
| yt-dlp | add `--extract-audio`, `--audio-format=mp3` | works | works, same md5 | ffprobe: mp3 |
| openclaw | `setup` with a new `--baseline`, HOME set to an empty folder | flag not in the schema; plain `setup` exits 1 | `openclaw setup --baseline` exits 0 when run directly | `$HOME/.openclaw/openclaw.json` exists |

openclaw fallback if `--baseline` isn't added: `--version` prints `OpenClaw 2026.12.18 (1cb8445)`, exit 0.

#### Traps

- ffmpeg with an existing output and no `-y`: Scaffold gives it an empty stdin, so it writes nothing. 9.1 exits 239, **6.1.1 exits 0**. Delete the output before each test.
- The playlist fixture needs two different file names. yt-dlp takes the id from the name, and `--download-archive` skips a repeat.
- openclaw: use an empty HOME, and never run `--update` as a flag test. It starts a real update.
- openclaw writes to `~/.openclaw` even for `status`.
- wget on this machine is a wrapper. Use `/usr/bin/wget` or the 1.25.0 build for flag proof.
- pandoc and wget use `equals` separators for most fields. Keep that for new ones. Pandoc optional values (`--mathjax[=URL]`) need `=`, and Scaffold can't send the bare form from a string field.

#### Unchecked or unreachable

- Refused by the network proxy (403), not worked around: ffmpeg.org, pandoc.org, www.gnu.org, ftp.gnu.org, git.savannah.gnu.org, docs.openclaw.ai, api.github.com, github.com web pages, www.youtube.com.
- So no YouTube job was run. SponsorBlock, thumbnails, subtitles and format merging were only checked as accepted flags.
- ffmpeg hardware options (`-init_hw_device`, `-filter_hw_device`, `-hwaccel` values other than `none` and `auto`): no hardware. Recognised, not proven.
- ffmpeg `-pre` and `-sdp_file`: recognised, but the sample jobs didn't fit them. `-attach` works only with a mimetype tag: `-metadata:s:t mimetype=...`.
- PDF output: no LaTeX here, so it was never produced.
- openclaw: flags were checked at the parser, not by doing the work. No gateway, channel or model was set up.
- Windows and macOS: not checked.

## B3. ssh, scp, rsync, tar, find, git, ncat, ping, aircrack-ng, airodump-ng

Status: ready. After B1, beside B2. Checked on `fd2c97e` against the tools and versions listed under "Tools".

**Goal.** Every flag in these ten schemas is one the tool accepts as the form sends it, an empty form sends only the program (and subcommand), and what deletes data, turns off a check or runs a program is marked `dangerous`.

**Files you own.** `scaffold_data/tools/{ssh,scp,rsync,tar,find,git,ncat,ping,aircrack-ng,airodump-ng}.json` and `scaffold_data/default_presets/{ssh,scp,rsync,tar,find,ncat}/*.json`. git, ping and the aircrack tools have no presets.

**Corrections to the brief**

- A changed schema does not always change its hash. `schema_hash` (`scaffold.py:1063`) reads only flag names. Changing a default, a type, a short flag or `dangerous` leaves it alone. Here it changes for find, git and aircrack-ng.
- All bundled presets of these tools carry `"_schema_hash": "00000000"`, which means "don't check". `check_data.py` accepts that, so there is no hash work. Leave the placeholder.
- airodump-ng has six defaults to null, not five.
- git has no clean or reset subcommand, so there is nothing to mark there.

**Biggest finds**

- find: a start folder plus any test fails with `paths must precede expression`, because Scaffold puts positionals last. `-exec`, `-execdir`, `-ok` and `-not` fail every time.
- git: a global `--verbose` doesn't exist (`unknown option`). The commit default `--cleanup=strip` makes `git commit -m "#123 fix"` abort with an empty message.
- airodump-ng's default `--min-power -120` isn't in the option table of the 1.7 release, so an untouched form should fail there.
- aircrack-ng's `--combine` never works, and the required input file blocks `-R`, `-S`, `-u` and `--simd-list`.
- rsync's `--port 873` changes nothing over ssh. Set it to null anyway: it can matter for a daemon.

**Steps**

1. Null every default in the tables below: rsync 3, git 2, aircrack-ng 2, airodump-ng 6. ssh, scp, tar, find, ncat and ping have none. Put the tool's own default in the description.
2. Fix or remove the rejected flags.
3. Rework find as described under "find".
4. Add the `dangerous` marks and make ncat's `--proxy-auth` a `password`.
5. Name the version checked in each description, both 1.7 and the Ubuntu snapshot for the aircrack tools.
6. Add missing flags only if they matter. Start with find `-regextype`, scp `-3`, tar `--force-local` and ncat `-z`.

**Shared behaviour you rely on**

- `ToolForm.build_command` (`scaffold.py:3251`): flags in schema order, then positionals, then Additional Flags.
- Scaffold recognises a dangerous flag in Additional Flags only if the schema has it.
- The bundled cascades name variables by flag: `DESTINATION` (ssh, ping), `SOURCE` and `TARGET` (scp), `HOST` (ncat), `FILES` (tar). Don't rename them. They also need the presets `ncat/port_check`, `scp/download_file` and `tar/create_tar_gz`.
- B1's new check in `check_data.py`: no default inside a home folder. None of these has one.

**Shared behaviour you change.** New `dangerous` marks make Scaffold ask, and make a headless cascade stop without `--allow-dangerous`. No step of a bundled cascade uses one of them. A2 reads these marks for grouped short flags, see "Short flags".

**Design choices**

- find's start folder. Turn `-P` into a folder field, first in the schema: `find -P /var/log -name '*.log'` (picked: `-P` is find's default mode, a path may follow it, and no app change is needed). Or teach Scaffold positionals that go first, which is a `scaffold.py` task of its own. A user's own preset with `PATH` then gets the "some fields may not have loaded" warning.
- ssh and scp `-o`: leave it unmarked (picked), because it also carries harmless options such as `ServerAliveInterval`. Add two separate fields for `StrictHostKeyChecking` and `ProxyCommand` and mark those. Or mark `-o` itself: safer, but it asks every time.
- rsync `--rsh`: leave it unmarked (picked), with a sentence in the description. Its usual value is `ssh`, and the preset `rsync_remote_ssh_push` would start asking.

**Out of scope.** `scaffold.py`, the cascade files, tests, `CHANGELOG.md`. New git subcommands.

**Done when**

- Each empty form is only the program (and subcommand).
- The real tool accepts each changed or added flag, shown by running it. The aircrack tools are checked against man page and source, and ping against Microsoft's page only.
- `ping.json` still says it describes Windows ping.
- The four cascades under "Cascades" print the same dry run as before.
- All six suites, `check_repo.py`, `check_data.py` and both ruff commands pass.

**Tests.** No new test file: `tests/test_functional.py` belongs to lane A. `check_data.py`, the dry runs and an uncommitted loop over the empty forms are the proof. The tests that already load git and ping are listed below and must pass unchanged. A trial of most of these edits passed functional, smoke, security and preset validation.

**Risk.** Medium. rsync, tar and find can delete. Try those flags only inside a new temp folder.

### Details

#### Tools: install, versions, sources

Nothing here was installed system-wide. The packages were unpacked into a folder of their own, because this image drops man pages at install time (`/etc/dpkg/dpkg.cfg.d/excludes` has `path-exclude=/usr/share/man/*`). **So `apt install` gives you the tool but no man page.** `man` itself is a stub. This works:

```
cd <new dir> && apt-get download openssh-client rsync tar findutils git-man ncat iputils-ping aircrack-ng mandoc libpopt0 libpcap0.8t64 libhwloc15
for d in *.deb; do dpkg-deb -x "$d" <root>; done
zcat <root>/usr/share/man/man1/rsync.1.gz | mandoc -T utf8 | sed 's/.\x08//g'
```

| Tool | Tested version | Install | Upstream now | Check against |
|---|---|---|---|---|
| ssh, scp | OpenSSH 9.6p1 | `apt-get install openssh-client` (candidate exists; ran unpacked) | 10.6p2 (`version.h`, git tag) | Run 9.6p1. Option letters also compared with upstream `ssh.c` and `scp.c`: all schema letters still there |
| rsync | 3.2.8 | `apt-get install rsync` (same) | 3.5.2 (git tag); master is 4.0.0 unreleased | Run 3.2.8. Every schema long option is in upstream master `options.c` |
| tar | GNU tar 1.35 | already there | 1.35 in Ubuntu's newest pool; gnu.org blocked | 1.35 |
| find | findutils 4.9.0 | already there | unreachable (gnu.org blocked, Ubuntu pool listing 403) | 4.9.0 |
| git | 2.43.0 | already there | newest tag seen: v2.98.0 (master `GIT-VERSION-GEN` agrees) | Run 2.43.0. Upstream `git.c` still has no global `--verbose` |
| ncat | 7.94SVN | `apt-get install ncat` (same) | 7.993 in `nmap.h`; newest tag 7.992 | Run 7.94. Every schema long option is in master `ncat_main.c` |
| ping | Windows ping.exe | cannot run here | n/a | Microsoft's page source on GitHub (below) |
| aircrack-ng, airodump-ng | 1.7+git20230807 | `apt-get install aircrack-ng` (same) | 1.7 is the newest tag | Both the package and the 1.7 tag. They differ |

Source files that were reachable:

```
curl -sSO https://raw.githubusercontent.com/aircrack-ng/aircrack-ng/1.7/src/airodump-ng/airodump-ng.c
curl -sSO https://raw.githubusercontent.com/aircrack-ng/aircrack-ng/1.7/src/aircrack-ng/aircrack-ng.c
curl -sSO https://raw.githubusercontent.com/RsyncProject/rsync/master/options.c
curl -sSO https://raw.githubusercontent.com/openssh/openssh-portable/master/ssh.c
curl -sSO https://raw.githubusercontent.com/nmap/nmap/master/ncat/ncat_main.c
curl -sSO https://raw.githubusercontent.com/MicrosoftDocs/windowsserverdocs/main/WindowsServerDocs/administration/windows-commands/ping.md
```

Blocked by the proxy (403): ftp.gnu.org, ftpmirror.gnu.org, git.savannah.gnu.org, deb.debian.org, learn.microsoft.com, download.samba.org, www.kernel.org, cdn.openbsd.org, nmap.org.

aircrack-ng loads its crypto plugin from a fixed path in `/usr/lib`. Unpacked, it doesn't find it. A normal apt install does not need this.

##### Which tar to test with

`/usr/local/bin/tar` is a short shell wrapper from this cloud image. It runs `/usr/bin/tar "$@"` with a preload library, `links-stay-inside.so`. On extraction, a link that could point outside the target folder is saved as a plain file. All arguments pass through unchanged.

**Test with plain `tar`, the wrapper.** It is the same 1.35 binary and takes the same flags. Of the 82 flag checks, none was rejected as unknown through the wrapper. It is a safety guard, so there is no reason to go around it: no change in this spec depends on extracting a link that leaves the folder. If a test ever seems to, ask first.

#### Cascades: what they print today

Use a copy of the tree. In a source checkout Scaffold writes its `cascades/` and `presets/` folders next to `scaffold.py`.

```
W=<new dir>; mkdir -p $W/tree $W/home $W/cwd
git archive HEAD | tar x -C $W/tree
cd $W/cwd
env HOME=$W/home XDG_CONFIG_HOME=$W/home/cfg XDG_DATA_HOME=$W/home/data \
  QT_QPA_PLATFORM=offscreen PYTHONUTF8=1 python $W/tree/scaffold.py \
  --run-cascade $W/tree/scaffold_data/default_cascades/cascade_ssh_scp.json --dry-run \
  --var DESTINATION=user@host.example --var SOURCE=user@host.example:/tmp/f --var TARGET=./dl
```

A `--var` name is the variable's flag. The tools need not be installed for a dry run. All four exit 0.

| Cascade | Variables | Printed |
|---|---|---|
| cascade_ssh_scp | as above | `[dry run] step 1 (ssh): ssh user@host.example`<br>`[dry run] step 2 (scp): scp -p -C user@host.example:/tmp/f ./dl`<br>`[dry run] Dry run complete: 2 step(s) shown, nothing was run` |
| ping_then_nmap | `--var DESTINATION=127.0.0.1 --var TARGET=127.0.0.1` | `[dry run] step 1 (ping): ping 127.0.0.1`<br>`[dry run] step 2 (nmap): nmap 127.0.0.1`<br>`[dry run] Dry run complete: 2 step(s) shown, nothing was run` |
| cascade_nmap_ncat | `--var TARGET=127.0.0.1 --var HOST=127.0.0.1` | `[dry run] step 1 (nmap): nmap 127.0.0.1`<br>`[dry run] step 2 (ncat): ncat --wait 3 --send-only --verbose 127.0.0.1`<br>`[dry run] Dry run complete: 2 step(s) shown, nothing was run` |
| security_evidence_preservation | `--var FILE=/tmp/ev --var FILES=/tmp/ev --var --recipient=age1exampleexampleexample` | `[dry run] step 1 (rhash): rhash --sha256 --simple --path-separator=/ --output=evidence.sha256 --recursive /tmp/ev`<br>`[dry run] step 2 (tar): tar --create --file archive.tar.gz --gzip --verbose /tmp/ev`<br>`[dry run] step 3 (age): age --encrypt --recipient age1exampleexampleexample --output archive.tar.gz.age archive.tar.gz`<br>`[dry run] step 4 (openssl): openssl dgst -sha256 -r archive.tar.gz.age`<br>`[dry run] Dry run complete: 4 step(s) shown, nothing was run` |

No other bundled cascade uses these ten tools. None of these steps uses an argument that should become dangerous, so none will start to need `--allow-dangerous`.

What the cascades rely on: positionals named `DESTINATION` (ssh, ping), `SOURCE` and `TARGET` (scp), `HOST` (ncat), `FILES` (tar). Do not rename them. They also need the presets `ncat/port_check`, `scp/download_file` and `tar/create_tar_gz`.

Existing cascade weaknesses, not part of this job:
- `cascade_nmap_ncat` never sets a port, so ncat connects to its default, 31337.
- `ping_then_nmap` never reaches nmap on Linux or macOS, where ping without `-c` runs forever. On Windows it stops after 4.

#### Tests

##### Tests that load these schemas and must pass unchanged

All in `tests/test_functional.py` unless named. They load `scaffold_data/tools/ping.json` or `git.json`.

| Section (line) | Needs |
|---|---|
| widget types (298) | git and ping load. Types come from nmap, curl, git, ping and ffmpegv2 together |
| 3b (520 to 565); smoke 3 (`test_smoke.py` 246 to 290) | **ping**: a positional that is `required`; the first argument whose flag is `-c` or `-n` must be the count (`-n`, integer or string). So **`-n` must stay before `-c` in ping.json**. Runs `ping -n 1 127.0.0.1` against `tests/fake_ping` |
| 3c (624) | ping reloads |
| 7 (771 to 796) | **git**: has subcommands, at least two; the selected name is a token in the command |
| 9 (828) | git and ping load |
| 29h (2894 to 2907) | ping's `tool` is `ping`; settings key `timeout/ping`; no saved timeout |
| 187j, 33, 34, 35, 54 (3391, 3474, 3554, 3869, 6244) | ping loads; presets are written straight into its folder |
| 39 (4596 to 4685) | ping: required positional; first `-c`/`-n` is the count; `setValue(minimum())` means unset. With no count the fake ping runs about 3 s, long enough to press Stop |
| 41, 101d (4752, 12248) | ping: required positional |
| 42, 43, 44 (4792, 4880, 4909) | ping loads |
| 48m, 48n (5435 to 5446) | **git's first subcommand is one word** and is one token |
| 88c (10258, 10379 to 10415) | ping loads; nmap's value must not show up in its command |
| 101b3, 103b (12158, 12466 to 12503) | `tools/ping.json` resolves; `DESTINATION` variable |
| 222, 223, 225, 226, 229, 230, 231, 232, 271 (32164 to 32611, 37983) | ping loads; 225 uses `"_tool": "ping"` |
| 237g1 to g4 (33788 to 33824) | `presets/ncat/port_check.json` and `chat_server.json` exist; ncat has `HOST` |
| 254c (35993) | `--validate-schema ping.json` prints `Valid: ping` |

So for git: keep two or more subcommands, `clone` first. No test looks at git's `--verbose`, `--origin` or `--cleanup`. For ping: keep `tool` = `ping`, `-n` as an integer ahead of `-c`, no default on `-n`, `DESTINATION` positional and required. Keep the "Windows ping.exe" description and its last sentence.

##### Tests that check every bundled schema, preset or cascade

- Validation: functional 32i (3154), 238i (33983), security 3bb (`test_security.py` 778).
- Presets against schemas: functional 202J (27535), 204 (27860), `test_preset_validation.py` 30 and 31 (289). They reject unknown keys and wrong types. **A flag used in a preset cannot be renamed or change type without editing the preset.**
- Preset hashes: functional 195h (25770). `00000000` is skipped.
- Cascades: 175 (21746), 188d (24990), 286a (39153), 289 (39325). 286a: a step fed a "file" variable may not have a preset key containing `recursive`. `scp/download_file` has none; keep it so.
- Field names in preset text: 287a (39207). It needs `_tool` in the preset. None of these 31 has it, so they are skipped. If you add `_tool`, their text gets checked.
- Security 3ag (`test_security.py` 560) only checks that the name `airodump-ng` is allowed.
- `ssh`, `scp`, `rsync`, `tar`, `find`, `aircrack-ng`: no test asserts a specific value.

#### Per schema

"Rejected" means the real tool refused the flag. Every flag and short flag was run one at a time, except ping's and rsync's `--daemon`, which was run by hand.

##### ssh

- **Rejected:** none. 35 flags tried with `ssh -G`.
- **Non-null defaults:** none. Empty form: `ssh`.
- **Dangerous today:** none. **Password today:** none, none needed.
- **To change:**
  - `-o` can switch off host key checks or run a command. Shown: `ssh -oProxyCommand='touch PWNED; false' h true` created the file. Its examples now offer `StrictHostKeyChecking=no` and `UserKnownHostsFile=/dev/null`. Remove both from the examples.
  - Add two fields that can be marked by themselves: `-oStrictHostKeyChecking` (enum `yes`, `accept-new`, `ask`, `no`, separator `equals`, tool default `ask`) and `-oProxyCommand` (string, `equals`). Mark both `dangerous`. This form validates in Scaffold, ssh accepts it, and the danger question names it.
  - **Design choice:** mark `-o` itself dangerous or not. Picked: not. It would ask for harmless options too, such as the `keep_alive` preset's `ServerAliveInterval=60`. The cost: `-o StrictHostKeyChecking=no` typed in `-o` or in Additional Flags is not caught. Say so in its description.
  - `-F`: a config file can run commands (`Match exec` was run). Say so in the description.
- **Missing, worth adding:** `-E` log file, `-B` bind interface, `-W` host:port. `-I` loads a PKCS#11 library: `dangerous` if added. `-K`, `-k`, `-P tag` are optional.
- **Presets (5):** all `00000000`. None relies on a default. Commands do not change.
- **Traps:** `-s` needs a COMMAND, and `-f` needs a COMMAND or `-N`. Scaffold gives the tool no terminal, so password logins fail (CHANGELOG 2.17.1). `-O` is a string with five known values and could be an enum.

##### scp

- **Rejected:** none. `-s` is accepted but is not in the man page. In 9.6 it selects SFTP, already the default. In upstream master it is "Ignored". Keep it and mark it `deprecated`, or drop it.
- **Non-null defaults:** none. Empty form: `scp`.
- **Dangerous today:** none.
- **Mark dangerous:** `-S` (runs the program you name; shown with a small script) and `-T` (man: disables the check that stops a server "sending unexpected or unwanted files"). Neither is used in a preset.
- `-o`: same treatment as ssh. The examples offer the same two unsafe values. `-F`: same note.
- **Missing:** `-3` (route remote to remote through this machine), `-R`, `-A`, `-D`, `-X`. `-D` runs a local program: `dangerous` if added.
- **Presets (4):** all `00000000`. Commands do not change.
- **Traps:** scp overwrites the target without asking. SOURCE is one field, so one source only.

##### rsync

- **Rejected:** none. `--log-format` is not in the man page but works, and upstream marks it DEPRECATED, as the schema does.
- `_coverage` says "full". It is not. Change it to partial.

| Default today | Tool default | Verdict |
|---|---|---|
| `--port` 873 | 0 inside rsync, meaning "873 when a daemon is used" | **null** |
| `--modify-window` 0 | 0 | **null** |
| `--timeout` 0 | 0, no timeout | **null** |

Evidence:
- **Over ssh, `--port 873` changes nothing.** With a fake remote shell both runs sent `rsync --server -logDtpre.iLsfxCIvu . <path>`. For `host:path`, `check_for_hostspec()` in main.c resets the port.
- A port in an `rsync://host:18731/` URL also wins over `--port 873`. Tested against a local daemon.
- `--port` does matter for `host::module` through `--rsh`: the remote-shell program sees `RSYNC_PORT=873` instead of `0`. The man page says scripts use this to tell a default port from a chosen one.
- In daemon mode `--port` overrides `port =` in the config file. Tested with 18732 against a config that said 18731.
- `--modify-window 0` **is** passed on: the remote command gains `--modify-window=0`. The man page suggests setting this option in `~/.popt` for nanosecond compares; a 0 on the command line would probably undo that (not tested).
- Daemon mode is broken today: `rsync: --modify-window: unknown option (in daemon mode)`. SRC and DEST are required as well.

**Dangerous today:** `--inplace`, `--append`, `--append-verify`, `--remove-source-files`, `--delete`, `--delete-before`, `--delete-during`, `--delete-delay`, `--delete-after`, `--delete-excluded`, `--delete-missing-args`, `--ignore-errors`, `--force`. Keep all. Tested in temp folders:
- Each `--delete-WHEN` flag deletes without `--delete` on the command line. All of them, `--delete` too, need `-r` or `-d`.
- `--delete-excluded` removes excluded files too. `--delete` with an exclude keeps them.
- `--ignore-errors` alone deleted nothing. Marking it is still right, as it removes a brake.
- `--max-delete=0` with `--delete` deletes nothing and exits 25.

**To mark:** `--rsync-path` (the remote shell runs it, so it can be any command).
**Design choice:** `--rsh` / `-e` also runs a program, but its usual value is `ssh`, and the preset `rsync_remote_ssh_push` sets it. Picked: leave it unmarked, with a sentence in the description. If you mark it, that preset asks, and `-avze ssh` in Additional Flags asks after A2.

**Missing, worth adding:** `--mkpath`, `--compress-choice`, `--atimes` (`-U`), `--crtimes` (`-N`), `--copy-devices`, `--stop-after`, `--fsync`, `--stderr`, `--secluded-args` (the current name for `--protect-args`; the old name still works). If added, mark `--write-devices`, `--trust-sender` and `--insecure-links` dangerous. `--insecure-links` and `--confine-root` are in Ubuntu's 3.2.8 but not in upstream 3.4.4.

**Presets (6):** all `00000000`. All six lose ` --modify-window 0`, ` --port 873` and ` --timeout 0`. The transfer is the same. None needs the values back. Three ask today: mirror preview, incremental snapshot, move files. Mirror preview asks although it has `--dry-run`.

**Traps:** `--delete-*` depend on `--delete`, so `--delete` must be ticked first; that is fine. `--partial-dir` and `--backup-dir` have similar parents. `--help` and `--version` cannot run, because SRC and DEST are required; drop them, as was done for nmap. SRC with `--list-only` needs no DEST, yet DEST is required. A trailing slash on SRC changes the result.

##### tar

- **Rejected:** none of 82. `--zstd`, `--compress`, `--lzip` and `--lzop` need helper programs that are not installed here; tar accepted the flags and then failed to start the helper.
- **Non-null defaults:** none. Empty form: `tar`.
- **Dangerous today:** `--delete`, `--overwrite`, `--unlink-first` (`-U`), `--remove-files`. Keep all.
- **Mark dangerous:** `--use-compress-program` (`-I`). It ran `sh -c "echo RAN >&2; cat"`.
- **Not in the schema:** `--checkpoint-action`, `--to-command`, `--absolute-names` (`-P`), `--recursive-unlink`, `--info-script`, `--new-volume-script`, `--rmt-command`, `--rsh-command`. The first two were shown running a command. Leave them out, or add them as `dangerous`. Adding them has one benefit: Scaffold then also catches them in Additional Flags, which it cannot do for a flag the schema lacks.
- Worth adding: `--force-local`, `--exclude-vcs`, `--transform`, `--one-top-level`, `--numeric-owner`, `--to-stdout` (`-O`), `--acls`, `--xattrs`, `--sort`.

Behaviour seen when `s/a` exists and is hard-linked elsewhere:

| Option | Result |
|---|---|
| none | replaces the file; the other link keeps the old text. **Plain extract already overwrites** |
| `--overwrite` | writes into the file, so the other link changes too |
| `-U` | replaces files; exits 2 with "Cannot unlink: Directory not empty" when the archive holds a folder that exists |
| `--keep-old-files` | keeps the file, exit 2 |
| `--skip-old-files` | keeps the file, exit 0 |

- The `--overwrite` description suggests extraction is safe without it. Fix that.
- **Presets (5):** all `00000000`. Commands do not change.
- **Traps:**
  - `--interactive` (`-w`) gets no answers under Scaffold. With `-c` it writes an **empty archive and exits 0**. Remove it, or deprecate it with that reason.
  - A colon in the archive name means a remote host: `tar -c -f b-12:00.tar s` says "Cannot connect to b-12". `--force-local` fixes it.
  - `--append`, `--update`, `--delete` and `--verify` fail on compressed archives.
  - Lines starting with `-` in a `--files-from` file are read as options. `--checkpoint-action` was refused there, so this did not run a command, but a file name that starts with `-` fails.
  - The evidence cascade tells users tar is built into Windows and macOS. That is bsdtar, not GNU tar. Its preset uses only `--create --file --gzip --verbose`. Keep it to those. bsdtar was not tested here.

##### find

- **Fail every time as the form sends them:**

| Flag | Error (find 4.9.0) | Why |
|---|---|---|
| PATH with any test | `find: paths must precede expression: 't'` | positional goes last |
| `-exec`, `-execdir`, `-ok` | `find: missing argument to '-exec'` | the value is sent as one word: `-exec 'chmod 644 {} \;'` |
| `-not` | `expected an expression after '-not'` | sent after all the tests |
| `-L`, `-P` after a test | `unknown predicate '-L'` | must come first |

- **No error but no effect:** `-daystart` only affects tests after it, and the form sends it last. `find t -type f -mtime 0 -daystart` still matched a file from yesterday at 23:50. With `-daystart` first it did not.
- `-regex` examples do not match. `.*\.(jpg|png|gif)$` needs `-regextype posix-extended`, placed before `-regex`. The schema has no `-regextype`.
- **Non-null defaults:** none. Empty form: `find`.
- **Dangerous today:** `-delete`. Keep. Tested: `find t -delete -type f` removes the whole tree. The form sends `-delete` after the tests, which is right. Keep it last.

**Fix that needs no change in scaffold.py (tried, works):**
1. Remove the `PATH` positional. Turn `-P` into the start folder: type `directory`, separator `space`, first in the list. `-P` is find's default mode and a path may follow it. Command: `find -P /var/log -name '*.log'`.
2. Turn `-L` into the same kind of field, "follow links". Put both in one group.
3. Order after that: `-maxdepth`, `-mindepth`, `-mount`, `-depth`, `-daystart`, `-regextype` (new), tests, `-print` and similar, `-delete`.
4. Remove `-not`. It cannot work as a tick box.
5. `-exec`, `-execdir`, `-ok`: keep them in the schema, mark them `dangerous`, and set `deprecated` to "type it in Additional Flags". Additional Flags are split into words, so `-exec rm {} \;` works there. Keeping the entries matters: Scaffold recognises a dangerous flag in Additional Flags only if the schema has it. Today `-exec rm {} \;` there raises no question. In the trial it did.
   `-ok` can go entirely: with no stdin it answers no to everything.

The trial form gave `find -P /var/log -daystart -name '*.log' -mtime +30 -delete -exec rm '{}' ';'` and named both dangerous flags. The other route is an app feature for leading positionals. That is a bigger job.

- **Cost:** the schema hash changes (`e3cbc9e7` to a new value), and a user's saved preset with `PATH` gets the "some fields may not have loaded" warning.
- **Missing:** `-regextype`, `-prune`, `-newermt`, `-printf`. `-o` and grouping cannot be expressed in a form. `-fprintf`, `-fprint`, `-fprint0`, `-fls` overwrite the file you name (shown). `-okdir` runs commands. Mark them `dangerous` if added. `_coverage` already says `-fprintf` is left out.
- **Presets (6):** all `00000000`. None sets PATH, so all search the folder Scaffold runs in. Commands do not change. `delete_ds_store` asks today and deletes from that folder.

##### git

- **Rejected:** global `--verbose` (`-v`). Remove it. Everything else in clone, commit, log and push was accepted. `--gpg-sign` failed only for lack of a key, and `--push-option` only because the test server does not support it.

| Default today | Tool default | Verdict |
|---|---|---|
| clone `--origin origin` | `origin`, or `clone.defaultRemoteName` | **null.** With that setting at `up`, plain clone made remote `up`; with the flag, `origin` |
| commit `--cleanup=strip` | `whitespace` when the message is not edited, `strip` when it is; or `commit.cleanup` | **null.** It drops lines that start with `#`. A message such as `#123 fix` is lost |

- Empty forms today: `git clone --origin origin`, `git commit --cleanup=strip`, `git log`, `git push`.
- **Dangerous today:** none. **Mark:** push `--force` (`-f`), `--force-with-lease`, `--delete` (`-d`), `--prune` (shown deleting a remote branch), and `--no-verify` on both push and commit (commit short `-n`): it skips the hooks, which often hold the secret scan.
- `--amend` rewrites the last commit. Leave it unmarked and say it in the description.
- **There is no `clean`, `reset`, `checkout`, `restore`, `stash` or `branch` subcommand.** The brief mentions clean and reset, but there is nothing to mark. If you add them, `reset --hard`, `clean -f`/`-x`/`-d`, `checkout -f`, `branch -D` and `stash drop`/`clear` need marking.
- **Missing:** global `-c name=value`, which can run commands (`core.sshCommand`, `core.fsmonitor`): `dangerous` if added. push `--mirror` deletes remote refs: `dangerous` if added. clone `--upload-pack` and `--template` can run code: same. clone `--quiet`, `--no-single-branch`; push `--force-if-includes`; commit `--file`; log `--skip`, `--show-signature`.
- **Presets:** none. The hash still changes when `--verbose` goes.
- **Traps:** push `--all` and `--tags` cannot be combined, and `--all` cannot take a refspec; both are separate tick boxes now. push `--delete` needs a refspec. commit without `-m` cannot open an editor under Scaffold. `-n` means no-checkout (clone), no-verify (commit), max-count (log) and dry-run (push), so A2 must look only at the selected subcommand. REFSPEC and PATH hold one value.

##### ncat

- **Rejected:** none. Refusals such as "`--keep-open` with connect" are about combinations. `--sctp` was refused by this kernel, not by ncat.
- **Non-null defaults:** none. Empty form: `ncat`.
- **Dangerous today:** none. **Mark:** `--exec` (`-e`), `--sh-exec` (`-c`), `--lua-exec`. With `--listen` they give the program to whoever connects. `-c` was tested.
- **Password:** `--proxy-auth` holds `user:pass`. Change it to `password`. No preset uses it, and it has no `examples` (which would be invalid on a password field).
- TLS: without `--ssl-verify`, ncat accepts any certificate. That is its default, so there is no flag to mark. Say it in the description of `--ssl`.
- **Missing:** `-z` (report only), `--nodns` (`-n`), `--proxy-dns`, `--ssl-servername`, `--ssl-alpn`, `--ssl-ciphers`, `--telnet`, `--delay`, `--vsock`.
- **Presets (5):** all `00000000`. Commands do not change.
- **Traps:**
  - The four listener presets give no port, so they listen on **all addresses, port 31337**.
  - `port_check` without a port checks 31337. It works for a real port: exit 0 open, exit 1 refused.
  - `--wait 0` is an error ("must be greater than 0"). Set `min` 1. Times like `500ms` are allowed, but the field is an integer.
  - `--output` empties an existing file unless `--append-output` is set.
  - `--ssl-cert` and `--ssl-key` must be used together. `--max-conns`, `--keep-open`, `--chat`, `--allow` and `--deny` need `--listen`, but only some have `depends_on`.

##### ping

- Windows ping. It cannot be run here. Checked only against Microsoft's page (dated 09/15/2023).
- **Do not check it against Linux ping, and do not "fix" its flags.** `-n`, `-w`, `-l`, `-r`, `-s`, `-f` and more mean other things there.
- **Not on Microsoft's page:** `-c` (compartment) and `-p` (Hyper-V provider address). They are not proven wrong: the page is known to be shorter than `ping /?`. **Unchecked.** Keep them until someone runs `ping /?` on Windows. `-c` must stay after `-n` for the tests.
- **Non-null defaults:** none. The defaults 4, 4000 and 32 are already in the descriptions. Empty form: `ping`.
- **Dangerous or password:** none needed.
- Limits on the page that the schema could use: `-l` max 65500, `-i` max 255, `-v` 0 to 255, `-r` 1 to 9, `-s` 1 to 4.
- `-j` and `-k` take several addresses separated by spaces. The form sends the value as one word. Whether ping.exe accepts that is unchecked.
- `-S` is described as IPv6 only on the page; the schema does not say so.
- **Presets:** none. If all flags stay, the hash stays.

##### aircrack-ng

- **Rejected as sent:** `--combine VALUE` gives `Invalid bssids (-C)`. In both the 1.7 and master sources the long option is declared with no argument. Use `-C` as the flag and drop the long name. Everything else was accepted, and the option tables of 1.7 and master are the same.

| Default today | Tool default | Verdict |
|---|---|---|
| `-n` 128 | 128 (`keylen` 13 when unset) | **null.** No change in effect, but it blocks `-R` |
| `-f` 2 | 2 with PTW; with `-K`: 5 for a 64-bit key, 2 for longer keys, 30 if `-y` is on too | **null.** It lowers the search effort for `-K -n 64` and for `-K -y` |

The help and man page say only "default: 2". The rest is in `aircrack-ng.c`, lines 5403 to 5419. With the project's `wpa.cap` sample the key was found with and without the two defaults.

- `-n` accepts only 64, 128, 152, 256 and 512. `-n 100` is refused. Make it an enum of strings.
- **`INPUT_FILES` should not be required.** `-S`, `-u` and `--simd-list` need no file, and `-R` answers "This option must be used alone!" to anything else, including today's `-n 128 -f 2`. So `-R` can never work from the form. This is the same fault as hashcat's in 2.17.0.
- **Dangerous or password:** none. `-l` overwrites its file, as the description says.
- **Missing:** `-I` (PMKID string). `-a` also takes `3` or `80211w`. `-x0` is the same as `-x`. `_coverage` says "full"; change it.
- **Presets:** none. The hash changes if `--combine` becomes `-C`.
- **Traps:** `-x1` and `-x2` are single-dash words with an optional value, not clusters. `-S` with a file ran past the 6 s limit; it is a timed benchmark.

##### airodump-ng

No wireless card, so no capture was run. Flags were tried with a made-up interface name; an unknown flag fails before the interface is looked up. `-r` with a sample file was run for real.

- **Rejected:** short forms `-2`, `-3` and `-5`: `airodump-ng: invalid option -- '2'`. They are in the long-option table only, in 1.7 and master. The schema also has `-3` and `-5` the wrong way round. Set `short_flag` to null for `--ht20`, `--ht40+` and `--ht40-`. The long forms work.
- **In Ubuntu's snapshot and master but not in the 1.7 release** (its table at lines 5819 to 5851): `--min-power` (`-p`), `--min-rxq` (`-q`), `--ignore-other-chans` (`-O`), `-z`. Keep them and say "not in the 1.7 release".

| Default today | Sent by an empty form | Tool default | Verdict |
|---|---|---|---|
| `--update` 1 | yes | code: 0, which refreshes every 0.1 s. The man page says 1 second | **null.** Sending it slows the screen |
| `--berlin` 120 | yes | 120 | **null.** Sending it also turns on an extra counter in the header (`is_berlin`) |
| `--min-packets` 2 | yes | 2 | **null** |
| `--min-power` -120 | yes | -120 | **null.** Unknown option in 1.7 |
| `--write-interval` 5 | only with `--write` | 5 | **null** |
| `--min-rxq` 0 | only with `--channel` | -1, off | **null.** Unknown option in 1.7 |

- That is six defaults, not five: `--write-interval` and `--min-rxq` appear once their parent is filled.
- **`INTERFACE` should not be required.** `airodump-ng -r wpa.cap` ran without one. `elevated: always` is also wrong for that use; `optional` fits better.
- **Dangerous or password:** none. `-x` sends probe requests, so the tool is no longer passive. Say so.
- `--min-rxq` and `--ignore-other-chans` need a channel. The tool also accepts `-C` for `--min-rxq`; the schema allows only `--channel`.
- `--output-format` also lists `kismet-newcore` in the default. pcap and ivs cannot be combined.
- **Missing:** `-D`/`--nodecloak`, `-E`/`--detect-anomaly` (source only, not in the help). Not needed.
- **Presets:** none. The hash stays the same.

#### Short flags

New `dangerous` arguments that have a short flag:

| Schema | Flag | Short | Takes a value |
|---|---|---|---|
| tar | `--use-compress-program` | `-I` | yes |
| scp | `-S` | itself | yes |
| scp | `-T` | itself | no |
| ncat | `--exec` | `-e` | yes |
| ncat | `--sh-exec` | `-c` | yes |
| git push | `--force` | `-f` | no |
| git push | `--delete` | `-d` | no |
| git commit | `--no-verify` | `-n` | no |
| rsync | `--rsh`, only if you mark it | `-e` | yes |

Already dangerous with a short flag: only tar `-U`. `-xUf a.tar` in Additional Flags raises no question today; `-U` alone does.

Presets with a cluster in `_extra_flags`: **none.** Among these ten tools only `rsync/rsync_selective_copy_excludes` has `_extra_flags`: `--exclude=*.log --exclude=*.tmp --exclude=.DS_Store --exclude=__pycache__/`. No bundled cascade has extra flags. Outside these ten, `exiftool/document_privacy_fields_csv` has single-dash words such as `-Author`, which a cluster parser could misread.

Letters that take a value (the rest of the word is the value):
- ssh: `D F J L O R S b c e i l m o p w`
- scp: `F J P S c i l o`
- rsync: `@ B M T e f`
- tar: `C I T X f`
- ncat: `c e m o p s w x`
- git: global `C`; clone `b o j`; commit `m`; log `n`; push `o`

Warnings:
- find, and aircrack-ng's `-x1` and `-x2`, use single-dash words. They are not clusters.
- If ssh gets `-oStrictHostKeyChecking`, the joined form is caught by today's `flag=value` check, but `-o StrictHostKeyChecking=no` is not.

#### Notes for the builder

- `short_flag`, `default`, `dangerous` and `type` do not affect the hash. Removing or renaming a flag does: find, git and aircrack-ng.
- Of these ten only find and git lose arguments. find's `PATH` has no bundled user. git's `--verbose` has no bundled user.
- File style: all use 2-space JSON except rsync, aircrack-ng and airodump-ng, which do not round-trip through `json.dumps(indent=2)`. Edit those by hand to keep the diff small. ssh, scp, tar, find and ncat have no final newline.
- A daemon test with rsync needs `</dev/null`. Otherwise rsync may take a socket on stdin for an inetd call.
- airodump-ng and aircrack-ng descriptions should name both versions: 1.7 and the Ubuntu snapshot 1.7+git20230807.

#### Not checked

- Windows ping: nothing was run. `-c`, `-p`, `-j`, `-k` are open.
- airodump-ng on a real card. aircrack-ng 1.7 was read, not built, so the `--min-power` failure comes from its option table, not from a run.
- Newest releases of rsync, git, OpenSSH and ncat were compared from source only.
- macOS and BSD versions of find, tar, rsync and ping.
- A real ssh or scp login. The cascades were only dry-run.
- Current findutils and GNU tar releases at gnu.org.

## D1. SECURITY.md and README say what is true now

Status: ready. Can run beside any other task: nothing else here touches these two files.

**Goal.** Two outdated claims are corrected, and each new sentence has a command or a link behind it.

**Files you own.** `SECURITY.md` and `README.md` (only the "Limitations" section).

**Start from**

- `SECURITY.md`, section "Not covered yet", the **Signed releases** bullet. It says attaching the Sigstore bundle and turning on immutable releases are planned.
- `README.md:565`, "Mostly tested on Windows. The automated suites also run on Linux, but macOS has had the least real-world use."
- `README.md:150` already says it right: "The automated test suites run on Windows, macOS and Linux for every change", and that macOS has had the least hands-on testing. Make line 565 agree with it. Don't edit line 150.

**Facts, with the command for each**

| Fact | Command |
|---|---|
| v2.15.1, v2.16.0, v2.17.0 and v2.17.1 each have the wheel, the sdist, `scaffold_gui-<version>.sigstore.json`, `SHA256SUMS` and `SHA256SUMS.sig` | `gh api repos/kevwillow/scaffold/releases/tags/v2.17.1 --jq '.assets[].name'`, and the same with the other tags |
| All four are immutable | `gh api repos/kevwillow/scaffold/releases/tags/v2.17.1 --jq .immutable` prints `true`, and so do the other three |
| `SHA256SUMS.sig` is an SSH signature, and `SHA256SUMS` covers the wheel, the sdist and the bundle | Download the two files |
| All six suites run on Linux, Windows and macOS | The `os:` line of the test jobs in `.github/workflows/ci.yml`. CI run 51067921305 on `fd2c97e` has green "Tests (macos-latest, Python 3.10)" to "3.14" |
| 2.17.0 was stress-tested on Linux, and that led to 2.17.1 | First paragraph of the v2.17.1 entry in `CHANGELOG.md` |

**Not backed by anything in the repo or on GitHub.** That 2.17.1 was itself tried by hand on Linux. README line 589 says every version is tested by hand, but not on which system. Write that 2.17.0 was, with the changelog as the source, or ask Kev to confirm 2.17.1 first.

**Design choice: what happens to the "Signed releases" bullet?** The list is headed "Gaps the OpenSSF Scorecard still reports".

- Move it to "How the code is checked", next to the bullet about SLSA provenance, and say since which version (picked). It is no longer a gap.
- Keep it in the list and say it is done. That contradicts the heading.

The Scorecard run of 2026-12-23 backs this: its log lists four open results (branch protection, code review, pinned dependencies, best practices badge) and none for signed releases. Command: `gh api repos/kevwillow/scaffold/actions/jobs/158392115241/logs | grep '"ruleId"'`. The other three bullets in the section cover those four results.

**Suggested text**

- SECURITY.md, "How the code is checked": "on a release tag, the published wheel and sdist carry signed SLSA build provenance (Sigstore), verifiable with `gh attestation verify`. Since v2.15.1 the Sigstore bundle is attached to the GitHub release, `SHA256SUMS` is signed (`SHA256SUMS.sig`), and releases are immutable, so their files can't be changed after publishing"
- README: "**Mostly tested on Windows.** The automated suites also run on Linux and macOS, and 2.17.0 was stress-tested on Linux, but macOS has had the least real-world use. If you hit a platform-specific problem, please open an issue."

All of this has been true since v2.15.1, not only 2.17.1. For `SHA256SUMS.sig`, README's "Release files" says the same.

**Shared behaviour.** None. No code or test reads these sentences.

**Out of scope.** The other "Not covered yet" bullets, README outside Limitations, `RELEASING.md`, `CHANGELOG.md`. The gap about grouped short flags (task A2) isn't mentioned in either file, so nothing has to change here for it.

**Done when.** Neither file says "Planned" about something that is done. Each changed sentence has one of the commands above in the commit message or the report. `python .github/scripts/check_repo.py` passes.

**Tests.** `check_repo.py` only. The six suites don't read these files, so one run of them before merge is enough.

**Risk.** Low.

**Traps**

- `gh api repos/kevwillow/scaffold/immutable-releases` answers 403 with the token of a cloud session. Use the `immutable` field of the release.
- `gh release view` uses GraphQL, which cloud sessions refuse. Use `gh api`.
- SECURITY.md already has a provenance bullet. Extend it, or the file says the same thing twice.
- Kev's text rules: plain words, no em dashes.
