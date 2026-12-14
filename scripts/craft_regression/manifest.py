"""Load the app catalog and immutable candidate inventory."""

import fnmatch
import hashlib
import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath


PROFILES = ("quick", "release")
ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,95}")
INTERACTION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}")
SHA256 = re.compile(r"[0-9a-f]{64}")
COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
PLATFORMS = {"linux", "macos", "windows", "freebsd"}
ARCHITECTURES = {"x64", "arm64", "x86", "riscv64"}


class Invalid(ValueError):
    """An input cannot be used as test or release evidence."""


def require(condition, message):
    if not condition:
        raise Invalid(message)


def object_fields(value, required, optional=(), *, label):
    require(isinstance(value, dict), f"{label} must be an object")
    missing = set(required) - value.keys()
    unknown = value.keys() - set(required) - set(optional)
    require(not missing, f"{label} lacks {', '.join(sorted(missing))}")
    require(not unknown, f"{label} has unknown fields {', '.join(sorted(unknown))}")
    return value


def unique_object(pairs):
    value = {}
    for key, item in pairs:
        require(key not in value, f"duplicate JSON field {key}")
        value[key] = item
    return value


def invalid_number(value):
    raise Invalid(f"non-finite JSON number {value}")


def finite_float(value):
    parsed = float(value)
    if not math.isfinite(parsed):
        invalid_number(value)
    return parsed


def parse_json(data, label):
    try:
        return json.loads(data, object_pairs_hook=unique_object, parse_constant=invalid_number, parse_float=finite_float)
    except RecursionError as error:
        raise Invalid(f"{label}: JSON nesting limit exceeded") from error
    except (ValueError, UnicodeError) as error:
        raise Invalid(f"{label}: {error}") from error


def read_json(path):
    data = path.read_bytes()
    return parse_json(data, path), hashlib.sha256(data).hexdigest()


def file_identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def digest_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        before = file_identity(os.fstat(stream.fileno()))
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
        # A rename can leave our open stream on the original file.
        require(before == file_identity(os.fstat(stream.fileno())) == file_identity(path.stat()),
                f"{path}: file changed while calculating SHA-256")
    return digest.hexdigest()


def canonical_digest(value):
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def identifier(value, label, *, pattern=ID):
    require(isinstance(value, str) and pattern.fullmatch(value), f"invalid {label}: {value!r}")
    return value


def relative_path(value, label):
    require(isinstance(value, str) and value and not any(character in value for character in ("\\", ":", "\0")),
            f"{label} must be a portable relative path")
    path = PurePosixPath(value)
    parts = value.split("/")
    require(not path.is_absolute() and all(p not in ("", ".", "..") for p in parts),
            f"{label} must be a portable relative path")
    return path


def file_within(root, path, label):
    path = path.resolve(strict=True)
    require(root in path.parents and path.is_file(), f"{label} must be a file inside {root}")
    return path


def checkout_manifest(root, path):
    # Keep the catalog's checkout path for quick selection, including when it is a symlink.
    file_within(root, path, "catalog")
    return path


def inventory_path(root, filename, label):
    return file_within(root, root.joinpath(*relative_path(filename, label).parts), label)


def pinned_path(root, item, label):
    path = inventory_path(root, item["path"], label)
    require(digest_file(path) == item["sha256"], f"{label} SHA-256 mismatch")
    return path


def ids(values, label):
    require(isinstance(values, list), f"{label} must be a list")
    found = [identifier(value, label) for value in values]
    require(len(set(found)) == len(found), f"{label} has duplicate entries")
    return found


def number(value, label):
    require(type(value) in (int, float) and 0 <= value <= 10**15 and math.isfinite(value),
            f"{label} must be a finite nonnegative number no larger than 10^15")
    return value


def integer(value, label, minimum=1, maximum=86400):
    require(type(value) is int and minimum <= value <= maximum,
            f"{label} must be an integer in [{minimum}, {maximum}]")
    return value


def file_inventory(value, label):
    require(isinstance(value, dict), f"{label} must be an object")
    for key, item in value.items():
        identifier(key, f"{label} ID")
        object_fields(item, ("path", "sha256"), label=f"{label} {key}")
        relative_path(item["path"], f"{label} {key}")
        require(isinstance(item["sha256"], str) and SHA256.fullmatch(item["sha256"]),
                f"{label} {key} must have a SHA-256")
    return value


def validate_budgets(budgets, scenario):
    names = set()
    require(isinstance(budgets, list), f"{scenario} budgets must be a list")
    for budget in budgets:
        object_fields(budget, ("metric", "unit", "statistic", "min_samples", "mode"),
                      ("max", "max_regression_percent", "min_delta"), label=f"{scenario} budget")
        name = identifier(budget["metric"], "metric")
        require(name not in names, f"{scenario} budgets repeat {name}")
        names.add(name)
        identifier(budget["unit"], "metric unit")
        require(budget["statistic"] in ("median", "p95", "max"), f"{name}: unknown statistic")
        integer(budget["min_samples"], f"{name} sample count", maximum=10000)
        require(budget["mode"] in ("advisory", "required"), f"{name}: unknown budget mode")
        relative = "max_regression_percent" in budget
        require("max" in budget or relative, f"{name}: budget needs an absolute or relative limit")
        require("min_delta" not in budget or relative, f"{name}: min_delta needs a relative limit")
        for field in ("max", "max_regression_percent", "min_delta"):
            if field in budget:
                number(budget[field], f"{name} {field}")


@dataclass(frozen=True)
class Manifest:
    app: str
    digest: str
    path: Path
    directory: Path
    targets: dict
    fixtures: dict
    catalog: frozenset
    release_coverage: frozenset
    scenarios: dict

    def plan(self, profile, target=None, scenario_ids=(), changed_paths=None, *, root=None):
        require(profile in PROFILES, f"unknown profile {profile}")
        require(target is None or target in self.targets, f"unknown test target {target}")
        available = {
            key: scenario for key, scenario in self.scenarios.items()
            if profile in scenario["profiles"] and (target is None or target in scenario["targets"])
        }
        if scenario_ids:
            scope = profile if target is None else f"{profile} on {target}"
            for key in scenario_ids:
                require(key in available, f"{key} is unavailable for {scope}")
            return {key: available[key] for key in dict.fromkeys(scenario_ids)}
        if profile == "quick" and changed_paths is not None:
            return self.affected_quick(available, changed_paths, root if root is not None else Path.cwd().resolve())
        return available

    def affected_quick(self, available, changed_paths, root):
        changed = set(changed_paths)

        def inside_changed(path):
            return path.is_relative_to(root) and path.relative_to(root).as_posix() in changed

        def file_changed(path):
            pending = [path]
            visited = set()
            try:
                while pending:
                    current = pending.pop()
                    for component in (current, *current.parents):
                        if not component.is_relative_to(root) or component == root:
                            break
                        if component in visited:
                            continue
                        visited.add(component)
                        # Resolve the parent so the link itself remains visible.
                        resolved = component.parent.resolve() / component.name
                        if inside_changed(component) or inside_changed(resolved):
                            return True
                        if resolved.is_symlink():
                            pending.append(resolved.parent / resolved.readlink())
            except (OSError, RuntimeError):
                # Let the scenario report an unreadable or cyclic input.
                return True
            return False

        if not changed or not available:
            return {key: scenario for key, scenario in available.items() if not scenario.get("paths")}
        if file_changed(self.path):
            return available

        scoped = [scenario for scenario in available.values() if scenario.get("paths")]
        fixtures = {key for scenario in scoped for key in scenario.get("fixtures", [])}
        adapters = {path for scenario in scoped for path in scenario.get("adapter_files", [])}
        changed_fixtures = {key for key in fixtures if file_changed(root / self.fixtures[key]["path"])}
        changed_adapters = {path for path in adapters if file_changed(self.directory / path)}
        return {
            key: scenario for key, scenario in available.items()
            if not scenario.get("paths")
            or not changed_fixtures.isdisjoint(scenario.get("fixtures", []))
            or not changed_adapters.isdisjoint(scenario.get("adapter_files", []))
            or any(fnmatch.fnmatchcase(path, pattern) for path in changed for pattern in scenario["paths"])
        }

    def required_release(self):
        return {
            (scenario_id, target): scenario
            for scenario_id, scenario in self.scenarios.items()
            if "release" in scenario["profiles"] and scenario.get("required", True)
            for target in scenario["targets"]
        }

    def plan_matrix(self, profile, scenario_ids=(), changed_paths=None, *, root=None):
        planned = self.plan(profile, scenario_ids=scenario_ids, changed_paths=changed_paths, root=root)
        matrix = {}
        for name, scenario in planned.items():
            for target in scenario["targets"]:
                matrix.setdefault(target, {})[name] = scenario
        return dict(sorted(matrix.items()))

    def release_manifest_digest(self):
        scenarios = {name: scenario for name, scenario in self.scenarios.items() if "release" in scenario["profiles"]}
        targets = {target for scenario in scenarios.values() for target in scenario["targets"]}
        targets.update(target for _, _, target in self.release_coverage)
        fixtures = {name for scenario in scenarios.values() for name in scenario.get("fixtures", [])}
        return canonical_digest({
            "version": 1,
            "app": self.app,
            "scenarios": scenarios,
            "targets": {name: self.targets[name] for name in targets},
            "fixtures": {name: self.fixtures[name] for name in fixtures},
            "release_coverage": sorted(self.release_coverage),
        })

    def planned_coverage(self):
        scenario_ids = {}
        for name, scenario in sorted(self.scenarios.items()):
            for target in scenario["targets"]:
                for item in scenario["covers"]:
                    entry = (item["interaction"], item["entry_point"], target)
                    scenario_ids.setdefault(entry, []).append(name)

        required_release = self.required_release()
        rows = []
        for interaction, entry_point, target in sorted(self.catalog):
            entry = (interaction, entry_point, target)
            names = scenario_ids.get(entry, [])
            rows.append({
                "interaction": interaction,
                "entry_point": entry_point,
                "target": target,
                "quick_scenarios": [name for name in names if "quick" in self.scenarios[name]["profiles"]],
                "release_scenarios": [name for name in names if "release" in self.scenarios[name]["profiles"]],
                "required_release_scenarios": [name for name in names if (name, target) in required_release],
                "required_interaction": entry in self.release_coverage,
            })
        return rows


def interaction_catalog(interactions, targets):
    catalog = set()
    require(isinstance(interactions, dict) and interactions, "interactions must be a nonempty object")
    for interaction, entry_points in interactions.items():
        identifier(interaction, "interaction ID", pattern=INTERACTION_ID)
        require(isinstance(entry_points, dict) and entry_points, f"{interaction} must declare entry points")
        for entry, eligible in entry_points.items():
            identifier(entry, "entry point ID")
            listed = ids(eligible, f"targets for {interaction}/{entry}")
            require(listed and set(listed) <= targets.keys(), f"unknown or empty targets for {interaction}/{entry}")
            catalog.update((interaction, entry, target) for target in listed)
    return frozenset(catalog)


def load_interaction_inventory(path, manifest):
    raw, digest = read_json(path)
    object_fields(raw, ("version", "app", "revision", "interactions"), label="interaction inventory")
    require(type(raw["version"]) is int and raw["version"] == 1, "unsupported interaction inventory version")
    require(raw["app"] == manifest.app, "interaction inventory does not belong to this app")
    source = raw["revision"]
    require(isinstance(source, str) and COMMIT.fullmatch(source), "interaction inventory must name a full source commit")
    return interaction_catalog(raw["interactions"], manifest.targets), source, digest


def load_manifest(path):
    raw, digest = read_json(path)
    object_fields(raw, ("version", "app", "targets", "interactions", "scenarios"),
                  ("fixtures", "release_coverage"), label="manifest")
    require(type(raw["version"]) is int and raw["version"] == 1, "unsupported manifest version")
    app = identifier(raw["app"], "app ID")
    targets = raw["targets"]
    require(isinstance(targets, dict) and targets, "targets must be a nonempty object")
    for key, target in targets.items():
        identifier(key, "target ID")
        object_fields(target, ("host_os", "host_arch"), label=f"target {key}")
        require(target["host_os"] in sorted(PLATFORMS) and target["host_arch"] in sorted(ARCHITECTURES),
                f"target {key} must declare a supported host OS and architecture")
    fixtures = file_inventory(raw.get("fixtures", {}), "fixtures")
    catalog = interaction_catalog(raw["interactions"], targets)

    release_coverage = set()
    declared = raw.get("release_coverage", [])
    require(isinstance(declared, list), "release_coverage must be a list")
    for item in declared:
        object_fields(item, ("interaction", "entry_point", "target"), label="release coverage")
        triple = (identifier(item["interaction"], "release coverage interaction", pattern=INTERACTION_ID),
                  identifier(item["entry_point"], "release coverage entry point"),
                  identifier(item["target"], "release coverage target"))
        require(triple in catalog, f"undeclared release coverage {'/'.join(triple)}")
        require(triple not in release_coverage, f"duplicate release coverage {'/'.join(triple)}")
        release_coverage.add(triple)

    scenarios = raw["scenarios"]
    require(isinstance(scenarios, dict) and scenarios, "scenarios must be a nonempty object")
    for key, scenario in scenarios.items():
        validate_scenario(key, scenario, targets, fixtures, catalog)
    return Manifest(app, digest, Path(os.path.abspath(path)), path.resolve().parent, targets, fixtures, catalog,
                    frozenset(release_coverage), scenarios)


def validate_scenario(key, scenario, targets, fixtures, catalog):
    identifier(key, "scenario ID")
    object_fields(scenario, ("profiles", "targets", "covers", "command", "timeout_seconds"),
                  ("fixtures", "artifacts", "executables", "paths", "required", "checks", "budgets", "adapter_files"),
                  label=f"scenario {key}")
    profiles = ids(scenario["profiles"], f"{key} profiles")
    require(profiles and set(profiles) <= set(PROFILES), f"{key}: unknown or empty profiles")
    eligible = ids(scenario["targets"], f"{key} targets")
    require(eligible and set(eligible) <= targets.keys(), f"{key}: unknown or empty targets")
    require(isinstance(scenario["covers"], list), f"{key}: coverage must be a list")
    covers = set()
    for item in scenario["covers"]:
        object_fields(item, ("interaction", "entry_point"), label=f"{key} coverage")
        interaction = identifier(item["interaction"], "interaction ID", pattern=INTERACTION_ID)
        entry = identifier(item["entry_point"], "entry point ID")
        require((interaction, entry) not in covers, f"{key}: duplicate coverage {interaction}/{entry}")
        require(all((interaction, entry, target) in catalog for target in eligible),
                f"{key}: undeclared coverage {interaction}/{entry} on a scenario target")
        covers.add((interaction, entry))
    require(set(ids(scenario.get("fixtures", []), f"{key} fixtures")) <= fixtures.keys(),
            f"{key}: undeclared fixture")
    artifacts = ids(scenario.get("artifacts", []), f"{key} artifacts")
    require(set(ids(scenario.get("executables", []), f"{key} executables")) <= set(artifacts),
            f"{key}: executable must be a declared artifact")
    require(type(scenario.get("required", True)) is bool, f"{key}: required must be a boolean")
    ids(scenario.get("checks", []), f"{key} checks")
    integer(scenario["timeout_seconds"], f"{key} timeout")
    command = scenario["command"]
    require(isinstance(command, list) and command and all(isinstance(arg, str) and "\0" not in arg for arg in command)
            and command[0], f"{key}: command must be a nonempty argument array")
    substitutions = {"{root}", "{work}", "{python}", "{revision}"}
    substitutions.update(f"{{fixture:{name}}}" for name in scenario.get("fixtures", []))
    substitutions.update(f"{{artifact:{name}}}" for name in artifacts)
    for arg in command:
        if arg.startswith(("{fixture:", "{artifact:")):
            require(arg in substitutions, f"{key}: undeclared or malformed input argument {arg}")
    for name in artifacts:
        require(f"{{artifact:{name}}}" in command, f"{key}: artifact {name} is not passed to the adapter")
    paths = scenario.get("paths", [])
    require(isinstance(paths, list), f"{key}: paths must be a list")
    for pattern in paths:
        relative_path(pattern, f"{key} changed path pattern")
    adapter_files = scenario.get("adapter_files", [])
    require(isinstance(adapter_files, list), f"{key}: adapter_files must be a list")
    files = [relative_path(path, f"{key} adapter file") for path in adapter_files]
    require(len(set(files)) == len(files), f"{key}: adapter_files has duplicate entries")
    validate_budgets(scenario.get("budgets", []), key)


def load_candidate(path, app):
    return validate_candidate(read_json(path)[0], app)


def validate_candidate(candidate, app=None):
    object_fields(candidate, ("version", "app", "revision", "artifacts"), label="candidate")
    require(type(candidate["version"]) is int and candidate["version"] == 1,
            "unsupported candidate version")
    identifier(candidate["app"], "candidate app")
    require(app is None or candidate["app"] == app, "candidate does not belong to this app")
    require(isinstance(candidate["revision"], str) and COMMIT.fullmatch(candidate["revision"]),
            "candidate must name a full source commit")
    require(bool(file_inventory(candidate["artifacts"], "artifacts")), "candidate has no artifacts")
    return candidate


def staged_artifact_match(root, name, pattern):
    label = f"artifact {name} pattern"
    require(relative_path(pattern, label).name == pattern, f"{label} must be a filename pattern")
    matches = sorted(
        path.name for path in root.iterdir()
        if (pattern.startswith(".") or not path.name.startswith("."))
        and fnmatch.fnmatchcase(path.name, pattern)
        and path.is_file()
    )
    require(len(matches) == 1, f"{label} {pattern!r} must match exactly one staged file; found {len(matches)}")
    return name, matches[0]


def candidate_inventory(manifest, source, artifact_root, entries):
    declared = {key for scenario in manifest.scenarios.values() for key in scenario.get("artifacts", [])}
    paths = {}
    for name, filename in entries:
        identifier(name, "artifact ID")
        require(name in declared, f"artifact {name} is not declared in the catalog")
        require(name not in paths, f"duplicate artifact ID {name}")
        paths[name] = (filename, inventory_path(artifact_root, filename, f"artifact {name}"))
    return {
        "version": 1, "app": manifest.app, "revision": source,
        "artifacts": {name: {"path": filename, "sha256": digest_file(path)}
                      for name, (filename, path) in paths.items()},
    }
