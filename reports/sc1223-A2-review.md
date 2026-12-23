# Review of A2: a dangerous short flag inside a group such as `-rf` is caught

Status: DONE
Verdict: PASS

- Model: claude-opus-5-6.
- Reviewed: 7090d02f471e1cdcb3dc02e07bfaa0f5844fd4ce against base a7d7deb, without `reports/`.
- Python 3.13.18 on Linux. Suites run as `nobody`, everything else as root.

## Findings

**Low. `tests/test_functional.py`, section 305d: no check covers a dangerous global flag in a group while a subcommand is selected.** The code handles it (`scaffold.py`, `in_scope` in `build_command`). In 305d the dangerous flag is always in the subcommand. I changed `in_scope` to leave out the global arguments when a subcommand is selected, and all of section 305 still passed. Section 273, which covers whole flags, uses a tool without subcommands. `in_scope` itself is older than this change. One more row in 305d would close it. It doesn't block the merge.

## Done when

**`-rf`, `-fr`, `-vf` caught in the preview, on Run, in a GUI cascade, headless and from a preset's `_extra_flags`: yes.** I used my own script instead of section 305: a small schema for the real `rm` with `-f` marked dangerous, each group loaded from a preset, and a real folder to delete. Headless is a real `python scaffold.py --run-cascade` process. New code, `-rf` (`-fr` and `-vf` gave the same):

```
-rf preview red: True summary: Force (--force)
  Run No asked 1 victim exists True
  Run Yes asked 1 victim exists False
  GUI cascade No asked ['Cascade step 1 (rmx) uses arguments marked dangerous: Force (--force)  Run it?'] victim exists True
  GUI cascade Yes asked [same question] victim exists False
  headless [] rc 2 victim exists True | Cascade stopped: step 1 (rmx) has dangerous arguments on: Force (--force). Pass --allow-dangerous to run it.
  headless ['--allow-dangerous'] rc 0 victim exists False
  headless ['--dry-run'] rc 0 victim exists True | [dangerous]
```

Base, same script: nothing red, no question, and the folder is gone after Run, the GUI cascade and headless without `--allow-dangerous`.

**`-ofile` with a value-taking `-o`, and a known `-sf`, aren't caught: yes.** Section 305b passes, and curl's `-ok` and `-osk` stay quiet with the real schema.

**No bundled preset starts asking: yes.**

```
presets 191 cmd/mask diff 0 sum diff [] asks ['find/delete_ds_store', 'rsync/rsync_dry_run_mirror_preview',
 'rsync/rsync_incremental_snapshot', 'rsync/rsync_move_files']
```

**The new section fails on the old code and passes on the new: yes.** Section 305 alone, with the suite's preamble: 22 checks fail with the old `scaffold.py`, none with the new.

**Suites and checks pass: yes.**

| Run | Base | Here |
|---|---|---|
| smoke | 116 | 116/116 |
| security | 402 | 402/402 |
| preset validation | 65 | 65/65 |
| examples | 52 | 52/52 |
| manual | 62 | 62/62 |
| functional | 4378 | 4418/4418 (40 new) |
| fuzz | | 19/19 |

```
check_repo.py   0 problem(s)
check_data.py   checked 573 files, 0 problem(s)
check_types.py  190 error(s), all in the baseline
ruff (both commands)   All checks passed!
```

The base column is from the brief. I didn't rerun the base suites.

## The spec's table, with the bundled schemas

| Tool | Text | Base | A2 |
|---|---|---|---|
| curl | `-sk`, `-ks` | nothing | Insecure |
| curl | `-ok`, `-osk` | nothing | nothing |
| docker container rm | `-vf`, `-fv` | nothing | Force and Volumes |
| tar | `-xUf a`, `-Uxf a` | nothing | Unlink First |
| tar | `-xfU a` | nothing | nothing |
| tshark | `-Xlua:x`, `-nX lua:x` | nothing | Extension Option |
| nmap | `-sS`, `-sSV`, `-T4`, `-PS22` | nothing | nothing |
| find | `-delete` | Delete | Delete |

Every row matches. Docker names Volumes too because B1, now in the base, marked `-v` dangerous.

## The command itself

- All 191 presets, base against A2: same list, same display text and same masked version. Password fields were filled in for this.
- 573 random Additional Flags on top of those presets (groups, `=value`, `--`, quotes, empty and non-ASCII tokens): 0 differences in the command, masked or not. No mark the base made was lost, and 11 got more.
- `build_command()` gave the same result with and without the `dangerous` list in all of them.

## False alarms

I looped over all 66 bundled schemas and 293 scopes: each flag and short flag alone, and with 9 sample values attached (plus its own choices when it takes a value). 98,074 tokens.

- **Alone:** 9,524 tokens, 281 ask on both sides, none changed. A known flag is never split.
- **With a value attached:** 470 ask now and didn't before.
  - 410 are on flags that take no value, such as curl `-kfoo` or yq `-Padmin`. Read as a group, each holds a dangerous letter, so asking is right.
  - 60 are on flags that take one. Most are themselves dangerous with the value attached (ansible `-M/tmp/x`, tshark `-Xlua:x`, rhash `-ufile`, volatility3 `-p/tmp/x`, hayabusa update-rules `-rfoo`), which 305c asks for.
  - The other two are letters shared by both scopes: docker container rm `-l` and docker compose rm `-f`. There the subcommand's own flag takes no value, so asking is right.
- About 150 groups people type every day on 30 tools (`-fsSL`, `-xzvf`, `-avz`, `-it`, `-qO-`, `-sCV`, `-rc` and so on): the only ones that ask hold a flag that is dangerous in that scope. One to know about is docker `-v/a:/b`, which asks only under `container rm` and the `prune` commands, where it isn't a mount.

I found no false alarm worth changing.

## Do the new tests hold

One defect at a time in `scaffold.py`, then section 305:

| Planted defect | Checks that fail |
|---|---|
| only dangerous flags in the lookup | 6 |
| a known flag is split | 2 |
| a value-taking letter doesn't end the group | 5 |
| an unknown letter ends it | 2 |
| one value-taking argument is enough to end it | 1 |
| `--` tokens read letter by letter | 1 |
| letters read past `=` | 1 |
| letter case ignored | 2 |
| only the first letter read | 17 |
| tokens after `--` skipped | 1 |
| `short_flag` ignored | 14 |
| marks one place off | 20 |
| asking for marks changes the command | 4 |
| global arguments left out when a subcommand is selected | **0**, see Findings |

## Scope and comments

`git diff --numstat a7d7deb 7090d02`: `scaffold.py` 25 added and 8 removed, `tests/test_functional.py` 233 added and 0 removed, plus the builder's report. No existing test changed. The new comments and the docstring are true. All readers of the marks (preview, Run, cascade, dry run) go through `build_command`, so none was missed. The numbers in the builder's report that I reran came out the same.

## Not checked

- Windows, macOS and Python 3.10 itself.
- Elevation with a group. The code that shifts the marks is unchanged.
- Whether each `dangerous` mark in the bundled schemas is the right one. That's lane B.
