from types import SimpleNamespace

import pytest

from flows.shopping_flow import FlowError
from pages.base_page import BasePage
from pages.navigation import NavigationPage
from pages.search_page import SearchPage
from scripts import run_website_smoke_v1 as cli
from scripts.validate_result_schema import validate_json
from tests.test_full_cleanup_v2 import SECRET
from tests.test_full_cart_cleanup import FakeAPI, cart, make_runtime, offline_site_config
from tests.website_smoke_v1_cases import WebsiteSmokeV1Runner
from tests.website_smoke_readonly_v1_cases import WebsiteSmokeReadonlyV1Runner
from utils.browser import PAGE_NAV_TIMEOUT_MS, BrowserRuntime
from utils.case_trace import case_trace, mark_recovered, step


class _JourneyPage:
    def __init__(self, context):
        self.context = context
        self.closed = False
        self.url = "https://store.example/products/p"

    def is_closed(self):
        return self.closed

    def close(self):
        self.closed = True

    def content(self):
        return ""

    def title(self):
        return "P"


def test_direct_samples_have_no_cross_sample_dependency():
    runtime = SimpleNamespace(page=object(), context=None, access_policy=None, engine="chromium")
    config = {
        "base_url": "https://mondressy.com",
        "pages": {
            "product": {
                "full_samples": [
                    {"slot": 1, "url": "/products/a", "option_model": "color_variant_size_plugin"},
                    {"slot": 2, "url": "/products/b", "option_model": "color_size_plugin"},
                    {"slot": 3, "url": "/products/c", "option_model": "color_size_variant"},
                ]
            },
            "search": {"smoke_query": "dress"},
        },
    }
    runner = WebsiteSmokeV1Runner(runtime, config, "desktop")
    assert runner._cases["WSMOKE-DIRECT-01"][1] == []
    assert runner._cases["WSMOKE-DIRECT-P2-01"][1] == []
    assert runner._cases["WSMOKE-DIRECT-P3-01"][1] == []
    assert runner._cases["WSMOKE-CART-MULTI-01"][1] == []


def test_desktop_fatal_still_runs_mobile(monkeypatch, tmp_path):
    sessions = []
    closed = []

    def create(viewport, **_kwargs):
        sessions.append(viewport)
        api = FakeAPI()
        runtime = make_runtime(api)
        return runtime

    def journey(self, name):
        self._journey = name
        api = self.runtime.context.request
        api.cart = cart()
        if self.viewport == "desktop" and name == "browse":
            raise RuntimeError("OFFLINE_DESKTOP_FATAL")
        for cid in self._journey_cases(name):
            case_name, deps, _journey, _fn = self._cases[cid]
            self._run_case(cid, case_name, deps, lambda: "offline case")

    monkeypatch.setattr(WebsiteSmokeV1Runner, "_run_journey", journey)
    monkeypatch.setattr(cli, "create_browser", create)
    monkeypatch.setattr(cli, "close_browser", lambda runtime: closed.append(runtime))
    monkeypatch.setattr(cli, "ARTIFACT_ROOT", tmp_path)

    assert cli.main(["--site", "mondressy", "--viewport", "both"]) == 1
    assert sessions == ["desktop", "mobile"]
    assert len(closed) == 2
    result_path = next(tmp_path.rglob("results.json"))
    data = result_path.read_text(encoding="utf-8")
    assert SECRET not in data
    payload = __import__("json").loads(data)
    assert payload["overall_status"] == "FAIL"
    assert payload["fatal_error"]["message"] == "OFFLINE_DESKTOP_FATAL"
    desktop, mobile = payload["viewports"]
    assert desktop["viewport"] == "desktop" and desktop["partial"] is True
    assert mobile["viewport"] == "mobile" and mobile["status"] == "PASS"
    assert len(mobile["cases"]) == 22
    assert validate_json(result_path.parent, "website_smoke_v1")


def test_each_journey_gets_a_new_page_and_closes_previous(monkeypatch):
    class Context:
        def __init__(self):
            self.pages = []

        def route(self, *_args, **_kwargs):
            return None

        def unroute(self, *_args, **_kwargs):
            return None

    class Page:
        def __init__(self, name):
            self.name = name
            self.url = f"https://store.example/{name}"
            self.closed = False

        def close(self):
            self.closed = True

    context = Context()
    original = Page("original")
    first = Page("journey-1")
    second = Page("journey-2")
    queue = iter([first, second])
    runtime = SimpleNamespace(
        page=original,
        context=context,
        access_policy=None,
        site_config=offline_site_config(),
        new_business_page=lambda: next(queue),
    )
    runner = WebsiteSmokeV1Runner(runtime, offline_site_config(), "desktop")
    runner._start_journey_page()
    assert runner.page is first and runner.flow.page is first
    runner._start_journey_page()
    assert runner.page is second and runner.flow.page is second
    assert first.closed is True and not original.closed and not second.closed


def test_readonly_journey_page_isolation_does_not_require_flow():
    class Context:
        def route(self, *_args, **_kwargs):
            return None

        def unroute(self, *_args, **_kwargs):
            return None

    class Page:
        def __init__(self, name):
            self.name = name
            self.url = f"https://store.example/{name}"
            self.closed = False

        def close(self):
            self.closed = True

    context = Context()
    original = Page("original")
    first = Page("journey-1")
    second = Page("journey-2")
    queue = iter([first, second])
    config = offline_site_config()
    config["pages"]["product"]["direct_urls"] = ["/products/readonly-sample"]
    runtime = SimpleNamespace(
        page=original,
        context=context,
        site_config=config,
        new_business_page=lambda: next(queue),
    )
    runner = WebsiteSmokeReadonlyV1Runner(runtime, config, "desktop")
    runner._start_journey_page()
    assert runner.page is first
    assert not hasattr(runner, "flow")
    runner._start_journey_page()
    assert runner.page is second
    assert first.closed is True and not original.closed and not second.closed


def test_direct_sample_precondition_clears_state_and_cart(monkeypatch):
    runtime = SimpleNamespace(page=object(), context=object(), access_policy=None, engine="chromium")
    config = {
        "base_url": "https://mondressy.com",
        "pages": {
            "product": {
                "full_samples": [
                    {"slot": 1, "url": "/products/a", "option_model": "color_variant_size_plugin"},
                    {"slot": 3, "url": "/products/c", "option_model": "color_size_variant"},
                ]
            },
            "search": {"smoke_query": "dress"},
        },
    }
    runner = WebsiteSmokeV1Runner(runtime, config, "desktop")
    calls = []
    runner.flow = SimpleNamespace(
        state={"prod": "old", "drawer": "old", "keep": 1},
        cleanup_cart=lambda journey="cleanup": calls.append(journey),
    )
    runner._prepare_independent_direct_sample(2)
    assert "prod" not in runner.flow.state and "drawer" not in runner.flow.state
    assert runner.flow.state["keep"] == 1
    assert calls == ["direct"]


def test_step_timeline_is_persisted_on_case_result():
    runner = object.__new__(WebsiteSmokeV1Runner)
    page = _JourneyPage(None)
    runner.runtime = SimpleNamespace(page=page, metadata=lambda: {}, diagnostics=None)
    runner.page = page
    runner.viewport = "desktop"
    runner.artifact_dir = None
    runner.results = {}
    runner._traffic_inventory = None
    runner._mutation_policy = None
    runner._context = None
    runner._journey = "direct"
    runner.flow = SimpleNamespace(state={})

    def action():
        with step("inner.select_color", color="Black"):
            return "ok"

    runner._run_case("WSMOKE-DIRECT-01", "Landing", [], action)
    result = runner.results["WSMOKE-DIRECT-01"]
    assert result.status == "PASS"
    assert result.criticality == "P0"
    assert [s["name"] for s in result.steps] == ["inner.select_color", "case.WSMOKE-DIRECT-01"]


def test_recovery_marker_is_persisted_on_pass_result():
    runner = object.__new__(WebsiteSmokeV1Runner)
    page = _JourneyPage(None)
    runner.runtime = SimpleNamespace(page=page, metadata=lambda: {}, diagnostics=None)
    runner.page = page
    runner.viewport = "mobile"
    runner.artifact_dir = None
    runner.results = {}
    runner._traffic_inventory = None
    runner._mutation_policy = None
    runner._context = None
    runner._journey = "search"
    runner.flow = SimpleNamespace(state={})

    def action():
        mark_recovered("SEARCH_SESSION_RECOVERY")
        return "ok"

    runner._run_case("WSMOKE-SEARCH-02", "Search Results", [], action)
    result = runner.results["WSMOKE-SEARCH-02"]
    assert result.status == "PASS"
    assert result.recovered is True
    assert result.recovery_reason == "SEARCH_SESSION_RECOVERY"
    assert result.steps[-1]["name"] == "case.WSMOKE-SEARCH-02"


def test_failure_result_has_layer_and_recovery_fields():
    runner = object.__new__(WebsiteSmokeV1Runner)
    page = _JourneyPage(None)
    runner.runtime = SimpleNamespace(page=page, metadata=lambda: {}, diagnostics=None)
    runner.page = page
    runner.viewport = "desktop"
    runner.artifact_dir = None
    runner.results = {}
    runner._traffic_inventory = None
    runner._mutation_policy = None
    runner._context = None
    runner._journey = "browse"
    runner.flow = SimpleNamespace(state={})

    def action():
        raise FlowError("ELEMENT_OBSCURED", "covered")

    runner._run_case("WSMOKE-CART-03", "Cart Quantity", [], action)
    result = runner.results["WSMOKE-CART-03"]
    assert result.status == "FAIL"
    assert result.failure_classification == "ELEMENT_OBSCURED"
    assert result.failure_layer == "TEST"
    assert result.criticality == "P0"
    assert any(s["status"] == "FAIL" for s in result.steps)


def _bare_runner(cls=WebsiteSmokeV1Runner):
    runner = object.__new__(cls)
    page = _JourneyPage(None)
    runner.runtime = SimpleNamespace(page=page, metadata=lambda: {}, diagnostics=None)
    runner.page = page
    runner.viewport = "desktop"
    runner.artifact_dir = None
    runner.results = {}
    runner.state = {}
    runner._traffic_inventory = None
    runner._mutation_policy = None
    runner._context = None
    runner._journey = "direct"
    runner.flow = SimpleNamespace(state={"keep": 1})
    runner.mutation_guard = None
    return runner


def test_retryable_infra_failure_retries_once_and_restores_state():
    runner = _bare_runner()
    calls = []

    def action():
        calls.append("run")
        if len(calls) == 1:
            runner.flow.state["mutated"] = True
            raise FlowError("PAGE_LOAD_FAILURE", "temporary access failure")
        assert "mutated" not in runner.flow.state
        return "recovered"

    runner._run_case("WSMOKE-DIRECT-01", "Landing", [], action)
    result = runner.results["WSMOKE-DIRECT-01"]
    assert calls == ["run", "run"]
    assert result.status == "PASS"
    assert result.attempts == 2
    assert result.recovered is True
    assert result.recovery_reason == "INFRA_RETRY"
    assert result.first_failure["classification"] == "PAGE_LOAD_FAILURE"
    assert result.first_failure["failure_layer"] == "ACCESS"
    assert result.first_failure["attempt"] == 1


def test_business_failure_is_not_retried():
    runner = _bare_runner()
    calls = []

    def action():
        calls.append("run")
        raise FlowError("SEARCH_SUBMIT_FAILURE", "business failure")

    runner._run_case("WSMOKE-SEARCH-02", "Search Results", [], action)
    result = runner.results["WSMOKE-SEARCH-02"]
    assert calls == ["run"]
    assert result.status == "FAIL"
    assert result.attempts == 1
    assert result.first_failure is None
    assert result.failure_layer == "APP"


def test_infra_retry_exhaustion_preserves_first_failure():
    runner = _bare_runner()
    calls = []

    def action():
        calls.append("run")
        raise FlowError("PAGE_LOAD_FAILURE", f"attempt {len(calls)}")

    runner._run_case("WSMOKE-DIRECT-01", "Landing", [], action)
    result = runner.results["WSMOKE-DIRECT-01"]
    assert calls == ["run", "run"]
    assert result.status == "FAIL"
    assert result.attempts == 2
    assert result.failure_classification == "PAGE_LOAD_FAILURE"
    assert result.first_failure["detail"] == "attempt 1"
    assert result.detail == "attempt 2"
    assert any(step_item["status"] == "FAIL" for step_item in result.steps)


def test_readonly_retries_transport_failure_once():
    runner = _bare_runner(WebsiteSmokeReadonlyV1Runner)
    calls = []

    def action():
        calls.append("run")
        if len(calls) == 1:
            raise FlowError("SIGNED_REQUEST_TRANSPORT_FAILED", "transport reset")
        return "ok"

    runner._run_case("RSMOKE-SEARCH-02", "Search Returns Products", [], action)
    result = runner.results["RSMOKE-SEARCH-02"]
    assert calls == ["run", "run"]
    assert result.status == "PASS"
    assert result.attempts == 2
    assert result.recovered is True
    assert result.recovery_reason == "INFRA_RETRY"
    assert result.first_failure["failure_layer"] == "TRANSPORT"


def test_browser_runtime_new_business_page_sets_timeout_and_attaches_diagnostics():
    class Page:
        def __init__(self):
            self.timeout = None

        def set_default_timeout(self, value):
            self.timeout = value

    class Context:
        def __init__(self, page):
            self._page = page

        def new_page(self):
            return self._page

    class Diagnostics:
        def __init__(self):
            self.pages = []

        def _attach_page(self, page):
            self.pages.append(page)

    original = Page()
    created = Page()
    diagnostics = Diagnostics()
    runtime = BrowserRuntime(
        viewport="desktop",
        engine="chromium",
        page=original,
        context=Context(created),
        browser=None,
        playwright=None,
        diagnostics=diagnostics,
    )
    page = runtime.new_business_page()
    assert page is created
    assert page.timeout == PAGE_NAV_TIMEOUT_MS
    assert diagnostics.pages == [created]
    assert original.timeout is None


def test_search_session_recovers_when_reload_replaces_document(monkeypatch):
    import pages.search_page as search_module

    class NoopExpect:
        def __getattr__(self, _name):
            return lambda *_args, **_kwargs: None

    class ReloadingSearch(SearchPage):
        def __init__(self):
            self.viewport = "mobile"
            self.site_config = {
                "base_url": "https://mondressy.com",
                "pages": {"search": {"selectors": {}}},
            }
            self.page = SimpleNamespace(url="https://mondressy.com/")
            self.identity = 100.0
            self.open = False
            self.clicks = 0
            self.reload_on_input = 1
            self.events = []

        def document_identity(self):
            return self.identity

        def _home_url_matches(self, *_args, **_kwargs):
            return True

        def is_open(self):
            return self.open

        def _open_entry(self, home):
            self.events.append("open")
            self.clicks += 1
            self.open = True

        def wait_for_document_ready(self, timeout_ms=30_000):
            self.events.append("wait")

        def wait_open(self, timeout_ms=10_000):
            return None

        def input(self):
            if self.reload_on_input:
                self.reload_on_input -= 1
                self.identity = 200.0
                self.open = False
            return object()

    monkeypatch.setattr(search_module, "expect", lambda _locator: NoopExpect())
    search = ReloadingSearch()
    with case_trace() as trace:
        search.ensure_search_session_open(case_id="RSMOKE-SEARCH-01")
    assert search.clicks == 2
    assert search.open is True
    assert search.events == ["open", "wait", "open"]
    assert trace.recovered is True
    assert "SEARCH_PAGE_RELOAD_RECOVERY" in trace.recovery_reasons


def test_search_submit_recovers_when_reload_interrupts_input(monkeypatch):
    import pages.search_page as search_module

    class FakeInput:
        def is_visible(self):
            return True

        def press(self, _key):
            return None

    class ReloadingSubmitSearch(SearchPage):
        def __init__(self):
            self.viewport = "mobile"
            self.site_config = {
                "base_url": "https://mondressy.com",
                "pages": {"search": {"selectors": {}}},
            }
            self.page = SimpleNamespace(url="https://mondressy.com/")
            self.identity = 1.0
            self.fill_calls = 0
            self.reopen_calls = 0
            self.filled_query = None
            self.events = []

        def document_identity(self):
            return self.identity

        def wait_for_document_ready(self, timeout_ms=30_000):
            self.events.append("wait")

        def fill_query(self, query):
            self.fill_calls += 1
            if self.fill_calls == 1:
                self.identity = 2.0
                raise TimeoutError("input detached after localization reload")
            self.filled_query = query

        def _reopen_session(self, **_kwargs):
            self.reopen_calls += 1
            self.events.append("reopen")

        def _wait_submit_ready(self):
            return None

        def input(self):
            return FakeInput()

        def _watch_navigation(self):
            return True

        def wait_results(self):
            return None

    monkeypatch.setattr(
        search_module,
        "run_navigation",
        lambda _page, action, **_kwargs: action(),
    )
    search = ReloadingSubmitSearch()
    with case_trace() as trace:
        recovered = search.submit_query(
            "dress", case_id="WSMOKE-SEARCH-02", browser="webkit"
        )
    assert recovered is True
    assert search.reopen_calls == 1
    assert search.fill_calls == 2
    assert search.filled_query == "dress"
    assert search.events == ["wait", "reopen"]
    assert "SEARCH_PAGE_RELOAD_RECOVERY" in trace.recovery_reasons


def test_validate_input_reopens_after_document_reload_loses_focus(monkeypatch):
    class FakeInput:
        def __init__(self, owner):
            self.owner = owner
            self.focused = False

        def count(self):
            return 1

        def is_visible(self):
            return True

        def is_enabled(self):
            return True

        def focus(self):
            if self.owner.identity == 1.0:
                self.owner.identity = 2.0
            if self.owner.reopen_calls == 0:
                self.focused = False

        def evaluate(self, _script):
            return self.focused

    class ReloadingValidationSearch(SearchPage):
        def __init__(self):
            self.viewport = "mobile"
            self.site_config = {
                "base_url": "https://mondressy.com",
                "pages": {"search": {"selectors": {}}},
            }
            self.page = SimpleNamespace(wait_for_timeout=lambda _ms: None)
            self.identity = 1.0
            self.reopen_calls = 0
            self.inp = FakeInput(self)
            self.events = []

        def document_identity(self):
            return self.identity

        def wait_for_document_ready(self, timeout_ms=30_000):
            self.events.append("wait")

        def input(self):
            return self.inp

        def _reopen_session(self, **_kwargs):
            self.reopen_calls += 1
            self.events.append("reopen")
            self.identity = 3.0
            self.inp.focused = True

    search = ReloadingValidationSearch()
    with case_trace() as trace:
        search.validate_input_usable()
    assert search.reopen_calls == 1
    assert search.inp.focused is True
    assert search.events == ["wait", "reopen"]
    assert "SEARCH_PAGE_RELOAD_RECOVERY" in trace.recovery_reasons


def test_navigation_menu_recovers_once_after_document_reload():
    class ReloadingNavigation(NavigationPage):
        def __init__(self):
            self.identity = 1.0
            self.calls = 0
            self.fail = True
            self.events = []
            self._strategy = SimpleNamespace(open_menu=self._open)

        def document_identity(self):
            return self.identity

        def wait_for_document_ready(self, timeout_ms=30_000):
            self.events.append("wait")

        def strategy(self):
            return self._strategy

        def _open(self, _navigation):
            self.calls += 1
            self.events.append("open")
            if self.calls == 1:
                self.identity = 2.0
                raise RuntimeError("drawer closed after page reload")

    navigation = ReloadingNavigation()
    with case_trace() as trace:
        navigation.open_menu()
    assert navigation.calls == 2
    assert navigation.events == ["open", "wait", "open"]
    assert trace.recovered is True
    assert "NAV_PAGE_RELOAD_RECOVERY" in trace.recovery_reasons

    stable = ReloadingNavigation()
    stable_calls = []
    stable.identity = 1.0
    def fail_without_reload(_nav):
        stable_calls.append(1)
        raise RuntimeError("menu failure")
    stable._strategy = SimpleNamespace(open_menu=fail_without_reload)
    with pytest.raises(RuntimeError, match="menu failure"):
        stable.open_menu()
    assert len(stable_calls) == 1


def test_base_page_wait_for_document_ready_is_bounded():
    class ReadyPage:
        def __init__(self, fail=False):
            self.fail = fail
            self.calls = []

        def wait_for_load_state(self, state, timeout):
            self.calls.append((state, timeout))
            if self.fail:
                raise TimeoutError("load still pending")

    base = object.__new__(BasePage)
    base.page = ReadyPage()
    base.wait_for_document_ready(1234)
    assert base.page.calls == [("load", 1234)]

    base.page = ReadyPage(fail=True)
    base.wait_for_document_ready()
    assert base.page.calls == [("load", 30_000)]


def test_readonly_search_submit_reopens_closed_overlay_before_input():
    runner = object.__new__(WebsiteSmokeReadonlyV1Runner)
    runner.viewport = "desktop"
    runner.runtime = SimpleNamespace(engine="chromium")
    runner.positive_query = "dress"
    opened = []

    class ClosedSearch:
        def is_open(self):
            return False

        def input(self):
            return SimpleNamespace(is_visible=lambda: False)

        def open_from_home(self, **kwargs):
            opened.append(kwargs)

        def submit_query(self, *_args, **_kwargs):
            return False

        def wait_predictive_ready(self):
            return None

        def predictive_product_count(self):
            return 0

        def result_count(self):
            return 3

        def current_query(self):
            return "dress"

    runner.state = {"search": ClosedSearch()}
    with case_trace() as trace:
        detail = runner._c_search02()
    assert opened == [{"case_id": "RSMOKE-SEARCH-02", "browser": "chromium"}]
    assert "result_count=3" in detail
    assert "SEARCH_SESSION_RECOVERY" in trace.recovery_reasons


def test_step_timeline_is_bounded_and_records_failed_step(monkeypatch):
    monkeypatch.setenv("MONDRESSY_US_SHOPIFY_SIGNATURE", "step-secret-value")
    with case_trace() as trace:
        for index in range(34):
            with step(f"step.{index}"):
                pass
        with pytest.raises(RuntimeError):
            with step("failing.step", value="step-secret-value"):
                raise RuntimeError("step-secret-value exploded")
    steps = trace.snapshot()
    assert len(steps) == 30
    assert steps[0]["name"] == "step.0"
    assert steps[-1]["name"] == "failing.step"
    assert steps[-1]["status"] == "FAIL"
    assert "step-secret-value" not in str(steps[-1])
