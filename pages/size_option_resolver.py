"""PDP 尺码模型识别与统一选项抽象。

Resolver 先在主购买表单关联范围内识别语义化 Size Group，再通过对应
adapter 解析 radio。所有 public operation 都重新检测当前 DOM，不缓存
ElementHandle/JSHandle，因而可安全处理 Theme/SPB rerender 与模型切换。
"""

from __future__ import annotations

import time
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from pages.size_readiness_probe import SIZE_OPTIONS_DOM, SIZE_READINESS_DOM
from utils.browser_failure import BrowserTargetError, browser_failure_category


SIZE_MODEL_01 = "SIZE_MODEL_01"
SIZE_MODEL_02 = "SIZE_MODEL_02"
SIZE_MODEL_03 = "SIZE_MODEL_03"
DEFAULT_FREE_SIZE_MARKER = "free custom size"
SIZE_SELECTION_CONVERGENCE_TIMEOUT_MS = 5_000
SIZE_SELECTION_POLL_INTERVAL_MS = 50
SIZE_SELECTION_SETTLE_MS = 100
SIZE_SELECTION_MAX_ATTEMPTS = 2
SIZE_READINESS_PROBE_TIMEOUT_MS = 50
SIZE_READINESS_NATIVE_TIMEOUT_MS = 250
SIZE_SELECTION_PROBE_TIMEOUT_MS = 30_000


class SizeGroupNotFoundError(LookupError):
    """当前主购买区没有可识别的 Size Group。"""


@dataclass(frozen=True)
class SizeOption:
    """不同 PDP DOM 模型归一化后的单个尺码选项。"""

    value: str
    display_text: str
    available: bool
    selected: bool
    model: str
    custom_size: bool
    locator: Any = field(repr=False, compare=False)
    control_locator: Any = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class SizeGroup:
    """一次实时检测得到的 Size Group；仅在当前 operation 内使用。"""

    model: str
    locator: Any = field(repr=False, compare=False)
    option_selector: str
    disabled_class_tokens: tuple[str, ...]
    custom_size_value: str
    config: dict = field(repr=False, compare=False)


class SizeOptionResolver:
    """配置驱动的 Size Group detector 与 radio adapter。"""

    def __init__(
        self,
        page,
        product_config: dict,
        purchase_area_factory: Callable[[], Any],
    ) -> None:
        self.page = page
        self.product_config = product_config
        self.purchase_area_factory = purchase_area_factory

    # --------------------------------------------------------------- 配置
    def _resolver_config(self) -> dict:
        config = self.product_config.get("size_resolver") or {}
        if not isinstance(config, dict):
            return {}
        return config

    def _model_configs(self) -> list[dict]:
        models = self._resolver_config().get("models") or []
        return [model for model in models if isinstance(model, dict)]

    def _custom_measurement_config(self) -> dict:
        config = self._resolver_config().get("custom_measurement") or {}
        return config if isinstance(config, dict) else {}

    @staticmethod
    def _normalized(value: Optional[str]) -> str:
        return " ".join(str(value or "").split()).strip().lower()

    # --------------------------------------------------------------- 检测
    @staticmethod
    def _attribute_matches(
        group, expected: dict, timeout_ms: Optional[int] = None
    ) -> bool:
        for name, expected_value in expected.items():
            actual = group.get_attribute(str(name), timeout=timeout_ms)
            if SizeOptionResolver._normalized(actual) != SizeOptionResolver._normalized(
                str(expected_value)
            ):
                return False
        return True

    def _group_name(self, group, timeout_ms: Optional[int] = None) -> str:
        aria_label = group.get_attribute("aria-label", timeout=timeout_ms)
        if aria_label:
            return aria_label.strip()

        labelled_by = group.get_attribute("aria-labelledby", timeout=timeout_ms)
        if labelled_by:
            labels = []
            for element_id in labelled_by.split():
                label = self.page.locator(f'#{element_id}').first
                if label.count():
                    labels.append(label.inner_text(timeout=timeout_ms).strip())
            if labels:
                return " ".join(labels)

        legend = group.locator(":scope > legend").first
        if legend.count():
            return legend.inner_text(timeout=timeout_ms).strip()
        return str(group.get_attribute("name", timeout=timeout_ms) or "").strip()

    @staticmethod
    def _probe_timeout_ms(deadline: Optional[float]) -> Optional[int]:
        if deadline is None:
            return None
        remaining_ms = int(max(0, (deadline - time.monotonic()) * 1000))
        return min(SIZE_READINESS_PROBE_TIMEOUT_MS, remaining_ms) or 1

    @staticmethod
    def _deadline_exhausted(deadline: Optional[float]) -> bool:
        return deadline is not None and time.monotonic() >= deadline

    def _associated_with_purchase(
        self,
        group,
        option_selector: str,
        deadline: Optional[float] = None,
        scope_selector: str = "",
    ) -> bool:
        if self._deadline_exhausted(deadline):
            return False
        purchase = self.purchase_area_factory()
        if purchase.count() == 0:
            return False
        probe_timeout = self._probe_timeout_ms(deadline)
        purchase_id = str(
            purchase.get_attribute("id", timeout=probe_timeout) or ""
        )

        ancestor_form = group.locator("xpath=ancestor::form[1]").first
        if ancestor_form.count():
            if not purchase_id or ancestor_form.get_attribute(
                "id", timeout=probe_timeout
            ) == purchase_id:
                return True

        options = group.locator(option_selector)
        if purchase_id:
            for index in range(options.count()):
                if self._deadline_exhausted(deadline):
                    return False
                option = options.nth(index)
                if option.get_attribute("form", timeout=probe_timeout) == purchase_id:
                    return True
                option_form = option.locator("xpath=ancestor::form[1]").first
                if option_form.count() and option_form.get_attribute(
                    "id", timeout=probe_timeout
                ) == purchase_id:
                    return True

        # Some themes render the variant picker (including a native Size
        # fieldset) and the ATC form as siblings inside one product component
        # instead of nesting the picker in the form. A configured shared scope
        # keeps the association explicit: both nodes must resolve to the same
        # scope element, so unrelated quick-add/related-product pickers cannot
        # satisfy the check.
        if scope_selector:
            group_scope = None
            purchase_scope = None
            try:
                group_scope = group.evaluate_handle(
                    "(el, selector) => el.closest(selector)", scope_selector
                )
                purchase_scope = purchase.evaluate_handle(
                    "(el, selector) => el.closest(selector)", scope_selector
                )
                group_element = group_scope.as_element()
                purchase_element = purchase_scope.as_element()
                if group_element is None or purchase_element is None:
                    return False
                return bool(
                    group_element.evaluate(
                        "(node, other) => node === other", purchase_element
                    )
                )
            except Exception:
                return False
            finally:
                if group_scope is not None:
                    group_scope.dispose()
                if purchase_scope is not None:
                    purchase_scope.dispose()
        return False

    def candidate_group_count(self, deadline: Optional[float] = None) -> int:
        """返回配置 selector 命中的候选组数量（仅用于 failure diagnostics）。"""
        total = 0
        for config in self._model_configs():
            if self._deadline_exhausted(deadline):
                break
            selector = str(config.get("group_selector") or "")
            if not selector:
                continue
            locator = self.page.locator(selector)
            target = getattr(locator, "first", locator)
            wait_for = getattr(target, "wait_for", None)
            if not callable(wait_for):
                try:
                    total += int(locator.count())
                except Exception as exc:
                    category = browser_failure_category(exc)
                    if category:
                        raise BrowserTargetError(
                            category, f"{category}: browser target unavailable"
                        ) from exc
                continue
            timeout = SIZE_READINESS_NATIVE_TIMEOUT_MS
            if deadline is not None:
                remaining = int(max(0, (deadline - time.monotonic()) * 1000))
                timeout = max(1, remaining)
            try:
                wait_for(state="attached", timeout=timeout)
                total += 1
            except PlaywrightTimeoutError:
                continue
            except Exception as exc:
                category = browser_failure_category(exc)
                if category:
                    raise BrowserTargetError(
                        category, f"{category}: browser target unavailable"
                    ) from exc
        return total

    def detect(self, deadline: Optional[float] = None) -> Optional[SizeGroup]:
        """实时检测与主购买表单关联的 Size Group。"""
        for config in self._model_configs():
            if self._deadline_exhausted(deadline):
                return None
            model = str(config.get("id") or "")
            group_selector = str(config.get("group_selector") or "")
            option_selector = str(config.get("option_selector") or "")
            if not model or not group_selector or not option_selector:
                continue

            groups = self.page.locator(group_selector)
            for index in range(groups.count()):
                if self._deadline_exhausted(deadline):
                    return None
                group = groups.nth(index)
                expected_attributes = config.get("required_attributes") or {}
                probe_timeout = self._probe_timeout_ms(deadline)
                if not self._attribute_matches(
                    group, expected_attributes, timeout_ms=probe_timeout
                ):
                    continue
                expected_name = self._normalized(config.get("expected_name"))
                if expected_name and self._normalized(
                    self._group_name(group, timeout_ms=probe_timeout)
                ) != expected_name:
                    continue
                if not self._associated_with_purchase(
                    group,
                    option_selector,
                    deadline=deadline,
                    scope_selector=str(config.get("purchase_scope_selector") or ""),
                ):
                    continue
                return SizeGroup(
                    model=model,
                    locator=group,
                    option_selector=option_selector,
                    disabled_class_tokens=tuple(
                        self._normalized(token)
                        for token in (config.get("disabled_class_tokens") or [])
                        if self._normalized(token)
                    ),
                    custom_size_value=str(
                        config.get("custom_size_value")
                        or self._custom_measurement_config().get("trigger_value")
                        or DEFAULT_FREE_SIZE_MARKER
                    ),
                    config=config,
                )
        return None

    def require_group(self) -> SizeGroup:
        group = self.detect()
        if group is None:
            raise SizeGroupNotFoundError("No recognized Size Group in main purchase scope")
        return group

    # --------------------------------------------------------------- 选项
    def _display_text(self, radio, value: str) -> str:
        if value:
            return value
        radio_id = str(radio.get_attribute("id") or "")
        if radio_id:
            explicit = self.page.locator(f'label[for="{radio_id}"]').first
            if explicit.count():
                return explicit.inner_text().strip()
        wrapping = radio.locator("xpath=ancestor::label[1]").first
        if wrapping.count():
            return wrapping.inner_text().strip()
        sibling = radio.locator("xpath=following-sibling::label[1]").first
        if sibling.count():
            return sibling.inner_text().strip()
        return ""

    @staticmethod
    def _actionable_control(
        control, timeout_ms: Optional[int] = None
    ) -> bool:
        """Return whether a real user can operate the option control."""
        if control is None:
            return False
        try:
            # The radio's disabled state is checked separately.  For labels
            # and native controls, visibility is the useful actionability
            # signal and avoids repeated cross-process count/enabled calls.
            if timeout_ms is None:
                return bool(control.is_visible())
            return bool(control.is_visible(timeout=timeout_ms))
        except Exception:
            return False

    def _associated_label(self, radio, timeout_ms: Optional[int] = None):
        """Resolve an explicit or wrapping label for a radio option."""
        wrapping = radio.locator("xpath=ancestor::label[1]").first
        if wrapping.count():
            return wrapping
        radio_id = str(
            radio.get_attribute("id", timeout=timeout_ms) or ""
        ).strip()
        if radio_id:
            escaped_id = radio_id.replace("\\", "\\\\").replace('"', '\\"')
            explicit = self.page.locator(f'label[for="{escaped_id}"]').first
            if explicit.count():
                return explicit
        return None

    def _option_control(
        self,
        radio,
        config: dict,
        timeout_ms: Optional[int] = None,
    ):
        """Return the visible control used to operate a Size radio."""
        config = config if isinstance(config, dict) else {}
        strategy = str(config.get("control_strategy") or "").strip().lower()

        if strategy in {"radio", "native"}:
            return (
                radio
                if self._actionable_control(radio, timeout_ms=timeout_ms)
                else None
            )

        if strategy in {"associated_label", "label", "label_for"}:
            label = self._associated_label(radio, timeout_ms=timeout_ms)
            if self._actionable_control(label, timeout_ms=timeout_ms):
                return label
            return (
                radio
                if self._actionable_control(radio, timeout_ms=timeout_ms)
                else None
            )

        # Visible native radio inputs remain the default path.  Hidden radios
        # fall back to their explicit/wrapping label without requiring a
        # theme-specific wrapper class.
        if self._actionable_control(radio, timeout_ms=timeout_ms):
            return radio
        label = self._associated_label(radio, timeout_ms=timeout_ms)
        return (
            label
            if self._actionable_control(label, timeout_ms=timeout_ms)
            else None
        )

    @staticmethod
    def _has_disabled_token(
        locator,
        tokens: tuple[str, ...],
        timeout_ms: Optional[int] = None,
    ) -> bool:
        if not tokens:
            return False
        classes = set(
            str(locator.get_attribute("class", timeout=timeout_ms) or "")
            .lower()
            .split()
        )
        return any(token in classes for token in tokens)

    def _is_available(
        self,
        radio,
        group: SizeGroup,
        value: str,
        control=None,
        timeout_ms: Optional[int] = None,
    ) -> bool:
        if not value or radio.is_disabled(timeout=timeout_ms):
            return False
        if (
            self._normalized(
                radio.get_attribute("aria-disabled", timeout=timeout_ms)
            )
            == "true"
        ):
            return False
        if self._has_disabled_token(
            radio, group.disabled_class_tokens, timeout_ms=timeout_ms
        ):
            return False
        parent = radio.locator("xpath=parent::*[1]").first
        if parent.count() and self._has_disabled_token(
            parent, group.disabled_class_tokens, timeout_ms=timeout_ms
        ):
            return False
        control = control if control is not None else self._option_control(
            radio, group.config, timeout_ms=timeout_ms
        )
        if not self._actionable_control(control, timeout_ms=timeout_ms):
            return False
        if (
            self._normalized(
                control.get_attribute("aria-disabled", timeout=timeout_ms)
            )
            == "true"
        ):
            return False
        return not self._has_disabled_token(
            control, group.disabled_class_tokens, timeout_ms=timeout_ms
        )

    def _options_for_legacy(self, group: SizeGroup) -> list[SizeOption]:
        """Per-RPC option scan used only when the atomic DOM task fails."""
        options = []
        radios = group.locator.locator(group.option_selector)
        custom_marker = self._normalized(group.custom_size_value)
        for index in range(radios.count()):
            radio = radios.nth(index)
            value = str(radio.get_attribute("value") or "").strip()
            display_text = self._display_text(radio, value).strip()
            normalized_value = value or display_text
            if not normalized_value:
                continue
            control = self._option_control(radio, group.config)
            options.append(
                SizeOption(
                    value=normalized_value,
                    display_text=display_text or normalized_value,
                    available=self._is_available(
                        radio, group, normalized_value, control
                    ),
                    selected=radio.is_checked(),
                    model=group.model,
                    custom_size=self._normalized(normalized_value) == custom_marker,
                    locator=radio,
                    control_locator=control,
                )
            )
        return options

    def _group_options_probe(self, group: SizeGroup, timeout_ms=None):
        browser = self.page.context.browser
        args = {
            "config": group.config,
            "webkit": browser is not None
            and browser.browser_type.name == "webkit",
        }
        if timeout_ms is None:
            return group.locator.evaluate(SIZE_OPTIONS_DOM, args)
        return group.locator.evaluate(
            SIZE_OPTIONS_DOM, args, timeout=max(1, int(timeout_ms))
        )

    def _options_from_probe(
        self,
        group: SizeGroup,
        probe,
        *,
        native_check: str = "all",
        requested_value: Optional[str] = None,
        timeout_ms: Optional[int] = None,
    ) -> Optional[list[SizeOption]]:
        """Build options from one DOM task; optionally limit native checks."""
        radios = group.locator.locator(group.option_selector)
        custom_marker = self._normalized(group.custom_size_value)
        options = []
        for item in probe:
            if not isinstance(item, dict):
                return None
            try:
                index = int(item.get("index"))
            except Exception:
                continue
            if index < 0:
                continue
            value = str(item.get("value") or "").strip()
            if not value:
                continue
            radio = radios.nth(index)
            kind = str(item.get("control_kind") or "")
            control = None
            if kind == "radio":
                control = radio
            elif kind == "label_wrap":
                control = radio.locator("xpath=ancestor::label[1]").first
            elif kind == "label_for":
                radio_id = str(item.get("radio_id") or "").strip()
                if radio_id:
                    escaped_id = radio_id.replace("\\", "\\\\").replace('"', '\\"')
                    control = self.page.locator(
                        f'label[for="{escaped_id}"]'
                    ).first
            available = bool(item.get("available"))
            verify_native = available and (
                native_check == "all"
                or (native_check == "requested" and value == requested_value)
            )
            if verify_native:
                try:
                    if radio.is_disabled(timeout=timeout_ms):
                        available = False
                except Exception:
                    available = False
            options.append(
                SizeOption(
                    value=value,
                    display_text=str(item.get("display_text") or value),
                    available=available,
                    selected=bool(item.get("selected")),
                    model=group.model,
                    custom_size=self._normalized(value) == custom_marker,
                    locator=radio,
                    control_locator=control,
                )
            )
        return options

    def _options_for(self, group: SizeGroup) -> list[SizeOption]:
        """Read every option in one DOM task; native disabled checks stay authoritative."""
        try:
            probe = self._group_options_probe(group)
        except Exception:
            return self._options_for_legacy(group)
        if not isinstance(probe, list):
            return self._options_for_legacy(group)
        options = self._options_from_probe(group, probe)
        if options is None:
            return self._options_for_legacy(group)
        return options

    def options(self) -> list[SizeOption]:
        """实时返回当前组的全部非空选项，包括不可用与 Custom Size。"""
        return self._options_for(self.require_group())

    def available_options(self) -> list[SizeOption]:
        """实时返回可见、可用的选项；保留 Custom Size 以兼容 count 语义。"""
        return [option for option in self.options() if option.available]

    def normal_available_options(self) -> list[SizeOption]:
        return [option for option in self.available_options() if not option.custom_size]

    def iter_normal_available_values(
        self,
        *,
        deadline: Optional[float] = None,
        wait_timeout_ms: int = SIZE_SELECTION_CONVERGENCE_TIMEOUT_MS,
    ):
        """Yield normal available size values lazily from one semantic probe."""
        models = self._readiness_models()
        if not models:
            return
        wait_deadline = time.monotonic() + max(0, wait_timeout_ms) / 1000
        if deadline is not None:
            wait_deadline = min(wait_deadline, deadline)
        probe = None
        while True:
            if self._deadline_exhausted(deadline):
                return
            remaining_ms = max(1, int((wait_deadline - time.monotonic()) * 1000))
            timeout_ms = remaining_ms
            if deadline is not None:
                timeout_ms = max(1, int((min(deadline, wait_deadline) - time.monotonic()) * 1000))
            try:
                probe = self._readiness_probe(timeout_ms)
            except Exception as exc:
                category = browser_failure_category(exc)
                if category:
                    raise BrowserTargetError(
                        category, f"{category}: browser target unavailable"
                    ) from exc
                probe = None
            if (
                isinstance(probe, dict)
                and isinstance(probe.get("state"), dict)
                and probe["state"].get("size_group_detected")
            ):
                break
            if time.monotonic() >= wait_deadline:
                return
            try:
                remaining = max(1, int((wait_deadline - time.monotonic()) * 1000))
                self.page.wait_for_timeout(
                    min(SIZE_SELECTION_POLL_INTERVAL_MS, remaining)
                )
            except Exception:
                return
        model_index = probe.get("model_index")
        group_index = probe.get("group_index")
        if (
            not isinstance(model_index, int)
            or not isinstance(group_index, int)
            or model_index < 0
            or model_index >= len(models)
        ):
            return
        config = models[model_index]
        group = self.page.locator(config["group_selector"]).nth(group_index)
        option_selector = str(config.get("option_selector") or "")
        seen_values: set[str] = set()
        for candidate in probe.get("candidates") or []:
            if not isinstance(candidate, dict) or candidate.get("custom"):
                continue
            value = str(candidate.get("value") or "").strip()
            if not value:
                continue
            if self._deadline_exhausted(deadline):
                return
            try:
                index = int(candidate.get("index"))
            except Exception:
                continue
            radio = group.locator(option_selector).nth(index)
            timeout_ms = None if deadline is None else max(
                1, int(max(0, (deadline - time.monotonic()) * 1000))
            )
            try:
                disabled = radio.is_disabled(timeout=timeout_ms)
            except Exception as exc:
                category = browser_failure_category(exc)
                if category:
                    raise BrowserTargetError(
                        category, f"{category}: browser target unavailable"
                    ) from exc
                continue
            if not disabled and value not in seen_values:
                seen_values.add(value)
                yield value

    @staticmethod
    def _empty_readiness(status):
        return {"size_model": None, "size_group_detected": False,
                "size_option_total": 0, "size_option_available": 0,
                "normal_size_available": 0, "custom_size_present": False,
                "custom_measurement_model": None, "selected_size": None,
                "candidate_group_count": 0, "measurement_field_count": 0,
                "size_probe_status": status}

    def _readiness_models(self):
        return [m for m in self._model_configs()
                if m.get("id") and m.get("group_selector") and m.get("option_selector")]

    def _readiness_probe(self, timeout_ms: int):
        browser = self.page.context.browser
        args = {
            "models": self._readiness_models(),
            "webkit": browser is not None and browser.browser_type.name == "webkit",
            "custom_value": self._custom_measurement_config().get("trigger_value") or DEFAULT_FREE_SIZE_MARKER,
            "custom_model": self._custom_measurement_config().get("id") or SIZE_MODEL_03,
        }
        purchase = self.purchase_area_factory()
        evaluate = getattr(purchase, "evaluate", None)
        if callable(evaluate):
            # Locator.evaluate carries a timeout; evaluate_all does not and can
            # hang indefinitely if a WebKit page target stops responding.
            return evaluate(
                "(purchase, payload) => (" + SIZE_READINESS_DOM + ")([purchase], payload)",
                args,
                timeout=max(1, int(timeout_ms)),
            )
        return purchase.evaluate_all(SIZE_READINESS_DOM, args)

    def _readiness_dom(self):
        timeout = int(getattr(
            self, "_readiness_dom_timeout_ms", SIZE_READINESS_NATIVE_TIMEOUT_MS
        ))
        return self._readiness_probe(timeout)

    def readiness_snapshot(self, deadline: Optional[float] = None) -> dict:
        """Read metadata in one DOM task, then verify native disabled semantics.

        No attributes/labels/forms are resolved through separate 50 ms RPCs.
        Current locators are still used for Playwright's native disabled check
        (including inherited ARIA and explicit roles). No node/model is cached.
        Availability remains a lower bound; selected_size covers every radio.
        """
        if self._deadline_exhausted(deadline):
            return self._empty_readiness("DEADLINE_EXHAUSTED")
        timeout_ms = SIZE_READINESS_NATIVE_TIMEOUT_MS
        if deadline is not None:
            timeout_ms = max(
                1,
                int(max(0, (deadline - time.monotonic()) * 1000)),
            )
        self._readiness_dom_timeout_ms = timeout_ms
        try:
            probe = self._readiness_dom()
        except Exception as exc:
            category = browser_failure_category(exc)
            if category:
                raise BrowserTargetError(
                    category, f"{category}: browser target unavailable"
                ) from exc
            return self._empty_readiness("DOM_READ_ERROR")
        state = probe["state"]
        errors = False
        for candidate in probe["candidates"]:
            if self._deadline_exhausted(deadline):
                state["size_probe_status"] = "DEADLINE_EXHAUSTED"
                break
            config = self._readiness_models()[probe["model_index"]]
            radio = (self.page.locator(config["group_selector"]).nth(probe["group_index"])
                     .locator(config["option_selector"]).nth(candidate["index"]))
            # One bounded native check replaces the per-attribute timeout chain;
            # it shares the existing global deadline, never receives a new one.
            timeout = SIZE_READINESS_NATIVE_TIMEOUT_MS if deadline is None else max(
                1, int(max(0, (deadline - time.monotonic()) * 1000)))
            try:
                disabled = radio.is_disabled(timeout=timeout)
            except Exception as exc:
                category = browser_failure_category(exc)
                if category:
                    raise BrowserTargetError(
                        category, f"{category}: browser target unavailable"
                    ) from exc
                errors = True
                continue
            if self._deadline_exhausted(deadline):
                state["size_probe_status"] = "DEADLINE_EXHAUSTED"
                break
            if disabled:
                continue
            state["size_option_available"] = 1
            if not candidate["custom"]:
                state["normal_size_available"] = 1
                break
        if errors and not state["normal_size_available"] and state["size_probe_status"] == "OK":
            state["size_probe_status"] = "NATIVE_PROBE_ERROR"
        return state

    def first_available_value(self, timeout_ms: int = SIZE_SELECTION_CONVERGENCE_TIMEOUT_MS) -> str:
        # Readiness and this scan are separate DOM tasks. A theme can replace
        # or temporarily disable the group between them. Wait before choosing,
        # without clicking any control or changing the requested product.
        deadline = None
        options = []
        while True:
            try:
                options = self.options()
            except SizeGroupNotFoundError:
                options = []
            normal = [option for option in options if option.available and not option.custom_size]
            for option in normal:
                if not option.selected:
                    return option.value
            if normal:
                return normal[0].value
            if deadline is None:
                # The first existing scan can itself take time under renderer
                # load; reserve the retry budget only after it proves empty.
                deadline = time.monotonic() + max(0, timeout_ms) / 1000
            if time.monotonic() >= deadline:
                break
            self.page.wait_for_timeout(min(SIZE_SELECTION_POLL_INTERVAL_MS,
                                           max(1, int((deadline-time.monotonic())*1000))))
        raise RuntimeError("No available normal size option to select "
                           f"model={options[0].model if options else 'UNKNOWN'} "
                           f"option_total={len(options)} available_count={sum(o.available for o in options)}")

    def _selection_timeout_ms(self, deadline: Optional[float] = None) -> int:
        if deadline is None:
            return SIZE_SELECTION_PROBE_TIMEOUT_MS
        return max(1, int(max(0, (deadline - time.monotonic()) * 1000)))

    def _selection_probe(self, deadline: Optional[float] = None) -> Optional[dict]:
        """Resolve the current size group and option metadata with two DOM tasks."""
        if self._deadline_exhausted(deadline):
            return None
        models = self._readiness_models()
        if not models:
            return None
        timeout_ms = self._selection_timeout_ms(deadline)
        try:
            readiness = self._readiness_probe(timeout_ms)
        except Exception as exc:
            category = browser_failure_category(exc)
            if category:
                raise BrowserTargetError(
                    category, f"{category}: browser target unavailable"
                ) from exc
            return None
        if not isinstance(readiness, dict):
            return None
        state = readiness.get("state")
        if not isinstance(state, dict):
            return None
        if not state.get("size_group_detected"):
            return {"state": state, "group": None, "options_raw": None}
        model_index = readiness.get("model_index")
        group_index = readiness.get("group_index")
        if (
            not isinstance(model_index, int)
            or not isinstance(group_index, int)
            or model_index < 0
            or model_index >= len(models)
        ):
            return None
        config = models[model_index]
        group = self.page.locator(config["group_selector"]).nth(group_index)
        size_group = SizeGroup(
            model=str(config.get("id") or ""),
            locator=group,
            option_selector=str(config.get("option_selector") or ""),
            disabled_class_tokens=tuple(
                self._normalized(token)
                for token in (config.get("disabled_class_tokens") or [])
                if self._normalized(token)
            ),
            custom_size_value=str(
                config.get("custom_size_value")
                or self._custom_measurement_config().get("trigger_value")
                or DEFAULT_FREE_SIZE_MARKER
            ),
            config=config,
        )
        timeout_ms = self._selection_timeout_ms(deadline)
        try:
            raw = self._group_options_probe(size_group, timeout_ms=timeout_ms)
        except Exception as exc:
            category = browser_failure_category(exc)
            if category:
                raise BrowserTargetError(
                    category, f"{category}: browser target unavailable"
                ) from exc
            raw = None
        return {
            "state": state,
            "group": size_group,
            "options_raw": raw,
        }

    def _empty_selection_state(self) -> dict[str, Any]:
        return {
            "model": None,
            "candidate_group_count": 0,
            "option_total": 0,
            "available_count": 0,
            "selected_current_dom": None,
            "target_option_present_current_dom": False,
            "target_option_available_current_dom": False,
            "group_present": False,
        }

    def _selection_snapshot(
        self,
        requested_value: str,
        deadline: Optional[float] = None,
    ) -> tuple[dict[str, Any], list[SizeOption]]:
        """Read selection metadata with one semantic DOM probe and one native check."""
        state = self._empty_selection_state()
        probe = self._selection_probe(deadline)
        if not isinstance(probe, dict):
            return state, []
        readiness_state = probe.get("state") or {}
        state["candidate_group_count"] = int(
            readiness_state.get("candidate_group_count") or 0
        )
        group = probe.get("group")
        if group is None:
            return state, []
        raw = probe.get("options_raw")
        options = None
        if isinstance(raw, list):
            timeout_ms = None if deadline is None else self._selection_timeout_ms(deadline)
            options = self._options_from_probe(
                group,
                raw,
                native_check="requested",
                requested_value=requested_value,
                timeout_ms=timeout_ms,
            )
        if options is None:
            try:
                options = self._options_for(group)
            except Exception:
                return state, []
        state["group_present"] = True
        state["model"] = group.model
        state["option_total"] = len(options)
        state["available_count"] = sum(
            1 for option in options if option.available
        )
        state["selected_current_dom"] = next(
            (option.value for option in options if option.selected), None
        )
        target = next(
            (option for option in options if option.value == requested_value),
            None,
        )
        state["target_option_present_current_dom"] = target is not None
        state["target_option_available_current_dom"] = bool(
            target is not None and target.available
        )
        return state, options

    def _current_selection_state(
        self, requested_value: str, deadline: Optional[float] = None
    ) -> dict[str, Any]:
        """Read selection metadata from the current DOM only.

        This helper deliberately returns aggregate state instead of exposing
        markup or locator details.  A theme may replace the complete size
        group between any two reads, so callers treat every result as a
        snapshot and re-detect on the next poll.
        """
        state, _options = self._selection_snapshot(
            requested_value, deadline=deadline
        )
        return state

    def _current_selectable_option(
        self, value: str, deadline: Optional[float] = None
    ) -> Optional[SizeOption]:
        """Return the requested option after re-parsing the current DOM."""
        try:
            _state, options = self._selection_snapshot(value, deadline=deadline)
        except Exception:
            return None
        for option in options:
            if option.value != value:
                continue
            if option.custom_size:
                raise RuntimeError(
                    "Automatic Free Custom Size selection is not allowed"
                )
            timeout_ms = None
            if deadline is not None:
                timeout_ms = max(
                    1, int(max(0, (deadline - time.monotonic()) * 1000))
                )
            if option.available and self._actionable_control(
                option.control_locator, timeout_ms=timeout_ms
            ):
                return option
            return None
        return None

    def _wait_for_current_selectable_option(
        self, value: str, timeout_ms: int
    ) -> Optional[SizeOption]:
        """Boundedly wait for a fresh, actionable requested option."""
        deadline = time.monotonic() + max(0, timeout_ms) / 1000
        while True:
            option = self._current_selectable_option(value, deadline=deadline)
            if option is not None:
                return option
            if time.monotonic() >= deadline:
                return None
            remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
            try:
                self.page.wait_for_timeout(
                    min(SIZE_SELECTION_POLL_INTERVAL_MS, remaining_ms)
                )
            except Exception:
                return None

    @staticmethod
    def _merge_selection_state(
        diagnostics: dict[str, Any], state: dict[str, Any]
    ) -> None:
        for key in (
            "model",
            "candidate_group_count",
            "option_total",
            "available_count",
            "selected_current_dom",
            "target_option_present_current_dom",
            "target_option_available_current_dom",
        ):
            diagnostics[key] = state.get(key)

    def _wait_selected_value(
        self,
        value: str,
        diagnostics: dict[str, Any],
        timeout_ms: int = SIZE_SELECTION_CONVERGENCE_TIMEOUT_MS,
    ) -> dict[str, Any]:
        """Wait until fresh DOM snapshots converge on the requested value.

        Two consecutive matching snapshots, with a short 100 ms settling
        window, prevent an old checked radio from being accepted just before
        a theme asynchronously replaces its group.  Every snapshot detects
        the group and parses its options again; no element identity is used
        as a business contract.
        """
        deadline = time.monotonic() + max(0, timeout_ms) / 1000
        started = time.monotonic()
        matching_snapshots = 0
        previous_group_present: Optional[bool] = None
        previous_option_total: Optional[int] = None
        final_state: dict[str, Any] = {}

        while True:
            state = self._current_selection_state(value, deadline=deadline)
            final_state = state
            self._merge_selection_state(diagnostics, state)

            if previous_group_present is not None and (
                previous_group_present != state["group_present"]
            ):
                diagnostics["rerender_observed"] = True
            if previous_option_total is not None and (
                previous_option_total != state["option_total"]
            ):
                diagnostics["rerender_observed"] = True
            previous_group_present = state["group_present"]
            previous_option_total = state["option_total"]

            immediate = diagnostics.get("checked_immediately_after_click")
            current = state["selected_current_dom"]
            if immediate is not None and (
                (immediate and current != value)
                or (not immediate and current == value)
            ):
                # This is a safe state-transition signal that a current DOM
                # read differs from the immediate post-click read.  It does
                # not rely on comparing element objects.
                diagnostics["rerender_observed"] = True

            elapsed_ms = int((time.monotonic() - started) * 1000)
            diagnostics["elapsed_ms"] = elapsed_ms
            if current == value:
                matching_snapshots += 1
            else:
                matching_snapshots = 0

            if (
                current == value
                and matching_snapshots >= 2
                and elapsed_ms >= min(SIZE_SELECTION_SETTLE_MS, timeout_ms)
            ):
                return final_state

            if time.monotonic() >= deadline:
                return final_state
            remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
            try:
                self.page.wait_for_timeout(
                    min(SIZE_SELECTION_POLL_INTERVAL_MS, remaining_ms)
                )
            except Exception:
                return final_state

    @staticmethod
    def _selection_failure_message(diagnostics: dict[str, Any]) -> str:
        def display(value: Any, fallback: str = "NONE") -> Any:
            return fallback if value is None or value == "" else value

        return (
            "Size selection did not converge: "
            f"requested_size={diagnostics['requested_size']} "
            f"model={display(diagnostics.get('model'), 'UNKNOWN')} "
            f"candidate_group_count={diagnostics.get('candidate_group_count', 0)} "
            f"option_total={diagnostics.get('option_total', 0)} "
            f"available_count={diagnostics.get('available_count', 0)} "
            f"selected_before={display(diagnostics.get('selected_before'))} "
            "checked_immediately_after_click="
            f"{diagnostics.get('checked_immediately_after_click')} "
            f"selected_current_dom={display(diagnostics.get('selected_current_dom'))} "
            "target_option_present_current_dom="
            f"{diagnostics.get('target_option_present_current_dom', False)} "
            "target_option_available_current_dom="
            f"{diagnostics.get('target_option_available_current_dom', False)} "
            f"elapsed_ms={diagnostics.get('elapsed_ms', 0)} "
            f"rerender_observed={diagnostics.get('rerender_observed', False)} "
            f"attempts={diagnostics.get('attempts', 0)} "
            f"action_diagnostics={json.dumps(diagnostics.get('action_diagnostics', []), separators=(',', ':'))}"
        )

    @staticmethod
    def _action_error_category(error: Exception) -> str:
        """Classify a Playwright action without exporting its DOM/URL call log."""
        try:
            message = str(error).lower()
        except Exception:
            return "ACTION_ERROR"
        for marker, category in (
            ("intercepts pointer events", "POINTER_INTERCEPTED"),
            ("outside of the viewport", "OUTSIDE_VIEWPORT"),
            ("not attached", "DETACHED"),
            ("not visible", "NOT_VISIBLE"),
            ("not stable", "NOT_STABLE"),
            ("strict mode violation", "NON_UNIQUE"),
        ):
            if marker in message:
                return category
        return "TIMEOUT" if isinstance(error, PlaywrightTimeoutError) else "ACTION_ERROR"

    @staticmethod
    def _control_diagnostic(option: SizeOption) -> dict[str, Any]:
        """Read only bounded booleans/counts; never retain ids, text or markup."""
        result: dict[str, Any] = {"metadata_status": "UNAVAILABLE"}
        try:
            result["control_count"] = option.control_locator.count()
            result["radio_count"] = option.locator.count()
            result.update(option.locator.evaluate("""radio => ({
                associated_label_count: radio.labels ? radio.labels.length : 0,
                radio_id_unique: !!radio.id && Array.from(document.querySelectorAll('[id]'))
                    .filter(element => element.id === radio.id).length === 1,
                radio_enabled: !radio.disabled
            })""", timeout=SIZE_READINESS_PROBE_TIMEOUT_MS))
            radio_id = option.locator.get_attribute("id", timeout=SIZE_READINESS_PROBE_TIMEOUT_MS) or ""
            result.update(option.control_locator.evaluate("""(control, radioId) => ({
                control_kind: control.tagName === 'LABEL' ? 'LABEL' :
                    control.tagName === 'INPUT' ? 'INPUT' : 'OTHER',
                label_association_matches: control.tagName === 'LABEL' &&
                    !!control.control && control.control.id === radioId,
                control_visible: !!(control.getClientRects().length &&
                    getComputedStyle(control).visibility !== 'hidden'),
                control_enabled: !control.disabled
            })""", radio_id, timeout=SIZE_READINESS_PROBE_TIMEOUT_MS))
            result["metadata_status"] = "COLLECTED"
        except Exception:
            pass
        return result

    def select(self, value: str) -> str:
        selection_started = time.monotonic()
        initial_state, initial_options = self._selection_snapshot(value)
        requested = next(
            (option for option in initial_options if option.value == value), None
        )
        if requested is not None and requested.custom_size:
            raise RuntimeError("Automatic Free Custom Size selection is not allowed")
        if requested is None or not requested.available:
            raise LookupError(f"Size option unavailable: {value}")
        if not self._actionable_control(requested.control_locator):
            raise RuntimeError(f"Size option has no actionable control: {value}")

        diagnostics: dict[str, Any] = {
            "requested_size": value,
            "model": initial_state.get("model") or requested.model,
            "candidate_group_count": initial_state.get("candidate_group_count", 0),
            "option_total": initial_state.get("option_total", len(initial_options)),
            "available_count": initial_state.get(
                "available_count", sum(option.available for option in initial_options)
            ),
            "selected_before": initial_state.get("selected_current_dom")
            or next(
                (option.value for option in initial_options if option.selected), None
            ),
            "checked_immediately_after_click": None,
            "selected_current_dom": initial_state.get("selected_current_dom"),
            "target_option_present_current_dom": initial_state.get(
                "target_option_present_current_dom", True
            ),
            "target_option_available_current_dom": initial_state.get(
                "target_option_available_current_dom", requested.available
            ),
            "elapsed_ms": 0,
            "rerender_observed": False,
            "attempts": 0,
            "action_diagnostics": [],
        }

        for attempt in range(1, SIZE_SELECTION_MAX_ATTEMPTS + 1):
            option = self._wait_for_current_selectable_option(
                value,
                SIZE_SELECTION_CONVERGENCE_TIMEOUT_MS,
            )
            if option is None:
                break

            diagnostics["attempts"] = attempt
            diagnostics["model"] = option.model
            action = self._control_diagnostic(option)
            action.update({"attempt": attempt, "started": True, "completed": False,
                           "error_category": None})
            diagnostics["action_diagnostics"].append(action)
            try:
                option.control_locator.click()
                action["completed"] = True
            except Exception as action_error:
                action["error_category"] = self._action_error_category(action_error)
                # A detached control is handled like any other non-converging
                # current-DOM state; the next attempt must re-detect it.
                if attempt >= SIZE_SELECTION_MAX_ATTEMPTS:
                    break
                continue

            try:
                diagnostics["checked_immediately_after_click"] = bool(
                    option.locator.is_checked()
                )
            except Exception:
                diagnostics["checked_immediately_after_click"] = None

            state = self._wait_selected_value(
                value,
                diagnostics,
                SIZE_SELECTION_CONVERGENCE_TIMEOUT_MS,
            )
            if state.get("selected_current_dom") == value:
                return value

        final_state = self._current_selection_state(value)
        self._merge_selection_state(diagnostics, final_state)
        diagnostics["elapsed_ms"] = int(
            (time.monotonic() - selection_started) * 1000
        )
        raise RuntimeError(self._selection_failure_message(diagnostics))

    def selected_value(self, *, deadline: Optional[float] = None) -> Optional[str]:
        if deadline is not None:
            if self._deadline_exhausted(deadline):
                return None
            self._readiness_dom_timeout_ms = self._selection_timeout_ms(deadline)
            try:
                probe = self._readiness_dom()
            except Exception as exc:
                category = browser_failure_category(exc)
                if category:
                    raise BrowserTargetError(
                        category, f"{category}: browser target unavailable"
                    ) from exc
                return None
            return None if self._deadline_exhausted(deadline) else probe["state"]["selected_size"]
        try:
            probe = self._readiness_probe(SIZE_SELECTION_PROBE_TIMEOUT_MS)
            state = probe.get("state") if isinstance(probe, dict) else None
            if isinstance(state, dict) and state.get("size_group_detected"):
                return state.get("selected_size")
        except Exception as exc:
            category = browser_failure_category(exc)
            if category:
                raise BrowserTargetError(
                    category, f"{category}: browser target unavailable"
                ) from exc
        for option in self.options():
            if option.selected:
                return option.value
        return None

    # --------------------------------------------------------- Custom metadata
    def measurement_fields(self) -> list[Any]:
        group = self.detect()
        if group is None:
            return []
        config = self._custom_measurement_config()
        selector = str(config.get("field_selector") or "input[type='text']")
        expected_names = {
            self._normalized(name) for name in (config.get("field_names") or [])
        }
        root = group.locator.locator("xpath=parent::*[1]")
        fields = root.locator(selector)
        matched = []
        for index in range(fields.count()):
            field = fields.nth(index)
            signature = self._normalized(
                " ".join(
                    str(field.get_attribute(name) or "")
                    for name in ("name", "id", "placeholder", "aria-label")
                )
            )
            if any(name in signature for name in expected_names):
                matched.append(field)
        return matched

    def snapshot(self) -> dict:
        """返回 failure-safe metadata，不输出 DOM/表单值。"""
        group = self.detect()
        if group is None:
            return {
                "size_model": None,
                "size_group_detected": False,
                "size_option_total": 0,
                "size_option_available": 0,
                "normal_size_available": 0,
                "custom_size_present": False,
                "custom_measurement_model": None,
                "selected_size": None,
                "candidate_group_count": self.candidate_group_count(),
                "measurement_field_count": 0,
            }
        options = self._options_for(group)
        available = [option for option in options if option.available]
        custom_present = any(option.custom_size for option in options)
        custom_model = str(
            self._custom_measurement_config().get("id") or SIZE_MODEL_03
        )
        return {
            "size_model": group.model,
            "size_group_detected": True,
            "size_option_total": len(options),
            "size_option_available": len(available),
            "normal_size_available": len(
                [option for option in available if not option.custom_size]
            ),
            "custom_size_present": custom_present,
            "custom_measurement_model": custom_model if custom_present else None,
            "selected_size": next(
                (option.value for option in options if option.selected), None
            ),
            "candidate_group_count": self.candidate_group_count(),
            "measurement_field_count": len(self.measurement_fields()),
        }

    # --------------------------------------------------------------- 等待
    def wait_for_available(self, timeout_ms: int) -> None:
        """Poll current semantic state without re-entering serial detection."""
        deadline = time.monotonic() + max(0, timeout_ms) / 1000
        while time.monotonic() < deadline:
            state = self.readiness_snapshot(deadline=deadline)
            if time.monotonic() >= deadline:
                break
            if state.get("size_option_available", 0) > 0:
                return
            time.sleep(min(0.05, max(0, deadline-time.monotonic())))
        raise PlaywrightTimeoutError("No available Size option became ready")
