"""Offline SampleResolver candidate-pool and health-fallback tests."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from flows.shopping_flow import FlowError
from pages.product_page import PurchaseAreaReadinessError
from tests import website_smoke_v1_cases as smoke_cases
from tests.website_smoke_v1_cases import WebsiteSmokeV1Runner
from utils.sample_resolver import (
    SampleHealthError,
    SamplePlan,
    SampleResolver,
    parse_full_sample_plans,
)


def _config(*, with_candidates: bool = True) -> dict:
    first = {
        "slot": 1,
        "url": "/products/primary?private=secret",
        "option_model": "color_variant_size_plugin",
    }
    if with_candidates:
        first["candidates"] = [
            {"url": "/products/fallback-a?private=secret"},
            {"url": "/products/fallback-b"},
        ]
    return {
        "base_url": "https://example.test",
        "pages": {
            "product": {
                "full_samples": [
                    first,
                    {
                        "slot": 3,
                        "url": "/products/third",
                        "option_model": "color_size_variant",
                    },
                ],
            },
            "search": {"smoke_query": "dress"},
        },
    }


def test_parse_candidate_plans_preserves_order_and_profiles() -> None:
    config = _config()
    config["pages"]["product"]["option_profiles"] = {
        "fallback_profile": {"color_selector": ".fallback"}
    }
    config["pages"]["product"]["full_samples"][0]["option_profile"] = "primary_profile"
    config["pages"]["product"]["option_profiles"]["primary_profile"] = {"color_selector": ".primary"}
    config["pages"]["product"]["full_samples"][0]["candidates"][0]["option_profile"] = "fallback_profile"

    plans = parse_full_sample_plans(config)

    assert [plan.slot for plan in plans] == [1, 3]
    first = plans[0]
    assert first.option_model == "color_variant_size_plugin"
    assert [candidate.url for candidate in first.candidates] == [
        "/products/primary?private=secret",
        "/products/fallback-a?private=secret",
        "/products/fallback-b",
    ]
    assert first.candidates[0].option_profile_name == "primary_profile"
    assert first.candidates[0].option_profile == {"color_selector": ".primary"}
    assert first.candidates[1].option_profile_name == "fallback_profile"
    assert first.candidates[2].option_profile_name == "primary_profile"


def test_sample_resolver_tries_health_failures_only_and_keeps_metadata_query_free() -> None:
    plan = parse_full_sample_plans(_config())[0]
    attempted = []

    def probe(_plan, candidate, index, count):
        attempted.append((candidate.url, index, count))
        if index == 0:
            raise SampleHealthError("NO_PURCHASABLE_VARIANT", "private query value")
        return {"selected_variant": {"color": "Blue", "size": "M"}}

    resolved = SampleResolver().resolve(plan, probe)

    assert attempted == [
        ("/products/primary?private=secret", 0, 3),
        ("/products/fallback-a?private=secret", 1, 3),
    ]
    assert resolved.candidate_index == 1
    assert resolved.fallback_used is True
    assert resolved.url.startswith("/products/fallback-a")
    metadata = resolved.to_metadata()
    assert metadata["candidate_index"] == 2
    assert metadata["candidate_count"] == 3
    assert metadata["url_path"] == "/products/fallback-a"
    assert metadata["fallbacks"][0]["reason"] == "NO_PURCHASABLE_VARIANT"
    assert "private" not in str(metadata)


class _FakePage:
    url = "https://example.test/"

    def content(self):
        return ""

    def title(self):
        return ""


class _FakeProductPage:
    opened: list[str] = []
    fail_validation: set[str] = set()
    fail_model: set[str] = set()
    no_purchasable: set[str] = set()
    raise_open: set[str] = set()

    def __init__(self, page, site_config=None, viewport="desktop", option_profile=None):
        self.page = page
        self.site_config = site_config
        self.viewport = viewport
        self.option_profile = option_profile or {}

    def open_url(self, url):
        self.opened.append(url)
        if any(marker in url for marker in self.raise_open):
            raise RuntimeError("synthetic network failure")
        self.page.url = "https://example.test" + url.split("?", 1)[0]

    def validate_purchase_area(self, phase="pre_selection"):
        path = self.page.url.replace("https://example.test", "")
        if any(marker in path for marker in self.fail_validation):
            raise PurchaseAreaReadinessError(
                "phase=pre_selection failing_conditions=purchase_area_attached"
            )
        return {
            "title": "Synthetic Dress",
            "price": "$10.00",
            "colors": 2,
            "sizes": 1,
        }

    def verify_option_model(self, declared):
        path = self.page.url.replace("https://example.test", "")
        if any(marker in path for marker in self.fail_model):
            return {
                "declared": declared,
                "detected": "color_size_variant",
                "confidence": "HIGH",
                "status": "MISMATCH",
                "color_axis": "variant",
                "size_axis": "variant",
                "evidence": [],
            }
        return {
            "declared": declared,
            "detected": declared,
            "confidence": "HIGH",
            "status": "MATCH",
            "color_axis": "variant",
            "size_axis": "plugin",
            "evidence": [],
        }

    def select_purchasable_variant(self):
        from pages.product_page import NoPurchasableVariantError

        path = self.page.url.replace("https://example.test", "")
        if any(marker in path for marker in self.no_purchasable):
            raise NoPurchasableVariantError(
                "NO_PURCHASABLE_VARIANT colors_considered=1 sizes_considered=1 attempts=1"
            )
        return ("Blue", "M")


def _runner(monkeypatch) -> WebsiteSmokeV1Runner:
    _FakeProductPage.opened = []
    _FakeProductPage.fail_validation = set()
    _FakeProductPage.fail_model = set()
    _FakeProductPage.no_purchasable = set()
    _FakeProductPage.raise_open = set()
    monkeypatch.setattr(smoke_cases, "ProductPage", _FakeProductPage)
    page = _FakePage()
    runtime = SimpleNamespace(page=page, context=None, access_policy=None, diagnostics=None)
    runner = WebsiteSmokeV1Runner(runtime, _config(), "desktop")
    runner._stored_title = lambda _prod, fallback: fallback
    runner.flow.capture_pdp_state = lambda **kwargs: runner.flow.state.update(
        pdp_title=kwargs.get("title"), pdp_url=page.url
    )
    return runner


def test_direct01_uses_fallback_candidate_and_records_metadata(monkeypatch) -> None:
    runner = _runner(monkeypatch)
    _FakeProductPage.fail_validation = {"primary"}

    detail = runner._c_direct01(1)

    assert _FakeProductPage.opened == [
        "/products/primary?private=secret",
        "/products/fallback-a?private=secret",
    ]
    assert "sample_candidate=2/3" in detail
    assert "fallback_used=true" in detail
    assert "fallback_reasons=SAMPLE_PURCHASE_AREA_UNAVAILABLE" in detail
    assert "option_model_check=MATCH" in detail
    resolved = runner.state["direct_1_resolved"]
    assert resolved.url.startswith("/products/fallback-a")
    snapshot = runner.resolved_samples_snapshot()
    slot1 = next(item for item in snapshot if item["slot"] == 1)
    assert slot1["fallback_used"] is True
    assert slot1["url_path"] == "/products/fallback-a"
    assert "private" not in str(snapshot)
    slot3 = next(item for item in snapshot if item["slot"] == 3)
    assert slot3["status"] == "NOT_RESOLVED"


def test_direct01_model_mismatch_is_a_health_failure_and_falls_back(monkeypatch) -> None:
    runner = _runner(monkeypatch)
    _FakeProductPage.fail_model = {"primary"}

    detail = runner._c_direct01(1)

    assert "fallback_used=true" in detail
    assert "OPTION_MODEL_MISMATCH" in detail
    assert _FakeProductPage.opened[-1].startswith("/products/fallback-a")


def test_direct01_no_purchasable_primary_falls_back(monkeypatch) -> None:
    runner = _runner(monkeypatch)
    _FakeProductPage.no_purchasable = {"primary"}

    detail = runner._c_direct01(1)

    assert "fallback_used=true" in detail
    assert "NO_PURCHASABLE_VARIANT" in detail
    assert _FakeProductPage.opened[-1].startswith("/products/fallback-a")


def test_direct01_all_candidates_unhealthy_fails_as_sample_data(monkeypatch) -> None:
    runner = _runner(monkeypatch)
    _FakeProductPage.fail_validation = {"primary", "fallback-a", "fallback-b"}

    with pytest.raises(FlowError) as error:
        runner._c_direct01(1)

    assert error.value.category == "SAMPLE_UNAVAILABLE"
    assert "SAMPLE_PURCHASE_AREA_UNAVAILABLE" in str(error.value)
    assert "private" not in str(error.value)


def test_direct01_access_or_navigation_failure_never_falls_back(monkeypatch) -> None:
    runner = _runner(monkeypatch)
    _FakeProductPage.raise_open = {"primary"}

    with pytest.raises(FlowError) as error:
        runner._c_direct01(1)

    assert error.value.category == "DIRECT_PDP_LANDING_FAILURE"
    assert _FakeProductPage.opened == ["/products/primary?private=secret"]
    assert runner.resolved_samples_snapshot()[0]["status"] == "NOT_RESOLVED"
