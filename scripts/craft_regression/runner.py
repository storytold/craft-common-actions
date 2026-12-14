"""Execute declared adapter programs and retain their evidence."""

import json
import os
import platform
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as xml
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import metrics
from .manifest import COMMIT, Invalid, canonical_digest, digest_file, pinned_path, read_json, require
from .results import adapter_result, validate_passed_checks
from .summary import console_text


HOST_OS = {"Linux": "linux", "Darwin": "macos", "Windows": "windows", "FreeBSD": "freebsd"}
HOST_ARCH = {"amd64": "x64", "x86_64": "x64", "aarch64": "arm64", "arm64": "arm64",
             "i386": "x86", "i686": "x86", "x86": "x86", "riscv64": "riscv64"}
INHERITED_ENV = {
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "LANG", "LC_ALL", "DISPLAY", "WAYLAND_DISPLAY",
    "XAUTHORITY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "RUSTUP_HOME", "CARGO_HOME",
    "CRAFT_REGRESSION_INTERACTIVE",
}


def host_environment(runner_class):
    system = platform.system()
    machine = platform.machine().lower()
    return {"os": HOST_OS.get(system, system.lower()), "arch": HOST_ARCH.get(machine, machine),
            "os_release": platform.release(), "os_version": platform.version(), "runner_class": runner_class}


def worker_host(manifest, target, runner_class=None):
    host = host_environment(runner_class)
    expected = manifest.targets[target]
    require((host["os"], host["arch"]) == (expected["host_os"], expected["host_arch"]),
            f"{target} requires {expected['host_os']}/{expected['host_arch']}, "
            f"this host is {host['os']}/{host['arch']}")
    return host


def revision(root):
    return subprocess.check_output(["git", "rev-parse", "--verify", "HEAD^{commit}"], cwd=root).decode("ascii").strip()


def changed_from(root, base):
    if not base or not base.isprintable():
        return None
    # Feed one revision expression as data. Only a verified commit ID becomes a diff argument.
    resolved = subprocess.run(
        ["git", "cat-file", "--batch-check=%(objectname) %(objecttype)"],
        input=f"{base}^{{commit}}\n", cwd=root, check=True, capture_output=True, encoding="utf-8",
    )
    ancestor, _, kind = resolved.stdout.strip().partition(" ")
    if kind != "commit" or not COMMIT.fullmatch(ancestor):
        return None
    changed = subprocess.check_output(
        ["git", "diff", "--relative", "--name-only", "-z", "--no-renames", "--no-ext-diff", "--no-textconv",
         f"{ancestor}...HEAD", "--"],
        cwd=root,
    )
    return [os.fsdecode(path) for path in changed.split(b"\0") if path]


def scenario_inputs(manifest, name):
    scenario = manifest.scenarios[name]
    fixtures = {key: manifest.fixtures[key] for key in scenario.get("fixtures", [])}
    inputs = {"scenario": scenario, "fixtures": fixtures}
    adapter_files = {}
    for filename in scenario.get("adapter_files", []):
        path = (manifest.directory / filename).resolve()
        require(manifest.directory in path.parents and path.is_file(),
                f"{name}: adapter file {filename} must exist inside the catalog directory")
        adapter_files[filename] = digest_file(path)
    if adapter_files:
        inputs["adapter_files"] = adapter_files
    return inputs


def scenario_digest(manifest, name):
    return canonical_digest(scenario_inputs(manifest, name))


def workload_digest(inputs):
    scenario = {key: value for key, value in inputs["scenario"].items() if key != "budgets"}
    return canonical_digest({**inputs, "scenario": scenario})


def verify_files(root, inventory, names, label):
    paths = {}
    for name in names:
        require(name in inventory, f"{label} {name} is missing from the inventory")
        paths[name] = pinned_path(root, inventory[name], f"{label} {name}")
    return paths


def adapter_env(work, output):
    env = {key: value for key, value in os.environ.items() if key.upper() in INHERITED_ENV}
    for key in ("home", "config", "cache", "data", "tmp"):
        (work / key).mkdir()
    for name, relative in {
        "HOME": "home", "USERPROFILE": "home", "APPDATA": "config", "LOCALAPPDATA": "data",
        "XDG_CONFIG_HOME": "config", "XDG_CACHE_HOME": "cache", "XDG_DATA_HOME": "data",
        "TMPDIR": "tmp", "TMP": "tmp", "TEMP": "tmp",
    }.items():
        env[name] = str(work / relative)
    # Rustup and Cargo still need their existing toolchain and dependency caches.
    real_home = os.path.expanduser("~")
    env.setdefault("CARGO_HOME", os.path.join(real_home, ".cargo"))
    env.setdefault("RUSTUP_HOME", os.path.join(real_home, ".rustup"))
    env["CRAFT_REGRESSION_RESULT"] = str(output / "adapter.json")
    env["CRAFT_REGRESSION_EVIDENCE"] = str(output)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    return env


def signal_group(process, signum):
    try:
        os.killpg(process.pid, signum)
    except (ProcessLookupError, PermissionError):
        # An exiting group can still exist without any process this user can signal.
        return False
    return True


@contextmanager
def defer_signals(*signals):
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    received = None

    def remember(signum, _frame):
        nonlocal received
        if received is None:
            received = signum

    previous = {signum: signal.signal(signum, remember) for signum in signals}
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        if received is not None:
            signal.raise_signal(received)


def terminate(process):
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        if process.poll() is None:
            process.kill()
        process.wait(timeout=10)
        return
    with defer_signals(signal.SIGTERM, signal.SIGINT):
        signal_group(process, signal.SIGTERM)
        deadline = time.monotonic() + 30
        while True:
            # Reap the leader without treating its exit as completion of child cleanup.
            process.poll()
            if not signal_group(process, 0):
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                signal_group(process, signal.SIGKILL)
                break
            time.sleep(min(0.05, remaining))
        process.wait(timeout=10)


def execute(command, root, work, output, timeout):
    env = adapter_env(work, output)
    with (output / "stdout.log").open("wb") as stdout, (output / "stderr.log").open("wb") as stderr:
        process = subprocess.Popen(command, cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=stdout,
                                   stderr=stderr, start_new_session=os.name != "nt")
        try:
            return process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            terminate(process)
            raise Invalid(f"adapter timed out after {timeout} seconds") from None
        except (KeyboardInterrupt, SystemExit):
            terminate(process)
            raise
        finally:
            if os.name != "nt":
                signal_group(process, signal.SIGKILL)


def run_adapter(scenario, root, output, fixtures, artifacts, source):
    directory = tempfile.TemporaryDirectory(prefix="craft-regression-")
    work = Path(directory.name)
    try:
        substitutions = {"{root}": str(root), "{work}": str(work),
                         "{python}": sys.executable, "{revision}": source}
        substitutions.update((f"{{fixture:{key}}}", str(path)) for key, path in fixtures.items())
        substitutions.update((f"{{artifact:{key}}}", str(path)) for key, path in artifacts.items())
        command = [substitutions.get(arg, arg) for arg in scenario["command"]]
        return execute(command, root, work, output, scenario["timeout_seconds"])
    finally:
        try:
            directory.cleanup()
        except OSError as error:
            message = f"craft-regression: could not clean adapter workspace: {error}"
            print(console_text(message, sys.stderr), file=sys.stderr)


def run_case(manifest, name, root, output, report, candidate, artifact_root, baseline, restore_executable_modes):
    scenario = manifest.scenarios[name]
    case_output = output / "scenarios" / name
    case_output.mkdir()
    row = {"scenario": name, "status": "failed", "fixtures": {}, "artifacts": {},
           "evidence": case_output.relative_to(output).as_posix()}
    start = time.monotonic()
    try:
        inputs = scenario_inputs(manifest, name)
        row["scenario_digest"] = canonical_digest(inputs)
        row["workload_digest"] = workload_digest(inputs)
        fixtures = verify_files(root, manifest.fixtures, scenario.get("fixtures", []), "fixture")
        artifacts = verify_files(artifact_root, candidate["artifacts"] if candidate else {},
                                 scenario.get("artifacts", []), "artifact")
        if restore_executable_modes and os.name == "posix":
            for artifact_id in scenario.get("executables", []):
                path = artifacts[artifact_id]
                mode = stat.S_IMODE(path.stat().st_mode)
                if not mode & stat.S_IXUSR:
                    path.chmod(mode | stat.S_IXUSR)
        row["exit_code"] = run_adapter(scenario, root, case_output, fixtures, artifacts, report["revision"])

        verify_files(root, manifest.fixtures, fixtures, "fixture")
        verify_files(artifact_root, candidate["artifacts"] if candidate else {}, artifacts, "artifact")
        if scenario.get("adapter_files"):
            require(scenario_digest(manifest, name) == row["scenario_digest"],
                    f"{name}: adapter implementation changed while the scenario ran")
        row["fixtures"] = {key: manifest.fixtures[key]["sha256"] for key in fixtures}
        row["artifacts"] = {key: candidate["artifacts"][key]["sha256"] for key in artifacts}
        result_file = case_output / "adapter.json"
        if not result_file.exists():
            detail = f" (exit code {row['exit_code']})" if row["exit_code"] else ""
            raise Invalid(f"adapter produced no result{detail}")
        require(not result_file.is_symlink() and result_file.is_file(),
                "adapter result must be a regular file")
        row["adapter"] = adapter_result(read_json(result_file)[0])
        if row["exit_code"]:
            raise Invalid(row["adapter"].get("message") or f"adapter exited with code {row['exit_code']}")
        row["status"] = row["adapter"]["status"]
        if row["status"] != "passed":
            row["message"] = row["adapter"]["message"]
        else:
            validate_passed_checks(row["adapter"], scenario.get("checks", []))
            row["budgets"] = metrics.evaluate(scenario.get("budgets", []), report, baseline, row)
            required_failures = [
                budget["metric"] for budget in row["budgets"]
                if budget["mode"] == "required" and budget["status"] != "passed"
            ]
            if required_failures:
                raise Invalid(f"required performance budgets not met: {', '.join(required_failures)}")
    except (Invalid, OSError, subprocess.SubprocessError) as error:
        row.update(status="failed", message=str(error))
    row["seconds"] = round(time.monotonic() - start, 6)
    return row


def coverage(manifest, target, results):
    outcomes = {}
    for scenario_id, row in results.items():
        for item in manifest.scenarios[scenario_id]["covers"]:
            key = (item["interaction"], item["entry_point"])
            outcomes.setdefault(key, []).append(row["status"])
    return [
        {"interaction": interaction, "entry_point": entry, "target": target,
         "status": coverage_status(outcomes.get((interaction, entry), []))}
        for interaction, entry, platform_target in sorted(manifest.catalog) if platform_target == target
    ]


def coverage_status(outcomes):
    for status in ("failed", "passed", "skipped"):
        if status in outcomes:
            return status
    return "not_run"


def write_junit(path, report):
    rows = report["results"]
    suite = xml.Element("testsuite", name=f"{report['app']}.{report['profile']}.{report['target']}",
                        tests=str(len(rows)), failures=str(sum(row["status"] == "failed" for row in rows.values())),
                        skipped=str(sum(row["status"] == "skipped" for row in rows.values())),
                        time=str(report["seconds"]))
    for name, row in rows.items():
        case = xml.SubElement(suite, "testcase", classname=report["app"], name=name, time=str(row["seconds"]))
        if row["status"] == "failed":
            xml.SubElement(case, "failure").text = xml_message(row["message"])
        elif row["status"] == "skipped":
            xml.SubElement(case, "skipped").text = xml_message(row["message"])
    xml.ElementTree(suite).write(path, encoding="utf-8", xml_declaration=True)


def xml_message(message):
    return "".join(character for character in message
                   if character in "\t\n\r" or 0x20 <= ord(character) <= 0xD7FF
                   or 0xE000 <= ord(character) <= 0xFFFD or 0x10000 <= ord(character) <= 0x10FFFF)


def run(manifest, root, output, profile, target, planned, *, candidate=None, artifact_root=None,
        baseline=None, runner_class=None, restore_executable_modes=False):
    host = worker_host(manifest, target, runner_class)
    source = revision(root)
    if profile == "release":
        require(candidate is not None, "release runs must name a staged candidate")
        require(bool(planned), "release profile selected no scenarios")
    if candidate is not None:
        require(candidate["revision"] == source, "candidate revision differs from checkout")
    output.mkdir(parents=True, exist_ok=False)
    (output / "scenarios").mkdir()
    start = time.monotonic()
    report = {"version": 1, "app": manifest.app, "manifest_digest": manifest.digest,
              "profile": profile, "target": target, "host": host, "revision": source,
              "started_at": datetime.now(timezone.utc).isoformat(),
              "candidate_digest": canonical_digest(candidate) if candidate else None}
    if profile == "release":
        report["release_manifest_digest"] = manifest.release_manifest_digest()
    report["results"] = {
        name: run_case(manifest, name, root, output, report, candidate, artifact_root, baseline, restore_executable_modes)
        for name in planned
    }
    report["coverage"] = coverage(manifest, target, report["results"])
    report["seconds"] = round(time.monotonic() - start, 6)
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    # Verification discovers completed runs by report.json. Publish it after both formats are ready.
    with tempfile.TemporaryDirectory(prefix=".writing-report-", dir=output) as directory:
        staged = Path(directory)
        junit_path = staged / "junit.xml.pending"
        report_path = staged / "report.json.pending"
        write_junit(junit_path, report)
        report_path.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        junit_path.replace(output / "junit.xml")
        report_path.replace(output / "report.json")
    return report
