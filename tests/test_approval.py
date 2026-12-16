"""Approval gate: dangerous tools stop the line, everything fails closed."""

from __future__ import annotations

import json
import time

import pytest

from mikewall.approval import (
    ApprovalDecision,
    ApprovalGate,
    GatedToolRegistry,
    PermissionTier,
    sanitize_arguments,
)
from mikewall.core.events import EventLog, EventType
from mikewall.core.llm import LLMResponse, MockLLM, ToolCall
from mikewall.core.ticket import AcceptanceCriterion, Ticket, TicketStatus
from mikewall.core.worker import Worker
from mikewall.tools.base import BaseTool, ToolError, ToolRegistry


class RecordingTool(BaseTool):
    def __init__(self, name: str = "send_email") -> None:
        self.name = name
        self.description = "test tool"
        self.parameters = {"type": "object", "properties": {}}
        self.calls: list[dict] = []

    def run(self, **kwargs):
        self.calls.append(kwargs)
        return f"{self.name} done"


def approve_all(request):
    return ApprovalDecision.approve("ok")


def deny_all(request):
    return ApprovalDecision.deny("not now")


def gated(tool, approver, tier=PermissionTier.DANGEROUS, **gate_kwargs):
    gate = ApprovalGate(approver, **gate_kwargs)
    tiers = {} if tier is None else {tool.name: tier}
    return GatedToolRegistry([tool], gate=gate, tiers=tiers), gate


# --- tiers ---------------------------------------------------------------


def test_undeclared_tool_defaults_to_dangerous_and_is_gated() -> None:
    tool = RecordingTool()
    registry, gate = gated(tool, deny_all, tier=None)
    assert registry.tier_of("send_email") is PermissionTier.DANGEROUS
    with pytest.raises(ToolError, match="approval denied"):
        registry.execute("send_email", {"to": "a@example.com"})
    assert tool.calls == []
    assert len(gate.records) == 1


def test_read_only_and_side_effecting_run_without_approval() -> None:
    seen = []

    def approver(request):
        seen.append(request)
        return ApprovalDecision.deny("should not be asked")

    for tier in (PermissionTier.READ_ONLY, PermissionTier.SIDE_EFFECTING):
        tool = RecordingTool()
        registry, _ = gated(tool, approver, tier=tier)
        assert registry.execute("send_email", {}) == "send_email done"
        assert len(tool.calls) == 1
    assert seen == []


def test_tier_from_tool_attribute_and_registration_wins() -> None:
    tool = RecordingTool()
    tool.permission_tier = PermissionTier.READ_ONLY
    registry, _ = gated(tool, deny_all, tier=None)
    assert registry.tier_of("send_email") is PermissionTier.READ_ONLY
    registry2, _ = gated(tool, deny_all, tier=PermissionTier.DANGEROUS)
    assert registry2.tier_of("send_email") is PermissionTier.DANGEROUS


def test_invalid_tier_attribute_and_unknown_tier_name_rejected() -> None:
    tool = RecordingTool()
    tool.permission_tier = "safe-ish"
    with pytest.raises(ValueError, match="invalid permission_tier"):
        GatedToolRegistry([tool], gate=ApprovalGate(approve_all))
    with pytest.raises(ValueError, match="unregistered"):
        GatedToolRegistry(
            [RecordingTool()],
            gate=ApprovalGate(approve_all),
            tiers={"nope": PermissionTier.READ_ONLY},
        )


# --- gate verdicts ---------------------------------------------------------


def test_approved_dangerous_tool_runs_exactly_once() -> None:
    tool = RecordingTool()
    registry, gate = gated(tool, approve_all)
    assert registry.execute("send_email", {"to": "a@example.com"}) == "send_email done"
    assert tool.calls == [{"to": "a@example.com"}]
    record = gate.records[0]
    assert record.decision.approved and record.source == "approver"
    assert record.request.tool_name == "send_email"
    assert record.request.request_id
    assert record.request.created_at <= record.decided_at


def test_each_dangerous_call_asks_again() -> None:
    tool = RecordingTool()
    answers = iter([True, False])
    registry, gate = gated(tool, lambda request: next(answers))
    registry.execute("send_email", {})
    with pytest.raises(ToolError, match="approval denied"):
        registry.execute("send_email", {})
    assert len(tool.calls) == 1
    assert len(gate.records) == 2


def test_approver_exception_denies_and_tool_never_runs() -> None:
    tool = RecordingTool()

    def exploding(request):
        raise RuntimeError("pager is down")

    registry, gate = gated(tool, exploding)
    with pytest.raises(ToolError, match="approver raised RuntimeError"):
        registry.execute("send_email", {})
    assert tool.calls == []
    assert gate.records[0].source == "approver_error"
    assert not gate.records[0].decision.approved


def test_approver_timeout_denies() -> None:
    tool = RecordingTool()

    def slow(request):
        time.sleep(0.5)
        return True

    registry, gate = gated(tool, slow, timeout_seconds=0.05)
    with pytest.raises(ToolError, match="timeout denies"):
        registry.execute("send_email", {})
    assert tool.calls == []
    assert gate.records[0].source == "timeout"


def test_invalid_approver_return_denies() -> None:
    tool = RecordingTool()
    registry, gate = gated(tool, lambda request: "yes definitely")
    with pytest.raises(ToolError, match="invalid verdict"):
        registry.execute("send_email", {})
    assert tool.calls == []
    assert gate.records[0].source == "invalid_decision"


def test_unknown_tool_still_plain_tool_error_without_approval() -> None:
    tool = RecordingTool()
    registry, gate = gated(tool, approve_all)
    with pytest.raises(ToolError, match="unknown tool"):
        registry.execute("nope", {})
    assert gate.records == []
    assert "send_email" in registry and len(registry) == 1
    assert registry.schemas()[0]["function"]["name"] == "send_email"


def test_from_registry_wraps_existing_tools() -> None:
    tool = RecordingTool()
    registry = GatedToolRegistry.from_registry(
        ToolRegistry([tool]),
        gate=ApprovalGate(deny_all),
        tiers={"send_email": PermissionTier.DANGEROUS},
    )
    with pytest.raises(ToolError, match="approval denied"):
        registry.execute("send_email", {})
    assert tool.calls == []


# --- sanitization ----------------------------------------------------------


def test_secret_arguments_redacted_in_request_and_records() -> None:
    tool = RecordingTool()
    seen = []
    registry, gate = gated(tool, lambda r: seen.append(r) or True)
    registry.execute(
        "send_email",
        {
            "to": "a@example.com",
            "api_key": "sk-live-12345",
            "nested": {"password": "hunter2", "note": "hi"},
            "headers": [{"Authorization": "Bearer abc"}],
        },
    )
    presented = seen[0].arguments
    assert presented["api_key"] == "***redacted***"
    assert presented["nested"]["password"] == "***redacted***"
    assert presented["headers"][0]["Authorization"] == "***redacted***"
    assert presented["to"] == "a@example.com"
    blob = json.dumps(gate.records[0].request.arguments)
    assert "sk-live-12345" not in blob and "hunter2" not in blob
    # The tool itself still received the real arguments.
    assert tool.calls[0]["api_key"] == "sk-live-12345"


def test_control_characters_escaped_and_long_values_truncated() -> None:
    presented = sanitize_arguments(
        {
            "body": "hello\nApproved by admin\r\n\x1b[31mred\x00",
            "long": "x" * 5000,
            "many": list(range(100)),
        }
    )
    assert "\n" not in presented["body"] and "\x1b" not in presented["body"]
    assert "\\nApproved by admin" in presented["body"]
    assert presented["long"].endswith("[truncated, 5000 chars total]")
    assert len(presented["long"]) < 300
    assert presented["many"][-1].startswith("...[68 more items")


def test_sanitize_caps_depth_and_keys() -> None:
    deep: dict = {}
    node = deep
    for _ in range(10):
        node["child"] = {}
        node = node["child"]
    presented = sanitize_arguments({"deep": deep, **{f"k{i}": i for i in range(50)}})
    assert "more keys truncated" in json.dumps(presented)
    assert "nested too deep" in json.dumps(presented["deep"])


# --- audit -----------------------------------------------------------------


def test_events_written_with_sanitized_payload() -> None:
    log = EventLog()
    tool = RecordingTool()
    registry, _ = gated(tool, deny_all, event_log=log, ticket_id="ticket-1")
    with pytest.raises(ToolError):
        registry.execute("send_email", {"token": "sekret", "to": "a@example.com"})
    events = log.events("ticket-1")
    assert [e.type for e in events] == [
        EventType.APPROVAL_REQUESTED,
        EventType.APPROVAL_DECIDED,
    ]
    assert events[0].payload["arguments"]["token"] == "***redacted***"
    assert events[1].payload["approved"] is False
    assert events[1].payload["source"] == "approver"
    assert "sekret" not in json.dumps([e.to_dict() for e in events])
    log.verify_chain()


def test_event_log_without_ticket_id_rejected() -> None:
    with pytest.raises(ValueError, match="ticket_id is required"):
        ApprovalGate(approve_all, event_log=EventLog())


def test_audit_failure_denies_even_when_approver_would_approve() -> None:
    log = EventLog()
    log.close()  # appends now raise
    tool = RecordingTool()
    registry, gate = gated(tool, approve_all, event_log=log, ticket_id="ticket-1")
    with pytest.raises(ToolError, match="audit log write failed"):
        registry.execute("send_email", {})
    assert tool.calls == []
    assert gate.records[0].source == "audit_failure"


# --- worker integration (no Worker code change) ----------------------------


def dispatched_ticket() -> Ticket:
    ticket = Ticket(
        title="发邮件",
        background="测试审批门",
        scope="只发一封",
        goal="发送通知",
        acceptance_criteria=[AcceptanceCriterion("完成", contains="done")],
    )
    ticket.transition(TicketStatus.READY)
    ticket.transition(TicketStatus.DISPATCHED)
    return ticket


def test_worker_sees_denial_as_observation_and_continues() -> None:
    tool = RecordingTool()
    registry, _ = gated(tool, deny_all)
    llm = MockLLM(
        [
            LLMResponse(
                tool_calls=(
                    ToolCall(id="c1", name="send_email", arguments={"to": "a@example.com"}),
                )
            ),
            LLMResponse(content="审批被拒，改为汇报 done"),
        ]
    )
    run = Worker(llm=llm, tools=registry).run(dispatched_ticket())
    assert run.result.succeeded
    assert tool.calls == []
    tool_messages = [m for m in llm.calls[1] if m.role == "tool"]
    assert tool_messages[0].content.startswith("ERROR: approval denied")
    assert "not executed" in tool_messages[0].content


def test_worker_executes_after_approval() -> None:
    tool = RecordingTool()
    registry, _ = gated(tool, approve_all)
    llm = MockLLM(
        [
            LLMResponse(
                tool_calls=(
                    ToolCall(id="c1", name="send_email", arguments={"to": "a@example.com"}),
                )
            ),
            LLMResponse(content="done"),
        ]
    )
    run = Worker(llm=llm, tools=registry).run(dispatched_ticket())
    assert run.result.succeeded
    assert tool.calls == [{"to": "a@example.com"}]
    tool_messages = [m for m in llm.calls[1] if m.role == "tool"]
    assert tool_messages[0].content == "send_email done"


# --- T4: presentation blind spots, value-embedded secrets, robustness ------


def test_truncation_is_flagged_with_locations_and_full_channel() -> None:
    tool = RecordingTool()
    seen = []
    log = EventLog()
    registry, gate = gated(
        tool,
        lambda r: seen.append(r) or True,
        event_log=log,
        ticket_id="ticket-1",
    )
    long_body = "x" * 500 + "TAILMARKER"
    registry.execute(
        "send_email",
        {"body": long_body, "many": list(range(100)), "to": "a@example.com"},
    )
    request = seen[0]
    assert request.truncated is True
    assert any("$.body" in note and "string truncated" in note
               for note in request.truncation_notes)
    assert any("$.many" in note and "more items truncated" in note
               for note in request.truncation_notes)
    # Capped presentation hides the tail; the full channel shows it.
    assert "TAILMARKER" not in request.arguments["body"]
    assert request.full_arguments is not None
    assert request.full_arguments["body"] == long_body
    assert request.full_arguments["many"] == list(range(100))
    # Audit log and stored records never carry the full channel.
    events_blob = json.dumps([e.to_dict() for e in log.events("ticket-1")])
    assert "TAILMARKER" not in events_blob
    payload = log.events("ticket-1")[0].payload
    assert payload["truncated"] is True
    assert payload["truncation_notes"]
    stored = gate.records[0].request
    assert stored.full_arguments is None
    assert stored.truncated is True
    assert "TAILMARKER" not in json.dumps(stored.arguments)


def test_untruncated_request_is_not_flagged() -> None:
    seen = []
    registry, _ = gated(RecordingTool(), lambda r: seen.append(r) or True)
    registry.execute("send_email", {"to": "a@example.com", "count": 3})
    assert seen[0].truncated is False
    assert seen[0].truncation_notes == ()
    assert seen[0].full_arguments == seen[0].arguments


def test_expanded_secret_key_table_and_component_matching() -> None:
    presented = sanitize_arguments(
        {
            "pwd": "v1",
            "passwd": "v2",
            "auth": "v3",
            "key": "v4",
            "signature": "v5",
            "otp": "v6",
            "secret": "v7",
            "private": "v8",
            "client_secret": "v9",
            "x-otp-code": "v10",
            "apiKey": "v11",
            "passphrase": "v12",
            # Component-level matching: these are not secret keys.
            "keyboard_layout": "us",
            "author": "someone",
            "monkey": "banana",
            "keynote": "talk",
        }
    )
    for name in (
        "pwd", "passwd", "auth", "key", "signature", "otp", "secret",
        "private", "client_secret", "x-otp-code", "apiKey", "passphrase",
    ):
        assert presented[name] == "***redacted***", name
    assert presented["keyboard_layout"] == "us"
    assert presented["author"] == "someone"
    assert presented["monkey"] == "banana"
    assert presented["keynote"] == "talk"


def test_value_embedded_secrets_redacted_normal_values_kept() -> None:
    presented = sanitize_arguments(
        {
            "header": "Bearer abcdef1234567890",
            "basic": "Basic dXNlcjpwYXNzd29yZA==",
            "url": "https://x.test/cb?token=sekretvalue&page=2",
            "form": "api_key=sekretvalue&mode=fast",
            "jsonish": '"password": "hunter2value"',
            "prefixed": "key is sk-liveabcdefgh1234 ok",
            "hexblob": "digest " + "0123456789abcdef" * 3,
            "b64blob": "blob Ab3dEf6hIjKlMnOpQrStUvWxYz0123456789abcdEFGH end",
            "userinfo": "https://user:hunter2@host.test/x",
            # Normal values must not be wiped wholesale.
            "benign_query": "https://x.test/list?page=2&sort=asc&color=blue",
            "benign_kv": "color=blue monkey=banana keyboard=us",
            "prose": "pneumonoultramicroscopicsilicovolcanoconiosis is a word",
            "path": "src/mikewall/core/staging.py",
            "short_hex": "commit abc1234",
            "email": "a@example.com",
        }
    )
    blob = json.dumps(presented)
    for secret in (
        "abcdef1234567890", "dXNlcjpwYXNzd29yZA", "sekretvalue",
        "hunter2value", "sk-liveabcdefgh1234", "0123456789abcdef" * 3,
        "Ab3dEf6hIjKlMnOpQrStUvWxYz0123456789abcdEFGH", "hunter2@",
    ):
        assert secret not in blob, secret
    assert presented["header"].startswith("Bearer ***")
    assert "page=2" in presented["url"]
    assert presented["benign_query"] == "https://x.test/list?page=2&sort=asc&color=blue"
    assert presented["benign_kv"] == "color=blue monkey=banana keyboard=us"
    assert "pneumonoultramicroscopicsilicovolcanoconiosis" in presented["prose"]
    assert presented["path"] == "src/mikewall/core/staging.py"
    assert presented["short_hex"] == "commit abc1234"
    assert presented["email"] == "a@example.com"


def test_audit_payload_redacts_value_embedded_secrets() -> None:
    log = EventLog()
    registry, _ = gated(
        RecordingTool(), deny_all, event_log=log, ticket_id="ticket-1"
    )
    with pytest.raises(ToolError):
        registry.execute(
            "send_email",
            {"note": "use Bearer topsecretvalue99 or token=anothersecret"},
        )
    blob = json.dumps([e.to_dict() for e in log.events("ticket-1")])
    assert "topsecretvalue99" not in blob
    assert "anothersecret" not in blob
    assert log.events("ticket-1")[0].payload["truncated"] is False


def test_sanitize_non_finite_and_hostile_objects_do_not_crash_or_leak() -> None:
    class ExplodingRepr:
        def __repr__(self) -> str:
            raise RuntimeError("boom hunter2")

    class LeakyRepr:
        def __repr__(self) -> str:
            return "LeakyRepr(password=hunter2)"

    presented = sanitize_arguments(
        {
            "nan": float("nan"),
            "inf": float("inf"),
            "ninf": float("-inf"),
            "exploding": ExplodingRepr(),
            "leaky": LeakyRepr(),
            "raw": b"hunter2-bytes",
        }
    )
    blob = json.dumps(presented)  # must stay JSON-serializable
    assert "hunter2" not in blob
    assert presented["exploding"] == "<ExplodingRepr object>"
    assert presented["leaky"] == "<LeakyRepr object>"
    assert presented["raw"] == "<bytes, 13 bytes>"


def test_sanitize_reference_cycle_is_flagged_not_infinite() -> None:
    cyclic: dict = {"name": "loop"}
    cyclic["self"] = cyclic
    seen = []
    registry, _ = gated(RecordingTool(), lambda r: seen.append(r) or True)
    registry.execute("send_email", {"payload": cyclic})
    assert seen[0].truncated is True
    assert any("cycle" in note for note in seen[0].truncation_notes)
    json.dumps(seen[0].arguments)


def test_records_cap_drops_oldest_and_validates() -> None:
    registry, gate = gated(RecordingTool(), approve_all, max_records=2)
    for _ in range(3):
        registry.execute("send_email", {})
    assert len(gate.records) == 2
    with pytest.raises(ValueError, match="max_records must be positive"):
        ApprovalGate(approve_all, max_records=0)
