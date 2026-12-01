"""MCP server for agents (official Python MCP SDK, FastMCP).

Permissions are cut on the server, not in a prompt: an agent connected here can
read the inbox, triage, draft and *ask* for approval. There is deliberately no
tool to approve, edit, reject or send - those exist only in the human CLI, and
the outbox re-checks the human approval on its own anyway.

Run:  claims-inbox-mcp            (stdio transport)
"""

from __future__ import annotations

import os
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from .desk import ClaimsDesk
from .store import Case

AGENT_TOOLS = ("list_inbox", "triage_message", "draft_reply", "request_approval", "audit_log")


def _case_view(case: Case) -> dict:
    t = case.triage
    return {
        "case_id": case.case_id,
        "status": case.status.value,
        "category": t.category.value if t else None,
        "language": t.language if t else None,
        "confidence": t.confidence if t else None,
        "fields": t.fields.model_dump(mode="json", exclude_none=True) if t else None,
        "risk_flags": t.risk_flags if t else [],
        "route": case.route.value if case.route else None,
        "reasons": case.reasons,
        "missing": case.missing,
        "draft": {"subject": case.draft_subject, "body": case.draft_body} if case.draft_body else None,
        "error": case.error,
    }


def build_server(desk: ClaimsDesk) -> FastMCP:
    mcp = FastMCP(
        "claims-inbox",
        instructions=(
            "Triage and draft replies for an insurance broker's inbox. You cannot send, "
            "approve or reject: request_approval hands the case to a human reviewer."
        ),
    )

    @mcp.tool()
    def list_inbox() -> list[dict]:
        """List inbound messages with their case status."""
        out = []
        for msg in desk.inbox.list():
            case = desk.store.get(msg.message_id)
            out.append({
                "message_id": msg.message_id,
                "from": msg.sender,
                "subject": msg.subject,
                "status": case.status.value if case else "new",
            })
        return out

    @mcp.tool()
    def triage_message(message_id: str) -> dict:
        """Classify one message, extract typed fields, find missing data and decide its route."""
        return _case_view(desk.triage(message_id))

    @mcp.tool()
    def draft_reply(message_id: str) -> dict:
        """Draft a reply in the customer's language. Drafting again revokes any earlier approval."""
        return _case_view(desk.draft(message_id))

    @mcp.tool()
    def request_approval(message_id: str, note: str = "") -> dict:
        """Hand a drafted case to the human review queue. This does not send anything."""
        case = desk.request_approval(message_id, note=note)
        return {**_case_view(case), "next": "waiting for a human reviewer (approve / edit / reject)"}

    @mcp.tool()
    def audit_log(case_id: str | None = None, limit: int = 50) -> list[dict]:
        """Read audit records, optionally for one case (most recent last)."""
        return desk.audit.read(case_id=case_id, limit=max(1, min(limit, 500)))

    return mcp


def main() -> None:
    root = Path(os.environ.get("CLAIMS_ROOT") or Path.cwd()).resolve()
    build_server(ClaimsDesk.from_root(root)).run()  # stdio


if __name__ == "__main__":
    main()
