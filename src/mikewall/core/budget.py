"""Per-ticket budgets and circuit breaking.

A budget is declared on the ticket *before* dispatch — steps,
tokens, wall-clock seconds — and metered while the ticket runs.
Crossing any limit trips the circuit breaker: the ticket moves to
the terminal ``BUDGET_EXCEEDED`` state and is never verified or
released as done, however good the partial output looks. That is
what makes net-cost accounting possible: every run's consumption
is bounded up front and recorded, instead of discovered afterwards.

Honest limits: metering is cooperative. Steps and tokens are
counted at LLM-call boundaries, and elapsed time is checked at the
same points, so a single long-running tool call or model response
can overshoot the wall-clock limit before the breaker sees it.
The budget bounds *accounted* consumption; it is not a hard
real-time kill switch for arbitrary worker code.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class Budget:
    """Declared consumption limits for one ticket.

    Any subset of limits may be set, but at least one must be:
    an all-``None`` budget limits nothing and almost certainly
    means the author forgot to declare one.
    """

    max_steps: int | None = None
    max_tokens: int | None = None
    max_seconds: float | None = None

    def __post_init__(self) -> None:
        if self.max_steps is None and self.max_tokens is None and self.max_seconds is None:
            raise ValueError("budget must declare at least one limit")
        for name in ("max_steps", "max_tokens"):
            value = getattr(self, name)
            if value is not None and (
                not isinstance(value, int) or isinstance(value, bool) or value < 1
            ):
                raise ValueError(f"budget {name} must be a positive integer")
        if self.max_seconds is not None and (
            not isinstance(self.max_seconds, (int, float))
            or isinstance(self.max_seconds, bool)
            or not math.isfinite(self.max_seconds)
            or self.max_seconds <= 0
        ):
            raise ValueError("budget max_seconds must be a positive finite number")


@dataclass(frozen=True)
class BudgetUsage:
    """Consumption recorded so far for one ticket."""

    steps: int = 0
    tokens: int = 0
    elapsed_seconds: float = 0.0

    def as_dict(self) -> dict[str, float | int]:
        return {
            "steps": self.steps,
            "tokens": self.tokens,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
        }


@dataclass(frozen=True)
class BudgetStatus:
    """Whether the budget still holds, and why not if it tripped."""

    ok: bool
    usage: BudgetUsage
    exceeded_reason: str | None = None


class BudgetExceededError(RuntimeError):
    """Raised by :meth:`BudgetMeter.require_within` when tripped."""

    def __init__(self, status: BudgetStatus) -> None:
        super().__init__(status.exceeded_reason or "budget exceeded")
        self.status = status


class BudgetMeter:
    """Meters one ticket's consumption against its declared budget.

    ``clock`` is injectable (monotonic seconds) so tests can drive
    the wall-clock limit deterministically instead of sleeping.
    """

    def __init__(
        self,
        budget: Budget,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.budget = budget
        self._clock = clock
        self._started_at = clock()
        self._steps = 0
        self._tokens = 0

    def charge(self, *, steps: int = 0, tokens: int = 0) -> BudgetStatus:
        """Record consumption and return the resulting status."""
        for name, value in (("steps", steps), ("tokens", tokens)):
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"cannot charge {name}={value!r}: must be a non-negative int")
        self._steps += steps
        self._tokens += tokens
        return self.status()

    @property
    def usage(self) -> BudgetUsage:
        return BudgetUsage(
            steps=self._steps,
            tokens=self._tokens,
            elapsed_seconds=max(0.0, self._clock() - self._started_at),
        )

    def status(self) -> BudgetStatus:
        """Current status; ``ok`` is False once any limit is crossed.

        Limits are inclusive: consuming exactly ``max_steps`` steps
        is within budget; the next step trips the breaker.
        """
        usage = self.usage
        budget = self.budget
        if budget.max_steps is not None and usage.steps > budget.max_steps:
            return BudgetStatus(
                ok=False,
                usage=usage,
                exceeded_reason=f"step budget exceeded: {usage.steps} > {budget.max_steps}",
            )
        if budget.max_tokens is not None and usage.tokens > budget.max_tokens:
            return BudgetStatus(
                ok=False,
                usage=usage,
                exceeded_reason=f"token budget exceeded: {usage.tokens} > {budget.max_tokens}",
            )
        if budget.max_seconds is not None and usage.elapsed_seconds > budget.max_seconds:
            return BudgetStatus(
                ok=False,
                usage=usage,
                exceeded_reason=(
                    f"time budget exceeded: {usage.elapsed_seconds:.1f}s "
                    f"> {budget.max_seconds}s"
                ),
            )
        return BudgetStatus(ok=True, usage=usage)

    def require_within(self) -> BudgetStatus:
        """Return status, raising :class:`BudgetExceededError` if tripped."""
        status = self.status()
        if not status.ok:
            raise BudgetExceededError(status)
        return status
