"""Run this repository's GitHub Actions jobs on the local machine.

The portable ``run:`` steps are read straight from ``.github/workflows/*.yml``
(so this cannot drift from CI) and executed, in order, in a **throwaway copy**
of the working tree, including uncommitted changes, with a clean environment
like a fresh runner: temporary ``HOME``, no ``CHAMBER_*`` variables, no real
hardware, HIL PIN or credentials.

    python scripts/ci_local.py list
    python scripts/ci_local.py run                     # every runnable job
    python scripts/ci_local.py run --quick             # skip the long jobs
    python scripts/ci_local.py run web-gui-demo        # one workflow
    python scripts/ci_local.py run h02-simulation-ci:h02-regression

What it does NOT cover: ``windows-latest`` jobs run here as a Linux stand-in (their
Python steps still catch logic errors, but not Windows-only timing, file locking
or CRLF problems); PowerShell steps, actions (``uses:``), dependency installs,
and jobs that download wheels or build the frozen bundle are skipped. For the
frozen Windows bundle use ``scripts/windows_bundle_qa.ps1`` on a Windows machine.
"""
from __future__ import annotations

import argparse
import itertools
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - PyYAML ships with NiceGUI's uvicorn[standard]
    raise SystemExit("ci_local needs PyYAML (installed with the application's requirements); "
                     "run it with the project virtualenv") from None

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"

# Jobs that cannot run on a plain Linux machine without network or Windows.
NEVER_LOCAL = {
    "w02-release-validation:airgap-closure": "downloads the wheelhouse from PyPI",
    "w02-release-validation:reviewed-build-tools": "downloads build wheels (PowerShell install)",
    "windows-packaging:windows-freeze": "builds the frozen Windows bundle (PowerShell)",
    "release-build:windows-bundle": "builds the frozen Windows bundle (PowerShell)",
    "dependency-audit:audit": "needs network and pip-audit; runs weekly and on dependency changes in CI",
    "setup-environment-ci:setup": "creates a venv and installs from the network",
}
# Long jobs left out by --quick.
LONG = {
    "s2-02-regression-ci:combined-regression",
    "endurance:endurance",
    "h01-extended-ci:chromium-nicegui-e2e",
    "h02-simulation-ci:h02-chromium",
}
INSTALL = re.compile(r"\b(pip install|pip-compile|-m venv|setup_environment\.py|playwright install)\b")
EXPRESSION = re.compile(r"\$\{\{\s*(.*?)\s*\}\}")
WINDOWS_HINT = re.compile(r"\$env:|Get-Content|Get-ChildItem|\.venv/Scripts|\\\\Scripts\\\\|Set-Content")


@dataclass
class Step:
    name: str
    run: str
    shell: str = ""
    condition: str = ""
    env: dict[str, str] = field(default_factory=dict)
    uses: str = ""
    timeout_minutes: float | None = None


@dataclass
class Job:
    workflow: str  # file stem
    workflow_name: str
    job_id: str
    runs_on: str
    leg: dict[str, str]
    env: dict[str, str]
    steps: list[Step]
    timeout_minutes: float

    @property
    def key(self) -> str:
        return f"{self.workflow}:{self.job_id}"


def _legs(job: dict) -> list[dict[str, str]]:
    matrix = dict((job.get("strategy") or {}).get("matrix") or {})
    matrix.pop("include", None)
    matrix.pop("exclude", None)
    if not matrix:
        return [{}]
    keys = list(matrix)
    return [dict(zip(keys, map(str, combo)))
            for combo in itertools.product(*(matrix[k] if isinstance(matrix[k], list)
                                             else [matrix[k]] for k in keys))]


def _pick_leg(legs: list[dict[str, str]]) -> dict[str, str]:
    """Prefer a Linux leg, and the newest Python, since this machine is Linux."""
    linux = [leg for leg in legs if str(leg.get("os", "ubuntu")).startswith("ubuntu")]
    pool = linux or legs
    return sorted(pool, key=lambda leg: leg.get("python", leg.get("python-version", "0")))[-1]


def load_jobs(workflows: Path = WORKFLOWS) -> list[Job]:
    jobs: list[Job] = []
    for path in sorted(workflows.glob("*.yml")):
        document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for job_id, job in (document.get("jobs") or {}).items():
            leg = _pick_leg(_legs(job))
            runs_on = str(job.get("runs-on", ""))
            runs_on = EXPRESSION.sub(lambda m: leg.get(m.group(1).split(".", 1)[-1], m.group(0)), runs_on)
            steps = [Step(
                name=str(s.get("name", "")), run=str(s.get("run", "")), shell=str(s.get("shell", "")),
                condition=str(s.get("if", "")), env={k: str(v) for k, v in (s.get("env") or {}).items()},
                uses=str(s.get("uses", "")), timeout_minutes=s.get("timeout-minutes"))
                for s in job.get("steps", [])]
            jobs.append(Job(
                workflow=path.stem, workflow_name=str(document.get("name", path.stem)), job_id=job_id,
                runs_on=runs_on, leg=leg,
                env={**{k: str(v) for k, v in (document.get("env") or {}).items()},
                     **{k: str(v) for k, v in (job.get("env") or {}).items()}},
                steps=steps, timeout_minutes=float(job.get("timeout-minutes", 60))))
    return jobs


def substitute(text: str, job: Job, context: dict[str, str]) -> str | None:
    """Resolve ``${{ ... }}``; None when something cannot be resolved here."""
    unresolved = False

    def replace(match: re.Match) -> str:
        nonlocal unresolved
        expression = match.group(1)
        if expression.startswith("matrix."):
            value = job.leg.get(expression[len("matrix."):])
        elif expression in context:
            value = context[expression]
        elif expression.startswith("env."):
            value = job.env.get(expression[4:])
        else:
            value = None
        if value is None:
            unresolved = True
            return match.group(0)
        return value

    result = EXPRESSION.sub(replace, text)
    return None if unresolved else result


def evaluate_condition(condition: str, job: Job) -> bool | None:
    """Tiny `if:` evaluator for the forms the workflows use; None = unknown."""
    if not condition:
        return True
    match = re.fullmatch(r"\s*runner\.os\s*(==|!=)\s*'(\w+)'\s*", condition)
    if match:
        equal = match.group(2) == "Linux"
        return equal if match.group(1) == "==" else not equal
    match = re.fullmatch(r"\s*matrix\.(\w[\w-]*)\s*(==|!=)\s*'([^']*)'\s*", condition)
    if match:
        equal = job.leg.get(match.group(1)) == match.group(3)
        return equal if match.group(2) == "==" else not equal
    return None


def plan_step(step: Step, job: Job, context: dict[str, str], *, install: bool) -> tuple[str, str]:
    """('run', script) or ('skip', reason)."""
    if step.uses:
        return "skip", f"action {step.uses.split('@')[0]}"
    if step.shell.lower() in ("pwsh", "powershell", "cmd"):
        return "skip", f"{step.shell} step (Windows)"
    verdict = evaluate_condition(step.condition, job)
    if verdict is None:
        return "skip", f"condition not evaluated: {step.condition}"
    if not verdict:
        return "skip", f"condition false on Linux: {step.condition}"
    if not step.run.strip():
        return "skip", "no command"
    if WINDOWS_HINT.search(step.run):
        return "skip", "Windows-only command"
    if INSTALL.search(step.run) and not install:
        return "skip", "dependency install (environment assumed ready)"
    if re.match(r"\s*echo\b", step.run):
        return "skip", "message only"
    script = substitute(step.run, job, context)
    if script is None:
        return "skip", "uses a ${{ }} value that only exists on GitHub"
    if step.shell.lower().startswith("python"):
        # GitHub runs `shell: python` steps as a Python script, not as Bash.
        script = f"python - <<'__CI_LOCAL_PYTHON__'\n{script}\n__CI_LOCAL_PYTHON__"
    return "run", script


def selected(jobs: list[Job], selectors: list[str], *, quick: bool) -> list[Job]:
    chosen = []
    for job in jobs:
        if selectors and not any(job.key == s or job.workflow == s or s in job.key for s in selectors):
            continue
        if quick and job.key in LONG:
            continue
        if job.key in NEVER_LOCAL:
            continue
        chosen.append(job)
    return chosen


def github_files(base: Path) -> dict[str, str]:
    """The files and variables GitHub provides to steps (GITHUB_OUTPUT, GITHUB_ENV, ...)."""
    folder = base / "github"
    folder.mkdir(parents=True, exist_ok=True)
    values = {}
    for name in ("GITHUB_OUTPUT", "GITHUB_ENV", "GITHUB_PATH", "GITHUB_STEP_SUMMARY", "GITHUB_STATE"):
        path = folder / name.lower()
        path.touch()
        values[name] = str(path)
    return values


def clean_environment(home: Path, venv_bin: Path, extra: dict[str, str]) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CHAMBER_", "NICEGUI_", "PYTHON"))
           and k not in ("VIRTUAL_ENV",)}
    env.update({
        "HOME": str(home), "XDG_STATE_HOME": str(home / ".state"), "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"), "TMPDIR": str(home / "tmp"),
        "PATH": f"{venv_bin}{os.pathsep}{env.get('PATH', '')}",
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1", "CI": "true", "GITHUB_ACTIONS": "true",
        "RUNNER_OS": "Linux", "RUNNER_TEMP": str(home / "tmp"),
    })
    env.update(github_files(home.parent))
    browsers = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH", Path.home() / ".cache" / "ms-playwright"))
    if browsers.is_dir():
        env["PLAYWRIGHT_BROWSERS_PATH"] = str(browsers)
    env.update(extra)
    (home / "tmp").mkdir(parents=True, exist_ok=True)
    return env


def make_workspace(destination: Path) -> Path:
    """Copy the working tree (uncommitted changes included) to a throwaway directory."""
    ignore = shutil.ignore_patterns(".venv", "__pycache__", ".pytest_cache", ".ruff_cache", "*.pyc",
                                    "test-evidence", "hil-evidence", "dist", "build", "ci-local-*")
    workspace = destination / "repo"
    shutil.copytree(ROOT, workspace, ignore=ignore, symlinks=True)
    return workspace


def run_command(script: str, cwd: Path, env: dict[str, str], log: Path, timeout_s: float) -> tuple[int, float]:
    started = time.monotonic()
    with log.open("wb") as stream:
        process = subprocess.Popen(["bash", "-e", "-o", "pipefail", "-c", script], cwd=cwd, env=env,
                                   stdout=stream, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            code = process.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
            code = 124
            stream.write(f"\n[ci_local] killed after {timeout_s:.0f} s (job timeout)\n".encode())
    return code, time.monotonic() - started


NO_TESTS = re.compile(r"^Ran 0 tests|NO TESTS RAN|collected 0 items|no tests ran", re.IGNORECASE | re.MULTILINE)


def ran_no_tests(log: Path) -> bool:
    """A test command that collected nothing must not look like a pass."""
    return bool(NO_TESTS.search(log.read_text(encoding="utf-8", errors="replace")))


def tail(path: Path, lines: int = 25) -> str:
    text = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join("      | " + line for line in text[-lines:])


def run_jobs(jobs: list[Job], *, in_place: bool, log_dir: Path | None, venv_bin: Path, install: bool,
             fail_fast: bool, dry_run: bool, out=sys.stdout) -> int:
    base = Path(tempfile.mkdtemp(prefix="ci-local-"))
    logs = log_dir or (base / "logs")
    logs.mkdir(parents=True, exist_ok=True)
    workspace = ROOT if in_place else (None if dry_run else make_workspace(base))
    home = base / "home"
    home.mkdir()
    branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=ROOT, capture_output=True,
                            text=True, check=False).stdout.strip() or "local"
    results: list[tuple[str, str, str]] = []
    failed_jobs = 0
    print(f"ci_local: {len(jobs)} job(s); logs in {logs}", file=out)
    if workspace is not None and not in_place:
        print(f"ci_local: working copy {workspace}", file=out)
    for job in jobs:
        context = {"runner.temp": str(base / "tmp"), "runner.os": "Linux", "github.ref_type": "branch",
                   "github.ref_name": branch, "github.event_name": "workflow_dispatch"}
        stand_in = "windows" in job.runs_on
        header = f"{job.key}  [{job.workflow_name}]" + ("  (Linux stand-in for a windows-latest job)" if stand_in else "")
        print(f"\n== {header}", file=out)
        env = {} if dry_run else clean_environment(home, venv_bin, {
            **{k: v for k, v in ((k, substitute(v, job, context)) for k, v in job.env.items()) if v is not None}})
        deadline = time.monotonic() + job.timeout_minutes * 60
        job_failed = False
        for index, step in enumerate(job.steps, 1):
            action, detail = plan_step(step, job, context, install=install)
            label = (step.name or step.run.strip().splitlines()[0] if (step.name or step.run.strip()) else step.uses)[:70]
            if action == "skip":
                results.append((job.key, label, "skipped"))
                print(f"   - skip  {label}  ({detail})", file=out)
                continue
            if job_failed:
                results.append((job.key, label, "not run"))
                print(f"   - not run (earlier step failed)  {label}", file=out)
                continue
            if dry_run:
                results.append((job.key, label, "would run"))
                print(f"   > would run  {label}\n       $ {detail.strip().splitlines()[0][:110]}", file=out)
                continue
            step_env = {**env, **{k: v for k, v in ((k, substitute(v, job, context)) for k, v in step.env.items())
                                  if v is not None}}
            log = logs / f"{job.workflow}.{job.job_id}.{index:02d}.log"
            budget = min(deadline - time.monotonic(),
                         (step.timeout_minutes or job.timeout_minutes) * 60)
            code, seconds = run_command(detail, workspace, step_env, log, max(budget, 1))
            if code == 0 and ran_no_tests(log):
                code = 3
                with log.open("a", encoding="utf-8") as stream:
                    stream.write("\n[ci_local] the command ran zero tests; treated as a failure\n")
            if code == 0:
                results.append((job.key, label, "passed"))
                print(f"   ok   {seconds:6.1f}s  {label}", file=out)
            else:
                results.append((job.key, label, "FAILED"))
                print(f"   FAIL {seconds:6.1f}s  {label}  (exit {code}, log: {log})\n{tail(log)}", file=out)
                job_failed = True
        if job_failed:
            failed_jobs += 1
            if fail_fast:
                break
    ran = [r for r in results if r[2] in ("passed", "FAILED")]
    print(f"\nci_local summary: {sum(r[2] == 'passed' for r in results)} step(s) passed, "
          f"{sum(r[2] == 'FAILED' for r in results)} failed, {sum(r[2] == 'skipped' for r in results)} skipped, "
          f"{sum(r[2] == 'not run' for r in results)} not run; {failed_jobs} job(s) failed", file=out)
    if not dry_run and not ran:
        print("ci_local: nothing ran; check the selectors", file=out)
        return 2
    if not in_place and failed_jobs == 0:
        shutil.rmtree(base, ignore_errors=True)
    else:
        print(f"ci_local: kept {base} for inspection", file=out)
    return 1 if failed_jobs else 0


def list_jobs(jobs: list[Job], out=sys.stdout) -> None:
    for job in jobs:
        usable = sum(plan_step(s, job, {"runner.temp": "/tmp", "runner.os": "Linux",
                                        "github.ref_type": "branch", "github.ref_name": "x",
                                        "github.event_name": "workflow_dispatch"}, install=False)[0] == "run"
                     for s in job.steps)
        note = NEVER_LOCAL.get(job.key) or ("long" if job.key in LONG else "")
        stand_in = " [Linux stand-in]" if "windows" in job.runs_on else ""
        print(f"{job.key:58} {usable:2} step(s){stand_in}{'  -- ' + note if note else ''}", file=out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="list jobs and how many steps run locally")
    run = sub.add_parser("run", help="run jobs")
    run.add_argument("selectors", nargs="*", help="workflow file stem, or stem:job")
    run.add_argument("--quick", action="store_true", help="skip the long jobs")
    run.add_argument("--install", action="store_true", help="also run dependency-install steps")
    run.add_argument("--in-place", action="store_true", help="run in this checkout instead of a copy")
    run.add_argument("--fail-fast", action="store_true", help="stop after the first failed job")
    run.add_argument("--dry-run", action="store_true", help="show what would run")
    run.add_argument("--logs", type=Path, help="keep step logs here")
    run.add_argument("--venv", type=Path, default=ROOT / ".venv", help="virtualenv with the dependencies")
    args = parser.parse_args(argv)
    if os.name == "nt" and args.command == "run":
        print("ci_local runs the workflow steps with bash and POSIX process groups: use Linux, macOS or WSL. "
              "(`list` works everywhere.)", file=sys.stderr)
        return 2
    jobs = load_jobs()
    if args.command == "list":
        list_jobs(jobs)
        return 0
    chosen = selected(jobs, args.selectors, quick=args.quick)
    venv_bin = args.venv / "bin"
    if not args.dry_run and not (venv_bin / "python").exists():
        print(f"ci_local: no Python in {venv_bin}; create the venv (setup_environment.py --with-tests) "
              "or pass --venv", file=sys.stderr)
        return 2
    return run_jobs(chosen, in_place=args.in_place, log_dir=args.logs, venv_bin=venv_bin,
                    install=args.install, fail_fast=args.fail_fast, dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
