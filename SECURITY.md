# Security Policy

## Supported versions

Security fixes go into the latest release. If you're on an older version, please upgrade before reporting, since the issue may already be fixed.

## Reporting a vulnerability

Please don't open a public issue for a security problem.

Report it privately instead, using either of these:

- **GitHub private vulnerability reporting**: https://github.com/kevwillow/scaffold/security/advisories/new (or the repo's **Security** tab, then **Report a vulnerability**)
- **Email**: kev@gurutechnology.services

It helps a lot if you include the Scaffold version, your OS and Python version, the steps to reproduce it, and what an attacker could do with it. A minimal schema, preset or cascade file that triggers the problem is ideal.

Scaffold is maintained by one person as a hobby, so I can't promise a response time, but security reports get looked at before anything else. Once it's fixed, I'm happy to credit you in the changelog if you'd like.

## What counts as a security issue

Scaffold's job is to turn form fields into an argument list and hand it to `QProcess` without a shell. Things that break that promise are in scope, for example:

- getting shell syntax, an extra argument or a flag injected into the command through a field, a preset, a cascade variable, a cascade capture or the Additional Flags box
- a cascade or preset file that reads or writes outside the Scaffold folders without asking. A cascade can name a schema or preset by absolute path, so one you import or drop onto the window lists any such path and asks before loading. A cascade already in your `cascades/` folder, or one you run with `--run-cascade`, is treated as your own and loads without asking
- "Copy as Bash / PowerShell / CMD" output that a shell would interpret differently from what the preview shows
- a password value showing up unmasked in the preview, output, history or clipboard
- crash-recovery or history files that leak data to other users on the same machine

Some things are out of scope because they're how Scaffold is designed to work:

- **The program you run.** Scaffold doesn't sandbox the tool it launches. Once a command starts, that program has your user account's permissions.
- **Schemas you choose to load.** A schema decides which binary runs. Only load schemas from people you trust, the same way you'd only run their scripts.
- **Elevated runs.** When you tick "Run elevated", the command runs with the privileges you approved.

## How the code is checked

Every pull request and push to `main` runs these checks, and the CI and CodeQL workflows also re-run them weekly:

- the six test suites, including the dedicated security suite (`tests/test_security.py`), on Windows, macOS and Linux across every supported Python version, plus the oldest PySide6 version Scaffold supports
- CodeQL analysis of the Python code and of the workflow files themselves
- Bandit and Ruff static checks, and a repo check that `shell=True`, `eval`, `exec` and `os.system` never appear in the app
- `pip-audit` on every pinned dependency, and GitHub's dependency review on any PR that changes dependencies
- actionlint and zizmor on the workflows; every action is pinned to a full commit SHA and every Python dependency is pinned with hashes
- an OpenSSF Scorecard run on `main`
- a property fuzzer (Hypothesis) that throws malformed and hostile input at the validators, loaders and the "Copy as" quoting, and checks the quoting round-trips through a real shell back to the exact argument list
- Atheris fuzzing on ClusterFuzzLite (`tests/fuzz/atheris_*.py`) of the schema, preset and cascade loaders, the command line and the Additional Flags box: a short run on each pull request that touches them, and a longer one weekly
- mypy type checking against a baseline that can only shrink, and an informational coverage report on `scaffold.py`
- on a release tag, the published wheel and sdist carry signed SLSA build provenance (Sigstore), verifiable with `gh attestation verify`

## Not covered yet

Gaps the OpenSSF Scorecard still reports, and where each one stands:

- **Branch protection and code review**: repository settings the maintainer turns on; as a one-person project, PRs have no second approver.
- **Signed releases**: release builds carry SLSA provenance via `gh attestation verify`, but Scorecard only counts a signature or provenance file attached to the release. Planned: attach the Sigstore bundle to the next release and turn on immutable releases.
- **Pinned dependencies**: one CI job installs the newest PySide6 unpinned on purpose, to catch upstream breakage early. Everything else is pinned by hash.
- **OpenSSF Best Practices badge**: not applied for yet.
