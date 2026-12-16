"""Business-control actionability errors and helpers."""

from __future__ import annotations

from utils.errors import sanitize_message


class ElementObscuredError(RuntimeError):
    """A business control could not receive a real pointer click."""

    def __init__(self, label: str, detail: str = ""):
        message = f"{label} obscured: {sanitize_message(detail)}" if detail else f"{label} obscured"
        super().__init__(message)
        self.label = label
