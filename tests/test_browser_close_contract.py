from types import SimpleNamespace

import pytest

from utils.browser import BrowserRuntime, close_browser


def test_close_browser_propagates_runtime_teardown_failure():
    def fail():
        raise RuntimeError("synthetic close failure")

    with pytest.raises(RuntimeError, match="synthetic close failure"):
        close_browser(SimpleNamespace(close=fail))


def test_close_browser_allows_missing_runtime():
    close_browser(None)


def test_failure_trace_is_lightweight_by_default_with_opt_in_capture(monkeypatch):
    calls = {}

    class Tracing:
        def start(self, **options):
            calls.update(options)

    runtime = BrowserRuntime(
        viewport="mobile",
        engine="webkit",
        page=None,
        context=SimpleNamespace(tracing=Tracing()),
        browser=None,
        playwright=None,
    )
    monkeypatch.setenv("SHOPIFY_TRACE_ON_FAILURE", "1")
    monkeypatch.delenv("SHOPIFY_TRACE_SCREENSHOTS", raising=False)
    monkeypatch.delenv("SHOPIFY_TRACE_SNAPSHOTS", raising=False)

    assert runtime.begin_case_trace("RSMOKE-PDP-02") is True
    assert calls == {
        "name": "RSMOKE-PDP-02",
        "screenshots": False,
        "snapshots": False,
        "sources": False,
    }

    runtime._trace_active = False
    monkeypatch.setenv("SHOPIFY_TRACE_SCREENSHOTS", "1")
    monkeypatch.setenv("SHOPIFY_TRACE_SNAPSHOTS", "1")
    assert runtime.begin_case_trace("RSMOKE-PDP-02") is True
    assert calls["screenshots"] is True
    assert calls["snapshots"] is True
