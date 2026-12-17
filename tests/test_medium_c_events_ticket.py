"""Medium-severity fixes C: events / ticket / appeal / llm boundaries.

Covers B-08 (SQLite cross-thread appends, refresh self-healing),
B-16 (Ticket/criterion construction validation, transition
coercion, coordinator numeric parameters), B-17 (payload copy
isolation, append validation, malformed JSONL/replay handling,
dump overwrite refusal), B-19 (WAL, per-ticket index, incremental
restore cursor), and the LLM client timeout validation half of
B-15.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from mikewall.core.appeal import AcceptanceDispute, AppealError, ClaimType, RequestedRemedy
from mikewall.core.coordinator import SimpleCoordinator
from mikewall.core.events import (
    EventLog,
    EventLogError,
    EventType,
    TicketEvent,
    replay,
)
from mikewall.core.llm import OpenAICompatibleClient
from mikewall.core.ticket import (
    AcceptanceCriterion,
    InvalidTransitionError,
    Ticket,
    TicketStatus,
)


def crit(cid: str = "c1") -> AcceptanceCriterion:
    return AcceptanceCriterion(description=f"criterion {cid}", contains="hello", id=cid)


def make_ticket(**overrides) -> Ticket:
    fields = dict(
        title="t", background="b", scope="s", goal="g",
        acceptance_criteria=[crit()],
    )
    fields.update(overrides)
    return Ticket(**fields)


# -- B-08: SQLite threading / refresh ------------------------------------


def test_b08_sqlite_append_from_other_threads(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "log.db")
    errors: list[Exception] = []

    def append_many() -> None:
        try:
            for _ in range(50):
                log.append("t", EventType.STATUS_CHANGED, {"to": "ready"})
        except Exception as exc:  # noqa: BLE001 - collected for assertion
            errors.append(exc)

    threads = [threading.Thread(target=append_many) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert len(log.events()) == 200
    log.verify_chain()
    log.close()


def test_b08_refresh_adopts_other_writer_and_unblocks_append(tmp_path: Path) -> None:
    path = tmp_path / "log.db"
    first = EventLog(path)
    second = EventLog(path)
    first.append("t", EventType.TICKET_CREATED, {"title": "x"})
    # Stale instance is refused, not forked...
    with pytest.raises(EventLogError, match="refresh"):
        second.append("t", EventType.STATUS_CHANGED, {"to": "ready"})
    # ...and refresh heals it without a reopen.
    assert second.refresh() == 1
    assert second.refresh() == 0
    second.append("t", EventType.STATUS_CHANGED, {"to": "ready"})
    assert first.refresh() == 1
    first.verify_chain()
    second.verify_chain()
    assert len(first.events()) == 2
    first.close()
    second.close()


def test_b08_refresh_memory_and_closed_logs_are_noops(tmp_path: Path) -> None:
    assert EventLog().refresh() == 0
    log = EventLog(tmp_path / "log.db")
    log.append("t", EventType.TICKET_CREATED, {})
    log.close()
    # Read paths stay usable on a closed log; appends refuse.
    assert log.refresh() == 0
    assert len(log.events()) == 1
    with pytest.raises(EventLogError):
        log.append("t", EventType.STATUS_CHANGED, {"to": "ready"})


# -- B-16: construction validation ---------------------------------------


def test_b16_generator_criteria_materialized() -> None:
    ticket = make_ticket(acceptance_criteria=(c for c in [crit("a"), crit("b")]))
    assert [c.id for c in ticket.acceptance_criteria] == ["a", "b"]
    assert len(ticket.public_criteria) == 2


def test_b16_string_criteria_and_constraints_refused() -> None:
    with pytest.raises(TypeError):
        make_ticket(acceptance_criteria="abc")
    with pytest.raises(TypeError):
        make_ticket(constraints="abc")
    with pytest.raises(TypeError):
        make_ticket(constraints=["ok", 3])
    with pytest.raises(TypeError):
        make_ticket(acceptance_criteria=[crit(), "nope"])


def test_b16_ticket_id_and_text_fields_validated() -> None:
    for overrides in (
        {"id": ""}, {"id": None}, {"id": 123},
        {"title": None}, {"title": 123}, {"background": None},
        {"scope": ""}, {"goal": None},
    ):
        with pytest.raises(ValueError):
            make_ticket(**overrides)


def test_b16_criterion_id_must_be_nonempty_string() -> None:
    for bad_id in (123, "", None):
        with pytest.raises(ValueError):
            AcceptanceCriterion(description="d", contains="x", id=bad_id)


def test_b16_transition_plain_string_coerced() -> None:
    ticket = make_ticket()
    ticket.transition("ready")
    assert ticket.status is TicketStatus.READY
    assert ticket.public_view()["status"] == "ready"
    with pytest.raises(InvalidTransitionError):
        ticket.transition("bogus")
    with pytest.raises(InvalidTransitionError):
        ticket.transition("done")  # legal name, illegal move


def test_b16_coordinator_numeric_parameters_validated() -> None:
    class Worker:
        def run(self, ticket):  # pragma: no cover - never called
            raise AssertionError

    for bad in (2.5, True, "3", 0, -1):
        with pytest.raises(AppealError):
            SimpleCoordinator(Worker(), appeal_rerun_count=bad)


def test_b16_dispute_fields_must_be_nonempty_strings() -> None:
    base = dict(
        ticket_id="t", criterion_id="c1", claim_type=ClaimType.FLAKY,
        evidence="e", requested_remedy=RequestedRemedy.RERUN_AND_QUARANTINE,
        filed_by="w",
    )
    for field_name in ("ticket_id", "criterion_id", "evidence", "filed_by", "id"):
        with pytest.raises(AppealError):
            AcceptanceDispute(**{**base, field_name: None})


# -- B-17: payload isolation and malformed logs --------------------------


def test_b17_returned_payloads_are_isolated_copies() -> None:
    log = EventLog()
    event = log.append("t", EventType.TICKET_CREATED, {"v": {"nested": 1}})
    event.payload["v"]["nested"] = 999
    fetched = log.events("t")[0]
    fetched.payload["v"] = "tampered"
    dumped = fetched.to_dict()
    dumped["payload"]["v"] = "tampered again"
    log.verify_chain()  # internal record untouched
    assert log.events("t")[0].payload == {"v": {"nested": 1}}


def test_b17_append_argument_validation() -> None:
    log = EventLog()
    with pytest.raises(TypeError):
        log.append("", EventType.TICKET_CREATED, {})
    with pytest.raises(TypeError):
        log.append(None, EventType.TICKET_CREATED, {})  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        log.append("t", "not_a_type", {})  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        log.append("t", EventType.TICKET_CREATED, ["not", "a", "dict"])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="limit"):
        log.append("t", EventType.TICKET_CREATED, {"x": "y" * 2_000_000})
    # A valid plain-string type is coerced, mirroring transition().
    event = log.append("t", "ticket_created", {})  # type: ignore[arg-type]
    assert event.type is EventType.TICKET_CREATED


def test_b17_load_jsonl_malformed_raises_event_log_error(tmp_path: Path) -> None:
    bad = tmp_path / "bad.jsonl"
    bad.write_text('{"seq": 1, broken\n', encoding="utf-8")
    with pytest.raises(EventLogError, match="line 1"):
        EventLog.load_jsonl(bad)
    bad.write_text('{"seq": 1}\n', encoding="utf-8")
    with pytest.raises(EventLogError, match="line 1"):
        EventLog.load_jsonl(bad)
    with pytest.raises(EventLogError):
        EventLog.load_jsonl(tmp_path / "missing.jsonl")


def test_b17_load_jsonl_tolerates_bom(tmp_path: Path) -> None:
    log = EventLog()
    log.append("t", EventType.TICKET_CREATED, {"title": "x"})
    path = tmp_path / "log.jsonl"
    log.dump_jsonl(path)
    path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
    loaded = EventLog.load_jsonl(path)
    assert len(loaded.events()) == 1
    loaded.verify_chain()


def test_b17_dump_jsonl_refuses_to_clobber(tmp_path: Path) -> None:
    target = tmp_path / "existing.jsonl"
    target.write_text("precious\n", encoding="utf-8")
    with pytest.raises(EventLogError, match="overwrite"):
        EventLog().dump_jsonl(target)
    assert target.read_text(encoding="utf-8") == "precious\n"
    EventLog().dump_jsonl(target, overwrite=True)
    assert target.read_text(encoding="utf-8") == ""


def test_b17_replay_malformed_payload_raises_event_log_error() -> None:
    log = EventLog()
    log.append("t", EventType.STATUS_CHANGED, {"from": "draft"})  # no "to"
    with pytest.raises(EventLogError):
        replay(log.events(), "t")
    log2 = EventLog()
    log2.append("t", EventType.STATUS_CHANGED, {"to": "not_a_status"})
    with pytest.raises(EventLogError):
        replay(log2.events(), "t")
    log3 = EventLog()
    log3.append("t", EventType.WORKER_SUBMITTED, {"usage": "not-a-dict"})
    with pytest.raises(EventLogError):
        replay(log3.events(), "t")


def test_b17_from_dict_malformed_raises_event_log_error() -> None:
    for data in (
        {"seq": 1},
        {"seq": "x", "ticket_id": "t", "type": "ticket_created",
         "at": "2026-01-01T00:00:00+00:00", "payload": {},
         "prev_hash": "0" * 64, "hash": "0" * 64},
        "not-a-dict",
    ):
        with pytest.raises(EventLogError):
            TicketEvent.from_dict(data)  # type: ignore[arg-type]


# -- B-19: index / incremental cursor / WAL ------------------------------


def test_b19_events_since_cursor() -> None:
    log = EventLog()
    for i in range(5):
        log.append("a", EventType.STATUS_CHANGED, {"to": "ready", "i": i})
        log.append("b", EventType.STATUS_CHANGED, {"to": "ready", "i": i})
    assert [e.payload["i"] for e in log.events("a")] == [0, 1, 2, 3, 4]
    watermark = log.events("a")[2].seq
    assert [e.payload["i"] for e in log.events_since("a", watermark)] == [3, 4]
    assert log.events_since("a", 10**9) == []
    assert log.events_since("missing", 0) == []


def test_b19_sqlite_wal_and_ticket_index(tmp_path: Path) -> None:
    import sqlite3

    path = tmp_path / "log.db"
    log = EventLog(path)
    for i in range(20):
        log.append(f"t{i % 3}", EventType.STATUS_CHANGED, {"to": "ready"})
    log.close()
    connection = sqlite3.connect(str(path))
    mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
    indexes = {
        row[1] for row in connection.execute("PRAGMA index_list(events)").fetchall()
    }
    connection.close()
    assert mode == "wal"
    assert "idx_events_ticket" in indexes
    reopened = EventLog(path)
    assert len(reopened.events("t1")) == 7
    reopened.verify_chain()
    reopened.close()


# -- B-15 (llm half): timeout validation ---------------------------------


def test_b15_llm_timeout_must_be_positive_finite() -> None:
    for bad in (float("inf"), float("nan"), -1, 0, "60", True):
        with pytest.raises(ValueError, match="timeout"):
            OpenAICompatibleClient(model="m", timeout=bad)  # type: ignore[arg-type]
    client = OpenAICompatibleClient(model="m", timeout=30)
    assert client.timeout == 30.0
    with pytest.raises(ValueError):
        OpenAICompatibleClient(model="", timeout=30)


def test_jsonl_round_trip_still_works(tmp_path: Path) -> None:
    log = EventLog()
    log.append("t", EventType.TICKET_CREATED, {"title": "x"})
    log.append("t", EventType.STATUS_CHANGED, {"from": "draft", "to": "ready"})
    path = tmp_path / "log.jsonl"
    log.dump_jsonl(path)
    lines = path.read_text(encoding="utf-8").strip().splitlines()
    assert json.loads(lines[0])["type"] == "ticket_created"
    loaded = EventLog.load_jsonl(path)
    assert [e.seq for e in loaded.events()] == [1, 2]
    state = replay(loaded.events(), "t")
    assert state.status is TicketStatus.READY
