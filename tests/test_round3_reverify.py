"""Round-3 independent re-verification regressions.

Defects found by adversarial probing beyond the round-3 test cases:
exact_answer unicode digits / double period, usage total mismatch,
report partial tamper (item flip + verification deletion), ablation
repeat-cell coverage, net-benefit gate legs, bootstrap protocol
pooling via the direct entry point.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from evals.harness import PROTOCOL_VERSION, paired_bootstrap, summarize_records
from mikewall import (
    AcceptanceCriterion,
    SimpleCoordinator,
    Worker,
    acceptance_report,
    load_acceptance_report,
)
from mikewall.core.checks import CheckStatus, run_check
from mikewall.core.llm import LLMResponse, MockLLM, OpenAICompatibleClient


def _exact() -> AcceptanceCriterion:
    return AcceptanceCriterion(
        "exact", check_type="exact_answer", params={"expected": 411}
    )


def test_exact_answer_unicode_digits_and_double_period_fail(tmp_path: Path) -> None:
    for output in ("４１１", "411..", "411。。", "答案：不是411"):
        assert run_check(_exact(), tmp_path, output).status is CheckStatus.FAIL
    for output in ("411", "411.", "411。", "answer: 411"):
        assert run_check(_exact(), tmp_path, output).status is CheckStatus.PASS


def test_usage_total_mismatch_is_unknown() -> None:
    response = OpenAICompatibleClient._parse_response(
        {
            "choices": [{"message": {"content": "hi"}}],
            "usage": {
                "prompt_tokens": 5,
                "completion_tokens": 2,
                "total_tokens": 999,
            },
        }
    )
    assert response.usage.known is False
    consistent = OpenAICompatibleClient._parse_response(
        {
            "choices": [{"message": {"content": "hi"}}],
            "usage": {
                "prompt_tokens": 5,
                "completion_tokens": 2,
                "total_tokens": 7,
            },
        }
    )
    assert consistent.usage.known is True


def _failing_report_data() -> dict:
    coordinator = SimpleCoordinator(
        worker=Worker(llm=MockLLM([LLMResponse(content="412")]))
    )
    outcome = coordinator.run_goal("g", [_exact()], auto_rework=False)
    return acceptance_report(outcome, coordinator=coordinator).to_dict()


def test_report_partial_tamper_recomputed_to_fail(tmp_path: Path) -> None:
    data = _failing_report_data()
    # Flip the item and the outcome, leave summary.fail=1 behind.
    tampered = copy.deepcopy(data)
    tampered["criteria"]["public"][0]["status"] = "PASS"
    tampered["outcome"]["passed"] = True
    tampered["outcome"]["verdict"] = "pass"
    path = tmp_path / "tampered.json"
    path.write_text(json.dumps(tampered), encoding="utf-8")
    loaded = load_acceptance_report(path)
    assert loaded.passed is False
    assert loaded.verdict == "fail"

    # Delete the verification section and claim pass.
    tampered2 = copy.deepcopy(data)
    tampered2["verification"] = {}
    tampered2["criteria"]["public"][0]["status"] = "PASS"
    tampered2["outcome"]["passed"] = True
    tampered2["outcome"]["verdict"] = "pass"
    path2 = tmp_path / "tampered2.json"
    path2.write_text(json.dumps(tampered2), encoding="utf-8")
    loaded2 = load_acceptance_report(path2)
    assert loaded2.passed is False
    assert loaded2.verdict == "fail"


def _rec(task, group, repeat=1, **extra):
    record = {
        "task_id": task,
        "group": group,
        "use_hidden": True if group == "A" else None,
        "repeat": repeat,
        "delivered": True,
        "truth_passed": True,
        "outcome": "correct_delivery",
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
        "adversarial": False,
        "protocol_version": PROTOCOL_VERSION,
    }
    record.update(extra)
    return record


def _main(repeats=(1,)):
    return [
        _rec(task, group, repeat=repeat)
        for task in ("T01", "T02")
        for group in ("A", "B", "D")
        for repeat in repeats
    ]


def _ablation(task, repeat=1):
    return _rec(task, "A", repeat=repeat, use_hidden=False)


def test_ablation_coverage_is_per_repeat_cell() -> None:
    subset = summarize_records(
        _main(repeats=(1, 2)) + [_ablation("T01"), _ablation("T02")],
        public_share=0.5,
        bootstrap_iterations=50,
    )
    control = subset["claim_limits"]["mandatory_controls"]["A-no-hidden"]
    assert control["present"] is True
    assert control["covers_all_A_tasks"] is False
    full = summarize_records(
        _main(repeats=(1, 2))
        + [_ablation(task, repeat) for task in ("T01", "T02") for repeat in (1, 2)],
        public_share=0.5,
        bootstrap_iterations=50,
    )
    assert full["claim_limits"]["mandatory_controls"]["A-no-hidden"][
        "covers_all_A_tasks"
    ] is True


def _human():
    return {
        task: {
            "authoring_minutes": 20.0,
            "blind_review_minutes": 5.0,
            "appeal_minutes": 0.0,
            "contract_minutes": 10.0,
            "authoring_is_estimate": False,
            "notes": "timed",
        }
        for task in ("T01", "T02")
    }


def test_net_benefit_gate_needs_price_and_known_metering() -> None:
    no_price = summarize_records(
        _main(), public_share=0.5, human_time=_human(), bootstrap_iterations=50
    )
    assert no_price["claim_limits"]["net_benefit_claim_allowed"] is False
    assert no_price["human_time"]["net_benefit_claim_allowed"] is False
    assert no_price["groups"]["A"]["net_cost"]["net_benefit_claim_allowed"] is False

    estimated = _main()
    for record in estimated:
        record["metering_estimated"] = True
    summary = summarize_records(
        estimated,
        public_share=0.5,
        human_time=_human(),
        token_price_cny_per_1k=1.0,
        bootstrap_iterations=50,
    )
    assert summary["claim_limits"]["net_benefit_claim_allowed"] is False
    by_id = {item["id"]: item for item in summary["falsification"]}
    assert by_id[2]["status"] == "not_evaluable"

    measured = summarize_records(
        _main(),
        public_share=0.5,
        human_time=_human(),
        token_price_cny_per_1k=1.0,
        bootstrap_iterations=50,
    )
    assert measured["claim_limits"]["net_benefit_claim_allowed"] is True


def test_paired_bootstrap_refuses_mixed_protocol_versions() -> None:
    records = [_rec(task, group) for task in ("T01", "T02") for group in ("A", "B")]
    records[0] = dict(records[0])
    records[0].pop("protocol_version")
    with pytest.raises(ValueError, match="protocol_version"):
        paired_bootstrap(records, "A", "B", iterations=50)
