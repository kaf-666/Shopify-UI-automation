"""Website Smoke V1 入口：三条购买 Journey 的日常编排 Smoke。

用法：
    python scripts/run_website_smoke_v1.py                   # both, settings.default_site
    python scripts/run_website_smoke_v1.py --viewport desktop
    python scripts/run_website_smoke_v1.py --viewport mobile
    python scripts/run_website_smoke_v1.py --site mondressy --viewport both
    python scripts/run_website_smoke_v1.py --viewport both --traffic-inventory
    python scripts/run_website_smoke_v1.py --viewport both --traffic-inventory \
        --traffic-reduction telemetry-v1

产物：
    artifacts/website-smoke-v1/<site>/<run_id>/results.json
    artifacts/website-smoke-v1/<site>/<run_id>/<viewport>/<CASE_ID>-failure.png

执行模型：
    每 viewport 一个 BrowserContext，顺序执行 Direct -> Search -> Browse
    Journey（19 或 22 Cases / viewport）；Direct 覆盖站点配置的 2–3 个
    固定商品样本，Browse 结束于 Checkout，最终清理后销毁 Context。
    Desktop / Mobile 顺序执行，不并行。

退出码：0 = 全部 PASS，1 = 任一 FAIL/BLOCKED，2 = 非法视口。
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlsplit

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from pages.base_page import BasePage
from tests.website_smoke_v1_cases import WebsiteSmokeV1Runner
from utils.smoke_case_contract import website_case_ids
from utils.artifacts import (
    artifact_display_path,
    canonical_site_name,
    site_scoped_artifact_dir,
)
from utils.browser import close_browser, create_browser, load_settings
from utils.config import resolve_url
from utils.errors import CliConfigError, sanitize_message
from utils.safe_artifact_write import write_run_json, write_run_text
from utils.alert import build_alert_text
from utils.junit import build_junit_xml
from utils.run_summary import write_summary
from utils.run_context import load_context, claim_context
from utils.result import (
    ResultWriteError,
    RunResult,
    ViewportResult,
    iso_now,
    make_run_id,
    write_results_json,
)
from utils.readonly_mutation_guard import (
    TransactionalMutationPolicy,
    merge_transactional_mutation_summaries,
    missing_transactional_mutation_summary,
)
from utils.mutation_fingerprint import format_mutation_fingerprint_report
from utils.site_config_validator import WEBSITE_SMOKE_V1, validate_site_config
from utils.suite_runner import guarded_main
from utils.request_boundary import (
    TRANSPORT_EXPERIMENT_STATIC_CACHE_V1,
    configure_transport_experiment,
)
from utils.traffic_inventory import TrafficInventory
from utils.traffic_reduction import (
    EXPERIMENT_TELEMETRY_V1,
    TrafficReductionPolicy,
    create_traffic_reduction_policy,
)

ARTIFACT_ROOT = PROJECT_ROOT / "artifacts" / "website-smoke-v1"


def _runner_mutation_summary(runner) -> dict:
    """Return a normalized policy summary, including legacy test doubles."""
    method = getattr(runner, "mutation_summary", None)
    if callable(method):
        value = method()
        if (isinstance(value, dict) and value.get("mode") == "TRANSACTIONAL_SAFE"
                and value.get("status") in {"PASS", "FAIL"}
                and value.get("audit_status") in (None, "MISSING")
                and all(type(value.get(key)) is int and value[key] >= 0 for key in (
                    "expected_mutation", "unexpected_mutation", "high_risk_mutation", "blocked_mutation"))
                and isinstance(value.get("by_path"), list)
                and (value.get("audit_status") == "MISSING" or value["status"] == (
                    "FAIL" if value["unexpected_mutation"] or value["high_risk_mutation"] else "PASS"))
                and (value.get("audit_status") != "MISSING" or value["status"] == "FAIL")):
            return value
    return missing_transactional_mutation_summary()


def _traffic_first_party_hosts(site_config: dict, base_url: str) -> tuple[str, ...]:
    """Use the active site's explicit allowlist for observation classification."""
    access = site_config.get("access") or {}
    raw_hosts = access.get("allowed_hosts") if isinstance(access, dict) else None
    hosts = tuple(
        str(host).strip().lower()
        for host in (raw_hosts or [])
        if str(host).strip()
    )
    if hosts:
        return hosts
    host = (urlsplit(base_url).hostname or "").lower()
    if host:
        return (host,)
    raise CliConfigError("unable to derive first-party hosts", category="INVALID_ACCESS_CONFIG")


class PartialViewportFailure(Exception):
    """Carry in-memory state through finally without inventing Case results."""
    def __init__(self, runner, metadata, original):
        super().__init__("FULL_VIEWPORT_FATAL")
        self.runner, self.metadata, self.original = runner, metadata, original


class PartialViewportResult(ViewportResult):
    def to_dict(self):
        return {**super().to_dict(), "partial": True}


def _build_viewport_result(
    vp, results, runner, metadata, started_at, started, *, partial=False,
    fatal_error=None,
):
    counts = count_statuses(results)
    mutation = _runner_mutation_summary(runner)
    expected_ids = tuple(getattr(runner, "expected_case_ids", None)
                         or website_case_ids(getattr(runner, "sample_slots", (1, 2, 3))))
    passed = (not partial and tuple(getattr(case, "case_id", None) for case in results) == expected_ids
              and counts["PASS"] == len(expected_ids)
              and counts["FAIL"] == counts["BLOCKED"] == 0
              and runner.pre_clean_status == runner.cleanup_status == "PASS"
              and mutation.get("status") == "PASS")
    cls = PartialViewportResult if partial else ViewportResult
    return cls(
        viewport=vp, browser=metadata, status="PASS" if passed else "FAIL",
        started_at=started_at, finished_at=iso_now(),
        duration_ms=int((time.perf_counter() - started) * 1000),
        summary={"pass": counts["PASS"], "fail": counts["FAIL"],
                 "blocked": counts["BLOCKED"], "total": len(results)},
        pre_clean={"status": runner.pre_clean_status, "detail": runner.pre_clean_error or "PASS"},
        cleanup={"status": runner.cleanup_status,
                 "detail": runner.cleanup_error or runner.cleanup_detail,
                 "journeys": runner.cleanup_reports, "audit_path": runner.cleanup_artifact,
                 **(runner.cleanup_contract_snapshot() if hasattr(runner, "cleanup_contract_snapshot") else {})},
        cases=results, mutation_summary=mutation, fatal_error=fatal_error,
    )


def run_viewport(
    viewport: str,
    artifact_dir: Path,
    traffic_inventory: Optional[TrafficInventory] = None,
    traffic_reduction: Optional[TrafficReductionPolicy] = None,
    site_name: Optional[str] = None,
    mutation_policy: Optional[TransactionalMutationPolicy] = None,
    transport_experiment: Optional[str] = None,
) -> Tuple[List, WebsiteSmokeV1Runner, dict]:
    runtime = create_browser(viewport, site_name=site_name)
    runner = None
    try:
        if transport_experiment:
            configure_transport_experiment(runtime.context, transport_experiment)
        if traffic_reduction is not None:
            # Signed Request was registered by create_browser(). This handler
            # is intentionally registered second and falls back on non-match.
            traffic_reduction.attach(runtime.context)
        if traffic_inventory is not None:
            try:
                traffic_inventory.attach_context(runtime.context, viewport, runtime.page)
            except Exception as exc:  # observation must not affect business execution
                traffic_inventory.record_error("attach_context", exc)
        if mutation_policy is not None:
            # Register after Signed Request, traffic reduction, and inventory
            # so expected mutations fall through the complete route chain,
            # while high-risk requests are aborted before reaching Shopify.
            mutation_policy.attach(runtime.context)
        runtime_meta = runtime.metadata()
        if transport_experiment:
            runtime_meta["transport_experiment"] = {
                "experiment": transport_experiment,
                "enabled": True,
            }
        if traffic_reduction is not None and traffic_reduction.enabled:
            runtime_meta["traffic_reduction"] = traffic_reduction.runtime_summary()
        site = runtime.site_config or BasePage.load_site_config(site_name=runtime.site_name)
        runner = WebsiteSmokeV1Runner(
            runtime,
            site,
            viewport,
            artifact_dir=artifact_dir,
            traffic_inventory=traffic_inventory,
            mutation_policy=mutation_policy,
        )
        runtime_meta["direct_slots"] = list(runner.sample_slots)
        runtime_meta["direct_samples"] = [
            {"slot": item["slot"], "option_model": item["option_model"],
             "option_profile": item.get("option_profile_name") or None}
            for item in runner.full_samples
        ]
        try:
            results = runner.run_all()
            from utils.request_boundary import assert_request_boundary_clean, complete_request_navigation
            complete_request_navigation(runtime.context)
            assert_request_boundary_clean(runtime.context)
        except Exception as exc:
            raise PartialViewportFailure(runner, runtime_meta, exc) from None
        return results, runner, runtime_meta
    finally:
        if runner is not None:
            try:
                snapshot = getattr(runner, "resolved_samples_snapshot", None)
                if callable(snapshot):
                    runtime_meta["direct_samples_resolved"] = snapshot()
            except Exception:
                pass
            # Finish and persist the cleanup audit while its session and
            # mutation policy still exist, including early/fatal runner exits.
            try:
                runner.finalize_cleanup()
            except Exception:
                from utils.cart_cleanup import cleanup_report
                report = cleanup_report("browse", viewport)
                report["safe_error_code"] = "FINAL_CLEANUP_UNAVAILABLE"
                runner.cleanup_reports = [r for r in runner.cleanup_reports if r["journey"] != "browse"]
                runner.cleanup_reports.append(report)
                runner.cleanup_status = ("FAIL" if any(r["status"] == "FAIL" for r in runner.cleanup_reports)
                                         else "BLOCKED")
                runner.cleanup_error = "FINAL_CLEANUP_UNAVAILABLE"
            try:
                relative = f"{viewport}/cart-cleanup.json"
                write_run_json({
                    "viewport": viewport, "status": runner.cleanup_status,
                    "journeys": runner.cleanup_reports,
                    "mutation_summary": runner.mutation_summary(),
                    **runner.cleanup_contract_snapshot(),
                }, artifact_dir, relative)
                runner.cleanup_artifact = relative
            except Exception:
                runner.cleanup_status = "FAIL"
                runner.cleanup_error = "CLEANUP_AUDIT_WRITE_FAILED"
        pending_failure = sys.exc_info()[0] is not None
        try:
            close_browser(runtime)
        except Exception as exc:
            if not pending_failure:
                if runner is not None:
                    raise PartialViewportFailure(runner, runtime_meta, exc) from None
                raise
            # A teardown error must not replace the already propagating failure.
        finally:
            runtime_meta.update(runtime.metadata())
            if mutation_policy is not None:
                mutation_policy.detach()


def print_viewport(viewport: str, results: List, runner: Optional[WebsiteSmokeV1Runner] = None) -> None:
    print(f"[{viewport.title()} / {'Chromium' if viewport == 'desktop' else 'WebKit + iPhone 14'}]")
    counts = {"PASS": 0, "FAIL": 0, "BLOCKED": 0}
    for r in results:
        counts[r.status] += 1
        print(f"{r.case_id:<20} {r.status:<8} {r.name}")
        if r.detail:
            print(f"{'':<20} {'':<8} {sanitize_message(r.detail)}")
    print(f"{'':<20} PASS={counts['PASS']} FAIL={counts['FAIL']} BLOCKED={counts['BLOCKED']} TOTAL={len(results)}")
    if runner is not None:
        print(
            f"{'':<20} Pre-clean: {runner.pre_clean_status} | Cleanup: {runner.cleanup_status} "
            f"| Search recovery: {runner.search_recovery_used} | CF interruption: {runner.cf_interruption}"
        )
        mutation = _runner_mutation_summary(runner)
        print(
            f"{'':<20} Mutation: {mutation.get('status')} "
            f"EXPECTED={mutation.get('expected_mutation', 0)} "
            f"KNOWN_BLOCKED_SIDE_EFFECT={mutation.get('known_blocked_side_effect', 0)} "
            f"UNEXPECTED={mutation.get('unexpected_mutation', 0)} "
            f"HIGH_RISK={mutation.get('high_risk_mutation', 0)}"
        )
    print()


def print_mutation_fingerprints(mutation_summary: dict) -> None:
    """Print safe endpoint fingerprints only for a failed mutation gate."""
    for line in format_mutation_fingerprint_report(mutation_summary):
        print(line)


def print_known_blocked_side_effects(mutation_summary: dict) -> None:
    """Print fixed safe summaries for explicitly recognized blocked effects."""
    rows = mutation_summary.get("by_path") if isinstance(mutation_summary, dict) else None
    if not isinstance(rows, list):
        return
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("classification") != TransactionalMutationPolicy.KNOWN_BLOCKED_SIDE_EFFECT:
            continue
        print(
            "KNOWN_BLOCKED_SIDE_EFFECT "
            f"method={row.get('method', 'UNKNOWN')} "
            f"path={row.get('sanitized_path', row.get('path', '/'))} "
            f"reason={row.get('reason', 'REDACTED')} "
            f"recognized={str(row.get('recognized') is True).lower()} "
            f"blocked={str(row.get('blocked') is True).lower()} "
            f"sent={str(row.get('allowed_to_send') is True).lower()} "
            f"gating_failure={str(row.get('gating_failure') is True).lower()} "
            f"desktop_count={row.get('desktop_count', 'UNKNOWN')} "
            f"mobile_count={row.get('mobile_count', 'UNKNOWN')} "
            f"total_count={row.get('count', 'UNKNOWN')}"
        )


def count_statuses(results: List) -> Dict[str, int]:
    return {s: sum(1 for r in results if r.status == s) for s in ("PASS", "FAIL", "BLOCKED")}


def _write_run_result(
    artifact_dir: Path,
    run_id: str,
    site: str,
    base_url: str,
    started_at: str,
    started: float,
    viewports: List[ViewportResult],
    runtime: Optional[dict] = None,
    mutation_summary: Optional[dict] = None,
    fatal_error: Optional[dict] = None,
    execution_context: Optional[dict] = None,
) -> bool:
    """统一写正常 / partial / fatal results.json。"""
    counts = {
        "pass": sum(v.summary.get("pass", 0) for v in viewports),
        "fail": sum(v.summary.get("fail", 0) for v in viewports),
        "blocked": sum(v.summary.get("blocked", 0) for v in viewports),
    }
    total = sum(v.summary.get("total", 0) for v in viewports)
    result = RunResult(
        run_id=run_id,
        site=site,
        base_url=base_url,
        started_at=started_at,
        finished_at=iso_now(),
        duration_ms=int((time.perf_counter() - started) * 1000),
        overall_status="PASS" if not fatal_error and all(v.status == "PASS" for v in viewports) else "FAIL",
        runtime=runtime or {},
        summary={**counts, "total": total},
        viewports=viewports,
        mutation_summary=mutation_summary,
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
                build_junit_xml(result.to_dict(), suite="website_smoke_v1"),
                artifact_dir,
                "junit.xml",
            )
        except ResultWriteError as exc:
            print(f"JUNIT_WRITE_FAILURE: {sanitize_message(exc)}")
        write_summary(result.to_dict(), artifact_dir, suite="website_smoke_v1")
        return True
    except ResultWriteError as exc:
        print(f"RESULT_WRITE_FAILURE: {sanitize_message(exc)}")
        return False


def _fatal_classification(exc: BaseException) -> tuple[str, int]:
    """把异常映射为 results classification 与 Exit Code。"""
    if isinstance(exc, CliConfigError):
        return getattr(exc, "category", "CONFIG_ERROR"), 2
    return "RUNTIME_ERROR", 1


def _write_traffic_inventory(
    inventory: Optional[TrafficInventory], artifact_dir: Path
) -> None:
    """Persist the optional observer without changing the business exit contract."""
    if inventory is None:
        return
    try:
        traffic_dir = artifact_dir / "traffic"
        summary = inventory.write_artifacts(traffic_dir)
        print()
        print(inventory.console_summary(summary), end="")
        print()
        print("Traffic Artifacts:")
        for name in ("requests.jsonl", "summary.json", "summary.txt"):
            print(f"{artifact_display_path(artifact_dir)}/traffic/{name}")
    except Exception as exc:  # observation output cannot change business exit status
        try:
            inventory.record_error("console_output", exc)
        except Exception:
            pass
        print("Traffic Inventory: ERROR (business result unchanged)")


def _write_traffic_reduction(
    policy: TrafficReductionPolicy, artifact_dir: Path
) -> None:
    """Persist the opt-in experiment's aggregate blocking summary."""
    if not policy.enabled:
        return
    try:
        path = artifact_dir / "traffic" / "blocking-summary.json"
        write_run_json(policy.build_summary(), artifact_dir, "traffic/blocking-summary.json")
        print("Traffic Reduction Artifact:")
        print(f"{artifact_display_path(artifact_dir)}/traffic/{path.name}")
    except Exception as exc:
        print(f"TRAFFIC_REDUCTION_ARTIFACT_FAILURE: {sanitize_message(exc)}")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Website Smoke V1")
    parser.add_argument("--run-id", help="explicit unique invocation ID")
    parser.add_argument("--run-context", help="prepared CI run_context.json (project-relative)")
    parser.add_argument("--viewport", choices=["desktop", "mobile", "both"], default="both")
    parser.add_argument(
        "--site",
        default=None,
        help="site name (default: settings.default_site)",
    )
    parser.add_argument(
        "--traffic-inventory",
        action="store_true",
        help="attach the read-only request inventory observer (default: off)",
    )
    parser.add_argument(
        "--traffic-reduction",
        choices=[EXPERIMENT_TELEMETRY_V1],
        default=None,
        help="opt-in request reduction experiment (default: off)",
    )
    parser.add_argument(
        "--transport-experiment",
        choices=[TRANSPORT_EXPERIMENT_STATIC_CACHE_V1],
        default=None,
        help="opt-in transport experiment (default: off)",
    )
    args = parser.parse_args(argv)  # argparse exits 2 on invalid choice
    if args.traffic_reduction and not args.traffic_inventory:
        parser.error("--traffic-reduction requires --traffic-inventory")
    if args.transport_experiment and not args.traffic_inventory:
        parser.error("--transport-experiment requires --traffic-inventory")

    run_id = args.run_id or make_run_id()
    context = None
    started_at = iso_now()
    started = time.perf_counter()
    site = ""
    base_url = ""
    artifact_dir: Optional[Path] = None
    vp_results: List[ViewportResult] = []
    runtime_by_viewport: Dict[str, dict] = {}
    mutation_summaries: List[dict] = []

    try:
        if args.run_context:
            context = load_context(args.run_context, workspace=PROJECT_ROOT)
            run_id = args.run_id or context["identity"]["run_id"]
        settings = load_settings()
        requested_site = args.site if args.site is not None else str(settings.get("default_site") or "")
        site = canonical_site_name(requested_site)
        site_cfg = validate_site_config(site, suite=WEBSITE_SMOKE_V1)
        base_url = resolve_url(site_cfg.get("base_url"), "site.base_url")
        artifact_dir = site_scoped_artifact_dir(ARTIFACT_ROOT, site, run_id)
    except Exception as exc:
        classification, exit_code = _fatal_classification(exc)
        print(f"FATAL_ERROR [{classification}]: {sanitize_message(exc)}")
        return exit_code

    try:
        if context is not None:
            artifact_dir = claim_context(context, suite=WEBSITE_SMOKE_V1, site=site,
                                         viewport=args.viewport, run_id=run_id, workspace=PROJECT_ROOT)
        else:
            artifact_dir.mkdir(parents=True, exist_ok=False)
    except (OSError, CliConfigError, ResultWriteError) as exc:
        print(f"ARTIFACT_DIRECTORY_FAILURE: {sanitize_message(exc)}")
        return 2

    traffic_inventory = (
        TrafficInventory(first_party_hosts=_traffic_first_party_hosts(site_cfg, base_url))
        if args.traffic_inventory
        else None
    )
    traffic_reduction = create_traffic_reduction_policy(args.traffic_reduction)

    from utils.suite_runner import register_fatal_context
    register_fatal_context(artifact_dir=artifact_dir, run_id=run_id, site=site,
                           suite="website_smoke_v1", base_url=base_url,
                           viewports=vp_results, started_at=started_at, started=started,
                           execution_context=context["identity"] if context else None)
    viewports = ["desktop", "mobile"] if args.viewport == "both" else [args.viewport]

    print(f"=== {site} Website Smoke V1 ===")
    print()
    fatal_error = None
    fatal_exit_code = 0
    for vp in viewports:
        vp_started_ts = iso_now()
        vp_started = time.perf_counter()
        mutation_policy = TransactionalMutationPolicy(
            _traffic_first_party_hosts(site_cfg, base_url),
            canonical_origin=base_url,
        )
        try:
            results, runner, runtime_meta = run_viewport(
                vp,
                artifact_dir,
                traffic_inventory=traffic_inventory,
                traffic_reduction=traffic_reduction,
                site_name=site,
                mutation_policy=mutation_policy,
                transport_experiment=args.transport_experiment,
            )
            runtime_by_viewport[vp] = runtime_meta
            viewport_result = _build_viewport_result(
                vp, results, runner, runtime_meta, vp_started_ts, vp_started)
            mutation_summaries.append(viewport_result.mutation_summary)
            vp_results.append(viewport_result)
            print_viewport(vp, results, runner)
        except PartialViewportFailure as exc:
            # Preserve this viewport's partial cases, then continue with the
            # remaining viewport instead of dropping its independent result.
            runner, runtime_meta = exc.runner, exc.metadata
            runtime_by_viewport[vp] = runtime_meta
            classification, exit_code = _fatal_classification(exc.original)
            failure = {
                "classification": classification,
                "message": sanitize_message(exc.original),
            }
            partial = _build_viewport_result(
                vp, list(runner.results.values()), runner, runtime_meta,
                vp_started_ts, vp_started, partial=True, fatal_error=failure)
            vp_results.append(partial)
            mutation_summaries.append(partial.mutation_summary)
            print_viewport(vp, list(runner.results.values()), runner)
            if fatal_error is None:
                fatal_error, fatal_exit_code = failure, exit_code
            else:
                fatal_exit_code = max(fatal_exit_code, exit_code)
        except Exception as exc:
            # Startup/creation failure: retain other viewports but do not
            # invent cases for the viewport that never started.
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
        partial_mutation_summary = merge_transactional_mutation_summaries(mutation_summaries)
        print_mutation_fingerprints(partial_mutation_summary)
        print_known_blocked_side_effects(partial_mutation_summary)
        _write_run_result(
            artifact_dir,
            run_id,
            site,
            base_url,
            started_at,
            started,
            vp_results,
            runtime={"viewports": runtime_by_viewport},
            execution_context=context["identity"] if context else None,
            mutation_summary=partial_mutation_summary,
            fatal_error=fatal_error,
        )
        print(
            f"FATAL_ERROR [{fatal_error['classification']}]: "
            f"{sanitize_message(fatal_error['message'])}"
        )
        _write_traffic_inventory(traffic_inventory, artifact_dir)
        _write_traffic_reduction(traffic_reduction, artifact_dir)
        return fatal_exit_code

    total_counts = {
        "pass": sum(v.summary["pass"] for v in vp_results),
        "fail": sum(v.summary["fail"] for v in vp_results),
        "blocked": sum(v.summary["blocked"] for v in vp_results),
    }
    total = sum(len(v.cases) for v in vp_results)
    mutation_summary = merge_transactional_mutation_summaries(mutation_summaries)
    overall = (
        "PASS"
        if all(v.status == "PASS" for v in vp_results)
        and mutation_summary.get("status") == "PASS"
        else "FAIL"
    )

    if not _write_run_result(
        artifact_dir,
        run_id,
        site,
        base_url,
        started_at,
        started,
        vp_results,
        runtime={"viewports": runtime_by_viewport},
        execution_context=context["identity"] if context else None,
        mutation_summary=mutation_summary,
    ):
        print_mutation_fingerprints(mutation_summary)
        _write_traffic_inventory(traffic_inventory, artifact_dir)
        _write_traffic_reduction(traffic_reduction, artifact_dir)
        return 1

    print("=== Summary ===")
    print()
    for v in vp_results:
        label = "Desktop Chromium" if v.viewport == "desktop" else "Mobile WebKit / iPhone 14"
        print(label)
        print(f"PASS:     {v.summary['pass']}")
        print(f"FAIL:     {v.summary['fail']}")
        print(f"BLOCKED:  {v.summary['blocked']}")
        print()
    print("Total")
    print(f"PASS:     {total_counts['pass']}")
    print(f"FAIL:     {total_counts['fail']}")
    print(f"BLOCKED:  {total_counts['blocked']}")
    print(f"TOTAL:    {total}")
    print()
    print("Mutation")
    print(f"MODE:             {mutation_summary['mode']}")
    print(f"STATUS:           {mutation_summary['status']}")
    print(f"EXPECTED_MUTATION:{mutation_summary['expected_mutation']}")
    print(f"KNOWN_BLOCKED_SIDE_EFFECT: {mutation_summary.get('known_blocked_side_effect', 0)}")
    print(f"UNEXPECTED_MUTATION: {mutation_summary['unexpected_mutation']}")
    print(f"HIGH_RISK_MUTATION:  {mutation_summary['high_risk_mutation']}")
    print(f"BLOCKED_MUTATION:    {mutation_summary['blocked_mutation']}")
    print()
    print_mutation_fingerprints(mutation_summary)
    print_known_blocked_side_effects(mutation_summary)
    if mutation_summary.get("unexpected_mutation", 0) or mutation_summary.get("high_risk_mutation", 0):
        print()
    print("Results:")
    print(f"{artifact_display_path(artifact_dir)}/results.json")

    _write_traffic_inventory(traffic_inventory, artifact_dir)
    _write_traffic_reduction(traffic_reduction, artifact_dir)

    return 0 if overall == "PASS" else 1


if __name__ == "__main__":
    sys.exit(guarded_main(main))
