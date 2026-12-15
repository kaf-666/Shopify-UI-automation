from xml.etree import ElementTree as ET

from utils.junit import build_junit_xml


def _result():
    return {
        "site": "mondressy",
        "duration_ms": 2500,
        "viewports": [
            {
                "viewport": "desktop",
                "cases": [
                    {"case_id": "WSMOKE-DIRECT-01", "name": "Landing", "status": "PASS",
                     "duration_ms": 1000, "detail": ""},
                    {"case_id": "WSMOKE-DIRECT-02", "name": "Variant", "status": "FAIL",
                     "duration_ms": 1500, "detail": "SELECTOR_TIMEOUT",
                     "failure_classification": "PURCHASE_AREA_FAILURE"},
                ],
            },
            {
                "viewport": "mobile",
                "cases": [
                    {"case_id": "WSMOKE-DIRECT-02", "name": "Variant", "status": "BLOCKED",
                     "duration_ms": 0, "detail": "prerequisite not PASS: WSMOKE-DIRECT-01"},
                ],
            },
        ],
    }


def test_junit_contains_case_results_and_skipped_blocked() -> None:
    root = ET.fromstring(build_junit_xml(_result(), suite="website_smoke_v1"))
    assert root.tag == "testsuite"
    assert root.get("name") == "mondressy.website_smoke_v1"
    assert root.get("tests") == "3"
    assert root.get("failures") == "1"
    assert root.get("skipped") == "1"
    cases = root.findall("testcase")
    assert len(cases) == 3
    assert cases[0].get("classname").endswith(".desktop")
    assert cases[0].get("name").startswith("WSMOKE-DIRECT-01")
    assert cases[1].find("failure") is not None
    assert cases[2].find("skipped") is not None


def test_junit_escapes_xml_text() -> None:
    data = _result()
    data["viewports"][0]["cases"][1]["detail"] = "bad <tag> & value"
    text = build_junit_xml(data, suite="website_smoke_v1")
    assert "bad &lt;tag&gt; &amp; value" in text
