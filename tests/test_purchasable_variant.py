"""Offline purchasable-variant traversal and option-model classification tests."""

from __future__ import annotations

import time

import pytest
from playwright.sync_api import Locator, sync_playwright

from flows.shopping_flow import FlowError, ShoppingFlow
from pages.product_page import NoPurchasableVariantError, ProductPage
from pages.size_option_resolver import SizeOptionResolver
from utils.case_policy import failure_layer_for


@pytest.fixture(scope="module", params=["chromium", "webkit"])
def browser(request):
    with sync_playwright() as playwright:
        instance = getattr(playwright, request.param).launch(headless=True)
        yield instance
        instance.close()


@pytest.fixture
def page(browser):
    current = browser.new_page(viewport={"width": 1000, "height": 800})
    yield current
    current.close()


def _config(*, timeout_ms: int | None = None) -> dict:
    product = {
        "url": "/products/synthetic",
        "selectors": {
            "purchase_area": {"by": "css", "value": "#purchase"},
            "title": {"by": "css", "value": "#title"},
            "price": {"by": "css", "value": "#price"},
            "color": {"by": "css", "value": "#colors"},
            "add_to_cart": {"by": "css", "value": "#atc"},
        },
        "color_option_control": {"strategy": "associated_label"},
        "size_resolver": {
            "models": [
                {
                    "id": "SYNTHETIC_SIZE",
                    "name": "SYNTHETIC_SIZE",
                    "group_selector": "#sizes",
                    "option_selector": 'input[type="radio"][name="properties[Size]"]',
                    "wait_option_selector": 'input[type="radio"][name="properties[Size]"]',
                    "control_strategy": "associated_label",
                    "custom_size_value": "Custom Size",
                    "disabled_class_tokens": ["disabled", "unavailable"],
                }
            ]
        },
    }
    if timeout_ms is not None:
        product["variant_selection_timeout_ms"] = timeout_ms
    return {"base_url": "https://synthetic.test", "pages": {"product": product}}


def _markup(*, colors: list[str], sizes: list[str], behavior: str) -> str:
    color_html = "".join(
        f'<label for="c-{value}">{value}</label>'
        f'<input hidden id="c-{value}" type="radio" name="properties[Color]" value="{value}">'
        for value in colors
    )
    size_html = "".join(
        f'<label for="s-{value}">{value}</label>'
        f'<input hidden id="s-{value}" type="radio" name="properties[Size]" value="{value}">'
        for value in sizes
    )
    return f"""
    <form id="purchase">
      <h1 id="title">Synthetic Dress</h1>
      <span id="price">$10.00</span>
      <div id="colors">{color_html}</div>
      <div id="sizes">{size_html}</div>
      <button id="atc" type="button" disabled>Add To Cart</button>
    </form>
    <script>
      window.atcClicks = 0;
      window.behavior = {behavior!r};
      const atc = document.querySelector('#atc');
      const colors = [...document.querySelectorAll('#colors input')];
      const sizes = [...document.querySelectorAll('#sizes input')];
      const colorValue = () => (colors.find(c => c.checked) || {{}}).value || '';
      const sizeValue = () => (sizes.find(s => s.checked) || {{}}).value || '';
      atc.addEventListener('click', () => {{ window.atcClicks += 1; }});
      function sync() {{
        const c = colorValue();
        const s = sizeValue();
        const redOut = window.behavior === 'first_color_out';
        const blockS = window.behavior === 'first_size_blocked';
        sizes.forEach(i => {{
          i.disabled = (redOut && c === 'Red');
        }});
        let enabled = !!s && !(redOut && c === 'Red');
        if (blockS && s === 'S') enabled = false;
        atc.disabled = !enabled;
      }}
      colors.forEach(i => i.addEventListener('change', () => {{
        sizes.forEach(s => {{ s.checked = false; }});
        sync();
      }}));
      sizes.forEach(i => i.addEventListener('change', sync));
    </script>
    """


def test_selects_later_color_when_first_color_has_no_sizes(page):
    page.set_content(_markup(colors=["Red", "Blue"], sizes=["S", "M"], behavior="first_color_out"))
    product = ProductPage(page, _config(), "desktop")

    color, size = product.select_purchasable_variant()

    assert (color, size) == ("Blue", "S")
    assert page.evaluate("window.atcClicks") == 0
    report = product.last_variant_selection_report
    assert report["status"] == "SELECTED"
    assert report["colors_considered"] >= 2
    assert report["selected"]["color"] == "Blue"
    assert report["selected"]["size"] == "S"


def test_skips_first_size_that_fails_post_selection_readiness(page):
    page.set_content(_markup(colors=["Blue"], sizes=["S", "M"], behavior="first_size_blocked"))
    product = ProductPage(page, _config(), "desktop")

    color, size = product.select_purchasable_variant()

    assert (color, size) == ("Blue", "M")
    assert page.evaluate("window.atcClicks") == 0
    report = product.last_variant_selection_report
    failed = next(
        item for item in report["attempts"]
        if item.get("size_index") == 1
    )
    assert "atc_enabled" in failed["failing_conditions"]


def test_all_combinations_unavailable_raise_flow_data_category_and_respect_budget(page):
    page.set_content(_markup(colors=["Blue"], sizes=["S"], behavior="first_size_blocked"))
    product = ProductPage(page, _config(timeout_ms=250), "desktop")
    flow = ShoppingFlow(page, _config(timeout_ms=250), "desktop")
    flow.state["prod"] = product

    started = time.monotonic()
    with pytest.raises(FlowError) as error:
        flow.select_purchasable_variant()

    assert error.value.category == "NO_PURCHASABLE_VARIANT"
    assert failure_layer_for(error.value.category) == "DATA"
    # Option-control clicks have their own bounded convergence waits; the
    # shared budget prevents further combinations after it expires.
    assert time.monotonic() - started < 4.0
    assert page.evaluate("window.atcClicks") == 0
    assert product.last_variant_selection_report["status"] == "NO_PURCHASABLE_VARIANT"


def test_lazy_color_discovery_stops_at_first_purchasable_candidate(page, monkeypatch):
    colors = [f"Color {index}" for index in range(30)]
    page.set_content(_markup(colors=colors, sizes=["S"], behavior="none"))
    original = ProductPage._color_option_control_if_available
    calls = {"count": 0}

    def counted(self, *args, **kwargs):
        calls["count"] += 1
        return original(self, *args, **kwargs)

    monkeypatch.setattr(ProductPage, "_color_option_control_if_available", counted)
    product = ProductPage(page, _config(), "desktop")

    color, size = product.select_purchasable_variant()

    assert (color, size) == ("Color 0", "S")
    # Discovery and _find_option only probe the first candidate instead of
    # enumerating all 30 colors twice before selecting the first pair.
    assert calls["count"] <= 3


def test_color_discovery_uses_atomic_probe_instead_of_control_chain(page, monkeypatch):
    page.set_content(_markup(colors=["Blue"], sizes=["S"], behavior="none"))
    product = ProductPage(page, _config(), "desktop")
    monkeypatch.setattr(
        ProductPage,
        "_color_option_control_if_available",
        lambda *args, **kwargs: pytest.fail(
            "lazy color discovery must not walk the per-attribute control chain"
        ),
    )

    assert list(product._iter_available_color_values(limit=1)) == ["Blue"]


def test_select_purchasable_variant_avoids_full_option_native_scans(page, monkeypatch):
    page.set_content(
        _markup(colors=["Blue"], sizes=["S", "M", "L"], behavior="none")
    )
    calls = {"options_for": 0}
    original = SizeOptionResolver._options_for

    def counted(self, group):
        calls["options_for"] += 1
        return original(self, group)

    monkeypatch.setattr(SizeOptionResolver, "_options_for", counted)
    product = ProductPage(page, _config(), "desktop")

    assert product.select_purchasable_variant() == ("Blue", "S")
    assert calls["options_for"] == 0


def test_selection_snapshot_native_checks_only_requested_size(page, monkeypatch):
    page.set_content(
        _markup(colors=["Blue"], sizes=["S", "M", "L"], behavior="none")
    )
    product = ProductPage(page, _config(), "desktop")
    resolver = product._size_resolver()
    calls = []
    original = Locator.is_disabled

    def spy(self, *, timeout=None):
        calls.append(str(self))
        return original(self, timeout=timeout)

    monkeypatch.setattr(Locator, "is_disabled", spy)
    state, options = resolver._selection_snapshot("M")

    assert state["target_option_present_current_dom"] is True
    assert state["target_option_available_current_dom"] is True
    assert [option.value for option in options] == ["S", "M", "L"]
    assert len(calls) == 1


def test_purchasable_variant_combination_probe_tolerates_slow_readiness(
    page, monkeypatch
):
    page.set_content(_markup(colors=["Blue"], sizes=["S"], behavior="none"))
    product = ProductPage(page, _config(), "desktop")
    seen = []
    original = ProductPage.wait_purchase_ready

    def spy(self, *args, **kwargs):
        seen.append(kwargs.get("timeout_ms"))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(ProductPage, "wait_purchase_ready", spy)

    assert product.select_purchasable_variant() == ("Blue", "S")
    assert seen and seen[0] >= 15_000


def test_grouped_picker_selection_closes_overlay_before_size_click(page):
    page.set_content("""
    <style>
      .grouped-variant-color-picker__panel:not([hidden]) {
        position: fixed; top: 120px; left: 0; right: 0; bottom: 0;
        z-index: 1000; background: white;
      }
    </style>
    <form id="purchase">
      <h1 id="title">Synthetic Dress</h1>
      <span id="price">$10.00</span>
      <div id="colors">
        <div class="grouped-variant-color-picker" data-initialized="true">
          <button class="grouped-variant-color-picker__toggle" type="button"
                  aria-expanded="false">As Pic</button>
          <div class="grouped-variant-color-picker__panel" hidden>
            <button type="button" role="tab" aria-selected="true"
                    data-grouped-variant-color-group="as-pic">As Pic</button>
            <button type="button" role="tab" aria-selected="false"
                    data-grouped-variant-color-group="black">Black</button>
            <div data-grouped-variant-color-choice-group="as-pic">
              <button type="button" data-grouped-variant-color-choice
                      data-grouped-variant-color-value="As Pic"
                      data-grouped-variant-color-name="as pic"
                      class="is-selected">As Pic</button>
            </div>
            <div data-grouped-variant-color-choice-group="black" hidden>
              <button type="button" data-grouped-variant-color-choice
                      data-grouped-variant-color-value="Black"
                      data-grouped-variant-color-name="black">Black</button>
            </div>
          </div>
          <span data-grouped-variant-color-display-value>As Pic</span>
        </div>
      </div>
      <div id="sizes">
        <label><input hidden type="radio" name="properties[Size]" value="US0">US0</label>
        <label><input hidden type="radio" name="properties[Size]" value="US2">US2</label>
      </div>
      <button id="atc" type="button" disabled>Add To Cart</button>
    </form>
    <script>
      const root = document.querySelector('.grouped-variant-color-picker');
      const toggle = root.querySelector('.grouped-variant-color-picker__toggle');
      const panel = root.querySelector('.grouped-variant-color-picker__panel');
      const choices = [...root.querySelectorAll('[data-grouped-variant-color-choice]')];
      const sizes = [...document.querySelectorAll('#sizes input')];
      const atc = document.querySelector('#atc');
      const sync = () => {
        const s = (sizes.find(i => i.checked) || {}).value || '';
        atc.disabled = !s;
      };
      toggle.addEventListener('click', () => {
        const open = toggle.getAttribute('aria-expanded') === 'true';
        toggle.setAttribute('aria-expanded', open ? 'false' : 'true');
        panel.hidden = open;
      });
      choices.forEach(choice => choice.addEventListener('click', () => {
        choices.forEach(item => item.classList.remove('is-selected'));
        choice.classList.add('is-selected');
        toggle.setAttribute('aria-expanded', 'false');
        panel.hidden = true;
      }));
      sizes.forEach(size => size.addEventListener('change', sync));
    </script>
    """)
    product = ProductPage(page, _config(timeout_ms=5_000), "desktop")

    color, size = product.select_purchasable_variant()

    assert (color, size) == ("As Pic", "US0")
    assert page.locator(".grouped-variant-color-picker__panel").is_hidden()


def test_mobile_readiness_probe_window_allows_async_enablement(page):
    page.set_content("""
    <form id="purchase">
      <h1 id="title">Synthetic Dress</h1>
      <span id="price">$10.00</span>
      <div id="colors">
        <label for="c-blue">Blue</label>
        <input hidden id="c-blue" type="radio" name="properties[Color]" value="Blue">
      </div>
      <div id="sizes">
        <label for="s-blue">S</label>
        <input hidden id="s-blue" type="radio" name="properties[Size]" value="S">
      </div>
      <button id="atc" type="button" disabled>Add To Cart</button>
    </form>
    <script>
      const atc = document.querySelector('#atc');
      document.querySelector('#s-blue').addEventListener('change', () => {
        setTimeout(() => { atc.disabled = false; }, 900);
      });
    </script>
    """)
    product = ProductPage(page, _config(), "mobile")

    assert product.select_purchasable_variant() == ("Blue", "S")
    assert product.last_variant_selection_report["status"] == "SELECTED"


def test_select_purchasable_variant_raises_typed_error_when_no_combinations(page):
    page.set_content(_markup(colors=["Blue"], sizes=["S"], behavior="first_size_blocked"))
    product = ProductPage(page, _config(timeout_ms=200), "desktop")

    with pytest.raises(NoPurchasableVariantError) as error:
        product.select_purchasable_variant(timeout_ms=200)

    assert error.value.diagnostics["status"] == "NO_PURCHASABLE_VARIANT"
    assert error.value.diagnostics["budget_ms"] == 200


def _model_markup(*, color_inputs: str, size_inputs: str, extra: str = "") -> str:
    return f"""
    <form id="purchase">
      <h1 id="title">Synthetic Dress</h1>
      <span id="price">$10</span>
      <div id="colors">{color_inputs}</div>
      <div id="sizes">{size_inputs}</div>
      {extra}
      <button id="atc" type="button">Add</button>
    </form>
    """


def _model_product(page, markup: str, *, profile_selector: str = "#colors") -> ProductPage:
    config = {
        "base_url": "https://synthetic.test",
        "pages": {
            "product": {
                "selectors": {
                    "purchase_area": {"by": "css", "value": "#purchase"},
                    "title": {"by": "css", "value": "#title"},
                    "price": {"by": "css", "value": "#price"},
                    "color": {"by": "css", "value": "#colors"},
                    "add_to_cart": {"by": "css", "value": "#atc"},
                },
                "size_resolver": {
                    "models": [
                        {
                            "id": "SYNTHETIC_SIZE",
                            "group_selector": "#sizes",
                            "option_selector": 'input[type="radio"]',
                            "wait_option_selector": 'input[type="radio"]',
                            "control_strategy": "associated_label",
                        }
                    ]
                },
            }
        },
    }
    profile = {
        "color_selector": profile_selector,
        "color_option_selector": 'input[type="radio"]',
        "color_control_strategy": "associated_label",
    }
    page.set_content(markup)
    return ProductPage(page, config, "desktop", option_profile=profile)


def test_option_model_classifier_distinguishes_p1_p2_and_p3(page):
    p1 = _model_product(
        page,
        _model_markup(
            color_inputs='<input type="radio" name="Color" value="Black" checked>',
            size_inputs='<input type="radio" name="properties[Size]" value="S" checked>',
        ),
    )
    assert p1.probe_option_model()["detected"] == "color_variant_size_plugin"
    assert p1.verify_option_model("color_variant_size_plugin")["status"] == "MATCH"
    assert p1.verify_option_model("color_size_variant")["status"] == "MISMATCH"

    p2 = _model_product(
        page,
        _model_markup(
            color_inputs='<input type="radio" name="properties[Color]" value="Fabric" checked>',
            size_inputs='<input type="radio" name="properties[Size]" value="S" checked>',
            # Native single-value Color placeholder outside the active picker
            # must not turn plugin Color+Size into P1.
            extra='<div id="native-placeholder"><input type="radio" name="Color" value="Pink" checked></div>',
        ),
    )
    assert p2.probe_option_model()["detected"] == "color_size_plugin"
    assert p2.verify_option_model("color_size_plugin")["status"] == "MATCH"
    assert p2.verify_option_model("color_variant_size_plugin")["status"] == "MISMATCH"

    p3 = _model_product(
        page,
        _model_markup(
            color_inputs='<input type="radio" name="color" value="Black" checked>',
            size_inputs='<input type="radio" name="size" value="S" checked>',
        ),
    )
    assert p3.probe_option_model()["detected"] == "color_size_variant"
    assert p3.verify_option_model("color_size_variant")["status"] == "MATCH"


def test_option_model_classifier_marks_grouped_color_picker_as_variant(page):
    page.set_content(_model_markup(
        color_inputs='<div class="grouped-variant-color-picker"></div>',
        size_inputs='<input type="radio" name="properties[Size]" value="S" checked>',
    ))
    config = {
        "base_url": "https://synthetic.test",
        "pages": {
            "product": {
                "selectors": {
                    "purchase_area": {"by": "css", "value": "#purchase"},
                    "title": {"by": "css", "value": "#title"},
                    "price": {"by": "css", "value": "#price"},
                    "color": {"by": "css", "value": "#colors"},
                    "add_to_cart": {"by": "css", "value": "#atc"},
                },
                "size_resolver": {
                    "models": [
                        {
                            "id": "SYNTHETIC_SIZE",
                            "group_selector": "#sizes",
                            "option_selector": 'input[type="radio"]',
                            "wait_option_selector": 'input[type="radio"]',
                            "control_strategy": "associated_label",
                        }
                    ]
                },
            }
        },
    }
    product = ProductPage(page, config, "desktop")
    result = product.probe_option_model()
    assert result["color_axis"] == "variant"
    assert result["detected"] == "color_variant_size_plugin"


def test_option_model_classifier_returns_unconfirmed_for_unknown_or_mixed(page):
    mixed = _model_product(
        page,
        _model_markup(
            color_inputs='<input type="radio" name="Color" value="Black" checked>',
            size_inputs='<input type="radio" name="custom_size_field" value="S" checked>',
        ),
    )
    detected = mixed.probe_option_model()
    assert detected["confidence"] == "LOW"
    assert mixed.verify_option_model("color_variant_size_plugin")["status"] == "UNCONFIRMED"
