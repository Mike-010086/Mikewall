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
- The worker's output text is not embedded (only its length);
  per-criterion evidence is the acceptance record. Experiment
  ground-truth fields on appeal records are never included.
"""

from __future__ import annotations

import copy
import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from mikewall.core.budget import Budget, BudgetStatus, BudgetUsage
from mikewall.core.checks import CheckStatus
from mikewall.core.events import EventLog, TicketEvent
from mikewall.core.ticket import Ticket
from mikewall.core.verifier import VerificationReport

__all__ = [
    "AcceptanceReport",
    "acceptance_report",
    "build_acceptance_report",
    "render_acceptance_report",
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
        """Overall verdict, or ``None`` when no verification is on record."""
        outcome = self.data.get("outcome") or {}
        value = outcome.get("passed")
        return value if isinstance(value, bool) else None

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
    known_ids = {criterion.id for criterion in ticket.acceptance_criteria}
    unmatched = sum(1 for verdict in verdicts if verdict.check_id not in known_ids)

    public: list[dict[str, Any]] = []
    hidden_counts = {
        "total": 0,
        "passed": 0,
        "failed": 0,
        "unverified": 0,
        "quarantined": 0,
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
    }
    bucket = {
        "PASS": "passed",
        "FAIL": "failed",
        "UNVERIFIED": "unverified",
        "QUARANTINED": "quarantined",
        "NOT_RUN": "not_run",
    }
    for criterion in ticket.acceptance_criteria:
        verdict = by_id.get(criterion.id)
        label = _STATUS_LABEL[verdict.status] if verdict is not None else "NOT_RUN"
        if criterion.is_hidden:
            hidden_counts["total"] += 1
            hidden_counts[bucket[label]] += 1
            continue
        summary["public_total"] += 1
        summary_key = {"PASS": "pass", "FAIL": "fail"}.get(label, bucket[label])
        summary[summary_key] += 1
        public.append(
            {
                "id": criterion.id,
                "description": criterion.description,
                "status": label,
                "evidence": verdict.evidence if verdict is not None else None,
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

    if report is None:
        verification: dict[str, Any] = {
            "present": False,
            "passed": None,
            "rerun_count": None,
            "check_executions": None,
            "budget_exceeded_reason": None,
            "quarantined_public_ids": [],
            "quarantined_hidden_count": 0,
        }
    else:
        public_ids = {c.id for c in ticket.public_criteria}
        verification = {
            "present": True,
            "passed": report.passed,
            "rerun_count": report.rerun_count,
            "check_executions": report.check_executions,
            "budget_exceeded_reason": report.budget_exceeded_reason,
            "quarantined_public_ids": [
                item for item in report.quarantined_ids if item in public_ids
            ],
            "quarantined_hidden_count": sum(
                1 for item in report.quarantined_ids if item not in public_ids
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


def _outcome_section(outcome: Any, report: VerificationReport | None) -> dict[str, Any]:
    run = getattr(outcome, "run", None)
    result = getattr(run, "result", None)
    worker: dict[str, Any] | None = None
    if result is not None:
        usage = getattr(run, "usage", None)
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
            "tool_calls": list(getattr(result, "tool_calls", []) or []),
            "output_chars": len(output) if isinstance(output, str) else None,
            "usage": {
                "prompt_tokens": getattr(usage, "prompt_tokens", None),
                "completion_tokens": getattr(usage, "completion_tokens", None),
                "total_tokens": getattr(usage, "total_tokens", None),
            }
            if usage is not None
            else None,
            "trace_steps": len(trace),
            "trace_by_kind": dict(sorted(by_kind.items())),
        }
    metering = getattr(outcome, "metering_estimated", None)
    return {
        "passed": report.passed if report is not None else None,
        "failure_reason": getattr(outcome, "failure_reason", None),
        "metering_estimated": bool(metering) if isinstance(metering, bool) else None,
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
        A JSON-serializable dict (``schema_version`` 1). See the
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

    return {
        "schema_version": 1,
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
        "outcome": _outcome_section(outcome, report),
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

    passed = outcome.get("passed")
    verdict = "PASS" if passed is True else "FAIL" if passed is False else "UNKNOWN"
    lines = [
        f"# Acceptance report — {_inline(ticket.get('title'))}",
        "",
        f"- Ticket: `{_inline(ticket.get('id'))}` "
        f"(version {_inline(ticket.get('version'))})",
        f"- Goal: {_inline(ticket.get('goal'))}",
        f"- Ticket status: `{_inline(ticket.get('status'))}`",
        f"- Overall verdict: **{verdict}**"
        + ("" if passed is not None else " (no verification report on record)"),
    ]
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
            lines.append(
                f"- [{item.get('status')}] {_inline(item.get('description'))}{suffix}"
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
