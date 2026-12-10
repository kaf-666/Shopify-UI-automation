"""Offline contract tests for the MONLAURA profile and signed access boundary."""

from __future__ import annotations

import utils.site_access as site_access
from utils.browser import load_site_config
from utils.site_access import SignedRequestPolicy


MONLAURA = load_site_config("monlaura")


def test_monlaura_signed_request_profile_contract() -> None:
    access = MONLAURA["access"]

    assert access["mode"] == "signed_request"
    assert access["source"] == "env"
    assert access["env"] == {
        "Signature": "MONLAURA_US_SHOPIFY_SIGNATURE",
        "Signature-Input": "MONLAURA_US_SHOPIFY_SIGNATURE_INPUT",
        "Signature-Agent": "MONLAURA_US_SHOPIFY_SIGNATURE_AGENT",
    }
    assert access["allowed_hosts"] == ["monlaura.com", "www.monlaura.com"]


def test_monlaura_signed_request_is_limited_to_exact_first_party_hosts(monkeypatch) -> None:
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

    policy = site_access.create_site_access_policy("monlaura", MONLAURA)

    assert isinstance(policy, SignedRequestPolicy)
    assert policy.type_name == "signed_request"
    for host in ("monlaura.com", "www.monlaura.com"):
        assert policy.request_headers(f"https://{host}/cart.js") == synthetic_headers
    for host in (
        "example.com",
        "evil-monlaura.com",
        "monlaura.com.attacker.com",
        "google.com",
        "facebook.com",
    ):
        assert policy.request_headers(f"https://{host}/") == {}


def test_monlaura_capabilities_and_theme_profile() -> None:
    capabilities = MONLAURA["capabilities"]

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
        "filters": True,
        "sort": False,
    }
    assert capabilities["product"] == {
        "color": True,
        "size": True,
        "custom_size": True,
    }


def test_monlaura_navigation_targets_wedding_guest_collection() -> None:
    navigation = MONLAURA["pages"]["navigation"]

    assert navigation["smoke_collection"] == {
        "name": "Wedding Guest Dresses",
        "path": "/collections/wedding-guest-dresses",
    }
    selectors = navigation["selectors"]
    assert selectors["desktop_target_parent"]["value"] == (
        'ul.gm-menu.gm-menu-trigger-hover > li.gm-item > a.gm-target[href="/collections/wedding"]'
    )
    # NavigationPage scopes this selector under primary_menu().
    assert selectors["mobile_target_parent"]["value"] == (
        'a.gm-target[href="/collections/wedding"][role="button"]'
    )
    assert selectors["target_collection"]["value"] == (
        'a.gm-target[href="/collections/wedding-guest-dresses"]'
    )


def test_monlaura_search_and_product_contract_selectors() -> None:
    search = MONLAURA["pages"]["search"]
    product = MONLAURA["pages"]["product"]

    assert search["smoke_query"] == "dress"
    assert search["entry_strategy"] == {
        "desktop": "direct_trigger",
        "mobile": "direct_trigger",
    }
    assert search["selectors"]["open_state"]["value"] == "body.show-search"
    assert search["selectors"]["results_grid"]["value"] == "#product-grid"
    assert search["selectors"]["result_card"]["value"] == "#product-grid > product-block"

    assert product["selectors"]["purchase_area"]["value"] == "form.js-product-form"
    assert product["size_resolver"]["models"][0]["group_selector"] == (
        '.shopify-size-selector[data-size-type="general_size"]'
    )
    assert [sample["slot"] for sample in product["full_samples"]] == [1, 3]
    assert [sample["option_model"] for sample in product["full_samples"]] == [
        "color_variant_size_plugin", "color_size_variant"
    ]
    assert product["full_samples"][1]["option_profile"] == "native_color_size"

    native = product["option_profiles"]["native_color_size"]
    assert native["size_model"]["group_selector"] == (
        'fieldset.option-selector[data-option-name="size"]'
    )
    assert native["size_model"]["purchase_scope_selector"] == "product-form.js-product"


def test_monlaura_cart_uses_visible_quantity_remove_and_native_drawer() -> None:
    cart = MONLAURA["pages"]["cart"]["selectors"]

    assert cart["drawer"]["value"] == "cart-drawer.js-cart-drawer"
    assert cart["drawer_open"]["value"] == "cart-drawer[open]"
    # Symmetry hides .cart-item__remove inside the drawer.
    assert cart["remove"]["value"] == "a.quantity-down"
    assert cart["checkout_button"]["value"] == 'a[href="/checkout"]'
