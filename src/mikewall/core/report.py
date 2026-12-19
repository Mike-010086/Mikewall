"""Delivery acceptance report: one ticket's record, rendered honestly.

``build_acceptance_report`` assembles a JSON-serializable dict from
records that already exist — a ticket, its verification report, a
budget account, the event log, appeal records — and
``render_acceptance_report`` renders that same dict as Markdown.
The dict is the single source of truth; the Markdown adds nothing.

Honesty rules, mirroring the rest of the framework:

- Data comes only from the records passed in (or reachable through
  the ``coordinator`` argument). Anything not provided is named in
  the ``missing`` list and rendered as missing — never invented,
  never silently treated as zero or as a pass. An explicitly empty
  record (``events=[]``, ``disputes=[]``) is different from an
  absent one and is reported as a recorded zero.
- Hidden criteria are aggregated to counts by status only: no
  descriptions, ids, expected values, params, or evidence, in
  either rendering. Appeal records that reference a hidden (or
  unknown) criterion have their evidence and rationale redacted
  for the same reason. This is still an operator-side record —
  the counts alone say how much hidden checklist exists — so do
  not hand it to a worker while a ticket is in flight.
- Criterion status is ``PASS`` / ``FAIL`` / ``UNVERIFIED``
  (the check could not be executed) / ``QUARANTINED`` (isolated
  as flaky) / ``NOT_RUN`` (no verdict on record). ``UNVERIFIED``
  and ``NOT_RUN`` never read as passes.
- The overall verdict distinguishes ``PASS`` from
  ``CONDITIONAL_PASS`` (decidable criteria passed, explicitly
  non-critical criteria quarantined unverified): a conditional
  pass is never rendered as all criteria passed.
- The worker's output text is not embedded (only its length and
  SHA-256, so a retained deliverable can be matched against what
  was judged); per-criterion evidence is the acceptance record.
  Experiment ground-truth fields on appeal records are never
  included.
- Unknown cost stays unknown: when part of the token consumption
  was never reported, ``cost_unknown`` / ``metering_estimated``
  are set and totals are a lower bound, not the bill.

Persistence: :func:`save_acceptance_report` writes the structured
report as JSON and :func:`load_acceptance_report` reads it back
(Markdown re-renders from the loaded dict, nothing re-derived).
:func:`build_report_from_events` regenerates a report from a
persisted event log alone (e.g. a SQLite ``EventLog`` reopened
after a restart): delivery hash, checklist version + freeze
hash, public per-item status/evidence, hidden counts, budget
snapshot, and unknown-cost flags all survive in the log.

Remaining boundaries, stated plainly: the log alone cannot
recover the goal/scope/constraints text, criterion descriptions
or check specs, hidden content (counts only, by design), the
output text itself (hash only), or evidence past the logged
2000-char cap (the evidence hash covers the full text); those
fields are named in ``missing``. The checklist salt is never
persisted, so a freeze hash regenerated from the log cannot be
recomputed from the log alone — matching it against a retained
checklist needs the ticket/salt or the audit unsealing. A saved
report file is an operator record, not a signed artifact: it
carries no tamper evidence of its own (anchor the event log's
head hash externally for that).
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import math
import os
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from mikewall.core.budget import Budget, BudgetStatus, BudgetUsage
from mikewall.core.checks import CheckStatus
from mikewall.core.events import EventLog, TicketEvent
from mikewall.core.ticket import Ticket
from mikewall.core.verifier import VerificationReport

__all__ = [
    "AcceptanceReport",
    "acceptance_report",
    "acceptance_report_from_events",
    "build_acceptance_report",
    "build_report_from_events",
    "load_acceptance_report",
    "render_acceptance_report",
    "save_acceptance_report",
]

_STATUS_LABEL = {
    CheckStatus.PASS: "PASS",
    CheckStatus.FAIL: "FAIL",
    CheckStatus.UNVERIFIABLE: "UNVERIFIED",
    CheckStatus.QUARANTINED: "QUARANTINED",
}


@dataclass(frozen=True)
class AcceptanceReport:
    """A built acceptance report: structured data plus renderings."""

    data: dict[str, Any]

    @property
    def passed(self) -> bool | None:
        """Releasable (full or conditional), or ``None`` if unrecorded."""
        outcome = self.data.get("outcome") or {}
        value = outcome.get("passed")
        return value if isinstance(value, bool) else None

    @property
    def verdict(self) -> str | None:
        """``pass`` | ``conditional_pass`` | ``fail`` | ``None``."""
        outcome = self.data.get("outcome") or {}
        value = outcome.get("verdict")
        return value if isinstance(value, str) else None

    @property
    def conditional_pass(self) -> bool:
        return self.verdict == "conditional_pass"

    def to_dict(self) -> dict[str, Any]:
        """Deep copy of the structured report (JSON-serializable)."""
        return copy.deepcopy(self.data)

    def to_json(self, **kwargs: Any) -> str:
        """The structured report as JSON text."""
        kwargs.setdefault("ensure_ascii", False)
        kwargs.setdefault("indent", 2)
        return json.dumps(self.data, **kwargs)

    def to_markdown(self) -> str:
        """The report as Markdown, rendered from the same dict."""
        return _render_markdown(self.data)

    __str__ = to_markdown


def _json_safe(value: Any) -> Any:
    """Coerce a record value into something ``json.dumps`` accepts."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, datetime):
        return value.isoformat()
    enum_value = getattr(value, "value", None)
    if isinstance(enum_value, (str, int)):
        return enum_value
    return str(value)


def _enum_value(value: Any) -> str | None:
    if value is None:
        return None
    raw = getattr(value, "value", value)
    return raw if isinstance(raw, str) else str(raw)


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _resolve_ticket(outcome: Any, ticket: Ticket | None) -> Ticket:
    if ticket is not None:
        resolved = ticket
    elif isinstance(outcome, Ticket):
        resolved = outcome
    else:
        resolved = getattr(outcome, "ticket", None)
    if not isinstance(resolved, Ticket):
        raise ValueError(
            "an acceptance report needs a ticket: pass outcome= a "
            "TicketOutcome (or a Ticket), or ticket= explicitly"
        )
    return resolved


def _usage_dict(usage: Any, source: str) -> tuple[dict[str, Any], str]:
    if isinstance(usage, BudgetUsage):
        return usage.as_dict(), source
    if isinstance(usage, Mapping):
        allowed = {"steps", "tokens", "elapsed_seconds", "metering_estimated"}
        unknown = set(usage) - allowed
        if unknown:
            raise ValueError(f"budget usage dict has unknown keys: {sorted(unknown)}")
        try:
            built = BudgetUsage(
                steps=usage.get("steps", 0),
                tokens=usage.get("tokens", 0),
                elapsed_seconds=usage.get("elapsed_seconds", 0.0),
                metering_estimated=usage.get("metering_estimated", False),
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid budget usage dict: {exc}") from exc
        return built.as_dict(), source
    raise TypeError(
        f"budget usage must be a BudgetUsage or dict, got {type(usage).__name__}"
    )


def _budget_section(
    *,
    ticket: Ticket,
    outcome: Any,
    report: VerificationReport | None,
    budget: Any,
    budget_usage: Any,
    coordinator: Any,
    missing: list[str],
) -> dict[str, Any]:
    limits: dict[str, Any] | None = None
    usage: dict[str, Any] | None = None
    usage_source: str | None = None
    exceeded: str | None = None

    if isinstance(budget, Budget):
        limits = {
            "max_steps": budget.max_steps,
            "max_tokens": budget.max_tokens,
            "max_seconds": budget.max_seconds,
        }
    elif isinstance(budget, BudgetStatus):
        usage, usage_source = _usage_dict(budget.usage, "provided_status")
        exceeded = budget.exceeded_reason
    elif isinstance(budget, (BudgetUsage, Mapping)):
        if isinstance(budget, Mapping) and set(budget) & {
            "max_steps",
            "max_tokens",
            "max_seconds",
        }:
            unknown = set(budget) - {"max_steps", "max_tokens", "max_seconds"}
            if unknown:
                raise ValueError(f"budget limits dict has unknown keys: {sorted(unknown)}")
            limits = {
                "max_steps": budget.get("max_steps"),
                "max_tokens": budget.get("max_tokens"),
                "max_seconds": budget.get("max_seconds"),
            }
            try:
                Budget(**limits)  # validate; an all-None dict limits nothing
            except (TypeError, ValueError) as exc:
                raise ValueError(f"invalid budget limits dict: {exc}") from exc
        else:
            usage, usage_source = _usage_dict(budget, "provided")
    elif budget is not None:
        raise TypeError(
            "budget must be a Budget, BudgetUsage, BudgetStatus, dict, or None; "
            f"got {type(budget).__name__}"
        )

    if limits is None and ticket.budget is not None:
        limits = {
            "max_steps": ticket.budget.max_steps,
            "max_tokens": ticket.budget.max_tokens,
            "max_seconds": ticket.budget.max_seconds,
        }
    if limits is None:
        missing.append("budget_limits")

    if budget_usage is not None:
        usage, usage_source = _usage_dict(budget_usage, "provided")
    if usage is None and coordinator is not None:
        query = getattr(coordinator, "budget_usage", None)
        if callable(query):
            recorded = query(ticket.id)
            if recorded is not None:
                usage, usage_source = _usage_dict(recorded, "coordinator_ledger")
    run = getattr(outcome, "run", None)
    run_status = getattr(run, "budget_status", None)
    if usage is None and isinstance(run_status, BudgetStatus):
        # The worker-run meter only: it does not include check
        # executions or appeal consumption, so label it partial
        # rather than presenting it as the whole account.
        usage, usage_source = _usage_dict(run_status.usage, "worker_run_partial")
    if usage is None:
        missing.append("budget_usage")
    if exceeded is None and report is not None:
        exceeded = report.budget_exceeded_reason
    if exceeded is None and isinstance(run_status, BudgetStatus):
        exceeded = run_status.exceeded_reason

    return {
        "limits": limits,
        "usage": usage,
        "usage_source": usage_source,
        "exceeded_reason": exceeded,
        "metering_estimated": (
            bool(usage["metering_estimated"]) if usage is not None else None
        ),
    }


def _recomputed_verdict(
    *,
    present: bool,
    decidable_statuses: list[str],
    quarantined_critical: int,
    quarantined_total: int,
    anomalies: Mapping[str, int],
    budget_exceeded: bool,
) -> str | None:
    """Overall verdict recomputed from per-item results.

    The report's own ``passed`` claim is never trusted: any
    anomaly (missing/NOT_RUN verdicts, duplicates, unmatched or
    rule-mismatched verdicts), a tripped budget, no decidable
    evidence, a decidable non-pass, or a quarantined critical
    criterion makes the whole thing ``fail``. Only then may
    quarantined non-critical criteria yield ``conditional_pass``.
    """
    if not present:
        return None
    if budget_exceeded or any(anomalies.values()):
        return "fail"
    if not decidable_statuses:
        return "fail"
    if any(status != "PASS" for status in decidable_statuses):
        return "fail"
    if quarantined_critical:
        return "fail"
    if quarantined_total:
        return "conditional_pass"
    return "pass"


def _criteria_section(
    ticket: Ticket, report: VerificationReport | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    verdicts = list(report.verdicts) if report is not None else []
    by_id: dict[str, Any] = {}
    duplicates = 0
    for verdict in verdicts:
        if verdict.check_id in by_id:
            duplicates += 1
            continue
        by_id[verdict.check_id] = verdict
    known = {criterion.id: criterion for criterion in ticket.acceptance_criteria}
    unmatched = sum(1 for verdict in verdicts if verdict.check_id not in known)
    # Same id, different rule: a verdict on a swapped expectation
    # is not a verdict on this checklist item.
    mismatched = sum(
        1
        for verdict in verdicts
        if verdict.check_id in known
        and not known[verdict.check_id].same_rule(verdict.criterion)
    )
    not_run = sum(1 for criterion in ticket.acceptance_criteria if criterion.id not in by_id)
    anomalies = {
        "duplicate_verdicts": duplicates,
        "unmatched_verdicts": unmatched,
        "mismatched_verdicts": mismatched,
        "not_run": not_run if report is not None else 0,
    }

    public: list[dict[str, Any]] = []
    hidden_counts = {
        "total": 0,
        "passed": 0,
        "failed": 0,
        "unverified": 0,
        "quarantined": 0,
        "quarantined_critical": 0,
        "quarantined_noncritical": 0,
        "not_run": 0,
    }
    summary = {
        "public_total": 0,
        "pass": 0,
        "fail": 0,
        "unverified": 0,
        "quarantined": 0,
        "not_run": 0,
        "unmatched_verdicts": unmatched,
        "duplicate_verdicts": duplicates,
        "mismatched_verdicts": mismatched,
    }
    bucket = {
        "PASS": "passed",
        "FAIL": "failed",
        "UNVERIFIED": "unverified",
        "QUARANTINED": "quarantined",
        "NOT_RUN": "not_run",
    }
    decidable_statuses: list[str] = []
    quarantined_critical = 0
    quarantined_total = 0
    for criterion in ticket.acceptance_criteria:
        verdict = by_id.get(criterion.id)
        if verdict is None:
            label = "NOT_RUN"
        elif verdict.status in _STATUS_LABEL:
            label = _STATUS_LABEL[verdict.status]
        else:
            label = "UNVERIFIED"
            anomalies["mismatched_verdicts"] += 1
            summary["mismatched_verdicts"] += 1
        if label == "QUARANTINED":
            quarantined_total += 1
            if criterion.critical:
                quarantined_critical += 1
        elif label != "NOT_RUN":
            decidable_statuses.append(label)
        if criterion.is_hidden:
            hidden_counts["total"] += 1
            hidden_counts[bucket[label]] += 1
            if label == "QUARANTINED":
                key = (
                    "quarantined_critical"
                    if criterion.critical
                    else "quarantined_noncritical"
                )
                hidden_counts[key] += 1
            continue
        summary["public_total"] += 1
        summary_key = {"PASS": "pass", "FAIL": "fail"}.get(label, bucket[label])
        summary[summary_key] += 1
        public.append(
            {
                "id": criterion.id,
                "description": criterion.description,
                "status": label,
                "critical": bool(criterion.critical),
                "evidence": verdict.evidence if verdict is not None else None,
                "evidence_hash": verdict.evidence_hash if verdict is not None else None,
                "reruns": verdict.reruns if verdict is not None else None,
                "check": {
                    "contains": criterion.contains,
                    "check_type": criterion.check_type,
                    "params": _json_safe(dict(criterion.params))
                    if criterion.params is not None
                    else None,
                },
            }
        )
    hidden_counts["not_passed"] = hidden_counts["total"] - hidden_counts["passed"]
    criteria = {"public": public, "hidden": hidden_counts, "summary": summary}

    verdict_value = _recomputed_verdict(
        present=report is not None,
        decidable_statuses=decidable_statuses,
        quarantined_critical=quarantined_critical,
        quarantined_total=quarantined_total,
        anomalies=anomalies,
        budget_exceeded=bool(
            report is not None and report.budget_exceeded_reason is not None
        ),
    )
    if report is None:
        verification: dict[str, Any] = {
            "present": False,
            "passed": None,
            "verdict": None,
            "full_pass": None,
            "conditional_pass": None,
            "anomalies": anomalies,
            "rerun_count": None,
            "check_executions": None,
            "budget_exceeded_reason": None,
            "quarantined_public_ids": [],
            "quarantined_hidden_count": 0,
        }
    else:
        public_ids = {c.id for c in ticket.public_criteria}
        quarantined_ids = {v.check_id for v in report.quarantined} | set(
            report.quarantined_ids
        )
        verification = {
            "present": True,
            # Recomputed from the per-item results above; the
            # report object's own claim is not trusted.
            "passed": verdict_value in ("pass", "conditional_pass"),
            "verdict": verdict_value,
            "full_pass": verdict_value == "pass",
            "conditional_pass": verdict_value == "conditional_pass",
            "anomalies": anomalies,
            "rerun_count": report.rerun_count,
            "check_executions": report.check_executions,
            "budget_exceeded_reason": report.budget_exceeded_reason,
            "quarantined_public_ids": sorted(
                item for item in quarantined_ids if item in public_ids
            ),
            "quarantined_hidden_count": sum(
                1 for item in quarantined_ids if item not in public_ids
            ),
        }
    return criteria, verification


def _events_section(
    ticket: Ticket, events: Any, coordinator: Any, missing: list[str]
) -> dict[str, Any]:
    if events is None and coordinator is not None:
        events = getattr(coordinator, "event_log", None)
    if events is None:
        missing.append("event_log")
        return {
            "present": False,
            "count": None,
            "by_type": {},
            "trajectory": [],
            "last_event_hash": None,
            "excluded_other_ticket": 0,
        }
    if isinstance(events, EventLog):
        records: list[Any] = list(events.events(ticket.id))
        excluded = 0
    elif isinstance(events, Iterable) and not isinstance(events, (str, bytes, Mapping)):
        records = []
        excluded = 0
        for item in events:
            owner = (
                item.ticket_id
                if isinstance(item, TicketEvent)
                else item.get("ticket_id")
                if isinstance(item, Mapping)
                else None
            )
            if owner is not None and owner != ticket.id:
                excluded += 1
                continue
            records.append(item)
    else:
        raise TypeError(
            "events must be an EventLog, an iterable of TicketEvent/dict, or None; "
            f"got {type(events).__name__}"
        )

    trajectory: list[dict[str, Any]] = []
    by_type: dict[str, int] = {}
    last_hash: str | None = None
    for item in records:
        if isinstance(item, TicketEvent):
            seq, type_, at, digest = item.seq, item.type.value, _iso(item.at), item.hash
        elif isinstance(item, Mapping):
            seq = item.get("seq")
            type_ = _enum_value(item.get("type"))
            at = _iso(item.get("at"))
            digest = item.get("hash") if isinstance(item.get("hash"), str) else None
            if type_ is None:
                raise ValueError(f"event record has no type: {item!r}")
        else:
            raise TypeError(
                f"event records must be TicketEvent or dict, got {type(item).__name__}"
            )
        # Payloads are deliberately not copied: the trajectory is a
        # summary, and payloads may carry filer evidence.
        trajectory.append({"seq": seq, "type": type_, "at": at})
        by_type[type_] = by_type.get(type_, 0) + 1
        last_hash = digest
    return {
        "present": True,
        "count": len(trajectory),
        "by_type": dict(sorted(by_type.items())),
        "trajectory": trajectory,
        "last_event_hash": last_hash,
        "excluded_other_ticket": excluded,
    }


def _appeals_section(
    ticket: Ticket, disputes: Any, coordinator: Any, missing: list[str]
) -> dict[str, Any]:
    if disputes is None and coordinator is not None:
        query = getattr(coordinator, "disputes", None)
        if callable(query):
            disputes = query(ticket.id)
    if disputes is None:
        missing.append("appeal_records")
        return {"present": False, "count": None, "records": []}
    if isinstance(disputes, (str, bytes, Mapping)) or not isinstance(disputes, Iterable):
        raise TypeError(
            f"disputes must be an iterable of appeal records or None, "
            f"got {type(disputes).__name__}"
        )
    public_ids = {c.id for c in ticket.public_criteria}
    hidden_ids = {c.id for c in ticket.hidden_criteria}
    records: list[dict[str, Any]] = []
    for dispute in disputes:
        criterion_id = getattr(dispute, "criterion_id", None)
        if criterion_id in public_ids:
            criterion_ref: str | None = criterion_id
            redacted = False
        elif criterion_id in hidden_ids:
            criterion_ref = "hidden"
            redacted = True
        else:
            # Unknown criterion: fail safe and redact like hidden.
            criterion_ref = "unknown"
            redacted = True
        records.append(
            {
                "id": getattr(dispute, "id", None),
                "criterion": criterion_ref,
                "claim_type": _enum_value(getattr(dispute, "claim_type", None)),
                "requested_remedy": _enum_value(
                    getattr(dispute, "requested_remedy", None)
                ),
                "status": _enum_value(getattr(dispute, "status", None)),
                "filed_by": getattr(dispute, "filed_by", None),
                "created_at": _iso(getattr(dispute, "created_at", None)),
                "evidence": None if redacted else getattr(dispute, "evidence", None),
                "evidence_redacted": redacted,
                "rationale": None if redacted else (getattr(dispute, "rationale", "") or None),
                "adjudicator_id": getattr(dispute, "adjudicator_id", None),
                "rerun_statuses": []
                if redacted
                else list(getattr(dispute, "rerun_statuses", ()) or ()),
                "workspace_changed_during_appeal": getattr(
                    dispute, "workspace_changed_during_appeal", None
                ),
                "metering_estimated": bool(
                    getattr(dispute, "metering_estimated", False)
                ),
            }
        )
    return {"present": True, "count": len(records), "records": records}


def _delivery_section(
    outcome: Any, ticket: Ticket, missing: list[str]
) -> dict[str, Any]:
    """Delivery summary: output hash/size, never the output text."""
    run = getattr(outcome, "run", None)
    result = getattr(run, "result", None)
    if result is None:
        result = ticket.result
    if result is None:
        missing.append("delivery")
        return {
            "present": False,
            "output_sha256": None,
            "output_chars": None,
            "succeeded": None,
            "steps": None,
            "tool_calls": [],
        }
    output = getattr(result, "output", "")
    text = output if isinstance(output, str) else ""
    return {
        "present": True,
        "output_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "output_chars": len(text) if isinstance(output, str) else None,
        "succeeded": getattr(result, "succeeded", None),
        "steps": getattr(result, "steps", None),
        "tool_calls": [str(name) for name in (getattr(result, "tool_calls", []) or [])],
    }


def _workspace_section(outcome: Any, missing: list[str]) -> dict[str, Any]:
    """Pre-existing vs. produced-this-run diff, or its absence.

    Without a snapshot diff the report says so and claims
    nothing about which files this run produced: a passing file
    check on a pre-existing file is not evidence of production.
    """
    diff = getattr(outcome, "workspace_diff", None)
    if diff is None:
        missing.append("workspace_snapshot_diff")
        return {
            "present": False,
            "boundary": (
                "workspace was not snapshotted; pre-existing files "
                "cannot be distinguished from files this run produced"
            ),
        }
    to_dict = getattr(diff, "to_dict", None)
    if callable(to_dict):
        return dict(to_dict())
    if isinstance(diff, Mapping):
        return copy.deepcopy(dict(diff))
    missing.append("workspace_snapshot_diff")
    return {"present": False, "boundary": "workspace diff record is malformed"}


def _outcome_section(
    outcome: Any,
    report: VerificationReport | None,
    verification: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    run = getattr(outcome, "run", None)
    result = getattr(run, "result", None)
    worker: dict[str, Any] | None = None
    cost_unknown: bool | None = None
    if result is not None:
        usage = getattr(run, "usage", None)
        usage_known = getattr(usage, "known", None) is True if usage is not None else None
        cost_unknown = (not usage_known) if usage is not None else None
        if bool(getattr(run, "metering_estimated", False)):
            cost_unknown = True
        trace = getattr(run, "trace", []) or []
        by_kind: dict[str, int] = {}
        for step in trace:
            kind = str(getattr(step, "kind", "unknown"))
            by_kind[kind] = by_kind.get(kind, 0) + 1
        output = getattr(result, "output", "")
        worker = {
            "succeeded": getattr(result, "succeeded", None),
            "error": getattr(result, "error", None),
            "steps": getattr(result, "steps", None),
            "tool_calls": [str(name) for name in (getattr(result, "tool_calls", []) or [])],
            "output_chars": len(output) if isinstance(output, str) else None,
            "usage": {
                "prompt_tokens": getattr(usage, "prompt_tokens", None),
                "completion_tokens": getattr(usage, "completion_tokens", None),
                "total_tokens": getattr(usage, "total_tokens", None),
                # False = part of the consumption was never
                # reported; totals are a lower bound.
                "known": usage_known,
                "cost_unknown": cost_unknown,
            }
            if usage is not None
            else None,
            "trace_steps": len(trace),
            "trace_by_kind": dict(sorted(by_kind.items())),
        }
    metering = getattr(outcome, "metering_estimated", None)
    metering_value = bool(metering) if isinstance(metering, bool) else None
    if cost_unknown is None and metering_value is not None:
        cost_unknown = metering_value
    # Overall verdict is the recomputed one (per-item anomalies
    # included), never the report object's own claim.
    recomputed = verification or {}
    return {
        "passed": recomputed.get("passed") if report is not None else None,
        "verdict": recomputed.get("verdict") if report is not None else None,
        "full_pass": recomputed.get("full_pass") if report is not None else None,
        "conditional_pass": (
            recomputed.get("conditional_pass") if report is not None else None
        ),
        "failure_reason": getattr(outcome, "failure_reason", None),
        "metering_estimated": metering_value,
        "cost_unknown": cost_unknown,
        "worker": worker,
    }


def build_acceptance_report(
    outcome: Any = None,
    *,
    ticket: Ticket | None = None,
    report: VerificationReport | None = None,
    budget: Any = None,
    budget_usage: Any = None,
    events: Any = None,
    disputes: Any = None,
    coordinator: Any = None,
) -> dict[str, Any]:
    """Assemble the structured acceptance report from existing records.

    Args:
        outcome: A ``TicketOutcome`` (ticket, run, and report are
            read from it) or a bare ``Ticket``. Optional when
            ``ticket=`` is given.
        ticket: The ticket, overriding ``outcome.ticket``.
        report: The ``VerificationReport``, overriding
            ``outcome.report``. Absent means every criterion is
            ``NOT_RUN`` and the overall verdict is ``None``.
        budget: Declared limits (``Budget`` or limits dict) and/or
            a recorded account (``BudgetUsage`` / ``BudgetStatus``
            / usage dict).
        budget_usage: The recorded account, if not carried by
            ``budget``. Without it, the account is read from
            ``coordinator.budget_usage(ticket_id)`` when available,
            else from the worker run's meter (labelled partial),
            else reported missing.
        events: An ``EventLog`` or iterable of ``TicketEvent`` /
            event dicts. Without it, ``coordinator.event_log`` is
            used when present. Only seq/type/time are summarized;
            payloads are never copied.
        disputes: Appeal records for this ticket. Without it,
            ``coordinator.disputes(ticket_id)`` is used when
            available. ``[]`` records "no appeals"; omitting it
            records "appeal records not provided".
        coordinator: Optional coordinator to source the budget
            account, event log, and appeal records from.

    Returns:
        A JSON-serializable dict (``schema_version`` 2). See the
        module docstring for the honesty and redaction rules.
    """
    resolved_ticket = _resolve_ticket(outcome, ticket)
    if report is None:
        candidate = getattr(outcome, "report", None)
        report = candidate if isinstance(candidate, VerificationReport) else None
    elif not isinstance(report, VerificationReport):
        raise TypeError(
            f"report must be a VerificationReport or None, got {type(report).__name__}"
        )

    missing: list[str] = []
    if report is None:
        missing.append("verification_report")
    criteria, verification = _criteria_section(resolved_ticket, report)
    budget_section = _budget_section(
        ticket=resolved_ticket,
        outcome=outcome,
        report=report,
        budget=budget,
        budget_usage=budget_usage,
        coordinator=coordinator,
        missing=missing,
    )
    events_section = _events_section(resolved_ticket, events, coordinator, missing)
    appeals_section = _appeals_section(resolved_ticket, disputes, coordinator, missing)
    if getattr(outcome, "run", None) is None:
        missing.append("worker_run")
    delivery = _delivery_section(outcome, resolved_ticket, missing)
    workspace = _workspace_section(outcome, missing)
    outcome_section = _outcome_section(outcome, report, verification)
    # Unknown cost is one fact with two views (worker usage and
    # the budget account); either flagging it marks both.
    cost_unknown = bool(
        outcome_section.get("cost_unknown") or budget_section.get("metering_estimated")
    )
    if outcome_section.get("cost_unknown") is None and (
        budget_section.get("metering_estimated") is not None
    ):
        outcome_section["cost_unknown"] = cost_unknown
    budget_section["cost_unknown"] = (
        cost_unknown if budget_section.get("usage") is not None else None
    )
    freeze_hash = resolved_ticket.frozen_checklist_hash
    if freeze_hash is None:
        missing.append("checklist_freeze_hash")

    return {
        "schema_version": 2,
        "ticket": {
            "id": resolved_ticket.id,
            "title": resolved_ticket.title,
            "goal": resolved_ticket.goal,
            "background": resolved_ticket.background,
            "scope": resolved_ticket.scope,
            "status": _enum_value(resolved_ticket.status),
            "version": resolved_ticket.version,
            "created_at": _iso(resolved_ticket.created_at),
            "constraints": list(resolved_ticket.constraints),
        },
        "checklist": {
            "version": resolved_ticket.version,
            "freeze_hash": freeze_hash,
            "public_count": len(resolved_ticket.public_criteria),
            "hidden_count": len(resolved_ticket.hidden_criteria),
        },
        "delivery": delivery,
        "workspace": workspace,
        "outcome": outcome_section,
        "criteria": criteria,
        "verification": verification,
        "budget": budget_section,
        "events": events_section,
        "appeals": appeals_section,
        "missing": missing,
    }


def acceptance_report(outcome: Any = None, **kwargs: Any) -> AcceptanceReport:
    """Build an :class:`AcceptanceReport` (dict + JSON + Markdown)."""
    return AcceptanceReport(build_acceptance_report(outcome, **kwargs))


def _recompute_from_data(data: Mapping[str, Any]) -> str | None:
    """Recompute the overall verdict from a report dict's items.

    Used by every independent entry point (load, save, render,
    event-log regeneration) so a stored or transmitted
    ``passed: true`` cannot survive per-item anomalies:
    NOT_RUN/duplicate/unmatched/mismatched items, decidable
    non-passes, quarantined critical criteria, or a tripped
    budget all recompute to ``fail``.
    """
    verification = data.get("verification") or {}
    if not verification.get("present"):
        # No verification record: a legitimate report claims no
        # verdict (passed/verdict are None). A stored claim of pass
        # with the verification section deleted/emptied is a tamper,
        # not evidence — recompute to fail.
        outcome = data.get("outcome") or {}
        claims = (outcome.get("passed"), verification.get("passed"))
        verdicts = (outcome.get("verdict"), verification.get("verdict"))
        if any(c is True for c in claims) or any(
            v in ("pass", "conditional_pass") for v in verdicts
        ):
            return "fail"
        return None
    criteria = data.get("criteria") or {}
    public = criteria.get("public") or []
    hidden = criteria.get("hidden") or {}
    summary = criteria.get("summary") or {}
    anomalies = dict(verification.get("anomalies") or {})
    ids = [item.get("id") for item in public if isinstance(item, Mapping)]
    anomalies["duplicate_verdicts"] = max(
        int(anomalies.get("duplicate_verdicts") or 0),
        len(ids) - len(set(ids)),
    )
    for key in ("unmatched_verdicts", "mismatched_verdicts"):
        anomalies[key] = max(
            int(anomalies.get(key) or 0), int(summary.get(key) or 0)
        )
    decidable: list[str] = []
    quarantined_critical = 0
    quarantined_total = 0
    not_run = 0
    for item in public:
        if not isinstance(item, Mapping):
            anomalies["mismatched_verdicts"] = (
                int(anomalies.get("mismatched_verdicts") or 0) + 1
            )
            continue
        status = item.get("status")
        if status == "NOT_RUN":
            not_run += 1
        elif status == "QUARANTINED":
            quarantined_total += 1
            # Unknown criticality cannot prove non-critical.
            if item.get("critical") is not False:
                quarantined_critical += 1
        elif status in ("PASS", "FAIL", "UNVERIFIED"):
            decidable.append(str(status))
        else:
            anomalies["mismatched_verdicts"] = (
                int(anomalies.get("mismatched_verdicts") or 0) + 1
            )
    anomalies["not_run"] = max(int(anomalies.get("not_run") or 0), not_run)

    # Cross-check the summary counts against the per-item list: a
    # partial tamper that flips an item FAIL->PASS (and the outcome)
    # but leaves summary.fail=1 is internally inconsistent and must
    # recompute to fail, not pass. (A fully self-consistent forgery
    # is undetectable without a signature; that boundary stands.)
    computed_summary = {
        "public_total": len(public),
        "pass": sum(1 for i in public if isinstance(i, Mapping) and i.get("status") == "PASS"),
        "fail": sum(1 for i in public if isinstance(i, Mapping) and i.get("status") == "FAIL"),
        "unverified": sum(
            1 for i in public if isinstance(i, Mapping) and i.get("status") == "UNVERIFIED"
        ),
        "quarantined": sum(
            1 for i in public if isinstance(i, Mapping) and i.get("status") == "QUARANTINED"
        ),
        "not_run": not_run,
    }
    for key, computed in computed_summary.items():
        recorded = summary.get(key)
        if (
            isinstance(recorded, int)
            and not isinstance(recorded, bool)
            and recorded != computed
        ):
            anomalies["mismatched_verdicts"] = (
                int(anomalies.get("mismatched_verdicts") or 0) + 1
            )
    # Hidden-count arithmetic must close the same way.
    if isinstance(hidden.get("total"), int):
        parts = sum(
            int(hidden.get(k) or 0)
            for k in ("passed", "failed", "unverified", "quarantined", "not_run")
        )
        not_passed = hidden.get("not_passed")
        if parts != int(hidden["total"]) or (
            isinstance(not_passed, int)
            and not_passed != int(hidden["total"]) - int(hidden.get("passed") or 0)
        ):
            anomalies["mismatched_verdicts"] = (
                int(anomalies.get("mismatched_verdicts") or 0) + 1
            )

    hidden_total = hidden.get("total")
    if isinstance(hidden_total, int):
        hidden_not_run = int(hidden.get("not_run") or 0)
        anomalies["not_run"] = max(int(anomalies.get("not_run") or 0), hidden_not_run)
        for _ in range(int(hidden.get("failed") or 0)):
            decidable.append("FAIL")
        for _ in range(int(hidden.get("unverified") or 0)):
            decidable.append("UNVERIFIED")
        for _ in range(int(hidden.get("passed") or 0)):
            decidable.append("PASS")
        quarantined_total += int(hidden.get("quarantined") or 0)
        quarantined_critical += int(hidden.get("quarantined_critical") or 0)
        if int(hidden.get("quarantined") or 0) and hidden.get(
            "quarantined_critical"
        ) is None:
            quarantined_critical += int(hidden.get("quarantined") or 0)
    else:
        # Event-log regeneration: hidden total is sealed, only
        # not-passed / quarantined counts survive. Anything
        # not-passed beyond quarantined non-critical is a
        # decidable failure; a missing count proves nothing.
        hidden_not_passed = hidden.get("not_passed")
        hidden_quarantined = hidden.get("quarantined")
        hidden_critical = hidden.get("quarantined_critical")
        if hidden_not_passed is None:
            anomalies["not_run"] = int(anomalies.get("not_run") or 0) + 1
        else:
            quarantined_total += int(hidden_quarantined or 0)
            if hidden_critical is None and hidden_quarantined:
                quarantined_critical += int(hidden_quarantined)
            else:
                quarantined_critical += int(hidden_critical or 0)
            noncritical = int(hidden_quarantined or 0) - int(hidden_critical or 0)
            if int(hidden_not_passed) > max(noncritical, 0):
                decidable.append("FAIL")
            elif not decidable and int(hidden_not_passed) == 0:
                # No public items and no hidden failures: hidden
                # criteria passed (or there were none and public
                # coverage is checked via anomalies elsewhere).
                checklist = data.get("checklist") or {}
                if checklist.get("public_count") == 0:
                    decidable.append("PASS")
    budget = data.get("budget") or {}
    return _recomputed_verdict(
        present=True,
        decidable_statuses=decidable,
        quarantined_critical=quarantined_critical,
        quarantined_total=quarantined_total,
        anomalies={k: int(v or 0) for k, v in anomalies.items()},
        budget_exceeded=bool(
            verification.get("budget_exceeded_reason")
            or budget.get("exceeded_reason")
        ),
    )


def _apply_recomputed(data: dict[str, Any]) -> dict[str, Any]:
    """Overwrite outcome/verification verdicts with the recomputed one."""
    verdict = _recompute_from_data(data)
    if verdict is None:
        return data
    for section_name in ("outcome", "verification"):
        section = data.get(section_name)
        if isinstance(section, dict):
            section["passed"] = verdict in ("pass", "conditional_pass")
            section["verdict"] = verdict
            section["full_pass"] = verdict == "pass"
            section["conditional_pass"] = verdict == "conditional_pass"
    return data


def save_acceptance_report(
    report: Any, path: str | Path, *, overwrite: bool = False
) -> Path:
    """Persist a report as JSON so it survives a restart.

    Accepts an :class:`AcceptanceReport`, a report dict, or an
    outcome (built first). The write is atomic (temp file +
    rename in the same directory) and refuses to overwrite an
    existing non-empty file unless ``overwrite=True`` — an
    acceptance record must not be silently clobbered. The file
    is an operator record with no tamper evidence of its own;
    see the module docstring.
    """
    if isinstance(report, AcceptanceReport):
        data = report.to_dict()
    elif isinstance(report, Mapping):
        data = copy.deepcopy(dict(report))
    else:
        data = build_acceptance_report(report)
    _validate_report_data(data)
    _apply_recomputed(data)
    target = Path(path)
    if not overwrite and target.exists() and target.stat().st_size > 0:
        raise ValueError(
            f"refusing to overwrite non-empty report file {target}; "
            "pass overwrite=True to replace it"
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    handle, temp_name = tempfile.mkstemp(
        dir=str(target.parent), prefix=target.name + ".", suffix=".tmp"
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(temp_name, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp_name)
        raise
    return target


def _validate_report_data(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("acceptance report data must be an object")
    if data.get("schema_version") not in (1, 2):
        raise ValueError(
            f"unsupported acceptance report schema_version "
            f"{data.get('schema_version')!r}"
        )
    for key in ("ticket", "outcome", "criteria", "verification", "budget", "missing"):
        if key not in data:
            raise ValueError(f"acceptance report data is missing {key!r}")
    return data


def load_acceptance_report(path: str | Path) -> AcceptanceReport:
    """Load a report saved by :func:`save_acceptance_report`.

    Markdown re-renders from the loaded dict; nothing is
    re-derived and no ticket/worker objects are needed.
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"cannot read acceptance report at {path}: {exc}") from exc
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"acceptance report at {path} is not valid JSON: {exc}") from exc
    return AcceptanceReport(_apply_recomputed(_validate_report_data(data)))


def _event_records(events: Any, ticket_id: str) -> list[dict[str, Any]]:
    """Normalize an EventLog / event iterable to payload dicts."""
    if isinstance(events, EventLog):
        items: list[Any] = list(events.events(ticket_id))
    elif isinstance(events, Iterable) and not isinstance(events, (str, bytes, Mapping)):
        items = [
            item
            for item in events
            if (
                item.ticket_id
                if isinstance(item, TicketEvent)
                else item.get("ticket_id")
                if isinstance(item, Mapping)
                else None
            )
            in (None, ticket_id)
        ]
    else:
        raise TypeError(
            "events must be an EventLog or an iterable of TicketEvent/dict, "
            f"got {type(events).__name__}"
        )
    records: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, TicketEvent):
            records.append(
                {
                    "seq": item.seq,
                    "type": item.type.value,
                    "at": _iso(item.at),
                    "hash": item.hash,
                    "payload": copy.deepcopy(item.payload),
                }
            )
        elif isinstance(item, Mapping):
            payload = item.get("payload")
            records.append(
                {
                    "seq": item.get("seq"),
                    "type": _enum_value(item.get("type")),
                    "at": _iso(item.get("at")),
                    "hash": item.get("hash") if isinstance(item.get("hash"), str) else None,
                    "payload": copy.deepcopy(dict(payload))
                    if isinstance(payload, Mapping)
                    else {},
                }
            )
        else:
            raise TypeError(
                f"event records must be TicketEvent or dict, got {type(item).__name__}"
            )
    return records


def build_report_from_events(events: Any, ticket_id: str) -> dict[str, Any]:
    """Regenerate an acceptance report from a persisted event log.

    This is the after-restart path: reopen the SQLite
    ``EventLog`` (or load its JSONL export) and rebuild the
    report for ``ticket_id`` with no ticket/worker objects.
    Delivery hash, checklist version + freeze hash, public
    per-item status/evidence, hidden counts, the budget snapshot,
    and unknown-cost flags are recovered from event payloads.
    What the log never contained — goal/scope text, criterion
    descriptions/check specs, hidden content, output text — is
    ``None`` and named in ``missing``, never invented. Raises
    ``ValueError`` when the log holds no events for the ticket.
    """
    if not isinstance(ticket_id, str) or not ticket_id.strip():
        raise ValueError("ticket_id must be a non-empty string")
    records = _event_records(events, ticket_id)
    if not records:
        raise ValueError(f"event log holds no events for ticket {ticket_id!r}")

    missing: list[str] = [
        "ticket_goal_background_scope",
        "criterion_descriptions_and_checks",
        "output_text",
    ]
    title = None
    status = None
    version = None
    freeze_hash = None
    public_count = None
    delivery: dict[str, Any] | None = None
    usage: dict[str, Any] | None = None
    budget_usage: dict[str, Any] | None = None
    verdict_payload: dict[str, Any] | None = None
    workspace_diff: dict[str, Any] | None = None
    appeal_records: list[dict[str, Any]] = []
    budget_exceeded_reason = None
    metering_estimated = False

    for record in records:
        payload = record["payload"]
        if payload.get("metering_estimated"):
            metering_estimated = True
        snapshot = payload.get("budget_usage")
        if isinstance(snapshot, Mapping):
            budget_usage = dict(snapshot)
            if snapshot.get("metering_estimated"):
                metering_estimated = True
        type_ = record["type"]
        if type_ == "ticket_created":
            title = payload.get("title") or title
            version = payload.get("version", version)
        elif type_ == "checklist_frozen":
            version = payload.get("version", version)
            freeze_hash = payload.get("checklist_hash") or freeze_hash
            if isinstance(payload.get("public_count"), int):
                public_count = payload["public_count"]
        elif type_ == "status_changed":
            status = payload.get("to") or status
        elif type_ == "worker_submitted":
            if isinstance(payload.get("delivery"), Mapping):
                delivery = dict(payload["delivery"])
            if isinstance(payload.get("usage"), Mapping):
                usage = dict(payload["usage"])
            if isinstance(payload.get("workspace_diff"), Mapping):
                workspace_diff = dict(payload["workspace_diff"])
        elif type_ == "verdict_recorded":
            verdict_payload = payload
            version = payload.get("version", version)
            freeze_hash = payload.get("checklist_hash") or freeze_hash
        elif type_ == "budget_exceeded":
            budget_exceeded_reason = payload.get("reason") or budget_exceeded_reason
            if isinstance(payload.get("usage"), Mapping):
                usage = dict(payload["usage"])
        elif type_ in ("appeal_filed", "appeal_resolved"):
            appeal_records.append(
                {
                    "id": payload.get("dispute_id"),
                    "criterion": payload.get("criterion_id") or "hidden",
                    "claim_type": payload.get("claim_type"),
                    "requested_remedy": payload.get("requested_remedy"),
                    "status": payload.get("outcome"),
                    "filed_by": payload.get("filed_by"),
                    "created_at": record["at"],
                    "evidence": None,
                    "evidence_redacted": True,
                    "rationale": None,
                    "adjudicator_id": payload.get("adjudicator_id"),
                    "rerun_statuses": [],
                    "workspace_changed_during_appeal": None,
                    "metering_estimated": bool(payload.get("metering_estimated")),
                }
            )

    if freeze_hash is None:
        missing.append("checklist_freeze_hash")
    if delivery is None:
        missing.append("delivery")
        delivery_section: dict[str, Any] = {
            "present": False,
            "output_sha256": None,
            "output_chars": None,
            "succeeded": None,
            "steps": None,
            "tool_calls": [],
        }
    else:
        delivery_section = {
            "present": True,
            "output_sha256": delivery.get("output_sha256"),
            "output_chars": delivery.get("output_chars"),
            "succeeded": None,
            "steps": delivery.get("steps"),
            "tool_calls": list(delivery.get("tool_calls") or []),
        }

    public: list[dict[str, Any]] = []
    summary = {
        "public_total": 0,
        "pass": 0,
        "fail": 0,
        "unverified": 0,
        "quarantined": 0,
        "not_run": 0,
        "unmatched_verdicts": 0,
        "duplicate_verdicts": 0,
        "mismatched_verdicts": 0,
    }
    hidden_counts: dict[str, Any] = {
        "total": None,
        "passed": None,
        "failed": None,
        "unverified": None,
        "quarantined": None,
        "quarantined_critical": None,
        "quarantined_noncritical": None,
        "not_run": None,
        "not_passed": None,
    }
    verification: dict[str, Any]
    verdict: str | None = None
    passed: bool | None = None
    if verdict_payload is None:
        missing.append("verification_report")
        verification = {
            "present": False,
            "passed": None,
            "verdict": None,
            "full_pass": None,
            "conditional_pass": None,
            "anomalies": {
                "duplicate_verdicts": 0,
                "unmatched_verdicts": 0,
                "mismatched_verdicts": 0,
                "not_run": 0,
            },
            "rerun_count": None,
            "check_executions": None,
            "budget_exceeded_reason": budget_exceeded_reason,
            "quarantined_public_ids": [],
            "quarantined_hidden_count": 0,
        }
    else:
        passed = verdict_payload.get("passed")
        passed = passed if isinstance(passed, bool) else None
        verdict = verdict_payload.get("outcome")
        if verdict not in ("pass", "conditional_pass", "fail"):
            verdict = "pass" if passed else "fail" if passed is False else None
        status_label = {
            "pass": "PASS",
            "fail": "FAIL",
            "unverifiable": "UNVERIFIED",
            "quarantined": "QUARANTINED",
        }
        summary_key = {
            "PASS": "pass",
            "FAIL": "fail",
            "UNVERIFIED": "unverified",
            "QUARANTINED": "quarantined",
        }
        for item in verdict_payload.get("public") or []:
            if not isinstance(item, Mapping):
                continue
            label = status_label.get(str(item.get("status")), "NOT_RUN")
            summary["public_total"] += 1
            if label in summary_key:
                summary[summary_key[label]] += 1
            public.append(
                {
                    "id": item.get("check_id"),
                    "description": None,
                    "status": label,
                    "critical": item.get("critical"),
                    "evidence": item.get("evidence"),
                    "evidence_hash": item.get("evidence_hash"),
                    "reruns": item.get("reruns"),
                    "check": None,
                }
            )
        hidden_counts["not_passed"] = verdict_payload.get("hidden_not_passed")
        hidden_counts["quarantined"] = verdict_payload.get(
            "quarantined_hidden_count"
        )
        hidden_counts["quarantined_critical"] = verdict_payload.get(
            "quarantined_hidden_critical_count"
        )
        if isinstance(hidden_counts["quarantined"], int) and isinstance(
            hidden_counts["quarantined_critical"], int
        ):
            hidden_counts["quarantined_noncritical"] = (
                hidden_counts["quarantined"] - hidden_counts["quarantined_critical"]
            )
        public_ids = [item["id"] for item in public]
        duplicate_count = len(public_ids) - len(set(public_ids))
        summary["duplicate_verdicts"] = duplicate_count
        count_mismatch = (
            abs(public_count - len(public))
            if isinstance(public_count, int)
            else 0
        )
        summary["not_run"] = count_mismatch
        verification = {
            "present": True,
            "anomalies": {
                "duplicate_verdicts": duplicate_count,
                "unmatched_verdicts": 0,
                "mismatched_verdicts": 0,
                "not_run": count_mismatch,
            },
            "passed": passed,
            "verdict": verdict,
            "full_pass": verdict == "pass",
            "conditional_pass": bool(verdict_payload.get("conditional_pass"))
            or verdict == "conditional_pass",
            "rerun_count": None,
            "check_executions": None,
            "public_check_executions": verdict_payload.get(
                "public_check_executions"
            ),
            "public_rerun_count": verdict_payload.get("public_rerun_count"),
            "budget_exceeded_reason": verdict_payload.get(
                "budget_exceeded_reason"
            )
            or budget_exceeded_reason,
            "quarantined_public_ids": list(verdict_payload.get("quarantined") or []),
            "quarantined_hidden_count": verdict_payload.get(
                "quarantined_hidden_count", 0
            ),
        }

    cost_unknown = bool(
        metering_estimated or (usage or {}).get("cost_unknown")
    )
    worker = None
    if usage is not None or delivery is not None:
        worker = {
            "succeeded": None,
            "error": None,
            "steps": (usage or {}).get("steps", delivery_section.get("steps")),
            "tool_calls": delivery_section.get("tool_calls") or [],
            "output_chars": delivery_section.get("output_chars"),
            "usage": {
                "prompt_tokens": (usage or {}).get("prompt_tokens"),
                "completion_tokens": (usage or {}).get("completion_tokens"),
                "total_tokens": (usage or {}).get("tokens"),
                "known": (usage or {}).get("usage_known"),
                "cost_unknown": cost_unknown,
            }
            if usage is not None
            else None,
            "trace_steps": None,
            "trace_by_kind": {},
        }
    else:
        missing.append("worker_run")

    by_type: dict[str, int] = {}
    trajectory = []
    for record in records:
        trajectory.append(
            {"seq": record["seq"], "type": record["type"], "at": record["at"]}
        )
        by_type[str(record["type"])] = by_type.get(str(record["type"]), 0) + 1

    data = {
        "schema_version": 2,
        "ticket": {
            "id": ticket_id,
            "title": title,
            "goal": None,
            "background": None,
            "scope": None,
            "status": status,
            "version": version,
            "created_at": records[0]["at"] if records else None,
            "constraints": [],
        },
        "checklist": {
            "version": version,
            "freeze_hash": freeze_hash,
            "public_count": public_count,
            "hidden_count": None,
        },
        "delivery": delivery_section,
        "workspace": workspace_diff
        if workspace_diff is not None
        else {
            "present": False,
            "boundary": (
                "workspace was not snapshotted; pre-existing files "
                "cannot be distinguished from files this run produced"
            ),
        },
        "outcome": {
            "passed": passed,
            "verdict": verdict,
            "full_pass": verdict == "pass" if verdict is not None else None,
            "conditional_pass": verdict == "conditional_pass"
            if verdict is not None
            else None,
            "failure_reason": budget_exceeded_reason,
            "metering_estimated": metering_estimated,
            "cost_unknown": cost_unknown,
            "worker": worker,
        },
        "criteria": {
            "public": public,
            "hidden": hidden_counts,
            "summary": summary,
        },
        "verification": verification,
        "budget": {
            "limits": None,
            "usage": budget_usage,
            "usage_source": "event_log_snapshot" if budget_usage else None,
            "exceeded_reason": budget_exceeded_reason,
            "metering_estimated": metering_estimated if budget_usage else None,
            "cost_unknown": cost_unknown if budget_usage else None,
        },
        "events": {
            "present": True,
            "count": len(trajectory),
            "by_type": dict(sorted(by_type.items())),
            "trajectory": trajectory,
            "last_event_hash": records[-1]["hash"] if records else None,
            "excluded_other_ticket": 0,
        },
        "appeals": {
            "present": True,
            "count": len(appeal_records),
            "records": appeal_records,
        },
        "missing": missing,
    }
    if workspace_diff is None:
        missing.append("workspace_snapshot_diff")
    # Overall verdict recomputed from per-item records; the
    # logged claim is not trusted.
    return _apply_recomputed(data)


def acceptance_report_from_events(events: Any, ticket_id: str) -> AcceptanceReport:
    """Regenerate an :class:`AcceptanceReport` from a persisted log."""
    return AcceptanceReport(build_report_from_events(events, ticket_id))


def _inline(value: Any) -> str:
    text = "—" if value is None else str(value)
    return text.replace("\r", " ").replace("\n", " ").replace("|", "\\|")


def _render_markdown(data: Mapping[str, Any]) -> str:
    ticket = data.get("ticket") or {}
    outcome = data.get("outcome") or {}
    criteria = data.get("criteria") or {}
    verification = data.get("verification") or {}
    budget = data.get("budget") or {}
    events = data.get("events") or {}
    appeals = data.get("appeals") or {}
    missing = data.get("missing") or []

    # Recomputed from per-item results, never the stored claim.
    recomputed = _recompute_from_data(data)
    verdict = {
        "pass": "PASS",
        "conditional_pass": "CONDITIONAL_PASS",
        "fail": "FAIL",
    }.get(recomputed or "", "UNKNOWN")
    lines = [
        f"# Acceptance report — {_inline(ticket.get('title'))}",
        "",
        f"- Ticket: `{_inline(ticket.get('id'))}` "
        f"(version {_inline(ticket.get('version'))})",
        f"- Goal: {_inline(ticket.get('goal'))}",
        f"- Ticket status: `{_inline(ticket.get('status'))}`",
        f"- Overall verdict: **{verdict}**"
        + (
            " (decidable criteria passed; non-critical criteria "
            "quarantined unverified — not all criteria passed)"
            if verdict == "CONDITIONAL_PASS"
            else ""
        )
        + ("" if recomputed is not None else " (no verification report on record)"),
    ]
    checklist = data.get("checklist") or {}
    if checklist:
        lines.append(
            f"- Checklist: version {_inline(checklist.get('version'))}, "
            f"freeze hash `{_inline(checklist.get('freeze_hash'))}`"
        )
    delivery = data.get("delivery") or {}
    if delivery.get("present"):
        lines.append(
            f"- Delivery: output sha256 `{_inline(delivery.get('output_sha256'))}` "
            f"({_inline(delivery.get('output_chars'))} chars)"
        )
    anomalies = verification.get("anomalies") or {}
    if any(anomalies.values()):
        lines.append(
            "- Verification anomalies (overall verdict recomputed as FAIL): "
            + ", ".join(
                f"{name}={count}" for name, count in anomalies.items() if count
            )
        )
    if outcome.get("failure_reason"):
        lines.append(f"- Failure reason: {_inline(outcome['failure_reason'])}")
    worker = outcome.get("worker")
    if worker:
        lines.append(
            f"- Worker: succeeded={_inline(worker.get('succeeded'))}, "
            f"steps={_inline(worker.get('steps'))}, "
            f"tool calls={len(worker.get('tool_calls') or [])}, "
            f"output={_inline(worker.get('output_chars'))} chars"
        )
        if worker.get("error"):
            lines.append(f"- Worker error: {_inline(worker['error'])}")
    else:
        lines.append("- Worker: no run record provided")

    lines += ["", "## Acceptance criteria", ""]
    public = criteria.get("public") or []
    if public:
        for item in public:
            evidence = item.get("evidence")
            suffix = f" — {_inline(evidence)}" if evidence else " — (no evidence recorded)"
            marker = " (non-critical)" if item.get("critical") is False else ""
            lines.append(
                f"- [{item.get('status')}] {_inline(item.get('description'))}"
                f"{marker}{suffix}"
            )
    else:
        lines.append("- (no public criteria)")
    hidden = criteria.get("hidden") or {}
    if hidden.get("total"):
        lines.append(
            f"- [HIDDEN] {hidden['total']} hidden criteria (counts only): "
            f"{hidden.get('passed', 0)} passed, {hidden.get('failed', 0)} failed, "
            f"{hidden.get('unverified', 0)} unverified, "
            f"{hidden.get('quarantined', 0)} quarantined, "
            f"{hidden.get('not_run', 0)} not run"
        )
    elif hidden.get("not_passed") is not None:
        lines.append(
            f"- [HIDDEN] hidden criteria (counts only): "
            f"{hidden.get('not_passed')} not passed, "
            f"{hidden.get('quarantined') or 0} quarantined"
        )
    if not verification.get("present"):
        lines.append("- Verification report: not provided; criteria above are NOT_RUN")
    else:
        lines.append(
            f"- Check executions: {_inline(verification.get('check_executions'))} "
            f"(reruns: {_inline(verification.get('rerun_count'))})"
        )

    lines += ["", "## Budget", ""]
    limits = budget.get("limits")
    if limits:
        lines.append(
            f"- Limits: max_steps={_inline(limits.get('max_steps'))}, "
            f"max_tokens={_inline(limits.get('max_tokens'))}, "
            f"max_seconds={_inline(limits.get('max_seconds'))}"
        )
    else:
        lines.append("- Limits: not declared / not provided")
    usage = budget.get("usage")
    if usage:
        lines.append(
            f"- Usage ({_inline(budget.get('usage_source'))}): "
            f"steps={_inline(usage.get('steps'))}, "
            f"tokens={_inline(usage.get('tokens'))}, "
            f"elapsed_seconds={_inline(usage.get('elapsed_seconds'))}, "
            f"metering_estimated={_inline(usage.get('metering_estimated'))}"
        )
    else:
        lines.append("- Usage: no budget account provided")
    if budget.get("exceeded_reason"):
        lines.append(f"- Budget exceeded: {_inline(budget['exceeded_reason'])}")
    if budget.get("cost_unknown") or outcome.get("cost_unknown"):
        lines.append(
            "- Cost: UNKNOWN in part — token totals are a lower bound, "
            "not the bill (usage was not fully reported)"
        )

    lines += ["", "## Workspace (pre-existing vs. produced this run)", ""]
    workspace = data.get("workspace") or {}
    if workspace.get("present"):
        counts = workspace.get("counts") or {}
        lines.append(
            f"- Created: {counts.get('created', 0)} "
            f"{workspace.get('created') or []}"
        )
        lines.append(
            f"- Modified: {counts.get('modified', 0)} "
            f"{workspace.get('modified') or []}"
        )
        lines.append(
            f"- Deleted: {counts.get('deleted', 0)} "
            f"{workspace.get('deleted') or []}"
        )
        lines.append(
            "- Unchanged pre-existing: "
            f"{counts.get('unchanged_preexisting', 0)} "
            f"{workspace.get('unchanged_preexisting') or []}"
        )
        if workspace.get("snapshot_truncated") or workspace.get("lists_truncated"):
            lines.append("- Snapshot/lists truncated: diff is not complete")
        lines.append(f"- Boundary: {_inline(workspace.get('boundary'))}")
    else:
        lines.append(
            "- Not snapshotted: pre-existing files cannot be distinguished "
            "from files this run produced"
        )

    lines += ["", "## Event trajectory", ""]
    if events.get("present"):
        by_type = events.get("by_type") or {}
        summary = ", ".join(f"{name}×{count}" for name, count in by_type.items())
        lines.append(f"- Events: {events.get('count')} ({summary or 'none'})")
        for event in events.get("trajectory") or []:
            lines.append(
                f"  - #{_inline(event.get('seq'))} `{_inline(event.get('type'))}` "
                f"at {_inline(event.get('at'))}"
            )
        if events.get("last_event_hash"):
            lines.append(f"- Last event hash: `{events['last_event_hash']}`")
    else:
        lines.append("- Event log: not provided")

    lines += ["", "## Appeals", ""]
    if appeals.get("present"):
        records = appeals.get("records") or []
        if not records:
            lines.append("- No appeals recorded")
        for record in records:
            evidence = (
                "(redacted)"
                if record.get("evidence_redacted")
                else _inline(record.get("evidence"))
            )
            lines.append(
                f"- `{_inline(record.get('id'))}` criterion "
                f"`{_inline(record.get('criterion'))}`: "
                f"{_inline(record.get('claim_type'))} → "
                f"{_inline(record.get('status'))}; evidence: {evidence}"
            )
            if record.get("rationale"):
                lines.append(f"  - Rationale: {_inline(record['rationale'])}")
    else:
        lines.append("- Appeal records: not provided")

    lines += ["", "## Missing data", ""]
    if missing:
        lines += [f"- {name}: not provided / no record" for name in missing]
    else:
        lines.append("- None")
    return "\n".join(lines) + "\n"


def render_acceptance_report(outcome: Any = None, **kwargs: Any) -> str:
    """Render the acceptance report as Markdown text.

    Accepts the same arguments as :func:`build_acceptance_report`,
    or a dict / :class:`AcceptanceReport` built earlier as the
    first argument (rendered as-is, nothing re-derived).
    """
    if isinstance(outcome, AcceptanceReport):
        if kwargs:
            raise TypeError("render_acceptance_report(report) takes no extra arguments")
        return outcome.to_markdown()
    if isinstance(outcome, Mapping):
        if kwargs:
            raise TypeError("render_acceptance_report(data) takes no extra arguments")
        return _render_markdown(outcome)
    return _render_markdown(build_acceptance_report(outcome, **kwargs))
