"""Regression tests for the independent adversarial appeal review.

Each test names the defect it pins: duplicate criterion ids (H1),
checklist-mutation laundering (H2), whole-lifecycle budget account
(H3), invalid decisions / malformed params (H5), cross-instance
state (M2), quarantine re-proof (M3), machine-review remedy
escalation (M4), log side channels (M5), dispute closure and
NEEDS_HUMAN semantics (M7), adjudicator identity and tautological
revisions (M1).
"""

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
    machine_review,
)
from mikewall.core.budget import Budget
from mikewall.core.checks import CheckStatus
from mikewall.core.coordinator import SimpleCoordinator
from mikewall.core.events import EventLog, EventType, checklist_hash
from mikewall.core.llm import Usage
from mikewall.core.ticket import (
    AcceptanceCriterion,
    Ticket,
    TicketResult,
    TicketStatus,
    Visibility,
)
from mikewall.core.verifier import RuleBasedVerifier
from mikewall.core.worker import WorkerRun


class StubWorker:
    def __init__(
        self,
        outputs: list[str] | None = None,
        steps: int = 1,
        usage: Usage | None = None,
    ) -> None:
        self.outputs = list(outputs or ["done 411"])
        self.steps = steps
        self.usage = usage or Usage()

    def run(self, ticket: Ticket) -> WorkerRun:
        ticket.transition(TicketStatus.RUNNING)
        output = self.outputs.pop(0) if len(self.outputs) > 1 else self.outputs[0]
        result = TicketResult(output=output, steps=self.steps)
        ticket.result = result
        ticket.transition(TicketStatus.SUBMITTED)
        return WorkerRun(result=result, usage=self.usage)


def make_coordinator(
    tmp_path: Path, log: EventLog | None = None, **kwargs: object
) -> tuple[SimpleCoordinator, EventLog]:
    log = log or EventLog()
    coordinator = SimpleCoordinator(
        worker=kwargs.pop("worker", StubWorker()),  # type: ignore[arg-type]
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
) -> AcceptanceDispute:
    return AcceptanceDispute(
        ticket_id=ticket.id,
        criterion_id=criterion.id,
        claim_type=claim,
        evidence="evidence pointer",
        requested_remedy=remedy,
        filed_by="worker",
    )


def rejected(
    coordinator: SimpleCoordinator,
    criteria: list[AcceptanceCriterion],
    **plan: object,
) -> Ticket:
    outcome = coordinator.run_goal(
        goal="g", acceptance_criteria=criteria,
        auto_rework=False, **plan,  # type: ignore[arg-type]
    )
    assert outcome.ticket.status is TicketStatus.REJECTED, outcome.report.summary()
    return outcome.ticket


def manually_rejected(criteria: list[AcceptanceCriterion]) -> Ticket:
    """REJECTED ticket with a defective spec, built without dispatch.

    Illegal structured specs are now refused before dispatch, so
    appeal robustness against them is exercised on a ticket that
    reached REJECTED by another path (standalone verification).
    """
    ticket = Ticket(
        title="g", background="b", scope="s", goal="g",
        acceptance_criteria=criteria,
    )
    ticket.frozen_checklist_hash = checklist_hash(ticket)
    for status in (
        TicketStatus.READY,
        TicketStatus.DISPATCHED,
        TicketStatus.RUNNING,
    ):
        ticket.transition(status)
    ticket.result = TicketResult(output="done 411", steps=1)
    ticket.transition(TicketStatus.SUBMITTED)
    ticket.transition(TicketStatus.VERIFYING)
    ticket.transition(TicketStatus.REJECTED)
    return ticket


def py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


# H1 -----------------------------------------------------------------------


def test_h1_duplicate_criterion_ids_rejected_at_construction() -> None:
    with pytest.raises(ValueError, match="duplicate"):
        Ticket(
            title="t", background="b", scope="s", goal="g",
            acceptance_criteria=[
                AcceptanceCriterion("a", contains="x", id="dup"),
                AcceptanceCriterion("b", contains="y", id="dup"),
            ],
        )
    # Public/hidden sharing an id is just as forbidden: quarantine
    # of one must never spill onto the other.
    with pytest.raises(ValueError, match="duplicate"):
        Ticket(
            title="t", background="b", scope="s", goal="g",
            acceptance_criteria=[
                AcceptanceCriterion("a", contains="x", id="dup"),
                AcceptanceCriterion(
                    "b", contains="y", id="dup", visibility=Visibility.HIDDEN
                ),
            ],
        )


# H2 -----------------------------------------------------------------------


def test_h2_mutated_checklist_appeal_refused_not_laundered(tmp_path: Path) -> None:
    coordinator, log = make_coordinator(tmp_path)
    bad = AcceptanceCriterion("contains zzz", contains="zzz", id="bad")
    hard = AcceptanceCriterion("contains qqq", contains="qqq", id="hard")
    ticket = rejected(coordinator, [bad, hard])
    frozen = ticket.frozen_checklist_hash
    # Silently weaken the other criterion, then appeal the first.
    ticket.acceptance_criteria[1] = AcceptanceCriterion(
        "contains done", contains="done", id="hard"
    )
    with pytest.raises(AppealError, match="frozen hash"):
        coordinator.file_appeal(ticket, dispute_for(ticket, bad))
    assert ticket.status is TicketStatus.REJECTED
    assert ticket.version == 1
    assert ticket.frozen_checklist_hash == frozen
    refused = [
        e for e in log.events(ticket.id)
        if e.type is EventType.APPEAL_FILED and e.payload.get("refused")
    ]
    assert refused and refused[-1].payload["refusal_reason"] == "checklist_hash_mismatch"


def test_h2_mutation_after_filing_blocks_adjudication(tmp_path: Path) -> None:
    coordinator, _ = make_coordinator(tmp_path)
    bad = AcceptanceCriterion("contains zzz", contains="zzz", id="bad")
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    ticket = rejected(coordinator, [bad, ok])
    dispute = coordinator.file_appeal(ticket, dispute_for(ticket, bad))
    ticket.acceptance_criteria[0] = AcceptanceCriterion(
        "contains done", contains="done", id="bad"
    )
    with pytest.raises(AppealError, match="frozen hash"):
        coordinator.adjudicate_appeal(
            ticket, dispute,
            AppealDecision(outcome=AppealOutcome.UPHELD, adjudicator_id="adj"),
        )
    assert ticket.status is TicketStatus.APPEALED
    assert ticket.version == 1
    assert dispute.status is DisputeStatus.OPEN
    with pytest.raises(AppealError, match="frozen hash"):
        coordinator.resolve_appeal(ticket, dispute)
    assert ticket.status is TicketStatus.APPEALED


def test_h2_delivery_fixed_during_appeal_escalates_flaky_claim(
    tmp_path: Path,
) -> None:
    coordinator, _ = make_coordinator(tmp_path)
    exists = AcceptanceCriterion(
        "x exists", check_type="file_exists",
        params={"path": "output/x.txt"}, id="fe",
    )
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    ticket = rejected(coordinator, [exists, ok])
    dispute = coordinator.file_appeal(
        ticket,
        dispute_for(ticket, exists, ClaimType.FLAKY, RequestedRemedy.RERUN_AND_QUARANTINE),
    )
    (tmp_path / "output").mkdir()
    (tmp_path / "output" / "x.txt").write_text("fixed during appeal")
    assert coordinator.resolve_appeal(ticket, dispute) is None
    # Not quarantined on contaminated evidence, not released.
    assert ticket.status is TicketStatus.APPEALED
    assert dispute.status is DisputeStatus.NEEDS_HUMAN
    assert dispute.workspace_changed_during_appeal is True


def test_h2_rejudge_event_marked_after_appeal(tmp_path: Path) -> None:
    (tmp_path / "out.txt").write_text("v1")
    coordinator, log = make_coordinator(tmp_path)
    bad = AcceptanceCriterion("contains zzz", contains="zzz", id="bad")
    exists = AcceptanceCriterion(
        "out exists", check_type="file_exists", params={"path": "out.txt"}, id="fe"
    )
    ticket = rejected(coordinator, [bad, exists])
    dispute = coordinator.file_appeal(ticket, dispute_for(ticket, bad))
    (tmp_path / "out.txt").write_text("v2 changed during appeal")
    coordinator.adjudicate_appeal(
        ticket, dispute,
        AppealDecision(outcome=AppealOutcome.UPHELD, adjudicator_id="adj"),
    )
    assert ticket.status is TicketStatus.DONE
    verdict = [
        e.payload for e in log.events(ticket.id)
        if e.type is EventType.VERDICT_RECORDED
    ][-1]
    assert verdict["rejudged_after_appeal"] is True
    assert verdict["workspace_changed_during_appeal"] is True


# H3 -----------------------------------------------------------------------


def test_h3_check_first_runs_charged(tmp_path: Path) -> None:
    coordinator, _ = make_coordinator(tmp_path)
    criteria = [
        AcceptanceCriterion("contains done", contains="done", id="a"),
        AcceptanceCriterion("contains 411", contains="411", id="b"),
    ]
    # Worker 1 step + 2 check executions = 3 > 2: not released.
    outcome = coordinator.run_goal(
        goal="g", acceptance_criteria=criteria, budget=Budget(max_steps=2)
    )
    assert outcome.ticket.status is TicketStatus.BUDGET_EXCEEDED
    coordinator2, _ = make_coordinator(tmp_path)
    outcome2 = coordinator2.run_goal(
        goal="g",
        acceptance_criteria=[
            AcceptanceCriterion("contains done", contains="done", id="a"),
            AcceptanceCriterion("contains 411", contains="411", id="b"),
        ],
        budget=Budget(max_steps=3),
    )
    assert outcome2.ticket.status is TicketStatus.DONE


def test_h3_budget_accumulates_across_rework(tmp_path: Path) -> None:
    worker = StubWorker(outputs=["wrong", "done 411"], steps=5)
    coordinator, _ = make_coordinator(tmp_path, worker=worker)
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    outcome = coordinator.run_goal(
        goal="g", acceptance_criteria=[ok], budget=Budget(max_steps=11),
        auto_rework=False,
    )
    ticket = outcome.ticket
    assert ticket.status is TicketStatus.REJECTED  # 5 worker + 1 check = 6
    ticket.transition(TicketStatus.READY)
    outcome2 = coordinator.run_ticket(ticket)
    # Second round: 6 + 5 worker + 1 check = 12 > 11, never DONE.
    assert outcome2.ticket.status is TicketStatus.BUDGET_EXCEEDED
    usage = coordinator.budget_usage(ticket.id)
    assert usage is not None and usage.steps == 12


def test_h3_budget_accumulates_across_appeals(tmp_path: Path) -> None:
    coordinator, _ = make_coordinator(tmp_path)
    criteria = [
        AcceptanceCriterion(f"contains z{i}", contains=f"z{i}", id=f"c{i}")
        for i in range(3)
    ]
    criteria.append(AcceptanceCriterion("contains done", contains="done", id="ok"))
    # Initial: 1 worker + 4 checks = 5. Each flaky appeal: 3 reruns.
    ticket = rejected(coordinator, criteria, budget=Budget(max_steps=12))
    for criterion in criteria[:2]:
        dispute = coordinator.file_appeal(
            ticket,
            dispute_for(
                ticket, criterion, ClaimType.FLAKY, RequestedRemedy.RERUN_AND_QUARANTINE
            ),
        )
        coordinator.resolve_appeal(ticket, dispute)
        assert dispute.status is DisputeStatus.REJECTED
        assert ticket.status is TicketStatus.REJECTED
    dispute = coordinator.file_appeal(
        ticket,
        dispute_for(
            ticket, criteria[2], ClaimType.FLAKY, RequestedRemedy.RERUN_AND_QUARANTINE
        ),
    )
    assert coordinator.resolve_appeal(ticket, dispute) is None
    assert ticket.status is TicketStatus.BUDGET_EXCEEDED
    assert dispute.status is DisputeStatus.BUDGET_EXCEEDED


def test_h3_adjudicator_usage_charged(tmp_path: Path) -> None:
    coordinator, _ = make_coordinator(tmp_path)
    bad = AcceptanceCriterion("contains zzz", contains="zzz", id="bad")
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    ticket = rejected(coordinator, [bad, ok], budget=Budget(max_tokens=100))
    dispute = coordinator.file_appeal(ticket, dispute_for(ticket, bad))
    # Adjudicator reports token usage over the whole budget: the
    # remedy is not applied and the dispute closes budget_exceeded.
    assert coordinator.adjudicate_appeal(
        ticket, dispute,
        AppealDecision(
            outcome=AppealOutcome.UPHELD, adjudicator_id="adj", usage_tokens=101
        ),
    ) is None
    assert ticket.status is TicketStatus.BUDGET_EXCEEDED
    assert dispute.status is DisputeStatus.BUDGET_EXCEEDED
    assert [c.id for c in ticket.acceptance_criteria] == ["bad", "ok"]


def test_h3_adjudicator_usage_via_resolve_charged(tmp_path: Path) -> None:
    class CostlyAdjudicator:
        def adjudicate(self, ticket, dispute, review):  # type: ignore[no-untyped-def]
            return AppealDecision(
                outcome=AppealOutcome.REJECTED,
                adjudicator_id="adj",
                usage_steps=10,
                usage_tokens=5,
            )

    coordinator, _ = make_coordinator(tmp_path, adjudicator=CostlyAdjudicator())
    bad = AcceptanceCriterion("contains zzz", contains="zzz", id="bad")
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    ticket = rejected(coordinator, [bad, ok], budget=Budget(max_steps=50))
    dispute = coordinator.file_appeal(
        ticket,
        dispute_for(ticket, bad, ClaimType.AMBIGUOUS, RequestedRemedy.DROP_CRITERION),
    )
    coordinator.resolve_appeal(ticket, dispute)
    assert dispute.status is DisputeStatus.REJECTED
    usage = coordinator.budget_usage(ticket.id)
    # 1 worker + 2 checks + 10 adjudicator steps.
    assert usage is not None and usage.steps == 13 and usage.tokens == 5


def test_h3_self_reported_usage_trips_without_meter(tmp_path: Path) -> None:
    # Worker never meters itself (no budget_status) but reports
    # 100 steps against a 3-step budget: coordinator still trips.
    coordinator, _ = make_coordinator(tmp_path, worker=StubWorker(steps=100))
    outcome = coordinator.run_goal(
        goal="g",
        acceptance_criteria=[AcceptanceCriterion("done", contains="done", id="ok")],
        budget=Budget(max_steps=3),
    )
    assert outcome.ticket.status is TicketStatus.BUDGET_EXCEEDED
    assert outcome.report.verdicts == []
    # Same for self-reported tokens.
    coordinator2, _ = make_coordinator(
        tmp_path, worker=StubWorker(usage=Usage(prompt_tokens=500, completion_tokens=1))
    )
    outcome2 = coordinator2.run_goal(
        goal="g",
        acceptance_criteria=[AcceptanceCriterion("done", contains="done", id="ok")],
        budget=Budget(max_tokens=100),
    )
    assert outcome2.ticket.status is TicketStatus.BUDGET_EXCEEDED


def test_h3_verification_time_charged_to_account(tmp_path: Path) -> None:
    coordinator, _ = make_coordinator(tmp_path)
    slow = AcceptanceCriterion(
        "slow fail", check_type="command_exit",
        params={
            "command": py("import time,sys;time.sleep(0.3);sys.exit(1)"),
            "timeout_seconds": 5,
        },
        id="cmd",
    )
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    outcome = coordinator.run_goal(
        goal="g", acceptance_criteria=[slow, ok],
        budget=Budget(max_seconds=0.1, max_steps=100),
    )
    assert outcome.ticket.status is TicketStatus.BUDGET_EXCEEDED
    usage = coordinator.budget_usage(outcome.ticket.id)
    assert usage is not None and usage.elapsed_seconds > 0.1


# H5 -----------------------------------------------------------------------


def test_h5_invalid_decision_rejected_at_construction() -> None:
    with pytest.raises(AppealError):
        AppealDecision(outcome="upheld-ish", adjudicator_id="adj")  # type: ignore[arg-type]
    with pytest.raises(AppealError):
        AppealDecision(outcome=AppealOutcome.BUDGET_EXCEEDED, adjudicator_id="adj")
    with pytest.raises(AppealError):
        AppealDecision(outcome=AppealOutcome.UPHELD, adjudicator_id="  ")
    with pytest.raises(AppealError):
        AppealDecision(
            outcome=AppealOutcome.REJECTED, adjudicator_id="adj",
            revised_criterion=AcceptanceCriterion("x", contains="y", id="c"),
        )
    with pytest.raises(AppealError):
        AppealDecision(
            outcome=AppealOutcome.REJECTED, adjudicator_id="adj", usage_steps=-1
        )
    # A valid outcome string is coerced, not fallen through.
    decision = AppealDecision(outcome="rejected", adjudicator_id="adj")  # type: ignore[arg-type]
    assert decision.outcome is AppealOutcome.REJECTED


def test_h5_invalid_decision_no_partial_application(tmp_path: Path) -> None:
    coordinator, _ = make_coordinator(tmp_path)
    bad = AcceptanceCriterion("contains zzz", contains="zzz", id="bad")
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    ticket = rejected(coordinator, [bad, ok])
    dispute = coordinator.file_appeal(ticket, dispute_for(ticket, bad))
    decision = AppealDecision(outcome=AppealOutcome.UPHELD, adjudicator_id="adj")
    object.__setattr__(decision, "outcome", "bogus")  # bypass frozen construction
    with pytest.raises(AppealError):
        coordinator.adjudicate_appeal(ticket, dispute, decision)
    assert ticket.status is TicketStatus.APPEALED
    assert ticket.version == 1
    assert [c.id for c in ticket.acceptance_criteria] == ["bad", "ok"]
    assert dispute.status is DisputeStatus.OPEN
    assert dispute.adjudicator_id is None


def test_h5_malformed_params_machine_review_never_crashes(tmp_path: Path) -> None:
    coordinator, _ = make_coordinator(tmp_path)
    num = AcceptanceCriterion(
        "between", check_type="numeric_assert",
        params={"value": 1, "op": "between", "expected": ["x", 1]}, id="num",
    )
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    ticket = manually_rejected([num, ok])
    dispute = coordinator.file_appeal(ticket, dispute_for(ticket, num))
    assert coordinator.resolve_appeal(ticket, dispute) is None
    assert ticket.status is TicketStatus.APPEALED
    assert dispute.status is DisputeStatus.NEEDS_HUMAN
    review = machine_review(ticket, dispute, workspace_root=tmp_path)
    assert review.outcome is AppealOutcome.NEEDS_HUMAN


# M2 -----------------------------------------------------------------------


def test_m2_once_per_criterion_survives_new_coordinator(tmp_path: Path) -> None:
    coordinator, log = make_coordinator(tmp_path)
    bad = AcceptanceCriterion("contains zzz", contains="zzz", id="bad")
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    ticket = rejected(coordinator, [bad, ok], budget=Budget(max_steps=50))
    dispute = coordinator.file_appeal(ticket, dispute_for(ticket, bad))
    coordinator.adjudicate_appeal(
        ticket, dispute,
        AppealDecision(outcome=AppealOutcome.REJECTED, adjudicator_id="adj"),
    )
    assert ticket.status is TicketStatus.REJECTED
    coordinator2, _ = make_coordinator(tmp_path, log=log)
    with pytest.raises(AppealError, match="already appealed"):
        coordinator2.file_appeal(ticket, dispute_for(ticket, bad))
    # Ledger restored from the log as well (1 worker + 2 checks).
    usage = coordinator2.budget_usage(ticket.id)
    assert usage is not None and usage.steps == 3


def test_m2_in_flight_appeal_adopted_by_new_coordinator(tmp_path: Path) -> None:
    coordinator, log = make_coordinator(tmp_path)
    bad = AcceptanceCriterion("contains zzz", contains="zzz", id="bad")
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    ticket = rejected(coordinator, [bad, ok])
    dispute = coordinator.file_appeal(ticket, dispute_for(ticket, bad))
    coordinator2, _ = make_coordinator(tmp_path, log=log)
    coordinator2.adjudicate_appeal(
        ticket, dispute,
        AppealDecision(outcome=AppealOutcome.UPHELD, adjudicator_id="adj"),
    )
    assert ticket.status is TicketStatus.DONE
    assert dispute.status is DisputeStatus.UPHELD


def test_m2_quarantine_restored_from_log(tmp_path: Path) -> None:
    coordinator, log = make_coordinator(tmp_path)
    flaky = AcceptanceCriterion(
        "flaky once", check_type="command_exit",
        params={"command": py(
            "import pathlib,sys;p=pathlib.Path('ran');"
            "sys.exit(0 if p.exists() else (p.write_text('1'),1)[1])"
        )},
        id="flaky",
    )
    bad = AcceptanceCriterion("contains zzz", contains="zzz", id="bad")
    ticket = rejected(coordinator, [flaky, bad])
    coordinator2, _ = make_coordinator(tmp_path, log=log)
    with pytest.raises(AppealError, match="quarantined"):
        coordinator2.file_appeal(
            ticket,
            dispute_for(ticket, flaky, ClaimType.FLAKY, RequestedRemedy.RERUN_AND_QUARANTINE),
        )


# M3 -----------------------------------------------------------------------


def test_m3_quarantine_reproved_on_rework(tmp_path: Path) -> None:
    # Command: fail, pass (quarantined round 1), then fail forever.
    worker = StubWorker(outputs=["wrong", "done 411"])
    coordinator, _ = make_coordinator(tmp_path, worker=worker)
    cmd = AcceptanceCriterion(
        "cmd", check_type="command_exit",
        params={"command": py(
            "import pathlib,sys;p=pathlib.Path('n');"
            "n=int(p.read_text()) if p.exists() else 0;"
            "p.write_text(str(n+1));sys.exit(0 if n==1 else 1)"
        )},
        id="cmd",
    )
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    outcome = coordinator.run_goal(goal="g", acceptance_criteria=[cmd, ok], auto_rework=False)
    ticket = outcome.ticket
    assert ticket.status is TicketStatus.REJECTED
    assert [v.check_id for v in outcome.report.quarantined] == ["cmd"]
    ticket.transition(TicketStatus.READY)
    outcome2 = coordinator.run_ticket(ticket)
    # Deterministically failing now: quarantine lifted, true FAIL.
    assert outcome2.ticket.status is TicketStatus.REJECTED
    verdict = next(v for v in outcome2.report.verdicts if v.check_id == "cmd")
    assert verdict.status is CheckStatus.FAIL


def test_m3_still_inconsistent_stays_quarantined(tmp_path: Path) -> None:
    # Each round: fail then pass on rerun — inconsistent both
    # times, so the quarantine is re-proved and kept.
    worker = StubWorker(outputs=["wrong", "done 411"])
    coordinator, _ = make_coordinator(tmp_path, worker=worker)
    alternating = AcceptanceCriterion(
        "alternating", check_type="command_exit",
        params={"command": py(
            "import pathlib,sys;p=pathlib.Path('counter');"
            "n=int(p.read_text()) if p.exists() else 0;"
            "p.write_text(str(n+1));sys.exit(0 if n % 2 else 1)"
        )},
        id="alt",
        critical=False,
    )
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    outcome = coordinator.run_goal(
        goal="g", acceptance_criteria=[alternating, ok], auto_rework=False
    )
    ticket = outcome.ticket
    assert ticket.status is TicketStatus.REJECTED
    assert [v.check_id for v in outcome.report.quarantined] == ["alt"]
    ticket.transition(TicketStatus.READY)
    outcome2 = coordinator.run_ticket(ticket)
    assert outcome2.ticket.status is TicketStatus.CONDITIONAL_PASS
    assert [v.check_id for v in outcome2.report.quarantined] == ["alt"]


# M4 -----------------------------------------------------------------------


def test_m4_irrelevant_tolerance_is_not_contradiction(tmp_path: Path) -> None:
    coordinator, _ = make_coordinator(tmp_path)
    num = AcceptanceCriterion(
        "eq 999", check_type="numeric_assert",
        params={"value": 1, "op": "eq", "expected": 999, "tolerance": -1}, id="num",
    )
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    ticket = rejected(coordinator, [num, ok])
    dispute = coordinator.file_appeal(ticket, dispute_for(ticket, num))
    assert coordinator.resolve_appeal(ticket, dispute) is None
    assert dispute.status is DisputeStatus.NEEDS_HUMAN
    assert [c.id for c in ticket.acceptance_criteria] == ["num", "ok"]


def test_m4_machine_proves_defect_remedy_escalates(tmp_path: Path) -> None:
    coordinator, _ = make_coordinator(tmp_path)
    contradictory = AcceptanceCriterion(
        "between", check_type="numeric_assert",
        params={"value": 5, "op": "between", "expected": [10, 1]}, id="num",
    )
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    ticket = manually_rejected([contradictory, ok])
    dispute = coordinator.file_appeal(ticket, dispute_for(ticket, contradictory))
    # Machine proves the defect, but the filer's drop remedy is
    # not auto-applied without an adjudicator.
    assert coordinator.resolve_appeal(ticket, dispute) is None
    assert dispute.status is DisputeStatus.NEEDS_HUMAN
    assert [c.id for c in ticket.acceptance_criteria] == ["num", "ok"]
    coordinator.adjudicate_appeal(
        ticket, dispute,
        AppealDecision(outcome=AppealOutcome.UPHELD, adjudicator_id="adj"),
    )
    assert ticket.status is TicketStatus.DONE
    assert [c.id for c in ticket.acceptance_criteria] == ["ok"]


# M5 -----------------------------------------------------------------------


def test_m5_verdict_log_does_not_reveal_hidden_total(tmp_path: Path) -> None:
    coordinator, log = make_coordinator(tmp_path)
    pub = AcceptanceCriterion("contains done", contains="done", id="pub")
    hid1 = AcceptanceCriterion(
        "hidden one", contains="secret-a", id="hid1", visibility=Visibility.HIDDEN
    )
    hid2 = AcceptanceCriterion(
        "hidden two", contains="secret-b", id="hid2", visibility=Visibility.HIDDEN
    )
    outcome = coordinator.run_goal(goal="g", acceptance_criteria=[pub, hid1, hid2])
    verdict = [
        e.payload for e in log.events(outcome.ticket.id)
        if e.type is EventType.VERDICT_RECORDED
    ][-1]
    assert "evidence_hashes" not in verdict
    assert len(verdict["public_evidence_hashes"]) == 1
    assert verdict["quarantined"] == []
    assert verdict["quarantined_hidden_count"] == 0
    assert verdict["hidden_not_passed"] == 2
    blob = json.dumps([e.to_dict() for e in log.events()])
    assert "secret-a" not in blob and "secret-b" not in blob
    assert "hid1" not in blob and "hid2" not in blob


def test_m5_hidden_appeal_detail_and_reruns_sealed(tmp_path: Path) -> None:
    coordinator, log = make_coordinator(tmp_path)
    pub = AcceptanceCriterion("contains done", contains="done", id="pub")
    hid = AcceptanceCriterion(
        "hidden numeric", check_type="numeric_assert",
        params={"value": 3, "op": "between", "expected": [98765, 12345]},
        id="hid", visibility=Visibility.HIDDEN,
    )
    ticket = manually_rejected([pub, hid])
    dispute = coordinator.file_appeal(ticket, dispute_for(ticket, hid))
    coordinator.resolve_appeal(ticket, dispute)
    assert "98765" not in dispute.machine_review_detail
    assert "12345" not in dispute.machine_review_detail
    resolved = [
        e.payload for e in log.events(ticket.id)
        if e.type is EventType.APPEAL_RESOLVED
    ][-1]
    assert "rerun_statuses" not in resolved


def test_m5_checklist_hash_salted(tmp_path: Path) -> None:
    def bare() -> Ticket:
        return Ticket(
            title="t", background="b", scope="s", goal="g",
            acceptance_criteria=[
                AcceptanceCriterion(
                    "hidden", contains="x", id="h", visibility=Visibility.HIDDEN
                )
            ],
        )

    first, second = bare(), bare()
    # Identical checklists hash differently under per-ticket salts.
    assert checklist_hash(first) != checklist_hash(second)
    coordinator, log = make_coordinator(
        tmp_path, worker=StubWorker(outputs=["done x"])
    )
    outcome = coordinator.run_goal(
        goal="g",
        acceptance_criteria=[
            AcceptanceCriterion("contains done", contains="done", id="pub"),
            AcceptanceCriterion(
                "hidden", contains="x", id="h", visibility=Visibility.HIDDEN
            ),
        ],
    )
    assert outcome.ticket.status is TicketStatus.DONE
    blob = json.dumps([e.to_dict() for e in log.events()])
    assert outcome.ticket.checklist_salt not in blob
    audit = coordinator.unseal_audit(outcome.ticket)
    assert audit.checklist_salt == outcome.ticket.checklist_salt
    assert audit.checklist_hash == outcome.ticket.frozen_checklist_hash


# M7 -----------------------------------------------------------------------


def test_m7_needs_human_resolve_idempotent(tmp_path: Path) -> None:
    coordinator, log = make_coordinator(tmp_path)
    bad = AcceptanceCriterion("contains zzz", contains="zzz", id="bad")
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    ticket = rejected(coordinator, [bad, ok], budget=Budget(max_steps=50))
    dispute = coordinator.file_appeal(
        ticket,
        dispute_for(ticket, bad, ClaimType.AMBIGUOUS, RequestedRemedy.DROP_CRITERION),
    )
    assert coordinator.resolve_appeal(ticket, dispute) is None
    assert dispute.status is DisputeStatus.NEEDS_HUMAN
    usage_before = coordinator.budget_usage(ticket.id)
    events_before = len(log.events(ticket.id))
    assert coordinator.resolve_appeal(ticket, dispute) is None
    assert dispute.status is DisputeStatus.NEEDS_HUMAN
    assert coordinator.budget_usage(ticket.id) == usage_before
    assert len(log.events(ticket.id)) == events_before


# M1 -----------------------------------------------------------------------


def test_m1_verifier_identity_and_tautology_refused(tmp_path: Path) -> None:
    coordinator, _ = make_coordinator(tmp_path)
    bad = AcceptanceCriterion("contains zzz", contains="zzz", id="bad")
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    ticket = rejected(coordinator, [bad, ok])
    dispute = coordinator.file_appeal(
        ticket,
        dispute_for(ticket, bad, ClaimType.WRONG_ORACLE, RequestedRemedy.REVISE_EXPECTATION),
    )
    revised = AcceptanceCriterion("anything", contains="done", id="bad")
    with pytest.raises(AppealError, match="verifier"):
        coordinator.adjudicate_appeal(
            ticket, dispute,
            AppealDecision(
                outcome=AppealOutcome.UPHELD,
                adjudicator_id="rule-based-verifier",
                revised_criterion=revised,
            ),
        )
    with pytest.raises(AppealError, match="reserved"):
        coordinator.adjudicate_appeal(
            ticket, dispute,
            AppealDecision(
                outcome=AppealOutcome.UPHELD,
                adjudicator_id="machine_review",
                revised_criterion=revised,
            ),
        )
    # contains="" is refused at criterion construction now, so
    # only the file_exists tautology can reach adjudication.
    for tautology in (
        AcceptanceCriterion(
            "exists", check_type="file_exists", params={"path": "."}, id="bad"
        ),
    ):
        with pytest.raises(AppealError, match="tautological"):
            coordinator.adjudicate_appeal(
                ticket, dispute,
                AppealDecision(
                    outcome=AppealOutcome.UPHELD,
                    adjudicator_id="adj",
                    revised_criterion=tautology,
                ),
            )
    assert ticket.status is TicketStatus.APPEALED
    assert dispute.status is DisputeStatus.OPEN


def test_m1_passing_criterion_cannot_be_appealed(tmp_path: Path) -> None:
    coordinator, _ = make_coordinator(tmp_path)
    bad = AcceptanceCriterion("contains zzz", contains="zzz", id="bad")
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    ticket = rejected(coordinator, [bad, ok])
    with pytest.raises(AppealError, match="already passed"):
        coordinator.file_appeal(ticket, dispute_for(ticket, ok))
    assert ticket.status is TicketStatus.REJECTED
