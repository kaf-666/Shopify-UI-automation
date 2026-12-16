"""Website Smoke Readonly V1 CLI：独立的 11 Case / viewport 入口。

用法：
    python scripts/run_website_smoke_readonly_v1.py                   # settings.default_site
    python scripts/run_website_smoke_readonly_v1.py --viewport desktop
    python scripts/run_website_smoke_readonly_v1.py --viewport mobile
    python scripts/run_website_smoke_readonly_v1.py --viewport both
    python scripts/run_website_smoke_readonly_v1.py --site mondressy --viewport both

产物：
    artifacts/website-smoke-readonly-v1/<site>/<run_id>/results.json
    artifacts/website-smoke-readonly-v1/<site>/<run_id>/<viewport>/<CASE_ID>-failure.png

Readonly 不执行购物车前置清理、购物车收尾或 Checkout。每个 viewport
使用独立 BrowserRuntime，并在 Signed Request route 之后挂载 fail-closed
ReadonlyMutationGuard。
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from pages.base_page import BasePage
from tests.website_smoke_readonly_v1_cases import READONLY_CASE_IDS, WebsiteSmokeReadonlyV1Runner
from utils.artifacts import (
    artifact_display_path,
    canonical_site_name,
    site_scoped_artifact_dir,
)
from utils.browser import close_browser, create_browser, load_settings
from utils.config import resolve_url
from utils.errors import CliConfigError, sanitize_message
from utils.readonly_mutation_guard import ReadonlyMutationGuard
from utils.mutation_fingerprint import sanitize_pathname
from utils.result import (
    ResultWriteError,
    RunResult,
    ViewportResult,
    iso_now,
    make_run_id,
    write_results_json,
)
from utils.site_config_validator import WEBSITE_SMOKE_READONLY_V1, validate_site_config
from utils.run_context import load_context, claim_context
from utils.safe_artifact_write import write_run_json, write_run_text
from utils.alert import build_alert_text
from utils.junit import build_junit_xml
from utils.run_summary import write_summary
from utils.suite_runner import guarded_main

ARTIFACT_ROOT = PROJECT_ROOT / "artifacts" / "website-smoke-readonly-v1"
READONLY_CASES_PER_VIEWPORT = 11


class PartialReadonlyViewportFailure(Exception):
    """Keep executed cases and guard evidence when a viewport fails."""
    def __init__(self, runner, metadata, original):
        super().__init__("READONLY_VIEWPORT_FATAL")
        self.runner, self.metadata, self.original = runner, metadata, original


class PartialReadonlyViewportResult(ViewportResult):
    def __init__(self, *args, violations, **kwargs):
        super().__init__(*args, **kwargs)
        self.violations = violations

    def to_dict(self):
        return {**super().to_dict(), "partial": True,
                "readonly_mutation_violations": self.violations}


def run_viewport(
    viewport: str,
    artifact_dir: Path,
    site_name: Optional[str] = None,
) -> Tuple[List, WebsiteSmokeReadonlyV1Runner, dict]:
    """Run one viewport and always dispose its BrowserRuntime."""
    runtime = create_browser(viewport, site_name=site_name)
    guard: Optional[ReadonlyMutationGuard] = None
    runner = None
    runtime_meta = {}
    try:
        guard = ReadonlyMutationGuard()
        # create_browser() has already registered Signed Request first;
        # guard fallback therefore returns non-matches to that route.
        guard.attach(runtime.context)
        runtime_meta = runtime.metadata()
        site = runtime.site_config or BasePage.load_site_config(site_name=runtime.site_name)
        runner = WebsiteSmokeReadonlyV1Runner(
            runtime,
            site,
            viewport,
            artifact_dir=artifact_dir,
            mutation_guard=guard,
        )
        try:
            results = runner.run_all()
            from utils.request_boundary import assert_request_boundary_clean, complete_request_navigation
            complete_request_navigation(runtime.context)
            assert_request_boundary_clean(runtime.context)
        except Exception as exc:
            raise PartialReadonlyViewportFailure(runner, runtime_meta, exc) from None
        return results, runner, runtime_meta
    finally:
        pending_failure = sys.exc_info()[0] is not None
        try:
            close_browser(runtime)
        except Exception as exc:
            if not pending_failure:
                if runner is not None:
                    raise PartialReadonlyViewportFailure(runner, runtime_meta, exc) from None
                raise
        finally:
            runtime_meta.update(runtime.metadata())
            if guard is not None:
                guard.detach()


def count_statuses(results: List) -> Dict[str, int]:
    return {status: sum(1 for result in results if result.status == status) for status in ("PASS", "FAIL", "BLOCKED")}


def _guard_violations(runner) -> List[dict]:
    guard = getattr(runner, "mutation_guard", None)
    if guard is None:
        raise RuntimeError("READONLY_GUARD_UNAVAILABLE")
    return guard.violations()


def _first_violation_detail(violations: List[dict]) -> str:
    if not violations:
        return "readonly mutation violation"
    return ReadonlyMutationGuard.safe_detail(violations[0])


def print_viewport(viewport: str, results: List, runner=None) -> None:
    label = "Chromium" if viewport == "desktop" else "WebKit + iPhone 14"
    print(f"[{viewport.title()} / {label}]")
    counts = count_statuses(results)
    for result in results:
        print(f"{result.case_id:<24} {result.status:<8} {result.name}")
        if result.detail:
            print(f"{'':<24} {'':<8} {sanitize_message(result.detail)}")
    violations = _guard_violations(runner) if runner is not None else []
    print(
        f"{'':<24} PASS={counts['PASS']} FAIL={counts['FAIL']} "
        f"BLOCKED={counts['BLOCKED']} TOTAL={len(results)}"
    )
    print(f"{'':<24} Readonly Mutation Violations: {len(violations)}")
    print()


def _write_run_result(
    artifact_dir: Path,
    run_id: str,
    site: str,
    base_url: str,
    started_at: str,
    started: float,
    viewports: List[ViewportResult],
    runtime: Optional[dict] = None,
    fatal_error: Optional[dict] = None,
    execution_context: Optional[dict] = None,
) -> bool:
    counts = {
        "pass": sum(viewport.summary.get("pass", 0) for viewport in viewports),
        "fail": sum(viewport.summary.get("fail", 0) for viewport in viewports),
        "blocked": sum(viewport.summary.get("blocked", 0) for viewport in viewports),
    }
    total = sum(viewport.summary.get("total", 0) for viewport in viewports)
    result = RunResult(
        run_id=run_id,
        site=site,
        base_url=base_url,
        started_at=started_at,
        finished_at=iso_now(),
        duration_ms=int((time.perf_counter() - started) * 1000),
        overall_status=(
            "PASS"
            if not fatal_error and all(viewport.status == "PASS" for viewport in viewports)
            else "FAIL"
        ),
        runtime=runtime or {},
        summary={**counts, "total": total},
        viewports=viewports,
        fatal_error=fatal_error,
        execution_context=execution_context,
    )
    try:
        write_run_json(result.to_dict(), artifact_dir, "results.json")
        try:
            write_run_text(build_alert_text(result.to_dict()), artifact_dir, "alert.txt")
        except ResultWriteError as exc:
            print(f"ALERT_WRITE_FAILURE: {sanitize_message(exc)}")
        try:
            write_run_text(
                build_junit_xml(result.to_dict(), suite="website_smoke_readonly_v1"),
                artifact_dir,
                "junit.xml",
            )
        except ResultWriteError as exc:
            print(f"JUNIT_WRITE_FAILURE: {sanitize_message(exc)}")
        write_summary(result.to_dict(), artifact_dir, suite="website_smoke_readonly_v1")
        return True
    except ResultWriteError as exc:
        print(f"RESULT_WRITE_FAILURE: {sanitize_message(exc)}")
        return False


def _fatal_classification(exc: BaseException) -> tuple[str, int]:
    if isinstance(exc, CliConfigError):
        return getattr(exc, "category", "CONFIG_ERROR"), 2
    return "RUNTIME_ERROR", 1


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Website Smoke Readonly V1")
    parser.add_argument("--run-id", help="explicit unique invocation ID")
    parser.add_argument("--run-context", help="prepared CI run_context.json (project-relative)")
    parser.add_argument("--viewport", choices=["desktop", "mobile", "both"], default="both")
    parser.add_argument(
        "--site",
        default=None,
        help="site name (default: settings.default_site)",
    )
    args = parser.parse_args(argv)

    run_id = args.run_id or make_run_id()
    context = None
    started_at = iso_now()
    started = time.perf_counter()
    site = ""
    base_url = ""
    artifact_dir: Optional[Path] = None
    viewport_results: List[ViewportResult] = []
    runtime_by_viewport: Dict[str, dict] = {}
    mutation_fatal: Optional[dict] = None
    mutation_violation_total = 0

    try:
        if args.run_context:
            context = load_context(args.run_context, workspace=PROJECT_ROOT)
            run_id = args.run_id or context["identity"]["run_id"]
        settings = load_settings()
        requested_site = args.site if args.site is not None else str(settings.get("default_site") or "")
        site = canonical_site_name(requested_site)
        site_config = validate_site_config(site, suite=WEBSITE_SMOKE_READONLY_V1)
        base_url = resolve_url(site_config.get("base_url"), "site.base_url")
        artifact_dir = site_scoped_artifact_dir(ARTIFACT_ROOT, site, run_id)
    except Exception as exc:
        classification, exit_code = _fatal_classification(exc)
        print(f"FATAL_ERROR [{classification}]: {sanitize_message(exc)}")
        return exit_code

    try:
        if context is not None:
            artifact_dir = claim_context(context, suite=WEBSITE_SMOKE_READONLY_V1, site=site,
                                         viewport=args.viewport, run_id=run_id, workspace=PROJECT_ROOT)
        else:
            artifact_dir.mkdir(parents=True, exist_ok=False)
    except (OSError, CliConfigError, ResultWriteError) as exc:
        print(f"ARTIFACT_DIRECTORY_FAILURE: {sanitize_message(exc)}")
        return 2

    from utils.suite_runner import register_fatal_context
    register_fatal_context(artifact_dir=artifact_dir, run_id=run_id, site=site,
                           suite="website_smoke_readonly_v1", base_url=base_url,
                           viewports=viewport_results, started_at=started_at, started=started,
                           execution_context=context["identity"] if context else None)
    viewports = ["desktop", "mobile"] if args.viewport == "both" else [args.viewport]

    print(f"=== {site} Website Smoke Readonly V1 ===")
    print()
    fatal_error = None
    fatal_exit_code = 0
    for viewport in viewports:
        viewport_started_at = iso_now()
        viewport_started = time.perf_counter()
        try:
            results, runner, runtime_meta = run_viewport(
                viewport,
                artifact_dir,
                site_name=site,
            )
            runtime_by_viewport[viewport] = runtime_meta

            if tuple(getattr(case, "case_id", None) for case in results) != READONLY_CASE_IDS:
                raise RuntimeError(
                    f"readonly case contract mismatch: expected={READONLY_CASES_PER_VIEWPORT} "
                    f"actual={len(results)}"
                )

            violations = _guard_violations(runner)
            guard = getattr(runner, "mutation_guard", None)
            out_of_scope = guard.out_of_scope_violations() if guard is not None else []
            mutation_violation_total += len(violations)
            if out_of_scope and mutation_fatal is None:
                mutation_fatal = {
                    "classification": "READONLY_MUTATION_VIOLATION",
                    "message": (
                        "blocked cart mutation outside Case scope: "
                        f"{_first_violation_detail(out_of_scope).removeprefix('blocked cart mutation: ')}"
                    ),
                }

            counts = count_statuses(results)
            viewport_status = (
                "PASS"
                if counts["PASS"] == READONLY_CASES_PER_VIEWPORT and counts["FAIL"] == 0 and counts["BLOCKED"] == 0 and not violations
                else "FAIL"
            )
            viewport_results.append(
                ViewportResult(
                    viewport=viewport,
                    browser=runtime_meta,
                    status=viewport_status,
                    started_at=viewport_started_at,
                    finished_at=iso_now(),
                    duration_ms=int((time.perf_counter() - viewport_started) * 1000),
                    summary={
                        "pass": counts["PASS"],
                        "fail": counts["FAIL"],
                        "blocked": counts["BLOCKED"],
                        "total": len(results),
                    },
                    pre_clean={"status": "PASS", "detail": "readonly_not_required"},
                    cleanup={"status": "PASS", "detail": "readonly_not_required"},
                    cases=results,
                )
            )
            print_viewport(viewport, results, runner)
        except PartialReadonlyViewportFailure as exc:
            # Retain this viewport's executed cases and continue with the
            # remaining viewport instead of dropping its observation.
            runner, runtime_meta = exc.runner, exc.metadata
            runtime_by_viewport[viewport] = runtime_meta
            results = list(runner.results.values())
            counts = count_statuses(results)
            violations = [{"method": item.get("method") if item.get("method") in {"POST", "PUT", "PATCH", "DELETE"} else "UNKNOWN",
                           "path": sanitize_pathname(str(item.get("path") or "")),
                           "case_id": item.get("case_id") if item.get("case_id") in READONLY_CASE_IDS else None}
                          for item in _guard_violations(runner)]
            mutation_violation_total += len(violations)
            classification, exit_code = _fatal_classification(exc.original)
            failure = {
                "classification": classification,
                "message": sanitize_message(exc.original),
            }
            viewport_results.append(PartialReadonlyViewportResult(
                viewport=viewport, browser=runtime_meta, status="FAIL",
                started_at=viewport_started_at, finished_at=iso_now(),
                duration_ms=int((time.perf_counter() - viewport_started) * 1000),
                summary={"pass": counts["PASS"], "fail": counts["FAIL"],
                         "blocked": counts["BLOCKED"], "total": len(results)},
                pre_clean={"status": "PASS", "detail": "readonly_not_required"},
                cleanup={"status": "PASS", "detail": "readonly_not_required"},
                cases=results, violations=violations, fatal_error=failure))
            print_viewport(viewport, results, runner)
            if fatal_error is None:
                fatal_error, fatal_exit_code = failure, exit_code
            else:
                fatal_exit_code = max(fatal_exit_code, exit_code)
        except Exception as exc:
            classification, exit_code = _fatal_classification(exc)
            if fatal_error is None:
                fatal_error = {
                    "classification": classification,
                    "message": sanitize_message(exc),
                }
                fatal_exit_code = exit_code
            else:
                fatal_exit_code = max(fatal_exit_code, exit_code)

    if fatal_error is not None:
        _write_run_result(
            artifact_dir,
            run_id,
            site,
            base_url,
            started_at,
            started,
            viewport_results,
            runtime={"viewports": runtime_by_viewport},
            execution_context=context["identity"] if context else None,
            fatal_error=fatal_error,
        )
        print(f"FATAL_ERROR [{fatal_error['classification']}]: "
              f"{sanitize_message(fatal_error['message'])}")
        return fatal_exit_code

    total_counts = {
        "pass": sum(viewport.summary["pass"] for viewport in viewport_results),
        "fail": sum(viewport.summary["fail"] for viewport in viewport_results),
        "blocked": sum(viewport.summary["blocked"] for viewport in viewport_results),
    }
    total = sum(len(viewport.cases) for viewport in viewport_results)
    overall = (
        "PASS"
        if not mutation_fatal and all(viewport.status == "PASS" for viewport in viewport_results)
        else "FAIL"
    )

    if not _write_run_result(
        artifact_dir,
        run_id,
        site,
        base_url,
        started_at,
        started,
        viewport_results,
        runtime={"viewports": runtime_by_viewport},
        execution_context=context["identity"] if context else None,
        fatal_error=mutation_fatal,
    ):
        return 1

    print("=== Summary ===")
    print()
    for viewport in viewport_results:
        label = "Desktop Chromium" if viewport.viewport == "desktop" else "Mobile WebKit / iPhone 14"
        print(label)
        print(f"PASS:     {viewport.summary['pass']}")
        print(f"FAIL:     {viewport.summary['fail']}")
        print(f"BLOCKED:  {viewport.summary['blocked']}")
        print()
    print("Total")
    print(f"PASS:     {total_counts['pass']}")
    print(f"FAIL:     {total_counts['fail']}")
    print(f"BLOCKED:  {total_counts['blocked']}")
    print(f"TOTAL:    {total}")
    print()
    print(f"Readonly Mutation Violations: {mutation_violation_total}")
    print()
    if mutation_fatal:
        print(
            f"FATAL_ERROR [{mutation_fatal['classification']}]: "
            f"{sanitize_message(mutation_fatal['message'])}"
        )
        print()
    print("Results:")
    print(f"{artifact_display_path(artifact_dir)}/results.json")

    return 0 if overall == "PASS" else 1


if __name__ == "__main__":
    sys.exit(guarded_main(main))
