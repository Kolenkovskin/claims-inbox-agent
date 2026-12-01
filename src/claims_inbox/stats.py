"""Monitoring numbers computed from the case store and the audit log."""

from __future__ import annotations

from collections import Counter

from .audit import AuditLog
from .models import Route, Status
from .store import CaseStore


def _ratio(part: int, whole: int) -> float | None:
    return round(part / whole, 3) if whole else None


def compute(store: CaseStore, audit: AuditLog, inbox_size: int) -> dict:
    cases = store.list()
    events = audit.read()
    triaged = [c for c in cases if c.triage is not None]
    actions = Counter(e["action"] for e in events)

    approved_as_is = actions["approve"]
    edited = actions["edit"]
    rejected = actions["reject"]
    human_decisions = approved_as_is + edited + rejected

    llm_events = [e for e in events if e["action"] in ("triage", "draft")]
    latencies = [e.get("latency_ms", 0) for e in llm_events if e.get("mode") == "live"]

    return {
        "inbox_messages": inbox_size,
        "cases": len(cases),
        "by_status": dict(sorted(Counter(c.status.value for c in cases).items())),
        "by_category": dict(sorted(Counter(c.triage.category.value for c in triaged).items())),
        "by_route": dict(sorted(Counter(c.route.value for c in triaged if c.route).items())),
        "escalation_rate": _ratio(sum(c.route is Route.ESCALATE for c in triaged), len(triaged)),
        "draft_only_rate": _ratio(sum(c.route is Route.DRAFT_ONLY for c in triaged), len(triaged)),
        "awaiting_human": sum(c.status is Status.AWAITING_APPROVAL for c in cases),
        "human_decisions": human_decisions,
        "approved_as_is": approved_as_is,
        "edited_by_human": edited,
        "rejected": rejected,
        "human_edit_rate": _ratio(edited, human_decisions),
        "sent": actions["send"],
        "send_blocked": actions["send_blocked"],
        "decisions_refused": actions["decision_refused"],
        "agent_errors": actions["error"],
        "model_calls": len(llm_events),
        "live_model_calls": len(latencies),
        "tokens_input": sum(e.get("tokens", {}).get("input", 0) for e in llm_events),
        "tokens_output": sum(e.get("tokens", {}).get("output", 0) for e in llm_events),
        "avg_live_latency_ms": round(sum(latencies) / len(latencies)) if latencies else None,
    }
