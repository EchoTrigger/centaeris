"""Validate archived working-set measurements without launching retired binaries."""
import json
import math


def percentile(values, fraction):
    ordered = sorted(values)
    if not ordered:
        raise ValueError("empty measurement group")
    return ordered[max(0, math.ceil(len(ordered) * fraction) - 1)]


def validate_sample(sample):
    """Recheck task evidence independently of the executable's passed flag."""
    errors = []
    try:
        actual = json.loads(sample.get("reply", ""))
    except (ValueError, TypeError):
        actual = None
    if actual != sample.get("expected"):
        errors.append("task_result_mismatch")
    if sample.get("stop") != "finalized" or sample.get("error"):
        errors.append("runtime_not_finalized")
    case = sample.get("case")
    needs_read = sample.get("mode") == "perf" or case in {"normal-tool", "tool-chain", "steer-owner"}
    if sample.get("proofReads") != int(needs_read):
        errors.append("tool_read_count_mismatch")
    expected_compactions = 2 if str(case).startswith("repeat-") else int(str(case).startswith("compact-") or case == "reopen-context")
    if sample.get("compactions") != [True] * expected_compactions:
        errors.append("compaction_count_or_outcome_mismatch")
    if sample.get("summaryCalls") != expected_compactions:
        errors.append("summary_dispatch_count_mismatch")
    if case == "steer-owner" and (sample.get("mainCalls", 0) < 2 or not sample.get("steerInputObserved")):
        errors.append("correction_not_observed_at_model_boundary")
    if not 0 <= sample.get("mainCalls", -1) <= 6 or not 0 <= sample.get("summaryCalls", -1) <= 2:
        errors.append("model_dispatch_limit_exceeded")
    for field in ("elapsedMs", "firstRequestPreparedMs", "costUpperUsd"):
        value = sample.get(field)
        if not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            errors.append(f"invalid_{field}")
    return errors
