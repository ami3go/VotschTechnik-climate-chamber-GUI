"""scripts/ci_local.py: the local runner for the GitHub Actions workflows."""
from __future__ import annotations

import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import ci_local
from scripts.ci_local import (
    Job, Step, evaluate_condition, load_jobs, plan_step, ran_no_tests, run_jobs, selected, substitute,
)

CONTEXT = {"runner.temp": "/tmp/x", "runner.os": "Linux", "github.ref_type": "branch",
           "github.ref_name": "feature", "github.event_name": "workflow_dispatch"}


def job(**overrides) -> Job:
    base = dict(workflow="w", workflow_name="W", job_id="j", runs_on="ubuntu-latest", leg={"python": "3.12"},
                env={}, steps=[], timeout_minutes=5)
    base.update(overrides)
    return Job(**base)


class RealWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.jobs = load_jobs()

    def test_every_workflow_job_is_loaded(self):
        keys = {j.key for j in self.jobs}
        for expected in ("web-gui-demo:model-and-import", "s2-02-regression-ci:combined-regression",
                         "h02-simulation-ci:h02-regression", "hil-pin-ci:pin-tests"):
            self.assertIn(expected, keys)

    def test_no_planned_step_still_contains_a_github_expression(self):
        for j in self.jobs:
            for step in j.steps:
                action, detail = plan_step(step, j, dict(CONTEXT), install=False)
                if action == "run":
                    self.assertNotIn("${{", detail, (j.key, step.name))

    def test_nothing_that_needs_windows_or_the_network_would_run(self):
        for j in self.jobs:
            for step in j.steps:
                action, detail = plan_step(step, j, dict(CONTEXT), install=False)
                if action == "run":
                    self.assertNotIn("pwsh", step.shell)
                    self.assertNotRegex(detail, r"\bpip install\b|\$env:|Get-Content")

    def test_the_combined_suite_runs_the_same_pytest_command_as_ci(self):
        j = next(j for j in self.jobs if j.key == "s2-02-regression-ci:combined-regression")
        planned = [plan_step(s, j, dict(CONTEXT), install=False) for s in j.steps]
        commands = [detail for action, detail in planned if action == "run"]
        self.assertEqual(len(commands), 1)
        self.assertIn("-m pytest", commands[0])
        self.assertIn("--ignore=tests/hardware", commands[0])

    def test_quick_leaves_out_the_long_jobs_and_never_local_jobs_are_never_selected(self):
        quick = {j.key for j in selected(self.jobs, [], quick=True)}
        full = {j.key for j in selected(self.jobs, [], quick=False)}
        self.assertNotIn("s2-02-regression-ci:combined-regression", quick)
        self.assertIn("s2-02-regression-ci:combined-regression", full)
        self.assertTrue(full.isdisjoint(ci_local.NEVER_LOCAL))

    def test_selectors_match_workflow_or_job(self):
        self.assertEqual({j.workflow for j in selected(self.jobs, ["hil-pin-ci"], quick=False)}, {"hil-pin-ci"})
        only = selected(self.jobs, ["web-gui-demo:operational-linux"], quick=False)
        self.assertEqual([j.key for j in only], ["web-gui-demo:operational-linux"])

    def test_a_linux_leg_is_preferred(self):
        j = next(j for j in self.jobs if j.key == "h02-simulation-ci:h02-regression")
        self.assertTrue(j.leg["os"].startswith("ubuntu"))


class WindowsGuardTests(unittest.TestCase):
    def test_run_refuses_on_windows_with_a_clear_message(self):
        with patch.object(ci_local.os, "name", "nt"), patch.object(ci_local.sys, "stderr", io.StringIO()) as err:
            self.assertEqual(ci_local.main(["run", "--dry-run"]), 2)
        self.assertIn("Linux, macOS or WSL", err.getvalue())


class PlanningTests(unittest.TestCase):
    def test_expressions(self):
        j = job(leg={"python": "3.12", "os": "ubuntu-latest"}, env={"VERSION": "1.2.3"})
        self.assertEqual(substitute("py ${{ matrix.python }} on ${{ runner.os }}", j, CONTEXT), "py 3.12 on Linux")
        self.assertEqual(substitute("v${{ env.VERSION }}", j, CONTEXT), "v1.2.3")
        self.assertIsNone(substitute("${{ needs.metadata.outputs.version }}", j, CONTEXT))
        self.assertIsNone(substitute("${{ github.event.inputs.x || '3600' }}", j, CONTEXT))

    def test_conditions(self):
        j = job(leg={"os": "ubuntu-latest"})
        self.assertTrue(evaluate_condition("", j))
        self.assertTrue(evaluate_condition("runner.os == 'Linux'", j))
        self.assertFalse(evaluate_condition("runner.os == 'Windows'", j))
        self.assertTrue(evaluate_condition("runner.os != 'Windows'", j))
        self.assertTrue(evaluate_condition("matrix.os == 'ubuntu-latest'", j))
        self.assertIsNone(evaluate_condition("always()", j))

    def test_step_classification(self):
        j = job()
        cases = [
            (Step("a", "", uses="actions/checkout@v4"), "skip"),
            (Step("b", "Get-Date", shell="pwsh"), "skip"),
            (Step("c", "python -m pip install -r requirements-web.txt"), "skip"),
            (Step("d", "echo done"), "skip"),
            (Step("e", "python -m pytest -q", condition="runner.os == 'Windows'"), "skip"),
            (Step("f", "python -m pytest -q"), "run"),
            (Step("g", "print('hi')", shell="python {0}"), "run"),
        ]
        for step, expected in cases:
            self.assertEqual(plan_step(step, j, CONTEXT, install=False)[0], expected, step.name)
        self.assertEqual(plan_step(Step("c", "python -m pip install x"), j, CONTEXT, install=True)[0], "run")
        python_step = plan_step(Step("g", "print('hi')", shell="python {0}"), j, CONTEXT, install=False)[1]
        self.assertTrue(python_step.startswith("python - <<"))

    def test_zero_tests_is_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "x.log"
            for text, expected in (("Ran 0 tests in 0.000s\n\nNO TESTS RAN", True),
                                   ("collected 0 items", True), ("Ran 9 tests in 0.1s\nOK", False)):
                log.write_text(text, encoding="utf-8")
                self.assertEqual(ran_no_tests(log), expected, text)


@unittest.skipIf(os.name == "nt", "ci_local runs steps with bash and POSIX process groups")
class EndToEndTests(unittest.TestCase):
    """Runs a synthetic job (fast) through the real runner in a throwaway copy."""

    def run_synthetic(self, steps, *, timeout_minutes=2):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        workspace = base / "repo"
        workspace.mkdir()
        (workspace / "marker.txt").write_text("hello", encoding="utf-8")
        out = io.StringIO()
        with patch.object(ci_local, "make_workspace", return_value=workspace), \
             patch.object(tempfile, "mkdtemp", return_value=str(base / "run")):
            (base / "run").mkdir()
            code = run_jobs([job(steps=steps, timeout_minutes=timeout_minutes)], in_place=False,
                            log_dir=base / "logs", venv_bin=Path(os.defpath.split(os.pathsep)[0]),
                            install=False, fail_fast=False, dry_run=False, out=out)
        return code, out.getvalue()

    def test_passing_failing_and_skipped_steps(self):
        code, text = self.run_synthetic([
            Step("uses nothing", "", uses="actions/checkout@v4"),
            Step("ok", "test -f marker.txt && printf fine"),
            Step("clean env", 'test "$CI" = true && test -z "${CHAMBER_HIL_ADDRESS:-}" && '
                              f'test "$HOME" != "{os.environ["HOME"]}"'),
            Step("boom", "printf 'about to fail\\n'; exit 7"),
            Step("never", "printf unreachable"),
        ])
        self.assertEqual(code, 1)
        self.assertIn("ok ", text)
        self.assertIn("FAIL", text)
        self.assertIn("about to fail", text)
        self.assertIn("not run (earlier step failed)  never", text)

    def test_all_green_returns_zero(self):
        code, text = self.run_synthetic([Step("a", "true"), Step("b", "printf ok")])
        self.assertEqual(code, 0, text)

    def test_zero_tests_fails_the_step(self):
        code, text = self.run_synthetic([Step("empty", "printf 'Ran 0 tests in 0.000s\\n'")])
        self.assertEqual(code, 1)
        self.assertIn("ran zero tests", Path(text.split("log: ")[1].split(")")[0]).read_text())

    def test_steps_can_write_to_the_github_output_files(self):
        """e.g. `echo "x=1" >> "$GITHUB_OUTPUT"` (release-build:metadata) must work locally."""
        code, text = self.run_synthetic([
            Step("outputs", 'printf "version=1\\n" >> "$GITHUB_OUTPUT" && printf "A=b\\n" >> "$GITHUB_ENV" '
                            '&& test -n "$GITHUB_STEP_SUMMARY" && test "$RUNNER_OS" = Linux')])
        self.assertEqual(code, 0, text)

    def test_the_job_timeout_kills_a_hung_step(self):
        code, text = self.run_synthetic([Step("hang", "sleep 60")], timeout_minutes=0.02)
        self.assertEqual(code, 1)
        self.assertIn("exit 124", text)


if __name__ == "__main__":
    unittest.main()
