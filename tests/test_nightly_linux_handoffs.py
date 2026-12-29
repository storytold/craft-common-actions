"""The Linux package jobs hand every format selection over to the artifacts the signer reads."""
import itertools
import pathlib
import re
import sys
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import nightly_release_request as request

JOBS = yaml.safe_load((ROOT / ".github/workflows/nightly-unsigned.yml").read_text())["jobs"]
PACKAGE_JOBS = ("build-linux-packages", "build-linux-arch-arm", "build-linux-arch-intel", "build-linux-flatpak")
FORMATS = ("deb", "arch", "flatpak", "oci")
FINAL = "nightly-linux-packages-x86_64"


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
    """Follow one job's package files: 'launcher' (Arch handoff tarball), 'tarball', 'arch' and 'other'."""
    files = {"launcher", "tarball", "other"} if name == "build-linux-packages" else set()
    for step in job["steps"]:
        if "if" in step and not evaluate(step["if"], context):
            continue
        title, action = step.get("name", ""), step.get("uses", "").split("@")[0]
        if re.match(r"Build \w+ Arch package", title):
            assert "launcher" in files, f"{name} builds the Arch package without its tarball"
            files.add("arch")
        elif title.startswith("Smoke-test side-by-side install"):
            assert "tarball" in files, f"{name} tests the install without the ordinary tarball"
        elif title.startswith("Remove duplicate unsigned tarballs"):
            files.discard("tarball")
        if action not in ("actions/upload-artifact", "actions/download-artifact"):
            continue
        artifact = re.sub(r"\$\{\{ matrix\.(\w+) \}\}", lambda m: row[m[1]], step["with"]["name"])
        artifact = artifact.removesuffix("-${{ github.run_id }}-${{ github.run_attempt }}")
        if action == "actions/download-artifact":
            assert artifact in artifacts, f"{name} downloads {artifact}, which no earlier job uploaded"
            files |= artifacts[artifact]
            continue
        assert artifact not in artifacts, f"{artifact} is uploaded twice"
        artifacts[artifact] = {"dist/release/*": files - {"launcher"}, "dist/release/*.pkg.tar.zst": files & {"arch"},
                               "${{ steps.tarball.outputs.path }}": files & {"launcher"}}[step["with"]["path"]]


def simulate(formats, failed=()):
    """Run the package jobs in order; return each job's result, the artifacts and whether attestation starts."""
    context = {"needs.select-platforms.outputs.platforms": '["linux-x86_64"]',
               "needs.select-platforms.outputs.linux-package-formats": "[" + ",".join(f'"{f}"' for f in formats) + "]",
               "needs.admit-app.outputs.ok": "true", "github.ref": "refs/heads/main", "inputs.web-packages": False}
    results = {name: "failure" if name in failed else "success" for name in
               ("admit-app", "git-sources", "select-platforms", "nightly-identity", "build-linux", "build-freebsd-packages")}
    results["build-web"] = "skipped"
    artifacts = {}

    def starts(name):
        job = JOBS[name]
        needs = {f"needs.{need}.result": results[need] for need in job["needs"]}
        context.update(needs)
        return ("cancelled()" in job["if"] or set(needs.values()) == {"success"}) and evaluate(job["if"], context)

    for name in PACKAGE_JOBS:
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

    def test_a_failed_producer_stops_the_attestation(self):
        for formats, failed in ((("deb", "arch"), "build-linux-arch-intel"), (("deb", "arch", "flatpak"), "build-linux-arch-intel"),
                                (("deb", "arch"), "build-linux-arch-arm"), (("deb",), "build-linux"), ((), "build-linux")):
            with self.subTest(formats=formats, failed=failed):
                _, artifacts, attested = simulate(formats, failed=(failed,))
                self.assertFalse(attested)
                if failed == "build-linux-arch-intel":
                    self.assertNotIn(FINAL, artifacts)


if __name__ == "__main__":
    unittest.main()
