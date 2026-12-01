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
from .models import LLMCall, Route
from .policy import Policy, decide

# USD per million tokens (input, output), list prices. Unknown models are priced
# at the most expensive known rate so the budget guard errs on the safe side.
PRICES_PER_MTOK = {
    "claude-opus-5-5": (4.0, 20.0),
    "claude-opus-5": (5.0, 25.0),
    "claude-opus-4-8": (5.0, 25.0),
}


def call_cost_usd(call: LLMCall) -> float:
    model = call.model.removeprefix("replay:")
    if call.mode == "replay":
        return 0.0
    price_in, price_out = PRICES_PER_MTOK.get(model, max(PRICES_PER_MTOK.values()))
    return (call.usage.input_tokens * price_in + call.usage.output_tokens * price_out) / 1_000_000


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


def run_eval(
    inbox: Inbox, llm: LLM, policy: Policy, expected: dict[str, dict], max_usd: float | None = None
) -> dict:
    correct = {f: 0 for f in FIELDS}
    mismatches: list[dict] = []
    errors: list[dict] = []
    exp_escalate = got_escalate = caught_escalate = 0
    missed_escalations: list[str] = []
    scored = 0
    predictions: dict[str, dict] = {}
    calls: list[LLMCall] = []
    spent = 0.0
    budget_stopped = False

    for message_id, labels in sorted(expected.items()):
        if max_usd is not None and calls:
            per_call = spent / len(calls)
            if spent + 2 * per_call > max_usd:  # stop before the next call could cross the ceiling
                budget_stopped = True
                break
        try:
            msg = inbox.get(message_id)
            triage, call = llm.triage(msg)
            calls.append(call)
            spent += call_cost_usd(call)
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
        predictions[message_id] = {**got, "confidence": triage.confidence, "risk_flags": triage.risk_flags}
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
    live = [c for c in calls if c.mode == "live"]
    usage = {
        "model_calls": len(calls),
        "models": sorted({c.model for c in calls}),
        "input_tokens": sum(c.usage.input_tokens for c in calls),
        "output_tokens": sum(c.usage.output_tokens for c in calls),
        "cost_usd": round(spent, 4),
        "avg_latency_ms": round(sum(c.latency_ms for c in live) / len(live)) if live else None,
        "budget_usd": max_usd,
        "budget_stopped": budget_stopped,
    }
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
        "usage": usage,
        "predictions": predictions,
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
    u = r.get("usage")
    if u:
        lines += [
            f"model calls             {u['model_calls']} ({', '.join(u['models']) or '-'})",
            f"tokens                  input {u['input_tokens']:,} / output {u['output_tokens']:,}",
            f"cost                    ${u['cost_usd']:.4f}" + (f" (budget ${u['budget_usd']:.2f})" if u["budget_usd"] else ""),
        ]
        if u["budget_stopped"]:
            lines.append("STOPPED: budget ceiling reached before all messages were scored")
    for e in r["errors"]:
        lines.append(f"  error {e['message_id']}: {e['error']}")
    if r["mismatches"]:
        lines += ["", "mismatches:"]
        lines += [f"  {m['message_id']}: {m['field']} expected {m['expected']!r}, got {m['got']!r}" for m in r["mismatches"]]
    if mode == "replay":
        lines += ["", "note: replay mode checks the pipeline against labels, not the quality of a live model."]
    return "\n".join(lines)
