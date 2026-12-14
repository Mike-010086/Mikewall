"""Worker tool-calling loop, driven by a scripted mock LLM."""

from mikewall.core.llm import LLMResponse, MockLLM, ToolCall
from mikewall.core.ticket import AcceptanceCriterion, Ticket, TicketStatus
from mikewall.core.worker import Worker
from mikewall.tools import CalculatorTool, ToolRegistry


def dispatched_ticket() -> Ticket:
    ticket = Ticket(
        title="算术",
        background="测试 worker 循环",
        scope="只用计算器",
        goal="计算 17 * 24 + 3",
        acceptance_criteria=[AcceptanceCriterion("包含 411", contains="411")],
    )
    ticket.transition(TicketStatus.READY)
    ticket.transition(TicketStatus.DISPATCHED)
    return ticket


def test_worker_executes_tool_then_answers() -> None:
    llm = MockLLM(
        [
            LLMResponse(
                tool_calls=(
                    ToolCall(
                        id="call_1",
                        name="calculator",
                        arguments={"expression": "17*24+3"},
                    ),
                )
            ),
            LLMResponse(content="计算结果是 411。"),
        ]
    )
    worker = Worker(llm=llm, tools=ToolRegistry([CalculatorTool()]))
    ticket = dispatched_ticket()

    run = worker.run(ticket)

    assert run.result.succeeded
    assert run.result.output == "计算结果是 411。"
    assert run.result.tool_calls == ["calculator"]
    assert ticket.status is TicketStatus.SUBMITTED
    # The tool observation was fed back to the model verbatim.
    second_call_messages = llm.calls[1]
    tool_messages = [m for m in second_call_messages if m.role == "tool"]
    assert tool_messages[0].content == "411"
    assert tool_messages[0].tool_call_id == "call_1"


def test_unknown_tool_is_fed_back_for_self_correction() -> None:
    llm = MockLLM(
        [
            LLMResponse(tool_calls=(ToolCall(id="c1", name="nope", arguments={}),)),
            LLMResponse(content="改用心算：411"),
        ]
    )
    worker = Worker(llm=llm, tools=ToolRegistry([CalculatorTool()]))

    run = worker.run(dispatched_ticket())

    assert run.result.succeeded
    tool_messages = [m for m in llm.calls[1] if m.role == "tool"]
    assert tool_messages[0].content.startswith("ERROR: unknown tool")


def test_step_budget_exhaustion_fails_cleanly() -> None:
    endless = [
        LLMResponse(
            tool_calls=(
                ToolCall(id=f"c{i}", name="calculator", arguments={"expression": "1+1"}),
            )
        )
        for i in range(10)
    ]
    worker = Worker(llm=MockLLM(endless), tools=ToolRegistry([CalculatorTool()]), max_steps=3)
    ticket = dispatched_ticket()

    run = worker.run(ticket)

    assert not run.result.succeeded
    assert run.result.error is not None and "step budget" in run.result.error
    assert ticket.status is TicketStatus.SUBMITTED  # still handed to the verifier


def test_ticket_contract_is_rendered_into_prompt() -> None:
    llm = MockLLM([LLMResponse(content="411")])
    worker = Worker(llm=llm, tools=ToolRegistry([CalculatorTool()]))

    worker.run(dispatched_ticket())

    prompt = llm.calls[0][1].content
    assert "只用计算器" in prompt  # scope
    assert "包含 411" in prompt  # acceptance checklist is visible to the worker
