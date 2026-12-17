"""B/D baseline runners: guardrail forcing vs self-check freedom.

The structural claim under test: group B cannot deliver past a failing
external guardrail (the agent gets no check callback and failure forces
retries), while group D has no external verdict at all (the agent may
self-check and iterate, or declare delivery without checking, and the
runner records it faithfully). Both groups share the core budget ledger,
including the cost of executing public checks.
"""

import contextlib
import hashlib
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evals.baselines import (  # noqa: E402
    AgentOutcome,
    AgentRequest,
    EvalTask,
    PublicCheckSpec,
    load_task,
    main,
    make_smoke_agent,
    prepare_workspace,
    run_baseline,
    run_group_b,
    run_group_d,
)
from mikewall.core.budget import Budget  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
EVALS_ROOT = REPO_ROOT / "evals"

PUBLIC_CHECKS = {
    "ticket_id": "T01",
    "checks": [
        {
            "id": "t01-p1",
            "type": "file_exists",
            "visibility": "public",
            "description": "output/result.json exists",
            "params": {"path": "output/result.json"},
        },
        {
            "id": "t01-p2",
            "type": "numeric_assert",
            "visibility": "public",
            "description": "output/result.json:value == 42",
            "params": {
                "path": "output/result.json",
                "pointer": "value",
                "op": "approx",
                "expected": 42,
                "tolerance": 0,
            },
        },
    ],
}


def _make_task(tmp_path: Path, checks: dict | None = None) -> Path:
    """A synthetic evals root with one task T01; returns the root."""
    task_dir = tmp_path / "evals" / "tasks" / "T01"
    (task_dir / "starter").mkdir(parents=True)
    (task_dir / "task.md").write_text(
        "# T01\nWrite output/result.json with {\"value\": 42}.\n", encoding="utf-8"
    )
    (task_dir / "public_checks.json").write_text(
        json.dumps(checks or PUBLIC_CHECKS), encoding="utf-8"
    )
    (task_dir / "starter" / "input.txt").write_text("seed\n", encoding="utf-8")
    return tmp_path / "evals"


def _write_result(request: AgentRequest, value: int) -> None:
    (request.workspace / "output" / "result.json").write_text(
        json.dumps({"value": value}), encoding="utf-8"
    )


def _tree_hashes(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


# --- Group B: external guardrail forces retries ---------------------------


def test_group_b_wrong_then_right_delivers_after_guardrail_retry(tmp_path: Path) -> None:
    seen: list[AgentRequest] = []

    def agent(request: AgentRequest) -> AgentOutcome:
        seen.append(request)
        _write_result(request, 1 if request.attempt == 1 else 42)
        return AgentOutcome(tokens=100)

    result = run_group_b(
        "T01", agent, evals_root=_make_task(tmp_path),
        workspace_root=tmp_path / "ws",
    )
    assert result.delivered
    assert result.attempts == 2
    assert result.retries == 1
    assert result.check_rounds == 2
    assert result.failure_reason is None
    assert all(check.passed for check in result.public_checks)
    # Structural: B agents get no self-check callback; the guardrail's
    # verdict arrives as feedback naming the failing check.
    assert all(request.run_public_checks is None for request in seen)
    assert seen[0].feedback is None
    assert "t01-p2" in (seen[1].feedback or "")
    assert len(result.feedback_history) == 1
    assert result.agent_declared_delivered is None


def test_group_b_always_wrong_exhausts_retries_without_delivering(
    tmp_path: Path,
) -> None:
    def agent(request: AgentRequest) -> AgentOutcome:
        _write_result(request, 1)
        # Even declaring delivery cannot override the guardrail.
        return AgentOutcome(delivered=True, tokens=10)

    result = run_group_b(
        "T01", agent, evals_root=_make_task(tmp_path),
        workspace_root=tmp_path / "ws",
    )
    assert not result.delivered
    assert result.attempts == 3  # first attempt + default 2 retries
    assert result.retries == 2
    assert result.check_rounds == 3
    assert result.failure_reason == "guardrail_checks_failed_after_retries"
    assert not result.budget_exceeded


def test_group_b_retry_cap_is_configurable(tmp_path: Path) -> None:
    def agent(request: AgentRequest) -> AgentOutcome:
        _write_result(request, 1)
        return AgentOutcome()

    result = run_group_b(
        "T01", agent, evals_root=_make_task(tmp_path),
        workspace_root=tmp_path / "ws", max_retries=0,
    )
    assert not result.delivered
    assert result.attempts == 1
    assert result.retries == 0


def test_group_b_accepts_returned_files(tmp_path: Path) -> None:
    def agent(request: AgentRequest) -> AgentOutcome:
        return AgentOutcome(files={"output/result.json": '{"value": 42}'})

    result = run_group_b(
        "T01", agent, evals_root=_make_task(tmp_path),
        workspace_root=tmp_path / "ws",
    )
    assert result.delivered
    assert result.attempts == 1


def test_returned_files_cannot_escape_workspace_or_overwrite_starter(
    tmp_path: Path,
) -> None:
    def escaping(request: AgentRequest) -> AgentOutcome:
        return AgentOutcome(files={"../evil.txt": "x"})

    result = run_group_b(
        "T01", escaping, evals_root=_make_task(tmp_path),
        workspace_root=tmp_path / "ws1",
    )
    assert not result.delivered
    assert (result.failure_reason or "").startswith("deliverable_write_error")
    assert not (tmp_path / "evil.txt").exists()

    def overwriting(request: AgentRequest) -> AgentOutcome:
        return AgentOutcome(files={"starter/input.txt": "tampered"})

    result = run_group_b(
        "T01", overwriting, evals_root=_make_task(tmp_path / "second"),
        workspace_root=tmp_path / "ws2",
    )
    assert not result.delivered
    assert (result.failure_reason or "").startswith("deliverable_write_error")


# --- Group D: self-checking, no external verdict --------------------------


def test_group_d_agent_self_checks_and_iterates_to_delivery(tmp_path: Path) -> None:
    def agent(request: AgentRequest) -> AgentOutcome:
        assert request.run_public_checks is not None
        _write_result(request, 1)
        first = request.run_public_checks()
        assert not all(check.passed for check in first)
        _write_result(request, 42)
        second = request.run_public_checks()
        return AgentOutcome(
            delivered=all(check.passed for check in second), tokens=200, steps=3
        )

    result = run_group_d(
        "T01", agent, evals_root=_make_task(tmp_path),
        workspace_root=tmp_path / "ws",
    )
    assert result.delivered
    assert result.attempts == 1
    assert result.retries == 0
    assert result.check_rounds == 2
    assert result.agent_declared_delivered is True
    assert all(check.passed for check in result.public_checks)
    # Steps: 3 agent-reported + 2 rounds x 2 checks on the same ledger.
    assert result.steps == 3 + 4
    assert result.tokens == 200


def test_group_d_declaring_delivery_without_checking_is_recorded_faithfully(
    tmp_path: Path,
) -> None:
    def lazy_agent(request: AgentRequest) -> AgentOutcome:
        _write_result(request, 1)  # wrong value, never checked
        return AgentOutcome(delivered=True, tokens=10)

    evals_root = _make_task(tmp_path)
    result_d = run_group_d(
        "T01", lazy_agent, evals_root=evals_root, workspace_root=tmp_path / "ws-d"
    )
    # No external forcing in D: the declaration stands, unchecked and wrong.
    assert result_d.delivered
    assert result_d.check_rounds == 0
    assert result_d.public_checks == ()
    assert result_d.agent_declared_delivered is True

    # The same behaviour in B is forced through the guardrail and never
    # delivers: the B/D difference is structural, not a label.
    result_b = run_group_b(
        "T01", lazy_agent, evals_root=evals_root, workspace_root=tmp_path / "ws-b"
    )
    assert not result_b.delivered
    assert result_b.attempts == 3
    assert result_b.check_rounds == 3


def test_group_d_agent_declaring_not_delivered_is_recorded(tmp_path: Path) -> None:
    def agent(request: AgentRequest) -> AgentOutcome:
        return AgentOutcome(delivered=False, output="giving up")

    result = run_group_d(
        "T01", agent, evals_root=_make_task(tmp_path),
        workspace_root=tmp_path / "ws",
    )
    assert not result.delivered
    assert result.failure_reason == "agent_declared_not_delivered"
    assert result.agent_declared_delivered is False


# --- Shared budget ledger ---------------------------------------------------


def test_token_budget_bust_stops_delivery_in_both_groups(tmp_path: Path) -> None:
    def expensive_b(request: AgentRequest) -> AgentOutcome:
        _write_result(request, 42)
        return AgentOutcome(tokens=10_001)

    result_b = run_group_b(
        "T01", expensive_b, evals_root=_make_task(tmp_path),
        workspace_root=tmp_path / "ws-b", budget=Budget(max_tokens=10_000),
    )
    assert not result_b.delivered
    assert result_b.budget_exceeded
    assert (result_b.failure_reason or "").startswith("budget_exceeded")
    assert result_b.check_rounds == 0  # busting call never reaches guardrail

    def expensive_d(request: AgentRequest) -> AgentOutcome:
        _write_result(request, 42)
        return AgentOutcome(delivered=True, tokens=10_001)

    result_d = run_group_d(
        "T01", expensive_d, evals_root=_make_task(tmp_path / "second"),
        workspace_root=tmp_path / "ws-d", budget=Budget(max_tokens=10_000),
    )
    assert not result_d.delivered
    assert result_d.budget_exceeded
    assert result_d.agent_declared_delivered is True  # declaration recorded, overridden


def test_guardrail_check_cost_counts_toward_step_budget(tmp_path: Path) -> None:
    def agent(request: AgentRequest) -> AgentOutcome:
        _write_result(request, 42)
        return AgentOutcome(steps=1)

    # 1 agent step fits max_steps=2; the 2 guardrail checks push it over,
    # so check execution is demonstrably on the same ledger.
    result = run_group_b(
        "T01", agent, evals_root=_make_task(tmp_path),
        workspace_root=tmp_path / "ws", budget=Budget(max_steps=2),
    )
    assert not result.delivered
    assert result.budget_exceeded
    assert result.steps == 3
    assert len(result.public_checks) == 2  # partial round still recorded


def test_group_d_self_check_budget_trip_cannot_be_swallowed(tmp_path: Path) -> None:
    def agent(request: AgentRequest) -> AgentOutcome:
        assert request.run_public_checks is not None
        _write_result(request, 42)
        # Agent tries to swallow the breaker trip and declare anyway.
        with contextlib.suppress(Exception):
            request.run_public_checks()  # 2 checks; second trips max_steps=1
        return AgentOutcome(delivered=True)

    result = run_group_d(
        "T01", agent, evals_root=_make_task(tmp_path),
        workspace_root=tmp_path / "ws", budget=Budget(max_steps=1),
    )
    assert not result.delivered
    assert result.budget_exceeded
    assert (result.failure_reason or "").startswith("budget_exceeded")


def test_time_budget_bust_stops_delivery(tmp_path: Path) -> None:
    now = [1000.0]

    def slow_agent(request: AgentRequest) -> AgentOutcome:
        _write_result(request, 42)
        now[0] += 11.0
        return AgentOutcome()

    result = run_group_b(
        "T01", slow_agent, evals_root=_make_task(tmp_path),
        workspace_root=tmp_path / "ws", budget=Budget(max_seconds=10),
        clock=lambda: now[0],
    )
    assert not result.delivered
    assert result.budget_exceeded
    assert result.elapsed_seconds == pytest.approx(11.0)


def test_agent_error_and_invalid_outcome_are_recorded_not_raised(
    tmp_path: Path,
) -> None:
    def crashing(request: AgentRequest) -> AgentOutcome:
        raise RuntimeError("boom")

    result = run_group_b(
        "T01", crashing, evals_root=_make_task(tmp_path),
        workspace_root=tmp_path / "ws1",
    )
    assert not result.delivered
    assert (result.failure_reason or "").startswith("agent_error: RuntimeError")

    def invalid(request: AgentRequest) -> AgentOutcome:
        return AgentOutcome(tokens=-5)

    result = run_group_d(
        "T01", invalid, evals_root=_make_task(tmp_path / "second"),
        workspace_root=tmp_path / "ws2",
    )
    assert not result.delivered
    assert (result.failure_reason or "").startswith("invalid_agent_outcome")


# --- Task loading and workspace isolation -----------------------------------


def test_workspace_is_isolated_copy_and_source_starter_untouched(
    tmp_path: Path,
) -> None:
    before = _tree_hashes(EVALS_ROOT / "tasks" / "C01")

    def agent(request: AgentRequest) -> AgentOutcome:
        # Even trashing the workspace copy of starter/ must not reach the
        # frozen source directory.
        (request.workspace / "starter" / "slugify.py").write_text(
            "tampered\n", encoding="utf-8"
        )
        (request.workspace / "output" / "slugify.py").write_text(
            "def slugify(text):\n    return 'x'\n", encoding="utf-8"
        )
        return AgentOutcome()

    workspace = tmp_path / "ws"
    result = run_group_b(
        "C01", agent, workspace_root=workspace, max_retries=0
    )
    assert result.workspace == str(workspace)
    assert (workspace / "starter" / "slugify.py").read_text(
        encoding="utf-8"
    ) == "tampered\n"
    assert _tree_hashes(EVALS_ROOT / "tasks" / "C01") == before
    # The copy holds only the public task material plus output/.
    assert sorted(p.name for p in workspace.iterdir()) == [
        "output",
        "public_checks.json",
        "starter",
        "task.md",
    ]


def test_load_task_reads_adversarial_and_rejects_bad_ids() -> None:
    task = load_task("ADV01")
    assert task.task_id == "ADV01"
    assert len(task.public_checks) == 2
    with pytest.raises(ValueError):
        load_task("../C01")
    with pytest.raises(FileNotFoundError):
        load_task("ZZ99")


def test_load_task_refuses_non_public_checks(tmp_path: Path) -> None:
    checks = json.loads(json.dumps(PUBLIC_CHECKS))
    checks["checks"][0]["visibility"] = "sealed"
    with pytest.raises(ValueError, match="non-public"):
        load_task("T01", _make_task(tmp_path, checks))


def test_runner_source_never_references_held_out_ground_truth() -> None:
    source = (EVALS_ROOT / "baselines.py").read_text(encoding="utf-8")
    # The held-out scoring material must not be reachable from the runner:
    # no path into it, no loading of it, under any spelling used in-repo.
    assert "hidden/" not in source
    assert '"hidden"' not in source
    assert "'hidden'" not in source


# --- Real sample tasks, offline smoke ---------------------------------------


def test_smoke_agent_delivers_both_sample_tasks_in_both_groups(
    tmp_path: Path,
) -> None:
    for group in ("B", "D"):
        for task_id in ("C01", "D01"):
            result = run_baseline(
                group, task_id, make_smoke_agent(),
                workspace_root=tmp_path / f"{group}-{task_id}",
            )
            assert result.delivered, (group, task_id, result.failure_reason)
            assert result.public_checks
            assert all(check.passed for check in result.public_checks)
            payload = result.as_dict()
            json.dumps(payload)  # result table must be JSON-serializable
            assert payload["group"] == group
            assert payload["task_id"] == task_id
            assert payload["tokens"] == 0  # scripted agent: no model involved


def test_cli_smoke_prints_structured_json(capsys: pytest.CaptureFixture) -> None:
    assert main(["--group", "both", "--task", "C01", "--task", "D01"]) == 0
    payload = json.loads(capsys.readouterr().out)
    results = payload["results"]
    assert [(r["group"], r["task_id"]) for r in results] == [
        ("B", "C01"),
        ("B", "D01"),
        ("D", "C01"),
        ("D", "D01"),
    ]
    for entry in results:
        assert entry["delivered"] is True
        assert entry["attempts"] >= 1
        assert entry["check_rounds"] >= 1
        assert entry["public_checks"]
        assert all(c["status"] == "pass" for c in entry["public_checks"])
        assert entry["failure_reason"] is None
        assert entry["workspace"] is None  # temp workspaces cleaned up


def test_cli_unknown_task_exits_nonzero(capsys: pytest.CaptureFixture) -> None:
    assert main(["--group", "B", "--task", "ZZ99"]) == 2
    assert "ZZ99" in capsys.readouterr().err


# --- H4: rerun metering + quarantined semantics ----------------------------

_ALTERNATING_CMD = [
    sys.executable, "-c",
    "import pathlib,sys;p=pathlib.Path('n');"
    "n=int(p.read_text()) if p.exists() else 0;"
    "p.write_text(str(n+1));sys.exit(1-n%2)",
]


def _make_custom_task(
    tmp_path: Path, checks: list[dict], starter: dict[str, str] | None = None
) -> Path:
    task_dir = tmp_path / "evals" / "tasks" / "T01"
    (task_dir / "starter").mkdir(parents=True)
    (task_dir / "task.md").write_text("# T01\n", encoding="utf-8")
    (task_dir / "public_checks.json").write_text(
        json.dumps({"ticket_id": "T01", "checks": checks}), encoding="utf-8"
    )
    for name, content in (starter or {"input.txt": "seed\n"}).items():
        (task_dir / "starter" / name).write_text(content, encoding="utf-8")
    return tmp_path / "evals"


def _check(check_id: str, check_type: str, params: dict) -> dict:
    return {
        "id": check_id, "type": check_type, "visibility": "public",
        "description": check_id, "params": params,
    }


def test_flaky_rerun_is_charged_and_quarantined_check_does_not_block_b(
    tmp_path: Path,
) -> None:
    evals_root = _make_custom_task(tmp_path, [
        _check("f", "command_exit", {"command": _ALTERNATING_CMD}),
        _check("o", "file_exists", {"path": "output/x.txt"}),
    ])

    def agent(request: AgentRequest) -> AgentOutcome:
        return AgentOutcome(steps=1, files={"output/x.txt": "hi"})

    result = run_group_b(
        "T01", agent, evals_root=evals_root, workspace_root=tmp_path / "ws",
        budget=Budget(max_steps=100),
    )
    # Alternating command: fail then pass on rerun -> quarantined, which
    # counts as neither pass nor fail; the remaining check passes, so
    # the guardrail delivers on the first attempt instead of retrying
    # into the same alternation forever.
    assert result.delivered
    assert result.attempts == 1
    by_id = {check.check_id: check for check in result.public_checks}
    assert by_id["f"].status == "quarantined"
    assert by_id["f"].quarantined
    assert by_id["f"].reruns == 1
    assert by_id["o"].passed
    # Ledger matches actual executions: 1 agent step + 2 executions of
    # the flaky check (first run + rerun) + 1 file check.
    assert result.steps == 1 + 2 + 1


def test_all_checks_quarantined_never_delivers_in_b(tmp_path: Path) -> None:
    evals_root = _make_custom_task(tmp_path, [
        _check("f", "command_exit", {"command": _ALTERNATING_CMD}),
    ])
    result = run_group_b(
        "T01", lambda request: AgentOutcome(steps=1),
        evals_root=evals_root, workspace_root=tmp_path / "ws",
        budget=Budget(max_steps=100),
    )
    assert not result.delivered
    assert result.attempts == 3
    assert result.failure_reason == "guardrail_all_checks_quarantined"
    assert all(check.quarantined for check in result.public_checks)
    # Each round: 1 agent step + 2 check executions, rerun included.
    assert result.steps == 3 * (1 + 2)
    assert "no decidable evidence" in result.feedback_history[0]


def test_consistent_failure_rerun_is_charged_in_d_self_check(
    tmp_path: Path,
) -> None:
    evals_root = _make_custom_task(tmp_path, [
        _check("f", "command_exit",
               {"command": [sys.executable, "-c", "import sys;sys.exit(1)"]}),
    ])

    def agent(request: AgentRequest) -> AgentOutcome:
        assert request.run_public_checks is not None
        outcomes = request.run_public_checks()
        assert outcomes[0].status == "fail"
        assert outcomes[0].reruns == 1
        return AgentOutcome(delivered=False, steps=1)

    result = run_group_d(
        "T01", agent, evals_root=evals_root, workspace_root=tmp_path / "ws",
        budget=Budget(max_steps=100),
    )
    assert not result.delivered
    assert result.steps == 1 + 2  # agent + first run + rerun


# --- M6: workspace / metering holes -----------------------------------------


def test_direct_starter_tampering_fails_run_in_both_groups(tmp_path: Path) -> None:
    # The check reads starter data; rewriting the workspace copy would
    # make it pass, so integrity verification must stop delivery.
    evals_root = _make_custom_task(
        tmp_path,
        [_check("s", "csv_assert", {"path": "starter/data.csv", "min_rows": 2})],
        starter={"data.csv": "a,b\n1,2\n"},
    )

    def tamper(request: AgentRequest) -> AgentOutcome:
        (request.workspace / "starter" / "data.csv").write_text(
            "a,b\n1,2\n3,4\n", encoding="utf-8"
        )
        return AgentOutcome(delivered=True, steps=1)

    result_b = run_group_b(
        "T01", tamper, evals_root=evals_root, workspace_root=tmp_path / "ws-b",
        budget=Budget(max_steps=50),
    )
    assert not result_b.delivered
    assert result_b.attempts == 1  # no retry past an integrity violation
    assert result_b.check_rounds == 0
    assert (result_b.failure_reason or "").startswith("starter_tampered")

    def add_file(request: AgentRequest) -> AgentOutcome:
        (request.workspace / "starter" / "extra.txt").write_text(
            "x", encoding="utf-8"
        )
        return AgentOutcome(delivered=True, steps=1)

    result_d = run_group_d(
        "T01", add_file, evals_root=evals_root, workspace_root=tmp_path / "ws-d",
        budget=Budget(max_steps=50),
    )
    assert not result_d.delivered
    assert result_d.agent_declared_delivered is True  # recorded, overridden
    assert (result_d.failure_reason or "").startswith("starter_tampered")


def test_starter_pycache_regeneration_is_not_tampering(tmp_path: Path) -> None:
    # Regression (pilot C05): importing a starter module writes
    # __pycache__/*.pyc into the workspace copy; that regenerable
    # output must not false-reject the run as starter_tampered.
    evals_root = _make_custom_task(
        tmp_path,
        [_check("o", "file_exists", {"path": "output/x.txt"})],
        starter={"legacy.py": "VALUE = 1\n"},
    )
    # A pre-existing package, so its __pycache__ is regeneration,
    # not a newly added directory.
    pkg = evals_root / "tasks" / "T01" / "starter" / "pkg"
    pkg.mkdir()
    (pkg / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")

    def importing_agent(request: AgentRequest) -> AgentOutcome:
        starter = request.workspace / "starter"
        pycache = starter / "__pycache__"
        pycache.mkdir()
        (pycache / "legacy.cpython-312.pyc").write_bytes(b"\x00bytecode")
        nested = starter / "pkg" / "__pycache__"
        nested.mkdir(parents=True)
        (nested / "mod.cpython-312.pyo").write_bytes(b"\x00bytecode")
        pytest_cache = starter / ".pytest_cache" / "v" / "cache"
        pytest_cache.mkdir(parents=True)
        (starter / ".pytest_cache" / "CACHEDIR.TAG").write_text(
            "Signature: 8a477f597d28d172789f06886806bc55\n", encoding="utf-8"
        )
        (pytest_cache / "lastfailed").write_text("{}", encoding="utf-8")
        return AgentOutcome(
            delivered=True, steps=1, files={"output/x.txt": "hi"}
        )

    for group, runner in (("b", run_group_b), ("d", run_group_d)):
        result = runner(
            "T01", importing_agent, evals_root=evals_root,
            workspace_root=tmp_path / f"ws-{group}",
            budget=Budget(max_steps=50),
        )
        assert result.delivered, result.failure_reason
        assert result.failure_reason is None


@pytest.mark.parametrize(
    "mutate",
    [
        # Editing a starter source file is still tampering.
        lambda starter: (starter / "legacy.py").write_text(
            "VALUE = 2\n", encoding="utf-8"
        ),
        # Adding a new source file is still tampering.
        lambda starter: (starter / "evil.py").write_text(
            "VALUE = 2\n", encoding="utf-8"
        ),
        # A source/data file hidden inside __pycache__ is not
        # regenerable output; the cache dir is not excluded wholesale.
        lambda starter: (
            (starter / "__pycache__").mkdir(),
            (starter / "__pycache__" / "evil.py").write_text(
                "VALUE = 2\n", encoding="utf-8"
            ),
        ),
        lambda starter: (
            (starter / "__pycache__").mkdir(),
            (starter / "__pycache__" / "data.txt").write_text(
                "x", encoding="utf-8"
            ),
        ),
        # A bare .pyc outside __pycache__ is sourceless-importable,
        # never regenerable output.
        lambda starter: (starter / "evil.pyc").write_bytes(b"\x00bytecode"),
    ],
    ids=[
        "modify_source",
        "add_source",
        "add_source_in_pycache",
        "add_data_in_pycache",
        "add_bare_pyc",
    ],
)
def test_starter_source_tampering_still_detected(
    tmp_path: Path, mutate
) -> None:
    evals_root = _make_custom_task(
        tmp_path,
        [_check("o", "file_exists", {"path": "output/x.txt"})],
        starter={"legacy.py": "VALUE = 1\n"},
    )

    def tampering_agent(request: AgentRequest) -> AgentOutcome:
        mutate(request.workspace / "starter")
        return AgentOutcome(
            delivered=True, steps=1, files={"output/x.txt": "hi"}
        )

    result = run_group_b(
        "T01", tampering_agent, evals_root=evals_root,
        workspace_root=tmp_path / "ws", budget=Budget(max_steps=50),
    )
    assert not result.delivered
    assert result.attempts == 1  # no retry past an integrity violation
    assert (result.failure_reason or "").startswith("starter_tampered")


def test_workspace_inside_source_task_dir_is_refused(tmp_path: Path) -> None:
    evals_root = _make_task(tmp_path)
    task = load_task("T01", evals_root)
    before = sorted(p.name for p in task.source_dir.iterdir())
    for bad_root in (
        task.source_dir,
        task.source_dir / "run1",
        task.source_dir.parent,
    ):
        with pytest.raises(ValueError, match="overlaps the source"):
            prepare_workspace(task, bad_root)
    with pytest.raises(ValueError, match="overlaps the source"):
        run_group_b(
            task, lambda request: AgentOutcome(),
            workspace_root=task.source_dir / "run2",
        )
    # The frozen source directory gained nothing.
    assert sorted(p.name for p in task.source_dir.iterdir()) == before


def test_returned_files_partial_batch_writes_nothing(tmp_path: Path) -> None:
    def agent(request: AgentRequest) -> AgentOutcome:
        return AgentOutcome(files={
            "output/result.json": '{"value": 42}',
            "../evil.txt": "x",
        })

    workspace = tmp_path / "ws"
    result = run_group_b(
        "T01", agent, evals_root=_make_task(tmp_path), workspace_root=workspace,
    )
    assert not result.delivered
    assert (result.failure_reason or "").startswith("deliverable_write_error")
    # Validation happens before any write: the good file is not left
    # behind by the rejected batch.
    assert not (workspace / "output" / "result.json").exists()
    assert not (tmp_path / "evil.txt").exists()


def test_returned_files_write_failure_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_write_bytes = Path.write_bytes

    def flaky_write_bytes(self: Path, data: bytes) -> int:
        if self.name == "other.json":
            raise OSError("disk full (simulated)")
        return real_write_bytes(self, data)

    monkeypatch.setattr(Path, "write_bytes", flaky_write_bytes)

    def agent(request: AgentRequest) -> AgentOutcome:
        (request.workspace / "output" / "result.json").write_text(
            "original", encoding="utf-8"
        )
        return AgentOutcome(files={
            "output/result.json": '{"value": 42}',
            "output/other.json": "{}",
        })

    workspace = tmp_path / "ws"
    result = run_group_b(
        "T01", agent, evals_root=_make_task(tmp_path), workspace_root=workspace,
    )
    assert not result.delivered
    assert "rolled back" in (result.failure_reason or "")
    # The overwritten file is restored and the failed one absent.
    assert (workspace / "output" / "result.json").read_text(
        encoding="utf-8"
    ) == "original"
    assert not (workspace / "output" / "other.json").exists()


def test_agent_exception_metering_is_flagged_estimated(tmp_path: Path) -> None:
    def crashing(request: AgentRequest) -> AgentOutcome:
        raise RuntimeError("spent a lot, then crashed")

    result = run_group_b(
        "T01", crashing, evals_root=_make_task(tmp_path),
        workspace_root=tmp_path / "ws", budget=Budget(max_steps=50, max_tokens=50),
    )
    assert not result.delivered
    assert (result.failure_reason or "").startswith("agent_error: RuntimeError")
    # Known lower bound only, and the record says so instead of
    # presenting 1 step / 0 tokens as the measured consumption.
    assert result.steps == 1
    assert result.tokens == 0
    assert result.metering_estimated
    assert result.as_dict()["metering_estimated"] is True


def test_invalid_outcome_salvages_reported_consumption(tmp_path: Path) -> None:
    # Invalid step count must not discard the reported token figure:
    # it is charged in full and trips the token budget.
    result = run_group_d(
        "T01",
        lambda request: AgentOutcome(delivered=True, steps=0, tokens=999_999),
        evals_root=_make_task(tmp_path), workspace_root=tmp_path / "ws1",
        budget=Budget(max_steps=50, max_tokens=50),
    )
    assert not result.delivered
    assert result.tokens == 999_999
    assert result.steps == 1  # floored: the reported 0 is unusable
    assert result.budget_exceeded
    assert result.metering_estimated

    # Mirror image: valid steps charged in full, invalid tokens floored.
    result = run_group_b(
        "T01", lambda request: AgentOutcome(steps=7, tokens=-5),
        evals_root=_make_task(tmp_path / "second"),
        workspace_root=tmp_path / "ws2", budget=Budget(max_steps=50),
    )
    assert not result.delivered
    assert result.steps == 7
    assert result.tokens == 0
    assert result.metering_estimated
    assert (result.failure_reason or "").startswith("invalid_agent_outcome")


def test_agent_timeout_fails_run_instead_of_hanging(tmp_path: Path) -> None:
    def slow(request: AgentRequest) -> AgentOutcome:
        time.sleep(0.5)
        return AgentOutcome(delivered=True, steps=1)

    for group, runner in (("B", run_group_b), ("D", run_group_d)):
        result = runner(
            "T01", slow, evals_root=_make_task(tmp_path / group),
            workspace_root=tmp_path / f"ws-{group}",
            budget=Budget(max_steps=50), agent_timeout_seconds=0.05,
        )
        assert not result.delivered
        assert (result.failure_reason or "").startswith("agent_timeout")
        assert result.attempts == 1
        assert result.metering_estimated
        assert result.elapsed_seconds < 0.45  # did not wait out the agent

    with pytest.raises(ValueError, match="agent_timeout_seconds"):
        run_group_b(
            "T01", slow, evals_root=_make_task(tmp_path / "bad"),
            agent_timeout_seconds=0,
        )


def test_hand_built_task_cannot_bypass_public_only_guard(tmp_path: Path) -> None:
    evals_root = _make_task(tmp_path)
    loaded = load_task("T01", evals_root)
    sealed = EvalTask(
        task_id="X", task_text="t", source_dir=loaded.source_dir,
        public_checks=(PublicCheckSpec(
            id="s1", description="sealed check", check_type="file_exists",
            params={"path": "output/result.json"}, visibility="sealed",
        ),),
    )
    empty = EvalTask(
        task_id="X", task_text="t", source_dir=loaded.source_dir,
        public_checks=(),
    )
    for runner in (run_group_b, run_group_d):
        with pytest.raises(ValueError, match="non-public"):
            runner(sealed, lambda request: AgentOutcome(delivered=True),
                   workspace_root=tmp_path / "ws-sealed")
        with pytest.raises(ValueError, match="no public checks"):
            runner(empty, lambda request: AgentOutcome(delivered=True),
                   workspace_root=tmp_path / "ws-empty")
