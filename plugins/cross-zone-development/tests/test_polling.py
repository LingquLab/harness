"""Deterministic traffic regressions without external services or real sleeps."""

import io
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
from unittest.mock import Mock, patch

from cross_zone.controller import Bridge
from cross_zone.hapi import HapiClient, HapiError
from cross_zone.scheduling import SessionSync
from test_bridge import FakeClient, config, general_task, message


class SessionSyncTests(unittest.TestCase):
    def test_hints_coalesce_and_worker_wakes_do_not_fetch(self):
        sync = SessionSync(5, threading.Event())
        self.assertTrue(sync.due(0))
        for _ in range(1000):
            sync.set()
        self.assertFalse(sync.due(0.5))
        self.assertEqual(sync.wait_seconds(0.5), 0.5)
        self.assertTrue(sync.due(1))
        self.assertFalse(sync.pending.is_set())
        sync.wake.set()  # Worker completion, independent of SSE.
        self.assertFalse(sync.due(2))
        self.assertEqual(sync.wait_seconds(2), 4)
        self.assertTrue(sync.due(6))  # REST fallback, with no further SSE.

    def test_notification_during_fetch_survives_and_small_poll_is_respected(self):
        sync = SessionSync(0.1, threading.Event())
        self.assertTrue(sync.due(0))
        sync.set()  # Arrives after due() cleared hints, while REST is in flight.
        self.assertFalse(sync.due(0.05))
        self.assertTrue(sync.due(0.1))


SESSION = "01234567-89ab-cdef-0123-456789abcdef"


class BridgeLoopTests(unittest.TestCase):
    def run_loop(self, sse):
        with tempfile.TemporaryDirectory() as directory:
            cfg = config(directory)
            cfg.update(poll_seconds=5, sse=sse)
            client = FakeClient()
            client.listen = Mock()
            bridge = Bridge(cfg, client)
            bridge.bind()
            clock = [0]
            receiver = []

            def launch_listener(**kwargs):
                receiver.append(kwargs['args'][1])
                return Mock()

            def wait(timeout):
                clock[0] += min(timeout, 0.25)
                if receiver:
                    receiver[0].set()
                else:
                    bridge.wake.set()  # Frequent worker wakes must not force GETs.
                if clock[0] >= 12:
                    bridge.stop.set()

            with patch('cross_zone.controller.time.monotonic', side_effect=lambda: clock[0]), \
                    patch('cross_zone.controller.threading.Thread', side_effect=launch_listener), \
                    patch.object(bridge.wake, 'wait', side_effect=wait), \
                    patch.object(client, 'messages', wraps=client.messages) as messages:
                bridge.run()
            return messages.call_count

    def test_body_timeout_keeps_bridge_running_and_retries_same_outbox_message(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = config(directory)
            cfg.update(poll_seconds=5, sse=False)
            client = HapiClient(cfg["hub_url"], "fixture-key")
            client.token, client.expires = "jwt", float("inf")
            stalled = io.BytesIO()
            stalled.read = Mock(side_effect=TimeoutError("The read operation timed out"))
            client.opener.open = Mock(side_effect=[stalled, io.BytesIO(b'{"ok": true}')])
            bridge = Bridge(cfg, client)
            with bridge.store.db:
                bridge.store.db.execute("INSERT INTO outbox(id,text,created) VALUES (?,?,?)",
                                        ("stable-id", "result", 0))

            def wait(_timeout):
                if client.opener.open.call_count == 1:
                    sent = bridge.store.db.execute("SELECT sent FROM outbox").fetchone()[0]
                    self.assertFalse(sent)
                else:
                    sent = bridge.store.db.execute("SELECT sent FROM outbox").fetchone()[0]
                    self.assertTrue(sent)
                    bridge.stop.set()

            with patch.object(bridge, "catch_up"), \
                    patch.object(bridge.wake, "wait", side_effect=wait), \
                    self.assertLogs("cross_zone.controller", level="WARNING") as logs:
                bridge.run()
            first, retry = [call.args[0] for call in client.opener.open.call_args_list]
            self.assertEqual(first.data, retry.data)
            self.assertIn("Outbound messages retained for retry", "\n".join(logs.output))

    def test_transient_poll_url_errors_warn_only_at_three_consecutive_failures(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = config(directory)
            cfg.update(poll_seconds=5, sse=False)
            client = HapiClient(cfg["hub_url"], "fixture-key")
            client.token, client.expires = "jwt", float("inf")
            healthy_page = io.BytesIO(
                b'{"messages": [], "page": {"epoch": 1, "direction": "after", "hasMore": false, '
                b'"nextAfterAt": 10, "nextAfterSeq": 1, "snapshotHeadAt": 10, "snapshotHeadSeq": 1}}'
            )
            client.opener.open = Mock(
                side_effect=[
                    io.BytesIO(b'{"messages": [], "page": {"epoch": 1, "snapshotHeadAt": 10, "snapshotHeadSeq": 1}}'),
                    urllib.error.URLError("transient-1"),
                    urllib.error.URLError("transient-2"),
                    urllib.error.URLError("transient-3"),
                    healthy_page,
                    urllib.error.URLError("transient-after-recovery"),
                ]
            )
            bridge = Bridge(cfg, client)
            bridge.bind()
            clock = [0]

            def wait(timeout):
                clock[0] += max(timeout, 5)
                if client.opener.open.call_count >= 6:
                    bridge.stop.set()

            with patch("cross_zone.controller.time.monotonic", side_effect=lambda: clock[0]), \
                    patch.object(bridge.wake, "wait", side_effect=wait), \
                    self.assertLogs("cross_zone", level="DEBUG") as logs:
                bridge.run()
            warnings = [line for line in logs.output if line.startswith("WARNING:")]
            self.assertEqual(len(warnings), 2)
            self.assertTrue(any("consecutive_failures=3" in line for line in warnings))
            self.assertTrue(any("Hub unavailable; retrying" in line for line in warnings))
            debugs = [line for line in logs.output if line.startswith("DEBUG:") and "Hub unavailable; retrying" in line]
            self.assertEqual(len(debugs), 3)

    def test_incompatible_pagination_reopens_without_replaying_or_dropping_tasks(self):
        for problem in ("missing-page", "wrong-direction", "stalled-cursor"):
            with self.subTest(problem=problem), tempfile.TemporaryDirectory() as directory:
                cfg = config(directory)
                cfg.update(poll_seconds=5, sse=False)
                client = FakeClient()
                accepted = general_task(task_id="accepted")
                client.rows = [message(accepted, 1)]
                bridge = Bridge(cfg, client)
                bridge.max_concurrent_tasks = 0
                bridge.bind()
                with bridge.store.db:
                    bridge._accept(accepted)

                client.rows.append(message(general_task(task_id="skipped", event_id="blue-skipped"), 2))
                snapshot = client.messages(cfg["session_id"], limit=1)
                healthy = client.messages(cfg["session_id"], limit=100, afterSeq=2)
                bad = client.messages(cfg["session_id"], limit=100, afterSeq=1)
                if problem == "missing-page":
                    del bad["page"]
                elif problem == "wrong-direction":
                    bad["page"]["direction"] = "latest"
                else:
                    bad["page"].update(hasMore=True, nextAfterAt=1000, nextAfterSeq=1)

                clock = [0]
                def wait(timeout):
                    clock[0] += timeout
                    self.assertEqual(bridge.store.get_task("accepted", 1)["state"], "QUEUED")
                    self.assertIsNone(bridge.store.get_task("skipped", 1))
                    if clock[0] >= 15:
                        bridge.stop.set()

                with patch.object(client, "messages", side_effect=[bad, {}, snapshot, healthy]) as fetch, \
                        patch("cross_zone.controller.time.monotonic", side_effect=lambda: clock[0]), \
                        patch.object(bridge.wake, "wait", side_effect=wait), \
                        self.assertLogs("cross_zone.controller", level="WARNING"):
                    bridge.run()

                first, failed_reopen, reopened, resumed = [call.kwargs for call in fetch.call_args_list]
                self.assertEqual(first["afterSeq"], 1)
                self.assertEqual(failed_reopen, {"limit": 1})
                self.assertEqual(reopened, {"limit": 1})
                self.assertEqual(resumed["afterSeq"], 2)
                opens = [event for _, event in client.sent if event["type"] == "OPEN"]
                self.assertEqual(len(opens), 1)
                self.assertNotIn("session_url", opens[0])

    def test_worker_wakes_preserve_rest_fallback_cadence(self):
        self.assertEqual(self.run_loop(False), 3)  # t=0,5,10

    def test_explicit_bridge_also_coalesces_sse_hints(self):
        self.assertEqual(self.run_loop(True), 12)  # t=0..11, despite 4 hints/sec


class SseBackoffTests(unittest.TestCase):
    def exercise(self, durations):
        clock, delays, requests = [0], [], []
        stop, wake = threading.Event(), threading.Event()
        client = HapiClient('http://localhost/', 'fixture-key')

        def open_stream(path, **kwargs):
            requests.append((path, kwargs))
            stream = io.BytesIO(b'id: saved-event\ndata: {}\n\n')
            stream.headers = {'Content-Type': 'text/event-stream'}
            original = stream.readline
            duration = durations[len(requests) - 1]

            def read(size):
                line = original(size)
                if not line:
                    clock[0] += duration
                return line

            stream.readline = read
            return stream

        def wait(delay):
            delays.append(delay)
            clock[0] += delay
            if len(delays) == len(durations):
                stop.set()

        with patch.object(client, 'authenticate', return_value='fixture-token'), \
                patch.object(client, '_open', side_effect=open_stream), \
                patch('cross_zone.hapi.time.monotonic', side_effect=lambda: clock[0]), \
                patch.object(stop, 'wait', side_effect=wait):
            client.listen(SESSION, wake, stop)
        self.assertTrue(wake.is_set())
        self.assertEqual(requests[1][1]['headers']['Last-Event-ID'], 'saved-event')
        self.assertEqual(requests[0][1]['headers']['Authorization'], 'Bearer fixture-token')
        return delays

    def test_successful_headers_with_immediate_eof_back_off(self):
        self.assertEqual(self.exercise([0] * 8), [1, 2, 4, 8, 16, 30, 30, 30])

    def test_only_stable_stream_resets_backoff(self):
        self.assertEqual(self.exercise([0, 0, 30, 0]), [1, 2, 1, 2])
