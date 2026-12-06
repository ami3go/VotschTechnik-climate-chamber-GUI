# Running CI locally

`scripts/ci_local.py` runs the repository's GitHub Actions jobs on your own
machine, so a failure shows up before you push. It reads the steps **directly
from `.github/workflows/*.yml`** (it cannot drift from CI) and runs them in
order in a **throwaway copy of your working tree** (uncommitted changes
included), in a clean environment like a fresh runner: temporary `HOME`, no
`CHAMBER_*` variables, no hardware, HIL PIN or credentials. Nothing is written
to your checkout.

```bash
python scripts/ci_local.py list                       # jobs and how many steps run locally
python scripts/ci_local.py run --quick                # every runnable job except the long ones
python scripts/ci_local.py run                        # everything runnable (adds the combined suite etc.)
python scripts/ci_local.py run web-gui-demo           # one workflow
python scripts/ci_local.py run h02-simulation-ci:h02-regression
python scripts/ci_local.py run --dry-run hil-pin-ci   # show the commands only
```

Runs on **Linux, macOS or WSL** (steps are run with Bash); on native Windows
`list` works but `run` refuses with a message. Needs the project virtualenv (`python setup_environment.py --with-tests`, plus
`--browser` for the Chromium jobs; or `--venv PATH`). Logs of every step go to
a temporary directory (or `--logs DIR`); on a failure the last lines are
printed and the working copy is kept for inspection. Each job is bounded by its
workflow's `timeout-minutes`; a hung step is killed.

## What it does and does not cover

| Runs | Does not run (skipped, with the reason shown) |
| --- | --- |
| Python/Bash `run:` steps: `ruff`, `unittest`, `pytest`, `compileall`, JSON/Bash syntax checks, the watchdog-wrapped suites | Actions (`uses:` checkout, setup-python, artifact upload) |
| `ubuntu-latest` jobs exactly as CI runs them | PowerShell steps and anything Windows-only |
| `windows-latest` jobs as a **Linux stand-in**: their Python steps still catch logic errors | dependency installs (the environment is assumed ready; `--install` runs them) |
| | jobs that download wheels or build the frozen bundle: `w02-release-validation` closure jobs, `windows-packaging`, the `release-build` bundle job, `dependency-audit`, `setup-environment-ci` |

A command that runs **zero tests** is reported as a failure, never a pass.

**A green local run is not a green CI run.** It does not reproduce Windows-only
problems: file locking while a temporary directory is removed, CRLF checkouts,
slower runners and their timeouts, or `os.name` branches. Those failed in CI
before and still need the Windows jobs. For the frozen Windows bundle use
`scripts/windows_bundle_qa.ps1` on a Windows machine (see
[WINDOWS_BUNDLE_QA.md](WINDOWS_BUNDLE_QA.md)).

## Typical use

- Before pushing: `python scripts/ci_local.py run --quick`.
- Before opening a PR that changes safety, security or packaging code:
  `python scripts/ci_local.py run` (adds the combined suite, which is the one
  that gates merges).
- After a CI failure: `python scripts/ci_local.py run <workflow>:<job>` to
  reproduce that job's steps, then read the log it prints.
