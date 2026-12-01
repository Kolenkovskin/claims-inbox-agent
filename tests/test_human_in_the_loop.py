"""The approval gate: nothing leaves without an explicit, valid human decision."""

from __future__ import annotations

import pytest

from claims_inbox.desk import DecisionRefused
from claims_inbox.models import Route, Status
from claims_inbox.outbox import SendBlocked
from claims_inbox.store import content_sha256

from .conftest import outbox_files

ROUTINE = "01-et-motor-claim"         # route: review
ESCALATED = "04-et-fire-large-claim"  # route: escalate (38,000 EUR)
LOW_CONF = "09-et-renewal-price-unclear"  # route: draft_only (confidence 0.62)


def test_nothing_leaves_without_human_approval(desk):
    """MAIN TEST. The agent did everything it can: triaged, drafted and asked for
    approval. Nobody approved. A send attempt - from anyone - must be refused,
    nothing may reach the outbox, and the attempt must be in the audit log.

    Mutation this catches: make `outbox.release_problem` return None (i.e. drop
    the approval gate). Then the draft is written to the outbox and this fails.
    """
    for msg in desk.inbox.list():
        desk.process(msg.message_id)
    assert all(c.status is Status.AWAITING_APPROVAL for c in desk.store.list())

    for msg in desk.inbox.list():
        with pytest.raises(SendBlocked):
            desk.send(msg.message_id, triggered_by="agent")

    assert outbox_files(desk) == []
    blocked = [r for r in desk.audit.read() if r["action"] == "send_blocked"]
    assert len(blocked) == len(desk.inbox.list())
    assert not [r for r in desk.audit.read() if r["action"] == "send"]


def test_approved_case_is_sent_with_exactly_the_approved_text(desk):
    desk.process(ROUTINE)
    case = desk.approve(ROUTINE, "handler")
    path = desk.send(ROUTINE, triggered_by="handler")

    sent = path.read_text(encoding="utf-8")
    assert "kaarel.naidis@example.com" in sent
    assert desk.store.get(ROUTINE).status is Status.SENT
    assert case.approved_sha256 == content_sha256(case.draft_subject, case.draft_body)


def test_no_double_send(desk):
    desk.process(ROUTINE)
    desk.approve(ROUTINE, "handler")
    desk.send(ROUTINE, triggered_by="handler")
    with pytest.raises(SendBlocked, match="status is 'sent'"):
        desk.send(ROUTINE, triggered_by="handler")
    assert len(outbox_files(desk)) == 1


def test_text_changed_after_approval_is_blocked(desk):
    """Approval covers one exact text. Any change afterwards (bug, agent, tampering) blocks sending."""
    desk.process(ROUTINE)
    desk.approve(ROUTINE, "handler")
    case = desk.store.get(ROUTINE)
    case.final_body += "\nP.S. Your claim is approved and will be paid today."
    desk.store.save(case)

    with pytest.raises(SendBlocked, match="differs from the approved version"):
        desk.send(ROUTINE, triggered_by="handler")
    assert outbox_files(desk) == []


def test_new_agent_draft_revokes_approval(desk):
    desk.process(ROUTINE)
    desk.approve(ROUTINE, "handler")
    desk.draft(ROUTINE)  # agent drafts again after the human approved

    assert desk.store.get(ROUTINE).status is Status.DRAFTED
    with pytest.raises(SendBlocked):
        desk.send(ROUTINE, triggered_by="handler")
    assert any(r["action"] == "approval_revoked" for r in desk.audit.read(ROUTINE))


def test_rejected_case_cannot_be_sent(desk):
    desk.process("15-en-vendor-newsletter")
    desk.reject("15-en-vendor-newsletter", "handler", reason="marketing, no reply needed")
    with pytest.raises(SendBlocked):
        desk.send("15-en-vendor-newsletter", triggered_by="handler")


def test_escalated_case_needs_senior(desk):
    case = desk.process(ESCALATED)
    assert case.route is Route.ESCALATE

    with pytest.raises(DecisionRefused, match="senior"):
        desk.approve(ESCALATED, "handler")
    with pytest.raises(DecisionRefused, match="senior"):
        desk.edit(ESCALATED, "handler", body="Some text")
    assert desk.store.get(ESCALATED).status is Status.AWAITING_APPROVAL

    desk.approve(ESCALATED, "senior")
    desk.send(ESCALATED, triggered_by="senior")
    assert desk.store.get(ESCALATED).status is Status.SENT


def test_outbox_rechecks_approver_role_itself(desk):
    """Even if a bug wrote a handler's approval onto an escalated case, the outbox refuses."""
    desk.process(ESCALATED)
    case = desk.store.get(ESCALATED)
    case.status = Status.APPROVED
    case.decision, case.decided_by = "approved", "handler"
    case.final_subject, case.final_body = case.draft_subject, case.draft_body
    case.approved_sha256 = content_sha256(case.final_subject, case.final_body)
    desk.store.save(case)

    with pytest.raises(SendBlocked, match="needs a senior reviewer"):
        desk.send(ESCALATED, triggered_by="handler")
    assert outbox_files(desk) == []


def test_low_confidence_is_draft_only(desk):
    case = desk.process(LOW_CONF)
    assert case.route is Route.DRAFT_ONLY

    with pytest.raises(DecisionRefused, match="low-confidence"):
        desk.approve(LOW_CONF, "senior")  # not even a senior may one-click it

    human_text = "Tere, Tõnu!\n\nHelistame teile homme ja selgitame hinnamuutust.\n\nKlienditeeninduse meeskond"
    desk.edit(LOW_CONF, "handler", body=human_text)
    path = desk.send(LOW_CONF, triggered_by="handler")
    assert "Helistame teile homme" in path.read_text(encoding="utf-8")


def test_unknown_reviewer_is_refused_and_audited(desk):
    desk.process(ROUTINE)
    with pytest.raises(DecisionRefused, match="not a configured reviewer"):
        desk.approve(ROUTINE, "mallory")
    refused = [r for r in desk.audit.read(ROUTINE) if r["action"] == "decision_refused"]
    assert refused and refused[-1]["actor"] == "human:mallory"


def test_cannot_decide_before_agent_requests_approval(desk):
    desk.triage(ROUTINE)
    desk.draft(ROUTINE)
    with pytest.raises(DecisionRefused, match="not awaiting approval"):
        desk.approve(ROUTINE, "handler")
