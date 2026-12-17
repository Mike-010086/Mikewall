"""The appeal channel: disputing the checklist, not just the work.

Fail-closed verification has a failure mode of its own: when the
checklist is wrong — a bad expected value, an unstable check, a
criterion that contradicts the task — the system convicts correct
work and cannot tell "the worker erred" from "the acceptance
criteria erred". The appeal channel is the structured way out. A
rejected ticket may move to ``APPEALED`` with an
:class:`AcceptanceDispute` against one criterion; adjudication
then has exactly three outcomes:

- **upheld** — the criterion is revised (or dropped, or demoted
  to judgement), the ticket version bumps with the old checklist
  hash kept in the event log, and the existing delivery is
  re-judged against the revised checklist. It may go straight to
  ``DONE``; the worker is not made to redo correct work.
- **rejected** — the rejection stands and the ticket returns to
  ``REJECTED`` for rework. The same criterion on the same ticket
  may be appealed only once, so appeals cannot be farmed.
- **quarantined** — the check proved flaky (inconsistent reruns);
  the criterion is isolated out of the verdict, counted as
  neither pass nor fail, and the ticket is judged on the rest.

Adjudication order is machine review first (:func:`machine_review`:
rerun a flaky claim N times, check a wrong-oracle claim for
internally contradictory params), and whatever the machine
cannot decide escalates to a human — it never fabricates a
verdict. A checklist that no longer matches its frozen hash is
*refused*, never upheld: tampering with the checklist is not
evidence an appeal is right, and the appeal path must not launder
a mutated checklist into a new frozen version. When machine
review proves a criterion defective (``UPHELD`` from
:func:`machine_review`), it proves only that — the remedy
(drop / demote / quarantine / revise) is never auto-executed
from the filer's request; remedy choice escalates to the
adjudicator/human. Only a proven-flaky quarantine is applied
directly, because isolation is the defined outcome of that
proof, not a remedy the filer picked. The adjudicator is a
separate role from the ticket's verifier: whoever judged the
delivery does not judge the dispute about that judgement. The
coordinator refuses an adjudicator that *is* the verifier object
or that declares the verifier's id; that is a declared-identity
check, not proof of independence — an operator who wraps the
verifier as adjudicator defeats it, and that trust boundary is
the operator's to honour.

Hidden criteria are appealed by id only. A dispute never carries
criterion content, and the event log redacts filer evidence for
hidden criteria, so the appeal path cannot become a probe into
sealed expectations. The sealed record is unsealed only after
the ticket reaches a terminal state (:func:`unseal_audit`):
sealed while in flight, auditable afterwards.

False rejections are reported split, never merged: specification
error (appeal upheld), flaky (criterion quarantined), and genuine
false rejection (appeal rejected but ground truth later shows
the delivery was right — recorded via
``AcceptanceDispute.ground_truth_correct`` when an experiment
supplies ground truth). See :func:`appeal_stats`.
"""

from __future__ import annotations

import copy
import math
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from mikewall.core.checks import CheckStatus, run_check
from mikewall.core.events import checklist_hash
from mikewall.core.ticket import AcceptanceCriterion, Ticket
from mikewall.core.verifier import VerificationReport
from mikewall.errors import MikewallError


class AppealError(MikewallError, ValueError):
    """Raised when an appeal cannot be filed or applied as asked."""


class ClaimType(StrEnum):
    """What the filer claims is wrong with the criterion."""

    WRONG_ORACLE = "wrong_oracle"  # the expected value itself is wrong
    FLAKY = "flaky"  # the check is unstable across runs
    AMBIGUOUS = "ambiguous"  # the standard is unclear
    IMPOSSIBLE = "impossible"  # contradicts the task; cannot be met


class RequestedRemedy(StrEnum):
    """What the filer asks adjudication to do if the claim holds."""

    REVISE_EXPECTATION = "revise_expectation"
    DROP_CRITERION = "drop_criterion"
    DEMOTE_TO_JUDGEMENT = "demote_to_judgement"
    RERUN_AND_QUARANTINE = "rerun_and_quarantine"


class DisputeStatus(StrEnum):
    OPEN = "open"
    NEEDS_HUMAN = "needs_human"
    UPHELD = "upheld"
    REJECTED = "rejected"
    QUARANTINED = "quarantined"
    # Terminal: the ticket's budget tripped during adjudication.
    # The dispute is closed, never left dangling open.
    BUDGET_EXCEEDED = "budget_exceeded"
    # Terminal: adjudication itself crashed (machine review or
    # adjudicator raised) before a ruling. Distinct from REJECTED:
    # the appeal was never decided, and the record must not claim
    # it was. The ticket returns to REJECTED for rework.
    ERROR = "error"


class AppealOutcome(StrEnum):
    """The three adjudication outcomes, plus escalation.

    ``BUDGET_EXCEEDED`` and ``ERROR`` are system outcomes recorded
    when the budget trips or adjudication crashes mid-appeal; an
    adjudicator may not decide either.
    """

    UPHELD = "upheld"
    REJECTED = "rejected"
    QUARANTINED = "quarantined"
    NEEDS_HUMAN = "needs_human"
    BUDGET_EXCEEDED = "budget_exceeded"
    # System outcome: adjudication crashed before a ruling. Like
    # BUDGET_EXCEEDED, an adjudicator may not decide it.
    ERROR = "error"


class FalseRejectionClass(StrEnum):
    """How a rejection that should not have happened is classified.

    The three classes are reported separately; merging them into
    one false-rejection rate would hide whether the checklist,
    the check's stability, or the adjudication itself was at
    fault.
    """

    SPEC_ERROR = "spec_error"
    FLAKY = "flaky"
    GENUINE = "genuine_false_rejection"


@dataclass
class AcceptanceDispute:
    """One appeal against one acceptance criterion.

    The dispute references the criterion by ``criterion_id`` only
    and never embeds criterion content, so appealing a hidden
    criterion cannot leak what it expects. ``evidence`` is the
    filer's own pointer (delivery location, reproduction command,
    the contradiction with the task text); for hidden criteria
    the coordinator redacts it from the event log.
    """

    ticket_id: str
    criterion_id: str
    claim_type: ClaimType
    evidence: str
    requested_remedy: RequestedRemedy
    filed_by: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    status: DisputeStatus = DisputeStatus.OPEN
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    # Filled in at adjudication.
    adjudicator_id: str | None = None
    rationale: str = ""
    machine_review_detail: str = ""
    rerun_statuses: tuple[str, ...] = ()
    # Experiment ground truth, when known: was the delivery
    # actually correct? A rejected appeal with ground truth
    # "correct" is a genuine false rejection.
    ground_truth_correct: bool | None = None
    # Set by the coordinator: whether the delivery fingerprint
    # (result output + the whole workspace tree) changed between
    # filing and the pre-rerun comparison. The workspace is not
    # frozen during an appeal; changes are detected and marked,
    # not prevented (see SimpleCoordinator.file_appeal).
    workspace_changed_during_appeal: bool | None = None
    # Set by the coordinator: True when adjudication consumption
    # is a known lower bound (adjudicator reported no usage, or
    # crashed before reporting), mirroring the budget ledger flag.
    metering_estimated: bool = False

    def __post_init__(self) -> None:
        # Coerce every enum field, status included: a dispute
        # carrying a bogus status must fail here, at construction,
        # not halfway through filing (where it would already be
        # registered and would burn the criterion's one appeal).
        # A *valid* non-open status may be constructed (records,
        # statistics), but the coordinator refuses to file it —
        # filing a pre-resolved dispute would wedge the ticket in
        # APPEALED with no exit, and a pre-set NEEDS_HUMAN would
        # skip machine review.
        try:
            self.claim_type = ClaimType(self.claim_type)
            self.requested_remedy = RequestedRemedy(self.requested_remedy)
            self.status = DisputeStatus(self.status)
        except (ValueError, TypeError) as exc:
            raise AppealError(f"invalid dispute field: {exc}") from exc
        for name in ("ticket_id", "criterion_id", "evidence", "filed_by", "id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise AppealError(f"dispute {name} must be a non-empty string")

    @property
    def outcome(self) -> AppealOutcome | None:
        try:
            status = DisputeStatus(self.status)
        except (ValueError, TypeError) as exc:
            raise AppealError(f"invalid dispute status {self.status!r}") from exc
        return {
            DisputeStatus.UPHELD: AppealOutcome.UPHELD,
            DisputeStatus.REJECTED: AppealOutcome.REJECTED,
            DisputeStatus.QUARANTINED: AppealOutcome.QUARANTINED,
            DisputeStatus.NEEDS_HUMAN: AppealOutcome.NEEDS_HUMAN,
            DisputeStatus.BUDGET_EXCEEDED: AppealOutcome.BUDGET_EXCEEDED,
            DisputeStatus.ERROR: AppealOutcome.ERROR,
            DisputeStatus.OPEN: None,
        }[status]

    @property
    def false_rejection_class(self) -> FalseRejectionClass | None:
        """Classify this dispute's rejection, when classifiable."""
        if self.status is DisputeStatus.UPHELD:
            return FalseRejectionClass.SPEC_ERROR
        if self.status is DisputeStatus.QUARANTINED:
            return FalseRejectionClass.FLAKY
        if self.status is DisputeStatus.REJECTED and self.ground_truth_correct:
            return FalseRejectionClass.GENUINE
        return None

    def public_dict(self, *, redact_evidence: bool = False) -> dict[str, Any]:
        """Serialize for the event log; never carries criterion content.

        Enum fields are re-coerced here so a dispute mutated after
        construction fails with :class:`AppealError`, never a bare
        ``AttributeError`` partway through filing.
        """
        try:
            claim_type = ClaimType(self.claim_type)
            requested_remedy = RequestedRemedy(self.requested_remedy)
            status = DisputeStatus(self.status)
        except (ValueError, TypeError) as exc:
            raise AppealError(f"invalid dispute field: {exc}") from exc
        return {
            "dispute_id": self.id,
            "ticket_id": self.ticket_id,
            "criterion_id": self.criterion_id,
            "claim_type": claim_type.value,
            "evidence": None if redact_evidence else self.evidence,
            "evidence_redacted": redact_evidence,
            "requested_remedy": requested_remedy.value,
            "filed_by": self.filed_by,
            "status": status.value,
        }


@dataclass(frozen=True)
class MachineReview:
    """What machine review could (or could not) decide.

    ``outcome`` is ``NEEDS_HUMAN`` when the machine cannot decide;
    it never guesses. ``reruns`` counts the extra check executions
    spent, for budget charging.
    """

    outcome: AppealOutcome
    detail: str
    rerun_statuses: tuple[str, ...] = ()
    reruns: int = 0

    @property
    def decidable(self) -> bool:
        return self.outcome is not AppealOutcome.NEEDS_HUMAN


@dataclass(frozen=True)
class AppealDecision:
    """An adjudicator's ruling on a dispute.

    For an upheld ``revise_expectation`` remedy,
    ``revised_criterion`` carries the replacement criterion (same
    id; visibility is forced to the original's by the coordinator
    so a revision cannot unseal a hidden criterion).

    ``usage_steps`` / ``usage_tokens`` / ``usage_elapsed_seconds``
    are the adjudicator's own consumption, reported so the
    coordinator can charge adjudication to the ticket's
    whole-lifecycle budget account. ``None`` (the default) means
    *not reported*: the coordinator charges nothing for the
    unreported dimension — it never invents a figure — and marks
    the account ``metering_estimated`` so the undercount is
    visible. An adjudicator that genuinely spent nothing reports
    explicit zeros.

    Construction validates everything: an outcome that is not a
    decidable :class:`AppealOutcome` (a valid string is coerced,
    anything else refused), an empty adjudicator id, a revised
    criterion attached to a non-upheld outcome, or negative
    usage all raise here, before any ticket state is touched.
    """

    outcome: AppealOutcome
    adjudicator_id: str
    rationale: str = ""
    revised_criterion: AcceptanceCriterion | None = None
    usage_steps: int | None = None
    usage_tokens: int | None = None
    usage_elapsed_seconds: float | None = None

    def __post_init__(self) -> None:
        try:
            outcome = AppealOutcome(self.outcome)
        except (ValueError, TypeError) as exc:
            raise AppealError(
                f"appeal decision outcome must be an AppealOutcome, got {self.outcome!r}"
            ) from exc
        if outcome in (AppealOutcome.BUDGET_EXCEEDED, AppealOutcome.ERROR):
            raise AppealError(
                f"{outcome.value} is a system outcome, not an adjudicator decision"
            )
        object.__setattr__(self, "outcome", outcome)
        if not isinstance(self.adjudicator_id, str) or not self.adjudicator_id.strip():
            raise AppealError("appeal decision adjudicator_id must not be empty")
        if not isinstance(self.rationale, str):
            raise AppealError("appeal decision rationale must be a string")
        if self.revised_criterion is not None:
            if not isinstance(self.revised_criterion, AcceptanceCriterion):
                raise AppealError("revised_criterion must be an AcceptanceCriterion or None")
            if outcome is not AppealOutcome.UPHELD:
                raise AppealError(
                    "revised_criterion is only meaningful for an upheld decision"
                )
        for name in ("usage_steps", "usage_tokens"):
            value = getattr(self, name)
            if value is not None and (
                not isinstance(value, int) or isinstance(value, bool) or value < 0
            ):
                raise AppealError(
                    f"appeal decision {name} must be a non-negative int or None"
                )
        elapsed = self.usage_elapsed_seconds
        if elapsed is not None and (
            not isinstance(elapsed, (int, float))
            or isinstance(elapsed, bool)
            or not math.isfinite(elapsed)
            or elapsed < 0
        ):
            raise AppealError(
                "appeal decision usage_elapsed_seconds must be a non-negative finite number"
            )


class MachineReviewError(MikewallError, RuntimeError):
    """Machine review crashed part-way; carries executions spent.

    ``reruns`` counts check executions that completed before the
    crash, so the coordinator can charge the partial work instead
    of losing it. The original exception is chained as ``__cause__``.
    """

    def __init__(self, message: str, *, reruns: int = 0) -> None:
        super().__init__(message)
        self.reruns = reruns


@runtime_checkable
class Adjudicator(Protocol):
    """Anything that can rule on a dispute the machine cannot.

    This is a separate role from the ticket's verifier
    (:class:`mikewall.core.verifier.Verifier`): the verifier
    judges the delivery against the checklist, the adjudicator
    judges whether the checklist itself was wrong. One object
    must not hold both roles for the same ticket.
    """

    def adjudicate(
        self, ticket: Ticket, dispute: AcceptanceDispute, review: MachineReview
    ) -> AppealDecision:
        """Rule on ``dispute`` after machine review."""
        ...


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _numeric_contradiction(op: Any, expected: Any, tolerance: Any) -> str | None:
    """Contradiction in one numeric comparison, executor semantics.

    Only parameters the executor actually uses for ``op`` count:
    ``tolerance`` is read only by ``approx`` and ignored by every
    other op, so a negative tolerance on an ``eq`` check is dead
    weight, not a contradiction. Malformed types (a string bound,
    a boolean, NaN) are not contradictions either — the executor
    already fails those closed as unverifiable, and machine
    review must not crash or guess on them. Details never carry
    expected values, so a hidden criterion's contradiction can
    be reported without leaking what it expects.
    """
    if op == "between":
        if (
            isinstance(expected, (list, tuple))
            and len(expected) == 2
            and all(_is_finite_number(v) for v in expected)
            and expected[0] > expected[1]
        ):
            return "between range is empty (low exceeds high)"
        return None
    if op == "approx" and _is_finite_number(tolerance) and tolerance < 0:
        return "approx tolerance is negative"
    return None


def _contradictory_params(criterion: AcceptanceCriterion) -> str | None:
    """Detect internally contradictory expectations, if any.

    Only contradictions decidable from the params alone, under
    the executor's own parameter semantics — no judgement about
    what the expected value *should* be. Never raises on
    malformed params and never includes expected values in the
    returned detail (hidden criteria stay sealed).
    """
    params = dict(criterion.params or {})
    if criterion.check_type == "numeric_assert":
        return _numeric_contradiction(
            params.get("op"), params.get("expected"), params.get("tolerance", 0)
        )
    if criterion.check_type == "csv_assert":
        min_rows, max_rows = params.get("min_rows"), params.get("max_rows")
        if (
            isinstance(min_rows, int)
            and not isinstance(min_rows, bool)
            and isinstance(max_rows, int)
            and not isinstance(max_rows, bool)
            and min_rows > max_rows
        ):
            return "min_rows exceeds max_rows"
        aggregates = params.get("aggregates")
        if isinstance(aggregates, (list, tuple)):
            for spec in aggregates:
                if isinstance(spec, dict):
                    contradiction = _numeric_contradiction(
                        spec.get("op"), spec.get("expected"), spec.get("tolerance", 0)
                    )
                    if contradiction is not None:
                        return f"aggregate expectation is contradictory: {contradiction}"
    return None


def tautological_criterion(criterion: AcceptanceCriterion) -> str | None:
    """Why a proposed replacement criterion would always pass.

    Guards the revise path against revisions that quietly delete
    the check by replacing it with a tautology (``contains=""``,
    ``file_exists`` on ``"."``, an infinite numeric bound, …).
    This catches the known always-true forms only; it cannot
    prove a criterion meaningful in general. The adjudicator is
    a trusted operator role — a determined adjudicator can still
    write a weak-but-not-tautological criterion, and that trust
    boundary is stated rather than papered over.
    """
    if criterion.contains is not None and criterion.contains == "":
        return "contains='' matches every output"
    params = dict(criterion.params or {})
    if criterion.check_type == "file_exists":
        path = params.get("path")
        if isinstance(path, str) and path.strip() in (".", "./"):
            return "file_exists on '.' always passes inside the workspace"
    if criterion.check_type == "numeric_assert":
        op, expected = params.get("op"), params.get("expected")
        if isinstance(expected, float) and not math.isfinite(expected):
            return "numeric bound is infinite"
        if (
            op == "between"
            and isinstance(expected, (list, tuple))
            and any(
                isinstance(v, float) and not math.isfinite(v) for v in expected
            )
        ):
            return "between bound is infinite"
        tolerance = params.get("tolerance")
        if (
            op == "approx"
            and isinstance(tolerance, float)
            and not math.isfinite(tolerance)
        ):
            return "approx tolerance is infinite"
    return None


def machine_review(
    ticket: Ticket,
    dispute: AcceptanceDispute,
    *,
    workspace_root: str | Path,
    rerun_count: int = 3,
    original_status: CheckStatus = CheckStatus.FAIL,
) -> MachineReview:
    """Machine-first adjudication; escalates what it cannot decide.

    - ``flaky``: rerun the criterion ``rerun_count`` times (raw,
      no automatic rerun). Any inconsistency — among the reruns
      or against the original verdict — proves instability and
      quarantines the criterion. Consistent failure disproves
      the claim. Consistent passes after an original failure are
      themselves inconsistent with that verdict, so they also
      quarantine rather than silently flipping the outcome.
    - ``wrong_oracle`` / ``impossible``: decidable only when the
      params are internally contradictory (under the executor's
      own parameter semantics). ``UPHELD`` here means "the
      criterion is provably defective", not "apply the filer's
      requested remedy": remedy choice escalates to the
      adjudicator/human in the coordinator. Whether an expected
      value is *right* is a judgement call and escalates.
    - ``ambiguous``: always escalates; clarity is not machine-
      decidable.

    A checklist that no longer hashes to its frozen value is
    refused with :class:`AppealError` before any rerun: a
    mutated checklist is tampering, not evidence the appeal is
    right, and must never be laundered into an upheld appeal or
    a re-frozen version.
    """
    if (
        not isinstance(rerun_count, int)
        or isinstance(rerun_count, bool)
        or rerun_count < 1
    ):
        raise AppealError("machine review rerun_count must be an int >= 1")
    if (
        ticket.frozen_checklist_hash is not None
        and checklist_hash(ticket) != ticket.frozen_checklist_hash
    ):
        raise AppealError(
            f"ticket {ticket.id}: acceptance checklist no longer matches its "
            "frozen hash; refusing machine review of a mutated checklist"
        )
    criterion = next(
        (c for c in ticket.acceptance_criteria if c.id == dispute.criterion_id), None
    )
    if criterion is None:
        raise AppealError(
            f"ticket {ticket.id} has no criterion {dispute.criterion_id!r} to appeal"
        )
    if dispute.claim_type is ClaimType.FLAKY:
        output = ticket.result.output if ticket.result is not None else ""
        collected: list[CheckStatus] = []
        try:
            for _ in range(rerun_count):
                collected.append(
                    run_check(
                        criterion, Path(workspace_root), output, flaky_rerun=False
                    ).status
                )
        except Exception as exc:
            raise MachineReviewError(
                f"machine review rerun crashed after {len(collected)} "
                f"completed reruns: {type(exc).__name__}: {exc}",
                reruns=len(collected),
            ) from exc
        statuses = tuple(collected)
        status_values = tuple(s.value for s in statuses)
        if len(set(statuses)) > 1 or statuses[0] is not original_status:
            return MachineReview(
                outcome=AppealOutcome.QUARANTINED,
                detail=(
                    f"flaky proven: original verdict {original_status.value}, "
                    f"{rerun_count} reruns gave {list(status_values)}"
                ),
                rerun_statuses=status_values,
                reruns=rerun_count,
            )
        return MachineReview(
            outcome=AppealOutcome.REJECTED,
            detail=(
                f"flaky not reproduced: {rerun_count} reruns consistently "
                f"{status_values[0]}, matching the original verdict"
            ),
            rerun_statuses=status_values,
            reruns=rerun_count,
        )
    if dispute.claim_type in (ClaimType.WRONG_ORACLE, ClaimType.IMPOSSIBLE):
        contradiction = _contradictory_params(criterion)
        if contradiction is not None:
            return MachineReview(
                outcome=AppealOutcome.UPHELD,
                detail=(
                    "criterion expectation is internally contradictory: "
                    f"{contradiction}; the criterion is provably defective, "
                    "but the remedy needs an adjudicator"
                ),
            )
        return MachineReview(
            outcome=AppealOutcome.NEEDS_HUMAN,
            detail=(
                "expectation matches the frozen checklist and is not internally "
                "contradictory; whether it is right needs human judgement"
            ),
        )
    return MachineReview(
        outcome=AppealOutcome.NEEDS_HUMAN,
        detail="ambiguity of a standard is not machine-decidable",
    )


def appeal_stats(disputes: Iterable[AcceptanceDispute]) -> dict[str, Any]:
    """Aggregate dispute counts, false rejections split three ways.

    Everything here is recomputable from the dispute records (and
    mirrored in event payloads), so experiment reports never have
    to merge specification errors, flaky isolations, and genuine
    false rejections into one number.
    """
    disputes = list(disputes)
    by_status = {status.value: 0 for status in DisputeStatus}
    by_claim = {claim.value: 0 for claim in ClaimType}
    false_rejections = {cls.value: 0 for cls in FalseRejectionClass}
    for dispute in disputes:
        by_status[dispute.status.value] += 1
        by_claim[dispute.claim_type.value] += 1
        cls = dispute.false_rejection_class
        if cls is not None:
            false_rejections[cls.value] += 1
    return {
        "filed": len(disputes),
        "by_status": by_status,
        "by_claim_type": by_claim,
        "upheld": by_status[DisputeStatus.UPHELD.value],
        "rejected": by_status[DisputeStatus.REJECTED.value],
        "quarantined": by_status[DisputeStatus.QUARANTINED.value],
        "needs_human": by_status[DisputeStatus.NEEDS_HUMAN.value],
        "budget_exceeded": by_status[DisputeStatus.BUDGET_EXCEEDED.value],
        "false_rejections": false_rejections,
    }


# ---------------------------------------------------------------------------
# Sealed hidden criteria: unsealing for audit after the ticket closes.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HiddenCriterionAudit:
    """One unsealed hidden criterion with its verdict, for audit."""

    criterion_id: str
    description: str
    check_type: str | None
    contains: str | None
    params: dict[str, Any] | None
    status: str
    evidence: str
    evidence_hash: str
    salt: str


@dataclass(frozen=True)
class AuditReport:
    """The unsealed record of a closed ticket's hidden criteria."""

    ticket_id: str
    ticket_status: str
    version: int
    checklist_hash: str
    hidden: tuple[HiddenCriterionAudit, ...]
    unsealed_at: datetime
    # Revealed only here, after the ticket closed, so the salted
    # freeze hash in the log becomes recomputable for audit.
    checklist_salt: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "ticket_status": self.ticket_status,
            "version": self.version,
            "checklist_hash": self.checklist_hash,
            "checklist_salt": self.checklist_salt,
            "unsealed_at": self.unsealed_at.isoformat(),
            "hidden": [
                {
                    "criterion_id": item.criterion_id,
                    "description": item.description,
                    "check_type": item.check_type,
                    "contains": item.contains,
                    "params": copy.deepcopy(item.params),
                    "status": item.status,
                    "evidence": item.evidence,
                    "evidence_hash": item.evidence_hash,
                    "salt": item.salt,
                }
                for item in self.hidden
            ],
        }


def unseal_audit(ticket: Ticket, report: VerificationReport | None) -> AuditReport:
    """Unseal hidden criteria and their verdicts for audit.

    Only after the ticket reaches a terminal state (``DONE``,
    ``CANCELLED``, ``BUDGET_EXCEEDED``): while the ticket is in
    flight — including ``REJECTED`` and ``APPEALED``, where rework
    or adjudication may still follow — unsealing is refused, so
    feedback can never become a probe into hidden expectations.
    ``report`` is the last verification report; hidden criteria
    without a verdict in it are recorded as ``not_judged``.
    """
    if not ticket.is_terminal:
        raise AppealError(
            f"ticket {ticket.id} is {ticket.status.value}, not terminal; "
            "hidden criteria stay sealed until the ticket closes"
        )
    verdicts = {v.check_id: v for v in report.verdicts} if report is not None else {}
    hidden = []
    for criterion in ticket.hidden_criteria:
        verdict = verdicts.get(criterion.id)
        hidden.append(
            HiddenCriterionAudit(
                criterion_id=criterion.id,
                description=criterion.description,
                check_type=criterion.check_type,
                contains=criterion.contains,
                params=(
                    copy.deepcopy(dict(criterion.params))
                    if criterion.params is not None
                    else None
                ),
                status=verdict.status.value if verdict is not None else "not_judged",
                evidence=verdict.evidence if verdict is not None else "",
                evidence_hash=verdict.evidence_hash if verdict is not None else "",
                salt=verdict.salt if verdict is not None else "",
            )
        )
    return AuditReport(
        ticket_id=ticket.id,
        ticket_status=ticket.status.value,
        version=ticket.version,
        checklist_hash=checklist_hash(ticket),
        hidden=tuple(hidden),
        unsealed_at=datetime.now(UTC),
        checklist_salt=getattr(ticket, "checklist_salt", "") or "",
    )
