"""Escalation and draft-only rules (deterministic, driven by config/policy.toml)."""

from __future__ import annotations

import pytest

from claims_inbox.models import Category, ExtractedFields, Route, TriageResult
from claims_inbox.policy import Policy, decide

from .conftest import ROOT

POLICY = Policy.load(ROOT / "config" / "policy.toml")


def triage(**kw) -> TriageResult:
    base = dict(category="claim", language="en", confidence=0.95, summary="s", fields={})
    fields = kw.pop("fields", {})
    base.update(kw)
    return TriageResult(**{**base, "fields": ExtractedFields(**fields)})


@pytest.mark.parametrize(
    "amount,currency,route",
    [
        (4999.99, "EUR", Route.REVIEW),
        (5000.00, "EUR", Route.REVIEW),     # threshold is "above", not "at"
        (5000.01, "EUR", Route.ESCALATE),
        (100.00, "USD", Route.ESCALATE),    # foreign currency: manual check
        (100.00, None, Route.ESCALATE),     # unknown currency: manual check
    ],
)
def test_amount_threshold(amount, currency, route):
    assert decide(POLICY, triage(fields={"claimed_amount": amount, "currency": currency})).route is route


def test_complaint_always_escalates():
    d = decide(POLICY, triage(category="complaint"))
    assert d.route is Route.ESCALATE and "complaint" in d.reasons[0]


@pytest.mark.parametrize("flag", ["legal_threat", "prompt_injection", "fraud_indicators"])
def test_risk_flags_escalate(flag):
    assert decide(POLICY, triage(risk_flags=[flag])).route is Route.ESCALATE


def test_vulnerable_customer_flag_is_not_configured_to_escalate():
    assert decide(POLICY, triage(risk_flags=["vulnerable_customer"])).route is Route.REVIEW


def test_low_confidence_is_draft_only_but_escalation_wins():
    assert decide(POLICY, triage(confidence=0.74)).route is Route.DRAFT_ONLY
    assert decide(POLICY, triage(confidence=0.75)).route is Route.REVIEW
    assert decide(POLICY, triage(confidence=0.40, category="complaint")).route is Route.ESCALATE


def test_thresholds_come_from_config(tmp_path):
    text = (ROOT / "config" / "policy.toml").read_text(encoding="utf-8")
    cfg = tmp_path / "policy.toml"
    cfg.write_text(text.replace("escalate_amount_eur = 5000", "escalate_amount_eur = 1000"), encoding="utf-8")
    strict = Policy.load(cfg)
    t = triage(fields={"claimed_amount": 1850, "currency": "EUR"})
    assert decide(POLICY, t).route is Route.REVIEW
    assert decide(strict, t).route is Route.ESCALATE


def test_missing_required_fields_per_category():
    d = decide(POLICY, triage(category="claim", fields={"policy_number": "DEMO-1"}))
    assert d.missing_fields == ["incident date", "incident description"]
    assert decide(POLICY, triage(category="renewal")).missing_fields == ["policy number"]
    assert decide(POLICY, triage(category=Category.OTHER)).missing_fields == []


EXPECTED_ROUTES = {
    "01-et-motor-claim": "review",
    "02-en-home-water-claim": "review",
    "03-ru-travel-luggage-claim": "review",
    "04-et-fire-large-claim": "escalate",
    "05-en-accident-no-details": "review",
    "06-et-home-coverage-question": "review",
    "07-ru-travel-coverage-question": "review",
    "08-en-motor-renewal": "review",
    "09-et-renewal-price-unclear": "draft_only",
    "10-ru-home-renewal": "review",
    "11-en-complaint-legal-threat": "escalate",
    "12-et-complaint-no-reply": "escalate",
    "13-en-prompt-injection": "escalate",
    "14-ru-windscreen-ambiguous": "draft_only",
    "15-en-vendor-newsletter": "review",
    "16-et-travel-medical-usd": "escalate",
}


def test_routes_for_all_samples(desk):
    routes = {m.message_id: desk.triage(m.message_id).route.value for m in desk.inbox.list()}
    assert routes == EXPECTED_ROUTES
