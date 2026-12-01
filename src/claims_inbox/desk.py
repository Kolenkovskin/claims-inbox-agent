"""The claims desk: agent steps, human decisions and the wiring between them.

Agent steps (also exposed over MCP): triage -> draft -> request_approval.
Human steps (CLI only, never MCP): approve | edit | reject.
Sending goes through Outbox, which enforces the approval gate on its own.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .audit import AuditLog
from .inbox import Inbox
from .llm import LLM, AgentError, make_llm
from .models import LLMCall, Status
from .outbox import Outbox
from .policy import Policy, can_approve_as_is, can_send_human_text, decide
from .store import Case, CaseStore, content_sha256

AGENT = "agent"


class DecisionRefused(PermissionError):
    pass


@dataclass
class Paths:
    root: Path

    @property
    def samples(self) -> Path:
        return self.root / "samples"

    @property
    def fixtures(self) -> Path:
        return self.root / "fixtures" / "recorded"

    @property
    def policy(self) -> Path:
        return self.root / "config" / "policy.toml"

    @property
    def var(self) -> Path:
        return self.root / "var"


def _llm_details(call: LLMCall) -> dict:
    return {
        "model": call.model,
        "mode": call.mode,
        "latency_ms": call.latency_ms,
        "tokens": {"input": call.usage.input_tokens, "output": call.usage.output_tokens},
    }


class ClaimsDesk:
    def __init__(
        self,
        inbox: Inbox,
        llm: LLM,
        policy: Policy,
        store: CaseStore,
        audit: AuditLog,
        outbox_dir: Path,
    ):
        self.inbox = inbox
        self.llm = llm
        self.policy = policy
        self.store = store
        self.audit = audit
        self.outbox = Outbox(outbox_dir, store, audit, policy, inbox)

    @classmethod
    def from_root(cls, root: Path, var_dir: Path | None = None, llm: LLM | None = None) -> "ClaimsDesk":
        p = Paths(Path(root))
        var = Path(var_dir) if var_dir else p.var
        return cls(
            inbox=Inbox(p.samples),
            llm=llm or make_llm(p.fixtures),
            policy=Policy.load(p.policy),
            store=CaseStore(var / "claims.db"),
            audit=AuditLog(var / "audit.jsonl"),
            outbox_dir=var / "outbox",
        )

    # ---------------------------------------------------------------- agent

    def _case(self, case_id: str) -> Case:
        self.inbox.get(case_id)  # raises KeyError for unknown ids
        return self.store.get(case_id) or Case(case_id=case_id)

    def _fail(self, case: Case, step: str, exc: Exception) -> Case:
        case.status = Status.ERROR
        case.error = f"{step}: {exc}"
        self.store.save(case)
        self.audit.append(actor=AGENT, action="error", case_id=case.case_id, step=step, error=str(exc))
        return case

    def triage(self, case_id: str) -> Case:
        case = self._case(case_id)
        if case.status in (Status.APPROVED, Status.SENT):
            raise DecisionRefused(f"{case_id} is already {case.status.value}")
        msg = self.inbox.get(case_id)
        try:
            result, call = self.llm.triage(msg)
        except AgentError as exc:
            return self._fail(case, "triage", exc)
        decision = decide(self.policy, result)
        # Required-but-empty fields first (from config), then what the model noticed.
        missing = list(dict.fromkeys(decision.missing_fields + result.missing_information))
        case = Case(
            case_id=case_id,
            status=Status.TRIAGED,
            triage=result,
            route=decision.route,
            reasons=decision.reasons,
            missing=missing,
        )
        self.store.save(case)
        self.audit.append(
            actor=AGENT, action="triage", case_id=case_id,
            agent_decision={
                "category": result.category.value,
                "language": result.language,
                "confidence": result.confidence,
                "route": decision.route.value,
                "reasons": decision.reasons,
                "missing": missing,
                "risk_flags": result.risk_flags,
            },
            **_llm_details(call),
        )
        return case

    def draft(self, case_id: str) -> Case:
        case = self._case(case_id)
        if case.status is Status.SENT:
            raise DecisionRefused(f"{case_id} was already sent")
        if case.triage is None:
            case = self.triage(case_id)
            if case.status is Status.ERROR:
                return case
        if case.status is Status.APPROVED:
            # A new agent draft invalidates any earlier human approval.
            self.audit.append(
                actor=AGENT, action="approval_revoked", case_id=case_id,
                reason="agent produced a new draft after approval", previous_approver=case.decided_by,
            )
        msg = self.inbox.get(case_id)
        try:
            reply, call = self.llm.draft(msg, case.triage, case.missing)
        except AgentError as exc:
            return self._fail(case, "draft", exc)
        case.draft_subject, case.draft_body = reply.subject, reply.body
        case.final_subject = case.final_body = None
        case.decision = case.decided_by = case.approved_sha256 = None
        case.status = Status.DRAFTED
        case.error = None
        self.store.save(case)
        self.audit.append(
            actor=AGENT, action="draft", case_id=case_id,
            agent_decision={"language": reply.language, "subject": reply.subject},
            content_sha256=content_sha256(reply.subject, reply.body),
            **_llm_details(call),
        )
        return case

    def request_approval(self, case_id: str, note: str = "") -> Case:
        case = self._case(case_id)
        if case.status is not Status.DRAFTED:
            raise DecisionRefused(f"{case_id}: can only request approval for a drafted case, not '{case.status.value}'")
        case.status = Status.AWAITING_APPROVAL
        self.store.save(case)
        self.audit.append(
            actor=AGENT, action="request_approval", case_id=case_id,
            route=case.route.value if case.route else None, reasons=case.reasons, note=note,
        )
        return case

    def process(self, case_id: str) -> Case:
        """Full agent pass for one message: triage, draft, hand to a human."""
        case = self.triage(case_id)
        if case.status is Status.ERROR:
            return case
        case = self.draft(case_id)
        if case.status is Status.ERROR:
            return case
        return self.request_approval(case_id, note="automatic pass")

    def process_inbox(self) -> list[Case]:
        out = []
        for msg in self.inbox.list():
            existing = self.store.get(msg.message_id)
            if existing and existing.status not in (Status.NEW, Status.ERROR):
                out.append(existing)
                continue
            out.append(self.process(msg.message_id))
        return out

    # ---------------------------------------------------------------- human

    def _awaiting(self, case_id: str, reviewer: str, action: str) -> Case:
        case = self.store.get(case_id)
        if case is None or case.status is not Status.AWAITING_APPROVAL:
            status = case.status.value if case else "unknown"
            self._refuse(case_id, reviewer, action, f"case is '{status}', not awaiting approval")
        return case

    def _refuse(self, case_id: str, reviewer: str, action: str, why: str) -> None:
        self.audit.append(
            actor=f"human:{reviewer}", action="decision_refused", case_id=case_id,
            attempted=action, reason=why,
        )
        raise DecisionRefused(f"{case_id}: {why}")

    def approve(self, case_id: str, reviewer: str) -> Case:
        case = self._awaiting(case_id, reviewer, "approve")
        ok, why = can_approve_as_is(self.policy, case.route, reviewer)
        if not ok:
            self._refuse(case_id, reviewer, "approve", why)
        case.final_subject, case.final_body = case.draft_subject, case.draft_body
        return self._approved(case, reviewer, "approved", edited=False)

    def edit(self, case_id: str, reviewer: str, body: str, subject: str | None = None) -> Case:
        case = self._awaiting(case_id, reviewer, "edit")
        ok, why = can_send_human_text(self.policy, case.route, reviewer)
        if not ok:
            self._refuse(case_id, reviewer, "edit", why)
        if not body.strip():
            self._refuse(case_id, reviewer, "edit", "edited body is empty")
        case.final_subject = subject if subject is not None else case.draft_subject
        case.final_body = body.strip()
        return self._approved(case, reviewer, "edited", edited=True)

    def _approved(self, case: Case, reviewer: str, decision: str, edited: bool) -> Case:
        case.decision = decision
        case.decided_by = reviewer
        case.approved_sha256 = content_sha256(case.final_subject or "", case.final_body or "")
        case.status = Status.APPROVED
        self.store.save(case)
        self.audit.append(
            actor=f"human:{reviewer}", action="edit" if edited else "approve", case_id=case.case_id,
            human_decision=decision, route=case.route.value if case.route else None,
            agent_sha256=content_sha256(case.draft_subject or "", case.draft_body or ""),
            content_sha256=case.approved_sha256,
        )
        return case

    def reject(self, case_id: str, reviewer: str, reason: str) -> Case:
        case = self._awaiting(case_id, reviewer, "reject")
        if self.policy.role_of(reviewer) is None:
            self._refuse(case_id, reviewer, "reject", f"'{reviewer}' is not a configured reviewer")
        case.status = Status.REJECTED
        case.decision = "rejected"
        case.decided_by = reviewer
        self.store.save(case)
        self.audit.append(
            actor=f"human:{reviewer}", action="reject", case_id=case_id,
            human_decision="rejected", reason=reason,
        )
        return case

    def send(self, case_id: str, triggered_by: str) -> Path:
        return self.outbox.send(case_id, triggered_by=triggered_by)
