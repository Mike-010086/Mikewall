"""Mikewall — a lightweight ticket-layer framework for agent tasks
with executable, traceable acceptance checks.

Work is dispatched as closed-loop tickets (background / scope / goal /
acceptance checklist / constraints), executed by tool-using worker
agents, and judged by an independent verifier. Dangerous or outward
actions pass a human approval gate when wired through
``GatedToolRegistry``; ticket history and worker traces are kept
(and a hash-chained event log when one is passed in). Workers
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
from mikewall.core.checks import CheckStatus, run_check, validate_criterion_spec
from mikewall.core.coordinator import SimpleCoordinator, TicketOutcome
from mikewall.core.events import EventLog, EventType, replay
from mikewall.core.report import (
    AcceptanceReport,
    acceptance_report,
    acceptance_report_from_events,
    build_acceptance_report,
    build_report_from_events,
    load_acceptance_report,
    render_acceptance_report,
    save_acceptance_report,
)
from mikewall.core.snapshot import (
    WorkspaceDiff,
    WorkspaceSnapshot,
    diff_snapshots,
    snapshot_workspace,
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
    "snapshot_workspace",
    "diff_snapshots",
    "WorkspaceSnapshot",
    "WorkspaceDiff",
    "validate_criterion_spec",
    "save_acceptance_report",
    "load_acceptance_report",
    "build_report_from_events",
    "acceptance_report_from_events",
    "CheckSpecError",
    "SuperviseResult",
    "parse_checks",
    "supervise",
]
