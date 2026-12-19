"""End-to-end lifecycle through the coordinator, fully offline."""

from mikewall.core.coordinator import SimpleCoordinator
from mikewall.core.llm import LLMResponse, MockLLM, ToolCall
from mikewall.core.ticket import AcceptanceCriterion, TicketStatus
from mikewall.core.worker import Worker
from mikewall.tools import CalculatorTool, ToolRegistry


def coordinator_with(responses: list[LLMResponse]) -> SimpleCoordinator:
    return SimpleCoordinator(
        worker=Worker(llm=MockLLM(responses), tools=ToolRegistry([CalculatorTool()]))
    )


def test_goal_runs_to_done_when_verification_passes() -> None:
    coordinator = coordinator_with(
        [
            LLMResponse(
                tool_calls=(
                    ToolCall(id="c1", name="calculator", arguments={"expression": "17*24+3"}),
                )
            ),
            LLMResponse(content="计算结果是 411。"),
        ]
    )
    outcome = coordinator.run_goal(
        goal="计算 17 * 24 + 3",
        acceptance_criteria=[AcceptanceCriterion("包含 411", contains="411")],
    )
    assert outcome.passed
    assert outcome.ticket.status is TicketStatus.DONE


def test_goal_is_rejected_when_verification_fails() -> None:
    coordinator = coordinator_with([LLMResponse(content="大概是 410 吧")])
    outcome = coordinator.run_goal(
        goal="计算 17 * 24 + 3",
        acceptance_criteria=[AcceptanceCriterion("包含 411", contains="411")],
        auto_rework=False,
    )
    assert not outcome.passed
    assert outcome.ticket.status is TicketStatus.REJECTED
    # A rejected ticket can be reworked, not silently dropped.
    outcome.ticket.transition(TicketStatus.READY)
    assert outcome.ticket.status is TicketStatus.READY
