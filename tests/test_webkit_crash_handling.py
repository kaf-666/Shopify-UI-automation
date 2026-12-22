"""Bounded browser-target failure handling for Readonly WebKit crashes."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from pages.product_page import ProductPage, READINESS_SNAPSHOT_PROBE_TIMEOUT_MS
from pages.size_option_resolver import SizeOptionResolver
from tests.website_smoke_readonly_v1_cases import WebsiteSmokeReadonlyV1Runner
from utils.browser_failure import BrowserTargetError, browser_failure_category
from utils.case_policy import failure_layer_for, is_retryable_layer
from utils.page_diagnostics import PageDiagnostics


class _TargetClosedError(Exception):
    pass


def test_browser_target_failures_are_classified_as_retryable_environment():
    assert browser_failure_category(
        _TargetClosedError("Target page, context or browser has been closed")
    ) == "BROWSER_TARGET_CLOSED"
    assert browser_failure_category(
        Exception("Target crashed")
    ) == "BROWSER_TARGET_CRASHED"
    assert failure_layer_for("BROWSER_TARGET_CRASHED") == "ENVIRONMENT"
    assert failure_layer_for("BROWSER_TARGET_CLOSED") == "ENVIRONMENT"
    assert is_retryable_layer("ENVIRONMENT")


def test_page_diagnostics_tracks_crash_events_per_page():
    class _Page:
        def __init__(self):
            self.handlers = {}

        def on(self, event, handler):
            self.handlers[event] = handler

    page = _Page()
    other = _Page()
    diagnostics = PageDiagnostics()
    diagnostics._attach_page(page)
    diagnostics._attach_page(other)
    assert diagnostics.snapshot()["page_crashed"] is False

    page.handlers["crash"]()

    assert diagnostics.page_is_crashed(page) is True
    assert diagnostics.page_is_crashed(other) is False
    assert diagnostics.snapshot()["page_crashed"] is True


class _AttachedLocator:
    def __init__(self, *, error=None, visible=True, enabled=True):
        self.error = error
        self.visible = visible
        self.enabled = enabled
        self.wait_calls = []

    def wait_for(self, *, state, timeout):
        self.wait_calls.append((state, timeout))
        if self.error is not None:
            raise self.error

    def is_visible(self, *, timeout=None):
        return self.visible

    def is_enabled(self, *, timeout=None):
        return self.enabled

    def count(self):
        raise AssertionError("unbounded locator.count() must not be used")


class _ReadySizeResolver:
    def readiness_snapshot(self, deadline=None):
        return {
            "size_model": "SIZE_MODEL_04",
            "size_group_detected": True,
            "size_option_total": 4,
            "size_option_available": 1,
            "normal_size_available": 1,
            "custom_size_present": False,
            "selected_size": "US0",
            "candidate_group_count": 1,
        }

    def candidate_group_count(self, deadline=None):
        return 1


def _readiness_product(*, root_error=None, title_error=None):
    product = object.__new__(ProductPage)
    root = _AttachedLocator(error=root_error)
    title = _AttachedLocator(error=title_error)
    atc = _AttachedLocator()
    product.purchase_area = lambda: root
    product.title = lambda: title
    product.add_to_cart_button = lambda: atc
    product._size_resolver = lambda: _ReadySizeResolver()
    product.has_actionable_color = lambda deadline=None: True
    return product, root, title, atc


def test_readiness_uses_bounded_attachment_wait_instead_of_unbounded_count():
    product, root, _title, atc = _readiness_product()

    snapshot = product._readiness_snapshot()

    assert snapshot["purchase_area_attached"] is True
    assert snapshot["purchase_area_count"] == 1
    assert snapshot["atc_count"] == 1
    assert root.wait_calls == [("attached", READINESS_SNAPSHOT_PROBE_TIMEOUT_MS)]
    assert atc.wait_calls == [("attached", READINESS_SNAPSHOT_PROBE_TIMEOUT_MS)]


def test_readiness_attachment_wait_allows_slow_webkit_renderer():
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    class _SlowAttachLocator(_AttachedLocator):
        def wait_for(self, *, state, timeout):
            self.wait_calls.append((state, timeout))
            if timeout < 1_000:
                raise PlaywrightTimeoutError("renderer busy")

    product = object.__new__(ProductPage)
    root = _SlowAttachLocator()
    title = _AttachedLocator()
    atc = _AttachedLocator()
    product.purchase_area = lambda: root
    product.title = lambda: title
    product.add_to_cart_button = lambda: atc
    product._size_resolver = lambda: _ReadySizeResolver()
    product.has_actionable_color = lambda deadline=None: True
    product._readiness_deadline = time.monotonic() + 30

    snapshot = product._readiness_snapshot()

    assert snapshot["purchase_area_attached"] is True
    assert root.wait_calls[0][1] >= 1_000


def test_color_readiness_native_probe_allows_slow_webkit_renderer():
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    class _SlowDisableRadio:
        def __init__(self):
            self.timeouts = []

        def is_disabled(self, *, timeout=None):
            self.timeouts.append(timeout)
            if timeout is None or timeout < 1_000:
                raise PlaywrightTimeoutError("renderer busy")
            return False

    radio = _SlowDisableRadio()

    class _Options:
        def count(self):
            return 1

        def evaluate_all(self, script, config):
            return 0

        def nth(self, index):
            return radio

    product = object.__new__(ProductPage)
    product.color_options = lambda: _Options()
    product._color_option_control_config = lambda: {}
    product._color_control_strategy = lambda: "associated_label"
    deadline = time.monotonic() + 30

    assert product.has_actionable_color(deadline=deadline) is True
    assert radio.timeouts and radio.timeouts[0] >= 1_000


def test_readiness_propagates_browser_target_closed_instead_of_reporting_app_failure():
    error = _TargetClosedError("Target page, context or browser has been closed")
    product, *_ = _readiness_product(root_error=error)

    with pytest.raises(BrowserTargetError) as captured:
        product.wait_purchase_ready(timeout_ms=1_000)

    assert captured.value.category == "BROWSER_TARGET_CLOSED"
    assert "purchase_area_attached=False" not in str(captured.value)


def test_size_readiness_dom_uses_timeout_bearing_evaluate():
    class _Purchase:
        def __init__(self):
            self.evaluate_kwargs = None
            self.calls = 0

        def evaluate(self, expression, arg, *, timeout=None):
            self.calls += 1
            self.evaluate_kwargs = (expression, arg, timeout)
            return {
                "state": {
                    "size_model": "M", "size_group_detected": True,
                    "size_option_total": 1, "size_option_available": 1,
                    "normal_size_available": 1, "custom_size_present": False,
                    "custom_measurement_model": None, "selected_size": None,
                    "candidate_group_count": 1, "measurement_field_count": 0,
                    "size_probe_status": "OK",
                },
                "candidates": [],
                "model_index": 0,
                "group_index": 0,
            }

        def evaluate_all(self, *_args):
            raise AssertionError("unbounded evaluate_all() must not be used")

    purchase = _Purchase()
    page = SimpleNamespace(
        context=SimpleNamespace(
            browser=SimpleNamespace(browser_type=SimpleNamespace(name="webkit"))
        )
    )
    config = {"size_resolver": {"models": [{
        "id": "M", "group_selector": "#g", "option_selector": "input",
    }]}}
    resolver = SizeOptionResolver(page, config, lambda: purchase)
    state = resolver.readiness_snapshot(deadline=time.monotonic() + 2)

    assert state["size_model"] == "M"
    assert state["normal_size_available"] == 1
    expression, _args, timeout = purchase.evaluate_kwargs
    assert "purchase" in expression
    assert timeout >= 250


class _CrashPage:
    def __init__(self, name):
        self.name = name
        self.closed = False

    def is_closed(self):
        return self.closed

    def close(self):
        self.closed = True


def _recovery_runner(pages, *, fail_create=False):
    created = []

    def new_business_page():
        if fail_create:
            raise RuntimeError("WebKit unavailable")
        page = pages[len(created)]
        created.append(page)
        return page

    original = _CrashPage("original")
    context = SimpleNamespace(route=lambda *_a: None, unroute=lambda *_a: None)
    runtime = SimpleNamespace(
        page=original,
        context=context,
        new_business_page=new_business_page,
        diagnostics=None,
    )
    config = {"pages": {"product": {"direct_urls": ["/products/sample"]}}}
    runner = WebsiteSmokeReadonlyV1Runner(runtime, config, "mobile")
    return runner, created, original


def test_readonly_journey_replays_once_on_fresh_page_after_webkit_target_crash():
    pages = [_CrashPage("journey-1"), _CrashPage("journey-2")]
    runner, created, original = _recovery_runner(pages)
    calls = {"landing": 0, "variant": 0}

    def landing():
        calls["landing"] += 1
        if runner.page is created[0]:
            raise _TargetClosedError("Target page, context or browser has been closed")
        runner.state["direct_0_prod"] = runner.page
        return "landing ok"

    def variant():
        calls["variant"] += 1
        assert runner.state["direct_0_prod"] is runner.page
        return "variant ok"

    runner._cases["RSMOKE-DIRECT-01"] = ("Landing", [], "direct", landing)
    runner._cases["RSMOKE-DIRECT-02"] = (
        "Variant", ["RSMOKE-DIRECT-01"], "direct", variant,
    )
    runner._run_journey("direct")

    assert calls == {"landing": 2, "variant": 1}
    assert runner.page is created[1]
    assert original.closed is False
    result = runner.results["RSMOKE-DIRECT-01"]
    assert result.status == "PASS"
    assert result.attempts == 2
    assert result.recovered is True
    assert result.first_failure["classification"] == "BROWSER_TARGET_CLOSED"
    assert "BROWSER_PAGE_RECOVERY" in (result.recovery_reason or "")
    assert runner.results["RSMOKE-DIRECT-02"].status == "PASS"


def test_readonly_webkit_crash_without_page_recovery_fails_as_environment_once():
    pages = [_CrashPage("journey-1")]
    runner, created, _original = _recovery_runner(pages, fail_create=False)
    # First page creation succeeds; the replacement page creation fails.
    original_create = runner.runtime.new_business_page
    calls = {"create": 0}

    def new_business_page():
        calls["create"] += 1
        if calls["create"] > 1:
            raise RuntimeError("WebKit unavailable")
        return original_create()

    runner.runtime.new_business_page = new_business_page

    def landing():
        raise _TargetClosedError("Target crashed")

    def variant():
        return "should be blocked"

    runner._cases["RSMOKE-DIRECT-01"] = ("Landing", [], "direct", landing)
    runner._cases["RSMOKE-DIRECT-02"] = (
        "Variant", ["RSMOKE-DIRECT-01"], "direct", variant,
    )
    runner._run_journey("direct")

    result = runner.results["RSMOKE-DIRECT-01"]
    assert result.status == "FAIL"
    assert result.failure_classification == "BROWSER_TARGET_CRASHED"
    assert result.failure_layer == "ENVIRONMENT"
    assert runner.results["RSMOKE-DIRECT-02"].status == "BLOCKED"
