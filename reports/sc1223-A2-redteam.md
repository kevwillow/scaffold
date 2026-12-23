# sc1223 A2 red team: a dangerous short flag inside a group

Status: WORKING
Model: claude-fable-5-2 (the id this session is configured for)
Code under attack: 0bfc32d28e71a4f2598b1e9525efedd0afb4da9e (`scaffold.py` is identical at the branch tip f5287c7)
Base of the change: f7a1724

## Progress

- Read the spec, the diff of `scaffold.py` against f7a1724 and section 305.
- Full run of the branch tip as `nobody`, each suite in its own copy: smoke 116, security 402, presets 65, examples 52, manual 62, functional 4418, nothing failed.
- Running: functional on the old `scaffold.py` with the new tests, to see section 305 fail.
- Attacking the rule with a harness (tokens through `ToolForm.dangerous_summary`) and with real tools in temp folders.

This report says only whether the group rule holds. By the rules of the run, anything else goes to the coordinator in the final messages and is neither listed nor counted here.
