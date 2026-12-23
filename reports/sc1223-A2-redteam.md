# sc1223 A2 red team: a dangerous short flag inside a group

Status: DONE
Verdict: PASS
Model: claude-fable-5-2 (the id this session is configured for)
Code under attack: 0bfc32d28e71a4f2598b1e9525efedd0afb4da9e (`scaffold.py` is identical at the branch tip f5287c7, which is what the suites ran)
Base of the change: f7a1724

No code was changed. This report says only whether the change follows the group rule of the spec. By the rules of the run, anything else I found or didn't find goes to the coordinator in the final messages, and is neither listed nor counted here, whatever it is.

## Result

The change in `ToolForm.build_command` (`scaffold.py:3287-3314`) does what the spec's four steps say, on every path the spec names. Nothing in this change has to be fixed before merging.

## Findings

**Low. `tests/test_functional.py`, 305g can't fail on a defect in the letter reading.** It stayed green under three planted defects (a value letter that doesn't end the group, a lookup with only the dangerous flags, and every one-dash token read letter by letter with known flags split). Only three bundled presets have `_extra_flags`, and none of their 18 tokens holds a letter that is a dangerous short flag in its schema, so there is nothing for a wrong reading to mark. The done-when line it stands for holds anyway: see below, checked another way.

No other finding for this report.

## Done when

**`-rf`, `-fr` and `-vf` are caught in the preview, on Run, in a GUI cascade, headless, and from a preset's `_extra_flags`.** Section 305 from the full run as `nobody`:

```
PASS: 305a: '-rf': red ['-rf'], summary 'Force (--force)'
PASS: 305a: '-fr': red ['-fr'], summary 'Force (--force)'
PASS: 305a: '-vf': red ['-vf'], summary 'Force (--force)'
PASS: 305e: Run asks first and No runs nothing (['This command uses arguments marked dangerous:\nForce (--force)\n\nRun it?'])
PASS: 305e: the GUI cascade asks before the step, and No runs nothing ([...])
PASS: 305e: headless without --allow-dangerous: exit 2, 0 run
PASS: 305e: headless --allow-dangerous: exit 0, 1 run ('')
```

My own headless run, `python scaffold.py --run-cascade c.json` as a real process, with a tool that logs its arguments and a preset holding the text:

```
'-rf'  rc=2 ran=None  'scaffold: Cascade stopped: step 1 (rt4tool) has dangerous arguments on: Force (--force). Pass --allow-dangerous to run it.'
'-fr'  rc=2 ran=None  (same message)
'-vf'  rc=2 ran=None  (same message)
'-r'   rc=0 ran=["-r"]
```

A capture from an earlier step put into the group is caught too, because the check reads the form after the substitution: step 2 with `_extra_flags` `-r{L}` or `-{L}r`, and `L` captured as `f`, stops with exit 2 and the same message.

**`-ofile` with a value-taking `-o` isn't caught, and neither is a known flag such as `-sf`.**

```
PASS: 305b: '-ofile': red [], summary ''
PASS: 305b: '-sf': red [], summary ''
```

**No bundled preset starts asking because of the group rule.** All 191 presets loaded through `MainWindow`, `dangerous_summary()` of each written to a file, once with `scaffold.py` of f7a1724 and once with the branch's, same schemas:

```
191 presets, 4 ask      (old)
191 presets, 4 ask      (new)
cmp presets_base.json presets_M0.json  ->  SAME
find/delete_ds_store, rsync/rsync_dry_run_mirror_preview, rsync/rsync_incremental_snapshot, rsync/rsync_move_files
```

My script didn't find the schema of 8 presets (folder names in another letter case: Gobuster, Hashcat, Nikto). None of them has `_extra_flags`, so the rule can't reach them.

**The new section fails on the old code and passes on the new.** The whole functional suite with `scaffold.py` of f7a1724 and the branch's tests: `4396/4418 passed, 22 failed`, all 22 in section 305, none elsewhere. On the branch: `4418/4418`.

**All six suites, the checks and both ruff commands pass.** One run of the branch tip, as `nobody`, each suite in its own copy of the tree:

| Suite | fd2c97e | Branch tip |
|---|---|---|
| smoke | 116 | 116/116 |
| security | 402 | 402/402 |
| preset validation | 65 | 65/65 |
| examples | 52 | 52/52 |
| manual | 62 | 62/62 |
| functional | 4335 | 4418/4418 |
| fuzz | | 19/19 properties held |

Functional has 83 more than `fd2c97e`: the 40 of section 305, the rest from the lanes merged before and during A2.

```
check_repo.py   0 problem(s)
check_data.py   checked 573 files, 0 problem(s)
check_types.py  190 error(s), all in the baseline
ruff, both commands   All checks passed!
```

## The new tests, proved

Section 305 cut out to run alone with the suite's preamble (40/40 on the branch), then against `scaffold.py` with one defect each:

| Planted | Section 305 |
|---|---|
| the fix taken out (f7a1724) | 22 fail: 305a, c, d, e, f |
| a value-taking letter doesn't end the group | 5 fail: `-ofile`, `-of`, `-vof`, `-Xf`, `-nf` |
| only dangerous flags in the lookup | 6 fail: `-ofile`, `-of`, `-vof`, `-sf`, `-sf=1`, `-nf` |
| an unknown letter ends the group | 2 fail: `-zf`, 305d `-vf` |
| one value-taking argument is enough to end it | 1 fails: 305d `-mf` |
| the value letter ends the group before it is marked | 6 fail: all of 305c |
| a two-dash token is read letter by letter | 1 fails: `--rf` |
| letters read past `=` | 1 fails: `-z=f` |

Each fails for the reason its name gives.

## The rule against the spec, by hand

A harness put tokens through `ToolForm.dangerous_summary()` with `-f` dangerous, `-r` and `-v` known, `-o`, a number `-c`, a choice `-m` and a multi-choice `-M` taking a value, `-sf` a known flag, and `-U` and `-X` dangerous:

| Text | What reaches the tool | Result |
|---|---|---|
| `-rf`, `-fr`, `'-rf'`, `"-rf"`, `-r'f'`, `-r\f`, `\-rf` | `-rf` or `-fr` | Force |
| `-r -f`, tab or newline between | `-r`, `-f` | Force |
| `-9f`, `-r.f`, `-r,f`, `-r:f`, `-r/f`, `-r+f`, `-r-f` | the same token | Force |
| `-rf=`, `-f=`, `-rf#x`, `-rf;` | the same token | Force |
| `-` and 100,000 times `r`, then `f` | the same token | Force, no slowdown to notice |
| `-o -rf`, `-- -f` | two tokens | Force (a false alarm the spec picked) |
| `-fX`, `-UX`, `-rU` | the same token | both marked, or Unlink |
| `-Xf` | the same token | Script only: `f` is its value |
| `-orf`, `-o-rf`, `-cf`, `-c1f`, `-mf`, `-Mf`, `-rof` | the same token | nothing: the rest is a value |
| `-sf`, `-sf=f` | the same token | nothing: a known flag is never split |
| `-sff`, `-fsf`, `-sfr`, `-vsf` | the same token | Force: not a known flag, so read by letter |
| `''`, `-`, `--` | empty, `-`, `--` | nothing |

Quotes and escapes are taken off before the check reads the token, and the list the check reads is the list `build_command` returns, so the preview, the question and the run see the same tokens. Text with an unmatched quote is refused by Run and by a cascade before the question.

Global and subcommand letters: 305d's cases hold, and I found no order of the two scopes that hides a dangerous letter.

Real tools, run in a temp folder: curl 8.5.0 takes `-sk` (exit 7, connection refused, no option error), GNU tar 1.35 takes `-xUf a.tar` (exit 0, file extracted) and docker 29.10.1 takes `container rm -vf` (it goes on to look for the daemon, while `-zf` gives `unknown shorthand flag: 'z'`). Each reads the group as the check does, and the check marks all three with the bundled schema.

## Also checked

- The change touches `scaffold.py`, `tests/test_functional.py` and the builder's report only (`git diff --numstat f7a1724 0bfc32d`). The test diff removes no line.
- `build_command` returns the same command and display text with and without the `dangerous` list (305f, and the old-code run has no failure outside 305).
- The builder's report: its numbers match mine.
- The comments in the changed lines are plain and true.

## Not checked

- Windows and macOS. Only Linux ran, Python 3.13.
- Tools not installed here and not installable in the time: tshark, rhash, semgrep, hayabusa, cosign, rdap, volatility3, miller. For those I compared the schema with the tool's documented options only.
- The GUI by hand: everything ran offscreen.
