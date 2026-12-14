"""Tools a worker can be given.

M1 ships the protocol, the registry (the worker's capability
boundary), and one safe built-in: the calculator. Web search, file
access, sandboxed code execution, and HTTP land in M2, each with a
permission tier enforced by the approval gate.
"""

from mikewall.tools.base import BaseTool, Tool, ToolError, ToolRegistry
from mikewall.tools.calculator import CalculatorTool

__all__ = ["BaseTool", "CalculatorTool", "Tool", "ToolError", "ToolRegistry"]
