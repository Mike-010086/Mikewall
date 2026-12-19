"""The worker agent loop.

A worker receives one ticket and drives an LLM through the classic
tool-calling loop until the model produces a final answer or the
step budget runs out. Design choices worth noting:

- The ticket's contract (background / scope / goal / public
  acceptance criteria / constraints) is rendered into the prompt,
  so the worker always knows the public checklist it will be
  judged against. Hidden criteria never enter the prompt.
- Tool failures are fed back to the model as observations, not
  raised: a wrong tool name or bad arguments become a chance to
  self-correct within the same ticket.
- The loop is bounded (``max_steps``) and every step is recorded in
  the result, which is what makes runs auditable after the fact.
  Tool calls are bounded per step too
  (``max_tool_calls_per_step``, default 32): ``max_steps`` alone
  counts LLM calls, so one response carrying thousands of tool
  calls would otherwise execute them all inside a single step.
  An over-limit batch executes *none* of its calls and ends the
  run as a failed submission — fail closed, never a silent
  truncation the model could mistake for full execution.
- If the ticket declares a :class:`~mikewall.core.budget.Budget`,
  steps/tokens/elapsed time are metered at every LLM-call
  boundary. Crossing any limit trips the circuit breaker: the
  ticket ends in the terminal ``BUDGET_EXCEEDED`` state and is
  never submitted for verification — a final answer produced by
  the very call that busts the budget does not count.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from mikewall.core.budget import BudgetMeter, BudgetStatus
from mikewall.core.llm import LLMClient, LLMResponse, Message, Usage
from mikewall.core.ticket import Ticket, TicketResult, TicketStatus
from mikewall.tools.base import ToolError, ToolRegistry

#: Default cap on tool calls executed from a single LLM response.
#: Generous for legitimate parallel calls, small enough that one
#: runaway/malicious response cannot fan out unbounded side
#: effects inside one budgeted step. Total tool executions in a
#: run are therefore bounded by ``max_steps *`` this cap.
DEFAULT_MAX_TOOL_CALLS_PER_STEP = 32

_SYSTEM_PROMPT = """\
You are a worker agent executing exactly one ticket.
Work only within the ticket's scope and constraints.
Use the provided tools when they help; do not invent tool results.
When the goal is met, reply with the final result as plain text,
making sure every acceptance criterion is visibly satisfied.
"""


def render_ticket_prompt(ticket: Ticket) -> str:
    """Render the ticket contract as the worker's task prompt.

    Only public acceptance criteria are rendered. Hidden criteria
    are the verifier's reserve against overfitting the public
    checklist, so they contribute nothing here — not even a count.
    """
    criteria = (
        "\n".join(
            f"  {index}. {criterion.description}"
            for index, criterion in enumerate(ticket.public_criteria, start=1)
        )
        or "  (no public criteria listed)"
    )
    constraints = "\n".join(f"  - {item}" for item in ticket.constraints) or "  (none)"
    prompt = (
        f"# Ticket: {ticket.title}\n\n"
        f"## Background\n{ticket.background}\n\n"
        f"## Scope\n{ticket.scope}\n\n"
        f"## Goal\n{ticket.goal}\n\n"
        f"## Acceptance criteria\n{criteria}\n\n"
        f"## Constraints\n{constraints}\n"
    )
    feedback = getattr(ticket, "rework_feedback", None)
    if isinstance(feedback, str) and feedback.strip():
        # Rework round: the previous verification's worker-facing
        # feedback (public per-item evidence + hidden not-passed
        # count only, composed by the coordinator). The retry
        # prompt therefore differs from the first attempt and
        # tells the worker what to fix, without unsealing hidden
        # criteria.
        prompt += (
            "\n## Rework feedback from previous verification\n"
            f"{feedback}\n"
            "Fix the failing items above and resubmit the complete result.\n"
        )
    return prompt


@dataclass
class StepRecord:
    """One observable step of a worker run (trace / audit material)."""

    kind: str  # "tool_call" | "tool_result" | "final"
    detail: str


@dataclass
class WorkerRun:
    """Full outcome of a worker executing one ticket."""

    result: TicketResult
    trace: list[StepRecord] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    budget_status: BudgetStatus | None = None
    # True when part of the token consumption is unknown: a
    # provider reported no usage, partial usage, or invalid
    # (negative/non-int) counts clamped to 0. ``usage`` is then a
    # lower bound (``usage.known`` is False), mirroring
    # BudgetUsage.metering_estimated.
    metering_estimated: bool = False


def _normalized_content(response: LLMResponse) -> str:
    """Model text as a string; ``None``/non-str becomes ``""``.

    Providers legitimately return ``content=None`` alongside tool
    calls, and a broken client may return other types. Downstream
    (trace, ticket result, verifier ``contains`` checks) assumes
    ``str``; an empty string fails those checks closed instead of
    crashing the run with ``TypeError``.
    """
    content = getattr(response, "content", "")
    return content if isinstance(content, str) else ""


def _normalized_usage(response: LLMResponse) -> tuple[int, int, bool]:
    """(prompt, completion, estimated) with invalid counts clamped.

    A provider reporting negative, float, bool, or non-int token
    counts is broken: each invalid dimension counts as 0 (the step
    charge still bounds the loop) and flags the metering as
    estimated, rather than crashing the run or letting a negative
    total reach ``WorkerRun.usage`` / budget reports. A response
    with no usage object, or with ``usage.known`` not exactly
    ``True`` (provider did not report usage), is likewise
    estimated: its counts are a lower bound, not a measured zero.
    """
    usage = getattr(response, "usage", None)
    counts: list[int] = []
    estimated = getattr(usage, "known", None) is not True
    for name in ("prompt_tokens", "completion_tokens"):
        value = getattr(usage, name, None)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            counts.append(value)
        else:
            counts.append(0)
            estimated = True
    return counts[0], counts[1], estimated


class Worker:
    """Executes tickets with an LLM plus a fixed set of tools."""

    def __init__(
        self,
        llm: LLMClient,
        tools: ToolRegistry | None = None,
        max_steps: int = 8,
        clock: Callable[[], float] = time.monotonic,
        max_tool_calls_per_step: int = DEFAULT_MAX_TOOL_CALLS_PER_STEP,
    ) -> None:
        if not isinstance(max_steps, int) or isinstance(max_steps, bool) or max_steps < 1:
            raise ValueError("max_steps must be a positive integer")
        if (
            not isinstance(max_tool_calls_per_step, int)
            or isinstance(max_tool_calls_per_step, bool)
            or max_tool_calls_per_step < 1
        ):
            raise ValueError("max_tool_calls_per_step must be a positive integer")
        self.llm = llm
        # Not ``tools or ...``: an empty registry is falsy via
        # __len__, and a custom empty registry must not be swapped.
        self.tools = tools if tools is not None else ToolRegistry()
        self.max_steps = max_steps
        self.max_tool_calls_per_step = max_tool_calls_per_step
        self._clock = clock

    def run(self, ticket: Ticket) -> WorkerRun:
        """Execute ``ticket`` (expected DISPATCHED) through to SUBMITTED."""
        ticket.transition(TicketStatus.RUNNING, note="worker started")
        messages: list[Message] = [
            Message(role="system", content=_SYSTEM_PROMPT),
            Message(role="user", content=render_ticket_prompt(ticket)),
        ]
        trace: list[StepRecord] = []
        tool_calls_made: list[str] = []
        prompt_tokens = completion_tokens = 0
        metering_estimated = False
        meter = (
            BudgetMeter(ticket.budget, clock=self._clock) if ticket.budget is not None else None
        )

        def budget_tripped(step: int) -> WorkerRun | None:
            """End the run as BUDGET_EXCEEDED if the meter has tripped."""
            if meter is None:
                return None
            status = meter.status()
            if status.ok:
                return None
            result = TicketResult(
                output="",
                succeeded=False,
                error=f"budget exceeded: {status.exceeded_reason}",
                steps=step,
                tool_calls=tool_calls_made,
            )
            ticket.result = result
            ticket.transition(
                TicketStatus.BUDGET_EXCEEDED,
                note=status.exceeded_reason or "budget exceeded",
            )
            return WorkerRun(
                result=result,
                trace=trace,
                usage=Usage(prompt_tokens, completion_tokens, known=not metering_estimated),
                budget_status=status,
                metering_estimated=metering_estimated,
            )

        for step in range(1, self.max_steps + 1):
            # Wall-clock limit can trip between calls (slow tools).
            tripped = budget_tripped(step - 1)
            if tripped is not None:
                return tripped
            response = self.llm.complete(messages, tools=self.tools.schemas())
            content = _normalized_content(response)
            prompt_delta, completion_delta, usage_estimated = _normalized_usage(response)
            metering_estimated = metering_estimated or usage_estimated
            prompt_tokens += prompt_delta
            completion_tokens += completion_delta
            if meter is not None:
                meter.charge(
                    steps=1,
                    tokens=prompt_delta + completion_delta,
                    metering_estimated=usage_estimated,
                )
                # Checked before the answer is accepted: the call
                # that busts the budget does not get to deliver.
                tripped = budget_tripped(step)
                if tripped is not None:
                    return tripped

            tool_calls = tuple(getattr(response, "tool_calls", None) or ())
            if not tool_calls:
                trace.append(StepRecord(kind="final", detail=content))
                result = TicketResult(
                    output=content,
                    succeeded=True,
                    steps=step,
                    tool_calls=tool_calls_made,
                )
                ticket.result = result
                ticket.transition(TicketStatus.SUBMITTED, note="worker submitted result")
                return WorkerRun(
                    result=result,
                    trace=trace,
                    usage=Usage(prompt_tokens, completion_tokens, known=not metering_estimated),
                    budget_status=meter.status() if meter is not None else None,
                    metering_estimated=metering_estimated,
                )

            if len(tool_calls) > self.max_tool_calls_per_step:
                # Fail closed: execute none of the batch. Running
                # the first N would still fan out side effects from
                # a response that broke the declared bound, and
                # silently dropping the rest could let the model
                # proceed as if every call ran. The run ends as a
                # failed submission (handed to the verifier like
                # step exhaustion); raising the cap is the
                # operator's explicit choice.
                error = (
                    f"tool call limit exceeded: one step requested "
                    f"{len(tool_calls)} tool calls (limit "
                    f"{self.max_tool_calls_per_step}); no tool calls "
                    f"from this step were executed"
                )
                trace.append(StepRecord(kind="tool_call_limit", detail=error))
                result = TicketResult(
                    output="",
                    succeeded=False,
                    error=error,
                    steps=step,
                    tool_calls=tool_calls_made,
                )
                ticket.result = result
                ticket.transition(
                    TicketStatus.SUBMITTED,
                    note="worker gave up: tool call limit exceeded",
                )
                return WorkerRun(
                    result=result,
                    trace=trace,
                    usage=Usage(prompt_tokens, completion_tokens, known=not metering_estimated),
                    budget_status=meter.status() if meter is not None else None,
                    metering_estimated=metering_estimated,
                )

            messages.append(
                Message(role="assistant", content=content, tool_calls=tool_calls)
            )
            for call in tool_calls:
                tool_calls_made.append(call.name)
                trace.append(StepRecord(kind="tool_call", detail=f"{call.name}({call.arguments})"))
                try:
                    observation = self.tools.execute(call.name, call.arguments)
                except Exception as exc:
                    # Tool failures are observations, not crashes —
                    # including unexpected exception types from a
                    # tool or a custom registry, not just ToolError.
                    # BaseException (KeyboardInterrupt/SystemExit)
                    # still propagates. The message is capped so a
                    # verbose exception cannot flood the next prompt.
                    if isinstance(exc, ToolError):
                        # Preserve the established observation format.
                        observation = f"ERROR: {exc}"
                    else:
                        detail = f"{type(exc).__name__}: {exc}"
                        if len(detail) > 500:
                            detail = detail[:500] + "...[truncated]"
                        observation = f"ERROR: {detail}"
                if not isinstance(observation, str):
                    observation = (
                        f"ERROR: tool {call.name!r} returned a non-string "
                        f"result ({type(observation).__name__})"
                    )
                trace.append(StepRecord(kind="tool_result", detail=observation))
                messages.append(
                    Message(
                        role="tool",
                        content=observation,
                        tool_call_id=call.id,
                        name=call.name,
                    )
                )

        # The budget may have tripped during the final tool call
        # (e.g. wall-clock) with no loop iteration left to notice:
        # check once more before submitting, so an over-budget
        # ticket is never sent to verification.
        tripped = budget_tripped(self.max_steps)
        if tripped is not None:
            return tripped
        result = TicketResult(
            output="",
            succeeded=False,
            error=f"step budget exhausted ({self.max_steps} steps) without a final answer",
            steps=self.max_steps,
            tool_calls=tool_calls_made,
        )
        ticket.result = result
        ticket.transition(TicketStatus.SUBMITTED, note="worker gave up: step budget exhausted")
        return WorkerRun(
            result=result,
            trace=trace,
            usage=Usage(prompt_tokens, completion_tokens, known=not metering_estimated),
            budget_status=meter.status() if meter is not None else None,
            metering_estimated=metering_estimated,
        )
