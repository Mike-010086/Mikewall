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
real-time kill switch for arbitrary worker code. In particular
**stopping after a limit is crossed is not a cost cap**: a call's
token usage is known only once it returns, so the call that
trips ``max_tokens`` has already been billed in full, however far
past the limit it went. And when a provider does not report
usage at all, the unreported part is charged as zero with
``metering_estimated`` set (a lower bound, see
:class:`mikewall.core.llm.Usage`) — a token budget cannot trip
on consumption nobody reported, though step/time limits still
bound the number and duration of calls. Bounding actual spend
needs provider-side quotas/request caps in addition to this
accounting; reports must present estimated totals as "at least
this much", never as the bill.

Elapsed-time semantics differ by meter and must not be conflated
when comparing configurations: :class:`BudgetMeter` reports
wall-clock time since the meter was created (idle time inside the
run counts), while :class:`BudgetLedger` sums measured *active*
durations (worker, verification, machine review, adjudication)
and excludes idle time between rounds or while an appeal waits
for a human. The two figures answer different questions; a
comparison report must state which one it used per group.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass

from mikewall.errors import MikewallError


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


# Finite stand-in for an unmeasurable / overflowed elapsed time.
# ``BudgetUsage`` refuses non-finite values, so meters clamp a
# broken clock (NaN/inf) or an overflowing sum to this sentinel:
# it trips any declared ``max_seconds`` (fail closed) while staying
# a plain finite float for reporting and JSON serialization.
_ELAPSED_SENTINEL = 1e308


def _clamp_elapsed(value: float) -> float:
    """Finite, non-negative elapsed seconds; broken clocks trip."""
    if not math.isfinite(value):
        # NaN compares false against every limit, so it must not
        # pass through as "within budget": treat any non-finite
        # reading as effectively unbounded consumption.
        return _ELAPSED_SENTINEL
    return min(max(0.0, value), _ELAPSED_SENTINEL)


@dataclass(frozen=True)
class BudgetUsage:
    """Consumption recorded so far for one ticket.

    Invariant: every dimension is a non-negative finite number.
    Negative or non-finite consumption is meaningless and, if it
    reached a report, would silently understate (or NaN-poison)
    the account — so construction rejects it with ``ValueError``
    instead of letting each consumer clamp defensively. Callers
    merging untrusted snapshots must clamp/validate first.
    """

    steps: int = 0
    tokens: int = 0
    elapsed_seconds: float = 0.0
    # True when part of the consumption is a known lower bound
    # rather than a measured figure: an invocation reported an
    # invalid step/token count (charged at the floor), crashed
    # before reporting, or an adjudicator reported no usage.
    # Sticky: once any part is estimated, the total is estimated.
    metering_estimated: bool = False

    def __post_init__(self) -> None:
        for name in ("steps", "tokens"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(
                    f"budget usage {name} must be a non-negative integer, got {value!r}"
                )
        if (
            not isinstance(self.elapsed_seconds, (int, float))
            or isinstance(self.elapsed_seconds, bool)
            or not math.isfinite(self.elapsed_seconds)
            or self.elapsed_seconds < 0
        ):
            raise ValueError(
                "budget usage elapsed_seconds must be a non-negative "
                f"finite number, got {self.elapsed_seconds!r}"
            )
        if not isinstance(self.metering_estimated, bool):
            raise ValueError(
                f"budget usage metering_estimated must be a bool, "
                f"got {self.metering_estimated!r}"
            )
        object.__setattr__(self, "elapsed_seconds", float(self.elapsed_seconds))

    def as_dict(self) -> dict[str, float | int | bool]:
        return {
            "steps": self.steps,
            "tokens": self.tokens,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "metering_estimated": self.metering_estimated,
        }


@dataclass(frozen=True)
class BudgetStatus:
    """Whether the budget still holds, and why not if it tripped."""

    ok: bool
    usage: BudgetUsage
    exceeded_reason: str | None = None


class BudgetExceededError(MikewallError, RuntimeError):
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
        self._metering_estimated = False

    def charge(
        self, *, steps: int = 0, tokens: int = 0, metering_estimated: bool = False
    ) -> BudgetStatus:
        """Record consumption and return the resulting status."""
        for name, value in (("steps", steps), ("tokens", tokens)):
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"cannot charge {name}={value!r}: must be a non-negative int")
        self._steps += steps
        self._tokens += tokens
        if not isinstance(metering_estimated, bool):
            raise ValueError("metering_estimated must be a bool")
        self._metering_estimated = self._metering_estimated or metering_estimated
        return self.status()

    @property
    def usage(self) -> BudgetUsage:
        return BudgetUsage(
            steps=self._steps,
            tokens=self._tokens,
            # A backwards clock reads as 0; a NaN/inf clock reads as
            # unbounded (trips max_seconds) rather than crashing
            # BudgetUsage construction or passing as within budget.
            elapsed_seconds=_clamp_elapsed(self._clock() - self._started_at),
            metering_estimated=self._metering_estimated,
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


class BudgetLedger:
    """Cumulative whole-lifecycle account for one ticket.

    Unlike :class:`BudgetMeter` (one worker run, clock-based), the
    ledger is the coordinator's total account: worker steps/tokens
    from every rework round, every verification check execution
    (first runs and reruns alike, one step each), appeal machine-
    review reruns, and adjudicator usage all accumulate here and
    are never reset between rounds or appeals. Elapsed time is the
    sum of measured active durations (worker, verification,
    machine review, adjudication), not idle time between rounds.

    Limits are inclusive, matching :class:`BudgetMeter`: consuming
    exactly the limit is within budget; one unit more trips.
    """

    def __init__(self, budget: Budget) -> None:
        self.budget = budget
        self._steps = 0
        self._tokens = 0
        self._elapsed_seconds = 0.0
        self._metering_estimated = False

    def charge(
        self,
        *,
        steps: int = 0,
        tokens: int = 0,
        elapsed_seconds: float = 0.0,
        metering_estimated: bool = False,
    ) -> BudgetStatus:
        for name, value in (("steps", steps), ("tokens", tokens)):
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"cannot charge {name}={value!r}: must be a non-negative int")
        if (
            not isinstance(elapsed_seconds, (int, float))
            or isinstance(elapsed_seconds, bool)
            or not math.isfinite(elapsed_seconds)
            or elapsed_seconds < 0
        ):
            raise ValueError(
                f"cannot charge elapsed_seconds={elapsed_seconds!r}: "
                "must be a non-negative finite number"
            )
        self._steps += steps
        self._tokens += tokens
        # Clamp the running sum: individually finite charges can
        # still overflow to inf, which BudgetUsage now rejects.
        self._elapsed_seconds = _clamp_elapsed(
            self._elapsed_seconds + float(elapsed_seconds)
        )
        if not isinstance(metering_estimated, bool):
            raise ValueError("metering_estimated must be a bool")
        self._metering_estimated = self._metering_estimated or metering_estimated
        return self.status()

    def restore(self, usage: BudgetUsage) -> None:
        """Merge a recorded cumulative snapshot (event-log replay).

        Snapshots are cumulative, so restoring takes the maximum
        per dimension rather than adding: replaying a snapshot of
        consumption this ledger already counted must not double it.
        """
        self._steps = max(self._steps, usage.steps)
        self._tokens = max(self._tokens, usage.tokens)
        self._elapsed_seconds = max(self._elapsed_seconds, usage.elapsed_seconds)
        self._metering_estimated = self._metering_estimated or usage.metering_estimated

    @property
    def usage(self) -> BudgetUsage:
        return BudgetUsage(
            steps=self._steps,
            tokens=self._tokens,
            elapsed_seconds=self._elapsed_seconds,
            metering_estimated=self._metering_estimated,
        )

    def status(self) -> BudgetStatus:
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

    def remaining(self) -> Budget | None:
        """Budget left for the next worker round, or None if exhausted.

        ``None`` here means *no headroom* (some dimension is at or
        over its limit), not "unlimited" — the caller checks
        :meth:`status` first. Dimensions without a declared limit
        stay unlimited in the returned budget.
        """
        usage = self.usage
        budget = self.budget
        max_steps = None
        if budget.max_steps is not None:
            max_steps = budget.max_steps - usage.steps
            if max_steps < 1:
                return None
        max_tokens = None
        if budget.max_tokens is not None:
            max_tokens = budget.max_tokens - usage.tokens
            if max_tokens < 1:
                return None
        max_seconds: float | None = None
        if budget.max_seconds is not None:
            max_seconds = budget.max_seconds - usage.elapsed_seconds
            if max_seconds <= 0:
                return None
        if max_steps is None and max_tokens is None and max_seconds is None:
            return budget
        return Budget(max_steps=max_steps, max_tokens=max_tokens, max_seconds=max_seconds)
