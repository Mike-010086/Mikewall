"""Calculator safety and registry behaviour."""

import pytest

from mikewall.tools import CalculatorTool, ToolError, ToolRegistry


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("17*24+3", "411"),
        ("(1+2)*3", "9"),
        ("10/4", "2.5"),
        ("2**10", "1024"),
        ("-5+5", "0"),
        ("7//2", "3"),
        ("7%3", "1"),
    ],
)
def test_calculator_arithmetic(expression: str, expected: str) -> None:
    assert CalculatorTool().run(expression=expression) == expected


@pytest.mark.parametrize(
    "expression",
    [
        "__import__('os').system('echo pwned')",  # call / attribute access
        "open('/etc/passwd').read()",
        "x + 1",  # names are not arithmetic
        "[1, 2, 3]",  # containers
        "1; 2",  # statements
    ],
)
def test_calculator_rejects_non_arithmetic(expression: str) -> None:
    with pytest.raises(ToolError):
        CalculatorTool().run(expression=expression)


def test_calculator_division_by_zero_is_a_tool_error() -> None:
    with pytest.raises(ToolError, match="division by zero"):
        CalculatorTool().run(expression="1/0")


def test_registry_rejects_duplicates_and_unknown_tools() -> None:
    registry = ToolRegistry([CalculatorTool()])
    with pytest.raises(ValueError, match="duplicate"):
        registry.register(CalculatorTool())
    with pytest.raises(ToolError, match="unknown tool"):
        registry.execute("nope", {})
    assert "calculator" in registry
    assert registry.schemas()[0]["function"]["name"] == "calculator"
