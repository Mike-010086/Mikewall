"""One-command demo: supervise() + acceptance report, fully offline.

Run:
    pip install -e . && python examples/demo.py

Uses the deterministic DemoLLM from quickstart.py (no API key). The
checks are explicit specs ("exact_answer:411") — supervise() refuses
natural-language checks it cannot convert reliably instead of
guessing. Swap DemoLLM for OpenAICompatibleClient to run the same
ticket against a real model.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from quickstart import DemoLLM  # noqa: E402

from mikewall import Budget, supervise  # noqa: E402
from mikewall.tools import CalculatorTool, ToolRegistry  # noqa: E402


def main() -> int:
    result = supervise(
        "计算 17 * 24 + 3，只给出最终数值（不要解释）。",
        ["exact_answer:411"],
        llm=DemoLLM(),
        tools=ToolRegistry([CalculatorTool()]),
        budget=Budget(max_steps=10),
    )
    print(result.report_markdown)
    print(f"passed={result.passed} status={result.ticket.status.value}")
    return 0 if result.passed else 1


if __name__ == "__main__":
    sys.exit(main())
