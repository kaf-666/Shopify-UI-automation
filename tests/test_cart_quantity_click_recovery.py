"""Quantity-control click recovery for a stale cart-form overlay."""

from __future__ import annotations

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from pages.cart_drawer import CartDrawer, is_cart_mutation_response
from utils.actionability import ElementObscuredError


class _Button:
    def __init__(self, trial_error=None, click_error=None) -> None:
        self.trial_error = trial_error
        self.click_error = click_error
        self.click_calls = []
        self.dom_clicks = 0

    def click(self, **kwargs):
        self.click_calls.append(kwargs)
        error = self.trial_error if kwargs.get("trial") else self.click_error
        if error is not None:
            raise error

    def evaluate(self, _script):
        self.dom_clicks += 1


def _drawer(monkeypatch) -> tuple[CartDrawer, list[str]]:
    drawer = object.__new__(CartDrawer)
    events = []

    def ready():
        events.append("ready")

    monkeypatch.setattr(drawer, "ensure_drawer_ready", ready)
    return drawer, events


def _intercepted(message="form intercepts pointer events") -> PlaywrightTimeoutError:
    return PlaywrightTimeoutError(message)


class _Response:
    def __init__(self, url: str, method: str = "POST") -> None:
        self.url = url
        self.request = type("_Request", (), {"method": method})()
        self.status = 200


def test_cart_mutation_response_accepts_change_and_update_endpoints():
    assert is_cart_mutation_response(
        _Response("https://www.monlaura.com/cart/change.js")
    )
    assert is_cart_mutation_response(
        _Response("https://www.monlaura.com/cart/update.js")
    )


def test_cart_mutation_response_rejects_non_mutation_requests():
    assert not is_cart_mutation_response(
        _Response("https://www.monlaura.com/cart/add.js")
    )
    assert not is_cart_mutation_response(
        _Response("https://www.monlaura.com/cart/update.js", method="GET")
    )


def test_pointer_click_is_used_when_actionability_passes(monkeypatch):
    drawer, events = _drawer(monkeypatch)
    button = _Button()
    diagnostic = {}

    drawer._click_quantity_button(button, diagnostic)

    assert diagnostic["quantity_click_method"] == "POINTER"
    assert events == []
    assert button.dom_clicks == 0
    assert [call.get("trial", False) for call in button.click_calls] == [True, False]


def test_trial_interception_fails_after_one_pointer_recovery(monkeypatch):
    drawer, events = _drawer(monkeypatch)
    button = _Button(trial_error=_intercepted())
    diagnostic = {}

    with pytest.raises(ElementObscuredError):
        drawer._click_quantity_button(button, diagnostic)

    assert diagnostic["quantity_click_method"] == "POINTER"
    assert diagnostic["quantity_click_attempts"] == 2
    assert events == ["ready"]
    assert button.dom_clicks == 0


def test_real_click_interception_fails_after_one_pointer_recovery(monkeypatch):
    drawer, events = _drawer(monkeypatch)
    button = _Button(click_error=_intercepted())
    diagnostic = {}

    with pytest.raises(ElementObscuredError):
        drawer._click_quantity_button(button, diagnostic)

    assert diagnostic["quantity_click_method"] == "POINTER"
    assert diagnostic["quantity_click_attempts"] == 2
    assert events == ["ready"]
    assert button.dom_clicks == 0


def test_non_interception_timeout_still_fails(monkeypatch):
    drawer, events = _drawer(monkeypatch)
    button = _Button(trial_error=_intercepted("locator timed out"))

    with pytest.raises(PlaywrightTimeoutError):
        drawer._click_quantity_button(button, {})

    assert events == []
    assert button.dom_clicks == 0
