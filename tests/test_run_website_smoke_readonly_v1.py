"""Offline tests for Readonly Case/CLI integration."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import scripts.run_website_smoke_readonly_v1 as cli
from tests.website_smoke_readonly_v1_cases import (
    READONLY_CASE_IDS,
    WebsiteSmokeReadonlyV1Runner,
)
from utils.readonly_mutation_guard import ReadonlyMutationGuard
from utils.result import CaseResult, iso_now


CLI_FILE = Path(__file__).resolve().parent.parent / "scripts" / "run_website_smoke_readonly_v1.py"


class _FakeRoute:
    def __init__(self, url: str, method: str) -> None:
        self.request = SimpleNamespace(url=url, method=method)
        self.aborted = False

    def abort(self) -> None:
        self.aborted = True


def _site_config() -> dict:
    return {
        "base_url": "https://mondressy.com",
        "pages": {
            "product": {
                "direct_urls": ["/products/sample-one"]
            }
        },
    }


def _pass_results():
    now = iso_now()
    return [
        CaseResult(case_id, case_id, "PASS", now, now, 1)
        for case_id in READONLY_CASE_IDS
    ]


def test_runner_keeps_runtime_context_for_finalization() -> None:
    context = SimpleNamespace(route=lambda *_args: None, unroute=lambda *_args: None)
    runner = WebsiteSmokeReadonlyV1Runner(
        SimpleNamespace(page=object(), context=context),
        _site_config(),
        "desktop",
        mutation_guard=ReadonlyMutationGuard(),
    )

    assert runner._context is context


def test_case_pass_is_overridden_by_mutation_violation() -> None:
    guard = ReadonlyMutationGuard()
    runner = WebsiteSmokeReadonlyV1Runner(
        SimpleNamespace(page=object()),
        _site_config(),
        "desktop",
        mutation_guard=guard,
    )
    runner._journey = "browse"

    def business_case():
        route = _FakeRoute("https://mondressy.com/cart/add.js", "POST")
        guard._handle_route(route)
        assert route.aborted
        return "business PASS"

    runner._run_case(
        "RSMOKE-PDP-02",
        "Add To Cart Available",
        [],
        business_case,
    )

    result = runner.results["RSMOKE-PDP-02"]
    assert result.status == "FAIL"
    assert result.failure_classification == "READONLY_MUTATION_VIOLATION"
    assert result.detail == "blocked cart mutation: POST /cart/add.js"
    assert len(runner._cases) == 11
    assert guard.violations()[0]["case_id"] == "RSMOKE-PDP-02"


def test_readonly_cli_has_no_direct_cart_or_checkout_calls() -> None:
    source = CLI_FILE.read_text(encoding="utf-8")
    tree = ast.parse(source)
    calls = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert not {
        "add_to_cart",
        "pre_clean_cart",
        "cleanup_cart",
        "cart_state_quantity",
        "remove_and_wait_empty",
    }.intersection(calls)
    assert "CheckoutPage" not in source


class _EmptyGuard:
    def violations(self):
        return []

    def out_of_scope_violations(self):
        return []


class _FakeRunner:
    mutation_guard = _EmptyGuard()


class _OutOfScopeGuard(_EmptyGuard):
    def violations(self):
        return [
            {
                "method": "POST",
                "path": "/cart/add.js",
                "case_id": None,
                "journey": "runtime",
                "viewport": "desktop",
            }
        ]

    def out_of_scope_violations(self):
        return self.violations()


def test_fatal_viewport_preserves_executed_cases_and_guard_evidence(monkeypatch, tmp_path):
    from scripts.validate_result_schema import validate_json

    context = SimpleNamespace(route=lambda *_args: None, unroute=lambda *_args: None)
    runtime = SimpleNamespace(context=context, site_config={"base_url": "https://mondressy.com"},
                              site_name="mondressy", metadata=lambda: {})

    class FailingRunner:
        def __init__(self, _runtime, _site, _viewport, *, artifact_dir, mutation_guard):
            self.mutation_guard = mutation_guard
            self.results = {}

        def run_all(self):
            case = _pass_results()[0]
            self.results[case.case_id] = case
            self.mutation_guard.set_scope("desktop", "direct", case.case_id)
            self.mutation_guard._handle_route(_FakeRoute("https://mondressy.com/cart/add.js", "POST"))
            raise RuntimeError("synthetic fatal")

    monkeypatch.setattr(cli, "ARTIFACT_ROOT", tmp_path)
    monkeypatch.setattr(cli, "make_run_id", lambda: "readonly-fatal")
    monkeypatch.setattr(cli, "load_settings", lambda: {"default_site": "mondressy"})
    monkeypatch.setattr(cli, "validate_site_config", lambda *_args, **_kwargs: runtime.site_config)
    monkeypatch.setattr(cli, "create_browser", lambda *_args, **_kwargs: runtime)
    monkeypatch.setattr(cli, "close_browser", lambda _runtime: None)
    monkeypatch.setattr(cli, "WebsiteSmokeReadonlyV1Runner", FailingRunner)

    assert cli.main(["--site", "mondressy", "--viewport", "desktop"]) == 1
    root = tmp_path / "mondressy" / "readonly-fatal"
    payload = json.loads((root / "results.json").read_text(encoding="utf-8"))
    viewport = payload["viewports"][0]
    assert viewport["partial"] is True and viewport["status"] == "FAIL"
    assert [case["case_id"] for case in viewport["cases"]] == [READONLY_CASE_IDS[0]]
    assert viewport["readonly_mutation_violations"] == [
        {"method": "POST", "path": "/cart/add.js", "case_id": READONLY_CASE_IDS[0]}]
    summary = json.loads((root / "summary.json").read_text(encoding="utf-8"))
    assert summary["viewports"][0]["readonly_mutation_violations"] == viewport["readonly_mutation_violations"]
    html = (root / "summary.html").read_text(encoding="utf-8")
    assert "/cart/add.js" in html and "READONLY_MUTATION_VIOLATION" in html
    assert validate_json(root, "website_smoke_readonly_v1")


def test_missing_guard_is_not_treated_as_no_violations():
    with pytest.raises(RuntimeError, match="READONLY_GUARD_UNAVAILABLE"):
        cli._guard_violations(SimpleNamespace(mutation_guard=None))


@pytest.mark.parametrize(
    ("requested", "expected_viewports", "expected_total"),
    [
        ("desktop", ["desktop"], 11),
        ("mobile", ["mobile"], 11),
        ("both", ["desktop", "mobile"], 22),
    ],
)
def test_cli_offline_viewport_contract(
    monkeypatch,
    tmp_path,
    requested,
    expected_viewports,
    expected_total,
) -> None:
    artifact_root = tmp_path / "artifacts" / "website-smoke-readonly-v1"
    calls = []

    monkeypatch.setattr(cli, "ARTIFACT_ROOT", artifact_root)
    monkeypatch.setattr(cli, "make_run_id", lambda: "offline")
    monkeypatch.setattr(cli, "load_settings", lambda: {"default_site": "mondressy"})
    monkeypatch.setattr(
        cli,
        "validate_site_config",
        lambda _site, **_kwargs: {"base_url": "https://mondressy.com"},
    )
    monkeypatch.setattr(cli, "resolve_url", lambda value, _field: value)

    def fake_run_viewport(viewport, artifact_dir, *, site_name=None):
        calls.append((viewport, artifact_dir, site_name))
        return _pass_results(), _FakeRunner(), {"viewport": viewport}

    monkeypatch.setattr(cli, "run_viewport", fake_run_viewport)

    assert cli.main(["--viewport", requested]) == 0
    assert [viewport for viewport, _artifact_dir, _site_name in calls] == expected_viewports
    assert all(site_name == "mondressy" for _viewport, _artifact_dir, site_name in calls)

    result_path = artifact_root / "mondressy" / "offline" / "results.json"
    assert (result_path.parent / "junit.xml").is_file()
    assert (result_path.parent / "alert.txt").is_file()
    alert_text = (result_path.parent / "alert.txt").read_text(encoding="utf-8")
    assert "Result: PASS" in alert_text and "Severity: OK" in alert_text
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    assert payload["overall_status"] == "PASS"
    assert payload["summary"]["total"] == expected_total
    assert [item["viewport"] for item in payload["viewports"]] == expected_viewports
    assert all(item["summary"]["total"] == 11 for item in payload["viewports"])
    assert all(item["pre_clean"]["detail"] == "readonly_not_required" for item in payload["viewports"])
    assert all(item["cleanup"]["detail"] == "readonly_not_required" for item in payload["viewports"])


def test_cli_result_write_failure_is_nonzero(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(cli, "ARTIFACT_ROOT", tmp_path / "artifacts")
    monkeypatch.setattr(cli, "make_run_id", lambda: "write-failure")
    monkeypatch.setattr(cli, "load_settings", lambda: {"default_site": "mondressy"})
    monkeypatch.setattr(
        cli,
        "validate_site_config",
        lambda _site, **_kwargs: {"base_url": "https://mondressy.com"},
    )
    monkeypatch.setattr(cli, "resolve_url", lambda value, _field: value)
    monkeypatch.setattr(
        cli,
        "run_viewport",
        lambda _viewport, _artifact_dir, **_kwargs: (_pass_results(), _FakeRunner(), {}),
    )

    def fail_write(*_args, **_kwargs):
        raise cli.ResultWriteError("offline write failure")

    monkeypatch.setattr(cli, "write_run_json", fail_write)

    assert cli.main(["--viewport", "desktop"]) == 1


def test_cli_out_of_scope_mutation_is_run_fatal(monkeypatch, tmp_path) -> None:
    artifact_root = tmp_path / "artifacts" / "website-smoke-readonly-v1"
    monkeypatch.setattr(cli, "ARTIFACT_ROOT", artifact_root)
    monkeypatch.setattr(cli, "make_run_id", lambda: "outside-scope")
    monkeypatch.setattr(cli, "load_settings", lambda: {"default_site": "mondressy"})
    monkeypatch.setattr(
        cli,
        "validate_site_config",
        lambda _site, **_kwargs: {"base_url": "https://mondressy.com"},
    )
    monkeypatch.setattr(cli, "resolve_url", lambda value, _field: value)
    monkeypatch.setattr(
        cli,
        "run_viewport",
        lambda _viewport, _artifact_dir, **_kwargs: (
            _pass_results(),
            SimpleNamespace(mutation_guard=_OutOfScopeGuard()),
            {},
        ),
    )

    assert cli.main(["--viewport", "desktop"]) == 1
    payload = json.loads(
        (artifact_root / "mondressy" / "outside-scope" / "results.json").read_text(
            encoding="utf-8"
        )
    )
    assert payload["overall_status"] == "FAIL"
    assert payload["fatal_error"]["classification"] == "READONLY_MUTATION_VIOLATION"
    assert "POST /cart/add.js" in payload["fatal_error"]["message"]


def test_cli_explicit_site_overrides_default_site(monkeypatch, tmp_path) -> None:
    artifact_root = tmp_path / "artifacts" / "website-smoke-readonly-v1"
    loaded_sites = []
    runtime_sites = []

    monkeypatch.setattr(cli, "ARTIFACT_ROOT", artifact_root)
    monkeypatch.setattr(cli, "make_run_id", lambda: "explicit-site")
    monkeypatch.setattr(cli, "load_settings", lambda: {"default_site": "settings-site"})

    def fake_validate_site_config(site_name, **_kwargs):
        loaded_sites.append(site_name)
        return {"base_url": "https://mondressy.com"}

    monkeypatch.setattr(cli, "validate_site_config", fake_validate_site_config)
    monkeypatch.setattr(cli, "resolve_url", lambda value, _field: value)

    def fake_run_viewport(_viewport, _artifact_dir, *, site_name=None):
        runtime_sites.append(site_name)
        return _pass_results(), _FakeRunner(), {}

    monkeypatch.setattr(cli, "run_viewport", fake_run_viewport)

    assert cli.main(["--site", "mondressy", "--viewport", "desktop"]) == 0
    assert loaded_sites == ["mondressy"]
    assert runtime_sites == ["mondressy"]


def test_cli_same_run_id_is_isolated_by_site(monkeypatch, tmp_path) -> None:
    artifact_root = tmp_path / "artifacts" / "website-smoke-readonly-v1"
    monkeypatch.setattr(cli, "ARTIFACT_ROOT", artifact_root)
    monkeypatch.setattr(cli, "make_run_id", lambda: "shared-run")
    monkeypatch.setattr(cli, "load_settings", lambda: {"default_site": "mondressy"})
    monkeypatch.setattr(
        cli,
        "validate_site_config",
        lambda site, **_kwargs: {"base_url": f"https://{site}.example.test"},
    )
    monkeypatch.setattr(cli, "resolve_url", lambda value, _field: value)
    monkeypatch.setattr(
        cli,
        "run_viewport",
        lambda _viewport, _artifact_dir, **_kwargs: (_pass_results(), _FakeRunner(), {}),
    )

    assert cli.main(["--site", "mondressy", "--viewport", "desktop"]) == 0
    assert cli.main(["--site", "shirees", "--viewport", "desktop"]) == 0

    mondressy_result = artifact_root / "mondressy" / "shared-run" / "results.json"
    shirees_result = artifact_root / "shirees" / "shared-run" / "results.json"
    assert mondressy_result.exists()
    assert shirees_result.exists()
    assert json.loads(mondressy_result.read_text(encoding="utf-8"))["site"] == "mondressy"
    assert json.loads(shirees_result.read_text(encoding="utf-8"))["site"] == "shirees"


def test_cli_rejects_invalid_site_before_creating_artifacts(monkeypatch, tmp_path) -> None:
    artifact_root = tmp_path / "artifacts" / "website-smoke-readonly-v1"
    monkeypatch.setattr(cli, "ARTIFACT_ROOT", artifact_root)
    monkeypatch.setattr(cli, "make_run_id", lambda: "unsafe-run")
    monkeypatch.setattr(cli, "load_settings", lambda: {"default_site": "mondressy"})

    assert cli.main(["--site", "../lavetir", "--viewport", "desktop"]) == 2
    assert not artifact_root.exists()
