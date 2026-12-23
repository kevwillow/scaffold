# Review of sc1223 A3: whole-number fields take more than 999,999

Status: DONE
Verdict: A3 PASS

Model: the exact id is in the session's final message, not in this public file.
Commit reviewed: a1a69a018d68bc6425640b7b95a67424cee7e326, base 90e55d6.

The fix does what the spec asks. Nothing has to change before merging. There are three low findings: one value that disappears, and two gaps in the tests.

## Findings

### 1. Low: typing exactly -2147483647 blanks the field and drops the flag, without a word

`scaffold.py:2610`. The hidden "unset" value sits at -2147483647, inside the range Qt accepts from the keyboard. In an integer field with no `min` and a null default:

```
type -2147483647 -> ['echo']                                shown ' '
type -2147483646 -> ['echo', '--n', '-2147483646', ...]     shown '-2147483646'
```

This isn't the known digit-by-digit refusal: every digit is accepted, then the box goes blank. It is one value, one past the documented limit, and the box does show blank. The base has the same fault at -1000000, a far likelier number, so A3 makes it better. The same number from a preset, history or `--var` is clamped to -2147483646 with a warning. No fix needed for this merge.

### 2. Low: no test holds the float limit at 999999.0

`tests/test_functional.py:25415`. 193f compares the box with `scaffold.FLOAT_SPINBOX_RANGE` itself, so it follows whatever the constant says. With `FLOAT_SPINBOX_RANGE = 2147483646.0` planted, the whole functional suite still passed (4461/4461). The brief says 193f must still check 999999.0. Writing the number out in that line would do it. 193f does catch floats being given the integer constant.

### 3. Low: no test types a negative number in the variable dialog

`tests/test_functional.py:41130`. 306e types only 5000000. With the dialog's range planted as `0..SPINBOX_RANGE`, the whole functional suite still passed (same run as above). The code is right: I typed negatives down to -2147483646 in the dialog and each reached the command.

## What was attacked

### 1. The number that reaches the command

26 fields: defaults null, 5 and 0, each with no bounds, `min` only, `max` only and both, plus extremes (`min` -2147483646, `max` 2147483645, `min` 2000000, `max` -2000000, defaults 2147483647, -2147483647 and -2^31). 16 values each: 0, 1, +-999999, +-1000000, +-2147483646, +-2147483647, +-2^31, +-2^40, -1 and -2^31-1.

Preset file, history restore, `--run-cascade --var` and the variable dialog were each compared with the expected clamp, and a warning had to appear exactly when the number changed. For `--var` and the dialog, the arguments were read from a tool that was really run. The dialog got only values up to the limit.

```
cases 1898 bad 9
```

All 9 are the field with a default of -2^31. It clamps to -2147483647 where my script expected -2^31. A warning is printed, and the base sends the same default. Not a fault.

Saving and reloading each form gave the same command. Typing: in fields with no bounds every value up to the limit arrived whole. Past it, digits are refused (known), apart from finding 1. In fields with bounds, Qt still refuses keystrokes that don't fit.

### 2. The "unset" value and stepping

Arrow keys, Page Up/Down, wheel and Ctrl+wheel, from each end of the range and 1 to 5 steps inside it, for six fields and the dialog.

- Nothing wraps past 32 bits: Page Up from 2147483645 stops at 2147483646.
- Nothing gets stuck. A step up from blank gives 0, or the nearest allowed value.
- Stepping down past the lowest value gives blank, as on the base.
- A blank field sends nothing, and a field that depends on it is off.

### 3. Bundled schemas and presets

All 66 schemas, every subcommand, and all 183 bundled presets, base against A3:

```
entries {'default': 66, 'preset': 183, 'range-integer': 454, 'set-integer': 454, 'repeat': 40, 'range-float': 33, 'set-float': 33}
differ {'range-integer': 379}
```

No command and no warning differs. The 379 are the ranges of integer fields without a `max`, all explained:

| Fields | `min` | Default | Change |
|---|---|---|---|
| 218 | no | null | both ends wider |
| 131 | yes | null | top wider |
| 16 | no | set | both ends wider |
| 12 | yes | set | top wider |
| 2 | no | 50000000 | top was the default itself, now 2147483646 |

The last two are httpx `-response-size-to-save` and `-response-size-to-read`, the only defaults above the old limit. Both still send 50000000. The 40 repeat counts still run from 1 to 10.

### 4. Floats

All 33 bundled float fields: same range, same value after 14 set values (up to 1e300), same after typing, same step from blank, same size hint, same output on stderr.

### 5. Other uses of the constant and of 999999

None missed. `SPINBOX_RANGE` is used in `_build_numeric_spinbox` and the variable dialog only. The one literal left is the dialog's float box, `scaffold.py:7820`, which stays as it was. The 99999 at 8555, 9013 and 13984 is the timeout limit, which is something else.

### 6. The new tests

Each defect was put into its own copy, and sections 305 and 306 were run, then 185, 193 and 295. Without a defect: 84 and 54 passed, 0 failed.

| Planted defect | Caught by |
|---|---|
| Old code | 34 rows of 306 |
| Clamp only past 32 bits | 306c, 6 rows |
| Clamp may land on "unset" | 306c, 3 rows, and 295b |
| Lowest value one too high with a default | 306c, 4 rows, and 185 T1 |
| Clamp without a warning | 12 rows, 306c first, and 295a |
| Limit back to 999999 | 33 rows, and 185 T8 |
| Limit one too low / one too high | 17 / 10 rows, 306c first |
| Dialog keeps its old range | 306e |
| Step up from blank goes to the lowest value | 306f |
| Blank is sent | 306f, 2 rows |
| Global flags out of scope in a subcommand | 305d `-vW`, that row only |
| Floats get the integer limit | 193f |
| Float constant changed | nothing (finding 2) |
| Dialog refuses negatives | nothing (finding 3) |
| Schema `min` or `max` not applied to the target | nothing, but it isn't a defect: the widget's own bounds now give the same value and warning |

## Done when

| Line | Result |
|---|---|
| 1,000,000 and 5,000,000 survive typing, preset, dialog, `--var` and reach the command | Pass. Mine ran 1000000 on all paths, 306a, 306b and 306e ran 5000000 |
| Past the limit: clamped, named on stderr, flag kept | Pass, section 1 above. Typing is the exception in finding 1 |
| A field with a `max` or `min` behaves as before | Pass. The end that has a bound is unchanged, the other end is wider, as planned |
| Blank sends nothing, step up gives 0 | Pass |
| The window is no wider | Pass on all 66 schemas. Only the inside of the scroll area grows, by 20 px, for ping, floss and docker-compose, and it still fits. The builder's report covers 59 schemas and leaves out docker-compose |
| Smoke 5c and section 281 pass unchanged | Pass |
| New section fails on old code, passes on new | Pass: 34 failed, then 0 |
| Suites and checks | Pass, below |

Only `scaffold.py`, `tests/test_functional.py` and the builder's report changed. The one changed existing check is the 193f line the spec names. 305 gained one argument and one row. The new comments are true.

## Test totals

As `nobody`, on the code at a1a69a0:

| Suite | Base (given) | A3 |
|---|---|---|
| functional | 4418 | 4461, 0 failed (+43) |
| smoke, security, presets, examples, manual | 116, 402, 65, 52, 62 | the same, 0 failed |
| fuzz | not given | exit 0 |

`check_repo.py` 0 problems. `check_data.py` 573 files, 0 problems. `check_types.py` 190 errors, all in the baseline. Both ruff commands: all checks passed.

## Not checked

- Windows, macOS and a real display. Everything ran offscreen on Linux with PySide6 6.12.1.
- The base's own suite totals weren't rerun.
- The two surviving defects were run together against the functional suite only, not the other suites.
