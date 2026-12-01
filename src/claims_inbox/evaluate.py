"""Offline evaluation: agent triage + routing rules vs. human reference labels.

Compares, per message, the category, language, route and key extracted fields
with samples/expected.json. Does not touch the case store or the audit log.

In replay mode this checks the pipeline (schema, rules, routing) against
labels, not the quality of a live model. A live run costs money and needs
--allow-live.
"""

from __future__ import annotations

import json
from pathlib import Path

from .inbox import Inbox
from .llm import LLM, AgentError
from .models import Route
from .policy import Policy, decide

FIELDS = ("category", "language", "route", "policy_number", "incident_date", "claimed_amount", "currency")


def load_expected(path: Path) -> dict[str, dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return {k: v for k, v in data.items() if not k.startswith("_")}


def _same(field: str, expected, got) -> bool:
    if field == "claimed_amount" and expected is not None and got is not None:
        return abs(float(expected) - float(got)) < 0.005
    if field == "policy_number" and expected is not None and got is not None:
        return str(expected).strip().upper() == str(got).strip().upper()
    return expected == got


def run_eval(inbox: Inbox, llm: LLM, policy: Policy, expected: dict[str, dict]) -> dict:
    correct = {f: 0 for f in FIELDS}
    mismatches: list[dict] = []
    errors: list[dict] = []
    exp_escalate = got_escalate = caught_escalate = 0
    missed_escalations: list[str] = []
    scored = 0

    for message_id, labels in sorted(expected.items()):
        try:
            msg = inbox.get(message_id)
            triage, _ = llm.triage(msg)
        except (KeyError, AgentError) as exc:
            errors.append({"message_id": message_id, "error": str(exc)})
            continue
        scored += 1
        route = decide(policy, triage).route
        got = {
            "category": triage.category.value,
            "language": triage.language,
            "route": route.value,
            "policy_number": triage.fields.policy_number,
            "incident_date": triage.fields.incident_date.isoformat() if triage.fields.incident_date else None,
            "claimed_amount": triage.fields.claimed_amount,
            "currency": triage.fields.currency,
        }
        for field in FIELDS:
            if _same(field, labels.get(field), got[field]):
                correct[field] += 1
            else:
                mismatches.append(
                    {"message_id": message_id, "field": field, "expected": labels.get(field), "got": got[field]}
                )
        should = labels.get("route") == Route.ESCALATE.value
        did = route is Route.ESCALATE
        exp_escalate += should
        got_escalate += did
        caught_escalate += should and did
        if should and not did:
            missed_escalations.append(message_id)

    unlabelled = sorted({m.message_id for m in inbox.list()} - set(expected))
    ratio = lambda a, b: round(a / b, 3) if b else None  # noqa: E731
    return {
        "labelled": len(expected),
        "scored": scored,
        "errors": errors,
        "unlabelled_messages": unlabelled,
        "field_accuracy": {f: ratio(correct[f], scored) for f in FIELDS},
        "route_accuracy": ratio(correct["route"], scored),
        "escalation_rate_expected": ratio(exp_escalate, scored),
        "escalation_rate_predicted": ratio(got_escalate, scored),
        "escalation_recall": ratio(caught_escalate, exp_escalate),
        "missed_escalations": missed_escalations,
        "mismatches": mismatches,
    }


def format_report(r: dict, mode: str) -> str:
    lines = [f"eval over {r['scored']}/{r['labelled']} labelled messages (mode: {mode})", ""]
    lines.append("field accuracy:")
    for field, acc in r["field_accuracy"].items():
        lines.append(f"  {field:<16} {'-' if acc is None else f'{acc:.1%}'}")
    lines += [
        "",
        f"route accuracy          {r['route_accuracy']:.1%}" if r["route_accuracy"] is not None else "route accuracy -",
        f"escalation rate         predicted {r['escalation_rate_predicted']:.1%} / expected {r['escalation_rate_expected']:.1%}"
        if r["scored"] else "escalation rate -",
        f"escalation recall       {r['escalation_recall']:.1%}" if r["escalation_recall"] is not None else "escalation recall -",
        f"missed escalations      {', '.join(r['missed_escalations']) or 'none'}",
        f"errors                  {len(r['errors'])}",
    ]
    if r["mismatches"]:
        lines += ["", "mismatches:"]
        lines += [f"  {m['message_id']}: {m['field']} expected {m['expected']!r}, got {m['got']!r}" for m in r["mismatches"]]
    if mode == "replay":
        lines += ["", "note: replay mode checks the pipeline against labels, not the quality of a live model."]
    return "\n".join(lines)
