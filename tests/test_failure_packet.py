import json
from types import SimpleNamespace

from utils.failure_packet import capture_failure_packet


class _Page:
    url = "https://shop.example/checkouts/cn/checkout-secret-token/c/step"
    def title(self):
        return "Checkout"

    def content(self):
        return (
            "<html><body>"
            "<p>Subtotal $184.99</p>"
            "<input name='checkout_token' value='private-token'>"
            "https://shop.example/products/item?token=private"
            "</body></html>"
        )


class _Diag:
    def snapshot(self):
        return {
            "last_document": {"status": 200, "url": "https://shop.example/checkout", "method": "GET"},
            "console": [{"type": "error", "text": "synthetic console"}],
            "page_errors": [{"name": "Error", "message": "synthetic page error"}],
            "request_failures": [{"method": "GET", "url": "https://shop.example/cdn/x.png",
                                  "resource_type": "image", "failure": "net::ERR_FAILED"}],
        }


def test_failure_packet_writes_structured_json_and_sanitized_dom(tmp_path, monkeypatch):
    monkeypatch.setenv("MONDRESSY_US_SHOPIFY_SIGNATURE", "top-secret-signature")
    evidence, error = capture_failure_packet(
        _Page(),
        tmp_path,
        "mobile",
        "WSMOKE-CHECKOUT-01",
        error=RuntimeError("top-secret-signature failed"),
        diagnostics=_Diag(),
        trace_path="mobile/WSMOKE-CHECKOUT-01-trace.zip",
        classification="CHECKOUT_SUBTOTAL_UNAVAILABLE",
        failure_layer="APP",
        criticality="P0",
        attempts=1,
        steps=[{"name": "case.WSMOKE-CHECKOUT-01", "status": "FAIL", "duration_ms": 12}],
    )
    assert error is None
    assert {item["type"] for item in evidence} == {
        "failure_packet", "failure_dom", "failure_trace"
    }
    packet_path = tmp_path / "mobile/WSMOKE-CHECKOUT-01-failure.json"
    packet = json.loads(packet_path.read_text(encoding="utf-8"))
    assert packet["case_id"] == "WSMOKE-CHECKOUT-01"
    assert packet["schema_version"] == 2
    assert packet["http"]["status"] == 200
    assert packet["failure"]["classification"] == "CHECKOUT_SUBTOTAL_UNAVAILABLE"
    assert packet["failure"]["layer"] == "APP"
    assert packet["criticality"] == "P0"
    assert packet["steps"][0]["name"] == "case.WSMOKE-CHECKOUT-01"
    assert packet["console"][0]["text"] == "synthetic console"
    assert packet["trace"] == "mobile/WSMOKE-CHECKOUT-01-trace.zip"
    assert "top-secret-signature" not in packet_path.read_text(encoding="utf-8")

    dom = (tmp_path / "mobile/WSMOKE-CHECKOUT-01-failure.html").read_text(encoding="utf-8")
    assert "Subtotal $184.99" in dom
    assert "checkout-secret-token" not in dom
    assert "private-token" not in dom
    assert "token=private" not in dom


def test_failure_packet_sanitizes_retry_and_first_failure_fields(tmp_path, monkeypatch):
    monkeypatch.setenv("MONDRESSY_US_SHOPIFY_SIGNATURE", "retry-secret-value")
    _, error = capture_failure_packet(
        _Page(),
        tmp_path,
        "mobile",
        "WSMOKE-DIRECT-01",
        error=RuntimeError("retry-secret-value final"),
        attempts=2,
        first_failure={
            "attempt": 1,
            "classification": "PAGE_LOAD_FAILURE",
            "failure_layer": "ACCESS",
            "detail": "retry-secret-value first",
        },
        steps=[
            {"name": "case.WSMOKE-DIRECT-01", "status": "FAIL",
             "error": "retry-secret-value"},
        ] + [{"name": f"step.{i}", "status": "PASS"} for i in range(40)],
    )
    assert error is None
    packet_path = tmp_path / "mobile/WSMOKE-DIRECT-01-failure.json"
    packet = json.loads(packet_path.read_text(encoding="utf-8"))
    assert packet["schema_version"] == 2
    assert packet["attempts"] == 2
    assert packet["first_failure"]["classification"] == "PAGE_LOAD_FAILURE"
    assert packet["first_failure"]["attempt"] == 1
    assert len(packet["steps"]) == 30
    assert "retry-secret-value" not in packet_path.read_text(encoding="utf-8")


def test_failure_packet_still_returns_evidence_when_dom_capture_fails(tmp_path):
    class BrokenPage(_Page):
        def content(self):
            raise RuntimeError("page closed")

    evidence, error = capture_failure_packet(
        BrokenPage(), tmp_path, "desktop", "WSMOKE-DIRECT-01",
        error=RuntimeError("closed"), diagnostics=None,
    )
    assert any(item["type"] == "failure_packet" for item in evidence)
    assert not any(item["type"] == "failure_dom" for item in evidence)
    assert error == "FAILURE_DOM_CAPTURE_FAILED"
