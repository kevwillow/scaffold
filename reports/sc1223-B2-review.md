# Review of sc1223 B2: ffmpeg, yt-dlp, wget, pandoc, openclaw

Status: DONE
Verdict: B2 PASS

Model: given in the final message, because this session's setup doesn't allow a model id in pushed files.
Commit reviewed: cc57f25b64d5c57aa2866094cb2e2258afc8db90 (last code commit a234c0f), base 7720a64.

Nothing has to be fixed before merging. There are two low findings, both wrong or misleading help text.

## Findings

1. **Low. `scaffold_data/tools/openclaw.json:1872`, `channels login --channel` contradicts itself.** The text is "Channel to log in to (default whatsapp). Default: the configured channel." The first half is no longer true. `openclaw channels login --help` says "auto when only one is configured". Run with an empty home, `channels login` answers "No configured channel supports login", while the old form's `channels login --channel whatsapp` offers to install the WhatsApp plugin. Fix: drop "(default whatsapp)".
2. **Low. `scaffold_data/tools/ffmpeg.json:265`, `-noaccurate_seek` says "with -ss", but the form's `-ss` goes after `-i`, where this switch does nothing.** Frames from a 2 second clip on 9.1: `-ss 1.5` after `-i` gives 12 with and without it; `-sseof -0.5` gives 12 without it and 14 with it. The option works, the text names the wrong field. Fix: say `-sseof`.

## 1. Old presets and history

I saved 1,995 presets through the base schemas: every subcommand untouched, with every boolean flipped, with every field filled, and each field alone with every choice, every example and the edge numbers (-1, 0, 1, min, max). Each was loaded on the base and on B2, as a preset (`MainWindow._apply_preset_from_path`) and as history (`MainWindow._on_show_history`).

```
n 1995 refused/boxes 0 base 0
hist!=preset 0
CHANGED {}            (no kept field came back with another value)
order surprises 0     (ffmpeg: moved options first, the rest in the old order)
```

Every difference in the command sent, against the same preset loaded on the base:

| Tool | No longer sent | Reason |
|---|---|---|
| ffmpeg | `-autorotate -autoscale -accurate_seek -auto_conversion_filters` | They only asked for ffmpeg's own default |
| ffmpeg | `-stats`, only when it was unticked before saving | An unticked box isn't saved, so the base ticked it again on loading. B2 keeps it off, which is right |
| ffmpeg | nothing, but input options now come before `-i` | The fix itself |
| yt-dlp | `--replace-in-metadata`, `--print-to-file` | One value where the tool needs 3 and 2. They always failed |
| yt-dlp | `--twofactor` | Now a password field |
| openclaw | `--update`, `gateway --restart`, `channels list --no-usage`, `cron run --force` | Removed. All but `--update` are refused by the tool |
| openclaw | the 10 masked values | Now password fields |
| wget, pandoc | nothing | |

Loading a preset says "saved with a different schema version" for ffmpeg, yt-dlp, pandoc and openclaw. wget's hash didn't change, and neither did what its presets send.

Two old openclaw presets now do something else, not just less. `gateway --restart` used to fail and now starts a gateway in the foreground. A preset with `--update` ticked used to start an update and now runs the chosen subcommand. The version note covers both for presets. Removing the flags is what the spec asks.

## 2. What a user loses

The 10 masked openclaw fields: `setup --remote-token`; `onboard --token`, `--gateway-token`, `--gateway-password`, `--remote-token`; `gateway --token`, `--password`; `channels add --token`; `tui --token`, `--password`. I read each one's help in 2026.12.18. All are real secrets, so none is masked wrongly. `onboard --token-provider`, `--token-expires-in` and `gateway --password-file` hold no secret and stayed plain. `yt-dlp --twofactor` is a one-time code, so masking is right.

A typed value is still sent, shows as `********` in the preview and isn't in the saved preset. Checked for `gateway`, `channels add` and `onboard`.

The cost: a saved gateway or tui preset no longer carries its token, so it must be typed again. `gateway --password-file` can still be saved.

`channels add --token` now needs `--channel`, and `yt-dlp --password` needs `--username`. The tools refuse either one alone, so nothing that worked is lost.

## 3. The real tools

Commands built by the form, run on ffmpeg 9.1 and 6.1.1, pandoc 3.15 and 3.1.3, wget 1.25.0 and the installed 1.21.4, yt-dlp 2026.12.12, openclaw 2026.12.18.

- Empty forms: all 74 send only the program and subcommand.
- ffmpeg wav to mp3 and mp4 to mp4: exit 0 on both versions, where the base exits 234 (9.1) and 8 (6.1.1) with no file.
- pandoc to html and docx: exit 0 on both. wget: same md5 as the source on both. yt-dlp: same md5 as the source, and mp3 extraction works.
- openclaw: `setup --baseline` exits 0 and writes `openclaw.json`. With every field filled plus an unknown flag, 70 of 70 subcommands stop only at the unknown flag.
- Every other ffmpeg, wget, pandoc and yt-dlp field was run alone. On the newer versions no option was unknown or on the wrong side of `-i`; what failed did so because of my sample value or this machine (no GPU, no LaTeX, no IPv6). On the older ones the unknown options are exactly those whose text names a newer version.

**ffmpeg order.** I put each of the 22 options after `-i` on both versions. 9.1 refuses all 22 with "cannot be applied to output url". 6.1.1 refuses 20 the same way and doesn't know `-drop_changed`. It lets `-apply_cropping` through there, but that isn't an option of its own, and the text says it needs a newer ffmpeg. So none of the moved options also has to work after `-i`. `-noautoscale` is an output option and is rightly left after `-i`.

`-dump_attachment x.bin` is accepted, but ffmpeg then stops with "File exists" on 9.1 and writes no output on 6.1.1 for a file without attachments. The builder's report says so for 9.1.

## 4. The marks

19 in openclaw, plus `-y`, `--force-overwrites`, `--exec`, wget `--execute`, and pandoc `--filter`, `--lua-filter`, `--pdf-engine-opt`. Each one deletes, overwrites, kills a process, loads code, skips a confirmation or needs admin rights, so each is deserved. I found none missing among the fields these forms have, apart from those the spec chose to leave unmarked.

No bundled preset uses a marked flag, and no untouched form asks. Both cascades dry-run with exit 0 without `--allow-dangerous`:

```
[dry run] step 1 (pandoc): pandoc --from=markdown --to=pdf --output=output.pdf --standalone --variable=geometry:margin=1in --toc --number-sections in.md
[dry run] step 2 (pandoc): pandoc --from=markdown --to=docx --output=output.docx --standalone --toc in.md
[dry run] step 1 (yt-dlp): yt-dlp --output '%(playlist)s/%(playlist_index)03d - %(title)s.%(ext)s' --no-overwrites --yes-playlist --download-archive archive.txt --embed-thumbnail --embed-metadata --ignore-errors http://127.0.0.1:8931/feed.xml
[dry run] step 2 (yt-dlp): yt-dlp --output %(title)s.%(ext)s --extract-audio --audio-format mp3 --audio-quality 0 --embed-thumbnail --embed-metadata http://127.0.0.1:8931/feed.xml
```

The playlist cascade also ran for real against a local feed, without asking: two mp4 files, two mp3 files and the archive file.

## 5. `-max_error_rate`

- ffmpeg doesn't refuse 1.0001. Both versions exit 0 with it, and with 5. On a damaged file 1.0001 behaves like 1. So the limit lets nothing bad through.
- 0.6667 survives: all 396 ffmpeg presets saved with it kept it, and it is sent as `0.6667`.
- A negative value can still be typed, and ffmpeg then exits 69. The base allowed that too.

## 6. Emptied defaults

Nothing changes about overwriting files or following redirects: none of the emptied defaults touched either. ffmpeg without `-y` still refuses an existing file.

Where behaviour changes:

| Field | Change |
|---|---|
| ffmpeg `-stats` | No progress lines at a quiet log level (0 lines, 1 with `-stats`) |
| wget `--read-timeout` | `--timeout` now works. Against a stalled server with `--timeout=2`: gives up after 2.0 s, where the base was still waiting when I stopped it at 8 s |
| wget `--tries`, `--level` | The user's `.wgetrc` now counts |
| yt-dlp, all 13 | The user's config file now counts, `-o` above all |
| pandoc, all 15 | A `--defaults` file now counts. Runs on pandoc before 3.4 work |
| openclaw `channels login --channel` | No longer picks WhatsApp (finding 1) |

Everywhere else the tool's default is what was sent:

- ffmpeg: same frame hashes with and without the old values, both versions, constant and variable frame rate, also with `-r 10` and `-fps_mode cfr`. That covers `-frame_drop_threshold`, where the manual and the source disagree.
- pandoc: same html, markdown, rst, latex, plain and org output, both versions.
- yt-dlp: read from its own option parser. `--fixup` is unset there, which the spec says means `detect_or_warn`.
- openclaw `onboard --reset-scope`: its source has `resetScope ?? "config+creds+sessions"`, the value the form sent.
- The other openclaw defaults and wget's: from the help text and the spec, not from a run.

## Done when

| Line | Result |
|---|---|
| Each empty form is only the program and subcommand | Yes, 74 of 74 |
| One simple job per tool gives a correct file | Yes, on every version claimed |
| Both cascades dry-run without the default flags | Yes, lines above |
| The tool accepts each changed or added flag | Yes, section 3. Also the replacements the text names: `--color`, `--xff`, `--use-extractors`, `--playlist-items ::-1`, and the two removed yt-dlp flags typed as extra arguments |
| Suites, checks and ruff pass | Yes, below |

| Suite, as `nobody` | Base | B2 |
|---|---|---|
| smoke | 116 | 116/116 |
| security | 402 | 402/402 |
| preset validation | 65 | 65/65 |
| examples | 52 | 52/52 |
| manual | 62 | 62/62 |
| functional | 4378 | 4378/4378 |
| fuzz | 19 | 19/19 |

The base column is from the brief and the builder's report. `check_repo.py`: 0 problems. `check_data.py`: 573 files, 0 problems. `check_types.py`: 190 errors, all in the baseline. Both ruff commands pass.

Only the five schemas and the builder's report changed. No test was touched. The builder added no tests, as the brief decided, so there was no new check to prove. The base fails the empty-form and ffmpeg checks above.

## Not checked

- Real sites, GPU decoding, PDF output, Windows and macOS.
- openclaw past its option parser, apart from `setup --baseline` and a few runs in an empty home.
- yt-dlp before 2026.12.12 and openclaw before 2026.12.18. The forms claim only those versions.
- The base suites weren't run again.
- The form's look beyond one screenshot of ffmpeg's first screen, where `-i` and the output are still on top.
