"""Best-effort sanitization for Playwright trace archives.

Playwright traces are useful, but their network channel can contain signed
request headers and checkout tokens.  The failure packet already records a
separate safe HTTP summary, so the trace is kept for actions, screenshots and
DOM snapshots with the network channel removed and text entries redacted.
"""

from __future__ import annotations

import io
import re
import zipfile

from utils.errors import sanitize_message


_SENSITIVE_HEADER = re.compile(
    r'(?i)("(?:signature(?:-input|-agent)?|authorization|proxy-authorization|'
    r'cookie|set-cookie)"\s*:\s*")([^"]*)(")'
)
_CHECKOUT_TOKEN = re.compile(
    r"(?i)(/checkouts/(?:[a-z]{2,3}/)?)[A-Za-z0-9_-]{8,}"
)
_CHECKOUT_FIELD = re.compile(
    r"""(?ix)
    (name=["'](?:checkout_token|authenticity_token|csrf|_token)["'][^>]*?
     value=["'])[^"']*
    """
)


def _sanitize_text(value: str) -> str:
    text = sanitize_message(value)
    text = _SENSITIVE_HEADER.sub(r"\1[REDACTED]\3", text)
    text = _CHECKOUT_TOKEN.sub(r"\1[REDACTED]", text)
    text = _CHECKOUT_FIELD.sub(r"\1[REDACTED]", text)
    return text


def sanitize_trace_zip(data: bytes) -> bytes:
    """Return a trace archive with its network channel removed and text redacted."""
    source = io.BytesIO(data)
    target = io.BytesIO()
    with zipfile.ZipFile(source, "r") as zin, zipfile.ZipFile(
        target, "w", compression=zipfile.ZIP_DEFLATED
    ) as zout:
        for info in zin.infolist():
            if info.filename == "trace.network":
                # Network headers are intentionally not archived.
                zout.writestr(info, b"")
                continue
            payload = zin.read(info.filename)
            if info.filename.endswith((".trace", ".stacks", ".json", ".jsonl")):
                try:
                    text = payload.decode("utf-8")
                except UnicodeDecodeError:
                    pass
                else:
                    payload = _sanitize_text(text).encode("utf-8")
            zout.writestr(info, payload)
    return target.getvalue()
