# Releasing Scaffold

Releases are cut from pioneer, where the signing scripts live. The Release
workflow ([.github/workflows/release.yml](.github/workflows/release.yml)) stops
at a draft, so `SHA256SUMS` is signed before anyone can download the release.

First, **merge the release PR.** The version in `pyproject.toml`, `scaffold.py`
and `tests/test_functional.py` is bumped, and the CHANGELOG's newest section is
`[vX.Y.Z]` with a date. The workflow refuses a tag that doesn't match both.

## One command

```bash
bash ~/review-fixes/signing/release.sh <repo path> <version>
```

It signs and pushes the tag, waits for the workflow's draft release, runs
`sign-release-files.sh` on it and asks before publishing. Then approve the PyPI
upload: open the newest run at
https://github.com/kevwillow/scaffold/actions/workflows/release.yml, press
**Review deployments**, tick `pypi` and press **Approve and deploy**.

## Step by step

The fallback when `release.sh` can't run, or stops partway.

1. **Sign and push the tag:**

   ```bash
   bash ~/review-fixes/signing/release-tag.sh <repo path> <version>
   ```

   The tag push starts the Release workflow. It checks that the tag's commit
   is on `main`, builds the wheel and sdist, installs and runs them on Linux,
   Windows and macOS, records SLSA build provenance, and creates a **draft**
   release with the wheel, the sdist, the provenance's Sigstore bundle
   (`.sigstore.json`) and `SHA256SUMS` over all three. It publishes nothing.

2. **Sign the files and publish:**

   ```bash
   bash ~/review-fixes/signing/sign-release-files.sh kevwillow/scaffold v<version>
   ```

   It checks the draft's files against `SHA256SUMS`, signs `SHA256SUMS` on the
   Ledger, uploads `SHA256SUMS.sig` and asks before publishing. Immutable
   releases are on, so nothing can be added once the release is published.

3. **Approve the PyPI upload.** Publishing starts the workflow's PyPI job. It
   downloads the release's wheel and sdist, checks them against `SHA256SUMS`
   and uploads exactly those files to
   [scaffold-gui](https://pypi.org/project/scaffold-gui/). Approve it as in
   [One command](#one-command).

Publish with your own token (`gh` or the website). A release published with a
workflow's `GITHUB_TOKEN` doesn't start the PyPI job.

## If something fails

- **The draft run fails before a draft exists:** re-run the failed jobs from
  the Actions page. If the fix needs a code change, the tag has to point at the
  fixed commit: nothing was published, so delete the tag and start again.
- **A draft exists but has to be rebuilt:** delete the draft, then re-run the
  workflow. It refuses to add files to an existing release, so a signature can
  never end up over different files.
- **The PyPI job fails:** re-run it from the Actions page. `skip-existing`
  makes a repeat upload a no-op.
