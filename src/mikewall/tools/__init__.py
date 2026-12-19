"""Tools a worker can be given.

Currently shipped: the protocol, the registry (the worker's
capability boundary), and one safe built-in: the calculator. No
web-search, file-access, sandboxed-code-execution, or HTTP tool is
built in; callers supply their own tools, each with a permission
tier enforced by the approval gate when wired through
``GatedToolRegistry``.
"""

from mikewall.tools.base import BaseTool, Tool, ToolError, ToolRegistry
from mikewall.tools.calculator import CalculatorTool

__all__ = ["BaseTool", "CalculatorTool", "Tool", "ToolError", "ToolRegistry"]
