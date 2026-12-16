import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from pages.cart_drawer import CartDrawer
from pages.collection_page import CollectionPage
from utils.actionability import ElementObscuredError
from utils.case_policy import case_criticality, failure_layer_for, is_retryable_layer


class _InterceptedButton:
    def __init__(self):
        self.calls = []

    def click(self, **_kwargs):
        self.calls.append("click")
        raise PlaywrightTimeoutError(
            "locator.click: Timeout 5000ms exceeded; <div> intercepts pointer events"
        )

    def evaluate(self, *_args, **_kwargs):
        raise AssertionError("business control must not receive synthetic DOM click")


def test_quantity_click_never_falls_back_to_dom_click():
    drawer = object.__new__(CartDrawer)
    recovered = []
    drawer.ensure_drawer_ready = lambda: recovered.append(True)
    button = _InterceptedButton()
    diagnostic = {}

    with pytest.raises(ElementObscuredError):
        drawer._click_quantity_button(button, diagnostic)

    assert button.calls == ["click", "click"]
    assert recovered == [True]
    assert diagnostic["quantity_click_method"] == "POINTER"
    assert diagnostic["quantity_click_attempts"] == 2
    assert diagnostic["quantity_click_recovery"] == "DRAWER_READY_RETRY_ATTEMPTED"


def test_predicate_exception_is_not_treated_as_unsuitable_candidate(monkeypatch):
    class Fake(CollectionPage):
        def __init__(self):
            self.page = type("P", (), {"url": "https://shop.example/collections/x"})()
            self.opened = []

        def wait_for_products_ready(self, *_args, **_kwargs):
            return None

        def visible_product_cards(self):
            return type("Cards", (), {"count": lambda self=0: 1})()

        def open_product(self, index):
            self.opened.append(index)

    item = Fake()
    with pytest.raises(RuntimeError, match="candidate suitability evaluation failed at card 0"):
        item.open_suitable_product(lambda _page: (_ for _ in ()).throw(AttributeError("boom")))
    assert item.opened == [0]


def test_case_policy_layers_and_criticality():
    assert failure_layer_for("REQUEST_TRANSPORT_FAILED") == "TRANSPORT"
    assert failure_layer_for("SEARCH_SUBMIT_FAILURE") == "APP"
    assert failure_layer_for("ELEMENT_OBSCURED") == "TEST"
    assert failure_layer_for("CART_PRECONDITION_UNVERIFIED") == "ENVIRONMENT"
    assert failure_layer_for("READONLY_MUTATION_VIOLATION") == "TEST"
    assert not is_retryable_layer("TEST")
    assert failure_layer_for("PRODUCT_NOT_SUITABLE") == "DATA"
    assert failure_layer_for("PAGE_LOAD_FAILURE", cf_interruption=True) == "ACCESS"
    assert is_retryable_layer("ACCESS") and is_retryable_layer("TRANSPORT")
    assert not is_retryable_layer("APP")
    assert case_criticality("WSMOKE-DIRECT-P2-01") == "P2"
    assert case_criticality("WSMOKE-DIRECT-01") == "P0"
    assert case_criticality("WSMOKE-SEARCH-01") == "P1"
