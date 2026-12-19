"""End-to-end Mikewall demo — runs fully offline, no API key needed.

A coordinator wraps a goal in a closed-loop ticket, a worker agent
executes it with the calculator tool, and an independent verifier
checks the result against the acceptance checklist.

The "LLM" here is a tiny deterministic stand-in so the demo works
anywhere. Swap ``DemoLLM`` for ``OpenAICompatibleClient`` (key via
the ``MIKEWALL_LLM_API_KEY`` environment variable) and the exact same
ticket runs against a real model — that swap is the whole point of
the LLM abstraction.

Run:
    pip install -e .
    python examples/quickstart.py
"""

from __future__ import annotations

import re
import sys
from collections.abc import Sequence
from typing import Any

from mikewall import AcceptanceCriterion, SimpleCoordinator, Worker
from mikewall.core.llm import LLMResponse, Message, ToolCall
from mikewall.tools import CalculatorTool, ToolRegistry


class DemoLLM:
    """Deterministic offline stand-in for a real model.

    It reads the arithmetic expression out of the ticket, asks for
    the calculator tool, then reports the tool's answer as its final
    result — the same two-step shape a real model produces.
    """

    def complete(
        self,
        messages: Sequence[Message],
        tools: Sequence[dict[str, Any]] = (),
    ) -> LLMResponse:
        tool_results = [m for m in messages if m.role == "tool"]
        if tool_results:
            answer = tool_results[-1].content
            return LLMResponse(content=f"{answer}")
        prompt = messages[-1].content
        match = re.search(r"[\d\s\.\+\-\*/\(\)%]{3,}", prompt)
        expression = match.group(0).strip() if match else "0"
        return LLMResponse(
            tool_calls=(
                ToolCall(id="call_1", name="calculator", arguments={"expression": expression}),
            )
        )


def main() -> int:
    coordinator = SimpleCoordinator(
        worker=Worker(llm=DemoLLM(), tools=ToolRegistry([CalculatorTool()]))
    )
    outcome = coordinator.run_goal(
        goal="计算 17 * 24 + 3，只给出最终数值（不要解释）。",
        acceptance_criteria=[
            # exact_answer, not contains: a substring check would
            # pass "不是411而是412" and "4110"; the whole final
            # output must be exactly the numeric answer.
            AcceptanceCriterion(
                description="最终答复恰好是正确结果 411",
                check_type="exact_answer",
                params={"expected": 411},
            )
        ],
        title="算术工单示例",
        background="演示闭环工单的完整生命周期：派发、执行、独立验收。",
        scope="只允许使用计算器工具；不访问网络与文件系统。",
        constraints=["必须用计算器工具计算，不许心算"],
    )

    ticket = outcome.ticket
    print(f"工单 {ticket.id}：{ticket.title}")
    print("生命周期：" + " -> ".join(
        [ticket.history[0].from_status.value]
        + [change.to_status.value for change in ticket.history]
    ))
    print("\n执行轨迹：")
    for step in outcome.run.trace:
        print(f"  [{step.kind}] {step.detail}")
    print("\n独立验收：")
    print(outcome.report.summary())
    print(f"\n最终状态：{ticket.status.value}（验收{'通过' if outcome.passed else '未通过'}）")
    return 0 if outcome.passed else 1


if __name__ == "__main__":
    sys.exit(main())
