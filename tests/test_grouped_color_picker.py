"""Grouped variant color picker control tests.

The option model is defined by whether Color is a Shopify variant, not by
the widget that renders it. These tests cover the grouped picker as one
valid variant-color control.
"""
from __future__ import annotations

import pytest
from playwright.sync_api import sync_playwright

from pages.product_page import ProductPage

_CONFIG = {"pages": {"product": {"selectors": {}}}}

_GROUPED_HTML = """
<form class="product_form">
  <div class="grouped-variant-color-picker" data-grouped-variant-color-picker>
    <p class="grouped-variant-color-picker__label">
      COLOR - <span data-grouped-variant-color-display-value>As Pic</span>
    </p>
    <button class="grouped-variant-color-picker__toggle" type="button"
            aria-expanded="false">As Pic</button>
    <div class="grouped-variant-color-picker__panel" hidden>
      <div class="grouped-variant-color-picker__groups" role="tablist">
        <button type="button" role="tab" aria-selected="true"
                data-grouped-variant-color-group="as-pic">As Pic</button>
        <button type="button" role="tab" aria-selected="false"
                data-grouped-variant-color-group="black">Black</button>
        <button type="button" role="tab" aria-selected="false"
                data-grouped-variant-color-group="red">Red</button>
      </div>
      <div class="grouped-variant-color-picker__choices">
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
        <div data-grouped-variant-color-choice-group="red" hidden>
          <button type="button" data-grouped-variant-color-choice
                  data-grouped-variant-color-value="Red"
                  data-grouped-variant-color-name="red" disabled>Red</button>
        </div>
      </div>
    </div>
  </div>
</form>
<script>
  const root = document.querySelector('.grouped-variant-color-picker');
  const toggle = root.querySelector('.grouped-variant-color-picker__toggle');
  const panel = root.querySelector('.grouped-variant-color-picker__panel');
  const tabs = [...root.querySelectorAll('[data-grouped-variant-color-group]')];
  const choiceGroups = [...root.querySelectorAll('[data-grouped-variant-color-choice-group]')];
  const choices = [...root.querySelectorAll('[data-grouped-variant-color-choice]')];
  const displays = [...root.querySelectorAll('[data-grouped-variant-color-display-value]')];

  toggle.addEventListener('click', () => {
    const open = toggle.getAttribute('aria-expanded') === 'true';
    toggle.setAttribute('aria-expanded', open ? 'false' : 'true');
    panel.hidden = open;
  });

  const activateGroup = key => {
    tabs.forEach(tab => {
      const active = tab.getAttribute('data-grouped-variant-color-group') === key;
      tab.setAttribute('aria-selected', active ? 'true' : 'false');
    });
    choiceGroups.forEach(group => {
      group.hidden =
        group.getAttribute('data-grouped-variant-color-choice-group') !== key;
    });
  };

  tabs.forEach(tab => {
    tab.addEventListener('click', () => {
      activateGroup(tab.getAttribute('data-grouped-variant-color-group'));
    });
  });

  choices.forEach(choice => {
    choice.addEventListener('click', () => {
      if (choice.disabled) return;
      choices.forEach(item => item.classList.remove('is-selected'));
      choice.classList.add('is-selected');
      const value = choice.getAttribute('data-grouped-variant-color-value');
      displays.forEach(display => { display.textContent = value; });
      toggle.setAttribute('aria-expanded', 'false');
      panel.hidden = true;
    });
  });
</script>
"""


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as playwright:
        instance = playwright.chromium.launch(headless=True)
        yield instance
        instance.close()


@pytest.fixture
def page(browser):
    current = browser.new_page()
    yield current
    current.close()


def test_grouped_picker_selects_the_first_available_color(page):
    page.set_content(_GROUPED_HTML)
    product = ProductPage(page, _CONFIG, "desktop")

    assert product.has_actionable_color() is True
    assert product.get_selected_color() == "As Pic"
    assert product.select_color() == "Black"
    assert product.get_selected_color() == "Black"
    assert page.locator(
        "[data-grouped-variant-color-display-value]"
    ).first.inner_text() == "Black"


def test_grouped_picker_rejects_a_disabled_choice(page):
    page.set_content(_GROUPED_HTML)
    product = ProductPage(page, _CONFIG, "desktop")

    with pytest.raises(RuntimeError, match="not available"):
        product.select_color("Red")


def test_grouped_picker_closes_panel_after_discovery_and_selection(page):
    page.set_content(_GROUPED_HTML)
    product = ProductPage(page, _CONFIG, "desktop")
    panel = page.locator(".grouped-variant-color-picker__panel")

    assert product._grouped_available_colors() == ["As Pic", "Black"]
    assert not panel.is_visible()

    # Re-selecting the already-selected colour used to return with the panel
    # still open, intercepting subsequent size clicks on real storefronts.
    assert product.select_color("As Pic") == "As Pic"
    assert not panel.is_visible()

    assert product.first_available_color() == "Black"
    assert not panel.is_visible()


def test_grouped_picker_needs_more_than_one_choice_for_browse(page):
    page.set_content(_GROUPED_HTML)
    product = ProductPage(page, _CONFIG, "desktop")
    assert product.has_visible_color_control(timeout_ms=500) is True

    page.set_content(
        """
        <form class="product_form">
          <div class="grouped-variant-color-picker">
            <button class="grouped-variant-color-picker__toggle"
                    type="button" aria-expanded="false">As Pic</button>
            <div class="grouped-variant-color-picker__panel" hidden>
              <div data-grouped-variant-color-choice-group="as-pic">
                <button type="button" data-grouped-variant-color-choice
                        data-grouped-variant-color-value="As Pic"
                        class="is-selected">As Pic</button>
              </div>
            </div>
          </div>
        </form>
        """
    )
    single = ProductPage(page, _CONFIG, "desktop")
    assert single.has_visible_color_control(timeout_ms=200) is False


def test_explicit_radio_profile_wins_over_grouped_detection(page):
    page.set_content(
        _GROUPED_HTML
        + '<div id="native"><input type="radio" name="color" value="Black"></div>'
    )
    product = ProductPage(
        page,
        _CONFIG,
        "desktop",
        option_profile={
            "color_selector": "#native",
            "color_option_selector": 'input[name="color"]',
            "color_control_strategy": "associated_label",
        },
    )

    assert product._color_control_strategy() == "associated_label"
