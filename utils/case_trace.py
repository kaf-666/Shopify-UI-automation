"""Lightweight step timeline for the currently executing failure packet."""

from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Optional

from utils.errors import sanitize_message


MAX_STEPS = 30
_CURRENT: ContextVar[Optional["CaseTrace"]] = ContextVar("smoke_case_trace", default=None)


class CaseTrace:
    def __init__(self) -> None:
        # Use perf_counter: some page tests patch time.monotonic globally.
        self.started = time.perf_counter()
        self.steps: list[dict] = []
        self.recovery_reasons: list[str] = []
        self.recovered = False

    def elapsed_ms(self) -> int:
        return max(0, int((time.perf_counter() - self.started) * 1000))

    def mark_recovered(self, reason: object) -> None:
        self.recovered = True
        value = sanitize_message(str(reason or "RECOVERY")).strip()[:120]
        if value and value not in self.recovery_reasons:
            self.recovery_reasons.append(value)

    def snapshot(self) -> list[dict]:
        return [dict(step) for step in self.steps]


@contextmanager
def case_trace():
    trace = CaseTrace()
    token = _CURRENT.set(trace)
    try:
        yield trace
    finally:
        _CURRENT.reset(token)


def current_trace() -> Optional[CaseTrace]:
    return _CURRENT.get()


@contextmanager
def step(name: str, **fields: Any):
    trace = _CURRENT.get()
    if trace is None:
        yield
        return
    record: dict[str, Any] = {
        "name": str(name),
        "started_ms": trace.elapsed_ms(),
    }
    for key, value in fields.items():
        if isinstance(value, (str, int, float, bool)) or value is None:
            record[key] = sanitize_message(value) if isinstance(value, str) else value
    try:
        yield
    except Exception as exc:
        record["status"] = "FAIL"
        record["error"] = f"{type(exc).__name__}: {sanitize_message(exc)}"
        raise
    else:
        record["status"] = "PASS"
    finally:
        record["duration_ms"] = max(0, trace.elapsed_ms() - int(record["started_ms"]))
        trace.steps.append(record)
        if len(trace.steps) > MAX_STEPS:
            # Keep the first action and the most recent context.
            del trace.steps[1]


def mark_recovered(reason: object) -> None:
    trace = _CURRENT.get()
    if trace is not None:
        trace.mark_recovered(reason)
