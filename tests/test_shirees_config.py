"""Offline contract tests for the Shirees profile and signed access boundary."""

from __future__ import annotations

import utils.site_access as site_access
from utils.browser import load_site_config
from utils.site_access import SignedRequestPolicy


SHIREES = load_site_config("shirees")


def test_shirees_full_samples_cover_three_option_models() -> None:
    product = SHIREES["pages"]["product"]
    assert [sample["slot"] for sample in product["full_samples"]] == [1, 2, 3]
    assert [sample["option_model"] for sample in product["full_samples"]] == [
        "color_variant_size_plugin",
        "color_size_plugin",
        "color_size_variant",
    ]
    assert product["full_samples"][1]["option_profile"] == "plugin_color"
    assert product["full_samples"][2]["option_profile"] == "native_color_size"
    assert set(product["option_profiles"]) == {"plugin_color", "native_color_size"}


def test_shirees_product_readiness_timeout_tolerates_slow_hydration() -> None:
    assert SHIREES["pages"]["product"]["readiness_timeout_ms"] == 25_000


def test_shirees_navigation_targets_mother_of_the_bride_menu() -> None:
    selectors = SHIREES["pages"]["navigation"]["selectors"]

    assert (
        selectors["desktop_target_parent"]["value"]
        == 'header .gm-menu-trigger-hover > li > a[title="Mother of the Bride"]'
    )
    assert (
        selectors["mobile_target_parent"]["value"]
        == 'a[title="Mother of the Bride"] .gm-retractor'
    )


def test_shirees_mobile_search_uses_header_trigger_and_slideout() -> None:
    home_search = SHIREES["pages"]["home"]["selectors"]["search"]
    assert home_search["mobile"]["value"] == 'a[aria-label="Search our store"]:visible'

    search = SHIREES["pages"]["search"]
    assert search["entry_strategy"] == {
        "desktop": "direct_trigger",
        "mobile": "direct_trigger",
    }
    selectors = search["selectors"]
    for viewport in ("desktop", "mobile"):
        assert selectors["container"][viewport]["value"] == "#slideout-search"
        assert selectors["open_state"][viewport]["value"] == "#slideout-search:popover-open"
        assert selectors["input"][viewport]["value"] == "#search-slideout-input"
        assert selectors["close"][viewport]["value"] == (
            '#slideout-search button[aria-label="Close search"]'
        )


def test_shirees_signed_request_profile_contract() -> None:
    access = SHIREES["access"]

    assert access["mode"] == "signed_request"
    assert access["source"] == "env"
    assert access["env"] == {
        "Signature": "SHIREES_US_SHOPIFY_SIGNATURE",
        "Signature-Input": "SHIREES_US_SHOPIFY_SIGNATURE_INPUT",
        "Signature-Agent": "SHIREES_US_SHOPIFY_SIGNATURE_AGENT",
    }
    assert access["allowed_hosts"] == ["shirees.com", "www.shirees.com"]


def test_shirees_signed_request_is_limited_to_exact_first_party_hosts(monkeypatch) -> None:
    synthetic_headers = {
        "Signature": "synthetic-signature",
        "Signature-Input": 'sig1=("@authority");expires=4102444800',
        "Signature-Agent": '"https://shopify.com"',
    }
    monkeypatch.setattr(
        site_access,
        "parse_env_headers",
        lambda **_kwargs: dict(synthetic_headers),
    )

    policy = site_access.create_site_access_policy("shirees", SHIREES)

    assert isinstance(policy, SignedRequestPolicy)
    assert policy.type_name == "signed_request"
    for host in ("shirees.com", "www.shirees.com"):
        assert policy.request_headers(f"https://{host}/cart.js") == synthetic_headers
    for host in (
        "example.com",
        "evil-shirees.com",
        "shirees.com.attacker.com",
        "google.com",
        "facebook.com",
        "paypal.com",
    ):
        assert policy.request_headers(f"https://{host}/") == {}
