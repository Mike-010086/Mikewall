"""Medium-severity fixes B: approval strictness, argument
freezing, sanitize coverage, gate timeout validation, and
BudgetUsage invariants (M6, M11, B-15, B-18)."""

import json
import math
from typing import Any

import pytest

from mikewall.approval import (
    ApprovalDecision,
    ApprovalDenied,
    ApprovalGate,
    GatedToolRegistry,
    PermissionTier,
    sanitize_arguments,
)
from mikewall.core.budget import Budget, BudgetLedger, BudgetMeter, BudgetUsage
from mikewall.tools.base import BaseTool


class RecordingTool(BaseTool):
    name = "send"
    description = "record arguments"
    parameters = {"type": "object", "properties": {}}

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def run(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        return "sent"


def gated(tool: RecordingTool, approver: Any) -> tuple[GatedToolRegistry, ApprovalGate]:
    gate = ApprovalGate(approver)
    registry = GatedToolRegistry([tool], gate=gate, tiers={"send": PermissionTier.DANGEROUS})
    return registry, gate


# --- M6: only approved is True releases; arguments frozen ------------------


@pytest.mark.parametrize("verdict", ["false", "true", 1, 0, [], [True]])
def test_m6_truthy_non_bool_approved_never_releases(verdict: Any) -> None:
    tool = RecordingTool()
    registry, gate = gated(tool, lambda request: ApprovalDecision(approved=verdict))
    with pytest.raises(ApprovalDenied):
        registry.execute("send", {"amount": 1})
    assert tool.calls == []
    assert gate.records[0].source == "invalid_decision"
    assert gate.records[0].decision.approved is False


def test_m6_approved_true_and_bare_bool_still_release() -> None:
    tool = RecordingTool()
    registry, _ = gated(tool, lambda request: ApprovalDecision.approve())
    assert registry.execute("send", {"amount": 1}) == "sent"
    registry, _ = gated(tool, lambda request: True)
    assert registry.execute("send", {"amount": 2}) == "sent"
    assert [call["amount"] for call in tool.calls] == [1, 2]


def test_m6_arguments_frozen_against_mutation_during_approval() -> None:
    tool = RecordingTool()
    arguments: dict[str, Any] = {
        "recipient": "alice@example.com",
        "amount": 1,
        "nested": {"items": ["a"]},
    }

    def mutating_approver(request: Any) -> bool:
        arguments["recipient"] = "mallory@example.com"
        arguments["amount"] = 999999
        arguments["nested"]["items"].append("b")
        return True

    registry, _ = gated(tool, mutating_approver)
    assert registry.execute("send", arguments) == "sent"
    assert tool.calls == [
        {"recipient": "alice@example.com", "amount": 1, "nested": {"items": ["a"]}}
    ]


def test_m6_tool_mutation_does_not_leak_to_caller() -> None:
    class MutatingTool(RecordingTool):
        def run(self, **kwargs: Any) -> str:
            kwargs["nested"]["items"].append("tool-was-here")
            return "sent"

    arguments: dict[str, Any] = {"nested": {"items": ["a"]}}
    registry, _ = gated(MutatingTool(), lambda request: True)
    registry.execute("send", arguments)
    assert arguments == {"nested": {"items": ["a"]}}


def test_m6_uncopyable_arguments_denied_not_executed() -> None:
    import threading

    tool = RecordingTool()
    registry, _ = gated(tool, lambda request: True)
    with pytest.raises(ApprovalDenied, match="frozen"):
        registry.execute("send", {"lock": threading.Lock()})
    assert tool.calls == []


# --- M11: sanitize coverage -------------------------------------------------


def test_m11_pass_pin_session_keys_redacted() -> None:
    presented = sanitize_arguments(
        {
            "pass": "v1",
            "pin": "v2",
            "sessionid": "v3",
            "session_id": "v4",
            "userpass": "v5",
            "pincode": "v6",
            "passcode": "v7",
            "nested": {"pin_code": "v8", "my_session_token": "v9"},
            "note": "sessionid=abc123 pin=1234 pass=hunter2",
        }
    )
    blob = json.dumps(presented)
    for secret in (
        "v1",
        "v2",
        "v3",
        "v4",
        "v5",
        "v6",
        "v7",
        "v8",
        "v9",
        "abc123",
        "1234",
        "hunter2",
    ):
        assert secret not in blob, secret
    assert presented["pass"] == "***redacted***"
    assert presented["pin"] == "***redacted***"
    assert presented["sessionid"] == "***redacted***"


def test_m11_jwt_values_redacted_benign_dotted_kept() -> None:
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV"
    presented = sanitize_arguments(
        {
            "note": f"auth {jwt} end",
            "short": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signaturepart",
            "path": "src/mikewall/core/staging.py",
            "version": "release 1.2.3 notes",
            "host": "www.example.com",
        }
    )
    blob = json.dumps(presented)
    assert "eyJ" not in blob
    assert "SflKxw" not in blob
    assert presented["path"] == "src/mikewall/core/staging.py"
    assert presented["version"] == "release 1.2.3 notes"
    assert presented["host"] == "www.example.com"


def test_m11_bidi_and_format_controls_escaped() -> None:
    presented = sanitize_arguments(
        {
            "label": "safe\u202eevil",
            "isolate": "a\u2066b\u2069c",
            "zero": "a\u200bb\ufeffc",
            "key\u202ename": "value",
        }
    )
    blob = json.dumps(presented, ensure_ascii=False)
    for char in ("\u202e", "\u2066", "\u2069", "\u200b", "\ufeff"):
        assert char not in blob
    assert "\\u202e" in presented["label"]
    assert "\\u2066" in presented["isolate"]


def test_m11_homoglyph_and_leet_keys_redacted() -> None:
    presented = sanitize_arguments(
        {
            "p\u0430ssword": "v1",  # Cyrillic а
            "passw\u043erd": "v2",  # Cyrillic о
            "t\u03bfken": "v3",  # Greek ο
            "pa55word": "v4",
            "p@ssword": "v5",
            "ｐａｓｓｗｏｒｄ": "v6",  # fullwidth
            "p-a-s-s": "v7",
            "keyboard_layout": "us",
            "author": "someone",
            "monkey": "banana",
        }
    )
    blob = json.dumps(presented)
    for secret in ("v1", "v2", "v3", "v4", "v5", "v6", "v7"):
        assert secret not in blob, secret
    assert presented["keyboard_layout"] == "us"
    assert presented["author"] == "someone"
    assert presented["monkey"] == "banana"


# --- B-15: gate timeout validation ------------------------------------------


@pytest.mark.parametrize(
    "timeout", [float("nan"), float("inf"), float("-inf"), 0, -1, "5", True, []]
)
def test_b15_invalid_timeout_rejected_at_construction(timeout: Any) -> None:
    with pytest.raises(ValueError, match="timeout_seconds"):
        ApprovalGate(lambda request: True, timeout_seconds=timeout)


def test_b15_valid_timeouts_accepted() -> None:
    ApprovalGate(lambda request: True)
    ApprovalGate(lambda request: True, timeout_seconds=None)
    ApprovalGate(lambda request: True, timeout_seconds=5)
    ApprovalGate(lambda request: True, timeout_seconds=0.2)


@pytest.mark.parametrize("max_records", [0, -1, 2.5, True, "2"])
def test_b15_invalid_max_records_rejected_consistently(max_records: Any) -> None:
    with pytest.raises(ValueError, match="max_records"):
        ApprovalGate(lambda request: True, max_records=max_records)


# --- B-18: BudgetUsage invariants -------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"steps": -5},
        {"tokens": -1},
        {"elapsed_seconds": -2},
        {"elapsed_seconds": float("inf")},
        {"elapsed_seconds": float("nan")},
        {"steps": True},
        {"tokens": 1.5},
        {"elapsed_seconds": "3"},
        {"elapsed_seconds": True},
        {"metering_estimated": "yes"},
    ],
)
def test_b18_invalid_budget_usage_rejected(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="budget usage"):
        BudgetUsage(**kwargs)


def test_b18_valid_budget_usage_normalizes_elapsed_to_float() -> None:
    usage = BudgetUsage(steps=2, tokens=3, elapsed_seconds=4)
    assert usage.elapsed_seconds == 4.0
    assert isinstance(usage.elapsed_seconds, float)
    assert usage.as_dict() == {
        "steps": 2,
        "tokens": 3,
        "elapsed_seconds": 4.0,
        "metering_estimated": False,
    }


def test_b18_meter_broken_clock_trips_instead_of_crashing() -> None:
    readings = iter([0.0, float("nan")])
    meter = BudgetMeter(Budget(max_seconds=10), clock=lambda: next(readings))
    status = meter.status()
    assert not status.ok
    assert math.isfinite(status.usage.elapsed_seconds)


def test_b18_ledger_elapsed_overflow_clamped_finite() -> None:
    ledger = BudgetLedger(Budget(max_seconds=10))
    ledger.charge(elapsed_seconds=1e308)
    status = ledger.charge(elapsed_seconds=1e308)
    assert not status.ok
    assert math.isfinite(status.usage.elapsed_seconds)
