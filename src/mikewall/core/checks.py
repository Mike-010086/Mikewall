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

- ``exact_answer``  params: ``expected`` (a finite number or a
  non-empty string), optional ``tolerance`` (numeric expected
  only, default 0). The worker's whole final output — after
  stripping whitespace, one optional ``答案:`` / ``answer:`` label,
  and one trailing ``。``/``.`` — must be exactly that answer.
  A numeric expected value requires the output to be a single
  numeric literal equal within tolerance, so negation ("not 411
  but 412"), extra numbers, and substring accidents ("4110") all
  fail instead of passing. This is the reliable form for a known
  final answer; the legacy ``contains`` substring check is not
  (see below).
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
fails is rerun once. A consistent second failure is a true
``FAIL``. Inconsistent results (fail then pass, or fail then
unverifiable) mark the check ``flaky_suspected`` and return
``QUARANTINED``: the criterion is isolated out of the verdict --
counted as neither pass nor fail. Quarantine is not a pass, and
what it does to release depends on criticality (see
:class:`mikewall.core.verifier.VerificationReport`): a
quarantined *critical* criterion (the default, public or hidden)
blocks release — the ticket is rejected for rework and the
criterion has to come back with a deterministic ``PASS`` before
the ticket can be done, so a worker who can toggle a command
check (state file, timing, randomness) cannot manufacture its
own quarantine and walk past the checklist. Only an explicitly
non-critical quarantined criterion may close as
``CONDITIONAL_PASS``, never ``DONE`` and never reported as all
criteria passed. If every criterion is quarantined there is no
evidence left and the ticket is not released at all. The rerun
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
it runs under ``python -I`` (isolated mode: the workspace root
is not on ``sys.path``, ``PYTHON*`` environment is ignored, so a
planted ``pytest.py``/``pytest/`` in the root cannot shadow the
real pytest; such shadow modules on the path to the tests are
also refused outright), ancestor ``conftest.py`` files are cut
off (``--confcutdir``; a root ``conftest.py`` that would load
for root-level tests is refused), ``addopts``/``pythonpath``
ini settings and ``PYTEST_ADDOPTS`` are neutralized, plugin
autoload is disabled, and the test path is passed with a
``./`` prefix so a dash-named path cannot be parsed as a pytest
option (``--collect-only`` and friends; pytest does not honour
a bare ``--`` separator here) — because a worker who can
write the workspace root could otherwise fake a pass without
touching the tests. The price of isolation: the workspace root
is not importable, so tests must import installed packages or
packages inside the test tree. What isolation cannot fix: a test
path (or a ``conftest.py`` inside it) that the worker can rewrite
is gameable. Put the tests that matter outside the worker's
writable tree.

The legacy ``contains`` criterion is a plain substring test and
is executed as such. Its limits are structural, not fixable by
wording: negation passes ("not 411 but 412" contains "411"),
substrings pass ("4110" and "x411y" contain "411"), and quoting
the expected value in an explanation passes whether or not it is
the answer. Use ``contains`` only when presence of a substring
anywhere really is the acceptance condition; for a known final
answer use ``exact_answer``, for a number in a deliverable file
use ``numeric_assert``. A criterion with no machine check at all
is ``UNVERIFIABLE``.
Unknown ``params`` keys are likewise ``UNVERIFIABLE`` for every check
type (each type defines its allowed key set): a misspelled or
foreign-dialect param must never be silently ignored, because the
check that then runs is weaker than the checklist author wrote.
Vacuous checks fail closed the same way: an empty ``contains``,
non-finite numeric bounds/tolerances/aggregates (``nan``/``inf``
make ``ne``/``approx`` comparisons trivially true), an empty JSON
schema, ``csv_assert`` with no effective assertion (e.g.
``min_rows=0`` alone), ``file_exists`` on the workspace root, and a
no-op ``command_exit`` (``true`` expecting 0, ``false`` expecting
1) are ``UNVERIFIABLE`` rather than passing anything. A
``numeric_assert`` literal ``value`` is the stated exception: it
compares an operator-supplied constant, not worker output, so it
is an operator attestation (and the wrong-oracle appeal fixture),
not evidence about the work — prefer ``path`` for acceptance.
Non-command checks are bounded too: JSON/CSV inputs
have a size cap, ``file_hash`` streams in chunks under a larger
cap, schema nesting depth is capped, and ``pattern`` matching
runs in a subprocess under a deadline so a worker-supplied
string cannot hang the verifier with catastrophic backtracking
(ReDoS) against an operator-supplied pattern.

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
workspace. A regular file with ``st_nlink > 1`` is refused the
same way (``UNVERIFIABLE``), matching staging: its content may be
a file outside the workspace hardlinked in under a harmless name,
which resolution alone cannot see. The price is that a file
legitimately hardlinked within the workspace is also refused.
It does not confine the worker process itself, which in
the default local tier runs with the user's own permissions.
"""

from __future__ import annotations

import csv
import hashlib
import io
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
        "exact_answer",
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
# Bounds for non-command checks, whose input files are worker
# output: parsed-in-memory inputs (JSON/CSV) cap at 10MB,
# file_hash streams in chunks under a 100MB cap. Beyond the cap
# the check is UNVERIFIABLE (fail closed), never an OOM.
_MAX_PARSED_FILE_BYTES = 10_000_000
_MAX_HASH_FILE_BYTES = 100_000_000
_HASH_CHUNK_BYTES = 1_000_000
# Schema nesting / pattern bounds: depth caps keep recursive
# validation off the C stack, and pattern matching runs in a
# subprocess (see _pattern_search) under these deadlines.
_MAX_SCHEMA_DEPTH = 100
_MAX_PATTERN_CHARS = 1000
_MAX_PATTERN_VALUE_CHARS = 100_000
_PATTERN_TIMEOUT_SECONDS = 2.0
_SCHEMA_EVAL_TIMEOUT_SECONDS = 10.0
_MAX_SCHEMA_ERRORS = 20

_NUMERIC_OPS = frozenset({"eq", "ne", "lt", "le", "gt", "ge", "approx", "between"})
_AGGREGATES = frozenset({"min", "max", "mean", "sum", "count"})

#: Allowed ``params`` keys per check type. Anything else makes the
#: check UNVERIFIABLE (fail closed) instead of being ignored.
_ALLOWED_PARAMS: dict[str, frozenset[str]] = {
    "exact_answer": frozenset({"expected", "tolerance"}),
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
    fail. It is not a fourth way to pass: a quarantined critical
    criterion blocks release, an explicitly non-critical one can
    only close as ``CONDITIONAL_PASS``, and a ticket whose
    criteria are all quarantined has no evidence and must not be
    released at all.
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
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        raise _ParamError("param 'path' must be a non-empty string without NUL bytes")
    root_resolved = root.resolve()
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root_resolved / candidate
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root_resolved):
        raise _ParamError(f"path {raw!r} escapes the workspace root")
    # Hardlink escape: resolution sees an in-workspace path, but a
    # file with st_nlink > 1 may be content from outside the
    # workspace linked in under a harmless name (the same reason
    # staging refuses hardlinks). Directories normally have
    # st_nlink > 1, so only regular files are refused.
    try:
        info = resolved.stat()
    except OSError:
        info = None  # missing path: each check reports it its own way
    if info is not None and resolved.is_file() and info.st_nlink > 1:
        raise _ParamError(
            f"path {raw!r} is a hardlinked file (st_nlink={info.st_nlink}); "
            "refusing to check content that may be linked in from "
            "outside the workspace"
        )
    return resolved


def _is_number(value: Any) -> bool:
    # bool is a subclass of int; True is not the number 1 here.
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_finite_number(value: Any) -> bool:
    """A real number that is not nan/inf (ints are always finite)."""
    return _is_number(value) and (isinstance(value, int) or math.isfinite(value))


def _compare(op: str, actual: float, expected: Any, tolerance: Any) -> bool:
    """Apply a numeric comparison; raises _ParamError on bad params.

    Non-finite expected/tolerance/bounds are refused: ``x != nan``
    and ``abs(x - y) <= inf`` are trivially true, so accepting
    them would let a checklist typo (or a worker-planted ``nan``
    aggregate) pass anything.
    """
    if not isinstance(op, str) or op not in _NUMERIC_OPS:
        raise _ParamError(f"unknown numeric op {op!r}")
    if not math.isfinite(actual):
        raise _ParamError(f"actual value {actual!r} is not finite")
    if op == "between":
        if (
            not isinstance(expected, (list, tuple))
            or len(expected) != 2
            or not all(_is_finite_number(v) for v in expected)
        ):
            raise _ParamError("'between' expects expected=[low, high] finite numbers")
        low, high = expected
        if low > high:
            raise _ParamError("'between' low must not exceed high")
        return low <= actual <= high
    if not _is_finite_number(expected):
        raise _ParamError(f"expected must be a finite number, got {expected!r}")
    if op == "approx":
        if not _is_finite_number(tolerance) or tolerance < 0:
            raise _ParamError("tolerance must be a non-negative finite number")
        try:
            return abs(actual - expected) <= tolerance
        except OverflowError as exc:
            raise _ParamError("approx comparison overflows") from exc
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


_EXACT_LABEL_RE = re.compile(
    r"^(?:最终答案|答案|final answer|answer)\s*[:：]\s*", re.IGNORECASE
)
# ASCII digits only: full-width/unicode digits are not the exact
# answer as written, and float() would otherwise accept them.
_NUMERIC_LITERAL_RE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def _check_exact_answer(
    params: dict[str, Any], root: Path, output: str = ""
) -> CheckResult:
    """Whole-output exact answer; negation/substrings cannot pass.

    Normalization is deliberately minimal and stated: strip
    surrounding whitespace, one optional answer label, and one
    trailing sentence period. Everything else must match exactly
    (string expected) or be a single numeric literal within
    tolerance (numeric expected). An output that is not in that
    shape is an honest ``FAIL`` — the check ran — while a
    malformed expectation is ``UNVERIFIABLE`` via ``_ParamError``.
    """
    expected = _require(params, "expected")
    tolerance = params.get("tolerance", 0)
    if not isinstance(output, str):
        return _unverifiable("worker output is not text; cannot check exact_answer")
    text = output.strip()
    text = _EXACT_LABEL_RE.sub("", text, count=1).strip()
    if text.endswith(("。", ".")) and not _NUMERIC_LITERAL_RE.fullmatch(text):
        # One trailing sentence period is punctuation, not part of
        # the answer ("411。" / "done."). A bare numeric literal
        # ending in "." ("411.") is left to the numeric parser.
        # Only one: "411.." must not strip down to the literal
        # "411." and pass.
        stripped = text[:-1].strip()
        text = stripped if not stripped.endswith(("。", ".")) else text
    shown = text if len(text) <= 120 else text[:117] + "..."
    if _is_number(expected):
        if not _is_finite_number(expected):
            raise _ParamError(f"expected must be a finite number, got {expected!r}")
        if not _is_finite_number(tolerance) or tolerance < 0:
            raise _ParamError("tolerance must be a non-negative finite number")
        if not _NUMERIC_LITERAL_RE.fullmatch(text):
            return _fail(
                f"output {shown!r} is not a single exact numeric answer; "
                f"expected {expected!r}"
            )
        actual = float(text)
        if not math.isfinite(actual):
            return _fail(f"output {shown!r} is not a finite number")
        try:
            matched = abs(actual - float(expected)) <= float(tolerance)
        except OverflowError:
            matched = False
        if matched:
            return _pass(f"exact answer {actual:g} equals expected {expected!r}")
        return _fail(f"exact answer {actual:g} does not equal expected {expected!r}")
    if isinstance(expected, str):
        if not expected.strip():
            raise _ParamError("expected string must not be empty")
        if "tolerance" in params:
            raise _ParamError("tolerance only applies to a numeric expected value")
        expected_text = expected.strip()
        if expected_text.endswith(("。", ".")):
            expected_text = expected_text[:-1].strip()
        if text == expected_text:
            return _pass(f"exact answer matches {expected!r}")
        return _fail(f"output {shown!r} is not exactly {expected!r}")
    raise _ParamError(
        f"expected must be a finite number or a non-empty string, got {expected!r}"
    )


def _check_file_exists(params: dict[str, Any], root: Path) -> CheckResult:
    path = _resolve_path(params, root)
    kind = params.get("kind", "any")
    if kind not in ("file", "dir", "any"):
        raise _ParamError(f"kind must be 'file', 'dir' or 'any', got {kind!r}")
    rel = path.relative_to(root.resolve())
    if rel == Path("."):
        # The workspace root always exists; asserting it checks
        # nothing and must not vacuously pass.
        raise _ParamError("file_exists on the workspace root itself is vacuous")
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
    if path.stat().st_size > _MAX_HASH_FILE_BYTES:
        return _unverifiable(
            f"{rel} exceeds the {_MAX_HASH_FILE_BYTES}-byte file_hash cap; cannot hash"
        )
    # Stream in chunks: the file is worker output and must not be
    # read into memory whole. The byte count is re-checked while
    # streaming in case the file grows after the stat.
    hasher = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        while chunk := handle.read(_HASH_CHUNK_BYTES):
            total += len(chunk)
            if total > _MAX_HASH_FILE_BYTES:
                return _unverifiable(
                    f"{rel} exceeds the {_MAX_HASH_FILE_BYTES}-byte file_hash cap; cannot hash"
                )
            hasher.update(chunk)
    digest = hasher.hexdigest()
    if digest == expected.lower():
        return _pass(f"{rel} sha256 matches {digest}")
    return _fail(f"{rel} sha256 is {digest}, expected {expected.lower()}")


def _reject_json_constant(name: str) -> Any:
    # Python's json accepts the non-standard NaN/Infinity tokens;
    # a worker file using them must not smuggle non-finite values
    # past numeric/schema checks.
    raise ValueError(f"non-finite JSON constant {name} is not allowed")


def _parse_finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):  # e.g. 1e999 overflows to inf
        raise ValueError(f"non-finite JSON number {text} is not allowed")
    return value


def _load_json(path: Path, rel: Path) -> Any:
    """Parse a JSON file; missing/unparseable raises _ParamError.

    Bounded: files over the parsed-input cap are refused before
    reading, and the read itself is capped in case the file grows
    after the stat. Non-finite numbers (``NaN``/``Infinity``
    tokens, ``1e999``) are refused, as are integers past the
    interpreter's digit limit and nesting past the recursion
    limit — all as _ParamError, never as escaping exceptions.
    """
    if not path.is_file():
        raise _ParamError(f"{rel} is missing or not a file")
    if path.stat().st_size > _MAX_PARSED_FILE_BYTES:
        raise _ParamError(f"{rel} exceeds the {_MAX_PARSED_FILE_BYTES}-byte JSON input cap")
    with path.open("rb") as handle:
        raw = handle.read(_MAX_PARSED_FILE_BYTES + 1)
    if len(raw) > _MAX_PARSED_FILE_BYTES:
        raise _ParamError(f"{rel} exceeds the {_MAX_PARSED_FILE_BYTES}-byte JSON input cap")
    try:
        data = json.loads(
            raw.decode("utf-8"),
            parse_constant=_reject_json_constant,
            parse_float=_parse_finite_float,
        )
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise _ParamError(f"{rel} is not valid JSON: {exc}") from exc
    # The C scanner tolerates nesting far past what recursive
    # schema evaluation should walk; cap depth (the check at
    # entry bounds recursion to the cap, however deep data is).
    def check_depth(node: Any, depth: int) -> None:
        if depth > _MAX_SCHEMA_DEPTH:
            raise _ParamError(f"{rel} nesting exceeds {_MAX_SCHEMA_DEPTH} levels")
        if isinstance(node, list):
            for item in node:
                check_depth(item, depth + 1)
        elif isinstance(node, dict):
            for item in node.values():
                check_depth(item, depth + 1)

    check_depth(data, 0)
    return data


def _check_json_schema(params: dict[str, Any], root: Path) -> CheckResult:
    path = _resolve_path(params, root)
    schema = _require(params, "schema")
    rel = path.relative_to(root.resolve())
    data = _load_json(path, rel)
    problem = _validate_schema(schema, "$schema")
    if problem is not None:
        return _unverifiable(f"unsupported or invalid schema: {problem}")
    evaluation = _SchemaEval(
        root=root.resolve(),
        deadline=time.monotonic() + _SCHEMA_EVAL_TIMEOUT_SECONDS,
    )
    errors = _schema_errors(data, schema, "$", evaluation)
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
        if not isinstance(pointer, str) or len(pointer) > 1000:
            raise _ParamError("param 'pointer' must be a dotted string of at most 1000 chars")
        source = f"{rel}" + (f" at {pointer}" if pointer else "")
        for part in pointer.split(".") if pointer else []:
            if isinstance(actual, dict) and part in actual:
                actual = actual[part]
            elif (
                isinstance(actual, list)
                and part.isdigit()
                and len(part) <= 18
                and int(part) < len(actual)
            ):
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
    # No effective assertion = nothing is actually checked; that
    # must not vacuously pass any readable CSV. min_rows=0 alone
    # is vacuous (every CSV has at least zero data rows).
    min_rows = params.get("min_rows")
    if not (
        "columns" in params
        or params.get("required_columns")
        or (isinstance(min_rows, int) and not isinstance(min_rows, bool) and min_rows > 0)
        or "max_rows" in params
        or params.get("aggregates")
    ):
        raise _ParamError(
            "csv_assert needs at least one effective assertion param "
            "(columns, required_columns, min_rows > 0, max_rows, aggregates)"
        )
    path = _resolve_path(params, root)
    rel = path.relative_to(root.resolve())
    if not path.is_file():
        return _unverifiable(f"{rel} is missing or not a file")
    if path.stat().st_size > _MAX_PARSED_FILE_BYTES:
        return _unverifiable(f"{rel} exceeds the {_MAX_PARSED_FILE_BYTES}-byte CSV input cap")
    try:
        with path.open("rb") as handle:
            raw = handle.read(_MAX_PARSED_FILE_BYTES + 1)
        if len(raw) > _MAX_PARSED_FILE_BYTES:
            return _unverifiable(
                f"{rel} exceeds the {_MAX_PARSED_FILE_BYTES}-byte CSV input cap"
            )
        rows = list(csv.reader(io.StringIO(raw.decode("utf-8"), newline="")))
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
                    number = float(cell)
                except ValueError:
                    problems.append(f"column {column!r} has non-numeric cell {cell!r}")
                    bad = True
                    break
                if not math.isfinite(number):
                    # nan/inf cells (worker-written) would make ne/gt
                    # aggregates trivially true; refuse them.
                    problems.append(f"column {column!r} has non-finite cell {cell!r}")
                    bad = True
                    break
                numbers.append(number)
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
            if not math.isfinite(actual):
                problems.append(f"{agg}({column}) = {actual} is not finite")
                continue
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
    input_bytes: bytes | None = None,
) -> tuple[int | None, str, str, bool]:
    """Run argv without a shell; return (exit, stdout, stderr, timed_out).

    Raises OSError when the command cannot start at all, and
    _OutputLimitError when it floods past the output cap. Stdin is
    closed unless ``input_bytes`` is given (written via a temp
    file, so no pipe deadlock). Output goes to temp files (polled
    for size) instead of pipes buffered in memory; the cap is
    re-checked after exit so a fast flood that finishes inside
    one poll interval is still caught. The deadline is likewise
    judged retrospectively after exit: a command that finishes
    past its timeout inside one poll interval is still a timeout,
    not a pass. On timeout or output flood
    the whole process group is killed; a child that detached into
    its own session can still outlive the kill — not a sandbox.
    """
    with (
        tempfile.TemporaryFile() as out_file,
        tempfile.TemporaryFile() as err_file,
        tempfile.TemporaryFile() as in_file,
    ):
        if input_bytes is not None:
            in_file.write(input_bytes)
            in_file.seek(0)
        started = time.monotonic()
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=in_file if input_bytes is not None else subprocess.DEVNULL,
            stdout=out_file,
            stderr=err_file,
            env=env,
            start_new_session=True,
        )
        deadline = started + timeout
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
        if not flooded and (
            os.fstat(out_file.fileno()).st_size > _MAX_OUTPUT_BYTES
            or os.fstat(err_file.fileno()).st_size > _MAX_OUTPUT_BYTES
        ):
            flooded = True
        if not timed_out and time.monotonic() > deadline:
            # Retrospective deadline: the process exited on its own
            # but after the timeout (inside one poll interval, so
            # the wait loop never saw the deadline pass). That is
            # still a timeout, judged UNVERIFIABLE by the caller.
            timed_out = True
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
        or not all(isinstance(part, str) and part and "\x00" not in part for part in command)
    ):
        raise _ParamError(
            "param 'command' must be a non-empty argv list of strings without NUL bytes"
        )
    expected_exit = params.get("expected_exit", 0)
    if not isinstance(expected_exit, int) or isinstance(expected_exit, bool):
        raise _ParamError("param 'expected_exit' must be an integer")
    # No-op commands with their fixed exit code expected check
    # nothing about the work and must not vacuously pass. (The
    # mismatched form, e.g. ``true`` expecting 1, still runs and
    # honestly fails.)
    fixed_exit = {"true": 0, "false": 1}.get(Path(command[0]).name)
    if fixed_exit is not None and expected_exit == fixed_exit:
        raise _ParamError(
            f"command {command!r} is a no-op that always exits "
            f"{fixed_exit}; as an acceptance check it is vacuous"
        )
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
    # ``-I`` (isolated mode) keeps the workspace root off sys.path
    # and ignores PYTHON* env, so a planted pytest.py/pytest
    # package in the root cannot shadow the real pytest; shadow
    # modules anywhere on the path to the tests are refused
    # outright anyway, because pytest's prepend import mode puts
    # the test basedir on sys.path. Ancestor conftest.py files
    # are cut off at the test path, and a root conftest.py that
    # would load for root-level tests is refused. Ini
    # addopts/pythonpath are overridden empty, plugin autoload
    # and PYTEST_ADDOPTS are disabled, and the test path carries
    # a ``./`` prefix so a dash-named path (``--collect-only``)
    # is a path, never an option. A conftest.py *inside* the
    # test path still
    # loads — that path must not be worker-writable.
    test_dir = path if path.is_dir() else path.parent
    chain = [root_resolved]
    cursor = root_resolved
    for part in test_dir.relative_to(root_resolved).parts:
        cursor = cursor / part
        chain.append(cursor)
    for directory in chain:
        if (directory / "pytest.py").exists() or (directory / "pytest").is_dir():
            where = directory.relative_to(root_resolved)
            return _unverifiable(
                f"refusing to run pytest: shadow pytest module planted at {where}; "
                "remove pytest.py/pytest from the workspace"
            )
    confcutdir = rel if path.is_dir() else rel.parent
    if confcutdir == Path(".") and (root_resolved / "conftest.py").exists():
        return _unverifiable(
            "refusing to run pytest: conftest.py in the workspace root would "
            "load for root-level tests; move tests into a subdirectory or "
            "remove the root conftest.py"
        )
    argv = [
        sys.executable,
        "-I",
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
        f"./{rel}",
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
    "exact_answer": _check_exact_answer,
    "file_exists": _check_file_exists,
    "file_hash": _check_file_hash,
    "json_schema": _check_json_schema,
    "numeric_assert": _check_numeric_assert,
    "csv_assert": _check_csv_assert,
    "command_exit": _check_command_exit,
    "pytest_run": _check_pytest_run,
}


def _spec_path_problem(params: dict[str, Any]) -> str | None:
    raw = params.get("path")
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        return "param 'path' must be a non-empty string without NUL bytes"
    parts = Path(raw).parts
    if not Path(raw).is_absolute() and ".." in parts:
        # A relative path climbing out escapes every workspace
        # root; that is a malformed spec, known before dispatch.
        # (Absolute paths and symlink escapes depend on the root
        # and are still refused at verify time.)
        return f"path {raw!r} escapes the workspace root"
    return None


def validate_criterion_spec(criterion: AcceptanceCriterion) -> str | None:
    """Pre-dispatch validation of a criterion's machine-check spec.

    Returns a problem description, or ``None`` when the spec is
    well-formed. This checks everything knowable before any work
    runs — known check type, allowed/required params, param
    types and ranges, vacuous specs, JSON-serializable params —
    so an illegal structured spec is refused at dispatch instead
    of burning a worker run and surfacing as ``UNVERIFIABLE``
    afterwards. It does *not* check workspace state: a missing
    file, a wrong hash, or a failing command are verdicts, not
    spec errors, and remain for verification. A criterion with
    no machine check is well-formed here (an LLM/human verifier
    may judge it; the rule-based verifier fails closed on it).
    Standalone verification keeps its fail-closed behaviour for
    specs that bypass dispatch validation.
    """
    try:
        return _validate_criterion_spec(criterion)
    except Exception as exc:  # malformed beyond the checks below
        return f"malformed criterion spec: {type(exc).__name__}: {exc}"


def _validate_criterion_spec(criterion: AcceptanceCriterion) -> str | None:
    if not isinstance(getattr(criterion, "description", None), str) or (
        not criterion.description.strip()
    ):
        return "criterion description must be a non-empty string"
    if not isinstance(getattr(criterion, "critical", None), bool):
        return "criterion critical must be a bool"
    contains = getattr(criterion, "contains", None)
    check_type = getattr(criterion, "check_type", None)
    if contains is not None and check_type is not None:
        return "criterion must use either 'contains' or 'check_type', not both"
    if check_type is None:
        if contains is not None and (not isinstance(contains, str) or contains == ""):
            return "contains must be a non-empty string"
        return None
    if not isinstance(check_type, str) or check_type not in CHECK_TYPES:
        return f"unknown check type {check_type!r}; supported: {sorted(CHECK_TYPES)}"
    raw_params = getattr(criterion, "params", None)
    if raw_params is not None and not isinstance(raw_params, dict):
        # AcceptanceCriterion deep-copies params to a dict; a
        # mutated non-dict mapping is a malformed spec.
        try:
            raw_params = dict(raw_params)  # type: ignore[arg-type]
        except Exception:
            return "criterion params must be a mapping"
    params: dict[str, Any] = dict(raw_params or {})
    try:
        _reject_unknown_keys(params, _ALLOWED_PARAMS[check_type], check_type)
    except _ParamError as exc:
        return str(exc)
    try:
        json.dumps(params, allow_nan=False)
    except (TypeError, ValueError) as exc:
        return f"criterion params must be JSON-serializable finite data: {exc}"

    if check_type == "exact_answer":
        if "expected" not in params:
            return "missing required param 'expected'"
        expected = params["expected"]
        if _is_number(expected):
            if not _is_finite_number(expected):
                return f"expected must be a finite number, got {expected!r}"
            tolerance = params.get("tolerance", 0)
            if not _is_finite_number(tolerance) or tolerance < 0:
                return "tolerance must be a non-negative finite number"
        elif isinstance(expected, str):
            if not expected.strip():
                return "expected string must not be empty"
            if "tolerance" in params:
                return "tolerance only applies to a numeric expected value"
        else:
            return (
                "expected must be a finite number or a non-empty string, "
                f"got {expected!r}"
            )
        return None

    if check_type in ("file_exists", "file_hash", "json_schema", "csv_assert", "pytest_run"):
        problem = _spec_path_problem(params)
        if problem:
            return problem
    if check_type == "file_exists":
        if params.get("kind", "any") not in ("file", "dir", "any"):
            return f"kind must be 'file', 'dir' or 'any', got {params.get('kind')!r}"
        if Path(str(params["path"])).parts in ((), (".",)):
            return "file_exists on the workspace root itself is vacuous"
    elif check_type == "file_hash":
        expected = params.get("sha256")
        if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", expected):
            return "param 'sha256' must be a 64-character hex digest"
    elif check_type == "json_schema":
        if "schema" not in params:
            return "missing required param 'schema'"
        problem = _validate_schema(params["schema"], "$schema")
        if problem is not None:
            return f"unsupported or invalid schema: {problem}"
    elif check_type == "numeric_assert":
        if "op" not in params or "expected" not in params:
            return "numeric_assert needs 'op' and 'expected'"
        if "value" in params and "path" in params:
            return "give either 'value' or 'path', not both"
        if "value" not in params and "path" not in params:
            return "numeric_assert needs 'value' or 'path'"
        if "path" in params:
            problem = _spec_path_problem(params)
            if problem:
                return problem
            pointer = params.get("pointer", "")
            if not isinstance(pointer, str) or len(pointer) > 1000:
                return "param 'pointer' must be a dotted string of at most 1000 chars"
        elif not _is_finite_number(params["value"]):
            return f"value must be a finite number, got {params['value']!r}"
        try:
            _compare(params["op"], 0.0, params["expected"], params.get("tolerance", 0))
        except _ParamError as exc:
            return str(exc)
    elif check_type == "csv_assert":
        min_rows = params.get("min_rows")
        if not (
            "columns" in params
            or params.get("required_columns")
            or (isinstance(min_rows, int) and not isinstance(min_rows, bool) and min_rows > 0)
            or "max_rows" in params
            or params.get("aggregates")
        ):
            return (
                "csv_assert needs at least one effective assertion param "
                "(columns, required_columns, min_rows > 0, max_rows, aggregates)"
            )
        for key in ("columns", "required_columns"):
            value = params.get(key)
            if value is not None and (
                not isinstance(value, list)
                or not value
                or not all(isinstance(c, str) and c for c in value)
            ):
                return f"param {key!r} must be a non-empty list of strings"
        for key in ("min_rows", "max_rows"):
            value = params.get(key)
            if value is not None and (
                not isinstance(value, int) or isinstance(value, bool) or value < 0
            ):
                return f"param {key!r} must be a non-negative integer"
        aggregates = params.get("aggregates", [])
        if not isinstance(aggregates, list):
            return "param 'aggregates' must be a list"
        for spec in aggregates:
            if not isinstance(spec, dict):
                return "each aggregate must be an object"
            try:
                _reject_unknown_keys(spec, _AGGREGATE_KEYS, "csv_assert aggregate")
                column = _require(spec, "column")
                agg = _require(spec, "agg")
                op = _require(spec, "op")
                expected = _require(spec, "expected")
            except _ParamError as exc:
                return str(exc)
            if not isinstance(column, str) or not column:
                return "aggregate column must be a non-empty string"
            if not isinstance(agg, str) or agg not in _AGGREGATES:
                return f"unknown aggregate {agg!r}"
            try:
                _compare(op, 0.0, expected, spec.get("tolerance", 0))
            except _ParamError as exc:
                return str(exc)
    elif check_type == "command_exit":
        command = params.get("command")
        if (
            not isinstance(command, list)
            or not command
            or not all(
                isinstance(part, str) and part and "\x00" not in part for part in command
            )
        ):
            return (
                "param 'command' must be a non-empty argv list of strings "
                "without NUL bytes"
            )
        expected_exit = params.get("expected_exit", 0)
        if not isinstance(expected_exit, int) or isinstance(expected_exit, bool):
            return "param 'expected_exit' must be an integer"
        fixed_exit = {"true": 0, "false": 1}.get(Path(command[0]).name)
        if fixed_exit is not None and expected_exit == fixed_exit:
            return (
                f"command {command!r} is a no-op that always exits "
                f"{fixed_exit}; as an acceptance check it is vacuous"
            )
        try:
            _timeout_param(params, default=60)
        except _ParamError as exc:
            return str(exc)
    elif check_type == "pytest_run":
        try:
            _timeout_param(params, default=120)
        except _ParamError as exc:
            return str(exc)
    return None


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

    The never-raises contract is enforced by a final broad
    ``except Exception``: malformed criteria (non-string/empty
    ``contains``, NUL bytes in paths/argv, deeply nested params,
    non-finite numbers, oversized inputs, …) are all
    ``UNVERIFIABLE``, never an escaping ``TypeError``/
    ``ValueError``/``RecursionError`` that would crash the
    verifier and lose the verdicts already computed.
    ``KeyboardInterrupt``/``SystemExit`` still propagate.
    """
    try:
        return _run_check(criterion, workspace_root, output, flaky_rerun=flaky_rerun)
    except _ParamError as exc:
        return _unverifiable(str(exc))
    except OSError as exc:
        return _unverifiable(f"cannot read workspace input: {exc}")
    except Exception as exc:  # never-raises contract, see docstring
        return _unverifiable(
            f"check could not be executed: {type(exc).__name__}: {exc}"
        )


def _run_check(
    criterion: AcceptanceCriterion,
    workspace_root: Path,
    output: str,
    *,
    flaky_rerun: bool,
) -> CheckResult:
    if criterion.check_type is None:
        if criterion.contains is None:
            return _unverifiable("no machine check defined; needs LLM or human review")
        if not isinstance(criterion.contains, str) or criterion.contains == "":
            # Empty contains matches every output; non-string is a
            # malformed checklist. Both fail closed, never pass.
            return _unverifiable("contains must be a non-empty string")
        if not isinstance(output, str):
            return _unverifiable("worker output is not text; cannot check contains")
        if criterion.contains in output:
            return _pass(f"output contains {criterion.contains!r}")
        return _fail(f"output does not contain {criterion.contains!r}")
    handler = _DISPATCH.get(criterion.check_type) if isinstance(criterion.check_type, str) else None
    if handler is None:
        return _unverifiable(
            f"unknown check type {criterion.check_type!r}; supported: {sorted(CHECK_TYPES)}"
        )
    params = dict(criterion.params or {})
    _reject_unknown_keys(params, _ALLOWED_PARAMS[criterion.check_type], criterion.check_type)
    if criterion.check_type == "exact_answer":
        # The one structured check judged on the output text
        # itself rather than on workspace files.
        result = _check_exact_answer(params, workspace_root, output)
    else:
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
        # judged on its remaining criteria (a quarantined hidden
        # criterion still blocks release; see verifier).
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


def _contains_non_finite(value: Any, depth: int = 0) -> bool:
    """Iterative-ish scan of const/enum payloads for nan/inf/depth."""
    if depth > _MAX_SCHEMA_DEPTH:
        return True
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, list):
        return any(_contains_non_finite(v, depth + 1) for v in value)
    if isinstance(value, dict):
        return any(_contains_non_finite(v, depth + 1) for v in value.values())
    return False


def _validate_schema(schema: Any, where: str, depth: int = 0) -> str | None:
    """Return a problem description, or None if the schema is in-subset."""
    if depth > _MAX_SCHEMA_DEPTH:
        return f"{where}: schema nesting exceeds {_MAX_SCHEMA_DEPTH} levels"
    if not isinstance(schema, dict):
        return f"{where}: schema must be an object"
    if not schema:
        # {} accepts every value; as an acceptance check it is
        # vacuous and must fail closed like csv_assert with no
        # assertions.
        return f"{where}: empty schema is vacuous"
    unknown = set(schema) - _SCHEMA_KEYWORDS
    if unknown:
        return f"{where}: unsupported keyword(s) {sorted(unknown)}"
    type_ = schema.get("type")
    if type_ is not None and (not isinstance(type_, str) or type_ not in _SCHEMA_TYPES):
        return f"{where}: unsupported type {type_!r} (single type name only)"
    if "enum" in schema and (not isinstance(schema["enum"], list) or not schema["enum"]):
        return f"{where}: 'enum' must be a non-empty list"
    if "enum" in schema and _contains_non_finite(schema["enum"]):
        return f"{where}: 'enum' must not contain non-finite numbers or excess nesting"
    if "const" in schema and _contains_non_finite(schema["const"]):
        return f"{where}: 'const' must not contain non-finite numbers or excess nesting"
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
        if key in schema and not _is_finite_number(schema[key]):
            return f"{where}: {key!r} must be a finite number"
    if "multipleOf" in schema and (
        not _is_finite_number(schema["multipleOf"]) or schema["multipleOf"] <= 0
    ):
        return f"{where}: 'multipleOf' must be a positive finite number"
    if "pattern" in schema:
        if not isinstance(schema["pattern"], str) or len(schema["pattern"]) > _MAX_PATTERN_CHARS:
            return f"{where}: 'pattern' must be a string of at most {_MAX_PATTERN_CHARS} chars"
        try:
            re.compile(schema["pattern"])
        except re.error as exc:
            return f"{where}: invalid pattern: {exc}"
    properties = schema.get("properties", {})
    if not isinstance(properties, dict):
        return f"{where}: 'properties' must be an object"
    for name, subschema in properties.items():
        problem = _validate_schema(subschema, f"{where}.properties.{name}", depth + 1)
        if problem:
            return problem
    if "items" in schema:
        problem = _validate_schema(schema["items"], f"{where}.items", depth + 1)
        if problem:
            return problem
    for key in ("allOf", "anyOf", "oneOf"):
        if key in schema:
            if not isinstance(schema[key], list) or not schema[key]:
                return f"{where}: {key!r} must be a non-empty list of schemas"
            for i, subschema in enumerate(schema[key]):
                problem = _validate_schema(subschema, f"{where}.{key}[{i}]", depth + 1)
                if problem:
                    return problem
    if "not" in schema:
        return _validate_schema(schema["not"], f"{where}.not", depth + 1)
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


@dataclass
class _SchemaEval:
    """Shared state for one json_schema evaluation: cwd + deadline."""

    root: Path
    deadline: float


_PATTERN_SCRIPT = (
    "import json,re,sys;"
    "pattern,value=json.load(sys.stdin);"
    "sys.exit(0 if re.search(pattern,value) else 1)"
)


def _pattern_search(pattern: str, value: str, evaluation: _SchemaEval) -> bool:
    """re.search under a deadline, in an isolated subprocess.

    The pattern is operator-written but the value is worker
    output: a crafted string can drive a backtracking pattern
    into exponential time (ReDoS) and hang the verifier, and
    stdlib ``re`` has no timeout. Running the match in a
    subprocess bounds it; a timeout raises _ParamError so the
    check is UNVERIFIABLE (fail closed), never a hang or a pass.
    """
    if len(value) > _MAX_PATTERN_VALUE_CHARS:
        raise _ParamError(
            f"value of {len(value)} chars exceeds the {_MAX_PATTERN_VALUE_CHARS}-char "
            "pattern-matching cap"
        )
    remaining = evaluation.deadline - time.monotonic()
    if remaining <= 0:
        raise _ParamError("json_schema evaluation exceeded its deadline")
    timeout = min(_PATTERN_TIMEOUT_SECONDS, remaining)
    payload = json.dumps([pattern, value]).encode("utf-8")
    try:
        exit_code, _stdout, _stderr, timed_out = _run_argv(
            [sys.executable, "-I", "-c", _PATTERN_SCRIPT],
            evaluation.root,
            timeout,
            input_bytes=payload,
        )
    except (OSError, _OutputLimitError) as exc:
        raise _ParamError(f"pattern matching could not run: {exc}") from exc
    if timed_out:
        raise _ParamError(
            f"pattern matching timed out after {timeout}s (possible ReDoS); "
            "check is unverifiable"
        )
    if exit_code not in (0, 1):
        raise _ParamError(f"pattern matching failed with exit {exit_code}")
    return exit_code == 0


def _schema_errors(
    value: Any, schema: dict[str, Any], where: str, evaluation: _SchemaEval
) -> list[str]:
    if time.monotonic() > evaluation.deadline:
        raise _ParamError("json_schema evaluation exceeded its deadline")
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
            try:
                quotient = value / schema["multipleOf"]
            except OverflowError:
                quotient = math.inf
            if not math.isfinite(quotient) or not math.isclose(
                quotient, round(quotient), rel_tol=1e-9
            ):
                errors.append(f"{where}: {value} not a multiple of {schema['multipleOf']}")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{where}: shorter than minLength {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{where}: longer than maxLength {schema['maxLength']}")
        if "pattern" in schema and not _pattern_search(schema["pattern"], value, evaluation):
            errors.append(f"{where}: {value!r} does not match pattern {schema['pattern']!r}")
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{where}: fewer than minItems {schema['minItems']}")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(f"{where}: more than maxItems {schema['maxItems']}")
        if "items" in schema:
            for i, item in enumerate(value):
                errors.extend(_schema_errors(item, schema["items"], f"{where}[{i}]", evaluation))
                if len(errors) >= _MAX_SCHEMA_ERRORS:
                    return errors[:_MAX_SCHEMA_ERRORS]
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
                errors.extend(
                    _schema_errors(value[name], subschema, f"{where}.{name}", evaluation)
                )
                if len(errors) >= _MAX_SCHEMA_ERRORS:
                    return errors[:_MAX_SCHEMA_ERRORS]
        if schema.get("additionalProperties") is False:
            extra = sorted(set(value) - set(properties))
            if extra:
                errors.append(f"{where}: additional properties not allowed: {extra}")
    for i, subschema in enumerate(schema.get("allOf", [])):
        errors.extend(
            _schema_errors(value, subschema, f"{where} (allOf[{i}])", evaluation)
        )
        if len(errors) >= _MAX_SCHEMA_ERRORS:
            return errors[:_MAX_SCHEMA_ERRORS]
    if "anyOf" in schema and all(
        _schema_errors(value, sub, where, evaluation) for sub in schema["anyOf"]
    ):
        errors.append(f"{where}: matches none of anyOf")
    if "oneOf" in schema:
        matches = sum(
            1 for sub in schema["oneOf"] if not _schema_errors(value, sub, where, evaluation)
        )
        if matches != 1:
            errors.append(f"{where}: matches {matches} of oneOf, expected exactly 1")
    if "not" in schema and not _schema_errors(value, schema["not"], where, evaluation):
        errors.append(f"{where}: matches the 'not' schema")
    return errors
