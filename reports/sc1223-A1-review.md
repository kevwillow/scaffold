# Review A1: `--summary` values and the dry run's run folder

Status: WORKING
Verdict so far: PASS, functional suite still running

Model: claude-opus-5-6
Commit reviewed: e736f30d459042ec734b32b71fd4d66274468476 (base fd2c97e)

Both bugs are fixed and nothing has to change before merging. Three low findings, all behaviour `fd2c97e` already had. The change adds no new wrong result that I could find: it never refused a folder the real run accepts.

## Findings

**1. Low. `scaffold.py:10825`: a numbered folder whose own name is too long still passes the dry run.**
The check looks at the run folder, not at `<cascade name>-NN` inside it. With a cascade name of 253 letters, or 130 `é` (260 bytes), the dry run says yes and the real run refuses:

```
$ long.json --dry-run --run-folder there --number-runs
[dry run] Would run in: $T/there/LLL...L-01
exit 0
$ long.json --run-folder there --number-runs
... Couldn't create the run folder $T/there: [Errno 36] File name too long: '$T/there/LLL...
exit 1
```

It needs a cascade name of about 253 bytes or more, so it's rare. A fix is one `lstat` of the numbered folder in the dry-run branch, ignoring `FileNotFoundError`.

**2. Low. `scaffold.py:4453`: `missing/../X` passes when X can't be used.**
While `missing` doesn't exist, the walk goes past it and never looks at X. The real run creates `missing`, then meets X:

```
$ c.json --dry-run --run-folder zz/../afile
[dry run] Would run in: $T/zz/../afile
exit 0
$ c.json --run-folder zz/../afile
... Couldn't create the run folder $T/zz/../afile: [Errno 17] File exists
exit 1; new: ./zz
```

The same happens with an X that isn't writable. The docstring's list of cases that can wrongly pass doesn't have this one or finding 1.

**3. Low, outside this task. `scaffold.py:7166`: `--run-cascade --dry-run --run-cascade c.json` runs for real.**
The first `--run-cascade` takes `--dry-run` as its path and the second replaces it. The step ran, exit 0. It takes a repeated flag, so it's an unlikely mistake, but the plan's "each already fails on its own" isn't true for it. The rule `--summary` now has would close it.

## Done when

`$T` is a temp folder. Run as `nobody` through `scaffold.py` itself. "new" lists the files that appeared; `step_ran` appears only if the step ran.

**`--summary --dry-run` is a usage error, runs nothing, creates nothing. The other bad values give the same error.** Yes.

```
$ c.json --summary --dry-run
Usage error: --summary requires a path argument
exit 1; new:
$ c.json --summary ""
Usage error: --summary requires a path argument
exit 1; new:
$ c.json --summary "   "
Usage error: --summary requires a path argument
exit 1; new:
$ c.json --summary --loop 2
Usage error: --summary requires a path argument
exit 1; new:
$ c.json --summary
Usage error: --summary requires a path argument
exit 1; new:
```

On `fd2c97e` the first one gives `exit 0; new: ./--dry-run ./step_ran`.

**An impossible run folder stops the dry run, with and without `--number-runs`.** Yes, except findings 1 and 2. Each dry run below also exits 1 with `--number-runs`, and the real run exits 1 for all of them too.

```
$ c.json --dry-run --run-folder afile
... Couldn't create the run folder $T/afile: $T/afile isn't a folder
exit 1; new:
$ c.json --dry-run --run-folder afile/sub
... Couldn't create the run folder $T/afile/sub: [Errno 20] Not a directory: '$T/afile/sub'
exit 1; new:
$ c.json --dry-run --run-folder dang
... Couldn't create the run folder $T/dang: [Errno 2] No such file or directory: '$T/dang'
exit 1; new:
$ c.json --dry-run --run-folder ro/sub
... Couldn't create the run folder $T/ro/sub: no permission to create a folder in $T/ro
exit 1; new:
```

An existing folder that isn't writable matches the real run: `ro` is accepted by both, `ro --number-runs` is refused by both. `~/newdir`, `../t/n1/n2` and a link to a folder are accepted, `~nosuchuser/x` is refused.

**`--summary out.json` still writes, dry and real.** Yes.

```
$ c.json --dry-run --summary out.json
exit 0; new: ./out.json
$ c.json --summary out.json
exit 0; new: ./out.json ./step_ran
```

**The new section fails on the old code and passes on the new.** Yes. Section 304 on its own as `nobody`: 43 of 43 pass. With the `scaffold.py` of `fd2c97e`, 26 fail, for the reasons they name (`ran=True, new=['--dry-run', 'step_ran']`).

**Suites and checks pass.** See Test totals.

## Trying to break it

- **Lost `--dry-run`:** 155,146 command lines with a `--dry-run` token and a `--run-cascade`, from every order of up to 5 of 19 flag units, with and without values and with `=` forms. 11,663 are accepted, and `dry_run` is off in 1,307 of them. In every one `--run-cascade` took it: 1,084 have `--dry-run` as the cascade path (it would have to be the name of a cascade file), 223 are finding 3. `--summary` took it in none, against 787 on the base. `=` forms are unknown flags.
- **Dry against real:** 11,012 cases as `nobody`, each in a fresh tree, comparing `_check_can_make_folder` with the real creation, numbered and not. Paths of 1 to 5 parts from files, folders, links, broken and looping links, `..`, long names and folders with modes 500, 300, 200, 400 and 0. No good folder was refused. 77 bad ones were accepted, and the ones printed were all finding 2. The check never changed the tree.
- **GUI Dry run button:** 7 folders, clicked offscreen. One warning for each refused folder and none for the others, nothing created, buttons back on, no run folder left on the main window.
- **Planted defects against section 304:** each is caught by the checks meant for it.

| Defect | Checks that failed |
|---|---|
| no flag-like check | 4 |
| no blank check | 6 |
| no folder check | 16 |
| no broken-link check | 4 |
| no is-a-folder check | 1 |
| no long-name check | 2 |
| no permission check | 3 |
| numbered ignores permission | 1 |
| permission always needed | 1 |
| check creates the folder | 3 |

The builder's report has 3 for "no blank check". I get 6. The rest match.

- **Scope:** only `scaffold.py`, the two test files and the builder's report changed. No line of `test_functional.py` was removed. The fuzz property that was renamed still covers `--run-folder` and now `--summary` too.

## Test totals

As `nobody`, each suite in its own copy.

| Suite | Here | Base |
|---|---|---|
| smoke | 116 | 116 |
| security | 402 | 402 |
| presets | 65 | 65 |
| examples | 52 | 52 |
| manual | 62 | 62 |
| functional | still running | 4335 |
| fuzz | 19 of 19 properties | |

`check_repo.py`: 0 problems. `check_data.py`: 573 files, 0 problems. `check_types.py`: 190 errors, all in the baseline. Both ruff commands: all checks passed.

## Not checked

- Windows, macOS, and Python 3.10 at run time (this was 3.13).
- A read-only filesystem and `/proc`, which the docstring says can wrongly pass.
- I didn't run the base's suites again. Its numbers are from the brief.
