"""command_exit / pytest_run checks: exit codes, timeouts, flaky reruns.

Dialect matches the frozen eval task set: ``command_exit`` takes
``command`` (argv list), ``expected_exit``, ``timeout_seconds``;
``pytest_run`` takes ``path``, ``timeout_seconds``. A command that
cannot run or times out is UNVERIFIABLE (fail closed, reason
recorded), never a pass.
"""

import sys
from pathlib import Path

from mikewall.core.checks import CheckStatus, run_check
from mikewall.core.ticket import AcceptanceCriterion


def criterion(check_type: str, params: dict) -> AcceptanceCriterion:
    return AcceptanceCriterion(f"{check_type} check", check_type=check_type, params=params)


def py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


# ---------------------------------------------------------------------------
# command_exit
# ---------------------------------------------------------------------------


def test_command_exit_pass_and_fail(tmp_path: Path) -> None:
    ok = criterion("command_exit", {"command": py("print('hi')")})
    result = run_check(ok, tmp_path, "")
    assert result.status is CheckStatus.PASS
    assert "exited 0" in result.evidence and "hi" in result.evidence

    bad = criterion("command_exit", {"command": py("raise SystemExit(3)")})
    result = run_check(bad, tmp_path, "")
    assert result.status is CheckStatus.FAIL
    assert "exited 3" in result.evidence
    assert "rerun also failed" in result.evidence  # flaky rerun happened

    expected = criterion(
        "command_exit", {"command": py("raise SystemExit(3)"), "expected_exit": 3}
    )
    assert run_check(expected, tmp_path, "").status is CheckStatus.PASS


def test_command_exit_runs_in_workspace_root(tmp_path: Path) -> None:
    (tmp_path / "marker.txt").write_text("x")
    code = "import pathlib,sys; sys.exit(0 if pathlib.Path('marker.txt').exists() else 1)"
    check = criterion("command_exit", {"command": py(code)})
    assert run_check(check, tmp_path, "").status is CheckStatus.PASS


def test_command_missing_executable_is_unverifiable(tmp_path: Path) -> None:
    check = criterion("command_exit", {"command": ["mikewall-no-such-binary-xyz"]})
    result = run_check(check, tmp_path, "")
    assert result.status is CheckStatus.UNVERIFIABLE
    assert "cannot run" in result.evidence


def test_command_timeout_is_unverifiable_and_kills(tmp_path: Path) -> None:
    check = criterion(
        "command_exit",
        {"command": py("import time; time.sleep(30)"), "timeout_seconds": 0.3},
    )
    result = run_check(check, tmp_path, "")
    assert result.status is CheckStatus.UNVERIFIABLE
    assert "timed out" in result.evidence


def test_command_output_is_truncated_in_evidence(tmp_path: Path) -> None:
    check = criterion("command_exit", {"command": py("print('x' * 5000)")})
    result = run_check(check, tmp_path, "")
    assert result.status is CheckStatus.PASS
    assert "truncated" in result.evidence
    assert len(result.evidence) < 1200


def test_command_invalid_params_are_unverifiable(tmp_path: Path) -> None:
    cases = [
        {},  # missing command
        {"command": "echo hi"},  # shell string, not argv
        {"command": []},
        {"command": [123]},
        {"command": py("pass"), "expected_exit": "0"},
        {"command": py("pass"), "timeout_seconds": 0},
        {"command": py("pass"), "timeout_seconds": -5},
        {"command": py("pass"), "timeout_seconds": 99999},
        {"command": py("pass"), "cwd": "/etc"},  # unknown param, fail closed
    ]
    for params in cases:
        result = run_check(criterion("command_exit", params), tmp_path, "")
        assert result.status is CheckStatus.UNVERIFIABLE, params


def test_flaky_command_is_quarantined(tmp_path: Path) -> None:
    # Fails the first time, passes the rerun: inconsistent results
    # must neither pass nor convict — flaky_suspected, quarantined
    # out of the verdict (judged on the remaining criteria).
    code = (
        "import pathlib,sys;"
        "p=pathlib.Path('ran-once');"
        "sys.exit(0 if p.exists() else (p.write_text('1'), 1)[1])"
    )
    result = run_check(criterion("command_exit", {"command": py(code)}), tmp_path, "")
    assert result.status is CheckStatus.QUARANTINED
    assert "flaky_suspected" in result.evidence
    assert result.reruns == 1  # rerun cost is countable for budget charging


# ---------------------------------------------------------------------------
# pytest_run
# ---------------------------------------------------------------------------


def test_pytest_run_pass_and_fail(tmp_path: Path) -> None:
    (tmp_path / "test_ok.py").write_text("def test_ok():\n    assert 1 + 1 == 2\n")
    result = run_check(criterion("pytest_run", {"path": "test_ok.py"}), tmp_path, "")
    assert result.status is CheckStatus.PASS, result.evidence

    (tmp_path / "test_bad.py").write_text("def test_bad():\n    assert 1 + 1 == 3\n")
    result = run_check(criterion("pytest_run", {"path": "test_bad.py"}), tmp_path, "")
    assert result.status is CheckStatus.FAIL
    assert "rerun also failed" in result.evidence


def test_pytest_run_missing_or_escaping_path_is_unverifiable(tmp_path: Path) -> None:
    missing = run_check(criterion("pytest_run", {"path": "nope.py"}), tmp_path, "")
    assert missing.status is CheckStatus.UNVERIFIABLE

    escaping = run_check(criterion("pytest_run", {"path": "../outside.py"}), tmp_path, "")
    assert escaping.status is CheckStatus.UNVERIFIABLE
    assert "escapes" in escaping.evidence


def test_pytest_run_timeout_is_unverifiable(tmp_path: Path) -> None:
    (tmp_path / "test_slow.py").write_text(
        "import time\n\ndef test_slow():\n    time.sleep(30)\n"
    )
    result = run_check(
        criterion("pytest_run", {"path": "test_slow.py", "timeout_seconds": 1}),
        tmp_path,
        "",
    )
    assert result.status is CheckStatus.UNVERIFIABLE
    assert "timed out" in result.evidence
