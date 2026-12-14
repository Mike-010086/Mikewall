"""Mikewall — a lightweight multi-agent task execution framework.

Work is dispatched as closed-loop tickets (background / scope / goal /
acceptance checklist / constraints), executed by tool-using worker
agents, and judged by an independent verifier. Dangerous or outward
actions pass a human approval gate; every step is traced.

Quick start::

    from mikewall import AcceptanceCriterion, SimpleCoordinator, Worker
    from mikewall.core.llm import MockLLM
    ...
"""

from mikewall.core.budget import Budget, BudgetMeter, BudgetStatus
from mikewall.core.checks import CheckStatus, run_check
from mikewall.core.coordinator import SimpleCoordinator, TicketOutcome
from mikewall.core.events import EventLog, EventType, replay
from mikewall.core.ticket import (
    AcceptanceCriterion,
    InvalidTransitionError,
    Ticket,
    TicketResult,
    TicketStatus,
)
from mikewall.core.verifier import RuleBasedVerifier, VerificationReport
from mikewall.core.worker import Worker

__version__ = "0.1.0"

__all__ = [
    "AcceptanceCriterion",
    "Budget",
    "BudgetMeter",
    "BudgetStatus",
    "CheckStatus",
    "EventLog",
    "EventType",
    "InvalidTransitionError",
    "RuleBasedVerifier",
    "SimpleCoordinator",
    "Ticket",
    "TicketOutcome",
    "TicketResult",
    "TicketStatus",
    "VerificationReport",
    "Worker",
    "__version__",
    "replay",
    "run_check",
]
