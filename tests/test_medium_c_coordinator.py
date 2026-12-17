"""Medium-severity fixes C: coordinator sealing/validation/recovery.

Covers M7 (log arithmetic must not reveal the hidden checklist
size; hidden quarantine events carry no criterion id), M9
(verifier report structure validation), M10 (checklist integrity
judged against the event log's freeze hash), B-09 (log-write
failure rolls state back), B-10 (BaseException recorded and
recovered), B-12 (dispute fingerprint keying and tamper
refusal), B-13 (NEEDS_HUMAN re-ruling is idempotent).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mikewall.core.appeal import (
    AcceptanceDispute,
    AppealDecision,
    AppealError,
    AppealOutcome,
    ClaimType,
    RequestedRemedy,
)
from mikewall.core.budget import Budget
from mikewall.core.checks import CheckStatus
from mikewall.core.coordinator import SimpleCoordinator, VerificationContractError
from mikewall.core.events import EventLog, EventLogError, EventType, checklist_hash
from mikewall.core.ticket import (
    AcceptanceCriterion,
    Ticket,
    TicketResult,
    TicketStatus,
    Visibility,
)
from mikewall.core.verifier import CriterionVerdict, VerificationReport
from mikewall.core.worker import WorkerRun


class StubWorker:
    def __init__(self, output: str = "hello world", fn=None) -> None:
        self.output = output
        self.fn = fn

    def run(self, ticket: Ticket) -> WorkerRun:
        if self.fn is not None:
            self.fn(ticket)
        ticket.transition(TicketStatus.RUNNING)
        ticket.result = TicketResult(output=self.output, steps=1)
        ticket.transition(TicketStatus.SUBMITTED)
        return WorkerRun(result=ticket.result)


def crit(cid: str, contains: str = "hello", hidden: bool = False) -> AcceptanceCriterion:
    return AcceptanceCriterion(
        description=f"criterion {cid}",
        contains=contains,
        id=cid,
        visibility=Visibility.HIDDEN if hidden else Visibility.PUBLIC,
    )


def planned(coord: SimpleCoordinator, criteria, ticket_id: str) -> Ticket:
    ticket = Ticket(
        title="t", background="b", scope="s", goal="g",
        acceptance_criteria=criteria, id=ticket_id,
    )
    ticket.frozen_checklist_hash = checklist_hash(ticket)
    coord._record_creation(ticket)
    ticket.transition(TicketStatus.READY)
    return ticket


def rejected(coord: SimpleCoordinator, ticket_id: str) -> Ticket:
    ticket = planned(coord, [crit("c1", contains="nope"), crit("c2")], ticket_id)
    coord.run_ticket(ticket)
    assert ticket.status is TicketStatus.REJECTED
    return ticket


def dispute(ticket_id: str, **overrides) -> AcceptanceDispute:
    fields = dict(
        ticket_id=ticket_id,
        criterion_id="c1",
        claim_type=ClaimType.AMBIGUOUS,
        evidence="evidence",
        requested_remedy=RequestedRemedy.REVISE_EXPECTATION,
        filed_by="worker",
    )
    fields.update(overrides)
    return AcceptanceDispute(**fields)


# -- M7: sealing -------------------------------------------------------


def test_m7_verdict_event_has_no_total_execution_count() -> None:
    log = EventLog()
    coord = SimpleCoordinator(StubWorker(), event_log=log)
    ticket = coord.plan(
        "g", [crit("pub1"), crit("hid1", hidden=True), crit("hid2", hidden=True)]
    )
    coord.run_ticket(ticket)
    verdict = next(
        e for e in log.events(ticket.id) if e.type is EventType.VERDICT_RECORDED
    )
    assert "check_executions" not in verdict.payload
    assert "rerun_count" not in verdict.payload
    # Public counts only: 1 public criterion, no reruns.
    assert verdict.payload["public_check_executions"] == 1
    assert verdict.payload["public_rerun_count"] == 0


class FlakyHiddenVerifier:
    workspace_root = Path.cwd()

    def verify(self, ticket: Ticket) -> VerificationReport:
        return VerificationReport(
            verdicts=[
                CriterionVerdict(
                    c,
                    CheckStatus.QUARANTINED if c.is_hidden else CheckStatus.PASS,
                    "x",
                )
                for c in ticket.acceptance_criteria
            ],
            check_executions=len(ticket.acceptance_criteria),
        )


def test_m7_hidden_quarantine_event_carries_no_criterion_id() -> None:
    log = EventLog()
    coord = SimpleCoordinator(StubWorker(), verifier=FlakyHiddenVerifier(), event_log=log)
    ticket = coord.plan(
        "g", [crit("pub1"), crit("hid1", hidden=True), crit("hid2", hidden=True)]
    )
    coord.run_ticket(ticket)
    events = [
        e for e in log.events(ticket.id) if e.type is EventType.CRITERION_QUARANTINED
    ]
    assert len(events) == 2
    for event in events:
        assert "criterion_id" not in event.payload
        assert event.payload["hidden"] is True
        assert event.payload["criterion_id_hash"]
    # The ids themselves appear nowhere in the quarantine payloads.
    assert "hid1" not in str([e.payload for e in events])
    assert "hid2" not in str([e.payload for e in events])


def test_m7_hidden_quarantine_restores_across_coordinators() -> None:
    log = EventLog()
    coord = SimpleCoordinator(StubWorker(), verifier=FlakyHiddenVerifier(), event_log=log)
    ticket = coord.plan("g", [crit("pub1"), crit("hid1", hidden=True)])
    coord.run_ticket(ticket)
    assert coord._quarantined[ticket.id] == {"hid1"}
    # A fresh coordinator sharing the log rebuilds the standing
    # hidden quarantine from the salted id hash.
    coord2 = SimpleCoordinator(StubWorker(), event_log=log)
    coord2._restore(ticket, ticket.id)
    assert coord2._quarantined[ticket.id] == {"hid1"}


# -- M9: verifier report validation ------------------------------------


class FakeVerifier:
    workspace_root = Path.cwd()

    def verify(self, ticket: Ticket) -> VerificationReport:
        fake = AcceptanceCriterion(description="fake", contains="zzz", id="fake1")
        return VerificationReport(
            verdicts=[CriterionVerdict(fake, CheckStatus.PASS, "ok")],
            check_executions=0,
        )


def test_m9_fabricated_verdicts_refused_and_ticket_recovered() -> None:
    log = EventLog()
    coord = SimpleCoordinator(StubWorker(), verifier=FakeVerifier(), event_log=log)
    ticket = coord.plan("g", [crit("pub1"), crit("hid1", hidden=True)])
    with pytest.raises(VerificationContractError):
        coord.run_ticket(ticket)
    assert ticket.status is TicketStatus.REJECTED  # not DONE, not stuck
    assert any(e.type is EventType.RUN_FAILED for e in log.events(ticket.id))


class FixedReportVerifier:
    workspace_root = Path.cwd()

    def __init__(self, report: VerificationReport) -> None:
        self.report = report

    def verify(self, ticket: Ticket) -> VerificationReport:
        return self.report


def _run_with_report(report: VerificationReport, criteria=None):
    log = EventLog()
    coord = SimpleCoordinator(
        StubWorker(), verifier=FixedReportVerifier(report), event_log=log
    )
    ticket = coord.plan("g", criteria or [crit("pub1")], budget=Budget(max_steps=100))
    return coord, ticket


def test_m9_zero_and_negative_executions_refused() -> None:
    for executions in (0, -5):
        report = VerificationReport(
            verdicts=[CriterionVerdict(crit("pub1"), CheckStatus.PASS, "ok")],
            check_executions=executions,
        )
        coord, ticket = _run_with_report(report)
        with pytest.raises(VerificationContractError):
            coord.run_ticket(ticket)
        assert ticket.status is TicketStatus.REJECTED


def test_m9_missing_duplicate_and_extra_verdicts_refused() -> None:
    pub = crit("pub1")
    cases = [
        [],  # missing
        [CriterionVerdict(pub, CheckStatus.PASS, "ok")] * 2,  # duplicate
        [
            CriterionVerdict(pub, CheckStatus.PASS, "ok"),
            CriterionVerdict(crit("extra"), CheckStatus.PASS, "ok"),
        ],  # extra
    ]
    for verdicts in cases:
        report = VerificationReport(verdicts=verdicts, check_executions=max(1, len(verdicts)))
        coord, ticket = _run_with_report(report)
        with pytest.raises(VerificationContractError):
            coord.run_ticket(ticket)
        assert ticket.status is TicketStatus.REJECTED


def test_m9_negative_rerun_count_refused() -> None:
    report = VerificationReport(
        verdicts=[CriterionVerdict(crit("pub1"), CheckStatus.PASS, "ok")],
        rerun_count=-1,
        check_executions=1,
    )
    coord, ticket = _run_with_report(report)
    with pytest.raises(VerificationContractError):
        coord.run_ticket(ticket)
    assert ticket.status is TicketStatus.REJECTED


def test_m9_same_id_visibility_swap_does_not_unseal() -> None:
    # Verifier returns the hidden criterion relabelled public;
    # the coordinator judges by the checklist's own objects.
    swapped = AcceptanceCriterion(
        description="criterion hid1", contains="hello", id="hid1",
        visibility=Visibility.PUBLIC,
    )
    report = VerificationReport(
        verdicts=[
            CriterionVerdict(crit("pub1"), CheckStatus.PASS, "ok"),
            CriterionVerdict(swapped, CheckStatus.QUARANTINED, "flaky"),
        ],
        check_executions=2,
    )
    coord, ticket = _run_with_report(report, [crit("pub1"), crit("hid1", hidden=True)])
    outcome = coord.run_ticket(ticket)
    # Quarantined hidden blocks release even though the verifier
    # claimed it was public.
    assert not outcome.passed
    assert ticket.status is TicketStatus.REJECTED


def test_m9_valid_custom_verifier_still_passes() -> None:
    report = VerificationReport(
        verdicts=[CriterionVerdict(crit("pub1"), CheckStatus.PASS, "ok")],
        check_executions=None,  # uncounted: derived as verdicts + reruns
    )
    coord, ticket = _run_with_report(report)
    outcome = coord.run_ticket(ticket)
    assert outcome.passed
    assert ticket.status is TicketStatus.DONE


# -- M10: freeze hash judged against the log ----------------------------


def test_m10_mutated_and_refrozen_checklist_refused() -> None:
    log = EventLog()

    def mutate(ticket: Ticket) -> None:
        ticket.acceptance_criteria = [crit("pub1")]
        ticket.frozen_checklist_hash = checklist_hash(ticket)

    coord = SimpleCoordinator(StubWorker(fn=mutate), event_log=log)
    ticket = coord.plan("g", [crit("pub1"), crit("hid1", contains="secret", hidden=True)])
    outcome = coord.run_ticket(ticket)
    assert not outcome.passed
    assert ticket.status is TicketStatus.REJECTED


def test_m10_mutation_before_dispatch_refused() -> None:
    log = EventLog()
    coord = SimpleCoordinator(StubWorker(), event_log=log)
    ticket = coord.plan("g", [crit("pub1"), crit("hid1", contains="secret", hidden=True)])
    ticket.acceptance_criteria = [crit("pub1")]
    ticket.frozen_checklist_hash = checklist_hash(ticket)
    with pytest.raises(ValueError, match="changed after freeze"):
        coord.run_ticket(ticket)


# -- B-09: log-write failure rolls back ---------------------------------


def test_b09_closed_log_leaves_ticket_retryable() -> None:
    log = EventLog()
    coord = SimpleCoordinator(StubWorker(), event_log=log)
    ticket = coord.plan("g", [crit("pub1")])
    log.close()
    with pytest.raises(EventLogError):
        coord.run_ticket(ticket)
    assert ticket.status is TicketStatus.READY
    assert [h.to_status for h in ticket.history] == [TicketStatus.READY]


def test_b09_failed_appeal_filing_unregisters_dispute() -> None:
    log = EventLog()
    coord = SimpleCoordinator(StubWorker(), event_log=log)
    ticket = rejected(coord, "t-b09")
    filed = dispute("t-b09")
    log.close()
    with pytest.raises(EventLogError):
        coord.file_appeal(ticket, filed)
    assert ticket.status is TicketStatus.REJECTED
    assert coord.disputes("t-b09") == []


def test_b09_failed_decision_application_rolls_back() -> None:
    log = EventLog()
    coord = SimpleCoordinator(StubWorker(), event_log=log)
    ticket = rejected(coord, "t-b09b")
    filed = dispute("t-b09b")
    coord.file_appeal(ticket, filed)
    log.close()
    with pytest.raises(EventLogError):
        coord.adjudicate_appeal(
            ticket,
            filed,
            AppealDecision(
                outcome=AppealOutcome.REJECTED,
                adjudicator_id="human",
                usage_steps=0, usage_tokens=0, usage_elapsed_seconds=0.0,
            ),
        )
    # Dispute not half-resolved; ticket still appealed, retryable.
    assert filed.status.value == "open"
    assert ticket.status is TicketStatus.APPEALED


# -- B-10: BaseException -------------------------------------------------


class InterruptingWorker:
    def run(self, ticket: Ticket) -> WorkerRun:
        ticket.transition(TicketStatus.RUNNING)
        raise KeyboardInterrupt


class InterruptingVerifier:
    workspace_root = Path.cwd()

    def verify(self, ticket: Ticket) -> VerificationReport:
        raise KeyboardInterrupt


def test_b10_worker_interrupt_recorded_and_recovered() -> None:
    log = EventLog()
    coord = SimpleCoordinator(InterruptingWorker(), event_log=log)
    ticket = coord.plan("g", [crit("pub1")])
    with pytest.raises(KeyboardInterrupt):
        coord.run_ticket(ticket)
    assert ticket.status is TicketStatus.CANCELLED
    assert any(e.type is EventType.RUN_FAILED for e in log.events(ticket.id))


def test_b10_verifier_interrupt_recorded_and_recovered() -> None:
    log = EventLog()
    coord = SimpleCoordinator(StubWorker(), verifier=InterruptingVerifier(), event_log=log)
    ticket = coord.plan("g", [crit("pub1")])
    with pytest.raises(KeyboardInterrupt):
        coord.run_ticket(ticket)
    assert ticket.status is TicketStatus.REJECTED
    assert any(e.type is EventType.RUN_FAILED for e in log.events(ticket.id))


class InterruptingAdjudicator:
    adjudicator_id = "human"

    def adjudicate(self, ticket, dispute_, review):
        raise KeyboardInterrupt


def test_b10_adjudicator_interrupt_closes_dispute_as_error() -> None:
    log = EventLog()
    coord = SimpleCoordinator(
        StubWorker(), event_log=log, adjudicator=InterruptingAdjudicator()
    )
    ticket = rejected(coord, "t-b10")
    filed = dispute("t-b10")
    coord.file_appeal(ticket, filed)
    with pytest.raises(KeyboardInterrupt):
        coord.resolve_appeal(ticket, filed)
    assert filed.status.value == "error"
    assert ticket.status is TicketStatus.REJECTED


# -- B-12: dispute identity ----------------------------------------------


def test_b12_same_dispute_id_on_two_tickets_isolated() -> None:
    log = EventLog()
    coord = SimpleCoordinator(StubWorker(), event_log=log)
    ta = rejected(coord, "ta")
    tb = rejected(coord, "tb")
    da = dispute("ta", id="dup-id", claim_type=ClaimType.FLAKY,
                 requested_remedy=RequestedRemedy.RERUN_AND_QUARANTINE)
    db = dispute("tb", id="dup-id", claim_type=ClaimType.FLAKY,
                 requested_remedy=RequestedRemedy.RERUN_AND_QUARANTINE)
    coord.file_appeal(ta, da)
    coord.file_appeal(tb, db)
    assert ("ta", "dup-id") in coord._fingerprints
    assert ("tb", "dup-id") in coord._fingerprints
    # Resolving one must not see the other's fingerprint.
    coord.resolve_appeal(ta, da)
    assert da.workspace_changed_during_appeal is False


def test_b12_duplicate_dispute_id_same_ticket_refused() -> None:
    log = EventLog()
    coord = SimpleCoordinator(StubWorker(), event_log=log)
    ticket = rejected(coord, "t-dup")
    coord.file_appeal(ticket, dispute("t-dup", id="same"))
    # Ticket is APPEALED now; a second filing reusing the id is
    # refused for the id itself, before any registration.
    with pytest.raises(AppealError, match="already filed"):
        coord.file_appeal(ticket, dispute("t-dup", id="same", criterion_id="c2"))
    assert len(coord.disputes("t-dup")) == 1


def test_b12_dispute_field_tampering_refused() -> None:
    log = EventLog()
    coord = SimpleCoordinator(StubWorker(), event_log=log)
    ticket = rejected(coord, "t-tamper")
    filed = dispute("t-tamper")  # revise_expectation as filed
    coord.file_appeal(ticket, filed)
    filed.requested_remedy = RequestedRemedy.DROP_CRITERION  # tamper
    with pytest.raises(AppealError, match="modified after filing"):
        coord.adjudicate_appeal(
            ticket,
            filed,
            AppealDecision(
                outcome=AppealOutcome.UPHELD,
                adjudicator_id="human",
                usage_steps=0, usage_tokens=0, usage_elapsed_seconds=0.0,
            ),
        )
    # Nothing executed: checklist and ticket untouched.
    assert [c.id for c in ticket.acceptance_criteria] == ["c1", "c2"]
    assert ticket.status is TicketStatus.APPEALED


# -- B-13: NEEDS_HUMAN idempotence ---------------------------------------


def test_b13_repeated_needs_human_ruling_is_idempotent() -> None:
    log = EventLog()
    coord = SimpleCoordinator(StubWorker(), event_log=log)
    ticket = rejected(coord, "t-nh")
    filed = dispute("t-nh")
    coord.file_appeal(ticket, filed)
    coord.resolve_appeal(ticket, filed)  # machine escalates
    assert filed.status.value == "needs_human"
    for _ in range(3):
        result = coord.adjudicate_appeal(
            ticket,
            filed,
            AppealDecision(
                outcome=AppealOutcome.NEEDS_HUMAN,
                adjudicator_id="human",
                usage_steps=5, usage_tokens=5, usage_elapsed_seconds=1.0,
            ),
        )
        assert result is None
    events = [
        e for e in log.events("t-nh")
        if e.type is EventType.APPEAL_RESOLVED
        and e.payload.get("outcome") == "needs_human"
    ]
    assert len(events) == 1
    # A real ruling afterwards still applies.
    coord.adjudicate_appeal(
        ticket,
        filed,
        AppealDecision(
            outcome=AppealOutcome.REJECTED,
            adjudicator_id="human",
            usage_steps=0, usage_tokens=0, usage_elapsed_seconds=0.0,
        ),
    )
    assert ticket.status is TicketStatus.REJECTED


def test_restore_tampered_elapsed_snapshot_does_not_crash():
    """B-18 cross-boundary: inf/NaN/negative elapsed in a log snapshot."""
    from mikewall.core.coordinator import _clamped_elapsed

    assert _clamped_elapsed(float("inf")) == 1e308
    assert _clamped_elapsed(float("nan")) == 0.0
    assert _clamped_elapsed(-5) == 0.0
    assert _clamped_elapsed("9") == 0.0
    assert _clamped_elapsed(2.5) == 2.5
    assert _clamped_elapsed(10**400) == 1e308  # recheck N4


def test_validate_report_error_does_not_leak_hidden_ids():
    """Recheck N1: contract error must not name hidden criterion ids."""
    from mikewall.core.coordinator import SimpleCoordinator, VerificationContractError
    from mikewall.core.ticket import AcceptanceCriterion, Ticket, Visibility
    from mikewall.core.verifier import VerificationReport

    ticket = Ticket(
        title="t", background="b", scope="s", goal="g",
        acceptance_criteria=[
            AcceptanceCriterion(description="pub", contains="x"),
            AcceptanceCriterion(
                description="hid", contains="y",
                visibility=Visibility.HIDDEN, id="hidSECRET",
            ),
        ],
    )
    report = VerificationReport(verdicts=[])
    try:
        SimpleCoordinator._validate_report(ticket, report)
        raise AssertionError("should have raised")
    except VerificationContractError as exc:
        assert "hidSECRET" not in str(exc)


def test_validate_report_executions_must_cover_reruns():
    """Recheck N3: reruns=100 with executions=1 is refused."""
    from mikewall.core.coordinator import SimpleCoordinator, VerificationContractError
    from mikewall.core.ticket import AcceptanceCriterion, Ticket
    from mikewall.core.verifier import CheckStatus, CriterionVerdict, VerificationReport

    criterion = AcceptanceCriterion(description="pub", contains="x")
    ticket = Ticket(
        title="t", background="b", scope="s", goal="g",
        acceptance_criteria=[criterion],
    )
    verdict = CriterionVerdict(
        criterion=criterion, status=CheckStatus.PASS, evidence="ok", reruns=100
    )
    report = VerificationReport(
        verdicts=[verdict], check_executions=1, rerun_count=100
    )
    try:
        SimpleCoordinator._validate_report(ticket, report)
        raise AssertionError("should have raised")
    except VerificationContractError:
        pass
