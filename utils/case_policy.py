"""Stable failure-layer, criticality and retry policy for formal smoke cases."""

from __future__ import annotations

from typing import Optional

from utils.errors import sanitize_message


FAILURE_LAYERS = ("ACCESS", "TRANSPORT", "ENVIRONMENT", "TEST", "DATA", "APP", "UNKNOWN")
RETRYABLE_LAYERS = frozenset({"ACCESS", "TRANSPORT", "ENVIRONMENT"})
MAX_CASE_ATTEMPTS = 2

_P0_CASE_PREFIXES = (
    "WSMOKE-DIRECT-01", "WSMOKE-DIRECT-02", "WSMOKE-DIRECT-03",
    "WSMOKE-CART-", "WSMOKE-CHECKOUT-",
    "RSMOKE-DIRECT-", "RSMOKE-PDP-",
)


def case_criticality(case_id: str) -> str:
    """P0 path-critical, P1 normal journey, P2 extra Direct samples."""
    value = str(case_id or "")
    if value.startswith(("WSMOKE-DIRECT-P2-", "WSMOKE-DIRECT-P3-")):
        return "P2"
    if value.startswith(_P0_CASE_PREFIXES):
        return "P0"
    return "P1"


def failure_layer_for(
    category: object,
    *,
    cf_interruption: bool = False,
    exc_name: Optional[str] = None,
) -> str:
    """Map an existing classification/exception into a stable failure layer."""
    if cf_interruption:
        return "ACCESS"
    code = str(category or "").strip().upper()
    name = str(exc_name or "").strip().upper()
    if not code and not name:
        return "UNKNOWN"
    if code in {"RUNTIME_ERROR", "TIMEOUTERROR", "PLAYWRIGHTTIMEOUTERROR"} and name:
        code = name
    if code in {
        "PAGE_LOAD_FAILURE", "REQUEST_BOUNDARY_FAILURE",
        "SIGNED_REQUEST_EXPIRED", "SIGNED_REQUEST_MISSING",
        "SIGNED_REQUEST_INCOMPLETE", "SITE_ACCESS_CONFIG_FAILURE",
        "HTTP_403", "HTTP_429",
    }:
        return "ACCESS"
    if any(token in code for token in (
        "TRANSPORT", "REDIRECT_", "SIGNED_REQUEST", "CLOUDFLARE", "ACCESS",
    )):
        return "ACCESS" if "TRANSPORT" not in code else "TRANSPORT"
    if code in {
        "CART_PRECONDITION_UNVERIFIED", "FINAL_CLEANUP_UNAVAILABLE",
        "CLEANUP_FAILURE", "CLEANUP_AUDIT_WRITE_FAILED", "CLEANUP_REPORT_UNAVAILABLE",
        "FRAMEWORK_ERROR", "FRAMEWORK_FATAL", "BROWSER_LAUNCH_FAILURE",
    }:
        return "ENVIRONMENT"
    if any(token in code for token in ("CLEANUP", "PRECONDITION", "BROWSER_", "FRAMEWORK_")):
        return "ENVIRONMENT"
    if any(token in code for token in (
        "PRODUCT_NOT_SUITABLE", "SAMPLE", "CATALOG", "MULTI_CART_PRECONDITION",
        "NO_PURCHASABLE", "OUT_OF_STOCK",
    )):
        return "DATA"
    if code == "READONLY_MUTATION_VIOLATION" or any(token in code for token in (
        "ELEMENT_OBSCURED", "SELECTOR", "SCRIPT", "PAGE_ADOPTION", "BUSINESS_PAGE_ADOPTION",
    )):
        return "TEST"
    if code in {"PLAYWRIGHTTIMEOUTERROR", "TIMEOUTERROR"}:
        return "UNKNOWN"
    return "APP"


def is_retryable_layer(layer: object) -> bool:
    return str(layer or "").upper() in RETRYABLE_LAYERS


def first_failure_record(category: object, layer: object, detail: object) -> dict:
    """Sanitized first-attempt failure retained when an infra retry runs."""
    return {
        "classification": sanitize_message(str(category or "UNKNOWN")),
        "failure_layer": str(layer or "UNKNOWN"),
        "detail": sanitize_message(str(detail or "")),
    }
