"""The Linux package jobs hand every format selection over to the artifacts the signer reads."""
import itertools
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import nightly_release_request as request

JOBS = yaml.safe_load((ROOT / ".github/workflows/nightly-unsigned.yml").read_text())["jobs"]
PACKAGE_JOBS = ("build-linux-packages", "build-linux-arch-arm", "build-linux-arch-intel", "build-linux-flatpak")
FORMATS = ("deb", "arch", "flatpak", "oci")
FINAL = "nightly-linux-packages-x86_64"
TARBALL = "${{ steps.tarball.outputs.path }}"


def run_script(script, env, directory=None):
    """Run one step's script with the shell options of a GitHub runner."""
    return subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script], cwd=directory,
                          env={"PATH": os.environ["PATH"], **env}, capture_output=True, text=True, timeout=60)


def evaluate(expression, context):
    """Evaluate the subset of GitHub expressions these jobs use; an unknown name raises KeyError."""
    text = " ".join(str(expression).split())
    text = re.sub(r"contains\(fromJSON\(([\w.-]+)\), ('[^']*')\)", r"(\2 in json(\1))", text)
    text = re.sub(r"('[^']*')|\b(?:needs|matrix|github|inputs)\.[\w.-]+",
                  lambda m: m[1] or f"value({m[0]!r})", text)
    text = text.replace("cancelled()", "False").replace("&&", " and ").replace("||", " or ")
    text = re.sub(r"!(?!=)", " not ", text)
    return bool(eval(text, {"json": yaml.safe_load, "value": context.__getitem__}))


def run_steps(name, job, row, context, artifacts):
    """Follow one job's package files by directory: 'launcher' (Arch handoff tarball), 'tarball', 'arch' and 'other'."""
    files = {"dist/release": set()}
    if name == "build-linux-packages":
        files = {"dist/release": {"tarball", "other"}, "dist/arch-nightly": {"launcher"}}
    release, found = files["dist/release"], set()
    for step in job["steps"]:
        if "if" in step and not evaluate(step["if"], context):
            continue
        title, action, script = step.get("name", ""), step.get("uses", "").split("@")[0], step.get("run", "")
        if step.get("id") == "tarball":
            found = set().union(*(kinds for directory, kinds in files.items() if f" in {directory}/" in script))
        elif re.match(r"Build \w+ Arch package", title) and "arch-package/run.sh" in script:
            assert step["env"]["TARBALL"] == TARBALL and found == {"launcher"}, f"{name} builds the Arch package without its tarball"
            release.add("arch")
        elif title.startswith("Smoke-test side-by-side install"):
            assert "tarball" in release, f"{name} tests the install without the ordinary tarball"
        elif title.startswith("Remove duplicate unsigned tarballs"):
            release.discard("tarball")
        if action not in ("actions/upload-artifact", "actions/download-artifact"):
            continue
        artifact = re.sub(r"\$\{\{ matrix\.(\w+) \}\}", lambda m: row[m[1]], step["with"]["name"])
        artifact = artifact.removesuffix("-${{ github.run_id }}-${{ github.run_attempt }}")
        if action == "actions/download-artifact":
            assert artifact in artifacts, f"{name} downloads {artifact}, which no earlier job uploaded"
            files.setdefault(step["with"]["path"], set()).update(artifacts[artifact])
            continue
        assert artifact not in artifacts, f"{artifact} is uploaded twice"
        artifacts[artifact] = {"dist/release/*": set(release), "dist/release/*.pkg.tar.zst": release & {"arch"},
                               TARBALL: found}[step["with"]["path"]]


def simulate(formats, failed=()):
    """Run the package jobs in order; return each job's result, the artifacts and whether attestation starts."""
    outputs = {"select-platforms": {"platforms": '["linux-x86_64"]',
                                    "linux-package-formats": "[" + ",".join(f'"{f}"' for f in formats) + "]"},
               "admit-app": {"ok": "true"}}
    results = {name: "failure" if name in failed else "success" for name in
               ("admit-app", "git-sources", "select-platforms", "nightly-identity", "build-linux", "build-freebsd-packages")}
    results["build-web"] = "skipped"
    artifacts = {}

    def context_of(name):
        """The values one job can read: a result or output of a job outside its needs raises KeyError."""
        context = {"github.ref": "refs/heads/main", "inputs.web-packages": False}
        for need in JOBS[name]["needs"]:
            context[f"needs.{need}.result"] = results[need]
            context.update({f"needs.{need}.outputs.{key}": value for key, value in outputs.get(need, {}).items()})
        return context

    def starts(name):
        condition = JOBS[name]["if"]
        succeeded = all(results[need] == "success" for need in JOBS[name]["needs"])
        return ("cancelled()" in condition or succeeded) and evaluate(condition, context_of(name))

    for name in PACKAGE_JOBS:
        context = context_of(name)
        if not starts(name):
            results[name] = "skipped"
            continue
        results[name] = "failure" if name in failed else "success"
        if name in failed:
            continue
        for row in JOBS[name].get("strategy", {}).get("matrix", {}).get("include", [{}]):
            run_steps(name, JOBS[name], row, {**context, **{f"matrix.{k}": v for k, v in row.items()}}, artifacts)
    return results, artifacts, starts("attest-linux-packages")


class LinuxPackageHandoffTests(unittest.TestCase):
    def test_format_selections_yield_exactly_the_artifacts_the_signer_requires(self):
        for count in range(len(FORMATS) + 1):
            for formats in itertools.combinations(FORMATS, count):
                with self.subTest(formats=formats):
                    _, artifacts, attested = simulate(formats)
                    policy = {"schema": request.LIVE_POLICY,
                              "platforms": {"linux-x86_64": {"package_formats": list(formats)}}}
                    required = set(request.required_linux_package_artifact_kinds(policy))
                    self.assertEqual(required, set(artifacts) & set(request.LINUX_PACKAGE_ARTIFACT_KINDS))
                    self.assertTrue(attested)
                    if formats:
                        self.assertEqual(artifacts[FINAL], {"other", "arch"} if "arch" in formats else {"other"})
                    if "arch" in formats:
                        self.assertEqual(artifacts["nightly-linux-arch-aarch64"], {"arch"})

    def test_a_failed_producer_stops_the_attestation(self):
        for formats, failed in ((("deb", "arch"), "build-linux-arch-intel"), (("deb", "arch", "flatpak"), "build-linux-arch-intel"),
                                (("deb", "arch"), "build-linux-arch-arm"), (("deb", "flatpak"), "build-linux-flatpak"),
                                (("oci",), "build-linux-flatpak"), (("deb",), "build-linux-packages"),
                                (("deb",), "build-freebsd-packages"), (("deb",), "build-linux"), ((), "build-linux")):
            with self.subTest(formats=formats, failed=failed):
                _, artifacts, attested = simulate(formats, failed=(failed,))
                self.assertFalse(attested)
                if failed in ("build-linux-arch-intel", "build-linux-flatpak"):
                    self.assertNotIn(FINAL, artifacts)

    def test_every_linux_job_first_refuses_a_partial_rerun(self):
        for name in ("git-sources", "select-platforms"):
            self.assertEqual(JOBS[name]["outputs"]["run-attempt"], "${{ github.run_attempt }}")
        for name in (*PACKAGE_JOBS, "nightly-identity", "build-linux", "attest-linux", "build-web", "attest-linux-packages"):
            with self.subTest(job=name):
                self.assertLessEqual({"git-sources", "select-platforms"}, set(JOBS[name]["needs"]))
                step = JOBS[name]["steps"][0]
                self.assertEqual(step["env"], {"SOURCES_ATTEMPT": "${{ needs.git-sources.outputs.run-attempt }}",
                                               "PLATFORMS_ATTEMPT": "${{ needs.select-platforms.outputs.run-attempt }}"})
                self.assertNotIn("if", step)
                for sources, platforms, attempt, code in (("1", "1", "1", 0), ("2", "2", "2", 0), ("2", "1", "2", 0),
                                                          ("1", "2", "2", 0), ("1", "1", "2", 1), ("2", "1", "3", 1)):
                    result = run_script(step["run"], {"SOURCES_ATTEMPT": sources, "PLATFORMS_ATTEMPT": platforms,
                                                      "GITHUB_RUN_ATTEMPT": attempt})
                    self.assertEqual(result.returncode, code, result.stdout + result.stderr)
                    self.assertEqual("Re-run all jobs" in result.stdout, code == 1)

    def test_the_x86_64_arch_job_takes_the_version_from_the_tarball(self):
        steps = JOBS["build-linux-arch-intel"]["steps"]
        script = next(step["run"] for step in steps if step.get("id") == "tarball")
        tarball = "designcraft-1.2.3-nightly.1-linux-x86_64.tar.gz"
        for names, code in (((tarball,), 0), ((tarball, "designcraft-cli-1.2.3-nightly.1-linux-x86_64.tar.gz"), 0),
                            ((), 1), (("othercraft-1.2.3-linux-x86_64.tar.gz",), 1),
                            ((tarball, "designcraft-1.2.4-nightly.1-linux-x86_64.tar.gz"), 1)):
            with self.subTest(names=names), tempfile.TemporaryDirectory() as directory:
                handoff = pathlib.Path(directory, "dist/arch-nightly")
                handoff.mkdir(parents=True)
                for name in names:
                    (handoff / name).touch()
                output = pathlib.Path(directory, "output")
                result = run_script(script, {"APP_NAME": "designcraft", "GITHUB_OUTPUT": str(output)}, directory)
                self.assertEqual(result.returncode, code, result.stdout + result.stderr)
                if code == 0:
                    self.assertEqual(output.read_text(), f"path=dist/arch-nightly/{tarball}\nversion=1.2.3-nightly.1\n")
        for step in steps:
            if "VERSION" in step.get("run", "") and step.get("id") != "tarball":
                self.assertEqual(step["env"]["VERSION"], "${{ steps.tarball.outputs.version }}")


if __name__ == "__main__":
    unittest.main()
