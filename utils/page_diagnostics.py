"""Bounded browser diagnostics for the current run.

The collector is intentionally observational: it never changes routing,
navigation, readiness or business assertions.  It keeps only small,
sanitized records that can be attached to a failed Case.
"""

from __future__ import annotations

from typing import Any, Optional

from utils.errors import sanitize_message


MAX_CONSOLE = 80
MAX_PAGE_ERRORS = 20
MAX_REQUEST_FAILURES = 80


def _safe_url(value: Any) -> str:
    return sanitize_message(str(value or ""))


class PageDiagnostics:
    """Collect console/page errors, failed requests and the last document response."""

    def __init__(self) -> None:
        self.console: list[dict] = []
        self.page_errors: list[dict] = []
        self.request_failures: list[dict] = []
        self.last_document: Optional[dict] = None
        self._pages: set[int] = set()
        self._crashed_pages: set[int] = set()

    def attach(self, context) -> None:
        try:
            context.on("page", self._attach_page)
        except Exception:
            return
        try:
            for page in context.pages:
                self._attach_page(page)
        except Exception:
            return

    def _attach_page(self, page) -> None:
        if page is None:
            return
        marker = id(page)
        if marker in self._pages:
            return
        self._pages.add(marker)
        try:
            page.on("console", self._on_console)
            page.on("pageerror", self._on_page_error)
            page.on("requestfailed", self._on_request_failed)
            page.on("response", self._on_response)
            page.on("crash", lambda *_args, marker=marker: self._crashed_pages.add(marker))
        except Exception:
            # A page can disappear while popup listeners are being attached.
            return

    def page_is_crashed(self, page) -> bool:
        """Return whether Playwright reported a target crash for this page."""
        return id(page) in self._crashed_pages

    def _on_console(self, message) -> None:
        if len(self.console) >= MAX_CONSOLE:
            return
        try:
            message_type = str(getattr(message, "type", "") or "UNKNOWN")
            if message_type not in {"warning", "error", "assert"}:
                return
            location = getattr(message, "location", None) or {}
            self.console.append(
                {
                    "type": message_type,
                    "text": sanitize_message(getattr(message, "text", "")),
                    "url": _safe_url(location.get("url") if isinstance(location, dict) else ""),
                    "line": location.get("lineNumber") if isinstance(location, dict) else None,
                    "column": location.get("columnNumber") if isinstance(location, dict) else None,
                }
            )
        except Exception:
            return

    def _on_page_error(self, error) -> None:
        if len(self.page_errors) >= MAX_PAGE_ERRORS:
            return
        try:
            stack = str(getattr(error, "stack", "") or "")
            self.page_errors.append(
                {
                    "name": str(getattr(error, "name", type(error).__name__) or "Error"),
                    "message": sanitize_message(str(error)),
                    "stack": sanitize_message(stack[:4000]),
                }
            )
        except Exception:
            return

    def _on_request_failed(self, request) -> None:
        if len(self.request_failures) >= MAX_REQUEST_FAILURES:
            return
        try:
            failure = request.failure
            if callable(failure):
                failure = failure()
            self.request_failures.append(
                {
                    "method": str(getattr(request, "method", "UNKNOWN") or "UNKNOWN"),
                    "url": _safe_url(getattr(request, "url", "")),
                    "resource_type": str(getattr(request, "resource_type", "other") or "other"),
                    "failure": sanitize_message(str(failure or "UNKNOWN")),
                }
            )
        except Exception:
            return

    def _on_response(self, response) -> None:
        try:
            request = response.request
            if str(getattr(request, "resource_type", "")) != "document":
                return
            if not getattr(request, "is_navigation_request", lambda: False)():
                return
            frame = request.frame
            if frame is not None and frame != frame.page.main_frame:
                return
            self.last_document = {
                "status": int(getattr(response, "status", 0) or 0),
                "url": _safe_url(getattr(response, "url", "")),
                "method": str(getattr(request, "method", "GET") or "GET"),
            }
        except Exception:
            return

    def snapshot(self) -> dict:
        return {
            "console": list(self.console),
            "page_errors": list(self.page_errors),
            "request_failures": list(self.request_failures),
            "last_document": dict(self.last_document) if self.last_document else None,
            "page_crashed": bool(self._crashed_pages),
        }
