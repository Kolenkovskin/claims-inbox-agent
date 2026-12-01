"""Case store (SQLite). One case per inbound message."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, Field

from .models import Route, Status, TriageResult


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def content_sha256(subject: str, body: str) -> str:
    return hashlib.sha256(f"{subject}\n\n{body}".encode("utf-8")).hexdigest()


class Case(BaseModel):
    case_id: str
    status: Status = Status.NEW
    triage: TriageResult | None = None
    route: Route | None = None
    reasons: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    draft_subject: str | None = None
    draft_body: str | None = None
    # What a human approved. Only this text can ever be sent.
    final_subject: str | None = None
    final_body: str | None = None
    decision: str | None = None  # approved | edited | rejected
    decided_by: str | None = None
    approved_sha256: str | None = None
    error: str | None = None
    updated_at: str = Field(default_factory=utcnow)


_COLUMNS = [
    "case_id", "status", "triage", "route", "reasons", "missing", "draft_subject",
    "draft_body", "final_subject", "final_body", "decision", "decided_by",
    "approved_sha256", "error", "updated_at",
]


class CaseStore:
    def __init__(self, path: Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS cases ("
            + ", ".join(f"{c} TEXT" + (" PRIMARY KEY" if c == "case_id" else "") for c in _COLUMNS)
            + ")"
        )
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    def get(self, case_id: str) -> Case | None:
        row = self.db.execute(
            f"SELECT {', '.join(_COLUMNS)} FROM cases WHERE case_id = ?", (case_id,)
        ).fetchone()
        return self._from_row(row) if row else None

    def list(self, status: Status | None = None) -> list[Case]:
        sql = f"SELECT {', '.join(_COLUMNS)} FROM cases"
        args: tuple = ()
        if status is not None:
            sql += " WHERE status = ?"
            args = (status.value,)
        return [self._from_row(r) for r in self.db.execute(sql + " ORDER BY case_id", args)]

    def save(self, case: Case) -> Case:
        case.updated_at = utcnow()
        data = case.model_dump(mode="json")
        values = [
            json.dumps(data[c], ensure_ascii=False) if c in ("triage", "reasons", "missing") else data[c]
            for c in _COLUMNS
        ]
        self.db.execute(
            f"INSERT OR REPLACE INTO cases ({', '.join(_COLUMNS)}) VALUES ({', '.join('?' * len(_COLUMNS))})",
            values,
        )
        self.db.commit()
        return case

    @staticmethod
    def _from_row(row) -> Case:
        data = dict(zip(_COLUMNS, row))
        for key in ("triage", "reasons", "missing"):
            data[key] = json.loads(data[key]) if data[key] is not None else None
        data["reasons"] = data["reasons"] or []
        data["missing"] = data["missing"] or []
        return Case.model_validate(data)
