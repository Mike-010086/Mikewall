"""Approval gate demo — dangerous tools stop the line. Fully offline.

A ``send_message`` tool is declared DANGEROUS (outward-facing), so the
worker cannot run it until an approver explicitly approves that exact
call. This demo runs the same ticket twice with a scripted MockLLM:

1. approver denies  -> the tool never runs, the worker gets the denial
   as an observation and reports that nothing was sent;
2. approver approves -> the tool runs exactly once.

No real message is sent: the tool only records into a list, and the
"LLM" is scripted. In production the approver callback is where a
human (CLI prompt, chat button, ...) makes the decision.

Run:
    pip install -e .
    python examples/approval_gate.py
"""

from __future__ import annotations

import sys
from typing import Any

from mikewall import (
    AcceptanceCriterion,
    ApprovalDecision,
    ApprovalGate,
    ApprovalRequest,
    GatedToolRegistry,
    PermissionTier,
    SimpleCoordinator,
    Worker,
)
from mikewall.core.llm import LLMResponse, MockLLM, ToolCall
from mikewall.tools import BaseTool


class SendMessageTool(BaseTool):
    """Stand-in for an outward action (send / publish / spend)."""

    name = "send_message"
    description = "Send a message to a recipient."
    parameters = {
        "type": "object",
        "properties": {
            "to": {"type": "string"},
            "body": {"type": "string"},
        },
        "required": ["to", "body"],
    }

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def run(self, **kwargs: Any) -> str:
        self.sent.append(kwargs)
        return f"message sent to {kwargs['to']}"


def run_once(approver, final_text: str) -> tuple[bool, SendMessageTool, ApprovalGate]:
    tool = SendMessageTool()
    gate = ApprovalGate(approver)
    registry = GatedToolRegistry(
        [tool], gate=gate, tiers={"send_message": PermissionTier.DANGEROUS}
    )
    llm = MockLLM(
        [
            LLMResponse(
                tool_calls=(
                    ToolCall(
                        id="call_1",
                        name="send_message",
                        arguments={"to": "team@example.com", "body": "发布完成"},
                    ),
                )
            ),
            LLMResponse(content=final_text),
        ]
    )
    coordinator = SimpleCoordinator(worker=Worker(llm=llm, tools=registry))
    outcome = coordinator.run_goal(
        goal="给团队发一条「发布完成」的消息，并汇报发送结果。",
        acceptance_criteria=[
            AcceptanceCriterion(
                description="最终答复如实汇报发送结果",
                check_type="exact_answer",
                params={"expected": final_text},
            )
        ],
        title="审批门示例",
        scope="只允许 send_message 工具；对外发送必须经人工审批。",
        constraints=["未经审批不得发送"],
    )
    verdict = "通过" if outcome.passed else "未通过"
    print(f"  工单状态：{outcome.ticket.status.value}（验收{verdict}）")
    print(f"  工具实际执行次数：{len(tool.sent)}")
    for record in gate.records:
        verdict = "批准" if record.decision.approved else "拒绝"
        print(
            f"  审批记录：{record.request.tool_name} "
            f"参数={record.request.arguments} -> {verdict}"
            f"（{record.decision.reason or record.source}）"
        )
    return outcome.passed, tool, gate


def main() -> int:
    def deny(request: ApprovalRequest) -> ApprovalDecision:
        print(f"  审批人看到：{request.tool_name} {request.arguments}")
        return ApprovalDecision.deny("现在不发，先等确认")

    def approve(request: ApprovalRequest) -> ApprovalDecision:
        print(f"  审批人看到：{request.tool_name} {request.arguments}")
        return ApprovalDecision.approve("确认发送")

    print("场景一：审批拒绝（工具不应执行）")
    passed1, tool1, _ = run_once(deny, "未发送：审批未通过，消息没有发出。")

    print("场景二：审批批准（工具执行一次）")
    passed2, tool2, _ = run_once(approve, "已发送：消息已发给团队。")

    ok = passed1 and passed2 and len(tool1.sent) == 0 and len(tool2.sent) == 1
    print(f"\n结果：{'符合预期（拒绝不执行、批准才执行）' if ok else '不符合预期'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
