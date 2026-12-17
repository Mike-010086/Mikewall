"""Regression tests for boundary-report defects B-01/B-04/B-05/B-06.

B-01 in-memory EventLog concurrent appends forked the hash chain;
B-04 a pre-resolved / bogus-status dispute wedged the ticket in
APPEALED or burned the criterion's one appeal; B-05 restart
adoption matched on dispute id alone, letting a same-id dispute
swap the appealed criterion; B-06 concurrent resolve of one
dispute wrote duplicate APPEAL_RESOLVED events.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from mikewall.core.appeal import (
    AcceptanceDispute,
    AppealDecision,
    AppealError,
    AppealOutcome,
    ClaimType,
    DisputeStatus,
    RequestedRemedy,
)
from mikewall.core.coordinator import SimpleCoordinator
from mikewall.core.events import EventLog, EventType
from mikewall.core.ticket import (
    AcceptanceCriterion,
    Ticket,
    TicketResult,
    TicketStatus,
)
from mikewall.core.verifier import RuleBasedVerifier
from mikewall.core.worker import WorkerRun


class StubWorker:
    def run(self, ticket: Ticket) -> WorkerRun:
        ticket.transition(TicketStatus.RUNNING)
        result = TicketResult(output="done 411", steps=1)
        ticket.result = result
        ticket.transition(TicketStatus.SUBMITTED)
        return WorkerRun(result=result)


def make_coordinator(
    tmp_path: Path, log: EventLog | None = None, **kwargs: object
) -> tuple[SimpleCoordinator, EventLog]:
    log = log or EventLog()
    coordinator = SimpleCoordinator(
        worker=StubWorker(),  # type: ignore[arg-type]
        verifier=RuleBasedVerifier(workspace_root=tmp_path),
        event_log=log,
        **kwargs,  # type: ignore[arg-type]
    )
    return coordinator, log


def dispute_for(
    ticket: Ticket,
    criterion: AcceptanceCriterion,
    claim: ClaimType = ClaimType.WRONG_ORACLE,
    remedy: RequestedRemedy = RequestedRemedy.DROP_CRITERION,
    **overrides: object,
) -> AcceptanceDispute:
    fields: dict[str, object] = {
        "ticket_id": ticket.id,
        "criterion_id": criterion.id,
        "claim_type": claim,
        "evidence": "evidence pointer",
        "requested_remedy": remedy,
        "filed_by": "worker",
    }
    fields.update(overrides)
    return AcceptanceDispute(**fields)  # type: ignore[arg-type]


def rejected_pair(
    coordinator: SimpleCoordinator,
) -> tuple[Ticket, AcceptanceCriterion, AcceptanceCriterion]:
    bad = AcceptanceCriterion("contains zzz", contains="zzz", id="c0")
    other = AcceptanceCriterion("contains yyy", contains="yyy", id="c1")
    outcome = coordinator.run_goal(
        goal="g", acceptance_criteria=[bad, other]
    )
    assert outcome.ticket.status is TicketStatus.REJECTED
    return outcome.ticket, bad, other


# B-01 ---------------------------------------------------------------------


def test_b01_memory_event_log_concurrent_append_keeps_one_chain() -> None:
    log = EventLog()

    def append_many() -> None:
        for _ in range(500):
            log.append("t1", EventType.STATUS_CHANGED, {"from": "a", "to": "b"})

    threads = [threading.Thread(target=append_many) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    events = log.events()
    assert len(events) == 4000
    assert [event.seq for event in events] == list(range(1, 4001))
    log.verify_chain()
    assert log.head_hash == events[-1].hash


def test_b01_sqlite_event_log_shared_across_threads(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "events.db")
    errors: list[BaseException] = []

    def append_many() -> None:
        try:
            for _ in range(100):
                log.append("t1", EventType.STATUS_CHANGED, {"from": "a", "to": "b"})
        except BaseException as exc:  # noqa: BLE001 - collected for assertion
            errors.append(exc)

    threads = [threading.Thread(target=append_many) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(log.events()) == 400
    log.verify_chain()
    log.close()


# B-04 ---------------------------------------------------------------------


def test_b04_bogus_status_refused_at_construction(tmp_path: Path) -> None:
    coordinator, _ = make_coordinator(tmp_path)
    ticket, bad, _ = rejected_pair(coordinator)
    with pytest.raises(AppealError):
        dispute_for(ticket, bad, status="bogus")
    # A valid status string is coerced, not left as a plain str.
    dispute = dispute_for(ticket, bad, status="upheld")
    assert dispute.status is DisputeStatus.UPHELD
    assert dispute.outcome is AppealOutcome.UPHELD


@pytest.mark.parametrize(
    "status",
    [
        DisputeStatus.UPHELD,
        DisputeStatus.REJECTED,
        DisputeStatus.QUARANTINED,
        DisputeStatus.BUDGET_EXCEEDED,
        DisputeStatus.ERROR,
        DisputeStatus.NEEDS_HUMAN,
    ],
)
def test_b04_non_open_dispute_cannot_be_filed_or_wedge_ticket(
    tmp_path: Path, status: DisputeStatus
) -> None:
    coordinator, _ = make_coordinator(tmp_path)
    ticket, bad, _ = rejected_pair(coordinator)
    with pytest.raises(AppealError, match="not open"):
        coordinator.file_appeal(ticket, dispute_for(ticket, bad, status=status))
    # No wedge, no burned appeal: ticket untouched, a legitimate
    # appeal against the same criterion still files.
    assert ticket.status is TicketStatus.REJECTED
    dispute = coordinator.file_appeal(ticket, dispute_for(ticket, bad))
    assert ticket.status is TicketStatus.APPEALED
    assert dispute.status is DisputeStatus.OPEN


def test_b04_status_mutated_to_bogus_after_construction(tmp_path: Path) -> None:
    coordinator, _ = make_coordinator(tmp_path)
    ticket, bad, _ = rejected_pair(coordinator)
    dispute = dispute_for(ticket, bad)
    dispute.status = "bogus"  # type: ignore[assignment]
    with pytest.raises(AppealError):
        coordinator.file_appeal(ticket, dispute)
    with pytest.raises(AppealError):
        _ = dispute.outcome
    assert ticket.status is TicketStatus.REJECTED
    # The failed filing did not burn the criterion's one appeal.
    coordinator.file_appeal(ticket, dispute_for(ticket, bad))
    assert ticket.status is TicketStatus.APPEALED


# B-05 ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"criterion_id": "c1"},
        {"claim_type": ClaimType.FLAKY},
        {"requested_remedy": RequestedRemedy.REVISE_EXPECTATION},
        {"filed_by": "someone-else"},
    ],
)
def test_b05_restart_adoption_rejects_same_id_different_dispute(
    tmp_path: Path, overrides: dict[str, object]
) -> None:
    coordinator, log = make_coordinator(tmp_path)
    ticket, bad, _ = rejected_pair(coordinator)
    dispute = coordinator.file_appeal(ticket, dispute_for(ticket, bad))

    restarted, _ = make_coordinator(tmp_path, log=log)
    impostor = dispute_for(ticket, bad, id=dispute.id, **overrides)
    with pytest.raises(AppealError, match="does not match"):
        restarted.adjudicate_appeal(
            ticket,
            impostor,
            AppealDecision(outcome=AppealOutcome.UPHELD, adjudicator_id="adj"),
        )
    # Nothing was dropped or decided; the real dispute still adopts.
    assert ticket.status is TicketStatus.APPEALED
    assert [c.id for c in ticket.acceptance_criteria] == ["c0", "c1"]
    restarted.adjudicate_appeal(
        ticket,
        dispute,
        AppealDecision(outcome=AppealOutcome.UPHELD, adjudicator_id="adj"),
    )
    assert [c.id for c in ticket.acceptance_criteria] == ["c1"]


def test_b05_adoption_takes_status_from_log_not_presented_object(
    tmp_path: Path,
) -> None:
    coordinator, log = make_coordinator(tmp_path)
    ticket, bad, _ = rejected_pair(coordinator)
    dispute = coordinator.file_appeal(
        ticket, dispute_for(ticket, bad, claim=ClaimType.AMBIGUOUS)
    )
    assert coordinator.resolve_appeal(ticket, dispute) is None
    assert dispute.status is DisputeStatus.NEEDS_HUMAN

    restarted, _ = make_coordinator(tmp_path, log=log)
    # Same dispute reconstructed after restart, status forgotten
    # (OPEN): adoption syncs it to the logged NEEDS_HUMAN, so
    # resolve stays idempotent instead of re-running review and
    # writing a second APPEAL_RESOLVED.
    presented = dispute_for(
        ticket, bad, claim=ClaimType.AMBIGUOUS, id=dispute.id
    )
    assert restarted.resolve_appeal(ticket, presented) is None
    assert presented.status is DisputeStatus.NEEDS_HUMAN
    resolved = [
        event
        for event in log.events(ticket.id)
        if event.type is EventType.APPEAL_RESOLVED
    ]
    assert len(resolved) == 1


# B-06 ---------------------------------------------------------------------


def test_b06_concurrent_resolve_writes_one_appeal_resolved(
    tmp_path: Path,
) -> None:
    entered = threading.Event()
    release = threading.Event()
    calls: list[int] = []

    class SlowAdjudicator:
        def adjudicate(self, ticket, dispute, review):  # type: ignore[no-untyped-def]
            calls.append(1)
            entered.set()
            assert release.wait(timeout=10)
            return AppealDecision(
                outcome=AppealOutcome.REJECTED, adjudicator_id="adj"
            )

    coordinator, log = make_coordinator(tmp_path, adjudicator=SlowAdjudicator())
    ticket, bad, _ = rejected_pair(coordinator)
    dispute = coordinator.file_appeal(
        ticket, dispute_for(ticket, bad, claim=ClaimType.AMBIGUOUS)
    )

    results: list[str] = []

    def resolve() -> None:
        try:
            coordinator.resolve_appeal(ticket, dispute)
            results.append("ok")
        except AppealError:
            results.append("appeal-error")

    first = threading.Thread(target=resolve)
    first.start()
    assert entered.wait(timeout=10)
    second = threading.Thread(target=resolve)
    second.start()
    # The second resolve must wait for the first, not enter the
    # adjudicator concurrently.
    second.join(timeout=0.3)
    assert second.is_alive()
    assert len(calls) == 1
    release.set()
    first.join(timeout=10)
    second.join(timeout=10)

    assert sorted(results) == ["appeal-error", "ok"]
    assert len(calls) == 1
    assert ticket.status is TicketStatus.REJECTED
    resolved = [
        event
        for event in log.events(ticket.id)
        if event.type is EventType.APPEAL_RESOLVED
    ]
    assert len(resolved) == 1
    log.verify_chain()


def test_b06_concurrent_adjudicate_writes_one_appeal_resolved(
    tmp_path: Path,
) -> None:
    coordinator, log = make_coordinator(tmp_path)
    ticket, bad, _ = rejected_pair(coordinator)
    dispute = coordinator.file_appeal(ticket, dispute_for(ticket, bad))
    results: list[str] = []

    def adjudicate() -> None:
        try:
            coordinator.adjudicate_appeal(
                ticket,
                dispute,
                AppealDecision(
                    outcome=AppealOutcome.REJECTED, adjudicator_id="adj"
                ),
            )
            results.append("ok")
        except AppealError:
            results.append("appeal-error")

    threads = [threading.Thread(target=adjudicate) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert sorted(results) == ["appeal-error"] * 3 + ["ok"]
    resolved = [
        event
        for event in log.events(ticket.id)
        if event.type is EventType.APPEAL_RESOLVED
    ]
    assert len(resolved) == 1
    log.verify_chain()


def test_b06_concurrent_file_appeal_files_once(tmp_path: Path) -> None:
    coordinator, log = make_coordinator(tmp_path)
    ticket, bad, _ = rejected_pair(coordinator)
    results: list[str] = []

    def file() -> None:
        try:
            coordinator.file_appeal(ticket, dispute_for(ticket, bad))
            results.append("ok")
        except AppealError:
            results.append("appeal-error")

    threads = [threading.Thread(target=file) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert sorted(results) == ["appeal-error"] * 3 + ["ok"]
    assert ticket.status is TicketStatus.APPEALED
    filed = [
        event
        for event in log.events(ticket.id)
        if event.type is EventType.APPEAL_FILED and not event.payload.get("refused")
    ]
    assert len(filed) == 1
    log.verify_chain()
