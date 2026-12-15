"""JUnit XML for production smoke results.

Jenkins can consume this as a normal test result, while the custom summary
remains the authoritative lifecycle/publication report.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET


_XML_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _safe_xml(value: object) -> str:
    return _XML_CONTROL.sub("", str(value or ""))


def build_junit_xml(result: dict, suite: str = "website_smoke") -> str:
    suite_name = _safe_xml(f"{result.get('site', 'unknown')}.{suite}")
    cases = [
        (viewport, case)
        for viewport in result.get("viewports", [])
        for case in viewport.get("cases", [])
    ]
    failures = sum(1 for _, case in cases if case.get("status") == "FAIL")
    skipped = sum(1 for _, case in cases if case.get("status") == "BLOCKED")
    root = ET.Element(
        "testsuite",
        {
            "name": suite_name,
            "tests": str(len(cases)),
            "failures": str(failures),
            "errors": "0",
            "skipped": str(skipped),
            "time": f"{float(result.get('duration_ms') or 0) / 1000.0:.3f}",
        },
    )
    for viewport, case in cases:
        testcase = ET.SubElement(
            root,
            "testcase",
            {
                "classname": f"{suite_name}.{viewport.get('viewport', 'unknown')}",
                "name": _safe_xml(
                    f"{case.get('case_id', 'UNKNOWN')} {case.get('name', '')}".strip()
                ),
                "time": f"{float(case.get('duration_ms') or 0) / 1000.0:.3f}",
            },
        )
        status = case.get("status")
        if status == "FAIL":
            failure = ET.SubElement(
                testcase,
                "failure",
                {
                    "type": _safe_xml(case.get("failure_classification") or "FAILURE"),
                    "message": _safe_xml(case.get("detail") or "case failed"),
                },
            )
            failure.text = _safe_xml(case.get("detail") or "")
        elif status == "BLOCKED":
            ET.SubElement(
                testcase,
                "skipped",
                {"message": _safe_xml(case.get("detail") or "blocked by dependency")},
            )
    return ET.tostring(root, encoding="unicode") + "\n"
