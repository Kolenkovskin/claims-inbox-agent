"""The only path out of the system.

`Outbox.send` re-checks everything from the stored case instead of trusting
its caller: a case leaves only if a configured human approved it, the
approver's role was allowed for the case's route, and the text being sent is
byte-for-byte the text that human approved. Every refusal is audited.

Here "sending" writes an .eml file to var/outbox/; in production this is the
single place that would call Gmail / Microsoft Graph.
"""

from __future__ import annotations

from email.message import EmailMessage
from pathlib import Path

from .audit import AuditLog
from .inbox import Inbox
from .models import Status
from .policy import Policy, can_approve_as_is, can_send_human_text
from .store import Case, CaseStore, content_sha256

SENDER = "Customer Service Team <service@broker.example>"


class SendBlocked(PermissionError):
    pass


def release_problem(case: Case, policy: Policy) -> str | None:
    """Why this case may NOT leave, or None if a valid human approval covers this exact text."""
    if case.status is not Status.APPROVED:
        return f"status is '{case.status.value}', not 'approved'"
    if case.decision not in ("approved", "edited") or not case.decided_by:
        return "no human approval recorded"
    check = can_approve_as_is if case.decision == "approved" else can_send_human_text
    allowed, why = check(policy, case.route, case.decided_by)
    if not allowed:
        return f"approval by '{case.decided_by}' not valid: {why}"
    if not case.final_body or content_sha256(case.final_subject or "", case.final_body) != case.approved_sha256:
        return "text differs from the approved version"
    return None


class Outbox:
    def __init__(self, folder: Path, store: CaseStore, audit: AuditLog, policy: Policy, inbox: Inbox):
        self.folder = Path(folder)
        self.store = store
        self.audit = audit
        self.policy = policy
        self.inbox = inbox

    def _block(self, case_id: str, reason: str, triggered_by: str) -> None:
        self.audit.append(
            actor="system:outbox", action="send_blocked", case_id=case_id,
            reason=reason, triggered_by=triggered_by,
        )
        raise SendBlocked(f"{case_id}: {reason}")

    def send(self, case_id: str, triggered_by: str) -> Path:
        case = self.store.get(case_id)
        problem = "unknown case" if case is None else release_problem(case, self.policy)
        if problem:
            self._block(case_id, problem, triggered_by)

        original = self.inbox.get(case_id)
        mail = EmailMessage()
        mail["From"] = SENDER
        mail["To"] = original.sender
        mail["Subject"] = case.final_subject or ""
        mail.set_content(case.final_body)
        self.folder.mkdir(parents=True, exist_ok=True)
        path = self.folder / f"{case_id}.eml"
        path.write_bytes(bytes(mail))

        case.status = Status.SENT
        self.store.save(case)
        self.audit.append(
            actor="system:outbox", action="send", case_id=case_id, triggered_by=triggered_by,
            approved_by=case.decided_by, decision=case.decision, content_sha256=case.approved_sha256,
        )
        return path
