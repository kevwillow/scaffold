# sc1223: checked specs for seven Scaffold tasks

Status: WORKING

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
