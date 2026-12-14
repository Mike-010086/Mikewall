"""Regression tests from independent adversarial review (2026-12-14).

Each test pins a defect the review reproduced against the first
implementation: pytest config injection, post-freeze checklist
edits, budget-trip corner, NaN budgets, log writer races, stdin
inheritance, unsalted evidence hashes, crash-path consistency.
"""

import math
import sys
from pathlib import Path

import pytest

from mikewall.core.budget import Budget, BudgetMeter
from mikewall.core.checks import CheckStatus, run_check
from mikewall.core.coordinator import SimpleCoordinator
from mikewall.core.events import EventLog, EventLogError, EventType, replay
from mikewall.core.llm import LLMResponse, MockLLM, ToolCall, Usage
from mikewall.core.ticket import AcceptanceCriterion, Ticket, TicketStatus, Visibility
from mikewall.core.verifier import RuleBasedVerifier
from mikewall.core.worker import Worker
from mikewall.tools import CalculatorTool, ToolRegistry


def criterion(check_type: str, params: dict) -> AcceptanceCriterion:
    return AcceptanceCriterion(f"{check_type} check", check_type=check_type, params=params)


# Defect 1: workspace pytest config must not fake a pass ------------


def test_pytest_run_ignores_planted_root_conftest(tmp_path: Path) -> None:
    (tmp_path / "hidden_tests").mkdir()
    (tmp_path / "hidden_tests" / "test_secret.py").write_text(
        "def test_secret():\n    assert False\n"
    )
    # Worker plants a conftest at the workspace root that would
    # exit(0) before any test runs.
    (tmp_path / "conftest.py").write_text(
        "import os\n\ndef pytest_sessionstart(session):\n    os._exit(0)\n"
    )
    result = run_check(
        criterion("pytest_run", {"path": "hidden_tests/test_secret.py"}), tmp_path, ""
    )
    assert result.status is CheckStatus.FAIL


def test_pytest_run_ignores_planted_addopts(tmp_path: Path) -> None:
    (tmp_path / "test_bad.py").write_text("def test_bad():\n    assert False\n")
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --collect-only\n")
    result = run_check(criterion("pytest_run", {"path": "test_bad.py"}), tmp_path, "")
    assert result.status is CheckStatus.FAIL


# Defect 2: frozen checklist edits are refused ----------------------


def test_checklist_edit_after_plan_is_refused() -> None:
    coordinator = SimpleCoordinator(worker=Worker(llm=MockLLM([LLMResponse(content="x")])))
    ticket = coordinator.plan(
        goal="g",
        acceptance_criteria=[AcceptanceCriterion("impossible", contains="never-present")],
    )
    ticket.acceptance_criteria[0] = AcceptanceCriterion("easy", contains="x")
    with pytest.raises(ValueError, match="changed after freeze"):
        coordinator.run_ticket(ticket)


# Defect 4: budget trip during final tool call ----------------------


def test_time_trip_on_last_step_still_closes_over_budget() -> None:
    now = [0.0]
    tool_call = LLMResponse(
        tool_calls=(ToolCall(id="c", name="calculator", arguments={"expression": "1+1"}),)
    )

    class SlowLLM:
        def complete(self, messages, tools=()):  # type: ignore[no-untyped-def]
            now[0] += 60
            return tool_call

    log = EventLog()
    coordinator = SimpleCoordinator(
        worker=Worker(
            llm=SlowLLM(),  # type: ignore[arg-type]
            tools=ToolRegistry([CalculatorTool()]),
            max_steps=1,
            clock=lambda: now[0],
        ),
        event_log=log,
    )
    outcome = coordinator.run_goal(
        goal="slow",
        acceptance_criteria=[AcceptanceCriterion("done", contains="2")],
        budget=Budget(max_seconds=30),
    )
    assert outcome.ticket.status is TicketStatus.BUDGET_EXCEEDED
    assert outcome.report.verdicts == []
    types = [e.type for e in log.events(outcome.ticket.id)]
    assert EventType.BUDGET_EXCEEDED in types
    assert EventType.VERDICT_RECORDED not in types


# Defect 5: NaN / Inf budgets and charges ---------------------------


def test_nan_and_inf_budgets_rejected() -> None:
    with pytest.raises(ValueError):
        Budget(max_seconds=math.nan)
    with pytest.raises(ValueError):
        Budget(max_seconds=math.inf)
    meter = BudgetMeter(Budget(max_tokens=10))
    with pytest.raises(ValueError):
        meter.charge(tokens=math.nan)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        meter.charge(steps=True)


# Defect 6: event log writer discipline ------------------------------


def test_append_after_close_raises(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "events.db")
    log.append("t1", EventType.TICKET_CREATED, {})
    log.close()
    with pytest.raises(EventLogError):
        log.append("t1", EventType.TICKET_CREATED, {})


def test_second_writer_cannot_fork_chain(tmp_path: Path) -> None:
    path = tmp_path / "events.db"
    first = EventLog(path)
    second = EventLog(path)
    first.append("t1", EventType.TICKET_CREATED, {})
    with pytest.raises(EventLogError, match="another writer"):
        second.append("t1", EventType.TICKET_CREATED, {})
    first.close()
    second.close()


def test_payload_mutation_does_not_rewrite_history() -> None:
    log = EventLog()
    payload = {"nested": {"count": 1}}
    log.append("t1", EventType.TICKET_CREATED, payload)
    payload["nested"]["count"] = 999
    log.verify_chain()  # stored copy unaffected
    assert log.events()[0].payload["nested"]["count"] == 1


def test_nan_payload_rejected() -> None:
    log = EventLog()
    with pytest.raises(TypeError):
        log.append("t1", EventType.TICKET_CREATED, {"value": math.nan})


def test_head_hash_anchors_tail() -> None:
    log = EventLog()
    assert log.head_hash == "0" * 64
    event = log.append("t1", EventType.TICKET_CREATED, {})
    assert log.head_hash == event.hash


# Defect 7: stdin closed, output capped ------------------------------


def test_command_stdin_is_closed(tmp_path: Path) -> None:
    code = "import sys; data = sys.stdin.read(); sys.exit(0 if data == '' else 1)"
    check = criterion("command_exit", {"command": [sys.executable, "-c", code]})
    assert run_check(check, tmp_path, "").status is CheckStatus.PASS


def test_command_output_flood_is_unverifiable(tmp_path: Path) -> None:
    code = "import sys\nwhile True:\n    sys.stdout.write('x' * 100000)\n"
    check = criterion(
        "command_exit",
        {"command": [sys.executable, "-c", code], "timeout_seconds": 20},
    )
    result = run_check(check, tmp_path, "")
    assert result.status is CheckStatus.UNVERIFIABLE
    assert "output exceeded" in result.evidence


# Defect 8: evidence hash is salted ----------------------------------


def test_evidence_hash_not_dictionary_attackable(tmp_path: Path) -> None:
    import hashlib

    ticket = Ticket(
        title="t",
        background="b",
        scope="s",
        goal="g",
        acceptance_criteria=[
            AcceptanceCriterion(
                "hidden", contains="411", visibility=Visibility.HIDDEN, id="known-id"
            )
        ],
    )
    from mikewall.core.ticket import TicketResult

    ticket.result = TicketResult(output="411")
    verdict = RuleBasedVerifier(workspace_root=tmp_path).verify(ticket).verdicts[0]
    # The unsalted construction an attacker would try first:
    guess = hashlib.sha256(
        b"known-id|pass|output contains '411'"
    ).hexdigest()
    assert verdict.evidence_hash != guess
    assert verdict.salt  # salt exists for operator unsealing


# Defect 9: crash path leaves consistent state and log ---------------


def test_worker_crash_is_logged_and_ticket_cancelled() -> None:
    class ExplodingLLM:
        def complete(self, messages, tools=()):  # type: ignore[no-untyped-def]
            raise RuntimeError("provider down")

    log = EventLog()
    coordinator = SimpleCoordinator(
        worker=Worker(llm=ExplodingLLM()),  # type: ignore[arg-type]
        event_log=log,
    )
    ticket = coordinator.plan(
        goal="g",
        acceptance_criteria=[AcceptanceCriterion("done", contains="x")],
    )
    with pytest.raises(RuntimeError, match="provider down"):
        coordinator.run_ticket(ticket)
    assert ticket.status is TicketStatus.CANCELLED
    types = [e.type for e in log.events(ticket.id)]
    assert EventType.RUN_FAILED in types
    state = replay(log.events(), ticket.id)
    assert state.status is TicketStatus.CANCELLED


def test_negative_usage_does_not_crash_run() -> None:
    coordinator = SimpleCoordinator(
        worker=Worker(
            llm=MockLLM(
                [LLMResponse(content="411", usage=Usage(prompt_tokens=-50, completion_tokens=10))]
            )
        )
    )
    outcome = coordinator.run_goal(
        goal="compute",
        acceptance_criteria=[AcceptanceCriterion("contains 411", contains="411")],
        budget=Budget(max_tokens=100),
    )
    assert outcome.passed
