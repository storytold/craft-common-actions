"""Validate the verdict, named behavior checks, and samples from an adapter."""

from .manifest import identifier, number, object_fields, require


def validate_status(result, label):
    require(result["status"] in ("passed", "failed", "skipped"), f"invalid {label} status")
    message = result.get("message", "")
    require(isinstance(message, str), f"invalid {label} message")
    require(result["status"] == "passed" or bool(message.strip()), f"failed or skipped {label} needs a reason")


def adapter_result(raw):
    object_fields(raw, ("version", "status"), ("message", "checks", "environment", "measurements"), label="adapter result")
    require(type(raw["version"]) is int and raw["version"] == 1, "unsupported adapter result version")
    validate_status(raw, "adapter result")
    checks = raw.get("checks", {})
    require(isinstance(checks, dict), "adapter checks must be an object")
    for name, check in checks.items():
        identifier(name, "behavior check ID")
        object_fields(check, ("status",), ("message",), label=f"check {name}")
        validate_status(check, f"check {name}")
    environment = raw.get("environment", {})
    require(isinstance(environment, dict) and all(isinstance(v, str) for v in environment.values()),
            "adapter environment must map labels to strings")
    measurements = raw.get("measurements", {})
    require(isinstance(measurements, dict), "measurements must be an object")
    for key, measurement in measurements.items():
        identifier(key, "metric name")
        object_fields(measurement, ("unit", "samples"), label=f"metric {key}")
        identifier(measurement["unit"], "metric unit")
        samples = measurement["samples"]
        require(isinstance(samples, list) and 1 <= len(samples) <= 10000, f"{key}: invalid sample count")
        for sample in samples:
            number(sample, f"{key} sample")
    return raw


def validate_passed_checks(adapter, declared):
    checks = adapter.get("checks", {})
    unexpected = sorted(checks.keys() - set(declared))
    require(not unexpected, f"undeclared behavior checks: {', '.join(unexpected)}")
    for name in declared:
        require(name in checks, f"missing behavior check: {name}")
        check = checks[name]
        require(check["status"] == "passed",
                f"behavior check {name} {check['status']}: {check.get('message', '')}")
