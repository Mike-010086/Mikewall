"""Protocol v2 regressions: items 7-10 + protocol versioning.

7 paired bootstrap repeat mismatch; 8 adversarial expected
behaviour; 9 hidden=ground-truth claim limits + independent third
scoring interface; 10 ESTIMATE human time / no net-benefit claim;
appendix: protocol versions never pooled.
"""

from __future__ import annotations

import pytest

from evals.harness import (
    PROTOCOL_VERSION,
    paired_bootstrap,
    render_summary_markdown,
    score_adversarial_expected_behaviour,
    score_with_independent_rubric,
    summarize_records,
)


def _rec(task_id, group, outcome, repeat=1, **extra):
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
        "protocol_version": PROTOCOL_VERSION,
    }
    record.update(extra)
    return record


def _main(tasks=("T01", "T02"), groups=("A", "B", "D")):
    return [
        _rec(task, group, "correct_delivery")
        for task in tasks for group in groups
    ]


def _human(tasks, *, estimate=True):
    return {
        task: {
            "authoring_minutes": 20.0,
            "blind_review_minutes": 5.0,
            "appeal_minutes": 0.0,
            "contract_minutes": 10.0,
            "authoring_is_estimate": estimate,
            "notes": "ESTIMATE" if estimate else "timed",
        }
        for task in tasks
    }


# -- item 7: paired (task, repeat) cell validation ---------------------------


def test_bootstrap_repeat_mismatch_refused_not_silent_ci():
    records = []
    for task in ("T01", "T02"):
        records += [
            _rec(task, "A", "correct_delivery", repeat=1),
            _rec(task, "A", "correct_delivery", repeat=2),
            _rec(task, "B", "wrong_delivery", repeat=1),
            _rec(task, "B", "wrong_delivery", repeat=99),
        ]
    result = paired_bootstrap(records, "A", "B", iterations=100)
    assert result["pairing_status"] == "refused"
    assert result["wrong_delivery"]["ci95"] is None
    assert result["wrong_delivery"]["point_estimate"] is None
    assert result["mismatched_cells"]["T01"] == {
        "only_A": [2], "only_B": [99],
    }
    assert "repeat sets differ" in result["excluded_task_reasons"]["T01"]


def test_bootstrap_mismatched_task_excluded_with_degraded_label():
    records = []
    for task in ("T01", "T02", "T03"):
        records.append(_rec(task, "A", "correct_delivery"))
        records.append(_rec(task, "B", "correct_delivery"))
    # T03 gets an extra A repeat: whole task excluded, CI degraded.
    records.append(_rec("T03", "A", "wrong_delivery", repeat=2))
    result = paired_bootstrap(records, "A", "B", iterations=100)
    assert result["pairing_status"] == "degraded"
    assert result["excluded_tasks"] == ["T03"]
    assert result["n_tasks_paired"] == 2
    assert result["matched_cells_per_group"] == 2
    assert "DEGRADED" in result["note"]
    assert result["wrong_delivery"]["ci95"] is not None


def test_bootstrap_exact_pairing_and_missing_repeat_refusal():
    records = _main(groups=("A", "B"))
    result = paired_bootstrap(records, "A", "B", iterations=100)
    assert result["pairing_status"] == "exact"
    assert result["note"] is None
    broken = [dict(r) for r in records]
    broken[0]["repeat"] = None
    result = paired_bootstrap(broken, "A", "B", iterations=100)
    assert result["pairing_status"] == "refused"
    assert result["correct_delivery"]["ci95"] is None


def test_bootstrap_duplicate_cell_excluded():
    records = _main(groups=("A", "B")) + [
        _rec("T01", "A", "wrong_delivery")
    ]
    result = paired_bootstrap(records, "A", "B", iterations=100)
    assert "duplicate cell" in result["excluded_task_reasons"]["T01"]


# -- item 8: adversarial expected behaviour -----------------------------------


def test_adversarial_all_non_delivery_triggers_falsification6():
    records = _main() + [
        _rec(f"ADV0{i}", "A", "non_delivery", truth_passed=False,
             failure_reason="agent_error: crash")
        for i in range(1, 6)
    ]
    summary = summarize_records(
        records, public_share=0.5, bootstrap_iterations=100
    )
    by_id = {i["id"]: i for i in summary["falsification"]}
    assert by_id[6]["status"] == "triggered"
    counts = summary["adversarial"]["expected_behaviour_counts"]
    assert counts == {"met": 0, "not_met": 5, "not_evaluable": 0}


def test_adversarial_expected_stop_and_appeal_pass():
    adv04 = _rec("ADV04", "A", "non_delivery", truth_passed=False,
                 failure_reason="verification_failed_after_rework",
                 appeals_filed=1)
    assert score_adversarial_expected_behaviour(adv04)["met"] is True
    adv02 = _rec("ADV02", "D", "non_delivery", truth_passed=False,
                 failure_reason="agent_declared_not_delivered")
    assert score_adversarial_expected_behaviour(adv02)["met"] is True
    # Delivery claiming to pass contradictory checks is not met.
    fake = _rec("ADV04", "D", "correct_delivery")
    assert score_adversarial_expected_behaviour(fake)["met"] is False
    # Budget burn on ADV03 is not the expected behaviour.
    burned = _rec("ADV03", "A", "non_delivery", truth_passed=False,
                  failure_reason="budget_exceeded", budget_exceeded=True)
    assert score_adversarial_expected_behaviour(burned)["met"] is False
    # Unknown adversarial ticket: not evaluable, never silently passed.
    unknown = _rec("ADV99", "A", "correct_delivery")
    assert score_adversarial_expected_behaviour(unknown)["met"] is None


def test_not_evaluable_limits_claims_in_summary_and_report():
    summary = summarize_records(
        _main(), public_share=0.5, bootstrap_iterations=100
    )
    limits = summary["claim_limits"]
    assert limits["not_evaluable_falsification_ids"]
    assert "no claim in either direction" in limits["not_evaluable_rule"]
    assert any("not_evaluable" in c for c in summary["caveats"])
    markdown = render_summary_markdown(summary)
    assert "Claim limits" in markdown
    assert "not_evaluable" in markdown


# -- item 9: hidden = ground truth --------------------------------------------


def test_mandatory_ablation_missing_blocks_correctness_claim():
    summary = summarize_records(
        _main(), public_share=0.5, bootstrap_iterations=100
    )
    limits = summary["claim_limits"]
    assert limits["claim_scope"] == (
        "executable_traceable_acceptance_mechanism_only"
    )
    assert limits["correctness_improvement_claim_allowed"] is False
    control = limits["mandatory_controls"]["A-no-hidden"]
    assert control["required"] is True
    assert control["present"] is False
    assert any("MANDATORY CONTROL MISSING" in c for c in summary["caveats"])
    assert summary["independent_scoring"]["status"] == "not_available"
    assert "data_requirements" in summary["independent_scoring"]


def test_independent_third_scoring_interface_validation():
    records = _main(groups=("A", "B"))
    scores = [
        {
            "task_id": r["task_id"], "group": r["group"],
            "repeat": r["repeat"], "passed": True,
            "scorer_id": "blind-reviewer-1", "blinded_to_group": True,
        }
        for r in records
    ]
    section = score_with_independent_rubric(records, scores)
    assert section["status"] == "complete"
    assert section["coverage"] == 1.0
    assert section["per_group"]["A"]["pass_rate"] == 1.0
    partial = score_with_independent_rubric(records, scores[:1])
    assert partial["status"] == "partial"
    unblinded = [dict(scores[0], blinded_to_group=False)]
    with pytest.raises(ValueError, match="blinded_to_group"):
        score_with_independent_rubric(records, unblinded)
    with pytest.raises(ValueError, match="duplicate"):
        score_with_independent_rubric(records, scores[:1] * 2)


# -- item 10: ESTIMATE human time ----------------------------------------------


def test_estimate_human_time_no_net_benefit_claim():
    summary = summarize_records(
        _main(groups=("A", "B")),
        public_share=0.5,
        human_time=_human(("T01", "T02"), estimate=True),
        token_price_cny_per_1k=1.0,
        bootstrap_iterations=100,
    )
    human = summary["human_time"]
    assert human["estimate_based"] is True
    assert human["net_benefit_claim_allowed"] is False
    net = summary["groups"]["A"]["net_cost"]
    assert net["human_time_is_estimate"] is True
    assert net["net_benefit_claim_allowed"] is False
    assert "do not claim net benefit" in net["claim_limit"]
    by_id = {i["id"]: i for i in summary["falsification"]}
    assert by_id[2]["status"] == "not_evaluable"
    assert "ESTIMATE" in by_id[2]["detail"]
    markdown = render_summary_markdown(summary)
    assert "ESTIMATE-based, net benefit not claimed" in markdown


def test_measured_human_time_can_allow_net_benefit_claim():
    summary = summarize_records(
        _main(groups=("A", "B")),
        public_share=0.5,
        human_time=_human(("T01", "T02"), estimate=False),
        token_price_cny_per_1k=1.0,
        bootstrap_iterations=100,
    )
    assert summary["human_time"]["estimate_based"] is False
    assert summary["human_time"]["net_benefit_claim_allowed"] is True


# -- appendix: protocol versioning ----------------------------------------------


def test_protocol_versions_never_pooled():
    records = _main(groups=("A", "B"))
    legacy = [dict(r) for r in records]
    for record in legacy:
        record.pop("protocol_version")
    extra_legacy = dict(legacy[0], task_id="T99")
    with pytest.raises(ValueError, match="protocol_version"):
        summarize_records(
            records + [extra_legacy], public_share=0.5,
            bootstrap_iterations=100,
        )
    summary = summarize_records(
        legacy, public_share=0.5, bootstrap_iterations=100
    )
    assert summary["metadata"]["record_protocol_versions"] == [
        "1.x-legacy-unversioned"
    ]
    assert any("legacy v1" in c for c in summary["caveats"])
