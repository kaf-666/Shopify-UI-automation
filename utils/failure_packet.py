"""Failure Packet: the minimum evidence needed to triage one failed Case.

The packet is written before/independently from the screenshot so a page that
is later repainted or closed still leaves a structured record.  It contains no
raw headers, cookies or request bodies.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

from utils.errors import sanitize_message
from utils.result import iso_now
from utils.safe_artifact_write import write_run_json, write_run_text


_MAX_DOM_CHARS = 1_000_000
_CHECKOUT_TOKEN = re.compile(
    r"(?i)(/checkouts/(?:[a-z]{2,3}/)?)[A-Za-z0-9_-]{8,}"
)
_CHECKOUT_FIELD = re.compile(
    r"""(?ix)
    (name=["'](?:checkout_token|authenticity_token|csrf|_token)["'][^>]*?
     value=["'])[^"']*
    """
)


def _safe_url(value) -> str:
    return sanitize_message(str(value or ""))


def _safe_html(value: str) -> str:
    text = sanitize_message(value[:_MAX_DOM_CHARS])
    text = _CHECKOUT_TOKEN.sub(r"\1[REDACTED]", text)
    text = _CHECKOUT_FIELD.sub(r"\1[REDACTED]", text)
    if len(value) > _MAX_DOM_CHARS:
        text += "\n<!-- DOM truncated by Shopify UI failure packet -->\n"
    return text


def _bounded_title(page) -> str:
    locator = getattr(page, "locator", None)
    if callable(locator):
        try:
            value = locator("title").first.evaluate(
                "el => (el.textContent || '').slice(0, 500)", timeout=500
            )
            return sanitize_message(str(value or ""))
        except Exception:
            return ""
    try:
        return sanitize_message(str(page.title()))
    except Exception:
        return ""


def _bounded_content(page) -> str:
    locator = getattr(page, "locator", None)
    if callable(locator):
        return str(locator("html").first.evaluate(
            "el => el.outerHTML", timeout=1_000
        ))
    return page.content()


def _page_snapshot(page) -> tuple[dict, Optional[str]]:
    info = {"url": "", "title": ""}
    try:
        info["url"] = _safe_url(getattr(page, "url", ""))
    except Exception:
        pass
    info["title"] = _bounded_title(page)
    return info, None


def _safe_record(value):
    if isinstance(value, dict):
        return {
            str(key): sanitize_message(item) if isinstance(item, str) else _safe_record(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_safe_record(item) for item in value[:30]]
    return value


def capture_failure_packet(
    page,
    artifact_dir: Path,
    viewport: str,
    case_id: str,
    *,
    error: BaseException,
    diagnostics=None,
    trace_path: Optional[str] = None,
    classification: Optional[str] = None,
    failure_layer: Optional[str] = None,
    criticality: Optional[str] = None,
    attempts: int = 1,
    recovered: bool = False,
    recovery_reason: Optional[str] = None,
    first_failure: Optional[dict] = None,
    steps: Optional[list] = None,
) -> tuple[list[dict], Optional[str]]:
    """Write a safe JSON packet and bounded DOM snapshot for one failed Case."""
    artifact_dir = Path(artifact_dir)
    page_info, _ = _page_snapshot(page)
    diag = diagnostics.snapshot() if diagnostics is not None and hasattr(diagnostics, "snapshot") else {}
    payload = {
        "schema_version": 2,
        "case_id": case_id,
        "viewport": viewport,
        "captured_at": iso_now(),
        "failure": {
            "type": type(error).__name__,
            "message": sanitize_message(str(error)),
            "classification": classification or type(error).__name__,
            "layer": failure_layer,
        },
        "criticality": criticality,
        "attempts": attempts,
        "recovered": recovered,
        "recovery_reason": sanitize_message(recovery_reason) if recovery_reason else None,
        "first_failure": (
            _safe_record(first_failure) if isinstance(first_failure, dict) else None
        ),
        "steps": [_safe_record(step) for step in list(steps or [])[:30]],
        "page": page_info,
        "http": diag.get("last_document"),
        "console": diag.get("console", []),
        "page_errors": diag.get("page_errors", []),
        "request_failures": diag.get("request_failures", []),
        "page_crashed": bool(diag.get("page_crashed", False)),
        "trace": trace_path,
    }
    evidence: list[dict] = []
    error_codes: list[str] = []

    json_rel = f"{viewport}/{case_id}-failure.json"
    try:
        write_run_json(payload, artifact_dir, json_rel)
        evidence.append({"type": "failure_packet", "path": json_rel})
    except Exception:
        error_codes.append("FAILURE_PACKET_CAPTURE_FAILED")

    html_rel = f"{viewport}/{case_id}-failure.html"
    try:
        content = _bounded_content(page)
        if not isinstance(content, str):
            raise TypeError("page content is not text")
        write_run_text(_safe_html(content), artifact_dir, html_rel)
        evidence.append({"type": "failure_dom", "path": html_rel})
    except Exception:
        error_codes.append("FAILURE_DOM_CAPTURE_FAILED")

    if trace_path:
        evidence.append({"type": "failure_trace", "path": trace_path})

    return evidence, "; ".join(error_codes) if error_codes else None
