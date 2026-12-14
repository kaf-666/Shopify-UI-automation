"""Offline tests for the fail-closed Readonly mutation guard."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from utils.mutation_fingerprint import format_mutation_fingerprint_report
from utils.readonly_mutation_guard import (
    LOCALIZATION_CONTEXT_REASON,
    WATI_ADD_TO_CART_EVENT_REASON,
    WATI_ADD_TO_CART_EVENT_PATH,
    ReadonlyMutationGuard,
    TransactionalMutationPolicy,
    merge_transactional_mutation_summaries,
)


class _FakeRoute:
    def __init__(self, url: str, method: str, post_data=None) -> None:
        self.request = SimpleNamespace(url=url, method=method, post_data=post_data)
        self.calls: list[str] = []

    def abort(self) -> None:
        self.calls.append("abort")

    def fallback(self) -> None:
        self.calls.append("fallback")

    def continue_(self) -> None:
        self.calls.append("continue")


class _FakeContext:
    def __init__(self) -> None:
        self.route_calls = []
        self.unroute_calls = []
        self.handler = None

    def route(self, pattern, handler) -> None:
        self.route_calls.append((pattern, handler))
        self.handler = handler

    def unroute(self, pattern, handler) -> None:
        self.unroute_calls.append((pattern, handler))


@pytest.mark.parametrize(
    "url",
    [
        "https://mondressy.com/cart/add",
        "https://mondressy.com/cart/add.js",
        "https://mondressy.com/cart/add.js?id=123",
        "/cart/change.js",
        "/cart/update",
        "/cart/clear.js?x=1",
        "https://MONDRESSY.COM/CART/ADD.JS/?x=1",
        "/cart",
        "/en-us/cart/add.js",
        "/fr/cart/change",
        "/cart/%61dd.js",
        "/en-us/cart%2Fadd.js",
        "/cart/add%252ejs",
        "/fr//cart/./change",
    ],
)
def test_cart_mutation_urls_match(url: str) -> None:
    assert ReadonlyMutationGuard.matches(url, "POST")


@pytest.mark.parametrize(
    "url",
    [
        "/cart.js",
        "/products/test",
        "/search",
        "/collections/all",
        "/products/cart-add-style-dress",
        "https://www.google-analytics.com/collect",
    ],
)
def test_non_cart_urls_do_not_match(url: str) -> None:
    assert not ReadonlyMutationGuard.matches(url, "POST")


def test_get_cart_endpoint_is_not_treated_as_mutation() -> None:
    assert not ReadonlyMutationGuard.matches("/cart/add.js", "GET")
    assert not ReadonlyMutationGuard.matches("/cart/clear", "OPTIONS")


def test_ambiguous_cart_path_is_blocked_without_exposing_path_data() -> None:
    guard = ReadonlyMutationGuard()
    route = _FakeRoute("https://mondressy.com/cart/customer@example.com%252Fsecret", "POST")
    guard._handle_route(route)
    assert route.calls == ["abort"]
    assert "customer@example.com" not in str(guard.violations())
    assert "secret" not in str(guard.violations())


def test_full_policy_recognizes_unambiguous_locale_cart_paths_only_for_first_party() -> None:
    policy = TransactionalMutationPolicy(["mondressy.com"])
    assert policy._classify("https://mondressy.com/fr/cart/add.js", "POST") == policy.EXPECTED
    assert policy._classify("https://mondressy.com/en-us/cart/%61dd.js", "POST") == policy.EXPECTED
    assert policy._classify("https://mondressy.com/cart/add%252ejs", "POST") == policy.UNEXPECTED
    assert policy._classify("https://other.example/fr/cart/add.js", "POST") is None


def test_guard_blocks_match_and_falls_back_non_match() -> None:
    context = _FakeContext()
    guard = ReadonlyMutationGuard()
    guard.attach(context)
    guard.set_scope("desktop", "browse", "RSMOKE-PDP-02")

    blocked = _FakeRoute("https://mondressy.com/cart/add.js?id=123", "post")
    context.handler(blocked)
    assert blocked.calls == ["abort"]
    assert guard.violations() == [
        {
            "method": "POST",
            "path": "/cart/add.js",
            "case_id": "RSMOKE-PDP-02",
            "journey": "browse",
            "viewport": "desktop",
        }
    ]

    normal = _FakeRoute("https://mondressy.com/analytics/collect", "POST")
    context.handler(normal)
    assert normal.calls == ["fallback"]
    assert guard.violation_count() == 1

    guard.detach()
    assert len(context.route_calls) == 2  # terminal boundary plus policy
    assert len(context.unroute_calls) == 1


def test_guard_records_safe_path_without_query_or_credentials() -> None:
    guard = ReadonlyMutationGuard()
    guard.set_scope("mobile", "search", "RSMOKE-SEARCH-02")
    route = _FakeRoute(
        "https://user:secret@mondressy.com/cart/update.js?token=secret",
        "PATCH",
    )

    guard._handle_route(route)

    violation = guard.violations()[0]
    assert violation["path"] == "/cart/update.js"
    assert "secret" not in str(violation)
    assert ReadonlyMutationGuard.safe_detail(violation) == "blocked cart mutation: PATCH /cart/update.js"


def test_transactional_policy_allows_expected_cart_mutations() -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(("mondressy.com", "www.mondressy.com"))
    policy.attach(context)
    policy.set_scope("desktop", "browse", "WSMOKE-CART-01", "CASE")

    route = _FakeRoute("https://www.mondressy.com/cart/add.js?token=redacted", "POST")
    context.handler(route)

    assert route.calls == ["fallback"]
    assert policy.events()[0]["classification"] == policy.EXPECTED
    assert policy.events()[0]["blocked"] is False
    summary = policy.summary()
    assert summary["status"] == "PASS"
    assert summary["expected_mutation"] == 1
    assert summary["unexpected_mutation"] == 0
    assert summary["high_risk_mutation"] == 0


@pytest.mark.parametrize(
    "host",
    ["mondressy.com", "www.mondressy.com", "lavetir.com", "www.lavetir.com"],
)
def test_transactional_policy_allows_first_party_localization_context(host: str) -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(
        ("mondressy.com", "www.mondressy.com", "lavetir.com", "www.lavetir.com")
    )
    policy.attach(context)

    route = _FakeRoute(f"https://{host}/localization", "POST")
    context.handler(route)

    assert route.calls == ["fallback"]
    assert policy.events()[0]["classification"] == policy.EXPECTED
    assert policy.events()[0]["classification_reason"] == LOCALIZATION_CONTEXT_REASON
    assert policy.events()[0]["blocked"] is False
    summary = policy.summary()
    assert summary["mode"] == "TRANSACTIONAL_SAFE"
    assert summary["status"] == "PASS"
    assert summary["expected_mutation"] == 1
    assert summary["unexpected_mutation"] == 0
    assert summary["high_risk_mutation"] == 0
    assert summary["blocked_mutation"] == 0
    row = summary["by_path"][0]
    assert row["classification"] == "EXPECTED_MUTATION"
    assert row["method"] == "POST"
    assert row["path"] == "/localization"
    assert row["host_class"] == "FIRST_PARTY"
    assert row["same_origin"] == "UNKNOWN"
    assert row["query_present"] is False
    assert row["reason"] == LOCALIZATION_CONTEXT_REASON
    assert row["count"] == 1
    assert row["blocked_count"] == 0


@pytest.mark.parametrize(
    "url",
    [
        "https://mondressy.com/localization/unsafe",
        "https://mondressy.com/localization/foo",
        "https://mondressy.com/unknown-write",
        "https://mondressy.com/localization?country=US",
    ],
)
def test_transactional_policy_blocks_localization_lookalikes_and_query_variants(url: str) -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(("mondressy.com", "www.mondressy.com"))
    policy.attach(context)

    route = _FakeRoute(url, "POST")
    context.handler(route)

    assert route.calls == ["abort"]
    assert policy.events()[0]["classification"] == policy.UNEXPECTED
    assert policy.events()[0]["blocked"] is True
    assert policy.summary()["status"] == "FAIL"


def _attach_request_diagnostic_metadata(
    route: _FakeRoute,
    *,
    resource_type="fetch",
    navigation=False,
    frame_url="https://www.mondressy.com/products/example",
    frame_available=True,
    child_frame=False,
) -> None:
    route.request.resource_type = resource_type
    route.request.is_navigation_request = lambda: navigation
    if not frame_available:
        class _UnavailableFrameRequest(SimpleNamespace):
            @property
            def frame(self):
                raise RuntimeError("synthetic frame secret")

        route.request = _UnavailableFrameRequest(
            url=route.request.url,
            method=route.request.method,
            resource_type=resource_type,
            is_navigation_request=lambda: navigation,
        )
        return
    frame = SimpleNamespace(url=frame_url, parent_frame=object() if child_frame else None)
    route.request.frame = frame


def test_localization_query_diagnostic_keeps_no_query_allow_and_query_block_contract() -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(
        ("mondressy.com", "www.mondressy.com"),
        canonical_origin="https://www.mondressy.com",
    )
    policy.attach(context)

    no_query = _FakeRoute("https://www.mondressy.com/localization", "POST")
    context.handler(no_query)
    assert no_query.calls == ["fallback"]
    assert policy.summary()["expected_mutation"] == 1
    assert policy.summary().get("localization_query_diagnostics") is None

    policy.set_scope("mobile", "browse", "WSMOKE-PDP-02", "CASE")
    with_query = _FakeRoute(
        "https://www.mondressy.com/localization?country_code=US&locale_code=en",
        "POST",
    )
    _attach_request_diagnostic_metadata(with_query, navigation=True)
    context.handler(with_query)

    event = policy.events()[-1]
    summary = policy.summary()
    diagnostic = summary["localization_query_diagnostics"][0]
    assert with_query.calls == ["abort"]
    assert event["classification"] == policy.UNEXPECTED
    assert event["reason"] == "PATH_NOT_ALLOWED"
    assert event["blocked"] is True
    assert event["allowed_to_send"] is False
    assert summary["status"] == "FAIL"
    assert summary["unexpected_mutation"] == 1
    assert diagnostic["viewport"] == "mobile"
    assert diagnostic["journey"] == "browse"
    assert diagnostic["case_id"] == "WSMOKE-PDP-02"
    assert diagnostic["scope_name"] == "CASE"
    assert diagnostic["origin_match"] is True
    assert diagnostic["query_parameter_count"] == 2
    assert diagnostic["recognized_query_key_names"] == ["country_code", "locale_code"]
    assert diagnostic["unknown_query_key_count"] == 0
    assert diagnostic["duplicate_query_key_present"] is False
    assert diagnostic["empty_query_key_present"] is False
    assert diagnostic["request_source_category"] == "NAVIGATION"
    assert diagnostic["frame_type"] == "MAIN_FRAME"
    assert diagnostic["frame_path_category"] == "PRODUCT"
    assert diagnostic["navigation_request"] is True
    assert diagnostic["relative_elapsed_ms"] >= 0
    assert diagnostic["classification"] == policy.UNEXPECTED
    assert diagnostic["reason"] == "PATH_NOT_ALLOWED"
    assert diagnostic["blocked"] is True


def test_localization_query_diagnostic_redacts_unknown_keys_values_and_credentials() -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(
        ("mondressy.com",), canonical_origin="https://mondressy.com"
    )
    policy.attach(context)
    policy.set_scope("desktop", "search", "WSMOKE-SEARCH-01", "CASE")
    route = _FakeRoute(
        "https://mondressy.com/localization?country=US"
        "&synthetic-private-email%40example.test=private@example.test"
        "&secret_token=synthetic-signature-secret"
        "&Authorization=Bearer-synthetic-token",
        "POST",
    )
    route.request.headers = {
        "cookie": "synthetic-cookie-secret",
        "Authorization": "synthetic-authorization-secret",
        "Signature": "synthetic-signature-secret",
        "Referer": "https://mondressy.com/private?token=referer-secret",
    }
    route.request.post_data = "synthetic-body-secret"
    _attach_request_diagnostic_metadata(route)

    context.handler(route)

    diagnostic = policy.summary()["localization_query_diagnostics"][0]
    serialized = json.dumps(
        {"events": policy.events(), "mutation_summary": policy.summary()},
        sort_keys=True,
    ) + "\n" + "\n".join(format_mutation_fingerprint_report(policy.summary()))
    assert route.calls == ["abort"]
    assert diagnostic["recognized_query_key_names"] == ["country"]
    assert diagnostic["query_parameter_count"] == 4
    assert diagnostic["unknown_query_key_count"] == 3
    assert diagnostic["origin_match"] is True
    for sensitive in (
        "US",
        "private@example.test",
        "synthetic-private-email",
        "secret_token",
        "synthetic-signature-secret",
        "Authorization",
        "Bearer-synthetic-token",
        "synthetic-cookie-secret",
        "synthetic-authorization-secret",
        "private?token=referer-secret",
        "synthetic-body-secret",
        "https://mondressy.com",
    ):
        assert sensitive not in serialized


@pytest.mark.parametrize(
    ("query", "expected_count", "expected_unknown", "duplicate", "empty"),
    [
        ("locale=en&%6cocale=fr&=x&bad=%ZZ", 4, 1, True, True),
        ("country=US&country=CA", 2, 0, True, False),
        ("&&", 3, 0, True, True),
        ("", 0, 0, False, False),
    ],
)
def test_localization_query_key_parser_counts_duplicate_empty_and_invalid_safely(
    query, expected_count, expected_unknown, duplicate, empty
) -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(("mondressy.com",))
    policy.attach(context)
    url = "https://mondressy.com/localization" + ("?" + query if query else "")
    route = _FakeRoute(url, "POST")

    context.handler(route)

    assert route.calls == (["abort"] if query else ["fallback"])
    summary = policy.summary()
    assert summary["unexpected_mutation"] == (1 if query else 0)
    diagnostic = summary.get("localization_query_diagnostics", [{}])[0]
    if query:
        assert diagnostic["query_parameter_count"] == expected_count
        assert diagnostic["unknown_query_key_count"] == expected_unknown
        assert diagnostic["duplicate_query_key_present"] is duplicate
        assert diagnostic["empty_query_key_present"] is empty
        assert "%ZZ" not in str(diagnostic)
        assert "bad" not in str(diagnostic)


def test_localization_query_diagnostic_attributes_scope_and_safe_frame_categories() -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(
        ("mondressy.com",), canonical_origin="https://shop.other.test"
    )
    policy.attach(context)
    policy.set_scope("desktop", "direct", "WSMOKE-DIRECT-01", "CASE")
    route = _FakeRoute(
        "https://mondressy.com/localization?market=US", "POST"
    )
    _attach_request_diagnostic_metadata(
        route,
        resource_type="xhr",
        frame_url="https://mondressy.com/private/customer@example.test?secret=x",
        child_frame=True,
    )

    context.handler(route)

    diagnostic = policy.summary()["localization_query_diagnostics"][0]
    assert diagnostic["viewport"] == "desktop"
    assert diagnostic["journey"] == "direct"
    assert diagnostic["case_id"] == "WSMOKE-DIRECT-01"
    assert diagnostic["scope_name"] == "CASE"
    assert diagnostic["origin_match"] is False
    assert diagnostic["request_source_category"] == "XHR"
    assert diagnostic["navigation_request"] is False
    assert diagnostic["frame_type"] == "CHILD_FRAME"
    assert diagnostic["frame_path_category"] == "OTHER_FIRST_PARTY"
    assert "customer@example.test" not in str(diagnostic)
    assert "secret=x" not in str(diagnostic)


def test_localization_query_frame_read_failure_does_not_change_guard_or_leak_error() -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(("mondressy.com",))
    policy.attach(context)
    route = _FakeRoute(
        "https://mondressy.com/localization?locale=en", "POST"
    )
    _attach_request_diagnostic_metadata(route, frame_available=False)

    context.handler(route)

    diagnostic = policy.summary()["localization_query_diagnostics"][0]
    assert route.calls == ["abort"]
    assert diagnostic["frame_type"] == "UNKNOWN"
    assert diagnostic["frame_path_category"] == "UNKNOWN"
    assert diagnostic["request_source_category"] == "FETCH"
    assert diagnostic["navigation_request"] is False
    assert diagnostic["classification"] == policy.UNEXPECTED
    assert diagnostic["blocked"] is True
    assert "synthetic frame secret" not in str(policy.summary())


def test_empty_query_marker_keeps_existing_policy_decision_and_is_structurally_safe() -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(("mondressy.com",))
    policy.attach(context)
    route = _FakeRoute("https://mondressy.com/localization?", "POST")

    context.handler(route)

    assert route.calls == ["fallback"]
    assert policy.events()[0]["classification"] == policy.EXPECTED
    diagnostic = policy.summary()["localization_query_diagnostics"][0]
    assert diagnostic["query_parameter_count"] == 0
    assert diagnostic["classification"] == policy.EXPECTED
    assert diagnostic["blocked"] is False


def test_merged_localization_diagnostics_keep_viewport_case_without_changing_gate_counts() -> None:
    summaries = []
    for viewport, journey, case_id in (
        ("desktop", "direct", "WSMOKE-DIRECT-01"),
        ("mobile", "browse", "WSMOKE-PDP-02"),
    ):
        context = _FakeContext()
        policy = TransactionalMutationPolicy(("mondressy.com",))
        policy.attach(context)
        policy.set_scope(viewport, journey, case_id, "CASE")
        context.handler(
            _FakeRoute("https://mondressy.com/localization?locale=en", "POST")
        )
        summaries.append(policy.summary())

    merged = merge_transactional_mutation_summaries(summaries)
    diagnostics = merged["localization_query_diagnostics"]
    assert merged["status"] == "FAIL"
    assert merged["unexpected_mutation"] == 2
    assert merged["blocked_mutation"] == 2
    assert {(row["viewport"], row["journey"], row["case_id"]) for row in diagnostics} == {
        ("desktop", "direct", "WSMOKE-DIRECT-01"),
        ("mobile", "browse", "WSMOKE-PDP-02"),
    }
    from scripts.validate_result_schema import _validate_mutation_summary

    assert _validate_mutation_summary(merged)


def test_transactional_policy_localization_normalization_keeps_trailing_slash_safe() -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(("mondressy.com", "www.mondressy.com"))
    policy.attach(context)

    route = _FakeRoute("https://MONDRESSY.COM/LOCALIZATION/", "POST")
    context.handler(route)

    assert route.calls == ["fallback"]
    assert policy.events()[0]["path"] == "/localization"
    assert policy.events()[0]["classification_reason"] == LOCALIZATION_CONTEXT_REASON


def test_transactional_policy_does_not_treat_get_or_third_party_localization_as_expected() -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(("mondressy.com", "www.mondressy.com"))
    policy.attach(context)

    get_route = _FakeRoute("https://mondressy.com/localization", "GET")
    third_party_route = _FakeRoute("https://third-party.example/localization", "POST")
    context.handler(get_route)
    context.handler(third_party_route)

    assert get_route.calls == ["fallback"]
    assert third_party_route.calls == ["fallback"]
    assert policy.events() == []


def test_transactional_policy_high_risk_host_precedes_localization_context_rule() -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(("paypal.com",))
    policy.attach(context)

    route = _FakeRoute("https://paypal.com/localization", "POST")
    context.handler(route)

    assert route.calls == ["abort"]
    assert policy.events()[0]["classification"] == policy.HIGH_RISK
    assert policy.summary()["high_risk_mutation"] == 1


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.mondressy.com/wishlist/add", "UNEXPECTED_MUTATION"),
        ("https://www.mondressy.com/account/login", "HIGH_RISK_MUTATION"),
        ("https://www.mondressy.com/checkouts/token/payment", "HIGH_RISK_MUTATION"),
        ("https://paypal.com/checkout", "HIGH_RISK_MUTATION"),
    ],
)
def test_transactional_policy_aborts_unexpected_and_high_risk_mutations(url: str, expected: str) -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(("mondressy.com", "www.mondressy.com"))
    policy.attach(context)
    policy.set_scope("mobile", "browse", "WSMOKE-CHECKOUT-01", "CASE")

    route = _FakeRoute(url, "POST")
    context.handler(route)

    assert route.calls == ["abort"]
    assert policy.events()[0]["classification"] == expected
    assert policy.events()[0]["blocked"] is True
    assert policy.summary()["status"] == "FAIL"


def test_transactional_policy_ignores_third_party_telemetry() -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(("www.mondressy.com",))
    policy.attach(context)

    route = _FakeRoute("https://www.google-analytics.com/collect", "POST")
    context.handler(route)

    assert route.calls == ["fallback"]
    assert policy.events() == []
    assert policy.summary()["status"] == "PASS"


def test_transactional_policy_ignores_paypal_csp_report() -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(("www.mondressy.com",))
    policy.attach(context)

    route = _FakeRoute("https://www.paypal.com/csplog/api/log/csp", "POST")
    context.handler(route)

    assert route.calls == ["fallback"]
    assert policy.events() == []
    assert policy.summary()["status"] == "PASS"


@pytest.mark.parametrize(
    "path",
    [
        "/.well-known/shopify/monorail/unstable/produce_batch",
        "/.well-known/shopify/fec/produce",
        "/api/collect",
        "/api/event/collect",
        "/cdn-cgi/rum",
        "/cdn-cgi/challenge-platform/h/b/jsd/oneshot/9bc446e81c12/0.8220438071834393:1797089718:opaque/0123456789abcdef",
    ],
)
def test_transactional_policy_ignores_first_party_platform_telemetry(path: str) -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(("www.mondressy.com",))
    policy.attach(context)
    route = _FakeRoute(f"https://www.mondressy.com{path}", "POST")
    context.handler(route)

    assert route.calls == ["fallback"]
    assert policy.events() == []


def test_transactional_policy_treats_checkout_entry_and_read_graphql_as_safe_scope() -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(("www.mondressy.com",))
    policy.attach(context)

    checkout_entry = _FakeRoute("https://www.mondressy.com/checkouts", "POST")
    context.handler(checkout_entry)
    graphql_read = _FakeRoute(
        "https://www.mondressy.com/api/2026-01/graphql.json",
        "POST",
        '{"query":"query CartPreview { cart { id } }"}',
    )
    context.handler(graphql_read)

    assert checkout_entry.calls == ["fallback"]
    assert graphql_read.calls == ["fallback"]
    assert policy.summary()["expected_mutation"] == 1
    assert policy.summary()["status"] == "PASS"


def test_transactional_policy_blocks_post_to_existing_checkout_session() -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(("www.mondressy.com",))
    policy.attach(context)
    route = _FakeRoute("https://www.mondressy.com/checkouts/session-token", "POST")
    context.handler(route)

    assert route.calls == ["abort"]
    assert policy.summary()["high_risk_mutation"] == 1


def test_transactional_policy_blocks_graphql_state_change() -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(("www.mondressy.com",))
    policy.attach(context)
    route = _FakeRoute(
        "https://www.mondressy.com/api/2026-01/graphql.json",
        "POST",
        '{"query":"mutation SubmitOrder { submitOrder { id } }"}',
    )
    context.handler(route)

    assert route.calls == ["abort"]
    assert policy.summary()["unexpected_mutation"] == 1
    assert policy.summary()["high_risk_mutation"] == 0
    assert policy.summary()["status"] == "FAIL"


def test_mutation_observability_keeps_policy_semantics_and_sanitizes_unknown_endpoint() -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(
        ("mondressy.com", "www.mondressy.com"),
        canonical_origin="https://mondressy.com",
    )
    policy.attach(context)

    for viewport in ("desktop", "mobile"):
        policy.set_scope(viewport, "browse", "WSMOKE-SEARCH-04", "CASE")
        for path, expected, has_query in (
            ("/cart/add.js", "EXPECTED_MUTATION", True),
            ("/cart/change.js", "EXPECTED_MUTATION", False),
            ("/localization", "EXPECTED_MUTATION", False),
            ("/apps/example/action/123456789012", "UNEXPECTED_MUTATION", True),
            (
                "/apps/example/profile/customer@example.test/"
                "123e4567-e89b-12d3-a456-426614174000/123456789012",
                "UNEXPECTED_MUTATION",
                True,
            ),
            ("/customer/998877665544", "HIGH_RISK_MUTATION", True),
            ("/checkouts/session-token/payment", "HIGH_RISK_MUTATION", True),
        ):
            query = "?token=synthetic-query-secret&customer=private@example.test" if has_query else ""
            route = _FakeRoute(
                "https://mondressy.com"
                + path
                + query,
                "POST",
            )
            route.request.headers = {
                "cookie": "synthetic-cookie-secret",
                "Authorization": "synthetic-authorization-secret",
                "Signature": "synthetic-signature-secret",
            }
            route.request.post_data = "synthetic-body-secret"
            context.handler(route)
            event = policy.events()[-1]
            assert event["classification"] == expected
            assert route.calls == (["fallback"] if expected == "EXPECTED_MUTATION" else ["abort"])

    events_text = str(policy.events())
    summary_text = str(policy.summary())
    for sensitive in (
        "synthetic-query-secret",
        "synthetic-cookie-secret",
        "synthetic-authorization-secret",
        "synthetic-signature-secret",
        "synthetic-body-secret",
        "private@example.test",
        "123456789012",
        "customer@example.test",
        "123e4567-e89b-12d3-a456-426614174000",
        "998877665544",
        "session-token",
        "https://mondressy.com",
    ):
        assert sensitive not in events_text
        assert sensitive not in summary_text

    console_report = "\n".join(format_mutation_fingerprint_report(policy.summary()))
    for sensitive in (
        "synthetic-query-secret",
        "synthetic-cookie-secret",
        "synthetic-authorization-secret",
        "synthetic-signature-secret",
        "synthetic-body-secret",
        "customer@example.test",
        "123e4567-e89b-12d3-a456-426614174000",
        "123456789012",
        "998877665544",
        "https://mondressy.com",
    ):
        assert sensitive not in console_report

    unexpected = next(
        row for row in policy.summary()["by_path"]
        if row["classification"] == "UNEXPECTED_MUTATION"
    )
    assert unexpected["sanitized_path"] == "/apps/example/action/{id}"
    assert unexpected["host_class"] == "FIRST_PARTY"
    assert unexpected["same_origin"] is True
    assert unexpected["query_present"] is True
    assert unexpected["reason"] == "PATH_NOT_ALLOWED"
    assert unexpected["count"] == 2
    assert unexpected["desktop_count"] == 1
    assert unexpected["mobile_count"] == 1
    assert unexpected["blocked_count"] == 2


def test_exact_wati_endpoint_is_recognized_blocked_and_non_gating() -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(
        ("mondressy.com", "www.mondressy.com"),
        canonical_origin="https://www.mondressy.com",
    )
    policy.attach(context)
    policy.set_scope("desktop", "search", "WSMOKE-SEARCH-04", "CASE")
    route = _FakeRoute(
        "https://www.mondressy.com/apps/wati/addtocartevent",
        "POST",
    )
    route.request.post_data = "synthetic-body-secret"
    route.request.headers = {
        "cookie": "synthetic-cookie-secret",
        "Authorization": "synthetic-authorization-secret",
        "Signature": "synthetic-signature-secret",
    }

    context.handler(route)

    event = policy.events()[0]
    summary = policy.summary()
    row = summary["by_path"][0]
    assert route.calls == ["abort"]
    assert event["classification"] == policy.KNOWN_BLOCKED_SIDE_EFFECT
    assert event["reason"] == WATI_ADD_TO_CART_EVENT_REASON
    assert event["blocked"] is True
    assert event["recognized"] is True
    assert event["allowed_to_send"] is False
    assert event["gating_failure"] is False
    assert summary["status"] == "PASS"
    assert summary["expected_mutation"] == 0
    assert summary["known_blocked_side_effect"] == 1
    assert summary["unexpected_mutation"] == 0
    assert summary["high_risk_mutation"] == 0
    assert summary["blocked_mutation"] == 1
    assert row["sanitized_path"] == WATI_ADD_TO_CART_EVENT_PATH
    assert row["query_present"] is False
    assert row["blocked_count"] == 1
    assert row["blocked"] is True
    assert row["recognized"] is True
    assert row["allowed_to_send"] is False
    assert row["gating_failure"] is False
    assert format_mutation_fingerprint_report(summary) == []
    safe_output = str(event) + str(summary)
    for sensitive in (
        "synthetic-body-secret",
        "synthetic-cookie-secret",
        "synthetic-authorization-secret",
        "synthetic-signature-secret",
    ):
        assert sensitive not in safe_output


def test_wati_get_does_not_match_mutation_policy() -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(
        ("mondressy.com",), canonical_origin="https://mondressy.com"
    )
    policy.attach(context)
    route = _FakeRoute("https://mondressy.com" + WATI_ADD_TO_CART_EVENT_PATH, "GET")

    context.handler(route)

    assert route.calls == ["fallback"]
    assert policy.events() == []
    assert policy.summary()["known_blocked_side_effect"] == 0


def test_wati_query_string_misses_exact_query_absent_rule() -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(
        ("mondressy.com",), canonical_origin="https://mondressy.com"
    )
    policy.attach(context)
    route = _FakeRoute(
        "https://mondressy.com" + WATI_ADD_TO_CART_EVENT_PATH + "?opaque=value",
        "POST",
    )

    context.handler(route)

    assert route.calls == ["abort"]
    assert policy.summary()["known_blocked_side_effect"] == 0
    assert policy.summary()["unexpected_mutation"] == 1
    assert policy.events()[0]["classification"] == policy.UNEXPECTED
    assert policy.events()[0]["query_present"] is True
    assert "opaque=value" not in str(policy.events())
    assert "opaque=value" not in str(policy.summary())


@pytest.mark.parametrize("path", ["/apps/wati/other", WATI_ADD_TO_CART_EVENT_PATH + "/extra"])
def test_wati_sibling_and_nested_paths_remain_unexpected(path: str) -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(
        ("mondressy.com",), canonical_origin="https://mondressy.com"
    )
    policy.attach(context)

    route = _FakeRoute("https://mondressy.com" + path, "POST")
    context.handler(route)

    assert route.calls == ["abort"]
    assert policy.summary()["known_blocked_side_effect"] == 0
    assert policy.summary()["unexpected_mutation"] == 1
    assert policy.events()[0]["classification"] == policy.UNEXPECTED


def test_third_party_wati_path_does_not_match_rule() -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(
        ("mondressy.com",), canonical_origin="https://mondressy.com"
    )
    policy.attach(context)
    route = _FakeRoute(
        "https://wati.example" + WATI_ADD_TO_CART_EVENT_PATH,
        "POST",
    )

    context.handler(route)

    assert route.calls == ["fallback"]
    assert policy.events() == []
    assert policy.summary()["known_blocked_side_effect"] == 0


def test_wati_first_party_but_cross_origin_does_not_match_rule() -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(
        ("www.mondressy.com",), canonical_origin="https://mondressy.com"
    )
    policy.attach(context)
    route = _FakeRoute(
        "https://www.mondressy.com" + WATI_ADD_TO_CART_EVENT_PATH,
        "POST",
    )

    context.handler(route)

    event = policy.events()[0]
    assert route.calls == ["abort"]
    assert event["same_origin"] is False
    assert event["classification"] == policy.UNEXPECTED
    assert policy.summary()["known_blocked_side_effect"] == 0


def test_high_risk_classification_precedes_exact_wati_rule() -> None:
    class SyntheticHighRiskWatiPolicy(TransactionalMutationPolicy):
        @classmethod
        def _is_high_risk(cls, path: str, host: str) -> bool:
            return path == WATI_ADD_TO_CART_EVENT_PATH or super()._is_high_risk(path, host)

    context = _FakeContext()
    policy = SyntheticHighRiskWatiPolicy(
        ("mondressy.com",), canonical_origin="https://mondressy.com"
    )
    policy.attach(context)
    route = _FakeRoute(
        "https://mondressy.com" + WATI_ADD_TO_CART_EVENT_PATH,
        "POST",
    )

    context.handler(route)

    assert route.calls == ["abort"]
    assert policy.events()[0]["classification"] == policy.HIGH_RISK
    assert policy.events()[0]["reason"] == "HIGH_RISK_PRECEDENCE"
    assert policy.summary()["known_blocked_side_effect"] == 0
    assert policy.summary()["high_risk_mutation"] == 1


def test_high_risk_precedence_and_fingerprint_reason_are_preserved() -> None:
    context = _FakeContext()
    policy = TransactionalMutationPolicy(("paypal.com",))
    policy.attach(context)
    route = _FakeRoute("https://paypal.com/localization?token=private", "POST")
    context.handler(route)

    event = policy.events()[0]
    assert route.calls == ["abort"]
    assert event["classification"] == "HIGH_RISK_MUTATION"
    assert event["reason"] == "HIGH_RISK_PRECEDENCE"
    assert event["host_class"] == "FIRST_PARTY"
    assert event["same_origin"] == "UNKNOWN"
    assert event["query_present"] is True


def test_merge_aggregates_desktop_and_mobile_counts_by_safe_fingerprint() -> None:
    summaries = []
    for viewport in ("desktop", "mobile"):
        context = _FakeContext()
        policy = TransactionalMutationPolicy(
            ("mondressy.com",),
            canonical_origin="https://mondressy.com",
        )
        policy.attach(context)
        policy.set_scope(viewport, "browse", "WSMOKE-SEARCH-04", "CASE")
        context.handler(
            _FakeRoute(
                "https://mondressy.com/apps/example/action/123456789012?token=private",
                "POST",
            )
        )
        summaries.append(policy.summary())

    merged = merge_transactional_mutation_summaries(summaries)
    row = merged["by_path"][0]
    assert merged["unexpected_mutation"] == 2
    assert merged["blocked_mutation"] == 2
    assert row["count"] == 2
    assert row["desktop_count"] == 1
    assert row["mobile_count"] == 1
    assert row["blocked_count"] == 2
    assert row["path"] == "/apps/example/action/{id}"


def test_merge_counts_wati_side_effects_without_promoting_them_to_a_gate_failure() -> None:
    summaries = []
    for viewport in ("desktop", "mobile"):
        context = _FakeContext()
        policy = TransactionalMutationPolicy(
            ("mondressy.com",), canonical_origin="https://mondressy.com"
        )
        policy.attach(context)
        policy.set_scope(viewport, "search", "WSMOKE-SEARCH-04", "CASE")
        context.handler(
            _FakeRoute(
                "https://mondressy.com" + WATI_ADD_TO_CART_EVENT_PATH,
                "POST",
            )
        )
        summaries.append(policy.summary())

    merged = merge_transactional_mutation_summaries(summaries)
    row = merged["by_path"][0]
    assert merged["status"] == "PASS"
    assert merged["known_blocked_side_effect"] == 2
    assert merged["unexpected_mutation"] == 0
    assert merged["high_risk_mutation"] == 0
    assert merged["blocked_mutation"] == 2
    assert row["classification"] == TransactionalMutationPolicy.KNOWN_BLOCKED_SIDE_EFFECT
    assert row["desktop_count"] == 1
    assert row["mobile_count"] == 1
    assert row["blocked_count"] == 2
    assert row["blocked"] is True
    assert row["allowed_to_send"] is False
    assert row["gating_failure"] is False


def test_transactional_mutation_summaries_merge_without_request_data() -> None:
    merged = merge_transactional_mutation_summaries(
        [
            {
                "mode": "TRANSACTIONAL_SAFE",
                "status": "PASS",
                "expected_mutation": 2,
                "unexpected_mutation": 0,
                "high_risk_mutation": 0,
                "blocked_mutation": 0,
                "by_path": [
                    {"classification": "EXPECTED_MUTATION", "method": "POST", "path": "/cart/add.js", "count": 2}
                ],
            },
            {
                "mode": "TRANSACTIONAL_SAFE",
                "status": "FAIL",
                "expected_mutation": 1,
                "unexpected_mutation": 0,
                "high_risk_mutation": 1,
                "blocked_mutation": 1,
                "by_path": [
                    {"classification": "HIGH_RISK_MUTATION", "method": "POST", "path": "/account/login", "count": 1}
                ],
            },
        ]
    )
    assert merged["status"] == "FAIL"
    assert merged["expected_mutation"] == 3
    assert merged["high_risk_mutation"] == 1
    assert "token" not in str(merged)
