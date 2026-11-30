"""Uniform structured errors for Runweld v8."""

from __future__ import annotations


class RunweldError(Exception):
    """Structured user-facing refusal with an error code and recovery hint."""

    def __init__(self, code: str, message: str, fix: str | None = None, *, exit_code: int = 1):
        super().__init__(message)
        self.code = code
        self.message = message
        self.fix = fix
        self.exit_code = exit_code

    def format(self) -> str:
        out = f"runweld: {self.code}: {self.message}"
        if self.fix:
            out += f"\n  Recovery: {self.fix}"
        return out
