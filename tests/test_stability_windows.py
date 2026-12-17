"""Commit-independent time-window stability metrics and record field tests."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from utils.case_policy import FAILURE_LAYERS
from utils.stability import (
    build_stability_record,
    build_time_window_summary,
    summarize_records,
)


ANCHOR = datetime(2026, 9, 30, 0, 0, tzinfo=timezone.utc)


def _iso(value: datetime) -> str:
    return value.isoformat()


def _record(
    index: int,
    *,
    finished: datetime,
    started: datetime | None = None,
    commit: str | None = None,
    status: str = "PASS",
    cases: list[dict] | None = None,
    failures: list[dict] | None = None,
    site: str = "mondressy",
    eligible: bool = True,
) -> dict:
    started = started or (finished - timedelta(seconds=30))
    return {
        "schema_version": 2,
        "suite": "website-smoke-v1",
        "site": site,
        "run_id": f"run-{index}",
        "eligible": eligible,
        "eligibility_reason": "complete both run",
        "build_number": index,
        "commit_sha": commit or f"commit-{index}",
        "viewport": "both",
        "trigger": "TIMER",
        "started_at": _iso(started),
        "finished_at": _iso(finished),
        "duration_seconds": (finished - started).total_seconds(),
        "python_version": "3.12.0",
        "playwright_version": "1.62.0",
        "desktop": {"pass": 22, "fail": 0, "blocked": 0},
        "mobile": {"pass": 22, "fail": 0, "blocked": 0},
        "combined": {"pass": 44, "fail": 0, "blocked": 0},
        "pre_clean": "PASS",
        "cleanup": "PASS",
        "http": {"403": 0, "429": 0, "5xx": 0},
        "failure_cases": failures or [],
        "failure_classifications": [
            item.get("classification", "UNKNOWN_FAILURE") for item in (failures or [])
        ],
        "case_statuses": cases or [],
        "automation_defect_count": 0,
        "schema_gate": "PASS",
        "secret_gate": "PASS",
        "artifact_gate": "PASS",
        "python_exit_code": 0 if status == "PASS" else 1,
        "jenkins_result": "SUCCESS" if status == "PASS" else "FAILURE",
        "overall_status": status,
        "source_results": f"artifacts/website-smoke-v1/{site}/run-{index}/results.json",
    }


def _case(viewport: str, case_id: str, status: str) -> dict:
    return {"viewport": viewport, "case_id": case_id, "status": status}


def _failure(
    viewport: str,
    case_id: str,
    *,
    layer: str | None = None,
    status: str = "FAIL",
) -> dict:
    value = {
        "viewport": viewport,
        "case_id": case_id,
        "status": status,
        "classification": "SAMPLE_FAILURE",
    }
    if layer is not None:
        value["failure_layer"] = layer
    return value


def _window_fixture() -> list[dict]:
    cart = "WSMOKE-CART-03"
    return [
        _record(
            1,
            commit="old-a",
            started=ANCHOR - timedelta(days=20),
            finished=ANCHOR - timedelta(days=20) + timedelta(seconds=60),
            status="FAIL",
            cases=[_case("desktop", cart, "FAIL")],
            failures=[_failure("desktop", cart, layer="APP")],
        ),
        _record(
            2,
            commit="old-b",
            started=ANCHOR - timedelta(days=19) - timedelta(seconds=10),
            finished=ANCHOR - timedelta(days=19),
            cases=[_case("desktop", cart, "PASS")],
        ),
        _record(
            3,
            commit="mid-a",
            started=ANCHOR - timedelta(days=3),
            finished=ANCHOR - timedelta(days=3) + timedelta(seconds=30),
            status="FAIL",
            cases=[_case("desktop", cart, "FAIL")],
            failures=[_failure("desktop", cart, layer="ACCESS")],
        ),
        # Ineligible complete-looking failure must never enter the windows.
        _record(
            30,
            commit="fatal",
            started=ANCHOR - timedelta(days=2, hours=1),
            finished=ANCHOR - timedelta(days=2),
            status="FAIL",
            eligible=False,
            cases=[_case("desktop", cart, "FAIL")],
            failures=[_failure("desktop", cart, layer="TEST")],
        ),
        _record(
            4,
            commit="mid-b",
            started=ANCHOR - timedelta(days=2),
            finished=ANCHOR - timedelta(days=2) + timedelta(seconds=10),
            cases=[_case("desktop", cart, "PASS")],
        ),
        _record(
            5,
            commit="new-a",
            started=ANCHOR - timedelta(days=1),
            finished=ANCHOR - timedelta(days=1) + timedelta(seconds=20),
            status="FAIL",
            cases=[_case("desktop", cart, "FAIL")],
            failures=[_failure("desktop", cart, layer="APP")],
        ),
        _record(
            6,
            commit="new-b",
            started=ANCHOR - timedelta(seconds=10),
            finished=ANCHOR,
            cases=[_case("desktop", cart, "PASS")],
        ),
    ]


def test_windows_are_commit_independent_and_cover_7_and_30_days() -> None:
    windows = build_time_window_summary(_window_fixture(), as_of=ANCHOR)

    week = windows["7d"]
    month = windows["30d"]

    assert week["eligible_runs"] == 4
    assert week["distinct_commits"] == 4
    assert month["eligible_runs"] == 6
    assert month["distinct_commits"] == 6
    assert week["start"] == (ANCHOR - timedelta(days=7)).isoformat()
    assert week["end"] == ANCHOR.isoformat()

    case_key = "desktop/WSMOKE-CART-03"
    week_case = week["case_rates"][case_key]
    assert week_case == {
        "runs": 4,
        "pass": 2,
        "fail": 2,
        "blocked": 0,
        "failure_rate": 0.5,
        "flake_rate": 0.5,
    }
    month_case = month["case_rates"][case_key]
    # The out-of-scope ineligible record is excluded from every aggregate.
    assert month_case["runs"] == 6
    assert month_case["fail"] == 3
    assert month_case["pass"] == 3

    assert week["failure_layers"] == {"ACCESS": 1, "APP": 1}
    assert month["failure_layers"] == {"ACCESS": 1, "APP": 2}
    assert week["failure_layers_by_case"][case_key] == {"ACCESS": 1, "APP": 1}
    assert "TEST" not in month["failure_layers"]

    assert week["incident_count"] == 2
    assert week["recovered_incidents"] == 2
    assert week["open_incidents"] == 0
    assert week["mttd_seconds"] == 25.0
    assert week["mttd_samples"] == 2
    expected_mttr = (timedelta(days=1) - timedelta(seconds=20)).total_seconds()
    assert week["mttr_seconds"] == expected_mttr
    assert week["mttr_samples"] == 2

    assert month["incident_count"] == 3
    assert month["recovered_incidents"] == 3
    first_mttr = (timedelta(days=1) - timedelta(seconds=60)).total_seconds()
    assert month["mttd_seconds"] == round((60 + 30 + 20) / 3, 3)
    assert month["mttr_seconds"] == round(
        (first_mttr + 2 * expected_mttr) / 3, 3
    )


def test_window_counts_constant_failure_as_failure_but_not_flake() -> None:
    records = [
        _record(
            2,
            finished=ANCHOR - timedelta(days=1),
            status="FAIL",
            cases=[_case("desktop", "WSMOKE-CART-03", "FAIL")],
            failures=[_failure("desktop", "WSMOKE-CART-03", status="BLOCKED")],
        ),
        _record(
            1,
            finished=ANCHOR,
            started=ANCHOR - timedelta(seconds=45),
            status="FAIL",
            cases=[_case("desktop", "WSMOKE-CART-03", "FAIL")],
            failures=[_failure("desktop", "WSMOKE-CART-03")],
        ),
    ]

    window = build_time_window_summary(records, as_of=ANCHOR)["7d"]

    rate = window["case_rates"]["desktop/WSMOKE-CART-03"]
    assert rate["runs"] == 2 and rate["fail"] == 2
    assert rate["failure_rate"] == 1.0
    assert rate["flake_rate"] == 0.0
    # Legacy records without failure_layer stay readable as UNKNOWN.
    assert window["failure_layers"] == {"UNKNOWN": 2}
    assert window["incident_count"] == 1
    assert window["open_incidents"] == 1
    assert window["recovered_incidents"] == 0
    assert window["mttd_seconds"] == 30.0
    assert window["mttr_seconds"] is None
    assert window["mttr_samples"] == 0


def test_window_membership_uses_as_of_and_supports_empty_history() -> None:
    records = _window_fixture()

    shifted = build_time_window_summary(
        records, as_of=(ANCHOR + timedelta(days=10)).isoformat()
    )["7d"]
    assert shifted["eligible_runs"] == 0
    assert shifted["case_rates"] == {}
    assert shifted["failure_layers"] == {}
    assert shifted["mttd_seconds"] is None and shifted["mttr_seconds"] is None

    empty = build_time_window_summary([], as_of=ANCHOR)
    assert set(empty) == {"7d", "30d"}
    assert empty["7d"]["eligible_runs"] == 0
    assert empty["7d"]["start"] == (ANCHOR - timedelta(days=7)).isoformat()

    with pytest.raises(ValueError, match="invalid as_of timestamp"):
        build_time_window_summary(records, as_of="not-a-timestamp")


def test_summarize_records_exposes_windows_without_changing_baseline() -> None:
    records = _window_fixture()
    summary = summarize_records(records, last=10, site="mondressy", as_of=ANCHOR)

    assert summary["baseline_commit"] == "new-b"
    assert summary["status"] == "COLLECTING"
    assert summary["time_windows"]["7d"]["eligible_runs"] == 4
    assert summary["time_windows"]["30d"]["eligible_runs"] == 6
    with pytest.raises(ValueError, match="invalid as_of timestamp"):
        summarize_records(records, site="mondressy", as_of="bad")


def test_build_stability_record_extracts_failure_layer_safely() -> None:
    results = {
        "run_id": "window-record",
        "site": "mondressy",
        "started_at": _iso(ANCHOR - timedelta(seconds=50)),
        "finished_at": _iso(ANCHOR),
        "duration_ms": 50_000,
        "overall_status": "FAIL",
        "summary": {"pass": 36, "fail": 1, "blocked": 1, "total": 38},
        "viewports": [
            {
                "viewport": "desktop",
                "status": "FAIL",
                "summary": {"pass": 17, "fail": 1, "blocked": 1, "total": 19},
                "pre_clean": {"status": "PASS"},
                "cleanup": {"status": "PASS"},
                "cases": [
                    {
                        "case_id": "WSMOKE-CART-03",
                        "status": "FAIL",
                        "failure_classification": "PURCHASE_AREA_FAILURE",
                        "failure_layer": "ACCESS",
                    },
                    {
                        "case_id": "WSMOKE-CHECKOUT-01",
                        "status": "BLOCKED",
                        "failure_classification": "CART_DRAWER_NOT_OPENED",
                    },
                ],
            },
            {
                "viewport": "mobile",
                "status": "PASS",
                "summary": {"pass": 19, "fail": 0, "blocked": 0, "total": 19},
                "pre_clean": {"status": "PASS"},
                "cleanup": {"status": "PASS"},
                "cases": [],
            },
        ],
        "fatal_error": None,
    }
    record = build_stability_record(
        results,
        Path("artifacts/website-smoke-v1/mondressy/window-record/results.json"),
        requested_viewport="both",
        environ={
            "GIT_COMMIT_SHA": "a" * 40,
            "STABILITY_SCHEMA_GATE": "PASS",
            "STABILITY_SECRET_GATE": "PASS",
        },
    )

    by_case = {entry["case_id"]: entry for entry in record["failure_cases"]}
    assert by_case["WSMOKE-CART-03"]["failure_layer"] == "ACCESS"
    assert by_case["WSMOKE-CHECKOUT-01"]["failure_layer"] == "UNKNOWN"
    assert all(entry["failure_layer"] in FAILURE_LAYERS for entry in record["failure_cases"])

    # A malformed layer value from old/external artifacts degrades to UNKNOWN.
    results["viewports"][0]["cases"][0]["failure_layer"] = "NOT-A-LAYER"
    fallback = build_stability_record(
        results,
        Path("artifacts/website-smoke-v1/mondressy/window-record/results.json"),
        requested_viewport="both",
        environ={
            "GIT_COMMIT_SHA": "a" * 40,
            "STABILITY_SCHEMA_GATE": "PASS",
            "STABILITY_SECRET_GATE": "PASS",
        },
    )
    assert fallback["failure_cases"][0]["failure_layer"] == "UNKNOWN"
