"""配置驱动的购物车抽屉页面对象。

封装抽屉状态、商品信息、数量读取、商品移除与空购物车状态判断。

业务断言由上层 Flow / Case Runner 负责，本模块仅提供页面操作能力。
"""

from __future__ import annotations

import re
import time
from typing import Optional
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import expect

from pages.base_page import BasePage
from pages.home_page import HomePage
from utils.actionability import ElementObscuredError
from utils.case_trace import mark_recovered, step

DRAWER_OPEN_TIMEOUT_MS = 15_000
# Themes can schedule the promotion dialog one or more frames after the cart
# change response. Observe one bounded grace window before deciding that no
# dialog will appear; this is not a fixed sleep on sites without the selector.
PROMOTION_GIFT_APPEARANCE_GRACE_MS = 5_000
PROMOTION_GIFT_POLL_MS = 50
QUANTITY_CLICK_TRIAL_TIMEOUT_MS = 5_000
QUANTITY_CLICK_TIMEOUT_MS = 8_000
# Shopify themes expose the same AJAX cart mutation through either endpoint.
# Symmetry (Monlaura) uses POST /cart/update.js for quantity and remove;
# other themes use POST /cart/change(.js). Both return the same cart payload.
CART_MUTATION_PATH_MARKERS = ("/cart/change", "/cart/update")


def is_cart_mutation_response(response) -> bool:
    """Return whether a response is a successful-path POST cart mutation."""
    url = str(getattr(response, "url", "") or "")
    request = getattr(response, "request", None)
    method = str(getattr(request, "method", "") or "").upper()
    return method == "POST" and any(
        marker in url for marker in CART_MUTATION_PATH_MARKERS
    )


class CartDrawer(BasePage):
    """购物车抽屉对象：打开状态、商品信息、数量、移除与空状态。"""

    PAGE_NAME = "cart"  # drawer/cart_item/quantity/remove 选择器位于 cart 页配置下

    # ------------------------------------------------------------ 打开状态
    def drawer(self):
        """返回抽屉容器定位器。"""
        return self.locator("drawer").first

    def is_open(self) -> bool:
        return self.locator("drawer_open").count() > 0

    def wait_open(self, timeout: int = DRAWER_OPEN_TIMEOUT_MS) -> None:
        """等待配置的抽屉打开状态。"""
        expect(self.locator("drawer_open").first).to_be_visible(timeout=timeout)

    # ----------------------------------------------------------------- 商品项
    def cart_items(self):
        """返回抽屉内商品行定位器集合。"""
        item_sel = self.resolve_selector("cart_item")["value"]
        try:
            drawer = self.drawer()
            if drawer.count():
                return drawer.locator(item_sel)
        except Exception:
            # Minimal synthetic/legacy profiles may only declare cart_item;
            # retain the page-level lookup used by the original object.
            pass
        return self.page.locator(item_sel)

    def wait_item(self, timeout: int = 10_000) -> None:
        """等待抽屉内至少渲染出一个商品行。"""
        self.cart_items().first.wait_for(state="attached", timeout=timeout)

    def item_count(self) -> int:
        """返回抽屉内商品行数量。"""
        return self.cart_items().count()

    def wait_item_count(self, count: int, timeout: int = 10_000) -> None:
        """等待抽屉商品行达到指定数量（AJAX 重渲染后的稳定点）。"""
        expect(self.cart_items()).to_have_count(count, timeout=timeout)

    def find_item_index_by_product_path(self, product_path: str) -> int:
        """按商品路径精确查找购物车行（比标题更可靠）。"""
        wanted = urlparse(str(product_path or "")).path.rstrip("/")
        for index in range(self.item_count()):
            actual = urlparse(str(self.get_item_identity(index).get("product_path") or "")).path.rstrip("/")
            if wanted and actual == wanted:
                return index
        raise IndexError(f"cart item product path not found: {product_path!r}")

    def _item(self, index: int = 0):
        items = self.cart_items()
        total = items.count()
        if index < 0 or index >= total:
            raise IndexError(f"Cart item index out of range: {index} (item_count={total})")
        return items.nth(index)

    def _item_locator(self, index: int, selector_name: str, fallback: str):
        """Resolve a configured item control relative to one cart row.

        The fallback keeps the public PageObject compatible with legacy site
        profiles while allowing each site to provide a stable selector-first
        contract for its own cart markup.
        """
        item = self._item(index)
        try:
            selector = self.resolve_selector(selector_name)["value"]
        except Exception:
            selector = fallback
        locator = item.locator(selector).first
        if locator.count() == 0 and selector != fallback:
            locator = item.locator(fallback).first
        return locator

    def get_item_title(self, index: int = 0) -> str:
        """返回第 index 个商品行的标题文本。"""
        item = self._item(index)
        name = self._item_locator(index, "item_title", ".cart__item-name")
        if name.count():
            return name.inner_text().strip()
        return item.locator("a[href*='/products/']").first.inner_text().strip()

    def get_item_color(self, index: int = 0) -> str:
        """返回第 index 个商品行的颜色值（如 "Color: Pink" → "Pink"）。"""
        return self._variant_part(self._item(index), "color")

    def get_item_size(self, index: int = 0) -> str:
        """返回第 index 个商品行的尺码值（如 "Size: 2" → "2"）。"""
        return self._variant_part(self._item(index), "size")

    def get_item_quantity(self, index: int = 0) -> str:
        """返回第 index 个商品行的实时数量 property。"""
        qty = self._item_locator(index, "quantity_input", 'input[name="updates[]"]')
        if qty.count() == 0:
            return ""
        return qty.input_value()

    def get_item_quantity_snapshot(self, index: int = 0) -> dict:
        """同时读取静态 value attribute 与实时 input value property。"""
        qty = self.quantity_input(index)
        if qty.count() == 0:
            return {"value_attribute": None, "input_value": ""}
        return {
            "value_attribute": qty.get_attribute("value"),
            "input_value": qty.input_value(),
        }

    def get_item_identity(self, index: int = 0) -> dict:
        """读取购物车行的脱敏身份线索，不记录标题或完整 URL。"""
        item = self._item(index)
        qty = self.quantity_input(index)
        identity = {"ui_index": index}
        for prefix, locator in (("row", item), ("input", qty)):
            for attr in (
                "id",
                "data-id",
                "data-key",
                "data-line-key",
                "data-cart-item-key",
                "data-variant-id",
            ):
                value = locator.get_attribute(attr)
                if value:
                    identity[f"{prefix}_{attr.replace('-', '_')}"] = value

        product_link = item.locator("a[href*='/products/']").first
        if product_link.count():
            href = product_link.get_attribute("href") or ""
            parsed = urlparse(href)
            if parsed.path:
                identity["product_path"] = parsed.path
            variant = (parse_qs(parsed.query).get("variant") or [None])[0]
            if variant:
                identity["product_url_variant_id"] = variant
        return identity

    @classmethod
    def _parse_label_value(cls, text: str, key: str | None = None) -> str:
        """解析 "Color: Pink" / "Size:\\n 2" → "Pink" / "2"（精确取值，不做模糊匹配）。"""
        import re

        if key is not None:
            return cls._extract_labeled_property(text, key)
        m = re.match(r"^\s*([^:]+):\s*(.*)$", text, re.DOTALL)
        if not m:
            return ""
        return " ".join(m.group(2).split())

    @staticmethod
    def _following_property_label(text: str):
        """Return the start of a property label suffix before the next colon.

        Shopify themes commonly render several ``Label: Value`` pairs in one
        text node. Known variant labels are matched exactly; a title-cased
        multi-word suffix also lets unrelated properties (for example,
        ``Rush Order``) terminate the preceding value.
        """
        import re

        value = text.rstrip()
        # Treat Custom Size as a distinct property boundary. It must stop a
        # preceding value without satisfying a request for the variant Size.
        custom_size = re.search(r"(?<!\S)Custom\s+Size\s*$", value, re.IGNORECASE)
        if custom_size:
            return custom_size.start()
        for label in ("Colour", "Color", "Size"):
            match = re.search(
                rf"(?<!\S)(?P<label>{re.escape(label)})\s*$",
                value,
                re.IGNORECASE,
            )
            if match:
                return match.start("label")

        match = re.search(
            r"(?<!\S)(?P<label>[A-Z][a-z][A-Za-z0-9'’&/.-]*(?:\s+[A-Z][a-z][A-Za-z0-9'’&/.-]*)*)\s*$",
            value,
        )
        return match.start("label") if match else None

    @classmethod
    def _extract_labeled_property(cls, text: str, key: str) -> str:
        """Extract one exact property from combined or separate label/value text.

        The first property must occupy the full text before its colon. Later
        properties are recognized as exact known-label suffixes immediately
        before their colon, so ``Custom Size`` and ``Color Family`` do not
        satisfy a request for ``Size`` or ``Color``.
        """
        import re

        aliases = {
            "color": {"color", "colour"},
            "colour": {"color", "colour"},
            "size": {"size"},
        }
        wanted = aliases.get(" ".join(str(key).split()).casefold(), {
            " ".join(str(key).split()).casefold()
        })
        parts = str(text or "").split(":")
        # Subsequent labels are meaningful only when the metadata begins with
        # a variant-related label. This prevents prose such as
        # ``Description: Multi Color Size: XL`` from becoming variant data,
        # while still allowing a later exact field after ``Custom Size`` or
        # ``Color Family`` metadata.
        has_variant_label_hint = bool(
            re.search(r"(?<!\w)(?:color|colour|size)(?!\w)", parts[0], re.IGNORECASE)
        )

        def matches(label: str) -> bool:
            return " ".join(label.split()).casefold() in wanted

        values = []
        for index in range(len(parts) - 1):
            segment = parts[index]
            if index == 0:
                # At the beginning, compare the complete label, not a suffix
                # embedded in a longer name such as ``Custom Size``.
                if not matches(segment):
                    continue
            else:
                if not has_variant_label_hint:
                    continue
                label_start = cls._following_property_label(segment)
                if label_start is None or not matches(segment[label_start:]):
                    continue
                # ``Custom Size: M`` is a separate property, not a variant
                # Size. A following explicit ``Size:`` remains eligible.
                prefix = segment[:label_start]
                if "size" in wanted and re.search(r"\bcustom\s*$", prefix, re.IGNORECASE):
                    continue

            value = parts[index + 1]
            if index + 2 < len(parts):
                following_label_start = cls._following_property_label(value)
                if following_label_start is not None:
                    value = value[:following_label_start]
            values.append(" ".join(re.sub(r"\s+", " ", value).split()))
        return values[0] if len(values) == 1 else ""

    def _variant_part(self, item, key: str) -> str:
        """从商品行的变体元数据容器读取变体行文本。"""
        try:
            selector = self.resolve_selector("variant_properties")["value"]
        except Exception:
            selector = ".cart__item--variants, .cart__item--properties"
        containers = item.locator(selector)
        if containers.count() == 0 and selector != ".cart__item--variants, .cart__item--properties":
            containers = item.locator(".cart__item--variants, .cart__item--properties")
        for i in range(containers.count()):
            try:
                # The drawer can rerender between count() and a row read while
                # the second cart line is being inserted. Keep the read bounded
                # and skip a node that disappeared instead of waiting 45s on a
                # stale index.
                text = containers.nth(i).inner_text(timeout=3_000)
            except Exception:
                continue
            value = self._parse_label_value(text, key)
            if value:
                return value
        return ""

    def remove_item(self, index: int = 0) -> None:
        """通过真实 UI 点击第 index 个商品行的移除控件。"""
        with step("cart.remove_item", index=index):
            remove = self._item_locator(
                index,
                "remove",
                ".cart__remove, .cart__remove-button, a[href*='/cart/change'], button[name='remove']",
            )
            if remove.count() == 0:
                raise RuntimeError(f"No remove control found on cart item {index}")
            remove.click()

    # ------------------------------------------------------------ Checkout
    def checkout_button(self):
        """返回标准 Checkout 按钮定位器（button[name=checkout]，排除快捷支付）。"""
        selector = self.resolve_selector("checkout_button")["value"]
        button = self.drawer().locator(selector).first
        if button.count() == 0:
            # Backward-compatible fallback for profiles that stored a fully
            # scoped selector such as ``#CartDrawer button[name=checkout]``.
            button = self.locator("checkout_button").first
        return button

    def checkout(self) -> None:
        """通过抽屉内标准 Checkout 控件进入 Shopify Checkout（真实 UI 点击）。"""
        with step("cart.checkout"):
            self.ensure_drawer_ready()
            btn = self.checkout_button()
            if not (btn.count() and btn.is_visible() and btn.is_enabled()):
                raise RuntimeError("standard checkout button not available")
            from utils.request_boundary import run_navigation
            run_navigation(self.page, btn.click)

    # ------------------------------------------------------------ 数量控件
    def quantity_input(self, index: int = 0):
        """返回第 index 个商品行的数量输入框定位器。"""
        sel = self.resolve_selector("quantity_input")["value"]
        return self._item(index).locator(sel).first

    def quantity_increase_button(self, index: int = 0):
        """返回第 index 个商品行的数量 + 按钮定位器。"""
        sel = self.resolve_selector("quantity_plus")["value"]
        return self._item(index).locator(sel).first

    def quantity_decrease_button(self, index: int = 0):
        """返回第 index 个商品行的数量 - 按钮定位器。"""
        sel = self.resolve_selector("quantity_minus")["value"]
        return self._item(index).locator(sel).first

    def increase_quantity(self, index: int = 0) -> None:
        """真实 UI 点击 + 并等待数量更新请求完成与 DOM 变化。"""
        with step("cart.increase_quantity", index=index):
            self.ensure_drawer_ready()
            btn = self.quantity_increase_button(index)
            if not (btn.count() and btn.is_visible() and btn.is_enabled()):
                raise RuntimeError("quantity increase button not available")
            before = self.get_item_quantity(index)
            self._click_quantity_control(btn, index, before)

    def decrease_quantity(self, index: int = 0) -> None:
        """真实 UI 点击 - 并等待数量更新请求完成与 DOM 变化。"""
        with step("cart.decrease_quantity", index=index):
            self.ensure_drawer_ready()
            btn = self.quantity_decrease_button(index)
            if not (btn.count() and btn.is_visible()):
                raise RuntimeError("quantity decrease button not available")
            if btn.is_disabled():
                raise RuntimeError("quantity decrease button is disabled")
            before = self.get_item_quantity(index)
            self._click_quantity_control(btn, index, before)

    def _promotion_dialog_visible(self) -> bool:
        selectors = self.page_config().get("selectors") or {}
        if not selectors.get("promotion_gift_dismiss"):
            return False
        try:
            dismiss = self.locator("promotion_gift_dismiss").first
            return bool(dismiss.count() and dismiss.is_visible())
        except Exception:
            return False

    def _promotion_busy(self) -> bool:
        """Read the theme's optional busy flag without requiring it to exist."""
        try:
            return bool(
                self.page.evaluate(
                    """() => !!(window.promotionGift
                        && typeof window.promotionGift.busy === 'function'
                        && window.promotionGift.busy())"""
                )
            )
        except Exception:
            return False

    @staticmethod
    def _native_selector(selector: str) -> str:
        """Strip Playwright-only pseudo classes before browser DOM queries."""
        return re.sub(r":(?:visible|hidden)\b", "", str(selector or "")).strip()

    def _install_promotion_auto_dismiss(self) -> None:
        """Dismiss a late gift dialog from the page itself.

        A fixed Python-side grace can miss a dialog the theme schedules later,
        leaving the next locator read blocked for the full driver timeout. A
        page-side observer reacts as soon as the native dialog opens, dismisses
        it, and reopens the configured drawer.
        """
        selectors = self.page_config().get("selectors") or {}
        dismiss = (selectors.get("promotion_gift_dismiss") or {}).get("value")
        if not dismiss:
            return
        drawer_open = self._native_selector(
            (selectors.get("drawer_open") or {}).get("value") or ""
        )
        home_selectors = (
            (getattr(self, "site_config", {}) or {}).get("pages", {})
            .get("home", {}).get("selectors", {})
        )
        trigger = self._native_selector(
            (home_selectors.get("cart") or {}).get("value") or ""
        )
        try:
            self.page.evaluate(
                """([dismissSelector, drawerOpenSelector, triggerSelector]) => {
                    if (window.__shopifySmokePromotionObserver) return true;
                    window.__shopifySmokePromotionObserver = true;
                    let scheduled = false;
                    const dismissLateDialog = () => {
                        const dialog = document.querySelector(
                            '[data-promotion-gift-dialog][open]');
                        if (!dialog) return;
                        let close = null;
                        try {
                            close = document.querySelector(dismissSelector);
                        } catch (e) {
                            return;
                        }
                        if (!close) return;
                        try { close.click(); } catch (e) {}
                        setTimeout(() => {
                            let open = false;
                            try {
                                open = !drawerOpenSelector ||
                                    !!document.querySelector(drawerOpenSelector);
                            } catch (e) { open = false; }
                            if (open) return;
                            try {
                                const cartTrigger = triggerSelector
                                    ? document.querySelector(triggerSelector)
                                    : null;
                                if (cartTrigger) cartTrigger.click();
                            } catch (e) {}
                        }, 500);
                    };
                    const observer = new MutationObserver(() => {
                        if (scheduled) return;
                        scheduled = true;
                        setTimeout(() => {
                            scheduled = false;
                            dismissLateDialog();
                        }, 0);
                    });
                    observer.observe(document.documentElement, {
                        subtree: true, childList: true, attributes: true,
                        attributeFilter: ['open']
                    });
                    dismissLateDialog();
                    return true;
                }""",
                [str(dismiss), drawer_open, trigger],
            )
        except Exception:
            pass

    def ensure_drawer_ready(self) -> None:
        """Dismiss an outstanding promotion and make the drawer usable again.

        The theme may open its gift dialog asynchronously after the cart change
        response. A late dialog can close an otherwise healthy drawer, so every
        quantity/checkout interaction re-checks this recovery condition instead
        of assuming the previous settle finished before the dialog was shown.
        """
        self._install_promotion_auto_dismiss()
        selectors = self.page_config().get("selectors") or {}
        if selectors.get("promotion_gift_dismiss"):
            # Observe the same bounded grace window used after a quantity
            # change. This catches a dialog scheduled by the previous operation
            # as well as one that is already open.
            self.settle_quantity_promotion()
            return
        if not selectors.get("drawer_open"):
            # Minimal synthetic/legacy profiles can exercise this Page Object
            # without a drawer open-state selector.
            return
        if self.is_open():
            return
        self._reopen_drawer_if_closed()

    def settle_quantity_promotion(
        self,
        timeout_ms: int = 15_000,
        *,
        appearance_grace_ms: int = PROMOTION_GIFT_APPEARANCE_GRACE_MS,
    ) -> bool:
        """Dismiss a post-quantity promotion dialog and restore the drawer.

        Some themes open a native <dialog> after an AJAX cart quantity update.
        Opening that dialog moves focus out of the cart popover, which closes
        the drawer; the theme also waits for the dialog before re-rendering the
        drawer. Dismiss the real control, wait for the theme's promotion flow
        to settle, then reopen the configured drawer so the updated quantity is
        readable again.

        A dialog may be scheduled after the cart change response, while its
        optional ``window.promotionGift.busy()`` flag is already false. The
        bounded grace window below observes that scheduling gap; it is not a
        fixed delay on themes without a promotion selector.
        """
        selectors = self.page_config().get("selectors") or {}
        if not selectors.get("promotion_gift_dismiss"):
            return False

        dismiss = self.locator("promotion_gift_dismiss").first
        appeared = False
        started = time.monotonic()
        deadline = started + max(0, int(timeout_ms)) / 1000.0
        grace_deadline = started + max(0, int(appearance_grace_ms)) / 1000.0
        while True:
            try:
                if dismiss.count() and dismiss.is_visible():
                    appeared = True
                    break
            except Exception:
                pass
            now = time.monotonic()
            if now >= deadline:
                break
            if self._promotion_busy():
                # Busy means the theme is still processing; after it clears,
                # observe the grace window again for a scheduled dialog.
                grace_deadline = max(
                    grace_deadline, now + max(0, int(appearance_grace_ms)) / 1000.0
                )
            elif now >= grace_deadline:
                break
            remaining_ms = max(1, int((min(deadline, grace_deadline) - now) * 1000))
            self.page.wait_for_timeout(min(PROMOTION_GIFT_POLL_MS, remaining_ms))

        if appeared:
            try:
                dismiss.click(timeout=3_000)
            except PlaywrightTimeoutError:
                # WebKit can report the native modal backdrop as <html>
                # intercepting pointer events even though the real control is
                # visible and enabled. The page-side observer or the theme may
                # also have closed the dialog between detection and the click;
                # only dispatch a DOM click if the control still exists.
                selector = (
                    self.resolve_selector("promotion_gift_dismiss") or {}
                ).get("value") or ""
                try:
                    still_open = bool(
                        self.page.evaluate(
                            """(selector) => {
                                try {
                                    return !!document.querySelector(selector);
                                } catch (e) {
                                    return false;
                                }
                            }""",
                            selector,
                        )
                    )
                except Exception:
                    still_open = False
                if still_open:
                    try:
                        self.page.evaluate(
                            """(selector) => {
                                const element = document.querySelector(selector);
                                if (element) element.click();
                            }""",
                            selector,
                        )
                    except Exception:
                        pass
            try:
                expect(self.locator("promotion_gift_dismiss")).to_have_count(
                    0, timeout=5_000
                )
            except PlaywrightTimeoutError:
                pass
            try:
                self.page.wait_for_function(
                    "() => !window.promotionGift || !window.promotionGift.busy()",
                    timeout=5_000,
                )
            except PlaywrightTimeoutError:
                pass

        self._reopen_drawer_if_closed()
        if self.is_open():
            # The theme can briefly replace the drawer contents while a
            # promotion dialog closes. Wait for the item row before the next
            # quantity/read operation observes an apparently empty drawer.
            try:
                self.wait_item(timeout=5_000)
            except Exception:
                raise RuntimeError(
                    "cart item not rendered after promotion settle"
                ) from None
        return appeared

    def _reopen_drawer_if_closed(self) -> None:
        """Reopen the configured cart drawer after a promotion dialog closes."""
        if self.is_open():
            return
        trigger = HomePage(self.page, self.site_config, self.viewport).cart_trigger()
        # The mobile header trigger can remain outside WebKit's viewport after
        # the native dialog closes. This is a recovery step rather than a
        # primary user navigation, so use the control's own click path.
        trigger.evaluate("element => element.click()")
        self.wait_open()
        self.wait_item()

    def _click_quantity_button(self, btn, diagnostic: dict) -> None:
        """Click a quantity control with at most one explicit pointer recovery.

        A visible/enabled control can still be covered after a promotion
        dialog reopens the drawer. We may repair the drawer shell and retry the
        real pointer click once, but never dispatch a synthetic DOM click:
        if the control remains covered, the user cannot click it either.
        """
        diagnostic["quantity_click_method"] = "POINTER"
        for attempt in range(2):
            diagnostic["quantity_click_attempts"] = attempt + 1
            try:
                btn.click(trial=True, timeout=QUANTITY_CLICK_TRIAL_TIMEOUT_MS)
                btn.click(timeout=QUANTITY_CLICK_TIMEOUT_MS)
                if attempt:
                    diagnostic["quantity_click_recovery"] = "DRAWER_READY_RETRY"
                    mark_recovered("QUANTITY_DRAWER_READY_RETRY")
                return
            except PlaywrightTimeoutError as exc:
                if "intercepts pointer events" not in str(exc):
                    raise
                if attempt == 0:
                    diagnostic["quantity_click_recovery"] = "DRAWER_READY_RETRY_ATTEMPTED"
                    self.ensure_drawer_ready()
                    continue
                raise ElementObscuredError(
                    "quantity control", str(exc)
                ) from exc

    def _wait_quantity_key_sync(
        self,
        index: int,
        expected_key: Optional[str],
        *,
        timeout_ms: int = 10_000,
    ) -> str:
        """Wait for a theme row key to adopt the key returned by the change.

        Some themes replace the drawer asynchronously and update the quantity
        input's ``data-item-key`` only after that refresh. The next click uses
        this key, so continuing with the old key silently loses the mutation.
        Only activates when the theme exposes ``data-item-key``.
        """
        if not expected_key:
            return "NOT_APPLICABLE"
        try:
            input_locator = self.quantity_input(index)
            current = input_locator.get_attribute("data-item-key")
        except Exception:
            return "NOT_APPLICABLE"
        if current is None:
            return "NOT_APPLICABLE"
        if current == expected_key:
            return "MATCH"
        deadline = time.monotonic() + max(0, timeout_ms) / 1000.0
        while time.monotonic() < deadline:
            self.page.wait_for_timeout(100)
            try:
                current = self.quantity_input(index).get_attribute("data-item-key")
            except Exception:
                continue
            if current == expected_key:
                return "MATCH"
        return "TIMEOUT"

    def _click_quantity_control(self, btn, index: int, before: str) -> None:
        """等待 cart change/update response，并记录不改变业务行为的数量时间线。"""
        started = time.perf_counter()
        diagnostic = {
            "_started_monotonic": started,
            "operation": "increase" if "plus" in (btn.get_attribute("class") or "") else "decrease",
            "ui_index": index,
            "ui_identity": self.get_item_identity(index),
            "events": [],
        }
        diagnostics = getattr(self, "_quantity_diagnostics", None)
        if diagnostics is None:
            diagnostics = []
            self._quantity_diagnostics = diagnostics
        diagnostics.append(diagnostic)

        before_handle = self.quantity_input(index).element_handle()

        def record(field: str) -> dict:
            snapshot = self.get_item_quantity_snapshot(index)
            diagnostic[field] = snapshot["input_value"]
            diagnostic[f"{field}_snapshot"] = snapshot
            diagnostic["events"].append(
                {
                    "event": field,
                    "elapsed_ms": int((time.perf_counter() - started) * 1000),
                    **snapshot,
                }
            )
            return snapshot

        def record_replacement(field: str) -> None:
            current_handle = self.quantity_input(index).element_handle()
            try:
                same_node = bool(
                    current_handle
                    and before_handle
                    and current_handle.evaluate("(node, before) => node === before", before_handle)
                )
            finally:
                if current_handle is not None:
                    current_handle.dispose()
            diagnostic[field] = not same_node

        record("quantity_before")
        try:
            with self.page.expect_response(
                is_cart_mutation_response,
                timeout=25_000,
            ) as response_info:
                self._click_quantity_button(btn, diagnostic)
                record("quantity_immediate_after_click")
                record_replacement("input_replaced_immediate_after_click")

            response = response_info.value
            diagnostic["cart_change_http_status"] = response.status
            request_data = {}
            try:
                request_data = response.request.post_data_json or {}
            except Exception:
                request_data = {}
            if isinstance(request_data, dict):
                for key in ("line", "quantity", "id"):
                    value = request_data.get(key)
                    if isinstance(value, (str, int, float)):
                        diagnostic[f"request_{key}"] = value

            try:
                payload = response.json()
            except Exception as exc:
                diagnostic["response_json_readable"] = False
                diagnostic["response_json_error"] = type(exc).__name__
                payload = {}
            else:
                diagnostic["response_json_readable"] = isinstance(payload, dict)

            if isinstance(payload, dict):
                response_items = payload.get("items") or []
                diagnostic["response_item_count"] = payload.get("item_count")
                diagnostic["response_items_length"] = len(response_items)
                line = request_data.get("line") if isinstance(request_data, dict) else None
                try:
                    target_index = int(line) - 1 if line is not None else index
                except (TypeError, ValueError):
                    target_index = index
                if 0 <= target_index < len(response_items):
                    target = response_items[target_index]
                    if isinstance(target, dict):
                        diagnostic["response_target_line"] = {
                            key: target.get(key) for key in ("key", "variant_id", "quantity")
                        }
                        diagnostic["response_target_line_quantity"] = target.get("quantity")
                        expected_key = target.get("key")
                else:
                    expected_key = None
            else:
                expected_key = None

            record("quantity_after_change_response")
            record_replacement("input_replaced_after_change_response")
            if response.status != 200:
                raise RuntimeError(
                    f"/cart/change or /cart/update returned HTTP {response.status}"
                )
            self._wait_quantity_change(index, before)
            record("quantity_after_change_wait")
            record_replacement("input_replaced_after_change_wait")
            diagnostic["quantity_key_sync"] = self._wait_quantity_key_sync(
                index, expected_key
            )
        finally:
            if before_handle is not None:
                before_handle.dispose()
        self.settle_quantity_promotion()

    def wait_quantity(self, index: int = 0, expected: int = 1, timeout_ms: int = 10_000) -> None:
        """等待第 index 个商品行数量 input 达到期望值。"""
        # A promotion dialog can replace the drawer after the change response;
        # recover before resolving the quantity input for the assertion.
        self.ensure_drawer_ready()
        expect(self.quantity_input(index)).to_have_value(str(expected), timeout=timeout_ms)
        diagnostics = getattr(self, "_quantity_diagnostics", None) or []
        if diagnostics:
            diagnostic = diagnostics[-1]
            snapshot = self.get_item_quantity_snapshot(index)
            diagnostic["quantity_after_dom_wait"] = snapshot["input_value"]
            diagnostic["quantity_after_dom_wait_snapshot"] = snapshot
            diagnostic["events"].append(
                {
                    "event": "quantity_after_dom_wait",
                    "elapsed_ms": int(
                        (
                            time.perf_counter()
                            - diagnostic.get("_started_monotonic", time.perf_counter())
                        )
                        * 1000
                    ),
                    **snapshot,
                }
            )

    def quantity_diagnostics(self) -> list[dict]:
        """返回本 Drawer 会话中已采集的脱敏数量诊断。"""
        return [
            {key: value for key, value in diagnostic.items() if not key.startswith("_")}
            for diagnostic in (getattr(self, "_quantity_diagnostics", None) or [])
        ]

    def quantity_diagnostic_elapsed_ms(self) -> int:
        """返回最近一次数量操作开始后的毫秒数。"""
        diagnostics = getattr(self, "_quantity_diagnostics", None) or []
        if not diagnostics:
            return 0
        started = diagnostics[-1].get("_started_monotonic", time.perf_counter())
        return int((time.perf_counter() - started) * 1000)

    def record_cart_api_read(
        self,
        index: int,
        before_snapshot: dict,
        after_snapshot: dict,
        assertion_quantity_before: str,
        assertion_quantity_after: str,
        cart_js_result: dict,
        before_elapsed_ms: int,
        after_elapsed_ms: int,
    ) -> None:
        """将 /cart.js 的脱敏行状态关联到最近一次真实数量点击。"""
        diagnostics = getattr(self, "_quantity_diagnostics", None) or []
        if not diagnostics:
            return
        diagnostic = diagnostics[-1]
        diagnostic["quantity_before_cart_api_read"] = before_snapshot.get("input_value")
        diagnostic["quantity_before_cart_api_read_snapshot"] = before_snapshot
        diagnostic["quantity_after_cart_api_read"] = after_snapshot.get("input_value")
        diagnostic["quantity_after_cart_api_read_snapshot"] = after_snapshot
        diagnostic["assertion_quantity_before_cart_api_read"] = assertion_quantity_before
        diagnostic["assertion_quantity_after_cart_api_read"] = assertion_quantity_after
        diagnostic["backend_quantity"] = cart_js_result.get("target_line", {}).get("quantity")
        diagnostic["cart_js"] = cart_js_result

        diagnostic["events"].extend(
            [
                {
                    "event": "quantity_before_cart_api_read",
                    "elapsed_ms": before_elapsed_ms,
                    **before_snapshot,
                },
                {
                    "event": "quantity_after_cart_api_read",
                    "elapsed_ms": after_elapsed_ms,
                    **after_snapshot,
                },
            ]
        )

        response_line = diagnostic.get("response_target_line") or {}
        cart_line = cart_js_result.get("target_line") or {}
        try:
            request_line_matches_ui = int(diagnostic.get("request_line")) == index + 1
        except (TypeError, ValueError):
            request_line_matches_ui = False
        request_id = diagnostic.get("request_id")
        request_id_matches_response = bool(request_id) and str(request_id) in {
            str(response_line.get("key")),
            str(response_line.get("variant_id")),
        }
        key_matches = bool(response_line.get("key")) and str(response_line.get("key")) == str(
            cart_line.get("key")
        )
        variant_matches = bool(response_line.get("variant_id")) and str(
            response_line.get("variant_id")
        ) == str(cart_line.get("variant_id"))
        diagnostic["same_cart_line_verified"] = bool(
            (request_line_matches_ui or request_id_matches_response)
            and key_matches
            and variant_matches
        )
        diagnostic["same_cart_line_evidence"] = {
            "request_line_matches_ui_row": request_line_matches_ui,
            "request_id_matches_response_line": request_id_matches_response,
            "response_key_matches_cart_js": key_matches,
            "response_variant_id_matches_cart_js": variant_matches,
        }

    def _wait_quantity_change(self, index: int, before: str, timeout_ms: int = 10_000) -> None:
        """等待数量 input 值相对变化（数量更新由 AJAX 响应驱动）。"""
        expect(self.quantity_input(index)).not_to_have_value(before, timeout=timeout_ms)

    # ------------------------------------------------------------ Subtotal
    def subtotal(self):
        """返回抽屉底部 Subtotal 金额定位器（最后一个价格元素）。"""
        return self.locator("subtotal").last

    def get_subtotal(self) -> Optional[str]:
        """返回 Subtotal 金额文本（如 "$129.99"），不可读时返回 None。"""
        loc = self.subtotal()
        if not loc.count():
            return None
        try:
            return " ".join(loc.inner_text().split())
        except Exception:
            return None

    def is_empty(self) -> bool:
        """抽屉是否为空（无商品行或空状态可见）。"""
        if self.item_count() == 0:
            return True
        empty_el = self.drawer().locator(".drawer__cart-empty").first
        return empty_el.count() > 0 and empty_el.is_visible()

    def wait_empty(self, timeout: int = 10_000) -> None:
        """等待抽屉商品行全部消失。"""
        expect(self.cart_items()).to_have_count(0, timeout=timeout)
