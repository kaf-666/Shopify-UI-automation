"""Offline validation for Traffic Inventory A/B comparison artifacts."""

from __future__ import annotations

import json
from pathlib import Path

from scripts import compare_traffic_ab as ab


def _results(
    *,
    site: str = "shirees",
    run_id: str = "baseline",
    overall: str = "PASS",
    case_status: str = "PASS",
    duration_ms: int = 1000,
    experiment: str | None = None,
    reduction: str | None = None,
    fetch_count: int = 0,
    continue_count: int = 0,
    transport_errors: int = 0,
) -> dict:
    cases = []
    for viewport in ("desktop", "mobile"):
        cases.append(
            {
                "viewport": viewport,
                "cases": [
                    {"case_id": "WSMOKE-DIRECT-01", "status": "PASS"},
                    {
                        "case_id": "WSMOKE-CART-03",
                        "status": case_status if viewport == "desktop" else "PASS",
                    },
                ],
            }
        )
    boundary = {
        "transport_experiment": experiment,
        "signed_static_fetch_count": fetch_count,
        "signed_static_continue_count": continue_count,
        "transport_errors": [{"code": "X"}] * transport_errors,
    }
    viewport_meta = {}
    for viewport in ("desktop", "mobile"):
        error_split = transport_errors // 2
        meta = {
            "request_boundary": {
                **boundary,
                "signed_static_fetch_count": fetch_count // 2 if viewport == "desktop" else fetch_count - fetch_count // 2,
                "signed_static_continue_count": continue_count // 2 if viewport == "desktop" else continue_count - continue_count // 2,
                "transport_errors": (
                    boundary["transport_errors"][:error_split]
                    if viewport == "desktop"
                    else boundary["transport_errors"][error_split:]
                ),
            }
        }
        if experiment:
            meta["transport_experiment"] = {"experiment": experiment, "enabled": True}
        if reduction:
            meta["traffic_reduction"] = {"experiment": reduction, "enabled": True}
        viewport_meta[viewport] = meta
    pass_count = 4 if case_status == "PASS" else 3
    fail_count = 0 if case_status == "PASS" else 1
    return {
        "schema_version": "1.1",
        "run_id": run_id,
        "site": site,
        "execution_context": {
            "suite": "website_smoke_v1",
            "site": site,
            "run_id": run_id,
            "commit_sha": "a" * 40,
        },
        "started_at": "2026-12-17T00:00:00+00:00",
        "finished_at": "2026-12-17T00:01:00+00:00",
        "duration_ms": duration_ms,
        "overall_status": overall,
        "summary": {"pass": pass_count, "fail": fail_count, "blocked": 0, "total": 4},
        "viewports": cases,
        "runtime": {"viewports": viewport_meta},
        "fatal_error": None,
    }


def _traffic(
    *,
    total: int,
    failed: int = 0,
    first_party: int = 100,
    third_party: int = 50,
    requests_by_type: dict | None = None,
    classification: dict | None = None,
    repeated_static: int = 3,
    cache_repeat: int = 4,
) -> dict:
    return {
        "traffic_inventory_status": "COMPLETE",
        "total_requests": total,
        "failed_requests": failed,
        "party": {"first_party": first_party, "third_party": third_party},
        "by_resource_type": requests_by_type or {"document": 2, "script": 10, "image": 5},
        "classification": {
            name: {"request_count": count, "percentage": 0.0}
            for name, count in (classification or {"REQUIRED": 50, "OPTIONAL": 10}).items()
        },
        "cache_repeat_candidate_requests": cache_repeat,
        "cache_repeat_unique_resources": 2,
        "static_cache_analysis": {
            "repeated_static_requests": repeated_static,
            "repeated_static_unique_resources": 2,
            "cache_signal_requests": 6,
        },
        "total_superseded_page_requests": 1,
    }


def _run_dir(root: Path, name: str, results: dict, traffic: dict, blocking: dict | None = None) -> Path:
    run_dir = root / name
    traffic_dir = run_dir / "traffic"
    traffic_dir.mkdir(parents=True)
    (run_dir / "results.json").write_text(json.dumps(results), encoding="utf-8")
    (traffic_dir / "summary.json").write_text(json.dumps(traffic), encoding="utf-8")
    if blocking is not None:
        (traffic_dir / "blocking-summary.json").write_text(
            json.dumps(blocking), encoding="utf-8"
        )
    return run_dir


def test_comparison_reports_traffic_boundary_and_case_regressions(tmp_path, capsys):
    baseline = _run_dir(
        tmp_path / "runs",
        "baseline",
        _results(run_id="baseline", duration_ms=1000),
        _traffic(total=120),
    )
    candidate = _run_dir(
        tmp_path / "runs",
        "candidate",
        _results(
            run_id="candidate",
            overall="FAIL",
            case_status="FAIL",
            duration_ms=800,
            experiment="static-cache-v1",
            reduction="telemetry-v1",
            fetch_count=10,
            continue_count=40,
            transport_errors=1,
        ),
        _traffic(total=90),
        blocking={"experiment": "telemetry-v1", "matched_requests": 5, "blocked_requests": 5,
                  "by_rule": {"facebook_pixel": 5}},
    )
    output = tmp_path / "comparison.json"

    code = ab.main([
        "--baseline", str(baseline),
        "--candidate", str(candidate / "traffic" / "summary.json"),
        "--output", str(output),
        "--fail-on-regression",
    ])

    assert code == 1  # regression flag requested and a case regressed
    comparison = json.loads(output.read_text(encoding="utf-8"))
    assert comparison["checks"]["same_site"] is True
    assert comparison["checks"]["candidate_has_inventory"] is True
    assert comparison["checks"]["candidate_transport_experiment"] == ["static-cache-v1"]
    assert comparison["checks"]["candidate_traffic_reduction"] == ["telemetry-v1"]
    assert comparison["checks"]["case_regression_count"] == 1
    assert comparison["case_regressions"] == ["desktop/WSMOKE-CART-03"]
    assert comparison["delta"]["traffic"]["total_requests"] == -30
    assert comparison["delta"]["traffic"]["failed_requests"] == 0
    assert comparison["delta"]["boundary"]["signed_static_fetch_count"] == 10
    assert comparison["delta"]["boundary"]["signed_static_continue_count"] == 40
    assert comparison["delta"]["boundary_transport_errors"] == 1
    assert comparison["delta"]["duration_ms"] == -200
    assert comparison["candidate"]["blocking"]["blocked_requests"] == 5
    assert comparison["candidate"]["blocking"]["by_rule"] == {"facebook_pixel": 5}
    assert "Traffic Inventory A/B Comparison" in capsys.readouterr().out


def test_comparison_passes_without_regression_and_can_print_json(tmp_path, capsys):
    baseline = _run_dir(
        tmp_path, "baseline", _results(run_id="b1"), _traffic(total=50)
    )
    candidate = _run_dir(
        tmp_path, "candidate", _results(run_id="c1"), _traffic(total=40)
    )

    code = ab.main([
        "--baseline", str(baseline),
        "--candidate", str(candidate),
        "--json",
        "--fail-on-regression",
    ])

    assert code == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["case_regressions"] == []
    assert printed["delta"]["traffic"]["total_requests"] == -10
    assert printed["checks"]["warnings"] == []


def test_comparison_requires_traffic_inventory_and_warns_on_site_mismatch(tmp_path, capsys):
    baseline = _run_dir(
        tmp_path, "baseline", _results(site="shirees"), _traffic(total=50)
    )
    missing = _run_dir(
        tmp_path, "missing", _results(site="shirees", run_id="m1"), _traffic(total=50)
    )
    (missing / "traffic" / "summary.json").unlink()

    assert ab.main(["--baseline", str(baseline), "--candidate", str(missing)]) == 1
    assert "TRAFFIC_INVENTORY_MISSING" in capsys.readouterr().out

    other = _run_dir(
        tmp_path, "other", _results(site="nafori", run_id="o1"), _traffic(total=50)
    )
    comparison = ab.build_comparison(ab.load_run(str(baseline)), ab.load_run(str(other)))
    assert comparison["checks"]["same_site"] is False
    assert "SITE_MISMATCH" in comparison["checks"]["warnings"]


def test_comparison_accepts_publish_bundle_with_single_run(tmp_path):
    publish = tmp_path / "publish"
    run_dir = _run_dir(
        publish, "run-1", _results(run_id="r1"), _traffic(total=10)
    )
    assert ab.locate_run_dir(str(publish)) == run_dir
    assert ab.locate_run_dir(str(run_dir / "results.json")) == run_dir
    assert ab.locate_run_dir(str(run_dir / "traffic" / "summary.json")) == run_dir
