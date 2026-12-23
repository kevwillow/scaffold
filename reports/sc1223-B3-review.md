# sc1223 B3 review: ssh, scp, rsync, tar, find, git, ncat, ping, aircrack-ng, airodump-ng

Status: DONE
Verdict: B3 PASS

- Model: my session settings don't allow a model id in pushed files, so it's in my final message.
- Reviewed: `2625516b392e6ff9ff6b9f73c89eed33cde8829c`, base `a7d7deb`.
- Merge tested: `2625516` with `90e55d6`, in a temp clone. It merges with no conflict.

## Second look

Commit `4f389e6174e13e9756d658e00e7f8009ced9699a`. Since the first review it changes three lines in `ncat.json` and `find.json`, plus the builder's report. This section is about that commit. Everything below it is the first review of `2625516`, left as it was.

Correction to finding 1: the builder had said it left out `--proxy-auth`, in its final message to the maintainer. It was only missing from the report file, which is all I could see.

### Findings 1 to 5

| Finding | Result |
|---|---|
| 1. ncat `--proxy-auth` | Fixed. The type is `password` |
| 2. find `-L` with Delete | Fixed. The description says it also deletes inside folders that links point to |
| 3. find `-daystart` | Fixed. The description says it counts from the end of today, and that `+N` can match files up to a day newer. That's what I saw in the runs |
| 4. Own cascades stop | Answered. The draft CHANGELOG line names all seven tools |
| 5. Old rsync presets | Answered. The same line names the three flags and says to clear them |

I ran all 1,152 old-preset and history loads again. Nothing is refused, and nine tools give the same result as before. ncat has one new difference: the old `--proxy-auth` value isn't loaded.

### The "Spec, step by step" table

It's true. I compared every Done row with the schemas at `a7d7deb` and at `4f389e6`: no default is left in the ten schemas, the marks are the ones listed and none was lost, `--proxy-auth` is the only argument that changed type, and the version notes, deprecated fields, `-o` examples and "not in the 1.7 release" notes are there.

The Skipped rows that rest on a claim, tried in temp copies of the schemas:

| Skipped | Reason given | What happened |
|---|---|---|
| aircrack-ng `-n` as an enum | a saved 100 wouldn't load | True, and it's worse than that. A saved 128 is refused too, and 128 was the old default |
| ncat `--wait` with `min` 1 | a saved 0 would be raised with no word in the window | True. It sends `--wait 1`, and only the terminal says so |
| ping limits | a saved value over the limit would be changed | True. `-l 70000` becomes `65500` |
| rsync `--help` and `--version` | a saved preset would become a real transfer | True for `--help`: it sends `rsync a b`. `--version` works the same way |

The others are optional in the spec, or settled by the brief. The table doesn't list the spec's notes on flag combinations, such as `--max-conns` needing `--listen`. The spec doesn't ask for a change there.

### An old ncat preset with a proxy login

Saved with the base schema, then used on the final code. Same results on the branch and on the merge with `3d20798`.

| Step | Sent | Shown | Stored | What the user is told |
|---|---|---|---|---|
| Loaded in the form | no | no | - | "saved with a different schema version. Some fields may not have loaded." |
| Restored from history | no | the old row still shows it | - | "password fields must be re-entered" |
| Headless cascade, real and dry run | the step doesn't run | no | - | `preset schema changed for step 1`, exit 2 |
| Saved again | - | - | no | |
| Saved again, then a headless cascade | no | no | - | nothing more. The note came when the preset was loaded |
| Typed again and run | yes | `********` | not in presets or history | |

Two small things are left. Neither blocks the merge.

- **Low: logins saved before this change stay where they are.** An old preset file keeps its login until it's saved again, and an old history row keeps showing it until the history is cleared. A schema can't change that. The CHANGELOG line should say so.
- **Low: a preset with no schema hash, or with the placeholder `00000000`, isn't stopped in a headless cascade.** ncat then runs without the login and nothing says why. Scaffold writes a real hash whenever it saves a preset, so this needs one made by hand or by something else. It comes from how `scaffold.py` treats every password field, so it isn't for B3.

### Merge with `3d20798`

No conflict. `check_data.py` (573 files, 0 problems), `check_repo.py`, `check_types.py` and both ruff commands pass on the merged tree. All seven suites as `nobody`, each in its own copy:

| Suite | Result |
|---|---|
| smoke | 116/116 |
| security | 402/402 |
| presets | 65/65 |
| examples | 52/52 |
| manual | 62/62 |
| functional | 4461/4461 |
| fuzz | 19/19 |

Functional is the same as the 4461 the brief gives for `3d20798`.

## First review

One thing to fix before merging: finding 1. It's one word in `ncat.json`, plus a line in the builder's report. It isn't new breakage, the base has it too. It fails because the spec asks for it by name and the builder's report never says it was skipped. Everything else I tried works.

## Findings

### 1. Medium: ncat's `--proxy-auth` is still plain text, and the report doesn't say so

`scaffold_data/tools/ncat.json:372`, `"type": "string"`.

Spec step 4 says to "make ncat's `--proxy-auth` a `password`", and the ncat section repeats it. The branch doesn't do it. It isn't under the builder's open questions or "Not tested" either.

So a proxy login is shown in the form and the command preview, and saved in presets and history. I saved a preset with one set:

```
{'--proxy': '127.0.0.1:1', '--proxy-auth': 'u:p'}
masked display: ['ncat', '--proxy', '127.0.0.1:1', '--proxy-auth', 'u:p', 'h']
```

I looked for a reason to leave it, and the rule about old presets isn't one. With the type changed to `password` in a temp copy, the old preset loads with no popup. The login isn't sent, and the status bar shows the "saved with a different schema version, some fields may not have loaded" note.

Fix: set the type to `password`.

### 2. Low: `-L` with `-delete` deletes outside the search folder, and the form doesn't say so

`scaffold_data/tools/find.json`, `-L`. On the base this combination always failed (`unknown predicate '-L'`). Now it runs. With a link in the search folder that points to `out/`:

```
before  find -name *.log -delete -L   exit 1, nothing deleted
now     find -L -name *.log -delete   exit 0, also deletes out/x.log and out/od/y.log
```

It asks first, but the question only names `Delete (-delete)`. Fix: one sentence in the `-L` description, such as "With Delete, this also deletes inside folders that links point to."

### 3. Low: `-daystart` can delete up to a day more than before

`scaffold_data/tools/find.json`, `-daystart`. It had no effect on the base, because it came last. Now it works, and find counts from the end of today, although its own man page and this form say "from the beginning of today". A file from 23:00, 31 days ago:

```
before  find -type f -mtime +30 -delete -daystart   deletes nothing
now     find -daystart -type f -mtime +30 -delete   deletes it
```

It works the other way too: `-mtime 0` now leaves a file from yesterday 23:50 alone. It asks first. Fix: say in the description that with `+N` it can match files up to a day newer.

### 4. Low: a user's own cascades stop until their presets are saved again

`-oStrictHostKeyChecking`, `-3`, `--force-local` and `-z` change the schema hash for ssh, scp, tar and ncat, on top of find, git and aircrack-ng. An old preset for any of the seven stops a cascade with exit 2 and `preset schema changed for step 1`. I ran five of them: find, ssh, scp, tar and ncat. After saving the preset again it runs. The builder's report says this, but the draft CHANGELOG line doesn't. It should.

### 5. Low: an old rsync preset still can't use `--daemon`

Old presets store the three old defaults, so `--daemon` still fails there with `--modify-window: unknown option (in daemon mode)`. That's the same as before. Clearing the three fields fixes it. Worth a few words in the CHANGELOG.

## 1. find

I ran 650 old presets with `-delete`: five sets of tests, each with every mix of up to three of `-L`, `-P`, `-maxdepth`, `-mindepth`, `-mount`, `-depth`, `-daystart`, `-exec` and `-not`. Each was saved with the old schema, loaded with the new one through `_apply_preset_from_path`, and both commands were run on fresh copies of the same folder with real files and links.

| Before | Now | Count | Why |
|---|---|---|---|
| ran | same files deleted | 108 | |
| refused | runs and deletes | 163 | `-L` or `-P`, now in a place find accepts |
| refused | runs, deletes nothing | 27 | same, nothing matched |
| ran | deletes more | 11 | `-daystart`, finding 3 |
| ran | deletes less | 11 | `-daystart` |
| ran | refused | 45 | `-not` used to negate the option after it. Now nothing follows it |
| refused | refused | 285 | the `-exec` and `-not` fields |

All 650 ask first. I pressed the real Run button for three of them: the question comes up, No starts nothing, and Yes on the `-L` one deleted the file behind the link.

One more change needs the test typed in Additional Flags. With Not and Mount (or Depth) ticked and `-name keep.txt -delete` in Additional Flags, the old command was `find -not -mount -name keep.txt -delete`, which deleted nothing. Now it's `find -mount -not -name keep.txt -delete`, which deletes everything except `keep.txt`. That's what the form reads like, and it asks. With Daystart or Max Depth instead, the result is the same as before.

What I would do with the builder's questions:

1. `-not`: keep it, deprecated. Removing it would drop the "not" from an old preset and leave `-delete` on.
2. `-L` and `-P`: keep the new order. They only failed before, so nobody relies on the old result. Add the sentence from finding 2.
3. `-daystart`: keep it first, because at the end it does nothing. Fix the description, finding 3.

## 2. Old presets and history

1,152 loads across the ten tools and all four git subcommands, half through the preset loader and half through the history dialog: untouched, every field alone (every choice of each enum), every boolean at once, every field at once. No popups, none refused. The untouched form sends the same command for all ten.

Every difference in the command:

| Tool | Difference | Reason |
|---|---|---|
| git, all four subcommands | the global `--verbose` is gone | git answers `unknown option: --verbose` |
| aircrack-ng | the `--combine` value is gone | aircrack-ng refused it. The old preset now runs without the combine, with the schema note |
| find | same words, new order | section 1 |

The bundled presets send the same as before, except the six rsync ones. They lose `--modify-window 0`, `--port 873` and `--timeout 0`.

## 3. The real tools

OpenSSH 9.6p1, rsync 3.2.8, tar 1.35, find 4.9.0, git 2.43.0, ncat 7.94, aircrack-ng 1.7+git20230807.

- Every empty form is only the program, plus the subcommand for git.
- ssh to a local sshd with a key: `accept-new` logs in and prints `hello`. The next login with no option works. `yes` with an unknown host is refused. `-oProxyCommand=ncat 127.0.0.1 2222` logs in. The new host key field wins over the same option in `-o`, as its description says.
- scp: download from that sshd, and remote to remote with `-3`. Both files arrive.
- rsync over ssh to `root@127.0.0.1:<path>`: the same files arrive on both versions.
- rsync `--daemon`: the base gives `--modify-window: unknown option (in daemon mode)`. Now it starts and keeps running until I stop it.
- `git commit --message "#123 fix"`: the base gives `Aborting commit due to empty commit message.` Now it commits.
- `git clone` with `clone.defaultRemoteName=up`: remote `origin` before, `up` now. `git push --force-with-lease` to a local bare repo works.
- tar: `b-12:00.tgz` fails without `--force-local`, and is written and listed with it. `-I "gzip -1"` works.
- ncat `-z`: exit 0 on an open port, 1 on a closed one. A plain send arrives.
- aircrack-ng: `--cpu-detect` and `--simd-list` run without a file. `-R` now gets as far as `Failed loading session file`, where the base said `This option must be used alone!`. `-C` with two addresses is accepted.
- airodump-ng: `-r` gets as far as opening the file with no interface. `--ht20`, `--ht40+` and `--ht40-` reach the interface lookup.

## 4. The marks

Each new mark is deserved: `-S` and `-T` (scp), `--rsync-path`, tar `-I`, find `-exec`, `-execdir` and `-ok`, five on git push, `--no-verify` on git commit, three on ncat, and the two new ssh and scp fields. One side effect of the brief's choice: `StrictHostKeyChecking` is marked as a whole, so picking the strict value `yes` asks too.

No bundled preset asks that didn't before. The four cascades that use these tools print the same dry run on both versions (`diff` is empty, all exit 0), with no step marked `[dangerous]`.

## 5. With A2 and B2 merged in

- Everyday groups that must not ask: 142 tries across the ten tools. One asked, `-n5` on git commit, where `-n` really is `--no-verify`. The rest stay quiet, including `-xzf`, `-czf`, `-xvjf`, `-avzP`, `-avze ssh`, `-NfL`, `-rpC`, `-lvnp 80`, `-kl 80`, `-am "x"` and `git log -n5`.
- Newly dangerous letters in a group, all caught: tar `-xIf`, `-xIzstd`, `-cI`. scp `-rT`, `-rTp`, `-CT`, `-rS`, `-rpS/x`. ncat `-le`, `-lve`, `-lkc`, `-lvkc`, `-ve/x`. git push `-uf`, `-fu`, `-qd`, `-nf`. git commit `-an`, `-anm`, `-nm`, `-qn`. tar's older `-U` is caught in `-xUf` too.
- A letter that is another flag's value isn't mistaken for a flag: `-lvpe`, `-amn` and `-cfU.tar` don't ask.

## 6. Defaults that were emptied

| Tool | Was sent | Tool's own default | What changes |
|---|---|---|---|
| rsync `--modify-window` | 0 | 0 | the result is the same. The remote side no longer gets the flag, and `--daemon` works |
| rsync `--port` | 873 | 873 for a daemon | with `host::module` and `--rsh`, the shell program sees `RSYNC_PORT=0`, not `873`. In daemon mode a port in the config file now counts: with `port=18731` there, the base listened on 873 and this branch on 18731 |
| rsync `--timeout` | 0 | 0 | nothing |
| git clone `--origin` | origin | origin, or `clone.defaultRemoteName` | your git setting now counts |
| git commit `--cleanup` | strip | whitespace for a message that isn't edited, or `commit.cleanup` | lines that start with `#` are kept |
| aircrack-ng `-n` | 128 | 128 | nothing, except that `-R` can run |
| aircrack-ng `-f` | 2 | 2. With `-K`: 5 for a 64-bit key, 30 with `-y` | a `-K` search tries more, so it can take longer |
| airodump-ng `--update` | 1 | every 0.1 s | the screen refreshes more often |
| airodump-ng `--berlin` | 120 | 120 | the extra counter in the header is gone |
| airodump-ng `--min-packets` | 2 | 2 | nothing |
| airodump-ng `--min-power` | -120 | -120 | nothing here. The 1.7 release doesn't have the flag |
| airodump-ng `--write-interval` | 5, with `--write` | 5 | nothing |
| airodump-ng `--min-rxq` | 0, with `--channel` | -1, off | the filter is off, not at 0. The 1.7 release doesn't have the flag |

The aircrack-ng and airodump-ng rows come from their source, 1.7 and master. The rsync and git rows come from runs, except `--timeout`, which I took from the spec.

## Done when

| Line | Result |
|---|---|
| Each empty form is only the program | yes, section 3 |
| The real tool accepts each changed or added flag | yes, section 3. find also accepts all 13 `-regextype` choices, and the `(jpg\|png\|gif)` example matches with `posix-extended` |
| `ping.json` still says it describes Windows ping | yes |
| The four cascades print the same dry run | yes, section 4 |
| Suites and checks pass | yes, below |

There are no new tests, as the brief says. To prove my own checks I put four old faults back: `-L` at the end, the `--modify-window` default, the `--cleanup` default, and no mark on ncat `--exec`. Each one brought back the old error, or the missing question.

Only the ten schemas and the builder's report changed. No test changed.

## Suites

Run as `nobody`, each suite in its own copy. Nothing failed.

| Suite | Base | Branch | Merged with `90e55d6` |
|---|---|---|---|
| smoke | 116 | 116 | 116 |
| security | 402 | 402 | 402 |
| presets | 65 | 65 | 65 |
| examples | 52 | 52 | 52 |
| manual | 62 | 62 | 62 |
| functional | 4378 | 4378 | 4418 |
| fuzz | 19 | 19 | 19 |

The base column comes from the brief and the shared rules, I didn't run the base. The 40 extra checks in the merge come with A2.

`check_repo.py`, `check_data.py` (573 files, 0 problems), `check_types.py` (nothing outside its baseline) and both ruff commands pass on the branch and on the merge.

## Not checked

- Windows ping, a wireless card, and an aircrack-ng 1.7 release build.
- An aircrack-ng key search with and without `-f 2`.
- Password logins for ssh and scp.
- How the new find form looks on screen.
- Presets that mix more than three of the nine find options.
