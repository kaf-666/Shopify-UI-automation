"""Categorize Playwright browser/page target failures for safe recovery."""

from __future__ import annotations

from typing import Optional

BROWSER_TARGET_CRASHED = "BROWSER_TARGET_CRASHED"
BROWSER_TARGET_CLOSED = "BROWSER_TARGET_CLOSED"
BROWSER_TARGET_UNRESPONSIVE = "BROWSER_TARGET_UNRESPONSIVE"
BROWSER_TARGET_FAILURES = frozenset({
    BROWSER_TARGET_CRASHED,
    BROWSER_TARGET_CLOSED,
    BROWSER_TARGET_UNRESPONSIVE,
})


class BrowserTargetError(RuntimeError):
    """A Playwright target/session is no longer usable for this case."""

    def __init__(self, category: str, message: Optional[str] = None) -> None:
        self.category = (
            category if category in BROWSER_TARGET_FAILURES else BROWSER_TARGET_CLOSED
        )
        super().__init__(message or f"{self.category}: browser target unavailable")


def browser_failure_category(exc: object) -> Optional[str]:
    """Return a stable browser-target category without exposing raw driver text."""
    if exc is None:
        return None
    name = type(exc).__name__
    if name == "BrowserTargetError":
        value = getattr(exc, "category", None)
        return value if value in BROWSER_TARGET_FAILURES else BROWSER_TARGET_CLOSED
    message = str(exc or "").strip()
    lowered = message.lower()
    if any(marker in lowered for marker in (
        "target crashed", "page crashed", "browser crashed",
        "target has crashed",
    )):
        return BROWSER_TARGET_CRASHED
    if name in {"TargetClosedError", "BrowserClosedError"} or any(marker in lowered for marker in (
        "target page, context or browser has been closed",
        "target closed",
        "browser has been closed",
        "browser has disconnected",
        "connection closed",
    )):
        return BROWSER_TARGET_CLOSED
    return None
