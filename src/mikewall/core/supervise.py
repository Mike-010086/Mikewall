"""Minimal entry point: one goal, explicit checks, closed loop, report.

``supervise`` is a convenience front door over
:class:`~mikewall.core.coordinator.SimpleCoordinator`, not a new
execution path: it turns a goal plus check specifications into a
closed-loop ticket, runs dispatch → execute → verify through the
coordinator, and returns the outcome together with its acceptance
report (see :mod:`mikewall.core.report`).

The boundary that matters: **check specifications are never
guessed.** A check is accepted only in an explicit form —

- an :class:`~mikewall.core.ticket.AcceptanceCriterion`, as-is;
- a dict spec: ``{"description": ..., "contains": ...}`` or
  ``{"description": ..., "check_type": ..., "params": {...}}``
  (``description`` may be omitted, in which case a mechanical one
  is derived from the spec itself; ``visibility`` and ``id`` are
  optional);
- a string with an explicit prefix: ``contains:<text>``,
  ``file_exists:<path>``, or ``pytest_run:<path>``, optionally
  preceded by ``hidden:`` (e.g. ``hidden:contains:411``).

Anything else — in particular natural language such as "the answer
should be correct" — raises :class:`CheckSpecError`. Converting
prose into a machine check is a judgement call about what will be
verified; this module will not pretend to make it. Rewrite the
check in an explicit form, or have a human confirm the conversion
and pass the resulting criterion. Structured checks without a
string form (``file_hash``, ``json_schema``, ``numeric_assert``,
``csv_assert``, ``command_exit``) are available through the dict
form, where their parameters stay explicit. A shell command string
is deliberately not parsed into ``command_exit`` argv.

``supervise`` also does not invent an executor: pass exactly one
of ``coordinator=``, ``worker=``, or ``llm=`` (with optional
``tools=``). When it builds the coordinator itself it attaches an
in-memory event log unless one is given, so the returned report
carries the event trajectory.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from mikewall.core.budget import Budget
from mikewall.core.checks import CHECK_TYPES
from mikewall.core.coordinator import SimpleCoordinator, TicketOutcome
from mikewall.core.events import EventLog
from mikewall.core.report import AcceptanceReport, acceptance_report
from mikewall.core.ticket import AcceptanceCriterion, Ticket, Visibility
from mikewall.core.verifier import Verifier
from mikewall.core.worker import Worker
from mikewall.errors import MikewallError

__all__ = [
    "CheckSpecError",
    "SuperviseResult",
    "parse_checks",
    "supervise",
]

_STRING_PREFIXES = ("contains", "file_exists", "pytest_run")
_DICT_KEYS = {"description", "contains", "check_type", "params", "visibility", "id"}

_GUIDANCE = (
    "checks must be explicit: an AcceptanceCriterion, a dict spec like "
    '{"contains": "411"} or {"check_type": "file_exists", '
    '"params": {"path": "out.txt"}}, or a prefixed string like '
    '"contains:411", "file_exists:out.txt", "pytest_run:tests/test_x.py" '
    '(optionally "hidden:contains:411"). Natural-language checks are not '
    "converted automatically; rewrite the check in an explicit form or "
    "have a human confirm the conversion first."
)


class CheckSpecError(MikewallError, ValueError):
    """A check specification is not in an explicit, parseable form."""


@dataclass(frozen=True)
class SuperviseResult:
    """Outcome of one supervised run plus its acceptance report."""

    outcome: TicketOutcome
    report: AcceptanceReport

    @property
    def passed(self) -> bool:
        return self.outcome.passed

    @property
    def ticket(self) -> Ticket:
        return self.outcome.ticket

    @property
    def report_markdown(self) -> str:
        return self.report.to_markdown()

    @property
    def report_data(self) -> dict[str, Any]:
        return self.report.to_dict()


def _fail(spec: Any, reason: str) -> CheckSpecError:
    shown = repr(spec)
    if len(shown) > 120:
        shown = shown[:117] + "..."
    return CheckSpecError(f"cannot parse check spec {shown}: {reason}. {_GUIDANCE}")


def _parse_string(spec: str) -> AcceptanceCriterion:
    text = spec.strip()
    visibility = Visibility.PUBLIC
    for marker, value in (("hidden:", Visibility.HIDDEN), ("public:", Visibility.PUBLIC)):
        if text.startswith(marker):
            visibility = value
            text = text[len(marker) :]
            break
    prefix, separator, rest = text.partition(":")
    if not separator or prefix not in _STRING_PREFIXES:
        raise _fail(spec, "no explicit check prefix")
    if not rest.strip():
        raise _fail(spec, f"{prefix}: needs a non-empty value")
    if prefix == "contains":
        return AcceptanceCriterion(
            description=f"output contains {rest!r}",
            contains=rest,
            visibility=visibility,
        )
    if prefix == "file_exists":
        return AcceptanceCriterion(
            description=f"file exists: {rest}",
            check_type="file_exists",
            params={"path": rest},
            visibility=visibility,
        )
    return AcceptanceCriterion(
        description=f"pytest passes: {rest}",
        check_type="pytest_run",
        params={"path": rest},
        visibility=visibility,
    )


def _parse_dict(spec: Mapping[str, Any]) -> AcceptanceCriterion:
    unknown = set(spec) - _DICT_KEYS
    if unknown:
        raise _fail(spec, f"unknown keys {sorted(unknown)}")
    contains = spec.get("contains")
    check_type = spec.get("check_type")
    params = spec.get("params")
    if contains is not None and check_type is not None:
        raise _fail(spec, "use either 'contains' or 'check_type', not both")
    if contains is None and check_type is None:
        raise _fail(spec, "dict spec needs 'contains' or 'check_type'")
    if params is not None and not isinstance(params, Mapping):
        raise _fail(spec, "'params' must be a dict")
    if check_type is not None:
        if not isinstance(check_type, str) or check_type not in CHECK_TYPES:
            raise _fail(
                spec,
                f"unknown check_type {check_type!r}; supported: {sorted(CHECK_TYPES)}",
            )
        if params is None:
            raise _fail(spec, f"check_type {check_type!r} needs explicit 'params'")
    elif params is not None:
        raise _fail(spec, "'params' only applies with 'check_type'")

    description = spec.get("description")
    if description is None:
        # Mechanical derivation from the explicit spec itself —
        # no interpretation of intent.
        if contains is not None:
            description = f"output contains {contains!r}"
        else:
            description = f"{check_type} check: {dict(params or {})}"
    kwargs: dict[str, Any] = {"description": description}
    if contains is not None:
        kwargs["contains"] = contains
    else:
        kwargs["check_type"] = check_type
        kwargs["params"] = dict(params or {})
    if spec.get("visibility") is not None:
        kwargs["visibility"] = spec["visibility"]
    if spec.get("id") is not None:
        kwargs["id"] = spec["id"]
    try:
        return AcceptanceCriterion(**kwargs)
    except (TypeError, ValueError) as exc:
        raise _fail(spec, str(exc)) from exc


def parse_checks(checks: Any) -> list[AcceptanceCriterion]:
    """Convert explicit check specifications into criteria.

    Accepts one spec or an iterable of specs; each spec is an
    ``AcceptanceCriterion``, a dict spec, or a prefixed string
    (see the module docstring for the exact forms). Anything that
    would require interpreting natural language raises
    :class:`CheckSpecError` — conversion is never guessed.
    """
    if isinstance(checks, (AcceptanceCriterion, Mapping, str)):
        specs: list[Any] = [checks]
    elif isinstance(checks, Iterable):
        specs = list(checks)
    else:
        raise _fail(checks, f"unsupported checks type {type(checks).__name__}")
    if not specs:
        raise CheckSpecError(
            f"at least one check is required: no checklist, no dispatch. {_GUIDANCE}"
        )
    criteria: list[AcceptanceCriterion] = []
    for spec in specs:
        if isinstance(spec, AcceptanceCriterion):
            criteria.append(spec)
        elif isinstance(spec, Mapping):
            criteria.append(_parse_dict(spec))
        elif isinstance(spec, str):
            criteria.append(_parse_string(spec))
        else:
            raise _fail(spec, f"unsupported check spec type {type(spec).__name__}")
    return criteria


def supervise(
    goal: str,
    checks: Any,
    *,
    coordinator: Any = None,
    worker: Worker | None = None,
    llm: Any = None,
    tools: Any = None,
    verifier: Verifier | None = None,
    event_log: EventLog | None = None,
    budget: Budget | None = None,
    title: str | None = None,
    background: str | None = None,
    scope: str | None = None,
    constraints: list[str] | None = None,
    max_rework_rounds: int | None = None,
) -> SuperviseResult:
    """Run one goal through the closed loop and report acceptance.

    Args:
        goal: What the worker must achieve. Becomes the ticket goal
            (and title, unless ``title=`` is given).
        checks: Explicit check specifications — see
            :func:`parse_checks`. Natural language raises
            :class:`CheckSpecError` before anything runs.
        coordinator: An existing coordinator (``run_goal`` is used
            when available, else ``run_ticket`` on a ticket built
            here). Mutually exclusive with ``worker``/``llm``;
            ``verifier``/``event_log``/``max_rework_rounds`` then
            belong to that coordinator and must not be passed.
        worker: A ready :class:`~mikewall.core.worker.Worker`.
        llm: An LLM client; a worker is built from it and
            ``tools`` (a tool registry, optional).
        verifier: Verifier for a coordinator built here
            (default: the rule-based verifier).
        event_log: Event log for a coordinator built here
            (default: a fresh in-memory log, so the report
            carries the trajectory).
        budget: Declared ticket budget limits.
        title/background/scope/constraints: Ticket contract
            fields; defaults are the coordinator planner's.
        max_rework_rounds: Rework cap for a coordinator built here.

    Returns:
        :class:`SuperviseResult` with the ``TicketOutcome`` and
        its :class:`~mikewall.core.report.AcceptanceReport`
        (structured dict, JSON, and Markdown renderings). A
        failed verification is a result, not an exception:
        check ``result.passed`` / ``result.ticket.status``.
    """
    if not isinstance(goal, str) or not goal.strip():
        raise ValueError("supervise goal must be a non-empty string")
    criteria = parse_checks(checks)

    chosen = [
        name
        for name, value in (
            ("coordinator", coordinator),
            ("worker", worker),
            ("llm", llm),
        )
        if value is not None
    ]
    if len(chosen) != 1:
        raise ValueError(
            "supervise needs exactly one executor: pass coordinator=, "
            f"worker=, or llm= (got {chosen or 'none'}); it does not "
            "invent a model or worker"
        )
    if coordinator is not None and (
        verifier is not None or event_log is not None or max_rework_rounds is not None
    ):
        raise ValueError(
            "verifier/event_log/max_rework_rounds configure a coordinator "
            "built by supervise; with coordinator= they belong to that "
            "coordinator and must not be passed here"
        )
    if tools is not None and llm is None:
        raise ValueError("tools= only applies when building a worker from llm=")

    if coordinator is None:
        if worker is None:
            worker = Worker(llm=llm, tools=tools)
        coordinator_kwargs: dict[str, Any] = {
            "worker": worker,
            "event_log": event_log if event_log is not None else EventLog(),
        }
        if verifier is not None:
            coordinator_kwargs["verifier"] = verifier
        if max_rework_rounds is not None:
            coordinator_kwargs["max_rework_rounds"] = max_rework_rounds
        coordinator = SimpleCoordinator(**coordinator_kwargs)

    plan_kwargs: dict[str, Any] = {}
    for name, value in (
        ("title", title),
        ("background", background),
        ("scope", scope),
        ("constraints", constraints),
        ("budget", budget),
    ):
        if value is not None:
            plan_kwargs[name] = value

    run_goal = getattr(coordinator, "run_goal", None)
    if callable(run_goal):
        outcome = run_goal(goal, criteria, **plan_kwargs)
    else:
        run_ticket = getattr(coordinator, "run_ticket", None)
        if not callable(run_ticket):
            raise TypeError(
                "coordinator must provide run_goal(goal, criteria) or "
                f"run_ticket(ticket); got {type(coordinator).__name__}"
            )
        ticket = Ticket(
            title=title or goal,
            background=background or "Dispatched by supervise.",
            scope=scope or "Only what the goal requires; nothing else.",
            goal=goal,
            acceptance_criteria=criteria,
            constraints=constraints or [],
            budget=budget,
        )
        outcome = run_ticket(ticket)

    report = acceptance_report(outcome, coordinator=coordinator)
    return SuperviseResult(outcome=outcome, report=report)
