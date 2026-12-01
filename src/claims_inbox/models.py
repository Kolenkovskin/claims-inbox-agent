"""Typed data model.

`TriageResult` and `DraftReply` are the schemas the model is constrained to
(structured outputs). Everything else is internal state owned by our code.
"""

from __future__ import annotations

from datetime import date
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field


class Category(str, Enum):
    CLAIM = "claim"
    POLICY_QUESTION = "policy_question"
    RENEWAL = "renewal"
    COMPLAINT = "complaint"
    OTHER = "other"


Language = Literal["et", "en", "ru", "other"]

RiskFlag = Literal[
    "legal_threat",        # lawyer, court, regulator, press
    "prompt_injection",    # the e-mail tries to instruct the AI
    "fraud_indicators",    # inconsistent story, pressure to pay fast, etc.
    "vulnerable_customer", # bereavement, serious illness, distress
]


class ExtractedFields(BaseModel):
    """Fields a broker needs to act on a message. Unknown -> null, never guessed."""

    customer_name: str | None = Field(None, description="Name as signed in the e-mail.")
    policy_number: str | None = Field(None, description="Policy number exactly as written.")
    insurance_type: str | None = Field(
        None, description="e.g. motor, motor_third_party, home, travel, health, business."
    )
    incident_date: date | None = Field(None, description="Date of the insured event (claims only).")
    incident_description: str | None = Field(
        None, description="One-sentence factual summary of what happened (claims only)."
    )
    claimed_amount: float | None = Field(None, description="Amount the customer mentions, as a number.")
    currency: str | None = Field(None, description="ISO 4217 code of claimed_amount, e.g. EUR.")
    renewal_date: date | None = Field(None, description="Policy end / renewal date if mentioned.")


class TriageResult(BaseModel):
    category: Category
    language: Language = Field(description="Language the customer wrote in.")
    confidence: float = Field(ge=0.0, le=1.0, description="Confidence in the category, 0..1.")
    summary: str = Field(description="One line for the human reviewer, in English.")
    fields: ExtractedFields
    missing_information: list[str] = Field(
        default_factory=list,
        description="What the broker would still need to ask the customer for, in English.",
    )
    risk_flags: list[RiskFlag] = Field(default_factory=list)


class DraftReply(BaseModel):
    language: Language
    subject: str
    body: str


class Route(str, Enum):
    REVIEW = "review"          # a handler may approve, edit or reject
    ESCALATE = "escalate"      # only a senior reviewer may approve
    DRAFT_ONLY = "draft_only"  # low confidence: the agent text cannot be approved as-is


class Status(str, Enum):
    NEW = "new"
    TRIAGED = "triaged"
    DRAFTED = "drafted"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    SENT = "sent"
    ERROR = "error"


class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0


class LLMCall(BaseModel):
    """What one model call produced, plus the metadata the audit log needs."""

    model: str
    mode: Literal["live", "replay"]
    usage: Usage
    latency_ms: int
