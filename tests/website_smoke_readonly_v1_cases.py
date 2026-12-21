"""Website Smoke Readonly V1 的只读 Journey 编排。

本 Runner 与 Website Smoke V1 保持独立的 Case 注册表和状态边界：
Direct / Search / Browse 各自从自己的入口开始，只读取页面能力，
不触碰购物车或 Checkout。

固定契约：11 Cases / viewport（Direct 1 个商品，保持原始只读范围）。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Callable, Dict, List, Optional
from urllib.parse import urlparse

from flows.shopping_flow import FlowError
from pages.collection_page import CollectionPage
from pages.home_page import HomePage
from pages.navigation import NavigationPage
from pages.product_page import ProductPage, PurchaseAreaReadinessError
from pages.search_page import SearchPage, SearchResultNavigationError
from utils.case_policy import (
    MAX_CASE_ATTEMPTS,
    case_criticality,
    failure_layer_for,
    first_failure_record,
    is_retryable_layer,
)
from utils.browser_failure import (
    BROWSER_TARGET_FAILURES,
    browser_failure_category,
)
from utils.case_trace import case_trace, mark_recovered, step
from utils.result import CaseResult, iso_now
from utils.smoke_case_contract import (
    READONLY_CASE_IDS,
    READONLY_DIRECT_CASE_IDS,
    READONLY_DIRECT_PRODUCT_COUNT,
)
from utils.readonly_mutation_guard import ReadonlyMutationGuard
from utils.screenshots import capture_case_failure
from utils.search_url_diagnostics import (
    find_search_home_url_diagnostic,
    write_search_home_url_diagnostic,
)

STATUS_PASS = "PASS"
STATUS_FAIL = "FAIL"
STATUS_BLOCKED = "BLOCKED"

CF_CHALLENGE_MARKERS = ("just a moment", "cf-challenge", "attention required")


class _BrowserRecoveryRequested(Exception):
    """Internal signal: replay the current Readonly journey on a fresh page."""

    def __init__(self, case_id: str, category: str) -> None:
        self.case_id = case_id
        self.category = category
        super().__init__(category)

READONLY_DIRECT_IDS = tuple(
    case_id for product_ids in READONLY_DIRECT_CASE_IDS for case_id in product_ids
)
READONLY_JOURNEY_CASES = {
    "direct": READONLY_DIRECT_IDS,
    "search": READONLY_CASE_IDS[len(READONLY_DIRECT_IDS):len(READONLY_DIRECT_IDS) + 4],
    "browse": READONLY_CASE_IDS[len(READONLY_DIRECT_IDS) + 4:],
}


def direct_product_urls(site_config: dict) -> list[str]:
    """Return the fixed Direct product samples, falling back to the legacy key."""
    product = ((site_config or {}).get("pages") or {}).get("product") or {}
    raw = product.get("direct_urls")
    if isinstance(raw, (list, tuple)) and raw:
        return [str(item) for item in raw]
    single = str(product.get("url") or "").strip()
    return [single] if single else []


class WebsiteSmokeReadonlyV1Runner:
    """针对单个 BrowserRuntime 顺序执行 11 个只读 Smoke Case。"""

    def __init__(
        self,
        runtime,
        site_config: dict,
        viewport: str,
        artifact_dir: Optional[Path] = None,
        mutation_guard: Optional[ReadonlyMutationGuard] = None,
    ):
        self.runtime = runtime
        self.viewport = viewport
        self.artifact_dir = Path(artifact_dir) if artifact_dir else None
        self.page = runtime.page
        self._context = getattr(runtime, "context", None)
        self.site_config = site_config
        self.positive_query = str(((site_config.get("pages") or {}).get("search") or {}).get("smoke_query") or "")
        self.state: dict = {}
        self.results: Dict[str, CaseResult] = {}
        self._extra_pages: List = []
        self._journey = ""
        self.mutation_guard = mutation_guard
        if self.mutation_guard is not None:
            self.mutation_guard.set_scope(self.viewport, "runtime", None)

        self.direct_urls = direct_product_urls(site_config)
        if len(self.direct_urls) != READONLY_DIRECT_PRODUCT_COUNT:
            raise ValueError(
                "direct_urls must contain exactly one Readonly product URL "
                f"(found {len(self.direct_urls)})"
            )

        # Dict insertion order is the public execution order of this contract.
        self._cases: Dict[str, tuple] = {}
        for index, (landing, variant) in enumerate(READONLY_DIRECT_CASE_IDS):
            label = f"P{index + 1}"
            self._cases[landing] = (
                f"Direct PDP Landing [{label}]",
                [],
                "direct",
                lambda idx=index: self._c_direct01(idx),
            )
            self._cases[variant] = (
                f"Direct PDP Variant + ATC Available [{label}]",
                [landing],
                "direct",
                lambda idx=index: self._c_direct02(idx),
            )

        self._cases.update({
            # ------------------------------------------------------- Search
            "RSMOKE-SEARCH-01": (
                "Search Entry Available",
                [],
                "search",
                self._c_search01,
            ),
            "RSMOKE-SEARCH-02": (
                "Search Returns Products",
                ["RSMOKE-SEARCH-01"],
                "search",
                self._c_search02,
            ),
            "RSMOKE-SEARCH-03": (
                "Search Result Opens PDP",
                ["RSMOKE-SEARCH-02"],
                "search",
                self._c_search03,
            ),
            "RSMOKE-SEARCH-04": (
                "Search PDP Variant + ATC Available",
                ["RSMOKE-SEARCH-03"],
                "search",
                self._c_search04,
            ),
            # ------------------------------------------------------- Browse
            "RSMOKE-HOME-01": (
                "Homepage Core Available",
                [],
                "browse",
                self._c_home01,
            ),
            "RSMOKE-NAV-01": (
                "Navigation Opens Collection",
                ["RSMOKE-HOME-01"],
                "browse",
                self._c_nav01,
            ),
            "RSMOKE-PLP-01": (
                "Collection Product Opens PDP",
                ["RSMOKE-NAV-01"],
                "browse",
                self._c_plp01,
            ),
            "RSMOKE-PDP-01": (
                "Purchase Variant Available",
                ["RSMOKE-PLP-01"],
                "browse",
                self._c_pdp01,
            ),
            "RSMOKE-PDP-02": (
                "Add To Cart Available",
                ["RSMOKE-PDP-01"],
                "browse",
                self._c_pdp02,
            ),
        })

    # ---------------------------------------------------------------- helpers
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
        return any(marker in body or marker in title for marker in CF_CHALLENGE_MARKERS)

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
                    classification=context.get("classification")
                    or getattr(error, "category", None)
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
        return evidence, "; ".join(capture_errors) if capture_errors else None

    def _adopt_business_page(self, actual_page) -> None:
        """切换到真实业务 Page；旧 Page 保留到本次 Context 结束。"""
        if actual_page is None:
            return
        try:
            if actual_page.is_closed():
                return
        except Exception:
            pass
        if actual_page is self.page:
            return
        self._extra_pages.append(self.page)
        self.page = actual_page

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

    def _run_case(
        self,
        case_id: str,
        name: str,
        deps: List[str],
        fn: Callable,
        *,
        recoverable_browser_retry: bool = False,
        prior_failure: Optional[dict] = None,
        prior_attempts: int = 0,
    ) -> None:
        """执行一个 Case；依赖只在当前 Journey 内生效。"""
        for dep in deps:
            dep_result = self.results.get(dep)
            if dep_result is None or dep_result.status != STATUS_PASS:
                ts = iso_now()
                self.results[case_id] = CaseResult(
                    case_id,
                    name,
                    STATUS_BLOCKED,
                    ts,
                    ts,
                    0,
                    detail=f"prerequisite not PASS: {dep}",
                    failure_classification="BLOCKED_BY_DEPENDENCY",
                    criticality=case_criticality(case_id),
                    blocked_by=[dep],
                )
                return

        guard = self.mutation_guard
        violation_start = guard.violation_count() if guard is not None else 0
        if guard is not None:
            guard.set_scope(self.viewport, self._journey, case_id)
        started_ts = iso_now()
        started = time.perf_counter()
        state_before = dict(self.state) if isinstance(getattr(self, "state", None), dict) else None
        attempts = prior_attempts
        first_failure = dict(prior_failure) if isinstance(prior_failure, dict) else None
        try:
            while True:
                attempts += 1
                self._begin_trace(case_id)
                trace = None
                detail = None
                failure = None
                try:
                    with case_trace() as trace:
                        with step(f"case.{case_id}"):
                            detail = fn()
                except FlowError as exc:
                    failure = ("flow", exc)
                except Exception as exc:  # noqa: BLE001 — case isolation is the contract
                    failure = ("unexpected", exc)

                violations = guard.violations_since(violation_start) if guard is not None else []
                if violations:
                    violation = violations[0]
                    trace_rel = self._end_trace(case_id, keep=True)
                    mutation_error = FlowError(
                        "READONLY_MUTATION_VIOLATION",
                        ReadonlyMutationGuard.safe_detail(violation),
                    )
                    layer = failure_layer_for("READONLY_MUTATION_VIOLATION")
                    recovery_reason = (
                        "; ".join(trace.recovery_reasons)
                        if trace and trace.recovery_reasons else None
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
                        case_id, mutation_error, trace_rel, packet_context
                    )
                    self.results[case_id] = CaseResult(
                        case_id,
                        name,
                        STATUS_FAIL,
                        started_ts,
                        iso_now(),
                        int((time.perf_counter() - started) * 1000),
                        detail=ReadonlyMutationGuard.safe_detail(violation),
                        failure_classification="READONLY_MUTATION_VIOLATION",
                        failure_layer=layer,
                        criticality=case_criticality(case_id),
                        attempts=attempts,
                        recovered=bool(trace and trace.recovered),
                        recovery_reason=recovery_reason,
                        first_failure=first_failure,
                        steps=trace.snapshot() if trace else [],
                        evidence=evidence,
                        evidence_capture_error=ev_error,
                    )
                    return

                if failure is None:
                    self._end_trace(case_id, keep=False)
                    duration = int((time.perf_counter() - started) * 1000)
                    reasons = list(trace.recovery_reasons) if trace else []
                    if attempts > 1 and "INFRA_RETRY" not in reasons:
                        reasons.append("INFRA_RETRY")
                    if (prior_failure
                            and prior_failure.get("classification") in BROWSER_TARGET_FAILURES
                            and "BROWSER_PAGE_RECOVERY" not in reasons):
                        reasons.append("BROWSER_PAGE_RECOVERY")
                    recovery_reason = "; ".join(reasons) if reasons else None
                    self.results[case_id] = CaseResult(
                        case_id,
                        name,
                        STATUS_PASS,
                        started_ts,
                        iso_now(),
                        duration,
                        detail=detail or "",
                        criticality=case_criticality(case_id),
                        attempts=attempts,
                        recovered=bool((trace and trace.recovered) or attempts > 1),
                        recovery_reason=recovery_reason,
                        first_failure=first_failure,
                        steps=trace.snapshot() if trace else [],
                    )
                    return

                kind, exc = failure
                crash_category = self._browser_failure_category(exc)
                cf_now = False if crash_category else self._cf_detected()
                category = crash_category or ("PAGE_LOAD_FAILURE" if cf_now else (
                    getattr(exc, "category", None) if kind == "flow" else (
                        getattr(exc, "category", None) or type(exc).__name__
                    )
                ))
                category = category or type(exc).__name__
                layer = failure_layer_for(
                    category, cf_interruption=cf_now, exc_name=type(exc).__name__
                )
                if category in BROWSER_TARGET_FAILURES:
                    layer = "ENVIRONMENT"
                if (recoverable_browser_retry and attempts == 1
                        and category in BROWSER_TARGET_FAILURES):
                    self._end_trace(case_id, keep=False)
                    raise _BrowserRecoveryRequested(case_id, category)
                if (attempts < MAX_CASE_ATTEMPTS
                        and is_retryable_layer(layer)
                        and category not in BROWSER_TARGET_FAILURES):
                    first_failure = first_failure or {
                        **first_failure_record(
                            category,
                            layer,
                            str(exc) if kind == "flow" else f"{type(exc).__name__}: {exc}",
                        ),
                        "attempt": attempts,
                    }
                    self._end_trace(case_id, keep=False)
                    if cf_now:
                        self._mark_cf()
                    if state_before is not None:
                        self.state.clear()
                        self.state.update(state_before)
                    continue

                trace_rel = self._end_trace(case_id, keep=True)
                if cf_now:
                    self._mark_cf()
                duration = int((time.perf_counter() - started) * 1000)
                recovery_reason = (
                    "; ".join(trace.recovery_reasons)
                    if trace and trace.recovery_reasons else None
                )
                packet_context = {
                    "classification": category,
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
                if kind == "flow":
                    detail = (
                        f"AUTOMATION_ACCESS: Cloudflare Stability Failure | {exc}"
                        if cf_now
                        else str(exc)
                    )
                else:
                    detail = (
                        f"AUTOMATION_ACCESS: Cloudflare Stability Failure | "
                        f"{type(exc).__name__}: {exc}"
                        if cf_now
                        else f"{type(exc).__name__}: {exc}"
                    )
                self.results[case_id] = CaseResult(
                    case_id,
                    name,
                    STATUS_FAIL,
                    started_ts,
                    iso_now(),
                    duration,
                    detail=detail,
                    failure_classification=category,
                    failure_layer=layer,
                    criticality=case_criticality(case_id),
                    attempts=attempts,
                    recovered=bool(trace and trace.recovered),
                    recovery_reason=recovery_reason,
                    first_failure=first_failure,
                    steps=trace.snapshot() if trace else [],
                    evidence=evidence,
                    evidence_capture_error=ev_error,
                )
                return
        finally:
            self._end_trace(case_id, keep=False)
            if guard is not None:
                guard.set_scope(self.viewport, "runtime", None)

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
        return [case_id for case_id, (_name, _deps, group, _fn) in self._cases.items() if group == journey]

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

    def _recover_browser_page(self) -> bool:
        """Create a fresh business page after a WebKit target crash."""
        create = getattr(self.runtime, "new_business_page", None)
        if not callable(create) or self._context is None:
            return False
        old = self.page
        try:
            new_page = create()
        except Exception:
            return False
        if new_page is None or new_page is old:
            return False
        self._close_journey_page(old)
        self.page = new_page
        return True

    def _run_journey(self, journey: str) -> None:
        """按注册表顺序执行 Journey；浏览器崩溃时在新页面重放一次。"""
        self._journey = journey
        case_ids = self._journey_cases(journey)
        state_before = (
            dict(self.state)
            if isinstance(getattr(self, "state", None), dict)
            else {}
        )
        self._start_journey_page()
        prior_failure: Dict[str, dict] = {}
        prior_attempts: Dict[str, int] = {}
        can_recover = (
            self._context is not None
            and callable(getattr(self.runtime, "new_business_page", None))
        )
        attempt = 1
        while True:
            recovery = None
            for index, case_id in enumerate(case_ids):
                name, deps, _group, fn = self._cases[case_id]
                try:
                    self._run_case(
                        case_id,
                        name,
                        deps,
                        fn,
                        recoverable_browser_retry=(attempt == 1 and can_recover),
                        prior_failure=prior_failure.get(case_id),
                        prior_attempts=prior_attempts.get(case_id, 0),
                    )
                except _BrowserRecoveryRequested as exc:
                    recovery = (index, exc)
                    break
            if recovery is None:
                return
            index, crash = recovery
            prior_failure[crash.case_id] = {
                **first_failure_record(
                    crash.category,
                    "ENVIRONMENT",
                    f"{crash.category}: browser target unavailable",
                ),
                "attempt": 1,
            }
            prior_attempts[crash.case_id] = 1
            if (attempt < MAX_CASE_ATTEMPTS and can_recover
                    and self._recover_browser_page()):
                for case_id in case_ids:
                    self.results.pop(case_id, None)
                self.state.clear()
                if state_before:
                    self.state.update(state_before)
                attempt += 1
                continue
            name, deps, _group, fn = self._cases[crash.case_id]
            self._run_case(
                crash.case_id,
                name,
                deps,
                fn,
                prior_failure=prior_failure.get(crash.case_id),
                prior_attempts=1,
            )
            for later_id in case_ids[index + 1:]:
                lname, ldeps, _group, lfn = self._cases[later_id]
                self._run_case(later_id, lname, ldeps, lfn)
            return

    def _close_extra_pages(self) -> None:
        if not self._extra_pages:
            return
        from utils.request_boundary import ensure_request_boundary
        boundary = ensure_request_boundary(self._context) if self._context is not None else None
        if boundary is not None:
            boundary.begin_page_disposal(self._extra_pages)
        try:
            for page in self._extra_pages:
                try:
                    page.close()
                except Exception:
                    pass
        finally:
            if boundary is not None:
                boundary.end_page_disposal(self._extra_pages)
            self._extra_pages = []

    def _wait_purchase_ready(
        self, prod: ProductPage, phase: str, expected_color=None, expected_size=None,
    ) -> tuple[int, int, bool]:
        return prod.wait_purchase_ready(
            phase=phase, expected_color=expected_color, expected_size=expected_size)

    def _purchase_area_ready(self, prod: ProductPage, category: str) -> tuple[str, str, int, int]:
        try:
            info = prod.validate_purchase_area()
        except PurchaseAreaReadinessError as exc:
            raise FlowError(category, str(exc)) from exc
        return info["title"], info["price"], info["colors"], info["sizes"]

    def _select_legal_variant(self, prod: ProductPage, category: str) -> tuple[str, str]:
        """Select through UI, then allow the shared checked-state wait to settle."""
        try:
            color, size = prod.select_color(), prod.select_size()
        except Exception as exc:
            raise FlowError(category, f"variant selection: {type(exc).__name__}: {exc}") from exc
        try:
            self._wait_purchase_ready(prod, "post_selection", color, size)
        except PurchaseAreaReadinessError as exc:
            raise FlowError(category, str(exc)) from exc
        return color, size

    # ------------------------------------------------------------ Journey Direct
    def _c_direct01(self, index: int) -> str:
        """Direct PDP Landing：固定商品样本直达并验证购买区已就绪。"""
        prod = ProductPage(self.page, self.site_config, self.viewport)
        self.state[f"direct_{index}_prod"] = prod
        try:
            if getattr(self, "direct_urls", None):
                prod.open_url(self.direct_urls[index])
            else:
                prod.open()
        except Exception as exc:
            if self._cf_detected():
                raise FlowError(
                    "PAGE_LOAD_FAILURE",
                    "AUTOMATION_ACCESS: Cloudflare Stability Failure | direct PDP open",
                ) from exc
            raise FlowError("DIRECT_PDP_LANDING_FAILURE", f"{type(exc).__name__}: {exc}") from exc
        path = urlparse(self.page.url).path
        if not path.startswith("/products/"):
            raise FlowError("DIRECT_PDP_LANDING_FAILURE", f"url={self.page.url[:120]}")
        title, price, colors, sizes = self._purchase_area_ready(
            prod, "DIRECT_PDP_PURCHASE_AREA_NOT_AVAILABLE"
        )
        self.state[f"direct_{index}_title"] = title
        return (
            f"entry_mode=DIRECT product_sample={index + 1} product_path={path} "
            f"title={title[:40]!r} price={price} color_options={colors} "
            f"size_options={sizes} atc_available=True"
        )

    def _c_direct02(self, index: int) -> str:
        """Direct PDP Variant + ATC Available：选择合法变体并读取 ATC 状态。"""
        prod = self.state[f"direct_{index}_prod"]
        _title, _price, colors, sizes = self._purchase_area_ready(
            prod, "DIRECT_PDP_PURCHASE_AREA_NOT_AVAILABLE"
        )
        color, size = self._select_legal_variant(
            prod, "DIRECT_PDP_VARIANT_NOT_AVAILABLE"
        )
        self.state[f"direct_{index}_variant"] = {"color": color, "size": size}
        return (
            f"product_sample={index + 1} color={color} size={size} "
            f"color_options={colors} size_options={sizes} "
            "purchase_area_ready=True atc_visible=True atc_enabled=True"
        )

    # ------------------------------------------------------------ Journey Search
    def _c_search01(self) -> str:
        """Search Entry Available：首页打开 Search，输入框可用。"""
        search = SearchPage(self.page, self.site_config, self.viewport)
        try:
            search.open_from_home(
                case_id="RSMOKE-SEARCH-01", browser=self.runtime.engine
            )
            if not search.is_open():
                raise FlowError("SEARCH_UI_NOT_OPENED", "search container not open")
            search.validate_input_usable()
        except FlowError:
            raise
        except Exception as exc:
            if self._cf_detected():
                raise FlowError(
                    "PAGE_LOAD_FAILURE",
                    "AUTOMATION_ACCESS: Cloudflare Stability Failure | search open",
                ) from exc
            raise FlowError("SEARCH_ENTRY_NOT_AVAILABLE", f"{type(exc).__name__}: {exc}") from exc
        self.state["search"] = search
        return "search_open=True input_usable=True"

    def _c_search02(self) -> str:
        """Search Returns Products：提交正向查询并确认结果。"""
        search = self.state["search"]
        try:
            if not search.is_open() or not search.input().is_visible():
                search.open_from_home(
                    case_id="RSMOKE-SEARCH-02", browser=self.runtime.engine
                )
                mark_recovered("SEARCH_SESSION_RECOVERY")
            recovered = search.submit_query(
                self.positive_query,
                case_id="RSMOKE-SEARCH-02",
                browser=self.runtime.engine,
            )
            if recovered:
                mark_recovered("SEARCH_SESSION_RECOVERY")
            search.wait_predictive_ready()
        except Exception as exc:
            if self._cf_detected():
                raise FlowError(
                    "PAGE_LOAD_FAILURE",
                    "AUTOMATION_ACCESS: Cloudflare Stability Failure | search submit",
                ) from exc
            raise FlowError("SEARCH_SUBMIT_FAILURE", f"{type(exc).__name__}: {exc}") from exc
        count = search.result_count()
        query = search.current_query()
        if count <= 0:
            raise FlowError("SEARCH_RESULTS_NOT_FOUND", f"result_count={count}")
        if query != self.positive_query:
            raise FlowError(
                "SEARCH_QUERY_STATE_MISMATCH",
                f"url_q={query!r} expected={self.positive_query!r}",
            )
        self.state["search_result_count"] = count
        return f"query={self.positive_query} result_count={count} recovery={recovered}"

    def _c_search03(self) -> str:
        """Search Result Opens PDP：接受同页或新标签页的合法 PDP。"""
        search = self.state["search"]
        try:
            product_page = search.open_result(0)
        except SearchResultNavigationError as exc:
            self._adopt_business_page(exc.actual_page)
            raise FlowError("SEARCH_RESULT_OPEN_FAILURE", str(exc)) from exc
        except Exception as exc:
            raise FlowError("SEARCH_RESULT_OPEN_FAILURE", f"{type(exc).__name__}: {exc}") from exc

        if not urlparse(product_page.url).path.startswith("/products/"):
            raise FlowError("SEARCH_PDP_NAVIGATION_FAILURE", f"url={product_page.url[:120]}")
        self._adopt_business_page(product_page)
        prod = ProductPage(product_page, self.site_config, self.viewport)
        try:
            title = prod.get_title().strip()
        except Exception as exc:
            raise FlowError(
                "SEARCH_PDP_NAVIGATION_FAILURE",
                f"title unreadable: {type(exc).__name__}",
            ) from exc
        if not title:
            raise FlowError("SEARCH_PDP_NAVIGATION_FAILURE", "title empty")
        self.state["search_prod"] = prod
        product_path = urlparse(product_page.url).path
        return f"path={product_path} title={title[:50]!r}"

    def _c_search04(self) -> str:
        """Search PDP Variant + ATC Available：只读验证搜索 PDP 购买能力。"""
        prod = self.state["search_prod"]
        _title, _price, colors, sizes = self._purchase_area_ready(
            prod, "SEARCH_PURCHASE_AREA_NOT_AVAILABLE"
        )
        color, size = self._select_legal_variant(
            prod, "SEARCH_PDP_VARIANT_NOT_AVAILABLE"
        )
        self.state["search_variant"] = {"color": color, "size": size}
        return (
            f"color={color} size={size} color_options={colors} size_options={sizes} "
            "purchase_area_ready=True atc_visible=True atc_enabled=True"
        )

    # ------------------------------------------------------------ Journey Browse
    def _c_home01(self) -> str:
        """Homepage Core Available：首页核心元素和导航入口可用。"""
        home = HomePage(self.page, self.site_config, self.viewport)
        try:
            home.open()
            home.wait_core_ready()
            nav = NavigationPage(self.page, self.site_config, self.viewport)
            nav.wait_ready()
        except Exception as exc:
            if self._cf_detected():
                raise FlowError(
                    "PAGE_LOAD_FAILURE",
                    "AUTOMATION_ACCESS: Cloudflare Stability Failure | home open",
                ) from exc
            raise FlowError("HOME_CORE_NOT_AVAILABLE", f"{type(exc).__name__}: {exc}") from exc
        self.state["nav"] = nav
        return "header_present=True logo_present=True navigation_entry=True"

    def _c_nav01(self) -> str:
        """Navigation Opens Collection：导航进入目标 Collection，网格可见。"""
        nav = self.state["nav"]
        try:
            url = nav.open_collection()
            self._adopt_business_page(nav.page)
            target_path = nav.target_path()
            if urlparse(url).path != target_path:
                raise FlowError(
                    "NAVIGATION_COLLECTION_FAILURE",
                    f"url={url[:120]} expected_path={target_path}",
                )
            coll = CollectionPage(self.page, self.site_config, self.viewport)
            grid = coll.product_grid()
            grid.wait_for(state="visible", timeout=15_000)
            if not (grid.count() and grid.is_visible()):
                raise FlowError("NAVIGATION_COLLECTION_FAILURE", "product grid not visible")
        except FlowError:
            raise
        except Exception as exc:
            if getattr(exc, "actual_page", None) is not None:
                self._adopt_business_page(exc.actual_page)
            if self._cf_detected():
                raise FlowError(
                    "PAGE_LOAD_FAILURE",
                    "AUTOMATION_ACCESS: Cloudflare Stability Failure | navigation",
                ) from exc
            raise FlowError("NAVIGATION_COLLECTION_FAILURE", f"{type(exc).__name__}: {exc}") from exc
        self.state["coll"] = coll
        return f"mode={nav.current_mode()} path={target_path} grid=True"

    def _c_plp01(self) -> str:
        """Collection Product Opens PDP：打开第一个商品卡并读取标题。"""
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
        if "/products/" not in urlparse(url).path:
            raise FlowError("PLP_PRODUCT_OPEN_FAILURE", f"url={url[:120]}")
        prod = ProductPage(self.page, self.site_config, self.viewport)
        try:
            title = prod.get_title().strip()
        except Exception as exc:
            raise FlowError(
                "PLP_PRODUCT_OPEN_FAILURE",
                f"title unreadable: {type(exc).__name__}",
            ) from exc
        if not title:
            raise FlowError("PLP_PRODUCT_OPEN_FAILURE", "title empty")
        self.state["browse_prod"] = prod
        return f"url={url[:80]} title={title[:50]!r} card_index={index}"

    def _c_pdp01(self) -> str:
        """Purchase Variant Available：购买区就绪并选择合法 Color + Size。"""
        prod = self.state["browse_prod"]
        _title, _price, colors, sizes = self._purchase_area_ready(
            prod, "PURCHASE_AREA_FAILURE"
        )
        color, size = self._select_legal_variant(prod, "VARIANT_SELECTION_FAILURE")
        self.state["browse_variant"] = {"color": color, "size": size}
        return (
            f"color={color} size={size} color_options={colors} size_options={sizes} "
            "color_state=checked size_state=checked"
        )

    def _c_pdp02(self) -> str:
        """Add To Cart Available：只验证按钮状态，不触发按钮交互。"""
        prod = self.state["browse_prod"]
        _title, _price, colors, sizes = self._purchase_area_ready(
            prod, "ATC_NOT_AVAILABLE"
        )
        variant = self.state["browse_variant"]
        selected_color, selected_size = variant["color"], variant["size"]
        try:
            self._wait_purchase_ready(prod, "post_selection", selected_color, selected_size)
        except PurchaseAreaReadinessError as exc:
            raise FlowError("ATC_NOT_AVAILABLE", str(exc)) from exc
        return (
            f"color={selected_color} size={selected_size} color_options={colors} "
            f"size_options={sizes} purchase_area_ready=True atc_locator=True "
            "atc_visible=True atc_enabled=True"
        )

    # ------------------------------------------------------------------- public
    def run_all(self) -> List[CaseResult]:
        """执行 Direct -> Search -> Browse，不做购物车前置或收尾操作。"""
        self._run_journey("direct")
        self._run_journey("search")
        self._run_journey("browse")
        if self._context is not None:
            from utils.request_boundary import ensure_request_boundary
            ensure_request_boundary(self._context).begin_finalization()
        self._close_extra_pages()
        return [self.results[case_id] for case_id in self._cases]
