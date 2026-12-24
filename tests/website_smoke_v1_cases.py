"""Website Smoke V1 Cases：三条真实用户购买 Journey 的编排 Smoke。

稳定 Case ID（本阶段冻结，作为日常执行接口）：

    Journey Direct（深链购买，执行顺序第一，保持 Direct PDP = 第一业务 UI 页面）：
        WSMOKE-DIRECT-01  Direct PDP Landing
        WSMOKE-DIRECT-02  Direct PDP Variant + Add To Cart
        WSMOKE-DIRECT-03  Direct PDP Cart Consistency

    Journey Search（搜索购买）：
        WSMOKE-SEARCH-01  Search Entry Available
        WSMOKE-SEARCH-02  Search Returns Products
        WSMOKE-SEARCH-03  Search Result Opens PDP
        WSMOKE-SEARCH-04  Search Product Purchase

    Journey Browse（主购买链：Home -> Navigation -> PLP -> PDP -> Cart -> Checkout）：
        WSMOKE-HOME-01    Homepage Core Available
        WSMOKE-NAV-01     Navigation Opens Collection
        WSMOKE-PLP-01     Collection Product Opens PDP
        WSMOKE-PDP-01     Purchase Variant Available
        WSMOKE-CART-01    Add To Cart + Drawer
        WSMOKE-CART-02    Cart Variant Consistency
        WSMOKE-CART-03    Cart Quantity Update
        WSMOKE-CHECKOUT-01  Checkout Entry + Core + Consistency

编排原则：
    - 每 viewport 一个 BrowserContext，顺序执行 Direct -> Search -> Browse；
      减少会话数量与访问压力，Browse 最后进入 Checkout 后 Context 直接销毁。
    - Journey 之间相互独立：任一 Journey FAIL 不 BLOCK 其他 Journey；
      仅 Journey 内部 Case 使用依赖链。
    - 全部复用冻结 Page Object / ShoppingFlow；本文件只做编排与业务断言。
    - 来源能力（供追溯）：DIRECT-PDP-01..04 / SEARCH-01..04 / HOME-01 /
      NAV-01..04 / SMOKE-PLP/PDP/CART / CART-QTY-02..04 / CHECKOUT-02..04。
    - Checkout 安全边界不变：不填表、不点快捷支付、不下单。
"""

from __future__ import annotations

from utils.cart_cleanup import cleanup_report

import time
import re
from pathlib import Path
from typing import Callable, Dict, List, Optional
from urllib.parse import urlparse

from flows.shopping_flow import (
    FlowError,
    ShoppingFlow,
    cents_to_money,
    normalize,
    parse_money,
    product_match_basis,
)
from pages.cart_drawer import CartDrawer, is_cart_mutation_response
from pages.checkout_page import CheckoutPage
from pages.collection_page import CollectionPage
from pages.home_page import HomePage
from pages.navigation import NavigationPage
from pages.product_page import (
    NoPurchasableVariantError,
    ProductPage,
    PurchaseAreaReadinessError,
)
from pages.search_page import SearchPage, SearchResultNavigationError
from utils.sample_resolver import (
    SampleHealthError,
    SampleResolutionError,
    SampleResolver,
    parse_full_sample_plans,
)
from utils.actionability import ElementObscuredError
from utils.browser_failure import (
    BROWSER_TARGET_FAILURES,
    browser_failure_category,
)
from utils.case_policy import (
    MAX_CASE_ATTEMPTS,
    case_criticality,
    failure_layer_for,
    first_failure_record,
    is_retryable_layer,
)
from utils.case_trace import case_trace, mark_recovered, step
from utils.result import CaseResult, iso_now, write_results_json
from utils.search_url_diagnostics import (
    find_search_home_url_diagnostic,
    write_search_home_url_diagnostic,
)
from utils.screenshots import capture_case_failure
from utils.readonly_mutation_guard import missing_transactional_mutation_summary
from utils.smoke_case_contract import (
    WEBSITE_MULTI_CART_CASE_ID,
    website_case_ids,
    website_direct_case_ids,
)

STATUS_PASS = "PASS"
STATUS_FAIL = "FAIL"
STATUS_BLOCKED = "BLOCKED"


CF_CHALLENGE_MARKERS = ("just a moment", "cf-challenge", "attention required")

# Shopify renders automatic/line-item discounts inside the same Order Summary
# cell as the variant, e.g. "Black Size: 2 Discount code MON10 (-$15.99)".
# Discount names can contain spaces: "CYBER MONDAY 15% OFF (-$27.74)".
# The discount is checkout metadata, not part of the selected option value.
_CHECKOUT_DISCOUNT_METADATA = re.compile(
    r"\s*(?:discount\s+code\s*[^()]*?|[^\s()]*[A-Za-z][^\s()]*\s*)"
    r"\(\s*-\s*\$[\d.,]+\s*\)",
    re.IGNORECASE,
)


def checkout_variant_matches(variant: str, color: str, size: str) -> tuple[bool, bool]:
    """Compare complete checkout option values; ambiguous text fails closed."""
    text = normalize(variant)
    # Mobile checkout can concatenate adjacent text nodes without spaces:
    # "BlackSize: US00Discount codeFIRST ORDER 10% OFF (-$19.29)".
    # Insert boundaries only before the fixed labels, then remove discount
    # metadata; the actual option values still have to match completely.
    # Use the capital-S/C labels only: a lowercase "Oversize:" is not a Size label.
    text = re.sub(r"(?<=\S)(?=Size\s*:)", " ", text)
    text = re.sub(r"(?<=\S)(?=Color\s*:)", " ", text)
    text = re.sub(r"(?<=\S)(?=discount\s+code)", " ", text, flags=re.IGNORECASE)
    text = normalize(_CHECKOUT_DISCOUNT_METADATA.sub(" ", text))
    expected_color, expected_size = normalize(color), normalize(size)
    # Plugin-property line items can prepend the native variant subtitle:
    # "Emerald Color: Emerald Size: 2". The explicit Color property is
    # authoritative, but both complete values must still match exactly.
    color_parts = re.split(r"\s*color\s*:\s*", text, maxsplit=1, flags=re.IGNORECASE)
    if len(color_parts) == 2:
        size_parts = re.split(
            r"\s*size\s*:\s*", color_parts[1], maxsplit=1, flags=re.IGNORECASE
        )
        if len(size_parts) != 2:
            return False, False
        actual_color = normalize(size_parts[0])
        actual_size = normalize(size_parts[1])
        color_ok = bool(expected_color) and actual_color.casefold() == expected_color.casefold()
        size_ok = bool(expected_size) and actual_size.casefold() == expected_size.casefold()
        return (color_ok, size_ok if color_ok else False)
    parts = re.split(r"\s+size\s*:\s*", text, maxsplit=1, flags=re.IGNORECASE)
    if len(parts) != 2:
        parts = re.split(r"\s+/\s+", text, maxsplit=1)
    if len(parts) != 2:
        # Mobile checkout can concatenate adjacent text nodes without a space.
        # Accept only the exact expected color followed by the case-sensitive
        # Size label; the complete remaining value must still equal the size.
        prefix = expected_color + "Size:"
        if not expected_color or not text.startswith(prefix):
            return False, False
        return True, bool(expected_size) and normalize(text[len(prefix):]).casefold() == expected_size.casefold()
    actual_color = re.sub(r"^color\s*:\s*", "", parts[0], flags=re.IGNORECASE)
    color_ok = bool(expected_color) and normalize(actual_color).casefold() == expected_color.casefold()
    size_ok = bool(expected_size) and normalize(parts[1]).casefold() == expected_size.casefold()
    # Ambiguous color text must not contribute a partially trusted size.
    return (color_ok, size_ok if color_ok else False)


def direct_product_urls(site_config: dict) -> list[str]:
    """Return the legacy Readonly Direct samples."""
    product = ((site_config or {}).get("pages") or {}).get("product") or {}
    raw = product.get("direct_urls")
    if isinstance(raw, (list, tuple)) and raw:
        return [str(item) for item in raw]
    single = str(product.get("url") or "").strip()
    return [single] if single else []


def full_samples(site_config: dict) -> list[dict]:
    """Return 2-3 Full samples with their option model/profile."""
    product = ((site_config or {}).get("pages") or {}).get("product") or {}
    profiles = product.get("option_profiles") or {}
    raw = product.get("full_samples")
    samples: list[dict] = []
    if isinstance(raw, (list, tuple)) and raw:
        for item in raw:
            if not isinstance(item, dict):
                continue
            slot = int(item.get("slot") or 0)
            url = str(item.get("url") or "").strip()
            profile_name = str(item.get("option_profile") or "").strip()
            profile = profiles.get(profile_name) if profile_name else None
            if slot not in (1, 2, 3) or not url:
                raise ValueError("full_samples entries require slot 1..3 and url")
            if profile_name and not isinstance(profile, dict):
                raise ValueError(f"unknown option_profile: {profile_name}")
            samples.append({
                "slot": slot,
                "url": url,
                "option_model": str(item.get("option_model") or "unknown"),
                "option_profile": profile or {},
                "option_profile_name": profile_name,
            })
    else:
        urls = direct_product_urls(site_config)
        slots = (1, 3) if len(urls) == 2 else (1, 2, 3)
        samples = [
            {"slot": slot, "url": url, "option_model": "legacy",
             "option_profile": {}, "option_profile_name": ""}
            for slot, url in zip(slots[:len(urls)], urls)
        ]
    samples.sort(key=lambda item: item["slot"])
    slots = [item["slot"] for item in samples]
    if len(samples) not in (2, 3) or len(set(slots)) != len(slots):
        raise ValueError("full_samples must contain 2 or 3 unique samples")
    return samples


class WebsiteSmokeV1Runner:
    """针对单个 BrowserRuntime 顺序执行 Full Journey（19 或 22 Cases）。"""

    def __init__(
        self,
        runtime,
        site_config: dict,
        viewport: str,
        artifact_dir: Optional[Path] = None,
        traffic_inventory=None,
        mutation_policy=None,
    ):
        self.runtime = runtime
        self.viewport = viewport
        self.artifact_dir = Path(artifact_dir) if artifact_dir else None
        self.page = runtime.page
        self.site_config = site_config
        self._context = getattr(runtime, "context", None)
        self._api_request = getattr(self._context, "request", None)
        self._mutation_policy = mutation_policy
        self.positive_query = str(((site_config.get("pages") or {}).get("search") or {}).get("smoke_query") or "")
        self.flow = self._build_flow(self.page)
        self.state: dict = {}
        self.results: Dict[str, CaseResult] = {}
        self.pre_clean_status = "PASS"
        self.pre_clean_error = ""
        self.cleanup_status = "BLOCKED"
        self.cleanup_error = ""
        self.cleanup_detail = "FINAL_CLEANUP_NOT_RUN"
        self.cleanup_reports = []
        self.precondition_cleanup_reports = []
        self.cleanup_artifact = None
        self._final_cleanup_done = False
        self.execution_phase = "CREATED"
        self.active_journey = None
        self.completed_journeys = []
        self.pre_clean_completed = False
        self.search_recovery_used = False
        self.cf_interruption = False
        self._extra_pages: List = []
        self._journey = ""
        self._traffic_inventory = traffic_inventory

        self.full_samples = full_samples(site_config)
        self.sample_slots = [sample["slot"] for sample in self.full_samples]
        try:
            plans = parse_full_sample_plans(site_config)
        except ValueError:
            plans = []
        self.sample_plans = {plan.slot: plan for plan in plans}
        self._resolved_samples = {}
        self._resolved_products = {}
        self._probed_products = {}
        self._probed_purchases = {}
        self.expected_case_ids = website_case_ids(self.sample_slots)

        self._cases: Dict[str, tuple] = {}
        for sample in self.full_samples:
            slot = sample["slot"]
            label = f"P{slot}"
            landing, variant, cart = website_direct_case_ids(slot)
            self._cases[landing] = (
                f"Direct PDP Landing [{label}: {sample['option_model']}]",
                [], "direct",
                lambda s=slot: self._c_direct01(s),
            )
            self._cases[variant] = (
                f"Direct PDP Variant + Add To Cart [{label}: {sample['option_model']}]",
                [landing], "direct",
                lambda s=slot: self._c_direct02(s),
            )
            self._cases[cart] = (
                f"Direct PDP Cart Consistency [{label}: {sample['option_model']}]",
                [variant], "direct",
                lambda s=slot: self._c_direct03(s),
            )

        self._cases[WEBSITE_MULTI_CART_CASE_ID] = (
            "Multi-Item Cart + Remove One", [], "direct",
            self._c_cart_multi,
        )
        self._cases.update({
            # ------------------------------------------------------- Search
            "WSMOKE-SEARCH-01": ("Search Entry Available", [], "search", self._c_search01),
            "WSMOKE-SEARCH-02": ("Search Returns Products", ["WSMOKE-SEARCH-01"], "search", self._c_search02),
            "WSMOKE-SEARCH-03": ("Search Result Opens PDP", ["WSMOKE-SEARCH-02"], "search", self._c_search03),
            "WSMOKE-SEARCH-04": ("Search Product Purchase", ["WSMOKE-SEARCH-03"], "search", self._c_search04),
            # ------------------------------------------------------- Browse
            "WSMOKE-HOME-01": ("Homepage Core Available", [], "browse", self._c_home01),
            "WSMOKE-NAV-01": ("Navigation Opens Collection", ["WSMOKE-HOME-01"], "browse", self._c_nav01),
            "WSMOKE-PLP-01": ("Collection Product Opens PDP", ["WSMOKE-NAV-01"], "browse", self._c_plp01),
            "WSMOKE-PDP-01": ("Purchase Variant Available", ["WSMOKE-PLP-01"], "browse", self._c_pdp01),
            "WSMOKE-CART-01": ("Add To Cart + Drawer", ["WSMOKE-PDP-01"], "browse", self._c_cart01),
            "WSMOKE-CART-02": ("Cart Variant Consistency", ["WSMOKE-CART-01"], "browse", self._c_cart02),
            "WSMOKE-CART-03": ("Cart Quantity Update", ["WSMOKE-CART-02"], "browse", self._c_cart03),
            "WSMOKE-CHECKOUT-01": ("Checkout Entry + Core + Consistency", ["WSMOKE-CART-03"], "browse", self._c_checkout01),
        })

    # ------------------------------------------------------------------- 辅助
    def _browser_failure_category(self, exc: Optional[BaseException] = None) -> Optional[str]:
        category = browser_failure_category(exc)
        if category:
            return category
        if exc is not None:
            value = getattr(exc, "category", None)
            if value in BROWSER_TARGET_FAILURES:
                return value
        runtime = getattr(self, "runtime", None)
        diagnostics = getattr(runtime, "diagnostics", None)
        checker = getattr(diagnostics, "page_is_crashed", None)
        page = getattr(self, "page", None)
        try:
            if callable(checker) and page is not None and checker(page):
                return "BROWSER_TARGET_CRASHED"
        except Exception:
            pass
        try:
            is_closed = getattr(page, "is_closed", None)
            if callable(is_closed) and is_closed():
                return "BROWSER_TARGET_CLOSED"
        except Exception:
            pass
        return None

    def _cf_detected(self) -> bool:
        """按挑战页特征判断当前页面是否被 Cloudflare 托管挑战拦截。"""
        if self._browser_failure_category() in BROWSER_TARGET_FAILURES:
            return False
        body = ""
        title = ""
        locator = getattr(self.page, "locator", None)
        if callable(locator):
            try:
                body = str(locator("body").first.evaluate(
                    "el => (el.innerText || el.textContent || '').slice(0, 2000)",
                    timeout=250,
                ) or "").lower()
            except Exception:
                body = ""
            try:
                title = str(locator("title").first.evaluate(
                    "el => (el.textContent || '').slice(0, 200)",
                    timeout=250,
                ) or "").lower()
            except Exception:
                title = ""
        else:
            try:
                body = self.page.content().lower()[:2000]
                title = (self.page.title() or "").lower()
            except Exception:
                return False
        return any(m in body or m in title for m in CF_CHALLENGE_MARKERS)

    def _capture_evidence(
        self,
        case_id: str,
        error: BaseException | None = None,
        trace_rel: Optional[str] = None,
        packet_context: Optional[dict] = None,
    ) -> tuple[List[dict], Optional[str]]:
        if self.artifact_dir is None:
            return [], None
        evidence: List[dict] = []
        capture_errors: List[str] = []
        if error is not None:
            try:
                from utils.failure_packet import capture_failure_packet
                context = packet_context or {}
                packet, packet_error = capture_failure_packet(
                    self.page,
                    self.artifact_dir,
                    self.viewport,
                    case_id,
                    error=error,
                    diagnostics=getattr(self.runtime, "diagnostics", None),
                    trace_path=trace_rel,
                    classification=getattr(error, "category", None)
                    or type(error).__name__,
                    failure_layer=context.get("failure_layer"),
                    criticality=context.get("criticality"),
                    attempts=int(context.get("attempts", 1)),
                    recovered=bool(context.get("recovered", False)),
                    recovery_reason=context.get("recovery_reason"),
                    first_failure=context.get("first_failure"),
                    steps=context.get("steps"),
                )
                evidence.extend(packet)
                if packet_error:
                    capture_errors.append(packet_error)
            except Exception:
                capture_errors.append("FAILURE_PACKET_CAPTURE_FAILED")
        rel = capture_case_failure(self.page, self.artifact_dir, self.viewport, case_id)
        if rel is not None:
            evidence.append({"type": "screenshot", "path": rel})
        else:
            capture_errors.append("SCREENSHOT_CAPTURE_FAILED")

        try:
            search_diagnostic = find_search_home_url_diagnostic(error)
            if search_diagnostic is not None:
                diag_rel = write_search_home_url_diagnostic(
                    search_diagnostic, self.artifact_dir, self.viewport, case_id
                )
                evidence.append({"type": "search_home_url_diagnostic", "path": diag_rel})
        except Exception as exc:
            capture_errors.append(
                f"URL_DIAGNOSTIC_SIDECAR_WRITE_FAILED:{type(exc).__name__}"
            )

        if case_id == "WSMOKE-CART-03":
            drawer = self.flow.state.get("drawer")
            diagnostics = drawer.quantity_diagnostics() if isinstance(drawer, CartDrawer) else []
            if diagnostics:
                diag_rel = f"{self.viewport}/{case_id}-quantity-timeline.json"
                runtime = self.runtime.metadata()
                payload = {
                    "case_id": case_id,
                    "viewport": self.viewport,
                    "browser_engine": runtime.get("engine"),
                    "device": runtime.get("device"),
                    "viewport_size": runtime.get("viewport_size"),
                    "quantity_operations": diagnostics,
                }
                try:
                    write_results_json(payload, self.artifact_dir / diag_rel)
                except Exception as exc:
                    capture_errors.append(
                        f"QUANTITY_DIAGNOSTIC_WRITE_FAILED:{type(exc).__name__}"
                    )
                else:
                    evidence.append({"type": "quantity_timeline", "path": diag_rel})

        return evidence, "; ".join(capture_errors) if capture_errors else None

    @staticmethod
    def _quantity_diagnostic_detail(drawer: CartDrawer) -> str:
        """生成可安全进入 failure detail 的紧凑数量时间线。"""
        diagnostics = drawer.quantity_diagnostics()
        if not diagnostics:
            return "quantity_diagnostic=unavailable"
        diagnostic = diagnostics[-1]
        after_api = diagnostic.get("quantity_after_cart_api_read_snapshot") or {}
        return (
            f"quantity_before={diagnostic.get('quantity_before')} "
            f"quantity_immediate_after_click={diagnostic.get('quantity_immediate_after_click')} "
            f"quantity_after_change_response={diagnostic.get('quantity_after_change_response')} "
            f"quantity_after_dom_wait={diagnostic.get('quantity_after_dom_wait')} "
            f"quantity_before_cart_api_read={diagnostic.get('quantity_before_cart_api_read')} "
            f"quantity_after_cart_api_read={diagnostic.get('quantity_after_cart_api_read')} "
            f"value_attribute_after_api={after_api.get('value_attribute')} "
            f"input_value_after_api={after_api.get('input_value')} "
            f"backend_quantity={diagnostic.get('backend_quantity')} "
            f"cart_change_http_status={diagnostic.get('cart_change_http_status')} "
            f"response_item_count={diagnostic.get('response_item_count')} "
            f"response_target_line_quantity={diagnostic.get('response_target_line_quantity')} "
            f"same_cart_line_verified={diagnostic.get('same_cart_line_verified')}"
        )

    def _mark_cf(self) -> None:
        self.cf_interruption = True

    def _traffic_observe(self, operation: str, *args, **kwargs) -> None:
        """Best-effort observation hook; collection can never fail a business Case."""
        if operation == "set_scope" and self._mutation_policy is not None:
            try:
                self._mutation_policy.set_scope(
                    kwargs.get("viewport", args[0] if args else self.viewport),
                    kwargs.get("journey", args[1] if len(args) > 1 else self._journey),
                    kwargs.get("case_id", args[2] if len(args) > 2 else None),
                    kwargs.get("scope_name"),
                )
            except Exception:
                # Mutation policy attachment is a safety boundary; a scope
                # attribution failure must not break the business case.
                pass
        inventory = self._traffic_inventory
        if inventory is None:
            return
        try:
            getattr(inventory, operation)(*args, **kwargs)
        except Exception as exc:  # observation layer is intentionally non-blocking
            try:
                inventory.record_error(f"runner.{operation}", exc)
            except Exception:
                pass

    def _build_flow(self, page) -> ShoppingFlow:
        """Use the original Context session and policies for every business Page."""
        return ShoppingFlow(
            page, self.site_config, self.viewport,
            access_policy=self.runtime.access_policy,
            api_request=self._api_request,
            mutation_policy=self._mutation_policy,
        )

    def _adopt_business_page(self, actual_page) -> None:
        """切换当前业务 Page；保留旧 Page 到 Context 生命周期结束时清理。"""
        if actual_page is None:
            return
        try:
            if actual_page.is_closed():
                raise FlowError("BUSINESS_PAGE_ADOPTION_REJECTED", "PAGE_CLOSED")
            if self._context is None or actual_page.context is not self._context:
                raise FlowError("BUSINESS_PAGE_ADOPTION_REJECTED", "PAGE_CONTEXT_MISMATCH")
            if (self._api_request is None
                    or self._context.request is not self._api_request
                    or not callable(self._api_request.get)
                    or not callable(self._api_request.post)):
                raise FlowError("BUSINESS_PAGE_ADOPTION_REJECTED", "CONTEXT_API_UNAVAILABLE")
            if self._mutation_policy is None:
                raise FlowError("BUSINESS_PAGE_ADOPTION_REJECTED", "MUTATION_POLICY_UNAVAILABLE")
        except FlowError:
            raise
        except Exception:
            raise FlowError("BUSINESS_PAGE_ADOPTION_REJECTED", "PAGE_SESSION_UNVERIFIED") from None
        flow = self._build_flow(actual_page)
        if actual_page is not self.page:
            self._extra_pages.append(self.page)
        self.page = actual_page
        self._traffic_observe("set_active_page", actual_page, self.viewport)
        self.flow = flow

    def _run_case(self, case_id: str, name: str, deps: List[str], fn: Callable) -> None:
        self._traffic_observe(
            "set_scope",
            self.viewport,
            journey=self._journey,
            case_id=case_id,
            scope_name="CASE",
        )
        # 仅同一 Journey 内部依赖
        for dep in deps:
            dep_result = self.results.get(dep)
            if dep_result is None or dep_result.status != STATUS_PASS:
                ts = iso_now()
                self.results[case_id] = CaseResult(
                    case_id, name, STATUS_BLOCKED, ts, ts, 0,
                    detail=f"prerequisite not PASS: {dep}",
                    failure_classification="BLOCKED_BY_DEPENDENCY",
                    criticality=case_criticality(case_id),
                    blocked_by=[dep],
                )
                return
        started_ts = iso_now()
        started = time.perf_counter()
        flow_state_before = (
            dict(self.flow.state)
            if isinstance(getattr(getattr(self, "flow", None), "state", None), dict)
            else None
        )
        runner_state_before = (
            dict(self.state) if isinstance(getattr(self, "state", None), dict) else None
        )
        attempts = 0
        first_failure = None
        while True:
            attempts += 1
            self._begin_trace(case_id)
            trace = None
            try:
                with case_trace() as trace:
                    with step(f"case.{case_id}"):
                        detail = fn()
            except FlowError as exc:
                crash_category = self._browser_failure_category(exc)
                cf_now = False if crash_category else self._cf_detected()
                category = crash_category or ("PAGE_LOAD_FAILURE" if cf_now else exc.category)
                layer = failure_layer_for(
                    category, cf_interruption=cf_now, exc_name=type(exc).__name__
                )
                if category in BROWSER_TARGET_FAILURES:
                    layer = "ENVIRONMENT"
                if (attempts < MAX_CASE_ATTEMPTS
                        and is_retryable_layer(layer)
                        and category not in BROWSER_TARGET_FAILURES):
                    first_failure = first_failure or {
                        **first_failure_record(category, layer, str(exc)),
                        "attempt": attempts,
                    }
                    self._end_trace(case_id, keep=False)
                    if cf_now:
                        self._mark_cf()
                    if flow_state_before is not None:
                        self.flow.state.clear()
                        self.flow.state.update(flow_state_before)
                    if runner_state_before is not None:
                        self.state.clear()
                        self.state.update(runner_state_before)
                    continue
                trace_rel = self._end_trace(case_id, keep=True)
                # Cloudflare 判定仅针对当前 Case（页面当前处于挑战页时才归因访问层）
                if cf_now:
                    self._mark_cf()
                duration = int((time.perf_counter() - started) * 1000)
                recovery_reason = (
                    "; ".join(trace.recovery_reasons) if trace and trace.recovery_reasons else None
                )
                packet_context = {
                    "failure_layer": layer,
                    "criticality": case_criticality(case_id),
                    "attempts": attempts,
                    "recovered": bool(trace and trace.recovered),
                    "recovery_reason": recovery_reason,
                    "first_failure": first_failure,
                    "steps": trace.snapshot() if trace else [],
                }
                evidence, ev_error = self._capture_evidence(
                    case_id, exc, trace_rel, packet_context
                )
                detail = (
                    f"AUTOMATION_ACCESS: Cloudflare Stability Failure | {exc}" if cf_now else str(exc)
                )
                self.results[case_id] = CaseResult(
                    case_id, name, STATUS_FAIL, started_ts, iso_now(), duration,
                    detail=detail, failure_classification=category,
                    failure_layer=layer, criticality=case_criticality(case_id),
                    attempts=attempts, recovered=bool(trace and trace.recovered),
                    recovery_reason=recovery_reason, first_failure=first_failure,
                    steps=trace.snapshot() if trace else [],
                    evidence=evidence, evidence_capture_error=ev_error,
                )
                return
            except Exception as exc:  # noqa: BLE001 — case isolation is the contract
                crash_category = self._browser_failure_category(exc)
                cf_now = False if crash_category else self._cf_detected()
                category = crash_category or (
                    "PAGE_LOAD_FAILURE" if cf_now else (
                        getattr(exc, "category", None) or type(exc).__name__
                    )
                )
                layer = failure_layer_for(
                    category, cf_interruption=cf_now, exc_name=type(exc).__name__
                )
                if category in BROWSER_TARGET_FAILURES:
                    layer = "ENVIRONMENT"
                if (attempts < MAX_CASE_ATTEMPTS
                        and is_retryable_layer(layer)
                        and category not in BROWSER_TARGET_FAILURES):
                    first_failure = first_failure or {
                        **first_failure_record(
                            category, layer, f"{type(exc).__name__}: {exc}"
                        ),
                        "attempt": attempts,
                    }
                    self._end_trace(case_id, keep=False)
                    if cf_now:
                        self._mark_cf()
                    if flow_state_before is not None:
                        self.flow.state.clear()
                        self.flow.state.update(flow_state_before)
                    if runner_state_before is not None:
                        self.state.clear()
                        self.state.update(runner_state_before)
                    continue
                trace_rel = self._end_trace(case_id, keep=True)
                if cf_now:
                    self._mark_cf()
                duration = int((time.perf_counter() - started) * 1000)
                recovery_reason = (
                    "; ".join(trace.recovery_reasons) if trace and trace.recovery_reasons else None
                )
                packet_context = {
                    "failure_layer": layer,
                    "criticality": case_criticality(case_id),
                    "attempts": attempts,
                    "recovered": bool(trace and trace.recovered),
                    "recovery_reason": recovery_reason,
                    "first_failure": first_failure,
                    "steps": trace.snapshot() if trace else [],
                }
                evidence, ev_error = self._capture_evidence(
                    case_id, exc, trace_rel, packet_context
                )
                detail = (
                    f"AUTOMATION_ACCESS: Cloudflare Stability Failure | {type(exc).__name__}: {exc}"
                    if cf_now
                    else f"{type(exc).__name__}: {exc}"
                )
                self.results[case_id] = CaseResult(
                    case_id, name, STATUS_FAIL, started_ts, iso_now(), duration,
                    detail=detail, failure_classification=category,
                    failure_layer=layer, criticality=case_criticality(case_id),
                    attempts=attempts, recovered=bool(trace and trace.recovered),
                    recovery_reason=recovery_reason, first_failure=first_failure,
                    steps=trace.snapshot() if trace else [],
                    evidence=evidence, evidence_capture_error=ev_error,
                )
                return
            else:
                self._end_trace(case_id, keep=False)
                duration = int((time.perf_counter() - started) * 1000)
                reasons = list(trace.recovery_reasons) if trace else []
                if attempts > 1 and "INFRA_RETRY" not in reasons:
                    reasons.append("INFRA_RETRY")
                recovery_reason = "; ".join(reasons) if reasons else None
                self.results[case_id] = CaseResult(
                    case_id, name, STATUS_PASS, started_ts, iso_now(), duration,
                    detail=detail or "",
                    criticality=case_criticality(case_id),
                    attempts=attempts,
                    recovered=bool((trace and trace.recovered) or attempts > 1),
                    recovery_reason=recovery_reason,
                    first_failure=first_failure,
                    steps=trace.snapshot() if trace else [],
                )
                return

    def _begin_trace(self, case_id: str) -> None:
        begin = getattr(self.runtime, "begin_case_trace", None)
        if callable(begin):
            try:
                begin(case_id)
            except Exception:
                pass

    def _end_trace(self, case_id: str, *, keep: bool) -> Optional[str]:
        end = getattr(self.runtime, "end_case_trace", None)
        if not callable(end) or self.artifact_dir is None:
            return None
        try:
            return end(case_id, self.artifact_dir, self.viewport, keep=keep)
        except Exception:
            return None

    def _journey_cases(self, journey: str) -> List[str]:
        return [cid for cid, (_, _n, j, _f) in self._cases.items() if j == journey]

    def _close_journey_page(self, page) -> None:
        if page is None or page is getattr(self.runtime, "page", None):
            return
        boundary = None
        try:
            from utils.request_boundary import ensure_request_boundary
            if self._context is not None:
                boundary = ensure_request_boundary(self._context)
        except Exception:
            boundary = None
        if boundary is not None:
            boundary.begin_page_disposal([page])
        try:
            try:
                page.close()
            except Exception:
                pass
        finally:
            if boundary is not None:
                boundary.end_page_disposal([page])

    def _start_journey_page(self) -> None:
        """Give each Journey an isolated Page in the shared Context."""
        create = getattr(self.runtime, "new_business_page", None)
        if not callable(create) or self._context is None:
            return
        old = self.page
        try:
            new_page = create()
        except Exception:
            return
        if new_page is None or new_page is old:
            return
        self._close_journey_page(old)
        self.page = new_page
        self.flow = self._build_flow(new_page)

    def _run_journey(self, journey: str) -> None:
        """按注册表顺序执行某 Journey 的全部 Case（内部依赖链）。"""
        self._journey = journey
        self._start_journey_page()
        for case_id in self._journey_cases(journey):
            name, deps, _j, fn = self._cases[case_id]
            self._run_case(case_id, name, deps, fn)

    def _journey_cleanup(self) -> None:
        """Keep every cleanup outcome; no earlier PASS can hide a later failure."""
        self._traffic_observe(
            "set_scope", self.viewport, journey="infrastructure", case_id=None,
            scope_name=f"{self._journey.upper()}_JOURNEY_CLEANUP",
        )
        self.flow.last_cleanup_report = None
        try:
            if self._mutation_policy is not None:
                self._mutation_policy.set_scope(
                    self.viewport, "infrastructure", None,
                    scope_name=f"{self._journey.upper()}_JOURNEY_CLEANUP",
                )
            self.flow.cleanup_cart(journey=self._journey)
        except Exception:
            # The flow stores a safe report before raising. Never expose the
            # exception's request content, or overwrite a business Case result.
            pass
        report = self.flow.last_cleanup_report
        if report is None:
            report = cleanup_report(self._journey, self.viewport)
            report["safe_error_code"] = "CLEANUP_REPORT_UNAVAILABLE"
        self.cleanup_reports.append(dict(report))
        self._update_cleanup_summary()

    def _update_cleanup_summary(self) -> None:
        precondition_reports = getattr(self, "precondition_cleanup_reports", [])
        all_reports = [*self.cleanup_reports, *precondition_reports]
        statuses = [item["status"] for item in all_reports]
        self.cleanup_status = ("FAIL" if "FAIL" in statuses else
                               "BLOCKED" if "BLOCKED" in statuses else "PASS")
        self.cleanup_error = "; ".join(
            item["safe_error_code"] for item in all_reports
            if item["status"] != "PASS"
        )
        self.cleanup_detail = "CART_VERIFIED_EMPTY" if self.cleanup_status == "PASS" else "CLEANUP_UNVERIFIED"

    def cleanup_contract_snapshot(self) -> dict:
        snapshot = {"contract_version": 3, "progress": {
            "phase": self.execution_phase, "active_journey": self.active_journey,
            "completed_journeys": list(self.completed_journeys),
            "pre_clean_completed": self.pre_clean_completed,
            "recorded_case_ids": list(self.results),
            "final_cleanup_attempted": self._final_cleanup_done,
        }}
        precondition_reports = getattr(self, "precondition_cleanup_reports", [])
        if precondition_reports:
            snapshot["precondition_reports"] = [
                dict(report) for report in precondition_reports
            ]
        return snapshot

    def finalize_cleanup(self) -> None:
        """Idempotent final cleanup, also called by CLI before policy detach."""
        if self._final_cleanup_done:
            return
        self._final_cleanup_done = True
        self._journey = "browse"
        try:
            self._journey_cleanup()
        except Exception:
            report = cleanup_report("browse", self.viewport)
            report["safe_error_code"] = "FINAL_CLEANUP_UNAVAILABLE"
            self.cleanup_reports = [r for r in self.cleanup_reports if r["journey"] != "browse"]
            self.cleanup_reports.append(report)
            self._update_cleanup_summary()

    # ------------------------------------------------------------ 一致性辅助
    def _flow_select_purchasable_variant(self) -> tuple[str, str]:
        """Use the combined selector when available; keep legacy doubles alive."""
        if hasattr(self.flow, "select_purchasable_variant"):
            return self.flow.select_purchasable_variant()
        color = self.flow.select_color()
        size = self.flow.select_size()
        return color, size

    def _capture_selected_variant(self) -> None:
        """记录 PDP 当前选中颜色 / 尺码到 flow state（基于 radio.checked）。"""
        prod = self.flow.state["prod"]
        color = prod.get_selected_color()
        size = prod.get_selected_size()
        if not color or not size:
            raise FlowError(
                "VARIANT_SELECTION_FAILURE",
                f"selected color={color!r} size={size!r}",
            )
        self.flow.state["color"] = color
        self.flow.state["size"] = size

    def _cart_consistency(self, mismatch_prefix: str, stored_title: str) -> str:
        """验证购物车与 PDP 状态一致（商品/颜色/尺码/数量=1）。

        商品身份：PDP h1 应用 text-transform: capitalize，innerText 与
        存储标题（购物车显示形态）存在 CSS 大小写差异时不算身份不一致。
        """
        rendered = self.flow.state["pdp_title"]
        cart_title = self.flow.state["cart_title"]
        product_basis = product_match_basis(
            rendered,
            cart_title,
            pdp_url=self.flow.state.get("pdp_url", ""),
            cart_identity=self.flow.state.get("cart_identity"),
            pdp_title_stored=stored_title,
        )
        product_ok = product_basis is not None
        note = (
            " rendered_title=CSS_CAPITALIZE_DIFFERENCE"
            if product_basis == "STORED_TITLE"
            else " product_identity=PRODUCT_PATH"
            if product_basis == "PRODUCT_PATH"
            else ""
        )
        color_ok = normalize(self.flow.state["color"]) == normalize(self.flow.state["cart_color"])
        size_ok = normalize(self.flow.state["size"]) == normalize(self.flow.state["cart_size"])
        qty_ok = int(self.flow.state["cart_qty"] or 0) == 1
        if not product_ok:
            raise FlowError(
                f"{mismatch_prefix}_PRODUCT_MISMATCH",
                f"PDP={rendered[:60]!r} Cart={cart_title[:60]!r}",
            )
        if not color_ok:
            raise FlowError(
                f"{mismatch_prefix}_COLOR_MISMATCH",
                f"color={self.flow.state['color']!r} cart_color={self.flow.state['cart_color']!r}",
            )
        if not size_ok:
            raise FlowError(
                f"{mismatch_prefix}_SIZE_MISMATCH",
                f"size={self.flow.state['size']!r} cart_size={self.flow.state['cart_size']!r}",
            )
        if not qty_ok:
            raise FlowError(
                f"{mismatch_prefix}_QUANTITY_MISMATCH",
                f"cart_qty={self.flow.state['cart_qty']!r}",
            )
        return f"product=match color=match size=match qty={self.flow.state['cart_qty']}{note}"

    def _stored_title(self, prod: ProductPage, fallback: str) -> str:
        """读取 PDP 标题存储形态（textContent），失败回退渲染形态。"""
        try:
            return " ".join(prod.title().evaluate("el => el.textContent").split())
        except Exception:
            return fallback

    def mutation_summary(self) -> dict:
        """Return the transactional mutation audit for this viewport."""
        if self._mutation_policy is not None:
            return self._mutation_policy.summary()
        return missing_transactional_mutation_summary()

    # -------------------------------------------------------------------- API
    def run_all(self) -> List[CaseResult]:
        self.execution_phase = "PRE_CLEAN"
        # 前置：API 级购物车清理（基础设施，不产生业务页面导航）
        self._traffic_observe(
            "set_scope",
            self.viewport,
            journey="infrastructure",
            case_id=None,
            scope_name="PRE_CLEAN",
        )
        try:
            if self._mutation_policy is not None:
                self._mutation_policy.set_scope(self.viewport, "infrastructure", None, "PRE_CLEAN")
            self.flow.pre_clean_cart()
            self.pre_clean_completed = True
        except FlowError as exc:
            self.execution_phase = "PRE_CLEAN_FAILED"
            self.pre_clean_status = "BLOCKED" if exc.category == "CART_PRECONDITION_UNVERIFIED" else "FAIL"
            self.pre_clean_error = f"{exc.category}: {exc}"
            self._block_all_cases("pre-clean")
            return list(self.results.values())
        finally:
            if self.flow.last_cleanup_report is not None:
                self.cleanup_reports.append(dict(self.flow.last_cleanup_report))

        # Keep business order; final cleanup runs even if journey execution raises.
        try:
            for journey in ("direct", "search", "browse"):
                self.execution_phase = "JOURNEY"
                self.active_journey = journey
                self._run_journey(journey)
                self.completed_journeys.append(journey)
                self.execution_phase = "JOURNEY_CLEANUP"
                if journey != "browse":
                    self._journey_cleanup()
            self.active_journey = None
            self.execution_phase = "COMPLETE"
        finally:
            self.finalize_cleanup()

        # 关闭多余旧页面，保持单 active business page。Disposal is intentional
        # and its in-flight requests must not be reported as business failures.
        if self._context is not None:
            from utils.request_boundary import ensure_request_boundary
            ensure_request_boundary(self._context).begin_finalization()
        if self._extra_pages:
            from utils.request_boundary import ensure_request_boundary
            boundary = (ensure_request_boundary(self._context)
                        if self._context is not None else None)
            if boundary is not None:
                boundary.begin_page_disposal(self._extra_pages)
            try:
                for p in self._extra_pages:
                    try:
                        p.close()
                    except Exception:
                        pass
            finally:
                if boundary is not None:
                    boundary.end_page_disposal(self._extra_pages)
                self._extra_pages = []
        return list(self.results.values())

    def _block_all_cases(self, blocked_by: str) -> None:
        """前置清理无法确认时阻止所有 Case，避免在未知购物车状态上运行。"""
        ts = iso_now()
        classification = "CART_PRECONDITION_UNVERIFIED" if self.pre_clean_status == "BLOCKED" else "PRECONDITION_CART_CLEAN_FAILURE"
        for case_id, (name, _deps, _journey, _fn) in self._cases.items():
            self.results[case_id] = CaseResult(
                case_id,
                name,
                STATUS_BLOCKED,
                ts,
                ts,
                0,
                detail=self.pre_clean_error or "pre-clean failed",
                failure_classification=classification,
                failure_layer="ENVIRONMENT",
                criticality=case_criticality(case_id),
                blocked_by=[blocked_by],
            )

    # ============================================================ Journey Direct
    def _assert_line_price(self, expected_price, prefix: str) -> str:
        """Compare the displayed PDP price with the pre-discount cart unit price."""
        line = self.flow.cart_state_line(0)
        raw = line.get("price")
        if raw is None:
            raw = line.get("final_price")
        actual = cents_to_money(raw)
        expected = parse_money(expected_price)
        if expected is None or actual is None:
            raise FlowError(
                f"{prefix}_PRICE_UNAVAILABLE",
                f"pdp={expected_price!r} cart={raw!r}",
            )
        if actual != expected:
            raise FlowError(
                f"{prefix}_PRICE_MISMATCH",
                f"pdp={expected} cart={actual}",
            )
        final = cents_to_money(line.get("final_price"))
        detail = f"unit_price={actual}"
        if final is not None and final != actual:
            detail += f" discounted_unit={final}"
        return detail

    def _assert_cart_subtotal(self, quantity: int, prefix: str) -> str:
        """Compare backend subtotal with the current cart line's unit price."""
        line = self.flow.cart_state_line(0)
        raw = line.get("final_price")
        if raw is None:
            raw = line.get("price")
        unit = cents_to_money(raw)
        subtotal = self.flow.cart_subtotal()
        if unit is None or subtotal is None:
            raise FlowError(
                f"{prefix}_SUBTOTAL_UNAVAILABLE",
                f"unit={raw!r} subtotal={subtotal!r}",
            )
        expected = unit * quantity
        if subtotal != expected:
            raise FlowError(
                f"{prefix}_SUBTOTAL_MISMATCH",
                f"expected={expected} cart_subtotal={subtotal}",
            )
        return f"subtotal={subtotal}"

    def _sample(self, slot: int) -> dict:
        for sample in self.full_samples:
            if sample["slot"] == slot:
                return sample
        raise FlowError("DIRECT_PDP_SAMPLE_MISSING", f"slot={slot}")

    def _product_page(self, sample: Optional[dict] = None):
        profile = (sample or {}).get("option_profile") or {}
        return ProductPage(
            self.page, self.site_config, self.viewport,
            option_profile=profile,
        )

    _DIRECT_TRANSIENT_FLOW_KEYS = (
        "prod", "drawer", "pdp_title", "pdp_url", "pdp_path", "pdp_price",
        "color", "size", "cart_title", "cart_color", "cart_size", "cart_qty",
        "cart_identity", "product_match_basis", "_last_cart_read_diagnostic",
    )

    def resolved_samples_snapshot(self) -> list[dict]:
        """Return bounded per-slot candidate/fallback metadata for artifacts."""
        plans = getattr(self, "sample_plans", None) or {}
        resolved_map = getattr(self, "_resolved_samples", None) or {}
        snapshot: list[dict] = []
        for slot in sorted(plans):
            resolved = resolved_map.get(slot)
            if resolved is not None:
                snapshot.append(resolved.to_metadata())
            else:
                snapshot.append(
                    {
                        "slot": slot,
                        "option_model": plans[slot].option_model,
                        "candidate_count": len(plans[slot].candidates),
                        "status": "NOT_RESOLVED",
                    }
                )
        return snapshot

    def _probe_direct_candidate(self, plan, candidate, index, count):
        product = ProductPage(
            self.page,
            self.site_config,
            self.viewport,
            option_profile=dict(candidate.option_profile),
        )
        try:
            product.open_url(candidate.url)
        except Exception as exc:
            if self._cf_detected():
                self._mark_cf()
                raise FlowError(
                    "PAGE_LOAD_FAILURE",
                    "AUTOMATION_ACCESS: Cloudflare Stability Failure | direct PDP open",
                ) from exc
            raise FlowError(
                "DIRECT_PDP_LANDING_FAILURE",
                f"{type(exc).__name__}: {exc}",
            ) from exc
        if self._cf_detected():
            self._mark_cf()
            raise FlowError(
                "PAGE_LOAD_FAILURE",
                "AUTOMATION_ACCESS: Cloudflare Stability Failure | direct PDP candidate",
            )
        actual_path = urlparse(self.page.url).path.rstrip("/")
        expected_path = urlparse(candidate.url).path.rstrip("/")
        if not actual_path.startswith("/products/") or (
            expected_path and actual_path != expected_path
        ):
            raise SampleHealthError(
                "SAMPLE_PATH_MISMATCH",
                f"expected_path={expected_path} actual_path={actual_path}",
            )
        try:
            purchase = product.validate_purchase_area(phase="pre_selection")
        except PurchaseAreaReadinessError as exc:
            raise SampleHealthError(
                "SAMPLE_PURCHASE_AREA_UNAVAILABLE", str(exc)
            ) from exc
        model_check = product.verify_option_model(plan.option_model)
        if model_check.get("status") == "MISMATCH":
            raise SampleHealthError(
                "OPTION_MODEL_MISMATCH",
                f"declared={plan.option_model} detected={model_check.get('detected')}",
            )
        try:
            color, size = product.select_purchasable_variant()
        except NoPurchasableVariantError as exc:
            raise SampleHealthError("NO_PURCHASABLE_VARIANT", str(exc)) from exc
        except PurchaseAreaReadinessError as exc:
            raise SampleHealthError("SAMPLE_READINESS_FAILED", str(exc)[:240]) from exc
        self._probed_products[plan.slot] = product
        self._probed_purchases[plan.slot] = purchase
        return {
            "selected_variant": {"color": color, "size": size},
            "purchase": {
                "colors": int(purchase.get("colors", 0)),
                "sizes": int(purchase.get("sizes", 0)),
            },
            "option_model_check": {
                key: model_check.get(key)
                for key in (
                    "declared",
                    "detected",
                    "confidence",
                    "status",
                    "color_axis",
                    "size_axis",
                    "evidence",
                )
            },
        }

    def _resolve_direct_sample(self, slot: int):
        cached = getattr(self, "_resolved_samples", {}).get(slot)
        if cached is not None:
            return (
                cached,
                self._resolved_products[slot],
                self._probed_purchases.get(slot, {}),
            )
        plans = getattr(self, "sample_plans", None) or {}
        plan = plans.get(slot)
        if plan is None:
            return None
        if not hasattr(self, "_resolved_samples"):
            self._resolved_samples = {}
            self._resolved_products = {}
            self._probed_products = {}
            self._probed_purchases = {}
        try:
            resolved = SampleResolver().resolve(
                plan, self._probe_direct_candidate
            )
        except SampleResolutionError as exc:
            self._probed_products.pop(slot, None)
            self._probed_purchases.pop(slot, None)
            raise FlowError(exc.category, str(exc)) from exc
        product = self._probed_products.pop(slot, None)
        purchase = self._probed_purchases.pop(slot, {})
        if product is None:
            raise FlowError(
                "DIRECT_PDP_LANDING_FAILURE", "sample probe returned no page object"
            )
        self._resolved_samples[slot] = resolved
        self._resolved_products[slot] = product
        return resolved, product, purchase

    def _prepare_independent_direct_sample(self, slot: int) -> None:
        """Make each Direct sample start from verified empty cart and fresh state."""
        for key in self._DIRECT_TRANSIENT_FLOW_KEYS:
            self.flow.state.pop(key, None)
        # Synthetic single-page runners used by readiness tests intentionally
        # have no browser runtime; production runs always bind a Context and
        # must prove the cart is empty before each independent sample.
        if getattr(self, "_context", None) is None:
            return
        try:
            self.flow.cleanup_cart(journey="direct")
        except FlowError as exc:
            raise FlowError(
                "CART_PRECONDITION_UNVERIFIED",
                f"direct sample P{slot} cart precondition: {exc.category}",
            ) from exc
        finally:
            report = getattr(self.flow, "last_cleanup_report", None)
            if isinstance(report, dict):
                self.precondition_cleanup_reports.append(dict(report))
                self._update_cleanup_summary()

    def _c_direct01(self, slot: int = 1) -> str:
        """Direct PDP Landing：固定商品样本直达 PDP，购买区完整初始化。"""
        self._prepare_independent_direct_sample(slot)
        plans = getattr(self, "sample_plans", None) or {}
        if slot in plans:
            resolved, prod, purchase = self._resolve_direct_sample(slot)
            if not purchase:
                # Only reachable for a cached resolution (e.g. repeated case
                # invocation): read minimal session state from the page.
                purchase = prod.validate_purchase_area(phase="pre_selection")
            self.flow.state["prod"] = prod
            self.state[f"direct_{slot}_prod"] = prod
            path = urlparse(self.page.url).path
            self.state[f"direct_{slot}_path"] = path
            title, price = purchase["title"], purchase["price"]
            color_count, size_count = purchase["colors"], purchase["sizes"]
            self.flow.capture_pdp_state(title=title, price=price)
            self.state[f"direct_{slot}_stored_title"] = self._stored_title(prod, title)
            self.state[f"direct_{slot}_price"] = price
            self.state[f"direct_{slot}_resolved"] = resolved
            model = resolved.option_model
            model_status = (
                resolved.probe.get("option_model_check", {}).get("status", "UNCONFIRMED")
                if isinstance(resolved.probe, dict)
                else "UNCONFIRMED"
            )
            fallback_reasons = ",".join(
                str(item.get("reason") or "UNKNOWN") for item in resolved.failures
            )
            suffix = (
                f" sample_candidate={resolved.candidate_index + 1}/{resolved.candidate_count}"
                f" fallback_used={str(resolved.fallback_used).lower()}"
                f" option_model_check={model_status}"
            )
            if fallback_reasons:
                suffix += f" fallback_reasons={fallback_reasons}"
            return (
                f"entry_mode=DIRECT product_sample=P{slot} option_model={model} "
                f"product_path={path} title={title[:40]!r} price={price} "
                f"color_options={color_count} size_options={size_count} "
                "pre_selection_ready=True" + suffix
            )
        samples = getattr(self, "full_samples", None)
        sample = self._sample(slot) if samples else None
        prod = self._product_page(sample) if sample else ProductPage(
            self.page, self.site_config, self.viewport
        )
        self.flow.state["prod"] = prod
        self.state[f"direct_{slot}_prod"] = prod
        try:
            if sample:
                prod.open_url(sample["url"])
            else:
                prod.open()
        except Exception as exc:
            if self._cf_detected():
                self._mark_cf()
                raise FlowError(
                    "PAGE_LOAD_FAILURE",
                    "AUTOMATION_ACCESS: Cloudflare Stability Failure | direct PDP open",
                ) from exc
            raise FlowError("DIRECT_PDP_LANDING_FAILURE", f"{type(exc).__name__}: {exc}") from exc
        path = urlparse(self.page.url).path
        self.state[f"direct_{slot}_path"] = path
        try:
            purchase = self.flow.validate_purchase_area(phase="pre_selection")
        except FlowError as exc:
            raise FlowError("DIRECT_PDP_PURCHASE_AREA_NOT_AVAILABLE", str(exc)) from exc
        title, price = purchase["title"], purchase["price"]
        color_count, size_count = purchase["colors"], purchase["sizes"]
        self.flow.capture_pdp_state(title=title, price=price)
        self.state[f"direct_{slot}_stored_title"] = self._stored_title(prod, title)
        self.state[f"direct_{slot}_price"] = price
        model = (sample or {}).get("option_model", "legacy")
        return (
            f"entry_mode=DIRECT product_sample=P{slot} option_model={model} "
            f"product_path={path} title={title[:40]!r} price={price} "
            f"color_options={color_count} size_options={size_count} "
            "pre_selection_ready=True"
        )

    def _c_direct02(self, slot: int = 1) -> str:
        """Direct PDP Variant + Add To Cart：变体可选、真实加购、抽屉打开。"""
        state = getattr(self, "state", {}) or {}
        flow_state = getattr(self.flow, "state", {}) or {}
        prod = state.get(f"direct_{slot}_prod") or flow_state.get("prod")
        if prod is not None and hasattr(self.flow, "state"):
            self.flow.state["prod"] = prod
        price = state.get(f"direct_{slot}_price")
        if price is not None and hasattr(self.flow, "state"):
            self.flow.state["pdp_price"] = price
        if hasattr(self.flow, "select_purchasable_variant"):
            try:
                color, size = self.flow.select_purchasable_variant()
            except FlowError:
                raise
            except Exception as exc:
                raise FlowError(
                    "DIRECT_PDP_VARIANT_SELECTION_FAILURE",
                    f"{type(exc).__name__}: {exc}",
                ) from exc
        else:
            # Existing unit fixtures synthesize a minimal flow with only the
            # legacy single-axis selection methods.
            try:
                color = self.flow.select_color()
            except FlowError:
                raise
            except Exception as exc:
                raise FlowError("DIRECT_PDP_COLOR_SELECTION_FAILURE", f"{type(exc).__name__}: {exc}") from exc
            try:
                size = self.flow.select_size()
            except FlowError:
                raise
            except Exception as exc:
                raise FlowError("DIRECT_PDP_SIZE_SELECTION_FAILURE", f"{type(exc).__name__}: {exc}") from exc
        if hasattr(prod, "get_price") and hasattr(self, "state"):
            try:
                selected_price = prod.get_price()
            except Exception:
                selected_price = None
            if selected_price:
                self.state[f"direct_{slot}_price"] = selected_price
                if hasattr(self.flow, "state"):
                    self.flow.state["pdp_price"] = selected_price
        try:
            self.flow.add_to_cart()
            self.flow.capture_cart_state()
        except FlowError as exc:
            category = exc.category
            if category == "ADD_TO_CART_FAILURE":
                category = "DIRECT_PDP_ADD_TO_CART_FAILURE"
            elif category in ("CART_DRAWER_NOT_OPENED", "CART_ITEM_NOT_FOUND"):
                category = "DIRECT_PDP_CART_NOT_OPENED"
            raise FlowError(category, str(exc)) from exc
        except Exception as exc:
            raise FlowError("DIRECT_PDP_ADD_TO_CART_FAILURE", f"{type(exc).__name__}: {exc}") from exc
        return (
            f"product_sample=P{slot} color={color} size={size} "
            "atc=True drawer_open=True cart_item=True"
        )

    def _c_direct03(self, slot: int = 1) -> str:
        """Direct PDP Cart Consistency：商品/变体/价格/数量一致，随后 UI 移除。"""
        detail = self._cart_consistency(
            "DIRECT_PDP",
            self.state.get(
                f"direct_{slot}_stored_title", self.flow.state["pdp_title"]
            ),
        )
        price_detail = self._assert_line_price(
            self.state[f"direct_{slot}_price"], "DIRECT_PDP"
        )
        try:
            self.flow.remove_and_wait_empty()
        except Exception as exc:
            raise FlowError("CLEANUP_FAILURE", f"UI remove failed: {type(exc).__name__}: {exc}") from exc
        return (
            f"{detail} {price_detail} product_sample=P{slot} "
            "remove=True empty=True"
        )

    def _add_direct_product(self, index: int) -> dict:
        """Add one configured Full sample and return its expected identity."""
        sample = self.full_samples[index]
        slot = sample["slot"]
        plans = getattr(self, "sample_plans", None) or {}
        resolved = None
        if slot in plans:
            resolved, _, _ = self._resolve_direct_sample(slot)
            prod = self._resolved_products[slot]
        else:
            prod = self._product_page(sample)
        self.flow.state["prod"] = prod
        prod.open_url(resolved.url if resolved is not None else sample["url"])
        purchase = self.flow.validate_purchase_area(phase="pre_selection")
        self.flow.capture_pdp_state(title=purchase["title"], price=purchase["price"])
        color, size = self._flow_select_purchasable_variant()
        self.flow.add_to_cart()
        self.flow.capture_cart_state()
        return {
            "index": index,
            "slot": slot,
            "option_model": (
                resolved.option_model if resolved is not None else sample["option_model"]
            ),
            "path": urlparse(self.page.url).path.rstrip("/"),
            "title": purchase["title"],
            "price": purchase["price"],
            "color": color,
            "size": size,
        }

    def _c_cart_multi(self) -> str:
        """Add two distinct products, verify both lines, then remove one."""
        self._prepare_independent_direct_sample(0)
        try:
            current = self.flow.cart_state_lines()
        except FlowError as exc:
            raise FlowError("MULTI_CART_PRECONDITION_FAILED", str(exc)) from exc
        if current:
            raise FlowError(
                "MULTI_CART_PRECONDITION_FAILED",
                f"cart must be empty before multi-item case (items={len(current)})",
            )

        first = self._add_direct_product(0)
        second = self._add_direct_product(1)
        drawer = self.flow.state["drawer"]
        drawer.wait_item_count(2)

        lines = self.flow.cart_state_lines()
        if len(lines) != 2:
            raise FlowError(
                "MULTI_CART_LINE_COUNT_MISMATCH",
                f"backend lines={len(lines)}",
            )

        expected_by_path = {item["path"]: item for item in (first, second)}
        for path, expected in expected_by_path.items():
            line = next(
                (
                    item for item in lines
                    if urlparse(str(item.get("url") or "")).path.rstrip("/") == path
                    or f"/products/{item.get('handle') or ''}" == path
                ),
                None,
            )
            if line is None:
                raise FlowError(
                    "MULTI_CART_PRODUCT_MISSING",
                    f"product path={path}",
                )
            if line.get("quantity") != 1:
                raise FlowError(
                    "MULTI_CART_QUANTITY_MISMATCH",
                    f"path={path} quantity={line.get('quantity')!r}",
                )
            raw = line.get("price")
            if raw is None:
                raw = line.get("final_price")
            actual = cents_to_money(raw)
            expected_price = parse_money(expected["price"])
            if actual is None or expected_price is None or actual != expected_price:
                raise FlowError(
                    "MULTI_CART_PRICE_MISMATCH",
                    f"path={path} pdp={expected_price} cart={actual}",
                )
            try:
                row_index = drawer.find_item_index_by_product_path(path)
            except IndexError as exc:
                raise FlowError("MULTI_CART_UI_ROW_MISSING", f"path={path}") from exc
            if normalize(drawer.get_item_quantity(row_index)) != "1":
                raise FlowError(
                    "MULTI_CART_UI_QUANTITY_MISMATCH",
                    f"path={path}",
                )
            if normalize(drawer.get_item_color(row_index)).casefold() != normalize(expected["color"]).casefold():
                raise FlowError("MULTI_CART_COLOR_MISMATCH", f"path={path}")
            if normalize(drawer.get_item_size(row_index)).casefold() != normalize(expected["size"]).casefold():
                raise FlowError("MULTI_CART_SIZE_MISMATCH", f"path={path}")

        line_values = [
            cents_to_money(
                line.get("final_line_price")
                if line.get("final_line_price") is not None
                else line.get("line_price")
            )
            for line in lines
        ]
        if any(value is None for value in line_values):
            raise FlowError(
                "MULTI_CART_SUBTOTAL_UNAVAILABLE",
                "one or more cart line prices are unreadable",
            )
        line_total = sum(line_values)
        subtotal = self.flow.cart_subtotal()
        if subtotal is None or subtotal != line_total:
            raise FlowError(
                "MULTI_CART_SUBTOTAL_MISMATCH",
                f"expected={line_total} cart_subtotal={subtotal}",
            )

        remove_path = second["path"]
        try:
            remove_index = drawer.find_item_index_by_product_path(remove_path)
        except IndexError as exc:
            raise FlowError("MULTI_CART_UI_ROW_MISSING", f"path={remove_path}") from exc
        try:
            with self.page.expect_response(
                is_cart_mutation_response,
                timeout=15_000,
            ) as change_info:
                drawer.remove_item(remove_index)
        except Exception as exc:
            raise FlowError(
                "MULTI_CART_REMOVE_FAILURE",
                f"{type(exc).__name__}: {exc}",
            ) from exc
        if change_info.value.status != 200:
            raise FlowError(
                "MULTI_CART_REMOVE_FAILURE",
                f"/cart/change or /cart/update returned HTTP {change_info.value.status}",
            )
        drawer.wait_item_count(1)
        remaining = self.flow.cart_state_lines()
        if len(remaining) != 1:
            raise FlowError(
                "MULTI_CART_REMAINING_LINE_MISMATCH",
                f"remaining backend lines={len(remaining)}",
            )
        remaining_path = urlparse(str(remaining[0].get("url") or "")).path.rstrip("/")
        if not remaining_path:
            remaining_path = f"/products/{remaining[0].get('handle') or ''}"
        if remaining_path != first["path"]:
            raise FlowError(
                "MULTI_CART_REMAINING_PRODUCT_MISMATCH",
                f"remaining={remaining_path} expected={first['path']}",
            )
        remaining_unit = cents_to_money(
            remaining[0].get("final_price")
            if remaining[0].get("final_price") is not None
            else remaining[0].get("price")
        )
        remaining_subtotal = self.flow.cart_subtotal()
        if remaining_unit is None or remaining_subtotal != remaining_unit:
            raise FlowError(
                "MULTI_CART_REMAINING_SUBTOTAL_MISMATCH",
                f"unit={remaining_unit} subtotal={remaining_subtotal}",
            )

        try:
            self.flow.remove_and_wait_empty()
        except Exception as exc:
            raise FlowError(
                "CLEANUP_FAILURE",
                f"UI remove remaining item failed: {type(exc).__name__}: {exc}",
            ) from exc
        return (
            f"two_items=True removed_one=True remaining={first['path'].rsplit('/', 1)[-1]} "
            f"subtotal={remaining_subtotal} empty=True"
        )

    # ============================================================ Journey Search
    def _c_search01(self) -> str:
        """Search Entry Available：首页进入 Search，容器打开且输入框可用。"""
        search = SearchPage(self.page, self.site_config, self.viewport)
        try:
            search.open_from_home(
                case_id="WSMOKE-SEARCH-01", browser=self.runtime.engine
            )
        except Exception as exc:
            if self._cf_detected():
                self._mark_cf()
                raise FlowError(
                    "PAGE_LOAD_FAILURE",
                    "AUTOMATION_ACCESS: Cloudflare Stability Failure | search open",
                ) from exc
            raise FlowError("SEARCH_TRIGGER_FAILURE", f"{type(exc).__name__}: {exc}") from exc
        if not search.is_open():
            raise FlowError("SEARCH_UI_NOT_OPENED", "search container not open")
        try:
            search.validate_input_usable()
        except RuntimeError as exc:
            raise FlowError("SEARCH_INPUT_NOT_AVAILABLE", str(exc)) from exc
        self.state["search"] = search
        return "search_mode=HYBRID_SEARCH container_open=True input_usable=True"

    def _c_search02(self) -> str:
        """Search Returns Products：提交站点查询词并验证结果与 URL query。"""
        search = self.state["search"]
        try:
            # A marketing modal can close the slideout between SEARCH-01 and
            # SEARCH-02 while its locator handler dismisses the overlay.
            # Rebuild the session instead of filling a hidden input.
            if not search.is_open() or not search.input().is_visible():
                self.search_recovery_used = True
                search.open_from_home(
                    case_id="WSMOKE-SEARCH-02", browser=self.runtime.engine
                )
            recovered = search.submit_query(
                self.positive_query,
                case_id="WSMOKE-SEARCH-02",
                browser=self.runtime.engine,
            )
        except Exception as exc:
            if self._cf_detected():
                self._mark_cf()
                raise FlowError(
                    "PAGE_LOAD_FAILURE",
                    "AUTOMATION_ACCESS: Cloudflare Stability Failure | search submit",
                ) from exc
            raise FlowError("SEARCH_SUBMIT_FAILURE", f"{type(exc).__name__}: {exc}") from exc
        self.search_recovery_used = self.search_recovery_used or recovered
        if self.search_recovery_used:
            mark_recovered("SEARCH_SESSION_RECOVERY")
        search.wait_predictive_ready()
        predictive = search.predictive_product_count()
        count = search.result_count()
        url_query = search.current_query()
        if count <= 0:
            raise FlowError("SEARCH_RESULTS_NOT_FOUND", f"result_count={count}")
        if url_query != self.positive_query:
            raise FlowError(
                "SEARCH_QUERY_STATE_MISMATCH",
                f"url_q={url_query!r} expected={self.positive_query!r}",
            )
        return (
            f"query={self.positive_query} result_count={count} "
            f"predictive_products={predictive} recovery={recovered}"
        )

    def _c_search03(self) -> str:
        """Search Result Opens PDP：接受 same-page 或 new-page 的合法 PDP 导航。"""
        search = self.state["search"]
        try:
            product_page = search.open_result(0)
        except SearchResultNavigationError as exc:
            # 失败证据必须绑定点击后实际到达的 Page（若已创建）。
            self._adopt_business_page(exc.actual_page)
            raise FlowError("SEARCH_RESULT_OPEN_FAILURE", f"{type(exc).__name__}: {exc}") from exc
        except Exception as exc:
            raise FlowError("SEARCH_RESULT_OPEN_FAILURE", f"{type(exc).__name__}: {exc}") from exc
        if not urlparse(product_page.url).path.startswith("/products/"):
            raise FlowError(
                "SEARCH_PDP_NAVIGATION_FAILURE", f"url={product_page.url[:120]}"
            )
        self._adopt_business_page(product_page)
        prod = ProductPage(product_page, self.site_config, self.viewport)
        self.flow.state["prod"] = prod
        try:
            title = prod.get_title()
        except Exception as exc:
            raise FlowError("SEARCH_PDP_NAVIGATION_FAILURE", f"title unreadable: {type(exc).__name__}") from exc
        if not title:
            raise FlowError("SEARCH_PDP_NAVIGATION_FAILURE", "title empty")
        self.state["search_prod"] = prod
        return f"url={product_page.url[:80]} title={title[:50]!r}"

    def _c_search04(self) -> str:
        """Search Product Purchase：搜索结果商品完整进入购买链，随后 UI 移除。"""
        prod = self.state["search_prod"]
        try:
            purchase = self.flow.validate_purchase_area(phase="pre_selection")
        except FlowError as exc:
            raise FlowError("SEARCH_PURCHASE_AREA_NOT_AVAILABLE", str(exc)) from exc
        try:
            self.flow.capture_pdp_state(title=purchase["title"], price=purchase["price"])
            color, size = self._flow_select_purchasable_variant()
            selected_price = prod.get_price()
            if selected_price:
                self.flow.state["pdp_price"] = selected_price
            self.flow.add_to_cart()
            self.flow.capture_cart_state()
        except FlowError:
            raise
        stored = self._stored_title(prod, self.flow.state["pdp_title"])
        detail = self._cart_consistency("SEARCH", stored)
        price_detail = ""
        if getattr(self, "_context", None) is not None:
            price_detail = self._assert_line_price(
                self.flow.state.get("pdp_price"), "SEARCH"
            )
        try:
            self.flow.remove_and_wait_empty()
        except Exception as exc:
            raise FlowError("CLEANUP_FAILURE", f"UI remove failed: {type(exc).__name__}: {exc}") from exc
        return (
            f"color={color} size={size} {detail} {price_detail} "
            "remove=True empty=True"
        )

    # ============================================================ Journey Browse
    def _c_home01(self) -> str:
        """Homepage Core Available：首页核心元素（Header/Logo/导航入口）。"""
        try:
            HomePage(self.page, self.site_config, self.viewport).open()
        except Exception as exc:
            if self._cf_detected():
                self._mark_cf()
                raise FlowError(
                    "PAGE_LOAD_FAILURE",
                    "AUTOMATION_ACCESS: Cloudflare Stability Failure | home open",
                ) from exc
            raise FlowError("HOME_CORE_NOT_AVAILABLE", f"{type(exc).__name__}: {exc}") from exc
        home = HomePage(self.page, self.site_config, self.viewport)
        try:
            home.wait_core_ready()
        except Exception as exc:
            raise FlowError("HOME_CORE_NOT_AVAILABLE", f"home readiness: {type(exc).__name__}: {exc}") from exc
        nav = NavigationPage(self.page, self.site_config, self.viewport)
        try:
            nav.wait_ready()
        except Exception as exc:
            raise FlowError("HOME_CORE_NOT_AVAILABLE", f"navigation readiness: {type(exc).__name__}: {exc}") from exc
        entry = True
        self.state["nav"] = nav
        return f"header_present=True logo_present=True navigation_entry={entry}"

    def _c_nav01(self) -> str:
        """Navigation Opens Collection：真实导航菜单进入目标 Collection 且网格可用。

        来源能力：NAV-01 / NAV-02 / NAV-03 / NAV-04（压缩）。
        Desktop: hover "New In" -> mega 子菜单 -> Wedding Guest Dresses
        Mobile:  汉堡 -> Drawer -> 展开 "New In" -> Wedding Guest Dresses
        """
        nav = self.state["nav"]
        mode = nav.current_mode()
        try:
            url = nav.open_collection()
            self._adopt_business_page(nav.page)
        except Exception as exc:
            if getattr(exc, "actual_page", None) is not None:
                self._adopt_business_page(exc.actual_page)
            if self._cf_detected():
                self._mark_cf()
                raise FlowError(
                    "PAGE_LOAD_FAILURE",
                    "AUTOMATION_ACCESS: Cloudflare Stability Failure | navigation",
                ) from exc
            raise FlowError("NAVIGATION_COLLECTION_FAILURE", f"{type(exc).__name__}: {exc}") from exc
        target_path = nav.target_path()
        if urlparse(url).path != target_path:
            raise FlowError("NAVIGATION_COLLECTION_FAILURE", f"url={url[:120]} expected_path={target_path}")
        coll = CollectionPage(self.page, self.site_config, self.viewport)
        try:
            grid = coll.product_grid()
            grid.wait_for(state="visible", timeout=15_000)
            grid_ok = bool(grid.count() and grid.is_visible())
        except Exception as exc:
            raise FlowError("NAVIGATION_COLLECTION_FAILURE", f"grid: {type(exc).__name__}") from exc
        if not grid_ok:
            raise FlowError("NAVIGATION_COLLECTION_FAILURE", "product grid not visible")
        self.state["coll"] = coll
        return f"mode={mode} path={target_path} grid=True"

    def _c_plp01(self) -> str:
        """Collection Product Opens PDP：第一个有颜色/尺码/ATC 的商品卡进入 PDP。"""
        coll = self.state["coll"]
        try:
            index, actual_page = coll.open_suitable_product(
                lambda page: ProductPage(
                    page, self.site_config, self.viewport
                ).has_visible_color_control(),
                max_candidates=5,
            )
            self._adopt_business_page(actual_page)
            url = self.page.url
        except Exception as exc:
            raise FlowError("PLP_PRODUCT_OPEN_FAILURE", f"{type(exc).__name__}: {exc}") from exc
        if "/products/" not in url:
            raise FlowError("PLP_PRODUCT_OPEN_FAILURE", f"url={url[:120]}")
        prod = ProductPage(self.page, self.site_config, self.viewport)
        self.flow.state["prod"] = prod
        try:
            title = prod.get_title()
        except Exception as exc:
            raise FlowError("PLP_PRODUCT_OPEN_FAILURE", f"title unreadable: {type(exc).__name__}") from exc
        if not title:
            raise FlowError("PLP_PRODUCT_OPEN_FAILURE", "title empty")
        self.state["browse_prod"] = prod
        self.state["browse_stored_title"] = self._stored_title(prod, title)
        return f"url={url[:80]} title={title[:50]!r} card_index={index}"

    def _c_pdp01(self) -> str:
        """Purchase Variant Available：购买区就绪，真实选择 Color + Size。"""
        prod = self.state["browse_prod"]
        purchase = self.flow.validate_purchase_area(phase="pre_selection")
        try:
            self.flow.capture_pdp_state(title=purchase["title"], price=purchase["price"])
            color, size = self._flow_select_purchasable_variant()
            prod.wait_purchase_ready(phase="post_selection", expected_color=color, expected_size=size)
            selected_price = prod.get_price()
            if selected_price:
                self.flow.state["pdp_price"] = selected_price
        except PurchaseAreaReadinessError as exc:
            raise FlowError("VARIANT_SELECTION_FAILURE", str(exc)) from exc
        except FlowError as exc:
            raise FlowError("VARIANT_SELECTION_FAILURE", str(exc)) from exc
        self._capture_selected_variant()
        return f"color={color} size={size} color_state=checked size_state=checked"

    def _c_cart01(self) -> str:
        """Add To Cart + Drawer：真实 UI 加购，抽屉打开且商品行出现。"""
        try:
            self.flow.add_to_cart()
            self.flow.capture_cart_state()
        except FlowError as exc:
            raise FlowError("ADD_TO_CART_FAILURE", str(exc)) from exc
        return f"atc=True drawer_open=True cart_item=True"

    def _c_cart02(self) -> str:
        """Cart Variant Consistency：抽屉商品、变体、价格与 PDP 选择一致。"""
        detail = self._cart_consistency(
            "PRODUCT", self.state.get("browse_stored_title", self.flow.state["pdp_title"])
        )
        price_detail = ""
        if self.flow.state.get("pdp_price") is not None:
            price_detail = self._assert_line_price(
                self.flow.state.get("pdp_price"), "PRODUCT"
            )
        return f"{detail} {price_detail}".strip()

    def _c_cart03(self) -> str:
        """Cart Quantity Update：真实 +/- 完成 1 -> 2 -> 1，UI、后端与价格一致。

        来源能力：CART-QTY-02 / CART-QTY-03 / CART-QTY-04（压缩）。
        """
        drawer = self.flow.state["drawer"]
        try:
            price_detail = self._assert_line_price(
                self.flow.state.get("pdp_price"), "CART_QUANTITY"
            )
            subtotal_before = drawer.get_subtotal()
            drawer.increase_quantity(0)
            drawer.wait_quantity(0, 2)
            ui_after_inc = drawer.get_item_quantity(0)
            backend_after_inc = self.flow.cart_state_quantity(0)
            if ui_after_inc != "2" or backend_after_inc != "2":
                raise FlowError(
                    "CART_QUANTITY_STATE_MISMATCH",
                    f"ui={ui_after_inc} backend={backend_after_inc} | "
                    f"{self._quantity_diagnostic_detail(drawer)}",
                )
            subtotal_mid = self._assert_cart_subtotal(2, "CART_QUANTITY_INCREASE")
            drawer.decrease_quantity(0)
            drawer.wait_quantity(0, 1)
            ui_after_dec = drawer.get_item_quantity(0)
            backend_after_dec = self.flow.cart_state_quantity(0)
            if ui_after_dec != "1" or backend_after_dec != "1":
                raise FlowError(
                    "CART_QUANTITY_STATE_MISMATCH",
                    f"ui={ui_after_dec} backend={backend_after_dec} | "
                    f"{self._quantity_diagnostic_detail(drawer)}",
                )
            subtotal_after = self._assert_cart_subtotal(1, "CART_QUANTITY_DECREASE")
        except FlowError:
            raise
        except ElementObscuredError as exc:
            raise FlowError("ELEMENT_OBSCURED", str(exc)) from exc
        except IndexError as exc:
            raise FlowError("CART_ITEM_NOT_FOUND", str(exc)) from exc
        except RuntimeError as exc:
            raise FlowError("CART_QUANTITY_INCREASE_FAILURE", str(exc)) from exc
        except TimeoutError as exc:
            raise FlowError("CART_QUANTITY_UPDATE_TIMEOUT", str(exc)) from exc
        return (
            f"1->2 ui={ui_after_inc} backend={backend_after_inc} "
            f"2->1 ui={ui_after_dec} backend={backend_after_dec} "
            f"{price_detail} ui_subtotal={subtotal_before} "
            f"{subtotal_mid} {subtotal_after}"
        )

    def _assert_checkout_price(self, checkout, quantity: int) -> str:
        """Compare checkout price/subtotal with PDP and discounted cart price."""
        pdp_price = parse_money(self.flow.state.get("pdp_price"))
        line = self.flow.cart_state_line(0)
        raw_unit = line.get("price")
        if raw_unit is None:
            raw_unit = line.get("final_price")
        cart_unit = cents_to_money(raw_unit)
        raw_final = line.get("final_price")
        if raw_final is None:
            raw_final = line.get("price")
        cart_final = cents_to_money(raw_final)
        checkout_price = parse_money(checkout.get_product_price(0))
        if (pdp_price is None or cart_unit is None
                or pdp_price != cart_unit):
            raise FlowError(
                "CHECKOUT_PRICE_MISMATCH",
                f"pdp={pdp_price} cart_unit={cart_unit}",
            )
        if (checkout_price is None or cart_final is None
                or checkout_price != cart_final):
            raise FlowError(
                "CHECKOUT_PRICE_MISMATCH",
                f"cart_final={cart_final} checkout={checkout_price}",
            )
        cart_subtotal = self.flow.cart_subtotal()
        checkout_subtotal = parse_money(checkout.get_subtotal())
        if cart_final is None or cart_subtotal is None or checkout_subtotal is None:
            raise FlowError(
                "CHECKOUT_SUBTOTAL_UNAVAILABLE",
                f"cart_final={cart_final} cart_subtotal={cart_subtotal} "
                f"checkout_subtotal={checkout_subtotal}",
            )
        if cart_subtotal != cart_final * quantity:
            raise FlowError(
                "CHECKOUT_SUBTOTAL_MISMATCH",
                f"cart_subtotal={cart_subtotal} unit={cart_final} quantity={quantity}",
            )
        if checkout_subtotal != cart_subtotal:
            raise FlowError(
                "CHECKOUT_SUBTOTAL_MISMATCH",
                f"cart_subtotal={cart_subtotal} checkout_subtotal={checkout_subtotal}",
            )
        return (
            f"unit_price={checkout_price} subtotal={checkout_subtotal} "
            f"discounted={str(cart_final != cart_unit).lower()}"
        )

    def _c_checkout01(self) -> str:
        """Checkout Entry + Core + Consistency：标准 Checkout 进入并验证核心 UI 与商品一致。

        来源能力：CHECKOUT-02 / CHECKOUT-03 / CHECKOUT-04（压缩）。
        安全边界：不填写任何字段、不点击快捷支付 / 支付 / 提交订单控件。
        """
        drawer = self.flow.state["drawer"]
        checkout = CheckoutPage(self.page, self.site_config, self.viewport)
        checkout.observe_cart_sync()
        try:
            drawer.checkout()
            checkout.wait_checkout_context()
            checkout.wait_checkout_settled()
        except RuntimeError as exc:
            raise FlowError("CHECKOUT_NAVIGATION_FAILURE", str(exc)) from exc
        except TimeoutError as exc:
            raise FlowError("CHECKOUT_CONTEXT_NOT_REACHED", str(exc)) from exc
        try:
            checkout.wait_order_summary()
        except TimeoutError as exc:
            raise FlowError("CHECKOUT_ORDER_SUMMARY_NOT_AVAILABLE", str(exc)) from exc
        sections = checkout.core_sections_present()
        if not sections["root"]:
            raise FlowError("CHECKOUT_CORE_NOT_AVAILABLE", "checkout root missing")
        if not checkout.has_order_summary():
            raise FlowError("CHECKOUT_ORDER_SUMMARY_NOT_AVAILABLE", "order summary not found")
        if not (sections["contact"] or sections["delivery"] or sections["email"]):
            raise FlowError(
                "CHECKOUT_CORE_NOT_AVAILABLE", f"no contact/delivery section: {sections}"
            )
        try:
            checkout.ensure_order_summary_visible()
        except Exception as exc:
            raise FlowError(
                "CHECKOUT_ORDER_SUMMARY_NOT_AVAILABLE",
                f"{type(exc).__name__}: {exc}",
            ) from exc

        # Shopify Checkout can still be sending its persisted Proposal sync.
        # Wait for it before final cleanup so it cannot restore the cart after
        # /cart/clear.js. Timeouts are diagnostic only: do not fail the
        # business case and do not weaken the cleanup assertion.
        cart_sync = checkout.wait_cart_sync()

        # 商品一致性：身份（P0）+ 数量（P0）+ 变体（P1，可读取时验证）
        checkout_title = checkout.get_product_title(0)
        pdp_title = self.flow.state["pdp_title"]
        stored = self.state.get("browse_stored_title", pdp_title)
        title_note = ""
        if not checkout_title:
            raise FlowError("CHECKOUT_PRODUCT_MISMATCH", "checkout product title unreadable")
        product_basis = product_match_basis(
            pdp_title,
            checkout_title,
            pdp_url=self.flow.state.get("pdp_url", ""),
            pdp_title_stored=stored,
        )
        if product_basis is None:
            raise FlowError(
                "CHECKOUT_PRODUCT_MISMATCH",
                f"pdp={pdp_title[:50]!r} checkout={checkout_title[:50]!r}",
            )
        if product_basis == "STORED_TITLE":
            title_note = " rendered_title=CSS_CAPITALIZE_DIFFERENCE"
        elif product_basis == "PATH_CONFIRMED_TITLE_SUFFIX":
            title_note = " product_identity=PATH_CONFIRMED_TITLE_SUFFIX"
        qty = checkout.get_product_quantity(0)
        qty_detail = qty
        if qty and qty != self.flow.state["cart_qty"]:
            raise FlowError(
                "CHECKOUT_QUANTITY_MISMATCH",
                f"cart_qty={self.flow.state['cart_qty']} checkout_qty={qty}",
            )
        if not qty:
            if checkout.product_count_readable() != 1:
                raise FlowError("CHECKOUT_QUANTITY_MISMATCH", "quantity unreadable and count != 1")
            qty_detail = "IMPLICIT_SINGLE_ITEM"
        variant = checkout.get_product_variant(0)
        color_ok, size_ok = checkout_variant_matches(
            variant, self.flow.state["color"], self.flow.state["size"])
        if not (color_ok and size_ok):
            raise FlowError(
                "CHECKOUT_VARIANT_MISMATCH",
                f"variant={variant[:60]!r} color={self.flow.state['color']!r} size={self.flow.state['size']!r}",
            )
        price = checkout.get_product_price(0)
        subtotal = checkout.get_subtotal()
        price_detail = self._assert_checkout_price(
            checkout, int(self.flow.state.get("cart_qty") or 1)
        )
        return (
            f"checkout_context=True core=True order_summary=True cart_sync={cart_sync} "
            f"product=match quantity={qty_detail} color_match={color_ok} size_match={size_ok} "
            f"price={price} subtotal={subtotal} {price_detail}{title_note}"
        )
