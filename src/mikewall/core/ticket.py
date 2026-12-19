"""The closed-loop ticket: Mikewall's unit of work.

A ticket is not a prompt. It is a contract that carries everything a
worker needs to execute *and* everything a verifier needs to check the
result, written down before any work starts:

- ``background`` — why this work exists
- ``scope`` — what may be touched, and what must not be
- ``goal`` — the outcome that counts as done
- ``acceptance_criteria`` — a checklist the result is verified against
- ``constraints`` — hard limits (budget, deadlines, forbidden actions)

The guiding rule is enforced in code: **no acceptance criteria, no
dispatch**. A ticket without a checklist cannot even be constructed,
so "done" can never silently degrade into "the model said so".
"""

from __future__ import annotations

import copy
import secrets
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from mikewall.core.budget import Budget
from mikewall.errors import MikewallError


class TicketStatus(StrEnum):
    """Lifecycle states of a ticket.

    Happy path::

        DRAFT -> READY -> DISPATCHED -> RUNNING -> SUBMITTED
              -> VERIFYING -> DONE

    A failed verification moves the ticket to ``REJECTED``, from which
    it can be sent back to ``READY`` for rework, or to ``APPEALED``
    when the checklist itself is disputed (see
    :mod:`mikewall.core.appeal`). An appeal resolves to ``DONE``
    (upheld or quarantined and the re-judged delivery passes),
    ``READY`` (upheld but the delivery still fails the revised
    checklist), or back to ``REJECTED`` (appeal not upheld). Any
    non-terminal state may be ``CANCELLED``. Crossing the declared
    budget moves the ticket to the terminal ``BUDGET_EXCEEDED``
    state: it is never verified or released as done (see
    :mod:`mikewall.core.budget`). Terminal states cannot be
    appealed.

    ``CONDITIONAL_PASS`` is a distinct terminal state, not ``DONE``:
    every decidable criterion passed, but at least one explicitly
    non-critical criterion was quarantined as flaky and therefore
    was *not* verified. It must never be reported as "all criteria
    passed". A quarantined critical criterion (the default) blocks
    release entirely and the ticket is ``REJECTED`` for rework.
    """

    DRAFT = "draft"
    READY = "ready"
    DISPATCHED = "dispatched"
    RUNNING = "running"
    SUBMITTED = "submitted"
    VERIFYING = "verifying"
    DONE = "done"
    CONDITIONAL_PASS = "conditional_pass"
    REJECTED = "rejected"
    APPEALED = "appealed"
    BUDGET_EXCEEDED = "budget_exceeded"
    CANCELLED = "cancelled"


#: Allowed transitions. Anything not listed here is a programming error,
#: not a runtime condition, so it raises instead of being ignored.
_ALLOWED_TRANSITIONS: dict[TicketStatus, frozenset[TicketStatus]] = {
    TicketStatus.DRAFT: frozenset({TicketStatus.READY, TicketStatus.CANCELLED}),
    TicketStatus.READY: frozenset(
        {TicketStatus.DISPATCHED, TicketStatus.BUDGET_EXCEEDED, TicketStatus.CANCELLED}
    ),
    TicketStatus.DISPATCHED: frozenset(
        {TicketStatus.RUNNING, TicketStatus.BUDGET_EXCEEDED, TicketStatus.CANCELLED}
    ),
    TicketStatus.RUNNING: frozenset(
        {TicketStatus.SUBMITTED, TicketStatus.BUDGET_EXCEEDED, TicketStatus.CANCELLED}
    ),
    TicketStatus.SUBMITTED: frozenset(
        {TicketStatus.VERIFYING, TicketStatus.BUDGET_EXCEEDED, TicketStatus.CANCELLED}
    ),
    TicketStatus.VERIFYING: frozenset(
        {
            TicketStatus.DONE,
            TicketStatus.CONDITIONAL_PASS,
            TicketStatus.REJECTED,
            TicketStatus.BUDGET_EXCEEDED,
            TicketStatus.CANCELLED,
        }
    ),
    TicketStatus.REJECTED: frozenset(
        {
            TicketStatus.READY,
            TicketStatus.APPEALED,
            TicketStatus.BUDGET_EXCEEDED,
            TicketStatus.CANCELLED,
        }
    ),
    TicketStatus.APPEALED: frozenset(
        {
            TicketStatus.DONE,
            TicketStatus.CONDITIONAL_PASS,
            TicketStatus.READY,
            TicketStatus.REJECTED,
            TicketStatus.BUDGET_EXCEEDED,
            TicketStatus.CANCELLED,
        }
    ),
    TicketStatus.DONE: frozenset(),
    TicketStatus.CONDITIONAL_PASS: frozenset(),
    TicketStatus.BUDGET_EXCEEDED: frozenset(),
    TicketStatus.CANCELLED: frozenset(),
}


#: Minimum accepted ``checklist_salt`` length. The default is
#: ``secrets.token_hex(16)`` (32 hex chars); an empty or short
#: caller-supplied salt would leave the logged freeze hash
#: dictionary-attackable against low-entropy hidden expectations,
#: so construction refuses it instead of silently weakening the seal.
MIN_CHECKLIST_SALT_LENGTH = 16


class InvalidTransitionError(MikewallError, ValueError):
    """Raised when a ticket is moved between states illegally."""


class Visibility(StrEnum):
    """Who may see an acceptance criterion before delivery.

    ``PUBLIC`` criteria are rendered into the worker's prompt: the
    worker knows exactly what will be checked. ``HIDDEN`` criteria
    exist only on the verifier's side — they guard against a worker
    overfitting the public checklist (hard-coding public expected
    values, fixing only the tested path). Hidden criteria never
    enter the worker prompt or the ticket's public view, and
    feedback about them is aggregated to a count (see
    :class:`mikewall.core.verifier.VerificationReport`).
    """

    PUBLIC = "public"
    HIDDEN = "hidden"


@dataclass(frozen=True)
class AcceptanceCriterion:
    """One checkable item on a ticket's acceptance checklist.

    A criterion carries at most one machine check:

    - ``contains`` (legacy form): the worker's final output must
      contain this substring. This is a weak check, kept for
      compatibility: it is fooled by negation ("not 411 but 412"
      contains "411") and by substrings ("4110" contains "411").
      Prefer a structured check — ``exact_answer`` for a final
      numeric/text answer, ``numeric_assert`` for a number in a
      file — whenever the expected result is known exactly.
    - ``check_type`` + ``params``: a structured executable check
      run by :mod:`mikewall.core.checks` (``exact_answer``,
      ``file_exists``, ``file_hash``, ``json_schema``,
      ``numeric_assert``, ``csv_assert``, ``command_exit``,
      ``pytest_run``).

    Criteria without a machine check are still recorded, but the
    rule-based verifier fails closed on them — an unchecked
    criterion must never count as passed by default. Unknown check
    types and invalid params likewise fail closed at verify time
    (``UNVERIFIABLE``) rather than raising here, so a malformed
    checklist can never crash or silently pass verification.

    ``id`` is the stable handle evidence and appeals refer to; it is
    generated when not supplied. ``visibility`` decides whether the
    worker may see this criterion at all.

    ``critical`` (default ``True``) decides what a flaky
    quarantine means: a quarantined critical criterion blocks
    release (the ticket is rejected for rework, never ``DONE``),
    while a quarantined explicitly non-critical criterion lets
    the ticket close as ``CONDITIONAL_PASS`` — released, but
    explicitly not "all criteria passed". The default is
    critical because an acceptance item the author did not
    explicitly waive must not be silently waived by flakiness.
    Criticality never waives a ``FAIL`` or ``UNVERIFIABLE``
    verdict; it only governs quarantine.
    """

    description: str
    contains: str | None = None
    check_type: str | None = None
    params: Mapping[str, Any] | None = None
    visibility: Visibility = Visibility.PUBLIC
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    critical: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.description, str) or not self.description.strip():
            raise ValueError("acceptance criterion description must not be empty")
        if self.contains is not None and (
            not isinstance(self.contains, str) or self.contains == ""
        ):
            # Empty contains matches every output (vacuous pass);
            # a non-string contains is a malformed checklist.
            raise ValueError("criterion contains must be a non-empty string")
        if self.contains is not None and self.check_type is not None:
            raise ValueError("criterion must use either 'contains' or 'check_type', not both")
        if self.check_type is not None and (
            not isinstance(self.check_type, str) or not self.check_type.strip()
        ):
            raise ValueError("criterion check_type must be a non-empty string or None")
        if self.params is not None and not isinstance(self.params, Mapping):
            raise TypeError("criterion params must be a mapping or None")
        if self.params is not None:
            # Deep-copy so later mutation of the caller's dict — or
            # of nested structures inside it (schema, aggregates) —
            # cannot rewrite a frozen checklist.
            try:
                copied = copy.deepcopy(dict(self.params))
            except RecursionError as exc:
                raise ValueError("criterion params are nested too deeply") from exc
            object.__setattr__(self, "params", copied)
        # Accept the plain strings "public" / "hidden" as a courtesy.
        try:
            object.__setattr__(self, "visibility", Visibility(self.visibility))
        except (ValueError, TypeError) as exc:
            raise ValueError(
                f"criterion visibility must be a Visibility, got {self.visibility!r}"
            ) from exc
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("acceptance criterion id must be a non-empty string")
        if not isinstance(self.critical, bool):
            raise ValueError("acceptance criterion critical must be a bool")

    @property
    def is_hidden(self) -> bool:
        return self.visibility is Visibility.HIDDEN

    def same_rule(self, other: object) -> bool:
        """Whether ``other`` is the same acceptance rule, not just id.

        Identity (``id``) plus every rule-bearing field:
        description, ``contains``, ``check_type``, ``params``
        (deep equality), visibility, and criticality. A verdict
        carrying the right id but a swapped rule — different
        expectation, demoted visibility, waived criticality — is
        not a verdict on this criterion and must be refused, not
        relabelled.
        """
        if not isinstance(other, AcceptanceCriterion):
            return False
        return (
            self.id == other.id
            and self.description == other.description
            and self.contains == other.contains
            and self.check_type == other.check_type
            and dict(self.params or {}) == dict(other.params or {})
            and Visibility(self.visibility) is Visibility(other.visibility)
            and bool(self.critical) is bool(other.critical)
        )

    def public_dict(self) -> dict[str, Any]:
        """Serialize for worker-facing views.

        Hidden criteria serialize to a redacted marker with no
        description, type, or params — safe to embed anywhere.
        """
        if self.is_hidden:
            return {"visibility": Visibility.HIDDEN.value}
        return {
            "id": self.id,
            "description": self.description,
            "contains": self.contains,
            "check_type": self.check_type,
            "params": copy.deepcopy(dict(self.params)) if self.params is not None else None,
            "visibility": Visibility.PUBLIC.value,
            "critical": self.critical,
        }


@dataclass(frozen=True)
class StatusChange:
    """One entry in a ticket's audit trail."""

    from_status: TicketStatus
    to_status: TicketStatus
    note: str
    at: datetime


@dataclass
class TicketResult:
    """What a worker hands back when it finishes (or gives up)."""

    output: str
    succeeded: bool = True
    error: str | None = None
    steps: int = 0
    tool_calls: list[str] = field(default_factory=list)


@dataclass
class Ticket:
    """A closed-loop unit of work dispatched to a worker agent."""

    title: str
    background: str
    scope: str
    goal: str
    acceptance_criteria: list[AcceptanceCriterion]
    constraints: list[str] = field(default_factory=list)
    budget: Budget | None = None
    # Checklist version. An upheld appeal revises the acceptance
    # criteria and bumps this instead of silently rewriting history;
    # the event log keeps every version's freeze hash.
    version: int = 1
    # Set by the coordinator when the checklist is frozen at plan
    # time. run_ticket refuses to dispatch if the checklist no
    # longer hashes to this value: frozen means frozen, not just
    # recorded. (An upheld appeal will re-freeze at a new version.)
    frozen_checklist_hash: str | None = None
    # Per-ticket salt for the checklist hash (see
    # MIN_CHECKLIST_SALT_LENGTH below).
    # mikewall.core.events.checklist_hash). The salt never enters
    # the event log or the worker-facing view while the ticket is
    # in flight, so a logged freeze hash cannot be dictionary-
    # attacked against low-entropy hidden expectations. It is
    # revealed only in the post-terminal audit report. Tickets
    # whose frozen hash was computed before salting (or with a
    # different salt) fail the freeze check closed and must be
    # re-planned; there is no silent unsalted fallback.
    checklist_salt: str = field(default_factory=lambda: secrets.token_hex(16), repr=False)
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    status: TicketStatus = TicketStatus.DRAFT
    result: TicketResult | None = None
    # Worker-facing feedback from the previous verification round,
    # set by the coordinator before an automatic rework dispatch.
    # It is composed only from public per-item evidence plus the
    # hidden not-passed count (VerificationReport.worker_feedback),
    # so rendering it into the next prompt cannot leak hidden
    # expectations. ``None`` on the first run.
    rework_feedback: str | None = None
    history: list[StatusChange] = field(default_factory=list)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        for name in ("title", "background", "scope", "goal"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"ticket {name} must be a non-empty string")
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("ticket id must be a non-empty string")
        # Materialize the checklist: a generator would be exhausted
        # by the duplicate-id scan below and leave the ticket with
        # an empty checklist, bypassing "no checklist, no dispatch".
        # A plain string is iterable too, but it is never a checklist.
        if isinstance(self.acceptance_criteria, (str, bytes)):
            raise TypeError("ticket acceptance_criteria must be a list of criteria")
        try:
            criteria = list(self.acceptance_criteria)
        except TypeError as exc:
            raise TypeError(
                "ticket acceptance_criteria must be an iterable of criteria"
            ) from exc
        for criterion in criteria:
            if not isinstance(criterion, AcceptanceCriterion):
                raise TypeError(
                    "ticket acceptance_criteria must contain only "
                    f"AcceptanceCriterion items, got {type(criterion).__name__}"
                )
        self.acceptance_criteria = criteria
        if not self.acceptance_criteria:
            raise ValueError(
                "ticket must carry at least one acceptance criterion: no checklist, no dispatch"
            )
        # Same materialization for constraints: constraints="abc"
        # would otherwise be read as three one-letter constraints.
        if isinstance(self.constraints, (str, bytes)):
            raise TypeError("ticket constraints must be a list of strings, not a string")
        try:
            constraints = list(self.constraints)
        except TypeError as exc:
            raise TypeError("ticket constraints must be an iterable of strings") from exc
        for constraint in constraints:
            if not isinstance(constraint, str):
                raise TypeError("ticket constraints must contain only strings")
        self.constraints = constraints
        if self.frozen_checklist_hash is not None and (
            not isinstance(self.frozen_checklist_hash, str)
            or not self.frozen_checklist_hash.strip()
        ):
            raise ValueError("ticket frozen_checklist_hash must be a non-empty string or None")
        # A plain-string status (mutated in, or passed at
        # construction) hashes equal to the StrEnum member but
        # breaks every ``.value`` read; coerce or refuse here.
        try:
            self.status = TicketStatus(self.status)
        except (ValueError, TypeError) as exc:
            raise ValueError(
                f"ticket status must be a TicketStatus, got {self.status!r}"
            ) from exc
        # Criterion ids are the handle evidence, quarantine, and
        # appeals refer to. A duplicated id (public or hidden)
        # would let one criterion's quarantine/verdict spill over
        # onto another and could release a ticket whose same-id
        # criterion still fails, so duplicates are refused here.
        seen_ids: set[str] = set()
        for criterion in self.acceptance_criteria:
            if criterion.id in seen_ids:
                raise ValueError(
                    f"duplicate acceptance criterion id {criterion.id!r}: "
                    "criterion ids must be unique within a ticket"
                )
            seen_ids.add(criterion.id)
        if (
            not isinstance(self.checklist_salt, str)
            or len(self.checklist_salt) < MIN_CHECKLIST_SALT_LENGTH
        ):
            raise ValueError(
                "ticket checklist_salt must be a string of at least "
                f"{MIN_CHECKLIST_SALT_LENGTH} characters; an empty or short "
                "salt leaves the checklist freeze hash attackable"
            )
        if self.rework_feedback is not None and not isinstance(self.rework_feedback, str):
            raise TypeError("ticket rework_feedback must be a string or None")
        if self.budget is not None and not isinstance(self.budget, Budget):
            raise TypeError("ticket budget must be a Budget or None")
        if not isinstance(self.version, int) or isinstance(self.version, bool) or self.version < 1:
            raise ValueError("ticket version must be a positive integer")

    def can_transition(self, to_status: TicketStatus | str) -> bool:
        """Whether ``transition(to_status)`` would be allowed now.

        Lets callers that must record the move elsewhere first
        (the coordinator writes the event log before mutating)
        pre-check legality without duplicating the table.
        """
        try:
            target = TicketStatus(to_status)
            current = TicketStatus(self.status)
        except (ValueError, TypeError):
            return False
        return target in _ALLOWED_TRANSITIONS[current]

    def transition(self, to_status: TicketStatus | str, note: str = "") -> None:
        """Move the ticket to ``to_status``, recording the change.

        A plain string naming a status is coerced to the enum, so
        ``ticket.status`` is always a :class:`TicketStatus` and
        ``.value`` reads never break on a string-polluted status.

        Raises:
            InvalidTransitionError: if the move is not in the allowed
                transition table, or ``to_status`` names no status.
        """
        if not isinstance(note, str):
            raise TypeError("transition note must be a string")
        try:
            target = TicketStatus(to_status)
        except (ValueError, TypeError) as exc:
            raise InvalidTransitionError(
                f"ticket {self.id}: {to_status!r} is not a ticket status"
            ) from exc
        # Heal a status mutated to a plain string after construction.
        self.status = TicketStatus(self.status)
        to_status = target
        allowed = _ALLOWED_TRANSITIONS[self.status]
        if to_status not in allowed:
            raise InvalidTransitionError(
                f"ticket {self.id}: {self.status} -> {to_status} is not allowed "
                f"(allowed: {sorted(s.value for s in allowed) or 'none, terminal state'})"
            )
        self.history.append(
            StatusChange(
                from_status=self.status,
                to_status=to_status,
                note=note,
                at=datetime.now(UTC),
            )
        )
        self.status = to_status

    @property
    def is_terminal(self) -> bool:
        """Whether the ticket can no longer change state."""
        return not _ALLOWED_TRANSITIONS[TicketStatus(self.status)]

    @property
    def public_criteria(self) -> list[AcceptanceCriterion]:
        """Criteria the worker is allowed to see."""
        return [c for c in self.acceptance_criteria if not c.is_hidden]

    @property
    def hidden_criteria(self) -> list[AcceptanceCriterion]:
        """Criteria reserved for the verifier."""
        return [c for c in self.acceptance_criteria if c.is_hidden]

    def public_view(self) -> dict[str, Any]:
        """Worker-facing serialization of the ticket contract.

        Contains only public criteria; hidden criteria contribute
        nothing — not even a count — so serializing this view can
        never leak what the hidden checks expect.
        """
        return {
            "id": self.id,
            "title": self.title,
            "background": self.background,
            "scope": self.scope,
            "goal": self.goal,
            "acceptance_criteria": [c.public_dict() for c in self.public_criteria],
            "constraints": list(self.constraints),
            "budget": (
                {
                    "max_steps": self.budget.max_steps,
                    "max_tokens": self.budget.max_tokens,
                    "max_seconds": self.budget.max_seconds,
                }
                if self.budget is not None
                else None
            ),
            "version": self.version,
            "status": TicketStatus(self.status).value,
            "rework_feedback": self.rework_feedback,
        }
