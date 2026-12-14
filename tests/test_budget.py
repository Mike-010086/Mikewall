"""Budget declaration, metering, and circuit breaking.

Crossing any declared limit (steps / tokens / seconds) ends the
ticket as BUDGET_EXCEEDED — terminal, never verified, never
released as done, even if the busting call produced a final answer.
"""

import pytest

from mikewall.core.budget import Budget, BudgetExceededError, BudgetMeter
from mikewall.core.coordinator import SimpleCoordinator
from mikewall.core.llm import LLMResponse, MockLLM, ToolCall, Usage
from mikewall.core.ticket import AcceptanceCriterion, TicketStatus
from mikewall.core.worker import Worker
from mikewall.tools import CalculatorTool, ToolRegistry


def test_budget_requires_a_limit_and_positive_values() -> None:
    with pytest.raises(ValueError):
        Budget()
    with pytest.raises(ValueError):
        Budget(max_steps=0)
    with pytest.raises(ValueError):
        Budget(max_tokens=-1)
    with pytest.raises(ValueError):
        Budget(max_seconds=0)
    with pytest.raises(ValueError):
        Budget(max_steps=True)  # bool is not a step count


def test_meter_limits_are_inclusive_then_trip() -> None:
    meter = BudgetMeter(Budget(max_steps=2, max_tokens=100))
    assert meter.charge(steps=1, tokens=60).ok
    assert meter.charge(steps=1, tokens=40).ok  # exactly at both limits
    status = meter.charge(tokens=1)
    assert not status.ok
    assert "token budget exceeded" in (status.exceeded_reason or "")
    with pytest.raises(BudgetExceededError):
        meter.require_within()


def test_meter_wall_clock_with_injected_clock() -> None:
    now = [1000.0]
    meter = BudgetMeter(Budget(max_seconds=10), clock=lambda: now[0])
    now[0] += 10
    assert meter.status().ok
    now[0] += 0.1
    status = meter.status()
    assert not status.ok
    assert "time budget exceeded" in (status.exceeded_reason or "")


def _coordinator(responses: list[LLMResponse], **worker_kwargs: object) -> SimpleCoordinator:
    return SimpleCoordinator(
        worker=Worker(
            llm=MockLLM(responses),
            tools=ToolRegistry([CalculatorTool()]),
            **worker_kwargs,  # type: ignore[arg-type]
        )
    )


def test_token_budget_trip_is_terminal_and_not_verified() -> None:
    # The single call busts the token budget *and* produces a
    # passing answer; the breaker still wins.
    coordinator = _coordinator(
        [LLMResponse(content="411", usage=Usage(prompt_tokens=900, completion_tokens=200))]
    )
    outcome = coordinator.run_goal(
        goal="compute",
        acceptance_criteria=[AcceptanceCriterion("contains 411", contains="411")],
        budget=Budget(max_tokens=1000),
    )
    assert outcome.ticket.status is TicketStatus.BUDGET_EXCEEDED
    assert outcome.ticket.is_terminal
    assert not outcome.passed
    assert outcome.report.verdicts == []  # verification never ran
    assert "token budget exceeded" in (outcome.run.result.error or "")
    assert outcome.run.budget_status is not None
    assert outcome.run.budget_status.usage.tokens == 1100


def test_step_budget_trips_before_worker_max_steps() -> None:
    tool_call = LLMResponse(
        tool_calls=(ToolCall(id="c", name="calculator", arguments={"expression": "1+1"}),)
    )
    coordinator = _coordinator([tool_call, tool_call, tool_call, tool_call])
    outcome = coordinator.run_goal(
        goal="loop",
        acceptance_criteria=[AcceptanceCriterion("done", contains="2")],
        budget=Budget(max_steps=2),
    )
    assert outcome.ticket.status is TicketStatus.BUDGET_EXCEEDED
    assert "step budget exceeded" in (outcome.run.result.error or "")


def test_time_budget_trips_between_calls() -> None:
    now = [0.0]

    def clock() -> float:
        return now[0]

    tool_call = LLMResponse(
        tool_calls=(ToolCall(id="c", name="calculator", arguments={"expression": "1+1"}),)
    )

    class SlowLLM:
        def __init__(self) -> None:
            self.calls = 0

        def complete(self, messages, tools=()):  # type: ignore[no-untyped-def]
            self.calls += 1
            now[0] += 60  # each call "takes" a minute
            return tool_call

    coordinator = SimpleCoordinator(
        worker=Worker(llm=SlowLLM(), tools=ToolRegistry([CalculatorTool()]), clock=clock)  # type: ignore[arg-type]
    )
    outcome = coordinator.run_goal(
        goal="slow",
        acceptance_criteria=[AcceptanceCriterion("done", contains="2")],
        budget=Budget(max_seconds=30),
    )
    assert outcome.ticket.status is TicketStatus.BUDGET_EXCEEDED
    assert "time budget exceeded" in (outcome.run.result.error or "")


def test_within_budget_run_is_unaffected() -> None:
    coordinator = _coordinator(
        [LLMResponse(content="411", usage=Usage(prompt_tokens=10, completion_tokens=5))]
    )
    outcome = coordinator.run_goal(
        goal="compute",
        acceptance_criteria=[AcceptanceCriterion("contains 411", contains="411")],
        budget=Budget(max_steps=4, max_tokens=1000, max_seconds=60),
    )
    assert outcome.passed
    assert outcome.ticket.status is TicketStatus.DONE
    assert outcome.run.budget_status is not None and outcome.run.budget_status.ok


def test_budget_exceeded_is_terminal_in_state_machine() -> None:
    coordinator = _coordinator(
        [LLMResponse(content="411", usage=Usage(prompt_tokens=2000, completion_tokens=0))]
    )
    outcome = coordinator.run_goal(
        goal="compute",
        acceptance_criteria=[AcceptanceCriterion("contains 411", contains="411")],
        budget=Budget(max_tokens=100),
    )
    with pytest.raises(ValueError):
        outcome.ticket.transition(TicketStatus.READY)
