"""Offline contract tests for the NAFORI profile and signed access boundary."""

from __future__ import annotations

import utils.site_access as site_access
from utils.browser import load_site_config
from utils.site_access import SignedRequestPolicy


NAFORI = load_site_config("nafori")


def test_nafori_signed_request_profile_contract() -> None:
    access = NAFORI["access"]

    assert access["mode"] == "signed_request"
    assert access["source"] == "env"
    assert access["env"] == {
        "Signature": "NAFORI_US_SHOPIFY_SIGNATURE",
        "Signature-Input": "NAFORI_US_SHOPIFY_SIGNATURE_INPUT",
        "Signature-Agent": "NAFORI_US_SHOPIFY_SIGNATURE_AGENT",
    }
    assert access["allowed_hosts"] == ["nafori.com", "www.nafori.com"]


def test_nafori_signed_request_is_limited_to_exact_first_party_hosts(monkeypatch) -> None:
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

    policy = site_access.create_site_access_policy("nafori", NAFORI)

    assert isinstance(policy, SignedRequestPolicy)
    assert policy.type_name == "signed_request"
    for host in ("nafori.com", "www.nafori.com"):
        assert policy.request_headers(f"https://{host}/cart.js") == synthetic_headers
    for host in (
        "example.com",
        "evil-nafori.com",
        "nafori.com.attacker.com",
        "google.com",
        "facebook.com",
    ):
        assert policy.request_headers(f"https://{host}/") == {}


def test_nafori_capabilities_and_theme_profile() -> None:
    capabilities = NAFORI["capabilities"]

    assert capabilities["suites"] == {
        "website_smoke_readonly_v1": True,
        "website_smoke_v1": True,
    }
    assert capabilities["navigation"] == {
        "desktop": "mega_menu_hover",
        "mobile": "drawer_accordion",
    }
    assert capabilities["collection"] == {
        "product_cards": True,
        "filters": False,
        "sort": True,
    }
    assert capabilities["product"] == {
        "color": True,
        "size": True,
        "custom_size": True,
    }


def test_nafori_mobile_navigation_parent_is_menu_relative() -> None:
    selectors = NAFORI["pages"]["navigation"]["selectors"]

    # NavigationPage scopes this selector under primary_menu().
    assert selectors["mobile_target_parent"]["value"] == 'a[title="Wedding"]'
    assert selectors["target_collection"]["value"] == (
        'a[title="Mother Dresses"][href="/collections/mother-of-the-bride-dresses"]'
    )


def test_nafori_search_and_product_contract_selectors() -> None:
    search = NAFORI["pages"]["search"]
    product = NAFORI["pages"]["product"]

    assert search["smoke_query"] == "dress"
    assert search["entry_strategy"] == {
        "desktop": "direct_trigger",
        "mobile": "navigation_drawer",
    }
    assert search["selectors"]["results_grid"]["value"] == "#searchResultsWrapper"
    assert product["selectors"]["purchase_area"]["value"] == (
        "form.product_form.js-prod-form-submit"
    )
    assert product["size_resolver"]["models"][0]["group_selector"] == (
        '.shopify-size-selector[data-size-type="general_size"]'
    )
    assert [sample["slot"] for sample in product["full_samples"]] == [1, 3]
    assert [sample["option_model"] for sample in product["full_samples"]] == [
        "color_variant_size_plugin", "color_size_variant"
    ]
    assert product["full_samples"][1]["option_profile"] == "native_color_size"
