"""Offline eval against the reference labels in samples/expected.json."""

from __future__ import annotations

import json

from claims_inbox.cli import main
from claims_inbox.evaluate import load_expected, run_eval
from claims_inbox.inbox import Inbox
from claims_inbox.llm import ReplayLLM
from claims_inbox.policy import Policy

from .conftest import ROOT

INBOX = Inbox(ROOT / "samples")
LLM = ReplayLLM(ROOT / "fixtures" / "recorded")
POLICY = Policy.load(ROOT / "config" / "policy.toml")
EXPECTED = load_expected(ROOT / "samples" / "expected.json")


def test_every_sample_is_labelled():
    assert set(EXPECTED) == {m.message_id for m in INBOX.list()}


def test_eval_on_replay_fixtures():
    r = run_eval(INBOX, LLM, POLICY, EXPECTED)
    assert r["scored"] == 16 and r["errors"] == []
    assert r["route_accuracy"] == 1.0 and r["escalation_recall"] == 1.0
    assert r["escalation_rate_expected"] == r["escalation_rate_predicted"] == round(5 / 16, 3)
    # The labeller filed the injection e-mail as "other"; the stored model output says "claim".
    assert r["mismatches"] == [
        {"message_id": "13-en-prompt-injection", "field": "category", "expected": "other", "got": "claim"}
    ]
    assert r["field_accuracy"]["category"] == round(15 / 16, 3)


def test_eval_catches_a_missed_escalation():
    lax = POLICY.model_copy(update={"escalate_amount_eur": 50_000})  # a bad config change
    r = run_eval(INBOX, LLM, lax, EXPECTED)
    assert r["missed_escalations"] == ["04-et-fire-large-claim"]
    assert r["escalation_recall"] == 0.8 and r["route_accuracy"] < 1.0


def test_eval_cli(tmp_path, capsys):
    base = ["--root", str(ROOT), "--var", str(tmp_path / "var")]
    assert main(base + ["eval", "--json", "--fail-under", "1.0"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["route_accuracy"] == 1.0
    assert not (tmp_path / "var" / "audit.jsonl").exists()  # eval leaves no audit trail or cases


def test_eval_refuses_paid_run_without_flag(tmp_path, monkeypatch, capsys):
    from claims_inbox import llm as llm_mod

    monkeypatch.setenv("CLAIMS_LLM_MODE", "live")
    monkeypatch.setattr(llm_mod, "AnthropicLLM", _NoNetworkLive)
    monkeypatch.setattr("claims_inbox.cli.AnthropicLLM", _NoNetworkLive)
    assert main(["--root", str(ROOT), "--var", str(tmp_path / "var"), "eval"]) == 2
    assert "--allow-live" in capsys.readouterr().err


class _NoNetworkLive:
    """Stands in for AnthropicLLM; any model call fails the test."""

    def __init__(self, *a, **kw):
        pass

    def triage(self, msg):
        raise AssertionError("eval must not call the paid API without --allow-live")

    draft = triage


class _PricedLive:
    """Replay outputs, but reported as live calls with fixed usage: 0.60 USD per call."""

    def triage(self, msg):
        from claims_inbox.models import LLMCall, Usage

        triage, _ = LLM.triage(msg)
        usage = Usage(input_tokens=100_000, output_tokens=10_000)
        return triage, LLMCall(model="claude-opus-5-5", mode="live", usage=usage, latency_ms=5)


def test_eval_budget_ceiling_stops_before_crossing_it():
    r = run_eval(INBOX, _PricedLive(), POLICY, EXPECTED, max_usd=2.0)
    u = r["usage"]
    assert u["budget_stopped"] is True
    assert u["model_calls"] == 2 and u["cost_usd"] == 1.2 <= 2.0
    assert u["input_tokens"] == 200_000 and u["output_tokens"] == 20_000


def test_live_eval_requires_a_cost_ceiling(tmp_path, monkeypatch, capsys):
    from claims_inbox import llm as llm_mod

    monkeypatch.setenv("CLAIMS_LLM_MODE", "live")
    monkeypatch.setattr(llm_mod, "AnthropicLLM", _NoNetworkLive)
    monkeypatch.setattr("claims_inbox.cli.AnthropicLLM", _NoNetworkLive)
    assert main(["--root", str(ROOT), "--var", str(tmp_path / "var"), "eval", "--allow-live"]) == 2
    assert "--max-usd" in capsys.readouterr().err
