"""Compare scenario measurements within a known runner environment."""

import math
import statistics
from decimal import Decimal

from .manifest import Invalid, require
from .results import adapter_result, validate_passed_checks


def statistic(samples, name):
    if name == "median":
        return statistics.median(samples)
    if name == "max":
        return max(samples)
    return sorted(samples)[math.ceil(len(samples) * 0.95) - 1]


def observations(adapter):
    summaries = {}
    for name, metric in sorted(adapter.get("measurements", {}).items()):
        samples = metric["samples"]
        summaries[name] = {"unit": metric["unit"], "count": len(samples),
                           "median": statistic(samples, "median"), "p95": statistic(samples, "p95"),
                           "max": statistic(samples, "max")}
    return summaries


def measurement_value(adapter, budget):
    name = budget["metric"]
    metric = adapter.get("measurements", {}).get(name)
    require(metric is not None, f"{name}: measurement is missing")
    require(metric["unit"] == budget["unit"], f"{name}: unit differs from budget")
    require(len(metric["samples"]) >= budget["min_samples"], f"{name}: insufficient samples")
    samples, kind = metric["samples"], budget["statistic"]
    # Keep the existing report statistic for evidence. Budget arithmetic uses decimal values.
    return statistic(samples, kind), statistic([Decimal(str(sample)) for sample in samples], kind)


def baseline_for(report, baseline, row):
    runner_class = report["host"].get("runner_class")
    require(isinstance(runner_class, str) and runner_class.strip(), "relative budgets need a configured runner class")
    require(baseline is not None, "relative budget needs a baseline report")
    require(isinstance(baseline, dict) and type(baseline.get("version")) is int and baseline["version"] == 1,
            "unrecognized baseline report")
    require(baseline.get("app") == report["app"] and baseline.get("target") == report["target"]
            and baseline.get("profile") == report["profile"] and baseline.get("host") == report["host"],
            "baseline app, profile, target, or runner environment differs")
    previous = baseline_scenario(baseline, row, row["adapter"].get("checks", {}))
    require(previous.get("environment", {}) == row["adapter"].get("environment", {}),
            "adapter environments differ")
    return previous


def baseline_scenario(baseline, row, checks):
    baseline_results = baseline.get("results")
    require(isinstance(baseline_results, dict), "baseline lacks scenario results")
    prior = baseline_results.get(row["scenario"])
    require(isinstance(prior, dict) and type(prior.get("exit_code")) is int and prior["exit_code"] == 0,
            "baseline lacks a completed run of this scenario definition")
    digest = "workload_digest" if "workload_digest" in prior and "workload_digest" in row else "scenario_digest"
    require(prior.get(digest) == row[digest], "baseline was collected with a different scenario workload")
    previous = adapter_result(prior.get("adapter"))
    require(previous["status"] == "passed", "baseline behavior did not pass")
    validate_passed_checks(previous, checks)
    return previous


def evaluate(budgets, report, baseline, row):
    evaluated = []
    for budget in budgets:
        result = {"metric": budget["metric"], "unit": budget["unit"], "statistic": budget["statistic"],
                  "mode": budget["mode"], "status": "passed"}
        try:
            result["actual"], actual = measurement_value(row["adapter"], budget)
            if "max" in budget and actual > Decimal(str(budget["max"])):
                result.update(status="failed", reason="absolute limit exceeded")
            if "max_regression_percent" in budget:
                result["baseline"], previous = measurement_value(baseline_for(report, baseline, row), budget)
                delta = actual - previous
                percent = Decimal(str(budget["max_regression_percent"]))
                limit = max(previous * percent / 100, Decimal(str(budget.get("min_delta", 0))))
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
