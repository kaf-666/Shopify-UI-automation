"""商品详情（PDP）页面对象。

颜色 / 尺码选择基于真实表单状态判定：原生或插件 radio 使用
``radio.checked``，grouped variant color picker 使用选中 choice 的
``is-selected`` 状态。颜色是否为 Shopify variant 由商品数据决定，
与控件形态无关。尺码通过 SizeOptionResolver 先识别 Group/Model，
再归一化 option；class 仅参与 MODEL_02 的不可用状态识别，不作为
selected state。提供加购按钮定位与真实加购点击。
"""

from __future__ import annotations

import time
import json
import re
from contextlib import contextmanager
from typing import Callable, Optional

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import expect

from pages.base_page import BasePage
from pages.size_option_resolver import (
    DEFAULT_FREE_SIZE_MARKER,
    SizeGroupNotFoundError,
    SizeOptionResolver,
)
from utils.browser_failure import BrowserTargetError, browser_failure_category

FREE_SIZE_MARKER = DEFAULT_FREE_SIZE_MARKER
# A short per-node probe keeps readiness bounded while allowing a busy
# storefront to resolve a freshly hydrated Locator under CI load.
READINESS_SNAPSHOT_PROBE_TIMEOUT_MS = 250
# Theme instance checks run JS on a hydrating storefront. A quarter second is
# too tight when the main thread is busy; keep the probe bounded but allow it
# to span a short long-task burst.
THEME_READINESS_PROBE_TIMEOUT_MS = 2_000
READINESS_POLL_QUANTUM_MS = 250

GROUPED_COLOR_ROOT_SELECTOR = ".grouped-variant-color-picker"
GROUPED_COLOR_TOGGLE_SELECTOR = ".grouped-variant-color-picker__toggle"
GROUPED_COLOR_PANEL_SELECTOR = ".grouped-variant-color-picker__panel"
GROUPED_COLOR_GROUP_SELECTOR = "[data-grouped-variant-color-group]"
GROUPED_COLOR_CHOICE_GROUP_SELECTOR = "[data-grouped-variant-color-choice-group]"
GROUPED_COLOR_CHOICE_SELECTOR = "[data-grouped-variant-color-choice]"
GROUPED_COLOR_DISPLAY_SELECTOR = "[data-grouped-variant-color-display-value]"


class PurchaseAreaReadinessError(TimeoutError):
    """购买区未在 bounded timeout 内进入稳定可测试状态。"""


class NoPurchasableVariantError(RuntimeError):
    """All available color/size combinations failed the readiness contract."""

    category = "NO_PURCHASABLE_VARIANT"

    def __init__(self, message: str, diagnostics: Optional[dict] = None):
        super().__init__(message)
        self.diagnostics = dict(diagnostics or {})


class ProductPage(BasePage):
    """商品详情页对象：标题/价格/图集读取、颜色与尺码选择、真实加购。"""

    PAGE_NAME = "product"

    _GROUPED_CHOICE_SNAPSHOT_JS = r"""
        choices => choices.map((choice, index) => {
            const group = choice.closest('[data-grouped-variant-color-choice-group]');
            const style = getComputedStyle(choice);
            const rect = choice.getBoundingClientRect();
            return {
                index,
                value: choice.getAttribute('data-grouped-variant-color-value') || '',
                name: choice.getAttribute('data-grouped-variant-color-name') || '',
                selected: choice.classList.contains('is-selected'),
                disabled: choice.disabled ||
                    (choice.getAttribute('aria-disabled') || '').toLowerCase() === 'true',
                visible: rect.width > 0 && rect.height > 0 &&
                    style.display !== 'none' && style.visibility !== 'hidden',
                group: group
                    ? group.getAttribute('data-grouped-variant-color-choice-group') || ''
                    : '',
            };
        })
    """

    _ACTIONABLE_COLOR_INDICES_JS = r"""(radios, config) => {
        const norm = s => String(s || '').trim().toLowerCase();
        const blocked = el => el && config.tokens.some(t =>
            norm(el.getAttribute('class')).split(/\s+/).includes(t));
        const visible = el => {
            if (!el || !el.isConnected) return false;
            const style = getComputedStyle(el);
            if (style.display === 'none' || style.visibility !== 'visible') return false;
            if (style.display === 'contents') {
                return Array.from(el.childNodes).some(child => {
                    if (child.nodeType === 1) return visible(child);
                    if (child.nodeType !== 3) return false;
                    const range = el.ownerDocument.createRange();
                    range.selectNode(child);
                    const rect = range.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                });
            }
            const rect = el.getBoundingClientRect();
            return rect.width > 0 && rect.height > 0;
        };
        const inheritedAriaDisabled = radio => {
            // Native radios have an implicit supported ARIA role.
            // Explicit role handling is left to Playwright below.
            if (radio.getAttribute('role')) return false;
            for (let el = radio; el; el = el.parentElement || el.getRootNode().host) {
                const value = (el.getAttribute('aria-disabled') || '').toLowerCase();
                if (value === 'true') return true;
                if (value === 'false') return false;
            }
            return false;
        };
        const excluded = new Set(config.excluded || []);
        const indices = [];
        for (let index = 0; index < radios.length; index++) {
            if (excluded.has(index)) continue;
            const radio = radios[index];
            if (!radio.isConnected || radio.matches(':disabled') ||
                inheritedAriaDisabled(radio) ||
                norm(radio.getAttribute('aria-disabled')) === 'true' ||
                blocked(radio) || blocked(radio.parentElement)) continue;
            const label = radio.closest('label') || (radio.id &&
                Array.from(radio.ownerDocument.querySelectorAll('label')).find(l => l.htmlFor === radio.id));
            const variant = radio.closest('.variant-input');
            let control;
            if (['radio','native'].includes(config.strategy)) control = visible(radio) ? radio : null;
            else if (['variant_input','variant-container'].includes(config.strategy)) control = visible(variant) ? variant : null;
            else if (['associated_label','label','label_for'].includes(config.strategy)) control = label ? (visible(label) ? label : null) : visible(radio) ? radio : null;
            else control = visible(radio) ? visible(variant) ? variant : radio : visible(label) ? label : null;
            if (!control || norm(control.getAttribute('aria-disabled')) === 'true' || blocked(control)) continue;
            indices.push(index);
        }
        return indices;
    }"""

    def __init__(self, page, site_config: Optional[dict] = None,
                 viewport: str = "desktop", option_profile: Optional[dict] = None):
        super().__init__(page, site_config, viewport)
        self.option_profile = dict(option_profile or {})

    def _option_profile(self) -> dict:
        """Return the active profile even for partially initialized test doubles."""
        profile = getattr(self, "option_profile", {})
        return profile if isinstance(profile, dict) else {}

    def open(self) -> None:
        super().open(ready_selector="title")

    # ------------------------------------------------------------------- 读取
    def title(self):
        """返回商品标题定位器。"""
        return self.locator("title").filter(visible=True).first

    def get_title(self) -> str:
        """返回商品标题文本。"""
        title = self.title()
        title.wait_for(state="visible", timeout=15_000)
        return title.inner_text().strip()

    def price(self):
        """返回价格定位器。"""
        return self.locator("price").filter(visible=True).first

    def get_price(self) -> str:
        """返回价格文本。"""
        price = self.price()
        price.wait_for(state="visible", timeout=15_000)
        return price.inner_text().strip()

    def gallery(self):
        """返回图集定位器。"""
        return self.locator("gallery").first

    def purchase_area(self):
        """返回主商品购买表单根节点（可被商品级 option profile 覆盖）。"""
        selector = str(self._option_profile().get("purchase_area_selector") or "").strip()
        if selector:
            return self.page.locator(selector).first
        return self.locator("purchase_area").first

    # ------------------------------------------------------------------- 选项
    def color_group(self, strategy: Optional[str] = None):
        """返回颜色选项组定位器（可被商品级 option profile 覆盖）。"""
        selector = str(self._option_profile().get("color_selector") or "").strip()
        if selector:
            return self.page.locator(selector).first
        if strategy is not None:
            if strategy == "grouped_picker":
                return self.page.locator(GROUPED_COLOR_ROOT_SELECTOR).first
            return self.locator("color").first
        if self._grouped_color_present():
            return self.page.locator(GROUPED_COLOR_ROOT_SELECTOR).first
        return self.locator("color").first

    def _color_option_selector(self, strategy: Optional[str] = None) -> str:
        selector = str(self._option_profile().get("color_option_selector") or "").strip()
        if selector:
            return selector
        if strategy == "grouped_picker":
            return GROUPED_COLOR_CHOICE_SELECTOR
        return 'input[type="radio"]'

    def color_options(self, strategy: Optional[str] = None):
        """返回颜色选项定位器集合（可被商品级 option profile 覆盖）。"""
        resolved = strategy if strategy is not None else self._color_control_strategy()
        if resolved == "grouped_picker":
            return self.color_group(strategy=resolved).locator(
                self._color_option_selector(resolved)
            )
        return self.color_group(strategy=resolved).locator(
            self._color_option_selector(resolved)
        )

    def _size_resolver(self) -> SizeOptionResolver:
        """创建无 DOM 缓存的实时尺码解析器（支持商品级 native size 模型）。"""
        page_config = self.page_config()
        size_model = self._option_profile().get("size_model")
        if isinstance(size_model, dict):
            page_config = dict(page_config)
            page_config["size_resolver"] = {
                **(page_config.get("size_resolver") or {}),
                "models": [size_model],
            }
        return SizeOptionResolver(self.page, page_config, self.purchase_area)

    def add_to_cart_button(self):
        """返回加购按钮定位器。"""
        return self.locator("add_to_cart").first

    def add_to_cart(self) -> None:
        """通过真实 UI 点击加购按钮（本方法不做抽屉断言）。"""
        button = self.add_to_cart_button()
        if not button.is_visible():
            raise RuntimeError("Add To Cart button is not visible")
        if not button.is_enabled():
            raise RuntimeError("Add To Cart button is not enabled")
        button.click()

    @staticmethod
    def _radio_value(radio, timeout_ms=None) -> str:
        """读取 radio 的选项值：优先 value 属性，空时回退关联 label / 父容器文本。"""
        v = radio.get_attribute("value", timeout=timeout_ms)
        if v and v.strip():
            return v.strip()
        return (
            radio.evaluate(
                """el => {
                    const label = el.closest('label');
                    if (label && label.textContent) return label.textContent.trim();
                    const p = el.parentElement;
                    return p ? p.textContent.trim() : '';
                }""", timeout=timeout_ms
            )
            or ""
        ).strip()

    @staticmethod
    def _actionable_control(
        control, timeout_ms: Optional[int] = READINESS_SNAPSHOT_PROBE_TIMEOUT_MS
    ) -> bool:
        """Return whether a real user can operate the associated control."""
        if control is None:
            return False
        try:
            # Locator construction/count checks are intentionally avoided
            # here.  Callers already obtained the control from a live radio;
            # one visibility query is sufficient for labels and native
            # controls, while radio disabled state is checked separately.
            return bool(control.is_visible(timeout=timeout_ms))
        except Exception:
            return False

    @staticmethod
    def _normalized(value: Optional[str]) -> str:
        return " ".join(str(value or "").split()).strip().lower()

    @classmethod
    def _has_disabled_token(
        cls,
        locator,
        tokens: tuple[str, ...],
        timeout_ms: Optional[int] = READINESS_SNAPSHOT_PROBE_TIMEOUT_MS,
    ) -> bool:
        if locator is None or not tokens:
            return False
        try:
            classes = set(
                cls._normalized(
                    locator.get_attribute(
                        "class", timeout=timeout_ms
                    )
                ).split()
            )
        except Exception:
            # A single transient DOM replacement must not collapse the whole
            # option group to color_count=0; the next readiness poll resolves
            # a fresh locator and rechecks the node.
            return False
        return any(token in classes for token in tokens)

    def _associated_label(
        self,
        radio,
        timeout_ms: Optional[int] = READINESS_SNAPSHOT_PROBE_TIMEOUT_MS,
    ):
        """Resolve an explicit or wrapping label for a radio option."""
        wrapping = radio.locator("xpath=ancestor::label[1]").first
        if wrapping.count():
            return wrapping
        radio_id = str(radio.get_attribute("id", timeout=timeout_ms) or "").strip()
        if radio_id:
            escaped_id = radio_id.replace("\\", "\\\\").replace('"', '\\"')
            explicit = self.page.locator(f'label[for="{escaped_id}"]').first
            if explicit.count():
                return explicit
        return None

    def _variant_input_control(self, radio):
        """Keep the legacy variant-input click as an optional fallback."""
        return radio.locator(
            "xpath=ancestor::*[contains(concat(' ', normalize-space(@class), ' '), "
            "' variant-input ')][1]"
        ).first

    def _option_control(
        self,
        radio,
        config: Optional[dict] = None,
        timeout_ms: Optional[int] = READINESS_SNAPSHOT_PROBE_TIMEOUT_MS,
    ):
        """Return the real user-facing control for a radio option.

        Custom Shopify option widgets often hide the semantic radio and bind
        the interaction to a visible label.  The strategy is deliberately
        small and configuration-driven; visible native radios remain fully
        supported, while ``variant-input`` is only a backwards-compatible
        fallback for existing themes.
        """
        config = config if isinstance(config, dict) else {}
        strategy = str(
            config.get("strategy") or config.get("control_strategy") or ""
        ).strip().lower()

        if strategy in {"radio", "native"}:
            return (
                radio
                if self._actionable_control(radio, timeout_ms=timeout_ms)
                else None
            )

        if strategy in {"variant_input", "variant-container"}:
            control = self._variant_input_control(radio)
            return (
                control
                if self._actionable_control(control, timeout_ms=timeout_ms)
                else None
            )

        if strategy in {"associated_label", "label", "label_for"}:
            label = self._associated_label(radio, timeout_ms=timeout_ms)
            if label is not None:
                # A temporarily hidden label is not permission to click its
                # semantic radio, which can have a visible but clipped 1px box.
                return label if self._actionable_control(label, timeout_ms=timeout_ms) else None
            # A configured label strategy must not make a visible native
            # radio unusable when a theme omits the label association.
            return (
                radio
                if self._actionable_control(radio, timeout_ms=timeout_ms)
                else None
            )

        # Default behavior preserves the existing visible-radio path and its
        # variant-input fallback, then supports hidden radios generically.
        if self._actionable_control(radio, timeout_ms=timeout_ms):
            variant = self._variant_input_control(radio)
            if self._actionable_control(variant, timeout_ms=timeout_ms):
                return variant
            return radio
        label = self._associated_label(radio, timeout_ms=timeout_ms)
        return (
            label
            if self._actionable_control(label, timeout_ms=timeout_ms)
            else None
        )

    def _color_option_control_config(self) -> dict:
        strategy = str(self._option_profile().get("color_control_strategy") or "").strip()
        if strategy:
            return {"strategy": strategy}
        config = self.page_config().get("color_option_control") or {}
        return config if isinstance(config, dict) else {}

    # ------------------------------------------------------- grouped picker
    def _grouped_color_present(self) -> bool:
        """Return whether the theme rendered a grouped variant colour picker."""
        try:
            return self.page.locator(GROUPED_COLOR_ROOT_SELECTOR).count() > 0
        except Exception:
            return False

    def _color_control_strategy(self) -> str:
        """Resolve the colour interaction model from the profile or live DOM.

        The option model (variant vs plugin property) is deliberately not
        inferred here. This only selects how a variant colour is operated:
        radios/labels or the grouped picker.
        """
        profile_strategy = str(
            self._option_profile().get("color_control_strategy") or ""
        ).strip().lower()
        if profile_strategy:
            return profile_strategy
        if self._grouped_color_present():
            return "grouped_picker"
        try:
            config = self.page_config().get("color_option_control") or {}
        except Exception:
            config = {}
        if not isinstance(config, dict):
            return ""
        return str(config.get("strategy") or "").strip().lower()

    def _grouped_color_toggle(self):
        selector = str(
            self._option_profile().get("color_toggle_selector")
            or GROUPED_COLOR_TOGGLE_SELECTOR
        ).strip()
        return self.color_group().locator(selector).first

    def _grouped_color_group_tabs(self):
        selector = str(
            self._option_profile().get("color_group_selector")
            or GROUPED_COLOR_GROUP_SELECTOR
        ).strip()
        return self.color_group().locator(selector)

    def _grouped_panel_visible(self) -> bool:
        panel = self.color_group().locator(
            str(
                self._option_profile().get("color_panel_selector")
                or GROUPED_COLOR_PANEL_SELECTOR
            )
        ).first
        try:
            return bool(panel.count() and panel.is_visible())
        except Exception:
            return False

    def _wait_grouped_color_initialized(self, timeout_ms: int = 10_000) -> None:
        """Wait for the theme to bind the picker before dispatching clicks.

        The storefront marks the root with ``data-initialized="true"`` once
        its JS handler is bound.  On slow mobile hydration that flag can be
        absent for several seconds; clicking before then is silently lost.
        Some themes never publish the flag; give those a short grace window
        instead of waiting for the full timeout.
        """
        root = self.color_group()
        try:
            if not root.count():
                return
            initialized = root.get_attribute("data-initialized")
            if str(initialized).lower() == "true":
                return
            # The Shirees grouped picker root carries this data attribute and
            # adds data-initialized="true" once its click handler is ready.
            publishes_flag = initialized is not None or (
                root.get_attribute("data-grouped-variant-color-picker") is not None
            )
        except Exception:
            return
        if not publishes_flag:
            self.page.wait_for_timeout(min(300, timeout_ms))
            return
        deadline = time.monotonic() + max(0, timeout_ms) / 1000.0
        while time.monotonic() < deadline:
            try:
                if str(root.get_attribute("data-initialized") or "").lower() == "true":
                    return
            except Exception:
                return
            self.page.wait_for_timeout(100)

    def _open_grouped_color_picker(self, timeout_ms: int = 10_000) -> None:
        root = self.color_group()
        try:
            root.wait_for(state="visible", timeout=timeout_ms)
        except Exception:
            pass
        self._wait_grouped_color_initialized(timeout_ms)
        # The panel is authoritative: mobile WebKit has been observed opening
        # the panel without updating the toggle's aria-expanded attribute.
        if self._grouped_panel_visible():
            return
        # The theme binds the picker after hydration. A click that lands
        # before that point is lost, so retry once after a short wait.
        for attempt in range(2):
            toggle = self._grouped_color_toggle()
            if not toggle.count():
                raise RuntimeError("grouped color picker toggle not found")
            if self._grouped_panel_visible():
                return
            try:
                toggle.click(timeout=min(2_000, timeout_ms))
            except PlaywrightTimeoutError:
                if self._grouped_panel_visible():
                    return
                # Lazy-loading PDP layout shifts can keep Playwright's
                # stability check from settling. Keyboard activation is a
                # real user gesture and does not depend on pointer hit-testing.
                toggle.focus()
                self.page.keyboard.press("Enter")
            deadline = time.monotonic() + min(2.0, timeout_ms / 1000.0)
            while time.monotonic() < deadline:
                if self._grouped_panel_visible():
                    return
                self.page.wait_for_timeout(100)
            if attempt == 0:
                self.page.wait_for_timeout(500)
                continue
            raise RuntimeError("grouped color picker did not open")

    def _close_grouped_color_picker(self, timeout_ms: int = 5_000) -> None:
        """Close the grouped picker after reading or selecting a colour.

        The open panel can overlay the size options; leaving it open makes the
        next real size click fail actionability checks even though the colour
        state is already correct.
        """
        if not self._grouped_panel_visible():
            return
        deadline = time.monotonic() + max(0, timeout_ms) / 1000.0
        for _attempt in range(2):
            try:
                toggle = self._grouped_color_toggle()
                if toggle.count():
                    remaining_ms = int(max(0.0, deadline - time.monotonic()) * 1000)
                    try:
                        toggle.click(timeout=min(2_000, max(1, remaining_ms)))
                    except PlaywrightTimeoutError:
                        toggle.focus()
                        self.page.keyboard.press("Enter")
            except Exception:
                pass
            if not self._grouped_panel_visible():
                return
            try:
                self.page.keyboard.press("Escape")
            except Exception:
                pass
            if not self._grouped_panel_visible():
                return
            if time.monotonic() >= deadline:
                break
            self.page.wait_for_timeout(100)

    def _grouped_choice_snapshot(self) -> list[dict]:
        """Read every grouped choice atomically from the live DOM."""
        try:
            raw = self.color_options().evaluate_all(
                self._GROUPED_CHOICE_SNAPSHOT_JS
            )
        except Exception:
            return []
        if not isinstance(raw, list):
            return []
        return [item for item in raw if isinstance(item, dict)]

    def _grouped_selected_value(self) -> Optional[str]:
        for item in self._grouped_choice_snapshot():
            if item.get("selected"):
                return str(item.get("value") or "") or None
        display = self.color_group().locator(GROUPED_COLOR_DISPLAY_SELECTOR).first
        if display.count():
            return display.inner_text().strip() or None
        return None

    def _grouped_first_available_color(self) -> str:
        def first_available(items: list[dict], *, require_visible: bool) -> Optional[str]:
            for item in items:
                if item.get("selected") or item.get("disabled"):
                    continue
                if require_visible and not item.get("visible"):
                    continue
                value = str(item.get("value") or "")
                if value:
                    return value
            return None

        items = self._grouped_choice_snapshot()
        value = first_available(items, require_visible=True) or first_available(
            items, require_visible=False
        )
        if value:
            return value
        selected = self._grouped_selected_value()
        if selected:
            return selected
        raise RuntimeError("No available grouped color option to select")

    def _select_grouped_color(self, value: Optional[str] = None) -> str:
        if value is None:
            value = self._grouped_first_available_color()
        target = self._normalized(value)
        selected = self._grouped_selected_value()
        if selected and self._normalized(selected) == target:
            return value
        self._open_grouped_color_picker()
        try:
            def find_item() -> Optional[dict]:
                items = self._grouped_choice_snapshot()
                for item in items:
                    if self._normalized(item.get("value")) == target:
                        return item
                for item in items:
                    if self._normalized(item.get("name")) == target:
                        return item
                return None

            item = find_item()
            if item is None:
                raise RuntimeError(f"Color option not found: {value}")
            if not item.get("visible"):
                key = str(item.get("group") or "")
                if key:
                    tab = self.color_group().locator(
                        f'[data-grouped-variant-color-group="{key}"]'
                    ).first
                    if tab.count() and tab.is_visible():
                        tab.click()
                    item = find_item() or item
            if item.get("selected"):
                return value
            if item.get("disabled"):
                raise RuntimeError(f"Color option is not available: {value}")
            index = int(item.get("index", -1))
            if index < 0:
                raise RuntimeError(f"Color option not found: {value}")
            choices = self.color_options()
            try:
                choices.nth(index).click(timeout=2_000)
            except PlaywrightTimeoutError:
                choices.nth(index).focus()
                self.page.keyboard.press("Enter")
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                selected = self._grouped_selected_value()
                if self._normalized(selected) == target:
                    return value
                self.page.wait_for_timeout(100)
            raise RuntimeError(f"Color selection did not take effect: {value}")
        finally:
            self._close_grouped_color_picker()

    def _theme_readiness_snapshot(self, timeout_ms: Optional[int] = None) -> dict:
        """Observe the configured theme's instance for the current form.

        HTML controls can be actionable before Archetype binds their change
        handlers. A global loaded flag or an instance for a replaced form is
        insufficient; the registered variant controller must own this root.
        """
        config = (getattr(self, "site_config", {}).get("pages", {})
                  .get(self.PAGE_NAME, {}).get("variant_sync")) or {}
        if config.get("initialization") != "archetype_product":
            return {}
        try:
            ready = self.purchase_area().evaluate("""(form, config) => {
                const root = form.closest(config.root_selector);
                const instances = window.theme?.sections?.instances;
                if (!root || !Array.isArray(instances)) return false;
                const matches = instances.filter(instance =>
                    instance.type === 'product' && instance.container === root &&
                    instance.variants?.container === root &&
                    instance.cache?.form === form);
                return matches.length === 1;
            }""", config, timeout=timeout_ms or self._readiness_probe_timeout_ms(
                max_ms=THEME_READINESS_PROBE_TIMEOUT_MS))
            return {"theme_ready_status": "READY" if ready else "INITIALIZING"}
        except Exception as exc:
            category = browser_failure_category(exc)
            if category:
                raise BrowserTargetError(
                    category, f"{category}: browser target unavailable"
                ) from exc
            return {"theme_ready_status": "DOM_READ_ERROR"}

    def _wait_theme_ready(self, timeout_ms: int = 15_000) -> None:
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            remaining_ms = max(1, min(250, int((deadline - time.monotonic()) * 1000)))
            state = self._theme_readiness_snapshot(timeout_ms=remaining_ms)
            if time.monotonic() < deadline and state.get("theme_ready_status", "READY") == "READY":
                return
            self.page.wait_for_timeout(min(50, max(1, int((deadline - time.monotonic()) * 1000))))
        raise PurchaseAreaReadinessError("failing_conditions=theme_ready")

    def _variant_sync_snapshot(self, expected_color: str) -> dict:
        """Check the theme's submitted variant, without modifying form state.

        Opt-in profiles identify the main product's metadata and master select.
        Read all of them in one browser task so recommendations and a theme
        rerender cannot supply parts of a different product's variant.
        """
        config = (getattr(self, "site_config", {}).get("pages", {})
                  .get(self.PAGE_NAME, {}).get("variant_sync"))
        if not config:
            return {}
        try:
            return self.purchase_area().evaluate(r"""(form, args) => {
                const {config, expectedColor, colorSelector} = args;
                const result = {variant_sync_status: 'INCOMPLETE',
                    submitted_variant_id: null, expected_variant_id: null};
                const root = form.closest(config.root_selector);
                if (!root) return result;
                const metadata = root.querySelectorAll(config.variants_selector);
                const selects = form.querySelectorAll(config.select_selector);
                const groups = root.querySelectorAll(colorSelector);
                if (metadata.length !== 1 || selects.length !== 1 ||
                    groups.length !== 1 || selects[0].disabled) return result;
                let variants;
                try { variants = JSON.parse(metadata[0].value || metadata[0].textContent); }
                catch (_) { return result; }
                if (!Array.isArray(variants)) return result;
                const colors = [...groups[0].querySelectorAll('input[type="radio"]')]
                    .filter(el => el.checked);
                const norm = s => String(s || '').trim().toLowerCase();
                if (colors.length !== 1 || norm(colors[0].value) !== norm(expectedColor))
                    return result;
                const nativeOptionEls = [...root.querySelectorAll(
                    'input[type="radio"][data-index], select[data-index]')];
                const pluginColor = !colors[0].hasAttribute('data-index') &&
                    /^properties\[/i.test(colors[0].name || '');
                let matches;
                if (!nativeOptionEls.length) {
                    // Plugin-property option models (for example
                    // properties[Color] and properties[Size]) have no native
                    // option data-index radios. Their product must still have
                    // exactly one available native variant to submit.
                    if (!pluginColor || variants.length !== 1) return result;
                    matches = variants;
                } else {
                    const options = [...root.querySelectorAll(
                        'input[type="radio"][data-index]:checked, select[data-index]')];
                    if (!options.includes(colors[0])) return result;
                    // Every native option group must have one selected value.
                    const keys = new Set(nativeOptionEls.map(el => el.dataset.index));
                    if (!keys.size || [...keys].some(key =>
                        options.filter(el => el.dataset.index === key).length !== 1) ||
                        [...keys].some(key => !/^option[123]$/.test(key))) return result;
                    matches = variants.filter(variant => options.every(el =>
                        norm(variant[el.dataset.index]) === norm(el.value)));
                }
                if (matches.length !== 1 || matches[0].available !== true) return result;
                result.expected_variant_id = String(matches[0].id);
                result.submitted_variant_id = String(selects[0].value || '');
                const labels = root.querySelectorAll(config.color_label_selector);
                result.variant_sync_status =
                    result.expected_variant_id === result.submitted_variant_id &&
                    labels.length === 1 && norm(labels[0].textContent) === norm(expectedColor)
                    ? 'MATCH' : 'MISMATCH';
                return result;
            }""", {"config": config, "expectedColor": expected_color,
                   "colorSelector": self.resolve_selector("color")["value"]},
                timeout=self._readiness_probe_timeout_ms())
        except Exception as exc:
            category = browser_failure_category(exc)
            if category:
                raise BrowserTargetError(
                    category, f"{category}: browser target unavailable"
                ) from exc
            return {"variant_sync_status": "DOM_READ_ERROR",
                    "submitted_variant_id": None, "expected_variant_id": None}

    def _color_disabled_class_tokens(self) -> tuple[str, ...]:
        config = self._color_option_control_config()
        configured = config.get("disabled_class_tokens")
        values = configured or ("disabled", "sold-out", "unavailable")
        return tuple(
            self._normalized(token) for token in values if self._normalized(token)
        )

    def _color_option_control_if_available(
        self,
        radio,
        control_config: Optional[dict] = None,
        timeout_ms: Optional[int] = READINESS_SNAPSHOT_PROBE_TIMEOUT_MS,
    ):
        """Return one actionable color control, or ``None``."""
        try:
            if radio.is_disabled(timeout=timeout_ms):
                return None
            if (
                self._normalized(
                    radio.get_attribute("aria-disabled", timeout=timeout_ms)
                )
                == "true"
            ):
                return None
        except Exception:
            return None
        disabled_tokens = self._color_disabled_class_tokens()
        if self._has_disabled_token(
            radio, disabled_tokens, timeout_ms=timeout_ms
        ):
            return None
        parent = radio.locator("xpath=parent::*[1]").first
        if parent.count() and self._has_disabled_token(
            parent, disabled_tokens, timeout_ms=timeout_ms
        ):
            return None
        control = self._option_control(
            radio, control_config, timeout_ms=timeout_ms
        )
        if not self._actionable_control(control, timeout_ms=timeout_ms):
            return None
        try:
            if (
                self._normalized(
                    control.get_attribute("aria-disabled", timeout=timeout_ms)
                )
                == "true"
            ):
                return None
        except Exception:
            return None
        if self._has_disabled_token(control, disabled_tokens, timeout_ms=timeout_ms):
            return None
        return control

    def _color_option_available(
        self,
        radio,
        control_config: Optional[dict] = None,
        timeout_ms: Optional[int] = READINESS_SNAPSHOT_PROBE_TIMEOUT_MS,
    ) -> bool:
        """Check one color option without enumerating its siblings."""
        return (
            self._color_option_control_if_available(
                radio, control_config, timeout_ms=timeout_ms
            )
            is not None
        )

    def available_options(self, options, control_config: Optional[dict] = None):
        """Return ``[(value, radio)]`` for semantically available options.

        A hidden radio is still available when its associated visible control
        is actionable.  The radio's disabled state remains authoritative.
        """
        result = []
        total = options.count()
        for i in range(total):
            radio = options.nth(i)
            control = self._color_option_control_if_available(
                radio, control_config, timeout_ms=None
            )
            if control is None:
                continue
            value = self._radio_value(radio)
            if not value or not control:
                continue
            result.append((value, radio))
        return result

    def available_color_count(self) -> int:
        """Return the number of available color options."""
        if self._color_control_strategy() == "grouped_picker":
            try:
                return int(self.color_options().count())
            except Exception:
                return 0
        return len(
            self.available_options(
                self.color_options(), self._color_option_control_config()
            )
        )

    def _actionable_color_indices(self, options, config, excluded=None) -> list[int]:
        raw = options.evaluate_all(
            self._ACTIONABLE_COLOR_INDICES_JS,
            {
                "strategy": str(
                    config.get("strategy") or config.get("control_strategy") or ""
                ).strip().lower(),
                "tokens": list(self._color_disabled_class_tokens()),
                "excluded": list(excluded or []),
            },
        )
        if type(raw) is int:
            return [raw] if raw >= 0 else []
        if not isinstance(raw, list):
            return []
        return [index for index in raw if type(index) is int and index >= 0]

    def has_actionable_color(self, deadline: Optional[float] = None) -> bool:
        """Return whether at least one color can be operated right now.

        Readiness deliberately short-circuits on the first actionable option.
        Full color enumeration remains available through ``available_options``
        for actual variant selection and post-readiness business behavior.
        """
        if deadline is not None and time.monotonic() >= deadline:
            return False
        if self._color_control_strategy() == "grouped_picker":
            try:
                root = self.color_group()
                if not root.count() or not root.is_visible():
                    return False
                toggle = self._grouped_color_toggle()
                return bool(
                    toggle.count() and toggle.is_visible() and toggle.is_enabled()
                )
            except Exception as exc:
                category = browser_failure_category(exc)
                if category:
                    raise BrowserTargetError(
                        category, f"{category}: browser target unavailable"
                    ) from exc
                return False
        config = self._color_option_control_config()
        # One read-only browser task replaces many sequential protocol reads.
        # Return only candidate indices. The native disabled check remains
        # authoritative (including inherited ARIA state and explicit roles).
        # No HTML, values, headers or personal data leave the page.
        try:
            options = self.color_options()
            candidates = self._actionable_color_indices(options, config)
            for candidate in candidates:
                if deadline is not None and time.monotonic() >= deadline:
                    return False
                timeout = READINESS_SNAPSHOT_PROBE_TIMEOUT_MS if deadline is None else max(
                    1, int(max(0, (deadline - time.monotonic()) * 1000)))
                if not options.nth(candidate).is_disabled(timeout=timeout):
                    return True
            return False
        except Exception as exc:
            category = browser_failure_category(exc)
            if category:
                raise BrowserTargetError(
                    category, f"{category}: browser target unavailable"
                ) from exc
            return False

    def available_size_count(self) -> int:
        """返回可用尺码数；兼容计入 Free Custom Size 的历史语义。"""
        try:
            return len(self._size_resolver().available_options())
        except SizeGroupNotFoundError:
            return 0

    def has_visible_color_control(self, timeout_ms: int = 15_000) -> bool:
        """Return whether the PDP exposes a visible colour radio/label.

        Browse uses this cheap check to skip genuinely single-colour products
        before the formal PDP readiness phase. Size and ATC remain assertions in
        RSMOKE/WSMOKE-PDP-01 and are not pre-validated here.

        Candidate pages are inspected as soon as navigation commits, before the
        theme has necessarily hydrated its variant controls. Wait within one
        bounded deadline for the colour group and its radios instead of treating
        the first empty DOM snapshot as a single-colour product.
        """
        timeout_ms = max(1, int(timeout_ms))
        deadline = time.monotonic() + timeout_ms / 1000.0
        while True:
            try:
                grouped = self.page.locator(GROUPED_COLOR_ROOT_SELECTOR).first
                if (
                    grouped.count()
                    and grouped.is_visible()
                    and grouped.locator(GROUPED_COLOR_CHOICE_SELECTOR).count() > 1
                ):
                    return True
                group = self.color_group()
                if group.count() and group.is_visible():
                    if self._color_control_strategy() == "grouped_picker":
                        if self.color_options().count() > 1:
                            return True
                    elif bool(self.color_options().evaluate_all(r"""(radios) => radios.some(radio => {
                        const label = radio.labels && radio.labels[0];
                        const control = label || radio;
                        if (!control || !control.isConnected) return false;
                        const rect = control.getBoundingClientRect();
                        const style = getComputedStyle(control);
                        return rect.width > 0 && rect.height > 0 &&
                            style.display !== 'none' && style.visibility !== 'hidden';
                    })""")):
                        return True
            except Exception:
                pass
            remaining = int((deadline - time.monotonic()) * 1000)
            if remaining <= 0:
                return False
            self.page.wait_for_timeout(min(200, remaining))

    @staticmethod
    def _bounded_locator_attached_count(locator, timeout_ms: int) -> int:
        """Check attachment with a bounded wait instead of unbounded count().

        Playwright's ``locator.count()`` has no timeout and can hang forever
        when a WebKit page target becomes unresponsive. Readiness only needs
        existence (a lower bound), so wait for the first match with a timeout.
        Test doubles without ``wait_for`` keep the historical count fallback.
        """
        target = getattr(locator, "first", locator)
        wait_for = getattr(target, "wait_for", None)
        if callable(wait_for):
            try:
                wait_for(state="attached", timeout=max(1, int(timeout_ms)))
                return 1
            except PlaywrightTimeoutError:
                return 0
            except Exception as exc:
                category = browser_failure_category(exc)
                if category:
                    raise BrowserTargetError(
                        category, f"{category}: browser target unavailable"
                    ) from exc
                return 0
        try:
            return int(locator.count())
        except Exception as exc:
            category = browser_failure_category(exc)
            if category:
                raise BrowserTargetError(
                    category, f"{category}: browser target unavailable"
                ) from exc
            return 0

    @staticmethod
    def _safe_state(check, default=False):
        try:
            return check()
        except BrowserTargetError:
            raise
        except Exception as exc:
            category = browser_failure_category(exc)
            if category:
                raise BrowserTargetError(
                    category, f"{category}: browser target unavailable"
                ) from exc
            return default

    @staticmethod
    def _empty_readiness_snapshot() -> dict:
        return {
            "purchase_area_count": 0,
            "purchase_area_attached": False,
            "title_visible": False,
            "color_count": 0,
            "color_ready": False,
            "size_count": 0,
            "size_model": None,
            "size_probe_status": "NOT_PROBED",
            "size_group_detected": False,
            "size_option_total": 0,
            "normal_size_available": 0,
            "custom_size_present": False,
            "selected_size": None,
            "candidate_group_count": 0,
            "atc_count": 0,
            "atc_probe_skipped": True,
            "atc_visible": False,
            "atc_enabled": False,
            "readiness_cost_ms": {},
        }

    def _readiness_remaining_ms(self) -> Optional[int]:
        deadline = getattr(self, "_readiness_deadline", None)
        if deadline is None:
            return None
        return max(0, int((deadline - time.monotonic()) * 1000))

    def _readiness_probe_timeout_ms(
        self, max_ms: int = READINESS_SNAPSHOT_PROBE_TIMEOUT_MS
    ) -> int:
        remaining_ms = self._readiness_remaining_ms()
        if remaining_ms is None:
            return max_ms
        return max(1, min(max_ms, remaining_ms))

    def _readiness_snapshot(self) -> dict:
        """Read a cheap, bounded, live-DOM readiness snapshot.

        The purchase root is the structural gate.  Until it is attached we
        intentionally do not run full size/color semantic enumeration, which
        prevents a mixed snapshot assembled across a theme rerender.  Business
        option enumeration remains available through the normal resolver APIs.
        """
        root = self.purchase_area()
        title = self.title()
        atc = self.add_to_cart_button()
        costs = {}

        def timed(name, check, default):
            started = time.monotonic()
            value = self._safe_state(check, default)
            costs[name] = max(0, int((time.monotonic() - started) * 1000))
            return value

        probe_timeout = self._readiness_probe_timeout_ms()
        remaining_deadline_ms = self._readiness_remaining_ms()
        attach_timeout = (
            max(probe_timeout, remaining_deadline_ms)
            if remaining_deadline_ms is not None
            else probe_timeout
        )
        purchase_count = int(
            timed(
                "root_check_ms",
                lambda: self._bounded_locator_attached_count(root, attach_timeout),
                0,
            )
        )
        purchase_attached = purchase_count > 0
        title_visible = bool(
            timed(
                "title_check_ms",
                lambda: title.is_visible(timeout=attach_timeout),
                False,
            )
        )

        if not purchase_attached:
            # Keep this branch structural and cheap.  In particular, do not
            # resolve color options or size associations while the purchase
            # form is absent; those reads can observe a later DOM generation.
            candidate_group_count = int(
                timed(
                    "candidate_group_count_ms",
                    lambda: self._size_resolver().candidate_group_count(
                        deadline=(
                            getattr(self, "_readiness_deadline", None)
                        )
                    ),
                    0,
                )
            )
            return {
                **self._empty_readiness_snapshot(),
                "purchase_area_count": purchase_count,
                "title_visible": title_visible,
                "candidate_group_count": candidate_group_count,
                "readiness_cost_ms": costs,
            }

        deadline = getattr(self, "_readiness_deadline", None)
        size = timed(
            "size_check_ms",
            lambda: self._size_resolver().readiness_snapshot(deadline=deadline),
            {},
        )
        exhausted = deadline is not None and time.monotonic() >= deadline
        if not size.get("size_option_available", 0) or exhausted:
            # A missing size group cannot become purchasable by probing colors
            # and ATC. Spend the remaining budget waiting for the missing size
            # condition, then resolve all controls from the current DOM.
            return {
                **self._empty_readiness_snapshot(), **size,
                "purchase_area_count": purchase_count, "purchase_area_attached": True,
                "title_visible": title_visible, "size_count": int(size.get("size_option_available", 0)),
                "color_probe_skipped": True, "atc_probe_skipped": True,
                "probe_budget_exhausted": exhausted, "readiness_cost_ms": costs,
            }
        color_ready = bool(
            timed(
                "color_check_ms",
                lambda: self.has_actionable_color(deadline=deadline),
                False,
            )
        )
        atc_count = int(
            timed(
                "atc_count_ms",
                lambda: self._bounded_locator_attached_count(atc, attach_timeout),
                0,
            )
        )
        atc_visible = False
        atc_enabled = False
        if atc_count > 0:
            atc_visible = bool(
                timed(
                    "atc_visible_check_ms",
                    lambda: atc.is_visible(
                        timeout=attach_timeout
                    ),
                    False,
                )
            )
            atc_enabled = bool(
                timed(
                    "atc_enabled_check_ms",
                    lambda: atc.is_enabled(
                        timeout=attach_timeout
                    ),
                    False,
                )
            )
        return {
            "purchase_area_count": purchase_count,
            "purchase_area_attached": True,
            "title_visible": title_visible,
            # Readiness is an existence contract; business selection retains
            # the complete available_options enumeration and exact counts.
            "color_count": 1 if color_ready else 0,
            "color_ready": color_ready,
            "size_count": int(size.get("size_option_available", 0)),
            "size_model": size.get("size_model"),
            "size_probe_status": size.get("size_probe_status", "NOT_RECORDED"),
            "size_group_detected": bool(size.get("size_group_detected", False)),
            "size_option_total": int(size.get("size_option_total", 0)),
            "normal_size_available": int(size.get("normal_size_available", 0)),
            "custom_size_present": bool(size.get("custom_size_present", False)),
            "selected_size": size.get("selected_size"),
            "candidate_group_count": int(size.get("candidate_group_count", 0)),
            "atc_count": atc_count,
            "atc_probe_skipped": False,
            "atc_visible": atc_visible,
            "atc_enabled": atc_enabled,
            "readiness_cost_ms": costs,
        }

    @staticmethod
    def _missing_readiness_conditions(snapshot: dict, phase: str = "legacy") -> list[str]:
        """Return failed gates from the canonical purchase-readiness contract."""
        conditions = (
            ("purchase_area", bool(snapshot["purchase_area_attached"])),
            ("title", bool(snapshot["title_visible"])),
            ("color", snapshot["color_count"] > 0),
            ("size", snapshot["size_count"] > 0 and (phase == "legacy" or (
                snapshot["size_group_detected"] and snapshot["normal_size_available"] > 0))),
            ("atc_visible", bool(snapshot["atc_visible"])),
            ("atc_enabled", phase == "pre_selection" or bool(snapshot["atc_enabled"])),
        )
        missing = [name for name, ready in conditions if not ready]
        if snapshot.get("color_probe_skipped") and snapshot["size_count"] == 0:
            missing = [name for name in missing if name not in {"color", "atc_visible", "atc_enabled"}]
        if snapshot.get("probe_budget_exhausted"):
            missing.append("probe_budget_exhausted")
        if snapshot.get("size_probe_status") in {"DOM_READ_ERROR", "NATIVE_PROBE_ERROR"}:
            missing.append("size_probe_error")
        if phase == "post_selection" and snapshot.get("variant_sync_status", "MATCH") != "MATCH":
            missing.append("variant_sync")
        if snapshot.get("theme_ready_status", "READY") not in {"READY", "NOT_CONFIGURED"}:
            missing.append("theme_ready")
        return missing

    @classmethod
    def _snapshot_ready(cls, snapshot: dict) -> bool:
        return not cls._missing_readiness_conditions(snapshot)

    @staticmethod
    def _emit_readiness_diagnostic(
        snapshot: dict,
        started: float,
        diagnostics_hook: Optional[Callable[[dict], None]],
    ) -> None:
        """Emit one safe snapshot without allowing diagnostics to affect flow."""
        if diagnostics_hook is None:
            return
        safe_snapshot = {
            "elapsed_ms": max(0, int((time.monotonic() - started) * 1000)),
            "poll_count": int(snapshot.get("poll_count", 0)),
            "deadline_ms": int(snapshot.get("deadline_ms", 0)),
            "last_poll_duration_ms": int(snapshot.get("last_poll_duration_ms", 0)),
            "max_poll_duration_ms": int(snapshot.get("max_poll_duration_ms", 0)),
            "purchase_area_count": int(snapshot.get("purchase_area_count", 0)),
            "purchase_area_attached": bool(snapshot["purchase_area_attached"]),
            "title_visible": bool(snapshot["title_visible"]),
            "color_count": int(snapshot["color_count"]),
            "color_ready": bool(snapshot.get("color_ready", snapshot["color_count"] > 0)),
            "size_count": int(snapshot["size_count"]),
            "size_group_detected": bool(snapshot["size_group_detected"]),
            "size_option_total": int(snapshot["size_option_total"]),
            "normal_size_available": int(snapshot["normal_size_available"]),
            "candidate_group_count": int(snapshot.get("candidate_group_count", 0)),
            "selected_size": snapshot["selected_size"],
            "selected_color": snapshot.get("selected_color"),
            "variant_sync_status": snapshot.get("variant_sync_status", "NOT_CONFIGURED"),
            "theme_ready_status": snapshot.get("theme_ready_status", "NOT_CONFIGURED"),
            "submitted_variant_id": snapshot.get("submitted_variant_id"),
            "expected_variant_id": snapshot.get("expected_variant_id"),
            "failing_conditions": list(snapshot.get("failing_conditions", [])),
            "size_model": snapshot.get("size_model") or "UNKNOWN",
            "size_probe_status": snapshot.get("size_probe_status", "NOT_RECORDED"),
            "readiness_phase": snapshot.get("readiness_phase", "legacy"),
            "slowest_component": max(snapshot.get("readiness_cost_ms") or {"NONE": 0},
                                     key=(snapshot.get("readiness_cost_ms") or {"NONE": 0}).get),
            "atc_count": int(snapshot.get("atc_count", 0)),
            "atc_probe_skipped": bool(snapshot.get("atc_probe_skipped", False)),
            "color_probe_skipped": bool(snapshot.get("color_probe_skipped", False)),
            "probe_budget_exhausted": bool(snapshot.get("probe_budget_exhausted", False)),
            "atc_visible": bool(snapshot["atc_visible"]),
            "atc_enabled": bool(snapshot["atc_enabled"]),
            "readiness_cost_ms": dict(snapshot.get("readiness_cost_ms") or {}),
        }
        try:
            diagnostics_hook(safe_snapshot)
        except Exception:
            # Instrumentation must never change the readiness result.
            pass

    def _wait_for_missing_readiness_condition(self, snapshot: dict, timeout_ms: int) -> None:
        if not snapshot["purchase_area_attached"]:
            self.purchase_area().wait_for(state="attached", timeout=timeout_ms)
        elif not snapshot["title_visible"]:
            self.title().wait_for(state="visible", timeout=timeout_ms)
        elif snapshot.get("color_probe_skipped") and snapshot["size_count"] == 0:
            self._size_resolver().wait_for_available(timeout_ms)
        elif snapshot["color_count"] == 0:
            self._wait_for_color_available(timeout_ms)
        elif snapshot["size_count"] == 0:
            self._size_resolver().wait_for_available(timeout_ms)
        elif not snapshot["atc_visible"]:
            self.add_to_cart_button().wait_for(state="visible", timeout=timeout_ms)
        elif not snapshot["atc_enabled"]:
            try:
                expect(self.add_to_cart_button()).to_be_enabled(timeout=timeout_ms)
            except AssertionError as exc:
                # Playwright's expect API reports a bounded enabled-state
                # timeout as AssertionError rather than TimeoutError.  Map it
                # to the same poll-expired path so the hard deadline remains
                # authoritative.
                raise PlaywrightTimeoutError("Add To Cart did not enable") from exc

    def _wait_for_color_available(self, timeout_ms: int) -> None:
        """Wait for a semantic color option, including hidden-radio widgets."""
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            if self.has_actionable_color(deadline=deadline):
                return
            remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
            try:
                self.color_options().first.wait_for(
                    state="attached", timeout=min(
                        remaining_ms, READINESS_POLL_QUANTUM_MS
                    )
                )
            except PlaywrightTimeoutError:
                pass
            # The bounded locator wait above is the polling quantum.  Do not
            # append a fixed sleep: doing so could consume the same remaining
            # budget twice and let one condition wait cross the hard deadline.
        raise PlaywrightTimeoutError("No actionable color option became available")

    def wait_purchase_ready(
        self,
        timeout_ms: int = 15_000,
        diagnostics_hook: Optional[Callable[[dict], None]] = None,
        *,
        phase: str = "legacy",
        expected_color: Optional[str] = None,
        expected_size: Optional[str] = None,
    ) -> tuple[int, int, bool]:
        """Wait for purchase readiness inside one hard wall-clock deadline.

        Every poll uses live locators and a bounded readiness snapshot.  The
        poll quantum is deliberately independent of diagnostics so enabling
        structured logging cannot change production timeout semantics.
        """
        if phase not in {"legacy", "pre_selection", "post_selection"}:
            raise ValueError("Unsupported readiness phase")
        if phase == "post_selection" and (not expected_color or not expected_size):
            raise ValueError("Post-selection requires the requested variant")
        started = time.monotonic()
        stable_since = None
        timeout_ms = max(0, int(timeout_ms))
        deadline = started + timeout_ms / 1000
        poll_count = 0
        last_poll_duration_ms = 0
        max_poll_duration_ms = 0
        history = []
        first_failure = None

        def record_result():
            self.last_readiness_report = {
                "stage": phase, "budget_ms": timeout_ms,
                "elapsed_ms": max(0, int((time.monotonic() - started) * 1000)),
                "poll_count": poll_count, "timeline": history,
                "first_failure": first_failure,
            }
        initial = self._empty_readiness_snapshot()
        final = initial
        had_deadline = hasattr(self, "_readiness_deadline")
        previous_deadline = getattr(self, "_readiness_deadline", None)
        self._readiness_deadline = deadline
        try:
            while True:
                remaining_ms = int(max(0, (deadline - time.monotonic()) * 1000))
                if remaining_ms <= 0:
                    break

                poll_started = time.monotonic()
                snapshot = self._readiness_snapshot()
                poll_count += 1
                snapshot = dict(snapshot)
                snapshot["readiness_phase"] = phase
                snapshot.update(self._theme_readiness_snapshot())
                if phase == "post_selection":
                    # Read actual checked state, not the resolver's early-exit
                    # availability sample (which may precede the selected radio).
                    snapshot["selected_size"] = self._safe_state(
                        lambda: self.get_selected_size(deadline=deadline), None)
                    snapshot["selected_color"] = self._safe_state(
                        lambda: self.get_selected_color(deadline=deadline), None)
                    snapshot.update(self._variant_sync_snapshot(expected_color))
                failures = self._missing_readiness_conditions(snapshot, phase)
                if phase == "post_selection":
                    for key, expected in (("selected_color", expected_color), ("selected_size", expected_size)):
                        if str(snapshot.get(key) or "").strip().casefold() != str(expected).strip().casefold():
                            failures.append(key)
                snapshot["failing_conditions"] = failures
                last_poll_duration_ms = max(0, int((time.monotonic() - poll_started) * 1000))
                max_poll_duration_ms = max(max_poll_duration_ms, last_poll_duration_ms)
                snapshot.update(
                    {
                        "poll_count": poll_count,
                        "elapsed_ms": int(
                            max(0, (time.monotonic() - started) * 1000)
                        ),
                        "deadline_ms": timeout_ms,
                        "last_poll_duration_ms": last_poll_duration_ms,
                        "max_poll_duration_ms": max_poll_duration_ms,
                    }
                )
                if poll_count == 1:
                    initial = snapshot
                final = snapshot
                if failures and first_failure is None:
                    first_failure = {"elapsed_ms": snapshot["elapsed_ms"], "conditions": failures}
                self._emit_readiness_diagnostic(snapshot, started, history.append)
                if len(history) > 12:
                    del history[1]
                self._emit_readiness_diagnostic(snapshot, started, diagnostics_hook)

                # A poll that finishes after the deadline is not a legal PASS,
                # even if its final DOM read happens to look ready.
                if time.monotonic() >= deadline:
                    break
                ready = not failures
                if ready:
                    if phase != "post_selection":
                        record_result()
                        return snapshot["color_count"], snapshot["size_count"], True
                    if stable_since is None:
                        stable_since = time.monotonic()
                    if time.monotonic() - stable_since >= 0.2:
                        record_result()
                        return snapshot["color_count"], snapshot["size_count"], True
                    # Sample the actual checked/enabled conditions throughout
                    # the stability window; this is not a blind readiness delay.
                    time.sleep(min(0.05, max(0, deadline - time.monotonic())))
                    continue
                stable_since = None
                if not [condition for condition in
                        self._missing_readiness_conditions(snapshot, phase)
                        if condition not in {"variant_sync", "theme_ready"}]:
                    time.sleep(min(0.05, max(0, deadline - time.monotonic())))
                    continue

                remaining_ms = int(
                    max(0, (deadline - time.monotonic()) * 1000)
                )
                if remaining_ms <= 0:
                    break
                try:
                    self._wait_for_missing_readiness_condition(
                        snapshot,
                        min(READINESS_POLL_QUANTUM_MS, remaining_ms),
                    )
                except PlaywrightTimeoutError:
                    pass
        finally:
            if had_deadline:
                self._readiness_deadline = previous_deadline
            else:
                try:
                    del self._readiness_deadline
                except AttributeError:
                    pass

        failing_conditions = self._missing_readiness_conditions(final, phase)
        if phase == "post_selection":
            for key, expected in (("selected_color", expected_color), ("selected_size", expected_size)):
                if str(final.get(key) or "").strip().casefold() != str(expected).strip().casefold():
                    failing_conditions.append(key)
            if not failing_conditions:
                failing_conditions.append("variant_stability")
        record_result()
        raise PurchaseAreaReadinessError(
            f"phase={phase} "
            "purchase_area_attached="
            f"{final['purchase_area_attached']} "
            f"purchase_area_count={final.get('purchase_area_count', 0)} "
            f"purchase_area_initial={initial['purchase_area_attached']} "
            f"purchase_area_final={final['purchase_area_attached']} "
            f"title_visible_initial={initial['title_visible']} "
            f"title_visible_final={final['title_visible']} "
            f"size_count_initial={initial['size_count']} "
            f"size_count_final={final['size_count']} "
            f"color_count_initial={initial['color_count']} "
            f"color_count_final={final['color_count']} "
            f"size_model={final['size_model'] or 'UNKNOWN'} "
            f"size_group_detected={final['size_group_detected']} "
            f"size_option_total={final['size_option_total']} "
            f"normal_size_available={final['normal_size_available']} "
            f"custom_size_present={final['custom_size_present']} "
            f"selected_size={final['selected_size'] or 'NONE'} "
            f"variant_sync_status={final.get('variant_sync_status', 'NOT_CONFIGURED')} "
            f"theme_ready_status={final.get('theme_ready_status', 'NOT_CONFIGURED')} "
            f"submitted_variant_id={final.get('submitted_variant_id') or 'NONE'} "
            f"expected_variant_id={final.get('expected_variant_id') or 'NONE'} "
            f"candidate_group_count={final['candidate_group_count']} "
            f"atc_visible_initial={initial['atc_visible']} "
            f"atc_visible_final={final['atc_visible']} "
            f"atc_count_initial={initial.get('atc_count', 0)} "
            f"atc_count_final={final.get('atc_count', 0)} "
            f"atc_enabled_initial={initial['atc_enabled']} "
            f"atc_enabled_final={final['atc_enabled']} "
            f"atc_visible={final['atc_visible']} "
            f"atc_enabled={final['atc_enabled']} "
            f"failing_conditions={','.join(failing_conditions) or 'NONE'} "
            f"readiness_timeout_ms={timeout_ms} "
            f"poll_count={poll_count} "
            f"elapsed_ms={int(max(0, (time.monotonic() - started) * 1000))} "
            f"deadline_ms={timeout_ms} "
            f"last_poll_duration_ms={last_poll_duration_ms} "
            f"max_poll_duration_ms={max_poll_duration_ms} "
            f"first_failing_conditions={','.join(first_failure['conditions']) if first_failure else 'NONE'} "
            f"first_failure_ms={first_failure['elapsed_ms'] if first_failure else 'NONE'} "
            f"readiness_timeline={json.dumps(history, separators=(',', ':'))}"
        )

    def validate_purchase_area(
        self, timeout_ms: Optional[int] = None, *, phase="pre_selection"
    ) -> dict:
        """Validate live purchase semantics and text under one shared deadline.

        Callers own actions and error categories. This method owns all waiting,
        including empty text during hydration and re-resolving a replaced form.
        Counts are availability lower bounds, not full option inventories.
        """
        if phase not in {"legacy", "pre_selection"}:
            raise ValueError("Purchase-area validation requires legacy or pre_selection")
        if timeout_ms is None:
            product_config = (self.site_config.get("pages") or {}).get("product") or {}
            timeout_ms = int(product_config.get("readiness_timeout_ms") or 15_000)
        timeout_ms = max(0, int(timeout_ms))
        started = time.monotonic()
        deadline = started + timeout_ms / 1000
        stages = []
        stage = "initial"

        def remaining_ms():
            remaining = int((deadline - time.monotonic()) * 1000)
            if remaining <= 0:
                raise PurchaseAreaReadinessError("failing_conditions=validation_deadline")
            return remaining

        @contextmanager
        def timed_stage(name):
            nonlocal stage
            stage = name
            stage_started = time.monotonic()
            entry = {"stage": name, "budget_ms": max(0, int((deadline - stage_started) * 1000))}
            stages.append(entry)
            try:
                yield
            finally:
                entry["elapsed_ms"] = max(0, int((time.monotonic() - stage_started) * 1000))

        def read_text():
            # Fresh locators and a bounded probe for each read; zero must never
            # reach Playwright, where it means an unlimited timeout.
            title = self.title().inner_text(timeout=min(READINESS_SNAPSHOT_PROBE_TIMEOUT_MS, remaining_ms())).strip()
            price = self.price().inner_text(timeout=min(READINESS_SNAPSHOT_PROBE_TIMEOUT_MS, remaining_ms())).strip()
            remaining_ms()
            return title, price

        try:
            with timed_stage("initial"):
                self.wait_purchase_ready(timeout_ms=remaining_ms(), phase=phase)
            # A theme can replace its purchase form while title/price hydrate.
            # Confirm availability again, then read text from that current DOM.
            while True:
                with timed_stage("title_price"):
                    while True:
                        try:
                            title, price = read_text()
                            if title and price:
                                break
                        except PlaywrightTimeoutError:
                            pass
                        time.sleep(min(0.05, remaining_ms() / 1000))
                with timed_stage("confirmation"):
                    snapshot = {}
                    colors, sizes, _available = self.wait_purchase_ready(
                        timeout_ms=remaining_ms(), phase=phase, diagnostics_hook=snapshot.update)
                    remaining_ms()
                    try:
                        title, price = read_text()
                    except PlaywrightTimeoutError:
                        title = price = ""
                if title and price:
                    break
                # Retry within the original budget, retaining bounded stages.
                if len(stages) > 11:
                    del stages[1:3]
        except (PurchaseAreaReadinessError, PlaywrightTimeoutError) as exc:
            raise PurchaseAreaReadinessError(
                f"phase={phase} validation_stage={stage} validation_timeout_ms={timeout_ms} "
                f"validation_elapsed_ms={int((time.monotonic() - started) * 1000)} "
                f"readiness_stages={json.dumps(stages, separators=(',', ':'))} {exc}"
            ) from exc
        return {"title": title, "price": price, "colors": colors, "sizes": sizes,
                "atc_enabled": snapshot["atc_enabled"], "readiness_stages": stages}

    def _find_option(self, options, value: str, missing_msg: str):
        """按值查找可用选项，找不到抛出明确异常。"""
        config = self._color_option_control_config()
        try:
            total = int(options.count())
        except Exception:
            total = 0
        for index in range(total):
            radio = options.nth(index)
            try:
                option_value = self._radio_value(radio)
            except Exception:
                continue
            if option_value != value:
                continue
            try:
                control = self._color_option_control_if_available(
                    radio, config, timeout_ms=None
                )
            except Exception:
                control = None
            if control is not None:
                return radio
        raise LookupError(missing_msg)

    def first_available_color(self) -> str:
        """返回第一个未选中的可用颜色，或已选中的可用颜色。"""
        if self._color_control_strategy() == "grouped_picker":
            return self._grouped_first_available_color()
        available = self.available_options(
            self.color_options(), self._color_option_control_config()
        )
        for v, radio in available:
            if not radio.is_checked():
                return v
        for v, radio in available:
            if radio.is_checked():
                return v
        raise RuntimeError("No available color option to select")

    def first_available_size(self) -> str:
        """返回第一个可见可用的普通尺码值（排除 Free Custom Size）。"""
        try:
            return self._size_resolver().first_available_value()
        except SizeGroupNotFoundError as exc:
            raise RuntimeError("No available normal size option to select") from exc

    def select_color(
        self, value: Optional[str] = None, *, deadline: Optional[float] = None
    ) -> str:
        """选择颜色。

        未指定 value 时优先选择第一个可见可用且未选中的颜色；
        若没有未选项，则接受当前已选且可用的颜色。
        主题可以把点击绑定在 radio 的可见关联控件上；隐藏 radio
        不直接执行 check/JS click，而是走真实用户控件点击，
        再用 radio.checked 验证选择生效。已选且可用时不重复点击。

        A variant selection can replace the colour subtree while the theme
        repaints (observed on mobile WebKit). One bounded re-resolve keeps that
        transient from failing the business step; semantic failures surface on
        the second attempt.
        """
        self._wait_theme_ready()
        strategy = self._color_control_strategy()
        if strategy == "grouped_picker":
            return self._select_grouped_color(value)
        if value is not None:
            # Already-selected colours need no click; validate availability
            # with one atomic DOM task and one native disabled check instead
            # of walking every associated-label protocol read.
            config = self._color_option_control_config()
            options = self.color_options(strategy)
            snapshot = self._color_option_snapshot(options)
            if snapshot is not None:
                checked_index = next(
                    (
                        index
                        for index, (option_value, checked) in enumerate(snapshot)
                        if checked and option_value == value
                    ),
                    None,
                )
                if checked_index is not None:
                    try:
                        candidates = self._actionable_color_indices(options, config)
                    except Exception as exc:
                        category = browser_failure_category(exc)
                        if category:
                            raise BrowserTargetError(
                                category, f"{category}: browser target unavailable"
                            ) from exc
                        candidates = []
                    if checked_index in candidates:
                        timeout = None if deadline is None else max(
                            1, int(max(0, (deadline - time.monotonic()) * 1000))
                        )
                        try:
                            disabled = options.nth(checked_index).is_disabled(
                                timeout=timeout
                            )
                        except Exception as exc:
                            category = browser_failure_category(exc)
                            if category:
                                raise BrowserTargetError(
                                    category, f"{category}: browser target unavailable"
                                ) from exc
                            disabled = True
                        if not disabled:
                            return value

        last_error: Optional[Exception] = None
        for attempt in range(2):
            try:
                requested = value
                if requested is None:
                    requested = self.first_available_color()
                radio = self._find_option(
                    self.color_options(strategy), requested,
                    f"Color option not found: {requested}",
                )
                if radio.is_checked():
                    return requested
                control = self._option_control(
                    radio, self._color_option_control_config()
                )
                if control is None:
                    raise RuntimeError(
                        f"Color option has no actionable control: {requested}"
                    )
                control.click()
                if not radio.is_checked():
                    raise RuntimeError(
                        f"Color selection did not take effect: {requested}"
                    )
                return requested
            except PlaywrightTimeoutError as exc:
                last_error = exc
                if attempt == 0:
                    self.page.wait_for_timeout(300)
                    continue
                raise
        raise last_error  # pragma: no cover - the loop always returns or raises

    def select_size(self, value: Optional[str] = None) -> str:
        """选择一个可用的普通尺码。

        未指定 value 时自动选择第一个可见且可用的普通尺码，
        并排除 Free Custom Size。
        """
        if value is None:
            value = self.first_available_size()
        return self._size_resolver().select(value)

    def _selected_color_dom(
        self, strategy: str, timeout_ms: Optional[int] = None
    ) -> Optional[str]:
        group = self.color_group(strategy=strategy)
        selector = self._color_option_selector(strategy)
        return group.evaluate(
            r"""(root, selector) => {
                const radios = Array.from(root.querySelectorAll(selector));
                for (const el of radios) {
                    if (!el.checked) continue;
                    let value = (el.getAttribute('value') || '').trim();
                    if (!value) {
                        const label = el.closest('label');
                        if (label && label.textContent) value = label.textContent.trim();
                        else if (el.parentElement) value = el.parentElement.textContent.trim();
                    }
                    if (value) return value;
                }
                return null;
            }""",
            selector,
            timeout=timeout_ms,
        )

    def get_selected_color(self, *, deadline: Optional[float] = None) -> Optional[str]:
        """返回当前选中的颜色值（radio.checked 或 grouped choice is-selected）。"""
        strategy = self._color_control_strategy()
        if strategy == "grouped_picker":
            return self._grouped_selected_value()
        if deadline is None:
            snapshot = self._color_option_snapshot(self.color_options(strategy))
            if snapshot is not None:
                for value, checked in snapshot:
                    if checked and value:
                        return value
                return None
        else:
            if time.monotonic() >= deadline:
                return None
            timeout_ms = max(1, int(max(0, (deadline - time.monotonic()) * 1000)))
            try:
                return self._selected_color_dom(strategy, timeout_ms)
            except Exception as exc:
                category = browser_failure_category(exc)
                if category:
                    raise BrowserTargetError(
                        category, f"{category}: browser target unavailable"
                    ) from exc
                return None
        for i in range(self.color_options(strategy).count()):
            if deadline is not None and time.monotonic() >= deadline:
                return None
            radio = self.color_options(strategy).nth(i)
            timeout = None if deadline is None else max(1, min(250, int((deadline - time.monotonic()) * 1000)))
            if radio.is_checked(timeout=timeout):
                return self._radio_value(radio, timeout_ms=timeout) or None
        return None

    def get_selected_size(self, *, deadline: Optional[float] = None) -> Optional[str]:
        """返回当前选中的尺码值（基于 radio.checked 真实表单状态）。"""
        try:
            return self._size_resolver().selected_value(deadline=deadline)
        except SizeGroupNotFoundError:
            return None

    # ------------------------------------------------------- variant selection
    VARIANT_SELECTION_TIMEOUT_MS = 45_000
    VARIANT_COMBINATION_PROBE_MS = 15_000
    VARIANT_SIZE_GROUP_WAIT_MS = 5_000
    MAX_VARIANT_ATTEMPTS = 64
    MAX_VARIANT_COLORS = 24

    @staticmethod
    def _option_name_kind(name: object) -> str:
        normalized = str(name or "").strip().lower()
        if not normalized:
            return "unknown"
        if (
            normalized.startswith("properties[")
            or normalized.startswith("properties.")
            or normalized.startswith("line_item_properties")
        ):
            return "plugin"
        if normalized in {"color", "colour", "size", "option1", "option2", "option3"}:
            return "variant"
        if normalized.startswith(("options[", "options.")):
            return "variant"
        return "unknown"

    @staticmethod
    def _input_names(locator, limit: int = 40) -> list[str]:
        names: list[str] = []
        try:
            total = min(int(locator.count()), limit)
        except Exception:
            return names
        for index in range(total):
            try:
                name = locator.nth(index).get_attribute("name", timeout=300)
            except Exception:
                continue
            value = str(name or "").strip()
            if value and value not in names:
                names.append(value)
        return names

    @staticmethod
    def _axis_from_names(names: list[str]) -> tuple[str, str]:
        if not names:
            return "unknown", "no_option_input_names"
        kinds = {ProductPage._option_name_kind(name) for name in names}
        if kinds == {"plugin"}:
            return "plugin", "properties_option_inputs"
        if kinds == {"variant"}:
            return "variant", "native_or_variant_option_inputs"
        if kinds == {"unknown"}:
            return "unknown", "unrecognized_option_inputs"
        return "mixed", "mixed_option_inputs"

    def _classify_color_axis(self) -> tuple[str, str]:
        if self._color_control_strategy() == "grouped_picker":
            return "variant", "grouped_variant_color_picker"
        try:
            names = self._input_names(self.color_options())
        except Exception:
            names = []
        if not names:
            try:
                names = self._input_names(
                    self.color_group().locator('input[type="radio"]')
                )
            except Exception:
                names = []
        return self._axis_from_names(names)

    def _classify_size_axis(self) -> tuple[str, str]:
        try:
            resolver = self._size_resolver()
            group = resolver.require_group()
            names = self._input_names(
                group.locator.locator(group.option_selector)
            )
        except Exception:
            return "unknown", "no_recognized_size_group"
        return self._axis_from_names(names)

    def probe_option_model(self) -> dict:
        """Classify the active user-facing control model from form semantics.

        DOM styling alone is never used.  Active option input names distinguish
        plugin line-item properties (``properties[...]``) from native variant
        controls; grouped variant color pickers and configured radio groups use
        the configured active control scope, so a single native Color
        placeholder outside a plugin Color picker does not change P2.
        """
        color_axis, color_evidence = self._classify_color_axis()
        size_axis, size_evidence = self._classify_size_axis()
        model = {
            ("variant", "plugin"): "color_variant_size_plugin",
            ("plugin", "plugin"): "color_size_plugin",
            ("variant", "variant"): "color_size_variant",
        }.get((color_axis, size_axis))
        if model:
            confidence = "HIGH"
        elif color_axis in {"unknown", "mixed"} or size_axis in {"unknown", "mixed"}:
            confidence = "LOW"
        else:
            confidence = "HIGH"
        return {
            "detected": model or "UNKNOWN",
            "confidence": confidence,
            "color_axis": color_axis,
            "size_axis": size_axis,
            "evidence": [color_evidence, size_evidence],
        }

    def verify_option_model(self, declared_model: Optional[str]) -> dict:
        declared = str(declared_model or "").strip()
        probe = self.probe_option_model()
        detected = probe["detected"]
        if probe["confidence"] != "HIGH" or detected == "UNKNOWN":
            status = "UNCONFIRMED"
        elif not declared or declared == "legacy":
            status = "UNCONFIRMED"
        elif declared == detected:
            status = "MATCH"
        else:
            status = "MISMATCH"
        return {**probe, "declared": declared or None, "status": status}

    def _grouped_available_colors(self) -> list[str]:
        # Choices are rendered in the DOM even while the panel is closed.
        # Reading them without opening the overlay avoids both a slow picker
        # initialization and the panel intercepting the following size click.
        try:
            snapshot = self._grouped_choice_snapshot()
        except Exception:
            snapshot = []
        values: list[str] = []
        selected_value = ""
        for item in snapshot:
            if not isinstance(item, dict) or item.get("disabled"):
                continue
            value = str(item.get("value") or "").strip()
            if not value or value in values:
                continue
            values.append(value)
            if item.get("selected") and not selected_value:
                selected_value = value
        if selected_value:
            values = [selected_value] + [value for value in values if value != selected_value]
        return values

    def _color_option_snapshot(self, options=None) -> Optional[list[tuple[str, bool]]]:
        """Read color values/checked state for every radio in one DOM task."""
        try:
            locator = options if options is not None else self.color_options()
            raw = locator.evaluate_all(r"""els => els.map(el => {
                const attribute = el.getAttribute('value');
                let value = attribute && attribute.trim() ? attribute.trim() : '';
                if (!value) {
                    const label = el.closest('label');
                    if (label && label.textContent) value = label.textContent.trim();
                    else if (el.parentElement) value = el.parentElement.textContent.trim();
                }
                return {value: value, checked: !!el.checked};
            })""")
        except Exception:
            return None
        if not isinstance(raw, list):
            return None
        entries: list[tuple[str, bool]] = []
        for item in raw:
            if not isinstance(item, dict):
                return None
            entries.append(
                (str(item.get("value") or "").strip(), bool(item.get("checked")))
            )
        return entries

    def _iter_available_color_values(
        self, limit: Optional[int] = None, *, deadline: Optional[float] = None
    ):
        """Yield available colors lazily with one atomic probe per candidate wave."""
        if limit is not None and limit <= 0:
            return
        strategy = self._color_control_strategy()
        if strategy == "grouped_picker":
            values = self._grouped_available_colors()
            if limit is not None:
                values = values[:limit]
            for value in values:
                yield value
            return
        yielded: list[str] = []
        config = self._color_option_control_config()
        while limit is None or len(yielded) < limit:
            if deadline is not None and time.monotonic() >= deadline:
                return
            options = self.color_options(strategy)
            snapshot = self._color_option_snapshot(options)
            if snapshot is None:
                try:
                    available = self.available_options(options, config)
                except (PlaywrightTimeoutError, RuntimeError, LookupError):
                    available = []
                selected_values: list[str] = []
                other_values: list[str] = []
                for value, radio in available:
                    normalized = str(value or "").strip()
                    if not normalized:
                        continue
                    try:
                        checked = bool(radio.is_checked())
                    except Exception:
                        checked = False
                    bucket = selected_values if checked else other_values
                    if normalized not in bucket:
                        bucket.append(normalized)
                for value in selected_values + [
                    item for item in other_values if item not in selected_values
                ]:
                    if value in yielded:
                        continue
                    if limit is not None and len(yielded) >= limit:
                        return
                    yielded.append(value)
                    yield value
                return
            if not snapshot:
                return
            checked_index = next(
                (i for i, (_, checked) in enumerate(snapshot) if checked), None
            )
            order = range(len(snapshot))
            if checked_index is not None:
                order = [checked_index] + [
                    i for i in range(len(snapshot)) if i != checked_index
                ]
            try:
                candidates = self._actionable_color_indices(options, config)
            except Exception as exc:
                category = browser_failure_category(exc)
                if category:
                    raise BrowserTargetError(
                        category, f"{category}: browser target unavailable"
                    ) from exc
                return
            candidate_set = set(candidates)
            found: Optional[str] = None
            for index in order:
                value = snapshot[index][0]
                if not value or value in yielded or index not in candidate_set:
                    continue
                if deadline is not None and time.monotonic() >= deadline:
                    return
                timeout = None if deadline is None else max(
                    1, int(max(0, (deadline - time.monotonic()) * 1000))
                )
                try:
                    if options.nth(index).is_disabled(timeout=timeout):
                        continue
                except Exception as exc:
                    category = browser_failure_category(exc)
                    if category:
                        raise BrowserTargetError(
                            category, f"{category}: browser target unavailable"
                        ) from exc
                    continue
                found = value
                break
            if found is None:
                return
            yielded.append(found)
            yield found

    def _available_color_values(self) -> list[str]:
        return list(self._iter_available_color_values())

    def _iter_available_size_values(self, deadline: float):
        resolver = self._size_resolver()
        try:
            for value in resolver.iter_normal_available_values(
                deadline=deadline,
                wait_timeout_ms=self.VARIANT_SIZE_GROUP_WAIT_MS,
            ):
                yield value
        except BrowserTargetError:
            raise
        except (PlaywrightTimeoutError, RuntimeError, LookupError):
            return

    def _available_size_values(self, deadline: float) -> list[str]:
        return list(self._iter_available_size_values(deadline))

    @staticmethod
    def _bounded_conditions(error: Exception, readiness_report: Optional[dict]) -> list[str]:
        conditions: list[str] = []
        report = readiness_report if isinstance(readiness_report, dict) else {}
        first = report.get("first_failure") if isinstance(report.get("first_failure"), dict) else None
        if first and isinstance(first.get("conditions"), list):
            conditions = [str(item) for item in first["conditions"]]
        if not conditions:
            match = re.search(r"failing_conditions=([^\\s]+)", str(error))
            if match:
                conditions = [
                    item for item in match.group(1).split(",")
                    if item and item.upper() != "NONE"
                ]
        return sorted(set(conditions))[:10]

    def select_purchasable_variant(
        self, *, timeout_ms: Optional[int] = None
    ) -> tuple[str, str]:
        """Select the first color/size combination that passes post-selection.

        Only option controls are clicked; Add To Cart is never touched.  Each
        failed combination consumes a short probe window from one shared
        deadline instead of a fresh readiness timeout.  Infrastructure errors
        from the selected option controls propagate unchanged.
        """
        started = time.monotonic()
        configured = None
        try:
            product_config = self.page_config()
            configured = product_config.get("variant_selection_timeout_ms")
        except Exception:
            configured = None
        if timeout_ms is None:
            if type(configured) is int and 100 <= configured <= 120000:
                budget_ms = configured
            else:
                budget_ms = self.VARIANT_SELECTION_TIMEOUT_MS
        else:
            budget_ms = max(0, int(timeout_ms))
        deadline = started + budget_ms / 1000.0
        report: dict = {
            "budget_ms": budget_ms,
            "elapsed_ms": 0,
            "colors_considered": 0,
            "sizes_considered": 0,
            "attempts": [],
            "selected": None,
            "status": "NO_PURCHASABLE_VARIANT",
        }
        self.last_variant_selection_report = report

        colors = self._iter_available_color_values(
            self.MAX_VARIANT_COLORS, deadline=deadline
        )
        attempts = 0
        for color_index, color in enumerate(colors):
            if time.monotonic() >= deadline or attempts >= self.MAX_VARIANT_ATTEMPTS:
                break
            report["colors_considered"] += 1
            try:
                selected_color = self.select_color(color, deadline=deadline)
            except (PlaywrightTimeoutError, RuntimeError, LookupError) as exc:
                report["attempts"].append(
                    {
                        "color_index": color_index + 1,
                        "size_index": 0,
                        "failing_conditions": [type(exc).__name__],
                    }
                )
                continue
            except PurchaseAreaReadinessError:
                raise
            try:
                sizes = self._iter_available_size_values(deadline)
            except (PlaywrightTimeoutError, RuntimeError, LookupError):
                report["attempts"].append(
                    {
                        "color_index": color_index + 1,
                        "size_index": 0,
                        "failing_conditions": ["no_available_size"],
                    }
                )
                continue
            saw_size = False
            for size_index, size in enumerate(sizes):
                saw_size = True
                if time.monotonic() >= deadline or attempts >= self.MAX_VARIANT_ATTEMPTS:
                    break
                attempts += 1
                report["sizes_considered"] += 1
                try:
                    selected_size = self.select_size(size)
                except (PlaywrightTimeoutError, RuntimeError, LookupError) as exc:
                    report["attempts"].append(
                        {
                            "color_index": color_index + 1,
                            "size_index": size_index + 1,
                            "failing_conditions": [type(exc).__name__],
                        }
                    )
                    continue
                remaining_ms = int((deadline - time.monotonic()) * 1000)
                if remaining_ms <= 0:
                    break
                probe_ms = max(1, min(self.VARIANT_COMBINATION_PROBE_MS, remaining_ms))
                try:
                    self.wait_purchase_ready(
                        timeout_ms=probe_ms,
                        phase="post_selection",
                        expected_color=selected_color,
                        expected_size=selected_size,
                    )
                except PurchaseAreaReadinessError as exc:
                    conditions = self._bounded_conditions(
                        exc, getattr(self, "last_readiness_report", None)
                    )
                    report["attempts"].append(
                        {
                            "color_index": color_index + 1,
                            "size_index": size_index + 1,
                            "failing_conditions": conditions or ["post_selection_not_ready"],
                        }
                    )
                    continue
                report["status"] = "SELECTED"
                report["selected"] = {
                    "color": selected_color,
                    "size": selected_size,
                    "attempt": attempts,
                }
                report["elapsed_ms"] = int((time.monotonic() - started) * 1000)
                return selected_color, selected_size
            if not saw_size:
                report["attempts"].append(
                    {
                        "color_index": color_index + 1,
                        "size_index": 0,
                        "failing_conditions": ["no_available_size"],
                    }
                )
                continue

        report["elapsed_ms"] = int((time.monotonic() - started) * 1000)
        report["attempts"] = report["attempts"][: self.MAX_VARIANT_ATTEMPTS]
        raise NoPurchasableVariantError(
            "NO_PURCHASABLE_VARIANT "
            f"colors_considered={report['colors_considered']} "
            f"sizes_considered={report['sizes_considered']} "
            f"attempts={len(report['attempts'])} "
            f"elapsed_ms={report['elapsed_ms']}",
            report,
        )
