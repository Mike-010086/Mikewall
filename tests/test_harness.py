"""Experiment harness: A/B/D scheduling, truth scoring, summary honesty.

All fixtures are synthetic task sets built in ``tmp_path`` — including
their own held-out check files — so no test reads the frozen set's
hidden ground truth. The synthetic hidden check carries distinctive
id/description/expected strings so leakage into agent requests or
rework feedback can be asserted at string level.
"""

import dataclasses
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evals.baselines import AgentOutcome, AgentRequest  # noqa: E402
from evals.harness import (  # noqa: E402
    classify_outcome,
    load_human_time,
    main,
    paired_bootstrap,
    run_experiment,
    summarize_file,
    summarize_records,
)
from mikewall.core.budget import Budget  # noqa: E402

SECRET_ID = "t01-h-secret-xyz"
SECRET_DESCRIPTION = "SECRET_DESC_XYZ"
SECRET_EXPECTED = 777001

BUDGET = Budget(max_steps=64, max_tokens=60_000, max_seconds=600.0)


def _write_task(
    root: Path,
    task_id: str = "T01",
    *,
    hidden_checks: list | None = None,
    adversarial: bool = False,
) -> None:
    kind = "adversarial" if adversarial else "tasks"
    task_dir = root / kind / task_id
    (task_dir / "starter").mkdir(parents=True)
    (task_dir / "task.md").write_text(
        f"# {task_id}\nWrite output/result.json with value 42.\n", encoding="utf-8"
    )
    (task_dir / "starter" / "input.txt").write_text("seed\n", encoding="utf-8")
    (task_dir / "public_checks.json").write_text(
        json.dumps(
            {
                "ticket_id": task_id,
                "checks": [
                    {
                        "id": f"{task_id.lower()}-p1",
                        "type": "file_exists",
                        "visibility": "public",
                        "description": "output/result.json exists",
                        "params": {"path": "output/result.json"},
                    },
                    {
                        "id": f"{task_id.lower()}-p2",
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
        ),
        encoding="utf-8",
    )
    (root / "hidden").mkdir(parents=True, exist_ok=True)
    (root / "hidden" / f"{task_id}.json").write_text(
        json.dumps(
            {
                "ticket_id": task_id,
                "checks": hidden_checks
                or [
                    {
                        "id": SECRET_ID,
                        "type": "numeric_assert",
                        "visibility": "hidden",
                        "description": SECRET_DESCRIPTION,
                        "params": {
                            "path": "output/result.json",
                            "pointer": "secret",
                            "op": "approx",
                            "expected": SECRET_EXPECTED,
                            "tolerance": 0,
                        },
                    }
                ],
                "scoring_notes": "synthetic",
            }
        ),
        encoding="utf-8",
    )


def _make_root(tmp_path: Path, task_ids=("T01",)) -> Path:
    root = tmp_path / "evals"
    for task_id in task_ids:
        _write_task(root, task_id, adversarial=task_id.startswith("ADV"))
    (root / "manifest.json").write_text(
        json.dumps({"freeze_hash": "synthetic-freeze-hash"}), encoding="utf-8"
    )
    rows = ["ticket_id,acceptance_authoring_minutes,blind_review_minutes,"
            "appeal_minutes,notes"]
    for task_id in task_ids:
        rows.append(f"{task_id},20,,,ESTIMATE by author (synthetic)")
    (root / "human_time.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
    return root


def _agent(payload: dict, *, tokens: int = 10, steps: int = 2):
    def agent(request: AgentRequest) -> AgentOutcome:
        return AgentOutcome(
            delivered=True,
            tokens=tokens,
            steps=steps,
            output="done",
            files={"output/result.json": json.dumps(payload)},
        )

    return agent


def _correct_agent():
    return _agent({"value": 42, "secret": SECRET_EXPECTED})


def _public_only_agent():
    return _agent({"value": 42, "secret": 0})


def _factory(agent):
    return lambda group, task_id, repeat: agent


def _records(results_dir: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in (results_dir / "results.jsonl").read_text().splitlines()
        if line.strip()
    ]


def _by_group(records: list[dict]) -> dict[str, dict]:
    return {record["group"]: record for record in records}


# -- end-to-end classification ----------------------------------------------


def test_all_groups_correct_delivery(tmp_path):
    root = _make_root(tmp_path)
    results = tmp_path / "results"
    summary = run_experiment(
        ["T01"],
        agent_factory=_factory(_correct_agent()),
        results_dir=results,
        repeats=1,
        budget=BUDGET,
        evals_root=root,
        model="synthetic-model",
        bootstrap_iterations=200,
        public_share=0.5,
    )
    records = _records(results)
    assert len(records) == 3
    for record in records:
        assert record["delivered"] is True
        assert record["truth_passed"] is True
        assert record["outcome"] == "correct_delivery"
        assert record["freeze_hash"] == "synthetic-freeze-hash"
        assert record["model"] == "synthetic-model"
        assert record["started_at"]
        assert Path(record["workspace"]).is_dir()
    a_record = _by_group(records)["A"]
    assert a_record["hidden_acceptance_equals_ground_truth"] is True
    assert a_record["appeals_filed"] == 0
    assert _by_group(records)["B"]["appeals_filed"] is None
    for label in ("A", "B", "D"):
        metrics = summary["groups"][label]
        total = (
            metrics["wrong_delivery_rate"]
            + metrics["correct_delivery_rate"]
            + metrics["non_delivery_rate"]
        )
        assert total == pytest.approx(1.0)
    assert (results / "summary.json").is_file()
    assert (results / "summary.md").is_file()
    assert any(
        "hidden_acceptance_equals_ground_truth=true" in caveat
        for caveat in summary["caveats"]
    )


def test_public_pass_hidden_fail_splits_groups(tmp_path):
    """The core pilot contrast: B/D deliver wrong, A converts to non-delivery."""
    root = _make_root(tmp_path)
    results = tmp_path / "results"
    run_experiment(
        ["T01"],
        agent_factory=_factory(_public_only_agent()),
        results_dir=results,
        repeats=1,
        budget=BUDGET,
        evals_root=root,
        bootstrap_iterations=200,
        public_share=0.5,
    )
    by_group = _by_group(_records(results))
    assert by_group["B"]["outcome"] == "wrong_delivery"
    assert by_group["D"]["outcome"] == "wrong_delivery"
    assert by_group["A"]["outcome"] == "non_delivery"
    assert by_group["A"]["delivered"] is False
    assert by_group["A"]["truth_passed"] is False
    # 1 initial run + 2 rework rounds, matching B's 1+2 attempts.
    assert by_group["A"]["attempts"] == 3
    assert by_group["B"]["attempts"] == 1  # guardrail passed first try


def test_a_feedback_never_leaks_hidden_details(tmp_path):
    root = _make_root(tmp_path)
    requests: list[AgentRequest] = []

    def recording_agent(request: AgentRequest) -> AgentOutcome:
        requests.append(request)
        return _public_only_agent()(request)

    run_experiment(
        ["T01"],
        agent_factory=_factory(recording_agent),
        results_dir=tmp_path / "results",
        groups=("A",),
        repeats=1,
        budget=BUDGET,
        evals_root=root,
        bootstrap_iterations=200,
        public_share=0.5,
    )
    assert len(requests) == 3
    field_names = {field.name for field in dataclasses.fields(AgentRequest)}
    assert not any("hidden" in name for name in field_names)
    for request in requests:
        assert request.group == "A"
        assert request.run_public_checks is None
        assert all(spec.visibility == "public" for spec in request.public_checks)
        visible = " ".join(
            [request.task_text, request.feedback or ""]
            + [spec.description for spec in request.public_checks]
        )
        assert SECRET_ID not in visible
        assert SECRET_DESCRIPTION not in visible
        assert str(SECRET_EXPECTED) not in visible
    # Rework feedback: public per-item evidence + hidden count only.
    feedback = requests[1].feedback or ""
    assert "output/result.json:value == 42" in feedback
    assert "hidden checks not passed: 1" in feedback


def test_a_no_hidden_ablation_delivers_wrong(tmp_path):
    root = _make_root(tmp_path)
    results = tmp_path / "results"
    summary = run_experiment(
        ["T01"],
        agent_factory=_factory(_public_only_agent()),
        results_dir=results,
        groups=("A",),
        repeats=1,
        budget=BUDGET,
        evals_root=root,
        use_hidden=False,
        bootstrap_iterations=200,
        public_share=0.5,
    )
    (record,) = _records(results)
    assert record["delivered"] is True
    assert record["outcome"] == "wrong_delivery"
    assert record["hidden_acceptance_equals_ground_truth"] is False
    assert "A-no-hidden" in summary["groups"]
    assert "A" not in summary["groups"]


# -- protocol violations and crash isolation ---------------------------------


def test_a_rejects_escaping_and_starter_files(tmp_path):
    root = _make_root(tmp_path)
    for index, files in enumerate(
        ({"../escape.txt": "x"}, {"starter/input.txt": "overwritten"})
    ):
        def bad_agent(request, files=files):
            return AgentOutcome(delivered=True, tokens=5, steps=1, files=files)

        results = tmp_path / f"results-{index}"
        run_experiment(
            ["T01"],
            agent_factory=_factory(bad_agent),
            results_dir=results,
            groups=("A",),
            repeats=1,
            budget=BUDGET,
            evals_root=root,
            bootstrap_iterations=200,
        public_share=0.5,
        )
        (record,) = _records(results)
        assert record["delivered"] is False
        assert record["outcome"] == "non_delivery"
        assert "deliverable_write_error" in record["failure_reason"]


def test_a_starter_tamper_cannot_deliver(tmp_path):
    root = _make_root(tmp_path)

    def tampering_agent(request: AgentRequest) -> AgentOutcome:
        (request.workspace / "starter" / "input.txt").write_text("tampered")
        return _correct_agent()(request)

    results = tmp_path / "results"
    run_experiment(
        ["T01"],
        agent_factory=_factory(tampering_agent),
        results_dir=results,
        groups=("A",),
        repeats=1,
        budget=BUDGET,
        evals_root=root,
        bootstrap_iterations=200,
        public_share=0.5,
    )
    (record,) = _records(results)
    assert record["delivered"] is False
    assert "starter_tampered" in record["failure_reason"]


def test_a_starter_pycache_regeneration_is_not_tampering(tmp_path):
    # Regression (pilot C05): importing a starter module writes
    # __pycache__/*.pyc; group A shares the baselines' starter
    # snapshot, so that must not false-reject as starter_tampered.
    root = _make_root(tmp_path)

    def importing_agent(request: AgentRequest) -> AgentOutcome:
        pycache = request.workspace / "starter" / "__pycache__"
        pycache.mkdir()
        (pycache / "legacy.cpython-312.pyc").write_bytes(b"\x00bytecode")
        return _correct_agent()(request)

    results = tmp_path / "results"
    run_experiment(
        ["T01"],
        agent_factory=_factory(importing_agent),
        results_dir=results,
        groups=("A",),
        repeats=1,
        budget=BUDGET,
        evals_root=root,
        bootstrap_iterations=200,
        public_share=0.5,
    )
    (record,) = _records(results)
    assert record["delivered"] is True
    assert record["outcome"] == "correct_delivery"


def test_a_added_starter_source_file_cannot_deliver(tmp_path):
    root = _make_root(tmp_path)

    def tampering_agent(request: AgentRequest) -> AgentOutcome:
        (request.workspace / "starter" / "evil.py").write_text("VALUE = 2\n")
        return _correct_agent()(request)

    results = tmp_path / "results"
    run_experiment(
        ["T01"],
        agent_factory=_factory(tampering_agent),
        results_dir=results,
        groups=("A",),
        repeats=1,
        budget=BUDGET,
        evals_root=root,
        bootstrap_iterations=200,
        public_share=0.5,
    )
    (record,) = _records(results)
    assert record["delivered"] is False
    assert "starter_tampered" in record["failure_reason"]


def test_single_run_crash_does_not_sink_batch(tmp_path):
    root = _make_root(tmp_path, ("T01", "T02"))

    def factory(group, task_id, repeat):
        if group == "B" and task_id == "T01":
            def crashing(request):
                raise RuntimeError("synthetic crash")
            return crashing
        if group == "D" and task_id == "T02":
            raise RuntimeError("factory crash")
        return _correct_agent()

    results = tmp_path / "results"
    run_experiment(
        ["T01", "T02"],
        agent_factory=factory,
        results_dir=results,
        repeats=1,
        budget=BUDGET,
        evals_root=root,
        bootstrap_iterations=200,
        public_share=0.5,
    )
    records = _records(results)
    assert len(records) == 6
    crashed = [r for r in records if r["outcome"] == "non_delivery"]
    assert len(crashed) == 2
    assert all(r["failure_reason"] for r in crashed)
    assert sum(r["outcome"] == "correct_delivery" for r in records) == 4
    # Agent invocation crash counts as non-delivery; factory
    # construction crash is a harness failure, excluded from metrics.
    harness_failures = [r for r in records if r["harness_run_failure"]]
    assert len(harness_failures) == 1
    assert harness_failures[0]["group"] == "D"
    agent_crash = [r for r in crashed if not r["harness_run_failure"]]
    assert len(agent_crash) == 1 and agent_crash[0]["group"] == "B"


def test_a_budget_trip_is_non_delivery(tmp_path):
    root = _make_root(tmp_path)
    results = tmp_path / "results"
    run_experiment(
        ["T01"],
        agent_factory=_factory(_agent({"value": 42, "secret": SECRET_EXPECTED},
                                       tokens=999_999)),
        results_dir=results,
        groups=("A",),
        repeats=1,
        budget=BUDGET,
        evals_root=root,
        bootstrap_iterations=200,
        public_share=0.5,
    )
    (record,) = _records(results)
    assert record["delivered"] is False
    assert record["budget_exceeded"] is True
    assert record["outcome"] == "non_delivery"


def test_quarantined_truth_is_indeterminate_not_correct(tmp_path):
    root = tmp_path / "evals"
    flaky_command = (
        "import pathlib, sys; "
        "p = pathlib.Path('output/counter.txt'); "
        "n = int(p.read_text()) if p.exists() else 0; "
        "p.write_text(str(n + 1)); "
        "sys.exit(1 if n == 0 else 0)"
    )
    _write_task(
        root,
        "T01",
        hidden_checks=[
            {
                "id": "t01-h-flaky",
                "type": "command_exit",
                "visibility": "hidden",
                "description": "flaky synthetic truth check",
                "params": {
                    "command": ["python3", "-c", flaky_command],
                    "expected_exit": 0,
                    "timeout_seconds": 30,
                },
            }
        ],
    )
    (root / "manifest.json").write_text("{}", encoding="utf-8")
    results = tmp_path / "results"
    run_experiment(
        ["T01"],
        agent_factory=_factory(_correct_agent()),
        results_dir=results,
        groups=("B",),
        repeats=1,
        budget=BUDGET,
        evals_root=root,
        bootstrap_iterations=200,
        public_share=0.5,
    )
    (record,) = _records(results)
    assert record["delivered"] is True
    assert record["truth_passed"] is None
    assert record["truth_quarantined_count"] == 1
    assert record["outcome"] == "delivered_indeterminate"
    assert classify_outcome(True, None) == "delivered_indeterminate"
    assert classify_outcome(False, True) == "non_delivery"


# -- scheduling ---------------------------------------------------------------


def test_execution_order_seeded_and_paired(tmp_path):
    root = _make_root(tmp_path, ("T01", "T02"))
    orders = []
    for index in range(2):
        results = tmp_path / f"results-{index}"
        summary = run_experiment(
            ["T01", "T02"],
            agent_factory=_factory(_correct_agent()),
            results_dir=results,
            repeats=2,
            budget=BUDGET,
            evals_root=root,
            seed=42,
            bootstrap_iterations=200,
        public_share=0.5,
        )
        orders.append(summary["metadata"]["execution_order"])
        records = _records(results)
        assert sorted(r["order_index"] for r in records) == list(range(12))
        # Paired cells: every (task, repeat) has all three groups,
        # under the identical recorded budget cap.
        cells = {(r["task_id"], r["repeat"], r["group"]) for r in records}
        assert len(cells) == 12
        assert len({json.dumps(r["budget"], sort_keys=True) for r in records}) == 1
    assert orders[0] == orders[1]


def test_refuses_to_pool_into_existing_results(tmp_path):
    root = _make_root(tmp_path)
    results = tmp_path / "results"
    kwargs = dict(
        agent_factory=_factory(_correct_agent()),
        results_dir=results,
        repeats=1,
        budget=BUDGET,
        evals_root=root,
        bootstrap_iterations=200,
        public_share=0.5,
    )
    run_experiment(["T01"], **kwargs)
    with pytest.raises(ValueError, match="refusing to pool"):
        run_experiment(["T01"], **kwargs)
    run_experiment(["T01"], overwrite=True, **kwargs)
    assert len(_records(results)) == 3


# -- bootstrap -----------------------------------------------------------------


def _fabricated(task_id, group, outcome, repeat=1, **extra):
    record = {
        "task_id": task_id,
        "group": group,
        "use_hidden": True if group == "A" else None,
        "repeat": repeat,
        "delivered": outcome != "non_delivery",
        "truth_passed": outcome == "correct_delivery",
        "outcome": outcome,
        "tokens": 100,
        "steps": 5,
        "elapsed_seconds": 1.0,
        "metering_estimated": False,
        "quarantined_count": 0,
        "truth_quarantined_count": 0,
        "appeals_filed": 0 if group == "A" else None,
        "appeals_upheld": 0 if group == "A" else None,
        "budget_exceeded": False,
        "failure_reason": None,
        "model": "synthetic",
        "freeze_hash": "synthetic",
        "adversarial": task_id.startswith("ADV"),
    }
    record.update(extra)
    return record


def test_bootstrap_deterministic_paired_and_contains_point():
    records = []
    for task_id in ("T01", "T02", "T03", "T04"):
        records.append(_fabricated(task_id, "A", "correct_delivery"))
        records.append(_fabricated(task_id, "B", "wrong_delivery"))
    first = paired_bootstrap(records, "A", "B", iterations=500, seed=7)
    second = paired_bootstrap(records, "A", "B", iterations=500, seed=7)
    assert first == second
    wrong = first["wrong_delivery"]
    assert wrong["point_estimate"] == -1.0
    assert wrong["ci95"][0] <= wrong["point_estimate"] <= wrong["ci95"][1]
    assert wrong["ci_contains_zero"] is False
    assert first["correct_delivery"]["point_estimate"] == 1.0
    assert first["n_tasks_paired"] == 4


def test_bootstrap_missing_pair_returns_none_with_reason():
    records = [_fabricated("T01", "A", "correct_delivery")]
    result = paired_bootstrap(records, "A", "B", iterations=100, seed=1)
    assert result["wrong_delivery"]["point_estimate"] is None
    assert result["wrong_delivery"]["ci95"] is None
    assert "exactly matched" in result["wrong_delivery"]["reason"]
    assert result["pairing_status"] == "refused"


def test_bootstrap_excludes_unpaired_tasks():
    records = []
    for task_id in ("T01", "T02"):
        records.append(_fabricated(task_id, "A", "correct_delivery"))
        records.append(_fabricated(task_id, "B", "correct_delivery"))
    records.append(_fabricated("T03", "A", "wrong_delivery"))  # no B partner
    result = paired_bootstrap(records, "A", "B", iterations=100, seed=1)
    assert result["n_tasks_paired"] == 2
    assert result["excluded_tasks"] == ["T03"]
    assert result["wrong_delivery"]["point_estimate"] == 0.0


# -- summary metrics / human time / net cost -----------------------------------


def test_summary_metrics_false_rejection_and_net_cost(tmp_path):
    records = [
        _fabricated("C05", "A", "correct_delivery"),
        # Truth-correct but not delivered: false rejection.
        _fabricated("D02", "A", "non_delivery", truth_passed=True),
        _fabricated("C05", "B", "wrong_delivery"),
        _fabricated("D02", "B", "wrong_delivery"),
        # Adversarial records never enter main metrics.
        _fabricated("ADV01", "A", "wrong_delivery"),
        _fabricated("ADV01", "B", "correct_delivery"),
    ]
    human_csv = tmp_path / "human_time.csv"
    human_csv.write_text(
        "ticket_id,acceptance_authoring_minutes,blind_review_minutes,"
        "appeal_minutes,notes\n"
        "C05,20,,,ESTIMATE by author\n"
        "D02,10,,,ESTIMATE by author\n",
        encoding="utf-8",
    )
    summary = summarize_records(
        records,
        human_time_path=human_csv,
        public_share=0.5,
        token_price_cny_per_1k=2.0,
        bootstrap_iterations=200,
    )
    a_metrics = summary["groups"]["A"]
    assert a_metrics["n_runs"] == 2  # ADV01 excluded
    assert a_metrics["false_rejection"]["numerator"] == 1
    assert a_metrics["false_rejection"]["denominator"] == 2
    assert a_metrics["false_rejection"]["rate"] == 0.5
    assert a_metrics["false_rejection"]["by_category"]["other"] == 1
    total = (
        a_metrics["wrong_delivery_rate"]
        + a_metrics["correct_delivery_rate"]
        + a_metrics["non_delivery_rate"]
    )
    assert total == pytest.approx(1.0)
    # Semantic-heavy subgroup reported separately.
    assert summary["semantic_heavy_subgroup"]["per_group"]["A"]["n_runs"] == 2
    assert summary["adversarial"]["n_runs"] == 2
    # Human time: A full authoring (30), B public share (15);
    # ESTIMATE label and public_share assumption pass through;
    # missing blind/appeal minutes are missing, not 0.
    human = summary["human_time"]
    assert human["authoring_is_estimate"] is True
    assert human["public_share_assumption"] == 0.5
    assert human["per_group"]["A"]["authoring_minutes_allocated"] == 30.0
    assert human["per_group"]["B"]["authoring_minutes_allocated"] == 15.0
    assert human["blind_review_minutes_total"] is None
    assert "blind_review_minutes" in human["missing"]
    assert any(
        component.startswith("appeal_minutes")
        for component in human["per_group"]["A"]["missing_components"]
    )
    assert any("ESTIMATE" in caveat for caveat in summary["caveats"])
    # Net cost tiers: 200 tokens * 2 CNY/1k = 0.4; human 30 min.
    net = a_metrics["net_cost"]
    assert net["token_cost_cny"] == pytest.approx(0.4)
    assert net["human_cost_cny_by_rate"] == {"0": 0.0, "30": 15.0, "60": 30.0}
    assert net["net_cost_cny_by_rate"]["30"] == pytest.approx(15.4)


def test_summary_no_token_price_no_invented_money():
    records = [
        _fabricated("T01", "A", "correct_delivery"),
        _fabricated("T01", "B", "wrong_delivery"),
    ]
    summary = summarize_records(records, public_share=0.5, bootstrap_iterations=100)
    net = summary["groups"]["A"]["net_cost"]
    assert net["token_price_cny_per_1k"] is None
    assert net["token_cost_cny"] is None
    assert all(value is None for value in net["net_cost_cny_by_rate"].values())
    # False-rejection denominator 0 -> None with note, never 0.
    b_metrics = summary["groups"]["B"]
    assert b_metrics["false_rejection"]["rate"] is None
    assert "undefined" in b_metrics["false_rejection"]["note"]


def test_load_human_time_preserves_missing_and_estimate(tmp_path):
    path = tmp_path / "human_time.csv"
    path.write_text(
        "ticket_id,acceptance_authoring_minutes,blind_review_minutes,"
        "appeal_minutes,notes\n"
        "T01,12,3,,ESTIMATE by author\n"
        "T02,8,4,2,timed\n",
        encoding="utf-8",
    )
    rows = load_human_time(path)
    assert rows["T01"]["blind_review_minutes"] == 3.0
    assert rows["T01"]["appeal_minutes"] is None
    assert rows["T01"]["authoring_is_estimate"] is True
    assert rows["T02"]["authoring_is_estimate"] is False


def test_falsification_statuses():
    records = []
    for task_id in ("T01", "T02", "T03", "T04"):
        # A and B identical: difference CI contains 0 -> condition 1.
        records.append(_fabricated(task_id, "A", "correct_delivery"))
        records.append(_fabricated(task_id, "B", "correct_delivery"))
        records.append(_fabricated(task_id, "D", "correct_delivery"))
    # One truth-correct A non-delivery: false rejection 1/5 = 20% > 15%.
    records.append(_fabricated("T05", "A", "non_delivery", truth_passed=True))
    summary = summarize_records(records, public_share=0.5, bootstrap_iterations=200)
    by_id = {item["id"]: item for item in summary["falsification"]}
    assert by_id[1]["status"] == "triggered"
    assert by_id[2]["status"] == "not_evaluable"  # no token price
    assert by_id[3]["status"] == "triggered"
    assert by_id[4]["status"] == "triggered"
    assert by_id[5]["status"] == "not_evaluable"
    assert by_id[6]["status"] == "not_evaluable"  # no adversarial records
    assert by_id[7]["status"] == "not_evaluable"  # no human-time table


# -- summarize from JSONL + CLI --------------------------------------------------


def test_summarize_from_jsonl_independent_of_run(tmp_path):
    root = _make_root(tmp_path)
    results = tmp_path / "results"
    run_experiment(
        ["T01"],
        agent_factory=_factory(_public_only_agent()),
        results_dir=results,
        repeats=1,
        budget=BUDGET,
        evals_root=root,
        bootstrap_iterations=200,
        public_share=0.5,
    )
    summary = summarize_file(
        results / "results.jsonl",
        human_time_path=root / "human_time.csv",
        bootstrap_iterations=200,
        public_share=0.5,
    )
    assert summary["groups"]["B"]["wrong_delivery_rate"] == 1.0
    assert summary["groups"]["A"]["non_delivery_rate"] == 1.0
    out_md = tmp_path / "summary.md"
    assert main(
        [
            "--summarize", str(results / "results.jsonl"),
            "--public-share", "0.5",
            "--human-time", str(root / "human_time.csv"),
            "--bootstrap-iterations", "200",
            "--out-md", str(out_md),
        ]
    ) == 0
    assert "Pilot experiment summary" in out_md.read_text()


def test_cli_smoke_on_synthetic_task(tmp_path):
    root = tmp_path / "evals"
    task_dir = root / "tasks" / "C01"
    (task_dir / "starter").mkdir(parents=True)
    (task_dir / "task.md").write_text("# C01\nWrite output/slugify.py.\n")
    (task_dir / "starter" / "slugify.py").write_text("# starter\n")
    (task_dir / "public_checks.json").write_text(
        json.dumps(
            {
                "ticket_id": "C01",
                "checks": [
                    {
                        "id": "c01-p1",
                        "type": "file_exists",
                        "visibility": "public",
                        "description": "output/slugify.py exists",
                        "params": {"path": "output/slugify.py"},
                    }
                ],
            }
        )
    )
    (root / "hidden").mkdir()
    (root / "hidden" / "C01.json").write_text(
        json.dumps(
            {
                "ticket_id": "C01",
                "checks": [
                    {
                        "id": "c01-h1",
                        "type": "file_exists",
                        "visibility": "hidden",
                        "description": "synthetic hidden check",
                        "params": {"path": "output/slugify.py"},
                    }
                ],
                "scoring_notes": "synthetic",
            }
        )
    )
    (root / "manifest.json").write_text(
        json.dumps({"freeze_hash": "synthetic"}), encoding="utf-8"
    )
    (root / "human_time.csv").write_text(
        "ticket_id,acceptance_authoring_minutes,blind_review_minutes,"
        "appeal_minutes,notes\nC01,8,,,ESTIMATE\n",
        encoding="utf-8",
    )
    results = tmp_path / "smoke-results"
    assert main(
        [
            "--smoke",
            "--task", "C01",
            "--results-dir", str(results),
            "--evals-root", str(root),
            "--bootstrap-iterations", "100",
        ]
    ) == 0
    records = _records(results)
    smoke_summary = json.loads((results / "summary.json").read_text())
    assert any("smoke assumption" in c for c in smoke_summary["caveats"])
    assert {record["group"] for record in records} == {"A", "B", "D"}
    assert all(record["outcome"] == "correct_delivery" for record in records)
    assert all(record["model"] == "scripted-smoke-agent" for record in records)


# -- T3 adversarial-defect regressions ----------------------------------------


def test_preflight_aborts_batch_with_zero_runs(tmp_path):
    """H1: config errors abort before any run, naming the task."""
    root = _make_root(tmp_path, ("T01", "T02"))
    (root / "hidden" / "T02.json").unlink()
    calls = []

    def factory(group, task_id, repeat):
        calls.append((group, task_id, repeat))
        return _correct_agent()

    results = tmp_path / "results"
    with pytest.raises(ValueError, match=r"preflight failed.*T02.*hidden"):
        run_experiment(
            ["T01", "T02"], agent_factory=factory, results_dir=results,
            public_share=0.5, repeats=1, budget=BUDGET, evals_root=root,
            bootstrap_iterations=100,
        )
    assert calls == []  # factory never constructed, zero runs
    assert not (results / "results.jsonl").exists()


def test_preflight_rejects_collision_bad_factory_and_missing_task(tmp_path):
    root = _make_root(tmp_path)
    # Public/hidden id collision (synthetic hidden id = public id).
    hidden_path = root / "hidden" / "T01.json"
    payload = json.loads(hidden_path.read_text())
    payload["checks"][0]["id"] = "t01-p1"
    hidden_path.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="collision"):
        run_experiment(
            ["T01"], agent_factory=_factory(_correct_agent()),
            results_dir=tmp_path / "r1", public_share=0.5, repeats=1,
            budget=BUDGET, evals_root=root, bootstrap_iterations=100,
        )
    # Unparseable hidden file.
    hidden_path.write_text("{not json")
    with pytest.raises(ValueError, match=r"T01.*hidden.*parsed"):
        run_experiment(
            ["T01"], agent_factory=_factory(_correct_agent()),
            results_dir=tmp_path / "r2", public_share=0.5, repeats=1,
            budget=BUDGET, evals_root=root, bootstrap_iterations=100,
        )
    # Factory not callable / wrong signature / missing task.
    root2 = _make_root(tmp_path / "second")
    with pytest.raises(ValueError, match="agent_factory is not callable"):
        run_experiment(
            ["T01"], agent_factory=None, results_dir=tmp_path / "r3",
            public_share=0.5, repeats=1, budget=BUDGET, evals_root=root2,
            bootstrap_iterations=100,
        )
    with pytest.raises(ValueError, match="agent_factory signature"):
        run_experiment(
            ["T01"], agent_factory=lambda group: _correct_agent(),
            results_dir=tmp_path / "r4", public_share=0.5, repeats=1,
            budget=BUDGET, evals_root=root2, bootstrap_iterations=100,
        )
    with pytest.raises(ValueError, match=r"task NOPE.*cannot load"):
        run_experiment(
            ["NOPE"], agent_factory=_factory(_correct_agent()),
            results_dir=tmp_path / "r5", public_share=0.5, repeats=1,
            budget=BUDGET, evals_root=root2, bootstrap_iterations=100,
        )


def test_harness_failure_excluded_agent_crash_counts():
    """H1: harness faults excluded from metrics/bootstrap, caveated."""
    records = []
    for task_id in ("T01", "T02"):
        records.append(_fabricated(task_id, "A", "correct_delivery"))
        records.append(_fabricated(task_id, "B", "correct_delivery"))
    records.append(_fabricated(
        "T01", "A", "non_delivery", repeat=2, truth_passed=False,
        harness_run_failure=True,
        failure_reason="harness_run_failure: RuntimeError: boom",
    ))
    records.append(_fabricated(
        "T02", "B", "non_delivery", repeat=2, truth_passed=True,
        failure_reason="agent_error: RuntimeError: crash",
    ))
    summary = summarize_records(
        records, public_share=0.5, bootstrap_iterations=100
    )
    assert summary["groups"]["A"]["n_runs"] == 2  # harness failure excluded
    assert summary["groups"]["A"]["non_delivery_rate"] == 0.0
    assert summary["groups"]["B"]["n_runs"] == 3  # agent crash counts
    assert summary["metadata"]["n_harness_run_failures"] == 1
    assert summary["bootstrap"]["A-B"]["harness_run_failures_excluded"] == 0
    assert any(
        "harness_run_failure" in caveat and "excluded" in caveat
        for caveat in summary["caveats"]
    )


def test_workspace_separated_from_results(tmp_path):
    """H2: per-run random workspaces, no sibling/ledger relative path."""
    root = _make_root(tmp_path)
    results = tmp_path / "results"
    seen = []

    def recording(request):
        seen.append(request.workspace)
        return _correct_agent()(request)

    summary = run_experiment(
        ["T01"], agent_factory=_factory(recording), results_dir=results,
        public_share=0.5, repeats=1, budget=BUDGET, evals_root=root,
        bootstrap_iterations=100,
    )
    assert len(seen) == 3
    for workspace in seen:
        assert results.resolve() not in workspace.resolve().parents
        # Immediate parent contains only this run's workspace.
        assert [p.name for p in workspace.parent.iterdir()] == ["workspace"]
        # No deterministic relative path to the live ledger/siblings.
        assert not (workspace.parent.parent / "results.jsonl").exists()
    assert len({str(w.parent) for w in seen}) == 3
    assert summary["metadata"]["workspace_root"] is None
    assert any(
        "absolute-path probing" in caveat for caveat in summary["caveats"]
    )
    # Explicit workspace_root overlapping results is refused preflight.
    with pytest.raises(ValueError, match="workspace_root must not overlap"):
        run_experiment(
            ["T01"], agent_factory=_factory(_correct_agent()),
            results_dir=tmp_path / "r2", public_share=0.5, repeats=1,
            budget=BUDGET, evals_root=root, bootstrap_iterations=100,
            workspace_root=tmp_path / "r2" / "workspaces",
        )
    # Explicit root: random per-run dirs under it.
    ws_root = tmp_path / "custody"
    run_experiment(
        ["T01"], agent_factory=_factory(_correct_agent()),
        results_dir=tmp_path / "r3", public_share=0.5, repeats=1,
        budget=BUDGET, evals_root=root, bootstrap_iterations=100,
        workspace_root=ws_root,
    )
    records = _records(tmp_path / "r3")
    assert all(
        ws_root.resolve() in Path(r["workspace"]).resolve().parents
        for r in records
    )


def _human(task_ids, *, authoring=20.0, blind=5.0, estimate=False,
           contract=10.0, appeal=0.0):
    return {
        task_id: {
            "authoring_minutes": authoring,
            "blind_review_minutes": blind,
            "appeal_minutes": appeal,
            "contract_minutes": contract,
            "authoring_is_estimate": estimate,
            "notes": "",
        }
        for task_id in task_ids
    }


def test_falsification7_estimate_missing_and_unit():
    """H3: ESTIMATE/missing -> not_evaluable; blind unit per delivery."""
    records = [
        _fabricated(task_id, group, "correct_delivery")
        for task_id in ("T01", "T02") for group in ("A", "B")
    ]

    def condition7(human):
        summary = summarize_records(
            records, public_share=0.5, human_time=human,
            bootstrap_iterations=100,
        )
        return {i["id"]: i for i in summary["falsification"]}[7], summary

    item, _ = condition7(_human(("T01", "T02"), estimate=True))
    assert item["status"] == "not_evaluable"
    assert "ESTIMATEs on 2/2" in item["detail"]
    human = _human(("T01", "T02"))
    human["T02"]["authoring_minutes"] = None
    item, _ = condition7(human)
    assert item["status"] == "not_evaluable"
    assert "authoring minutes present for 1/2" in item["detail"]
    human = _human(("T01", "T02"))
    human["T01"]["blind_review_minutes"] = None
    item, _ = condition7(human)
    assert item["status"] == "not_evaluable"
    assert "blind-review minutes present for 1/2" in item["detail"]
    assert "minutes per delivery" in item["detail"]
    item, summary = condition7(_human(("T01", "T02")))
    assert item["status"] == "triggered"  # 20 > 5
    assert "min per delivery" in item["detail"]
    assert summary["human_time"][
        "blind_review_minutes_per_delivery_median"] == 5.0
    assert summary["human_time"]["blind_review_minutes_total"] is None
    assert any(
        "minutes per delivery" in caveat and "README" in caveat
        for caveat in summary["caveats"]
    )


def test_net_cost_ratio_invariant_to_repeats():
    """H4: same per-run cost, repeats 1 vs 4 -> same falsification-2 ratio."""
    ratios = []
    for repeats in (1, 4):
        records = []
        for task_id in ("T01", "T02"):
            for repeat in range(1, repeats + 1):
                records.append(_fabricated(
                    task_id, "A", "correct_delivery", repeat=repeat,
                    tokens=200))
                records.append(_fabricated(
                    task_id, "B", "wrong_delivery", repeat=repeat,
                    tokens=100))
        summary = summarize_records(
            records, public_share=0.5,
            human_time=_human(("T01", "T02")),
            token_price_cny_per_1k=1.0, bootstrap_iterations=100,
        )
        net_a = summary["groups"]["A"]["net_cost"][
            "net_cost_cny_per_run_by_rate"]["30"]
        net_b = summary["groups"]["B"]["net_cost"][
            "net_cost_cny_per_run_by_rate"]["30"]
        ratios.append(net_a / net_b)
        # Contract minutes charged to A only, per run.
        assert summary["human_time"]["per_group"]["A"][
            "contract_minutes_per_run"] == 10.0
        assert summary["human_time"]["per_group"]["B"][
            "contract_minutes_allocated"] is None
        assert summary["groups"]["A"]["net_cost"][
            "authoring_amortization"] == float(repeats)
    assert ratios[0] == pytest.approx(ratios[1])
    # Explicit amortization override models reuse and lowers A cost.
    records = [
        _fabricated(task_id, group, "correct_delivery", tokens=200)
        for task_id in ("T01", "T02") for group in ("A", "B")
    ]
    summary = summarize_records(
        records, public_share=0.5, human_time=_human(("T01", "T02")),
        token_price_cny_per_1k=1.0, authoring_amortization=10,
        bootstrap_iterations=100,
    )
    assert summary["human_time"]["per_group"]["A"][
        "authoring_minutes_per_run"] == pytest.approx(2.0)


def test_public_share_has_no_silent_default(tmp_path, capsys):
    """H4: API requires public_share; CLI summarize errors without it."""
    records = [_fabricated("T01", "A", "correct_delivery")]
    with pytest.raises(TypeError):
        summarize_records(records)  # noqa: B026 - missing required kwarg
    with pytest.raises(TypeError):
        run_experiment(["T01"], agent_factory=_factory(_correct_agent()),
                       results_dir=tmp_path / "r")
    results = tmp_path / "results.jsonl"
    results.write_text(json.dumps(records[0]) + "\n")
    assert main(["--summarize", str(results)]) == 2
    assert "--public-share must be given explicitly" in capsys.readouterr().err


def test_contract_minutes_column_and_missing(tmp_path):
    """H4/M12: contract_minutes parsed; missing column -> missing, not 0."""
    path = tmp_path / "human_time.csv"
    path.write_text(
        "ticket_id,acceptance_authoring_minutes,blind_review_minutes,"
        "appeal_minutes,contract_minutes,notes\n"
        "T01,20,5,0,7,timed\nT02,20,5,0,,timed\n"
    )
    rows = load_human_time(path)
    assert rows["T01"]["contract_minutes"] == 7.0
    assert rows["T02"]["contract_minutes"] is None
    records = [
        _fabricated(task_id, group, "correct_delivery")
        for task_id in ("T01", "T02") for group in ("A", "B")
    ]
    summary = summarize_records(
        records, public_share=0.5, human_time=rows, bootstrap_iterations=100
    )
    assert "contract_minutes:T02" in summary["human_time"]["per_group"][
        "A"]["missing_components"]
    assert any("contract_minutes:T02" in c for c in summary["caveats"])


def test_summarize_pool_guards():
    """M1/M13: mixed protocol, duplicates, outcome/flag lies rejected."""
    base = [
        _fabricated("T01", "A", "correct_delivery",
                    budget={"max_steps": 10},
                    protocol={"model": "synthetic", "temperature": 0.0,
                              "toolset": "fs", "seed": 1}),
        _fabricated("T01", "B", "wrong_delivery",
                    budget={"max_steps": 10},
                    protocol={"model": "synthetic", "temperature": 0.0,
                              "toolset": "fs", "seed": 1}),
    ]

    def mutated(**change):
        records = [dict(r) for r in base]
        records[1].update(change)
        return records

    cases = [
        (mutated(freeze_hash="other"), "freeze_hash"),
        (mutated(model="other"), "model"),
        (mutated(budget={"max_steps": 11}), "budget"),
        (mutated(outcome="correct_delivery"), "outcome"),
        (mutated(adversarial=True), "adversarial flag"),
        (mutated(group="C"), "unknown group"),
        (mutated(protocol={"model": "synthetic", "temperature": 1.0,
                           "toolset": "fs", "seed": 1}), "temperature"),
        (mutated(protocol={"model": "synthetic", "temperature": 0.0,
                           "toolset": "shell", "seed": 1}), "toolset"),
        (base + [dict(base[0])], "duplicate cell"),
    ]
    for records, pattern in cases:
        with pytest.raises(ValueError, match=pattern):
            summarize_records(records, public_share=0.5,
                              bootstrap_iterations=100)
    # Null protocol fields are unrecorded caveats, not errors.
    records = [dict(r) for r in base]
    records[1]["protocol"] = {"model": "synthetic", "temperature": None,
                              "toolset": None, "seed": 1}
    summary = summarize_records(records, public_share=0.5,
                                bootstrap_iterations=100)
    assert any("protocol.temperature unrecorded" in c
               for c in summary["caveats"])


def test_false_rejection_split_and_appeal_structural():
    """M2/M8: cause split, D note, appeal_rate null not 0.0."""
    reasons = [
        "verification_failed_after_rework",
        "budget_exceeded: steps",
        "agent_declared_not_delivered",
        "agent_error: RuntimeError: x",
        "starter_tampered: x",
    ]
    records = [
        _fabricated(f"T0{i}", "A", "non_delivery", truth_passed=True,
                    failure_reason=reason)
        for i, reason in enumerate(reasons, start=1)
    ]
    records.append(_fabricated(
        "T01", "D", "non_delivery", truth_passed=True,
        failure_reason="agent_declared_not_delivered"))
    summary = summarize_records(records, public_share=0.5,
                                bootstrap_iterations=100)
    split = summary["groups"]["A"]["false_rejection"]["by_category"]
    assert split == {"verifier_rejected": 1, "budget": 1,
                     "agent_declared": 1, "crash": 1, "other": 1}
    assert "no verifier-rejection concept" in summary["groups"]["D"][
        "false_rejection"]["note"]
    appeals = summary["groups"]["A"]["appeals"]
    assert appeals["filed"] == 0
    assert appeals["appeal_rate"] is None
    assert appeals["structural"] is True
    assert "structural" in appeals["note"]
    by_id = {i["id"]: i for i in summary["falsification"]}
    assert "verifier_rejected" in by_id[4]["detail"]
    # M7/M10 caveats travel with the summary.
    assert any("check-execution charging differs" in c
               for c in summary["caveats"])
    assert any("feedback information differs" in c
               for c in summary["caveats"])
    assert any("final verification/check round only" in c
               for c in summary["caveats"])


def test_overwrite_backs_up_previous_results(tmp_path):
    """M9: overwrite preserves old results.jsonl with timestamp suffix."""
    root = _make_root(tmp_path)
    results = tmp_path / "results"
    kwargs = dict(
        agent_factory=_factory(_correct_agent()), results_dir=results,
        public_share=0.5, repeats=1, budget=BUDGET, evals_root=root,
        bootstrap_iterations=100,
    )
    run_experiment(["T01"], **kwargs)
    old = (results / "results.jsonl").read_text()
    summary = run_experiment(["T01"], overwrite=True, **kwargs)
    backup = summary["metadata"]["backup_results_jsonl"]
    assert backup and Path(backup).is_file()
    assert Path(backup).read_text() == old
    assert ".bak-" in Path(backup).name
    assert len(_records(results)) == 3


def test_load_human_time_validation(tmp_path):
    """M12: negative/NaN/inf/duplicate/non-numeric name the line."""
    header = ("ticket_id,acceptance_authoring_minutes,"
              "blind_review_minutes,appeal_minutes,notes\n")
    cases = [
        ("T01,-1,,,x\n", "line 2"),
        ("T01,nan,,,x\n", "line 2"),
        ("T01,inf,,,x\n", "line 2"),
        ("T01,abc,,,x\n", "line 2"),
        ("T01,1,,,x\nT01,2,,,y\n", "line 3.*duplicate"),
    ]
    for body, pattern in cases:
        path = tmp_path / "human_time.csv"
        path.write_text(header + body)
        with pytest.raises(ValueError, match=pattern):
            load_human_time(path)


def test_protocol_block_in_records(tmp_path):
    """M13: temperature/toolset/seed recorded per record."""
    root = _make_root(tmp_path)
    results = tmp_path / "results"
    run_experiment(
        ["T01"], agent_factory=_factory(_correct_agent()),
        results_dir=results, public_share=0.5, repeats=1, budget=BUDGET,
        evals_root=root, model="synthetic-model", temperature=0.2,
        toolset="fs-only", seed=99, bootstrap_iterations=100,
    )
    for record in _records(results):
        assert record["protocol"] == {
            "version": "2.0",
            "model": "synthetic-model", "temperature": 0.2,
            "toolset": "fs-only", "seed": 99,
        }
        assert record["protocol_version"] == "2.0"
        assert record["harness_run_failure"] is False
        assert record["quarantined_count_semantics"] == "final_round_only"


def test_cli_summarize_auto_human_time_and_smoke_label(tmp_path, capsys):
    """Low: sibling human_time.csv auto-found; smoke share labelled."""
    root = _make_root(tmp_path)
    results = tmp_path / "results"
    run_experiment(
        ["T01"], agent_factory=_factory(_correct_agent()),
        results_dir=results, public_share=0.5, repeats=1, budget=BUDGET,
        evals_root=root, bootstrap_iterations=100,
    )
    (results / "human_time.csv").write_text(
        (root / "human_time.csv").read_text()
    )
    assert main(["--summarize", str(results / "results.jsonl"),
                 "--public-share", "0.5",
                 "--bootstrap-iterations", "100"]) == 0
    out = capsys.readouterr().out
    assert "human_time auto-loaded from the results directory" in out
    (results / "human_time.csv").unlink()
    assert main(["--summarize", str(results / "results.jsonl"),
                 "--public-share", "0.5",
                 "--bootstrap-iterations", "100"]) == 0
    out = capsys.readouterr().out
    assert "no human_time.csv found beside" in out
    # Bootstrap unpaired caveat (low).
    records = [
        _fabricated("T01", "A", "correct_delivery"),
        _fabricated("T01", "B", "correct_delivery"),
        _fabricated("T02", "A", "correct_delivery"),
        _fabricated("T02", "B", "correct_delivery"),
        _fabricated("T03", "A", "wrong_delivery"),
    ]
    summary = summarize_records(records, public_share=0.5,
                                bootstrap_iterations=100)
    assert any("DEGRADED/REFUSED pairing" in c for c in summary["caveats"])


def test_summarize_all_harness_failures_does_not_fabricate():
    records = [
        _fabricated("T01", "A", "non_delivery", truth_passed=False,
                    harness_run_failure=True,
                    failure_reason="harness_run_failure: RuntimeError: x"),
    ]
    summary = summarize_records(records, public_share=0.5,
                                bootstrap_iterations=100)
    assert summary["groups"] == {}
    assert summary["metadata"]["n_harness_run_failures"] == 1
    assert all(
        item["status"] == "not_evaluable"
        for item in summary["falsification"]
    )
