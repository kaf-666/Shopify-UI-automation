"""配置驱动的搜索入口、状态、提交与结果页对象。"""

from __future__ import annotations

import time
from typing import Optional
from urllib.parse import parse_qs, urlparse, urlsplit

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import expect

from pages.base_page import BasePage
from pages.home_page import HomePage
from pages.navigation import NavigationPage
from utils.case_trace import mark_recovered, step
from utils.search_url_diagnostics import (
    DIAGNOSTIC_ATTRIBUTE,
    build_search_home_url_diagnostic,
    collection_failure_diagnostic,
    safe_search_home_url_diagnostic,
)


SEARCH_INPUT_ACTION_TIMEOUT_MS = 15_000
from utils.request_boundary import run_navigation


class SearchSessionReloaded(Exception):
    """Search 会话被站点中断（页面重载 / predictive 遮罩异常）。"""


class SearchResultNavigationError(TimeoutError):
    """搜索结果未进入合法 PDP，并保留实际业务 Page 供失败证据使用。"""

    def __init__(self, message: str, *, actual_page=None):
        super().__init__(message)
        self.actual_page = actual_page


class SearchPage(BasePage):
    """Search 页面对象：入口、提交、结果页与空态操作。"""

    PAGE_NAME = "search"

    # ------------------------------------------------------------------ 打开
    def open_from_home(self, *, case_id: str | None = None, browser: str | None = None) -> None:
        """从首页打开 Search：打开首页 -> 点击 Trigger -> 等待容器打开。

        站点抗干扰：首页加载后短暂停留再交互（与人工浏览节奏一致，
        降低 Cloudflare 托管挑战触发概率）。
        """
        with step("search.open_from_home"):
            home = HomePage(self.page, self.site_config, self.viewport)
            home.open()
            home.wait_core_ready()
            self.ensure_search_session_open(home, case_id=case_id, browser=browser)

    # ------------------------------------------------------------------ 控件
    def container(self):
        """返回配置的搜索容器。"""
        return self.locator("container").first

    def input(self):
        """返回配置的搜索输入框。"""
        return self.locator("input").first

    def submit_button(self):
        """返回配置的可选提交按钮。"""
        return self.locator("submit").first

    def close_button(self):
        """返回配置的关闭按钮。"""
        return self.locator("close").first

    def clear_button(self):
        """返回清除控件定位器。

        本主题无独立 Clear 控件（输入框内无清除按钮），恒返回 None；
        桌面端 Escape 键会清空输入并关闭（见 clear_query）。
        """
        return None

    def entry_strategy(self) -> str:
        configured = self.page_config().get("entry_strategy", "direct_trigger")
        if isinstance(configured, dict):
            return str(configured.get(self.viewport, "direct_trigger"))
        return str(configured)

    def _open_entry(self, home: HomePage) -> None:
        if (self.page_config().get("selectors") or {}).get("blocking_overlay_dismiss"):
            dismiss = self.locator("blocking_overlay_dismiss").first
            # Actionability checks invoke this only when the overlay appears,
            # including after entry but before typing. No absent-popup wait.
            self.page.remove_locator_handler(dismiss)
            self.page.add_locator_handler(
                dismiss, lambda: self._dismiss_blocking_overlay(), times=1
            )
        strategy = self.entry_strategy()
        if strategy == "direct_trigger":
            expect(home.search_trigger()).to_be_visible(timeout=10_000)
            home.open_search()
        elif strategy == "navigation_drawer":
            NavigationPage(self.page, self.site_config, self.viewport).open_drawer_shell()
        else:
            raise RuntimeError(f"unsupported search entry strategy: {strategy}")

    def _dismiss_blocking_overlay(self) -> None:
        """Use an optional real close control when a marketing modal blocks entry."""
        selector = ((self.page_config().get("selectors") or {}).get(
            "blocking_overlay_dismiss"
        ) or {}).get("value")
        if not selector:
            return
        dismiss = self.locator("blocking_overlay_dismiss").first
        if dismiss.count() and dismiss.is_visible():
            # Activate the app's own close handler without a synthetic pointer
            # click. On mobile the navigation is a light-dismiss popover:
            # clicking outside it (even the modal close button) closes the
            # drawer and makes the search input non-editable for the next step.
            from utils.browser import dismiss_blocking_overlay_control
            dismiss_blocking_overlay_control(dismiss)

    # ------------------------------------------------------------------ 状态
    def is_open(self) -> bool:
        """配置的 open-state 选择器是否匹配。"""
        return self.locator("open_state").count() > 0

    def wait_open(self, timeout_ms: int = 10_000) -> None:
        expect(self.locator("open_state").first).to_be_visible(timeout=timeout_ms)

    def wait_closed(self, timeout_ms: int = 10_000) -> None:
        expect(self.locator("open_state")).to_have_count(0, timeout=timeout_ms)

    # ------------------------------------------------------------- 输入 / 提交
    def fill_query(self, query: str) -> None:
        """点击输入框并填入查询词。"""
        if not str(query or "").strip():
            raise ValueError("search query must not be empty")
        inp = self.input()
        inp.click(timeout=SEARCH_INPUT_ACTION_TIMEOUT_MS)
        inp.fill(query, timeout=SEARCH_INPUT_ACTION_TIMEOUT_MS)

    def submit_query(
        self,
        query: Optional[str] = None,
        *,
        case_id: str | None = None,
        browser: str | None = None,
    ) -> bool:
        """通过配置的提交动作执行真实 UI 搜索，并保留恢复诊断链路。

        站点行为（真实探测）：
        - 输入触发 /search/suggest；请求进行中按 Enter 会被吞掉（不导航）
        - Cloudflare 托管挑战可能重载页面（同 URL），输入框同时失焦
        - 空结果查询词无建议渲染：超时兜底后 Enter 走原生表单提交

        会话被重载 / 提交被吞时重建 Search 会话重试一次。
        返回是否发生过恢复（真实记录，用于 Case Detail）。
        """
        recovered = False
        identity_before = self.document_identity()
        if query is not None:
            try:
                self.fill_query(query)
            except Exception:
                identity_after = self.document_identity()
                if (identity_before is not None and identity_after is not None
                        and identity_after != identity_before):
                    recovered = True
                    self.wait_for_document_ready()
                    with step("search.reopen_session", attempt=1):
                        self._reopen_session(case_id=case_id, browser=browser)
                    self.fill_query(query)
                    mark_recovered("SEARCH_PAGE_RELOAD_RECOVERY")
                else:
                    raise
        last_reason = ""
        for attempt in range(2):
            try:
                self._wait_submit_ready()
                if not self.input().is_visible():
                    raise SearchSessionReloaded("search input lost visibility")
                try:
                    with step("search.submit_action", attempt=attempt + 1):
                        if str(self.page_config().get("submit_strategy") or "enter") == "button":
                            run_navigation(self.page, lambda: self.submit_button().click(), timeout_ms=15000)
                        else:
                            run_navigation(self.page, lambda: self.input().press("Enter"), timeout_ms=15000)
                except PlaywrightTimeoutError:
                    raise SearchSessionReloaded("search submit did not navigate") from None
                if self._watch_navigation():
                    try:
                        self.wait_results()
                        return recovered
                    except TimeoutError:
                        # 结果页未就绪：可能被 Cloudflare 挑战弹回首页
                        raise SearchSessionReloaded("results page did not settle") from None
                # The navigation can complete between the key press and the
                # wait_for_url subscription (especially when the result page
                # is served from a warm cache). Accept the already-settled
                # same-page state instead of treating a missed event as an
                # overlay/reload failure.
                if "/search" in self.page.url and (
                    query is None or self.current_query() == query
                ):
                    try:
                        self.wait_results()
                        return recovered
                    except TimeoutError:
                        raise SearchSessionReloaded("results page did not settle") from None
            except SearchSessionReloaded as exc:
                last_reason = str(exc)
                # A reload/overlay can race with the navigation watcher while
                # the final /search document is already settling. If the
                # business URL and query are correct, use the result grid as
                # the authoritative completion signal before rebuilding the
                # session.
                if "/search" in self.page.url and (
                    query is None or self.current_query() == query
                ):
                    try:
                        self.wait_results()
                        return recovered
                    except TimeoutError:
                        pass
            if attempt == 0:
                recovered = True
                with step("search.reopen_session", attempt=attempt + 1):
                    self._reopen_session(case_id=case_id, browser=browser)
                if query is not None:
                    self.fill_query(query)
                continue
            raise TimeoutError(
                f"submit interrupted twice by site overlay/reload (last: {last_reason})"
            )

    def _wait_submit_ready(self, timeout_ms: int = 4_000) -> None:
        """按配置观察可选 predictive UI；无该能力时直接走 Enter。"""
        selectors = self.page_config().get("selectors") or {}
        if not selectors.get("predictive_loading"):
            return
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            try:
                loading = self.locator("predictive_loading").count() > 0
                links = self.locator("predictive_product").count() if selectors.get("predictive_product") else 0
            except Exception as exc:
                raise SearchSessionReloaded(f"page reloaded: {type(exc).__name__}") from exc
            if links > 0 or not loading:
                return
            self.page.wait_for_timeout(250)

    def _watch_navigation(self, timeout_ms: int = 8_000) -> bool:
        """等待提交后的 /search 导航；未导航返回 False（调用方走恢复路径）。"""
        try:
            self.page.wait_for_url(lambda url: "/search" in url, timeout=timeout_ms)
            return True
        except PlaywrightTimeoutError:
            return False

    def ensure_search_session_open(
        self,
        home: Optional[HomePage] = None,
        timeout_ms: int = 10_000,
        *,
        case_id: str | None = None,
        browser: str | None = None,
    ) -> None:
        """确保首页 Search 会话已打开，且输入框可见、可用、可编辑。"""
        home = home or HomePage(self.page, self.site_config, self.viewport)
        actual_url = self.page.url
        configured_url = home.base_url()
        if not self._home_url_matches(actual_url, configured_url, home):
            error = RuntimeError("Search session can only be opened from Home")
            try:
                diagnostic = build_search_home_url_diagnostic(
                    page=self.page,
                    actual_url=actual_url,
                    configured_url=configured_url,
                    viewport=self.viewport,
                    browser=browser or self._browser_name(),
                    case_id=case_id,
                    home=home,
                )
            except Exception as diagnostic_error:  # diagnostic must not mask the assertion
                diagnostic = collection_failure_diagnostic(
                    viewport=self.viewport,
                    browser=browser or self._browser_name(),
                    case_id=case_id,
                    error=diagnostic_error,
                )
            try:
                setattr(error, DIAGNOSTIC_ATTRIBUTE, diagnostic)
            except Exception:
                # Built-in RuntimeError supports attributes on CPython, but keep
                # the original assertion authoritative on any runtime variance.
                pass
            raise error
        identity_before = self.document_identity()
        for attempt in range(2):
            try:
                if not self.is_open():
                    self._open_entry(home)
                with step("search.ensure_session", case_id=case_id, attempt=attempt + 1):
                    self.wait_open(timeout_ms=timeout_ms)
                    inp = self.input()
                    expect(inp).to_be_visible(timeout=timeout_ms)
                    expect(inp).to_be_enabled(timeout=timeout_ms)
                    expect(inp).to_be_editable(timeout=timeout_ms)
                    open_after = self.is_open()
            except Exception:
                identity_after = self.document_identity()
                if (attempt == 0 and identity_before is not None
                        and identity_after is not None
                        and identity_after != identity_before):
                    identity_before = identity_after
                    self.wait_for_document_ready()
                    continue
                raise
            if open_after:
                if attempt:
                    mark_recovered("SEARCH_PAGE_RELOAD_RECOVERY")
                return
            identity_after = self.document_identity()
            if (attempt == 0 and identity_before is not None
                    and identity_after is not None
                    and identity_after != identity_before):
                identity_before = identity_after
                self.wait_for_document_ready()
                continue
            return

    def _home_url_matches(self, actual_url: str, configured_url: str, home: HomePage) -> bool:
        """Keep strict matching by default; opt in to an observed root-Home query.

        The exception applies only to the exact configured HTTPS authority and
        root route, with visible configured Home controls. It permits no alias,
        locale path, fragment, credentials or redirect to a different endpoint.
        Raw URL values remain private and are never used as diagnostic output.
        """
        if actual_url.rstrip("/") == configured_url.rstrip("/"):
            return True
        config = (self.site_config.get("pages") or {}).get("search") or {}
        if config.get("home_query_policy") != "configured_root_with_home_controls":
            return False
        try:
            if (any(ord(character) <= 32 for character in actual_url)
                    or "\\" in actual_url or "#" in actual_url
                    or "?" in configured_url or "#" in configured_url):
                return False
            actual, configured = urlsplit(actual_url), urlsplit(configured_url)
            if not (
                actual.scheme == configured.scheme == "https"
                and actual.netloc == configured.netloc
                and actual.hostname and configured.hostname
                and actual.username is None and actual.password is None
                and actual.path in {"", "/"} and configured.path in {"", "/"}
                and bool(actual.query)
            ):
                return False
            from pages.navigation import NavigationPage

            return bool(
                home.logo().is_visible()
                and home.search_trigger().is_visible()
                and NavigationPage(self.page, self.site_config, self.viewport).header().is_visible()
            )
        except Exception:
            # A failed observation cannot admit a non-Home page or mask the
            # original Home assertion/its existing sanitized evidence chain.
            return False

    def _browser_name(self) -> str | None:
        """Read the browser engine name without touching browser state."""
        try:
            context = getattr(self.page, "context", None)
            browser = getattr(context, "browser", None)
            browser_type = getattr(browser, "browser_type", None)
            return getattr(browser_type, "name", None)
        except Exception:
            return None

    def _reopen_session(self, *, case_id: str | None = None, browser: str | None = None) -> None:
        """重建 Search 会话：等待页面稳定后回到首页并打开 Search。

        站点抗干扰：会话中断后站点自身导航可能仍在进行，
        立即 goto 会与站点导航冲突（interrupted by another navigation），
        因此先轮询等待页面稳定再操作。
        """
        home = HomePage(self.page, self.site_config, self.viewport)
        base = home.base_url().rstrip("/")
        deadline = time.monotonic() + 10
        last_url_diagnostic = None
        last_url_observation_attempt = None
        attempt_number = 0
        while time.monotonic() < deadline:
            attempt_number += 1
            try:
                self.page.evaluate("document.readyState")
                if not self._home_url_matches(self.page.url, base, home):
                    home.open()
                self.ensure_search_session_open(home, case_id=case_id, browser=browser)
                return
            except Exception as exc:
                if (
                    type(exc) is RuntimeError
                    and str(exc) == "Search session can only be opened from Home"
                ):
                    payload = getattr(exc, DIAGNOSTIC_ATTRIBUTE, None)
                    try:
                        candidate = (
                            safe_search_home_url_diagnostic(payload)
                            if isinstance(payload, dict)
                            else None
                        )
                        if candidate is not None:
                            last_url_diagnostic = candidate
                            last_url_observation_attempt = attempt_number
                    except Exception:
                        # Keep an earlier safe observation; never serialize this
                        # exception or let diagnostic handling replace recovery.
                        pass
                self.page.wait_for_timeout(500)
        error = TimeoutError("session reopen failed: page not stable")
        if last_url_diagnostic is not None:
            try:
                diagnostic = dict(last_url_diagnostic)
                diagnostic["recovery_context"] = {
                    "url_mismatch_observed": True,
                    "observation_timestamp": last_url_diagnostic.get("timestamp"),
                    "observation_stage": "ENSURE_SEARCH_SESSION_OPEN_URL_ASSERTION",
                    "observation_attempt": last_url_observation_attempt,
                    "final_error_category": "TIMEOUT_ERROR",
                    "root_cause_confirmed": False,
                }
                setattr(error, DIAGNOSTIC_ATTRIBUTE, diagnostic)
            except Exception:
                pass
        raise error

    def wait_results(self, timeout_ms: int = 15_000) -> None:
        """等待结果就绪：出现结果卡片（>0）或空态文案（0 results found）。"""
        with step("search.wait_results"):
            deadline = time.monotonic() + timeout_ms / 1000
            while time.monotonic() < deadline:
                if self.result_count() > 0 or self.no_result_state() is not None:
                    return
                self.page.wait_for_timeout(250)
            raise TimeoutError("Search results did not settle (no grid and no empty state)")

    def current_query(self) -> Optional[str]:
        """从 URL 读取当前 q 参数（已解码），无 q 参数返回 None。"""
        values = parse_qs(urlparse(self.page.url).query).get("q") or []
        return values[0] if values else None

    # ------------------------------------------------------------ Predictive
    def wait_predictive_ready(self, timeout_ms: int = 4_000) -> None:
        """等待 predictive 建议渲染完成（供观察读取；会话被重载时忽略）。"""
        with step("search.wait_predictive_ready"):
            try:
                self._wait_submit_ready(timeout_ms)
            except SearchSessionReloaded:
                pass

    def predictive_results(self):
        """返回可选 predictive 建议容器。"""
        if not (self.page_config().get("selectors") or {}).get("predictive_results"):
            return None
        return self.locator("predictive_results").first

    def predictive_product_cards(self):
        """返回 predictive 商品链接定位器集合（仅观察用途）。"""
        if not (self.page_config().get("selectors") or {}).get("predictive_product"):
            return None
        return self.locator("predictive_product")

    def predictive_product_count(self) -> int:
        cards = self.predictive_product_cards()
        return cards.count() if cards is not None else 0

    # ---------------------------------------------------------------- 结果页
    def results_grid(self):
        """返回配置的结果网格。"""
        return self.locator("results_grid").first

    def result_cards(self):
        """返回配置的结果商品卡片。"""
        return self.locator("result_card")

    def result_count(self) -> int:
        """返回结果卡片数量（无结果页为 0）。"""
        return self.result_cards().count()

    @staticmethod
    def _is_product_url(url: str) -> bool:
        return urlparse(url).path.startswith("/products/")

    @staticmethod
    def _safe_diagnostic_url(url: str) -> str:
        """去除 query/fragment，避免诊断信息携带请求参数。"""
        parsed = urlparse(str(url or ""))
        if parsed.scheme or parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        return parsed.path

    def open_result(self, index: int = 0, timeout_ms: int = 15_000):
        """点击结果并返回实际 PDP Page，支持 same-page 与 new-page。"""
        current_page = self.page
        context = current_page.context
        link = self.locator("result_link").nth(index)
        source_page_url = self._safe_diagnostic_url(current_page.url)
        target_href = self._safe_diagnostic_url(link.get_attribute("href") or "")
        created_pages = []

        def capture_page(page) -> None:
            if page is not current_page:
                created_pages.append(page)

        context.on("page", capture_page)
        deadline = time.monotonic() + timeout_ms / 1000
        actual_page = None
        try:
            with step("search.open_result", index=index):
                run_navigation(current_page, link.click, timeout_ms=timeout_ms)

            if created_pages:
                actual_page = created_pages[-1]
            elif self._is_product_url(current_page.url):
                return current_page
            else:
                remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
                try:
                    current_page.wait_for_url(
                        self._is_product_url,
                        wait_until="commit",
                        timeout=remaining_ms,
                    )
                    return current_page
                except PlaywrightTimeoutError:
                    if created_pages:
                        actual_page = created_pages[-1]
                    else:
                        raise

            if self._is_product_url(actual_page.url):
                return actual_page
            remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
            actual_page.wait_for_url(
                self._is_product_url,
                wait_until="commit",
                timeout=remaining_ms,
            )
            return actual_page
        except Exception as exc:
            if actual_page is None and created_pages:
                actual_page = created_pages[-1]
            evidence_page = actual_page or current_page
            actual_url = self._safe_diagnostic_url(evidence_page.url)
            message = (
                f"source_page_url={source_page_url} target_href={target_href} "
                f"new_page_created={bool(created_pages)} actual_page_url={actual_url} "
                f"actual_page_count={len(context.pages)}"
            )
            raise SearchResultNavigationError(message, actual_page=evidence_page) from exc
        finally:
            context.remove_listener("page", capture_page)

    def no_result_state(self) -> Optional[str]:
        """返回空态文案（"0 results found ..." 行），无空态返回 None。"""
        if not (self.page_config().get("selectors") or {}).get("no_results"):
            return None
        container = self.locator("no_results").first
        if not container.count():
            return None
        expected = str(self.page_config().get("no_results_text") or "0 results found").casefold()
        for line in container.inner_text().splitlines():
            if expected in line.casefold():
                return line.strip()
        return None

    def has_no_results(self) -> bool:
        """结果数量为 0 且存在空态文案。"""
        return self.result_count() == 0 and self.no_result_state() is not None

    # ------------------------------------------------------------ 关闭 / 清除
    def close(self) -> None:
        """点击关闭按钮并等待容器关闭。"""
        self.close_button().click()
        self.wait_closed()

    def reopen(self) -> None:
        self.ensure_search_session_open()

    def clear_query(self) -> str:
        """按 Escape 关闭 Search 并返回关闭后输入框的值。

        真实站点行为：桌面端 Escape 清空输入（完整重置）；
        移动端仅关闭容器、输入值保留（站点设计，非缺陷）。
        """
        self.input().press("Escape")
        self.wait_closed()
        return self.input().input_value()

    def input_value(self) -> str:
        """读取输入框当前值（容器隐藏后仍可读取）。"""
        return self.input().input_value()

    # ---------------------------------------------------------------- 校验
    def validate_input_usable(self) -> None:
        """校验输入框存在、可见、可用且可聚焦，不满足时抛出 RuntimeError。"""
        identity_before = self.document_identity()
        for session_attempt in range(2):
            try:
                inp = self.input()
                if not inp.count():
                    raise RuntimeError("Search input not present")
                if not inp.is_visible():
                    raise RuntimeError("Search input not visible")
                if not inp.is_enabled():
                    raise RuntimeError("Search input not enabled")
                # A first-visit marketing overlay can appear after the drawer opens and
                # steal focus from the search input. Dismiss it through its real control,
                # then retry focus briefly; the drawer animation can also finish late.
                for _attempt in range(3):
                    try:
                        self._dismiss_blocking_overlay()
                    except Exception:
                        # The overlay may already be closing or the control may be
                        # transiently covered; the focus retry remains authoritative.
                        pass
                    inp.focus()
                    if inp.evaluate("el => document.activeElement === el"):
                        return
                    self.page.wait_for_timeout(250)
                raise RuntimeError("Search input not focusable")
            except Exception:
                identity_after = self.document_identity()
                if (session_attempt == 0 and identity_before is not None
                        and identity_after is not None
                        and identity_after != identity_before):
                    identity_before = identity_after
                    self.wait_for_document_ready()
                    with step("search.reopen_session", attempt=1):
                        self._reopen_session()
                    mark_recovered("SEARCH_PAGE_RELOAD_RECOVERY")
                    continue
                raise
