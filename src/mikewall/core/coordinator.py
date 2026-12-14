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
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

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

    def __init__(self, worker: Worker, verifier: Verifier | None = None) -> None:
        self.worker = worker
        self.verifier = verifier or RuleBasedVerifier()

    def plan(
        self,
        goal: str,
        acceptance_criteria: list[AcceptanceCriterion],
        *,
        title: str | None = None,
        background: str = "Dispatched by SimpleCoordinator.",
        scope: str = "Only what the goal requires; nothing else.",
        constraints: list[str] | None = None,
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
        )
        ticket.transition(TicketStatus.READY, note="planned")
        return ticket

    def run_ticket(self, ticket: Ticket) -> TicketOutcome:
        """Run one READY ticket through execution and verification."""
        ticket.transition(TicketStatus.DISPATCHED, note="dispatched to worker")
        run = self.worker.run(ticket)
        ticket.transition(TicketStatus.VERIFYING, note="independent verification")
        report = self.verifier.verify(ticket)
        if report.passed:
            ticket.transition(TicketStatus.DONE, note="all acceptance criteria passed")
        else:
            ticket.transition(TicketStatus.REJECTED, note="verification failed")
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
