"""Independent verification: pass, fail, and fail-closed cases."""

from mikewall.core.ticket import AcceptanceCriterion, Ticket, TicketResult
from mikewall.core.verifier import RuleBasedVerifier


def ticket_with_result(
    criteria: list[AcceptanceCriterion], result: TicketResult | None
) -> Ticket:
    ticket = Ticket(
        title="验收测试",
        background="b",
        scope="s",
        goal="g",
        acceptance_criteria=criteria,
    )
    ticket.result = result
    return ticket


def test_all_criteria_met_passes() -> None:
    ticket = ticket_with_result(
        [
            AcceptanceCriterion("包含 411", contains="411"),
            AcceptanceCriterion("包含结论", contains="结果"),
        ],
        TicketResult(output="计算结果是 411。"),
    )
    report = RuleBasedVerifier().verify(ticket)
    assert report.passed
    assert all(v.passed is True for v in report.verdicts)


def test_missing_substring_fails_with_evidence() -> None:
    ticket = ticket_with_result(
        [AcceptanceCriterion("包含 411", contains="411")],
        TicketResult(output="计算结果是 410。"),
    )
    report = RuleBasedVerifier().verify(ticket)
    assert not report.passed
    assert report.verdicts[0].passed is False
    assert "411" in report.verdicts[0].evidence


def test_uncheckable_criterion_fails_closed() -> None:
    """No machine check -> UNVERIFIED -> overall fail, never a free pass."""
    ticket = ticket_with_result(
        [AcceptanceCriterion("报告写得通顺")],
        TicketResult(output="一份通顺的报告"),
    )
    report = RuleBasedVerifier().verify(ticket)
    assert report.verdicts[0].passed is None
    assert not report.passed
    assert "UNVERIFIED" in report.summary()


def test_worker_failure_fails_every_criterion() -> None:
    ticket = ticket_with_result(
        [AcceptanceCriterion("包含 411", contains="411")],
        TicketResult(output="", succeeded=False, error="step budget exhausted"),
    )
    report = RuleBasedVerifier().verify(ticket)
    assert not report.passed
    assert "step budget" in report.verdicts[0].evidence


def test_no_result_fails() -> None:
    ticket = ticket_with_result(
        [AcceptanceCriterion("包含 411", contains="411")], result=None
    )
    report = RuleBasedVerifier().verify(ticket)
    assert not report.passed
