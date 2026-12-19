"""Medium-severity fixes B: worker tool-call cap, standalone
verifier time budget, tool-exception feedback, content/usage
normalization (M4, M5, B-11)."""

import sys
from pathlib import Path
from typing import Any

import pytest

from mikewall.core.budget import Budget
from mikewall.core.llm import LLMResponse, MockLLM, ToolCall, Usage
from mikewall.core.ticket import (
    AcceptanceCriterion,
    Ticket,
    TicketResult,
    TicketStatus,
)
from mikewall.core.verifier import RuleBasedVerifier
from mikewall.core.worker import DEFAULT_MAX_TOOL_CALLS_PER_STEP, Worker
from mikewall.tools import CalculatorTool, ToolRegistry
from mikewall.tools.base import BaseTool, ToolError


def dispatched_ticket(budget: Budget | None = None) -> Ticket:
    ticket = Ticket(
        title="t",
        background="b",
        scope="s",
        goal="g",
        acceptance_criteria=[AcceptanceCriterion("contains 411", contains="411")],
        budget=budget,
    )
    ticket.transition(TicketStatus.READY)
    ticket.transition(TicketStatus.DISPATCHED)
    return ticket


class CountingTool(BaseTool):
    name = "count"
    description = "count executions"
    parameters = {"type": "object", "properties": {}}

    def __init__(self) -> None:
        self.executions = 0

    def run(self, **kwargs: Any) -> str:
        self.executions += 1
        return "ok"


def tool_batch(count: int, name: str = "count") -> LLMResponse:
    return LLMResponse(
        tool_calls=tuple(ToolCall(id=f"c{i}", name=name, arguments={}) for i in range(count))
    )


# --- M4: per-step tool-call cap -------------------------------------------


def test_m4_default_cap_is_32_and_over_limit_batch_executes_none() -> None:
    assert DEFAULT_MAX_TOOL_CALLS_PER_STEP == 32
    tool = CountingTool()
    llm = MockLLM([tool_batch(500), LLMResponse(content="411")])
    worker = Worker(llm=llm, tools=ToolRegistry([tool]), max_steps=10)
    run = worker.run(dispatched_ticket(Budget(max_steps=10)))
    assert tool.executions == 0
    assert not run.result.succeeded
    assert "tool call limit exceeded" in (run.result.error or "")
    assert run.result.tool_calls == []
    assert run.result.steps == 1


def test_m4_batch_at_cap_executes_and_run_continues() -> None:
    tool = CountingTool()
    llm = MockLLM([tool_batch(32), LLMResponse(content="411")])
    run = Worker(llm=llm, tools=ToolRegistry([tool])).run(dispatched_ticket())
    assert tool.executions == 32
    assert run.result.succeeded
    assert run.result.output == "411"


def test_m4_custom_cap_and_validation() -> None:
    tool = CountingTool()
    llm = MockLLM([tool_batch(3), LLMResponse(content="411")])
    worker = Worker(llm=llm, tools=ToolRegistry([tool]), max_tool_calls_per_step=2)
    run = worker.run(dispatched_ticket())
    assert tool.executions == 0
    assert not run.result.succeeded
    for bad in (0, -1, 2.5, True, "32"):
        with pytest.raises(ValueError, match="max_tool_calls_per_step"):
            Worker(llm=MockLLM([]), max_tool_calls_per_step=bad)  # type: ignore[arg-type]
    for bad in (0, 2.5, True):
        with pytest.raises(ValueError, match="max_steps"):
            Worker(llm=MockLLM([]), max_steps=bad)  # type: ignore[arg-type]


# --- M5: standalone verifier charges elapsed vs max_seconds ---------------


def submitted_ticket(budget: Budget, criterion: AcceptanceCriterion) -> Ticket:
    ticket = Ticket(
        title="t",
        background="b",
        scope="s",
        goal="g",
        acceptance_criteria=[criterion],
        budget=budget,
    )
    ticket.result = TicketResult(output="411", succeeded=True, steps=1)
    return ticket


def test_m5_standalone_verifier_trips_on_elapsed() -> None:
    readings = iter([100.0, 101.2])
    verifier = RuleBasedVerifier(clock=lambda: next(readings))
    ticket = submitted_ticket(
        Budget(max_seconds=0.1, max_tokens=1),
        AcceptanceCriterion("contains 411", contains="411"),
    )
    report = verifier.verify(ticket)
    assert not report.passed
    assert report.budget_exceeded_reason is not None
    assert "time budget exceeded" in report.budget_exceeded_reason


def test_m5_standalone_verifier_within_time_passes_tokens_not_covered() -> None:
    # max_tokens has no data source standalone (declared in the
    # verifier docstring): within the time limit the report passes
    # even with max_tokens=1. Token accounting is the coordinator
    # ledger's job, not this view's.
    readings = iter([100.0, 100.05])
    verifier = RuleBasedVerifier(clock=lambda: next(readings))
    ticket = submitted_ticket(
        Budget(max_seconds=0.1, max_tokens=1),
        AcceptanceCriterion("contains 411", contains="411"),
    )
    report = verifier.verify(ticket)
    assert report.passed
    assert report.budget_exceeded_reason is None


def test_m5_slow_command_check_trips_time_budget_real_clock(
    tmp_path: Path,
) -> None:
    criterion = AcceptanceCriterion(
        "slow check",
        check_type="command_exit",
        params={
            "command": [sys.executable, "-c", "import time; time.sleep(0.3)"],
            "timeout_seconds": 5,
        },
    )
    ticket = submitted_ticket(Budget(max_seconds=0.05), criterion)
    report = RuleBasedVerifier(workspace_root=tmp_path).verify(ticket)
    assert not report.passed
    assert "time budget exceeded" in (report.budget_exceeded_reason or "")


def test_m5_broken_clock_fails_closed() -> None:
    readings = iter([0.0, float("nan")])
    verifier = RuleBasedVerifier(clock=lambda: next(readings))
    ticket = submitted_ticket(
        Budget(max_seconds=60),
        AcceptanceCriterion("contains 411", contains="411"),
    )
    report = verifier.verify(ticket)
    assert not report.passed
    assert "time budget exceeded" in (report.budget_exceeded_reason or "")


# --- B-11: tool exceptions, content=None, negative usage -------------------


class ExplodingTool(BaseTool):
    name = "explode"
    description = "raise a non-ToolError"
    parameters = {"type": "object", "properties": {}}

    def run(self, **kwargs: Any) -> str:
        raise ValueError("kaboom")


def test_b11_non_tool_error_is_fed_back_as_observation() -> None:
    llm = MockLLM(
        [
            LLMResponse(tool_calls=(ToolCall(id="c", name="explode", arguments={}),)),
            LLMResponse(content="411"),
        ]
    )
    run = Worker(llm=llm, tools=ToolRegistry([ExplodingTool()])).run(dispatched_ticket())
    assert run.result.succeeded
    tool_messages = [m for m in llm.calls[1] if m.role == "tool"]
    assert tool_messages[0].content.startswith("ERROR:")
    assert "ValueError" in tool_messages[0].content
    assert "kaboom" in tool_messages[0].content


def test_b11_registry_converts_unexpected_exceptions_to_tool_error() -> None:
    registry = ToolRegistry([ExplodingTool()])
    with pytest.raises(ToolError, match="ValueError"):
        registry.execute("explode", {})


def test_b11_custom_registry_exception_also_fed_back() -> None:
    class HostileRegistry(ToolRegistry):
        def execute(self, name: str, arguments: dict[str, Any]) -> str:
            raise RuntimeError("registry boom")

    llm = MockLLM(
        [
            LLMResponse(tool_calls=(ToolCall(id="c", name="explode", arguments={}),)),
            LLMResponse(content="411"),
        ]
    )
    run = Worker(llm=llm, tools=HostileRegistry()).run(dispatched_ticket())
    assert run.result.succeeded
    tool_messages = [m for m in llm.calls[1] if m.role == "tool"]
    assert "RuntimeError" in tool_messages[0].content


def test_b11_tool_returning_non_string_is_tool_error() -> None:
    class NoneTool(BaseTool):
        name = "none_tool"
        description = "return None"
        parameters = {"type": "object", "properties": {}}

        def run(self, **kwargs: Any) -> str:
            return None  # type: ignore[return-value]

    with pytest.raises(ToolError, match="non-string"):
        ToolRegistry([NoneTool()]).execute("none_tool", {})


def test_b11_calculator_overflow_and_recursion_are_tool_errors() -> None:
    registry = ToolRegistry([CalculatorTool()])
    for expression in ("10**1000", "1e308*10", "1+" * 20000, "(" * 400 + "1" + ")" * 400):
        with pytest.raises(ToolError):
            registry.execute("calculator", {"expression": expression})


def test_b11_content_none_does_not_crash_worker_or_verifier() -> None:
    llm = MockLLM([LLMResponse(content=None)])  # type: ignore[arg-type]
    ticket = dispatched_ticket()
    run = Worker(llm=llm, tools=ToolRegistry([CalculatorTool()])).run(ticket)
    assert run.result.output == ""
    # Verifier against the (empty) output fails closed, no crash.
    report = RuleBasedVerifier().verify(ticket)
    assert not report.passed

    ticket.result = TicketResult(output=None)  # type: ignore[arg-type]
    report = RuleBasedVerifier().verify(ticket)
    assert not report.passed


def test_b11_content_none_with_tool_calls() -> None:
    llm = MockLLM(
        [
            LLMResponse(
                content=None,  # type: ignore[arg-type]
                tool_calls=(
                    ToolCall(
                        id="c",
                        name="calculator",
                        arguments={"expression": "17*24+3"},
                    ),
                ),
            ),
            LLMResponse(content="411"),
        ]
    )
    run = Worker(llm=llm, tools=ToolRegistry([CalculatorTool()])).run(dispatched_ticket())
    assert run.result.succeeded
    assistant = [m for m in llm.calls[1] if m.role == "assistant"]
    assert assistant[0].content == ""


def test_b11_negative_and_invalid_usage_clamped_and_flagged() -> None:
    llm = MockLLM(
        [
            LLMResponse(
                content="411",
                usage=Usage(prompt_tokens=-5, completion_tokens=-2),
            )
        ]
    )
    run = Worker(llm=llm, tools=ToolRegistry([CalculatorTool()])).run(
        dispatched_ticket(Budget(max_tokens=1000))
    )
    assert run.usage.prompt_tokens == 0
    assert run.usage.completion_tokens == 0
    assert run.metering_estimated is True
    assert run.budget_status is not None
    assert run.budget_status.usage.tokens == 0
    assert run.budget_status.usage.metering_estimated is True

    llm = MockLLM(
        [
            LLMResponse(
                content="411",
                usage=Usage(prompt_tokens=1.5, completion_tokens=True),  # type: ignore[arg-type]
            )
        ]
    )
    run = Worker(llm=llm, tools=ToolRegistry([CalculatorTool()])).run(dispatched_ticket())
    assert run.usage == Usage(0, 0, known=False)
    assert run.metering_estimated is True
