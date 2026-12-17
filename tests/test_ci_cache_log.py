"""Offline acceptance checks for Jenkins cache log evidence."""

from __future__ import annotations

from scripts import validate_ci_cache_log as log_check


def test_cold_and_warm_logs_pass(tmp_path, capsys):
    cold = tmp_path / "cold.log"
    cold.write_text(
        "deps_cache: MISS key=deps-x reason=MARKER_MISSING\n"
        "Dependency cache: MISS\n"
        "browsers_cache: MISS key=browsers-x reason=MARKER_MISSING\n"
        "Playwright browser cache: MISS\n",
        encoding="utf-8",
    )
    assert log_check.main(["--mode", "cold", "--log", str(cold)]) == 0
    assert "PASS" in capsys.readouterr().out

    warm = tmp_path / "warm.log"
    warm.write_text(
        "deps_cache: HIT key=deps-x\nDependency cache: HIT\n"
        "browsers_cache: HIT key=browsers-x\nPlaywright browser cache: HIT\n",
        encoding="utf-8",
    )
    assert log_check.main(["--mode", "warm", "--log", str(warm)]) == 0
    assert "deps=HIT browsers=HIT" in capsys.readouterr().out


def test_warm_miss_and_missing_lines_fail_with_sanitized_output(tmp_path, capsys):
    log = tmp_path / "warm.log"
    log.write_text(
        "Dependency cache: MISS\nPlaywright browser cache: MISS\n"
        "deps_cache: MISS key=deps-x reason=PIP_CHECK_FAILED\n",
        encoding="utf-8",
    )
    assert log_check.main(["--mode", "warm", "--log", str(log)]) == 1
    out = capsys.readouterr().out
    assert "WARM_DEPS_CACHE_MISS" in out and "WARM_BROWSERS_CACHE_MISS" in out
    assert "PIP_CHECK_FAILED" in out

    missing = tmp_path / "missing.log"
    missing.write_text("no cache markers here", encoding="utf-8")
    assert log_check.main(["--mode", "any", "--log", str(missing)]) == 1
    out = capsys.readouterr().out
    assert "DEPS_CACHE_LINE_MISSING" in out and "BROWSERS_CACHE_LINE_MISSING" in out


def test_cold_log_rejects_unexpected_hit_and_marker_save_warning(tmp_path):
    log = tmp_path / "cold.log"
    log.write_text(
        "Dependency cache: HIT\nPlaywright browser cache: MISS\n"
        "WARN: dependency cache marker not saved; next build will reinstall\n",
        encoding="utf-8",
    )
    ok, result, problems = log_check.validate(log.read_text(encoding="utf-8"), mode="cold")
    assert ok is False
    assert result["deps"] == "HIT"
    assert "COLD_DEPS_UNEXPECTED_HIT" in problems
    assert "CACHE_MARKER_SAVE_WARNING" in problems
