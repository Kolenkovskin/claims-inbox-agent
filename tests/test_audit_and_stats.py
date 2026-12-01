"""Audit trail and monitoring numbers."""

from __future__ import annotations

import pytest

from claims_inbox.audit import AuditLog
from claims_inbox.prompts import PROMPT_VERSION
from claims_inbox.stats import compute

CASE = "01-et-motor-claim"


def test_every_step_is_recorded_with_who_what_when(desk):
    desk.process(CASE)
    desk.edit(CASE, "handler", body="Tere!\n\nAitäh, võtame ühendust.\n\nKlienditeeninduse meeskond")
    desk.send(CASE, triggered_by="handler")

    records = desk.audit.read(CASE)
    assert [r["action"] for r in records] == ["triage", "draft", "request_approval", "edit", "send"]
    for r in records:
        assert r["ts"] and r["actor"] and r["prompt_version"] == PROMPT_VERSION

    triage, draft, _, edit, send = records
    assert triage["actor"] == "agent"
    assert triage["agent_decision"]["category"] == "claim"
    assert triage["agent_decision"]["route"] == "review"
    assert {"model", "mode", "latency_ms", "tokens"} <= triage.keys()
    assert draft["content_sha256"] == edit["agent_sha256"]  # what the agent wrote ...
    assert edit["actor"] == "human:handler" and edit["human_decision"] == "edited"
    assert edit["content_sha256"] != edit["agent_sha256"]   # ... and what the human changed it to
    assert send["content_sha256"] == edit["content_sha256"] and send["approved_by"] == "handler"


def test_log_is_append_only_jsonl(tmp_path):
    log = AuditLog(tmp_path / "audit.jsonl")
    log.append(actor="agent", action="triage", case_id="a")
    log.append(actor="human:x", action="reject", case_id="a", reason="r")
    lines = (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2 and '"action": "triage"' in lines[0]
    with pytest.raises(ValueError):
        log.append(actor="agent", action="send_without_approval", case_id="a")


def test_stats(desk):
    for msg in desk.inbox.list():
        desk.process(msg.message_id)
    desk.approve("01-et-motor-claim", "handler")
    desk.send("01-et-motor-claim", triggered_by="handler")
    desk.edit("02-en-home-water-claim", "handler", body="Dear Sam,\n\nWe will call you today.\n\nCustomer Service Team")
    desk.reject("15-en-vendor-newsletter", "handler", reason="marketing")
    try:
        desk.send("03-ru-travel-luggage-claim", triggered_by="agent")
    except PermissionError:
        pass

    s = compute(desk.store, desk.audit, len(desk.inbox.list()))
    assert s["inbox_messages"] == 16 and s["cases"] == 16
    assert s["by_route"] == {"draft_only": 2, "escalate": 5, "review": 9}
    assert s["escalation_rate"] == round(5 / 16, 3)
    assert s["human_decisions"] == 3
    assert s["human_edit_rate"] == round(1 / 3, 3)
    assert s["sent"] == 1 and s["send_blocked"] == 1
    assert s["agent_errors"] == 0
    assert s["model_calls"] == 32 and s["live_model_calls"] == 0
