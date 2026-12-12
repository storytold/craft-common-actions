"""Compare scenario measurements within a known runner environment."""

import math
import statistics

from .manifest import Invalid, identifier, number, object_fields, require


def adapter_result(raw):
    object_fields(raw, ("version", "status"), ("message", "environment", "measurements"), label="adapter result")
    require(type(raw["version"]) is int and raw["version"] == 1, "unsupported adapter result version")
    require(raw["status"] in ("passed", "failed", "skipped"), "invalid adapter result status")
    require(isinstance(raw.get("message", ""), str), "invalid adapter result message")
    require(raw["status"] == "passed" or bool(raw.get("message", "").strip()),
            "failed and skipped adapter results need a reason")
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


def statistic(samples, name):
    if name == "median":
        return statistics.median(samples)
    if name == "max":
        return max(samples)
    return sorted(samples)[math.ceil(len(samples) * 0.95) - 1]


def measurement_value(adapter, budget):
    name = budget["metric"]
    metric = adapter.get("measurements", {}).get(name)
    require(metric is not None, f"{name}: measurement is missing")
    require(metric["unit"] == budget["unit"], f"{name}: unit differs from budget")
    require(len(metric["samples"]) >= budget["min_samples"], f"{name}: insufficient samples")
    return statistic(metric["samples"], budget["statistic"])


def baseline_for(report, baseline, row):
    runner_class = report["host"].get("runner_class")
    require(isinstance(runner_class, str) and runner_class.strip(), "relative budgets need a configured runner class")
    require(baseline is not None, "relative budget needs a baseline report")
    require(isinstance(baseline, dict) and type(baseline.get("version")) is int and baseline["version"] == 1,
            "unrecognized baseline report")
    require(baseline.get("app") == report["app"] and baseline.get("target") == report["target"]
            and baseline.get("profile") == report["profile"] and baseline.get("host") == report["host"],
            "baseline app, profile, target, or runner environment differs")
    baseline_results = baseline.get("results")
    require(isinstance(baseline_results, dict), "baseline lacks scenario results")
    prior = baseline_results.get(row["scenario"])
    require(isinstance(prior, dict) and type(prior.get("exit_code")) is int and prior["exit_code"] == 0
            and prior.get("scenario_digest") == row["scenario_digest"],
            "baseline lacks a completed run of this scenario definition")
    previous = adapter_result(prior.get("adapter"))
    require(previous["status"] == "passed", "baseline behavior did not pass")
    require(previous.get("environment", {}) == row["adapter"].get("environment", {}),
            "adapter environments differ")
    return previous


def evaluate(budgets, report, baseline, row):
    evaluated = []
    for budget in budgets:
        result = {"metric": budget["metric"], "unit": budget["unit"], "statistic": budget["statistic"],
                  "mode": budget["mode"], "status": "passed"}
        try:
            actual = measurement_value(row["adapter"], budget)
            result["actual"] = actual
            if "max" in budget and actual > budget["max"]:
                result.update(status="failed", reason="absolute limit exceeded")
            if "max_regression_percent" in budget:
                previous = measurement_value(baseline_for(report, baseline, row), budget)
                result["baseline"] = previous
                delta = actual - previous
                limit = max(previous * (budget["max_regression_percent"] / 100), budget.get("min_delta", 0))
                if delta > limit:
                    reason = "absolute and relative limits exceeded" if result["status"] == "failed" else "relative limit exceeded"
                    result.update(status="failed", reason=reason)
        except Invalid as error:
            if result["status"] == "failed":
                result["baseline_error"] = str(error)
            else:
                result.update(status="unverified", reason=str(error))
        evaluated.append(result)
    return evaluated
