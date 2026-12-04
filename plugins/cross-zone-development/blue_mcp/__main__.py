"""Run the blue-zone tools over MCP stdio."""

import json
import os
from pathlib import Path
import re
from typing import Any
import uuid

from mcp.server.fastmcp import FastMCP

from cross_zone.hapi import HapiClient
from cross_zone.protocol import ID, PROTOCOL, ProtocolError, assistant_text, parse, read_wire, wire

OPEN_ID = re.compile(r"green-open-[0-9a-f]+")
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
RESULT_TYPES = {"ACK", "PROGRESS", "QUESTION", "RESULT", "REJECTED"}


def green_event(row):
    envelope = row.get("content")
    if not isinstance(envelope, dict) or envelope.get("role") != "user":
        return None
    content = envelope.get("content")
    if not isinstance(content, dict) or content.get("type") != "text":
        return None
    text = content.get("text")
    if not isinstance(text, str):
        return None
    try:
        event = read_wire(text)
    except ProtocolError:
        return None
    return event if isinstance(event, dict) else None


def create_server(session_id, client):
    server = FastMCP("cross-zone-blue")

    def get_page(before_at, before_seq):
        if client is None:
            raise ValueError("Start in an authenticated HAPI session or configure the explicit Hub credentials")
        if (before_at is None) != (before_seq is None):
            raise ValueError("Provide both before_at and before_seq to read an older page")
        query = {"limit": 100}
        if before_seq is not None:
            query.update(beforeAt=before_at, beforeSeq=before_seq)
        response = client.messages(session_id, **query)
        page = response["page"]
        previous = {"before_at": page["nextBeforeAt"], "before_seq": page["nextBeforeSeq"]} if page["hasMore"] else None
        return response["messages"], previous

    @server.tool(structured_output=True)
    def cross_zone_status(before_at: int | None = None, before_seq: int | None = None) -> dict[str, Any]:
        """Find a green OPEN in one page of the bound session. OPEN is not a liveness check."""
        rows, previous = get_page(before_at, before_seq)
        for row in reversed(rows):
            event = green_event(row)
            if (event and event.get("protocol") == PROTOCOL and event.get("type") == "OPEN"
                    and event.get("session_url") == f"sessions/{session_id}"
                    and isinstance(event.get("version"), str)
                    and VERSION.fullmatch(event["version"])
                    and isinstance(event.get("event_id"), str)
                    and OPEN_ID.fullmatch(event["event_id"])):
                return {"session_id": session_id, "open": event}
        return {"session_id": session_id, "open": None, "previous_page": previous}

    @server.tool(structured_output=True)
    def cross_zone_prepare(event: dict) -> dict[str, Any]:
        """Validate an authorized command. Post its wire text as a standalone assistant message."""
        event = {"protocol": PROTOCOL, "event_id": f"blue-mcp-{uuid.uuid4().hex}", **event}
        payload = wire(event, readable=True)
        parse(payload)
        return {"session_id": session_id, "state": "prepared", "event_id": event["event_id"], "wire": payload}

    @server.tool(structured_output=True)
    def cross_zone_result(task_id: str, iteration: int, revision: str | None = None,
                          before_at: int | None = None, before_seq: int | None = None) -> dict[str, Any]:
        """Read one page of events for a task iteration in the bound session."""
        if not ID.fullmatch(task_id) or iteration < 1:
            raise ValueError("Provide a valid task_id and positive iteration")
        rows, previous = get_page(before_at, before_seq)
        events = []
        sent = False
        for row in rows:
            text = assistant_text(row)
            if text:
                try:
                    event = parse(text)
                except ProtocolError:
                    continue
                if event and event["type"] in {"EXEC", "TASK"}:
                    sent |= (event["task_id"] == task_id and event["iteration"] == iteration
                             and event.get("revision") == revision)
                continue
            event = green_event(row)
            if (event and event.get("type") in RESULT_TYPES and event.get("task_id") == task_id
                    and event.get("iteration") == iteration
                    and ((event.get("protocol") == PROTOCOL and event.get("revision") == revision)
                         or (event.get("type") in {"ACK", "PROGRESS"} and "protocol" not in event))):
                events.append(event)
        return {"session_id": session_id, "task_id": task_id, "iteration": iteration,
                "instruction_seen": sent, "events": events, "previous_page": previous}

    return server


def main():
    trusted = os.environ.get("HAPI_SESSION_ID")
    explicit = os.environ.get("CROSS_ZONE_SESSION_ID")
    session_id = str(uuid.UUID(trusted or explicit or ""))
    if trusted and explicit and str(uuid.UUID(explicit)) != session_id:
        raise ValueError("Configured session differs from HAPI_SESSION_ID")
    url = os.environ.get("CROSS_ZONE_HUB_URL")
    key = os.environ.get("HAPI_ACCESS_KEY")
    if not url and not key and trusted:
        url = os.environ.get("HAPI_API_URL")
        key = os.environ.get("CLI_API_TOKEN")
        if url and not key:
            home = Path(os.environ.get("HAPI_HOME") or Path.home() / ".hapi")
            try:
                key = json.loads((home / "settings.json").read_text())["cliApiToken"]
            except (FileNotFoundError, KeyError):
                pass
    client = HapiClient(url, key) if url and key else None
    create_server(session_id, client).run(transport="stdio")


if __name__ == "__main__":
    main()
