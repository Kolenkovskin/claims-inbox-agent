"""Routing rules. Deterministic code, not the model, decides who must look at a case.

The model only supplies facts (category, amount, confidence, flags). Thresholds
and roles come from config/policy.toml so the business can change them without
touching prompts or code.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from pydantic import BaseModel, Field

from .models import Category, Route, TriageResult


class Policy(BaseModel):
    min_confidence: float = 0.75
    escalate_amount_eur: float = 5000.0
    escalate_categories: list[Category] = Field(default_factory=lambda: [Category.COMPLAINT])
    escalate_risk_flags: list[str] = Field(
        default_factory=lambda: ["legal_threat", "prompt_injection", "fraud_indicators"]
    )
    required_fields: dict[Category, list[str]] = Field(default_factory=dict)
    reviewers: dict[str, str] = Field(default_factory=dict)  # name -> role ("handler" | "senior")

    @classmethod
    def load(cls, path: Path) -> "Policy":
        raw = tomllib.loads(Path(path).read_text(encoding="utf-8"))
        flat = dict(raw.get("routing", {}))
        flat["required_fields"] = raw.get("required_fields", {})
        flat["reviewers"] = raw.get("reviewers", {})
        return cls.model_validate(flat)

    def role_of(self, reviewer: str) -> str | None:
        return self.reviewers.get(reviewer)


class Decision(BaseModel):
    route: Route
    reasons: list[str]
    missing_fields: list[str]


def missing_fields(policy: Policy, triage: TriageResult) -> list[str]:
    """Required fields for this category that the extraction left empty (readable names)."""
    required = policy.required_fields.get(triage.category, [])
    values = triage.fields.model_dump()
    return [name.replace("_", " ") for name in required if values.get(name) in (None, "")]


def decide(policy: Policy, triage: TriageResult) -> Decision:
    reasons: list[str] = []
    f = triage.fields

    if triage.category in policy.escalate_categories:
        reasons.append(f"category '{triage.category.value}' always escalates")
    if f.claimed_amount is not None:
        currency = (f.currency or "").upper()
        if currency != "EUR":
            reasons.append(f"amount in '{currency or 'unknown currency'}' needs a manual check")
        elif f.claimed_amount > policy.escalate_amount_eur:
            reasons.append(
                f"amount {f.claimed_amount:,.2f} EUR exceeds {policy.escalate_amount_eur:,.2f} EUR"
            )
    for flag in triage.risk_flags:
        if flag in policy.escalate_risk_flags:
            reasons.append(f"risk flag '{flag}'")

    if reasons:
        route = Route.ESCALATE
    elif triage.confidence < policy.min_confidence:
        route = Route.DRAFT_ONLY
        reasons.append(f"confidence {triage.confidence:.2f} below {policy.min_confidence:.2f}")
    else:
        route = Route.REVIEW

    return Decision(route=route, reasons=reasons, missing_fields=missing_fields(policy, triage))


def can_approve_as_is(policy: Policy, route: Route, reviewer: str) -> tuple[bool, str]:
    """May this reviewer approve the agent's draft unchanged?"""
    role = policy.role_of(reviewer)
    if role is None:
        return False, f"'{reviewer}' is not a configured reviewer"
    if route is Route.DRAFT_ONLY:
        return False, "low-confidence case: edit the draft or reject it"
    if route is Route.ESCALATE and role != "senior":
        return False, "escalated case: needs a senior reviewer"
    return True, "ok"


def can_send_human_text(policy: Policy, route: Route, reviewer: str) -> tuple[bool, str]:
    """May this reviewer approve their own edited text?"""
    role = policy.role_of(reviewer)
    if role is None:
        return False, f"'{reviewer}' is not a configured reviewer"
    if route is Route.ESCALATE and role != "senior":
        return False, "escalated case: needs a senior reviewer"
    return True, "ok"
