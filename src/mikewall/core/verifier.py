"""Independent verification against the acceptance checklist.

The worker's self-assessment never counts. A verifier re-checks the
submitted result criterion by criterion, in a separate pass with no
access to the worker's reasoning — only the ticket contract and the
final output. That separation is the point: an executor grading its
own homework will talk itself into passing.

Every criterion gets a three-state verdict (see
:mod:`mikewall.core.checks`): ``PASS``, ``FAIL``, or
``UNVERIFIABLE`` when the check could not be executed at all.
Unverifiable counts as not passed — fail closed — but stays
distinguishable from failure, because "the checklist is broken"
and "the work is wrong" need different responses.

Hidden criteria are judged like any other, but worker-facing
feedback aggregates them to a single count of not-passed items:
per-item detail would turn rework feedback into a probe for
binary-searching the hidden expectations. The full per-item record
(check id, status, evidence, evidence hash) stays in the report
for audit once the ticket is closed.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from mikewall.core.checks import CheckStatus, run_check
from mikewall.core.ticket import AcceptanceCriterion, Ticket


@dataclass(frozen=True)
class CriterionVerdict:
    """Verdict for one acceptance criterion, with audit evidence.

    ``passed`` is ``None`` when the criterion could not be checked
    at all (``UNVERIFIABLE``) — which the report treats as *not
    passed*. Fail closed: unverified must never look like verified.

    ``evidence_hash`` fingerprints ``salt + check id + status +
    evidence`` so a sealed verdict can be matched against the audit
    record later without revealing hidden expectations up front.
    The salt is random per verdict and never written to the event
    log: an unsalted hash of low-entropy evidence (a ``contains``
    value, a number) could be dictionary-attacked offline from the
    log alone. The operator reveals the salt with the audit
    summary when unsealing.
    """

    criterion: AcceptanceCriterion
    status: CheckStatus
    evidence: str
    salt: str = ""

    @property
    def passed(self) -> bool | None:
        return {
            CheckStatus.PASS: True,
            CheckStatus.FAIL: False,
            CheckStatus.UNVERIFIABLE: None,
        }[self.status]

    @property
    def check_id(self) -> str:
        return self.criterion.id

    @property
    def evidence_hash(self) -> str:
        payload = f"{self.salt}|{self.check_id}|{self.status.value}|{self.evidence}"
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class VerificationReport:
    """Per-criterion verdicts plus the overall outcome."""

    verdicts: list[CriterionVerdict]

    @property
    def passed(self) -> bool:
        return bool(self.verdicts) and all(v.status is CheckStatus.PASS for v in self.verdicts)

    @property
    def hidden_not_passed(self) -> int:
        """How many hidden criteria did not pass (fail or unverifiable)."""
        return sum(
            1 for v in self.verdicts if v.criterion.is_hidden and v.status is not CheckStatus.PASS
        )

    def summary(self) -> str:
        """Worker-facing feedback: public detail, hidden count only.

        Public criteria are listed per item with evidence. Hidden
        criteria collapse to one line giving only how many did not
        pass — no descriptions, no expected values, not even how
        many hidden criteria exist in total.
        """
        lines = []
        for verdict in self.verdicts:
            if verdict.criterion.is_hidden:
                continue
            mark = {
                CheckStatus.PASS: "PASS",
                CheckStatus.FAIL: "FAIL",
                CheckStatus.UNVERIFIABLE: "UNVERIFIED",
            }[verdict.status]
            lines.append(f"[{mark}] {verdict.criterion.description} — {verdict.evidence}")
        if self.hidden_not_passed:
            lines.append(f"[HIDDEN] hidden checks not passed: {self.hidden_not_passed}")
        return "\n".join(lines)

    # Explicit alias: summary() is the only text a worker may see.
    def worker_feedback(self) -> str:
        return self.summary()

    def audit_summary(self) -> str:
        """Full per-item record for audit, hidden criteria included.

        Intended for after the ticket closes (or for the operator),
        never as rework feedback to the worker.
        """
        lines = []
        for verdict in self.verdicts:
            visibility = "hidden" if verdict.criterion.is_hidden else "public"
            lines.append(
                f"[{verdict.status.value.upper()}] ({visibility}) "
                f"check {verdict.check_id} "
                f"evidence sha256:{verdict.evidence_hash} salt:{verdict.salt or '-'} — "
                f"{verdict.criterion.description}: {verdict.evidence}"
            )
        return "\n".join(lines)


@runtime_checkable
class Verifier(Protocol):
    """Anything that can judge a submitted ticket against its checklist."""

    def verify(self, ticket: Ticket) -> VerificationReport:
        """Check every acceptance criterion; never trust self-reports."""
        ...


class RuleBasedVerifier:
    """Deterministic verifier executing each criterion's machine check.

    Structured checks (``check_type`` + ``params``) run against
    ``workspace_root`` — the directory the worker's artifacts live
    in; check paths may not escape it. The legacy ``contains`` form
    checks the worker's output text. A criterion with no machine
    check is ``UNVERIFIABLE`` (and therefore fails the ticket
    overall) until an LLM/human verifier is plugged in —
    deliberately strict, so checklists get written in checkable
    form.
    """

    def __init__(self, workspace_root: str | Path | None = None) -> None:
        self.workspace_root = Path(workspace_root) if workspace_root else Path.cwd()

    def verify(self, ticket: Ticket) -> VerificationReport:
        result = ticket.result
        verdicts: list[CriterionVerdict] = []
        for criterion in ticket.acceptance_criteria:
            if result is None:
                verdicts.append(
                    CriterionVerdict(
                        criterion,
                        CheckStatus.FAIL,
                        "ticket has no submitted result",
                        salt=secrets.token_hex(16),
                    )
                )
            elif not result.succeeded:
                verdicts.append(
                    CriterionVerdict(
                        criterion,
                        CheckStatus.FAIL,
                        f"worker failed: {result.error or 'unknown error'}",
                        salt=secrets.token_hex(16),
                    )
                )
            else:
                outcome = run_check(criterion, self.workspace_root, result.output)
                verdicts.append(
                    CriterionVerdict(
                        criterion,
                        outcome.status,
                        outcome.evidence,
                        salt=secrets.token_hex(16),
                    )
                )
        return VerificationReport(verdicts=verdicts)
