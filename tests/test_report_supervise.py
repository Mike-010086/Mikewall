"""Acceptance report rendering and the minimal supervise entry point."""

import json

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
    build_acceptance_report,
    parse_checks,
    render_acceptance_report,
    supervise,
)
from mikewall.core.appeal import AcceptanceDispute, ClaimType, RequestedRemedy
from mikewall.core.budget import BudgetUsage
from mikewall.core.checks import CheckStatus
from mikewall.core.events import EventType
from mikewall.core.llm import LLMResponse, MockLLM
from mikewall.core.ticket import Visibility
from mikewall.core.verifier import CriterionVerdict, VerificationReport

HIDDEN_SECRET = "hidden-expected-value-xyz"


def make_ticket() -> Ticket:
    return Ticket(
        title="算术工单",
        background="bg",
        scope="scope",
        goal="计算 17*24+3",
        acceptance_criteria=[
            AcceptanceCriterion("包含 411", contains="411", id="pub-pass"),
            AcceptanceCriterion("包含单位", contains="元", id="pub-fail"),
            AcceptanceCriterion("人工判断项", id="pub-unverified"),
            AcceptanceCriterion(
                f"隐藏期望 {HIDDEN_SECRET}",
                contains=HIDDEN_SECRET,
                visibility=Visibility.HIDDEN,
                id="hid-1",
            ),
        ],
        budget=Budget(max_steps=20, max_tokens=1000),
    )


def make_report(ticket: Ticket) -> VerificationReport:
    by_id = {c.id: c for c in ticket.acceptance_criteria}
    return VerificationReport(
        verdicts=[
            CriterionVerdict(by_id["pub-pass"], CheckStatus.PASS, "output contains '411'"),
            CriterionVerdict(by_id["pub-fail"], CheckStatus.FAIL, "output does not contain '元'"),
            CriterionVerdict(
                by_id["pub-unverified"],
                CheckStatus.UNVERIFIABLE,
                "no machine check defined",
            ),
            CriterionVerdict(
                by_id["hid-1"], CheckStatus.FAIL, f"output does not contain {HIDDEN_SECRET!r}"
            ),
        ],
        check_executions=4,
    )


def test_structured_report_covers_criteria_budget_events_appeals() -> None:
    ticket = make_ticket()
    log = EventLog()
    log.append(ticket.id, EventType.TICKET_CREATED, {"title": ticket.title})
    log.append(ticket.id, EventType.VERDICT_RECORDED, {"hidden_not_passed": 1})
    log.append("other-ticket", EventType.TICKET_CREATED, {})
    disputes = [
        AcceptanceDispute(
            ticket_id=ticket.id,
            criterion_id="pub-fail",
            claim_type=ClaimType.WRONG_ORACLE,
            evidence="单位不该要求",
            requested_remedy=RequestedRemedy.DROP_CRITERION,
            filed_by="worker-1",
        ),
        AcceptanceDispute(
            ticket_id=ticket.id,
            criterion_id="hid-1",
            claim_type=ClaimType.FLAKY,
            evidence=f"提到了 {HIDDEN_SECRET}",
            requested_remedy=RequestedRemedy.RERUN_AND_QUARANTINE,
            filed_by="worker-1",
            rationale=f"理由涉及 {HIDDEN_SECRET}",
            ground_truth_correct=True,
        ),
    ]

    data = build_acceptance_report(
        ticket=ticket,
        report=make_report(ticket),
        budget_usage=BudgetUsage(steps=5, tokens=120, elapsed_seconds=1.5),
        events=log,
        disputes=disputes,
    )

    assert data["ticket"]["goal"] == "计算 17*24+3"
    assert data["ticket"]["status"] == TicketStatus.DRAFT.value
    assert data["outcome"]["passed"] is False
    statuses = {item["id"]: item["status"] for item in data["criteria"]["public"]}
    assert statuses == {
        "pub-pass": "PASS",
        "pub-fail": "FAIL",
        "pub-unverified": "UNVERIFIED",
    }
    evidence = {item["id"]: item["evidence"] for item in data["criteria"]["public"]}
    assert "411" in evidence["pub-pass"]
    assert data["criteria"]["hidden"] == {
        "total": 1,
        "passed": 0,
        "failed": 1,
        "unverified": 0,
        "quarantined": 0,
        "quarantined_critical": 0,
        "quarantined_noncritical": 0,
        "not_run": 0,
        "not_passed": 1,
    }
    assert data["budget"]["limits"]["max_steps"] == 20
    assert data["budget"]["usage"]["steps"] == 5
    assert data["budget"]["usage_source"] == "provided"
    assert data["events"]["count"] == 2
    assert data["events"]["by_type"] == {"ticket_created": 1, "verdict_recorded": 1}
    assert [e["type"] for e in data["events"]["trajectory"]] == [
        "ticket_created",
        "verdict_recorded",
    ]
    assert data["appeals"]["count"] == 2
    public_appeal, hidden_appeal = data["appeals"]["records"]
    assert public_appeal["criterion"] == "pub-fail"
    assert public_appeal["evidence"] == "单位不该要求"
    assert hidden_appeal["criterion"] == "hidden"
    assert hidden_appeal["evidence"] is None
    assert hidden_appeal["evidence_redacted"] is True
    assert "worker_run" in data["missing"]
    json.dumps(data)  # structured report must stay JSON-serializable


def test_hidden_content_never_leaks_into_json_or_markdown() -> None:
    ticket = make_ticket()
    report = acceptance_report(
        ticket=ticket,
        report=make_report(ticket),
        events=[],
        disputes=[],
    )
    for rendered in (report.to_json(), report.to_markdown()):
        assert HIDDEN_SECRET not in rendered
        assert "hid-1" not in rendered
        assert "隐藏期望" not in rendered
    markdown = report.to_markdown()
    assert "[PASS] 包含 411" in markdown
    assert "[FAIL] 包含单位" in markdown
    assert "[UNVERIFIED] 人工判断项" in markdown
    assert "[HIDDEN] 1 hidden criteria (counts only)" in markdown
    assert "Overall verdict: **FAIL**" in markdown
    assert "No appeals recorded" in markdown
    # Rendering from the built dict / report object re-derives nothing.
    assert render_acceptance_report(report.data) == markdown
    assert render_acceptance_report(report) == markdown


def test_missing_data_is_named_not_invented() -> None:
    ticket = make_ticket()
    data = build_acceptance_report(ticket)
    assert data["outcome"]["passed"] is None
    assert all(item["status"] == "NOT_RUN" for item in data["criteria"]["public"])
    assert data["criteria"]["hidden"]["not_run"] == 1
    assert data["events"]["present"] is False
    assert data["events"]["count"] is None
    assert data["appeals"]["present"] is False
    for name in ("verification_report", "budget_usage", "event_log", "appeal_records"):
        assert name in data["missing"]
    markdown = render_acceptance_report(data)
    assert "Overall verdict: **UNKNOWN**" in markdown
    assert "Event log: not provided" in markdown
    assert "Appeal records: not provided" in markdown

    # Explicitly empty records are a recorded zero, not missing data.
    empty = build_acceptance_report(ticket, events=[], disputes=[])
    assert empty["events"] == {
        "present": True,
        "count": 0,
        "by_type": {},
        "trajectory": [],
        "last_event_hash": None,
        "excluded_other_ticket": 0,
    }
    assert empty["appeals"]["count"] == 0
    assert "event_log" not in empty["missing"]
    assert "appeal_records" not in empty["missing"]


def test_report_rejects_bad_inputs_and_counts_unmatched_verdicts() -> None:
    with pytest.raises(ValueError, match="needs a ticket"):
        build_acceptance_report()
    ticket = make_ticket()
    stranger = AcceptanceCriterion("不在工单上", contains="?", id="stranger")
    report = VerificationReport(
        verdicts=[CriterionVerdict(stranger, CheckStatus.PASS, "evidence")]
    )
    data = build_acceptance_report(ticket=ticket, report=report, events=[], disputes=[])
    assert data["criteria"]["summary"]["unmatched_verdicts"] == 1
    assert "不在工单上" not in json.dumps(data, ensure_ascii=False)
    with pytest.raises(ValueError, match="unknown keys"):
        build_acceptance_report(ticket, budget_usage={"steps": 1, "bogus": 2})
    with pytest.raises(ValueError, match="invalid budget usage"):
        build_acceptance_report(ticket, budget_usage={"steps": -1})
    with pytest.raises(ValueError, match="invalid budget limits"):
        build_acceptance_report(ticket, budget={"max_steps": -1})


def test_parse_checks_explicit_prefixes() -> None:
    criteria = parse_checks(
        [
            "contains:411",
            "contains:a:b:c",
            "file_exists:out/result.txt",
            "pytest_run:tests/test_x.py",
            "hidden:contains:secret",
        ]
    )
    assert criteria[0].contains == "411"
    assert criteria[0].check_type is None
    assert criteria[1].contains == "a:b:c"
    assert criteria[2].check_type == "file_exists"
    assert criteria[2].params == {"path": "out/result.txt"}
    assert criteria[3].check_type == "pytest_run"
    assert criteria[3].params == {"path": "tests/test_x.py"}
    assert criteria[4].is_hidden
    assert criteria[4].contains == "secret"
    # A single spec needs no list wrapper.
    assert parse_checks("contains:411")[0].contains == "411"


def test_parse_checks_dict_and_criterion_forms() -> None:
    ready = AcceptanceCriterion("现成的", contains="ok")
    criteria = parse_checks(
        [
            ready,
            {"contains": "411"},
            {"description": "文件在", "check_type": "file_exists",
             "params": {"path": "a.txt"}, "visibility": "hidden", "id": "f1"},
            {"check_type": "numeric_assert",
             "params": {"value": 3, "op": "eq", "expected": 3}},
        ]
    )
    assert criteria[0] is ready
    assert criteria[1].contains == "411"
    assert criteria[1].description == "output contains '411'"
    assert criteria[2].is_hidden and criteria[2].id == "f1"
    assert criteria[3].check_type == "numeric_assert"


@pytest.mark.parametrize(
    "spec",
    [
        "答案应该正确",
        "the answer should be correct and complete",
        "result contains 411",
        "contains:",
        "file_exists:",
        "unknown_prefix:411",
        "hidden:答案正确",
        "",
        {"description": "只有描述没有检查"},
        {"contains": "411", "check_type": "file_exists", "params": {"path": "a"}},
        {"check_type": "not_a_check", "params": {}},
        {"check_type": "file_exists"},
        {"contains": "411", "bogus_key": 1},
        42,
    ],
)
def test_parse_checks_refuses_to_guess(spec: object) -> None:
    with pytest.raises(CheckSpecError, match="explicit"):
        parse_checks([spec])


def test_parse_checks_empty_is_refused() -> None:
    with pytest.raises(CheckSpecError, match="no checklist, no dispatch"):
        parse_checks([])


def test_supervise_success_path_returns_outcome_and_report() -> None:
    result = supervise(
        "计算 17*24+3",
        ["contains:411", {"contains": "结果"}],
        llm=MockLLM([LLMResponse(content="结果是 411")]),
        budget=Budget(max_steps=10),
    )
    assert result.passed
    assert result.ticket.status is TicketStatus.DONE
    data = result.report_data
    assert data["outcome"]["passed"] is True
    assert [item["status"] for item in data["criteria"]["public"]] == ["PASS", "PASS"]
    assert data["budget"]["limits"]["max_steps"] == 10
    assert data["budget"]["usage_source"] == "coordinator_ledger"
    assert data["budget"]["usage"]["steps"] >= 1
    assert data["events"]["present"] is True
    assert data["events"]["count"] > 0
    assert data["appeals"]["count"] == 0
    assert "[PASS]" in result.report_markdown
    json.loads(result.report.to_json())


def test_supervise_failure_is_a_result_not_an_exception() -> None:
    result = supervise(
        "计算 17*24+3",
        "contains:411",
        worker=Worker(llm=MockLLM([LLMResponse(content="大概是 410")])),
        max_rework_rounds=0,
    )
    assert not result.passed
    assert result.ticket.status is TicketStatus.REJECTED
    assert result.report_data["criteria"]["public"][0]["status"] == "FAIL"
    assert "Overall verdict: **FAIL**" in result.report_markdown


def test_supervise_with_coordinator_and_file_check(tmp_path) -> None:
    (tmp_path / "out.txt").write_text("done", encoding="utf-8")
    coordinator = SimpleCoordinator(
        worker=Worker(llm=MockLLM([LLMResponse(content="已写文件")])),
        verifier=RuleBasedVerifier(workspace_root=tmp_path),
        event_log=EventLog(),
    )
    result = supervise(
        "写出 out.txt",
        [{"check_type": "file_exists", "params": {"path": "out.txt"}}],
        coordinator=coordinator,
    )
    assert result.passed
    assert result.report_data["events"]["present"] is True


def test_supervise_hidden_check_counts_only_in_report() -> None:
    result = supervise(
        "给出结果",
        ["contains:411", f"hidden:contains:{HIDDEN_SECRET}"],
        llm=MockLLM([LLMResponse(content=f"411 {HIDDEN_SECRET}")]),
    )
    assert result.passed
    assert result.report_data["criteria"]["hidden"]["passed"] == 1
    assert HIDDEN_SECRET not in result.report_markdown
    assert HIDDEN_SECRET not in result.report.to_json()


def test_supervise_natural_language_check_raises_before_running() -> None:
    llm = MockLLM([LLMResponse(content="411")])
    with pytest.raises(CheckSpecError, match="Natural-language"):
        supervise("计算 17*24+3", ["答案应该等于 411"], llm=llm)
    assert llm.calls == []  # nothing ran


def test_supervise_executor_selection_is_explicit() -> None:
    with pytest.raises(ValueError, match="exactly one executor"):
        supervise("目标", ["contains:x"])
    worker = Worker(llm=MockLLM([]))
    with pytest.raises(ValueError, match="exactly one executor"):
        supervise("目标", ["contains:x"], worker=worker, llm=MockLLM([]))
    coordinator = SimpleCoordinator(worker=worker)
    with pytest.raises(ValueError, match="belong to that coordinator"):
        supervise("目标", ["contains:x"], coordinator=coordinator, event_log=EventLog())
    with pytest.raises(ValueError, match="non-empty"):
        supervise("  ", ["contains:x"], worker=worker)
