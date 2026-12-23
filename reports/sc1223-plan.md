# sc1223: checked specs for seven Scaffold tasks

Status: WORKING
Ready: A1, B1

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

**Out of scope.** Text typed in ordinary fields. Tar's old style without a dash (`xUf`): Additional Flags go at the end of the command, where tar doesn't read them as options. Schema files, `README.md`, `SECURITY.md` and `CHANGELOG.md`: tell the coordinator the known gap is closed.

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
- docker run: `--cap-add`, `--security-opt`, `--device`. `--pid`, `--ipc`, `--userns`, `--uts`, `--network` and `--volume` can also open the host, but only with some values. Marking them warns on normal use, so I would leave them.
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
