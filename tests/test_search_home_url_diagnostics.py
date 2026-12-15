"""Offline contracts for failure-only, sanitized Search URL evidence."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from scripts import validate_result_schema
import pages.search_page as search_page_module
from flows.shopping_flow import FlowError
from pages.search_page import SearchPage
from tests.website_smoke_readonly_v1_cases import WebsiteSmokeReadonlyV1Runner
from tests.website_smoke_v1_cases import WebsiteSmokeV1Runner
from utils.readonly_mutation_guard import ReadonlyMutationGuard


def _legacy_evidence(evidence):
    """Search diagnostics tests compare the pre-packet evidence contract."""
    return [
        item for item in evidence
        if item.get("type") in {"screenshot", "search_home_url_diagnostic"}
    ]


def _runner_site_config() -> dict:
    return {
        "base_url": "https://www.lavetir.com",
        "pages": {
            "product": {
                "direct_urls": ["/products/sample-one"],
                "full_samples": [
                    {"slot": 1, "url": "/products/sample-one",
                     "option_model": "color_variant_size_plugin"},
                    {"slot": 2, "url": "/products/sample-two",
                     "option_model": "color_size_plugin"},
                    {"slot": 3, "url": "/products/sample-three",
                     "option_model": "color_size_variant"},
                ],
            }
        },
    }
from utils.search_url_diagnostics import (
    DIAGNOSTIC_ATTRIBUTE,
    build_search_home_url_diagnostic,
    find_search_home_url_diagnostic,
    write_search_home_url_diagnostic,
)
from utils.result import (
    CaseResult,
    RunResult,
    ViewportResult,
    iso_now,
    write_results_json,
)


class _FakeTrigger:
    def __init__(self, visible: bool = True) -> None:
        self.visible = visible

    def is_visible(self) -> bool:
        return self.visible


class _FakeHome:
    def __init__(self, base_url: str = "https://www.lavetir.com") -> None:
        self._base_url = base_url
        self.trigger = _FakeTrigger()

    def base_url(self) -> str:
        return self._base_url

    def search_trigger(self):
        return self.trigger

    def open_search(self) -> None:
        raise AssertionError("an already-open Search session should not click")


class _FakeRecoveryHome(_FakeHome):
    def __init__(self, page, site_config: dict, _viewport: str) -> None:
        super().__init__(site_config.get("base_url", "https://www.lavetir.com"))
        self.page = page

    def open(self) -> None:
        return None


class _FakePage:
    def __init__(self, url: str) -> None:
        self.url = url
        self.evaluate_results = []
        self.after_wait_urls = []
        self.wait_count = 0
        self.context = SimpleNamespace(
            browser=SimpleNamespace(browser_type=SimpleNamespace(name="webkit"))
        )

    def title(self) -> str:
        return "Lavetir Search"

    def evaluate(self, expression: str):
        assert expression == "document.readyState"
        if self.evaluate_results:
            result = self.evaluate_results.pop(0)
            if isinstance(result, BaseException):
                raise result
            return result
        return "complete"

    def content(self) -> str:
        return "<html><body>store</body></html>"

    def wait_for_timeout(self, _timeout_ms: int) -> None:
        self.wait_count += 1
        if self.after_wait_urls:
            self.url = self.after_wait_urls.pop(0)


class _NoopExpect:
    def to_be_visible(self, **_kwargs) -> None:
        return None

    def to_be_enabled(self, **_kwargs) -> None:
        return None

    def to_be_editable(self, **_kwargs) -> None:
        return None


class _FakeInput:
    pass


def _diagnostic(
    actual_url: str,
    configured_url: str = "https://www.lavetir.com",
    *,
    page: _FakePage | None = None,
    case_id: str = "RSMOKE-SEARCH-01",
) -> dict:
    page = page or _FakePage(actual_url)
    return build_search_home_url_diagnostic(
        page=page,
        actual_url=actual_url,
        configured_url=configured_url,
        viewport="mobile",
        browser="webkit",
        case_id=case_id,
        home=_FakeHome(configured_url),
    )


def _write_complete_runner_results(
    artifact_dir: Path,
    runner_type,
    failed_case: CaseResult,
) -> tuple[Path, str]:
    suite = (
        "website_smoke_v1"
        if runner_type is WebsiteSmokeV1Runner
        else "website_smoke_readonly_v1"
    )
    case_ids = validate_result_schema.SUITE_CASE_IDS[suite]
    timestamp = iso_now()
    cases = [
        failed_case
        if case_id == failed_case.case_id
        else CaseResult(case_id, case_id, "PASS", timestamp, timestamp, 1, detail="ok")
        for case_id in case_ids
    ]
    counts = {
        "pass": sum(case.status == "PASS" for case in cases),
        "fail": sum(case.status == "FAIL" for case in cases),
        "blocked": sum(case.status == "BLOCKED" for case in cases),
        "total": len(cases),
    }
    viewport = ViewportResult(
        viewport="mobile",
        browser={"engine": "webkit", "device": "iPhone 14"},
        status="FAIL" if counts["fail"] or counts["blocked"] else "PASS",
        started_at=timestamp,
        finished_at=timestamp,
        duration_ms=1,
        summary=counts,
        pre_clean={
            "status": "PASS",
            "detail": "readonly_not_required" if suite == "website_smoke_readonly_v1" else "ok",
        },
        cleanup={
            "status": "PASS",
            "detail": "readonly_not_required" if suite == "website_smoke_readonly_v1" else "ok",
        },
        cases=cases,
    )
    result = RunResult(
        run_id="search-diagnostic-contract-test",
        site="lavetir",
        base_url="https://www.lavetir.com",
        started_at=timestamp,
        finished_at=timestamp,
        duration_ms=1,
        overall_status="FAIL" if counts["fail"] or counts["blocked"] else "PASS",
        runtime={"viewports": {"mobile": {"engine": "webkit", "device": "iPhone 14"}}},
        summary=counts,
        viewports=[viewport],
    )
    results_path = artifact_dir / "results.json"
    write_results_json(result.to_dict(), results_path)
    return results_path, suite


def test_normal_home_path_produces_no_failure_diagnostic(monkeypatch) -> None:
    page = _FakePage("https://www.lavetir.com/")
    search = SearchPage(page, {"base_url": "https://www.lavetir.com"}, "mobile")
    search.is_open = lambda: True
    search.wait_open = lambda **_kwargs: None
    search.input = lambda: _FakeInput()
    monkeypatch.setattr(search_page_module, "expect", lambda _locator: _NoopExpect())
    monkeypatch.setattr(
        search_page_module,
        "build_search_home_url_diagnostic",
        lambda **_kwargs: pytest.fail("normal Home must not collect failure evidence"),
    )

    search.ensure_search_session_open(_FakeHome(), case_id="RSMOKE-SEARCH-01")


def test_apex_and_www_mismatch_keeps_safe_actual_host() -> None:
    result = _diagnostic("https://lavetir.com/")

    assert result["actual_origin"] == "https://lavetir.com"
    assert result["configured_origin"] == "https://www.lavetir.com"
    assert result["url_mismatch_type"] == "HOST_MISMATCH"
    assert result["mismatch_components"]["host"] is True


def test_query_and_fragment_presence_are_recorded_without_values() -> None:
    raw = "https://www.lavetir.com/?email=private@example.test&token=query-secret#fragment-secret"
    result = _diagnostic(raw)
    serialized = json.dumps(result)

    assert result["query_present"] is True
    assert result["fragment_present"] is True
    assert result["url_mismatch_type"] == "QUERY_MISMATCH"
    for secret in ("private@example.test", "query-secret", "fragment-secret"):
        assert secret not in serialized


def test_non_home_path_is_identified_and_sensitive_path_value_is_filtered() -> None:
    result = _diagnostic(
        "https://www.lavetir.com/search/customer/alice@example.test"
    )

    assert result["url_mismatch_type"] == "PATH_MISMATCH"
    assert result["actual_pathname"] == "/[REDACTED]"
    assert result["path_category"] == "SEARCH"
    assert result["path_segment_count"] == 3
    assert result["pathname_redacted"] is True
    assert "alice@example.test" not in str(result)


@pytest.mark.parametrize(
    ("url", "title", "sensitive_values"),
    [
        (
            "https://www.lavetir.com/member/jane-doe",
            "Jane Doe | My Account",
            ("Jane Doe", "jane-doe"),
        ),
        (
            "https://www.lavetir.com/account/jane-doe",
            "Jane Doe | Account",
            ("Jane Doe", "jane-doe"),
        ),
        (
            "https://www.lavetir.com/member/%E5%BC%A0%E4%B8%89",
            "张三 | 我的账户",
            ("张三", "%E5%BC%A0%E4%B8%89"),
        ),
        (
            "https://www.lavetir.com/profile/%E5%B1%B1%E7%94%B0%E5%A4%AA%E9%83%8E",
            "山田太郎 | Profile",
            ("山田太郎", "%E5%B1%B1%E7%94%B0%E5%A4%AA%E9%83%8E"),
        ),
        (
            "https://www.lavetir.com/member/jane.doe%40example.test",
            "Jane Doe | Member",
            ("jane.doe", "example.test"),
        ),
        (
            "https://www.lavetir.com/products/12345678901234567890",
            "Product 12345678901234567890",
            ("12345678901234567890",),
        ),
        (
            "https://www.lavetir.com/session/synthetic-token-value-0123456789abcdef",
            "Session synthetic-token-value-0123456789abcdef",
            ("synthetic-token-value-0123456789abcdef",),
        ),
        (
            "https://www.lavetir.com/?token=query-secret#fragment-secret",
            "Jane Doe | My Account",
            ("Jane Doe", "query-secret", "fragment-secret"),
        ),
    ],
)
def test_serialized_diagnostic_drops_free_text_titles_and_nonroot_paths(
    url: str, title: str, sensitive_values: tuple[str, ...], tmp_path
) -> None:
    page = _FakePage(url)
    page.title = lambda: title
    result = _diagnostic(url, page=page)
    write_search_home_url_diagnostic(
        result, tmp_path, "mobile", "RSMOKE-SEARCH-01"
    )
    serialized = (tmp_path / "mobile" / "RSMOKE-SEARCH-01-search-home-url.json").read_text(
        encoding="utf-8"
    )
    saved = json.loads(serialized)

    assert result["title_present"] is True
    if urlsplit(url).path in {"", "/"}:
        assert result["actual_pathname"] == "/"
        assert result["pathname_redacted"] is False
    else:
        assert result["actual_pathname"] == "/[REDACTED]"
        assert result["pathname_redacted"] is True
    assert result["page_title_category"] in {
        "HOME", "SEARCH", "COLLECTION", "PRODUCT", "CHALLENGE", "ERROR", "UNKNOWN"
    }
    assert saved["actual_pathname"] == result["actual_pathname"]
    assert saved["path_is_root"] is result["path_is_root"]
    if result["path_is_root"]:
        assert saved["path_category"] == "HOME"
    else:
        assert saved["path_category"] != "HOME"
    assert saved["page_title_category"] != "HOME" or saved["path_is_root"]
    for value in sensitive_values:
        assert value not in serialized
    assert title not in serialized


@pytest.mark.parametrize(
    ("url", "category"),
    [
        ("https://www.lavetir.com/", "HOME"),
        ("https://www.lavetir.com/search", "SEARCH"),
        ("https://www.lavetir.com/collections/private-collection", "COLLECTION"),
        ("https://www.lavetir.com/products/private-product", "PRODUCT"),
        ("https://www.lavetir.com/cdn-cgi/challenge-platform", "CHALLENGE"),
        ("https://www.lavetir.com/member/jane-doe", "ACCOUNT"),
        ("https://www.lavetir.com/private/jane-doe", "UNKNOWN"),
    ],
)
def test_path_classification_retains_only_root_and_static_route_metadata(
    url: str, category: str
) -> None:
    result = _diagnostic(url)

    assert result["path_category"] == category
    if url.endswith("/"):
        assert result["actual_pathname"] == "/"
        assert result["path_is_root"] is True
        assert result["path_segment_count"] == 0
        assert result["pathname_redacted"] is False
    else:
        assert result["actual_pathname"] == "/[REDACTED]"
        assert result["path_is_root"] is False
        assert result["pathname_redacted"] is True


def test_title_is_only_written_as_a_structured_category() -> None:
    page = _FakePage("https://www.lavetir.com/challenge")
    page.title = lambda: "Cloudflare challenge for Jane Doe"

    result = _diagnostic(page.url, page=page)
    serialized = json.dumps(result)

    assert result["page_title_category"] == "CHALLENGE"
    assert result["title_present"] is True
    assert "Cloudflare challenge for Jane Doe" not in serialized
    assert "Jane Doe" not in serialized


def test_home_assertion_keeps_the_original_runtime_error_and_attaches_evidence() -> None:
    page = _FakePage("https://lavetir.com/?campaign=secret")
    search = SearchPage(page, {"base_url": "https://www.lavetir.com"}, "mobile")

    with pytest.raises(RuntimeError) as captured:
        search.ensure_search_session_open(
            _FakeHome(), case_id="RSMOKE-SEARCH-01", browser="webkit"
        )

    assert type(captured.value) is RuntimeError
    assert str(captured.value) == "Search session can only be opened from Home"
    evidence = getattr(captured.value, DIAGNOSTIC_ATTRIBUTE)
    assert evidence["case_id"] == "RSMOKE-SEARCH-01"
    assert evidence["actual_origin"] == "https://lavetir.com"
    assert evidence["query_present"] is True
    assert "campaign=secret" not in str(evidence)


def test_collector_failure_does_not_mask_original_home_assertion(monkeypatch) -> None:
    page = _FakePage("https://www.lavetir.com/search")
    search = SearchPage(page, {"base_url": "https://www.lavetir.com"}, "mobile")

    def fail_collector(**_kwargs):
        raise ValueError("synthetic-collector-secret")

    monkeypatch.setattr(search_page_module, "build_search_home_url_diagnostic", fail_collector)

    with pytest.raises(RuntimeError) as captured:
        search.ensure_search_session_open(
            _FakeHome(), case_id="WSMOKE-SEARCH-01", browser="webkit"
        )

    assert str(captured.value) == "Search session can only be opened from Home"
    evidence = getattr(captured.value, DIAGNOSTIC_ATTRIBUTE)
    assert evidence["diagnostic_collection_status"] == "FAILED"
    assert evidence["diagnostic_collection_error_type"] == "ValueError"
    assert "synthetic-collector-secret" not in str(evidence)


def test_credentials_never_enter_console_json_or_exception(monkeypatch, tmp_path, capsys) -> None:
    secret = "synthetic-lavetir-signature-secret"
    cookie_value = "synthetic-cookie-value"
    monkeypatch.setenv("LAVETIR_US_SHOPIFY_SIGNATURE", secret)
    raw_url = f"https://www.lavetir.com/private/{secret}?token={secret}#{secret}"
    page = _FakePage(raw_url)
    page.title = lambda: (
        f"Customer {secret} private@example.test Cookie={cookie_value} "
        f"Signature={secret} token={secret} phone=+1-555-123-4567"
    )
    search = SearchPage(page, {"base_url": "https://www.lavetir.com"}, "mobile")

    with pytest.raises(RuntimeError) as captured:
        search.ensure_search_session_open(
            _FakeHome(), case_id="RSMOKE-SEARCH-01", browser="webkit"
        )

    evidence = getattr(captured.value, DIAGNOSTIC_ATTRIBUTE)
    serialized = json.dumps(evidence)
    assert secret not in str(captured.value)
    assert secret not in serialized
    assert cookie_value not in serialized
    assert "private@example.test" not in serialized
    path = tmp_path / "mobile" / "RSMOKE-SEARCH-01-search-home-url.json"
    from utils.search_url_diagnostics import write_search_home_url_diagnostic

    write_search_home_url_diagnostic(evidence, tmp_path, "mobile", "RSMOKE-SEARCH-01")
    assert secret not in path.read_text(encoding="utf-8")
    assert secret not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("runner_type", "case_id", "category"),
    [
        (WebsiteSmokeV1Runner, "WSMOKE-SEARCH-01", "SEARCH_TRIGGER_FAILURE"),
        (WebsiteSmokeReadonlyV1Runner, "RSMOKE-SEARCH-01", "SEARCH_ENTRY_NOT_AVAILABLE"),
    ],
)
def test_full_and_readonly_classifications_and_results_evidence_are_preserved(
    runner_type, case_id: str, category: str, monkeypatch, tmp_path
) -> None:
    page = _FakePage("https://www.lavetir.com/search?private=query")
    runtime = SimpleNamespace(
        page=page,
        access_policy=None,
        engine="webkit",
        metadata=lambda: {"engine": "webkit", "device": "iPhone 14"},
    )
    runner = runner_type(
        runtime,
        _runner_site_config(),
        "mobile",
        artifact_dir=tmp_path,
    )
    module = (
        "tests.website_smoke_v1_cases"
        if runner_type is WebsiteSmokeV1Runner
        else "tests.website_smoke_readonly_v1_cases"
    )
    monkeypatch.setattr(f"{module}.capture_case_failure", lambda *_args: None)
    raw = RuntimeError("Search session can only be opened from Home")
    setattr(
        raw,
        DIAGNOSTIC_ATTRIBUTE,
        _diagnostic(page.url, case_id=case_id),
    )

    def fail_case():
        raise FlowError(category, str(raw)) from raw

    runner._run_case(case_id, "Search Entry", [], fail_case)
    result = runner.results[case_id]

    assert result.status == "FAIL"
    assert result.failure_classification == category
    assert "Search session can only be opened from Home" in result.detail
    assert _legacy_evidence(result.evidence) == [
        {
            "type": "search_home_url_diagnostic",
            "path": f"mobile/{case_id}-search-home-url.json",
        }
    ]
    sidecar = tmp_path / "mobile" / f"{case_id}-search-home-url.json"
    assert json.loads(sidecar.read_text(encoding="utf-8"))["case_id"] == case_id
    assert "private=query" not in sidecar.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("runner_type", "case_id", "category", "module_name"),
    [
        (
            WebsiteSmokeV1Runner,
            "WSMOKE-SEARCH-01",
            "SEARCH_TRIGGER_FAILURE",
            "tests.website_smoke_v1_cases",
        ),
        (
            WebsiteSmokeReadonlyV1Runner,
            "RSMOKE-SEARCH-01",
            "SEARCH_ENTRY_NOT_AVAILABLE",
            "tests.website_smoke_readonly_v1_cases",
        ),
    ],
)
@pytest.mark.parametrize(
    ("screenshot_ok", "sidecar_ok", "expected_types", "expected_errors"),
    [
        (True, True, ["screenshot", "search_home_url_diagnostic"], None),
        (
            True,
            False,
            ["screenshot"],
            "URL_DIAGNOSTIC_SIDECAR_WRITE_FAILED:OSError",
        ),
        (
            False,
            True,
            ["search_home_url_diagnostic"],
            "SCREENSHOT_CAPTURE_FAILED",
        ),
        (
            False,
            False,
            [],
            "SCREENSHOT_CAPTURE_FAILED; URL_DIAGNOSTIC_SIDECAR_WRITE_FAILED:OSError",
        ),
    ],
)
def test_full_and_readonly_keep_independent_evidence_capture_errors_in_results_json(
    runner_type,
    case_id: str,
    category: str,
    module_name: str,
    screenshot_ok: bool,
    sidecar_ok: bool,
    expected_types: list[str],
    expected_errors: str | None,
    monkeypatch,
    tmp_path,
    capsys,
) -> None:
    page = _FakePage("https://www.lavetir.com/search?private=query")
    runtime = SimpleNamespace(
        page=page,
        access_policy=None,
        engine="webkit",
        metadata=lambda: {"engine": "webkit", "device": "iPhone 14"},
    )
    runner = runner_type(
        runtime,
        _runner_site_config(),
        "mobile",
        artifact_dir=tmp_path,
    )
    screenshot_path = f"mobile/{case_id}-failure.png"

    def capture_screenshot(*_args):
        if not screenshot_ok:
            return None
        screenshot = tmp_path / screenshot_path
        screenshot.parent.mkdir(parents=True, exist_ok=True)
        screenshot.write_bytes(b"test screenshot")
        return screenshot_path

    monkeypatch.setattr(f"{module_name}.capture_case_failure", capture_screenshot)
    if not sidecar_ok:
        def fail_sidecar(*_args, **_kwargs):
            raise OSError("sidecar-private-secret")

        monkeypatch.setattr(f"{module_name}.write_search_home_url_diagnostic", fail_sidecar)

    raw = RuntimeError("Search session can only be opened from Home")
    setattr(raw, DIAGNOSTIC_ATTRIBUTE, _diagnostic(page.url, case_id=case_id))

    def fail_case():
        raise FlowError(category, str(raw)) from raw

    runner._run_case(case_id, "Search Entry", [], fail_case)
    result = runner.results[case_id]
    assert result.status == "FAIL"
    assert result.failure_classification == category
    assert [item["type"] for item in _legacy_evidence(result.evidence)] == expected_types
    if screenshot_ok:
        assert (tmp_path / screenshot_path).is_file()
    if sidecar_ok:
        sidecar = tmp_path / "mobile" / f"{case_id}-search-home-url.json"
        assert json.loads(sidecar.read_text(encoding="utf-8"))["case_id"] == case_id

    results_path, suite = _write_complete_runner_results(tmp_path, runner_type, result)
    serialized = results_path.read_text(encoding="utf-8")
    saved_run = json.loads(serialized)
    saved_case = next(
        case
        for case in saved_run["viewports"][0]["cases"]
        if case["case_id"] == case_id
    )
    assert saved_case["status"] == "FAIL"
    assert saved_case["failure_classification"] == category
    assert saved_case["evidence_capture_error"] == expected_errors
    assert "sidecar-private-secret" not in serialized
    assert "sidecar-private-secret" not in capsys.readouterr().out
    assert validate_result_schema.validate_json(tmp_path, suite)


def _home_assertion_error(actual_url: str, case_id: str) -> RuntimeError:
    error = RuntimeError("Search session can only be opened from Home")
    setattr(error, DIAGNOSTIC_ATTRIBUTE, _diagnostic(actual_url, case_id=case_id))
    return error


def _make_recovery_search(
    monkeypatch, clock_values: list[float], page: _FakePage | None = None
):
    page = page or _FakePage("https://www.lavetir.com/")
    search = SearchPage(page, {"base_url": "https://www.lavetir.com"}, "mobile")
    monkeypatch.setattr(search_page_module, "HomePage", _FakeRecoveryHome)
    values = iter(clock_values)
    monkeypatch.setattr(search_page_module.time, "monotonic", lambda: next(values))
    return search


def test_reopen_session_attaches_latest_url_diagnostic_to_original_timeout(monkeypatch) -> None:
    case_id = "RSMOKE-SEARCH-02"
    first = _home_assertion_error(
        "https://lavetir.com/search?token=first-private-value", case_id
    )
    latest = _home_assertion_error(
        "https://redirect.example.test/?token=latest-private-value", case_id
    )
    attempts = iter((first, latest))
    search = _make_recovery_search(monkeypatch, [0.0, 0.0, 0.0, 11.0])

    def fail_reopen(*_args, **_kwargs):
        error = next(attempts)
        raise error

    search.ensure_search_session_open = fail_reopen
    with pytest.raises(TimeoutError) as captured:
        search._reopen_session(case_id=case_id, browser="webkit")

    assert str(captured.value) == "session reopen failed: page not stable"
    evidence = find_search_home_url_diagnostic(captured.value)
    assert evidence is not None
    assert evidence["actual_origin"] == "https://redirect.example.test"
    context = evidence["recovery_context"]
    assert context["url_mismatch_observed"] is True
    assert context["observation_timestamp"] == evidence["timestamp"]
    assert context["observation_stage"] == "ENSURE_SEARCH_SESSION_OPEN_URL_ASSERTION"
    assert context["observation_attempt"] == 2
    assert context["final_error_category"] == "TIMEOUT_ERROR"
    assert context["root_cause_confirmed"] is False
    assert (
        context["last_relevant_url_diagnostic"]["actual_origin"]
        == "https://redirect.example.test"
    )
    serialized = json.dumps(evidence)
    assert "first-private-value" not in serialized
    assert "latest-private-value" not in serialized


def test_reopen_session_success_after_transient_url_assertion_has_no_failure_evidence(
    monkeypatch,
) -> None:
    case_id = "RSMOKE-SEARCH-02"
    attempts = iter((_home_assertion_error("https://lavetir.com/", case_id), None))
    search = _make_recovery_search(monkeypatch, [0.0, 0.0, 0.0, 11.0])
    calls = 0

    def recover(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        error = next(attempts)
        if error is not None:
            raise error

    search.ensure_search_session_open = recover

    search._reopen_session(case_id=case_id, browser="webkit")

    assert calls == 2
    assert find_search_home_url_diagnostic(None) is None
    assert not hasattr(search, DIAGNOSTIC_ATTRIBUTE)


def test_reopen_session_preserves_url_observation_after_unrelated_error(
    monkeypatch,
) -> None:
    case_id = "RSMOKE-SEARCH-02"
    attempts = iter(
        (
            _home_assertion_error("https://lavetir.com/", case_id),
            ValueError("unrelated-private-secret"),
        )
    )
    search = _make_recovery_search(monkeypatch, [0.0, 0.0, 0.0, 11.0])

    def fail_reopen(*_args, **_kwargs):
        raise next(attempts)

    search.ensure_search_session_open = fail_reopen
    with pytest.raises(TimeoutError) as captured:
        search._reopen_session(case_id=case_id, browser="webkit")

    assert str(captured.value) == "session reopen failed: page not stable"
    evidence = find_search_home_url_diagnostic(captured.value)
    assert evidence is not None
    assert evidence["path_is_root"] is True
    context = evidence["recovery_context"]
    assert context["url_mismatch_observed"] is True
    assert context["final_error_category"] == "TIMEOUT_ERROR"
    assert context["root_cause_confirmed"] is False
    assert "unrelated-private-secret" not in str(captured.value)
    assert search.page.wait_count == 2


def test_reopen_session_without_url_assertion_does_not_create_url_diagnostic(
    monkeypatch,
) -> None:
    search = _make_recovery_search(monkeypatch, [0.0, 0.0, 11.0])

    def fail_with_unrelated_error(*_args, **_kwargs):
        raise ValueError("private navigation token")

    search.ensure_search_session_open = fail_with_unrelated_error
    with pytest.raises(TimeoutError) as captured:
        search._reopen_session(case_id="RSMOKE-SEARCH-02", browser="webkit")

    assert str(captured.value) == "session reopen failed: page not stable"
    assert find_search_home_url_diagnostic(captured.value) is None
    assert not hasattr(captured.value, DIAGNOSTIC_ATTRIBUTE)
    assert "private navigation token" not in str(captured.value)


def test_second_recovery_lifecycle_does_not_inherit_prior_url_diagnostic(
    monkeypatch,
) -> None:
    case_id = "RSMOKE-SEARCH-02"
    attempts = iter(
        (
            _home_assertion_error("https://lavetir.com/?token=first-secret", case_id),
            ValueError("private second-attempt secret"),
            ValueError("private next-lifecycle secret"),
        )
    )
    search = _make_recovery_search(
        monkeypatch, [0.0, 0.0, 0.0, 11.0, 0.0, 0.0, 11.0]
    )

    def fail_reopen(*_args, **_kwargs):
        raise next(attempts)

    search.ensure_search_session_open = fail_reopen
    with pytest.raises(TimeoutError) as first:
        search._reopen_session(case_id=case_id, browser="webkit")
    assert find_search_home_url_diagnostic(first.value) is not None

    with pytest.raises(TimeoutError) as second:
        search._reopen_session(case_id=case_id, browser="webkit")
    assert str(second.value) == "session reopen failed: page not stable"
    assert find_search_home_url_diagnostic(second.value) is None
    assert "first-secret" not in str(second.value)
    assert "private second-attempt secret" not in str(second.value)


@pytest.mark.parametrize(
    ("runner_type", "case_id", "category", "module_name"),
    [
        (
            WebsiteSmokeV1Runner,
            "WSMOKE-SEARCH-02",
            "SEARCH_SUBMIT_FAILURE",
            "tests.website_smoke_v1_cases",
        ),
        (
            WebsiteSmokeReadonlyV1Runner,
            "RSMOKE-SEARCH-02",
            "SEARCH_SUBMIT_FAILURE",
            "tests.website_smoke_readonly_v1_cases",
        ),
    ],
)
def test_recovery_diagnostic_reaches_full_results_and_schema_validator(
    runner_type,
    case_id: str,
    category: str,
    module_name: str,
    monkeypatch,
    tmp_path,
    capsys,
) -> None:
    page = _FakePage(
        "https://lavetir.com/member/jane-doe?token=query-secret#fragment-secret"
    )
    page.title = lambda: "Jane Doe | My Account"
    page.evaluate_results = [
        "complete",
        "complete",
        ValueError("private navigation token"),
    ]
    search = _make_recovery_search(
        monkeypatch, [0.0, 0.0, 0.0, 11.0], page=page
    )

    with pytest.raises(TimeoutError) as captured:
        search._reopen_session(case_id=case_id, browser="webkit")

    assert str(captured.value) == "session reopen failed: page not stable"
    recovered = find_search_home_url_diagnostic(captured.value)
    assert recovered is not None
    assert recovered["path_category"] == "ACCOUNT"
    assert recovered["recovery_context"]["root_cause_confirmed"] is False
    assert recovered["recovery_context"]["final_error_category"] == "TIMEOUT_ERROR"
    assert page.wait_count == 2

    runtime = SimpleNamespace(
        page=page,
        access_policy=None,
        engine="webkit",
        metadata=lambda: {"engine": "webkit", "device": "iPhone 14"},
    )
    runner = runner_type(
        runtime,
        _runner_site_config(),
        "mobile",
        artifact_dir=tmp_path,
    )
    screenshot_path = f"mobile/{case_id}-failure.png"

    def capture_screenshot(*_args):
        screenshot = tmp_path / screenshot_path
        screenshot.parent.mkdir(parents=True, exist_ok=True)
        screenshot.write_bytes(b"synthetic screenshot")
        return screenshot_path

    monkeypatch.setattr(f"{module_name}.capture_case_failure", capture_screenshot)

    def fail_case():
        raise FlowError(category, str(captured.value)) from captured.value

    runner._run_case(case_id, "Search Results", [], fail_case)
    case_result = runner.results[case_id]
    assert case_result.status == "FAIL"
    assert case_result.failure_classification == category
    assert [item["type"] for item in _legacy_evidence(case_result.evidence)] == [
        "screenshot",
        "search_home_url_diagnostic",
    ]
    assert case_result.evidence_capture_error is None

    results_path, suite = _write_complete_runner_results(
        tmp_path, runner_type, case_result
    )
    sidecar_path = tmp_path / "mobile" / f"{case_id}-search-home-url.json"
    sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    saved_case = next(
        case
        for case in json.loads(results_path.read_text(encoding="utf-8"))["viewports"][0]["cases"]
        if case["case_id"] == case_id
    )
    assert validate_result_schema.validate_json(tmp_path, suite)
    assert saved_case["failure_classification"] == category
    assert sidecar["actual_pathname"] == "/[REDACTED]"
    assert sidecar["path_category"] == "ACCOUNT"
    assert sidecar["page_title_category"] != "HOME"
    context = sidecar["recovery_context"]
    assert context["url_mismatch_observed"] is True
    assert context["observation_timestamp"] == sidecar["timestamp"]
    assert context["observation_stage"] == "ENSURE_SEARCH_SESSION_OPEN_URL_ASSERTION"
    assert context["final_error_category"] == "TIMEOUT_ERROR"
    assert context["root_cause_confirmed"] is False
    serialized = results_path.read_text(encoding="utf-8") + sidecar_path.read_text(
        encoding="utf-8"
    )
    for sensitive in (
        "jane-doe",
        "query-secret",
        "fragment-secret",
        "Jane Doe",
        "private navigation token",
    ):
        assert sensitive not in serialized
    assert "private navigation token" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("runner_type", "case_id", "category", "module_name"),
    [
        (
            WebsiteSmokeV1Runner,
            "WSMOKE-SEARCH-02",
            "SEARCH_SUBMIT_FAILURE",
            "tests.website_smoke_v1_cases",
        ),
        (
            WebsiteSmokeReadonlyV1Runner,
            "RSMOKE-SEARCH-02",
            "SEARCH_SUBMIT_FAILURE",
            "tests.website_smoke_readonly_v1_cases",
        ),
    ],
)
def test_full_and_readonly_preserve_submit_classification_for_diagnostic_timeout(
    runner_type,
    case_id: str,
    category: str,
    module_name: str,
    monkeypatch,
    tmp_path,
) -> None:
    page = _FakePage("https://www.lavetir.com/")
    runtime = SimpleNamespace(
        page=page,
        access_policy=None,
        engine="webkit",
        metadata=lambda: {"engine": "webkit", "device": "iPhone 14"},
    )
    runner = runner_type(
        runtime,
        _runner_site_config(),
        "mobile",
        artifact_dir=tmp_path,
    )
    monkeypatch.setattr(f"{module_name}.capture_case_failure", lambda *_args: None)
    error = TimeoutError("session reopen failed: page not stable")
    setattr(
        error,
        DIAGNOSTIC_ATTRIBUTE,
        _diagnostic("https://lavetir.com/?token=private-timeout-value", case_id=case_id),
    )

    def fail_case():
        raise FlowError(category, str(error)) from error

    runner._run_case(case_id, "Search Results", [], fail_case)
    result = runner.results[case_id]

    assert result.status == "FAIL"
    assert result.failure_classification == category
    assert "session reopen failed: page not stable" in result.detail
    assert any(item["type"] == "search_home_url_diagnostic" for item in result.evidence)


def test_readonly_mutation_guard_still_blocks_cart_mutation() -> None:
    class _Route:
        request = SimpleNamespace(
            url="https://www.lavetir.com/cart/add.js?token=private",
            method="POST",
        )
        calls: list[str] = []

        def abort(self) -> None:
            self.calls.append("abort")

        def fallback(self) -> None:
            self.calls.append("fallback")

    guard = ReadonlyMutationGuard()
    route = _Route()
    guard._handle_route(route)

    assert route.calls == ["abort"]
    assert guard.violation_count() == 1
    assert guard.violations()[0]["path"] == "/cart/add.js"
