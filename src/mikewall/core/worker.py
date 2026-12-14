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
from mikewall.core.llm import LLMClient, Message, Usage
from mikewall.core.ticket import Ticket, TicketResult, TicketStatus
from mikewall.tools.base import ToolError, ToolRegistry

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
    return (
        f"# Ticket: {ticket.title}\n\n"
        f"## Background\n{ticket.background}\n\n"
        f"## Scope\n{ticket.scope}\n\n"
        f"## Goal\n{ticket.goal}\n\n"
        f"## Acceptance criteria\n{criteria}\n\n"
        f"## Constraints\n{constraints}\n"
    )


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


class Worker:
    """Executes tickets with an LLM plus a fixed set of tools."""

    def __init__(
        self,
        llm: LLMClient,
        tools: ToolRegistry | None = None,
        max_steps: int = 8,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_steps < 1:
            raise ValueError("max_steps must be at least 1")
        self.llm = llm
        self.tools = tools or ToolRegistry()
        self.max_steps = max_steps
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
                usage=Usage(prompt_tokens, completion_tokens),
                budget_status=status,
            )

        for step in range(1, self.max_steps + 1):
            # Wall-clock limit can trip between calls (slow tools).
            tripped = budget_tripped(step - 1)
            if tripped is not None:
                return tripped
            response = self.llm.complete(messages, tools=self.tools.schemas())
            prompt_tokens += response.usage.prompt_tokens
            completion_tokens += response.usage.completion_tokens
            if meter is not None:
                # A provider reporting negative usage is broken;
                # clamp to zero rather than crashing the run (the
                # step charge still bounds the loop).
                meter.charge(
                    steps=1,
                    tokens=max(0, response.usage.prompt_tokens)
                    + max(0, response.usage.completion_tokens),
                )
                # Checked before the answer is accepted: the call
                # that busts the budget does not get to deliver.
                tripped = budget_tripped(step)
                if tripped is not None:
                    return tripped

            if not response.tool_calls:
                trace.append(StepRecord(kind="final", detail=response.content))
                result = TicketResult(
                    output=response.content,
                    succeeded=True,
                    steps=step,
                    tool_calls=tool_calls_made,
                )
                ticket.result = result
                ticket.transition(TicketStatus.SUBMITTED, note="worker submitted result")
                return WorkerRun(
                    result=result,
                    trace=trace,
                    usage=Usage(prompt_tokens, completion_tokens),
                    budget_status=meter.status() if meter is not None else None,
                )

            messages.append(
                Message(role="assistant", content=response.content, tool_calls=response.tool_calls)
            )
            for call in response.tool_calls:
                tool_calls_made.append(call.name)
                trace.append(StepRecord(kind="tool_call", detail=f"{call.name}({call.arguments})"))
                try:
                    observation = self.tools.execute(call.name, call.arguments)
                except ToolError as exc:
                    observation = f"ERROR: {exc}"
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
            usage=Usage(prompt_tokens, completion_tokens),
            budget_status=meter.status() if meter is not None else None,
        )
