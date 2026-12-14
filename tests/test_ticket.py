"""Ticket contract validation and the lifecycle state machine."""

import pytest

from mikewall.core.ticket import (
    AcceptanceCriterion,
    InvalidTransitionError,
    Ticket,
    TicketStatus,
)


def make_ticket(**overrides: object) -> Ticket:
    fields: dict[str, object] = {
        "title": "示例工单",
        "background": "为什么做",
        "scope": "只动 X，不动 Y",
        "goal": "产出 Z",
        "acceptance_criteria": [AcceptanceCriterion("Z 存在", contains="Z")],
    }
    fields.update(overrides)
    return Ticket(**fields)  # type: ignore[arg-type]


def test_ticket_without_acceptance_criteria_is_rejected() -> None:
    """No checklist, no dispatch — enforced at construction time."""
    with pytest.raises(ValueError, match="acceptance criterion"):
        make_ticket(acceptance_criteria=[])


@pytest.mark.parametrize("field_name", ["title", "background", "scope", "goal"])
def test_ticket_contract_fields_must_not_be_empty(field_name: str) -> None:
    with pytest.raises(ValueError, match=field_name):
        make_ticket(**{field_name: "  "})


def test_happy_path_lifecycle() -> None:
    ticket = make_ticket()
    for status in (
        TicketStatus.READY,
        TicketStatus.DISPATCHED,
        TicketStatus.RUNNING,
        TicketStatus.SUBMITTED,
        TicketStatus.VERIFYING,
        TicketStatus.DONE,
    ):
        ticket.transition(status)
    assert ticket.status is TicketStatus.DONE
    assert ticket.is_terminal
    assert len(ticket.history) == 6
    assert ticket.history[0].from_status is TicketStatus.DRAFT
    assert ticket.history[-1].to_status is TicketStatus.DONE


def test_illegal_transition_raises() -> None:
    ticket = make_ticket()
    with pytest.raises(InvalidTransitionError, match="not allowed"):
        ticket.transition(TicketStatus.RUNNING)  # must go through READY/DISPATCHED


def test_terminal_state_rejects_further_transitions() -> None:
    ticket = make_ticket()
    ticket.transition(TicketStatus.CANCELLED)
    with pytest.raises(InvalidTransitionError):
        ticket.transition(TicketStatus.READY)


def test_rejected_ticket_can_be_sent_back_for_rework() -> None:
    ticket = make_ticket()
    for status in (
        TicketStatus.READY,
        TicketStatus.DISPATCHED,
        TicketStatus.RUNNING,
        TicketStatus.SUBMITTED,
        TicketStatus.VERIFYING,
        TicketStatus.REJECTED,
    ):
        ticket.transition(status)
    ticket.transition(TicketStatus.READY, note="返工")
    assert ticket.status is TicketStatus.READY
    assert ticket.history[-1].note == "返工"
