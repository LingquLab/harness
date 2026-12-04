"""Exercise the optional blue MCP against the existing green Bridge."""

import asyncio
from contextlib import closing
import importlib.util
import tempfile
import unittest

from cross_zone.controller import Bridge
from cross_zone.protocol import open_event, read_wire, wire
from test_bridge import FakeClient, config, message

SESSION_ID = "cf40839e-c4a7-4836-b2fb-d87aad740363"


def green_message(event, seq):
    return {"seq": seq, "content": {"role": "user", "content": {"type": "text", "text": wire(event)}}}


@unittest.skipUnless(importlib.util.find_spec("mcp"), "install the optional blue-mcp extra")
class BlueMcpTests(unittest.IsolatedAsyncioTestCase):
    async def test_prepare_publish_and_read_result(self):
        from mcp.shared.memory import create_connected_server_and_client_session
        from blue_mcp.__main__ import create_server

        with tempfile.TemporaryDirectory() as directory:
            cfg = config(directory)
            cfg.update(session_id=SESSION_ID, exec_live_log=False)
            backend = FakeClient()
            backend.rows.append(green_message(open_event(f"sessions/{SESSION_ID}"), 1))
            bridge = Bridge(cfg, backend)
            with closing(bridge):
                bridge.bind()
                async with create_connected_server_and_client_session(create_server(SESSION_ID, backend)) as client:
                    status = await client.call_tool("cross_zone_status", {})
                    self.assertFalse(status.isError)
                    self.assertEqual(status.structuredContent["open"]["session_url"], f"sessions/{SESSION_ID}")

                    command = {"type": "EXEC", "task_id": "mcp-smoke", "iteration": 1,
                               "execution_timeout_seconds": 10,
                               "execution": {"interpreter": "python", "script": "print('mcp-smoke-ok')"}}
                    invalid = await client.call_tool("cross_zone_prepare", {"event": {**command, "session_id": "other"}})
                    self.assertTrue(invalid.isError)
                    prepared = await client.call_tool("cross_zone_prepare", {"event": command})
                    self.assertFalse(prepared.isError)
                    instruction = prepared.structuredContent
                    self.assertEqual(instruction["state"], "prepared")
                    self.assertEqual(len(backend.rows), 1)

                    event = read_wire(instruction["wire"])
                    row = message(event, 2)
                    row["content"]["content"]["data"]["message"] = instruction["wire"]
                    backend.rows.append(row)
                    bridge.catch_up()
                    bridge.work()
                    try:
                        async with asyncio.timeout(5):
                            while bridge.active:
                                await asyncio.sleep(0.01)
                                bridge.work()
                    finally:
                        bridge.flush()
                    for _, event in backend.sent:
                        backend.rows.append(green_message(event, len(backend.rows) + 1))

                    fetched = await client.call_tool("cross_zone_result", {"task_id": "mcp-smoke", "iteration": 1})
                    self.assertFalse(fetched.isError)
                    result = fetched.structuredContent
                    self.assertTrue(result["instruction_seen"])
                    self.assertEqual([event["status"] for event in result["events"]], ["PASS"])
                    self.assertIn("mcp-smoke-ok", result["events"][0]["summary"])


if __name__ == "__main__":
    unittest.main()
