"""Regression tests for the re-verification residual batch.

Pins: whole-workspace appeal fingerprint (High-1), group-A worker
metering floor aligned with B/D (High-2), crash paths that never
stick in APPEALED/VERIFYING (Mid-1), rework cap and
declared-failure verification accounting, starter permission-bit
tampering (Mid-3), and checklist-salt length refusal (Mid-2).
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evals.baselines import AgentOutcome, run_group_b  # noqa: E402
from mikewall.core.appeal import (  # noqa: E402
    AcceptanceDispute,
    AppealDecision,
    AppealError,
    AppealOutcome,
    ClaimType,
    DisputeStatus,
    MachineReviewError,
    RequestedRemedy,
)
from mikewall.core.budget import Budget  # noqa: E402
from mikewall.core.checks import CheckStatus  # noqa: E402
from mikewall.core.coordinator import SimpleCoordinator  # noqa: E402
from mikewall.core.events import EventLog, EventType, checklist_hash  # noqa: E402
from mikewall.core.llm import Usage  # noqa: E402
from mikewall.core.ticket import (  # noqa: E402
    AcceptanceCriterion,
    Ticket,
    TicketResult,
    TicketStatus,
)
from mikewall.core.verifier import RuleBasedVerifier, VerificationError  # noqa: E402
from mikewall.core.worker import WorkerRun  # noqa: E402


class StubWorker:
    def __init__(
        self,
        output: str = "done 411",
        steps: object = 1,
        usage: Usage | None = None,
        succeeded: bool = True,
    ) -> None:
        self.output = output
        self.steps = steps
        self.usage = usage if usage is not None else Usage()
        self.succeeded = succeeded
        self.calls = 0

    def run(self, ticket: Ticket) -> WorkerRun:
        self.calls += 1
        ticket.transition(TicketStatus.RUNNING)
        result = TicketResult(
            output=self.output,
            steps=self.steps,  # type: ignore[arg-type]
            succeeded=self.succeeded,
            error=None if self.succeeded else "gave up",
        )
        ticket.result = result
        ticket.transition(TicketStatus.SUBMITTED)
        return WorkerRun(result=result, usage=self.usage)


def make_coordinator(
    tmp_path: Path, **kwargs: object
) -> tuple[SimpleCoordinator, EventLog]:
    log = EventLog()
    coordinator = SimpleCoordinator(
        worker=kwargs.pop("worker", StubWorker()),  # type: ignore[arg-type]
        verifier=kwargs.pop(  # type: ignore[arg-type]
            "verifier", RuleBasedVerifier(workspace_root=tmp_path)
        ),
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


def py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def rejected_ticket(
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


# High-1: whole-workspace appeal fingerprint -------------------------------


def test_high1_unnamed_data_file_change_blocks_flaky_proof(tmp_path: Path) -> None:
    # The command check names no path param; it reads
    # output/data.txt itself. Editing that unnamed file during
    # the appeal must be detected and must not let rerun
    # inconsistency "prove" the check flaky.
    (tmp_path / "output").mkdir()
    (tmp_path / "output" / "data.txt").write_text("bad", encoding="utf-8")
    cmd = AcceptanceCriterion(
        "data is good",
        check_type="command_exit",
        params={
            "command": py(
                "import pathlib,sys;"
                "sys.exit(0 if pathlib.Path('output/data.txt').read_text()=='good' else 1)"
            )
        },
        id="cmd",
    )
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    coordinator, _ = make_coordinator(tmp_path)
    ticket = rejected_ticket(coordinator, [cmd, ok])
    dispute = coordinator.file_appeal(
        ticket,
        dispute_for(ticket, cmd, ClaimType.FLAKY, RequestedRemedy.RERUN_AND_QUARANTINE),
    )
    (tmp_path / "output" / "data.txt").write_text("good", encoding="utf-8")
    assert coordinator.resolve_appeal(ticket, dispute) is None
    assert dispute.workspace_changed_during_appeal is True
    assert dispute.status is DisputeStatus.NEEDS_HUMAN  # escalated, not quarantined
    assert ticket.status is TicketStatus.APPEALED


def test_high1_nested_change_marked_on_rejudgement(tmp_path: Path) -> None:
    nested = tmp_path / "deep" / "deeper"
    nested.mkdir(parents=True)
    (nested / "note.txt").write_text("before", encoding="utf-8")
    bad = AcceptanceCriterion("contains zzz", contains="zzz", id="bad")
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    coordinator, log = make_coordinator(tmp_path)
    ticket = rejected_ticket(coordinator, [bad, ok])
    dispute = coordinator.file_appeal(ticket, dispute_for(ticket, bad))
    (nested / "note.txt").write_text("after", encoding="utf-8")
    os.chmod(nested / "note.txt", 0o600)
    report = coordinator.adjudicate_appeal(
        ticket,
        dispute,
        AppealDecision(
            outcome=AppealOutcome.UPHELD,
            adjudicator_id="adj",
            usage_steps=0,
            usage_tokens=0,
            usage_elapsed_seconds=0.0,
        ),
    )
    assert report is not None and ticket.status is TicketStatus.DONE
    assert dispute.workspace_changed_during_appeal is True
    verdict = [
        e.payload for e in log.events(ticket.id) if e.type is EventType.VERDICT_RECORDED
    ][-1]
    assert verdict["rejudged_after_appeal"] is True
    assert verdict["workspace_changed_during_appeal"] is True


def test_high1_rerun_side_effects_and_caches_do_not_false_positive(
    tmp_path: Path,
) -> None:
    # The check appends to runs.log on every execution (a rerun
    # side effect) and consistently fails. A normal appeal with
    # no appellant edit must not be flagged as changed, and
    # regenerable cache dirs are excluded from the fingerprint.
    cmd = AcceptanceCriterion(
        "always fails, logs each run",
        check_type="command_exit",
        params={
            "command": py(
                "import pathlib,sys;"
                "pathlib.Path('runs.log').open('a').write('x');sys.exit(1)"
            )
        },
        id="cmd",
    )
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    coordinator, _ = make_coordinator(tmp_path)
    ticket = rejected_ticket(coordinator, [cmd, ok])
    dispute = coordinator.file_appeal(
        ticket,
        dispute_for(ticket, cmd, ClaimType.FLAKY, RequestedRemedy.RERUN_AND_QUARANTINE),
    )
    cache = tmp_path / "__pycache__"
    cache.mkdir()
    (cache / "mod.cpython-312.pyc").write_bytes(b"bytecode")
    coordinator.resolve_appeal(ticket, dispute)
    assert dispute.status is DisputeStatus.REJECTED  # consistent fail, claim disproven
    assert dispute.workspace_changed_during_appeal is False
    assert ticket.status is TicketStatus.REJECTED


# High-2: worker metering floor aligned with B/D ---------------------------


@pytest.mark.parametrize("steps", [0, -3, 1.5, True, "2"])
def test_high2_invalid_worker_steps_charge_floor_and_flag(
    tmp_path: Path, steps: object
) -> None:
    coordinator, log = make_coordinator(tmp_path, worker=StubWorker(steps=steps))
    outcome = coordinator.run_goal(
        goal="g",
        acceptance_criteria=[AcceptanceCriterion("done", contains="done", id="ok")],
        budget=Budget(max_steps=2),
    )
    assert outcome.ticket.status is TicketStatus.DONE
    usage = coordinator.budget_usage(outcome.ticket.id)
    # 1-step invocation floor + 1 check execution.
    assert usage is not None and usage.steps == 2
    assert usage.metering_estimated is True
    assert outcome.metering_estimated is True
    submitted = [
        e.payload for e in log.events(outcome.ticket.id)
        if e.type is EventType.WORKER_SUBMITTED
    ][0]
    assert submitted["usage"]["steps"] == 1
    assert submitted["metering_estimated"] is True
    assert submitted["budget_usage"]["metering_estimated"] is True


def test_high2_invalid_worker_tokens_charge_zero_and_flag(tmp_path: Path) -> None:
    coordinator, _ = make_coordinator(
        tmp_path,
        worker=StubWorker(usage=Usage(prompt_tokens=-5, completion_tokens=7)),
    )
    outcome = coordinator.run_goal(
        goal="g",
        acceptance_criteria=[AcceptanceCriterion("done", contains="done", id="ok")],
        budget=Budget(max_steps=10, max_tokens=100),
    )
    usage = coordinator.budget_usage(outcome.ticket.id)
    assert usage is not None and usage.tokens == 7  # invalid part charges 0
    assert usage.metering_estimated is True
    assert outcome.metering_estimated is True


def test_high2_steps_zero_same_floor_as_group_b(tmp_path: Path) -> None:
    # Group B salvage: steps=0 charges the 1-step floor, flagged
    # estimated, and does not deliver. Group A charges the same
    # 1-step floor for the invocation (plus its check execution)
    # and flags estimated identically.
    task_dir = tmp_path / "evals" / "tasks" / "T01"
    (task_dir / "starter").mkdir(parents=True)
    (task_dir / "task.md").write_text("# T01\n", encoding="utf-8")
    (task_dir / "public_checks.json").write_text(
        json.dumps(
            {
                "ticket_id": "T01",
                "checks": [
                    {
                        "id": "p1",
                        "type": "file_exists",
                        "visibility": "public",
                        "description": "output/x exists",
                        "params": {"path": "output/x"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    result_b = run_group_b(
        "T01",
        lambda request: AgentOutcome(delivered=True, steps=0, tokens=0),
        evals_root=tmp_path / "evals",
        workspace_root=tmp_path / "ws-b",
        budget=Budget(max_steps=10),
    )
    assert not result_b.delivered
    assert result_b.steps == 1  # invocation floor, no check round ran
    assert result_b.metering_estimated is True

    coordinator, _ = make_coordinator(tmp_path, worker=StubWorker(steps=0))
    outcome = coordinator.run_goal(
        goal="g",
        acceptance_criteria=[AcceptanceCriterion("done", contains="done", id="ok")],
        budget=Budget(max_steps=10),
    )
    usage = coordinator.budget_usage(outcome.ticket.id)
    assert usage is not None
    assert usage.steps - 1 == result_b.steps  # same floor; +1 is the check
    assert usage.metering_estimated is result_b.metering_estimated is True


def test_high2_worker_crash_charges_floor_and_flag(tmp_path: Path) -> None:
    class CrashingWorker:
        def run(self, ticket: Ticket) -> WorkerRun:
            ticket.transition(TicketStatus.RUNNING)
            raise RuntimeError("provider down")

    coordinator, log = make_coordinator(tmp_path, worker=CrashingWorker())
    ticket = coordinator.plan(
        goal="g",
        acceptance_criteria=[AcceptanceCriterion("done", contains="done", id="ok")],
        budget=Budget(max_steps=10),
    )
    with pytest.raises(RuntimeError, match="provider down"):
        coordinator.run_ticket(ticket)
    assert ticket.status is TicketStatus.CANCELLED
    usage = coordinator.budget_usage(ticket.id)
    assert usage is not None and usage.steps == 1
    assert usage.metering_estimated is True
    failed = [
        e.payload for e in log.events(ticket.id) if e.type is EventType.RUN_FAILED
    ][0]
    assert failed["charged_steps"] == 1
    assert failed["metering_estimated"] is True


def test_high2_adjudicator_without_usage_flagged_not_invented(
    tmp_path: Path,
) -> None:
    class SilentAdjudicator:
        def adjudicate(self, ticket, dispute, review):  # type: ignore[no-untyped-def]
            return AppealDecision(outcome=AppealOutcome.REJECTED, adjudicator_id="adj")

    coordinator, log = make_coordinator(tmp_path, adjudicator=SilentAdjudicator())
    bad = AcceptanceCriterion("contains zzz", contains="zzz", id="bad")
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    ticket = rejected_ticket(
        coordinator, [bad, ok], budget=Budget(max_steps=50, max_tokens=50)
    )
    before = coordinator.budget_usage(ticket.id)
    dispute = coordinator.file_appeal(
        ticket,
        dispute_for(ticket, bad, ClaimType.AMBIGUOUS, RequestedRemedy.DROP_CRITERION),
    )
    coordinator.resolve_appeal(ticket, dispute)
    assert dispute.status is DisputeStatus.REJECTED
    assert dispute.metering_estimated is True
    after = coordinator.budget_usage(ticket.id)
    assert before is not None and after is not None
    # No invented steps/tokens; only measured elapsed was charged.
    assert after.steps == before.steps and after.tokens == before.tokens
    assert after.metering_estimated is True
    resolved = [
        e.payload for e in log.events(ticket.id)
        if e.type is EventType.APPEAL_RESOLVED
    ][-1]
    assert resolved["metering_estimated"] is True


def test_high2_adjudicator_explicit_zero_usage_not_estimated(
    tmp_path: Path,
) -> None:
    coordinator, _ = make_coordinator(tmp_path)
    bad = AcceptanceCriterion("contains zzz", contains="zzz", id="bad")
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    ticket = rejected_ticket(coordinator, [bad, ok], budget=Budget(max_steps=50))
    dispute = coordinator.file_appeal(ticket, dispute_for(ticket, bad))
    coordinator.adjudicate_appeal(
        ticket,
        dispute,
        AppealDecision(
            outcome=AppealOutcome.REJECTED,
            adjudicator_id="adj",
            usage_steps=0,
            usage_tokens=0,
            usage_elapsed_seconds=0.0,
        ),
    )
    assert dispute.metering_estimated is False
    usage = coordinator.budget_usage(ticket.id)
    assert usage is not None and usage.metering_estimated is False


# Mid-1: crash paths recover, never stick ----------------------------------


def test_mid1_verifier_crash_first_judgement_recovers(tmp_path: Path) -> None:
    class CrashingVerifier:
        workspace_root = tmp_path

        def verify(self, ticket: Ticket):  # type: ignore[no-untyped-def]
            raise VerificationError("boom", check_executions=2)

    coordinator, log = make_coordinator(tmp_path, verifier=CrashingVerifier())
    ticket = coordinator.plan(
        goal="g",
        acceptance_criteria=[AcceptanceCriterion("done", contains="done", id="ok")],
        budget=Budget(max_steps=50),
    )
    with pytest.raises(VerificationError):
        coordinator.run_ticket(ticket)
    assert ticket.status is TicketStatus.REJECTED  # not stuck VERIFYING
    usage = coordinator.budget_usage(ticket.id)
    # 1 worker step + 2 check executions completed before the crash.
    assert usage is not None and usage.steps == 3
    failed = [
        e.payload for e in log.events(ticket.id) if e.type is EventType.RUN_FAILED
    ][0]
    assert failed["phase"] == "verification"
    assert failed["charged_steps"] == 2
    # Recoverable: rework with a working verifier completes.
    coordinator.verifier = RuleBasedVerifier(workspace_root=tmp_path)
    ticket.transition(TicketStatus.READY)
    outcome = coordinator.run_ticket(ticket)
    assert outcome.ticket.status is TicketStatus.DONE


def test_mid1_rejudge_crash_recovers_dispute_stays_decided(tmp_path: Path) -> None:
    bad = AcceptanceCriterion("contains zzz", contains="zzz", id="bad")
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    coordinator, log = make_coordinator(tmp_path)
    ticket = rejected_ticket(coordinator, [bad, ok], budget=Budget(max_steps=50))
    dispute = coordinator.file_appeal(ticket, dispute_for(ticket, bad))

    class CrashingVerifier:
        workspace_root = tmp_path

        def verify(self, ticket: Ticket):  # type: ignore[no-untyped-def]
            raise VerificationError("rejudge boom", check_executions=1)

    coordinator.verifier = CrashingVerifier()  # type: ignore[assignment]
    with pytest.raises(VerificationError):
        coordinator.adjudicate_appeal(
            ticket,
            dispute,
            AppealDecision(
                outcome=AppealOutcome.UPHELD,
                adjudicator_id="adj",
                usage_steps=0,
                usage_tokens=0,
                usage_elapsed_seconds=0.0,
            ),
        )
    assert ticket.status is TicketStatus.REJECTED  # not stuck APPEALED
    assert dispute.status is DisputeStatus.UPHELD  # decision was applied
    assert ticket.version == 2
    usage = coordinator.budget_usage(ticket.id)
    # 1 worker + 2 checks (first judgement) + 1 partial rejudge check.
    assert usage is not None and usage.steps == 4
    failed = [
        e.payload for e in log.events(ticket.id) if e.type is EventType.RUN_FAILED
    ][0]
    assert failed["phase"] == "rejudgement"
    assert failed["dispute_id"] == dispute.id


def test_mid1_machine_review_crash_closes_dispute_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mikewall.core.appeal as appeal_module

    calls = {"n": 0}

    def flaky_run_check(*args: object, **kwargs: object) -> SimpleNamespace:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("rerun exploded")
        return SimpleNamespace(status=CheckStatus.FAIL)

    bad = AcceptanceCriterion("contains zzz", contains="zzz", id="bad")
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    coordinator, log = make_coordinator(tmp_path)
    ticket = rejected_ticket(coordinator, [bad, ok], budget=Budget(max_steps=50))
    dispute = coordinator.file_appeal(
        ticket,
        dispute_for(ticket, bad, ClaimType.FLAKY, RequestedRemedy.RERUN_AND_QUARANTINE),
    )
    monkeypatch.setattr(appeal_module, "run_check", flaky_run_check)
    with pytest.raises(MachineReviewError):
        coordinator.resolve_appeal(ticket, dispute)
    assert ticket.status is TicketStatus.REJECTED  # not stuck APPEALED
    assert dispute.status is DisputeStatus.ERROR  # never decided, not "rejected"
    usage = coordinator.budget_usage(ticket.id)
    # 1 worker + 2 checks + 1 rerun completed before the crash.
    assert usage is not None and usage.steps == 4
    types = [e.type for e in log.events(ticket.id)]
    assert EventType.RUN_FAILED in types
    resolved = [
        e.payload for e in log.events(ticket.id)
        if e.type is EventType.APPEAL_RESOLVED
    ][-1]
    assert resolved["outcome"] == "error"


def test_mid1_adjudicator_crash_charges_elapsed_and_recovers(
    tmp_path: Path,
) -> None:
    class CrashingAdjudicator:
        def adjudicate(self, ticket, dispute, review):  # type: ignore[no-untyped-def]
            time.sleep(0.05)
            raise RuntimeError("adjudicator down")

    coordinator, log = make_coordinator(tmp_path, adjudicator=CrashingAdjudicator())
    bad = AcceptanceCriterion("contains zzz", contains="zzz", id="bad")
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    ticket = rejected_ticket(
        coordinator, [bad, ok], budget=Budget(max_steps=50, max_seconds=60)
    )
    before = coordinator.budget_usage(ticket.id)
    dispute = coordinator.file_appeal(
        ticket,
        dispute_for(ticket, bad, ClaimType.AMBIGUOUS, RequestedRemedy.DROP_CRITERION),
    )
    with pytest.raises(RuntimeError, match="adjudicator down"):
        coordinator.resolve_appeal(ticket, dispute)
    assert ticket.status is TicketStatus.REJECTED
    assert dispute.status is DisputeStatus.ERROR
    assert dispute.metering_estimated is True
    after = coordinator.budget_usage(ticket.id)
    assert before is not None and after is not None
    assert after.elapsed_seconds >= before.elapsed_seconds + 0.05
    assert after.metering_estimated is True
    failed = [
        e.payload for e in log.events(ticket.id) if e.type is EventType.RUN_FAILED
    ][0]
    assert failed["phase"] == "adjudication"


# Accounting alignment: rework cap + declared failure ----------------------


def test_rework_cap_default_two_rounds_then_refused(tmp_path: Path) -> None:
    worker = StubWorker(output="wrong")
    coordinator, log = make_coordinator(tmp_path, worker=worker)
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    outcome = coordinator.run_goal(goal="g", acceptance_criteria=[ok], auto_rework=False)
    ticket = outcome.ticket
    for _ in range(2):  # two rework rounds: 1+2 attempts total
        assert ticket.status is TicketStatus.REJECTED
        ticket.transition(TicketStatus.READY)
        outcome = coordinator.run_ticket(ticket)
    assert ticket.status is TicketStatus.REJECTED
    assert worker.calls == 3
    ticket.transition(TicketStatus.READY)
    outcome = coordinator.run_ticket(ticket)
    assert worker.calls == 3  # beyond the cap: worker never runs
    assert ticket.status is TicketStatus.CANCELLED
    assert outcome.failure_reason is not None
    assert "rework_limit_exceeded" in outcome.failure_reason
    assert not outcome.passed
    refused = [
        e.payload for e in log.events(ticket.id) if e.type is EventType.RUN_FAILED
    ][-1]
    assert refused["reason"] == "rework_limit_exceeded"


def test_rework_cap_configurable_and_validated(tmp_path: Path) -> None:
    worker = StubWorker(output="wrong")
    coordinator, _ = make_coordinator(tmp_path, worker=worker, max_rework_rounds=0)
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    ticket = coordinator.run_goal(goal="g", acceptance_criteria=[ok]).ticket
    ticket.transition(TicketStatus.READY)
    outcome = coordinator.run_ticket(ticket)
    assert worker.calls == 1
    assert ticket.status is TicketStatus.CANCELLED
    assert outcome.failure_reason is not None
    with pytest.raises(AppealError):
        make_coordinator(tmp_path, max_rework_rounds=-1)


def test_declared_failure_still_verified_and_charged(tmp_path: Path) -> None:
    # Aligned with group B: the delivery declaration is ignored,
    # checks run and are charged, and the checks decide.
    coordinator, _ = make_coordinator(
        tmp_path, worker=StubWorker(output="done", succeeded=False)
    )
    outcome = coordinator.run_goal(
        goal="g",
        acceptance_criteria=[AcceptanceCriterion("done", contains="done", id="ok")],
        budget=Budget(max_steps=10),
    )
    assert outcome.ticket.status is TicketStatus.DONE
    usage = coordinator.budget_usage(outcome.ticket.id)
    assert usage is not None and usage.steps == 2  # worker + check execution
    assert "worker failed" in outcome.report.verdicts[0].evidence


def test_no_result_still_runs_file_checks(tmp_path: Path) -> None:
    (tmp_path / "out.txt").write_text("hi", encoding="utf-8")
    ticket = Ticket(
        title="t",
        background="b",
        scope="s",
        goal="g",
        acceptance_criteria=[
            AcceptanceCriterion(
                "out exists",
                check_type="file_exists",
                params={"path": "out.txt"},
                id="f",
            )
        ],
    )
    ticket.result = None
    report = RuleBasedVerifier(workspace_root=tmp_path).verify(ticket)
    assert report.passed
    assert report.check_executions == 1
    assert "no submitted result" in report.verdicts[0].evidence


# Mid-3 / Mid-2 ------------------------------------------------------------


def test_mid3_starter_chmod_is_tampering(tmp_path: Path) -> None:
    task_dir = tmp_path / "evals" / "tasks" / "T01"
    (task_dir / "starter").mkdir(parents=True)
    (task_dir / "task.md").write_text("# T01\n", encoding="utf-8")
    (task_dir / "starter" / "input.txt").write_text("seed\n", encoding="utf-8")
    (task_dir / "public_checks.json").write_text(
        json.dumps(
            {
                "ticket_id": "T01",
                "checks": [
                    {
                        "id": "p1",
                        "type": "file_exists",
                        "visibility": "public",
                        "description": "output/x exists",
                        "params": {"path": "output/x"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    def agent(request):  # type: ignore[no-untyped-def]
        os.chmod(request.workspace / "starter" / "input.txt", 0o777)
        return AgentOutcome(delivered=True, steps=1, files={"output/x": "hi"})

    result = run_group_b(
        "T01",
        agent,
        evals_root=tmp_path / "evals",
        workspace_root=tmp_path / "ws",
        budget=Budget(max_steps=10),
    )
    assert not result.delivered
    assert (result.failure_reason or "").startswith("starter_tampered")


@pytest.mark.parametrize("salt", ["", "short", "0123456789abcde"])
def test_mid2_short_checklist_salt_refused(salt: str) -> None:
    with pytest.raises(ValueError, match="checklist_salt"):
        Ticket(
            title="t",
            background="b",
            scope="s",
            goal="g",
            acceptance_criteria=[AcceptanceCriterion("done", contains="done")],
            checklist_salt=salt,
        )


def test_mid2_minimum_salt_accepted_and_mutation_fails_closed() -> None:
    ticket = Ticket(
        title="t",
        background="b",
        scope="s",
        goal="g",
        acceptance_criteria=[AcceptanceCriterion("done", contains="done")],
        checklist_salt="0123456789abcdef",
    )
    assert checklist_hash(ticket)
    ticket.checklist_salt = ""
    with pytest.raises(ValueError, match="checklist_salt"):
        checklist_hash(ticket)


def test_rework_cap_and_metering_survive_coordinator_restart(
    tmp_path: Path,
) -> None:
    worker = StubWorker(output="wrong", steps=0)
    coordinator, log = make_coordinator(tmp_path, worker=worker)
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    ticket = coordinator.run_goal(
        goal="g", acceptance_criteria=[ok], budget=Budget(max_steps=50),
        auto_rework=False,
    ).ticket
    for _ in range(2):
        ticket.transition(TicketStatus.READY)
        coordinator.run_ticket(ticket)
    assert worker.calls == 3
    # A fresh coordinator sharing the log rebuilds both the round
    # count and the estimated-metering flag.
    coordinator2 = SimpleCoordinator(
        worker=worker,
        verifier=RuleBasedVerifier(workspace_root=tmp_path),
        event_log=log,
    )
    ticket.transition(TicketStatus.READY)
    outcome = coordinator2.run_ticket(ticket)
    assert worker.calls == 3
    assert ticket.status is TicketStatus.CANCELLED
    assert outcome.metering_estimated is True
    usage = coordinator2.budget_usage(ticket.id)
    assert usage is not None and usage.metering_estimated is True


# Final-verify residual 1: cache directories cannot hide data files ------


def _reads_good(rel: str) -> AcceptanceCriterion:
    return AcceptanceCriterion(
        "data is good",
        check_type="command_exit",
        params={
            "command": py(
                "import pathlib,sys;"
                f"sys.exit(0 if pathlib.Path({rel!r}).read_text()=='good' else 1)"
            )
        },
        id="cmd",
    )


def _always_fails() -> AcceptanceCriterion:
    return AcceptanceCriterion(
        "always fails",
        check_type="command_exit",
        params={"command": py("import sys;sys.exit(1)")},
        id="cmd",
    )


def _file_flaky(
    coordinator: SimpleCoordinator, ticket: Ticket, criterion: AcceptanceCriterion
) -> AcceptanceDispute:
    return coordinator.file_appeal(
        ticket,
        dispute_for(ticket, criterion, ClaimType.FLAKY, RequestedRemedy.RERUN_AND_QUARANTINE),
    )


@pytest.mark.parametrize(
    "cache_dir", ["__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"]
)
def test_residual1_data_file_hidden_in_cache_dir_detected(
    tmp_path: Path, cache_dir: str
) -> None:
    # A data file that matches no regenerable pattern is
    # fingerprinted even inside a cache directory: editing it
    # during the appeal must block the machine flaky proof.
    hidden = tmp_path / "output" / cache_dir
    hidden.mkdir(parents=True)
    (hidden / "data.txt").write_text("bad", encoding="utf-8")
    cmd = _reads_good(f"output/{cache_dir}/data.txt")
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    coordinator, _ = make_coordinator(tmp_path)
    ticket = rejected_ticket(coordinator, [cmd, ok], budget=Budget(max_steps=50))
    dispute = _file_flaky(coordinator, ticket, cmd)
    (hidden / "data.txt").write_text("good", encoding="utf-8")
    assert coordinator.resolve_appeal(ticket, dispute) is None
    assert dispute.workspace_changed_during_appeal is True
    assert dispute.status is DisputeStatus.NEEDS_HUMAN
    assert ticket.status is TicketStatus.APPEALED


def test_residual1_cache_regeneration_does_not_false_positive(
    tmp_path: Path,
) -> None:
    # Known regenerable files in all four cache directories may
    # be created and rewritten between filing and machine review
    # (check executions do exactly that) without flagging the
    # delivery as changed.
    pycache = tmp_path / "__pycache__"
    pycache.mkdir()
    (pycache / "mod.cpython-312.pyc").write_bytes(b"old bytecode")
    pytest_cache = tmp_path / ".pytest_cache" / "v" / "cache"
    pytest_cache.mkdir(parents=True)
    (pytest_cache / "nodeids").write_text("[]", encoding="utf-8")
    cmd = _always_fails()
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    coordinator, _ = make_coordinator(tmp_path)
    ticket = rejected_ticket(coordinator, [cmd, ok], budget=Budget(max_steps=50))
    dispute = _file_flaky(coordinator, ticket, cmd)
    # Regenerate: rewrite existing cache files, create the rest.
    (pycache / "mod.cpython-312.pyc").write_bytes(b"new bytecode, longer")
    (pycache / "other.pyo").write_bytes(b"bytecode")
    (pytest_cache / "nodeids").write_text('["test_x"]', encoding="utf-8")
    (pytest_cache / "lastfailed").write_text("{}", encoding="utf-8")
    for name in ("CACHEDIR.TAG", ".gitignore", "README.md"):
        (tmp_path / ".pytest_cache" / name).write_text("cache", encoding="utf-8")
    mypy_pkg = tmp_path / ".mypy_cache" / "3.12" / "pkg"
    mypy_pkg.mkdir(parents=True)
    (tmp_path / ".mypy_cache" / ".gitignore").write_text("*", encoding="utf-8")
    (mypy_pkg / "mod.data.json").write_text("{}", encoding="utf-8")
    (mypy_pkg / "mod.meta.json").write_text("{}", encoding="utf-8")
    ruff_version = tmp_path / ".ruff_cache" / "0.17.7"
    ruff_version.mkdir(parents=True)
    (tmp_path / ".ruff_cache" / "CACHEDIR.TAG").write_text("tag", encoding="utf-8")
    (tmp_path / ".ruff_cache" / ".gitignore").write_text("*", encoding="utf-8")
    (ruff_version / "17579265985463960388").write_bytes(b"cache entry")
    coordinator.resolve_appeal(ticket, dispute)
    assert dispute.status is DisputeStatus.REJECTED  # consistent fail
    assert dispute.workspace_changed_during_appeal is False
    assert ticket.status is TicketStatus.REJECTED


def test_residual1_nested_cache_file_permission_change_detected(
    tmp_path: Path,
) -> None:
    # Non-pattern files nested below a cache directory are
    # fingerprinted with their permission bits, not just content.
    nested = tmp_path / "__pycache__" / "sub"
    nested.mkdir(parents=True)
    (nested / "data.txt").write_text("bad", encoding="utf-8")
    cmd = _always_fails()
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    coordinator, _ = make_coordinator(tmp_path)
    ticket = rejected_ticket(coordinator, [cmd, ok], budget=Budget(max_steps=50))
    dispute = _file_flaky(coordinator, ticket, cmd)
    os.chmod(nested / "data.txt", 0o777)
    coordinator.resolve_appeal(ticket, dispute)
    assert dispute.workspace_changed_during_appeal is True
    assert dispute.status is DisputeStatus.NEEDS_HUMAN
    assert ticket.status is TicketStatus.APPEALED


# Final-verify residual 2: symlink target content is fingerprinted ------


def test_residual2_file_symlink_external_target_change_detected(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    external = tmp_path / "ext.txt"
    external.write_text("bad", encoding="utf-8")
    (workspace / "link.txt").symlink_to(external)
    cmd = _reads_good("link.txt")
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    coordinator, _ = make_coordinator(workspace)
    ticket = rejected_ticket(coordinator, [cmd, ok], budget=Budget(max_steps=50))
    dispute = _file_flaky(coordinator, ticket, cmd)
    external.write_text("good", encoding="utf-8")  # link itself untouched
    assert coordinator.resolve_appeal(ticket, dispute) is None
    assert dispute.workspace_changed_during_appeal is True
    assert dispute.status is DisputeStatus.NEEDS_HUMAN
    assert ticket.status is TicketStatus.APPEALED


def test_residual2_dir_symlink_external_target_change_detected(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    external = tmp_path / "extdir"
    external.mkdir()
    (external / "data.txt").write_text("bad", encoding="utf-8")
    (workspace / "linkdir").symlink_to(external, target_is_directory=True)
    cmd = _reads_good("linkdir/data.txt")
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    coordinator, _ = make_coordinator(workspace)
    ticket = rejected_ticket(coordinator, [cmd, ok], budget=Budget(max_steps=50))
    dispute = _file_flaky(coordinator, ticket, cmd)
    (external / "data.txt").write_text("good", encoding="utf-8")
    assert coordinator.resolve_appeal(ticket, dispute) is None
    assert dispute.workspace_changed_during_appeal is True
    assert dispute.status is DisputeStatus.NEEDS_HUMAN
    assert ticket.status is TicketStatus.APPEALED


def test_residual2_unchanged_symlinks_do_not_false_positive(
    tmp_path: Path,
) -> None:
    # Legitimate file and directory links to external targets,
    # left alone during the appeal, prove nothing changed.
    workspace = tmp_path / "ws"
    workspace.mkdir()
    external_file = tmp_path / "ext.txt"
    external_file.write_text("bad", encoding="utf-8")
    external_dir = tmp_path / "extdir"
    external_dir.mkdir()
    (external_dir / "data.txt").write_text("bad", encoding="utf-8")
    (workspace / "link.txt").symlink_to(external_file)
    (workspace / "linkdir").symlink_to(external_dir, target_is_directory=True)
    cmd = _always_fails()
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    coordinator, _ = make_coordinator(workspace)
    ticket = rejected_ticket(coordinator, [cmd, ok], budget=Budget(max_steps=50))
    dispute = _file_flaky(coordinator, ticket, cmd)
    coordinator.resolve_appeal(ticket, dispute)
    assert dispute.status is DisputeStatus.REJECTED
    assert dispute.workspace_changed_during_appeal is False
    assert ticket.status is TicketStatus.REJECTED


def test_residual2_symlink_cycle_neither_hangs_nor_false_positives(
    tmp_path: Path,
) -> None:
    # A link back to the workspace root and a self-loop link:
    # fingerprinting terminates, and an unchanged cycle is not
    # reported as a delivery change.
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "data.txt").write_text("bad", encoding="utf-8")
    (workspace / "loop").symlink_to(workspace, target_is_directory=True)
    (workspace / "self").symlink_to(workspace / "self")
    cmd = _always_fails()
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    coordinator, _ = make_coordinator(workspace)
    ticket = rejected_ticket(coordinator, [cmd, ok], budget=Budget(max_steps=50))
    dispute = _file_flaky(coordinator, ticket, cmd)
    coordinator.resolve_appeal(ticket, dispute)
    assert dispute.status is DisputeStatus.REJECTED
    assert dispute.workspace_changed_during_appeal is False
    assert ticket.status is TicketStatus.REJECTED


def test_residual2_external_cycle_does_not_mask_target_change(
    tmp_path: Path,
) -> None:
    # The external tree contains a cycle back to itself; the
    # real file beside the cycle is still hashed and its
    # mid-appeal edit detected.
    workspace = tmp_path / "ws"
    workspace.mkdir()
    external = tmp_path / "extdir"
    external.mkdir()
    (external / "data.txt").write_text("bad", encoding="utf-8")
    (external / "self").symlink_to(external, target_is_directory=True)
    (workspace / "linkdir").symlink_to(external, target_is_directory=True)
    cmd = _reads_good("linkdir/data.txt")
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    coordinator, _ = make_coordinator(workspace)
    ticket = rejected_ticket(coordinator, [cmd, ok], budget=Budget(max_steps=50))
    dispute = _file_flaky(coordinator, ticket, cmd)
    (external / "data.txt").write_text("good", encoding="utf-8")
    assert coordinator.resolve_appeal(ticket, dispute) is None
    assert dispute.workspace_changed_during_appeal is True
    assert dispute.status is DisputeStatus.NEEDS_HUMAN
    assert ticket.status is TicketStatus.APPEALED


def test_residual2_broken_symlink_target_creation_detected(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    external = tmp_path / "ext.txt"  # does not exist yet
    (workspace / "link.txt").symlink_to(external)
    cmd = _always_fails()
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    coordinator, _ = make_coordinator(workspace)
    ticket = rejected_ticket(coordinator, [cmd, ok], budget=Budget(max_steps=50))
    dispute = _file_flaky(coordinator, ticket, cmd)
    external.write_text("good", encoding="utf-8")
    coordinator.resolve_appeal(ticket, dispute)
    assert dispute.workspace_changed_during_appeal is True
    assert dispute.status is DisputeStatus.NEEDS_HUMAN
    assert ticket.status is TicketStatus.APPEALED


def test_residual2_symlink_target_permission_change_detected(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    external = tmp_path / "ext.txt"
    external.write_text("bad", encoding="utf-8")
    (workspace / "link.txt").symlink_to(external)
    cmd = _always_fails()
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    coordinator, _ = make_coordinator(workspace)
    ticket = rejected_ticket(coordinator, [cmd, ok], budget=Budget(max_steps=50))
    dispute = _file_flaky(coordinator, ticket, cmd)
    os.chmod(external, 0o777)
    coordinator.resolve_appeal(ticket, dispute)
    assert dispute.workspace_changed_during_appeal is True
    assert dispute.status is DisputeStatus.NEEDS_HUMAN
    assert ticket.status is TicketStatus.APPEALED


@pytest.mark.parametrize(
    ("limit_name", "limit_value"),
    [
        ("_FINGERPRINT_FOLLOW_MAX_ENTRIES", 2),
        ("_FINGERPRINT_FOLLOW_MAX_BYTES", 4),
        ("_FINGERPRINT_FOLLOW_MAX_DEPTH", 1),
    ],
)
def test_residual2_follow_limit_exceeded_escalates_instead_of_proving(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    limit_name: str,
    limit_value: int,
) -> None:
    # Followed content beyond the budget cannot be proven
    # unchanged, so even with no edit at all the fingerprint
    # counts as changed and the flaky claim escalates to a
    # human instead of quarantining on unproven evidence.
    import mikewall.core.coordinator as coordinator_module

    monkeypatch.setattr(coordinator_module, limit_name, limit_value)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    external = tmp_path / "extdir"
    deep = external / "a" / "b"
    deep.mkdir(parents=True)
    for index in range(5):
        (external / f"file{index}.txt").write_text("x" * 64, encoding="utf-8")
    (deep / "data.txt").write_text("bad", encoding="utf-8")
    (workspace / "linkdir").symlink_to(external, target_is_directory=True)
    cmd = _always_fails()
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    coordinator, _ = make_coordinator(workspace)
    ticket = rejected_ticket(coordinator, [cmd, ok], budget=Budget(max_steps=50))
    dispute = _file_flaky(coordinator, ticket, cmd)
    assert coordinator.resolve_appeal(ticket, dispute) is None
    assert dispute.workspace_changed_during_appeal is True
    assert dispute.status is DisputeStatus.NEEDS_HUMAN
    assert ticket.status is TicketStatus.APPEALED
