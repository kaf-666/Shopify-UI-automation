"""Website Smoke V1 stability records, history and summary calculations.

This module is deliberately independent of browser execution.  It consumes the
existing ``results.json`` contract and keeps stability state out of the
functional runner's exit-code path.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from importlib import metadata as importlib_metadata
from pathlib import Path
from platform import python_version
from typing import Any, Iterable, Optional
from utils.case_policy import FAILURE_LAYERS
from utils.errors import contains_sensitive_binding
from utils.smoke_case_contract import WEBSITE_CASE_IDS

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WEBSITE_ARTIFACT_ROOT = PROJECT_ROOT / "artifacts" / "website-smoke-v1"
FULL_CASES_PER_VIEWPORT = len(WEBSITE_CASE_IDS)
FULL_CASES_MIN_PER_VIEWPORT = 19  # two Direct samples (slots 1 and 3)
FULL_CASES_BOTH = FULL_CASES_PER_VIEWPORT * 2
HISTORY_FILENAME = "stability-history.jsonl"
STABILITY_SCHEMA_VERSION = 2
DEFAULT_WINDOW_DAYS = (7, 30)
VALID_TRIGGERS = {"TIMER", "MANUAL", "SCM", "OTHER", "UNKNOWN"}
VALID_STABILITY_STATUSES = {
    "COLLECTING",
    "STABLE",
    "ACCESS_UNSTABLE",
    "FLAKY",
    "UNSTABLE",
    "MIXED_BASELINE",
    "MIXED_SITE",
}
GATE_STATES = {"PASS", "FAIL", "BLOCKED", "NOT_RUN", "PENDING", "UNKNOWN"}
FORBIDDEN_MARKERS = (
    ".shopify-monitor",
    "MONDRESSY_US_SHOPIFY_SIGNATURE=",
    "MONDRESSY_US_SHOPIFY_SIGNATURE_INPUT=",
    "MONDRESSY_US_SHOPIFY_SIGNATURE_AGENT=",
    "Signature: ",
    "Signature-Input: ",
    "Signature-Agent: ",
    "Proxy Password",
    "Cookie: ",
    "Set-Cookie: ",
)


def _int_value(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= 0 else default


def _float_value(value: Any, default: float = 0.0) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= 0 else default


def _counts(value: Any) -> dict[str, int]:
    value = value if isinstance(value, dict) else {}
    return {
        "pass": _int_value(value.get("pass")),
        "fail": _int_value(value.get("fail")),
        "blocked": _int_value(value.get("blocked")),
    }


def _normalize_gate(value: Any, default: str = "NOT_RUN") -> str:
    normalized = str(value or default).strip().upper()
    return normalized if normalized in GATE_STATES else "UNKNOWN"


def _normalize_result(value: Any, overall_status: str = "") -> str:
    normalized = str(value or "").strip().upper()
    if normalized in {"SUCCESS", "FAILURE", "UNSTABLE", "ABORTED"}:
        return normalized
    return "SUCCESS" if overall_status == "PASS" else "FAILURE"


def _normalize_trigger(value: Any) -> str:
    normalized = str(value or "").strip().upper()
    return normalized if normalized in VALID_TRIGGERS else "UNKNOWN"


def _record_site(record: dict) -> str:
    """Return the normalized site identity stored by new stability records."""
    return str(record.get("site") or "").strip().lower()


def trigger_from_environment(environ: Optional[dict[str, str]] = None) -> str:
    """Safely map common Jenkins cause markers to the stable trigger enum."""
    env = environ if environ is not None else os.environ
    explicit = env.get("STABILITY_TRIGGER") or env.get("BUILD_TRIGGER")
    if explicit:
        return _normalize_trigger(explicit)

    cause_text = " ".join(
        str(env.get(name) or "")
        for name in ("BUILD_CAUSE", "BUILD_CAUSE_TIMERTRIGGER", "JENKINS_BUILD_CAUSE")
    ).upper()
    if "TIMER" in cause_text:
        return "TIMER"
    if "SCM" in cause_text or "GIT" in cause_text:
        return "SCM"
    if "USER" in cause_text or "MANUAL" in cause_text:
        return "MANUAL"
    return "UNKNOWN"


def _safe_playwright_version() -> str:
    try:
        return importlib_metadata.version("playwright")
    except importlib_metadata.PackageNotFoundError:
        return "unknown"


def _read_commit(environ: Optional[dict[str, str]] = None) -> str:
    env = environ if environ is not None else os.environ
    # GIT_COMMIT_SHA is captured explicitly from this workspace's checkout.
    # Prefer it over ambient Jenkins/plugin variables that may be absent or stale.
    for name in ("GIT_COMMIT_SHA", "GIT_COMMIT", "CHANGE_SHA"):
        value = str(env.get(name) or "").strip()
        if value:
            return value
    return ""


def _build_number(environ: Optional[dict[str, str]] = None) -> int:
    env = environ if environ is not None else os.environ
    return _int_value(env.get("BUILD_NUMBER"))


def _source_viewport(results: dict, requested_viewport: Optional[str]) -> str:
    requested = str(requested_viewport or "").strip().lower()
    if requested in {"desktop", "mobile", "both"}:
        return requested
    viewports = results.get("viewports") or []
    names = {str(item.get("viewport") or "").lower() for item in viewports if isinstance(item, dict)}
    if names == {"desktop", "mobile"}:
        return "both"
    if names == {"desktop"}:
        return "desktop"
    if names == {"mobile"}:
        return "mobile"
    return "unknown"


def _viewport_by_name(results: dict, name: str) -> Optional[dict]:
    for viewport in results.get("viewports") or []:
        if isinstance(viewport, dict) and viewport.get("viewport") == name:
            return viewport
    return None


def _aggregate_gate(results: dict, field: str) -> str:
    viewports = results.get("viewports") or []
    statuses = [
        str((viewport.get(field) or {}).get("status") or "NOT_RUN").upper()
        for viewport in viewports
        if isinstance(viewport, dict)
    ]
    if not statuses:
        return "NOT_RUN"
    if "FAIL" in statuses:
        return "FAIL"
    if "BLOCKED" in statuses:
        return "BLOCKED"
    return "PASS" if all(status == "PASS" for status in statuses) else "NOT_RUN"


def _failure_classification(case: dict) -> str:
    value = str(case.get("failure_classification") or "").strip()
    return value or "UNKNOWN_FAILURE"


def _failure_layer(case: dict) -> str:
    value = str(case.get("failure_layer") or "").strip().upper()
    return value if value in FAILURE_LAYERS else "UNKNOWN"


def _failure_entries(results: dict) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    for viewport in results.get("viewports") or []:
        if not isinstance(viewport, dict):
            continue
        viewport_name = str(viewport.get("viewport") or "unknown")
        for case in viewport.get("cases") or []:
            if not isinstance(case, dict) or case.get("status") == "PASS":
                continue
            entries.append(
                {
                    "viewport": viewport_name,
                    "case_id": str(case.get("case_id") or "UNKNOWN_CASE"),
                    "status": str(case.get("status") or "UNKNOWN"),
                    "classification": _failure_classification(case),
                    "failure_layer": _failure_layer(case),
                }
            )

    fatal = results.get("fatal_error")
    if isinstance(fatal, dict) and fatal.get("classification"):
        entries.append(
            {
                "viewport": "run",
                "case_id": "__RUN__",
                "status": "FAIL",
                "classification": str(fatal.get("classification")),
                "failure_layer": _failure_layer(fatal),
            }
        )
    return entries


def _http_statuses(text: str) -> set[str]:
    patterns = (
        r"\b(?:http(?:[_\s-]?status)?|status(?:[_\s-]?code)?|response[_\s-]?status)\D{0,14}(403|429|5\d{2})\b",
        r"\b(403|429|5\d{2})\s+(?:Forbidden|Too\s+Many\s+Requests|Server\s+Error)\b",
    )
    hits: set[str] = set()
    for pattern in patterns:
        hits.update(re.findall(pattern, text, flags=re.IGNORECASE))
    return hits


def _http_metrics(results: dict) -> dict[str, int]:
    """Count status indicators once per result section/status.

    The source is only the existing result artifact.  No network request is
    made for telemetry.
    """
    counts = {"403": 0, "429": 0, "5xx": 0}
    sections: list[Any] = []
    for viewport in results.get("viewports") or []:
        if not isinstance(viewport, dict):
            continue
        sections.extend([viewport.get("pre_clean"), viewport.get("cleanup")])
        sections.extend(viewport.get("cases") or [])
    if results.get("fatal_error"):
        sections.append(results.get("fatal_error"))

    for section in sections:
        text = json.dumps(section, ensure_ascii=False, sort_keys=True)
        for status in _http_statuses(text):
            if status == "403":
                counts["403"] += 1
            elif status == "429":
                counts["429"] += 1
            elif status.startswith("5"):
                counts["5xx"] += 1
    return counts


def _case_statuses(results: dict) -> list[dict[str, str]]:
    values: list[dict[str, str]] = []
    for viewport in results.get("viewports") or []:
        if not isinstance(viewport, dict):
            continue
        viewport_name = str(viewport.get("viewport") or "unknown")
        for case in viewport.get("cases") or []:
            if not isinstance(case, dict):
                continue
            values.append(
                {
                    "viewport": viewport_name,
                    "case_id": str(case.get("case_id") or "UNKNOWN_CASE"),
                    "status": str(case.get("status") or "UNKNOWN"),
                }
            )
    return values


def _eligible(results: dict, viewport: str) -> tuple[bool, str]:
    if viewport != "both":
        return False, "viewport is not both"
    if results.get("fatal_error") is not None:
        return False, "fatal_error is present"
    viewports = results.get("viewports") or []
    names = {str(item.get("viewport") or "") for item in viewports if isinstance(item, dict)}
    if names != {"desktop", "mobile"}:
        return False, "desktop and mobile results are not both present"
    if any(
        not isinstance(item, dict)
        or _int_value((item.get("summary") or {}).get("total"), -1)
        not in (FULL_CASES_MIN_PER_VIEWPORT, FULL_CASES_PER_VIEWPORT)
        for item in viewports
    ):
        return False, "one or more viewport gates are incomplete"
    return True, "complete both run"


def _relative_source_path(result_path: Path) -> str:
    try:
        return result_path.resolve().relative_to(PROJECT_ROOT.resolve()).as_posix()
    except ValueError:
        return result_path.name


def build_stability_record(
    results: dict,
    result_path: Path,
    *,
    requested_viewport: Optional[str] = None,
    environ: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    """Convert an existing Website Smoke V1 result into a safe record."""
    env = environ if environ is not None else os.environ
    viewport = _source_viewport(results, requested_viewport)
    eligible, eligibility_reason = _eligible(results, viewport)
    site = _record_site(results)
    if not site:
        eligible = False
        eligibility_reason = f"{eligibility_reason}; site is missing"
    commit_sha = _read_commit(env)
    if not commit_sha:
        eligible = False
        eligibility_reason = f"{eligibility_reason}; commit_sha is missing"
    overall_status = str(results.get("overall_status") or "FAIL").upper()
    vps = {
        name: _counts((_viewport_by_name(results, name) or {}).get("summary"))
        for name in ("desktop", "mobile")
    }
    combined = _counts(results.get("summary"))
    failures = _failure_entries(results)
    failure_classifications = [entry["classification"] for entry in failures]
    http = _http_metrics(results)
    gate_default = "NOT_RUN"
    # Gate values are supplied by Jenkins after the corresponding gate has
    # completed.  Local record generation remains useful without Jenkins.
    schema_gate = _normalize_gate(env.get("STABILITY_SCHEMA_GATE"), gate_default)
    secret_gate = _normalize_gate(env.get("STABILITY_SECRET_GATE"), gate_default)
    artifact_gate = _normalize_gate(env.get("STABILITY_ARTIFACT_GATE"), "PASS")

    duration_ms = _int_value(results.get("duration_ms"))
    case_count_per_viewport = _int_value(
        ((_viewport_by_name(results, "desktop") or {}).get("summary") or {}).get("total"),
        FULL_CASES_PER_VIEWPORT,
    )
    return {
        "schema_version": STABILITY_SCHEMA_VERSION,
        "suite": "website-smoke-v1",
        "site": site,
        "run_id": str(results.get("run_id") or result_path.parent.name),
        "eligible": eligible,
        "eligibility_reason": eligibility_reason,
        "build_number": _build_number(env),
        "commit_sha": commit_sha,
        "viewport": viewport,
        "trigger": trigger_from_environment(env),
        "started_at": str(results.get("started_at") or ""),
        "finished_at": str(results.get("finished_at") or ""),
        "duration_seconds": round(duration_ms / 1000, 3),
        "python_version": python_version(),
        "playwright_version": _safe_playwright_version(),
        "case_count_per_viewport": case_count_per_viewport,
        "desktop": vps["desktop"],
        "mobile": vps["mobile"],
        "combined": combined,
        "pre_clean": _aggregate_gate(results, "pre_clean"),
        "cleanup": _aggregate_gate(results, "cleanup"),
        "http": http,
        "failure_cases": failures,
        "failure_classifications": failure_classifications,
        "case_statuses": _case_statuses(results),
        "automation_defect_count": sum(
            1 for entry in failures if _is_automation_defect(entry["classification"])
        ),
        "schema_gate": schema_gate,
        "secret_gate": secret_gate,
        "artifact_gate": artifact_gate,
        "python_exit_code": _int_value(
            env.get("STABILITY_PYTHON_EXIT_CODE"),
        )
        if str(env.get("STABILITY_PYTHON_EXIT_CODE") or "").strip().isdigit()
        else (0 if overall_status == "PASS" else 1),
        "jenkins_result": _normalize_result(
            env.get("STABILITY_JENKINS_RESULT"), overall_status
        ),
        "overall_status": overall_status,
        "source_results": _relative_source_path(result_path),
    }


def _is_automation_defect(value: Any) -> bool:
    return bool(re.search(r"AUTOMATION[\s_-]+DEFECT", str(value or "").upper()))


def _is_access_failure(entry: dict[str, Any]) -> bool:
    text = " ".join(str(entry.get(key) or "") for key in ("classification", "detail")).upper()
    return bool(
        re.search(r"ACCESS|CLOUDFLARE|HTTP[_ -]?(403|429|5\d{2})|\b(403|429|5\d{2})\b", text)
    )


def _record_failures(record: dict) -> list[dict[str, str]]:
    raw = record.get("failure_cases") or []
    values: list[dict[str, str]] = []
    for item in raw:
        if isinstance(item, dict):
            values.append(
                {
                    "viewport": str(item.get("viewport") or "unknown"),
                    "case_id": str(item.get("case_id") or "UNKNOWN_CASE"),
                    "status": str(item.get("status") or "FAIL"),
                    "classification": str(item.get("classification") or "UNKNOWN_FAILURE"),
                    "failure_layer": _failure_layer(item),
                }
            )
        elif item:
            values.append(
                {
                    "viewport": "unknown",
                    "case_id": str(item),
                    "status": "FAIL",
                    "classification": "UNKNOWN_FAILURE",
                    "failure_layer": "UNKNOWN",
                }
            )
    return values


def is_record_eligible(record: dict) -> bool:
    """Return whether a record may enter the stability window."""
    if str(record.get("suite") or "").strip() != "website-smoke-v1":
        return False
    if not _record_site(record):
        return False
    if not str(record.get("commit_sha") or "").strip():
        return False
    if "eligible" in record:
        return record.get("eligible") is True and record.get("viewport") == "both"
    return record.get("viewport") == "both" and record.get("suite") == "website-smoke-v1"


def _record_sort_key(record: dict) -> tuple[str, int, str]:
    return (
        str(record.get("finished_at") or record.get("started_at") or ""),
        _int_value(record.get("build_number")),
        str(record.get("run_id") or ""),
    )


def _record_commits(records: Iterable[dict]) -> set[str]:
    return {str(record.get("commit_sha") or "").strip() for record in records if record.get("commit_sha")}


def _status_for_records(records: list[dict], target: int, strict_mixed: bool = False) -> str:
    if strict_mixed:
        commits = _record_commits(records)
        if len(commits) > 1:
            return "MIXED_BASELINE"
    if len(records) < target:
        return "COLLECTING"

    stable = True
    any_access_signal = False
    any_non_access_failure = False
    any_gate_failure = False
    case_failure_counts: Counter[str] = Counter()
    for record in records:
        combined = _counts(record.get("combined"))
        expected_per_viewport = _int_value(
            record.get("case_count_per_viewport"), FULL_CASES_PER_VIEWPORT
        )
        if not (
            record.get("jenkins_result") == "SUCCESS"
            and combined == {"pass": expected_per_viewport * 2, "fail": 0, "blocked": 0}
            and _counts(record.get("desktop")) == {"pass": expected_per_viewport, "fail": 0, "blocked": 0}
            and _counts(record.get("mobile")) == {"pass": expected_per_viewport, "fail": 0, "blocked": 0}
            and record.get("pre_clean") == "PASS"
            and record.get("cleanup") == "PASS"
            and record.get("schema_gate") == "PASS"
            and record.get("secret_gate") == "PASS"
            and record.get("artifact_gate") == "PASS"
            and _int_value((record.get("http") or {}).get("403")) == 0
            and _int_value((record.get("http") or {}).get("429")) == 0
            and _int_value((record.get("http") or {}).get("5xx")) == 0
            and _int_value(record.get("automation_defect_count")) == 0
            and not _record_failures(record)
        ):
            stable = False

        gate_values = (record.get("schema_gate"), record.get("secret_gate"), record.get("artifact_gate"))
        any_gate_failure = any_gate_failure or any(value != "PASS" for value in gate_values)
        http = record.get("http") or {}
        any_access_signal = any_access_signal or any(_int_value(http.get(key)) > 0 for key in ("403", "429", "5xx"))
        for entry in _record_failures(record):
            if _is_access_failure(entry):
                any_access_signal = True
            else:
                any_non_access_failure = True
                case_failure_counts[entry["case_id"]] += 1
        if record.get("jenkins_result") not in {"SUCCESS", "UNSTABLE"} and not _record_failures(record):
            any_non_access_failure = True

    if stable:
        return "STABLE"
    if any_non_access_failure or any_gate_failure:
        if any(count >= 2 for count in case_failure_counts.values()):
            return "FLAKY"
        return "UNSTABLE"
    if any_access_signal:
        return "ACCESS_UNSTABLE"
    return "UNSTABLE"


def _parse_iso_datetime(value: Any) -> Optional[datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _record_finished_at(record: dict) -> Optional[datetime]:
    for field in ("finished_at", "started_at"):
        parsed = _parse_iso_datetime(record.get(field))
        if parsed is not None:
            return parsed
    return None


def _record_failed(record: dict) -> bool:
    status = str(record.get("overall_status") or "").strip().upper()
    result = str(record.get("jenkins_result") or "").strip().upper()
    if status and status != "PASS":
        return True
    if result and result != "SUCCESS":
        return True
    if status or result:
        return False
    return bool(_record_failures(record))


def _window_case_rates(records: list[dict]) -> dict[str, dict[str, float | int]]:
    """Per-case non-pass and intermittent-failure rates within the window.

    ``failure_rate`` is (FAIL + BLOCKED) / observations.  ``flake_rate`` uses
    the same ratio only when the case both passed and did not pass inside the
    window (intermittent); a case that never passed has flake_rate 0 and a
    failure_rate of 1, so consistently broken cases are not mislabeled flaky.
    """
    counts: dict[str, dict[str, int]] = {}
    for record in records:
        for item in record.get("case_statuses") or []:
            if not isinstance(item, dict):
                continue
            viewport = str(item.get("viewport") or "unknown")
            case_id = str(item.get("case_id") or "UNKNOWN_CASE")
            status = str(item.get("status") or "UNKNOWN").lower()
            if status not in {"pass", "fail", "blocked"}:
                continue
            bucket = counts.setdefault(
                f"{viewport}/{case_id}",
                {"runs": 0, "pass": 0, "fail": 0, "blocked": 0},
            )
            bucket["runs"] += 1
            bucket[status] += 1
    rates: dict[str, dict[str, float | int]] = {}
    for key in sorted(counts):
        bucket = counts[key]
        failed = bucket["fail"] + bucket["blocked"]
        failure_rate = round(failed / bucket["runs"], 4) if bucket["runs"] else 0.0
        flake_rate = failure_rate if bucket["pass"] > 0 and failed > 0 else 0.0
        rates[key] = {**bucket, "failure_rate": failure_rate, "flake_rate": flake_rate}
    return rates


def _window_failure_layers(
    records: list[dict],
) -> tuple[dict[str, int], dict[str, dict[str, int]]]:
    totals: Counter[str] = Counter()
    by_case: dict[str, Counter[str]] = {}
    for record in records:
        for entry in _record_failures(record):
            layer = entry["failure_layer"]
            totals[layer] += 1
            key = f"{entry['viewport']}/{entry['case_id']}"
            by_case.setdefault(key, Counter())[layer] += 1
    return (
        {layer: totals[layer] for layer in sorted(totals)},
        {
            key: {layer: bucket[layer] for layer in sorted(bucket)}
            for key, bucket in sorted(by_case.items())
        },
    )


def _window_incident_metrics(records: list[dict]) -> dict[str, Any]:
    """Compute proxy MTTD/MTTR from eligible observed runs in one window.

    A failed run is overall_status != PASS (or jenkins_result != SUCCESS).
    Consecutive failed eligible runs form one incident.  MTTD is the first
    failing run's start -> completion duration (the point the failure result
    becomes observable by this CI).  MTTR is the time from that first
    completion to the next passing run's completion.  A trailing unresolved
    incident increments open_incidents and contributes no MTTR sample.
    """
    ordered: list[tuple[datetime, Optional[datetime], dict]] = []
    for record in records:
        finished = _record_finished_at(record)
        if finished is None:
            continue
        ordered.append((finished, _parse_iso_datetime(record.get("started_at")), record))
    ordered.sort(
        key=lambda item: (
            item[0],
            _int_value(item[2].get("build_number")),
            str(item[2].get("run_id") or ""),
        )
    )
    incident_count = 0
    recovered = 0
    active = False
    detected_at: Optional[datetime] = None
    mttd_samples: list[float] = []
    mttr_samples: list[float] = []
    for finished, started, record in ordered:
        if _record_failed(record):
            if not active:
                active = True
                incident_count += 1
                if started is not None and finished >= started:
                    mttd_samples.append((finished - started).total_seconds())
                detected_at = finished
        elif active:
            recovered += 1
            if detected_at is not None and finished >= detected_at:
                mttr_samples.append((finished - detected_at).total_seconds())
            active = False
            detected_at = None

    def _mean(values: list[float]) -> Optional[float]:
        if not values:
            return None
        return round(sum(values) / len(values), 3)

    return {
        "incident_count": incident_count,
        "recovered_incidents": recovered,
        "open_incidents": 1 if active else 0,
        "mttd_seconds": _mean(mttd_samples),
        "mttr_seconds": _mean(mttr_samples),
        "mttd_samples": len(mttd_samples),
        "mttr_samples": len(mttr_samples),
    }


def _empty_window_metrics(days: int) -> dict[str, Any]:
    return {
        "days": int(days),
        "start": None,
        "end": None,
        "eligible_runs": 0,
        "distinct_commits": 0,
        "case_rates": {},
        "failure_layers": {},
        "failure_layers_by_case": {},
        "incident_count": 0,
        "recovered_incidents": 0,
        "open_incidents": 0,
        "mttd_seconds": None,
        "mttr_seconds": None,
        "mttd_samples": 0,
        "mttr_samples": 0,
    }


def build_time_window_summary(
    records: Iterable[dict],
    *,
    window_days: Iterable[int] = DEFAULT_WINDOW_DAYS,
    as_of: Optional[Any] = None,
) -> dict[str, dict[str, Any]]:
    """Build commit-independent per-case/failure/MTTR windows from records.

    Window end defaults to the newest eligible record's completion time, or an
    explicit ``as_of`` ISO timestamp/datetime.  Every eligible complete-both
    record within the window is included regardless of commit SHA.
    """
    eligible = [
        record
        for record in records
        if isinstance(record, dict)
        and str(record.get("suite") or "").strip() == "website-smoke-v1"
        and is_record_eligible(record)
    ]
    if as_of is not None:
        anchor = as_of if isinstance(as_of, datetime) else _parse_iso_datetime(as_of)
        if anchor is None:
            raise ValueError("invalid as_of timestamp")
        if anchor.tzinfo is None:
            anchor = anchor.replace(tzinfo=timezone.utc)
        anchor = anchor.astimezone(timezone.utc)
    else:
        times = [item for item in (_record_finished_at(record) for record in eligible) if item is not None]
        anchor = max(times) if times else None

    summary: dict[str, dict[str, Any]] = {}
    for raw_days in window_days:
        days = int(raw_days)
        if days <= 0:
            raise ValueError("window days must be positive")
        key = f"{days}d"
        if anchor is None:
            summary[key] = _empty_window_metrics(days)
            continue
        window_start = anchor - timedelta(days=days)
        window_records = [
            record
            for record in eligible
            if (finished := _record_finished_at(record)) is not None
            and window_start <= finished <= anchor
        ]
        window_records.sort(
            key=lambda record: (
                _record_finished_at(record),
                _int_value(record.get("build_number")),
                str(record.get("run_id") or ""),
            )
        )
        failure_layers, failure_layers_by_case = _window_failure_layers(window_records)
        commits = {
            str(record.get("commit_sha") or "").strip()
            for record in window_records
            if str(record.get("commit_sha") or "").strip()
        }
        summary[key] = {
            "days": days,
            "start": window_start.isoformat(),
            "end": anchor.isoformat(),
            "eligible_runs": len(window_records),
            "distinct_commits": len(commits),
            "case_rates": _window_case_rates(window_records),
            "failure_layers": failure_layers,
            "failure_layers_by_case": failure_layers_by_case,
            **_window_incident_metrics(window_records),
        }
    return summary


def summarize_records(
    records: Iterable[dict],
    *,
    last: int = 10,
    baseline_commit: Optional[str] = None,
    strict_mixed: bool = False,
    site: Optional[str] = None,
    as_of: Optional[Any] = None,
) -> dict[str, Any]:
    """Summarize the latest N eligible records for one suite/site baseline."""
    target = max(1, int(last))
    raw_records = [record for record in records if isinstance(record, dict)]
    suite_records = [
        record
        for record in raw_records
        if str(record.get("suite") or "").strip() == "website-smoke-v1"
    ]
    requested_site = str(site or "").strip().lower()
    available_sites = sorted({_record_site(record) for record in suite_records if _record_site(record)})

    if requested_site:
        selected_site = requested_site
        scoped_records = [
            record for record in suite_records if _record_site(record) == selected_site
        ]
        mixed_sites_ignored = len([item for item in available_sites if item != selected_site])
    elif len(available_sites) == 1:
        selected_site = available_sites[0]
        scoped_records = [
            record for record in suite_records if _record_site(record) == selected_site
        ]
        mixed_sites_ignored = 0
    elif len(available_sites) > 1:
        return {
            "site": "",
            "all_sites": available_sites,
            "mixed_sites_ignored": len(available_sites),
            "baseline_commit": "",
            "all_commits": [],
            "mixed_commits_ignored": 0,
            "eligible_builds": 0,
            "eligible_builds_on_baseline": 0,
            "target_builds": target,
            "records": [],
            "status": "MIXED_SITE",
            "time_windows": {},
        }
    else:
        # Legacy records without a site remain readable, but never qualify for
        # a new site-scoped streak.
        selected_site = ""
        scoped_records = []
        mixed_sites_ignored = 0

    scoped_records.sort(key=_record_sort_key)
    qualifying_records = [record for record in scoped_records if is_record_eligible(record)]
    commits = _record_commits(qualifying_records)
    latest_run = scoped_records[-1] if scoped_records else None
    requested_baseline = str(baseline_commit or "").strip()
    if requested_baseline:
        baseline = requested_baseline
    else:
        baseline = ""
        for record in reversed(qualifying_records):
            candidate = str(record.get("commit_sha") or "").strip()
            if candidate:
                baseline = candidate
                break

    baseline_records = [
        record
        for record in qualifying_records
        if str(record.get("commit_sha") or "").strip() == baseline
    ]
    eligible = [record for record in baseline_records if is_record_eligible(record)]
    selected = eligible[-target:]
    mixed_baseline = strict_mixed and not requested_baseline and len(commits) > 1
    status = (
        "MIXED_BASELINE"
        if mixed_baseline
        else _status_for_records(selected, target, strict_mixed=False)
    )
    return {
        "site": selected_site,
        "all_sites": available_sites,
        "mixed_sites_ignored": mixed_sites_ignored,
        "baseline_commit": baseline,
        "all_commits": sorted(commits),
        "mixed_commits_ignored": max(0, len(commits) - (1 if baseline else 0)),
        "eligible_builds": len(selected),
        "eligible_builds_on_baseline": len(eligible),
        "target_builds": target,
        "records": selected,
        "status": status,
        "time_windows": build_time_window_summary(qualifying_records, as_of=as_of),
        # Execution health and the historical business window have separate
        # identities: a fatal run on a new SHA cannot inherit the old STABLE.
        "latest_execution": ({
            "commit_sha": str(latest_run.get("commit_sha") or ""),
            "run_id": str(latest_run.get("run_id") or ""),
            "eligible": is_record_eligible(latest_run),
            "jenkins_result": str(latest_run.get("jenkins_result") or "UNKNOWN"),
        } if latest_run else None),
    }


def load_history(path: Path) -> tuple[list[dict], list[str]]:
    """Load JSONL records, returning valid records and non-fatal parse errors."""
    if not path.exists():
        return [], []
    records: list[dict] = []
    errors: list[str] = []
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                errors.append(f"line {line_number} is not valid JSON")
                continue
            if not isinstance(value, dict):
                errors.append(f"line {line_number} is not a JSON object")
                continue
            records.append(value)
    return records, errors


def load_archived_records(root: Path) -> list[dict]:
    if not root.exists():
        return []
    records: list[dict] = []
    for path in sorted(root.rglob("stability_record.json")):
        try:
            with path.open("r", encoding="utf-8") as handle:
                value = json.load(handle)
            if isinstance(value, dict):
                records.append(value)
        except (OSError, json.JSONDecodeError):
            continue
    return records


def _record_key(record: dict) -> tuple[str, str, str, str, str]:
    return (
        str(record.get("suite") or ""),
        _record_site(record),
        str(record.get("run_id") or ""),
        str(record.get("source_results") or ""),
        f"{record.get('build_number', 0)}:{record.get('commit_sha', '')}:{record.get('finished_at', '')}",
    )


def merge_records(*record_groups: Iterable[dict]) -> list[dict]:
    merged: dict[tuple[str, str, str, str, str], dict] = {}
    for group in record_groups:
        for record in group:
            if isinstance(record, dict):
                merged[_record_key(record)] = record
    values = list(merged.values())
    values.sort(key=_record_sort_key)
    return values


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def atomic_write_json(path: Path, value: dict) -> None:
    atomic_write_text(path, json.dumps(value, ensure_ascii=False, indent=2, sort_keys=False) + "\n")


def write_history_record(path: Path, record: dict) -> None:
    """Atomically append or replace one run's JSONL history line."""
    existing_lines: list[str] = []
    if path.exists():
        existing_lines = path.read_text(encoding="utf-8").splitlines()

    key = _record_key(record)
    output: list[str] = []
    replaced = False
    for line in existing_lines:
        if not line.strip():
            continue
        try:
            previous = json.loads(line)
        except json.JSONDecodeError:
            output.append(line)
            continue
        if isinstance(previous, dict) and _record_key(previous) == key:
            output.append(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
            replaced = True
        else:
            output.append(line)
    if not replaced:
        output.append(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
    atomic_write_text(path, "\n".join(output) + "\n")


def serialize_without_forbidden_markers(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def contains_forbidden_marker(value: Any) -> Optional[str]:
    blob = serialize_without_forbidden_markers(value)
    if contains_sensitive_binding(blob):
        return "SHOPIFY_SIGNATURE_BINDING"
    for marker in FORBIDDEN_MARKERS:
        if marker in blob:
            return marker
    return None


def duration_stats(records: Iterable[dict]) -> dict[str, float]:
    values = sorted(_float_value(record.get("duration_seconds")) for record in records)
    if not values:
        return {"average": 0.0, "p95": 0.0, "min": 0.0, "max": 0.0}
    rank = max(0, int((len(values) * 0.95) - 1))
    return {
        "average": round(sum(values) / len(values), 3),
        "p95": round(values[rank], 3),
        "min": round(values[0], 3),
        "max": round(values[-1], 3),
    }


def aggregate_status_counts(records: Iterable[dict], viewport: str) -> dict[str, int]:
    total = {"pass": 0, "fail": 0, "blocked": 0}
    for record in records:
        values = _counts(record.get(viewport))
        for key in total:
            total[key] += values[key]
    return total


def gate_failure_count(records: Iterable[dict], field: str) -> int:
    return sum(1 for record in records if record.get(field) != "PASS")


def http_totals(records: Iterable[dict]) -> dict[str, int]:
    total = {"403": 0, "429": 0, "5xx": 0}
    for record in records:
        values = record.get("http") or {}
        for key in total:
            total[key] += _int_value(values.get(key))
    return total


def failure_frequencies(records: Iterable[dict]) -> tuple[Counter[str], Counter[str]]:
    case_counts: Counter[str] = Counter()
    classification_counts: Counter[str] = Counter()
    for record in records:
        for entry in _record_failures(record):
            case_counts[entry["case_id"]] += 1
            classification_counts[entry["classification"]] += 1
    return case_counts, classification_counts


def case_stability(records: Iterable[dict]) -> dict[str, dict[str, int]]:
    counts: dict[str, dict[str, int]] = {}
    for record in records:
        for item in record.get("case_statuses") or []:
            if not isinstance(item, dict):
                continue
            case_id = str(item.get("case_id") or "UNKNOWN_CASE")
            status = str(item.get("status") or "UNKNOWN").lower()
            if status not in {"pass", "fail", "blocked"}:
                continue
            counts.setdefault(case_id, {"pass": 0, "fail": 0, "blocked": 0})[status] += 1
    return counts
