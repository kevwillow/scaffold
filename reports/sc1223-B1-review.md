# sc1223 review of B1 and D1

Status: DONE
Verdict: B1 PASS
Verdict: D1 PASS

Model: the one the brief asks for. The exact id is in the final message, because this session may not push it.
Commits under review: B1 `5bbca980f527c329be4efea12e6ce9709241ee98`, D1 `2a95939b6d6bff7f5a08bbe83acd74c91710e25b`, both against `fd2c97e`.

## Second look at B1 (fix round 1)

Reviewed: `ba2d9a346460cd5cb9211c5378326050d8d022bc`, code `a86015e`. The rest of this file, from "B1 findings" down, is the first look at `5bbca98` and is kept as it was, except for one correction in finding 3.

**Findings 1 and 2 are fixed for every flag that still works, bar one harmless one (A). Nothing here blocks merging.** Two low findings are left.

### 1. Old presets load

Own script: presets saved by the `fd2c97e` forms for all 119 subcommands of the seven tools, plus openclaw's 70, in three states: defaults on, all booleans flipped, and every field filled. Each went through `MainWindow` as a preset and as a history entry.

```
now:              567 presets; 0 refused; history differs from preset load: 0
control, 5bbca98: 567 presets; 168 refused
```

The control's 168 are the 84 docker and compose subcommands with defaults on and with every field filled. Flipped, those three boxes are empty, so 5bbca98 took them.

Every difference in what is sent, old form against new:

| No longer sent | Where | Same meaning? |
|---|---|---|
| `--sig-proxy`, `--human`, `--interactive`, `--orphans` | the six arguments | Yes: a bare flag is the tool's default |
| `--pause` | container commit | Yes: pausing is the default |
| `--disable-content-trust` | image pull, push | Yes: it did nothing |
| `--disable-content-trust` | image build | The old command failed, the new one runs |
| `--detach` | buildx build | The old command failed, the new one runs |
| `--progress <value>` | compose build | **No, finding A** |
| `--dry-run` before `compose` | all 27 compose | **The old command failed, the new one can run: finding B** |
| `--builder` before `buildx` | all 13 buildx | The same, finding B |
| `--server`, `--timeout`, `--ignore-certs`, `--verbose` before the action | all 13 galaxy | The same, finding B (`--verbose` alone was accepted and did nothing) |
| passwords, and now the `encrypt_string` text | docker login, galaxy, vault | Never kept in a preset: typed again |

Nothing is sent that wasn't before. ansible, ansible-playbook and openclaw presets send exactly the same command. Docker and compose presets still send the old defaults they saved, as the builder's report says.

### 2. Renamed flags and the exclusive groups

`stop --time`, `restart --time` and `prune --keep-storage` come back with their old value. Tried with the two arguments in either order in the schema, the preset's keys in either order, and the form empty or already holding the old or the new flag, as preset and as history, `--time 0` included: `96 loads, 0 bad`. In use, filling one clears the other, and saving and loading again gives the same command.

### 3. The six flags that carry a value

Labels and descriptions say what ticking does ("Don't Proxy Signals", "Exact Sizes and Dates", "Don't Keep STDIN Open", "Hide Orphans"). Run against a real daemon, they do it:

| Flag | Without | With |
|---|---|---|
| `run --sig-proxy=false`, SIGTERM to the client | container got it, exit 7 | container kept running |
| `attach --sig-proxy=false` | not run | accepted, stayed attached, container kept running after SIGTERM |
| `history --human=false` | `3.58MB` | `3583216` |
| `exec --interactive=false`, text piped in | text came back | nothing came back |
| `ps --orphans=false`, one orphan | both containers | only the current one |
| `compose run --interactive=false` | accepted | accepted |

The deprecated flags that were put back also work: `--no-TTY`, `--ignore-push-failures`, `--time`, `--keep-storage`.

### 4. Nothing else broke

- `119 forms; exact: 119 accepted: 119`.
- 754 docker, compose and buildx flags: only the kept compose fields are unknown. 304 ansible flags: no mismatch.
- `dangerous` and `password` marks: the same set as before the fix, and none lost since `fd2c97e`.
- `check_data.py`: 573 files, 0 problems. `check_repo.py`: 0. `check_types.py`: 190 errors, all in the baseline. Both ruff commands pass.
- The fix changes only the three docker schemas and the builder's report.
- Full run as `nobody`: smoke 116/116, security 402/402, presets 65/65, examples 52/52, manual 62/62, functional 4335/4335, fuzz 19/19. The same as the base.

### 5. The builder's report

Now true. Its corrected statements, the 754 flags, the 19 old keys without a field, the marks and the preset results were all reproduced. Its "1143" and "1136 old values" counts were not repeated.

### Findings left

**A. Low: `compose build --progress` was not kept.** `docker-compose.json`, `compose build`. By the rule decided since the first look it should stay: compose v5.8.1 still accepts it after `build`, with a hint to use the global one. An old preset with `--ansi` and the top-level `--progress` cleared and `plain` chosen worked, and now loads as `compose build` without it. Only the look of the output changes. Putting the enum back with `deprecated` set would fix it.

**B. Low: some commands that used to fail now run without a flag the user had set.** Example: an old compose form with `--ansi` and `--progress` cleared and Dry Run ticked.

```
OLD      docker --dry-run compose down --timeout 10      (unknown flag: --dry-run, exit 125)
preset   docker compose down --timeout 10                notice: "Some fields may not have loaded"
history  docker compose down --timeout 10                "Form restored from history", no notice
```

What was meant as a dry run stops the containers. The same happens to buildx `--builder` and galaxy `--server`, and galaxy needs no field cleared first. It takes an entry that never worked, so it is unlikely. The first look missed this. The schemas can't move a value to its new place. The fix is in `scaffold.py`: give a history restore the notice that presets have.

## B1 findings

First look, at `5bbca98`. Fixed since, see above.

### 1. High: every ordinary saved Docker or Docker Compose preset is refused

`scaffold_data/tools/docker_test/docker.json`: `container run --sig-proxy`, `container attach --sig-proxy`, `image history --human`. `docker-compose.json`: `compose run --interactive`, `compose exec --interactive`, `compose ps --orphans`.

These six arguments went from `boolean` with default true to `enum`. A preset stores the fields of every subcommand, not only the one in use (`serialize_values`, `scaffold.py:2982`). The old default was ticked, so an old preset for *any* docker or compose subcommand holds `true` for three of them, unless the user had unticked all three. `validate_preset` refuses a bool in an enum field (`scaffold.py:1155`) and the whole preset is rejected (`scaffold.py:14241`).

Shown with the real `MainWindow`: a preset for `container ls --all`, saved on the old schema, then loaded with `_apply_preset_from_path`.

```
on OLD schema: status = Preset loaded: mine — password fields must be re-entered.
on NEW schema:
DIALOG[warning] Invalid Preset: Preset 'mine' failed validation:
  - Preset value for "container run:--sig-proxy" has wrong type: expected str, got bool
  - Preset value for "container attach:--sig-proxy" has wrong type: expected str, got bool
  - Preset value for "image history:--human" has wrong type: expected str, got bool
new form sends: docker container run
```

- The user gets an error about commands they never used, nothing is loaded, and only editing the JSON by hand helps.
- Import (`scaffold.py:14365`) makes the same check. An autosave from before the update is deleted with "Recovery file discarded" (`scaffold.py:13453`). These two were read in the code, not run.
- Tried to disprove it: the old `container ls` and `container stop` commands do work against a real 29.10.1 daemon, defaults and all, so working presets are lost. Old compose presets never worked (`unknown flag: --ansi`), so there the loss is only the saved values.
- `reports/sc1223-B1.md` says the opposite under "Open questions": that such a preset "takes the new empty defaults and shows the schema-changed notice". That is what `apply_values` would do, but validation stops it first.

A fix inside B1's own files: keep a boolean, default null, whose flag carries the value, such as `--sig-proxy=false` ("Don't pass signals on"). Tried on a copy for the three docker arguments: `validate_tool` returns no errors, the old preset validates with no errors, and ticking it sends `--sig-proxy=false`. The old key then has no field and the normal "different schema version" notice appears. The other way is to let `scaffold.py` accept an old bool for an enum, which is outside B1. Either way, load an old docker and an old compose preset as proof.

### 2. Medium: Command History restores a changed command without a word

`docker-buildx.json` `buildx prune --keep-storage`, `docker.json` `container stop --time` and `container restart --time`. All three still work in the real tools (deprecated), and the replacements have new names, so old values have nowhere to go.

Loading a **preset** says "saved with a different schema version. Some fields may not have loaded." Restoring from **history** (`scaffold.py:15376`) makes no such check:

```
history entry ran: docker buildx prune --force --keep-storage 10GB
   status: 'Form restored from history'
   now sends: docker buildx prune --force

history entry ran: ... container stop --time 30 db
   status: 'Form restored — password fields must be re-entered.'
   now sends: ... container stop db
```

The first clears the whole unused build cache instead of keeping 10 GB of it. `--force` is now marked dangerous, which is the only warning. The missing check in history is older than B1, but B1 is what makes it matter. The spec asked for these replacements, so this is the coordinator's call: either keep the old flags beside the new ones with the schema's `deprecated` field set, or give history the notice presets have (a `scaffold.py` task). Not counted as a blocker.

### 3. Low: two statements in the builder's report are wrong

- The preset one in finding 1.
- "`--dry-run` moved into all subcommands": it was moved into 26 of 27. (Corrected in the second look: `compose ls` already had it, so all 27 have it now.)

## What happens to an old preset, case by case

| Old preset | What the user sees | What is sent |
|---|---|---|
| docker, any subcommand (also `--time 30`, ticked `--sig-proxy`) | "Invalid Preset" dialog, three type errors | nothing loaded |
| compose, any subcommand (also a ticked `--dry-run`) | the same dialog | nothing loaded |
| buildx prune, `--keep-storage 10GB --force` (renamed) | status bar: different schema version, some fields may not have loaded | `buildx prune --force` |
| buildx build, top-level `--builder b1` (moved) | the same notice | `buildx build --network default --progress auto`, no builder |
| galaxy collection install, `--server https://my.example` (moved) | the same notice | `collection install a.b`, no server |
| vault encrypt_string | the same notice | the string has to be typed again |
| ansible ad-hoc | "Preset loaded", no notice (the hash doesn't cover defaults) | the same command as before |

Nothing crashed. The moved buildx and galaxy flags failed in the old place, so no working command changed there. A cascade step with an old docker, compose, buildx or galaxy preset stops instead of running (read in the code, `scaffold.py:11463` to `11504`).

## B1, the done-when lines

**All 119 empty forms are only the program and the subcommand, and `--help` is accepted.** Own loop through `scaffold.ToolForm`, each command then run with `--help`:

```
119 forms; exact: 119 accepted: 119 []
```

**Every flag is one the tool accepts.** All 751 docker, compose and buildx flags and short flags were run in the place Scaffold puts them. The only unknown ones are the eleven compose fields that were kept on purpose (13 with short flags). Every other error was about the dummy value. All 304 ansible flags and short flags were looked up in the real 2.22.1 parsers, together with whether each takes a value, its short flag and its choices: no mismatch. (The builder counted 316. The difference wasn't traced.)

**The new check fails on the old schemas and passes now.** With `fd2c97e`'s `scaffold_data` it reports the four docker defaults and openclaw's, `5 problem(s)`, exit 1. On the branch: `checked 573 files, 0 problem(s)`.

**Section 197 and the suites:** see "Tests, first look".

## B1, what was tried

**Old and new JSON compared by script**, every key of every argument. Each removed flag is refused by the tool, deprecated with a named replacement, or moved. Nothing changed that the spec doesn't list, apart from openclaw's description losing its full stop. `encrypt_string --prompt` and `--stdin-name` were left out, and the builder's report says why: Scaffold gives the tool no input.

**`dangerous` and `password`** match the spec's lists. No existing mark was lost: `--ignore-certs` is dangerous and `--api-key` a password in all 13 galaxy actions. The new `--use-api-socket`, bake `--allow`, `--disable-gpg-verify` and collection `--force` are marked. `--volume`, `--network`, `--pid`, `--ipc`, `--userns` and `--uts` are not, as decided.

**Real commands from filled-in forms**, about 65, run against a real local daemon (29.10.1), compose, buildx and ansible-core 2.22.1:

- docker run with a port, volume, name and restart policy; `restart` and `stop --timeout`; `commit --no-pause`; `build` with `--secret`, `--output`, `--load`; every new `--platform` flag.
- compose up with a build, `run`, `exec`, `start --wait`, `events --since --until`, `down --volumes --rmi`.
- buildx build with a builder, every `--call` value, `bake --list`, `--allow` and `--var`, `prune` with the three space flags.
- galaxy role and collection install from a file, collection init, build and offline install; vault encrypt, decrypt and encrypt_string; a playbook and an ad-hoc command on localhost, with and without `--become`.
- All parsed. The few that failed did so for outside reasons (no registry to push to, no daemon socket at the default path) or because of the kept compose fields.

**The four true/false choices.** `=true` and `=false` were run for each and accepted. `--human=false` visibly changes the output (`3583216` instead of `3.58MB`). `attach --sig-proxy=false` was only parsed.

**Descriptions.** Every "docker default" was compared with `--help` by script, and 25 random ones were read. 29 match word for word. The others are numbers `--help` leaves out because they are 0, or fuller answers than `--help` gives, such as `compose port --protocol` (right: `cmd/compose/port.go:55` in v5.8.1). The ansible defaults and config names match `ansible/config/base.yml`. No false one found.

**Compose variables.** `COMPOSE_FILE`, `COMPOSE_PROFILES`, `COMPOSE_PROJECT_NAME` and `COMPOSE_ENV_FILES` each took effect in one `compose config` run. `COMPOSE_PARALLEL_LIMIT` and `COMPOSE_PROGRESS` were read (a bad value is refused by name). `COMPOSE_ANSI` and `COMPOSE_COMPATIBILITY` are in the v5.8.1 source. There is no variable for `--project-directory` or `--all-resources`, as the schema implies.

**The new check, with planted defaults**, through the real script in a scratch clone:

| Planted | Result |
|---|---|
| `/Users/x`, `C:/Users/x`, `%USERPROFILE%` | caught |
| `/home/k/x` in a subcommand's argument | caught |
| `/root/y` as the second item of a list | caught |
| `/homebrew/x`, `/rootfs`, `~web*`, `D:\tools\x` | allowed |

It misses rare spellings such as `$env:APPDATA`, `C:\Documents and Settings\k` and a quoted `'~/x'`. No bundled default has one, so this is a limit and not a finding.

**Files.** Only the files the brief names changed, plus the report. No test was touched. The comments in `check_data.py` are plain and true.

## D1

No findings. Each changed claim, checked against GitHub:

| Claim | Evidence |
|---|---|
| Since v2.15.1 the Sigstore bundle is attached | v2.15.1, v2.16.0, v2.17.0 and v2.17.1 each have `scaffold_gui-<version>.sigstore.json`. v2.15.0 doesn't. Each bundle holds SLSA v1 provenance for that release's wheel and sdist |
| `SHA256SUMS` is signed | `ssh-keygen -Y check-novalidate -n file` says `Good "file" signature` for all four, same key each time. `sha256sum -c` passes for the wheel, sdist and bundle of all four |
| Releases are immutable | `gh api .../releases/tags/<tag> --jq .immutable` is `true` for those four, which are all the releases since, and `false` for v2.15.0 |
| The suites also run on Linux and macOS | `ci.yml:127` and `:165` list all three systems for all six suites. In run 51067921305 all 12 Linux and macOS jobs that run them (Python 3.10 to 3.14, and the oldest PySide6) are green |
| 2.17.0 was stress-tested on Linux | First paragraph of the v2.17.1 entry in `CHANGELOG.md` |

- Nothing is said twice in `SECURITY.md`: the old provenance bullet was extended. README line 94 names the same files, for people who download them.
- Lost from the removed bullet: only the plan, now done, and why Scorecard didn't count it. The latest Scorecard log lists four results and none is about signed releases, so removing it from that list is right.
- README line 565 now agrees with line 150.
- `check_repo.py` in a separate worktree: `0 problem(s)`.
- Only `README.md`, `SECURITY.md` and the builder's report changed.

## Tests, first look

The six suites and the fuzzer ran together on B1 as `nobody`, each in its own copy.

| Suite | B1 | Base `fd2c97e` (from the brief) |
|---|---|---|
| smoke | 116/116 | 116 |
| security | 402/402 | 402 |
| preset validation | 65/65 | 65 |
| examples | 52/52 | 52 |
| manual | 62/62 | 62 |
| functional | 4335/4335 | 4335 |
| fuzz | 19/19 | not given |

- Section 197 is unchanged and passes. The builder's 4333 for functional is the root number.
- `check_repo.py`: 0 problems. `check_data.py`: 573 files, 0 problems. `check_types.py`: 190 errors, all in the baseline. Both ruff commands: `All checks passed!`
- No suite loads a preset saved on an older bundled schema, so none of them can see finding 1.

## Not checked

- Docker on Windows and macOS, and a Windows daemon for `--cpu-count` and `--cpu-percent`.
- A push to a real registry, a real Galaxy server, a remote Ansible host.
- `run --use-api-socket` was accepted, but the container didn't start because the test daemon's socket was elsewhere.
- Who owns the key behind `SHA256SUMS.sig`, and `gh attestation verify`.
