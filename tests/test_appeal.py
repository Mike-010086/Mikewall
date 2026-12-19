"""Appeal channel: APPEALED state, disputes, machine review, quarantine,
sealed hidden criteria, and rerun budget charging."""

from __future__ import annotations

import json
import sys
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
    appeal_stats,
    machine_review,
    unseal_audit,
)
from mikewall.core.budget import Budget
from mikewall.core.checks import CheckStatus
from mikewall.core.coordinator import SimpleCoordinator
from mikewall.core.events import EventLog, EventType, checklist_hash, replay
from mikewall.core.ticket import (
    AcceptanceCriterion,
    InvalidTransitionError,
    Ticket,
    TicketResult,
    TicketStatus,
    Visibility,
)
from mikewall.core.verifier import RuleBasedVerifier
from mikewall.core.worker import WorkerRun

SECRET = "hidden-expected-value-xyz"
HIDDEN_DESC = "hidden criterion description xyz"


class StubWorker:
    """Worker stand-in: submits a fixed output in a fixed step count."""

    def __init__(self, output: str = "done 411", steps: int = 1) -> None:
        self.output = output
        self.steps = steps

    def run(self, ticket: Ticket) -> WorkerRun:
        ticket.transition(TicketStatus.RUNNING)
        result = TicketResult(output=self.output, steps=self.steps)
        ticket.result = result
        ticket.transition(TicketStatus.SUBMITTED)
        return WorkerRun(result=result)


def make_coordinator(tmp_path: Path, **kwargs: object) -> tuple[SimpleCoordinator, EventLog]:
    log = EventLog()
    coordinator = SimpleCoordinator(
        worker=kwargs.pop("worker", StubWorker()),  # type: ignore[arg-type]
        verifier=RuleBasedVerifier(workspace_root=tmp_path),
        event_log=log,
        **kwargs,  # type: ignore[arg-type]
    )
    return coordinator, log


def py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


FLAKY_ONCE = (
    "import pathlib,sys;"
    "p=pathlib.Path('ran-once');"
    "sys.exit(0 if p.exists() else (p.write_text('1'), 1)[1])"
)
ALTERNATING = (
    "import pathlib,sys;"
    "p=pathlib.Path('counter');"
    "n=int(p.read_text()) if p.exists() else 0;"
    "p.write_text(str(n+1));"
    "sys.exit(n % 2)"
)


def dispute_for(
    ticket: Ticket,
    criterion: AcceptanceCriterion,
    claim: ClaimType = ClaimType.WRONG_ORACLE,
    remedy: RequestedRemedy = RequestedRemedy.REVISE_EXPECTATION,
) -> AcceptanceDispute:
    return AcceptanceDispute(
        ticket_id=ticket.id,
        criterion_id=criterion.id,
        claim_type=claim,
        evidence="delivery at output; see reproduction",
        requested_remedy=remedy,
        filed_by="worker",
    )


def rejected_ticket(
    coordinator: SimpleCoordinator, criteria: list[AcceptanceCriterion], **plan: object
) -> Ticket:
    outcome = coordinator.run_goal(
        goal="do the thing", acceptance_criteria=criteria,
        auto_rework=False, **plan,  # type: ignore[arg-type]
    )
    assert outcome.ticket.status is TicketStatus.REJECTED, outcome.report.summary()
    return outcome.ticket


# ---------------------------------------------------------------------------
# State machine
# ---------------------------------------------------------------------------


def bare_ticket() -> Ticket:
    return Ticket(
        title="t",
        background="b",
        scope="s",
        goal="g",
        acceptance_criteria=[AcceptanceCriterion("c", contains="x")],
    )


def test_appealed_transitions_legal_and_illegal() -> None:
    for exit_status in (
        TicketStatus.DONE,
        TicketStatus.READY,
        TicketStatus.REJECTED,
        TicketStatus.BUDGET_EXCEEDED,
        TicketStatus.CANCELLED,
    ):
        ticket = bare_ticket()
        for status in (
            TicketStatus.READY,
            TicketStatus.DISPATCHED,
            TicketStatus.RUNNING,
            TicketStatus.SUBMITTED,
            TicketStatus.VERIFYING,
            TicketStatus.REJECTED,
            TicketStatus.APPEALED,
        ):
            ticket.transition(status)
        ticket.transition(exit_status)
        assert ticket.status is exit_status

    ticket = bare_ticket()
    with pytest.raises(InvalidTransitionError):
        ticket.transition(TicketStatus.APPEALED)  # DRAFT cannot appeal
    ticket.transition(TicketStatus.READY)
    with pytest.raises(InvalidTransitionError):
        ticket.transition(TicketStatus.APPEALED)  # only REJECTED can appeal


def test_terminal_ticket_cannot_be_appealed(tmp_path: Path) -> None:
    coordinator, _ = make_coordinator(tmp_path)
    criterion = AcceptanceCriterion("contains 411", contains="411")
    outcome = coordinator.run_goal(goal="g", acceptance_criteria=[criterion])
    assert outcome.ticket.status is TicketStatus.DONE
    with pytest.raises(InvalidTransitionError):
        outcome.ticket.transition(TicketStatus.APPEALED)
    with pytest.raises(AppealError):
        coordinator.file_appeal(outcome.ticket, dispute_for(outcome.ticket, criterion))


# ---------------------------------------------------------------------------
# Dispute model
# ---------------------------------------------------------------------------


def test_dispute_model_four_claim_types_and_validation() -> None:
    for claim in ClaimType:
        dispute = AcceptanceDispute(
            ticket_id="t1",
            criterion_id="c1",
            claim_type=claim,
            evidence="e",
            requested_remedy=RequestedRemedy.RERUN_AND_QUARANTINE,
            filed_by="worker",
        )
        assert dispute.status is DisputeStatus.OPEN
        assert dispute.public_dict()["claim_type"] == claim.value
    with pytest.raises(AppealError):
        AcceptanceDispute(
            ticket_id="t1",
            criterion_id="c1",
            claim_type=ClaimType.FLAKY,
            evidence="  ",
            requested_remedy=RequestedRemedy.RERUN_AND_QUARANTINE,
            filed_by="worker",
        )
    # The dispute model carries no criterion content at all.
    assert SECRET not in json.dumps(dispute.public_dict())


def test_adjudicator_must_not_be_the_verifier(tmp_path: Path) -> None:
    verifier = RuleBasedVerifier(workspace_root=tmp_path)
    with pytest.raises(AppealError):
        SimpleCoordinator(worker=StubWorker(), verifier=verifier, adjudicator=verifier)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Machine review
# ---------------------------------------------------------------------------


def test_machine_review_flaky_quarantines_and_consistent_failure_rejects(
    tmp_path: Path,
) -> None:
    flaky = AcceptanceCriterion(
        "alternating", check_type="command_exit", params={"command": py(ALTERNATING)}
    )
    ticket = bare_ticket()
    ticket.acceptance_criteria = [flaky]
    ticket.result = TicketResult(output="done")
    review = machine_review(
        ticket,
        dispute_for(ticket, flaky, ClaimType.FLAKY, RequestedRemedy.RERUN_AND_QUARANTINE),
        workspace_root=tmp_path,
        rerun_count=3,
    )
    assert review.outcome is AppealOutcome.QUARANTINED
    assert review.reruns == 3
    assert len(set(review.rerun_statuses)) > 1

    always_fail = AcceptanceCriterion(
        "always fails",
        check_type="command_exit",
        params={"command": py("import sys; sys.exit(1)")},
    )
    ticket.acceptance_criteria = [always_fail]
    review = machine_review(
        ticket,
        dispute_for(ticket, always_fail, ClaimType.FLAKY, RequestedRemedy.RERUN_AND_QUARANTINE),
        workspace_root=tmp_path,
        rerun_count=3,
    )
    assert review.outcome is AppealOutcome.REJECTED
    assert review.rerun_statuses == ("fail", "fail", "fail")


def test_machine_review_wrong_oracle_paths(tmp_path: Path) -> None:
    # Internally contradictory expectation: machine-decidable, upheld.
    contradictory = AcceptanceCriterion(
        "between",
        check_type="numeric_assert",
        params={"value": 5, "op": "between", "expected": [10, 1]},
    )
    ticket = bare_ticket()
    ticket.acceptance_criteria = [contradictory]
    ticket.result = TicketResult(output="done")
    review = machine_review(
        ticket, dispute_for(ticket, contradictory), workspace_root=tmp_path
    )
    assert review.outcome is AppealOutcome.UPHELD

    # Plausible but (allegedly) wrong expectation: escalates, never guesses.
    plausible = AcceptanceCriterion(
        "eq", check_type="numeric_assert", params={"value": 411, "op": "eq", "expected": 410}
    )
    ticket.acceptance_criteria = [plausible]
    ticket.frozen_checklist_hash = checklist_hash(ticket)
    review = machine_review(ticket, dispute_for(ticket, plausible), workspace_root=tmp_path)
    assert review.outcome is AppealOutcome.NEEDS_HUMAN
    assert not review.decidable

    # Checklist changed after freeze: refused, never upheld.
    # (Changed assertion: a mutated checklist is tampering, not
    # evidence an appeal is right; machine review must not launder
    # it into an upheld appeal.)
    ticket.acceptance_criteria = [
        AcceptanceCriterion(
            "eq", check_type="numeric_assert",
            params={"value": 411, "op": "eq", "expected": 999}, id=plausible.id,
        )
    ]
    with pytest.raises(AppealError):
        machine_review(ticket, dispute_for(ticket, plausible), workspace_root=tmp_path)

    # Ambiguous always escalates (on the intact frozen checklist).
    ticket.acceptance_criteria = [plausible]
    review = machine_review(
        ticket,
        dispute_for(ticket, plausible, ClaimType.AMBIGUOUS, RequestedRemedy.DROP_CRITERION),
        workspace_root=tmp_path,
    )
    assert review.outcome is AppealOutcome.NEEDS_HUMAN


# ---------------------------------------------------------------------------
# Three outcomes, end to end
# ---------------------------------------------------------------------------


def test_upheld_appeal_bumps_version_and_rejudges_to_done(tmp_path: Path) -> None:
    coordinator, log = make_coordinator(tmp_path)
    wrong = AcceptanceCriterion(
        "total is 410",
        check_type="numeric_assert",
        params={"value": 411, "op": "eq", "expected": 410},
    )
    ok = AcceptanceCriterion("contains 411", contains="411")
    ticket = rejected_ticket(coordinator, [wrong, ok])
    old_hash = ticket.frozen_checklist_hash
    assert ticket.version == 1

    dispute = coordinator.file_appeal(ticket, dispute_for(ticket, wrong))
    assert ticket.status is TicketStatus.APPEALED
    # Machine cannot invent the right expectation: escalates first.
    assert coordinator.resolve_appeal(ticket, dispute) is None
    assert dispute.status is DisputeStatus.NEEDS_HUMAN
    assert ticket.status is TicketStatus.APPEALED

    revised = AcceptanceCriterion(
        "total is 411",
        check_type="numeric_assert",
        params={"value": 411, "op": "eq", "expected": 411},
        id=wrong.id,
    )
    report = coordinator.adjudicate_appeal(
        ticket,
        dispute,
        AppealDecision(
            outcome=AppealOutcome.UPHELD,
            adjudicator_id="human-1",
            rationale="expected value was a typo",
            revised_criterion=revised,
        ),
    )
    assert report is not None and report.passed
    assert ticket.status is TicketStatus.DONE  # no worker redo required
    assert ticket.version == 2
    assert ticket.frozen_checklist_hash != old_hash
    # Old checklist hash remains findable in the log.
    payloads = [e.payload for e in log.events(ticket.id)]
    assert any(p.get("previous_checklist_hash") == old_hash for p in payloads)
    log.verify_chain()
    state = replay(log.events(), ticket.id)
    assert state.status is TicketStatus.DONE
    assert state.version == 2
    assert state.appeal_count == 1
    assert state.appeal_outcomes == ["needs_human", "upheld"]
    stats = coordinator.appeal_stats(ticket.id)
    assert stats["upheld"] == 1
    assert stats["false_rejections"]["spec_error"] == 1


def test_rejected_appeal_returns_to_rejected_and_duplicate_refused(
    tmp_path: Path,
) -> None:
    coordinator, log = make_coordinator(tmp_path)
    criterion = AcceptanceCriterion("contains 999", contains="999")
    ticket = rejected_ticket(coordinator, [criterion])
    dispute = coordinator.file_appeal(
        ticket,
        dispute_for(ticket, criterion, ClaimType.AMBIGUOUS, RequestedRemedy.DROP_CRITERION),
    )
    assert coordinator.resolve_appeal(ticket, dispute) is None  # needs human
    coordinator.adjudicate_appeal(
        ticket,
        dispute,
        AppealDecision(
            outcome=AppealOutcome.REJECTED,
            adjudicator_id="human-1",
            rationale="standard is clear",
        ),
    )
    assert ticket.status is TicketStatus.REJECTED
    assert dispute.status is DisputeStatus.REJECTED
    # Same criterion, same ticket: second appeal refused and logged.
    with pytest.raises(AppealError):
        coordinator.file_appeal(ticket, dispute_for(ticket, criterion))
    assert coordinator.appeal_stats(ticket.id)["refused_duplicates"] == 1
    refused = [
        e for e in log.events(ticket.id)
        if e.type is EventType.APPEAL_FILED and e.payload.get("refused")
    ]
    assert len(refused) == 1
    state = replay(log.events(), ticket.id)
    assert state.status is TicketStatus.REJECTED
    assert state.appeal_count == 1
    assert state.appeal_refused_count == 1


def test_quarantine_outcome_judges_on_remaining_criteria(tmp_path: Path) -> None:
    coordinator, log = make_coordinator(tmp_path)
    flaky = AcceptanceCriterion(
        "alternating",
        check_type="command_exit",
        params={"command": py(ALTERNATING)},
        critical=False,
    )
    ok = AcceptanceCriterion("contains 411", contains="411")
    # Alternating check: first run exits 0 (pass)... force rejection via
    # a second failing criterion, then appeal the flaky one after
    # removing the blocker through its own upheld drop appeal is
    # overkill; instead build the REJECTED ticket directly.
    ticket = coordinator.plan(goal="g", acceptance_criteria=[flaky, ok])
    ticket.transition(TicketStatus.DISPATCHED)
    ticket.transition(TicketStatus.RUNNING)
    ticket.result = TicketResult(output="done 411", steps=1)
    ticket.transition(TicketStatus.SUBMITTED)
    ticket.transition(TicketStatus.VERIFYING)
    ticket.transition(TicketStatus.REJECTED, note="flaky check failed the ticket")

    dispute = coordinator.file_appeal(
        ticket,
        dispute_for(ticket, flaky, ClaimType.FLAKY, RequestedRemedy.RERUN_AND_QUARANTINE),
    )
    report = coordinator.resolve_appeal(ticket, dispute)
    assert dispute.status is DisputeStatus.QUARANTINED
    assert report is not None and report.conditional_pass
    assert ticket.status is TicketStatus.CONDITIONAL_PASS
    assert [v.check_id for v in report.quarantined] == [flaky.id]
    assert coordinator.appeal_stats(ticket.id)["false_rejections"]["flaky"] == 1
    state = replay(log.events(), ticket.id)
    assert state.quarantined_criterion_ids == [flaky.id]
    log.verify_chain()


def test_upheld_drop_and_demote_remedies(tmp_path: Path) -> None:
    coordinator, _ = make_coordinator(tmp_path)
    bad = AcceptanceCriterion("contains 999", contains="999")
    ok = AcceptanceCriterion("contains 411", contains="411")
    ticket = rejected_ticket(coordinator, [bad, ok])
    dispute = coordinator.file_appeal(
        ticket,
        dispute_for(ticket, bad, ClaimType.IMPOSSIBLE, RequestedRemedy.DROP_CRITERION),
    )
    coordinator.adjudicate_appeal(
        ticket,
        dispute,
        AppealDecision(outcome=AppealOutcome.UPHELD, adjudicator_id="human-1"),
    )
    assert ticket.status is TicketStatus.DONE
    assert [c.id for c in ticket.acceptance_criteria] == [ok.id]

    # Demotion is not a silent pass: no machine check fails closed.
    coordinator2, _ = make_coordinator(tmp_path)
    bad2 = AcceptanceCriterion("contains 999", contains="999")
    ok2 = AcceptanceCriterion("contains 411", contains="411")
    ticket2 = rejected_ticket(coordinator2, [bad2, ok2])
    dispute2 = coordinator2.file_appeal(
        ticket2,
        dispute_for(ticket2, bad2, ClaimType.AMBIGUOUS, RequestedRemedy.DEMOTE_TO_JUDGEMENT),
    )
    report = coordinator2.adjudicate_appeal(
        ticket2,
        dispute2,
        AppealDecision(outcome=AppealOutcome.UPHELD, adjudicator_id="human-1"),
    )
    assert report is not None and not report.passed
    assert ticket2.status is TicketStatus.READY  # rework under revised checklist


def test_adjudicator_resolves_what_machine_cannot(tmp_path: Path) -> None:
    class RejectingAdjudicator:
        def adjudicate(self, ticket, dispute, review):  # type: ignore[no-untyped-def]
            return AppealDecision(
                outcome=AppealOutcome.REJECTED,
                adjudicator_id="adjudicator-1",
                rationale="checklist is fine",
            )

    coordinator, _ = make_coordinator(tmp_path, adjudicator=RejectingAdjudicator())
    criterion = AcceptanceCriterion("contains 999", contains="999")
    ticket = rejected_ticket(coordinator, [criterion])
    dispute = coordinator.file_appeal(
        ticket,
        dispute_for(ticket, criterion, ClaimType.AMBIGUOUS, RequestedRemedy.DROP_CRITERION),
    )
    coordinator.resolve_appeal(ticket, dispute)
    assert dispute.status is DisputeStatus.REJECTED
    assert dispute.adjudicator_id == "adjudicator-1"
    assert ticket.status is TicketStatus.REJECTED


# ---------------------------------------------------------------------------
# Flaky isolation counting in the executor/verifier
# ---------------------------------------------------------------------------


def test_flaky_criterion_quarantined_ticket_judged_on_rest(tmp_path: Path) -> None:
    coordinator, log = make_coordinator(tmp_path)
    flaky = AcceptanceCriterion(
        "flaky once",
        check_type="command_exit",
        params={"command": py(FLAKY_ONCE)},
        critical=False,
    )
    ok = AcceptanceCriterion("contains 411", contains="411")
    outcome = coordinator.run_goal(goal="g", acceptance_criteria=[flaky, ok])
    assert outcome.conditional_pass
    assert outcome.ticket.status is TicketStatus.CONDITIONAL_PASS
    assert [v.check_id for v in outcome.report.quarantined] == [flaky.id]
    assert outcome.report.rerun_count == 1
    quarantined_events = [
        e for e in log.events(outcome.ticket.id)
        if e.type is EventType.CRITERION_QUARANTINED
    ]
    assert len(quarantined_events) == 1


def test_all_criteria_quarantined_never_done(tmp_path: Path) -> None:
    coordinator, _ = make_coordinator(tmp_path)
    flaky = AcceptanceCriterion(
        "flaky once", check_type="command_exit", params={"command": py(FLAKY_ONCE)}
    )
    outcome = coordinator.run_goal(goal="g", acceptance_criteria=[flaky], auto_rework=False)
    assert not outcome.passed
    assert outcome.ticket.status is TicketStatus.REJECTED
    assert "no decidable evidence" in outcome.report.summary()


def test_consistent_failure_is_true_fail(tmp_path: Path) -> None:
    coordinator, _ = make_coordinator(tmp_path)
    failing = AcceptanceCriterion(
        "always fails",
        check_type="command_exit",
        params={"command": py("import sys; sys.exit(3)")},
    )
    ok = AcceptanceCriterion("contains 411", contains="411")
    outcome = coordinator.run_goal(goal="g", acceptance_criteria=[failing, ok])
    assert outcome.ticket.status is TicketStatus.REJECTED
    verdict = next(v for v in outcome.report.verdicts if v.check_id == failing.id)
    assert verdict.status is CheckStatus.FAIL
    assert verdict.reruns == 1
    assert outcome.report.rerun_count == 1


# ---------------------------------------------------------------------------
# Rerun cost charged to budget
# ---------------------------------------------------------------------------


def test_verification_rerun_charged_to_step_budget(tmp_path: Path) -> None:
    # Worker spends the whole step budget; the flaky rerun pushes
    # consumption over it, so the ticket must not be released.
    coordinator, _ = make_coordinator(tmp_path)
    flaky = AcceptanceCriterion(
        "flaky once", check_type="command_exit", params={"command": py(FLAKY_ONCE)}
    )
    ok = AcceptanceCriterion("contains 411", contains="411")
    outcome = coordinator.run_goal(
        goal="g", acceptance_criteria=[flaky, ok], budget=Budget(max_steps=1)
    )
    assert outcome.ticket.status is TicketStatus.BUDGET_EXCEEDED
    assert outcome.report.budget_exceeded_reason is not None
    assert not outcome.passed

    # Enough headroom for worker + every check execution (first
    # runs and the rerun: 1 + 3 = 4 steps) passes within budget.
    # (Changed budget: check first runs are now charged one step
    # each, the same accounting as the baseline runners; the old
    # max_steps=2 only covered worker + rerun.)
    coordinator2, _ = make_coordinator(tmp_path)
    (tmp_path / "ran-once").unlink()
    flaky2 = AcceptanceCriterion(
        "flaky once",
        check_type="command_exit",
        params={"command": py(FLAKY_ONCE)},
        critical=False,
    )
    ok2 = AcceptanceCriterion("contains 411", contains="411")
    outcome2 = coordinator2.run_goal(
        goal="g", acceptance_criteria=[flaky2, ok2], budget=Budget(max_steps=4)
    )
    assert outcome2.ticket.status is TicketStatus.CONDITIONAL_PASS


def test_appeal_reruns_charged_to_step_budget(tmp_path: Path) -> None:
    coordinator, _ = make_coordinator(tmp_path)
    flaky = AcceptanceCriterion(
        "alternating", check_type="command_exit", params={"command": py(ALTERNATING)}
    )
    ok = AcceptanceCriterion("contains 411", contains="411")
    ticket = coordinator.plan(
        goal="g", acceptance_criteria=[flaky, ok], budget=Budget(max_steps=2)
    )
    ticket.transition(TicketStatus.DISPATCHED)
    ticket.transition(TicketStatus.RUNNING)
    ticket.result = TicketResult(output="done 411", steps=1)
    ticket.transition(TicketStatus.SUBMITTED)
    ticket.transition(TicketStatus.VERIFYING)
    ticket.transition(TicketStatus.REJECTED)
    dispute = coordinator.file_appeal(
        ticket,
        dispute_for(ticket, flaky, ClaimType.FLAKY, RequestedRemedy.RERUN_AND_QUARANTINE),
    )
    # Machine review spends 3 reruns: 1 worker step + 3 > budget 2.
    assert coordinator.resolve_appeal(ticket, dispute) is None
    assert ticket.status is TicketStatus.BUDGET_EXCEEDED


# ---------------------------------------------------------------------------
# Hidden criteria: sealing, appeal by id, unsealing
# ---------------------------------------------------------------------------


def hidden_criterion() -> AcceptanceCriterion:
    return AcceptanceCriterion(
        HIDDEN_DESC, contains=SECRET, visibility=Visibility.HIDDEN
    )


def test_hidden_appeal_by_id_leaks_nothing(tmp_path: Path) -> None:
    coordinator, log = make_coordinator(tmp_path)
    hidden = hidden_criterion()
    ok = AcceptanceCriterion("contains 411", contains="411")
    ticket = rejected_ticket(coordinator, [hidden, ok])  # output lacks SECRET
    dispute = coordinator.file_appeal(
        ticket,
        dispute_for(ticket, hidden, ClaimType.WRONG_ORACLE, RequestedRemedy.DROP_CRITERION),
    )
    coordinator.adjudicate_appeal(
        ticket,
        dispute,
        AppealDecision(outcome=AppealOutcome.UPHELD, adjudicator_id="human-1"),
    )
    assert ticket.status is TicketStatus.DONE
    log_text = json.dumps([e.to_dict() for e in log.events()])
    assert SECRET not in log_text
    assert HIDDEN_DESC not in log_text
    filed = next(e for e in log.events(ticket.id) if e.type is EventType.APPEAL_FILED)
    assert filed.payload["criterion_id"] == hidden.id
    assert filed.payload["evidence"] is None
    assert filed.payload["evidence_redacted"] is True
    log.verify_chain()


def test_unseal_only_after_terminal_state(tmp_path: Path) -> None:
    coordinator, log = make_coordinator(tmp_path, worker=StubWorker(output=f"411 {SECRET}"))
    hidden = hidden_criterion()
    ok = AcceptanceCriterion("contains 411", contains="411")
    outcome = coordinator.run_goal(goal="g", acceptance_criteria=[hidden, ok])
    assert outcome.ticket.status is TicketStatus.DONE
    # In-flight log: hash + counts only, no hidden content.
    log_text = json.dumps([e.to_dict() for e in log.events()])
    assert SECRET not in log_text and HIDDEN_DESC not in log_text
    frozen = next(
        e for e in log.events(outcome.ticket.id) if e.type is EventType.CHECKLIST_FROZEN
    )
    assert frozen.payload["public_count"] == 1
    assert frozen.payload["checklist_hash"]

    audit = coordinator.unseal_audit(outcome.ticket)
    assert len(audit.hidden) == 1
    item = audit.hidden[0]
    assert item.criterion_id == hidden.id
    assert item.description == HIDDEN_DESC
    assert item.contains == SECRET
    assert item.status == "pass"
    assert item.evidence_hash
    assert audit.as_dict()["hidden"][0]["status"] == "pass"
    state = replay(log.events(), outcome.ticket.id)
    assert state.audit_unsealed is True
    # The unseal event itself still carries no hidden content.
    log_text = json.dumps([e.to_dict() for e in log.events()])
    assert SECRET not in log_text and HIDDEN_DESC not in log_text
    log.verify_chain()

    # Non-terminal tickets refuse unsealing, including REJECTED/APPEALED.
    coordinator2, _ = make_coordinator(tmp_path)
    hidden2 = hidden_criterion()
    ok2 = AcceptanceCriterion("contains 411", contains="411")
    ticket2 = rejected_ticket(coordinator2, [hidden2, ok2])
    with pytest.raises(AppealError):
        coordinator2.unseal_audit(ticket2)
    with pytest.raises(AppealError):
        unseal_audit(ticket2, None)
    dispute = coordinator2.file_appeal(
        ticket2,
        dispute_for(ticket2, hidden2, ClaimType.FLAKY, RequestedRemedy.RERUN_AND_QUARANTINE),
    )
    assert ticket2.status is TicketStatus.APPEALED
    with pytest.raises(AppealError):
        coordinator2.unseal_audit(ticket2)
    assert dispute.status is DisputeStatus.OPEN


# ---------------------------------------------------------------------------
# Statistics separation
# ---------------------------------------------------------------------------


def test_appeal_stats_split_false_rejections() -> None:
    def make(status: DisputeStatus, claim: ClaimType) -> AcceptanceDispute:
        dispute = AcceptanceDispute(
            ticket_id="t",
            criterion_id="c",
            claim_type=claim,
            evidence="e",
            requested_remedy=RequestedRemedy.DROP_CRITERION,
            filed_by="worker",
        )
        dispute.status = status
        return dispute

    genuine = make(DisputeStatus.REJECTED, ClaimType.WRONG_ORACLE)
    genuine.ground_truth_correct = True
    stats = appeal_stats(
        [
            make(DisputeStatus.UPHELD, ClaimType.WRONG_ORACLE),
            make(DisputeStatus.QUARANTINED, ClaimType.FLAKY),
            genuine,
            make(DisputeStatus.REJECTED, ClaimType.AMBIGUOUS),
            make(DisputeStatus.NEEDS_HUMAN, ClaimType.IMPOSSIBLE),
        ]
    )
    assert stats["filed"] == 5
    assert stats["upheld"] == 1
    assert stats["quarantined"] == 1
    assert stats["needs_human"] == 1
    assert stats["false_rejections"] == {
        "spec_error": 1,
        "flaky": 1,
        "genuine_false_rejection": 1,
    }
    assert stats["by_claim_type"]["flaky"] == 1
