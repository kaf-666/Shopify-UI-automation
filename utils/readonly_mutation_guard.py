"""Fail-closed routing guard for Readonly storefront runs.

The guard protects only cart mutation endpoints and mutation-capable HTTP
methods. Non-matching requests use Playwright ``route.fallback()`` so a route
registered earlier by the Signed Request policy remains in the chain.
"""

from __future__ import annotations

from collections import Counter
import posixpath
import re
import time
from typing import Iterable, List, Optional
from urllib.parse import unquote, urlsplit

from utils.localization_request_policy import (
    WEBREX_LOCALIZATION_REASON,
    is_verified_webrex_localization,
)
from utils.mutation_fingerprint import (
    HOST_CLASSES,
    REASONS,
    UNKNOWN,
    safe_endpoint_fingerprint,
    safe_localization_query_structure,
    sanitize_pathname,
)


CART_MUTATION_PATHS = frozenset(
    {
        "/cart",
        "/cart/add",
        "/cart/add.js",
        "/cart/change",
        "/cart/change.js",
        "/cart/update",
        "/cart/update.js",
        "/cart/clear",
        "/cart/clear.js",
    }
)
MUTATION_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# Website Smoke V1 is transactional-safe rather than readonly. These are
# the only storefront mutations its public flow is allowed to perform.
EXPECTED_TRANSACTIONAL_MUTATION_PATHS = frozenset(
    {
        "/cart",
        "/cart/add",
        "/cart/add.js",
        "/cart/change",
        "/cart/change.js",
        "/cart/update",
        "/cart/update.js",
        "/cart/clear",
        "/cart/clear.js",
    }
)
HIGH_RISK_PATH_PREFIXES = (
    "/account",
    "/accounts",
    "/customer",
    "/customers",
    "/order",
    "/orders",
    "/payment",
    "/payments",
    "/wallet",
    "/wallets",
    "/subscription",
    "/subscriptions",
    "/purchase",
    "/purchases",
    "/pay",
    "/3ds",
    "/3d-secure",
)
HIGH_RISK_CHECKOUT_MARKERS = (
    "/checkouts/",
    "/thank_you",
    "/thank-you",
    "/complete",
)
HIGH_RISK_HOST_MARKERS = (
    "checkout.shopify.com",
    "pay.shopify.com",
    "shop.app",
    "paypal.com",
    "stripe.com",
    "adyen.com",
)
NON_BUSINESS_MUTATION_PATH_PREFIXES = (
    "/.well-known/shopify/",
    "/api/collect",
    "/api/event/collect",
    "/cdn-cgi/rum",
    "/cdn-cgi/challenge-platform/",
    "/csplog/api/log/csp",
    "/xoplatform/logger/api/logger",
)
LOCALIZATION_CONTEXT_PATH = "/localization"
LOCALIZATION_CONTEXT_REASON = "FIRST_PARTY_LOCALIZATION_CONTEXT"
WATI_ADD_TO_CART_EVENT_PATH = "/apps/wati/addtocartevent"
WATI_ADD_TO_CART_EVENT_REASON = "FIRST_PARTY_WATI_ADD_TO_CART_EVENT"
_SAFE_JOURNEYS = frozenset({"direct", "search", "browse", "infrastructure"})
_SAFE_SCOPES = frozenset(
    {
        "CASE",
        "PRE_CLEAN",
        "DIRECT_JOURNEY_CLEANUP",
        "SEARCH_JOURNEY_CLEANUP",
        "BROWSE_JOURNEY_CLEANUP",
    }
)
_SAFE_CASE_ID_RE = re.compile(r"^[RW]SMOKE-[A-Z0-9-]{1,48}$")


class ReadonlyMutationGuard:
    """Block and record cart mutation requests for one BrowserContext."""

    def __init__(self) -> None:
        self._scope = {"viewport": None, "journey": None, "case_id": None}
        self._violations: List[dict] = []
        self._context = None
        self._attached = False
        self._handler = self._handle_route

    @staticmethod
    def normalize_path(url: str) -> str:
        """Return a lower-case path without query, fragment, or trailing slash."""
        try:
            path = urlsplit(str(url or "")).path or "/"
        except ValueError:
            return ""
        path = "/" + path.lstrip("/")
        path = path.lower()
        return path.rstrip("/") or "/"

    @classmethod
    def matches(cls, url: str, method: str = "GET") -> bool:
        """Return whether *method* and *url* identify a cart mutation."""
        normalized_method = str(method or "").upper()
        path = cls.normalize_path(url)
        try:
            path = unquote(path, errors="strict").replace("\\", "/")
        except UnicodeDecodeError:
            return normalized_method in MUTATION_METHODS and bool(
                re.match(r"^/(?:[a-z]{2,3}(?:-[a-z]{2})?/)?cart(?:/|$)", path))
        path = posixpath.normpath("/" + path.lstrip("/"))
        # Shopify Markets may prefix cart routes with a language/region.
        path = re.sub(r"^/[a-z]{2,3}(?:-[a-z]{2})?(?=/cart(?:/|$))", "", path)
        # Nested escapes under cart are ambiguous; block rather than guessing
        # whether a server or intermediary will decode another time.
        ambiguous_cart = path.startswith("/cart/") and "%" in path
        return normalized_method in MUTATION_METHODS and (path in CART_MUTATION_PATHS or ambiguous_cart)

    is_cart_mutation = matches

    @classmethod
    def canonical_cart_path(cls, url: str) -> Optional[str]:
        """Return an unambiguous cart path; never authorize nested escapes."""
        try:
            path = unquote(cls.normalize_path(url), errors="strict").replace("\\", "/")
        except UnicodeDecodeError:
            return None
        if "%" in path:
            return None
        path = posixpath.normpath("/" + path.lstrip("/"))
        path = re.sub(r"^/[a-z]{2,3}(?:-[a-z]{2})?(?=/cart(?:/|$))", "", path)
        return path if path in EXPECTED_TRANSACTIONAL_MUTATION_PATHS else None

    def set_scope(
        self,
        viewport: Optional[str],
        journey: Optional[str],
        case_id: Optional[str],
    ) -> None:
        """Set the safe attribution scope for subsequently intercepted requests."""
        self._scope = {
            "viewport": viewport,
            "journey": journey,
            "case_id": case_id,
        }

    def _handle_route(self, route) -> None:
        request = route.request
        method = str(getattr(request, "method", "") or "").upper()
        path = sanitize_pathname(self.normalize_path(getattr(request, "url", "")))
        if self.matches(getattr(request, "url", ""), method):
            self._violations.append(
                {
                    "method": method,
                    "path": path,
                    "case_id": self._scope.get("case_id"),
                    "journey": self._scope.get("journey"),
                    "viewport": self._scope.get("viewport"),
                }
            )
            # Record before aborting. There is deliberately no fallback on a
            # match: the request must not reach Shopify.
            route.abort()
            return

        fallback = getattr(route, "fallback", None)
        if callable(fallback):
            fallback()
            return
        # Small fakes and older Playwright adapters may not expose fallback;
        # continue is the safe final fallback when no earlier route exists.
        route.continue_()

    def attach(self, context) -> None:
        """Attach after any existing route so non-matches fall back to it."""
        if self._attached:
            return
        from utils.request_boundary import ensure_request_boundary
        ensure_request_boundary(context).register_guard(self)
        context.route("**/*", self._handler)
        self._context = context
        self._attached = True

    def detach(self) -> None:
        """Remove the handler when the context remains usable."""
        if not self._attached or self._context is None:
            return
        try:
            self._context.unroute("**/*", self._handler)
            from utils.request_boundary import ensure_request_boundary
            ensure_request_boundary(self._context).remove_guard(self)
        except Exception:
            # Context disposal is still owned by BrowserRuntime; a closed
            # context makes unroute unnecessary.
            pass
        finally:
            self._context = None
            self._attached = False

    def violations(self) -> List[dict]:
        """Return copies of safe violation records."""
        return [dict(item) for item in self._violations]

    def violation_count(self) -> int:
        return len(self._violations)

    def violations_since(self, index: int) -> List[dict]:
        """Return violations captured at or after a prior count."""
        return [dict(item) for item in self._violations[max(0, int(index)):]]

    def has_violations(self) -> bool:
        return bool(self._violations)

    def out_of_scope_violations(self) -> List[dict]:
        """Return violations not attributed to a Readonly Case scope."""
        return [item for item in self.violations() if not item.get("case_id")]

    @staticmethod
    def safe_detail(violation: dict) -> str:
        """Render only method and normalized path for user-facing diagnostics."""
        return f"blocked cart mutation: {violation.get('method', '')} {violation.get('path', '')}"


class TransactionalMutationPolicy:
    """Fail-closed mutation policy for the safe Full Smoke suite.

    Expected cart and verified first-party context mutations are allowed and
    recorded. Any first-party mutation outside that small allowlist, plus all
    checkout/payment/account mutations, is aborted before it can reach the
    storefront. Third-party telemetry POSTs are outside the storefront
    mutation boundary and are left to the existing TrafficInventory observer.
    """

    EXPECTED = "EXPECTED_MUTATION"
    KNOWN_BLOCKED_SIDE_EFFECT = "KNOWN_BLOCKED_SIDE_EFFECT"
    UNEXPECTED = "UNEXPECTED_MUTATION"
    HIGH_RISK = "HIGH_RISK_MUTATION"

    def __init__(
        self,
        first_party_hosts: Iterable[str],
        canonical_origin: Optional[str] = None,
    ) -> None:
        self.first_party_hosts = {
            str(host).strip().lower() for host in first_party_hosts if str(host).strip()
        }
        self.canonical_origin = canonical_origin
        self._scope = {"viewport": None, "journey": None, "case_id": None, "scope_name": None}
        self._events: List[dict] = []
        self._api_cleanup_events: List[dict] = []
        self._started_at = time.perf_counter()
        self._context = None
        self._attached = False
        self._handler = self._handle_route

    @staticmethod
    def _host(url: str) -> str:
        try:
            return str(urlsplit(str(url or "")).hostname or "").lower()
        except ValueError:
            return ""

    @classmethod
    def _is_high_risk(cls, path: str, host: str) -> bool:
        if any(path == prefix or path.startswith(prefix + "/") for prefix in HIGH_RISK_PATH_PREFIXES):
            return True
        risk_segments = {
            prefix.lstrip("/")
            for prefix in HIGH_RISK_PATH_PREFIXES
            if prefix.count("/") == 1
        }
        if any(segment in risk_segments for segment in path.split("/") if segment):
            return True
        if any(marker in path for marker in HIGH_RISK_CHECKOUT_MARKERS):
            return True
        return any(host == marker or host.endswith("." + marker) for marker in HIGH_RISK_HOST_MARKERS)

    @staticmethod
    def _graphql_payload_is_mutation(request) -> bool:
        """Detect a GraphQL state-changing operation without recording payloads."""
        try:
            payload = request.post_data
        except Exception:
            payload = None
        if not payload:
            try:
                payload = request.post_data_json
            except Exception:
                payload = None
        if isinstance(payload, dict):
            operation = payload.get("operationName")
            if isinstance(operation, str) and operation.strip().lower().startswith("mutation"):
                return True
            payload = payload.get("query") or payload.get("extensions") or ""
        text = str(payload or "").lower()
        # A missing body is treated as unknown/non-GraphQL by the caller. The
        # explicit token check is deliberately narrow to avoid logging values.
        return bool(text and ("mutation" in text or "operationname\\\":\\\"mutation" in text))

    def _is_localization_context(
        self, url: str, method: str, host: str, path: str, request=None
    ) -> bool:
        """Match the verified first-party localization context request only."""
        if str(method or "").upper() != "POST" or host not in self.first_party_hosts:
            return False
        try:
            parsed = urlsplit(str(url or ""))
        except ValueError:
            return False
        if path != LOCALIZATION_CONTEXT_PATH:
            return False
        if not parsed.query:
            return True
        return is_verified_webrex_localization(
            url, str(method or "").upper(), self.canonical_origin, request
        )

    def _is_known_blocked_wati_event(
        self, url: str, method: str, host: str, path: str
    ) -> bool:
        """Recognize only the exact same-origin WATI add-to-cart app proxy."""
        if (
            str(method or "").upper() != "POST"
            or host not in self.first_party_hosts
            or path != WATI_ADD_TO_CART_EVENT_PATH
        ):
            return False
        fingerprint = safe_endpoint_fingerprint(
            url,
            method,
            self.first_party_hosts,
            canonical_origin=self.canonical_origin,
        )
        return (
            fingerprint.get("host_class") == "FIRST_PARTY"
            and fingerprint.get("same_origin") is True
            and fingerprint.get("query_present") is False
        )

    def _classification_reason(
        self, url: str, method: str, host: str, path: str, category: str, request=None
    ) -> Optional[str]:
        if category == self.EXPECTED and self._is_localization_context(url, method, host, path, request):
            return WEBREX_LOCALIZATION_REASON if urlsplit(url).query else LOCALIZATION_CONTEXT_REASON
        return None

    @staticmethod
    def _frame_path_category(frame_url: object, first_party_hosts: set[str]) -> str:
        """Map a live frame URL to a fixed category without retaining its URL."""
        try:
            parsed = urlsplit(str(frame_url or ""))
            hostname = str(parsed.hostname or "").lower()
            if not hostname:
                return UNKNOWN
            path = ReadonlyMutationGuard.normalize_path(str(frame_url))
        except (TypeError, ValueError):
            return UNKNOWN
        is_first_party = hostname in first_party_hosts
        if not is_first_party:
            return "OTHER_ORIGIN"
        if path == "/":
            return "HOME_ROOT"
        if path == "/search" or path.startswith("/search/"):
            return "SEARCH"
        if path == "/cart" or path.startswith("/cart/"):
            return "CART"
        if path == "/checkout" or path.startswith("/checkout/") or path.startswith("/checkouts/"):
            return "CHECKOUT"
        if path == "/products" or path.startswith("/products/"):
            return "PRODUCT"
        if path == "/collections" or path.startswith("/collections/"):
            return "COLLECTION"
        return "OTHER_FIRST_PARTY"

    @staticmethod
    def _request_source_category(request) -> tuple[str, object]:
        try:
            navigation_method = getattr(request, "is_navigation_request", None)
            navigation_value = navigation_method() if callable(navigation_method) else UNKNOWN
            if not isinstance(navigation_value, bool):
                navigation_value = UNKNOWN
        except Exception:
            navigation_value = UNKNOWN
        if navigation_value is True:
            return "NAVIGATION", navigation_value
        try:
            resource_type = str(getattr(request, "resource_type", "") or "").lower()
        except Exception:
            resource_type = ""
        if resource_type in {"xhr", "fetch"}:
            return resource_type.upper(), navigation_value
        if resource_type == "document":
            return "DOCUMENT", navigation_value
        if resource_type in {
            "stylesheet", "image", "media", "font", "script", "texttrack",
            "manifest", "other",
        }:
            return "OTHER", navigation_value
        return UNKNOWN, navigation_value

    def _localization_query_diagnostic(
        self,
        request,
        url: str,
        method: str,
        host: str,
        path: str,
        fingerprint: dict,
        category: str,
        reason: str,
    ) -> Optional[dict]:
        """Capture safe query structure for first-party localization POSTs."""
        if (
            method != "POST"
            or host not in self.first_party_hosts
            or path != LOCALIZATION_CONTEXT_PATH
            or fingerprint.get("query_present") is not True
        ):
            return None
        try:
            parsed = urlsplit(str(url or ""))
            query_summary = safe_localization_query_structure(parsed.query)
        except (TypeError, ValueError):
            query_summary = safe_localization_query_structure(None)

        viewport = self._scope.get("viewport")
        if not isinstance(viewport, str) or viewport not in {"desktop", "mobile"}:
            viewport = UNKNOWN
        journey = self._scope.get("journey")
        if not isinstance(journey, str) or journey not in _SAFE_JOURNEYS:
            journey = UNKNOWN
        case_id = self._scope.get("case_id")
        if not isinstance(case_id, str) or not _SAFE_CASE_ID_RE.fullmatch(case_id):
            case_id = UNKNOWN
        scope_name = self._scope.get("scope_name")
        if not isinstance(scope_name, str) or scope_name not in _SAFE_SCOPES:
            scope_name = UNKNOWN

        source_category, navigation_request = self._request_source_category(request)
        frame_type = UNKNOWN
        frame_path_category = UNKNOWN
        try:
            frame = request.frame
            parent_frame = frame.parent_frame
            frame_type = "MAIN_FRAME" if parent_frame is None else "CHILD_FRAME"
            # Frame URLs are classified in memory and are never persisted.
            frame_path_category = self._frame_path_category(
                frame.url, self.first_party_hosts
            )
        except Exception:
            # Detached frames and service-worker requests are expected to make
            # frame metadata unavailable; this cannot affect routing or policy.
            pass

        same_origin = fingerprint.get("same_origin")
        if not isinstance(same_origin, bool) and same_origin != UNKNOWN:
            same_origin = UNKNOWN
        return {
            "viewport": viewport,
            "journey": journey,
            "case_id": case_id,
            "scope_name": scope_name,
            "origin_match": same_origin,
            **query_summary,
            "request_source_category": source_category,
            "frame_type": frame_type,
            "frame_path_category": frame_path_category,
            "navigation_request": navigation_request,
            "relative_elapsed_ms": max(0, int((time.perf_counter() - self._started_at) * 1000)),
            "classification": category,
            "reason": reason,
            "blocked": category != self.EXPECTED,
        }

    def _safe_reason(self, category: str, url: str, method: str, host: str, path: str, request=None) -> str:
        """Describe an existing classification with a fixed safe enum only."""
        existing = self._classification_reason(url, method, host, path, category, request)
        if existing:
            return existing
        if category == self.KNOWN_BLOCKED_SIDE_EFFECT:
            return WATI_ADD_TO_CART_EVENT_REASON
        if category == self.HIGH_RISK:
            return "HIGH_RISK_PRECEDENCE"
        if category == self.EXPECTED:
            if ReadonlyMutationGuard.canonical_cart_path(url):
                return "EXPECTED_CART_MUTATION"
            if path in EXPECTED_TRANSACTIONAL_MUTATION_PATHS or path in {"/checkout", "/checkouts"}:
                return "EXPECTED_CART_MUTATION" if path.startswith("/cart") else "EXPECTED_TRANSACTIONAL_MUTATION"
            return "EXPECTED_TRANSACTIONAL_MUTATION"
        return "PATH_NOT_ALLOWED"

    def _classify(self, url: str, method: str, request=None) -> Optional[str]:
        normalized_method = str(method or "").upper()
        if normalized_method not in MUTATION_METHODS:
            return None
        host = self._host(url)
        path = ReadonlyMutationGuard.normalize_path(url)
        if any(
            path == prefix.rstrip("/")
            or path.startswith(prefix if prefix.endswith("/") else prefix + "/")
            for prefix in NON_BUSINESS_MUTATION_PATH_PREFIXES
        ):
            return None

        # Shopify storefront and hosted Checkout GraphQL endpoints use POST
        # for read queries. Only a payload that explicitly declares a GraphQL
        # mutation enters the safety policy; its body is never persisted.
        if path.endswith("/graphql.json") or path.endswith("/graphql/persisted"):
            if request is None or not self._graphql_payload_is_mutation(request):
                return None

        first_party = host in self.first_party_hosts
        # Ignore non-storefront telemetry and app POSTs unless they target a
        # clearly high-risk payment/order host or path.
        if not first_party and not self._is_high_risk(path, host):
            return None
        if self._is_high_risk(path, host):
            return self.HIGH_RISK
        if self._is_known_blocked_wati_event(url, normalized_method, host, path):
            return self.KNOWN_BLOCKED_SIDE_EFFECT
        if (path in EXPECTED_TRANSACTIONAL_MUTATION_PATHS or path in {"/checkout", "/checkouts"}
                or ReadonlyMutationGuard.canonical_cart_path(url)):
            return self.EXPECTED
        if self._is_localization_context(url, normalized_method, host, path, request):
            return self.EXPECTED
        return self.UNEXPECTED

    def set_scope(
        self,
        viewport: Optional[str],
        journey: Optional[str],
        case_id: Optional[str],
        scope_name: Optional[str] = None,
    ) -> None:
        self._scope = {
            "viewport": viewport,
            "journey": journey,
            "case_id": case_id,
            "scope_name": scope_name,
        }

    def authorize_api_cleanup(self, url: str, method: str, *, operation_id=None, cleanup_stage=None) -> str:
        """Authorize and audit the fixed infrastructure API cleanup endpoint.

        APIRequestContext does not pass through context.route. Callers must
        obtain this decision before sending a request and disable redirects.
        Browser mutation classification and its allowlist remain unchanged.
        """
        from utils.cart_cleanup import storefront_origin

        allowed = False
        try:
            expected = storefront_origin(self.canonical_origin) + "/cart/clear.js"
            allowed = (
                self._attached and method == "POST" and url == expected
                and self._classify(url, method) == self.EXPECTED
            )
        except Exception:
            pass
        category = self.EXPECTED if allowed else self.UNEXPECTED
        fingerprint = safe_endpoint_fingerprint(
            url, method, self.first_party_hosts, canonical_origin=self.canonical_origin
        )
        # Rejected caller-controlled paths are never copied into the audit.
        fingerprint["sanitized_path"] = "/cart/clear.js" if allowed else "/{redacted}"
        reason = "API_CLEANUP_EXPECTED_MUTATION" if allowed else "PATH_NOT_ALLOWED"
        event = {
            "classification": category, **fingerprint,
            "path": fingerprint["sanitized_path"], "reason": reason,
            "classification_reason": reason, **self._scope,
            "blocked": not allowed, "recognized": allowed,
            "allowed_to_send": allowed, "gating_failure": not allowed,
        }
        record = {"authorization": "ALLOWED" if allowed else "DENIED",
                  "dispatch": "NOT_ATTEMPTED", "response": "NOT_RECEIVED",
                  "http_status": None, "viewport": self._scope.get("viewport"),
                  "operation_id": operation_id, "cleanup_stage": cleanup_stage,
                  "attempt_id": 1 + sum(r["operation_id"] == operation_id
                                        for r in self._api_cleanup_events) if operation_id else 1,
                  "event": event}
        self._api_cleanup_events.append(record)
        if not allowed:
            self._events.append(event)
        return "API_CLEANUP_EXPECTED_MUTATION" if allowed else "UNEXPECTED_MUTATION"

    def api_cleanup_attempt_id(self) -> int:
        return self._api_cleanup_events[-1]["attempt_id"]

    def record_api_cleanup_attempt(self) -> None:
        record = self._api_cleanup_events[-1]
        if record["authorization"] != "ALLOWED" or record["dispatch"] != "NOT_ATTEMPTED":
            raise RuntimeError("API_CLEANUP_POLICY_DENIED")
        record["dispatch"] = "ATTEMPTED"
        record["response"] = "OUTCOME_UNKNOWN"
        self._events.append(record["event"])

    def record_api_cleanup_response(self, status: int) -> None:
        record = self._api_cleanup_events[-1]
        if record["dispatch"] != "ATTEMPTED":
            raise RuntimeError("API_CLEANUP_POLICY_DENIED")
        record["response"] = "RESPONSE_RECEIVED"
        record["http_status"] = status if type(status) is int else None

    def api_cleanup_summary(self) -> dict:
        records = [{k: v for k, v in r.items() if k != "event"}
                   for r in getattr(self, "_api_cleanup_events", [])]
        return {
            "authorization_allowed": sum(r["authorization"] == "ALLOWED" for r in records),
            "authorization_denied": sum(r["authorization"] == "DENIED" for r in records),
            "post_invocations": sum(r["dispatch"] == "ATTEMPTED" for r in records),
            "responses_received": sum(r["response"] == "RESPONSE_RECEIVED" for r in records),
            "outcome_unknown": sum(r["response"] == "OUTCOME_UNKNOWN" for r in records),
            "records": records,
        }

    def _handle_route(self, route) -> None:
        request = route.request
        url = getattr(request, "url", "")
        method = str(getattr(request, "method", "") or "").upper()
        category = self._classify(
            url, method, request
        )
        fallback = getattr(route, "fallback", None)
        if category is None:
            if callable(fallback):
                fallback()
            else:
                route.continue_()
            return

        normalized_path = ReadonlyMutationGuard.normalize_path(url)
        host = self._host(url)
        fingerprint = safe_endpoint_fingerprint(
            url,
            method,
            self.first_party_hosts,
            canonical_origin=self.canonical_origin,
        )
        # Preserve the existing normalized path representation in results;
        # only the newly added hash uses the original query-stripped pathname.
        fingerprint["sanitized_path"] = sanitize_pathname(normalized_path)
        reason = self._safe_reason(category, url, method, host, normalized_path, request)
        event = {
            "classification": category,
            **fingerprint,
            # Keep the historical schema's path field, but persist only the
            # sanitized pathname. The raw URL/path is used above for policy
            # decisions and is never copied into the event.
            "path": fingerprint["sanitized_path"],
            "reason": reason,
            "classification_reason": reason,
            **self._scope,
            "blocked": category != self.EXPECTED,
            "recognized": category in {self.EXPECTED, self.KNOWN_BLOCKED_SIDE_EFFECT},
            "allowed_to_send": category == self.EXPECTED,
            "gating_failure": category in {self.UNEXPECTED, self.HIGH_RISK},
        }
        try:
            localization_diagnostic = self._localization_query_diagnostic(
                request,
                url,
                method,
                host,
                normalized_path,
                fingerprint,
                category,
                reason,
            )
        except Exception:
            # Diagnostics are observational only. If collection fails, the
            # original classification and routing decision still take effect.
            localization_diagnostic = None
        if localization_diagnostic is not None:
            event["localization_query_diagnostic"] = localization_diagnostic
        self._events.append(event)
        if category == self.EXPECTED:
            if callable(fallback):
                fallback()
            else:
                route.continue_()
            return
        route.abort()

    def attach(self, context) -> None:
        if self._attached:
            return
        from utils.request_boundary import ensure_request_boundary
        ensure_request_boundary(context).register_guard(self)
        context.route("**/*", self._handler)
        self._context = context
        self._attached = True

    def detach(self) -> None:
        if not self._attached or self._context is None:
            return
        try:
            self._context.unroute("**/*", self._handler)
            from utils.request_boundary import ensure_request_boundary
            ensure_request_boundary(self._context).remove_guard(self)
        except Exception:
            pass
        finally:
            self._context = None
            self._attached = False

    def events(self) -> List[dict]:
        return [dict(event) for event in self._events]

    def summary(self) -> dict:
        counts = Counter(event["classification"] for event in self._events)
        grouped = {}
        for event in self._events:
            key = (
                event.get("classification"),
                event.get("method"),
                event.get("host_class"),
                event.get("same_origin"),
                event.get("sanitized_path"),
                event.get("path_hash"),
                event.get("query_present"),
                event.get("reason"),
            )
            row = grouped.setdefault(
                key,
                {
                    "classification": event.get("classification"),
                    "method": event.get("method"),
                    "host_class": event.get("host_class", UNKNOWN),
                    "same_origin": event.get("same_origin", UNKNOWN),
                    "path": event.get("sanitized_path", "/"),
                    "sanitized_path": event.get("sanitized_path", "/"),
                    "path_hash": event.get("path_hash", UNKNOWN),
                    "query_present": event.get("query_present", UNKNOWN),
                    "reason": event.get("reason", "REDACTED"),
                    "count": 0,
                    "desktop_count": 0,
                    "mobile_count": 0,
                    "blocked_count": 0,
                    "blocked": bool(event.get("blocked")),
                    "recognized": bool(event.get("recognized")),
                    "allowed_to_send": bool(event.get("allowed_to_send")),
                    "gating_failure": bool(event.get("gating_failure")),
                    "_viewport_unknown": False,
                },
            )
            row["count"] += 1
            viewport = event.get("viewport")
            if viewport == "desktop":
                row["desktop_count"] += 1
            elif viewport == "mobile":
                row["mobile_count"] += 1
            else:
                row["_viewport_unknown"] = True
            row["blocked_count"] += int(bool(event.get("blocked")))

        paths = []
        for key in sorted(grouped, key=lambda value: tuple(str(item) for item in value)):
            row = grouped[key]
            if row.pop("_viewport_unknown"):
                row["desktop_count"] = UNKNOWN
                row["mobile_count"] = UNKNOWN
            paths.append(row)
        unexpected = counts[self.UNEXPECTED]
        high_risk = counts[self.HIGH_RISK]
        result = {
            "mode": "TRANSACTIONAL_SAFE",
            "status": "PASS" if unexpected == 0 and high_risk == 0 else "FAIL",
            "expected_mutation": counts[self.EXPECTED],
            "known_blocked_side_effect": counts[self.KNOWN_BLOCKED_SIDE_EFFECT],
            "unexpected_mutation": unexpected,
            "high_risk_mutation": high_risk,
            "blocked_mutation": sum(1 for event in self._events if event["blocked"]),
            "by_path": paths,
            "api_cleanup": self.api_cleanup_summary(),
        }
        diagnostics = [
            dict(event["localization_query_diagnostic"])
            for event in self._events
            if isinstance(event.get("localization_query_diagnostic"), dict)
        ]
        if diagnostics:
            result["localization_query_diagnostics"] = diagnostics
        return result


def missing_transactional_mutation_summary() -> dict:
    """Represent unavailable audit evidence without inventing mutation events."""
    return {"mode": "TRANSACTIONAL_SAFE", "status": "FAIL", "audit_status": "MISSING",
            "expected_mutation": 0, "known_blocked_side_effect": 0,
            "unexpected_mutation": 0, "high_risk_mutation": 0,
            "blocked_mutation": 0, "by_path": []}


def merge_transactional_mutation_summaries(summaries: Iterable[dict]) -> dict:
    """Aggregate per-viewport policy summaries without exposing request data."""

    items = [summary for summary in summaries if isinstance(summary, dict)]
    audit_missing = any(summary.get("audit_status") == "MISSING" for summary in items)
    by_fingerprint = {}
    expected = known_blocked = unexpected = high_risk = blocked = 0
    localization_diagnostics = []
    for summary in items:
        expected += int(summary.get("expected_mutation", 0) or 0)
        known_blocked += int(summary.get("known_blocked_side_effect", 0) or 0)
        unexpected += int(summary.get("unexpected_mutation", 0) or 0)
        high_risk += int(summary.get("high_risk_mutation", 0) or 0)
        blocked += int(summary.get("blocked_mutation", 0) or 0)
        diagnostics = summary.get("localization_query_diagnostics")
        if isinstance(diagnostics, list):
            localization_diagnostics.extend(
                dict(item) for item in diagnostics if isinstance(item, dict)
            )
        for row in summary.get("by_path", []) or []:
            if not isinstance(row, dict):
                continue
            legacy_path = row.get("sanitized_path", row.get("path", "/"))
            safe_fallback = safe_endpoint_fingerprint(
                legacy_path,
                row.get("method", ""),
                (),
            )
            if "query_present" not in row:
                # Historical by_path rows contain only a query-stripped path;
                # they cannot prove whether a query was present.
                safe_fallback["query_present"] = UNKNOWN
            host_class = row.get("host_class")
            if host_class not in HOST_CLASSES:
                host_class = safe_fallback["host_class"]
            same_origin = row.get("same_origin", safe_fallback["same_origin"])
            if not isinstance(same_origin, bool) and same_origin != UNKNOWN:
                same_origin = UNKNOWN
            query_present = row.get("query_present", safe_fallback["query_present"])
            if not isinstance(query_present, bool) and query_present != UNKNOWN:
                query_present = UNKNOWN
            method = str(row.get("method") or "").upper()
            if method not in MUTATION_METHODS:
                method = safe_fallback["method"]
            classification = str(row.get("classification") or "")
            if classification not in {
                TransactionalMutationPolicy.EXPECTED,
                TransactionalMutationPolicy.KNOWN_BLOCKED_SIDE_EFFECT,
                TransactionalMutationPolicy.UNEXPECTED,
                TransactionalMutationPolicy.HIGH_RISK,
            }:
                classification = UNKNOWN
            path = sanitize_pathname(legacy_path)
            path_hash = str(row.get("path_hash") or "")
            if not re.fullmatch(r"[0-9a-f]{12}", path_hash):
                path_hash = safe_fallback["path_hash"]
            reason = row.get("reason") or row.get("classification_reason")
            if reason not in REASONS:
                reason = "REDACTED"
            key = (
                classification,
                method,
                host_class,
                same_origin,
                path,
                path_hash,
                query_present,
                reason,
            )
            count = int(row.get("count", 0) or 0)
            grouped = by_fingerprint.setdefault(
                key,
                {
                    "classification": key[0],
                    "method": key[1],
                    "host_class": key[2],
                    "same_origin": key[3],
                    "path": key[4],
                    "sanitized_path": key[4],
                    "path_hash": key[5],
                    "query_present": key[6],
                    "reason": key[7],
                    "count": 0,
                    "desktop_count": 0,
                    "mobile_count": 0,
                    "blocked_count": 0,
                    "blocked": key[0] != TransactionalMutationPolicy.EXPECTED,
                    "recognized": key[0]
                    in {
                        TransactionalMutationPolicy.EXPECTED,
                        TransactionalMutationPolicy.KNOWN_BLOCKED_SIDE_EFFECT,
                    },
                    "allowed_to_send": key[0] == TransactionalMutationPolicy.EXPECTED,
                    "gating_failure": key[0]
                    in {
                        TransactionalMutationPolicy.UNEXPECTED,
                        TransactionalMutationPolicy.HIGH_RISK,
                    },
                    "_viewport_unknown": False,
                },
            )
            grouped["count"] += count
            for viewport in ("desktop", "mobile"):
                value = row.get(f"{viewport}_count", UNKNOWN)
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                    grouped[f"{viewport}_count"] += value
                else:
                    grouped["_viewport_unknown"] = True
            blocked_count = row.get("blocked_count")
            if isinstance(blocked_count, int) and not isinstance(blocked_count, bool) and blocked_count >= 0:
                grouped["blocked_count"] += blocked_count
            else:
                grouped["blocked_count"] += count if key[0] != TransactionalMutationPolicy.EXPECTED else 0

    paths = []
    for key in sorted(by_fingerprint, key=lambda value: tuple(str(item) for item in value)):
        row = by_fingerprint[key]
        if row.pop("_viewport_unknown"):
            row["desktop_count"] = UNKNOWN
            row["mobile_count"] = UNKNOWN
        paths.append(row)
    result = {
        "mode": "TRANSACTIONAL_SAFE",
        "status": "PASS" if unexpected == 0 and high_risk == 0 and not audit_missing else "FAIL",
        "expected_mutation": expected,
        "known_blocked_side_effect": known_blocked,
        "unexpected_mutation": unexpected,
        "high_risk_mutation": high_risk,
        "blocked_mutation": blocked,
        "by_path": paths,
        "api_cleanup": {
            **{key: sum(item.get("api_cleanup", {}).get(key, 0) for item in items)
               for key in ("authorization_allowed", "authorization_denied", "post_invocations",
                           "responses_received", "outcome_unknown")},
            "records": [record for item in items
                        for record in item.get("api_cleanup", {}).get("records", [])],
        },
    }
    if audit_missing:
        result["audit_status"] = "MISSING"
    if localization_diagnostics:
        result["localization_query_diagnostics"] = localization_diagnostics
    return result
