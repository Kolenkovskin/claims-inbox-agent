"""Extraction into the typed schema - offline replay and the live adapter's request/response handling."""

from __future__ import annotations

import json
from datetime import date

import anthropic
import httpx2
import pytest

from claims_inbox.desk import ClaimsDesk
from claims_inbox.inbox import Inbox
from claims_inbox.llm import MODEL, AgentError, AnthropicLLM, ReplayLLM, make_llm
from claims_inbox.models import Category, Status, TriageResult
from claims_inbox.prompts import TRIAGE_SYSTEM

from .conftest import ROOT

INBOX = Inbox(ROOT / "samples")


def test_every_stored_output_matches_the_schema():
    llm = ReplayLLM(ROOT / "fixtures" / "recorded")
    messages = INBOX.list()
    assert 12 <= len(messages) <= 20
    langs = set()
    for msg in messages:
        triage, call = llm.triage(msg)
        draft, _ = llm.draft(msg, triage, [])
        langs.add(triage.language)
        assert draft.language == triage.language, msg.message_id  # reply in the customer's language
        assert call.mode == "replay" and call.usage.input_tokens == 0
    assert langs == {"et", "en", "ru"}


def test_typed_fields_are_parsed():
    msg = INBOX.get("01-et-motor-claim")
    triage, _ = ReplayLLM(ROOT / "fixtures" / "recorded").triage(msg)
    assert triage.category is Category.CLAIM
    assert triage.fields.policy_number == "DEMO-KA-104233"
    assert triage.fields.incident_date == date(2026, 11, 24)
    assert triage.fields.claimed_amount == 1850.0 and triage.fields.currency == "EUR"


def test_missing_policy_number_is_detected(desk):
    case = desk.triage("03-ru-travel-luggage-claim")  # customer does not remember the number
    assert case.triage.fields.policy_number is None
    assert case.missing[0] == "policy number"


def test_invalid_model_output_fails_closed(tmp_path):
    """Output that violates the schema never becomes a case: the case goes to ERROR, audited."""
    fixtures = tmp_path / "fx"
    fixtures.mkdir()
    good = json.loads((ROOT / "fixtures" / "recorded" / "01-et-motor-claim.json").read_text(encoding="utf-8"))
    good["triage"]["category"] = "approved_payout"  # not in the enum
    good["triage"]["fields"]["incident_date"] = "last Tuesday"
    (fixtures / "01-et-motor-claim.json").write_text(json.dumps(good), encoding="utf-8")

    desk = ClaimsDesk.from_root(ROOT, var_dir=tmp_path / "var", llm=ReplayLLM(fixtures))
    case = desk.process("01-et-motor-claim")
    assert case.status is Status.ERROR
    errors = [r for r in desk.audit.read() if r["action"] == "error"]
    assert errors and errors[0]["step"] == "triage"
    desk.store.close()


def test_mode_switch_is_explicit(monkeypatch):
    monkeypatch.setenv("CLAIMS_LLM_MODE", "replay")
    assert isinstance(make_llm(ROOT / "fixtures" / "recorded"), ReplayLLM)
    monkeypatch.setenv("CLAIMS_LLM_MODE", "production")
    with pytest.raises(ValueError):
        make_llm(ROOT / "fixtures" / "recorded")


# --- live adapter, exercised against a fake HTTP transport (no network, no key) -------------

def _fake_client(captured: list, triage_json: dict, stop_reason: str = "end_turn") -> anthropic.Anthropic:
    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(request)
        body = {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "model": MODEL,
            "content": [{"type": "text", "text": json.dumps(triage_json)}],
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {"input_tokens": 812, "output_tokens": 214},
        }
        return httpx2.Response(200, json=body)

    return anthropic.Anthropic(
        api_key="test-key-not-real",
        http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
        max_retries=0,
    )


def _stored_triage(message_id: str) -> dict:
    return json.loads((ROOT / "fixtures" / "recorded" / f"{message_id}.json").read_text(encoding="utf-8"))["triage"]


def test_live_adapter_request_and_parsing():
    captured: list = []
    llm = AnthropicLLM(client=_fake_client(captured, _stored_triage("04-et-fire-large-claim")))
    result, call = llm.triage(INBOX.get("04-et-fire-large-claim"))

    assert isinstance(result, TriageResult) and result.fields.claimed_amount == 38000
    assert call.mode == "live" and call.usage.input_tokens == 812 and call.usage.output_tokens == 214

    (request,) = captured
    sent = json.loads(request.content)
    assert request.url.path == "/v1/messages"
    assert sent["model"] == "claude-opus-5-5"
    assert sent["system"] == TRIAGE_SYSTEM
    assert sent["output_config"]["effort"] == "medium"
    assert sent["output_config"]["format"]["type"] == "json_schema"
    assert "category" in sent["output_config"]["format"]["schema"]["properties"]
    assert sent["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in request.headers["anthropic-beta"]
    user_text = sent["messages"][0]["content"]
    assert user_text.startswith("<email>") and "DEMO-HO-318402" in user_text


def test_live_adapter_refusal_becomes_agent_error():
    llm = AnthropicLLM(client=_fake_client([], _stored_triage("01-et-motor-claim"), stop_reason="refusal"))
    with pytest.raises(AgentError, match="refusal"):
        llm.triage(INBOX.get("01-et-motor-claim"))


def test_live_adapter_bad_key_stops_the_run():
    from claims_inbox.llm import LLMConfigError

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            401, json={"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}}
        )

    client = anthropic.Anthropic(
        api_key="test-key-not-real", http_client=httpx2.Client(transport=httpx2.MockTransport(handler)), max_retries=0
    )
    with pytest.raises(LLMConfigError):
        AnthropicLLM(client=client).triage(INBOX.get("01-et-motor-claim"))
