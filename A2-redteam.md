# Red team A2: get a dangerous flag past the new check

**Job:** red team. **Model:** claude-fable-5-2. You change no code.
**Start from:** `git fetch --unshallow origin 2>/dev/null; git fetch origin && git switch -c claude/sc1223-A2-redteam origin/claude/sc1223-A2`. The change is `git diff f7a1724 origin/claude/sc1223-A2 -- scaffold.py`.
**Rules:** `common-review.md` beside this file. Read it first and follow it. Your report is `reports/sc1223-A2-redteam.md`. Skill: `red-team-a-subsystem`.
**What it is for:** Scaffold is a form for command-line tools. A schema can mark a flag as dangerous, and then Scaffold shows it red, asks before it runs, and stops a headless run without `--allow-dangerous`. This is our own open-source app and our own guard: we want it to catch mistakes. The change makes it also read a short group such as `-rf` letter by letter.
**The rule it should follow:** `git show 7ab2b502345888c449fed51095be9cfb7ceae419:reports/sc1223-plan.md | sed -n '181,268p'` (after `git fetch origin claude/sc1223-plan`).

## PRIVATE, read twice

The gap with short groups is public already. **Every other way past the check is not.** Those go only in your final messages, never in the report, a commit, a test name or a file, not even as a count. The report says only whether the group rule itself holds, with its evidence.

## Attack

1. The group rule itself: where a group holds a dangerous letter and isn't caught. Letters that take a value, letters with optional values, a flag with two arguments behind it, global and subcommand flags with the same letter, digits and punctuation in groups, `=`, quotes, tabs, Unicode dashes, a very long token, an empty one.
2. The path from the text box to the command: is what the check reads always what runs? Quoting, escapes, presets, cascade variables and captures put into Additional Flags, history, a retry, step-through.
3. A value that looks like a group, and a group that looks like a value.
4. Real tools: for each bundled schema with a dangerous short flag, does the real tool read the group the way the check does? Where it differs, which way does it err?

For each, say whether it needs a hostile preset or only a careless user, and what the user sees. Work only in temp folders.
