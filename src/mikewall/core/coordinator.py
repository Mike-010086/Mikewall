"""The coordinator: plans tickets, dispatches them, closes the loop.

The coordinator owns the ticket lifecycle end to end — it never does
the work itself and never grades it either. Execution belongs to
workers, judgement to the verifier; the coordinator only routes and
records. Keeping those three roles separate is the core architectural
bet of Mikewall.

M1 ships :class:`SimpleCoordinator` (one goal -> one ticket, executed
sequentially). The :class:`Coordinator` protocol is the seam where an
LLM-driven planner that decomposes goals into many tickets plugs in
during M2, without touching worker or verifier code.

Given an :class:`~mikewall.core.events.EventLog`, the coordinator
records the whole lifecycle — creation, checklist freeze (hash
only, hidden items sealed), every status change, submission usage,
the verdict (public detail, hidden count only), and budget trips —
so the run can be audited and replayed afterwards. A ticket that
trips its budget is closed as ``BUDGET_EXCEEDED`` and never
verified: over-budget work is not released, however it looks.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from mikewall.core.budget import Budget
from mikewall.core.events import EventLog, EventType, checklist_hash
from mikewall.core.ticket import AcceptanceCriterion, Ticket, TicketStatus
from mikewall.core.verifier import RuleBasedVerifier, VerificationReport, Verifier
from mikewall.core.worker import Worker, WorkerRun


@dataclass
class TicketOutcome:
    """Everything known about one ticket after a full lifecycle run."""

    ticket: Ticket
    run: WorkerRun
    report: VerificationReport

    @property
    def passed(self) -> bool:
        return self.report.passed


@runtime_checkable
class Coordinator(Protocol):
    """Anything that turns goals into verified ticket outcomes."""

    def run_ticket(self, ticket: Ticket) -> TicketOutcome:
        """Dispatch one ticket and verify the result."""
        ...


class SimpleCoordinator:
    """Sequential coordinator: dispatch -> execute -> verify -> close."""

    def __init__(
        self,
        worker: Worker,
        verifier: Verifier | None = None,
        event_log: EventLog | None = None,
    ) -> None:
        self.worker = worker
        self.verifier = verifier or RuleBasedVerifier()
        self.event_log = event_log

    # -- event helpers -------------------------------------------------

    def _emit(self, ticket: Ticket, type_: EventType, payload: dict | None = None) -> None:
        if self.event_log is not None:
            self.event_log.append(ticket.id, type_, payload or {})

    def _transition(self, ticket: Ticket, to_status: TicketStatus, note: str = "") -> None:
        from_status = ticket.status
        ticket.transition(to_status, note=note)
        self._emit(
            ticket,
            EventType.STATUS_CHANGED,
            {"from": from_status.value, "to": to_status.value, "note": note},
        )

    def _record_creation(self, ticket: Ticket) -> None:
        ticket.frozen_checklist_hash = checklist_hash(ticket)
        self._emit(
            ticket,
            EventType.TICKET_CREATED,
            {"title": ticket.title, "version": ticket.version},
        )
        # Freeze: hash covers hidden items without revealing them;
        # only the public count is recorded.
        self._emit(
            ticket,
            EventType.CHECKLIST_FROZEN,
            {
                "version": ticket.version,
                "checklist_hash": checklist_hash(ticket),
                "public_count": len(ticket.public_criteria),
            },
        )

    def plan(
        self,
        goal: str,
        acceptance_criteria: list[AcceptanceCriterion],
        *,
        title: str | None = None,
        background: str = "Dispatched by SimpleCoordinator.",
        scope: str = "Only what the goal requires; nothing else.",
        constraints: list[str] | None = None,
        budget: Budget | None = None,
    ) -> Ticket:
        """Wrap a goal in a closed-loop ticket, ready for dispatch.

        Even the trivial planner refuses to emit a ticket without
        acceptance criteria — that check lives in :class:`Ticket`
        itself, so no planner can bypass it.
        """
        ticket = Ticket(
            title=title or goal,
            background=background,
            scope=scope,
            goal=goal,
            acceptance_criteria=acceptance_criteria,
            constraints=constraints or [],
            budget=budget,
        )
        # Freeze even without an event log: run_ticket enforces it.
        ticket.frozen_checklist_hash = checklist_hash(ticket)
        self._record_creation(ticket)
        self._transition(ticket, TicketStatus.READY, note="planned")
        return ticket

    def run_ticket(self, ticket: Ticket) -> TicketOutcome:
        """Run one READY ticket through execution and verification."""
        if self.event_log is not None and not self.event_log.events(ticket.id):
            # Ticket built outside plan(): still freeze its checklist
            # into the log before any work starts.
            self._record_creation(ticket)
        if (
            ticket.frozen_checklist_hash is not None
            and checklist_hash(ticket) != ticket.frozen_checklist_hash
        ):
            # Frozen means frozen: a checklist edited after planning
            # must not quietly judge the work. (An upheld appeal
            # re-freezes at a bumped version through its own path.)
            raise ValueError(
                f"ticket {ticket.id}: acceptance checklist changed after freeze; "
                "refusing to dispatch"
            )
        self._transition(ticket, TicketStatus.DISPATCHED, note="dispatched to worker")
        # The worker performs RUNNING -> SUBMITTED (or BUDGET_EXCEEDED)
        # itself; mirror those transitions into the log afterwards.
        history_before = len(ticket.history)
        try:
            run = self.worker.run(ticket)
        except Exception as exc:
            # A crash must not leave the ticket RUNNING with a log
            # that disagrees: record it, cancel, then re-raise so
            # the programming error stays visible.
            for change in ticket.history[history_before:]:
                self._emit(
                    ticket,
                    EventType.STATUS_CHANGED,
                    {
                        "from": change.from_status.value,
                        "to": change.to_status.value,
                        "note": change.note,
                    },
                )
            self._emit(
                ticket,
                EventType.RUN_FAILED,
                {"error": f"{type(exc).__name__}: {exc}"},
            )
            if not ticket.is_terminal:
                self._transition(ticket, TicketStatus.CANCELLED, note="worker crashed")
            raise
        for change in ticket.history[history_before:]:
            self._emit(
                ticket,
                EventType.STATUS_CHANGED,
                {
                    "from": change.from_status.value,
                    "to": change.to_status.value,
                    "note": change.note,
                },
            )
        usage = {
            "steps": run.result.steps,
            "prompt_tokens": run.usage.prompt_tokens,
            "completion_tokens": run.usage.completion_tokens,
        }
        if run.budget_status is not None:
            usage.update(run.budget_status.usage.as_dict())
        if (
            ticket.status is not TicketStatus.BUDGET_EXCEEDED
            and run.budget_status is not None
            and not run.budget_status.ok
            and not ticket.is_terminal
        ):
            # Defense in depth: the meter tripped but the worker
            # submitted anyway (e.g. trip during the final tool
            # call). The coordinator closes it as over-budget.
            self._transition(
                ticket,
                TicketStatus.BUDGET_EXCEEDED,
                note=run.budget_status.exceeded_reason or "budget exceeded",
            )
        if ticket.status is TicketStatus.BUDGET_EXCEEDED:
            # Circuit breaker tripped: close without verification.
            # Over-budget work is never released as done.
            self._emit(
                ticket,
                EventType.BUDGET_EXCEEDED,
                {
                    "reason": run.budget_status.exceeded_reason if run.budget_status else None,
                    "usage": usage,
                },
            )
            return TicketOutcome(ticket=ticket, run=run, report=VerificationReport(verdicts=[]))
        self._emit(
            ticket,
            EventType.WORKER_SUBMITTED,
            {"succeeded": run.result.succeeded, "usage": usage},
        )
        self._transition(ticket, TicketStatus.VERIFYING, note="independent verification")
        report = self.verifier.verify(ticket)
        self._emit(
            ticket,
            EventType.VERDICT_RECORDED,
            {
                "passed": report.passed,
                "public": [
                    {"check_id": verdict.check_id, "status": verdict.status.value}
                    for verdict in report.verdicts
                    if not verdict.criterion.is_hidden
                ],
                "hidden_not_passed": report.hidden_not_passed,
                "evidence_hashes": [verdict.evidence_hash for verdict in report.verdicts],
            },
        )
        if report.passed:
            self._transition(ticket, TicketStatus.DONE, note="all acceptance criteria passed")
        else:
            self._transition(ticket, TicketStatus.REJECTED, note="verification failed")
        return TicketOutcome(ticket=ticket, run=run, report=report)

    def run_goal(
        self,
        goal: str,
        acceptance_criteria: list[AcceptanceCriterion],
        **plan_kwargs: object,
    ) -> TicketOutcome:
        """Convenience: plan one ticket from a goal and run it."""
        ticket = self.plan(goal, acceptance_criteria, **plan_kwargs)  # type: ignore[arg-type]
        return self.run_ticket(ticket)
