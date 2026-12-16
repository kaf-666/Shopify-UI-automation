"""Safe plain-text alert digest for Jenkins failure/recovery notifications."""

from __future__ import annotations

from utils.errors import sanitize_message


def _one_line(value: object, limit: int = 180) -> str:
    text = " ".join(sanitize_message(str(value or "")).split())
    return text[:limit]


_SEVERITY_RANK = {"P0": 0, "P1": 1, "P2": 2}


def build_alert_text(result: dict) -> str:
    lines = []
    summary = result.get("summary") or {}
    levels: list[str] = []
    if isinstance(result.get("fatal_error"), dict):
        levels.append("P0")
    lines.append(
        f"Result: {result.get('overall_status', 'UNKNOWN')} | "
        f"site={result.get('site', 'UNKNOWN')} | "
        f"pass={summary.get('pass', 0)} fail={summary.get('fail', 0)} "
        f"blocked={summary.get('blocked', 0)} total={summary.get('total', 0)}"
    )
    failures = []
    recovered = []
    for viewport in result.get("viewports", []):
        vp = viewport.get("viewport", "unknown")
        if isinstance(viewport.get("fatal_error"), dict):
            levels.append("P0")
        for case in viewport.get("cases", []):
            if case.get("status") != "PASS":
                levels.append(str(case.get("criticality") or "P1"))
                failures.append(
                    f"- [{case.get('criticality', 'P1')}] {vp}/{case.get('case_id')} "
                    f"{case.get('status')} {case.get('failure_layer', 'UNKNOWN')}/"
                    f"{case.get('failure_classification', 'UNKNOWN')} "
                    f"attempts={case.get('attempts', 1)}: {_one_line(case.get('detail'))}"
                )
            elif case.get("recovered"):
                recovered.append(
                    f"- [{case.get('criticality', 'P1')}] {vp}/{case.get('case_id')} "
                    f"recovered reason={case.get('recovery_reason') or 'RECOVERED'} "
                    f"attempts={case.get('attempts', 1)}"
                )
    known_levels = [level for level in levels if level in _SEVERITY_RANK]
    if known_levels:
        severity = min(known_levels, key=_SEVERITY_RANK.get)
    elif recovered:
        severity = "RECOVERED"
    else:
        severity = "OK"
    lines.append(f"Severity: {severity}")
    fatal = result.get("fatal_error")
    if isinstance(fatal, dict):
        lines.append(
            f"Fatal: {fatal.get('classification', 'UNKNOWN')} "
            f"{_one_line(fatal.get('message'))}"
        )
    if failures:
        lines.append("Failures:")
        lines.extend(failures[:8])
    if recovered:
        lines.append("Recovered:")
        lines.extend(recovered[:5])
    return "\n".join(lines) + "\n"
