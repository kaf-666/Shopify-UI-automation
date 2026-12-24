"""Offline contract tests for the Mondressy product option model profile."""

from __future__ import annotations

from utils.browser import load_site_config


MONDRESSY = load_site_config("mondressy")


def test_mondressy_color_selector_supports_plugin_color_properties() -> None:
    product = MONDRESSY["pages"]["product"]
    color_selector = product["selectors"]["color"]["value"]

    assert 'fieldset[name="Color"]' in color_selector
    assert ".shopify-color-selector" in color_selector


def test_mondressy_variant_sync_reads_both_color_labels() -> None:
    sync = MONDRESSY["pages"]["product"]["variant_sync"]

    assert sync["color_label_selector"] == (
        "[data-variant-color-label], #color-select-color"
    )
