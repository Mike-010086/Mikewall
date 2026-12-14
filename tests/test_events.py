"""Event log: append-only, hash-chained, replayable, sealed.

Hidden criteria must never appear in the log while a ticket is in
flight — only the checklist hash and the hidden not-passed count.
"""

import json
import sqlite3
from pathlib import Path

import pytest

from mikewall.core.budget import Budget
from mikewall.core.coordinator import SimpleCoordinator
from mikewall.core.events import (
    EventLog,
    EventLogError,
    EventType,
    checklist_hash,
    replay,
)
from mikewall.core.llm import LLMResponse, MockLLM, Usage
from mikewall.core.ticket import AcceptanceCriterion, Ticket, TicketStatus, Visibility
from mikewall.core.worker import Worker


def _ticket() -> Ticket:
    return Ticket(
        title="t",
        background="b",
        scope="s",
        goal="g",
        acceptance_criteria=[
            AcceptanceCriterion("public check", contains="411"),
            AcceptanceCriterion(
                "hidden secret expectation",
                contains="s3cret-value",
                visibility=Visibility.HIDDEN,
            ),
        ],
    )


def test_append_chain_and_verify() -> None:
    log = EventLog()
    first = log.append("t1", EventType.TICKET_CREATED, {"title": "x"})
    second = log.append("t1", EventType.STATUS_CHANGED, {"from": "draft", "to": "ready"})
    assert (first.seq, second.seq) == (1, 2)
    assert second.prev_hash == first.hash
    log.verify_chain()


def test_tampered_payload_breaks_chain() -> None:
    log = EventLog()
    log.append("t1", EventType.TICKET_CREATED, {"title": "x"})
    log.append("t1", EventType.STATUS_CHANGED, {"from": "draft", "to": "ready"})
    # Rewrite history in place: the stored hash no longer recomputes.
    log._events[0].payload["title"] = "forged"
    with pytest.raises(EventLogError):
        log.verify_chain()


def test_dropped_event_breaks_chain() -> None:
    log = EventLog()
    for _ in range(3):
        log.append("t1", EventType.STATUS_CHANGED, {"from": "a", "to": "b"})
    del log._events[1]
    with pytest.raises(EventLogError):
        log.verify_chain()


def test_non_json_payload_rejected() -> None:
    log = EventLog()
    with pytest.raises(TypeError):
        log.append("t1", EventType.TICKET_CREATED, {"bad": object()})


def test_sqlite_persistence_and_append_only_triggers(tmp_path: Path) -> None:
    path = tmp_path / "events.db"
    log = EventLog(path)
    log.append("t1", EventType.TICKET_CREATED, {"title": "x"})
    log.append("t1", EventType.STATUS_CHANGED, {"from": "draft", "to": "ready"})
    log.close()

    reopened = EventLog(path)
    assert [e.seq for e in reopened.events()] == [1, 2]
    third = reopened.append("t1", EventType.STATUS_CHANGED, {"from": "ready", "to": "dispatched"})
    assert third.seq == 3
    reopened.verify_chain()

    # The table itself refuses UPDATE/DELETE, not just the API.
    raw = sqlite3.connect(str(path))
    with pytest.raises(sqlite3.IntegrityError):
        raw.execute("UPDATE events SET payload='{}' WHERE seq=1")
    with pytest.raises(sqlite3.IntegrityError):
        raw.execute("DELETE FROM events WHERE seq=1")
    raw.close()
    reopened.close()


def test_jsonl_round_trip(tmp_path: Path) -> None:
    log = EventLog()
    log.append("t1", EventType.TICKET_CREATED, {"title": "x"})
    log.append("t2", EventType.TICKET_CREATED, {"title": "y"})
    path = tmp_path / "log.jsonl"
    log.dump_jsonl(path)

    loaded = EventLog.load_jsonl(path)
    assert [e.hash for e in loaded.events()] == [e.hash for e in log.events()]

    # Tamper with the file: load must refuse it.
    lines = path.read_text().splitlines()
    forged = json.loads(lines[0])
    forged["payload"]["title"] = "forged"
    lines[0] = json.dumps(forged)
    path.write_text("\n".join(lines) + "\n")
    with pytest.raises(EventLogError):
        EventLog.load_jsonl(path)


def test_checklist_hash_covers_hidden_items() -> None:
    ticket = _ticket()
    digest = checklist_hash(ticket)
    assert len(digest) == 64
    other = _ticket()
    other.acceptance_criteria[1] = AcceptanceCriterion(
        "hidden secret expectation", contains="different", visibility=Visibility.HIDDEN
    )
    assert checklist_hash(other) != digest


def test_coordinator_lifecycle_events_and_replay() -> None:
    log = EventLog()
    coordinator = SimpleCoordinator(
        worker=Worker(llm=MockLLM([LLMResponse(content="411 s3cret-value")])),
        event_log=log,
    )
    ticket = _ticket()
    ticket.transition(TicketStatus.READY)
    outcome = coordinator.run_ticket(ticket)
    assert outcome.passed

    types = [e.type for e in log.events(ticket.id)]
    assert types == [
        EventType.TICKET_CREATED,
        EventType.CHECKLIST_FROZEN,
        EventType.STATUS_CHANGED,  # dispatched
        EventType.STATUS_CHANGED,  # running
        EventType.STATUS_CHANGED,  # submitted
        EventType.WORKER_SUBMITTED,
        EventType.STATUS_CHANGED,  # verifying
        EventType.VERDICT_RECORDED,
        EventType.STATUS_CHANGED,  # done
    ]

    # Sealing: hidden description/expected value nowhere in the log.
    serialized = json.dumps([e.to_dict() for e in log.events()])
    assert "hidden secret expectation" not in serialized
    assert "s3cret-value" not in serialized

    state = replay(log.events(), ticket.id)
    assert state.status is TicketStatus.DONE
    assert state.verdict_passed is True
    assert state.hidden_not_passed == 0
    assert state.checklist_hash == checklist_hash(ticket)
    assert state.version == 1


def test_budget_trip_is_logged_and_replayable() -> None:
    log = EventLog()
    coordinator = SimpleCoordinator(
        worker=Worker(
            llm=MockLLM(
                [LLMResponse(content="411", usage=Usage(prompt_tokens=5000, completion_tokens=0))]
            )
        ),
        event_log=log,
    )
    outcome = coordinator.run_goal(
        goal="compute",
        acceptance_criteria=[AcceptanceCriterion("contains 411", contains="411")],
        budget=Budget(max_tokens=100),
    )
    assert outcome.ticket.status is TicketStatus.BUDGET_EXCEEDED
    types = [e.type for e in log.events(outcome.ticket.id)]
    assert EventType.BUDGET_EXCEEDED in types
    assert EventType.VERDICT_RECORDED not in types  # never verified

    state = replay(log.events(), outcome.ticket.id)
    assert state.status is TicketStatus.BUDGET_EXCEEDED
    assert "token budget exceeded" in (state.budget_exceeded_reason or "")
    assert state.usage["tokens"] == 5000
