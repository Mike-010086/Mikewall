"""Baseline runners for the A/B/D acceptance-loop comparison (groups B and D).

The experiment compares three configurations on the same tasks, the same
public acceptance checks, and the same total budget cap:

- **A** — the full Mikewall loop (ticket contract, independent verifier,
  rework, appeal channel, budget circuit breaker). Implemented elsewhere;
  this module only provides the two baselines A is measured against.
- **B (glue baseline)** — one agent plus a function-style guardrail: the
  public checks are executed by the runner after every agent attempt, and
  a failing guardrail feeds an error summary back and forces a retry
  (default cap: 2 retries). This is the CrewAI-guardrail equivalent form.
- **D (single-agent baseline)** — one agent that may run the public checks
  itself, through a callback the runner hands it, and iterate on the
  results. There is no external adjudication: whether the run counts as
  delivered is whatever the agent declares when it stops (or budget
  exhaustion), recorded faithfully even if the agent never checked.

The omissions in B and D are the point of the baselines, not oversights:
neither group has a ticket model, held-out criteria, an appeal channel, or
an event log. Adding any of those would stop measuring the increment the
full loop is supposed to provide. Held-out ground truth is used only for
after-the-fact scoring by the experiment harness; this module never loads
it, and :func:`load_task` refuses any check that is not marked public.

The B/D difference is structural, not a label. In group B the agent
receives no check-running callback (``AgentRequest.run_public_checks`` is
``None``) and cannot deliver past a failing guardrail. In group D the
agent receives the callback and the runner never runs the checks on its
own initiative and never overrides the agent's delivery declaration.

Budget accounting is shared with group A: the same
:class:`~mikewall.core.budget.Budget` limits (steps / tokens / seconds)
metered by :class:`~mikewall.core.budget.BudgetMeter`. Every agent
invocation charges the steps and tokens the agent reports; every check
*execution* charges one step — the first run of a check and each flaky
rerun alike (``result.reruns``), exactly as group A charges its
verification executions, so the ledger matches the number of times
checks actually ran. Deterministic checks consume no model tokens, but
their step and wall-clock cost is on the same ledger, so a guardrail
round can itself trip the breaker. Crossing any limit stops
the run as ``budget_exceeded`` and the run is not delivered — including
when the call that busts the budget produced a deliverable or a delivery
declaration, mirroring group A's circuit-breaker semantics. Metering is
cooperative, as in the core: tokens are charged when an agent invocation
returns, so a single invocation can overshoot the token cap before the
breaker sees it; steps and elapsed time are also checked at every check
execution, which bounds group D's self-check loop mid-flight.

The agent is an injected callable (see :class:`BaselineAgent`); this
module binds no model SDK and makes no network calls, so it runs offline
with scripted agents in tests and smoke mode, and the harness can inject a
real model-backed agent at experiment time.

Quarantined checks: the shared check executor isolates a check that
proves unstable (flaky) as ``quarantined`` — counted as neither pass
nor fail, with the run judged on its remaining checks; if every check
is quarantined there is no decidable evidence and group B does not
deliver. This is executor semantics shared with group A, *not* an
appeal mechanism: groups B and D have no appeal channel, and no agent
action can quarantine a check. Because the isolation itself can change
outcomes, the experiment report must break out quarantined-check
incidence per group instead of folding it silently into pass/fail.

Each run executes in an isolated workspace copy (``task.md``,
``public_checks.json``, a copy of ``starter/``, and an empty ``output/``);
the frozen task directories are never written to, and a workspace may
not be placed inside the source task directory. The ``starter/`` copy
is hash-snapshotted before the run and re-verified at every invocation
and check-round boundary: an agent that modifies, adds, or removes
starter inputs — or changes their permission bits, e.g. making a
starter script executable — (directly, not just via returned files)
fails the run as ``starter_tampered`` and cannot deliver. The one
exception is known-regenerable cache output (``__pycache__/*.pyc``
and friends, same conservative whitelist as the coordinator's
delivery fingerprint): merely importing a starter module writes
bytecode there, and counting that as tampering false-rejects honest
runs. Cache directories are never excluded wholesale — a source or
data file hidden inside one is fingerprinted like any other starter
file. The comparison is at
boundaries, not continuous monitoring — tampering undone before the
next boundary is not detected. The workspace is kept by default so the
harness can score ``output/`` afterwards — the caller owns cleanup.
Scoring must key on ``BaselineResult.delivered``: files may exist in a
workspace whose run was not delivered (for example the attempt that
bust the budget), and they do not count as a delivery.

Trust boundary on usage numbers: ``steps``/``tokens`` on an agent
outcome are self-reported and the runner cannot verify them. A real
experiment harness must fill them from model-API usage records, not
from anything the agent itself claims. Where consumption is genuinely
unknown — the agent raised, timed out, or returned an unchargeable
outcome — the runner charges what is known (a salvageable reported
figure in full, otherwise the one-step invocation floor) and marks
``BaselineResult.metering_estimated`` so the undercount is visible in
the data rather than concealed. Agent invocations run under a runner
timeout (``agent_timeout_seconds``; by default the remaining
wall-clock budget, or a fixed cap when the budget sets none) so a hung
agent records ``agent_timeout`` instead of hanging the run; the
abandoned invocation thread is a daemon and may still touch the
workspace afterwards, which is another reason scoring keys on
``delivered``.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import hashlib
import json
import math
import os
import queue
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from mikewall.core.budget import Budget, BudgetMeter
from mikewall.core.checks import CheckStatus, run_check
from mikewall.core.ticket import AcceptanceCriterion, Visibility

__all__ = [
    "AgentOutcome",
    "AgentRequest",
    "BaselineAgent",
    "BaselineResult",
    "EvalTask",
    "PublicCheckOutcome",
    "PublicCheckSpec",
    "load_task",
    "main",
    "make_smoke_agent",
    "prepare_workspace",
    "run_baseline",
    "run_group_b",
    "run_group_d",
]

#: Default cap when the caller does not declare one. The experiment harness
#: is expected to pass an explicit budget, identical across groups A/B/D;
#: this default only keeps ad-hoc and smoke runs bounded.
DEFAULT_BUDGET = Budget(max_steps=64, max_tokens=60_000, max_seconds=1800.0)

#: Per-invocation agent timeout cap used when neither the caller nor the
#: budget's wall-clock limit bounds the call, so a hung agent cannot
#: hang the runner. Pass ``agent_timeout_seconds=math.inf`` to opt out.
DEFAULT_AGENT_TIMEOUT_SECONDS = 1800.0

_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


@dataclass(frozen=True)
class PublicCheckSpec:
    """One public acceptance check, as loaded from ``public_checks.json``.

    ``visibility`` exists so a hand-constructed spec cannot smuggle a
    non-public check past the runner: anything but ``"public"`` is
    refused at run entry (and by :meth:`criterion`).
    """

    id: str
    description: str
    check_type: str
    params: Mapping[str, Any] = field(default_factory=dict)
    visibility: str = "public"

    def criterion(self) -> AcceptanceCriterion:
        """The equivalent core criterion, for the shared check executor."""
        if self.visibility != "public":
            raise ValueError(
                f"refusing non-public check {self.id!r} in baseline runner"
            )
        return AcceptanceCriterion(
            description=self.description,
            check_type=self.check_type,
            params=dict(self.params),
            visibility=Visibility.PUBLIC,
            id=self.id,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "description": self.description,
            "type": self.check_type,
            "params": dict(self.params),
            "visibility": self.visibility,
        }


@dataclass(frozen=True)
class EvalTask:
    """A loaded evaluation task: spec text plus its public checks."""

    task_id: str
    task_text: str
    public_checks: tuple[PublicCheckSpec, ...]
    source_dir: Path


@dataclass(frozen=True)
class PublicCheckOutcome:
    """Outcome of executing one public check in the run workspace."""

    check_id: str
    description: str
    # CheckStatus value: "pass" | "fail" | "unverifiable" | "quarantined"
    status: str
    evidence: str
    reruns: int = 0  # extra executions beyond the first (flaky rerun)

    @property
    def passed(self) -> bool:
        return self.status == CheckStatus.PASS.value

    @property
    def quarantined(self) -> bool:
        """Isolated as unstable by the executor: neither pass nor fail."""
        return self.status == CheckStatus.QUARANTINED.value

    def as_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "description": self.description,
            "status": self.status,
            "evidence": self.evidence,
            "reruns": self.reruns,
        }


@dataclass(frozen=True)
class AgentRequest:
    """Everything one agent invocation is given.

    ``run_public_checks`` is the structural B/D difference: group D agents
    get a callback that executes the public checks against the workspace
    (charging the shared budget) and returns per-check outcomes; group B
    agents get ``None`` — checking is the external guardrail's job, and
    its verdict arrives as ``feedback`` on the next attempt.
    """

    group: str  # "B" | "D"
    task_id: str
    task_text: str
    public_checks: tuple[PublicCheckSpec, ...]
    workspace: Path
    attempt: int  # 1-based agent invocation number within the run
    feedback: str | None = None
    run_public_checks: Callable[[], tuple[PublicCheckOutcome, ...]] | None = None


@dataclass(frozen=True)
class AgentOutcome:
    """What one agent invocation reports back.

    ``delivered`` is the agent's delivery declaration. It decides the run
    outcome only in group D; in group B the guardrail decides and this
    field is ignored. ``tokens``/``steps`` are the consumption charged to
    the shared budget (``steps`` counts the agent's internal steps and
    must be at least 1 for the invocation itself). The agent may write
    deliverables directly into ``request.workspace`` (required in group D
    for anything it wants to self-check), or return them as ``files``
    (relative path -> text content), which the runner writes into the
    workspace after the budget charge clears. Returned paths must stay
    inside the workspace and may not overwrite ``starter/``.

    ``tokens``/``steps`` are self-reported and unverifiable by the
    runner; the harness must source them from model-API usage records.
    """

    delivered: bool = False
    tokens: int = 0
    steps: int = 1
    output: str = ""
    files: Mapping[str, str] | None = None


class BaselineAgent(Protocol):
    """Injectable agent: one invocation per call, no SDK assumptions."""

    def __call__(self, request: AgentRequest) -> AgentOutcome:
        ...


@dataclass(frozen=True)
class BaselineResult:
    """One baseline run's outcome, in group-A-comparable fields.

    ``public_checks`` holds the per-item outcomes of the last check round
    that actually ran: the final guardrail round in group B, the agent's
    last self-check round in group D — empty if a group D agent never ran
    the checks, which is recorded rather than papered over.
    """

    group: str  # "B" | "D"
    task_id: str
    delivered: bool
    attempts: int  # agent invocations
    retries: int  # forced re-attempts after the first (group B; 0 in D)
    check_rounds: int  # public-check rounds executed (guardrail or self)
    tokens: int
    steps: int
    elapsed_seconds: float
    public_checks: tuple[PublicCheckOutcome, ...] = ()
    failure_reason: str | None = None
    budget_exceeded: bool = False
    agent_declared_delivered: bool | None = None  # group D only; None in B
    feedback_history: tuple[str, ...] = ()
    workspace: str | None = None
    # True when some consumption is a known lower bound rather than a
    # measured figure (agent raised / timed out / unchargeable outcome).
    metering_estimated: bool = False

    def as_dict(self) -> dict[str, Any]:
        """JSON-serializable form, for the harness result table."""
        return {
            "group": self.group,
            "task_id": self.task_id,
            "delivered": self.delivered,
            "attempts": self.attempts,
            "retries": self.retries,
            "check_rounds": self.check_rounds,
            "tokens": self.tokens,
            "steps": self.steps,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "public_checks": [outcome.as_dict() for outcome in self.public_checks],
            "failure_reason": self.failure_reason,
            "budget_exceeded": self.budget_exceeded,
            "agent_declared_delivered": self.agent_declared_delivered,
            "feedback_history": list(self.feedback_history),
            "workspace": self.workspace,
            "metering_estimated": self.metering_estimated,
        }


class _BudgetTripped(Exception):
    """Internal control flow: the shared budget breaker has tripped."""


class _StarterTampered(Exception):
    """Internal control flow: starter inputs changed under the agent."""

    def __init__(self, changed: tuple[str, ...]) -> None:
        super().__init__(", ".join(changed))
        self.changed = changed


def load_task(task_id: str, evals_root: str | Path | None = None) -> EvalTask:
    """Load ``task.md`` + ``public_checks.json`` for one task.

    Looks in ``tasks/<id>/`` then ``adversarial/<id>/`` under
    ``evals_root`` (default: this module's directory). Only checks marked
    ``"public"`` are accepted; anything else raises, so a baseline run can
    never be handed a check it is not supposed to see.
    """
    if not _TASK_ID_RE.match(task_id):
        raise ValueError(f"invalid task id: {task_id!r}")
    root = Path(evals_root) if evals_root is not None else Path(__file__).resolve().parent
    source_dir = next(
        (root / kind / task_id for kind in ("tasks", "adversarial")
         if (root / kind / task_id / "task.md").is_file()),
        None,
    )
    if source_dir is None:
        raise FileNotFoundError(f"task {task_id!r} not found under {root}")
    task_text = (source_dir / "task.md").read_text(encoding="utf-8")
    payload = json.loads((source_dir / "public_checks.json").read_text(encoding="utf-8"))
    if payload.get("ticket_id") not in (None, task_id):
        raise ValueError(
            f"public_checks.json ticket_id {payload.get('ticket_id')!r} != {task_id!r}"
        )
    checks: list[PublicCheckSpec] = []
    seen_ids: set[str] = set()
    for entry in payload.get("checks", []):
        if entry.get("visibility") != "public":
            raise ValueError(
                f"refusing non-public check {entry.get('id')!r} in baseline runner"
            )
        check_id = str(entry["id"])
        if check_id in seen_ids:
            raise ValueError(f"duplicate public check id {check_id!r}")
        seen_ids.add(check_id)
        params = entry.get("params") or {}
        if not isinstance(params, dict):
            raise ValueError(f"public check {check_id!r} params must be an object")
        checks.append(
            PublicCheckSpec(
                id=check_id,
                description=str(entry["description"]),
                check_type=str(entry["type"]),
                params=params,
                visibility="public",
            )
        )
    if not checks:
        raise ValueError(f"task {task_id!r} declares no public checks")
    return EvalTask(
        task_id=task_id,
        task_text=task_text,
        public_checks=tuple(checks),
        source_dir=source_dir,
    )


def prepare_workspace(task: EvalTask, workspace_root: str | Path | None = None) -> Path:
    """Copy the task into an isolated workspace and return its path.

    The copy holds ``task.md``, ``public_checks.json``, ``starter/`` and an
    empty ``output/`` — the layout public check paths are relative to. The
    frozen source directory is only read. ``workspace_root``, if given,
    must not already contain anything and must not be the source task
    directory, inside it, or an ancestor of it (a workspace inside the
    frozen directory would pollute it with run output); otherwise a
    fresh temp directory is created. The caller owns the returned
    directory.
    """
    if workspace_root is None:
        workspace = Path(tempfile.mkdtemp(prefix=f"mikewall-baseline-{task.task_id}-"))
    else:
        workspace = Path(workspace_root)
        resolved = workspace.resolve()
        source = task.source_dir.resolve()
        if (
            resolved == source
            or source in resolved.parents
            or resolved in source.parents
        ):
            raise ValueError(
                f"workspace_root {workspace} overlaps the source task "
                f"directory {task.source_dir}; refusing to write run "
                "output into or around the frozen task directory"
            )
        if workspace.exists() and any(workspace.iterdir()):
            raise ValueError(f"workspace_root {workspace} is not empty")
        workspace.mkdir(parents=True, exist_ok=True)
    for name in ("task.md", "public_checks.json"):
        source = task.source_dir / name
        if source.is_file():
            shutil.copyfile(source, workspace / name)
    starter = task.source_dir / "starter"
    if starter.is_dir():
        shutil.copytree(starter, workspace / "starter")
    else:
        (workspace / "starter").mkdir(exist_ok=True)
    (workspace / "output").mkdir(exist_ok=True)
    return workspace


def _validate_task(task: EvalTask) -> EvalTask:
    """Refuse a task the baselines must not run; return it normalized.

    ``load_task`` already enforces these on the loading path; this is
    the runner-entry guard for hand-constructed ``EvalTask`` objects,
    which otherwise bypass the public-only rule entirely. A run with
    zero public checks is refused in both groups: group B would have
    no guardrail and group D no public test to self-run, so neither
    result would mean anything.
    """
    if not isinstance(task, EvalTask):
        raise ValueError(f"task must be a task id or EvalTask, got {type(task).__name__}")
    if not isinstance(task.task_id, str) or not task.task_id:
        raise ValueError("task_id must be a non-empty string")
    if not isinstance(task.task_text, str):
        raise ValueError("task_text must be a string")
    if not isinstance(task.source_dir, Path):
        raise ValueError("source_dir must be a Path")
    checks = task.public_checks
    if not isinstance(checks, (tuple, list)) or not checks:
        raise ValueError(
            f"task {task.task_id!r} declares no public checks; refusing to run"
        )
    seen_ids: set[str] = set()
    for spec in checks:
        if not isinstance(spec, PublicCheckSpec):
            raise ValueError(
                f"public_checks entries must be PublicCheckSpec, got {type(spec).__name__}"
            )
        if spec.visibility != "public":
            raise ValueError(
                f"refusing non-public check {spec.id!r} in baseline runner"
            )
        for name in ("id", "description", "check_type"):
            value = getattr(spec, name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"public check {name} must be a non-empty string")
        if not isinstance(spec.params, Mapping):
            raise ValueError(f"public check {spec.id!r} params must be a mapping")
        if spec.id in seen_ids:
            raise ValueError(f"duplicate public check id {spec.id!r}")
        seen_ids.add(spec.id)
    if isinstance(checks, list):
        task = replace(task, public_checks=tuple(checks))
    return task


#: Cache directories whose *known regenerable files* are excluded
#: from the starter snapshot: importing a starter module (or running
#: a check against it) writes bytecode/cache there, so hashing those
#: files would false-reject honest runs as ``starter_tampered``. The
#: directories are never excluded wholesale — a file that does not
#: match the conservative whitelist in
#: :func:`_is_regenerable_cache_file` is fingerprinted like any other
#: starter file, at any depth, so a source/data file hidden in a
#: cache directory cannot be added or edited unseen. Mirrors the
#: coordinator's delivery-fingerprint whitelist
#: (``mikewall.core.coordinator``); keep the two in step.
_STARTER_CACHE_DIRS = frozenset(
    {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
)

#: A cache version subdirectory (mypy ``3.12``, ruff ``0.17.7``).
_CACHE_VERSION_DIR_RE = re.compile(r"\d+\.\d+(?:\.\d+)?(?:[.\-+].*)?")


def _is_regenerable_cache_file(
    cache_dir: str, parent_parts: tuple[str, ...], name: str
) -> bool:
    """Whether a regular file inside a cache dir is known-regenerable.

    Conservative whitelist, by cache directory and position inside
    it (``parent_parts`` is the file's directory relative to the
    cache root). Anything not listed — an unrecognised name, an
    unexpected nesting level, a bare ``.pyc`` outside
    ``__pycache__`` (sourceless-importable, so never regenerable) —
    returns ``False`` and is fingerprinted. Only regular files
    qualify; symlinks are always fingerprinted, whatever they are
    named.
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
        return _CACHE_VERSION_DIR_RE.fullmatch(parent_parts[0]) is not None and (
            name.endswith((".data.json", ".meta.json"))
        )
    if cache_dir == ".ruff_cache":
        if not parent_parts:
            return name in {"CACHEDIR.TAG", ".gitignore"}
        return (
            len(parent_parts) == 1
            and _CACHE_VERSION_DIR_RE.fullmatch(parent_parts[0]) is not None
            and name.isdigit()
        )
    return False


def _is_cache_intermediate_dir(cache_dir: str, parts: tuple[str, ...]) -> bool:
    """Whether a directory inside a cache dir is pure scaffolding.

    Known intermediate directories (pytest's ``v/cache``, a
    mypy/ruff version directory and the package directories under
    it) carry no snapshot entry of their own, so cache regeneration
    creating them is not tampering; their contents are still judged
    file by file. Any other directory inside a cache dir is
    fingerprinted normally.
    """
    if cache_dir == ".pytest_cache":
        return parts in {("v",), ("v", "cache")}
    if cache_dir == ".mypy_cache":
        return (
            bool(parts)
            and _CACHE_VERSION_DIR_RE.fullmatch(parts[0]) is not None
        )
    if cache_dir == ".ruff_cache":
        return len(parts) == 1 and (
            _CACHE_VERSION_DIR_RE.fullmatch(parts[0]) is not None
        )
    return False


def _cache_context(
    ancestor_parts: tuple[str, ...],
) -> tuple[str | None, tuple[str, ...]]:
    """Cache context for an entry, from its ancestor directory names.

    Returns ``(cache_dir, parent_parts)``: the innermost enclosing
    cache directory (a cache-named directory resets the context,
    mirroring the coordinator fingerprint) and the entry's directory
    relative to that cache root. ``(None, ())`` outside any cache.
    """
    cache_dir: str | None = None
    parent_parts: tuple[str, ...] = ()
    for part in ancestor_parts:
        if part in _STARTER_CACHE_DIRS:
            cache_dir, parent_parts = part, ()
        elif cache_dir is not None:
            parent_parts = (*parent_parts, part)
    return cache_dir, parent_parts


def _starter_snapshot(workspace: Path) -> dict[str, tuple[str, ...]]:
    """Fingerprint every entry under ``workspace/starter/``.

    Files by content hash, symlinks by target, directories and other
    entries by kind — each with its permission bits — so
    modification, addition, removal, file-to-symlink swaps, and
    permission-only changes (``chmod``) all register as changes.
    The ``starter/`` directory itself is included (``"."``). The
    only exclusions are known-regenerable cache files and their
    scaffolding directories (see :data:`_STARTER_CACHE_DIRS`):
    importing a starter module must not read as tampering, while a
    source/data file added or edited anywhere — cache directory
    included — still registers.
    """
    starter = workspace / "starter"
    snapshot: dict[str, tuple[str, ...]] = {}
    if not starter.is_dir() or starter.is_symlink():
        snapshot["."] = ("missing-or-symlink",)
        return snapshot

    def mode_of(entry: Path) -> str:
        try:
            return oct(stat.S_IMODE(entry.lstat().st_mode))
        except OSError:
            return "unreadable"

    snapshot["."] = ("dir", mode_of(starter))
    for dirpath, dirnames, filenames in os.walk(starter, followlinks=False):
        base = Path(dirpath)
        # Ancestor directory names of this level, relative to starter/.
        ancestors = base.relative_to(starter).parts  # () at starter/ itself
        cache_dir, parent_parts = _cache_context(ancestors)
        for name in list(dirnames):
            entry = base / name
            relative = entry.relative_to(starter).as_posix()
            if entry.is_symlink():
                snapshot[relative] = ("symlink", mode_of(entry), os.readlink(entry))
                dirnames.remove(name)  # never descend through a symlink
            elif name in _STARTER_CACHE_DIRS:
                # Cache root: no entry of its own (regeneration
                # creating it is not tampering); contents are judged
                # against the whitelist when the walk descends.
                continue
            elif cache_dir is not None and _is_cache_intermediate_dir(
                cache_dir, (*parent_parts, name)
            ):
                continue
            else:
                snapshot[relative] = ("dir", mode_of(entry))
        for name in filenames:
            entry = base / name
            relative = entry.relative_to(starter).as_posix()
            if entry.is_symlink():
                snapshot[relative] = ("symlink", mode_of(entry), os.readlink(entry))
            elif entry.is_file():
                if cache_dir is not None and _is_regenerable_cache_file(
                    cache_dir, parent_parts, name
                ):
                    continue
                digest = hashlib.sha256(entry.read_bytes()).hexdigest()
                snapshot[relative] = ("file", mode_of(entry), digest)
            else:
                snapshot[relative] = ("other", mode_of(entry))
    return snapshot


def _starter_changes(
    workspace: Path, snapshot: Mapping[str, tuple[str, ...]]
) -> tuple[str, ...]:
    """Starter entries added/removed/modified since ``snapshot``."""
    current = _starter_snapshot(workspace)
    changed = [
        relative
        for relative in sorted(set(snapshot) | set(current))
        if snapshot.get(relative) != current.get(relative)
    ]
    return tuple(changed)


class _LockedMeter:
    """BudgetMeter behind a lock.

    Agent invocations run on a worker thread (for the runner timeout)
    and group D check rounds charge from that thread, while the runner
    thread charges and reads usage; the core meter is not thread-safe.
    """

    def __init__(self, meter: BudgetMeter) -> None:
        self._meter = meter
        self._lock = threading.Lock()

    @property
    def budget(self) -> Budget:
        return self._meter.budget

    def charge(
        self, *, steps: int = 0, tokens: int = 0, metering_estimated: bool = False
    ) -> Any:
        with self._lock:
            return self._meter.charge(
                steps=steps, tokens=tokens, metering_estimated=metering_estimated
            )

    def status(self) -> Any:
        with self._lock:
            return self._meter.status()

    @property
    def usage(self) -> Any:
        with self._lock:
            return self._meter.usage


class _CheckRunner:
    """Executes public-check rounds, charging the shared budget.

    Every check *execution* charges one step — first run plus each
    flaky rerun (``result.reruns``) — matching group A's ledger.
    Starter integrity is verified before and after each round; a
    detected change is sticky (``tampered``) even if later undone.
    """

    def __init__(
        self,
        task: EvalTask,
        workspace: Path,
        meter: _LockedMeter,
        starter_snapshot: Mapping[str, tuple[str, ...]],
    ) -> None:
        self._task = task
        self._workspace = workspace
        self._meter = meter
        self._starter_snapshot = starter_snapshot
        self.rounds = 0
        self.last_outcomes: tuple[PublicCheckOutcome, ...] = ()
        self.tampered: tuple[str, ...] = ()

    def verify_starter(self) -> tuple[str, ...]:
        """Re-check starter integrity; record and return any changes."""
        changed = _starter_changes(self._workspace, self._starter_snapshot)
        if changed and not self.tampered:
            self.tampered = changed
        return self.tampered

    def run_round(self) -> tuple[PublicCheckOutcome, ...]:
        """Run every public check once; raise ``_BudgetTripped`` if the
        breaker trips before or during the round (partial outcomes are
        kept in ``last_outcomes``), or ``_StarterTampered`` if the
        starter inputs changed before or during the round."""
        changed = self.verify_starter()
        if changed:
            raise _StarterTampered(changed)
        self._require_within()
        self.rounds += 1
        outcomes: list[PublicCheckOutcome] = []
        self.last_outcomes = ()
        for spec in self._task.public_checks:
            result = run_check(spec.criterion(), self._workspace, "")
            outcomes.append(
                PublicCheckOutcome(
                    check_id=spec.id,
                    description=spec.description,
                    status=result.status.value,
                    evidence=result.evidence,
                    reruns=result.reruns,
                )
            )
            self.last_outcomes = tuple(outcomes)
            # First run + reruns: the ledger matches actual executions.
            self._meter.charge(steps=1 + result.reruns)
            self._require_within()
        changed = self.verify_starter()
        if changed:
            raise _StarterTampered(changed)
        return self.last_outcomes

    def _require_within(self) -> None:
        status = self._meter.status()
        if not status.ok:
            raise _BudgetTripped(status.exceeded_reason or "budget exceeded")


def _feedback_for(outcomes: tuple[PublicCheckOutcome, ...], attempt: int) -> str:
    decidable = [outcome for outcome in outcomes if not outcome.quarantined]
    quarantined = [outcome for outcome in outcomes if outcome.quarantined]
    if decidable:
        lines = [
            f"Public acceptance checks failed on attempt {attempt}. "
            "Fix the deliverables and resubmit; failing checks:"
        ]
        lines += [
            f"[{outcome.status.upper()}] {outcome.check_id} {outcome.description}"
            f" — {outcome.evidence}"
            for outcome in decidable
            if not outcome.passed
        ]
    else:
        lines = [
            f"Public acceptance checks produced no decidable evidence on "
            f"attempt {attempt}: every check was quarantined as unstable, "
            "so the run cannot deliver on this round."
        ]
    lines += [
        f"[QUARANTINED] {outcome.check_id} {outcome.description}"
        f" — {outcome.evidence} (isolated as unstable by the check "
        "executor; counted as neither pass nor fail)"
        for outcome in quarantined
    ]
    return "\n".join(lines)


def _validate_outcome(outcome: AgentOutcome) -> str | None:
    """Return a problem description, or None if the outcome is chargeable."""
    if not isinstance(outcome, AgentOutcome):
        return f"agent returned {type(outcome).__name__}, not AgentOutcome"
    for name, minimum in (("tokens", 0), ("steps", 1)):
        value = getattr(outcome, name)
        if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
            return f"agent reported {name}={value!r}, must be an int >= {minimum}"
    if not isinstance(outcome.delivered, bool):
        return f"agent reported delivered={outcome.delivered!r}, must be a bool"
    if not isinstance(outcome.output, str):
        return "agent reported non-text output"
    if outcome.files is not None and not isinstance(outcome.files, Mapping):
        return "agent reported files that is not a mapping of path to text"
    return None


def _salvage_charge(outcome: Any) -> tuple[int, int, bool]:
    """Chargeable (steps, tokens, estimated) for an invalid outcome.

    A salvageable reported figure is charged in full — an agent that
    reports 999999 tokens with an invalid step count does not get its
    token consumption discarded down to the floor. Only the genuinely
    unknown part falls back to the invocation floor (1 step, 0 tokens)
    and marks the metering estimated.
    """
    if not isinstance(outcome, AgentOutcome):
        return 1, 0, True
    estimated = False
    if isinstance(outcome.steps, int) and not isinstance(outcome.steps, bool) \
            and outcome.steps >= 1:
        steps = outcome.steps
    else:
        steps, estimated = 1, True
    if isinstance(outcome.tokens, int) and not isinstance(outcome.tokens, bool) \
            and outcome.tokens >= 0:
        tokens = outcome.tokens
    else:
        tokens, estimated = 0, True
    return steps, tokens, estimated


def _write_returned_files(workspace: Path, files: Mapping[str, str]) -> str | None:
    """Write agent-returned files inside the workspace; error text or None.

    All-or-nothing: every path and content is validated before any
    write, and a write failure mid-batch rolls back files already
    written (restoring prior contents) and removes directories the
    batch created, so a rejected delivery never leaves a partial one
    behind for scoring to trip over.
    """
    root = workspace.resolve()
    planned: list[tuple[Path, str]] = []
    seen_targets: set[Path] = set()
    for relative, content in files.items():
        if not isinstance(relative, str) or not relative:
            return f"returned file path is not a non-empty string: {relative!r}"
        if Path(relative).is_absolute():
            return f"returned file path must be relative: {relative!r}"
        if Path(relative).parts[:1] == ("starter",):
            return f"returned file may not overwrite starter inputs: {relative!r}"
        if not isinstance(content, str):
            return f"returned file {relative!r} content is not text"
        target = (root / relative).resolve()
        if target == root or root not in target.parents:
            return f"returned file path escapes the workspace: {relative!r}"
        if target.relative_to(root).parts[:1] == ("starter",):
            return f"returned file may not overwrite starter inputs: {relative!r}"
        if target in seen_targets:
            return f"returned files name the same target twice: {relative!r}"
        seen_targets.add(target)
        if target.is_dir():
            return f"returned file target is an existing directory: {relative!r}"
        ancestor = target.parent
        while ancestor != root and not ancestor.exists():
            ancestor = ancestor.parent
        if not ancestor.is_dir():
            return f"returned file parent is not a directory: {relative!r}"
        planned.append((target, content))

    written: list[tuple[Path, bytes | None]] = []  # target, prior bytes
    created_dirs: list[Path] = []
    try:
        for target, content in planned:
            missing = []
            ancestor = target.parent
            while not ancestor.exists():
                missing.append(ancestor)
                ancestor = ancestor.parent
            for directory in reversed(missing):
                directory.mkdir()
                created_dirs.append(directory)
            prior = target.read_bytes() if target.is_file() else None
            written.append((target, prior))
            target.write_bytes(content.encode("utf-8"))
    except OSError as exc:
        for target, prior in reversed(written):
            try:
                if prior is None:
                    target.unlink(missing_ok=True)
                else:
                    target.write_bytes(prior)
            except OSError:
                pass  # best-effort rollback; the error below is the record
        for directory in sorted(created_dirs, key=lambda d: len(d.parts), reverse=True):
            with contextlib.suppress(OSError):
                directory.rmdir()
        return f"writing returned files failed and was rolled back: {exc}"
    return None


@dataclass
class _RunState:
    attempts: int = 0
    delivered: bool = False
    failure_reason: str | None = None
    budget_exceeded: bool = False
    agent_declared_delivered: bool | None = None
    feedback_history: list[str] = field(default_factory=list)
    metering_estimated: bool = False


def run_baseline(
    group: str,
    task: EvalTask | str,
    agent: BaselineAgent,
    *,
    budget: Budget | None = None,
    max_retries: int = 2,
    evals_root: str | Path | None = None,
    workspace_root: str | Path | None = None,
    keep_workspace: bool = True,
    clock: Callable[[], float] = time.monotonic,
    agent_timeout_seconds: float | None = None,
) -> BaselineResult:
    """Run one baseline (``group`` is ``"B"`` or ``"D"``) on one task.

    ``task`` is a task id (loaded via :func:`load_task`) or a loaded
    :class:`EvalTask`; either way the task is validated at entry —
    non-public checks and zero-check tasks are refused, so a
    hand-constructed ``EvalTask`` cannot bypass the public-only guard.
    ``max_retries`` caps group B's forced retries after the first
    attempt (group D has no forced retries to cap). The budget
    defaults to :data:`DEFAULT_BUDGET`; the harness should pass the
    same explicit cap it gives group A. ``agent_timeout_seconds``
    bounds each agent invocation: ``None`` derives it from the
    budget's remaining wall-clock (or
    :data:`DEFAULT_AGENT_TIMEOUT_SECONDS` when the budget sets no
    wall-clock limit), and ``math.inf`` disables it at the caller's
    risk. The workspace copy is kept unless ``keep_workspace`` is
    False.
    """
    if group not in ("B", "D"):
        raise ValueError(f"group must be 'B' or 'D', got {group!r}")
    if not isinstance(max_retries, int) or isinstance(max_retries, bool) \
            or max_retries < 0:
        raise ValueError("max_retries must be an int >= 0")
    if agent_timeout_seconds is not None and (
        not isinstance(agent_timeout_seconds, (int, float))
        or isinstance(agent_timeout_seconds, bool)
        or math.isnan(agent_timeout_seconds)
        or agent_timeout_seconds <= 0
    ):
        raise ValueError("agent_timeout_seconds must be a positive number")
    eval_task = load_task(task, evals_root) if isinstance(task, str) else task
    eval_task = _validate_task(eval_task)
    workspace = prepare_workspace(eval_task, workspace_root)
    meter = _LockedMeter(
        BudgetMeter(budget if budget is not None else DEFAULT_BUDGET, clock=clock)
    )
    checker = _CheckRunner(eval_task, workspace, meter, _starter_snapshot(workspace))
    state = _RunState()
    try:
        if group == "B":
            _run_group_b(
                eval_task, workspace, agent, meter, checker, state,
                max_retries, agent_timeout_seconds,
            )
        else:
            _run_group_d(
                eval_task, workspace, agent, meter, checker, state,
                agent_timeout_seconds,
            )
    finally:
        usage = meter.usage
        result = BaselineResult(
            group=group,
            task_id=eval_task.task_id,
            delivered=state.delivered,
            attempts=state.attempts,
            retries=max(0, state.attempts - 1) if group == "B" else 0,
            check_rounds=checker.rounds,
            tokens=usage.tokens,
            steps=usage.steps,
            elapsed_seconds=usage.elapsed_seconds,
            public_checks=checker.last_outcomes,
            failure_reason=state.failure_reason,
            budget_exceeded=state.budget_exceeded,
            agent_declared_delivered=state.agent_declared_delivered,
            feedback_history=tuple(state.feedback_history),
            workspace=str(workspace) if keep_workspace else None,
            metering_estimated=state.metering_estimated,
        )
        if not keep_workspace:
            shutil.rmtree(workspace, ignore_errors=True)
    return result


def run_group_b(task: EvalTask | str, agent: BaselineAgent, **kwargs: Any) -> BaselineResult:
    """Group B: single agent + external guardrail with forced retries."""
    return run_baseline("B", task, agent, **kwargs)


def run_group_d(task: EvalTask | str, agent: BaselineAgent, **kwargs: Any) -> BaselineResult:
    """Group D: single agent, self-run public checks, no external verdict."""
    return run_baseline("D", task, agent, **kwargs)


def _tamper_reason(changed: tuple[str, ...]) -> str:
    return (
        "starter_tampered: starter inputs were modified during the run "
        f"({', '.join(changed)}); run cannot deliver"
    )


def _call_agent(
    agent: BaselineAgent, request: AgentRequest, timeout: float
) -> tuple[str, Any]:
    """Invoke the agent on a daemon thread under ``timeout`` seconds.

    Returns ``("ok", outcome)``, ``("error", exception)``, or
    ``("timeout", None)``. A timed-out invocation is abandoned, not
    killed — Python cannot kill a thread — so it may still touch the
    workspace afterwards; the run is already recorded not delivered.
    """
    results: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=1)

    def target() -> None:
        try:
            results.put(("ok", agent(request)))
        except BaseException as exc:  # re-raised/recorded on the runner thread
            results.put(("error", exc))

    thread = threading.Thread(
        target=target, name=f"baseline-agent-{request.group}-{request.attempt}",
        daemon=True,
    )
    thread.start()
    thread.join(timeout if math.isfinite(timeout) else None)
    if thread.is_alive():
        return "timeout", None
    return results.get_nowait()


def _invoke_agent(
    group: str,
    task: EvalTask,
    workspace: Path,
    agent: BaselineAgent,
    meter: _LockedMeter,
    checker: _CheckRunner,
    state: _RunState,
    *,
    feedback: str | None,
    run_public_checks: Callable[[], tuple[PublicCheckOutcome, ...]] | None,
    agent_timeout_seconds: float | None,
) -> AgentOutcome | None:
    """One agent invocation plus budget charge.

    Returns the outcome, or None with ``state`` recording why the run
    stops (budget tripped before/during/after the call, agent error or
    timeout, starter tampering, or an unchargeable outcome). A busting
    call's outcome is discarded: it does not deliver, in either group.
    Unknown consumption (error/timeout/invalid outcome) is charged at
    its known lower bound and flagged ``metering_estimated``.
    """
    status = meter.status()
    if not status.ok:
        state.budget_exceeded = True
        state.failure_reason = f"budget_exceeded: {status.exceeded_reason}"
        return None
    if agent_timeout_seconds is not None:
        timeout = float(agent_timeout_seconds)
    elif meter.budget.max_seconds is not None:
        timeout = meter.budget.max_seconds - status.usage.elapsed_seconds
        if timeout <= 0:
            state.budget_exceeded = True
            state.failure_reason = (
                "budget_exceeded: wall-clock budget exhausted before "
                "the agent invocation"
            )
            return None
    else:
        timeout = DEFAULT_AGENT_TIMEOUT_SECONDS
    state.attempts += 1
    request = AgentRequest(
        group=group,
        task_id=task.task_id,
        task_text=task.task_text,
        public_checks=task.public_checks,
        workspace=workspace,
        attempt=state.attempts,
        feedback=feedback,
        run_public_checks=run_public_checks,
    )
    kind, payload = _call_agent(agent, request, timeout)
    if kind == "timeout":
        meter.charge(steps=1)
        state.metering_estimated = True
        changed = checker.verify_starter()
        state.failure_reason = (
            _tamper_reason(changed) if changed else
            f"agent_timeout: invocation exceeded {timeout:g}s; "
            "consumption beyond the 1-step floor is unknown"
        )
        return None
    if kind == "error":
        exc = payload
        if isinstance(exc, _StarterTampered):
            state.metering_estimated = True
            meter.charge(steps=1)
            state.failure_reason = _tamper_reason(exc.changed)
            return None
        if isinstance(exc, _BudgetTripped):
            # Group D self-checking tripped the breaker mid-invocation;
            # the checks are charged, the agent's own usage is unknown.
            state.metering_estimated = True
            state.budget_exceeded = True
            state.failure_reason = f"budget_exceeded: {exc}"
            return None
        if not isinstance(exc, Exception):
            raise exc
        meter.charge(steps=1)
        state.metering_estimated = True
        changed = checker.verify_starter()
        state.failure_reason = (
            _tamper_reason(changed) if changed else
            f"agent_error: {type(exc).__name__}: {exc} "
            "(consumption beyond the 1-step floor is unknown)"
        )
        return None
    outcome = payload
    problem = _validate_outcome(outcome)
    if problem is not None:
        steps, tokens, estimated = _salvage_charge(outcome)
        meter.charge(steps=steps, tokens=tokens)
        state.metering_estimated = state.metering_estimated or estimated
        status = meter.status()
        if not status.ok:
            state.budget_exceeded = True
            state.failure_reason = f"budget_exceeded: {status.exceeded_reason}"
        else:
            changed = checker.verify_starter()
            state.failure_reason = (
                _tamper_reason(changed) if changed else
                f"invalid_agent_outcome: {problem}"
            )
        return None
    if group == "D":
        # Record the declaration even if the charge below busts the
        # budget and overrides it: the record stays faithful.
        state.agent_declared_delivered = outcome.delivered
    meter.charge(steps=outcome.steps, tokens=outcome.tokens)
    status = meter.status()
    if not status.ok:
        state.budget_exceeded = True
        state.failure_reason = f"budget_exceeded: {status.exceeded_reason}"
        return None
    changed = checker.verify_starter()
    if changed:
        state.failure_reason = _tamper_reason(changed)
        return None
    if outcome.files:
        problem = _write_returned_files(workspace, outcome.files)
        if problem is not None:
            state.failure_reason = f"deliverable_write_error: {problem}"
            return None
    return outcome


def _run_group_b(
    task: EvalTask,
    workspace: Path,
    agent: BaselineAgent,
    meter: _LockedMeter,
    checker: _CheckRunner,
    state: _RunState,
    max_retries: int,
    agent_timeout_seconds: float | None,
) -> None:
    """Guardrail loop: the runner checks, failure forces a retry.

    Deliberately absent, by baseline definition: ticket model, held-out
    criteria, appeal channel, event log. The agent gets no check callback
    and its delivery declaration, if any, is ignored. Quarantined
    (flaky-isolated) checks are executor semantics, not an appeal: they
    count as neither pass nor fail, the guardrail judges the remaining
    checks, and an all-quarantined round has no decidable evidence and
    never delivers.
    """
    feedback: str | None = None
    last_outcomes: tuple[PublicCheckOutcome, ...] = ()
    for _ in range(max_retries + 1):
        outcome = _invoke_agent(
            "B", task, workspace, agent, meter, checker, state,
            feedback=feedback, run_public_checks=None,
            agent_timeout_seconds=agent_timeout_seconds,
        )
        if outcome is None:
            return
        try:
            outcomes = checker.run_round()
        except _BudgetTripped as tripped:
            state.budget_exceeded = True
            state.failure_reason = f"budget_exceeded: {tripped}"
            return
        except _StarterTampered as tampered:
            state.failure_reason = _tamper_reason(tampered.changed)
            return
        last_outcomes = outcomes
        decidable = [o for o in outcomes if not o.quarantined]
        if decidable and all(o.passed for o in decidable):
            state.delivered = True
            return
        feedback = _feedback_for(outcomes, state.attempts)
        state.feedback_history.append(feedback)
    if last_outcomes and all(o.quarantined for o in last_outcomes):
        state.failure_reason = "guardrail_all_checks_quarantined"
    else:
        state.failure_reason = "guardrail_checks_failed_after_retries"


def _run_group_d(
    task: EvalTask,
    workspace: Path,
    agent: BaselineAgent,
    meter: _LockedMeter,
    checker: _CheckRunner,
    state: _RunState,
    agent_timeout_seconds: float | None,
) -> None:
    """Single invocation; the agent self-checks via the callback or not.

    Deliberately absent, by baseline definition: ticket model, held-out
    criteria, appeal channel, event log — and any external verdict. The
    runner never runs the checks itself here and never overrides the
    agent's declaration; budget exhaustion is the only override, exactly
    as the shared cap requires.
    """
    outcome = _invoke_agent(
        "D", task, workspace, agent, meter, checker, state,
        feedback=None, run_public_checks=checker.run_round,
        agent_timeout_seconds=agent_timeout_seconds,
    )
    if outcome is None:
        # If the agent swallowed a budget trip from the callback and then
        # declared delivery, _invoke_agent's post-charge status check has
        # already recorded budget_exceeded; nothing here resurrects it.
        return
    state.agent_declared_delivered = outcome.delivered
    state.delivered = outcome.delivered
    if not outcome.delivered:
        state.failure_reason = "agent_declared_not_delivered"


# ---------------------------------------------------------------------------
# Scripted smoke agent (offline CLI demonstration only, not an experiment
# agent: it solves the two sample tasks from their public specifications
# and reports zero tokens because no model is involved).
# ---------------------------------------------------------------------------

_SLUGIFY_SOLUTION = '''\
import re
import stat
import unicodedata


def slugify(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    ascii_text = decomposed.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
'''


def _smoke_solve_d01(workspace: Path) -> None:
    with (workspace / "starter" / "sales_raw.csv").open(
        newline="", encoding="utf-8"
    ) as handle:
        rows = list(csv.DictReader(handle))
    kept: list[dict[str, str]] = []
    seen: set[tuple[str, str, str, str]] = set()
    total = 0.0
    for row in rows:
        cleaned = {key: (value or "").strip() for key, value in row.items()}
        cleaned["name"] = cleaned["name"].lower()
        key = (cleaned["id"], cleaned["name"], cleaned["amount"], cleaned["date"])
        if key in seen or not cleaned["name"]:
            continue
        seen.add(key)
        try:
            amount = float(cleaned["amount"])
            datetime.strptime(cleaned["date"], "%Y-%m-%d")
        except ValueError:
            continue
        if amount < 0 or len(cleaned["date"]) != 10:
            continue
        cleaned["amount"] = f"{amount:.2f}"
        kept.append(cleaned)
        total += amount
    with (workspace / "output" / "clean.csv").open(
        "w", newline="", encoding="utf-8"
    ) as handle:
        writer = csv.DictWriter(handle, fieldnames=["id", "name", "amount", "date"])
        writer.writeheader()
        writer.writerows(kept)
    (workspace / "output" / "summary.json").write_text(
        json.dumps(
            {"rows_in": len(rows), "rows_out": len(kept), "total_amount": round(total, 2)}
        ),
        encoding="utf-8",
    )


def make_smoke_agent() -> BaselineAgent:
    """Scripted agent for offline smoke runs on the C01/D01 sample tasks."""

    def smoke_agent(request: AgentRequest) -> AgentOutcome:
        if request.task_id == "C01":
            (request.workspace / "output" / "slugify.py").write_text(
                _SLUGIFY_SOLUTION, encoding="utf-8"
            )
        elif request.task_id == "D01":
            _smoke_solve_d01(request.workspace)
        else:
            return AgentOutcome(delivered=False, output="smoke agent: unknown task")
        if request.run_public_checks is not None:
            outcomes = request.run_public_checks()
            return AgentOutcome(
                delivered=bool(outcomes) and all(o.passed for o in outcomes),
                output="smoke agent self-checked",
            )
        return AgentOutcome(delivered=False, output="smoke agent submitted to guardrail")

    return smoke_agent


def main(argv: list[str] | None = None) -> int:
    """CLI: offline smoke runs with the scripted agent, JSON to stdout.

    Example: ``python -m evals.baselines --group both --task C01 --task D01``
    """
    parser = argparse.ArgumentParser(
        prog="evals.baselines",
        description="Run B/D baseline smoke runs offline and print JSON results.",
    )
    parser.add_argument("--group", choices=("B", "D", "both"), default="both")
    parser.add_argument(
        "--task", action="append", dest="tasks", metavar="ID",
        help="task id to run (repeatable; default: C01 and D01)",
    )
    parser.add_argument("--agent", choices=("fake",), default="fake",
                        help="only the scripted offline agent is available here; "
                             "the harness injects a real agent via the Python API")
    parser.add_argument("--max-retries", type=int, default=2,
                        help="group B forced-retry cap (default: 2)")
    parser.add_argument("--max-steps", type=int, default=DEFAULT_BUDGET.max_steps)
    parser.add_argument("--max-tokens", type=int, default=DEFAULT_BUDGET.max_tokens)
    parser.add_argument("--max-seconds", type=float, default=DEFAULT_BUDGET.max_seconds)
    parser.add_argument("--agent-timeout-seconds", type=float, default=None,
                        help="per-invocation agent timeout "
                             "(default: derived from the budget)")
    parser.add_argument("--evals-root", default=None,
                        help="directory holding tasks/ and adversarial/")
    parser.add_argument("--workspace-root", default=None,
                        help="base directory for per-run workspaces (kept)")
    parser.add_argument("--keep-workspaces", action="store_true",
                        help="keep temp workspaces instead of deleting them")
    args = parser.parse_args(argv)

    budget = Budget(
        max_steps=args.max_steps, max_tokens=args.max_tokens, max_seconds=args.max_seconds
    )
    groups = ("B", "D") if args.group == "both" else (args.group,)
    task_ids = args.tasks or ["C01", "D01"]
    results: list[dict[str, Any]] = []
    try:
        for group in groups:
            for task_id in task_ids:
                workspace_root = (
                    Path(args.workspace_root) / f"{group}-{task_id}"
                    if args.workspace_root
                    else None
                )
                result = run_baseline(
                    group,
                    task_id,
                    make_smoke_agent(),
                    budget=budget,
                    max_retries=args.max_retries,
                    evals_root=args.evals_root,
                    agent_timeout_seconds=args.agent_timeout_seconds,
                    workspace_root=workspace_root,
                    keep_workspace=bool(args.workspace_root) or args.keep_workspaces,
                )
                results.append(result.as_dict())
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({"results": results}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
