"""Mikewall — a lightweight multi-agent task execution framework.

Work is dispatched as closed-loop tickets (background / scope / goal /
acceptance checklist / constraints), executed by tool-using worker
agents, and judged by an independent verifier. Dangerous or outward
actions pass a human approval gate; every step is traced. Workers
can run in a staged workspace copy — copy-level isolation only, not
an OS sandbox — whose output is promoted only after verification.

Quick start::

    from mikewall import AcceptanceCriterion, SimpleCoordinator, Worker
    from mikewall.core.llm import MockLLM
    ...
"""

from mikewall.approval import (
    ApprovalDecision,
    ApprovalDenied,
    ApprovalGate,
    ApprovalRequest,
    GatedToolRegistry,
    PermissionTier,
)
from mikewall.core.appeal import (
    AcceptanceDispute,
    Adjudicator,
    AppealDecision,
    AppealError,
    AppealOutcome,
    AuditReport,
    ClaimType,
    DisputeStatus,
    FalseRejectionClass,
    MachineReview,
    MachineReviewError,
    RequestedRemedy,
    appeal_stats,
    machine_review,
    unseal_audit,
)
from mikewall.core.budget import Budget, BudgetLedger, BudgetMeter, BudgetStatus, BudgetUsage
from mikewall.core.checks import CheckStatus, run_check
from mikewall.core.coordinator import SimpleCoordinator, TicketOutcome
from mikewall.core.events import EventLog, EventType, replay
from mikewall.core.report import (
    AcceptanceReport,
    acceptance_report,
    build_acceptance_report,
    render_acceptance_report,
)
from mikewall.core.staging import (
    StagedWorkspace,
    StagingError,
    discard,
    promote,
    stage_workspace,
)
from mikewall.core.supervise import (
    CheckSpecError,
    SuperviseResult,
    parse_checks,
    supervise,
)
from mikewall.core.ticket import (
    AcceptanceCriterion,
    InvalidTransitionError,
    Ticket,
    TicketResult,
    TicketStatus,
)
from mikewall.core.verifier import (
    RuleBasedVerifier,
    VerificationError,
    VerificationReport,
)
from mikewall.core.worker import Worker
from mikewall.errors import LLMError, MikewallError

__version__ = "0.1.0"

__all__ = [
    "ApprovalDecision",
    "ApprovalDenied",
    "ApprovalGate",
    "ApprovalRequest",
    "GatedToolRegistry",
    "PermissionTier",
    "StagedWorkspace",
    "StagingError",
    "discard",
    "promote",
    "stage_workspace",
    "AcceptanceCriterion",
    "AcceptanceDispute",
    "Adjudicator",
    "AppealDecision",
    "AppealError",
    "AppealOutcome",
    "AuditReport",
    "ClaimType",
    "DisputeStatus",
    "FalseRejectionClass",
    "MachineReview",
    "MachineReviewError",
    "RequestedRemedy",
    "appeal_stats",
    "machine_review",
    "unseal_audit",
    "Budget",
    "BudgetLedger",
    "BudgetMeter",
    "BudgetStatus",
    "BudgetUsage",
    "CheckStatus",
    "EventLog",
    "EventType",
    "InvalidTransitionError",
    "LLMError",
    "MikewallError",
    "RuleBasedVerifier",
    "VerificationError",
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
    "AcceptanceReport",
    "acceptance_report",
    "build_acceptance_report",
    "render_acceptance_report",
    "CheckSpecError",
    "SuperviseResult",
    "parse_checks",
    "supervise",
]
