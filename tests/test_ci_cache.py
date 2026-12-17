"""Offline tests for the repository-local Jenkins cache helper."""

from __future__ import annotations

import subprocess
from pathlib import Path

import scripts.ci_cache as cache


def _fake_run(returncode: int):
    def run(*_args, **_kwargs):
        return subprocess.CompletedProcess(
            args=[], returncode=returncode, stdout="", stderr=""
        )
    return run


def test_dependency_key_tracks_lock_python_platform_and_is_deterministic(tmp_path, monkeypatch):
    lock = tmp_path / "requirements.lock.txt"
    lock.write_text("playwright==1.62.0\n", encoding="utf-8")
    first = cache.deps_key(lock)
    assert first == cache.deps_key(lock)

    lock.write_text("playwright==1.62.1\n", encoding="utf-8")
    second = cache.deps_key(lock)
    assert second != first

    monkeypatch.setattr(cache.platform, "python_version", lambda: "9.9.9")
    assert cache.deps_key(lock) != second


def test_deps_marker_lifecycle_and_hit_reasons(tmp_path, monkeypatch):
    lock = tmp_path / "requirements.lock.txt"
    lock.write_text("playwright==1.62.0\n", encoding="utf-8")
    marker = tmp_path / "ci-cache" / "deps.key"
    venv = tmp_path / "venv"
    fake_python = venv / cache.venv_python(Path("venv")).relative_to("venv")
    fake_python.parent.mkdir(parents=True)
    fake_python.write_text("fake", encoding="utf-8")
    monkeypatch.setattr(cache, "venv_python", lambda _venv: fake_python)

    ready, reason, key = cache.deps_ready(marker, lock_path=lock, venv_dir=venv)
    assert (ready, reason, key) == (False, "MARKER_MISSING", key)
    assert key == cache.deps_key(lock)

    saved_key = cache.save_deps_marker(marker, lock_path=lock)
    assert saved_key == key
    assert marker.read_text(encoding="utf-8").strip() == key

    monkeypatch.setattr(cache.subprocess, "run", _fake_run(0))
    ready, reason, key = cache.deps_ready(marker, lock_path=lock, venv_dir=venv)
    assert (ready, reason, key) == (True, "OK", key)

    monkeypatch.setattr(cache.subprocess, "run", _fake_run(1))
    ready, reason, _ = cache.deps_ready(marker, lock_path=lock, venv_dir=venv)
    assert (ready, reason) == (False, "PIP_CHECK_FAILED")

    monkeypatch.setattr(cache.subprocess, "run", _fake_run(0))
    lock.write_text("playwright==1.62.1\n", encoding="utf-8")
    ready, reason, _ = cache.deps_ready(marker, lock_path=lock, venv_dir=venv)
    assert (ready, reason) == (False, "KEY_MISMATCH")

    cache.save_deps_marker(marker, lock_path=lock)
    monkeypatch.setattr(cache, "venv_python", lambda _venv: tmp_path / "missing-python")
    ready, reason, _ = cache.deps_ready(marker, lock_path=lock, venv_dir=venv)
    assert (ready, reason) == (False, "VENV_MISSING")


def test_browser_marker_lifecycle_and_probe_failures(tmp_path, monkeypatch):
    lock = tmp_path / "requirements.lock.txt"
    lock.write_text("playwright==1.62.0\n", encoding="utf-8")
    marker = tmp_path / "ci-cache" / "browsers.key"
    browser_dir = tmp_path / "browser-cache"
    browser_dir.mkdir()
    (browser_dir / "chrome.exe").write_text("x", encoding="utf-8")
    probe = lambda: [browser_dir, browser_dir]

    ready, reason, key = cache.browsers_ready(
        marker, lock_path=lock, executable_probe=probe
    )
    assert (ready, reason, key) == (False, "MARKER_MISSING", key)

    saved = cache.save_browsers_marker(marker, lock_path=lock)
    ready, reason, key = cache.browsers_ready(
        marker, lock_path=lock, executable_probe=probe
    )
    assert ready is True and reason == "OK" and key == saved

    ready, reason, _ = cache.browsers_ready(
        marker,
        lock_path=lock,
        executable_probe=lambda: [tmp_path / "missing", tmp_path / "missing"],
    )
    assert (ready, reason) == (False, "BROWSER_MISSING")

    ready, reason, _ = cache.browsers_ready(
        marker,
        lock_path=lock,
        executable_probe=lambda: [browser_dir],
    )
    assert (ready, reason) == (False, "BROWSER_MISSING")

    def fail_probe():
        raise RuntimeError("probe failed")

    ready, reason, _ = cache.browsers_ready(
        marker, lock_path=lock, executable_probe=fail_probe
    )
    assert (ready, reason) == (False, "BROWSER_PROBE_ERROR")

    lock.write_text("playwright==1.62.1\n", encoding="utf-8")
    ready, reason, _ = cache.browsers_ready(
        marker, lock_path=lock, executable_probe=probe
    )
    assert (ready, reason) == (False, "KEY_MISMATCH")


def test_cli_emits_fixed_safe_statuses_and_exit_codes(tmp_path, capsys, monkeypatch):
    lock = tmp_path / "requirements.lock.txt"
    lock.write_text("playwright==1.62.0\n", encoding="utf-8")
    marker = tmp_path / "deps.key"
    assert cache.main(["deps-check", "--lock", str(lock), "--marker", str(marker)]) == 1
    out = capsys.readouterr().out
    assert "deps_cache: MISS" in out and "MARKER_MISSING" in out

    assert cache.main(["deps-save", "--lock", str(lock), "--marker", str(marker)]) == 0
    capsys.readouterr()

    fake_python = tmp_path / "python"
    fake_python.write_text("fake", encoding="utf-8")
    monkeypatch.setattr(cache, "venv_python", lambda _venv: fake_python)
    monkeypatch.setattr(cache.subprocess, "run", _fake_run(0))
    assert cache.main(["deps-check", "--lock", str(lock), "--marker", str(marker)]) == 0
    out = capsys.readouterr().out
    assert "deps_cache: HIT" in out and "key=deps-" in out

    assert cache.main(["browsers-key", "--lock", str(lock)]) == 0
    assert capsys.readouterr().out.strip().startswith("browsers-")
