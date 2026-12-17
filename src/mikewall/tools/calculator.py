"""A safe arithmetic calculator tool.

Expressions are parsed with :mod:`ast` and evaluated node by node
against an allow-list of operators — never with ``eval``. Anything
outside plain arithmetic (names, calls, attribute access, ...) is
rejected, so a model (or a prompt injection) cannot turn the
calculator into a code-execution channel.
"""

from __future__ import annotations

import ast
import math
import operator
from typing import Any

from mikewall.tools.base import BaseTool, ToolError

_BINARY_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}

_UNARY_OPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}

#: Guard against absurd exponents (e.g. 10**10**10) hanging the worker.
_MAX_EXPONENT = 1000
#: Guard against parser/evaluator recursion on huge expressions.
_MAX_EXPRESSION_CHARS = 1000


def _evaluate(node: ast.AST) -> float:
    if isinstance(node, ast.Expression):
        return _evaluate(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return float(node.value)
    if isinstance(node, ast.BinOp) and type(node.op) in _BINARY_OPS:
        left = _evaluate(node.left)
        right = _evaluate(node.right)
        if isinstance(node.op, ast.Pow) and abs(right) > _MAX_EXPONENT:
            raise ToolError(f"exponent too large (limit {_MAX_EXPONENT})")
        try:
            result = _BINARY_OPS[type(node.op)](left, right)
        except ZeroDivisionError as exc:
            raise ToolError("division by zero") from exc
        except (OverflowError, ValueError) as exc:
            raise ToolError(f"arithmetic overflow: {exc}") from exc
        if not math.isfinite(result):
            raise ToolError("arithmetic overflow: result is not finite")
        return result
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
        return _UNARY_OPS[type(node.op)](_evaluate(node.operand))
    raise ToolError(f"unsupported expression element: {type(node).__name__}")


class CalculatorTool(BaseTool):
    """Evaluate an arithmetic expression like ``17 * 24 + 3``."""

    name = "calculator"
    description = (
        "Evaluate an arithmetic expression (+, -, *, /, //, %, **, parentheses). "
        "Use this instead of doing mental math."
    )
    parameters = {
        "type": "object",
        "properties": {
            "expression": {
                "type": "string",
                "description": "The arithmetic expression to evaluate, e.g. '17*24+3'.",
            }
        },
        "required": ["expression"],
    }

    def run(self, **kwargs: Any) -> str:
        expression = kwargs.get("expression")
        if not isinstance(expression, str) or not expression.strip():
            raise ToolError("calculator requires a non-empty 'expression' string")
        if len(expression) > _MAX_EXPRESSION_CHARS:
            raise ToolError(
                f"expression too long ({len(expression)} chars, "
                f"limit {_MAX_EXPRESSION_CHARS})"
            )
        try:
            tree = ast.parse(expression, mode="eval")
            value = _evaluate(tree)
        except SyntaxError as exc:
            raise ToolError(f"could not parse expression {expression!r}: {exc.msg}") from exc
        except RecursionError as exc:
            raise ToolError("expression nested too deeply") from exc
        except (OverflowError, ValueError) as exc:
            raise ToolError(f"arithmetic overflow: {exc}") from exc
        if not math.isfinite(value):
            raise ToolError("arithmetic overflow: result is not finite")
        # Present integral results without a trailing ".0" so downstream
        # substring checks and humans both see the natural form.
        return str(int(value)) if value == int(value) else repr(value)
