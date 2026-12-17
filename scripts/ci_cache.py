"""Repository-local dependency and Playwright browser cache checks for Jenkins.

Only hashes, fixed status codes and non-secret version metadata are printed.
Any error returns a MISS code so the Jenkins adapter safely falls back to the
normal venv/pip/playwright installation path.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Iterable, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LOCK = PROJECT_ROOT / "requirements.lock.txt"
DEFAULT_VENV = PROJECT_ROOT / ".venv"
DEFAULT_DEPS_MARKER = PROJECT_ROOT / ".ci-cache" / "deps.key"
DEFAULT_BROWSERS_MARKER = PROJECT_ROOT / ".ci-cache" / "browsers.key"
BROWSERS = ("chromium", "webkit")
KEY_VERSION = "ci-cache-v1"


def _lock_bytes(lock_path: Path) -> bytes:
    return Path(lock_path).read_bytes()


def _platform_token() -> str:
    return f"{sys.platform}:{platform.machine()}".lower()


def deps_key(lock_path: Path = DEFAULT_LOCK) -> str:
    digest = hashlib.sha256()
    digest.update(KEY_VERSION.encode("utf-8"))
    digest.update(b"\0deps\0")
    digest.update(_platform_token().encode("utf-8"))
    digest.update(b"\0")
    digest.update(platform.python_version().encode("utf-8"))
    digest.update(b"\0")
    digest.update(_lock_bytes(lock_path))
    return f"deps-{digest.hexdigest()[:32]}"


def _playwright_pin(lock_path: Path) -> str:
    text = Path(lock_path).read_text(encoding="utf-8", errors="replace")
    match = re.search(r"(?m)^playwright==([^\s#]+)", text)
    if match:
        return match.group(1).strip()
    try:
        from importlib import metadata

        return metadata.version("playwright")
    except Exception:
        return "unknown"


def browsers_key(lock_path: Path = DEFAULT_LOCK) -> str:
    digest = hashlib.sha256()
    digest.update(KEY_VERSION.encode("utf-8"))
    digest.update(b"\0browsers\0")
    digest.update(_platform_token().encode("utf-8"))
    digest.update(b"\0")
    digest.update(_playwright_pin(lock_path).encode("utf-8"))
    digest.update(b"\0")
    digest.update(",".join(BROWSERS).encode("utf-8"))
    return f"browsers-{digest.hexdigest()[:32]}"


def venv_python(venv_dir: Path = DEFAULT_VENV) -> Path:
    root = Path(venv_dir)
    if sys.platform.startswith("win"):
        return root / "Scripts" / "python.exe"
    return root / "bin" / "python"


def _read_marker(path: Path) -> Optional[str]:
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _write_marker(path: Path, value: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(value + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, target)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def _marker_matches(marker_path: Path, expected_key: str) -> tuple[bool, str]:
    if not Path(marker_path).is_file():
        return False, "MARKER_MISSING"
    if _read_marker(marker_path) != expected_key:
        return False, "KEY_MISMATCH"
    return True, "OK"


def deps_ready(
    marker_path: Path = DEFAULT_DEPS_MARKER,
    *,
    lock_path: Path = DEFAULT_LOCK,
    venv_dir: Path = DEFAULT_VENV,
    verify_packages: bool = True,
) -> tuple[bool, str, str]:
    try:
        key = deps_key(lock_path)
    except Exception:
        return False, "KEY_ERROR", ""
    matched, reason = _marker_matches(marker_path, key)
    if not matched:
        return False, reason, key
    python = venv_python(venv_dir)
    if not python.is_file():
        return False, "VENV_MISSING", key
    if verify_packages:
        try:
            completed = subprocess.run(
                [str(python), "-m", "pip", "check"],
                cwd=str(PROJECT_ROOT),
                capture_output=True,
                text=True,
                timeout=90,
                check=False,
            )
        except Exception:
            return False, "PIP_CHECK_ERROR", key
        if completed.returncode != 0:
            return False, "PIP_CHECK_FAILED", key
    return True, "OK", key


def save_deps_marker(
    marker_path: Path = DEFAULT_DEPS_MARKER,
    *,
    lock_path: Path = DEFAULT_LOCK,
) -> str:
    key = deps_key(lock_path)
    _write_marker(Path(marker_path), key)
    return key


def browser_install_locations() -> list[Path]:
    """Ask the installed Playwright CLI for its target directories.

    ``install --dry-run`` uses the same registry and platform path rules as
    the real installer, without starting a browser driver (no background
    asyncio task warnings in Jenkins logs).
    """
    completed = subprocess.run(
        [sys.executable, "-m", "playwright", "install", "--dry-run", *BROWSERS],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError("PLAYWRIGHT_DRY_RUN_FAILED")
    locations: list[Path] = []
    for line in completed.stdout.splitlines():
        marker = "Install location:"
        if marker in line:
            value = line.split(marker, 1)[1].strip()
            if value:
                locations.append(Path(value))
    if len(locations) < len(BROWSERS):
        raise RuntimeError("PLAYWRIGHT_DRY_RUN_INCOMPLETE")
    return locations


def browsers_ready(
    marker_path: Path = DEFAULT_BROWSERS_MARKER,
    *,
    lock_path: Path = DEFAULT_LOCK,
    executable_probe=browser_install_locations,
) -> tuple[bool, str, str]:
    try:
        key = browsers_key(lock_path)
    except Exception:
        return False, "KEY_ERROR", ""
    matched, reason = _marker_matches(marker_path, key)
    if not matched:
        return False, reason, key
    try:
        paths = list(executable_probe())
    except Exception:
        return False, "BROWSER_PROBE_ERROR", key
    if len(paths) < len(BROWSERS) or any(
        not Path(path).is_dir() or not any(Path(path).iterdir()) for path in paths
    ):
        return False, "BROWSER_MISSING", key
    return True, "OK", key


def save_browsers_marker(
    marker_path: Path = DEFAULT_BROWSERS_MARKER,
    *,
    lock_path: Path = DEFAULT_LOCK,
) -> str:
    key = browsers_key(lock_path)
    _write_marker(Path(marker_path), key)
    return key


def _emit(prefix: str, hit: bool, reason: str, key: str) -> int:
    state = "HIT" if hit else "MISS"
    suffix = f" reason={reason}" if not hit else ""
    print(f"{prefix}: {state} key={key or 'UNAVAILABLE'}{suffix}")
    return 0 if hit else 1


def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=(
            "deps-key",
            "deps-check",
            "deps-save",
            "browsers-key",
            "browsers-check",
            "browsers-save",
        ),
    )
    parser.add_argument("--lock", default=str(DEFAULT_LOCK))
    parser.add_argument("--venv", default=str(DEFAULT_VENV))
    parser.add_argument("--marker", default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)
    lock_path = Path(args.lock)
    try:
        if args.command == "deps-key":
            print(deps_key(lock_path))
            return 0
        if args.command == "browsers-key":
            print(browsers_key(lock_path))
            return 0
        if args.command == "deps-check":
            marker = Path(args.marker) if args.marker else DEFAULT_DEPS_MARKER
            hit, reason, key = deps_ready(marker, lock_path=lock_path, venv_dir=Path(args.venv))
            return _emit("deps_cache", hit, reason, key)
        if args.command == "deps-save":
            marker = Path(args.marker) if args.marker else DEFAULT_DEPS_MARKER
            print(f"deps_cache: SAVED key={save_deps_marker(marker, lock_path=lock_path)}")
            return 0
        if args.command == "browsers-check":
            marker = Path(args.marker) if args.marker else DEFAULT_BROWSERS_MARKER
            hit, reason, key = browsers_ready(marker, lock_path=lock_path)
            return _emit("browsers_cache", hit, reason, key)
        if args.command == "browsers-save":
            marker = Path(args.marker) if args.marker else DEFAULT_BROWSERS_MARKER
            print(f"browsers_cache: SAVED key={save_browsers_marker(marker, lock_path=lock_path)}")
            return 0
    except Exception:
        prefix = "deps_cache" if args.command.startswith("deps") else "browsers_cache"
        print(f"{prefix}: MISS reason=CACHE_ERROR")
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
