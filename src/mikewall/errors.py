"""Unified exception hierarchy for Mikewall.

Every error the framework raises on purpose derives from
:class:`MikewallError`, so callers can catch the whole family with
one ``except MikewallError`` instead of enumerating each module's
error type. Existing error classes keep their historical builtin
base as a second parent (``ValueError`` / ``RuntimeError`` /
``Exception``), so code that already catches those builtins — or the
specific class — keeps working unchanged.

This module is deliberately dependency-free and imports nothing from
the rest of the package, so any submodule can import it without
creating an import cycle.
"""

from __future__ import annotations

__all__ = ["LLMError", "MikewallError"]


class MikewallError(Exception):
    """Base class for every error Mikewall raises on purpose."""


class LLMError(MikewallError, RuntimeError):
    """An LLM call failed: network, HTTP status, or bad response.

    Raised by the shipped clients instead of leaking raw
    ``urllib`` / ``json`` / ``KeyError`` failures. The original
    exception is always chained (``__cause__``). ``status`` carries
    the HTTP status code when the failure was an HTTP response,
    else ``None``. Also a ``RuntimeError`` for compatibility with
    code written against the pre-hierarchy behaviour (e.g.
    ``MockLLM`` exhaustion used to raise a bare ``RuntimeError``).
    """

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status
