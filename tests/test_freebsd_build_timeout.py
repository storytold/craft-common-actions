"""The FreeBSD build step stops before the job does, and the Cargo cache is saved after a failed or
timed-out build, with the guest's cargo and rustc stopped first."""
from pathlib import Path
import os
import re
import subprocess
import tempfile
import unittest

import yaml

from test_gate import Expression

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = {
    name: yaml.load((ROOT / ".github/workflows" / name).read_text(), Loader=yaml.BaseLoader)["jobs"]["freebsd"]
    for name in ("freebsd.yml", "release.yml")
}
BUILD = {"freebsd.yml": "Build and test", "release.yml": "Build and package"}
SAVE = {"freebsd.yml": "Save FreeBSD Cargo cache", "release.yml": "Save FreeBSD release Cargo cache"}
STOP = "Stop the guest build"
STATUS = re.compile(r"\b(?:success|failure|cancelled|always)\(\)")


class StepStatus(Expression):
    """Adds success() and failure() to the gate's evaluator, from the run's status in the context."""

    def call(self, name, args):
        if name == "failure":
            return self.context.get("failure", False)
        if name == "success":
            return not self.context.get("failure", False) and not self.context.get("cancelled", False)
        return super().call(name, args)


def runs(step, event="push", failed=False, cancelled=False, restore="success", key="k", hit="false", dry_run=False, cargo_cache=True):
    """Whether GitHub runs the step: an `if` without a status function gets an implicit success()."""
    condition = step.get("if", "")
    if not STATUS.search(condition):
        condition = f"success() && ({condition})" if condition else "success()"
    context = {
        "github": {"event_name": event},
        "inputs": {"dry-run": dry_run, "cargo-cache": cargo_cache},
        "steps": {"cargo-cache": {"outcome": restore, "outputs": {"key": key, "cache-hit": hit}}},
        "failure": failed,
        "cancelled": cancelled,
    }
    return Expression.truthy(StepStatus(context).evaluate(condition))


def step(name, workflow):
    return next(s for s in WORKFLOWS[workflow]["steps"] if s.get("name") == name)


class BuildTimeoutTests(unittest.TestCase):
    def test_the_build_ends_with_time_left_to_stop_it_and_save_the_cache(self):
        for workflow, job in WORKFLOWS.items():
            with self.subTest(workflow=workflow):
                build = step(BUILD[workflow], workflow)
                self.assertEqual(build.get("id"), "build")
                limit = int(job["timeout-minutes"])
                self.assertLess(int(build["timeout-minutes"]), limit)
                steps = job["steps"]
                # The steps that still run after the build fails or times out, and the restore before it.
                after = [s for s in steps[steps.index(build) + 1:] if runs(s, failed=True)]
                self.assertEqual([s["name"] for s in after],
                                 [STOP, SAVE[workflow], "Report final host and guest resources"])
                restore = next(s for s in steps if s.get("id") == "cargo-cache")
                budget = sum(int(s["timeout-minutes"]) for s in after + [restore])
                # The other steps before the build (VM start, toolchain setup) took 10 minutes on aarch64.
                self.assertLessEqual(int(build["timeout-minutes"]) + budget, limit - 10)


class SaveAfterFailureTests(unittest.TestCase):
    def test_a_failed_or_timed_out_build_saves_what_it_compiled(self):
        for workflow in WORKFLOWS:
            with self.subTest(workflow=workflow):
                save = step(SAVE[workflow], workflow)
                self.assertTrue(runs(save))
                self.assertTrue(runs(save, failed=True))
                # A failed restore empties the target before the build; a build that then
                # succeeds still saves, one that fails does not.
                self.assertTrue(runs(save, restore="failure"))
                self.assertFalse(runs(save, failed=True, restore="failure"))

    def test_runs_that_never_save_still_do_not(self):
        for workflow in WORKFLOWS:
            for failed in (False, True):
                with self.subTest(workflow=workflow, failed=failed):
                    save = step(SAVE[workflow], workflow)
                    self.assertFalse(runs(save, failed=failed, cancelled=True))
                    self.assertFalse(runs(save, failed=failed, event="pull_request"))
                    self.assertFalse(runs(save, failed=failed, event="pull_request_target"))
                    self.assertFalse(runs(save, failed=failed, key=""))
                    self.assertFalse(runs(save, failed=failed, hit="true"))
                    self.assertEqual(runs(save, failed=failed, dry_run=True), workflow == "freebsd.yml")
                    # freebsd.yml's caller can turn the cache off (release.yml has no such input).
                    self.assertEqual(runs(save, failed=failed, cargo_cache=False), workflow == "release.yml")


class StopGuestBuildTests(unittest.TestCase):
    def test_runs_after_the_build_only_when_something_failed(self):
        for workflow, job in WORKFLOWS.items():
            with self.subTest(workflow=workflow):
                steps = job["steps"]
                stop = step(STOP, workflow)
                self.assertLess(steps.index(step(BUILD[workflow], workflow)), steps.index(stop))
                self.assertLess(steps.index(stop), steps.index(step(SAVE[workflow], workflow)))
                self.assertTrue(runs(stop, failed=True))
                self.assertFalse(runs(stop))
                self.assertEqual(stop.get("continue-on-error"), "true")

    def guest_script(self, workflow, status=0):
        """Runs the step with a fake ssh and returns its arguments and the script it sent to the guest."""
        with tempfile.TemporaryDirectory() as bin_dir:
            args, script = Path(bin_dir) / "args", Path(bin_dir) / "script"
            ssh = Path(bin_dir) / "ssh"
            ssh.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{args}"\ncat > "{script}"\nexit {status}\n')
            ssh.chmod(0o755)
            result = subprocess.run(["bash", "-e", "-c", step(STOP, workflow)["run"]],
                                    env=dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}"),
                                    text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            return args.read_text().splitlines(), script.read_text()

    def run_guest(self, script, processes, busy_checks):
        """Runs the guest script under sh with ps, kill, pgrep and sleep replaced.

        `processes` is ps's "pgid comm" listing; pgrep reports a group busy for its first `busy_checks` calls."""
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "log"
            count = Path(tmp) / "count"
            count.write_text("0")
            fakes = (
                f"ps() {{ printf '%s\\n' {' '.join(repr(p) for p in processes)}; }}\n"
                f"kill() {{ echo \"kill $*\" >> '{log}'; }}\n"
                f"sleep() {{ echo sleep >> '{log}'; }}\n"
                f"pgrep() {{ echo \"pgrep $*\" >> '{log}'; n=$(cat '{count}'); echo $((n + 1)) > '{count}';"
                f" [ \"$n\" -lt {busy_checks} ]; }}\n"
            )
            result = subprocess.run(["sh", "-c", fakes + script], text=True, capture_output=True, timeout=10)
            lines = log.read_text().splitlines() if log.exists() else []
            return result, lines

    def test_sends_the_script_to_the_guest_and_never_fails(self):
        for workflow in WORKFLOWS:
            for status in (0, 1, 255):
                with self.subTest(workflow=workflow, ssh_status=status):
                    args, script = self.guest_script(workflow, status)
                    self.assertEqual(args, ["freebsd", "sh"])
                    self.assertIn("kill -KILL", script)

    def test_kills_the_process_groups_of_cargo_and_rustc_and_waits_for_them(self):
        processes = ["1 init", "100 sh", "100 cargo", "100 ld.lld", "200 rustc", "200 cc", "300 sshd",
                     "400 cargo-nextest", "500 rustc-wrapper"]
        for workflow in WORKFLOWS:
            with self.subTest(workflow=workflow):
                _, script = self.guest_script(workflow)
                result, lines = self.run_guest(script, processes, busy_checks=3)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(sorted(l for l in lines if l.startswith("kill")),
                                 ["kill -KILL -- -100", "kill -KILL -- -200"])
                # Three busy answers: two checks in the first round, one in the second, then both empty.
                self.assertEqual(lines.count("sleep"), 2)
                self.assertNotIn("::warning::", result.stdout)

    def test_does_nothing_when_no_build_is_running(self):
        for workflow in WORKFLOWS:
            with self.subTest(workflow=workflow):
                _, script = self.guest_script(workflow)
                result, lines = self.run_guest(script, ["1 init", "300 sshd", "400 sh"], busy_checks=0)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(lines, [])

    def test_gives_up_with_a_warning_when_a_group_stays_busy(self):
        for workflow in WORKFLOWS:
            with self.subTest(workflow=workflow):
                _, script = self.guest_script(workflow)
                result, lines = self.run_guest(script, ["100 cargo"], busy_checks=1000)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(lines.count("sleep"), 30)
                self.assertIn("::warning::build processes are still running in the guest", result.stdout)


if __name__ == "__main__":
    unittest.main()
