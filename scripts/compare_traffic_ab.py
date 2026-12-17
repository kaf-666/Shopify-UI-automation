"""Compare two Website Smoke V1 runs using Traffic Inventory summaries.

The tool reads only aggregate, already-sanitized artifacts:
  <run_dir>/results.json
  <run_dir>/traffic/summary.json
  <run_dir>/traffic/blocking-summary.json   (optional)

It never opens a browser, contacts a storefront, or reads raw request records.
Exit 0 means the comparison was valid; 1 means invalid/missing artifacts;
``--fail-on-regression`` additionally returns 1 when a baseline PASS case is
not PASS in the candidate run.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from utils.stability import atomic_write_json


class CompareError(ValueError):
    """Fixed-code artifact comparison failure."""


def _read_json(path: Path, code: str) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CompareError(code) from exc
    if not isinstance(value, dict):
        raise CompareError(code)
    return value


def locate_run_dir(raw_path: str) -> Path:
    path = Path(raw_path)
    if path.is_file():
        if path.name == "summary.json" and path.parent.name == "traffic":
            path = path.parent.parent
        elif path.name == "results.json":
            path = path.parent
        else:
            raise CompareError("RUN_DIRECTORY_INVALID")
    if not path.is_dir():
        raise CompareError("RUN_DIRECTORY_NOT_FOUND")
    if (path / "results.json").is_file():
        return path
    if path.name == "publish" and path.is_dir():
        children = [
            child for child in sorted(path.iterdir())
            if child.is_dir() and (child / "results.json").is_file()
        ]
        if len(children) == 1:
            return children[0]
    raise CompareError("CURRENT_RESULTS_MISSING")


def _case_statuses(results: dict) -> dict[str, str]:
    statuses: dict[str, str] = {}
    for viewport in results.get("viewports") or []:
        if not isinstance(viewport, dict):
            continue
        viewport_name = str(viewport.get("viewport") or "unknown")
        for case in viewport.get("cases") or []:
            if not isinstance(case, dict):
                continue
            case_id = str(case.get("case_id") or "UNKNOWN_CASE")
            statuses[f"{viewport_name}/{case_id}"] = str(case.get("status") or "UNKNOWN")
    return statuses


def _counts(results: dict) -> dict[str, int]:
    summary = results.get("summary") if isinstance(results.get("summary"), dict) else {}
    return {
        "pass": int(summary.get("pass") or 0),
        "fail": int(summary.get("fail") or 0),
        "blocked": int(summary.get("blocked") or 0),
        "total": int(summary.get("total") or 0),
    }


def _traffic_metrics(summary: dict) -> dict[str, Any]:
    party = summary.get("party") if isinstance(summary.get("party"), dict) else {}
    static_cache = (
        summary.get("static_cache_analysis")
        if isinstance(summary.get("static_cache_analysis"), dict)
        else {}
    )

    def fixed_map(raw: Any) -> dict[str, int]:
        if not isinstance(raw, dict):
            return {}
        return {str(key): int(value or 0) for key, value in sorted(raw.items())}

    classification_raw = (
        summary.get("classification") if isinstance(summary.get("classification"), dict) else {}
    )
    classification = {
        str(name): int((values or {}).get("request_count") or 0)
        for name, values in sorted(classification_raw.items())
        if isinstance(values, dict)
    }
    return {
        "inventory_status": str(summary.get("traffic_inventory_status") or "UNKNOWN"),
        "total_requests": int(summary.get("total_requests") or 0),
        "failed_requests": int(summary.get("failed_requests") or 0),
        "first_party": int(party.get("first_party") or 0),
        "third_party": int(party.get("third_party") or 0),
        "by_resource_type": fixed_map(summary.get("by_resource_type")),
        "classification": classification,
        "cache_repeat_candidate_requests": int(summary.get("cache_repeat_candidate_requests") or 0),
        "cache_repeat_unique_resources": int(summary.get("cache_repeat_unique_resources") or 0),
        "repeated_static_requests": int(static_cache.get("repeated_static_requests") or 0),
        "repeated_static_unique_resources": int(static_cache.get("repeated_static_unique_resources") or 0),
        "cache_signal_requests": int(static_cache.get("cache_signal_requests") or 0),
        "superseded_page_requests": int(summary.get("total_superseded_page_requests") or 0),
    }


def _runtime_metrics(results: dict) -> dict[str, Any]:
    runtime = results.get("runtime") if isinstance(results.get("runtime"), dict) else {}
    viewports = runtime.get("viewports") if isinstance(runtime.get("viewports"), dict) else {}
    experiments: set[str] = set()
    reductions: set[str] = set()
    boundary = {
        "signed_static_fetch_count": 0,
        "signed_static_continue_count": 0,
        "transport_errors": 0,
        "closing_cancellation_count": 0,
    }
    for meta in viewports.values():
        if not isinstance(meta, dict):
            continue
        summary = meta.get("request_boundary")
        if isinstance(summary, dict):
            for key in boundary:
                if key in {"signed_static_fetch_count", "signed_static_continue_count"}:
                    boundary[key] += int(summary.get(key) or 0)
                elif key == "transport_errors":
                    boundary[key] += len(summary.get("transport_errors") or [])
                else:
                    boundary[key] += int(summary.get(key) or 0)
            if summary.get("transport_experiment"):
                experiments.add(str(summary["transport_experiment"]))
        explicit = meta.get("transport_experiment")
        if isinstance(explicit, dict) and explicit.get("experiment"):
            experiments.add(str(explicit["experiment"]))
        reduction = meta.get("traffic_reduction")
        if isinstance(reduction, dict) and reduction.get("enabled") and reduction.get("experiment"):
            reductions.add(str(reduction["experiment"]))
    return {
        "transport_experiment": sorted(experiments),
        "traffic_reduction": sorted(reductions),
        "boundary": boundary,
    }


def load_run(raw_path: str) -> dict[str, Any]:
    run_dir = locate_run_dir(raw_path)
    results = _read_json(run_dir / "results.json", "CURRENT_RESULTS_INVALID")
    traffic_path = run_dir / "traffic" / "summary.json"
    if not traffic_path.is_file():
        raise CompareError("TRAFFIC_INVENTORY_MISSING")
    traffic = _read_json(traffic_path, "TRAFFIC_INVENTORY_INVALID")
    identity = results.get("execution_context")
    identity = identity if isinstance(identity, dict) else {}
    runtime = _runtime_metrics(results)
    blocking_path = run_dir / "traffic" / "blocking-summary.json"
    blocking = None
    if blocking_path.is_file():
        raw_blocking = _read_json(blocking_path, "TRAFFIC_BLOCKING_INVALID")
        blocking = {
            "experiment": str(raw_blocking.get("experiment") or "UNKNOWN"),
            "matched_requests": int(raw_blocking.get("matched_requests") or 0),
            "blocked_requests": int(raw_blocking.get("blocked_requests") or 0),
            "by_rule": {
                str(key): int(value or 0)
                for key, value in sorted((raw_blocking.get("by_rule") or {}).items())
            },
        }
    viewports = sorted({
        str(item.get("viewport") or "unknown")
        for item in results.get("viewports") or []
        if isinstance(item, dict)
    })
    return {
        "run_dir": run_dir.as_posix(),
        "site": str(results.get("site") or identity.get("site") or ""),
        "run_id": str(results.get("run_id") or identity.get("run_id") or ""),
        "commit_sha": str(identity.get("commit_sha") or ""),
        "viewports": viewports,
        "overall_status": str(results.get("overall_status") or "UNKNOWN"),
        "duration_ms": int(results.get("duration_ms") or 0),
        "case_counts": _counts(results),
        "case_statuses": _case_statuses(results),
        "traffic": _traffic_metrics(traffic),
        "transport_experiment": runtime["transport_experiment"],
        "traffic_reduction": runtime["traffic_reduction"],
        "boundary": runtime["boundary"],
        "blocking": blocking,
    }


def _delta_map(left: dict[str, int], right: dict[str, int]) -> dict[str, int]:
    return {
        key: int(right.get(key, 0)) - int(left.get(key, 0))
        for key in sorted(set(left) | set(right))
    }


def build_comparison(baseline: dict, candidate: dict) -> dict:
    baseline_cases = baseline["case_statuses"]
    candidate_cases = candidate["case_statuses"]
    regressions = sorted(
        key for key, status in baseline_cases.items()
        if status == "PASS" and candidate_cases.get(key) != "PASS"
    )
    fixes = sorted(
        key for key, status in baseline_cases.items()
        if status != "PASS" and candidate_cases.get(key) == "PASS"
    )
    traffic_left, traffic_right = baseline["traffic"], candidate["traffic"]
    traffic_fields = (
        "total_requests",
        "failed_requests",
        "first_party",
        "third_party",
        "cache_repeat_candidate_requests",
        "cache_repeat_unique_resources",
        "repeated_static_requests",
        "repeated_static_unique_resources",
        "cache_signal_requests",
        "superseded_page_requests",
    )
    traffic_delta = {
        field: int(traffic_right[field]) - int(traffic_left[field])
        for field in traffic_fields
    }
    traffic_delta["by_resource_type"] = _delta_map(
        traffic_left["by_resource_type"], traffic_right["by_resource_type"]
    )
    traffic_delta["classification"] = _delta_map(
        traffic_left["classification"], traffic_right["classification"]
    )
    boundary_delta = {
        key: int(candidate["boundary"].get(key, 0)) - int(baseline["boundary"].get(key, 0))
        for key in sorted(set(baseline["boundary"]) | set(candidate["boundary"]))
    }
    case_counts_delta = {
        key: int(candidate["case_counts"].get(key, 0)) - int(baseline["case_counts"].get(key, 0))
        for key in ("pass", "fail", "blocked", "total")
    }
    warnings: list[str] = []
    if baseline["site"] != candidate["site"]:
        warnings.append("SITE_MISMATCH")
    if baseline["viewports"] != candidate["viewports"]:
        warnings.append("VIEWPORTS_MISMATCH")
    if baseline["commit_sha"] and candidate["commit_sha"] and baseline["commit_sha"] != candidate["commit_sha"]:
        warnings.append("COMMIT_MISMATCH")
    if baseline["traffic"]["inventory_status"] != "COMPLETE":
        warnings.append("BASELINE_INVENTORY_" + baseline["traffic"]["inventory_status"])
    if candidate["traffic"]["inventory_status"] != "COMPLETE":
        warnings.append("CANDIDATE_INVENTORY_" + candidate["traffic"]["inventory_status"])
    if regressions:
        warnings.append("CASE_REGRESSIONS")
    return {
        "schema_version": "1.0",
        "baseline": baseline,
        "candidate": candidate,
        "delta": {
            "traffic": traffic_delta,
            "boundary": boundary_delta,
            "boundary_transport_errors": (
                int(candidate["boundary"].get("transport_errors", 0))
                - int(baseline["boundary"].get("transport_errors", 0))
            ),
            "case_counts": case_counts_delta,
            "duration_ms": candidate["duration_ms"] - baseline["duration_ms"],
        },
        "case_regressions": regressions,
        "case_fixes": fixes,
        "checks": {
            "same_site": baseline["site"] == candidate["site"],
            "same_viewports": baseline["viewports"] == candidate["viewports"],
            "baseline_has_inventory": baseline["traffic"]["inventory_status"] == "COMPLETE",
            "candidate_has_inventory": candidate["traffic"]["inventory_status"] == "COMPLETE",
            "candidate_transport_experiment": candidate["transport_experiment"],
            "candidate_traffic_reduction": candidate["traffic_reduction"],
            "case_regression_count": len(regressions),
            "warnings": warnings,
        },
    }


def render_text(comparison: dict) -> str:
    baseline = comparison["baseline"]
    candidate = comparison["candidate"]
    delta = comparison["delta"]
    lines = [
        "=== Traffic Inventory A/B Comparison ===",
        f"Baseline:  site={baseline['site']} run={baseline['run_id']} status={baseline['overall_status']}",
        f"Candidate: site={candidate['site']} run={candidate['run_id']} status={candidate['overall_status']}",
        f"Experiments: transport={candidate['transport_experiment'] or ['default']} "
        f"reduction={candidate['traffic_reduction'] or ['off']}",
        "",
        "Traffic:",
        f"  total_requests       {baseline['traffic']['total_requests']} -> "
        f"{candidate['traffic']['total_requests']} ({delta['traffic']['total_requests']:+d})",
        f"  failed_requests      {baseline['traffic']['failed_requests']} -> "
        f"{candidate['traffic']['failed_requests']} ({delta['traffic']['failed_requests']:+d})",
        f"  first_party          {baseline['traffic']['first_party']} -> "
        f"{candidate['traffic']['first_party']} ({delta['traffic']['first_party']:+d})",
        f"  third_party          {baseline['traffic']['third_party']} -> "
        f"{candidate['traffic']['third_party']} ({delta['traffic']['third_party']:+d})",
        f"  repeated_static      {baseline['traffic']['repeated_static_requests']} -> "
        f"{candidate['traffic']['repeated_static_requests']} "
        f"({delta['traffic']['repeated_static_requests']:+d})",
        f"  superseded_requests  {baseline['traffic']['superseded_page_requests']} -> "
        f"{candidate['traffic']['superseded_page_requests']} "
        f"({delta['traffic']['superseded_page_requests']:+d})",
        "",
        "Transport boundary:",
        f"  signed_static_fetch_counts     {baseline['boundary']['signed_static_fetch_count']} -> "
        f"{candidate['boundary']['signed_static_fetch_count']} "
        f"({delta['boundary']['signed_static_fetch_count']:+d})",
        f"  signed_static_continue_counts  {baseline['boundary']['signed_static_continue_count']} -> "
        f"{candidate['boundary']['signed_static_continue_count']} "
        f"({delta['boundary']['signed_static_continue_count']:+d})",
        f"  transport_error_counts         {baseline['boundary']['transport_errors']} -> "
        f"{candidate['boundary']['transport_errors']} "
        f"({delta['boundary_transport_errors']:+d})",
        "",
        "Business cases:",
        f"  pass/fail/blocked    {baseline['case_counts']['pass']}/"
        f"{baseline['case_counts']['fail']}/{baseline['case_counts']['blocked']} -> "
        f"{candidate['case_counts']['pass']}/{candidate['case_counts']['fail']}/"
        f"{candidate['case_counts']['blocked']}",
        f"  duration_ms          {baseline['duration_ms']} -> {candidate['duration_ms']} "
        f"({delta['duration_ms']:+d})",
        f"  regressions          {', '.join(comparison['case_regressions']) or 'none'}",
        f"  fixes                {', '.join(comparison['case_fixes']) or 'none'}",
    ]
    warnings = comparison["checks"]["warnings"]
    if warnings:
        lines.append(f"Warnings: {', '.join(warnings)}")
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Compare two smoke runs via Traffic Inventory")
    parser.add_argument("--baseline", required=True, help="baseline run artifact directory")
    parser.add_argument("--candidate", required=True, help="candidate run artifact directory")
    parser.add_argument("--output", help="optional comparison JSON output path")
    parser.add_argument("--json", action="store_true", help="print machine-readable JSON")
    parser.add_argument(
        "--fail-on-regression",
        action="store_true",
        help="return 1 when a baseline PASS case is not PASS in the candidate",
    )
    args = parser.parse_args(argv)
    try:
        comparison = build_comparison(load_run(args.baseline), load_run(args.candidate))
    except CompareError as exc:
        print(f"Traffic A/B comparison: FAIL ({exc})")
        return 1
    if args.output:
        try:
            atomic_write_json(Path(args.output), comparison)
        except OSError as exc:
            print(f"Traffic A/B comparison: FAIL (OUTPUT_WRITE_FAILED: {type(exc).__name__})")
            return 1
    if args.json:
        print(json.dumps(comparison, ensure_ascii=False, indent=2, sort_keys=False))
    else:
        print(render_text(comparison))
    if args.fail_on_regression and comparison["case_regressions"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
