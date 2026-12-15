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


def _page_snapshot(page) -> tuple[dict, Optional[str]]:
    info = {"url": "", "title": ""}
    try:
        info["url"] = _safe_url(getattr(page, "url", ""))
    except Exception:
        pass
    try:
        info["title"] = sanitize_message(str(page.title()))
    except Exception:
        pass
    return info, None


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
) -> tuple[list[dict], Optional[str]]:
    """Write a safe JSON packet and bounded DOM snapshot for one failed Case."""
    artifact_dir = Path(artifact_dir)
    page_info, _ = _page_snapshot(page)
    diag = diagnostics.snapshot() if diagnostics is not None and hasattr(diagnostics, "snapshot") else {}
    payload = {
        "schema_version": 1,
        "case_id": case_id,
        "viewport": viewport,
        "captured_at": iso_now(),
        "failure": {
            "type": type(error).__name__,
            "message": sanitize_message(str(error)),
            "classification": classification or type(error).__name__,
        },
        "page": page_info,
        "http": diag.get("last_document"),
        "console": diag.get("console", []),
        "page_errors": diag.get("page_errors", []),
        "request_failures": diag.get("request_failures", []),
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
        content = page.content()
        if not isinstance(content, str):
            raise TypeError("page content is not text")
        write_run_text(_safe_html(content), artifact_dir, html_rel)
        evidence.append({"type": "failure_dom", "path": html_rel})
    except Exception:
        error_codes.append("FAILURE_DOM_CAPTURE_FAILED")

    if trace_path:
        evidence.append({"type": "failure_trace", "path": trace_path})

    return evidence, "; ".join(error_codes) if error_codes else None
