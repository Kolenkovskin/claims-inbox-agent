"""MCP server, exercised through a real MCP client session (in-memory transport)."""

from __future__ import annotations

import json

import anyio
from mcp.shared.memory import create_connected_server_and_client_session

from claims_inbox.mcp_server import AGENT_TOOLS, build_server
from claims_inbox.models import Status

from .conftest import outbox_files

CASE = "02-en-home-water-claim"


def _payload(result):
    assert not result.isError, result.content
    if result.structuredContent is not None:
        data = result.structuredContent
        return data.get("result", data)
    return json.loads(result.content[0].text)


def run(desk, scenario):
    async def main():
        async with create_connected_server_and_client_session(build_server(desk)) as session:
            return await scenario(session)

    return anyio.run(main)


def test_agent_gets_no_approve_or_send_tool(desk):
    async def scenario(session):
        return {t.name for t in (await session.list_tools()).tools}

    names = run(desk, scenario)
    assert names == set(AGENT_TOOLS)
    for forbidden in ("send", "approve", "reject", "edit"):
        assert not any(forbidden in n for n in names)


def test_agent_flow_over_mcp_ends_in_human_queue(desk):
    async def scenario(session):
        inbox = _payload(await session.call_tool("list_inbox", {}))
        triage = _payload(await session.call_tool("triage_message", {"message_id": CASE}))
        draft = _payload(await session.call_tool("draft_reply", {"message_id": CASE}))
        req = _payload(await session.call_tool("request_approval", {"message_id": CASE, "note": "routine"}))
        log = _payload(await session.call_tool("audit_log", {"case_id": CASE}))
        return inbox, triage, draft, req, log

    inbox, triage, draft, req, log = run(desk, scenario)
    assert len(inbox) == 16 and {m["status"] for m in inbox} == {"new"}
    assert triage["category"] == "claim" and triage["fields"]["policy_number"] == "DEMO-HO-220871"
    assert draft["draft"]["body"].startswith("Dear Sam")
    assert req["status"] == "awaiting_approval"
    assert [r["action"] for r in log] == ["triage", "draft", "request_approval"]

    assert desk.store.get(CASE).status is Status.AWAITING_APPROVAL
    assert outbox_files(desk) == []  # the agent's whole toolset cannot make anything leave


def test_tool_errors_are_reported_not_hidden(desk):
    async def scenario(session):
        unknown = await session.call_tool("triage_message", {"message_id": "../../etc/passwd"})
        early = await session.call_tool("request_approval", {"message_id": CASE})
        return unknown, early

    unknown, early = run(desk, scenario)
    assert unknown.isError
    assert early.isError and "drafted" in early.content[0].text
