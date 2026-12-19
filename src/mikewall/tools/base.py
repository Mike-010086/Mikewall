"""Tool protocol and registry.

A tool is anything with a name, a JSON-schema description the model
can read, and a ``run`` method. Tools fail by raising
:class:`ToolError`; the worker feeds that error back to the model so
it can self-correct instead of crashing the whole ticket. Any
other exception escaping a tool is converted to ``ToolError`` by
the registry for the same reason — a buggy tool is an observation
for the model, not a ticket crash. (``BaseException`` such as
``KeyboardInterrupt`` is never converted.)

Permission tiers (read-only vs. side-effecting vs. dangerous) are
enforced by the approval gate (``mikewall.approval``) when tools are
wired through ``GatedToolRegistry``; a plain registry does not
intercept dangerous tools.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from mikewall.errors import MikewallError


class ToolError(MikewallError):
    """A tool failed in a way the model should hear about and retry."""


@runtime_checkable
class Tool(Protocol):
    """Interface every Mikewall tool implements."""

    name: str
    description: str
    parameters: dict[str, Any]  # JSON Schema for the arguments object

    def run(self, **kwargs: Any) -> str:
        """Execute the tool and return a text result for the model."""
        ...

    def schema(self) -> dict[str, Any]:
        """OpenAI-compatible function-calling schema for this tool."""
        ...


class BaseTool:
    """Convenience base class providing :meth:`schema`."""

    name: str = ""
    description: str = ""
    parameters: dict[str, Any] = {"type": "object", "properties": {}}

    def run(self, **kwargs: Any) -> str:  # pragma: no cover - overridden
        raise NotImplementedError

    def schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class ToolRegistry:
    """Name -> tool mapping handed to a worker.

    The registry is the worker's capability boundary: a worker can
    only invoke tools it was explicitly given, which is how scope
    control on a ticket becomes enforceable rather than advisory.
    """

    def __init__(self, tools: list[Tool] | None = None) -> None:
        self._tools: dict[str, Tool] = {}
        for tool in tools or []:
            self.register(tool)

    def register(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"duplicate tool name: {tool.name!r}")
        self._tools[tool.name] = tool

    def schemas(self) -> list[dict[str, Any]]:
        """Function-calling schemas for every registered tool."""
        return [tool.schema() for tool in self._tools.values()]

    def execute(self, name: str, arguments: dict[str, Any]) -> str:
        """Run one tool by name.

        Raises:
            ToolError: unknown tool, bad arguments, the tool itself
                reported a failure, the tool raised an unexpected
                exception, or it returned a non-string result.
                Always safe to show to the model; the original
                exception is chained for operator-side debugging.
        """
        tool = self._tools.get(name)
        if tool is None:
            known = ", ".join(sorted(self._tools)) or "(none)"
            raise ToolError(f"unknown tool {name!r}; available tools: {known}")
        try:
            result = tool.run(**arguments)
        except ToolError:
            raise
        except TypeError as exc:
            raise ToolError(f"bad arguments for tool {name!r}: {exc}") from exc
        except Exception as exc:
            # Unexpected tool failure (ValueError, OverflowError,
            # RecursionError, ...): feed it back as an observation
            # instead of crashing the worker loop. The message is
            # capped so a verbose exception cannot flood the prompt.
            detail = f"{type(exc).__name__}: {exc}"
            if len(detail) > 500:
                detail = detail[:500] + "...[truncated]"
            raise ToolError(f"tool {name!r} failed: {detail}") from exc
        if not isinstance(result, str):
            raise ToolError(
                f"tool {name!r} returned a non-string result "
                f"({type(result).__name__}); tools must return text"
            )
        return result

    def __contains__(self, name: str) -> bool:
        return name in self._tools

    def __len__(self) -> int:
        return len(self._tools)
