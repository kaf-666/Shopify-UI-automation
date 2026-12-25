"""Offline contract tests for the Mondressy product option model profile."""

from __future__ import annotations

from utils.browser import load_site_config


MONDRESSY = load_site_config("mondressy")


def test_mondressy_full_samples_cover_three_option_models() -> None:
    product = MONDRESSY["pages"]["product"]

    assert [sample["slot"] for sample in product["full_samples"]] == [1, 2, 3]
    assert [sample["option_model"] for sample in product["full_samples"]] == [
        "color_variant_size_plugin",
        "color_size_plugin",
        "color_size_variant",
    ]
    urls = [sample["url"] for sample in product["full_samples"]]
    assert len(set(urls)) == 3
    assert product["full_samples"][1]["url"] == (
        "/products/sheath-column-square-collar-long-sleeves-satin-tulle-"
        "ankle-length-wedding-guest-dresses-ruched-cocktail-dresses-mon8041531"
    )


def test_mondressy_color_selector_supports_plugin_color_properties() -> None:
    product = MONDRESSY["pages"]["product"]
    color_selector = product["selectors"]["color"]["value"]

    assert 'fieldset[name="Color"]' in color_selector
    assert ".shopify-color-selector" in color_selector


def test_mondressy_mobile_search_uses_visible_header_trigger() -> None:
    home = MONDRESSY["pages"]["home"]

    assert home["url"] == "/"
    assert home["selectors"]["search"]["mobile"]["value"] == "a.js-search-header:visible"


def test_mondressy_variant_sync_reads_both_color_labels() -> None:
    sync = MONDRESSY["pages"]["product"]["variant_sync"]

    assert sync["color_label_selector"] == (
        "[data-variant-color-label], #color-select-color"
    )
