"""Independent verification against the acceptance checklist.

The worker's self-assessment never counts. A verifier re-checks the
submitted result criterion by criterion, in a separate pass with no
access to the worker's reasoning — only the ticket contract and the
final output. That separation is the point: an executor grading its
own homework will talk itself into passing.

Every criterion gets a verdict (see :mod:`mikewall.core.checks`):
``PASS``, ``FAIL``, ``UNVERIFIABLE`` when the check could not be
executed at all, or ``QUARANTINED`` when the check proved flaky
and is isolated out of the verdict. Unverifiable counts as not
passed — fail closed — but stays distinguishable from failure,
because "the checklist is broken" and "the work is wrong" need
different responses. Quarantined counts as neither pass nor
fail, and release then depends on criticality: a quarantined
*critical* criterion (the default, public or hidden) blocks
release — otherwise a worker could toggle a command check
(state file, timing) to manufacture flakiness and quarantine
the checklist out of its own verdict; it must return a
deterministic pass on a rework round (or be dropped/revised by
a human adjudicator) before the ticket can be done. Only
explicitly non-critical quarantined criteria may still release,
and then only as a *conditional* pass
(``VerificationReport.outcome == "conditional_pass"``, ticket
status ``CONDITIONAL_PASS``), never as ``DONE`` and never
reported as all criteria passed. If *every* criterion is
quarantined there is no evidence left and the report does not
pass in any form — no evidence, no release.

Verification is not free: every check execution — the first run
of each criterion and every flaky-detection rerun — costs one
step in the ticket's whole-lifecycle budget account (the same
accounting the baseline runners use), on top of the worker's
steps. Hidden criteria are charged exactly like public ones:
that charge is a deliberate, design-internal increment of the
full loop over baselines that only run public checks, and a
comparison report must break it out rather than treating the
step totals as like-for-like without comment.

The worker's own ``succeeded`` self-report does not gate
verification: checks run (and are charged) whether the worker
declared success, declared failure, or submitted no result at
all — the same rule the guardrail baseline applies, where the
agent's delivery declaration is ignored and the checks decide.
A failed/absent submission is noted in the evidence, but the
verdict comes from the checks against whatever output and
artifacts exist; a worker that wrongly declares failure over a
correct delivery is not convicted by its own declaration. A
report whose check executions pushed consumption over budget
does not pass, and the coordinator closes the ticket as
``BUDGET_EXCEEDED``. The coordinator's cumulative ledger is
authoritative across rework rounds and appeals; the verifier's
own charge here is the single-round view for standalone use.
That standalone charge covers step executions *and* the measured
elapsed time of the verification pass itself, compared against
``max_seconds``. It does **not** cover ``max_tokens``: no token
count reaches the verifier (``TicketResult`` carries none), so a
standalone report cannot trip a token limit — token accounting
exists only in the worker/coordinator ledger, and standalone
users must not read a passing report as token-budget evidence.

Hidden criteria are judged like any other, but worker-facing
feedback aggregates them to a single count of not-passed items:
per-item detail would turn rework feedback into a probe for
binary-searching the hidden expectations. The full per-item record
(check id, status, evidence, evidence hash) stays in the report
for audit once the ticket is closed.
"""

from __future__ import annotations

import hashlib
import math
import secrets
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Protocol, runtime_checkable

from mikewall.core.budget import BudgetLedger
from mikewall.core.checks import CheckStatus, run_check
from mikewall.core.ticket import AcceptanceCriterion, Ticket
from mikewall.errors import MikewallError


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
    # Extra executions spent on this criterion (flaky reruns),
    # charged to the ticket budget by the verifier.
    reruns: int = 0

    @property
    def passed(self) -> bool | None:
        return {
            CheckStatus.PASS: True,
            CheckStatus.FAIL: False,
            CheckStatus.UNVERIFIABLE: None,
            CheckStatus.QUARANTINED: None,
        }[self.status]

    @property
    def quarantined(self) -> bool:
        return self.status is CheckStatus.QUARANTINED

    @property
    def check_id(self) -> str:
        return self.criterion.id

    @property
    def evidence_hash(self) -> str:
        payload = f"{self.salt}|{self.check_id}|{self.status.value}|{self.evidence}"
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class VerificationReport:
    """Per-criterion verdicts plus the overall outcome.

    ``rerun_count`` is the total extra executions verification
    spent (flaky reruns); ``check_executions`` is every check
    execution spent (first runs plus reruns), the step charge
    for this verification pass. ``None`` means the verifier did
    not count executions (custom verifiers); the coordinator
    then assumes one execution per verdict plus reruns.
    ``budget_exceeded_reason`` is set when charging the check
    executions to the ticket budget tripped the circuit
    breaker, in which case the report never passes.
    """

    verdicts: list[CriterionVerdict]
    rerun_count: int = 0
    budget_exceeded_reason: str | None = None
    check_executions: int | None = None
    # Criterion ids isolated out of this verdict by an upheld
    # flaky appeal (auto-quarantined verdicts carry their own
    # status; this records appeal-quarantined ids for audit).
    quarantined_ids: tuple[str, ...] = field(default_factory=tuple)

    @property
    def decidable(self) -> list[CriterionVerdict]:
        """Verdicts that count toward the outcome (not quarantined)."""
        return [v for v in self.verdicts if not v.quarantined]

    @property
    def quarantined(self) -> list[CriterionVerdict]:
        return [v for v in self.verdicts if v.quarantined]

    @property
    def outcome(self) -> str:
        """``"pass"`` | ``"conditional_pass"`` | ``"fail"``.

        ``pass`` means every criterion was checked and passed.
        ``conditional_pass`` means every decidable criterion
        passed but at least one explicitly non-critical criterion
        was quarantined unverified — releasable, but not "all
        criteria passed". Everything else is ``fail``:
        a tripped budget, no verdicts, every criterion
        quarantined (no evidence), any decidable non-pass, or a
        quarantined critical criterion (the default; flaky
        isolation must not be a worker-manufacturable bypass).
        """
        if self.budget_exceeded_reason is not None:
            return "fail"
        decidable = self.decidable
        if not decidable:
            return "fail"
        if any(v.status is not CheckStatus.PASS for v in decidable):
            return "fail"
        if any(v.quarantined and v.criterion.critical for v in self.verdicts):
            return "fail"
        if self.quarantined:
            return "conditional_pass"
        return "pass"

    @property
    def full_pass(self) -> bool:
        """Every criterion checked and passed; nothing quarantined."""
        return self.outcome == "pass"

    @property
    def conditional_pass(self) -> bool:
        """Releasable with non-critical criteria quarantined unverified."""
        return self.outcome == "conditional_pass"

    @property
    def passed(self) -> bool:
        """Releasable: a full pass or a conditional pass.

        Kept as the release gate for existing callers; use
        :attr:`outcome` / :attr:`full_pass` /
        :attr:`conditional_pass` whenever the distinction matters
        (reporting must never call a conditional pass "all
        criteria passed").
        """
        return self.outcome != "fail"

    @property
    def hidden_not_passed(self) -> int:
        """How many hidden criteria did not pass.

        Quarantined hidden criteria count: they block release
        until re-proved, so worker feedback must show that
        something hidden is still outstanding (count only).
        """
        return sum(
            1
            for v in self.verdicts
            if v.criterion.is_hidden and v.status is not CheckStatus.PASS
        )

    def with_quarantined(
        self, criterion_ids: Collection[str], *, reason: str
    ) -> VerificationReport:
        """Return a copy with the given criteria quarantined out.

        Used when an appeal adjudicates a criterion flaky: its
        verdict becomes ``QUARANTINED`` (neither pass nor fail)
        and the outcome is recomputed over the remaining criteria.
        """
        ids = frozenset(criterion_ids)
        verdicts = [
            replace(v, status=CheckStatus.QUARANTINED, evidence=f"{reason} (was: {v.evidence})")
            if v.check_id in ids and not v.quarantined
            else v
            for v in self.verdicts
        ]
        merged = tuple(dict.fromkeys([*self.quarantined_ids, *sorted(ids)]))
        return replace(self, verdicts=verdicts, quarantined_ids=merged)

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
                CheckStatus.QUARANTINED: "QUARANTINED",
            }[verdict.status]
            lines.append(f"[{mark}] {verdict.criterion.description} — {verdict.evidence}")
        if self.hidden_not_passed:
            lines.append(f"[HIDDEN] hidden checks not passed: {self.hidden_not_passed}")
        if self.conditional_pass:
            lines.append(
                "[CONDITIONAL_PASS] released with quarantined non-critical "
                "criteria unverified; not all criteria passed"
            )
        elif any(
            v.quarantined and v.criterion.critical and not v.criterion.is_hidden
            for v in self.verdicts
        ):
            lines.append(
                "[BLOCKED] quarantined critical criteria block release; "
                "they must pass deterministically on rework"
            )
        if self.verdicts and not self.decidable:
            lines.append(
                "[QUARANTINED] every criterion was quarantined as unstable; "
                "no decidable evidence, ticket not released"
            )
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
            criticality = "critical" if verdict.criterion.critical else "non-critical"
            lines.append(
                f"[{verdict.status.value.upper()}] ({visibility}, {criticality}) "
                f"check {verdict.check_id} "
                f"evidence sha256:{verdict.evidence_hash} salt:{verdict.salt or '-'} — "
                f"{verdict.criterion.description}: {verdict.evidence}"
            )
        return "\n".join(lines)


class VerificationError(MikewallError, RuntimeError):
    """Verification crashed part-way; carries executions spent.

    ``check_executions`` counts check executions that completed
    before the crash (first runs plus flaky reruns), so the
    coordinator can charge the partial work and recover the
    ticket instead of leaving it stuck in ``VERIFYING`` /
    ``APPEALED``. The original exception is chained.
    """

    def __init__(self, message: str, *, check_executions: int = 0) -> None:
        super().__init__(message)
        self.check_executions = check_executions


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

    Standalone budget view: check executions are charged as steps
    and this pass's measured elapsed time is charged against
    ``max_seconds``. ``max_tokens`` is *not* covered standalone —
    no token count reaches the verifier; only the coordinator's
    cumulative ledger accounts tokens (see module docstring).
    ``clock`` is injectable so tests can drive the elapsed charge
    deterministically instead of sleeping.
    """

    def __init__(
        self,
        workspace_root: str | Path | None = None,
        *,
        verifier_id: str = "rule-based-verifier",
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.workspace_root = Path(workspace_root) if workspace_root else Path.cwd()
        # Declared identity, so the appeal channel can refuse an
        # adjudicator claiming to be this verifier. This is a
        # declared-id check, not proof of independence: the
        # operator must not wrap the verifier as adjudicator.
        self.verifier_id = verifier_id
        self._clock = clock

    def verify(self, ticket: Ticket) -> VerificationReport:
        started_at = self._clock()
        result = ticket.result
        # A custom worker may submit output=None / non-str; checks
        # assume str, and "" fails them closed instead of crashing.
        raw_output = result.output if result is not None else ""
        output = raw_output if isinstance(raw_output, str) else ""
        if result is None:
            note = "ticket has no submitted result"
        elif not result.succeeded:
            note = f"worker failed: {result.error or 'unknown error'}"
        else:
            note = ""
        verdicts: list[CriterionVerdict] = []
        executions = 0
        for criterion in ticket.acceptance_criteria:
            try:
                outcome = run_check(criterion, self.workspace_root, output)
            except Exception as exc:
                raise VerificationError(
                    f"verification crashed after {executions} completed "
                    f"check executions: {type(exc).__name__}: {exc}",
                    check_executions=executions,
                ) from exc
            executions += 1 + outcome.reruns
            evidence = f"{outcome.evidence} ({note})" if note else outcome.evidence
            verdicts.append(
                CriterionVerdict(
                    criterion,
                    outcome.status,
                    evidence,
                    salt=secrets.token_hex(16),
                    reruns=outcome.reruns,
                )
            )
        rerun_count = sum(v.reruns for v in verdicts)
        elapsed = self._clock() - started_at
        if not math.isfinite(elapsed):
            # Broken clock: fail closed against max_seconds rather
            # than letting NaN compare as "within budget". Use a
            # huge finite sentinel (the ledger rejects inf/NaN).
            elapsed = 1e308
        budget_exceeded_reason = self._charge_executions(
            ticket, executions, elapsed_seconds=max(0.0, elapsed)
        )
        return VerificationReport(
            verdicts=verdicts,
            rerun_count=rerun_count,
            budget_exceeded_reason=budget_exceeded_reason,
            check_executions=executions,
        )

    @staticmethod
    def _charge_executions(
        ticket: Ticket, executions: int, *, elapsed_seconds: float = 0.0
    ) -> str | None:
        """Charge verification consumption to the ticket budget.

        Every execution (first runs and reruns) is verifier-side
        step consumption on top of the worker's steps, and
        ``elapsed_seconds`` is this pass's measured duration,
        charged against ``max_seconds`` — a slow verification
        cannot bypass the time circuit breaker standalone.
        ``max_tokens`` is not charged: no token count reaches the
        verifier (see module docstring), so this view never trips
        a token limit. This is the single-round view: the
        coordinator's cumulative ledger additionally counts earlier
        rounds, worker tokens/time, and appeals, and is
        authoritative when both are present. Returns the trip
        reason, or None when within budget / no budget declared.
        """
        if ticket.budget is None:
            return None
        ledger = BudgetLedger(ticket.budget)
        # One-step invocation floor, matching the coordinator and
        # the baselines: a submitted result reporting 0/invalid
        # steps still cost an invocation. No result at all means
        # no worker invocation to floor in this standalone view.
        if ticket.result is None:
            worker_steps = 0
        else:
            raw = ticket.result.steps
            valid = isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1
            worker_steps = raw if valid else 1
        status = ledger.charge(
            steps=worker_steps + executions,
            elapsed_seconds=elapsed_seconds,
        )
        return None if status.ok else status.exceeded_reason
