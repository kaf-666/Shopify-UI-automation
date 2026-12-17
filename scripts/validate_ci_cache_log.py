"""Validate Jenkins console-log cache evidence without reading secrets.

Examples:
  python scripts/validate_ci_cache_log.py --mode cold --log build-1.log
  python scripts/validate_ci_cache_log.py --mode warm --log build-2.log
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from utils.errors import sanitize_message

DEPS_HIT = "Dependency cache: HIT"
DEPS_MISS = "Dependency cache: MISS"
BROWSERS_HIT = "Playwright browser cache: HIT"
BROWSERS_MISS = "Playwright browser cache: MISS"
REASON_RE = re.compile(
    r"(MARKER_MISSING|KEY_MISMATCH|VENV_MISSING|PIP_CHECK_FAILED|PIP_CHECK_ERROR|"
    r"BROWSER_MISSING|BROWSER_PROBE_ERROR|KEY_ERROR|CACHE_ERROR)"
)


def inspect_log(text: str) -> dict:
    deps = "HIT" if DEPS_HIT in text else "MISS" if DEPS_MISS in text else "UNKNOWN"
    browsers = (
        "HIT" if BROWSERS_HIT in text
        else "MISS" if BROWSERS_MISS in text
        else "UNKNOWN"
    )
    reasons = sorted(set(REASON_RE.findall(text)))
    return {
        "deps": deps,
        "browsers": browsers,
        "reasons": reasons,
        "warnings": [line.strip() for line in text.splitlines() if "WARN: " in line and "cache marker not saved" in line],
    }


def validate(text: str, *, mode: str) -> tuple[bool, dict, list[str]]:
    result = inspect_log(text)
    problems: list[str] = []
    if result["deps"] == "UNKNOWN":
        problems.append("DEPS_CACHE_LINE_MISSING")
    if result["browsers"] == "UNKNOWN":
        problems.append("BROWSERS_CACHE_LINE_MISSING")
    if mode == "cold":
        if result["deps"] == "HIT":
            problems.append("COLD_DEPS_UNEXPECTED_HIT")
        if result["browsers"] == "HIT":
            problems.append("COLD_BROWSERS_UNEXPECTED_HIT")
    elif mode == "warm":
        if result["deps"] == "MISS":
            problems.append("WARM_DEPS_CACHE_MISS")
        if result["browsers"] == "MISS":
            problems.append("WARM_BROWSERS_CACHE_MISS")
    if result["warnings"]:
        problems.append("CACHE_MARKER_SAVE_WARNING")
    return not problems, result, problems


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Validate CI cache evidence in a Jenkins log")
    parser.add_argument("--log", required=True, help="Jenkins console log path or - for stdin")
    parser.add_argument("--mode", choices=("cold", "warm", "any"), default="any")
    args = parser.parse_args(argv)
    try:
        if args.log == "-":
            text = sys.stdin.read()
        else:
            text = Path(args.log).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        print(f"CI_CACHE_LOG_ACCEPTANCE: FAIL READ_ERROR ({type(exc).__name__})")
        return 1
    ok, result, problems = validate(text, mode=args.mode)
    print(
        f"CI_CACHE_LOG_ACCEPTANCE: {'PASS' if ok else 'FAIL'} "
        f"mode={args.mode} deps={result['deps']} browsers={result['browsers']} "
        f"reasons={','.join(result['reasons']) or 'NONE'}"
    )
    for problem in problems:
        print(f"  {sanitize_message(problem)}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
