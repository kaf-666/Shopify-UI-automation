"""购物车抽屉购物流程。

完整购物链以可复用步骤形式放在本模块：
ShoppingFlow.run()（完整链入口）与 Smoke Cases 调用同一批步骤方法。

流程：前置清理 -> PLP -> PDP -> 颜色/尺码 -> 记录 PDP 状态 ->
加购 -> 抽屉 -> 记录抽屉状态 -> 变体一致性 -> 移除 -> 空状态。

清理原则：UI Remove 是被测行为；/cart/clear.js 只用于前置与异常兜底。
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re
from typing import Mapping, Optional
from urllib.parse import parse_qs, urlsplit

from pages.cart_drawer import CartDrawer
from pages.collection_page import CollectionPage
from pages.product_page import NoPurchasableVariantError, ProductPage, PurchaseAreaReadinessError
from utils.browser import PAGE_NAV_TIMEOUT_MS
from utils.case_trace import mark_recovered, step
from utils.cart_cleanup import (CartStateUnavailable, cleanup_cart_session, read_cart, storefront_origin)
from utils.config import resolve_url
from utils.errors import sanitize_message

MAX_PRODUCT_CANDIDATES = 5


class FlowError(Exception):
    """购物流程失败，携带失败分类代码。"""

    def __init__(self, category: str, message: str):
        super().__init__(sanitize_message(message))
        self.category = category


def normalize(text) -> str:
    """去除首尾空白并折叠连续空白（之后做精确比较，不做模糊匹配）。"""
    return " ".join(str(text or "").split())


def titles_match(pdp_title, cart_title) -> bool:
    """站点展示差异规范化：PDP 标题带 "SKU MONDRESSY 商品名" 前缀，抽屉只显示商品名；要求抽屉商品名是 PDP 标题的精确后缀。"""
    p, c = normalize(pdp_title), normalize(cart_title)
    return p == c or p.endswith(c)


def product_match_basis(
    pdp_title,
    cart_title,
    *,
    pdp_url: str = "",
    cart_identity: Optional[Mapping[str, object]] = None,
    pdp_title_stored: str = "",
) -> Optional[str]:
    """Return the evidence that identifies a displayed product with its PDP.

    Titles remain the fallback when another page cannot expose a product path.
    When both PDP and cart paths are available, exact path equality is stronger
    than display-title formatting; any variant IDs available on both sides must
    also agree. A trailing parenthetical title identifier is accepted only
    when the PDP handle ends with the same identifier.
    """

    identity = cart_identity if isinstance(cart_identity, Mapping) else {}
    pdp_parts = urlsplit(str(pdp_url or ""))
    cart_path = str(identity.get("product_path") or "").strip()
    pdp_path = pdp_parts.path.rstrip("/")
    cart_path = urlsplit(cart_path).path.rstrip("/")
    if pdp_path.startswith("/products/") and cart_path.startswith("/products/"):
        if pdp_path != cart_path:
            return None
        pdp_variant = (parse_qs(pdp_parts.query).get("variant") or [""])[0].strip()
        cart_variant = str(
            identity.get("product_url_variant_id")
            or identity.get("row_data_variant_id")
            or identity.get("input_data_variant_id")
            or ""
        ).strip()
        if pdp_variant and cart_variant and pdp_variant != cart_variant:
            return None
        return "PRODUCT_PATH"

    if titles_match(pdp_title, cart_title):
        return "RENDERED_TITLE"
    if pdp_title_stored and titles_match(pdp_title_stored, cart_title):
        return "STORED_TITLE"

    # Some checkout summaries omit a parenthetical product identifier that
    # the PDP includes. Accept that presentation difference only when the
    # identifier is also the exact trailing token in the PDP product handle.
    pdp_slug = pdp_parts.path.rstrip("/").rsplit("/", 1)[-1].casefold()
    for title in (pdp_title, pdp_title_stored):
        normalized_title = normalize(title)
        match = re.search(r"\s*\(([^()]*)\)$", normalized_title)
        if not match:
            continue
        identifier = match.group(1).strip()
        identifier_slug = re.sub(r"[^a-z0-9]+", "-", identifier.casefold()).strip("-")
        if not identifier_slug or not pdp_slug.endswith(f"-{identifier_slug}"):
            continue
        title_without_identifier = normalized_title[: match.start()].rstrip()
        if title_without_identifier == normalize(cart_title):
            return "PATH_CONFIRMED_TITLE_SUFFIX"

    # The storefront PDP heading can render "<Vendor> <title> <SKU>" while
    # checkout summary shows only <title>. Accept removing the trailing SKU
    # token only when it matches the exact suffix of the PDP product handle.
    for title in (pdp_title, pdp_title_stored):
        normalized_title = normalize(title)
        match = re.search(r"\s+(\S+)$", normalized_title)
        if not match:
            continue
        identifier = match.group(1).strip()
        if not re.search(r"\d", identifier):
            continue
        identifier_slug = re.sub(r"[^a-z0-9]+", "-", identifier.casefold()).strip("-")
        if not identifier_slug or not pdp_slug.endswith(f"-{identifier_slug}"):
            continue
        title_without_identifier = normalized_title[: match.start()].rstrip()
        if titles_match(title_without_identifier, cart_title):
            return "PATH_CONFIRMED_TITLE_SUFFIX"
    return None


def sanitized_cart_line(item: object) -> dict:
    """仅保留购物车行身份、数量与价格字段，避免客户数据进入产物。"""
    if not isinstance(item, dict):
        return {}
    return {
        key: item.get(key)
        for key in (
            "key", "variant_id", "quantity", "product_title", "variant_title",
            "handle", "url", "price", "final_price", "line_price",
            "final_line_price",
        )
    }


def parse_money(text) -> Optional[Decimal]:
    """Parse a displayed or API money value without guessing ambiguous formats."""
    if text is None:
        return None
    raw = str(text).strip()
    if not raw:
        return None
    match = re.search(r"-?\d[\d,]*(?:\.\d+)?", raw)
    if not match:
        return None
    value = match.group(0).replace(",", "")
    try:
        return Decimal(value)
    except InvalidOperation:
        return None


def cents_to_money(value) -> Optional[Decimal]:
    if type(value) is not int:
        return None
    return (Decimal(value) / Decimal(100)).quantize(Decimal("0.01"))


class ShoppingFlow:
    """购物车抽屉购物流程：以可复用步骤组织完整购物链，供 run() 与 Smoke Cases 共用。"""

    def __init__(self, page, site_config: dict, viewport: str, access_policy=None,
                 api_request=None, mutation_policy=None):
        self.page = page
        self.site_config = site_config
        self.viewport = viewport
        self.access_policy = access_policy
        self.api_request = api_request
        self.mutation_policy = mutation_policy
        self.last_cleanup_report = None
        self.base = resolve_url(site_config.get("base_url"), "site.base_url")
        self.state: dict = {}

    def _api_headers(self, url: str) -> dict:
        """为 APIRequestContext 调用提供 Signed Request 请求头（无策略时为空）。"""
        policy = self.access_policy
        return policy.request_headers(url) if policy is not None else {}

    def _session_api(self):
        # The context's API session remains usable when its page is closed.
        api = self.api_request if self.api_request is not None else self.page.request
        context = getattr(self.page, "context", None)
        if context is not None and context.request is not api:
            raise FlowError("CART_PRECONDITION_UNVERIFIED", "API_SESSION_MISMATCH")
        return api

    def pre_clean_cart(self) -> None:
        self.cleanup_cart(journey="pre_clean")
        self.state["pre_clean_item_count"] = self.last_cleanup_report["cart_item_count"]

    def cleanup_cart(self, *, journey="cleanup") -> None:
        """Verify the complete cart, authorize clear if needed, then re-verify."""
        try:
            api = self._session_api()
        except Exception:
            api = None
        report = cleanup_cart_session(
            api, self.base, self._api_headers, self.mutation_policy,
            journey=journey, viewport=self.viewport,
        )
        self.last_cleanup_report = report
        if report["status"] != "PASS":
            category = ("CART_PRECONDITION_UNVERIFIED"
                        if report["status"] == "BLOCKED" else "CLEANUP_FAILURE")
            raise FlowError(category, report["safe_error_code"])

    def _cart_json(self) -> dict:
        try:
            data = read_cart(self._session_api(), storefront_origin(self.base), self._api_headers)
        except CartStateUnavailable as exc:
            raise FlowError("CART_PRECONDITION_UNVERIFIED", str(exc)) from None
        except Exception:
            raise FlowError("CART_PRECONDITION_UNVERIFIED", "CART_READ_UNAVAILABLE") from None
        items = data["items"]
        self.state["_last_cart_read_diagnostic"] = {
            "cart_js_http_status": 200, "item_count": data["item_count"],
            "items_length": len(items),
            "items_0": sanitized_cart_line(items[0]) if items else {},
        }
        return data

    def cart_state_quantity(self, index: int = 0) -> Optional[str]:
        """读取后端购物车第 index 个商品的数量（/cart.js 只读验证）。

        仅用于状态断言，不修改购物车。读取被 Access 层阻断（如 Cloudflare
        429）时抛出 CART_STATE_VERIFICATION_UNAVAILABLE，由 Case 区分
        验证基础设施问题与真实状态不一致。
        """
        drawer = self.state.get("drawer")
        before_snapshot = None
        assertion_before = ""
        before_elapsed_ms = 0
        if isinstance(drawer, CartDrawer) and drawer.quantity_diagnostics():
            before_snapshot = drawer.get_item_quantity_snapshot(index)
            assertion_before = drawer.get_item_quantity(index)
            before_elapsed_ms = drawer.quantity_diagnostic_elapsed_ms()
        try:
            data = self._cart_json()
        except FlowError as exc:
            raise FlowError(
                exc.category,
                f"/cart.js read failed: {exc}",
            ) from exc
        items = data.get("items") or []
        if index >= len(items):
            return None
        target_line = sanitized_cart_line(items[index])
        qty = target_line.get("quantity")
        if qty is None:
            raise FlowError(
                "CART_STATE_VERIFICATION_UNAVAILABLE",
                "cart item quantity is missing",
            )
        if before_snapshot is not None:
            after_snapshot = drawer.get_item_quantity_snapshot(index)
            assertion_after = drawer.get_item_quantity(index)
            cart_js_result = {
                **self.state.get("_last_cart_read_diagnostic", {}),
                "target_index": index,
                "target_line": target_line,
            }
            drawer.record_cart_api_read(
                index=index,
                before_snapshot=before_snapshot,
                after_snapshot=after_snapshot,
                assertion_quantity_before=assertion_before,
                assertion_quantity_after=assertion_after,
                cart_js_result=cart_js_result,
                before_elapsed_ms=before_elapsed_ms,
                after_elapsed_ms=drawer.quantity_diagnostic_elapsed_ms(),
            )
        return str(qty)

    def cart_state_line(self, index: int = 0) -> dict:
        """Read one backend cart line, including its safe price fields."""
        try:
            data = self._cart_json()
        except FlowError as exc:
            raise FlowError(
                exc.category,
                f"/cart.js read failed: {exc}",
            ) from exc
        items = data.get("items") or []
        if index >= len(items):
            raise FlowError(
                "CART_STATE_VERIFICATION_UNAVAILABLE",
                f"cart line index {index} missing (items={len(items)})",
            )
        return sanitized_cart_line(items[index])

    def cart_state_lines(self) -> list[dict]:
        """Read all backend cart lines as safe, price-bearing dicts."""
        try:
            data = self._cart_json()
        except FlowError as exc:
            raise FlowError(
                exc.category,
                f"/cart.js read failed: {exc}",
            ) from exc
        return [sanitized_cart_line(item) for item in (data.get("items") or [])]

    def cart_subtotal(self) -> Optional[Decimal]:
        """Return the backend item subtotal as a decimal amount."""
        data = self._cart_json()
        value = data.get("items_subtotal_price")
        if type(value) is not int:
            value = data.get("total_price")
        return cents_to_money(value)

    def _safe_open(self, page_obj) -> None:
        try:
            page_obj.open()
        except TimeoutError as exc:
            title = self.page.title()
            if "just a moment" in title.lower():
                raise FlowError(
                    "PAGE_LOAD_FAILURE",
                    f"Cloudflare challenge 页（title={title!r}），等待页面内容超时",
                ) from exc
            raise

    def _suitable(self, prod: ProductPage) -> bool:
        try:
            if not prod.get_title():
                return False
            if prod.color_options().count() <= 0:
                return False
            if prod.available_size_count() <= 0:
                return False
            atc = prod.add_to_cart_button()
            return atc.is_visible() and atc.is_enabled()
        except Exception:
            return False

    # ------------------------------------------------------------------ 步骤
    def open_collection(self) -> int:
        """打开目标商品列表页并返回商品数量。"""
        coll = CollectionPage(self.page, self.site_config, self.viewport)
        self._safe_open(coll)
        total = coll.product_count()
        if total <= 0:
            raise FlowError("PLP_PRODUCT_OPEN_FAILURE", f"product_count={total}")
        self.state["coll"] = coll
        self.state["product_count"] = total
        return total

    def open_product(self):
        """打开第一个适用商品（确定性选择，最多尝试 N 个候选）。"""
        coll = self.state["coll"]
        total = self.state["product_count"]
        candidates = min(MAX_PRODUCT_CANDIDATES, total)
        collection_page = self.page
        collection_url = self.page.url
        for index in range(candidates):
            coll.open_product(index)
            self.page = getattr(coll, "page", self.page)
            candidate = ProductPage(self.page, self.site_config, self.viewport)
            if self._suitable(candidate):
                self.state["used_index"] = index
                self.state["prod"] = candidate
                return index, candidate
            if index + 1 < candidates:
                if self.page is not collection_page:
                    self.page.close()
                    self.page = collection_page
                    coll.page = collection_page
                if self.page.url != collection_url:
                    from utils.request_boundary import run_navigation
                    run_navigation(self.page, lambda: self.page.goto(
                        collection_url, wait_until="domcontentloaded", timeout=PAGE_NAV_TIMEOUT_MS
                    ))
        raise FlowError("PRODUCT_NOT_SUITABLE", "前 N 个商品均不满足颜色/尺码/加购条件")

    def validate_purchase_area(self, *, phase="legacy", timeout_ms=None) -> dict:
        """Delegate page semantics; preserve this flow's failure category/state."""
        with step("pdp.validate_purchase_area", phase=phase):
            try:
                info = self.state["prod"].validate_purchase_area(timeout_ms, phase=phase)
            except PurchaseAreaReadinessError as exc:
                raise FlowError("PURCHASE_AREA_FAILURE", str(exc)) from exc
        self.state["purchase_area"] = info
        return info

    def select_color(self) -> str:
        """选择第一个可用颜色并返回其值。"""
        with step("pdp.select_color"):
            color = self.state["prod"].select_color()
        self.state["color"] = color
        return color

    def select_size(self) -> str:
        """选择第一个可用普通尺码并返回其值。"""
        with step("pdp.select_size"):
            size = self.state["prod"].select_size()
        self.state["size"] = size
        return size

    def select_purchasable_variant(self) -> tuple[str, str]:
        """Select the first purchasable color/size combination."""
        with step("pdp.select_purchasable_variant"):
            prod = self.state["prod"]
            if hasattr(prod, "select_purchasable_variant"):
                try:
                    color, size = prod.select_purchasable_variant()
                except NoPurchasableVariantError as exc:
                    raise FlowError("NO_PURCHASABLE_VARIANT", str(exc)) from exc
            else:
                # Compatibility for existing lightweight flow test doubles.
                color = prod.select_color()
                size = prod.select_size()
        self.state["color"] = color
        self.state["size"] = size
        return color, size

    def capture_pdp_state(self, *, title=None, price=None) -> dict:
        """记录加购前的 PDP 状态（标题、价格与 URL）。"""
        prod = self.state["prod"]
        state = {
            "pdp_title": title if title is not None else prod.get_title(),
            "pdp_url": self.page.url,
            "pdp_path": urlsplit(self.page.url).path,
            "pdp_price": price,
        }
        self.state.update(state)
        return state

    def add_to_cart(self) -> None:
        """真实 UI 加购，等待实际的购物车变更响应。"""
        with step("pdp.add_to_cart"):
            prod = self.state["prod"]
            try:
                prod.wait_purchase_ready(
                    phase="post_selection", expected_color=self.state.get("color"),
                    expected_size=self.state.get("size"),
                )
            except Exception as exc:
                raise FlowError("ADD_TO_CART_FAILURE", f"POST_SELECTION_NOT_READY {exc}") from exc
            try:
                with self.page.expect_response(
                    lambda r: "/cart/add" in r.url and r.request.method == "POST",
                    timeout=15_000,
                ) as add_resp_info:
                    prod.add_to_cart()
                add_resp = add_resp_info.value
                if add_resp.status != 200:
                    raise FlowError(
                        "ADD_TO_CART_FAILURE", f"/cart/add.js returned HTTP {add_resp.status}"
                    )
            except FlowError:
                raise
            except Exception as exc:
                raise FlowError("ADD_TO_CART_FAILURE", f"{type(exc).__name__}: {exc}") from exc

    def capture_cart_state(self) -> dict:
        """等待抽屉打开与商品行渲染，然后读取抽屉内商品信息。"""
        drawer = CartDrawer(self.page, self.site_config, self.viewport)
        try:
            drawer.wait_open()
        except Exception as exc:
            raise FlowError("CART_DRAWER_NOT_OPENED", f"{type(exc).__name__}: {exc}") from exc
        try:
            drawer.wait_item()
        except Exception as exc:
            raise FlowError(
                "CART_ITEM_NOT_FOUND", f"抽屉已打开但商品行未渲染：{type(exc).__name__}"
            ) from exc
        item_count = drawer.item_count()
        if item_count < 1:
            raise FlowError("CART_ITEM_NOT_FOUND", f"drawer item_count={item_count}")
        state = {
            "item_count": item_count,
            "cart_title": drawer.get_item_title(0),
            "cart_color": drawer.get_item_color(0),
            "cart_size": drawer.get_item_size(0),
            "cart_qty": drawer.get_item_quantity(0),
            "cart_identity": drawer.get_item_identity(0),
        }
        self.state.update(state)
        self.state["drawer"] = drawer
        return state

    def validate_variant(self) -> dict:
        """校验 PDP 与抽屉的变体一致性（商品/颜色/尺码/数量）。"""
        product_basis = product_match_basis(
            self.state.get("pdp_title"),
            self.state.get("cart_title"),
            pdp_url=self.state.get("pdp_url", ""),
            cart_identity=self.state.get("cart_identity"),
        )
        self.state["product_match_basis"] = product_basis
        checks = {
            "product": product_basis is not None,
            "color": normalize(self.state["color"]) == normalize(self.state["cart_color"]),
            "size": normalize(self.state["size"]) == normalize(self.state["cart_size"]),
            "quantity": int(self.state["cart_qty"] or 0) == 1,
        }
        mismatch_map = {
            "product": "PRODUCT_MISMATCH",
            "color": "COLOR_MISMATCH",
            "size": "SIZE_MISMATCH",
            "quantity": "QUANTITY_MISMATCH",
        }
        pdp_values = {
            "product": self.state["pdp_title"],
            "color": self.state["color"],
            "size": self.state["size"],
            "quantity": self.state["cart_qty"],
        }
        cart_values = {
            "product": self.state["cart_title"],
            "color": self.state["cart_color"],
            "size": self.state["cart_size"],
            "quantity": self.state["cart_qty"],
        }
        for key, ok in checks.items():
            if not ok:
                raise FlowError(
                    mismatch_map[key],
                    f"{key} mismatch: PDP={pdp_values[key]} Cart={cart_values[key]}",
                )
        return checks

    def remove_and_wait_empty(self) -> None:
        """通过 UI 移除商品并等待抽屉空状态。"""
        drawer = self.state["drawer"]
        try:
            drawer.remove_item(0)
            drawer.wait_empty()
        except Exception as exc:
            raise FlowError("REMOVE_FAILURE", f"{type(exc).__name__}: {exc}") from exc
        if drawer.item_count() != 0:
            raise FlowError("EMPTY_STATE_FAILURE", f"item_count={drawer.item_count()}")

    def run(self) -> dict:
        """完整购物链：与 Smoke Cases 复用同一批步骤方法。"""
        self.pre_clean_cart()
        self.open_collection()
        self.open_product()
        self.validate_purchase_area()
        color, size = self.select_purchasable_variant()
        self.capture_pdp_state()
        self.add_to_cart()
        self.capture_cart_state()
        self.validate_variant()
        self.remove_and_wait_empty()
        return {
            "collection_url": self.state["coll"].page_url(),
            "pdp_url": self.state["pdp_url"],
            "product_title": self.state["pdp_title"],
            "selected_color": self.state["color"],
            "selected_size": self.state["size"],
            "cart_title": self.state["cart_title"],
            "cart_color": self.state["cart_color"],
            "cart_size": self.state["cart_size"],
            "cart_quantity": self.state["cart_qty"],
            "used_index": self.state["used_index"],
        }
