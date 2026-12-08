"""Offline price-consistency helpers for the Full smoke suite."""

from decimal import Decimal
from types import SimpleNamespace

import pytest

from flows.shopping_flow import FlowError, cents_to_money, parse_money, sanitized_cart_line
from tests.website_smoke_v1_cases import WebsiteSmokeV1Runner
from utils.smoke_case_contract import website_case_ids


def _runner(flow) -> WebsiteSmokeV1Runner:
    runner = object.__new__(WebsiteSmokeV1Runner)
    runner.flow = flow
    return runner


def test_parse_money_and_cents_are_exact() -> None:
    assert parse_money("$1,234.56") == Decimal("1234.56")
    assert parse_money("Subtotal $173.70") == Decimal("173.70")
    assert parse_money("") is None
    assert cents_to_money(12345) == Decimal("123.45")
    assert cents_to_money(None) is None


def test_sanitized_cart_line_keeps_price_and_identity_only() -> None:
    line = sanitized_cart_line({
        "key": "line-1",
        "variant_id": 11,
        "quantity": 1,
        "product_title": "Dress",
        "handle": "dress",
        "price": 10000,
        "final_price": 9000,
        "line_price": 10000,
        "final_line_price": 9000,
        "customer": {"email": "private@example.test"},
    })
    assert line["final_price"] == 9000
    assert line["handle"] == "dress"
    assert "customer" not in line


def test_line_price_assertion_compares_pdp_and_backend() -> None:
    flow = SimpleNamespace(cart_state_line=lambda _index=0: {"final_price": 12345})
    runner = _runner(flow)
    assert runner._assert_line_price("$123.45", "DIRECT_PDP") == "unit_price=123.45"

    with pytest.raises(FlowError) as error:
        runner._assert_line_price("$120.00", "DIRECT_PDP")
    assert error.value.category == "DIRECT_PDP_PRICE_MISMATCH"

    with pytest.raises(FlowError) as error:
        runner._assert_line_price("", "DIRECT_PDP")
    assert error.value.category == "DIRECT_PDP_PRICE_UNAVAILABLE"


def test_line_price_assertion_accepts_automatic_discount() -> None:
    flow = SimpleNamespace(
        cart_state_line=lambda _index=0: {"price": 15599, "final_price": 14040}
    )
    runner = _runner(flow)
    detail = runner._assert_line_price("$155.99", "DIRECT_PDP")
    assert detail == "unit_price=155.99 discounted_unit=140.40"


def test_cart_subtotal_assertion_uses_backend_unit_price() -> None:
    flow = SimpleNamespace(
        cart_state_line=lambda _index=0: {"final_price": 5000},
        cart_subtotal=lambda: Decimal("100.00"),
    )
    runner = _runner(flow)
    assert runner._assert_cart_subtotal(2, "CART_QUANTITY_INCREASE") == "subtotal=100.00"

    with pytest.raises(FlowError) as error:
        runner._assert_cart_subtotal(3, "CART_QUANTITY_INCREASE")
    assert error.value.category == "CART_QUANTITY_INCREASE_SUBTOTAL_MISMATCH"


def test_full_case_registry_supports_two_samples_without_padding() -> None:
    runtime = SimpleNamespace(page=object(), context=None, access_policy=None, engine="chromium")
    config = {
        "base_url": "https://mondressy.com",
        "pages": {
            "product": {
                "full_samples": [
                    {"slot": 1, "url": "/products/sample-one",
                     "option_model": "color_variant_size_plugin"},
                    {"slot": 3, "url": "/products/sample-three",
                     "option_model": "color_size_variant"},
                ]
            },
            "search": {"smoke_query": "dress"},
        },
    }
    runner = WebsiteSmokeV1Runner(runtime, config, "desktop")
    assert runner.sample_slots == [1, 3]
    assert runner.expected_case_ids == website_case_ids((1, 3))
    assert len(runner._cases) == 19
    assert "WSMOKE-DIRECT-P2-01" not in runner._cases
    assert "WSMOKE-DIRECT-P3-01" in runner._cases


def test_full_case_registry_has_three_direct_samples_and_multi_cart() -> None:
    runtime = SimpleNamespace(page=object(), context=None, access_policy=None, engine="chromium")
    config = {
        "base_url": "https://mondressy.com",
        "pages": {
            "product": {
                "direct_urls": [
                    "/products/sample-one",
                    "/products/sample-two",
                    "/products/sample-three",
                ]
            },
            "search": {"smoke_query": "dress"},
        },
    }
    runner = WebsiteSmokeV1Runner(runtime, config, "desktop")
    assert len(runner._cases) == 22
    assert "WSMOKE-DIRECT-P2-01" in runner._cases
    assert "WSMOKE-DIRECT-P3-03" in runner._cases
    assert "WSMOKE-CART-MULTI-01" in runner._cases
    assert runner._cases["WSMOKE-CART-MULTI-01"][1] == ["WSMOKE-DIRECT-P3-03"]
