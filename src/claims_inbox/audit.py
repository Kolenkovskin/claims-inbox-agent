"""Append-only audit log (JSON Lines).

One record per event: who (agent / human / system), what, when, the agent's
decision or the human's decision, prompt version, model, latency and tokens.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .prompts import PROMPT_VERSION
from .store import utcnow

ACTIONS = {
    "triage", "draft", "request_approval", "approval_revoked", "error",  # agent
    "approve", "edit", "reject", "decision_refused",                      # human
    "send", "send_blocked",                                               # outbox
}


class AuditLog:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def append(self, *, actor: str, action: str, case_id: str, **details: Any) -> dict:
        if action not in ACTIONS:
            raise ValueError(f"unknown audit action: {action}")
        record = {
            "ts": utcnow(),
            "actor": actor,
            "action": action,
            "case_id": case_id,
            "prompt_version": PROMPT_VERSION,
            **details,
        }
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        return record

    def read(self, case_id: str | None = None, limit: int | None = None) -> list[dict]:
        if not self.path.exists():
            return []
        records = [
            json.loads(line)
            for line in self.path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        if case_id is not None:
            records = [r for r in records if r["case_id"] == case_id]
        return records[-limit:] if limit else records
