"""Offline contract tests for the GRACINS research profile and access boundary."""

from __future__ import annotations

import utils.site_access as site_access
from utils.browser import load_site_config
from utils.site_access import SignedRequestPolicy


GRACINS = load_site_config("gracins")


def test_gracins_signed_request_profile_contract() -> None:
    access = GRACINS["access"]

    assert access["mode"] == "signed_request"
    assert access["source"] == "env"
    assert access["env"] == {
        "Signature": "GRACINS_US_SHOPIFY_SIGNATURE",
        "Signature-Input": "GRACINS_US_SHOPIFY_SIGNATURE_INPUT",
        "Signature-Agent": "GRACINS_US_SHOPIFY_SIGNATURE_AGENT",
    }
    assert access["allowed_hosts"] == ["gracins.com", "www.gracins.com"]


def test_gracins_signed_request_is_limited_to_exact_first_party_hosts(monkeypatch) -> None:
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

    policy = site_access.create_site_access_policy("gracins", GRACINS)

    assert isinstance(policy, SignedRequestPolicy)
    assert policy.type_name == "signed_request"
    for host in ("gracins.com", "www.gracins.com"):
        assert policy.request_headers(f"https://{host}/cart.js") == synthetic_headers
    for host in (
        "example.com",
        "evil-gracins.com",
        "gracins.com.attacker.com",
        "google.com",
        "facebook.com",
    ):
        assert policy.request_headers(f"https://{host}/") == {}


def test_gracins_capabilities_and_theme_profile() -> None:
    capabilities = GRACINS["capabilities"]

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
        "sort": False,
    }
    assert capabilities["product"] == {
        "color": True,
        "size": True,
        "custom_size": True,
    }


def test_gracins_navigation_targets_prom_collection() -> None:
    navigation = GRACINS["pages"]["navigation"]

    assert navigation["smoke_collection"] == {
        "name": "Prom Dresses",
        "path": "/collections/prom-dresses",
    }
    selectors = navigation["selectors"]
    assert selectors["desktop_target_parent"]["value"] == (
        'header ul.gm-menu.gm-menu-trigger-hover > li.gm-item > a.gm-target[href="/collections/occassion-dresses"]'
    )
    # NavigationPage scopes this selector under primary_menu().
    assert selectors["mobile_target_parent"]["value"] == (
        'span.gm-retractor[aria-label="Occasion submenu"]'
    )
    assert selectors["target_collection"]["value"] == (
        'a[title="Prom Dresses"][href="/collections/prom-dresses"]'
    )


def test_gracins_search_and_product_contract_selectors() -> None:
    search = GRACINS["pages"]["search"]
    product = GRACINS["pages"]["product"]

    assert search["smoke_query"] == "dress"
    assert search["entry_strategy"] == {
        "desktop": "direct_trigger",
        "mobile": "navigation_drawer",
    }
    assert search["selectors"]["open_state"]["desktop"]["value"] == (
        "dialog#header-search-panel[open]"
    )
    assert search["selectors"]["open_state"]["mobile"]["value"] == (
        "#slideout-mobile-navigation:popover-open"
    )
    assert search["selectors"]["results_grid"]["value"] == "#searchResultsWrapper"
    # Search result titles have no theme-specific class.
    assert search["selectors"]["result_link"]["value"] == (
        '#searchResultsWrapper a[href*="/products/"]'
    )
    assert search["selectors"]["blocking_overlay_dismiss"]["value"] == (
        ".react-responsive-modal-modal .ecomsend__Modal__CloseButton"
    )

    assert product["selectors"]["purchase_area"]["value"] == (
        "form.product_form.js-prod-form-submit"
    )
    assert product["readiness_timeout_ms"] == 30000
    assert product["size_resolver"]["models"][0]["group_selector"] == (
        '.shopify-size-selector[data-size-type="general_size"]'
    )
    assert [sample["slot"] for sample in product["full_samples"]] == [1, 2, 3]
    assert [sample["option_model"] for sample in product["full_samples"]] == [
        "color_variant_size_plugin",
        "color_size_plugin",
        "color_size_variant",
    ]
    assert product["full_samples"][1]["option_profile"] == "plugin_color_size"
    assert product["full_samples"][2]["option_profile"] == "native_color_size"

    plugin = product["option_profiles"]["plugin_color_size"]
    assert plugin["color_selector"] == '.shopify-color-selector[data-color-type="fabric"]'
    assert plugin["color_option_selector"] == (
        'input[type="radio"][name="properties[Color]"]'
    )
    assert plugin["size_model"]["group_selector"] == (
        '.shopify-size-selector[data-size-type="general_size"]'
    )

    native = product["option_profiles"]["native_color_size"]
    assert native["size_model"]["group_selector"] == (
        '.swatches__container[data-option-index="2"]'
    )
    assert native["size_model"]["purchase_scope_selector"] == (
        "div.product__section-content"
    )


def test_gracins_cart_uses_dialog_drawer_and_visible_items() -> None:
    cart = GRACINS["pages"]["cart"]["selectors"]

    assert cart["drawer"]["value"] == "#slideout-ajax-cart"
    assert cart["drawer_open"]["value"] == "#slideout-ajax-cart[open]"
    # Removed lines remain mounted but hidden; counting visible rows matches
    # the empty-state contract.
    assert cart["cart_item"]["value"] == ".ajax-cart__cart-item:visible"
    assert cart["checkout_button"]["value"] == "input#checkout"
