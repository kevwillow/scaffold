# Contributing to Scaffold

Thanks for helping. Scaffold is maintained by one person, so small, focused changes are the easiest to review.

## Reporting a bug or asking for a feature

Open an issue at https://github.com/kevwillow/scaffold/issues. Include the Scaffold version, your OS and Python version, the steps to reproduce it, and the schema, preset or cascade file involved if there is one.

Security problems go through [SECURITY.md](SECURITY.md) instead, never a public issue.

## Proposing a change

1. Fork the repo and branch from `main`.
2. Make one change per pull request: one fix, one feature, or one test addition.
3. Open a pull request against `main`. CI runs the six test suites on Windows, macOS and Linux across every supported Python version, plus CodeQL, Ruff, Bandit, mypy, pip-audit and the workflow checks. A PR merges only when CI is green.

## Rules the code follows

- **One file.** All application code lives in `scaffold.py`; see "Why One File" in the README.
- **PySide6 is the only runtime dependency.** No other GUI framework and no new runtime packages.
- **Python 3.10 or newer.**
- **No shell.** Commands go to `QProcess` as an argument list. Never `shell=True`, `eval`, `exec` or `os.system`; CI fails if any appear.
- **Offline.** No network calls at runtime.
- **The schema format is stable.** A change to argument fields updates `ARG_DEFAULTS`, `normalize_tool()`, `validate_tool()`, `schema.md` and the prompt files together.
- Ruff (the rules CI runs) and Bandit must pass.

## Tests

**Every bug fix comes with a test that fails without the fix, and every new feature comes with tests that cover it.** A PR without them needs a stated reason.

The suites are plain Python scripts with their own `check()` helper, not pytest. Run them from the repo root:

```bash
pip install PySide6
python tests/test_smoke.py
python tests/test_functional.py
python tests/test_security.py
python tests/test_preset_validation.py
python tests/test_examples.py
python tests/test_manual_verification.py
```

New sections in `tests/test_functional.py` go at the end, numbered after the current last one.

## License

By contributing, you agree that your contribution is licensed under the project's license, the [GNU AGPL v3](LICENSE).
