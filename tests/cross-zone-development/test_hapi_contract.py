from __future__ import annotations

import json
import pathlib
import re
import sys
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "plugins" / "cross-zone-development"
SKILL = PLUGIN / "skills" / "cross-zone-development"
sys.path.insert(0, str(PLUGIN))
from cross_zone.protocol import ProtocolError, open_event, parse, wire
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}\Z")
OPEN_ID = re.compile(r"green-open-[0-9a-f]+\Z")
SESSION_URL = re.compile(r"sessions/[A-Za-z0-9][A-Za-z0-9-]{0,127}\Z")


def validate_open(event: object) -> dict[str, object]:
    if not isinstance(event, dict):
        raise ValueError("OPEN must be an object")
    required = {"protocol", "type", "event_id", "version"}
    if not required <= set(event) <= required | {"capabilities", "session_url"}:
        raise ValueError("OPEN fields do not match")
    if event["protocol"] != "cross-zone/v3" or event["type"] != "OPEN":
        raise ValueError("not an OPEN event")
    if not isinstance(event["event_id"], str) or not OPEN_ID.fullmatch(event["event_id"]):
        raise ValueError("invalid event ID")
    if not isinstance(event["version"], str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", event["version"]):
        raise ValueError("invalid Bridge version")
    if "session_url" in event and (not isinstance(event["session_url"], str) or not SESSION_URL.fullmatch(event["session_url"])):
        raise ValueError("invalid session URL")
    return event


class HapiContractTest(unittest.TestCase):
    def test_green_open_is_green_originated_and_not_task_bound(self) -> None:
        event = validate_open({
            "protocol": "cross-zone/v3",
            "type": "OPEN",
            "event_id": "green-open-0123456789abcdef",
            "version": "0.6.0",
            "session_url": "sessions/01234567-89ab-cdef-0123-456789abcdef",
        })
        self.assertNotIn("session_url", validate_open(open_event()))
        for capability in ("send.agy-command.v1", "send.claude-command.v1", "send.pi-command.v1"):
            self.assertIn(capability, open_event()["capabilities"])
        self.assertNotIn("task_id", event)
        self.assertNotIn("iteration", event)
        self.assertNotIn("revision", event)

    def test_open_rejects_task_fields_hosts_queries_and_traversal(self) -> None:
        base = {
            "protocol": "cross-zone/v3",
            "type": "OPEN",
            "event_id": "green-open-0123456789abcdef",
            "version": "0.6.0",
            "session_url": "sessions/01234567-89ab-cdef-0123-456789abcdef",
        }
        invalid = [
            {**base, "task_id": "task-1"},
            {**base, "target": "green-dev"},
            {**base, "version": "v3"},
            {k: v for k, v in base.items() if k != "version"},
            {**base, "event_id": "blue-open-0123"},
            {**base, "session_url": "https://hapi.example/sessions/id"},
            {**base, "session_url": "sessions/id?token=secret"},
            {**base, "session_url": "sessions/../other"},
            {**base, "session_url": "sessions/%2e%2e/other"},
        ]
        for event in invalid:
            with self.subTest(event=event), self.assertRaises(ValueError):
                validate_open(event)

    def test_templates_keep_session_and_state_out_of_configuration(self) -> None:
        for name in ("config.example.json", "config.windows.json"):
            config = json.loads((PLUGIN / name).read_text(encoding="utf-8"))
            self.assertEqual(config["access_key"], "REPLACE_WITH_HAPI_ACCESS_KEY")
            self.assertNotIn("session_id", config)
            self.assertNotIn("session_url", config)
            self.assertNotIn("state_dir", config)
            self.assertNotIn("workspace_dir", config)
            self.assertNotIn("key_env", config)
            self.assertNotIn("task_binding", config)
            self.assertNotIn("repositories", config)
            self.assertNotIn("profiles", config)
            self.assertNotIn("profile", config)
            self.assertNotIn("egress_deny_patterns", config)
            self.assertNotIn("token", config)
            self.assertNotIn("target", config)
            self.assertEqual(config["max_questions"], 3)

    def test_skill_routes_open_and_preserves_result_invariants(self) -> None:
        protocol = (SKILL / "references" / "protocol.md").read_text(encoding="utf-8")
        blue = (SKILL / "references" / "blue-zone.md").read_text(encoding="utf-8")
        green = (SKILL / "references" / "green-zone.md").read_text(encoding="utf-8")
        self.assertIn("## Green-originated requests", protocol)
        self.assertIn("never apply TASK validation", protocol)
        self.assertNotIn("send one formal TASK", blue)
        self.assertIn("blue neither requests nor names", blue)
        self.assertIn("send.agy-command.v1", blue)
        self.assertIn("send.claude-command.v1", blue)
        self.assertIn("send.pi-command.v1", blue)
        self.assertIn("cross-zone-send - <", blue)
        self.assertIn("Git 模式", blue)
        self.assertIn("<plugin-dir>/start-bridge.sh open <session-url>", green)
        self.assertIn("runtime inputs", green)
        self.assertIn("`.state/<session-id>`", green)
        self.assertIn("every requested check", protocol)
        self.assertIn("egress_reviewed=true", protocol)
        self.assertIn("creates a task-owned commit, and pushes", protocol)
        self.assertIn("prepares an isolated clean", protocol)

        examples = [json.loads(block) for block in re.findall(r"```json\n(.*?)\n```", protocol, re.DOTALL)]
        connections = [event for event in examples if event["type"] == "OPEN"]
        self.assertEqual(len(connections), 1)
        validate_open(connections[0])
        tasks = [event for event in examples if event["type"] == "TASK"]
        self.assertEqual(len(tasks), 2)
        task = tasks[0]
        self.assertNotIn("repository", task)
        self.assertNotIn("scope_profile", task)
        self.assertEqual(task["revision"], "0123456789012345678901234567890123456789")
        general_task = tasks[1]
        self.assertNotIn("revision", general_task)
        self.assertEqual(general_task["task_id"], "machine-time")

    def test_blue_connection_controls_are_rejected(self) -> None:
        for kind in ("OPEN", "CLOSE", "FORCE_OPEN"):
            with self.subTest(kind=kind), self.assertRaises(ProtocolError):
                parse(wire({"protocol": "cross-zone/v3", "type": kind, "event_id": "blue-connect-1"}))

    def test_release_metadata_is_consistent(self) -> None:
        import tomllib
        project = tomllib.loads((PLUGIN / "pyproject.toml").read_text())["project"]
        version = project["version"]
        self.assertEqual(version, "1.2.3")
        self.assertTrue(any(dep.startswith("httpx[http2]") for dep in project["dependencies"]))
        manifest = json.loads((PLUGIN / ".codex-plugin/plugin.json").read_text())
        self.assertEqual(manifest["version"], version)
        claude_manifest = json.loads((PLUGIN / ".claude-plugin/plugin.json").read_text())
        self.assertEqual(claude_manifest["version"], version)
        claude_marketplace = json.loads((ROOT / ".claude-plugin/marketplace.json").read_text())
        self.assertIn("cross-zone-development", [entry["name"] for entry in claude_marketplace["plugins"]])
        self.assertIn(f'__version__ = "{version}"', (PLUGIN / "cross_zone/__init__.py").read_text())

    def test_removed_github_transport_is_not_shipped(self) -> None:
        self.assertFalse((SKILL / "references" / "github-access.md").exists())
        self.assertFalse((SKILL / "scripts" / "github_issue.py").exists())

    def test_green_runtime_is_shipped(self) -> None:
        for relative in (
            "start-bridge.sh",
            "watch-bridge.sh",
            "install-wiki.sh",
            "pyproject.toml",
            "cross_zone/__main__.py",
            "cross_zone/agent.py",
            "cross_zone/cli.py",
            "cross_zone/controller.py",
            "cross_zone/egress.py",
            "cross_zone/hapi.py",
            "cross_zone/protocol.py",
            "cross_zone/store.py",
            "tests/test_bridge.py",
        ):
            with self.subTest(relative=relative):
                self.assertTrue((PLUGIN / relative).is_file())


if __name__ == "__main__":
    unittest.main()
