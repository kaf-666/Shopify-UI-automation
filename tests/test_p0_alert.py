from utils.alert import build_alert_text


def test_alert_digest_lists_layers_criticality_and_recovery_without_secrets(monkeypatch):
    monkeypatch.setenv("MONDRESSY_US_SHOPIFY_SIGNATURE", "secret-signature-value")
    data = {
        "overall_status": "FAIL",
        "site": "mondressy",
        "summary": {"pass": 1, "fail": 1, "blocked": 0, "total": 2},
        "viewports": [
            {
                "viewport": "mobile",
                "cases": [
                    {
                        "case_id": "WSMOKE-CHECKOUT-01", "status": "FAIL",
                        "criticality": "P0", "failure_layer": "APP",
                        "failure_classification": "CHECKOUT_SUBTOTAL_UNAVAILABLE",
                        "attempts": 1, "detail": "secret-signature-value <tag>",
                    },
                    {
                        "case_id": "WSMOKE-SEARCH-02", "status": "PASS",
                        "criticality": "P1", "recovered": True,
                        "recovery_reason": "SEARCH_SESSION_RECOVERY", "attempts": 1,
                    },
                ],
            }
        ],
    }
    text = build_alert_text(data)
    assert "Result: FAIL" in text
    assert "Severity: P0" in text
    assert "[P0] mobile/WSMOKE-CHECKOUT-01 FAIL APP/CHECKOUT_SUBTOTAL_UNAVAILABLE" in text
    assert "[P1] mobile/WSMOKE-SEARCH-02 recovered reason=SEARCH_SESSION_RECOVERY" in text
    assert "secret-signature-value" not in text


def test_alert_severity_uses_highest_failing_criticality_and_recovered_state():
    base = {
        "overall_status": "FAIL",
        "site": "mondressy",
        "summary": {"pass": 0, "fail": 1, "blocked": 0, "total": 1},
        "viewports": [{"viewport": "desktop", "cases": [{
            "case_id": "WSMOKE-SEARCH-02", "status": "FAIL",
            "criticality": "P1", "failure_layer": "APP",
            "failure_classification": "SEARCH_SUBMIT_FAILURE", "attempts": 1,
            "detail": "failed",
        }]}],
    }
    assert "Severity: P1" in build_alert_text(base)
    recovered = {
        "overall_status": "PASS",
        "site": "mondressy",
        "summary": {"pass": 1, "fail": 0, "blocked": 0, "total": 1},
        "viewports": [{"viewport": "desktop", "cases": [{
            "case_id": "WSMOKE-SEARCH-02", "status": "PASS",
            "criticality": "P1", "recovered": True,
            "recovery_reason": "INFRA_RETRY", "attempts": 2,
        }]}],
    }
    assert "Severity: RECOVERED" in build_alert_text(recovered)
