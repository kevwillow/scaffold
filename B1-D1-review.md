# Review B1 and D1

**Job:** review of two finished branches, one report. **Model:** claude-opus-5-6.
**Start from:** `git fetch --unshallow origin 2>/dev/null; git fetch origin && git switch -c claude/sc1223-B1-review origin/claude/sc1223-B1`. The base of both changes is `fd2c97e`.
**Rules:** `common-review.md` beside this file. Read it first and follow it. Your report is `reports/sc1223-B1-review.md`. Line 4 is `Verdict: B1 PASS` or `FAIL`, line 5 is `Verdict: D1 PASS` or `FAIL`.

## B1: the docker, docker-compose, docker-buildx and ansible schemas, and one new check in `check_data.py`

`git diff fd2c97e 5bbca980f527c329be4efea12e6ce9709241ee98 -- . ':!reports'`. Risk: medium.
**Its brief:** `git show 5e837131df7171cee28d50464d1765e44660df02:B1.md` (branch `claude/sc1223-specs`). **Its spec:** `git show 7ab2b502345888c449fed51095be9cfb7ceae419:reports/sc1223-plan.md | sed -n '347,974p'` (branch `claude/sc1223-plan`).

The schemas are big, so compare them with a script, not by eye: load the old and the new JSON, and list every argument that was added, removed, moved, or changed in any key. Then judge that list.

Try hardest at:
- **Lost or changed without saying so.** Every removed flag must be one the tool refuses or that has a named replacement. Four flags became true/false choices (`--sig-proxy`, `--human`, `--orphans`, `--interactive`): build commands with each value and run them against the real tool.
- **`dangerous` and `password`.** Compare with the spec's lists: nothing missing, nothing lost that was marked before, and no mark on something people use every day.
- **Commands with fields filled in, not only empty ones.** For each schema build a few realistic commands through `scaffold.ToolForm` (docker run with ports, a volume and a name; compose up with a build; buildx build with a builder; galaxy install from a file; vault encrypt; a playbook with an inventory) and check that the real tool parses them. Ansible can run for real on localhost.
- **Descriptions.** Each names the tool's own default. Check 25 of them, picked at random, against `--help`, the docs or the source. Check every environment variable named in the docker-compose descriptions.
- **The new check.** Does it miss a home path (`/Users/x`, `C:/Users/x`, `%USERPROFILE%`, a default inside a list, a subcommand's argument)? Does it refuse a good default (`/homebrew/x`, `/rootfs`, `~web*`, a Windows path elsewhere)? Plant one of each.
- **A user's own saved preset** made on the old schema: load one with a moved flag, a renamed flag and a ticked `--sig-proxy`. Say exactly what the user sees and what gets sent. It must not crash or send something different without a word.

## D1: two corrected claims in SECURITY.md and README.md

`git diff fd2c97e 2a95939b6d6bff7f5a08bbe83acd74c91710e25b -- . ':!reports'`. Risk: low.
**Its spec:** the same plan, `sed -n '1882,$p'`. Check each changed sentence against GitHub (`gh api`, or curl if gh isn't allowed) and `ci.yml`: is it true, for every release from v2.15.1 on? Is anything said twice, or lost from the bullet that went away? Use a separate worktree for this branch. `check_repo.py` is the only test it needs.
