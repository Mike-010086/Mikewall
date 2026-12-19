"""Budget circuit-breaker demo — over budget is never "done". Offline.

A budget is declared on the ticket before dispatch (steps / tokens /
seconds). Crossing it moves the ticket to the terminal
``BUDGET_EXCEEDED`` state: the delivery is not verified and never
released as done, however good the partial output looks.
Note the boundary: usage is known only after a call returns, so
stopping after crossing the limit is not a cap on what the
crossing call cost.

This demo runs the same goal twice with a scripted MockLLM:

1. within budget  -> verified and DONE;
2. token usage busts the budget on a call that *also* produced the
   correct answer -> BUDGET_EXCEEDED, verification never runs.

Run:
    pip install -e .
    python examples/budget_limit.py
"""

from __future__ import annotations

import sys

from mikewall import AcceptanceCriterion, Budget, SimpleCoordinator, Worker
from mikewall.core.llm import LLMResponse, MockLLM, Usage
from mikewall.tools import CalculatorTool, ToolRegistry


def run_once(usage: Usage, budget: Budget) -> bool:
    llm = MockLLM([LLMResponse(content="411", usage=usage)])
    coordinator = SimpleCoordinator(
        worker=Worker(llm=llm, tools=ToolRegistry([CalculatorTool()]))
    )
    outcome = coordinator.run_goal(
        goal="计算 17 * 24 + 3，只给出最终数值。",
        acceptance_criteria=[
            AcceptanceCriterion(
                description="最终答复恰好是正确结果 411",
                check_type="exact_answer",
                params={"expected": 411},
            )
        ],
        title="预算示例",
        scope="只允许使用计算器工具。",
        budget=budget,
    )
    status = outcome.run.budget_status
    verdict = "通过" if outcome.passed else "未通过"
    print(f"  工单状态：{outcome.ticket.status.value}（验收{verdict}）")
    if status is not None:
        print(
            f"  预算用量：steps={status.usage.steps} tokens={status.usage.tokens}"
            + (f"；超限原因：{status.exceeded_reason}" if status.exceeded_reason else "")
        )
    print(f"  验收条目数：{len(outcome.report.verdicts)}（0 表示未进入验收）")
    return outcome.passed


def main() -> int:
    print("场景一：预算内（max_tokens=1000，实际 300）")
    passed1 = run_once(
        Usage(prompt_tokens=200, completion_tokens=100), Budget(max_tokens=1000)
    )

    print("场景二：超预算（max_tokens=1000，实际 1100，答案本身是对的）")
    passed2 = run_once(
        Usage(prompt_tokens=900, completion_tokens=200), Budget(max_tokens=1000)
    )

    ok = passed1 and not passed2
    print(f"\n结果：{'符合预期（超预算不验收、不放行）' if ok else '不符合预期'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
