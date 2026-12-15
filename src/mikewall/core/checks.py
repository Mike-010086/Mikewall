"""Executable acceptance checks: the verifier's toolbox.

Each acceptance criterion may name a ``check_type`` plus ``params``;
this module executes it against the workspace and returns a
four-state result:

- ``PASS`` — the check ran and the expectation held.
- ``FAIL`` — the check ran and the expectation did not hold.
- ``UNVERIFIABLE`` — the check could not be executed at all (input
  file missing or unparseable, invalid params, unknown check type,
  path escaping the workspace root). Unverifiable is *not* a pass:
  the verifier treats it as not passed (fail closed), while keeping
  it distinguishable from an honest failure so a broken checklist is
  never confused with bad work.
- ``QUARANTINED`` — the check proved unstable (flaky); the
  criterion is isolated out of the verdict, counted as neither
  pass nor fail (see flaky semantics below).

Supported check types (v1):

- ``file_exists``   params: ``path``, optional ``kind``
  (``"file"`` | ``"dir"`` | ``"any"``, default ``"any"``).
- ``file_hash``     params: ``path``, ``sha256`` (expected hex digest).
- ``json_schema``   params: ``path``, ``schema`` (subset, see below).
- ``numeric_assert`` params: ``op`` + ``expected``, value taken from
  a literal ``value`` or from a JSON file (``path`` + optional
  ``pointer``, a dotted path like ``"summary.total"``; list indices
  allowed). Ops: ``eq ne lt le gt ge approx between``; ``approx``
  takes ``tolerance`` (default 0), ``between`` takes
  ``expected=[low, high]`` (inclusive).
- ``csv_assert``    params: ``path``, optional ``columns`` (exact
  header), ``required_columns``, ``min_rows`` / ``max_rows`` (data
  rows, header excluded), ``aggregates`` (list of
  ``{column, agg, op, expected, tolerance?}`` with agg in
  ``min max mean sum count``; ``count`` counts non-empty cells).
- ``command_exit``  params: ``command`` (argv list, no shell),
  optional ``expected_exit`` (default 0), ``timeout_seconds``
  (default 60). Runs in the workspace root.
- ``pytest_run``    params: ``path`` (inside the workspace root),
  optional ``timeout_seconds`` (default 120). Passes when
  ``python -m pytest -q <path>`` exits 0.

Command checks fail closed like everything else: a command that
cannot start (missing executable, permission error) or does not
finish within its timeout is ``UNVERIFIABLE`` — not a pass, with
the reason recorded. A command that runs and exits with the wrong
code is ``FAIL``. Evidence carries the exit code and a truncated
tail of stdout/stderr.

Flaky semantics: a ``command_exit``/``pytest_run`` check that
``FAIL``\ s is rerun once. A consistent second failure is a true
``FAIL``. Inconsistent results (fail then pass, or fail then
unverifiable) mark the check ``flaky_suspected`` and return
``QUARANTINED``: the criterion is isolated out of the verdict --
counted as neither pass nor fail -- and the ticket is judged on
its remaining criteria. Quarantine is not a pass: if every
criterion is quarantined there is no evidence left, so the
ticket must not be released as done (fail closed, see
:class:`mikewall.core.verifier.VerificationReport`). The rerun
doubles the cost of genuinely failing command checks; reruns are
counted on the result (``CheckResult.reruns``) so the verifier
can charge them to the ticket budget instead of hiding them.

Trust boundary, stated plainly: the checklist is operator-authored
and command checks execute with the verifier's own permissions in
the workspace root (argv form, never a shell string, stdin closed,
output capped). This is not a sandbox: the command inherits the
verifier's environment, so run the verifier with a clean one, and
a command can still spawn detached children that outlive a timeout
kill. ``pytest_run`` is isolated from workspace configuration —
ancestor ``conftest.py`` files are cut off (``--confcutdir``),
``addopts``/``pythonpath`` ini settings and ``PYTEST_ADDOPTS`` are
neutralized, and plugin autoload is disabled — because a worker
who can write the workspace root could otherwise fake a pass
without touching the tests. What isolation cannot fix: a test
path (or a ``conftest.py`` inside it) that the worker can rewrite
is gameable. Put the tests that matter outside the worker's
writable tree.

The legacy ``contains`` criterion is executed as ``output_contains``;
a criterion with no machine check at all is ``UNVERIFIABLE``.
Unknown ``params`` keys are likewise ``UNVERIFIABLE`` for every check
type (each type defines its allowed key set): a misspelled or
foreign-dialect param must never be silently ignored, because the
check that then runs is weaker than the checklist author wrote.
``csv_assert`` with no assertion params at all is also
``UNVERIFIABLE`` rather than vacuously passing.

JSON Schema subset (self-contained, zero dependencies): ``type``
(string/integer/number/boolean/object/array/null), ``enum``,
``const``, ``properties``, ``required``, ``additionalProperties``
(boolean only), ``items`` (single schema), ``minItems``/``maxItems``,
``minProperties``/``maxProperties``, ``minLength``/``maxLength``,
``pattern`` (``re.search`` semantics, as in JSON Schema),
``minimum``/``maximum``/``exclusiveMinimum``/``exclusiveMaximum``
(numeric form), ``multipleOf``, and the combinators ``allOf`` /
``anyOf`` / ``oneOf`` / ``not``. Anything outside this subset —
``$ref``, ``format``, ``patternProperties``, schema-valued
``additionalProperties``, malformed keyword values, … — makes the
check ``UNVERIFIABLE`` rather than being silently ignored: a schema
we only half-understand must never produce a pass.

Path safety is an honest boundary, not a sandbox: check paths are
resolved (symlinks included) and must stay inside the workspace
root, so a checklist cannot accidentally bless files outside the
workspace. It does not confine the worker process itself, which in
the default local tier runs with the user's own permissions.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from mikewall.core.ticket import AcceptanceCriterion

#: Check types this executor can run. Anything else is UNVERIFIABLE.
CHECK_TYPES = frozenset(
    {
        "file_exists",
        "file_hash",
        "json_schema",
        "numeric_assert",
        "csv_assert",
        "command_exit",
        "pytest_run",
    }
)

#: Check types whose FAIL is rerun once to detect flakiness.
_COMMAND_CHECK_TYPES = frozenset({"command_exit", "pytest_run"})

_MAX_TIMEOUT_SECONDS = 3600
_EVIDENCE_OUTPUT_LIMIT = 500
# Hard cap on captured command output; beyond this the check is
# UNVERIFIABLE rather than buffering unbounded output in memory.
_MAX_OUTPUT_BYTES = 5_000_000

_NUMERIC_OPS = frozenset({"eq", "ne", "lt", "le", "gt", "ge", "approx", "between"})
_AGGREGATES = frozenset({"min", "max", "mean", "sum", "count"})

#: Allowed ``params`` keys per check type. Anything else makes the
#: check UNVERIFIABLE (fail closed) instead of being ignored.
_ALLOWED_PARAMS: dict[str, frozenset[str]] = {
    "file_exists": frozenset({"path", "kind"}),
    "file_hash": frozenset({"path", "sha256"}),
    "json_schema": frozenset({"path", "schema"}),
    "numeric_assert": frozenset({"path", "pointer", "value", "op", "expected", "tolerance"}),
    "csv_assert": frozenset(
        {"path", "columns", "required_columns", "min_rows", "max_rows", "aggregates"}
    ),
    "command_exit": frozenset({"command", "expected_exit", "timeout_seconds"}),
    "pytest_run": frozenset({"path", "timeout_seconds"}),
}
_AGGREGATE_KEYS = frozenset({"column", "agg", "op", "expected", "tolerance"})


class CheckStatus(StrEnum):
    """Outcome of one executed acceptance check.

    ``QUARANTINED`` is the flaky-isolation state: the check proved
    unstable (inconsistent reruns, or an upheld flaky appeal), so
    the criterion is excluded from the verdict — neither pass nor
    fail. It is not a fourth way to pass; a ticket whose criteria
    are all quarantined has no evidence and must not be released.
    """

    PASS = "pass"
    FAIL = "fail"
    UNVERIFIABLE = "unverifiable"
    QUARANTINED = "quarantined"


@dataclass(frozen=True)
class CheckResult:
    """Outcome of executing one criterion, with human-readable evidence.

    ``reruns`` counts extra executions beyond the first (the flaky
    rerun), so callers can charge rerun cost to the ticket budget.
    """

    status: CheckStatus
    evidence: str
    reruns: int = 0


def _pass(evidence: str) -> CheckResult:
    return CheckResult(CheckStatus.PASS, evidence)


def _fail(evidence: str) -> CheckResult:
    return CheckResult(CheckStatus.FAIL, evidence)


def _unverifiable(evidence: str) -> CheckResult:
    return CheckResult(CheckStatus.UNVERIFIABLE, evidence)


class _ParamError(ValueError):
    """Invalid check params: the check cannot be executed."""


def _require(params: dict[str, Any], key: str) -> Any:
    if key not in params:
        raise _ParamError(f"missing required param {key!r}")
    return params[key]


def _reject_unknown_keys(params: dict[str, Any], allowed: frozenset[str], where: str) -> None:
    unknown = sorted(set(params) - allowed, key=repr)
    if unknown:
        raise _ParamError(
            f"unknown param(s) {unknown} for {where}; allowed: {sorted(allowed)}"
        )


def _resolve_path(params: dict[str, Any], root: Path) -> Path:
    """Resolve ``params['path']`` inside ``root`` or raise _ParamError.

    Relative paths are taken from the workspace root; absolute paths
    are accepted only if they still land inside it. ``..`` segments
    and symlinks pointing outside are rejected after resolution.
    """
    raw = _require(params, "path")
    if not isinstance(raw, str) or not raw.strip():
        raise _ParamError("param 'path' must be a non-empty string")
    root_resolved = root.resolve()
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root_resolved / candidate
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root_resolved):
        raise _ParamError(f"path {raw!r} escapes the workspace root")
    return resolved


def _is_number(value: Any) -> bool:
    # bool is a subclass of int; True is not the number 1 here.
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _compare(op: str, actual: float, expected: Any, tolerance: Any) -> bool:
    """Apply a numeric comparison; raises _ParamError on bad params."""
    if not isinstance(op, str) or op not in _NUMERIC_OPS:
        raise _ParamError(f"unknown numeric op {op!r}")
    if op == "between":
        if (
            not isinstance(expected, (list, tuple))
            or len(expected) != 2
            or not all(_is_number(v) for v in expected)
        ):
            raise _ParamError("'between' expects expected=[low, high] numbers")
        low, high = expected
        if low > high:
            raise _ParamError("'between' low must not exceed high")
        return low <= actual <= high
    if not _is_number(expected):
        raise _ParamError(f"expected must be a number, got {expected!r}")
    if op == "approx":
        if not _is_number(tolerance) or tolerance < 0:
            raise _ParamError("tolerance must be a non-negative number")
        return abs(actual - expected) <= tolerance
    return {
        "eq": actual == expected,
        "ne": actual != expected,
        "lt": actual < expected,
        "le": actual <= expected,
        "gt": actual > expected,
        "ge": actual >= expected,
    }[op]


# ---------------------------------------------------------------------------
# Individual checks. Each returns a CheckResult; _ParamError and OSError
# are converted to UNVERIFIABLE by run_check.
# ---------------------------------------------------------------------------


def _check_file_exists(params: dict[str, Any], root: Path) -> CheckResult:
    path = _resolve_path(params, root)
    kind = params.get("kind", "any")
    if kind not in ("file", "dir", "any"):
        raise _ParamError(f"kind must be 'file', 'dir' or 'any', got {kind!r}")
    rel = path.relative_to(root.resolve())
    if not path.exists():
        return _fail(f"{rel} does not exist")
    if kind == "file" and not path.is_file():
        return _fail(f"{rel} exists but is not a file")
    if kind == "dir" and not path.is_dir():
        return _fail(f"{rel} exists but is not a directory")
    return _pass(f"{rel} exists")


def _check_file_hash(params: dict[str, Any], root: Path) -> CheckResult:
    path = _resolve_path(params, root)
    expected = _require(params, "sha256")
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", expected):
        raise _ParamError("param 'sha256' must be a 64-character hex digest")
    rel = path.relative_to(root.resolve())
    if not path.is_file():
        # Nothing to hash: the check cannot run. (file_exists is the
        # check that fails on absence.)
        return _unverifiable(f"{rel} is missing or not a file; cannot hash")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest == expected.lower():
        return _pass(f"{rel} sha256 matches {digest}")
    return _fail(f"{rel} sha256 is {digest}, expected {expected.lower()}")


def _load_json(path: Path, rel: Path) -> Any:
    """Parse a JSON file; missing/unparseable raises _ParamError."""
    if not path.is_file():
        raise _ParamError(f"{rel} is missing or not a file")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise _ParamError(f"{rel} is not valid JSON: {exc}") from exc


def _check_json_schema(params: dict[str, Any], root: Path) -> CheckResult:
    path = _resolve_path(params, root)
    schema = _require(params, "schema")
    rel = path.relative_to(root.resolve())
    data = _load_json(path, rel)
    problem = _validate_schema(schema, "$schema")
    if problem is not None:
        return _unverifiable(f"unsupported or invalid schema: {problem}")
    errors = _schema_errors(data, schema, "$")
    if errors:
        return _fail(f"{rel} violates schema: " + "; ".join(errors[:5]))
    return _pass(f"{rel} conforms to schema")


def _check_numeric_assert(params: dict[str, Any], root: Path) -> CheckResult:
    op = _require(params, "op")
    expected = _require(params, "expected")
    tolerance = params.get("tolerance", 0)
    if "value" in params and "path" in params:
        raise _ParamError("give either 'value' or 'path', not both")
    if "value" in params:
        actual = params["value"]
        source = "literal value"
    elif "path" in params:
        path = _resolve_path(params, root)
        rel = path.relative_to(root.resolve())
        actual = _load_json(path, rel)
        pointer = params.get("pointer", "")
        if not isinstance(pointer, str):
            raise _ParamError("param 'pointer' must be a dotted string")
        source = f"{rel}" + (f" at {pointer}" if pointer else "")
        for part in pointer.split(".") if pointer else []:
            if isinstance(actual, dict) and part in actual:
                actual = actual[part]
            elif isinstance(actual, list) and part.isdigit() and int(part) < len(actual):
                actual = actual[int(part)]
            else:
                return _fail(f"{source}: no value at {pointer!r}")
    else:
        raise _ParamError("numeric_assert needs 'value' or 'path'")
    if not _is_number(actual) or (isinstance(actual, float) and not math.isfinite(actual)):
        return _fail(f"{source} is {actual!r}, not a finite number")
    if _compare(op, float(actual), expected, tolerance):
        return _pass(f"{source} = {actual} satisfies {op} {expected!r}")
    return _fail(f"{source} = {actual} does not satisfy {op} {expected!r}")


def _check_csv_assert(params: dict[str, Any], root: Path) -> CheckResult:
    # No assertion params = nothing is actually checked; that must
    # not vacuously pass any readable CSV.
    if not (
        "columns" in params
        or params.get("required_columns")
        or "min_rows" in params
        or "max_rows" in params
        or params.get("aggregates")
    ):
        raise _ParamError(
            "csv_assert needs at least one assertion param "
            "(columns, required_columns, min_rows, max_rows, aggregates)"
        )
    path = _resolve_path(params, root)
    rel = path.relative_to(root.resolve())
    if not path.is_file():
        return _unverifiable(f"{rel} is missing or not a file")
    try:
        with path.open(newline="", encoding="utf-8") as handle:
            rows = list(csv.reader(handle))
    except (UnicodeDecodeError, csv.Error) as exc:
        return _unverifiable(f"{rel} cannot be parsed as CSV: {exc}")
    if not rows:
        return _fail(f"{rel} is empty: no header row")
    header, data_rows = rows[0], [r for r in rows[1:] if r]
    problems: list[str] = []

    columns = params.get("columns")
    if columns is not None:
        if not isinstance(columns, list) or not all(isinstance(c, str) for c in columns):
            raise _ParamError("param 'columns' must be a list of strings")
        if header != columns:
            problems.append(f"header is {header}, expected {columns}")
    required = params.get("required_columns")
    if required is not None:
        if not isinstance(required, list) or not all(isinstance(c, str) for c in required):
            raise _ParamError("param 'required_columns' must be a list of strings")
        missing = [c for c in required if c not in header]
        if missing:
            problems.append(f"missing required columns {missing}")
    for key, bound in (("min_rows", "at least"), ("max_rows", "at most")):
        limit = params.get(key)
        if limit is None:
            continue
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
            raise _ParamError(f"param {key!r} must be a non-negative integer")
        if (key == "min_rows" and len(data_rows) < limit) or (
            key == "max_rows" and len(data_rows) > limit
        ):
            problems.append(f"{len(data_rows)} data rows, expected {bound} {limit}")

    aggregates = params.get("aggregates", [])
    if not isinstance(aggregates, list):
        raise _ParamError("param 'aggregates' must be a list")
    for spec in aggregates:
        if not isinstance(spec, dict):
            raise _ParamError("each aggregate must be an object")
        _reject_unknown_keys(spec, _AGGREGATE_KEYS, "csv_assert aggregate")
        column = _require(spec, "column")
        agg = _require(spec, "agg")
        op = _require(spec, "op")
        expected = _require(spec, "expected")
        if not isinstance(agg, str) or agg not in _AGGREGATES:
            raise _ParamError(f"unknown aggregate {agg!r}")
        if column not in header:
            problems.append(f"aggregate column {column!r} not in header {header}")
            continue
        index = header.index(column)
        cells = [r[index].strip() if index < len(r) else "" for r in data_rows]
        if agg == "count":
            actual: float = sum(1 for c in cells if c != "")
        else:
            numbers = []
            bad = False
            for cell in cells:
                if cell == "":
                    continue
                try:
                    numbers.append(float(cell))
                except ValueError:
                    problems.append(f"column {column!r} has non-numeric cell {cell!r}")
                    bad = True
                    break
            if bad:
                continue
            if not numbers:
                problems.append(f"column {column!r} has no numeric values for {agg}")
                continue
            actual = {
                "min": min(numbers),
                "max": max(numbers),
                "sum": sum(numbers),
                "mean": sum(numbers) / len(numbers),
            }[agg]
        if not _compare(op, actual, expected, spec.get("tolerance", 0)):
            problems.append(f"{agg}({column}) = {actual} does not satisfy {op} {expected!r}")

    if problems:
        return _fail(f"{rel}: " + "; ".join(problems[:5]))
    return _pass(f"{rel}: {len(data_rows)} data rows, all assertions hold")


def _truncate_output(text: str, limit: int = _EVIDENCE_OUTPUT_LIMIT) -> str:
    """Keep the tail of command output (errors live at the end)."""
    text = text.strip()
    if len(text) <= limit:
        return text
    return f"...[truncated {len(text) - limit} chars]..." + text[-limit:]


def _timeout_param(params: dict[str, Any], default: float) -> float:
    timeout = params.get("timeout_seconds", default)
    if (
        not _is_number(timeout)
        or not math.isfinite(timeout)
        or timeout <= 0
        or timeout > _MAX_TIMEOUT_SECONDS
    ):
        raise _ParamError(
            f"param 'timeout_seconds' must be a number in (0, {_MAX_TIMEOUT_SECONDS}]"
        )
    return float(timeout)


class _OutputLimitError(RuntimeError):
    """Command produced more output than the capture cap allows."""


def _run_argv(
    argv: list[str],
    cwd: Path,
    timeout: float,
    env: dict[str, str] | None = None,
) -> tuple[int | None, str, str, bool]:
    """Run argv without a shell; return (exit, stdout, stderr, timed_out).

    Raises OSError when the command cannot start at all, and
    _OutputLimitError when it floods past the output cap. Stdin is
    closed. Output goes to temp files (polled for size) instead of
    pipes buffered in memory. On timeout or output flood the whole
    process group is killed; a child that detached into its own
    session can still outlive the kill — this is not a sandbox.
    """
    with tempfile.TemporaryFile() as out_file, tempfile.TemporaryFile() as err_file:
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=out_file,
            stderr=err_file,
            env=env,
            start_new_session=True,
        )
        deadline = time.monotonic() + timeout
        timed_out = False
        flooded = False
        while True:
            try:
                process.wait(timeout=0.05)
                break
            except subprocess.TimeoutExpired:
                if (
                    os.fstat(out_file.fileno()).st_size > _MAX_OUTPUT_BYTES
                    or os.fstat(err_file.fileno()).st_size > _MAX_OUTPUT_BYTES
                ):
                    flooded = True
                elif time.monotonic() >= deadline:
                    timed_out = True
                else:
                    continue
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    process.kill()
                process.wait()
                break
        if flooded:
            raise _OutputLimitError(
                f"output exceeded {_MAX_OUTPUT_BYTES} bytes; check aborted"
            )
        out_file.seek(0)
        err_file.seek(0)
        stdout = out_file.read(_MAX_OUTPUT_BYTES).decode("utf-8", errors="replace")
        stderr = err_file.read(_MAX_OUTPUT_BYTES).decode("utf-8", errors="replace")
        return (None if timed_out else process.returncode), stdout, stderr, timed_out


def _output_evidence(stdout: str, stderr: str) -> str:
    parts = []
    if stdout.strip():
        parts.append(f"stdout: {_truncate_output(stdout)}")
    if stderr.strip():
        parts.append(f"stderr: {_truncate_output(stderr)}")
    return "; ".join(parts) if parts else "no output"


def _check_command_exit(params: dict[str, Any], root: Path) -> CheckResult:
    command = _require(params, "command")
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(part, str) and part for part in command)
    ):
        raise _ParamError("param 'command' must be a non-empty argv list of strings")
    expected_exit = params.get("expected_exit", 0)
    if not isinstance(expected_exit, int) or isinstance(expected_exit, bool):
        raise _ParamError("param 'expected_exit' must be an integer")
    timeout = _timeout_param(params, default=60)
    root_resolved = root.resolve()
    try:
        exit_code, stdout, stderr, timed_out = _run_argv(command, root_resolved, timeout)
    except _OutputLimitError as exc:
        return _unverifiable(f"command {command!r}: {exc}")
    except OSError as exc:
        return _unverifiable(f"command {command!r} cannot run: {exc}")
    if timed_out:
        return _unverifiable(
            f"command {command!r} timed out after {timeout}s; "
            f"{_output_evidence(stdout, stderr)}"
        )
    evidence = (
        f"command {command!r} exited {exit_code} (expected {expected_exit}); "
        f"{_output_evidence(stdout, stderr)}"
    )
    if exit_code == expected_exit:
        return _pass(evidence)
    return _fail(evidence)


def _check_pytest_run(params: dict[str, Any], root: Path) -> CheckResult:
    path = _resolve_path(params, root)
    timeout = _timeout_param(params, default=120)
    root_resolved = root.resolve()
    rel = path.relative_to(root_resolved)
    if not path.exists():
        return _unverifiable(f"{rel} is missing; cannot run pytest on it")
    # Isolate from workspace configuration a worker could plant:
    # ancestor conftest.py files are cut off at the test path,
    # ini addopts/pythonpath are overridden empty, plugin autoload
    # and PYTEST_ADDOPTS are disabled. A conftest.py *inside* the
    # test path still loads — that path must not be worker-writable.
    confcutdir = rel if path.is_dir() else rel.parent
    argv = [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        f"--confcutdir={confcutdir}",
        "-o",
        "addopts=",
        "-o",
        "pythonpath=",
        str(rel),
    ]
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    try:
        exit_code, stdout, stderr, timed_out = _run_argv(argv, root_resolved, timeout, env=env)
    except _OutputLimitError as exc:
        return _unverifiable(f"pytest on {rel}: {exc}")
    except OSError as exc:
        return _unverifiable(f"pytest on {rel} cannot run: {exc}")
    if timed_out:
        return _unverifiable(
            f"pytest on {rel} timed out after {timeout}s; "
            f"{_output_evidence(stdout, stderr)}"
        )
    if "No module named pytest" in stderr:
        return _unverifiable("pytest is not installed in the verifier environment")
    evidence = (
        f"pytest on {rel} exited {exit_code}; {_output_evidence(stdout, stderr)}"
    )
    if exit_code == 0:
        return _pass(evidence)
    return _fail(evidence)



_DISPATCH = {
    "file_exists": _check_file_exists,
    "file_hash": _check_file_hash,
    "json_schema": _check_json_schema,
    "numeric_assert": _check_numeric_assert,
    "csv_assert": _check_csv_assert,
    "command_exit": _check_command_exit,
    "pytest_run": _check_pytest_run,
}


def run_check(
    criterion: AcceptanceCriterion,
    workspace_root: Path,
    output: str,
    *,
    flaky_rerun: bool = True,
) -> CheckResult:
    """Execute one criterion; never raises for checklist/input problems.

    Anything that prevents execution — unknown type, invalid params,
    unreadable input, escaping path — is ``UNVERIFIABLE``, so the
    ticket fails closed instead of crashing or silently passing.

    ``flaky_rerun=False`` runs the check exactly once with no
    automatic rerun; the appeal channel's machine review uses it
    to observe raw run-to-run consistency itself.
    """
    if criterion.check_type is None:
        if criterion.contains is None:
            return _unverifiable("no machine check defined; needs LLM or human review")
        if criterion.contains in output:
            return _pass(f"output contains {criterion.contains!r}")
        return _fail(f"output does not contain {criterion.contains!r}")
    handler = _DISPATCH.get(criterion.check_type) if isinstance(criterion.check_type, str) else None
    if handler is None:
        return _unverifiable(
            f"unknown check type {criterion.check_type!r}; supported: {sorted(CHECK_TYPES)}"
        )
    params = dict(criterion.params or {})
    try:
        _reject_unknown_keys(params, _ALLOWED_PARAMS[criterion.check_type], criterion.check_type)
        result = handler(params, workspace_root)
        if (
            flaky_rerun
            and criterion.check_type in _COMMAND_CHECK_TYPES
            and result.status is CheckStatus.FAIL
        ):
            # Flaky semantics: rerun once. Consistent failure is a
            # true FAIL; anything else means the check itself is
            # unstable, so the criterion is quarantined out of the
            # verdict (neither pass nor fail) and the ticket is
            # judged on its remaining criteria.
            rerun = handler(params, workspace_root)
            if rerun.status is CheckStatus.FAIL:
                return CheckResult(
                    CheckStatus.FAIL,
                    f"{result.evidence} [rerun also failed: {rerun.evidence}]",
                    reruns=1,
                )
            return CheckResult(
                CheckStatus.QUARANTINED,
                f"flaky_suspected: first run failed ({result.evidence}), "
                f"rerun gave {rerun.status.value} ({rerun.evidence}); "
                "criterion quarantined, judged on remaining criteria",
                reruns=1,
            )
        return result
    except _ParamError as exc:
        return _unverifiable(str(exc))
    except OSError as exc:
        return _unverifiable(f"cannot read workspace input: {exc}")


# ---------------------------------------------------------------------------
# JSON Schema subset. _validate_schema rejects anything outside the
# subset up front (so unsupported keywords fail closed instead of
# being ignored); _schema_errors then assumes a valid subset schema.
# ---------------------------------------------------------------------------

_SCHEMA_KEYWORDS = frozenset(
    {
        "type",
        "enum",
        "const",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "minItems",
        "maxItems",
        "minProperties",
        "maxProperties",
        "minLength",
        "maxLength",
        "pattern",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "allOf",
        "anyOf",
        "oneOf",
        "not",
    }
)
_SCHEMA_TYPES = frozenset({"string", "integer", "number", "boolean", "object", "array", "null"})


def _validate_schema(schema: Any, where: str) -> str | None:
    """Return a problem description, or None if the schema is in-subset."""
    if not isinstance(schema, dict):
        return f"{where}: schema must be an object"
    unknown = set(schema) - _SCHEMA_KEYWORDS
    if unknown:
        return f"{where}: unsupported keyword(s) {sorted(unknown)}"
    type_ = schema.get("type")
    if type_ is not None and (not isinstance(type_, str) or type_ not in _SCHEMA_TYPES):
        return f"{where}: unsupported type {type_!r} (single type name only)"
    if "enum" in schema and (not isinstance(schema["enum"], list) or not schema["enum"]):
        return f"{where}: 'enum' must be a non-empty list"
    if "required" in schema and (
        not isinstance(schema["required"], list)
        or not all(isinstance(r, str) for r in schema["required"])
    ):
        return f"{where}: 'required' must be a list of strings"
    if "additionalProperties" in schema and not isinstance(schema["additionalProperties"], bool):
        return f"{where}: 'additionalProperties' supports boolean only"
    for key in ("minItems", "maxItems", "minProperties", "maxProperties", "minLength", "maxLength"):
        if key in schema and (
            not isinstance(schema[key], int) or isinstance(schema[key], bool) or schema[key] < 0
        ):
            return f"{where}: {key!r} must be a non-negative integer"
    for key in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"):
        if key in schema and not _is_number(schema[key]):
            return f"{where}: {key!r} must be a number"
    if "multipleOf" in schema and (
        not _is_number(schema["multipleOf"]) or schema["multipleOf"] <= 0
    ):
        return f"{where}: 'multipleOf' must be a positive number"
    if "pattern" in schema:
        if not isinstance(schema["pattern"], str):
            return f"{where}: 'pattern' must be a string"
        try:
            re.compile(schema["pattern"])
        except re.error as exc:
            return f"{where}: invalid pattern: {exc}"
    properties = schema.get("properties", {})
    if not isinstance(properties, dict):
        return f"{where}: 'properties' must be an object"
    for name, subschema in properties.items():
        problem = _validate_schema(subschema, f"{where}.properties.{name}")
        if problem:
            return problem
    if "items" in schema:
        problem = _validate_schema(schema["items"], f"{where}.items")
        if problem:
            return problem
    for key in ("allOf", "anyOf", "oneOf"):
        if key in schema:
            if not isinstance(schema[key], list) or not schema[key]:
                return f"{where}: {key!r} must be a non-empty list of schemas"
            for i, subschema in enumerate(schema[key]):
                problem = _validate_schema(subschema, f"{where}.{key}[{i}]")
                if problem:
                    return problem
    if "not" in schema:
        return _validate_schema(schema["not"], f"{where}.not")
    return None


def _type_matches(value: Any, type_: str) -> bool:
    return {
        "string": isinstance(value, str),
        "integer": isinstance(value, int) and not isinstance(value, bool),
        "number": _is_number(value),
        "boolean": isinstance(value, bool),
        "object": isinstance(value, dict),
        "array": isinstance(value, list),
        "null": value is None,
    }[type_]


def _json_equal(left: Any, right: Any) -> bool:
    """JSON-value equality for ``const``/``enum``.

    Python's ``==`` conflates booleans with numbers (``True == 1``),
    which JSON does not: ``true`` must not satisfy ``{"const": 1}``
    nor ``false`` satisfy ``{"const": 0}``. Int/float pairs stay
    equal (``1 == 1.0``), matching JSON Schema numeric equality.
    Containers compare element-wise under the same rule.
    """
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left == right
    if _is_number(left) and _is_number(right):
        return left == right
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, dict) and isinstance(right, dict):
        return set(left) == set(right) and all(_json_equal(left[k], right[k]) for k in left)
    if type(left) is not type(right):
        return False
    return left == right


def _schema_errors(value: Any, schema: dict[str, Any], where: str) -> list[str]:
    errors: list[str] = []
    if "const" in schema and not _json_equal(value, schema["const"]):
        errors.append(f"{where}: {value!r} != const {schema['const']!r}")
    if "enum" in schema and not any(_json_equal(value, option) for option in schema["enum"]):
        errors.append(f"{where}: {value!r} not in enum {schema['enum']!r}")
    type_ = schema.get("type")
    if type_ is not None and not _type_matches(value, type_):
        errors.append(f"{where}: expected type {type_}, got {type(value).__name__}")
        return errors  # further keywords would only add noise
    if _is_number(value):
        for key, test in (
            ("minimum", value >= schema.get("minimum", value)),
            ("maximum", value <= schema.get("maximum", value)),
            ("exclusiveMinimum", value > schema.get("exclusiveMinimum", value - 1)),
            ("exclusiveMaximum", value < schema.get("exclusiveMaximum", value + 1)),
        ):
            if key in schema and not test:
                errors.append(f"{where}: {value} violates {key} {schema[key]}")
        if "multipleOf" in schema:
            quotient = value / schema["multipleOf"]
            if not math.isclose(quotient, round(quotient), rel_tol=1e-9):
                errors.append(f"{where}: {value} not a multiple of {schema['multipleOf']}")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{where}: shorter than minLength {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{where}: longer than maxLength {schema['maxLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errors.append(f"{where}: {value!r} does not match pattern {schema['pattern']!r}")
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{where}: fewer than minItems {schema['minItems']}")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(f"{where}: more than maxItems {schema['maxItems']}")
        if "items" in schema:
            for i, item in enumerate(value):
                errors.extend(_schema_errors(item, schema["items"], f"{where}[{i}]"))
    if isinstance(value, dict):
        if "minProperties" in schema and len(value) < schema["minProperties"]:
            errors.append(f"{where}: fewer than minProperties {schema['minProperties']}")
        if "maxProperties" in schema and len(value) > schema["maxProperties"]:
            errors.append(f"{where}: more than maxProperties {schema['maxProperties']}")
        for name in schema.get("required", []):
            if name not in value:
                errors.append(f"{where}: missing required property {name!r}")
        properties = schema.get("properties", {})
        for name, subschema in properties.items():
            if name in value:
                errors.extend(_schema_errors(value[name], subschema, f"{where}.{name}"))
        if schema.get("additionalProperties") is False:
            extra = sorted(set(value) - set(properties))
            if extra:
                errors.append(f"{where}: additional properties not allowed: {extra}")
    for i, subschema in enumerate(schema.get("allOf", [])):
        errors.extend(_schema_errors(value, subschema, f"{where} (allOf[{i}])"))
    if "anyOf" in schema and all(_schema_errors(value, sub, where) for sub in schema["anyOf"]):
        errors.append(f"{where}: matches none of anyOf")
    if "oneOf" in schema:
        matches = sum(1 for sub in schema["oneOf"] if not _schema_errors(value, sub, where))
        if matches != 1:
            errors.append(f"{where}: matches {matches} of oneOf, expected exactly 1")
    if "not" in schema and not _schema_errors(value, schema["not"], where):
        errors.append(f"{where}: matches the 'not' schema")
    return errors
