"""Round-3 core fixes: exact answers, quarantine criticality,
unknown usage, automatic rework, report persistence/recomputation,
pre-dispatch spec validation, and workspace snapshot diffs."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from mikewall import (
    AcceptanceCriterion,
    Budget,
    CheckSpecError,
    EventLog,
    RuleBasedVerifier,
    SimpleCoordinator,
    Ticket,
    TicketStatus,
    Worker,
    acceptance_report,
    acceptance_report_from_events,
    build_acceptance_report,
    build_report_from_events,
    load_acceptance_report,
    parse_checks,
    render_acceptance_report,
    save_acceptance_report,
    supervise,
    validate_criterion_spec,
)
from mikewall.core.checks import CheckStatus, run_check
from mikewall.core.coordinator import VerificationContractError
from mikewall.core.llm import LLMResponse, MockLLM, OpenAICompatibleClient, Usage
from mikewall.core.ticket import TicketResult, Visibility
from mikewall.core.verifier import CriterionVerdict, VerificationReport
from mikewall.core.worker import WorkerRun

SECRET = "hidden-secret-xyz"


def exact(expected: object = 411, **kwargs: object) -> AcceptanceCriterion:
    return AcceptanceCriterion(
        "exact answer",
        check_type="exact_answer",
        params={"expected": expected},
        **kwargs,  # type: ignore[arg-type]
    )


# 1. exact_answer vs contains -------------------------------------------


def test_exact_answer_rejects_negation_and_substring(tmp_path: Path) -> None:
    criterion = exact()
    for output in ("不是411而是412", "4110", "x411y", "结果是 411", "411 和 412"):
        assert run_check(criterion, tmp_path, output).status is CheckStatus.FAIL, output
    for output in ("411", " 411 ", "答案：411", "answer: 411。", "411.0"):
        assert run_check(criterion, tmp_path, output).status is CheckStatus.PASS, output
    # The legacy substring check really is fooled (documented limit).
    legacy = AcceptanceCriterion("contains", contains="411")
    assert run_check(legacy, tmp_path, "不是411而是412").status is CheckStatus.PASS


def test_exact_answer_string_and_tolerance(tmp_path: Path) -> None:
    assert run_check(exact("done"), tmp_path, "done。").status is CheckStatus.PASS
    assert run_check(exact("done"), tmp_path, "not done").status is CheckStatus.FAIL
    tolerant = AcceptanceCriterion(
        "approx",
        check_type="exact_answer",
        params={"expected": 3.14, "tolerance": 0.01},
    )
    assert run_check(tolerant, tmp_path, "3.141").status is CheckStatus.PASS
    assert run_check(tolerant, tmp_path, "3.2").status is CheckStatus.FAIL
    # Malformed expectations fail closed, never pass.
    bad = AcceptanceCriterion(
        "bad", check_type="exact_answer", params={"expected": "x", "tolerance": 1}
    )
    assert run_check(bad, tmp_path, "x").status is CheckStatus.UNVERIFIABLE
    assert validate_criterion_spec(bad) is not None


def test_parse_checks_exact_and_noncritical_prefixes() -> None:
    criteria = parse_checks(
        ["exact_answer:411", "hidden:exact_answer:secret", "noncritical:contains:x"]
    )
    assert criteria[0].check_type == "exact_answer"
    assert criteria[0].params == {"expected": 411}
    assert criteria[0].critical is True
    assert criteria[1].is_hidden and criteria[1].params == {"expected": "secret"}
    assert criteria[2].critical is False


# 2. Verifier report completeness + same-id rule swap --------------------


class FixedVerifier:
    def __init__(self, verdicts: list[CriterionVerdict]) -> None:
        self.verdicts = verdicts

    def verify(self, ticket: Ticket) -> VerificationReport:
        return VerificationReport(
            verdicts=self.verdicts, check_executions=len(self.verdicts)
        )


def _run_fixed(verdicts: list[CriterionVerdict], criteria: list[AcceptanceCriterion]):
    coordinator = SimpleCoordinator(
        worker=Worker(llm=MockLLM([LLMResponse(content="done")])),
        verifier=FixedVerifier(verdicts),  # type: ignore[arg-type]
    )
    ticket = coordinator.plan("g", criteria)
    return coordinator, ticket


def test_same_id_swapped_rule_refused() -> None:
    original = AcceptanceCriterion("contains done", contains="done", id="a")
    swaps = [
        AcceptanceCriterion("contains done", contains="zzz", id="a"),
        AcceptanceCriterion("easier", contains="done", id="a"),
        AcceptanceCriterion("contains done", contains="done", id="a", critical=False),
        AcceptanceCriterion(
            "contains done", contains="done", id="a", visibility=Visibility.HIDDEN
        ),
    ]
    for swapped in swaps:
        coordinator, ticket = _run_fixed(
            [CriterionVerdict(swapped, CheckStatus.PASS, "ok")], [original]
        )
        with pytest.raises(VerificationContractError, match="different rule"):
            coordinator.run_ticket(ticket)
        assert ticket.status is TicketStatus.REJECTED
    # An identical copy of the rule is a valid verdict.
    identical = AcceptanceCriterion("contains done", contains="done", id="a")
    coordinator, ticket = _run_fixed(
        [CriterionVerdict(identical, CheckStatus.PASS, "ok")], [original]
    )
    assert coordinator.run_ticket(ticket).passed
    assert ticket.status is TicketStatus.DONE


# 3. Critical vs non-critical quarantine ---------------------------------


def _quarantine_outcome(critical: bool, *, hidden: bool = False):
    flaky = AcceptanceCriterion(
        "flaky",
        check_type="command_exit",
        params={"command": [sys.executable, "-c", "import sys; sys.exit(1)"]},
        id="flaky",
        critical=critical,
        visibility=Visibility.HIDDEN if hidden else Visibility.PUBLIC,
    )
    ok = AcceptanceCriterion("contains done", contains="done", id="ok")
    verdicts = [
        CriterionVerdict(flaky, CheckStatus.QUARANTINED, "flaky_suspected"),
        CriterionVerdict(ok, CheckStatus.PASS, "ok"),
    ]
    coordinator, ticket = _run_fixed(verdicts, [flaky, ok])
    return coordinator.run_ticket(ticket)


def test_critical_quarantine_blocks_done_by_default() -> None:
    assert AcceptanceCriterion("x", contains="x").critical is True
    outcome = _quarantine_outcome(critical=True)
    assert not outcome.passed
    assert outcome.ticket.status is TicketStatus.REJECTED
    assert outcome.report.outcome == "fail"


def test_noncritical_quarantine_conditional_pass_not_done() -> None:
    outcome = _quarantine_outcome(critical=False)
    assert outcome.conditional_pass and not outcome.full_pass
    assert outcome.ticket.status is TicketStatus.CONDITIONAL_PASS
    report = acceptance_report(outcome)
    assert report.verdict == "conditional_pass"
    markdown = report.to_markdown()
    assert "CONDITIONAL_PASS" in markdown
    assert "not all criteria passed" in markdown
    assert "Overall verdict: **PASS**" not in markdown


def test_hidden_noncritical_quarantine_conditional_counts_only() -> None:
    outcome = _quarantine_outcome(critical=False, hidden=True)
    assert outcome.ticket.status is TicketStatus.CONDITIONAL_PASS
    data = build_acceptance_report(outcome)
    assert data["criteria"]["hidden"]["quarantined_noncritical"] == 1
    assert SECRET not in json.dumps(data)


def test_all_quarantined_no_evidence_never_releases() -> None:
    only = AcceptanceCriterion("x", contains="x", id="x", critical=False)
    report = VerificationReport(
        verdicts=[CriterionVerdict(only, CheckStatus.QUARANTINED, "flaky")]
    )
    assert report.outcome == "fail"
    assert not report.passed


# 4. Unknown usage --------------------------------------------------------


def test_missing_and_partial_usage_is_unknown_not_zero() -> None:
    missing = OpenAICompatibleClient._parse_response(
        {"choices": [{"message": {"content": "hi"}}]}
    )
    assert missing.usage.known is False
    assert missing.usage.total_tokens == 0  # lower bound, flagged unknown
    partial = OpenAICompatibleClient._parse_response(
        {
            "choices": [{"message": {"content": "hi"}}],
            "usage": {"prompt_tokens": 5},
        }
    )
    assert partial.usage.known is False
    assert partial.usage.prompt_tokens == 5
    full = OpenAICompatibleClient._parse_response(
        {
            "choices": [{"message": {"content": "hi"}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2},
        }
    )
    assert full.usage.known is True
    # A response built without usage is unknown, not free.
    assert LLMResponse(content="hi").usage.known is False
    assert Usage().known is True  # explicit known-zero assertion


def test_unknown_usage_propagates_to_budget_and_report() -> None:
    coordinator = SimpleCoordinator(
        worker=Worker(llm=MockLLM([LLMResponse(content="411")])),
        event_log=EventLog(),
    )
    outcome = coordinator.run_goal(
        "g", [exact()], budget=Budget(max_steps=10, max_tokens=1000)
    )
    assert outcome.passed
    assert outcome.metering_estimated is True
    assert outcome.run.usage.known is False
    data = build_acceptance_report(outcome, coordinator=coordinator)
    assert data["outcome"]["cost_unknown"] is True
    assert data["budget"]["cost_unknown"] is True
    assert "Cost: UNKNOWN" in render_acceptance_report(data)


# 5. Automatic rework -----------------------------------------------------


def test_run_goal_rework_feedback_prompt_differs_and_fixes() -> None:
    llm = MockLLM([LLMResponse(content="412"), LLMResponse(content="411")])
    coordinator = SimpleCoordinator(worker=Worker(llm=llm))
    outcome = coordinator.run_goal(
        "计算，只给出数值",
        [
            exact(),
            AcceptanceCriterion(
                f"hidden {SECRET}",
                contains="411",
                visibility=Visibility.HIDDEN,
                id="hid",
            ),
        ],
    )
    assert outcome.passed
    assert outcome.ticket.status is TicketStatus.DONE
    assert len(llm.calls) == 2
    first_prompt = llm.calls[0][-1].content
    second_prompt = llm.calls[1][-1].content
    assert first_prompt != second_prompt
    assert "Rework feedback" in second_prompt
    assert "[FAIL]" in second_prompt
    assert SECRET not in second_prompt
    assert "hidden checks not passed" in second_prompt


def test_supervise_rework_end_to_end_failure_feedback_pass() -> None:
    llm = MockLLM(
        [LLMResponse(content="大概是 412"), LLMResponse(content="411")]
    )
    result = supervise("计算 17*24+3，只给出数值", ["exact_answer:411"], llm=llm)
    assert result.passed
    assert result.ticket.status is TicketStatus.DONE
    assert len(llm.calls) == 2
    retry_prompt = llm.calls[1][-1].content
    assert "Rework feedback" in retry_prompt
    assert "exact answer" in retry_prompt


def test_auto_rework_can_be_disabled_and_caps() -> None:
    llm = MockLLM([LLMResponse(content="412")])
    coordinator = SimpleCoordinator(worker=Worker(llm=llm))
    outcome = coordinator.run_goal("g", [exact()], auto_rework=False)
    assert outcome.ticket.status is TicketStatus.REJECTED
    assert len(llm.calls) == 1

    llm2 = MockLLM([LLMResponse(content="412")] * 5)
    coordinator2 = SimpleCoordinator(worker=Worker(llm=llm2), max_rework_rounds=2)
    outcome2 = coordinator2.run_goal("g", [exact()])
    assert outcome2.ticket.status is TicketStatus.REJECTED
    assert len(llm2.calls) == 3  # first + 2 rework, cap respected


# 6 + additions: report persistence, recomputation, restart ---------------


def _completed(tmp_path: Path):
    log = EventLog(tmp_path / "events.db")
    coordinator = SimpleCoordinator(
        worker=Worker(llm=MockLLM([LLMResponse(content="411")])),
        verifier=RuleBasedVerifier(workspace_root=tmp_path),
        event_log=log,
        workspace_root=tmp_path,
    )
    outcome = coordinator.run_goal(
        "计算，只给出数值",
        [
            exact(),
            AcceptanceCriterion(
                f"hidden {SECRET}",
                check_type="exact_answer",
                params={"expected": 411},
                visibility=Visibility.HIDDEN,
                id="hid",
            ),
        ],
        budget=Budget(max_steps=10),
    )
    return coordinator, log, outcome


def test_report_persistence_delivery_and_freeze_hash(tmp_path: Path) -> None:
    coordinator, _log, outcome = _completed(tmp_path)
    report = acceptance_report(outcome, coordinator=coordinator)
    data = report.to_dict()
    assert data["delivery"]["output_sha256"] == hashlib.sha256(b"411").hexdigest()
    assert data["checklist"]["freeze_hash"] == outcome.ticket.frozen_checklist_hash
    assert data["checklist"]["version"] == outcome.ticket.version
    assert data["outcome"]["cost_unknown"] is True
    assert SECRET not in report.to_json()
    assert SECRET not in report.to_markdown()

    path = save_acceptance_report(report, tmp_path / "report.json")
    with pytest.raises(ValueError, match="overwrite"):
        save_acceptance_report(report, path)
    loaded = load_acceptance_report(path)
    assert loaded.to_dict() == data
    assert loaded.to_markdown() == report.to_markdown()


def test_report_regenerated_from_persisted_log_after_restart(
    tmp_path: Path,
) -> None:
    coordinator, log, outcome = _completed(tmp_path)
    original = acceptance_report(outcome, coordinator=coordinator).to_dict()
    ticket_id = outcome.ticket.id
    log.close()

    # New instance over the same SQLite file = after restart.
    reopened = EventLog(tmp_path / "events.db")
    regenerated = acceptance_report_from_events(reopened, ticket_id)
    data = regenerated.to_dict()
    assert data["outcome"]["verdict"] == original["outcome"]["verdict"] == "pass"
    assert data["delivery"]["output_sha256"] == original["delivery"]["output_sha256"]
    assert data["checklist"]["freeze_hash"] == original["checklist"]["freeze_hash"]
    assert data["checklist"]["version"] == original["checklist"]["version"]
    assert data["outcome"]["cost_unknown"] is True
    public = data["criteria"]["public"]
    assert [item["status"] for item in public] == ["PASS"]
    assert public[0]["evidence"] == original["criteria"]["public"][0]["evidence"]
    assert data["criteria"]["hidden"]["not_passed"] == 0
    assert SECRET not in regenerated.to_json()
    assert SECRET not in regenerated.to_markdown()
    # Boundaries are named, not invented.
    assert "criterion_descriptions_and_checks" in data["missing"]
    reopened.close()


def test_report_restart_consistency_in_new_process(tmp_path: Path) -> None:
    coordinator, log, outcome = _completed(tmp_path)
    report = acceptance_report(outcome, coordinator=coordinator)
    report_path = save_acceptance_report(report, tmp_path / "report.json")
    ticket_id = outcome.ticket.id
    log.close()
    script = (
        "import hashlib, json, sys;"
        "from mikewall import EventLog, acceptance_report_from_events,"
        " load_acceptance_report;"
        "loaded = load_acceptance_report(sys.argv[1]);"
        "log = EventLog(sys.argv[2]);"
        "regen = acceptance_report_from_events(log, sys.argv[3]);"
        "print(json.dumps({"
        "'loaded_verdict': loaded.verdict,"
        "'loaded_md_sha': hashlib.sha256(loaded.to_markdown().encode()).hexdigest(),"
        "'regen_verdict': regen.verdict,"
        "'regen_delivery': regen.to_dict()['delivery']['output_sha256'],"
        "'regen_freeze': regen.to_dict()['checklist']['freeze_hash'],"
        "'regen_cost_unknown': regen.to_dict()['outcome']['cost_unknown'],"
        "}))"
    )
    env = {**os.environ, "PYTHONPATH": "src"}
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            str(report_path),
            str(tmp_path / "events.db"),
            ticket_id,
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=Path(__file__).parent.parent,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    seen = json.loads(proc.stdout)
    assert seen["loaded_verdict"] == "pass"
    assert seen["loaded_md_sha"] == hashlib.sha256(
        report.to_markdown().encode()
    ).hexdigest()
    assert seen["regen_verdict"] == "pass"
    assert seen["regen_delivery"] == report.to_dict()["delivery"]["output_sha256"]
    assert seen["regen_freeze"] == report.to_dict()["checklist"]["freeze_hash"]
    assert seen["regen_cost_unknown"] is True


def test_report_overall_pass_recomputed_from_anomalies(tmp_path: Path) -> None:
    a = AcceptanceCriterion("a", contains="x", id="a")
    b = AcceptanceCriterion("b", contains="y", id="b")
    ticket = Ticket(
        title="t", background="b", scope="s", goal="g", acceptance_criteria=[a, b]
    )
    # Report claims pass (its only verdict passes) but b is NOT_RUN.
    partial = VerificationReport(
        verdicts=[CriterionVerdict(a, CheckStatus.PASS, "ok")]
    )
    assert partial.passed  # the claim being distrusted
    data = build_acceptance_report(ticket=ticket, report=partial, events=[], disputes=[])
    assert data["outcome"]["passed"] is False
    assert data["outcome"]["verdict"] == "fail"
    assert data["verification"]["anomalies"]["not_run"] == 1
    assert "FAIL" in render_acceptance_report(data)

    # Duplicate + unmatched + same-id swapped rule.
    stranger = AcceptanceCriterion("s", contains="z", id="stranger")
    swapped = AcceptanceCriterion("a", contains="different", id="a")
    messy = VerificationReport(
        verdicts=[
            CriterionVerdict(swapped, CheckStatus.PASS, "ok"),
            CriterionVerdict(swapped, CheckStatus.PASS, "ok"),
            CriterionVerdict(stranger, CheckStatus.PASS, "ok"),
            CriterionVerdict(b, CheckStatus.PASS, "ok"),
        ]
    )
    data2 = build_acceptance_report(ticket=ticket, report=messy, events=[], disputes=[])
    assert data2["outcome"]["verdict"] == "fail"
    anomalies = data2["verification"]["anomalies"]
    assert anomalies["duplicate_verdicts"] == 1
    assert anomalies["unmatched_verdicts"] == 1
    assert anomalies["mismatched_verdicts"] >= 1

    # Tampered saved report: passed=true over a NOT_RUN item.
    tampered = json.loads(json.dumps(data))
    tampered["outcome"]["passed"] = True
    tampered["outcome"]["verdict"] = "pass"
    path = tmp_path / "tampered.json"
    path.write_text(json.dumps(tampered), encoding="utf-8")
    loaded = load_acceptance_report(path)
    assert loaded.passed is False
    assert loaded.verdict == "fail"


def test_report_from_events_recomputed_not_logged_claim() -> None:
    log = EventLog()
    log.append("t1", "ticket_created", {"title": "t", "version": 1})
    log.append(
        "t1",
        "checklist_frozen",
        {"version": 1, "checklist_hash": "abc", "public_count": 1},
    )
    log.append(
        "t1",
        "verdict_recorded",
        {
            "passed": True,
            "outcome": "pass",
            "version": 1,
            "public": [
                {
                    "check_id": "a",
                    "status": "fail",
                    "critical": True,
                    "evidence": "nope",
                    "evidence_hash": "h",
                    "reruns": 0,
                }
            ],
            "hidden_not_passed": 0,
            "quarantined": [],
            "quarantined_hidden_count": 0,
            "quarantined_hidden_critical_count": 0,
        },
    )
    data = build_report_from_events(log, "t1")
    assert data["outcome"]["verdict"] == "fail"
    assert data["outcome"]["passed"] is False


# Addition 3: pre-existing vs produced ------------------------------------


class WritingWorker:
    def __init__(self, root: Path) -> None:
        self.root = root

    def run(self, ticket: Ticket) -> WorkerRun:
        ticket.transition(TicketStatus.RUNNING)
        (self.root / "created.txt").write_text("new", encoding="utf-8")
        (self.root / "modified.txt").write_text("changed", encoding="utf-8")
        (self.root / "deleted.txt").unlink()
        result = TicketResult(output="411", steps=1)
        ticket.result = result
        ticket.transition(TicketStatus.SUBMITTED)
        return WorkerRun(result=result, usage=Usage(1, 1))


def test_workspace_diff_separates_preexisting_from_produced(
    tmp_path: Path,
) -> None:
    (tmp_path / "preexisting.txt").write_text("old", encoding="utf-8")
    (tmp_path / "modified.txt").write_text("before", encoding="utf-8")
    (tmp_path / "deleted.txt").write_text("gone", encoding="utf-8")
    result = supervise(
        "produce files",
        ["exact_answer:411", "file_exists:created.txt"],
        worker=WritingWorker(tmp_path),  # type: ignore[arg-type]
        workspace_root=tmp_path,
    )
    assert result.passed
    workspace = result.report_data["workspace"]
    assert workspace["present"] is True
    assert workspace["created"] == ["created.txt"]
    assert workspace["modified"] == ["modified.txt"]
    assert workspace["deleted"] == ["deleted.txt"]
    assert workspace["unchanged_preexisting"] == ["preexisting.txt"]
    assert "not" in workspace["boundary"]  # authorship boundary stated
    assert "pre-existing" in result.report_markdown.lower()


def test_report_without_snapshot_claims_no_production() -> None:
    result = supervise(
        "g", ["exact_answer:411"], llm=MockLLM([LLMResponse(content="411")])
    )
    assert result.report_data["workspace"]["present"] is False
    assert "workspace_snapshot_diff" in result.report_data["missing"]


# Addition 5: pre-dispatch spec validation --------------------------------


def test_illegal_structured_spec_refused_before_dispatch() -> None:
    llm = MockLLM([LLMResponse(content="411")])
    with pytest.raises(CheckSpecError, match="refusing to dispatch"):
        supervise(
            "g",
            [{"check_type": "numeric_assert", "params": {"op": "bogus", "expected": 1}}],
            llm=llm,
        )
    assert llm.calls == []  # worker never ran

    coordinator = SimpleCoordinator(worker=Worker(llm=llm))
    with pytest.raises(ValueError, match="refusing to dispatch"):
        coordinator.run_goal(
            "g",
            [
                AcceptanceCriterion(
                    "bad path",
                    check_type="file_exists",
                    params={"path": "../escape.txt"},
                )
            ],
        )
    assert llm.calls == []
    with pytest.raises(ValueError, match="refusing to dispatch"):
        coordinator.plan(
            "g",
            [AcceptanceCriterion("unknown", check_type="nope", params={})],
        )
    # Hidden illegal specs: counted only, content not leaked.
    with pytest.raises(ValueError, match="hidden") as excinfo:
        coordinator.plan(
            "g",
            [
                AcceptanceCriterion(
                    f"hidden {SECRET}",
                    check_type="file_hash",
                    params={"path": "x", "sha256": "not-a-hash"},
                    visibility=Visibility.HIDDEN,
                )
            ],
        )
    assert SECRET not in str(excinfo.value)
