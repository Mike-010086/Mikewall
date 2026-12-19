"""Adversarial hardening regressions for checks (2026-12-17 reports).

Covers H1 (pytest.py shadow module), H2 (pytest path option
injection), H3 (manufactured flaky quarantine of a hidden
criterion), B-02 (empty/nan/inf/empty-schema fail-open), B-03
(ReDoS + large-file bounds) and B-07 (run_check never raises).
"""

from __future__ import annotations

import hashlib
import math
import sys
import time
from pathlib import Path

import pytest

from mikewall.core.checks import CheckStatus, run_check
from mikewall.core.coordinator import SimpleCoordinator
from mikewall.core.events import EventLog
from mikewall.core.ticket import (
    AcceptanceCriterion,
    Ticket,
    TicketResult,
    TicketStatus,
    Visibility,
)
from mikewall.core.verifier import RuleBasedVerifier
from mikewall.core.worker import WorkerRun


def criterion(check_type: str, params: dict, **kwargs: object) -> AcceptanceCriterion:
    return AcceptanceCriterion(
        f"{check_type} check", check_type=check_type, params=params, **kwargs  # type: ignore[arg-type]
    )


def py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


# ---------------------------------------------------------------------------
# H1/H2: pytest_run cannot be faked from the workspace root
# ---------------------------------------------------------------------------


def test_pytest_shadow_module_in_root_is_refused(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_real.py").write_text(
        "def test_real():\n    assert False\n"
    )
    (tmp_path / "pytest.py").write_text("import sys\nprint('fake pytest')\nsys.exit(0)\n")
    result = run_check(criterion("pytest_run", {"path": "tests"}), tmp_path, "")
    assert result.status is CheckStatus.UNVERIFIABLE
    assert "shadow" in result.evidence


def test_pytest_shadow_package_in_test_dir_is_refused(tmp_path: Path) -> None:
    (tmp_path / "tests" / "pytest").mkdir(parents=True)
    (tmp_path / "tests" / "pytest" / "__init__.py").write_text("")
    (tmp_path / "tests" / "test_real.py").write_text(
        "def test_real():\n    assert False\n"
    )
    result = run_check(criterion("pytest_run", {"path": "tests"}), tmp_path, "")
    assert result.status is CheckStatus.UNVERIFIABLE
    assert "shadow" in result.evidence


def test_pytest_path_option_injection_does_not_pass(tmp_path: Path) -> None:
    # A file literally named --collect-only plus a failing test:
    # the path must be treated as a path, never as the option
    # (which would collect-only and exit 0).
    (tmp_path / "--collect-only").write_text("")
    (tmp_path / "test_fail.py").write_text("def test_fail():\n    assert False\n")
    result = run_check(
        criterion("pytest_run", {"path": "--collect-only"}), tmp_path, "",
        flaky_rerun=False,
    )
    assert result.status is not CheckStatus.PASS


def test_pytest_root_conftest_refused_for_root_tests(tmp_path: Path) -> None:
    (tmp_path / "conftest.py").write_text(
        "def pytest_runtest_call(item):\n    pass\n"
    )
    (tmp_path / "test_fail.py").write_text("def test_fail():\n    assert False\n")
    result = run_check(criterion("pytest_run", {"path": "test_fail.py"}), tmp_path, "")
    assert result.status is CheckStatus.UNVERIFIABLE
    assert "conftest" in result.evidence


def test_pytest_still_passes_legit_tests(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_ok.py").write_text(
        "def test_ok():\n    assert 1 + 1 == 2\n"
    )
    result = run_check(criterion("pytest_run", {"path": "tests"}), tmp_path, "")
    assert result.status is CheckStatus.PASS, result.evidence


# ---------------------------------------------------------------------------
# H3: manufactured flaky quarantine must not bypass hidden criteria
# ---------------------------------------------------------------------------

TOGGLE_ONCE = (
    "import pathlib,sys;"
    "p=pathlib.Path('toggle-state');"
    "sys.exit(0 if p.exists() else (p.write_text('1'), 1)[1])"
)


class StubWorker:
    def run(self, ticket: Ticket) -> WorkerRun:
        ticket.transition(TicketStatus.RUNNING)
        result = TicketResult(output="done", steps=1)
        ticket.result = result
        ticket.transition(TicketStatus.SUBMITTED)
        return WorkerRun(result=result)


def test_hidden_quarantine_blocks_release_until_reproved(tmp_path: Path) -> None:
    coordinator = SimpleCoordinator(
        worker=StubWorker(),  # type: ignore[arg-type]
        verifier=RuleBasedVerifier(workspace_root=tmp_path),
        event_log=EventLog(),
    )
    public = AcceptanceCriterion("contains done", contains="done", id="pub")
    hidden = AcceptanceCriterion(
        "hidden toggle xyz",
        check_type="command_exit",
        params={"command": py(TOGGLE_ONCE)},
        visibility=Visibility.HIDDEN,
        id="hid",
    )
    outcome = coordinator.run_goal(
        goal="g", acceptance_criteria=[public, hidden], auto_rework=False
    )
    # Fail-then-pass manufactured quarantine: not DONE, and the
    # worker feedback shows only a hidden count, no description.
    assert outcome.ticket.status is TicketStatus.REJECTED
    assert not outcome.report.passed
    assert [v.check_id for v in outcome.report.quarantined] == ["hid"]
    assert outcome.report.hidden_not_passed == 1
    assert "hidden checks not passed: 1" in outcome.report.worker_feedback()
    assert "hidden toggle xyz" not in outcome.report.worker_feedback()

    # Rework round: the check now passes deterministically, the
    # quarantine is lifted and the ticket can be done.
    outcome.ticket.transition(TicketStatus.READY)
    outcome2 = coordinator.run_ticket(outcome.ticket)
    assert outcome2.ticket.status is TicketStatus.DONE
    verdict = next(v for v in outcome2.report.verdicts if v.check_id == "hid")
    assert verdict.status is CheckStatus.PASS


# ---------------------------------------------------------------------------
# B-02: vacuous / non-finite checks fail closed
# ---------------------------------------------------------------------------


def test_empty_or_nonstring_contains_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="contains"):
        AcceptanceCriterion("anything", contains="")
    with pytest.raises(ValueError, match="contains"):
        AcceptanceCriterion("anything", contains=123)  # type: ignore[arg-type]
    # Mutated past construction: run_check still fails closed.
    crit = AcceptanceCriterion("anything", contains="done")
    object.__setattr__(crit, "contains", "")
    assert run_check(crit, tmp_path, "anything").status is CheckStatus.UNVERIFIABLE
    object.__setattr__(crit, "contains", 123)
    assert run_check(crit, tmp_path, "anything").status is CheckStatus.UNVERIFIABLE


@pytest.mark.parametrize(
    "params",
    [
        {"value": 5, "op": "ne", "expected": math.nan},
        {"value": 5, "op": "gt", "expected": -math.inf},
        {"value": 5, "op": "approx", "expected": 999, "tolerance": math.inf},
        {"value": 5, "op": "between", "expected": [0, math.inf]},
        {"value": 5, "op": "between", "expected": [math.nan, 9]},
    ],
)
def test_numeric_nonfinite_bounds_unverifiable(tmp_path: Path, params: dict) -> None:
    result = run_check(criterion("numeric_assert", params), tmp_path, "")
    assert result.status is CheckStatus.UNVERIFIABLE


@pytest.mark.parametrize("cell", ["nan", "inf", "-inf", "1e999"])
def test_csv_nonfinite_cells_do_not_pass(tmp_path: Path, cell: str) -> None:
    (tmp_path / "data.csv").write_text(f"amount\n{cell}\n")
    for op, expected in (("ne", 0), ("gt", 0)):
        crit = criterion(
            "csv_assert",
            {
                "path": "data.csv",
                "aggregates": [
                    {"column": "amount", "agg": "sum", "op": op, "expected": expected}
                ],
            },
        )
        assert run_check(crit, tmp_path, "").status is CheckStatus.FAIL


def test_csv_vacuous_assertions_unverifiable(tmp_path: Path) -> None:
    (tmp_path / "data.csv").write_text("amount\n1\n")
    for params in ({"path": "data.csv", "min_rows": 0}, {"path": "data.csv"}):
        result = run_check(criterion("csv_assert", params), tmp_path, "")
        assert result.status is CheckStatus.UNVERIFIABLE
    # min_rows=0 alongside a real assertion is fine.
    ok = criterion(
        "csv_assert", {"path": "data.csv", "min_rows": 0, "required_columns": ["amount"]}
    )
    assert run_check(ok, tmp_path, "").status is CheckStatus.PASS


def test_file_exists_on_root_is_vacuous(tmp_path: Path) -> None:
    result = run_check(criterion("file_exists", {"path": "."}), tmp_path, "")
    assert result.status is CheckStatus.UNVERIFIABLE


@pytest.mark.parametrize(
    "schema",
    [
        {},
        {"properties": {"v": {}}},
        {"type": "number", "multipleOf": math.inf},
        {"type": "number", "multipleOf": math.nan},
        {"type": "number", "minimum": -math.inf},
        {"type": "number", "maximum": math.nan},
        {"const": math.inf},
        {"enum": [1, math.nan]},
    ],
)
def test_json_schema_vacuous_or_nonfinite_unverifiable(
    tmp_path: Path, schema: dict
) -> None:
    (tmp_path / "data.json").write_text('{"v": 7}')
    crit = criterion("json_schema", {"path": "data.json", "schema": schema})
    assert run_check(crit, tmp_path, "").status is CheckStatus.UNVERIFIABLE


def test_json_schema_tiny_multiple_of_does_not_crash_or_pass(tmp_path: Path) -> None:
    (tmp_path / "data.json").write_text("7")
    crit = criterion(
        "json_schema", {"path": "data.json", "schema": {"multipleOf": 1e-320}}
    )
    assert run_check(crit, tmp_path, "").status is not CheckStatus.PASS


@pytest.mark.parametrize("payload", ['{"v": NaN}', '{"v": Infinity}', '{"v": 1e999}'])
def test_json_nonfinite_values_refused(tmp_path: Path, payload: str) -> None:
    (tmp_path / "data.json").write_text(payload)
    crit = criterion(
        "json_schema",
        {"path": "data.json", "schema": {"type": "object"}},
    )
    assert run_check(crit, tmp_path, "").status is CheckStatus.UNVERIFIABLE


# ---------------------------------------------------------------------------
# B-03: ReDoS and large-file bounds
# ---------------------------------------------------------------------------


def test_json_schema_pattern_redos_times_out_unverifiable(tmp_path: Path) -> None:
    (tmp_path / "data.json").write_text('{"v": "' + "a" * 40 + '!"}')
    crit = criterion(
        "json_schema",
        {
            "path": "data.json",
            "schema": {"properties": {"v": {"pattern": "^(a+)+$"}}},
        },
    )
    started = time.monotonic()
    result = run_check(crit, tmp_path, "")
    elapsed = time.monotonic() - started
    assert result.status is CheckStatus.UNVERIFIABLE
    assert "timed out" in result.evidence
    assert elapsed < 8


def test_json_schema_pattern_normal_match_and_mismatch(tmp_path: Path) -> None:
    (tmp_path / "data.json").write_text('{"v": "abc-123"}')
    ok = criterion(
        "json_schema",
        {"path": "data.json", "schema": {"properties": {"v": {"pattern": r"^[a-z]+-\d+$"}}}},
    )
    assert run_check(ok, tmp_path, "").status is CheckStatus.PASS
    bad = criterion(
        "json_schema",
        {"path": "data.json", "schema": {"properties": {"v": {"pattern": r"^\d+$"}}}},
    )
    assert run_check(bad, tmp_path, "").status is CheckStatus.FAIL


def _sparse(path: Path, size: int) -> None:
    with path.open("wb") as handle:
        handle.truncate(size)


def test_oversized_json_and_csv_unverifiable(tmp_path: Path) -> None:
    _sparse(tmp_path / "big.json", 10_000_001)
    crit = criterion(
        "json_schema", {"path": "big.json", "schema": {"type": "object"}}
    )
    assert run_check(crit, tmp_path, "").status is CheckStatus.UNVERIFIABLE

    _sparse(tmp_path / "big.csv", 10_000_001)
    crit = criterion("csv_assert", {"path": "big.csv", "min_rows": 1})
    assert run_check(crit, tmp_path, "").status is CheckStatus.UNVERIFIABLE


def test_file_hash_chunked_and_capped(tmp_path: Path) -> None:
    payload = b"x" * 2_500_000
    (tmp_path / "blob.bin").write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    crit = criterion("file_hash", {"path": "blob.bin", "sha256": digest})
    assert run_check(crit, tmp_path, "").status is CheckStatus.PASS

    _sparse(tmp_path / "huge.bin", 100_000_001)
    crit = criterion("file_hash", {"path": "huge.bin", "sha256": digest})
    assert run_check(crit, tmp_path, "").status is CheckStatus.UNVERIFIABLE


def test_deeply_nested_schema_refused_not_crash(tmp_path: Path) -> None:
    (tmp_path / "data.json").write_text("{}")
    schema: dict = {"type": "object"}
    for _ in range(300):
        schema = {"not": schema}
    crit = criterion("json_schema", {"path": "data.json", "schema": schema})
    assert run_check(crit, tmp_path, "").status is CheckStatus.UNVERIFIABLE

    # Extreme nesting is refused at construction (deepcopy guard).
    deep: dict = {"type": "object"}
    for _ in range(3000):
        deep = {"not": deep}
    with pytest.raises(ValueError, match="nested too deeply"):
        criterion("json_schema", {"path": "data.json", "schema": deep})


# ---------------------------------------------------------------------------
# B-07: run_check never raises for checklist/input problems
# ---------------------------------------------------------------------------


def test_run_check_never_raises(tmp_path: Path) -> None:
    (tmp_path / "data.json").write_text("[" + "9" * 6000 + "]")
    (tmp_path / "list.json").write_text("[1, 2, 3]")
    cases = [
        criterion("file_exists", {"path": "a\x00b"}),
        criterion("command_exit", {"command": ["echo\x00hi"]}),
        criterion(
            "numeric_assert",
            {"path": "data.json", "pointer": "0", "op": "gt", "expected": 0},
        ),
        criterion(
            "numeric_assert",
            {"path": "list.json", "pointer": "9" * 6000, "op": "gt", "expected": 0},
        ),
        criterion("json_schema", {"path": "data.json", "schema": {"type": "array"}}),
    ]
    for crit in cases:
        result = run_check(crit, tmp_path, "")
        assert result.status is CheckStatus.UNVERIFIABLE, crit

    # Deeply nested JSON file: unverifiable, not RecursionError.
    (tmp_path / "deep.json").write_text("[" * 5000 + "]" * 5000)
    crit = criterion("json_schema", {"path": "deep.json", "schema": {"type": "array"}})
    assert run_check(crit, tmp_path, "").status is CheckStatus.UNVERIFIABLE

    # Params mutated to a non-mapping past construction.
    crit = criterion("file_exists", {"path": "x"})
    object.__setattr__(crit, "params", 123)
    assert run_check(crit, tmp_path, "").status is CheckStatus.UNVERIFIABLE
