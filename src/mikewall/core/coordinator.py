"""The coordinator: plans tickets, dispatches them, closes the loop.

The coordinator owns the ticket lifecycle end to end — it never does
the work itself and never grades it either. Execution belongs to
workers, judgement to the verifier; the coordinator only routes and
records. Keeping those three roles separate is the core architectural
bet of Mikewall.

Given an :class:`~mikewall.core.events.EventLog`, the coordinator
records the whole lifecycle — creation, checklist freeze (salted
hash only, hidden items sealed), every status change, submission
usage, the verdict (public detail, hidden counts only), appeals,
and budget trips — so the run can be audited and replayed
afterwards.

Budget accounting is a whole-lifecycle total account per ticket
(:class:`~mikewall.core.budget.BudgetLedger`): worker steps and
tokens from every rework round, every verification check execution
(first runs and reruns, one step each — hidden criteria charged
exactly like public ones, a deliberate design-internal increment
over public-only baselines that reports must break out), appeal
machine-review reruns, and adjudicator-reported usage accumulate
and never reset between rounds or appeals. Elapsed time is the
sum of measured *active* durations (worker, verification, machine
review, adjudication), excluding idle time between rounds or
while an appeal waits — unlike the baseline runners' wall-clock
meter, and the two must not be compared as if identical. The
coordinator independently charges the worker's self-reported
steps/tokens, so a worker that never meters itself still trips
the breaker. Every worker invocation charges at least the
one-step floor: a self-report of 0, negative, or non-integer
steps is charged as 1 step and flagged ``metering_estimated``
(on the outcome, the ledger, and the events), invalid token
counts charge 0 with the same flag, and a worker crash charges
the floor plus measured elapsed. Steps/tokens are self-reported
and the coordinator cannot verify them — that is the trust
boundary: an experiment harness must fill them from model-API
usage records, not from anything the worker itself claims. An
adjudicator that reports no usage is charged nothing for the
unreported dimensions (no figure is invented) and likewise
flagged estimated. A ticket that trips its budget is closed
as ``BUDGET_EXCEEDED`` and never released as done, however good
the partial output looks.

Rework is capped (``max_rework_rounds``, default 2 — the first
run plus at most two rework rounds, matching the baselines'
1+2 attempts): a dispatch beyond the cap does not run the
worker, does not deliver, records the reason in the log and on
the outcome, and closes the ticket ``CANCELLED``.
``run_ticket`` is the single-round primitive (the eval harness
drives its own rework loop over it); ``run_goal`` — and
``supervise`` on top of it — rework automatically by default:
while the ticket is ``REJECTED`` and rounds remain, the previous
report's worker-facing feedback (public per-item evidence plus
the hidden not-passed count, never hidden detail) is rendered
into the retry prompt and the ticket is redispatched, the same
feedback shape the harness path uses. ``auto_rework=False``
restores single-round ``run_goal``. A conditional pass
(non-critical criteria quarantined, everything else passing)
closes as ``CONDITIONAL_PASS``, not ``DONE``; a quarantined
critical criterion rejects for rework like any failure. The worker's
``succeeded`` self-report never gates verification: checks run
and are charged even on a declared failure or a missing result,
exactly as the guardrail baseline ignores the agent's delivery
declaration.

Crash recovery: a verifier, machine-review, or adjudicator
crash never leaves a ticket stuck in ``VERIFYING``/``APPEALED``.
The crash is logged (``RUN_FAILED``), executions completed
before the crash are charged (unknown consumption is flagged
estimated; adjudicator elapsed time is charged), an undecided
dispute closes as ``error`` — never falsely as rejected — and
the ticket returns to ``REJECTED`` for rework (or closes
``BUDGET_EXCEEDED`` if the crash charge itself tripped the
budget), then the original exception propagates. This includes
``BaseException`` (``KeyboardInterrupt``/``SystemExit`` from a
worker, verifier, machine review, or adjudicator): the failure
is recorded and the ticket recovered to a retryable state
before the interrupt propagates, so Ctrl-C never leaves a
ticket silently stuck in ``RUNNING``/``VERIFYING`` with a log
that disagrees. A verifier report that does not correspond to
the checklist (verdict ids missing, extra, or duplicated, or an
execution count below the verdict count) is likewise refused
through the same recovery path — a malformed report must never
reach ``DONE``.

Event-log writes are ordered before the state mutation they
record wherever the coordinator controls both: if the log
refuses an append (closed, stale writer), the ticket/dispute
state is rolled back to what it was, so the operation can be
retried after the log is fixed instead of leaving state and
log permanently forked.

The coordinator also routes the appeal channel
(:mod:`mikewall.core.appeal`): filing a dispute against a criterion
of a ``REJECTED`` ticket, machine review first, then the
adjudicator for what the machine cannot decide. A checklist that
no longer matches its frozen hash is refused at filing,
adjudication, and re-judgement — never upheld, never re-frozen.
Machine review proving a criterion defective does not auto-apply
the filer's requested remedy; remedy choice escalates to the
adjudicator/human. The workspace is not frozen during an appeal:
the coordinator fingerprints the whole delivery at filing —
result output plus every workspace entry recursively (relative
path, permission bits, content hash). Symlinks are followed and
their target content hashed — inside or outside the workspace —
so editing an external target mid-appeal is detected, with
cycle detection and depth/entry/byte limits on the followed
traversal; a followed tree that exceeds those limits makes the
fingerprint deliberately unstable, so the delivery counts as
changed and a flaky claim escalates to a human instead of
quarantining on unproven evidence. Inside the cache directories
check executions themselves rewrite (``__pycache__``,
``.pytest_cache``, ``.mypy_cache``, ``.ruff_cache``) only known
regenerable file patterns are excluded; every other file there
is fingerprinted like any other, so a data file hidden in a
cache directory cannot be edited mid-appeal unseen.
The comparison happens *before* any machine-review rerun or
re-judgement executes checks, so a check's own side effects are
never mistaken for the appellant changing the delivery; after
machine review the stored fingerprint is refreshed to absorb
rerun side effects, so later changes are still detected. A
flaky claim against a delivery that changed since filing
escalates to a human instead of quarantining on contaminated
evidence, and re-judgement events are marked
``rejudged_after_appeal`` with whether the fingerprint changed,
so a delivery fixed mid-appeal is visible in the record rather
than silently judged as the original. Point
``workspace_root`` at the delivery workspace: fingerprinting a
large tree costs a full recursive hash.

Cross-instance state: a new coordinator sharing the same event log
rebuilds appealed criteria, standing quarantines, refused-duplicate
counts, and the budget ledger from the log, so the
once-per-criterion appeal limit and quarantine state survive a
coordinator restart. Without a shared log that state is in-memory
only and a fresh coordinator starts clean — that boundary is
explicit, not hidden.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import stat
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol, runtime_checkable

from mikewall.core.appeal import (
    AcceptanceDispute,
    Adjudicator,
    AppealDecision,
    AppealError,
    AppealOutcome,
    AuditReport,
    ClaimType,
    DisputeStatus,
    MachineReview,
    RequestedRemedy,
    appeal_stats,
    machine_review,
    tautological_criterion,
    unseal_audit,
)
from mikewall.core.budget import Budget, BudgetLedger, BudgetStatus, BudgetUsage
from mikewall.core.checks import CheckStatus, validate_criterion_spec
from mikewall.core.events import EventLog, EventType, checklist_hash
from mikewall.core.snapshot import WorkspaceDiff, diff_snapshots, snapshot_workspace
from mikewall.core.ticket import AcceptanceCriterion, Ticket, TicketResult, TicketStatus
from mikewall.core.verifier import (
    CriterionVerdict,
    RuleBasedVerifier,
    VerificationReport,
    Verifier,
)
from mikewall.core.worker import Worker, WorkerRun
from mikewall.errors import MikewallError


class VerificationContractError(MikewallError, ValueError):
    """A verifier report does not correspond to the checklist.

    Raised (after crash recovery, so the ticket is not stuck
    ``VERIFYING``) when verdict ids are missing/extra/duplicated
    against the frozen checklist, a verdict is malformed, or the
    reported execution count is impossible (negative, or below
    one execution per verdict). Independent verification is the
    core claim; the coordinator validates the report's structure
    instead of trusting any verifier implementation blindly.
    """


@dataclass
class TicketOutcome:
    """Everything known about one ticket after a full lifecycle run.

    ``metering_estimated`` mirrors the budget ledger flag: part
    of the consumption is a known lower bound (invalid/crashed
    self-report charged at the floor), not a measured figure.
    ``failure_reason`` records why a run was refused without
    dispatch (rework cap, exhausted budget), else ``None``.
    """

    ticket: Ticket
    run: WorkerRun
    report: VerificationReport
    metering_estimated: bool = False
    failure_reason: str | None = None
    # Pre-existing vs. produced-this-run workspace diff, when the
    # coordinator was given a workspace_root to snapshot. None
    # means not snapshotted: the report must not claim which
    # files this run produced.
    workspace_diff: WorkspaceDiff | None = None

    @property
    def passed(self) -> bool:
        """Releasable: full pass or conditional pass (see report)."""
        return self.report.passed

    @property
    def full_pass(self) -> bool:
        return self.report.full_pass

    @property
    def conditional_pass(self) -> bool:
        return self.report.conditional_pass


@runtime_checkable
class Coordinator(Protocol):
    """Anything that turns goals into verified ticket outcomes."""

    def run_ticket(self, ticket: Ticket) -> TicketOutcome:
        """Dispatch one ticket and verify the result."""
        ...


def _clamped_count(value: object) -> int:
    """A self-reported count, clamped to a non-negative int."""
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(0, value)


def _clamped_elapsed(value: object) -> float:
    """A snapshot elapsed value, clamped to a finite non-negative float.

    A tampered snapshot must not crash restore (BudgetUsage now rejects
    non-finite values) nor silently clear the clock: ``inf`` becomes a
    huge finite value so the time budget trips, NaN/negative/non-numeric
    become 0 (the caller marks metering estimated in that case).
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    try:
        elapsed = float(value)
    except OverflowError:  # huge int snapshot
        return 1e308
    if elapsed != elapsed or elapsed < 0:  # NaN or negative
        return 0.0
    if elapsed == float("inf"):
        return 1e308
    return elapsed


def _reported_count(value: object, *, minimum: int) -> tuple[int, bool]:
    """Validate a self-reported count; return (charge, estimated).

    A valid int at or above ``minimum`` charges as reported. An
    invalid report (non-int, bool, below the minimum — including
    a worker claiming 0 steps for an invocation that plainly
    happened) charges the ``minimum`` floor and flags the
    metering estimated, matching the baseline runners' salvage
    rule so group A and groups B/D keep the same ledger.
    """
    if isinstance(value, int) and not isinstance(value, bool) and value >= minimum:
        return value, False
    return minimum, True


#: Cache directories whose *known regenerable files* are excluded
#: from the appeal delivery fingerprint: check executions
#: themselves rewrite them (bytecode, pytest cache), so hashing
#: those files would flag every rerun as a delivery change. The
#: directories are never excluded wholesale — a file that does
#: not match the conservative whitelist in
#: :func:`_is_regenerable_cache_file` is fingerprinted like any
#: other workspace file, at any depth, so a data file hidden in
#: a cache directory cannot be edited mid-appeal unseen.
_FINGERPRINT_CACHE_DIRS = frozenset(
    {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
)

#: Limits on the followed-symlink part of the fingerprint. A
#: symlink may point anywhere (a huge external tree, a cycle), so
#: following it is budgeted: exceeding any limit marks the
#: fingerprint deliberately unstable (see
#: ``_delivery_fingerprint``), which reads as "delivery changed"
#: and escalates a flaky claim to a human — fail-closed rather
#: than quarantining on a delivery that could not be proven
#: unchanged. The real workspace tree itself is not budgeted.
_FINGERPRINT_FOLLOW_MAX_ENTRIES = 100_000
_FINGERPRINT_FOLLOW_MAX_BYTES = 512 * 1024 * 1024
_FINGERPRINT_FOLLOW_MAX_DEPTH = 64

#: A cache version subdirectory (mypy ``3.12``, ruff ``0.17.7``).
_CACHE_VERSION_DIR_RE = re.compile(r"\d+\.\d+(?:\.\d+)?(?:[.\-+].*)?")


def _is_cache_version_dir(name: str) -> bool:
    return _CACHE_VERSION_DIR_RE.fullmatch(name) is not None


def _is_regenerable_cache_file(
    cache_dir: str, parent_parts: tuple[str, ...], name: str
) -> bool:
    """Whether a regular file inside a cache dir is known-regenerable.

    Conservative whitelist, by cache directory and position
    inside it (``parent_parts`` is the file's directory relative
    to the cache root). Anything not listed — an unrecognised
    name, an unexpected nesting level — returns ``False`` and is
    fingerprinted. Only regular files qualify; symlinks are
    always followed and hashed, whatever they are named.
    """
    if cache_dir == "__pycache__":
        return not parent_parts and name.endswith((".pyc", ".pyo"))
    if cache_dir == ".pytest_cache":
        if not parent_parts:
            return name in {"CACHEDIR.TAG", ".gitignore", "README.md"}
        return parent_parts == ("v", "cache")
    if cache_dir == ".mypy_cache":
        if not parent_parts:
            return name == ".gitignore"
        return _is_cache_version_dir(parent_parts[0]) and name.endswith(
            (".data.json", ".meta.json")
        )
    if cache_dir == ".ruff_cache":
        if not parent_parts:
            return name in {"CACHEDIR.TAG", ".gitignore"}
        return (
            len(parent_parts) == 1
            and _is_cache_version_dir(parent_parts[0])
            and name.isdigit()
        )
    return False


def _is_cache_intermediate_dir(cache_dir: str, parts: tuple[str, ...]) -> bool:
    """Whether a directory inside a cache dir is pure scaffolding.

    Known intermediate directories (pytest's ``v/cache``, a
    mypy/ruff version directory and the package directories
    under it) carry no fingerprint entry of their own, so cache
    regeneration creating them is not a delivery change; their
    contents are still judged file by file. Any other directory
    inside a cache dir is fingerprinted normally.
    """
    if cache_dir == ".pytest_cache":
        return parts in {("v",), ("v", "cache")}
    if cache_dir == ".mypy_cache":
        return bool(parts) and _is_cache_version_dir(parts[0])
    if cache_dir == ".ruff_cache":
        return len(parts) == 1 and _is_cache_version_dir(parts[0])
    return False


class SimpleCoordinator:
    """Sequential coordinator: dispatch -> execute -> verify -> close."""

    def __init__(
        self,
        worker: Worker,
        verifier: Verifier | None = None,
        event_log: EventLog | None = None,
        adjudicator: Adjudicator | None = None,
        *,
        appeal_rerun_count: int = 3,
        max_rework_rounds: int = 2,
        workspace_root: str | Path | None = None,
    ) -> None:
        self.worker = worker
        # When set, the workspace is snapshotted before the first
        # dispatch and diffed after each worker round, separating
        # pre-existing files from what this run created/modified/
        # deleted (see mikewall.core.snapshot for the boundary).
        self.workspace_root = Path(workspace_root) if workspace_root else None
        self._workspace_before: dict[str, object] = {}
        self._workspace_diffs: dict[str, WorkspaceDiff] = {}
        self.verifier = verifier or RuleBasedVerifier()
        self.event_log = event_log
        if adjudicator is not None and adjudicator is self.verifier:
            # Separation of duties: whoever judged the delivery
            # must not judge the dispute about that judgement.
            raise AppealError(
                "adjudicator must be a separate role from the verifier; "
                "the same object cannot hold both"
            )
        self.adjudicator = adjudicator
        if (
            not isinstance(appeal_rerun_count, int)
            or isinstance(appeal_rerun_count, bool)
            or appeal_rerun_count < 1
        ):
            raise AppealError("appeal_rerun_count must be an int >= 1")
        self.appeal_rerun_count = appeal_rerun_count
        if (
            not isinstance(max_rework_rounds, int)
            or isinstance(max_rework_rounds, bool)
            or max_rework_rounds < 0
        ):
            raise AppealError("max_rework_rounds must be an int >= 0")
        # First run + at most this many rework rounds (default
        # 2, i.e. 1+2 attempts, matching the baselines).
        self.max_rework_rounds = max_rework_rounds
        self._rounds: dict[str, int] = {}
        self._metering_estimated: dict[str, bool] = {}
        self._disputes: dict[str, list[AcceptanceDispute]] = {}
        self._quarantined: dict[str, set[str]] = {}
        self._last_reports: dict[str, VerificationReport] = {}
        self._appeal_refused: dict[str, int] = {}
        self._ledgers: dict[str, BudgetLedger] = {}
        self._ledger_seeded: set[str] = set()
        # Delivery fingerprints keyed by (ticket_id, dispute_id):
        # dispute ids are caller-supplied and may repeat across
        # tickets; a bare dispute-id key would let one ticket's
        # fingerprint overwrite another's.
        self._fingerprints: dict[tuple[str, str], str] = {}
        # Filed-dispute field snapshots, same key: adjudication
        # executes the dispute as filed, so post-filing mutation
        # of criterion/remedy/claim/filer is refused, not obeyed.
        self._dispute_snapshots: dict[tuple[str, str], tuple[str, str, str, str]] = {}
        # Latest checklist freeze hash seen in the event log per
        # ticket, so checklist integrity is judged against the
        # log's record, not only the ticket's mutable field.
        self._freeze_hashes: dict[str, str] = {}
        self._restored_seq: dict[str, int] = {}
        self._verdict_statuses: dict[str, dict[str, str]] = {}
        self._hidden_not_passed: dict[str, int] = {}
        # Per-ticket locks serializing the appeal channel
        # (file / resolve / adjudicate) on this coordinator:
        # the appealed-check, adjudication, and state landing
        # must be one critical section, or two threads resolving
        # the same dispute both pass the check and both write
        # APPEAL_RESOLVED. RLock so an adjudicator callback that
        # re-enters on the same thread does not self-deadlock.
        # This serializes one coordinator instance; two
        # coordinators sharing a log still rely on the log's
        # append lock for chain integrity.
        self._ticket_locks: dict[str, threading.RLock] = {}
        self._ticket_locks_guard = threading.Lock()

    def _capture_workspace_diff(self, ticket: Ticket) -> WorkspaceDiff | None:
        """Diff the workspace now against the pre-dispatch snapshot."""
        if self.workspace_root is None:
            return None
        before = self._workspace_before.get(ticket.id)
        if before is None:
            return None
        diff = diff_snapshots(before, snapshot_workspace(self.workspace_root))  # type: ignore[arg-type]
        self._workspace_diffs[ticket.id] = diff
        return diff

    def _ticket_lock(self, ticket_id: str) -> threading.RLock:
        with self._ticket_locks_guard:
            lock = self._ticket_locks.get(ticket_id)
            if lock is None:
                lock = threading.RLock()
                self._ticket_locks[ticket_id] = lock
            return lock

    # -- event helpers -------------------------------------------------

    def _emit(self, ticket: Ticket, type_: EventType, payload: dict | None = None) -> None:
        if self.event_log is not None:
            event = self.event_log.append(ticket.id, type_, payload or {})
            # Our own events are already reflected in memory; the
            # restore watermark must not replay them as foreign.
            self._restored_seq[ticket.id] = max(
                self._restored_seq.get(ticket.id, 0), event.seq
            )
            if type_ is EventType.CHECKLIST_FROZEN and payload:
                freeze_hash = payload.get("checklist_hash")
                if isinstance(freeze_hash, str):
                    self._freeze_hashes[ticket.id] = freeze_hash

    def _transition(self, ticket: Ticket, to_status: TicketStatus, note: str = "") -> None:
        # Log first, mutate second: if the append fails (closed
        # log, stale writer) the ticket is exactly as it was and
        # the operation can be retried, instead of state and log
        # forking with the ticket stuck mid-lifecycle. Legality
        # is pre-checked so a refused transition writes nothing.
        if not isinstance(note, str):
            raise TypeError("transition note must be a string")
        from_status = TicketStatus(ticket.status)
        if not ticket.can_transition(to_status):
            # Delegate to transition() for the canonical error.
            ticket.transition(to_status, note=note)
            return  # pragma: no cover - transition() raised above
        self._emit(
            ticket,
            EventType.STATUS_CHANGED,
            {"from": from_status.value, "to": to_status.value, "note": note},
        )
        ticket.transition(to_status, note=note)

    @staticmethod
    def _quarantine_id_hash(ticket: Ticket, criterion_id: str) -> str:
        """Salted hash naming a hidden criterion in the log.

        Quarantine events for hidden criteria carry this instead
        of the criterion id, so the log cannot enumerate the
        sealed checklist; a coordinator holding the ticket (and
        its salt) can still match the hash back to the criterion
        when restoring standing quarantines after a restart.
        """
        salt = getattr(ticket, "checklist_salt", "")
        return hashlib.sha256(f"{salt}|quarantine|{criterion_id}".encode()).hexdigest()

    def _emit_quarantine(
        self,
        ticket: Ticket,
        criterion: AcceptanceCriterion,
        *,
        source: str,
        dispute_id: str | None = None,
        lifted: bool = False,
        fresh_status: str | None = None,
    ) -> None:
        """Record a quarantine (or its lifting) without unsealing.

        Public criteria are named by id; hidden criteria only by
        salted id hash — never the id itself.
        """
        payload: dict = {"source": source, "version": ticket.version}
        if criterion.is_hidden:
            payload["hidden"] = True
            payload["criterion_id_hash"] = self._quarantine_id_hash(ticket, criterion.id)
        else:
            payload["criterion_id"] = criterion.id
        if dispute_id is not None:
            payload["dispute_id"] = dispute_id
        if lifted:
            payload["lifted"] = True
        if fresh_status is not None:
            payload["fresh_status"] = fresh_status
        self._emit(ticket, EventType.CRITERION_QUARANTINED, payload)

    def _record_creation(self, ticket: Ticket) -> None:
        if ticket.frozen_checklist_hash is None:
            ticket.frozen_checklist_hash = checklist_hash(ticket)
        self._emit(
            ticket,
            EventType.TICKET_CREATED,
            {"title": ticket.title, "version": ticket.version},
        )
        # Freeze: the salted hash covers hidden items without
        # revealing them; only the public count is recorded. An
        # already-frozen hash is recorded as-is, never recomputed
        # over a possibly mutated checklist.
        self._emit(
            ticket,
            EventType.CHECKLIST_FROZEN,
            {
                "version": ticket.version,
                "checklist_hash": ticket.frozen_checklist_hash,
                "public_count": len(ticket.public_criteria),
            },
        )

    # -- cross-instance restore ----------------------------------------

    def _restore(self, ticket: Ticket | None, ticket_id: str) -> None:
        """Rebuild per-ticket state from the shared event log.

        Merges events this coordinator has not seen (by sequence
        watermark): filed disputes (as placeholders until the
        original dispute object is presented), dispute outcomes,
        standing quarantines, refused duplicates, last public
        verdict statuses, and budget-ledger snapshots. Without an
        event log there is nothing to restore and state is
        in-memory only.
        """
        if self.event_log is None:
            return
        # Adopt anything another writer appended to the shared
        # file first, so this coordinator neither misses foreign
        # events nor is refused as a stale writer on its next
        # append. A closed log surfaces here as EventLogError
        # before any state is touched.
        self.event_log.refresh()
        watermark = self._restored_seq.get(ticket_id, 0)
        for event in self.event_log.events_since(ticket_id, watermark):
            watermark = max(watermark, event.seq)
            payload = event.payload
            if event.type is EventType.CHECKLIST_FROZEN:
                freeze_hash = payload.get("checklist_hash")
                if isinstance(freeze_hash, str):
                    self._freeze_hashes[ticket_id] = freeze_hash
            if payload.get("metering_estimated"):
                self._metering_estimated[ticket_id] = True
            if (
                event.type is EventType.STATUS_CHANGED
                and payload.get("to") == TicketStatus.DISPATCHED.value
            ):
                self._rounds[ticket_id] = self._rounds.get(ticket_id, 0) + 1
            snapshot = payload.get("budget_usage")
            if ticket is not None and isinstance(snapshot, dict):
                ledger = self._ledger(ticket)
                if ledger is not None:
                    ledger.restore(
                        BudgetUsage(
                            steps=_clamped_count(snapshot.get("steps")),
                            tokens=_clamped_count(snapshot.get("tokens")),
                            elapsed_seconds=_clamped_elapsed(snapshot.get("elapsed_seconds")),
                            metering_estimated=bool(
                                snapshot.get("metering_estimated")
                            ),
                        )
                    )
                    if snapshot.get("metering_estimated"):
                        self._metering_estimated[ticket_id] = True
                    self._ledger_seeded.add(ticket_id)
            if event.type is EventType.APPEAL_FILED:
                if payload.get("refused"):
                    self._appeal_refused[ticket_id] = (
                        self._appeal_refused.get(ticket_id, 0) + 1
                    )
                elif payload.get("dispute_id"):
                    disputes = self._disputes.setdefault(ticket_id, [])
                    if all(d.id != payload["dispute_id"] for d in disputes):
                        try:
                            placeholder = AcceptanceDispute(
                                ticket_id=ticket_id,
                                criterion_id=str(payload.get("criterion_id") or "?"),
                                claim_type=ClaimType(
                                    str(payload.get("claim_type") or "wrong_oracle")
                                ),
                                evidence=str(payload.get("evidence") or "redacted"),
                                requested_remedy=RequestedRemedy(
                                    str(
                                        payload.get("requested_remedy")
                                        or "revise_expectation"
                                    )
                                ),
                                filed_by=str(payload.get("filed_by") or "unknown"),
                                id=str(payload["dispute_id"]),
                            )
                        except (AppealError, ValueError):
                            placeholder = None
                        if placeholder is not None:
                            disputes.append(placeholder)
                    fingerprint = payload.get("delivery_fingerprint")
                    if isinstance(fingerprint, str):
                        self._fingerprints[(ticket_id, str(payload["dispute_id"]))] = (
                            fingerprint
                        )
            elif event.type is EventType.APPEAL_RESOLVED:
                outcome = payload.get("outcome")
                for dispute in self._disputes.get(ticket_id, []):
                    if dispute.id == payload.get("dispute_id") and outcome:
                        with contextlib.suppress(ValueError):
                            dispute.status = DisputeStatus(str(outcome))
                        if payload.get("adjudicator_id"):
                            dispute.adjudicator_id = str(payload["adjudicator_id"])
            elif event.type is EventType.CRITERION_QUARANTINED:
                criterion_id = payload.get("criterion_id")
                if not criterion_id and payload.get("criterion_id_hash") and ticket is not None:
                    # Hidden criterion, named by salted id hash
                    # only; match it back against this ticket's
                    # checklist. Without the ticket object the
                    # standing quarantine cannot be restored —
                    # the seal is not weakened for bookkeeping.
                    for criterion in ticket.acceptance_criteria:
                        if self._quarantine_id_hash(ticket, criterion.id) == payload[
                            "criterion_id_hash"
                        ]:
                            criterion_id = criterion.id
                            break
                if criterion_id:
                    standing = self._quarantined.setdefault(ticket_id, set())
                    if payload.get("lifted"):
                        standing.discard(str(criterion_id))
                    else:
                        standing.add(str(criterion_id))
            elif event.type is EventType.VERDICT_RECORDED:
                statuses = self._verdict_statuses.setdefault(ticket_id, {})
                for item in payload.get("public") or []:
                    if isinstance(item, dict) and item.get("check_id"):
                        statuses[str(item["check_id"])] = str(item.get("status") or "")
                if isinstance(payload.get("hidden_not_passed"), int):
                    self._hidden_not_passed[ticket_id] = payload["hidden_not_passed"]
                for criterion_id in payload.get("quarantined") or []:
                    self._quarantined.setdefault(ticket_id, set()).add(str(criterion_id))
        self._restored_seq[ticket_id] = watermark

    # -- budget ledger ---------------------------------------------------

    def _ledger(self, ticket: Ticket, *, seed_result: bool = False) -> BudgetLedger | None:
        if ticket.budget is None:
            return None
        ledger = self._ledgers.get(ticket.id)
        if ledger is None:
            ledger = BudgetLedger(ticket.budget)
            self._ledgers[ticket.id] = ledger
        else:
            ledger.budget = ticket.budget
        if seed_result and ticket.id not in self._ledger_seeded:
            # Ticket built and run outside this coordinator: its
            # last worker round is consumption the account must
            # include before charging appeals against it.
            self._ledger_seeded.add(ticket.id)
            if ticket.result is not None:
                # A submitted result cost at least one invocation,
                # even if it self-reports 0/invalid steps; its
                # token consumption is unknown to this coordinator,
                # so the seeded account is estimated.
                steps, _ = _reported_count(ticket.result.steps, minimum=1)
                ledger.charge(steps=steps, metering_estimated=True)
                self._metering_estimated[ticket.id] = True
        return ledger

    def budget_usage(self, ticket_id: str) -> BudgetUsage | None:
        """Cumulative budget account for a ticket, if one exists."""
        ledger = self._ledgers.get(ticket_id)
        return ledger.usage if ledger is not None else None

    def _charge(
        self,
        ticket: Ticket,
        *,
        steps: int = 0,
        tokens: int = 0,
        elapsed_seconds: float = 0.0,
        metering_estimated: bool = False,
    ) -> BudgetStatus | None:
        if metering_estimated:
            self._metering_estimated[ticket.id] = True
        ledger = self._ledger(ticket)
        if ledger is None:
            return None
        return ledger.charge(
            steps=steps,
            tokens=tokens,
            elapsed_seconds=max(0.0, elapsed_seconds),
            metering_estimated=metering_estimated,
        )

    def _is_metering_estimated(self, ticket: Ticket) -> bool:
        ledger = self._ledgers.get(ticket.id)
        return bool(
            self._metering_estimated.get(ticket.id)
            or (ledger is not None and ledger.usage.metering_estimated)
        )

    def _budget_payload(self, ticket: Ticket) -> dict:
        ledger = self._ledgers.get(ticket.id)
        return {"budget_usage": ledger.usage.as_dict()} if ledger is not None else {}

    # -- guards ----------------------------------------------------------

    @staticmethod
    def _validate_filable_dispute(dispute: AcceptanceDispute) -> None:
        """Refuse a dispute that cannot be filed, before any mutation.

        Construction already coerces the enum fields, but a
        dispute mutated afterwards must fail here — with
        :class:`AppealError`, before registration or any event —
        not halfway through filing. Only ``OPEN`` is filable.
        """
        try:
            dispute.claim_type = ClaimType(dispute.claim_type)
            dispute.requested_remedy = RequestedRemedy(dispute.requested_remedy)
            dispute.status = DisputeStatus(dispute.status)
        except (ValueError, TypeError) as exc:
            raise AppealError(f"invalid dispute field: {exc}") from exc
        if dispute.status is not DisputeStatus.OPEN:
            raise AppealError(
                f"dispute {dispute.id} is {dispute.status.value}, not open; "
                "only an open dispute can be filed"
            )

    @staticmethod
    def _validate_specs(ticket: Ticket) -> None:
        """Refuse illegal structured check specs before dispatch.

        A malformed spec (unknown check type, bad params, vacuous
        check) is knowable before any work runs; dispatching a
        worker against it would burn budget to reach a foregone
        ``UNVERIFIABLE``. Public problems are named by criterion
        id; hidden problems are counted only, so the refusal
        cannot unseal the hidden checklist.
        """
        public_problems: list[str] = []
        hidden_problems = 0
        for criterion in ticket.acceptance_criteria:
            problem = validate_criterion_spec(criterion)
            if problem is None:
                continue
            if criterion.is_hidden:
                hidden_problems += 1
            else:
                public_problems.append(f"{criterion.id}: {problem}")
        if public_problems or hidden_problems:
            parts = public_problems
            if hidden_problems:
                parts = [*parts, f"{hidden_problems} hidden criterion spec(s) invalid"]
            raise ValueError(
                "invalid acceptance check spec(s), refusing to dispatch: "
                + "; ".join(parts)
            )

    @staticmethod
    def _validate_unique_ids(ticket: Ticket) -> None:
        ids = [c.id for c in ticket.acceptance_criteria]
        if len(set(ids)) != len(ids):
            raise AppealError(
                f"ticket {ticket.id}: duplicate acceptance criterion ids; refusing"
            )

    def _log_freeze_hash(self, ticket: Ticket) -> str | None:
        """The latest freeze hash the event log recorded, if any."""
        cached = self._freeze_hashes.get(ticket.id)
        if cached is not None:
            return cached
        if self.event_log is None:
            return None
        latest: str | None = None
        for event in self.event_log.events(ticket.id):
            if event.type is EventType.CHECKLIST_FROZEN:
                freeze_hash = event.payload.get("checklist_hash")
                if isinstance(freeze_hash, str):
                    latest = freeze_hash
        if latest is not None:
            self._freeze_hashes[ticket.id] = latest
        return latest

    def _checklist_intact(self, ticket: Ticket) -> bool:
        """Whether the checklist still matches its freeze record.

        Judged against the event log's freeze hash when the log
        has one: rewriting the criteria *and* recomputing
        ``ticket.frozen_checklist_hash`` in-process does not fool
        the check, because the log recorded the original hash
        before work started. The ticket field must agree too.
        Without a log (or a freeze event) the field alone decides.
        A checklist mutated before its first freeze was recorded
        is indistinguishable from the original — that is the
        constructing operator's trust domain, stated plainly.
        """
        current = checklist_hash(ticket)
        if (
            ticket.frozen_checklist_hash is not None
            and current != ticket.frozen_checklist_hash
        ):
            return False
        log_hash = self._log_freeze_hash(ticket)
        return log_hash is None or current == log_hash

    def _require_intact_checklist(
        self, ticket: Ticket, dispute: AcceptanceDispute | None = None
    ) -> None:
        """Refuse (and log) when the checklist was mutated post-freeze.

        Tampering is never evidence an appeal is right: no version
        bump, no re-freeze, no re-judgement of the mutated list.
        """
        if self._checklist_intact(ticket):
            return
        if dispute is not None:
            self._emit(
                ticket,
                EventType.APPEAL_RESOLVED,
                {
                    "dispute_id": dispute.id,
                    "criterion_id": dispute.criterion_id,
                    "outcome": "refused",
                    "refusal_reason": "checklist_hash_mismatch",
                    "version": ticket.version,
                },
            )
        raise AppealError(
            f"ticket {ticket.id}: acceptance checklist no longer matches its "
            "frozen hash; refusing to proceed with a mutated checklist"
        )

    def _delivery_fingerprint(self, ticket: Ticket) -> str:
        """Fingerprint the whole delivery an appeal will re-judge.

        Covers the result output and *every* entry in the
        workspace tree recursively — relative path, permission
        bits, and content hash for files; kind and mode for
        directories and other entries — not only files the
        checklist names, so a mid-appeal edit to an unnamed data
        file a command check reads is detected too.

        Symlinks are followed and their target content hashed
        (file content and permission bits; directories
        recursively), whether the target sits inside or outside
        the workspace, so editing an external target mid-appeal
        is detected without penalising a legitimate link. The
        followed traversal is budgeted (depth, entry count, byte
        count): a branch that exceeds a limit is pruned, marked,
        and makes the whole fingerprint deliberately unstable —
        it differs on every computation, so the delivery counts
        as changed and a flaky claim escalates to a human rather
        than quarantining on evidence that could not be proven
        unchanged. A directory cycle (a link back to an ancestor)
        is marked deterministically and not descended: the
        ancestor's contents are already hashed through the
        ancestor path, so a change reachable through the cycle
        is still detected, and an unchanged cycle is no false
        positive. Broken or looping links are marked by target
        and error; creating the target later changes the
        fingerprint. Cache-pattern exclusions do not apply under
        a followed link — everything there is hashed.

        Inside a real cache directory (``_FINGERPRINT_CACHE_DIRS``)
        only the known regenerable file patterns of
        :func:`_is_regenerable_cache_file` are excluded, which
        check executions themselves rewrite; every other file
        there is hashed with its permission bits, so hiding a
        data file in a cache directory does not hide its edits.

        Only the salted fingerprint is recorded — never paths or
        content — so hidden references stay sealed. The workspace
        is not frozen; this detects change, it does not prevent
        it. Callers compare *before* executing any
        rerun/re-judgement checks, so check side effects are
        never read as appellant edits.
        """
        root = Path(getattr(self.verifier, "workspace_root", Path.cwd()))
        digest = hashlib.sha256()
        salt = getattr(ticket, "checklist_salt", "") or ""
        digest.update(f"{salt}\0".encode())
        output = ticket.result.output if ticket.result is not None else None
        digest.update(f"output\0{output!r}\0".encode())
        try:
            root_lstat = root.lstat()
            root_stat = root.stat()
        except OSError:
            digest.update(b"workspace\0missing\0")
            return digest.hexdigest()
        root_link = ""
        if stat.S_ISLNK(root_lstat.st_mode):
            with contextlib.suppress(OSError):
                root_link = os.readlink(root)
        digest.update(
            f"workspace\0{oct(stat.S_IMODE(root_stat.st_mode))}\0{root_link}\0".encode()
        )
        if not stat.S_ISDIR(root_stat.st_mode):
            digest.update(
                f"workspace\0not-a-dir\0{stat.S_IFMT(root_stat.st_mode)}\0"
                f"{root_stat.st_size}\0".encode()
            )
            return digest.hexdigest()

        # Followed-symlink budget state. ``unstable`` means some
        # followed content could not be hashed within the limits,
        # so unchanged-ness cannot be proven.
        state = {"entries": 0, "bytes": 0, "unstable": False, "exhausted": False}

        def mark_overlimit(relative: str, reason: str) -> None:
            state["unstable"] = True
            digest.update(f"{relative}\0overlimit\0{reason}\0".encode())

        def hash_file(path: Path, *, followed: bool, nofollow: bool) -> str:
            """Content hash, or a marker when it cannot be hashed.

            Opens non-blocking and re-checks the type on the open
            descriptor, so a file swapped for a FIFO or device
            between stat and open cannot hang the fingerprint.
            Followed content is read only up to the byte budget.
            """
            flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
            if nofollow:
                flags |= getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(path, flags)
            except OSError as exc:
                return f"unreadable:{exc.errno}"
            with os.fdopen(fd, "rb") as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode):
                    return f"other:{stat.S_IFMT(info.st_mode)}:{oct(stat.S_IMODE(info.st_mode))}"
                file_digest = hashlib.sha256()
                while True:
                    want = 65536
                    if followed:
                        remaining = _FINGERPRINT_FOLLOW_MAX_BYTES - state["bytes"]
                        if remaining < 0:
                            remaining = 0
                        want = min(want, remaining + 1)
                    try:
                        chunk = handle.read(want)
                    except OSError as exc:
                        return f"unreadable:{exc.errno}"
                    if not chunk:
                        break
                    if followed:
                        state["bytes"] += len(chunk)
                        if state["bytes"] > _FINGERPRINT_FOLLOW_MAX_BYTES:
                            state["exhausted"] = True
                            return "overlimit:bytes"
                    file_digest.update(chunk)
                return f"{info.st_size}:{file_digest.hexdigest()}"

        def list_names(path: Path, *, followed: bool) -> list[str] | None:
            """Sorted child names, or ``None`` when unreadable.

            A followed directory's listing is collected only up
            to the entry budget; truncating it marks the
            fingerprint unstable instead of enumerating an
            unbounded external tree.
            """
            names: list[str] = []
            try:
                with os.scandir(path) as entries:
                    for entry in entries:
                        names.append(entry.name)
                        if followed and len(names) > _FINGERPRINT_FOLLOW_MAX_ENTRIES:
                            state["unstable"] = True
                            state["exhausted"] = True
                            break
            except OSError:
                return None
            names.sort()
            return names

        # Iterative DFS (a deep real tree must not hit the
        # recursion limit). Each task: physical path, logical
        # relative path, ancestor directory identities for cycle
        # detection, cache context (cache dir name and the
        # parent directory's parts inside it, real tree only),
        # and followed depth (``None`` in the real workspace).
        Task = tuple[Path, str, frozenset, str | None, tuple[str, ...], int | None]
        stack: list[Task] = []
        root_names = list_names(root, followed=False)
        if root_names is None:
            digest.update(b"workspace\0unreadable\0")
            return digest.hexdigest()
        root_ancestors = frozenset({(root_stat.st_dev, root_stat.st_ino)})
        for name in reversed(root_names):
            stack.append((root / name, name, root_ancestors, None, (), None))

        while stack:
            path, relative, ancestors, cache_dir, cache_parent, depth = stack.pop()
            followed = depth is not None
            if followed:
                if state["exhausted"]:
                    continue  # pruned; instability already marked
                state["entries"] += 1
                if state["entries"] > _FINGERPRINT_FOLLOW_MAX_ENTRIES:
                    state["exhausted"] = True
                    mark_overlimit(relative, "entries")
                    continue
            try:
                info = path.lstat()
            except OSError as exc:
                digest.update(f"{relative}\0unreadable\0{exc.errno}\0".encode())
                continue
            mode = oct(stat.S_IMODE(info.st_mode))
            name = relative.rsplit("/", 1)[-1]

            if stat.S_ISLNK(info.st_mode):
                try:
                    target = os.readlink(path)
                except OSError as exc:
                    digest.update(f"{relative}\0symlink-unreadable\0{exc.errno}\0".encode())
                    continue
                digest.update(f"{relative}\0symlink\0{mode}\0{target}\0".encode())
                if state["exhausted"]:
                    mark_overlimit(relative, "entries")
                    continue
                if not followed:
                    # Following starts here; the target descriptor
                    # itself counts against the entry budget.
                    state["entries"] += 1
                    if state["entries"] > _FINGERPRINT_FOLLOW_MAX_ENTRIES:
                        state["exhausted"] = True
                        mark_overlimit(relative, "entries")
                        continue
                try:
                    target_info = path.stat()
                except OSError as exc:
                    # Broken or looping link: deterministic marker.
                    # Creating/fixing the target changes the entry.
                    digest.update(
                        f"{relative}\0symlink-target-missing\0{exc.errno}\0".encode()
                    )
                    continue
                target_mode = oct(stat.S_IMODE(target_info.st_mode))
                if stat.S_ISREG(target_info.st_mode):
                    hashed = hash_file(path, followed=True, nofollow=False)
                    if hashed.startswith("overlimit"):
                        mark_overlimit(relative, "bytes")
                    digest.update(
                        f"{relative}\0symlink-target-file\0{target_mode}\0{hashed}\0".encode()
                    )
                elif stat.S_ISDIR(target_info.st_mode):
                    identity = (target_info.st_dev, target_info.st_ino)
                    if identity in ancestors:
                        digest.update(
                            f"{relative}\0symlink-cycle\0{target_mode}\0".encode()
                        )
                        continue
                    child_depth = (depth or 0) + 1
                    if child_depth > _FINGERPRINT_FOLLOW_MAX_DEPTH:
                        mark_overlimit(relative, "depth")
                        continue
                    digest.update(
                        f"{relative}\0symlink-target-dir\0{target_mode}\0".encode()
                    )
                    names = list_names(path, followed=True)
                    if names is None:
                        digest.update(f"{relative}\0unreadable-dir\0".encode())
                        continue
                    child_ancestors = ancestors | {identity}
                    for child in reversed(names):
                        stack.append(
                            (
                                path / child,
                                f"{relative}/{child}",
                                child_ancestors,
                                None,
                                (),
                                child_depth,
                            )
                        )
                else:
                    digest.update(
                        f"{relative}\0symlink-target-other\0"
                        f"{stat.S_IFMT(target_info.st_mode)}\0{target_mode}\0".encode()
                    )
                continue

            if stat.S_ISDIR(info.st_mode):
                identity = (info.st_dev, info.st_ino)
                if identity in ancestors:
                    digest.update(f"{relative}\0dir-cycle\0{mode}\0".encode())
                    continue
                child_cache_dir: str | None = None
                child_cache_parent: tuple[str, ...] = ()
                skip_entry = False
                if not followed and name in _FINGERPRINT_CACHE_DIRS:
                    # Cache root: no entry of its own (regeneration
                    # creating it is not a change); contents are
                    # judged against the whitelist.
                    child_cache_dir = name
                    skip_entry = True
                elif not followed and cache_dir is not None:
                    parts = (*cache_parent, name)
                    child_cache_dir = cache_dir
                    child_cache_parent = parts
                    skip_entry = _is_cache_intermediate_dir(cache_dir, parts)
                if not skip_entry:
                    digest.update(f"{relative}\0dir\0{mode}\0".encode())
                child_depth = depth + 1 if followed else None
                if child_depth is not None and (
                    child_depth > _FINGERPRINT_FOLLOW_MAX_DEPTH
                ):
                    mark_overlimit(relative, "depth")
                    continue
                names = list_names(path, followed=followed)
                if names is None:
                    digest.update(f"{relative}\0unreadable-dir\0{mode}\0".encode())
                    continue
                child_ancestors = ancestors | {identity}
                for child in reversed(names):
                    stack.append(
                        (
                            path / child,
                            f"{relative}/{child}",
                            child_ancestors,
                            child_cache_dir,
                            child_cache_parent,
                            child_depth,
                        )
                    )
                continue

            if stat.S_ISREG(info.st_mode):
                if (
                    not followed
                    and cache_dir is not None
                    and _is_regenerable_cache_file(cache_dir, cache_parent, name)
                ):
                    continue
                hashed = hash_file(path, followed=followed, nofollow=True)
                if hashed.startswith("overlimit"):
                    mark_overlimit(relative, "bytes")
                digest.update(f"{relative}\0file\0{mode}\0{hashed}\0".encode())
                continue

            digest.update(
                f"{relative}\0other\0{stat.S_IFMT(info.st_mode)}\0{mode}\0".encode()
            )

        if state["unstable"]:
            # Followed content beyond the limits could have
            # changed unseen, so unchanged-ness is unprovable:
            # make the fingerprint differ on every computation,
            # which every caller reads as "delivery changed".
            digest.update(b"fingerprint-unstable\0" + os.urandom(16))
        return digest.hexdigest()

    # -- planning and running -------------------------------------------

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
        # Illegal structured specs are refused here, before the
        # checklist is frozen or anything is dispatched.
        self._validate_specs(ticket)
        # Freeze even without an event log: run_ticket enforces it.
        ticket.frozen_checklist_hash = checklist_hash(ticket)
        self._record_creation(ticket)
        if budget is not None:
            self._ledger(ticket)
            self._ledger_seeded.add(ticket.id)
        self._transition(ticket, TicketStatus.READY, note="planned")
        return ticket

    def run_ticket(self, ticket: Ticket) -> TicketOutcome:
        """Run one READY ticket through execution and verification.

        Rework cap: the first run plus at most
        ``max_rework_rounds`` rework rounds (default 2, matching
        the baselines' 1+2 attempts). A dispatch beyond the cap
        never runs the worker and never delivers: the reason is
        logged and returned on the outcome, and the ticket
        closes ``CANCELLED``.
        """
        self._restore(ticket, ticket.id)
        self._validate_unique_ids(ticket)
        self._validate_specs(ticket)
        if self.event_log is not None and not self.event_log.events(ticket.id):
            # Ticket built outside plan(): still freeze its checklist
            # into the log before any work starts.
            self._record_creation(ticket)
        if not self._checklist_intact(ticket):
            # Frozen means frozen: a checklist edited after planning
            # must not quietly judge the work. (An upheld appeal
            # re-freezes at a bumped version through its own path.)
            raise ValueError(
                f"ticket {ticket.id}: acceptance checklist changed after freeze; "
                "refusing to dispatch"
            )
        rounds = self._rounds.get(ticket.id, 0)
        if ticket.status is TicketStatus.READY and rounds > self.max_rework_rounds:
            reason = (
                f"rework_limit_exceeded: {rounds} worker rounds already run "
                f"(first run + {self.max_rework_rounds} rework rounds max); "
                "not dispatching further rework"
            )
            run = WorkerRun(
                result=TicketResult(
                    output="", succeeded=False, error=reason, steps=0
                )
            )
            self._emit(
                ticket,
                EventType.RUN_FAILED,
                {
                    "phase": "dispatch",
                    "error": reason,
                    "reason": "rework_limit_exceeded",
                    "rounds": rounds,
                    "max_rework_rounds": self.max_rework_rounds,
                    "metering_estimated": self._is_metering_estimated(ticket),
                    **self._budget_payload(ticket),
                },
            )
            self._transition(ticket, TicketStatus.CANCELLED, note=reason)
            return TicketOutcome(
                ticket=ticket,
                run=run,
                report=VerificationReport(verdicts=[]),
                metering_estimated=self._is_metering_estimated(ticket),
                failure_reason=reason,
            )
        self._transition(ticket, TicketStatus.DISPATCHED, note="dispatched to worker")
        self._rounds[ticket.id] = rounds + 1
        ledger = self._ledger(ticket)
        remaining = ledger.remaining() if ledger is not None else ticket.budget
        if ledger is not None and (not ledger.status().ok or remaining is None):
            # The whole-lifecycle account is already exhausted by
            # earlier rounds/appeals: do not dispatch more work.
            reason = (
                ledger.status().exceeded_reason
                or "budget exhausted by earlier rounds; no headroom for rework"
            )
            run = WorkerRun(
                result=TicketResult(
                    output="", succeeded=False, error=f"budget exceeded: {reason}", steps=0
                )
            )
            self._emit(
                ticket,
                EventType.BUDGET_EXCEEDED,
                {"reason": reason, **self._budget_payload(ticket)},
            )
            self._transition(ticket, TicketStatus.BUDGET_EXCEEDED, note=reason)
            return TicketOutcome(
                ticket=ticket,
                run=run,
                report=VerificationReport(verdicts=[]),
                metering_estimated=self._is_metering_estimated(ticket),
                failure_reason=f"budget exceeded: {reason}",
            )
        # The worker meters against the *remaining* budget, so a
        # rework round cannot spend the full limit again.
        declared_budget = ticket.budget
        if ledger is not None:
            ticket.budget = remaining
        history_before = len(ticket.history)
        # Snapshot before the first dispatch only: rework rounds
        # diff cumulatively against the pre-run workspace, so the
        # final diff separates everything this ticket produced
        # from what pre-existed it.
        if self.workspace_root is not None and ticket.id not in self._workspace_before:
            self._workspace_before[ticket.id] = snapshot_workspace(self.workspace_root)
        started = time.monotonic()
        try:
            run = self.worker.run(ticket)
        except BaseException as exc:
            # BaseException included: KeyboardInterrupt/SystemExit
            # mid-run must still record the failure and recover
            # the ticket before propagating, never leave it stuck
            # RUNNING with a log that disagrees. Recovery is
            # best-effort — if the log itself is broken, the
            # original interrupt still wins.
            ticket.budget = declared_budget
            with contextlib.suppress(Exception):
                self._capture_workspace_diff(ticket)
            try:
                # Crash floor: the invocation happened, so charge
                # the one-step minimum plus measured elapsed and
                # flag the unknown remainder estimated — same
                # salvage rule as the baseline runners.
                self._charge(
                    ticket,
                    steps=1,
                    elapsed_seconds=time.monotonic() - started,
                    metering_estimated=True,
                )
                self._ledger_seeded.add(ticket.id)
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
                    {
                        "phase": "worker",
                        "error": f"{type(exc).__name__}: {exc}",
                        "charged_steps": 1,
                        "metering_estimated": True,
                        **self._budget_payload(ticket),
                    },
                )
                if not ticket.is_terminal:
                    self._transition(
                        ticket, TicketStatus.CANCELLED, note="worker crashed"
                    )
            except Exception:
                if isinstance(exc, Exception):
                    raise
                # Interrupt in flight: recovery failed (e.g. log
                # closed); do not mask the interrupt with it.
            raise
        measured_elapsed = time.monotonic() - started
        # Diff before verification: check executions' own side
        # effects (caches, command output) are not the worker's
        # product and must not be attributed to it.
        workspace_diff = self._capture_workspace_diff(ticket)
        ticket.budget = declared_budget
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
        # Independently charge the worker's self-reported usage to
        # the total account — whether or not the worker metered
        # itself (budget_status may be absent entirely). The
        # invocation floor is 1 step: steps=0/negative/non-int
        # charges 1 and flags estimated; invalid token counts
        # charge 0 and flag estimated — the baseline salvage
        # rule, so A and B/D keep the same ledger. A valid
        # budget_status figure above the self-report wins (the
        # meter saw calls the result did not claim).
        worker_steps, estimated = _reported_count(run.result.steps, minimum=1)
        prompt_tokens, prompt_estimated = _reported_count(
            getattr(run.usage, "prompt_tokens", None), minimum=0
        )
        completion_tokens, completion_estimated = _reported_count(
            getattr(run.usage, "completion_tokens", None), minimum=0
        )
        estimated = estimated or prompt_estimated or completion_estimated
        # Unknown usage (provider reported none/partial): the
        # token counts are a lower bound, flagged estimated so
        # budget/report totals never read as a measured bill.
        usage_known = getattr(run.usage, "known", None) is True
        estimated = estimated or not usage_known
        estimated = estimated or bool(getattr(run, "metering_estimated", False))
        worker_tokens = prompt_tokens + completion_tokens
        worker_elapsed = measured_elapsed
        if run.budget_status is not None:
            metered = run.budget_status.usage
            metered_steps, steps_estimated = _reported_count(
                getattr(metered, "steps", None), minimum=0
            )
            metered_tokens, tokens_estimated = _reported_count(
                getattr(metered, "tokens", None), minimum=0
            )
            estimated = estimated or steps_estimated or tokens_estimated
            estimated = estimated or bool(getattr(metered, "metering_estimated", False))
            worker_steps = max(worker_steps, metered_steps)
            worker_tokens = max(worker_tokens, metered_tokens)
            metered_elapsed = getattr(metered, "elapsed_seconds", None)
            if (
                isinstance(metered_elapsed, (int, float))
                and not isinstance(metered_elapsed, bool)
                and metered_elapsed >= 0
            ):
                worker_elapsed = max(worker_elapsed, float(metered_elapsed))
        status = self._charge(
            ticket,
            steps=worker_steps,
            tokens=worker_tokens,
            elapsed_seconds=worker_elapsed,
            metering_estimated=estimated,
        )
        self._ledger_seeded.add(ticket.id)
        usage = {
            "steps": worker_steps,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "tokens": worker_tokens,
            "elapsed_seconds": round(worker_elapsed, 3),
            "metering_estimated": self._is_metering_estimated(ticket),
            # False = part of the token consumption was never
            # reported; totals are a lower bound (unknown cost).
            "usage_known": usage_known
            and not prompt_estimated
            and not completion_estimated,
            "cost_unknown": bool(
                not usage_known or prompt_estimated or completion_estimated
            ),
        }
        over_reason = None
        if status is not None and not status.ok:
            over_reason = status.exceeded_reason
        elif run.budget_status is not None and not run.budget_status.ok:
            over_reason = run.budget_status.exceeded_reason
        if ticket.status is TicketStatus.BUDGET_EXCEEDED or over_reason is not None:
            # Circuit breaker tripped: close without verification.
            # Over-budget work is never released as done.
            reason = over_reason or "budget exceeded"
            self._emit(
                ticket,
                EventType.BUDGET_EXCEEDED,
                {"reason": reason, "usage": usage, **self._budget_payload(ticket)},
            )
            if ticket.status is not TicketStatus.BUDGET_EXCEEDED and not ticket.is_terminal:
                self._transition(ticket, TicketStatus.BUDGET_EXCEEDED, note=reason)
            return TicketOutcome(
                ticket=ticket,
                run=run,
                report=VerificationReport(verdicts=[]),
                metering_estimated=self._is_metering_estimated(ticket),
                failure_reason=f"budget exceeded: {reason}",
                workspace_diff=workspace_diff,
            )
        # Delivery summary for report regeneration after restart:
        # hash + size of the submitted output, never the output
        # itself (the log is an audit record, not a deliverable
        # store; the hash lets an operator match a retained
        # deliverable against what was actually judged).
        output_text = run.result.output if isinstance(run.result.output, str) else ""
        self._emit(
            ticket,
            EventType.WORKER_SUBMITTED,
            {
                "succeeded": run.result.succeeded,
                "usage": usage,
                "metering_estimated": usage["metering_estimated"],
                "delivery": {
                    "output_sha256": hashlib.sha256(
                        output_text.encode("utf-8")
                    ).hexdigest(),
                    "output_chars": len(output_text),
                    "steps": worker_steps,
                    "tool_calls": [str(name) for name in (run.result.tool_calls or [])],
                },
                # Pre-existing vs. produced-this-run, for report
                # regeneration after restart (counts + capped lists).
                "workspace_diff": (
                    workspace_diff.to_dict() if workspace_diff is not None else None
                ),
                **self._budget_payload(ticket),
            },
        )
        self._transition(ticket, TicketStatus.VERIFYING, note="independent verification")
        report = self._verify_and_record(ticket)
        if report.budget_exceeded_reason is not None:
            # Verification executions pushed the total account over
            # budget: the breaker applies to checks too, never release.
            self._emit(
                ticket,
                EventType.BUDGET_EXCEEDED,
                {
                    "reason": report.budget_exceeded_reason,
                    "usage": usage,
                    **self._budget_payload(ticket),
                },
            )
            self._transition(
                ticket,
                TicketStatus.BUDGET_EXCEEDED,
                note=report.budget_exceeded_reason,
            )
        elif report.conditional_pass:
            self._transition(
                ticket,
                TicketStatus.CONDITIONAL_PASS,
                note=(
                    "conditional pass: decidable criteria passed, "
                    "non-critical criteria quarantined unverified"
                ),
            )
        elif report.passed:
            self._transition(
                ticket,
                TicketStatus.DONE,
                note="all acceptance criteria passed",
            )
        else:
            self._transition(ticket, TicketStatus.REJECTED, note="verification failed")
        return TicketOutcome(
            ticket=ticket,
            run=run,
            report=report,
            metering_estimated=self._is_metering_estimated(ticket),
            workspace_diff=workspace_diff,
        )

    @staticmethod
    def _validate_report(ticket: Ticket, report: VerificationReport) -> int:
        """Validate a verifier report against the checklist.

        Returns the execution count to charge. Verdict ids must
        correspond exactly to the checklist ids — missing, extra,
        or duplicated verdicts refuse the report, so a verifier
        bug (or a fabricated verdict) cannot reach DONE. The
        execution count must be a non-negative int at or above
        one per verdict; ``None`` means uncounted and is derived
        as verdicts + reruns. Raises
        :class:`VerificationContractError` on any mismatch; the
        caller routes it through crash recovery.
        """
        if not isinstance(report, VerificationReport):
            raise VerificationContractError(
                f"verifier returned {type(report).__name__}, not a VerificationReport"
            )
        verdicts = report.verdicts
        if not isinstance(verdicts, (list, tuple)):
            raise VerificationContractError("verification report verdicts must be a list")
        for verdict in verdicts:
            if not isinstance(verdict, CriterionVerdict):
                raise VerificationContractError(
                    "verification report verdicts must be CriterionVerdict items, "
                    f"got {type(verdict).__name__}"
                )
            if not isinstance(verdict.status, CheckStatus):
                raise VerificationContractError(
                    "verdict has invalid status "
                    f"{verdict.status!r}"
                )
            if (
                not isinstance(verdict.reruns, int)
                or isinstance(verdict.reruns, bool)
                or verdict.reruns < 0
            ):
                raise VerificationContractError(
                    "verdict has invalid reruns "
                    f"{verdict.reruns!r}"
                )
            if not isinstance(verdict.evidence, str) or not isinstance(
                verdict.salt, str
            ):
                raise VerificationContractError(
                    "verdict evidence and salt must be strings"
                )
        verdict_ids = [verdict.check_id for verdict in verdicts]
        checklist_ids = [criterion.id for criterion in ticket.acceptance_criteria]
        if sorted(verdict_ids) != sorted(checklist_ids):
            # Counts only: checklist ids include hidden criteria, and
            # this error lands in the event log — naming ids would
            # unseal them (recheck N1).
            error = VerificationContractError(
                "verifier verdicts do not correspond to the checklist: "
                f"{len(verdict_ids)} verdict(s) for "
                f"{len(checklist_ids)} checklist item(s)"
            )
            # At least the verdicts presented cost executions.
            error.check_executions = len(verdicts)  # type: ignore[attr-defined]
            raise error
        # Same id is not enough: the verdict must be on the same
        # rule (description/check/params/visibility/criticality)
        # as the frozen checklist item. A verifier judging a
        # swapped, easier rule under the right id is refused —
        # counts only, as above.
        by_id = {criterion.id: criterion for criterion in ticket.acceptance_criteria}
        mismatched = sum(
            1
            for verdict in verdicts
            if not by_id[verdict.check_id].same_rule(verdict.criterion)
        )
        if mismatched:
            error = VerificationContractError(
                "verifier verdicts do not correspond to the checklist rules: "
                f"{mismatched} verdict(s) carry a different rule than the "
                "frozen checklist item with the same id"
            )
            error.check_executions = len(verdicts)  # type: ignore[attr-defined]
            raise error
        rerun_count = report.rerun_count
        if (
            not isinstance(rerun_count, int)
            or isinstance(rerun_count, bool)
            or rerun_count < 0
        ):
            error = VerificationContractError(
                f"verifier rerun_count must be a non-negative int, got {rerun_count!r}"
            )
            error.check_executions = len(verdicts)  # type: ignore[attr-defined]
            raise error
        executions = report.check_executions
        if executions is None:
            return len(verdicts) + rerun_count
        if (
            not isinstance(executions, int)
            or isinstance(executions, bool)
            or executions < len(verdicts) + rerun_count
        ):
            error = VerificationContractError(
                "verifier check_executions must be an int >= verdicts + "
                f"reruns ({len(verdicts) + rerun_count}), got "
                f"{executions!r}; refusing "
                "free or negative verification"
            )
            error.check_executions = len(verdicts)  # type: ignore[attr-defined]
            raise error
        return executions

    def _verify_and_record(
        self,
        ticket: Ticket,
        *,
        rejudged_after_appeal: bool = False,
        dispute: AcceptanceDispute | None = None,
    ) -> VerificationReport:
        """Verify, apply/re-prove quarantines, charge, and log.

        On a re-judgement of the same delivery after an appeal,
        standing quarantines isolate their criteria. On a rework
        round they must be re-proved: the criterion is checked
        fresh, and only a fresh inconsistent (quarantined) result
        keeps it isolated — a deterministic pass/fail/unverifiable
        lifts the quarantine and counts normally, so quarantine
        is never a permanent exemption. Every check execution
        (first runs and reruns) is charged one step to the total
        account, with the measured verification duration.

        The log carries public per-item status and evidence
        hashes, the hidden not-passed count, public quarantined
        ids plus a hidden quarantined count, and public execution
        counts only — never a list whose length reveals how many
        hidden criteria exist, and never a total execution count
        from which that number could be derived by arithmetic.
        The verifier's report is structurally validated against
        the checklist before anything is recorded or released.
        """
        self._restore(ticket, ticket.id)
        self._validate_unique_ids(ticket)
        workspace_changed: bool | None = None
        if dispute is not None:
            filed_fingerprint = self._fingerprints.get((ticket.id, dispute.id))
            if filed_fingerprint is not None:
                # Compared before any check executes, so re-
                # judgement side effects cannot masquerade as
                # appellant edits. A change already proven before
                # machine review stays proven (the stored
                # fingerprint was refreshed after reruns to absorb
                # their side effects, so this comparison covers
                # changes since then).
                workspace_changed = bool(
                    dispute.workspace_changed_during_appeal
                ) or (self._delivery_fingerprint(ticket) != filed_fingerprint)
                dispute.workspace_changed_during_appeal = workspace_changed
        started = time.monotonic()
        if not self._checklist_intact(ticket):
            # Mutated after freeze (e.g. by the worker in-process):
            # fail closed with an unverifiable verdict, never judge
            # by the mutated list and never release.
            report = VerificationReport(
                verdicts=[
                    CriterionVerdict(
                        criterion,
                        CheckStatus.UNVERIFIABLE,
                        "checklist changed after freeze; refusing to judge",
                    )
                    for criterion in ticket.acceptance_criteria
                ],
                check_executions=0,
            )
            executions = 0
        else:
            try:
                report = self.verifier.verify(ticket)
                executions = self._validate_report(ticket, report)
            except BaseException as exc:
                # Never leave the ticket stuck VERIFYING/APPEALED:
                # charge executions completed before the crash
                # (unknown count = estimated), log, recover to
                # REJECTED, then propagate. BaseException included
                # so an interrupt during verification is recorded
                # and recovered before it propagates; a malformed
                # report (VerificationContractError) takes the
                # same path, charged at the one-per-verdict floor.
                executions_done = getattr(exc, "check_executions", None)
                known = (
                    isinstance(executions_done, int)
                    and not isinstance(executions_done, bool)
                    and executions_done >= 0
                )
                try:
                    self._recover_from_crash(
                        ticket,
                        dispute,
                        phase="rejudgement" if dispute is not None else "verification",
                        exc=exc,
                        steps=executions_done if known else 0,
                        elapsed_seconds=time.monotonic() - started,
                        metering_estimated=not known,
                    )
                except Exception:
                    if isinstance(exc, Exception):
                        raise
                raise
            # Judge by the checklist's own criterion objects, so a
            # verifier cannot relabel a hidden criterion public
            # (or vice versa) by returning a same-id substitute.
            by_id = {c.id: c for c in ticket.acceptance_criteria}
            report = replace(
                report,
                verdicts=[
                    replace(verdict, criterion=by_id[verdict.check_id])
                    for verdict in report.verdicts
                ],
            )
        elapsed = time.monotonic() - started
        standing = self._quarantined.setdefault(ticket.id, set())
        current_ids = {c.id for c in ticket.acceptance_criteria}
        standing.intersection_update(current_ids)
        if rejudged_after_appeal:
            if standing:
                report = report.with_quarantined(
                    standing, reason="quarantined by upheld flaky appeal"
                )
        else:
            verdict_by_id = {v.check_id: v for v in report.verdicts}
            for criterion_id in sorted(standing):
                fresh = verdict_by_id.get(criterion_id)
                if fresh is not None and fresh.status is not CheckStatus.QUARANTINED:
                    standing.discard(criterion_id)
                    self._emit_quarantine(
                        ticket,
                        fresh.criterion,
                        source="rework_reproof",
                        lifted=True,
                        fresh_status=fresh.status.value,
                    )
        for verdict in report.quarantined:
            if verdict.check_id not in standing:
                standing.add(verdict.check_id)
                self._emit_quarantine(
                    ticket, verdict.criterion, source="flaky_suspected"
                )
        status = self._charge(ticket, steps=executions, elapsed_seconds=elapsed)
        if ticket.budget is not None:
            # The cumulative ledger is authoritative over the
            # verifier's single-round charge.
            report = replace(
                report,
                budget_exceeded_reason=(
                    status.exceeded_reason if status is not None and not status.ok else None
                ),
            )
        self._last_reports[ticket.id] = report
        self._verdict_statuses[ticket.id] = {
            v.check_id: v.status.value for v in report.verdicts if not v.criterion.is_hidden
        }
        self._hidden_not_passed[ticket.id] = report.hidden_not_passed
        self._emit(
            ticket,
            EventType.VERDICT_RECORDED,
            {
                "passed": report.passed,
                "outcome": report.outcome,
                "conditional_pass": report.conditional_pass,
                "version": ticket.version,
                "checklist_hash": ticket.frozen_checklist_hash,
                # Public per-item record incl. evidence (capped;
                # the evidence hash covers the full text) so the
                # acceptance report can be regenerated from the
                # persisted log after a restart. Hidden criteria
                # contribute counts only, as before.
                "public": [
                    {
                        "check_id": verdict.check_id,
                        "status": verdict.status.value,
                        "critical": bool(verdict.criterion.critical),
                        "evidence": verdict.evidence[:2000],
                        "evidence_truncated": len(verdict.evidence) > 2000,
                        "evidence_hash": verdict.evidence_hash,
                        "reruns": verdict.reruns,
                    }
                    for verdict in report.verdicts
                    if not verdict.criterion.is_hidden
                ],
                "public_evidence_hashes": [
                    {"check_id": verdict.check_id, "evidence_hash": verdict.evidence_hash}
                    for verdict in report.verdicts
                    if not verdict.criterion.is_hidden
                ],
                "hidden_not_passed": report.hidden_not_passed,
                "quarantined": sorted(
                    v.check_id for v in report.quarantined if not v.criterion.is_hidden
                ),
                "quarantined_hidden_count": sum(
                    1 for v in report.quarantined if v.criterion.is_hidden
                ),
                "quarantined_hidden_critical_count": sum(
                    1
                    for v in report.quarantined
                    if v.criterion.is_hidden and v.criterion.critical
                ),
                # Public execution counts only: a total
                # check_executions/rerun_count next to the freeze
                # event's public_count would let any log reader
                # derive the hidden checklist size by subtraction.
                "public_rerun_count": (
                    sum(v.reruns for v in report.verdicts if not v.criterion.is_hidden)
                    if executions
                    else 0
                ),
                "public_check_executions": (
                    sum(
                        1 + v.reruns
                        for v in report.verdicts
                        if not v.criterion.is_hidden
                    )
                    if executions
                    else 0
                ),
                "budget_exceeded_reason": report.budget_exceeded_reason,
                "rejudged_after_appeal": rejudged_after_appeal,
                "workspace_changed_during_appeal": workspace_changed,
                "metering_estimated": self._is_metering_estimated(ticket),
                **self._budget_payload(ticket),
            },
        )
        return report

    def run_goal(
        self,
        goal: str,
        acceptance_criteria: list[AcceptanceCriterion],
        *,
        auto_rework: bool = True,
        **plan_kwargs: object,
    ) -> TicketOutcome:
        """Plan one ticket from a goal and run it, reworking on failure.

        With ``auto_rework`` (default), a ``REJECTED`` ticket is
        redispatched up to ``max_rework_rounds`` times. Each retry
        prompt carries the previous verification's worker-facing
        feedback — public per-item evidence plus the hidden
        not-passed count, the same feedback shape the eval
        harness composes — so the retry differs from the first
        attempt and the worker knows what to fix, without hidden
        detail leaking. The loop stops on ``DONE``,
        ``CONDITIONAL_PASS``, ``BUDGET_EXCEEDED``, or
        ``CANCELLED``; exhausting the rounds returns the last
        ``REJECTED`` outcome. A worker/verifier crash propagates
        (the ticket is recovered first, as in ``run_ticket``).
        ``auto_rework=False`` is the single-round behaviour;
        ``run_ticket`` remains the single-round primitive either
        way. Budget accounting is cumulative across rounds.
        """
        if not isinstance(auto_rework, bool):
            raise ValueError("auto_rework must be a bool")
        ticket = self.plan(goal, acceptance_criteria, **plan_kwargs)  # type: ignore[arg-type]
        outcome = self.run_ticket(ticket)
        rework_rounds = 0
        while (
            auto_rework
            and ticket.status is TicketStatus.REJECTED
            and rework_rounds < self.max_rework_rounds
        ):
            ticket.rework_feedback = (
                "Verification failed; fix the deliverables and resubmit.\n"
                + outcome.report.worker_feedback()
            )
            self._transition(ticket, TicketStatus.READY, note="rework after rejection")
            outcome = self.run_ticket(ticket)
            rework_rounds += 1
        return outcome

    # -- appeal channel ------------------------------------------------

    def disputes(self, ticket_id: str | None = None) -> list[AcceptanceDispute]:
        """All disputes filed through this coordinator (optionally per ticket).

        With a shared event log, disputes filed through another
        coordinator instance are restored as placeholders.
        """
        if ticket_id is not None:
            with self._ticket_lock(ticket_id):
                self._restore(None, ticket_id)
                return list(self._disputes.get(ticket_id, []))
        return [d for filed in self._disputes.values() for d in filed]

    def appeal_stats(self, ticket_id: str | None = None) -> dict:
        """Dispute counts with false rejections split three ways."""
        stats = appeal_stats(self.disputes(ticket_id))
        if ticket_id is not None:
            stats["refused_duplicates"] = self._appeal_refused.get(ticket_id, 0)
        else:
            stats["refused_duplicates"] = sum(self._appeal_refused.values())
        return stats

    def file_appeal(self, ticket: Ticket, dispute: AcceptanceDispute) -> AcceptanceDispute:
        with self._ticket_lock(ticket.id):
            return self._file_appeal_locked(ticket, dispute)

    def _file_appeal_locked(
        self, ticket: Ticket, dispute: AcceptanceDispute
    ) -> AcceptanceDispute:
        """File a dispute against one criterion of a REJECTED ticket.

        The same criterion on the same ticket may be appealed only
        once — including appeals filed through another coordinator
        sharing the event log; without a shared log the limit is
        in-memory only. A repeat filing is refused and logged.
        Terminal tickets cannot be appealed, a criterion that
        already passed cannot be appealed, and a checklist that
        no longer matches its frozen hash is refused outright
        (tampering is not appeal evidence). Hidden criteria are
        referenced by id only and the filer's evidence is redacted
        from the event log. The delivery fingerprint is recorded
        so mid-appeal workspace changes are marked at re-judgement.

        Only an ``OPEN`` dispute may be filed. A pre-resolved
        dispute (upheld/rejected/quarantined/budget/error) would
        wedge the ticket in APPEALED with no exit, and a pre-set
        ``NEEDS_HUMAN`` would skip machine review; both are
        refused before anything is registered or logged, so a
        refused filing never burns the criterion's one appeal.
        """
        self._validate_filable_dispute(dispute)
        self._restore(ticket, ticket.id)
        self._validate_unique_ids(ticket)
        if dispute.ticket_id != ticket.id:
            raise AppealError(
                f"dispute is for ticket {dispute.ticket_id}, not {ticket.id}"
            )
        criterion = next(
            (c for c in ticket.acceptance_criteria if c.id == dispute.criterion_id), None
        )
        if criterion is None:
            raise AppealError(
                f"ticket {ticket.id} has no criterion {dispute.criterion_id!r} to appeal"
            )
        if any(d.id == dispute.id for d in self._disputes.get(ticket.id, [])):
            # Dispute ids key fingerprints, snapshots, and log
            # correlation; a second dispute reusing an id on the
            # same ticket would alias the first one's records.
            raise AppealError(
                f"dispute id {dispute.id} is already filed on ticket {ticket.id}; "
                "dispute ids must be unique per ticket"
            )
        prior = [
            d
            for d in self._disputes.get(ticket.id, [])
            if d.criterion_id == dispute.criterion_id
        ]
        if prior:
            self._appeal_refused[ticket.id] = self._appeal_refused.get(ticket.id, 0) + 1
            self._emit(
                ticket,
                EventType.APPEAL_FILED,
                {
                    **dispute.public_dict(redact_evidence=criterion.is_hidden),
                    "refused": True,
                    "refusal_reason": "criterion already appealed on this ticket",
                },
            )
            raise AppealError(
                f"criterion {dispute.criterion_id} on ticket {ticket.id} was "
                "already appealed; one appeal per criterion per ticket"
            )
        if ticket.status is not TicketStatus.REJECTED:
            raise AppealError(
                f"ticket {ticket.id} is {ticket.status.value}; only a REJECTED "
                "ticket can be appealed (terminal tickets cannot)"
            )
        if not self._checklist_intact(ticket):
            self._emit(
                ticket,
                EventType.APPEAL_FILED,
                {
                    **dispute.public_dict(redact_evidence=criterion.is_hidden),
                    "refused": True,
                    "refusal_reason": "checklist_hash_mismatch",
                },
            )
            raise AppealError(
                f"ticket {ticket.id}: acceptance checklist no longer matches its "
                "frozen hash; refusing appeal of a mutated checklist"
            )
        refusal = self._appeal_refusal_reason(ticket, criterion)
        if refusal is not None:
            self._emit(
                ticket,
                EventType.APPEAL_FILED,
                {
                    **dispute.public_dict(redact_evidence=criterion.is_hidden),
                    "refused": True,
                    "refusal_reason": refusal,
                },
            )
            raise AppealError(
                f"criterion {dispute.criterion_id} on ticket {ticket.id}: {refusal}"
            )
        # Compute everything fallible before registering: a
        # failure here must not leave the dispute recorded (which
        # would burn the criterion's one appeal).
        fingerprint = self._delivery_fingerprint(ticket)
        payload = dispute.public_dict(redact_evidence=criterion.is_hidden)
        key = (ticket.id, dispute.id)
        self._disputes.setdefault(ticket.id, []).append(dispute)
        self._fingerprints[key] = fingerprint
        self._dispute_snapshots[key] = self._dispute_snapshot(dispute)
        try:
            ledger = self._ledger(ticket, seed_result=True)
            if ledger is not None and not ledger.status().ok:
                reason = ledger.status().exceeded_reason or "budget exceeded"
                self._close_dispute_budget(ticket, dispute, reason)
                raise AppealError(
                    f"ticket {ticket.id}: budget already exceeded ({reason}); "
                    "appeal closed as budget_exceeded"
                )
            self._emit(
                ticket,
                EventType.APPEAL_FILED,
                {
                    **payload,
                    "delivery_fingerprint": fingerprint,
                    **self._budget_payload(ticket),
                },
            )
            self._transition(
                ticket,
                TicketStatus.APPEALED,
                note=f"appeal filed against criterion {dispute.criterion_id}",
            )
        except AppealError:
            raise
        except Exception:
            # Log write failed: unregister so the filing can be
            # retried whole — a registered-but-unlogged dispute
            # would burn the criterion's one appeal and fork
            # state from the log. (The budget-close path above
            # raises AppealError and keeps its registration: that
            # dispute is closed, not retryable.)
            self._disputes[ticket.id].remove(dispute)
            self._fingerprints.pop(key, None)
            self._dispute_snapshots.pop(key, None)
            raise
        return dispute

    @staticmethod
    def _dispute_snapshot(dispute: AcceptanceDispute) -> tuple[str, str, str, str]:
        return (
            dispute.criterion_id,
            ClaimType(dispute.claim_type).value,
            RequestedRemedy(dispute.requested_remedy).value,
            dispute.filed_by,
        )

    def _require_dispute_untampered(
        self, ticket: Ticket, dispute: AcceptanceDispute
    ) -> None:
        """Refuse adjudication of a dispute mutated since filing.

        The checklist has a freeze hash; the dispute gets the
        equivalent: criterion, claim, remedy, and filer are
        snapshotted at filing (or at log-restore adoption) and
        any later change refuses instead of executing the
        mutated request.
        """
        snapshot = self._dispute_snapshots.get((ticket.id, dispute.id))
        if snapshot is None:
            return
        try:
            current = self._dispute_snapshot(dispute)
        except (ValueError, TypeError) as exc:
            raise AppealError(f"invalid dispute field: {exc}") from exc
        if current != snapshot:
            raise AppealError(
                f"dispute {dispute.id} was modified after filing "
                "(criterion/claim/remedy/filer differ from the filed "
                "record); refusing to adjudicate the mutated dispute"
            )

    def _appeal_refusal_reason(
        self, ticket: Ticket, criterion: AcceptanceCriterion
    ) -> str | None:
        """Why this criterion cannot be appealed, when known."""
        if criterion.id in self._quarantined.get(ticket.id, set()):
            return "criterion is already quarantined out of the verdict"
        last = self._last_reports.get(ticket.id)
        if last is not None:
            verdict = next(
                (v for v in last.verdicts if v.check_id == criterion.id), None
            )
            if verdict is not None and verdict.status is CheckStatus.PASS:
                return "criterion already passed; there is nothing to appeal"
            if verdict is not None and verdict.status is CheckStatus.QUARANTINED:
                return "criterion is already quarantined out of the verdict"
            return None
        # Restored from the log: public statuses are known; for a
        # hidden criterion, zero hidden not-passed (and not
        # quarantined, checked above) means it passed.
        statuses = self._verdict_statuses.get(ticket.id)
        if statuses is not None and criterion.id in statuses:
            if statuses[criterion.id] == CheckStatus.PASS.value:
                return "criterion already passed; there is nothing to appeal"
            if statuses[criterion.id] == CheckStatus.QUARANTINED.value:
                return "criterion is already quarantined out of the verdict"
        elif (
            criterion.is_hidden
            and ticket.id in self._hidden_not_passed
            and self._hidden_not_passed[ticket.id] == 0
        ):
            return "criterion already passed; there is nothing to appeal"
        return None

    def resolve_appeal(
        self, ticket: Ticket, dispute: AcceptanceDispute
    ) -> VerificationReport | None:
        with self._ticket_lock(ticket.id):
            return self._resolve_appeal_locked(ticket, dispute)

    def _resolve_appeal_locked(
        self, ticket: Ticket, dispute: AcceptanceDispute
    ) -> VerificationReport | None:
        """Adjudicate a filed dispute: machine review, then adjudicator.

        Returns the re-judgement report when the appeal resolves
        to upheld/quarantined, else None. When machine review
        proves the criterion defective, the remedy still escalates
        to the adjudicator/human — the filer's requested remedy is
        never auto-applied. When nothing can decide and no
        adjudicator is configured, the dispute stays
        ``NEEDS_HUMAN`` and the ticket stays ``APPEALED`` until
        :meth:`adjudicate_appeal` supplies a ruling; calling
        ``resolve_appeal`` again in that state is idempotent (no
        rerun, no extra charge) unless an adjudicator has since
        been configured, in which case it is consulted with the
        stored machine review. Machine reruns and adjudicator
        usage are charged to the total budget account; tripping
        it closes the dispute as ``budget_exceeded``.
        """
        self._require_appealed(ticket, dispute)
        self._require_dispute_untampered(ticket, dispute)
        self._require_intact_checklist(ticket, dispute)
        ledger = self._ledger(ticket, seed_result=True)
        if ledger is not None and not ledger.status().ok:
            self._close_dispute_budget(
                ticket, dispute, ledger.status().exceeded_reason or "budget exceeded"
            )
            return None
        if dispute.status is DisputeStatus.NEEDS_HUMAN:
            if self.adjudicator is None:
                return None  # idempotent: already escalated, awaiting a human
            review = MachineReview(
                outcome=AppealOutcome.NEEDS_HUMAN,
                detail=dispute.machine_review_detail,
                rerun_statuses=dispute.rerun_statuses,
            )
            decision = self._call_adjudicator(ticket, dispute, review)
            if decision is None:
                return None  # budget tripped; dispute closed
            return self._apply_decision(ticket, dispute, decision)
        last = self._last_reports.get(ticket.id)
        original = (
            next(
                (v.status for v in last.verdicts if v.check_id == dispute.criterion_id),
                CheckStatus.FAIL,
            )
            if last is not None
            else CheckStatus.FAIL
        )
        workspace_root = getattr(self.verifier, "workspace_root", Path.cwd())
        filed_fingerprint = self._fingerprints.get((ticket.id, dispute.id))
        if filed_fingerprint is not None:
            dispute.workspace_changed_during_appeal = (
                self._delivery_fingerprint(ticket) != filed_fingerprint
            )
        started = time.monotonic()
        if (
            dispute.claim_type is ClaimType.FLAKY
            and dispute.workspace_changed_during_appeal
        ):
            # Rerun inconsistency against a delivery that changed
            # since filing proves nothing about flakiness — the
            # change itself explains different results. Escalate
            # instead of quarantining on contaminated evidence.
            review = MachineReview(
                outcome=AppealOutcome.NEEDS_HUMAN,
                detail=(
                    "delivery changed during the appeal; rerun results "
                    "cannot prove the check flaky"
                ),
            )
        else:
            try:
                review = machine_review(
                    ticket,
                    dispute,
                    workspace_root=workspace_root,
                    rerun_count=self.appeal_rerun_count,
                    original_status=original,
                )
            except AppealError:
                raise  # refusal (mutated checklist), not a crash
            except BaseException as exc:
                # Charge reruns completed before the crash, close
                # the dispute as error, recover the ticket to
                # REJECTED — never stuck APPEALED — then propagate.
                # BaseException included: an interrupt during
                # machine review is recorded and recovered first.
                reruns_done = getattr(exc, "reruns", None)
                known = (
                    isinstance(reruns_done, int)
                    and not isinstance(reruns_done, bool)
                    and reruns_done >= 0
                )
                try:
                    self._recover_from_crash(
                        ticket,
                        dispute,
                        phase="machine_review",
                        exc=exc,
                        steps=reruns_done if known else 0,
                        elapsed_seconds=time.monotonic() - started,
                        metering_estimated=not known,
                    )
                except Exception:
                    if isinstance(exc, Exception):
                        raise
                raise
        elapsed = time.monotonic() - started
        if filed_fingerprint is not None:
            # Absorb machine-review rerun side effects into the
            # stored fingerprint: the pre-rerun comparison above
            # already decided whether the appellant changed the
            # delivery, and re-judgement must only flag changes
            # made after this point.
            self._fingerprints[(ticket.id, dispute.id)] = self._delivery_fingerprint(ticket)
        dispute.machine_review_detail = review.detail
        dispute.rerun_statuses = review.rerun_statuses
        status = self._charge(ticket, steps=review.reruns, elapsed_seconds=elapsed)
        if status is not None and not status.ok:
            self._close_dispute_budget(
                ticket, dispute, status.exceeded_reason or "budget exceeded"
            )
            return None
        if review.outcome is AppealOutcome.UPHELD:
            # The machine proved the criterion defective; it does
            # not choose the remedy. Drop/demote/quarantine/revise
            # all escalate — the filer must not pick their own
            # relief by asking for it.
            review = replace(
                review,
                outcome=AppealOutcome.NEEDS_HUMAN,
                detail=(
                    f"{review.detail}; remedy choice needs an adjudicator"
                ),
            )
            dispute.machine_review_detail = review.detail
            if self.adjudicator is None:
                decision = AppealDecision(
                    outcome=AppealOutcome.NEEDS_HUMAN,
                    adjudicator_id="machine_review",
                    rationale=review.detail,
                    usage_steps=0,
                    usage_tokens=0,
                    usage_elapsed_seconds=0.0,
                )
                return self._apply_decision(ticket, dispute, decision, system=True)
            decision = self._call_adjudicator(ticket, dispute, review)
            if decision is None:
                return None
            return self._apply_decision(ticket, dispute, decision)
        if review.decidable:
            decision = AppealDecision(
                outcome=review.outcome,
                adjudicator_id="machine_review",
                rationale=review.detail,
                usage_steps=0,
                usage_tokens=0,
                usage_elapsed_seconds=0.0,
            )
            return self._apply_decision(ticket, dispute, decision, system=True)
        if self.adjudicator is not None:
            decision = self._call_adjudicator(ticket, dispute, review)
            if decision is None:
                return None
            return self._apply_decision(ticket, dispute, decision)
        decision = AppealDecision(
            outcome=AppealOutcome.NEEDS_HUMAN,
            adjudicator_id="machine_review",
            rationale=review.detail,
            usage_steps=0,
            usage_tokens=0,
            usage_elapsed_seconds=0.0,
        )
        return self._apply_decision(ticket, dispute, decision, system=True)

    def adjudicate_appeal(
        self, ticket: Ticket, dispute: AcceptanceDispute, decision: AppealDecision
    ) -> VerificationReport | None:
        with self._ticket_lock(ticket.id):
            return self._adjudicate_appeal_locked(ticket, dispute, decision)

    def _adjudicate_appeal_locked(
        self, ticket: Ticket, dispute: AcceptanceDispute, decision: AppealDecision
    ) -> VerificationReport | None:
        """Apply a human/adjudicator ruling to an appealed dispute.

        The decision is fully validated before anything is
        mutated; an invalid decision raises and leaves ticket,
        checklist, version, and dispute untouched. Reported
        adjudicator usage is charged to the total account before
        the remedy is applied; tripping the budget closes the
        dispute as ``budget_exceeded`` without applying it.
        Repeating a ``NEEDS_HUMAN`` ruling on a dispute already
        awaiting a human is idempotent: no duplicate event, no
        repeat charge.
        """
        self._require_appealed(ticket, dispute)
        self._require_dispute_untampered(ticket, dispute)
        self._require_intact_checklist(ticket, dispute)
        self._validate_decision(ticket, dispute, decision, system=False)
        if (
            decision.outcome is AppealOutcome.NEEDS_HUMAN
            and dispute.status is DisputeStatus.NEEDS_HUMAN
        ):
            # Idempotent re-escalation: already awaiting a human.
            # No duplicate APPEAL_RESOLVED event, no repeat charge
            # — repeating the ruling must not pollute the log or
            # the budget account.
            return None
        status = self._charge_decision_usage(ticket, dispute, decision)
        if status is not None and not status.ok:
            self._close_dispute_budget(
                ticket, dispute, status.exceeded_reason or "budget exceeded"
            )
            return None
        return self._apply_decision(ticket, dispute, decision)

    def _call_adjudicator(
        self, ticket: Ticket, dispute: AcceptanceDispute, review: MachineReview
    ) -> AppealDecision | None:
        """Consult the adjudicator, charging its usage.

        Returns None when the charge tripped the budget (dispute
        already closed). Identity separation is re-checked here,
        not only at construction, so post-init assignment of the
        verifier as adjudicator is still refused.
        """
        adjudicator = self.adjudicator
        if adjudicator is None:  # pragma: no cover - callers check
            raise AppealError("no adjudicator configured")
        if adjudicator is self.verifier:
            raise AppealError(
                "adjudicator must be a separate role from the verifier; "
                "the same object cannot hold both"
            )
        declared = getattr(adjudicator, "adjudicator_id", None)
        if isinstance(declared, str) and declared in self._verifier_ids():
            raise AppealError(
                "adjudicator declares the verifier's identity; refusing"
            )
        started = time.monotonic()
        try:
            decision = adjudicator.adjudicate(ticket, dispute, review)
        except BaseException as exc:
            # Adjudicator crash (interrupt included): charge
            # measured elapsed (usage unknown, flagged estimated),
            # close the dispute as error, recover the ticket to
            # REJECTED, propagate.
            try:
                self._recover_from_crash(
                    ticket,
                    dispute,
                    phase="adjudication",
                    exc=exc,
                    elapsed_seconds=time.monotonic() - started,
                    metering_estimated=True,
                )
            except Exception:
                if isinstance(exc, Exception):
                    raise
            raise
        elapsed = time.monotonic() - started
        if not isinstance(decision, AppealDecision):
            error = AppealError(
                f"adjudicator returned {type(decision).__name__}, not an AppealDecision"
            )
            self._recover_from_crash(
                ticket,
                dispute,
                phase="adjudication",
                exc=error,
                elapsed_seconds=elapsed,
                metering_estimated=True,
            )
            raise error
        try:
            self._validate_decision(ticket, dispute, decision, system=False)
        except AppealError as error:
            self._recover_from_crash(
                ticket,
                dispute,
                phase="adjudication",
                exc=error,
                elapsed_seconds=elapsed,
                metering_estimated=True,
            )
            raise
        status = self._charge_decision_usage(
            ticket, dispute, decision, measured_elapsed=elapsed
        )
        if status is not None and not status.ok:
            self._close_dispute_budget(
                ticket, dispute, status.exceeded_reason or "budget exceeded"
            )
            return None
        return decision

    def _verifier_ids(self) -> set[str]:
        ids = set()
        for attr in ("verifier_id", "id", "name"):
            value = getattr(self.verifier, attr, None)
            if isinstance(value, str) and value.strip():
                ids.add(value)
        return ids

    def _require_appealed(self, ticket: Ticket, dispute: AcceptanceDispute) -> None:
        self._restore(ticket, ticket.id)
        self._validate_unique_ids(ticket)
        if dispute.ticket_id != ticket.id:
            raise AppealError(
                f"dispute is for ticket {dispute.ticket_id}, not {ticket.id}"
            )
        filed = self._disputes.get(ticket.id, [])
        if dispute not in filed:
            # Adopt the original dispute object in place of its
            # log-restored placeholder (coordinator restart) —
            # only if it is the same dispute the log recorded.
            # Matching on id alone would let a same-id dispute
            # against a different criterion (or with a different
            # claim/remedy/filer) swap the appeal's target after
            # a restart. Evidence is not compared: the log
            # redacts it for hidden criteria. The placeholder's
            # status is the log's truth and wins over whatever
            # the presented object claims, so adoption can
            # neither resurrect a resolved dispute nor skip
            # machine review with a pre-set NEEDS_HUMAN.
            for index, placeholder in enumerate(filed):
                if placeholder.id == dispute.id:
                    mismatched = [
                        name
                        for name in (
                            "ticket_id",
                            "criterion_id",
                            "claim_type",
                            "requested_remedy",
                            "filed_by",
                        )
                        if getattr(dispute, name) != getattr(placeholder, name)
                    ]
                    if mismatched:
                        raise AppealError(
                            f"dispute {dispute.id} does not match the filed "
                            f"appeal recorded in the log ({', '.join(mismatched)} "
                            "differ); refusing to adopt it"
                        )
                    dispute.status = placeholder.status
                    if placeholder.adjudicator_id is not None:
                        dispute.adjudicator_id = placeholder.adjudicator_id
                    filed[index] = dispute
                    self._dispute_snapshots[(ticket.id, dispute.id)] = (
                        self._dispute_snapshot(dispute)
                    )
                    break
            else:
                raise AppealError("dispute was not filed through this coordinator")
        if ticket.status is not TicketStatus.APPEALED:
            raise AppealError(
                f"ticket {ticket.id} is {ticket.status.value}, not APPEALED"
            )
        if dispute.status in (
            DisputeStatus.UPHELD,
            DisputeStatus.REJECTED,
            DisputeStatus.QUARANTINED,
            DisputeStatus.BUDGET_EXCEEDED,
            DisputeStatus.ERROR,
        ):
            raise AppealError(f"dispute {dispute.id} is already resolved")

    def _recover_from_crash(
        self,
        ticket: Ticket,
        dispute: AcceptanceDispute | None,
        *,
        phase: str,
        exc: BaseException,
        steps: int = 0,
        tokens: int = 0,
        elapsed_seconds: float = 0.0,
        metering_estimated: bool = True,
    ) -> None:
        """Recover a ticket after a verifier/adjudication crash.

        Charges executions completed before the crash (plus
        measured elapsed), logs ``RUN_FAILED``, and moves the
        ticket out of ``VERIFYING``/``APPEALED``: back to
        ``REJECTED`` for rework, or ``BUDGET_EXCEEDED`` if the
        crash charge tripped the budget. An undecided dispute
        closes as ``error`` (or ``budget_exceeded``) — never
        falsely as rejected, and never left dangling open. A
        dispute already decided (upheld/quarantined, re-judgement
        crashed) keeps its decision; only the ticket recovers.
        The caller re-raises the original exception afterwards.
        """
        if dispute is not None and metering_estimated:
            dispute.metering_estimated = True
        status = self._charge(
            ticket,
            steps=steps,
            tokens=tokens,
            elapsed_seconds=elapsed_seconds,
            metering_estimated=metering_estimated,
        )
        budget_tripped = status is not None and not status.ok
        self._emit(
            ticket,
            EventType.RUN_FAILED,
            {
                "phase": phase,
                "error": f"{type(exc).__name__}: {exc}",
                "dispute_id": dispute.id if dispute is not None else None,
                "charged_steps": steps,
                "charged_tokens": tokens,
                "metering_estimated": self._is_metering_estimated(ticket),
                **self._budget_payload(ticket),
            },
        )
        if dispute is not None and dispute.status in (
            DisputeStatus.OPEN,
            DisputeStatus.NEEDS_HUMAN,
        ):
            if budget_tripped:
                dispute.status = DisputeStatus.BUDGET_EXCEEDED
                outcome = AppealOutcome.BUDGET_EXCEEDED
            else:
                dispute.status = DisputeStatus.ERROR
                outcome = AppealOutcome.ERROR
            self._emit(
                ticket,
                EventType.APPEAL_RESOLVED,
                {
                    "dispute_id": dispute.id,
                    "criterion_id": dispute.criterion_id,
                    "outcome": outcome.value,
                    "claim_type": dispute.claim_type.value,
                    "requested_remedy": dispute.requested_remedy.value,
                    "version": ticket.version,
                    "metering_estimated": self._is_metering_estimated(ticket),
                    **self._budget_payload(ticket),
                },
            )
        if ticket.is_terminal:
            return
        if budget_tripped:
            reason = (status.exceeded_reason if status else None) or "budget exceeded"
            self._emit(
                ticket,
                EventType.BUDGET_EXCEEDED,
                {"reason": reason, **self._budget_payload(ticket)},
            )
            self._transition(ticket, TicketStatus.BUDGET_EXCEEDED, note=reason)
        elif ticket.status in (TicketStatus.VERIFYING, TicketStatus.APPEALED):
            self._transition(
                ticket,
                TicketStatus.REJECTED,
                note=f"{phase} crashed; recovered for rework",
            )

    def _charge_decision_usage(
        self,
        ticket: Ticket,
        dispute: AcceptanceDispute,
        decision: AppealDecision,
        *,
        measured_elapsed: float = 0.0,
    ) -> BudgetStatus | None:
        """Charge adjudicator usage; unreported means estimated.

        ``None`` usage dimensions charge 0 — no figure is
        invented — and flag the account (and dispute)
        ``metering_estimated``. Measured adjudication elapsed is
        always charged.
        """
        estimated = (
            decision.usage_steps is None
            or decision.usage_tokens is None
            or decision.usage_elapsed_seconds is None
        )
        if estimated:
            dispute.metering_estimated = True
        return self._charge(
            ticket,
            steps=decision.usage_steps or 0,
            tokens=decision.usage_tokens or 0,
            elapsed_seconds=max(
                measured_elapsed, float(decision.usage_elapsed_seconds or 0.0)
            ),
            metering_estimated=estimated,
        )

    def _close_dispute_budget(
        self, ticket: Ticket, dispute: AcceptanceDispute, reason: str
    ) -> None:
        """Close a dispute whose adjudication tripped the budget.

        The dispute reaches a terminal ``budget_exceeded`` state
        instead of dangling open, and the ticket closes with it.
        """
        dispute.status = DisputeStatus.BUDGET_EXCEEDED
        self._emit(
            ticket,
            EventType.BUDGET_EXCEEDED,
            {
                "reason": reason,
                "dispute_id": dispute.id,
                **self._budget_payload(ticket),
            },
        )
        self._emit(
            ticket,
            EventType.APPEAL_RESOLVED,
            {
                "dispute_id": dispute.id,
                "criterion_id": dispute.criterion_id,
                "outcome": AppealOutcome.BUDGET_EXCEEDED.value,
                "claim_type": dispute.claim_type.value,
                "requested_remedy": dispute.requested_remedy.value,
                "version": ticket.version,
                **self._budget_payload(ticket),
            },
        )
        if not ticket.is_terminal:
            self._transition(ticket, TicketStatus.BUDGET_EXCEEDED, note=reason)

    def _validate_decision(
        self,
        ticket: Ticket,
        dispute: AcceptanceDispute,
        decision: AppealDecision,
        *,
        system: bool,
    ) -> AcceptanceCriterion:
        """Validate a decision fully, mutating nothing.

        Returns the appealed criterion. Any problem raises
        :class:`AppealError` with ticket, checklist, version, and
        dispute exactly as they were — no partial application.
        """
        if not isinstance(decision, AppealDecision):
            raise AppealError(
                f"decision must be an AppealDecision, got {type(decision).__name__}"
            )
        outcome = decision.outcome
        if outcome not in (
            AppealOutcome.UPHELD,
            AppealOutcome.REJECTED,
            AppealOutcome.QUARANTINED,
            AppealOutcome.NEEDS_HUMAN,
        ):
            raise AppealError(f"unknown appeal outcome {outcome!r}; refusing")
        if system:
            if decision.adjudicator_id != "machine_review":
                raise AppealError("system decisions must come from machine review")
        else:
            if decision.adjudicator_id == "machine_review":
                raise AppealError(
                    "adjudicator_id 'machine_review' is reserved for machine review"
                )
            if decision.adjudicator_id in self._verifier_ids():
                raise AppealError(
                    "adjudicator_id matches the verifier's identity; "
                    "whoever judged the delivery does not judge the dispute"
                )
        criterion = next(
            (c for c in ticket.acceptance_criteria if c.id == dispute.criterion_id), None
        )
        if criterion is None:
            raise AppealError(
                f"ticket {ticket.id} has no criterion {dispute.criterion_id!r} to appeal"
            )
        if outcome is not AppealOutcome.UPHELD:
            if decision.revised_criterion is not None:
                raise AppealError(
                    "revised_criterion is only meaningful for an upheld decision"
                )
            return criterion
        remedy = dispute.requested_remedy
        if remedy is RequestedRemedy.DROP_CRITERION:
            if len(ticket.acceptance_criteria) == 1:
                raise AppealError(
                    "cannot drop the ticket's only acceptance criterion: "
                    "no checklist, no dispatch"
                )
        elif remedy is RequestedRemedy.REVISE_EXPECTATION:
            revised = decision.revised_criterion
            if revised is None:
                raise AppealError(
                    "upheld revise_expectation appeal requires a revised_criterion"
                )
            if not isinstance(revised, AcceptanceCriterion):
                raise AppealError("revised_criterion must be an AcceptanceCriterion")
            if revised.id != criterion.id:
                raise AppealError(
                    "revised criterion must keep the appealed criterion's id"
                )
            tautology = tautological_criterion(revised)
            if tautology is not None:
                raise AppealError(
                    f"revised criterion is tautological ({tautology}); refusing "
                    "a revision that deletes the check by replacing it"
                )
            spec_error = validate_criterion_spec(revised)
            if spec_error is not None:
                detail = (
                    "hidden criterion spec invalid"
                    if criterion.is_hidden
                    else spec_error
                )
                raise AppealError(
                    f"revised criterion spec is invalid ({detail}); "
                    "refusing to apply an unexecutable revision"
                )
        return criterion

    def _apply_decision(
        self,
        ticket: Ticket,
        dispute: AcceptanceDispute,
        decision: AppealDecision,
        *,
        system: bool = False,
    ) -> VerificationReport | None:
        # Validate everything before mutating anything.
        criterion = self._validate_decision(ticket, dispute, decision, system=system)
        self._require_intact_checklist(ticket, dispute)
        # Snapshot everything the branches below mutate, so a log
        # write failure mid-application rolls state back to the
        # pre-decision record instead of forking state from the
        # log (dispute resolved in memory, unrecorded in the log,
        # ticket stuck APPEALED with no retry path).
        prior = (
            dispute.status,
            dispute.adjudicator_id,
            dispute.rationale,
            list(ticket.acceptance_criteria),
            ticket.version,
            ticket.frozen_checklist_hash,
            set(self._quarantined.get(ticket.id, set())),
            self._freeze_hashes.get(ticket.id),
        )
        # Rollback covers failures before the decision is
        # committed to the log/re-judgement. Once re-judgement
        # starts, its own crash recovery owns the state and the
        # recorded decision must stand.
        committed = {"done": False}
        try:
            return self._apply_decision_inner(
                ticket, dispute, decision, criterion, committed
            )
        except Exception:
            if committed["done"]:
                raise
            (
                dispute.status,
                dispute.adjudicator_id,
                dispute.rationale,
                ticket.acceptance_criteria,
                ticket.version,
                ticket.frozen_checklist_hash,
                standing,
                prior_freeze_hash,
            ) = prior
            self._quarantined[ticket.id] = standing
            if prior_freeze_hash is None:
                self._freeze_hashes.pop(ticket.id, None)
            else:
                self._freeze_hashes[ticket.id] = prior_freeze_hash
            raise

    def _apply_decision_inner(
        self,
        ticket: Ticket,
        dispute: AcceptanceDispute,
        decision: AppealDecision,
        criterion: AcceptanceCriterion,
        committed: dict,
    ) -> VerificationReport | None:
        outcome = decision.outcome
        if outcome is AppealOutcome.NEEDS_HUMAN:
            dispute.adjudicator_id = decision.adjudicator_id
            dispute.rationale = decision.rationale
            dispute.status = DisputeStatus.NEEDS_HUMAN
            self._emit_appeal_resolved(ticket, dispute, decision, criterion)
            committed["done"] = True
            return None
        if outcome is AppealOutcome.REJECTED:
            dispute.adjudicator_id = decision.adjudicator_id
            dispute.rationale = decision.rationale
            dispute.status = DisputeStatus.REJECTED
            self._emit_appeal_resolved(ticket, dispute, decision, criterion)
            committed["done"] = True
            self._transition(
                ticket, TicketStatus.REJECTED, note="appeal not upheld; rework required"
            )
            return None
        if outcome is AppealOutcome.QUARANTINED:
            dispute.adjudicator_id = decision.adjudicator_id
            dispute.rationale = decision.rationale
            dispute.status = DisputeStatus.QUARANTINED
            self._quarantined.setdefault(ticket.id, set()).add(dispute.criterion_id)
            self._emit_quarantine(
                ticket, criterion, source="appeal", dispute_id=dispute.id
            )
            self._emit_appeal_resolved(ticket, dispute, decision, criterion)
            committed["done"] = True
            return self._rejudge(
                ticket, dispute, note="appeal quarantined criterion; re-judged"
            )
        if outcome is AppealOutcome.UPHELD:
            # Build the revised checklist on a copy; assign only
            # once every step has succeeded.
            old_hash = ticket.frozen_checklist_hash or checklist_hash(ticket)
            new_criteria = self._revised_criteria(ticket, dispute, decision, criterion)
            ticket.acceptance_criteria = new_criteria
            ticket.version += 1
            ticket.frozen_checklist_hash = checklist_hash(ticket)
            dispute.adjudicator_id = decision.adjudicator_id
            dispute.rationale = decision.rationale
            dispute.status = DisputeStatus.UPHELD
            if dispute.requested_remedy is RequestedRemedy.RERUN_AND_QUARANTINE:
                self._quarantined.setdefault(ticket.id, set()).add(criterion.id)
                self._emit_quarantine(
                    ticket, criterion, source="appeal_upheld", dispute_id=dispute.id
                )
            self._emit(
                ticket,
                EventType.CHECKLIST_FROZEN,
                {
                    "version": ticket.version,
                    "checklist_hash": ticket.frozen_checklist_hash,
                    "previous_checklist_hash": old_hash,
                    "public_count": len(ticket.public_criteria),
                    "reason": "appeal upheld",
                    "dispute_id": dispute.id,
                },
            )
            self._emit_appeal_resolved(
                ticket, dispute, decision, criterion, old_hash=old_hash
            )
            committed["done"] = True
            return self._rejudge(
                ticket,
                dispute,
                note=f"appeal upheld; re-judged at checklist v{ticket.version}",
            )
        raise AppealError(f"unknown appeal outcome {outcome!r}; refusing")

    def _emit_appeal_resolved(
        self,
        ticket: Ticket,
        dispute: AcceptanceDispute,
        decision: AppealDecision,
        criterion: AcceptanceCriterion,
        *,
        old_hash: str | None = None,
    ) -> None:
        payload: dict = {
            "dispute_id": dispute.id,
            "criterion_id": dispute.criterion_id,
            "outcome": decision.outcome.value,
            "claim_type": dispute.claim_type.value,
            "requested_remedy": dispute.requested_remedy.value,
            "adjudicator_id": decision.adjudicator_id,
            "version": ticket.version,
            "false_rejection_class": (
                dispute.false_rejection_class.value
                if dispute.false_rejection_class is not None
                else None
            ),
            "metering_estimated": self._is_metering_estimated(ticket),
            **self._budget_payload(ticket),
        }
        if criterion.is_hidden:
            # Sealed: no per-item rerun statuses for hidden
            # criteria, only how many reruns were spent.
            payload["rerun_count"] = len(dispute.rerun_statuses)
        else:
            payload["rerun_statuses"] = list(dispute.rerun_statuses)
        if old_hash is not None:
            payload["previous_checklist_hash"] = old_hash
            payload["checklist_hash"] = ticket.frozen_checklist_hash
        self._emit(ticket, EventType.APPEAL_RESOLVED, payload)

    def _revised_criteria(
        self,
        ticket: Ticket,
        dispute: AcceptanceDispute,
        decision: AppealDecision,
        criterion: AcceptanceCriterion,
    ) -> list[AcceptanceCriterion]:
        """The post-appeal checklist, built without mutating the ticket."""
        criteria = list(ticket.acceptance_criteria)
        index = next(i for i, c in enumerate(criteria) if c.id == criterion.id)
        remedy = dispute.requested_remedy
        if remedy is RequestedRemedy.DROP_CRITERION:
            del criteria[index]
        elif remedy is RequestedRemedy.DEMOTE_TO_JUDGEMENT:
            # Demoted criteria have no machine check, so the
            # rule-based verifier fails closed on them until a
            # judgement verifier is plugged in — demotion is not
            # a silent pass.
            criteria[index] = AcceptanceCriterion(
                description=criterion.description,
                visibility=criterion.visibility,
                id=criterion.id,
                critical=criterion.critical,
            )
        elif remedy is RequestedRemedy.RERUN_AND_QUARANTINE:
            pass  # checklist unchanged; isolation recorded separately
        else:  # REVISE_EXPECTATION (validated in _validate_decision)
            revised = decision.revised_criterion
            assert revised is not None
            # A revision must not unseal a hidden criterion.
            criteria[index] = replace(revised, visibility=criterion.visibility)
        return criteria

    def _rejudge(
        self, ticket: Ticket, dispute: AcceptanceDispute, *, note: str
    ) -> VerificationReport:
        """Re-judge the existing delivery; no worker redo required.

        The workspace was not frozen during the appeal, so the
        verdict event is marked ``rejudged_after_appeal`` with
        whether the delivery fingerprint changed since filing.
        """
        report = self._verify_and_record(
            ticket, rejudged_after_appeal=True, dispute=dispute
        )
        if report.budget_exceeded_reason is not None:
            self._emit(
                ticket,
                EventType.BUDGET_EXCEEDED,
                {
                    "reason": report.budget_exceeded_reason,
                    **self._budget_payload(ticket),
                },
            )
            self._transition(
                ticket,
                TicketStatus.BUDGET_EXCEEDED,
                note=report.budget_exceeded_reason,
            )
        elif report.conditional_pass:
            self._transition(
                ticket,
                TicketStatus.CONDITIONAL_PASS,
                note=f"{note}; conditional pass, non-critical criteria quarantined",
            )
        elif report.passed:
            self._transition(ticket, TicketStatus.DONE, note=note)
        else:
            self._transition(
                ticket, TicketStatus.READY, note=f"{note}; still failing, rework"
            )
        return report

    def unseal_audit(self, ticket: Ticket) -> AuditReport:
        """Unseal hidden criteria for audit after the ticket closes.

        Refused while the ticket is in flight (including
        ``REJECTED``/``APPEALED``). The log records that an
        unsealing happened, never the unsealed content.
        """
        self._restore(ticket, ticket.id)
        report = unseal_audit(ticket, self._last_reports.get(ticket.id))
        self._emit(
            ticket,
            EventType.AUDIT_UNSEALED,
            {
                "version": ticket.version,
                "checklist_hash": report.checklist_hash,
                "hidden_count": len(report.hidden),
            },
        )
        return report
