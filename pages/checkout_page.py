"""Shopify Checkout 落地页对象（只读验证）。

Checkout 模型（真实探测）：REDIRECT_CHECKOUT（同标签页重定向）
    Cart Drawer 标准按钮 -> 同站 /checkouts/cn/<token>/en-us 会话 URL
    （Shopify hosted checkout，hostname 仍为 mondressy.com）。

安全边界（本对象唯一职责是验证页面可用，绝不产生订单）：
    只读取结构与存在性；不填写邮箱/地址/支付字段，
    不点击快捷支付 / 支付 / 提交订单类控件。

DOM 说明：Shopify Checkout 使用 hash class，不稳定；
    本对象只依赖稳定 id（main#checkout-main / h2#contact 等）与
    语义文本 / role=cell 单元格结构。
"""

from __future__ import annotations

import json
import re
import time
from urllib.parse import urlparse

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import expect

from pages.base_page import BasePage
from utils.case_trace import mark_recovered, step


class _CheckoutProposalTracker:
    """Track Shopify Checkout's persisted ``Proposal`` requests without payloads.

    The checkout page can post a ``Proposal`` GraphQL request after the cart
    has been cleared. If the request lands after ``/cart/clear.js`` it can
    restore the cart line. This tracker lets the checkout case wait for that
    sync to settle before the final cleanup runs.
    """

    @staticmethod
    def _is_proposal(request) -> bool:
        try:
            if "/graphql/persisted" not in str(getattr(request, "url", "")):
                return False
            payload = getattr(request, "post_data", None)
            if isinstance(payload, str):
                payload = json.loads(payload)
            if not isinstance(payload, dict):
                return False
            return payload.get("operationName") == "Proposal"
        except Exception:
            return False

    def __init__(self) -> None:
        self.seen = 0
        self.pending = 0
        self.done = 0
        self.last_event = time.monotonic()

    def on_request(self, request) -> None:
        if not self._is_proposal(request):
            return
        self.seen += 1
        self.pending += 1
        self.last_event = time.monotonic()

    def on_response(self, response) -> None:
        try:
            request = response.request
        except Exception:
            return
        if not self._is_proposal(request):
            return
        if self.pending > 0:
            self.pending -= 1
        else:
            # The observer may have been attached after the request was sent.
            self.seen += 1
        self.done += 1
        self.last_event = time.monotonic()

    def settled(self, now: float | None = None, quiet_seconds: float = 1.5) -> bool:
        now = time.monotonic() if now is None else now
        return (
            self.seen > 0
            and self.pending == 0
            and (now - self.last_event) >= quiet_seconds
        )


class CheckoutPage(BasePage):
    """Checkout 落地页对象：上下文判定、核心 UI 存在性与商品摘要读取。"""

    PAGE_NAME = "checkout"

    def __init__(self, page, site_config: dict | None = None, viewport: str = "desktop"):
        super().__init__(page, site_config, viewport)
        self._proposal_tracker: _CheckoutProposalTracker | None = None

    _CELL_SNAPSHOT_JS = r"""
        cells => cells.map(cell => {
            const normalize = value => (value || '').replace(/\s+/g, ' ').trim();
            return {
                text: normalize(cell.innerText || cell.textContent),
                paragraphs: Array.from(cell.querySelectorAll('p'))
                    .map(node => normalize(node.innerText || node.textContent))
                    .filter(Boolean),
            };
        })
    """

    # ------------------------------------------------------------------ 上下文
    def is_checkout(self) -> bool:
        """当前页面是否处于 Shopify Checkout 上下文（URL + 根容器双重确认）。"""
        url = self.page.url
        url_ok = "/checkout" in url or "checkout" in urlparse(url).hostname
        return url_ok and bool(self.locator("root").first.count())

    def current_url(self) -> str:
        return self.page.url

    def checkout_root(self):
        """返回 Checkout 根容器定位器（main#checkout-main）。"""
        return self.locator("root").first

    # ------------------------------------------------------------------ 核心 UI
    def contact_section(self):
        """返回 Contact 区块标题定位器（h2#contact）。"""
        return self.locator("contact").first

    def delivery_section(self):
        """返回 Delivery 区块标题定位器（h2#deliveryAddress）。"""
        return self.locator("delivery").first

    def shipping_form(self):
        """返回配送地址表单定位器（#shippingAddressForm）。"""
        return self.locator("shipping_form").first

    def email_input(self):
        """返回邮箱输入定位器（input#email；仅存在性验证）。"""
        return self.locator("email").first

    def express_checkout(self):
        """返回快捷支付区块标题定位器（#express-checkout-heading；仅观察）。"""
        return self.locator("express").first

    def core_sections_present(self) -> dict:
        """返回核心区块存在性：{root, contact, delivery, email}。"""
        return {
            "root": bool(self.checkout_root().count()),
            "contact": bool(self.contact_section().count()),
            "delivery": bool(self.delivery_section().count()),
            "email": bool(self.email_input().count()),
        }

    # ------------------------------------------------------------ Order Summary
    def _summary_sections(self) -> list:
        """返回文档中所有 Order Summary 区域定位器（保持 DOM 顺序）。"""
        headings = self.page.get_by_role("heading", name="Order summary")
        try:
            count = headings.count()
        except Exception:
            return []
        sections = []
        for i in range(min(count, 4)):
            try:
                section = headings.nth(i).locator("xpath=ancestor::section[1]")
                if section.count():
                    sections.append(section)
            except Exception:
                continue
        return sections

    def _summary_section(self):
        """返回包含 Cost Summary 小计的 Order Summary 区域。

        Shopify 移动端 Checkout 会同时渲染展开版和折叠抽屉版两份
        Order Summary；折叠版可能排在 DOM 前面且没有 Subtotal 行。
        优先选择实际包含小计的区域，找不到时回退到第一个区域。
        """
        sections = self._summary_sections()
        for section in sections:
            try:
                text = " ".join(section.inner_text().split())
            except Exception:
                continue
            if re.search(r"Subtotal\s*\$", text):
                return section
        return sections[0] if sections else None

    def _cells(self):
        """Order Summary 商品行语义单元格（role=cell，非 hash class）。

        Shopify 移动端 Checkout 会渲染两份 Order Summary（折叠抽屉版 +
        侧栏版，一份隐藏），因此按文档级 role=cell 定位，
        可见性判断使用"任一可见"，读取不依赖可见性。
        """
        return self.page.locator('[role="cell"]')

    def _cell_snapshots(self) -> list[dict]:
        """Atomically snapshot current cell text from the live DOM.

        Shopify Checkout is a React application and can replace the mobile
        Order Summary subtree after it becomes visible.  Selecting a cell in
        one DOM generation and reading a descendant in a later call can leave
        Playwright waiting on a locator that no longer has that descendant.
        ``evaluate_all`` resolves the live cell set and all required text in
        one browser task, so no locator is retained across a render boundary.
        """
        raw = self._cells().evaluate_all(self._CELL_SNAPSHOT_JS)
        if not isinstance(raw, list):
            return []
        return [item for item in raw if isinstance(item, dict)]

    def cells_visible(self) -> bool:
        """Order Summary 单元格是否任一可见（移动端展开后可见）。"""
        cells = self._cells()
        for i in range(min(cells.count(), 16)):
            try:
                if cells.nth(i).is_visible():
                    return True
            except Exception:
                continue
        return False

    def summary_toggle(self):
        """Order Summary 折叠开关（移动端；可见且文本含 "Order summary"）。"""
        return self.page.locator(
            'button, [role="button"]'
        ).filter(has_text="Order summary").first

    def wait_checkout_settled(self, timeout_ms: int = 20_000) -> None:
        """等待 Checkout 页面进入可交互状态（Contact 区块可见）。

        Shopify Checkout 为 React 应用：URL/根容器先出现，
        表单与折叠控件随后渲染；过早交互会被渲染窗口吞掉。
        """
        with step("checkout.wait_checkout_settled", timeout_ms=timeout_ms):
            expect(self.contact_section()).to_be_visible(timeout=timeout_ms)

    def wait_order_summary(self, timeout_ms: int = 15_000) -> None:
        """Wait until the checkout order summary has rendered.

        Contact and order summary are separate React subtrees and can hydrate
        at different times. A one-shot read immediately after contact became
        visible can observe neither the summary text nor its role=cell rows.
        """
        deadline = time.monotonic() + max(0, int(timeout_ms)) / 1000.0
        with step("checkout.wait_order_summary", timeout_ms=timeout_ms):
            while True:
                if self.has_order_summary() or self._cells().count() > 0:
                    return
                now = time.monotonic()
                if now >= deadline:
                    raise TimeoutError("checkout order summary did not appear")
                remaining_ms = max(1, int((deadline - now) * 1000))
                self.page.wait_for_timeout(min(100, remaining_ms))

    def ensure_order_summary_visible(self) -> None:
        """必要时通过真实 UI 展开 Order Summary（移动端默认折叠）。

        React 渲染窗口可能吞掉首次点击（状态被重置），
        有界重试同一真实手势（≤2 次），以单元格可见为准。
        """
        with step("checkout.ensure_order_summary_visible"):
            if self.cells_visible():
                return
            toggle = self.summary_toggle()
            if not (toggle.count() and toggle.is_visible()):
                raise RuntimeError("order summary not visible and no toggle found")
            for attempt in range(2):
                toggle.click()
                try:
                    expect(self._cells().filter(visible=True).first).to_be_visible(timeout=6_000)
                    if attempt:
                        mark_recovered("ORDER_SUMMARY_TOGGLE_RETRY")
                    return
                except PlaywrightTimeoutError:
                    pass
            raise TimeoutError("order summary did not expand after toggle click")

    def order_summary_text(self) -> str:
        """Order Summary 区域全文（归一化空白；用于存在性与价格观察）。"""
        sec = self._summary_section()
        if sec is not None:
            return " ".join(sec.inner_text().split())
        return " ".join(self.page.locator("body").inner_text().split())

    def has_order_summary(self) -> bool:
        return "Order summary" in self.order_summary_text()

    # ------------------------------------------------------------ 商品摘要
    def _description_snapshot(self, index: int = 0) -> dict | None:
        """返回商品描述单元格的原子文本快照（文本最长的 role=cell）。

        描述单元格包含标题 + 变体文本，长度显著大于数量 / 价格单元格。
        当前 checkout smoke 只允许单件商品；保留 ``index`` 参数以维持
        公共 getter 签名，并在非零索引时返回不可读。
        """
        if index != 0:
            return None
        best = None
        best_len = -1
        for snapshot in self._cell_snapshots():
            text = str(snapshot.get("text") or "")
            if len(text) > best_len:
                best_len = len(text)
                best = snapshot
        return best

    def get_product_title(self, index: int = 0) -> str:
        """返回商品标题（描述单元格内第一个 p 的文本）。"""
        snapshot = self._description_snapshot(index)
        if snapshot is None:
            return ""
        paragraphs = snapshot.get("paragraphs") or []
        return str(paragraphs[0]) if paragraphs else ""

    def product_count_readable(self) -> int:
        """返回可读取的商品行数（文本较长的描述单元格数量）。

        数量单元格 / 价格单元格文本短，描述单元格（标题+变体）显著更长，
        用于无显式数量时推断单件商品状态。
        """
        return sum(
            1
            for snapshot in self._cell_snapshots()
            if len(str(snapshot.get("text") or "")) > 40
        )

    def get_product_variant(self, index: int = 0) -> str:
        """返回变体文本：描述单元格除去标题后的剩余文本（如 "Black Size: 2"）。"""
        snapshot = self._description_snapshot(index)
        if snapshot is None:
            return ""
        full = str(snapshot.get("text") or "")
        paragraphs = snapshot.get("paragraphs") or []
        title = str(paragraphs[0]) if paragraphs else ""
        if title and full.startswith(title):
            return full[len(title):].strip()
        return full

    def get_product_quantity(self, index: int = 0) -> str:
        """返回商品数量：文本以 "Quantity" 标签开头的单元格的值；不可读返回空串。"""
        if index != 0:
            return ""
        for snapshot in self._cell_snapshots():
            text = str(snapshot.get("text") or "")
            if text.startswith("Quantity"):
                return text[len("Quantity"):].strip()
        return ""

    def get_product_price(self, index: int = 0) -> str:
        """返回商品价格（观察用途）：单元格文本以 $ 开头。"""
        if index != 0:
            return ""
        for snapshot in self._cell_snapshots():
            text = str(snapshot.get("text") or "")
            if text.startswith("$"):
                return text
        return ""

    def get_subtotal(self, timeout_ms: int = 3_000) -> str:
        """返回 Cost Summary 中的 Subtotal 金额（观察用途）。

        Cost Summary 可能比 Contact 区块晚一个 React 渲染窗口出现；
        有界重试避免把一次尚未完成的水合误判为小计不可读。
        """
        deadline = time.monotonic() + max(0, int(timeout_ms)) / 1000.0
        while True:
            text = self.order_summary_text()
            m = re.search(r"Subtotal\s*(\$[\d.,]+)", text)
            if m:
                return m.group(1)
            if time.monotonic() >= deadline:
                return ""
            self.page.wait_for_timeout(100)

    # ------------------------------------------------------------------ 等待
    def wait_checkout_context(self, timeout_ms: int = 25_000) -> None:
        """等待进入 Checkout 上下文：URL 含 /checkout 且根容器出现。"""
        with step("checkout.wait_checkout_context", timeout_ms=timeout_ms):
            try:
                self.page.wait_for_url(lambda url: "/checkout" in str(url), timeout=timeout_ms)
                expect(self.checkout_root()).to_be_attached(timeout=timeout_ms)
            except PlaywrightTimeoutError as exc:
                raise TimeoutError(
                    f"checkout context not reached (url={self.page.url[:120]})"
                ) from exc

    # ---------------------------------------------------- Checkout cart sync
    def observe_cart_sync(self) -> None:
        """Attach a bounded observer for Shopify Checkout's ``Proposal`` sync.

        Call before clicking the checkout button so the initial request is not
        missed. The observer stores only operation names and counters; request
        and response payloads are never persisted.
        """
        if self._proposal_tracker is not None:
            return
        if not hasattr(self.page, "on"):
            return
        tracker = _CheckoutProposalTracker()
        try:
            self.page.on("request", tracker.on_request)
            self.page.on("response", tracker.on_response)
        except Exception:
            return
        self._proposal_tracker = tracker

    def wait_cart_sync(self, timeout_ms: int = 8_000, quiet_ms: int = 1_500) -> str:
        """Wait until observed checkout ``Proposal`` requests have settled.

        Returns ``SETTLED`` when a Proposal request was seen, none are pending,
        and the quiet window elapsed. Returns ``NOT_OBSERVED`` if no Proposal
        request was seen before the timeout. ``TIMEOUT_PENDING`` /
        ``TIMEOUT_SEEN`` indicate a bounded diagnostic timeout; callers should
        not turn these into a business failure or a cleanup PASS.
        """
        if self._proposal_tracker is None:
            return "UNAVAILABLE"
        timeout_seconds = max(0, int(timeout_ms)) / 1000.0
        quiet_seconds = max(0, int(quiet_ms)) / 1000.0
        deadline = time.monotonic() + timeout_seconds
        with step("checkout.wait_cart_sync", timeout_ms=timeout_ms):
            while True:
                tracker = self._proposal_tracker
                now = time.monotonic()
                if tracker.seen > 0 and tracker.pending == 0 and (
                    now - tracker.last_event
                ) >= quiet_seconds:
                    return "SETTLED"
                if now >= deadline:
                    if tracker.seen == 0:
                        return "NOT_OBSERVED"
                    return "TIMEOUT_PENDING" if tracker.pending else "TIMEOUT_SEEN"
                try:
                    self.page.wait_for_timeout(100)
                except Exception:
                    return "UNAVAILABLE"
