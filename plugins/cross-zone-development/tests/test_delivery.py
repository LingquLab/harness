"""403 regression tests use real durable stores and injected transport failures."""

import hashlib
import io
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest.mock import Mock, patch

from cross_zone.controller import Bridge
from cross_zone.hapi import HapiClient, HapiError
from cross_zone.protocol import read_wire, wire
from test_bridge import FakeAgent, FakeClient, config, general_task, message


def forbidden():
    return HapiError(403, route="messages", method="POST")


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.cfg = config(self.directory.name)
        self.client = FakeClient()
        self.bridge = Bridge(self.cfg, self.client)
        self.addCleanup(lambda: self.bridge.close())
        self.now = 1000
        self.clock = patch("cross_zone.delivery.time.time", side_effect=lambda: self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def enqueue(self, event_id="rejected", **fields):
        text = wire({"protocol": "cross-zone/v3", "type": "RESULT", "event_id": event_id,
                     "task_id": "task-1", "iteration": 1, "revision": "a" * 40,
                     "summary": "private saved evidence", **fields}, readable=True)
        with self.bridge.store.db:
            self.bridge.store.db.execute("INSERT INTO outbox(id,text,created) VALUES (?,?,?)",
                                         (event_id, text, self.now))
        return text

    def reject_original(self):
        send = self.client.send
        def selective(session, text, event_id):
            if event_id == "rejected":
                raise forbidden()
            return send(session, text, event_id)
        self.client.send = Mock(side_effect=selective)

    def statuses(self):
        return [event["status"] for _, event in self.client.sent if event["type"] == "DELIVERY_STATUS"]

    def test_rejected_head_is_preserved_and_later_results_deliver(self):
        original = self.enqueue()
        self.enqueue("later")
        self.reject_original()
        self.bridge.flush()
        self.assertEqual(self.statuses(), ["RECOVERING", "CHANNEL_RECOVERED"])
        self.assertTrue(any(event_id == "later" for event_id, _ in self.client.sent))
        archived = self.bridge.store.db.execute("SELECT * FROM delivery_holds").fetchone()
        self.assertEqual(archived["text"], original)
        self.assertEqual(archived["sha256"], hashlib.sha256(original.encode()).hexdigest())
        row = self.bridge.store.db.execute("SELECT * FROM outbox WHERE id='rejected'").fetchone()
        self.assertEqual(row["text"], original)
        self.assertEqual(row["sent"], 0)
        notices = [event for _, event in self.client.sent if event["type"] == "DELIVERY_STATUS"]
        notice = notices[1]
        self.assertEqual((notice["task_id"], notice["iteration"], notice["revision"]), ("task-1", 1, "a" * 40))
        self.assertTrue(notice["original_message_pending"])
        self.assertNotIn("private saved evidence", str(notices))
        count = self.client.send.call_count
        self.bridge.flush()
        self.assertEqual(self.client.send.call_count, count)

    def test_persistent_forbidden_trips_budget_then_passively_notifies_after_reconnect(self):
        self.enqueue()
        send = self.client.send
        self.client.send = Mock(side_effect=forbidden())
        self.bridge.flush()  # original + first short notice
        self.assertEqual(self.client.send.call_count, 2)
        first_id = self.client.send.call_args.args[2]
        self.bridge.flush()  # no tight retry loop
        self.assertEqual(self.client.send.call_count, 2)
        self.now += 5
        self.bridge.flush()
        self.assertEqual(self.client.send.call_args.args[2], first_id)
        self.now += 30
        with self.assertLogs("cross_zone.delivery", level="ERROR"):
            self.bridge.flush()
        db = self.bridge.store.db
        self.assertEqual(db.execute("SELECT count(*) FROM delivery_holds").fetchone()[0], 1)
        self.assertEqual(db.execute("SELECT count(*) FROM delivery_notices WHERE sent=1").fetchone()[0], 0)
        human = db.execute("SELECT * FROM delivery_notices WHERE phase='NEEDS_HUMAN'").fetchone()
        self.assertEqual(human["next_attempt"], self.now + 300)
        self.now += 299
        self.bridge.flush()
        self.assertEqual(self.client.send.call_count, 4)
        self.client.send = Mock(side_effect=send)
        self.enqueue("later")
        self.now += 1
        self.bridge.flush()
        self.assertEqual(self.statuses(), ["NEEDS_HUMAN", "CHANNEL_RECOVERED"])
        self.assertEqual(self.client.sent[-1][0], "later")

    def test_passive_notice_failures_remain_five_minutes_apart(self):
        self.enqueue()
        self.client.send = Mock(side_effect=forbidden())
        for delta in (0, 5, 30, 300):
            self.now += delta
            self.bridge.flush()
        pending = self.bridge.store.db.execute("SELECT * FROM delivery_notices WHERE superseded=0").fetchone()
        self.assertEqual(pending["phase"], "NEEDS_HUMAN")
        self.assertEqual(pending["next_attempt"], self.now + 300)

    def test_restart_keeps_backoff_archive_notice_identity_and_task_dedup(self):
        request = general_task()
        with self.bridge.store.db:
            self.bridge._accept(request)
            self.bridge.store.update(self.bridge.store.get_task("task-1", 1), state="PASS")
        self.bridge.flush()
        self.enqueue()
        self.client.send = Mock(side_effect=forbidden())
        self.bridge.flush()
        notice = dict(self.bridge.store.db.execute("SELECT * FROM delivery_notices").fetchone())
        self.bridge.close()
        self.bridge = Bridge(self.cfg, self.client)
        self.bridge.store.recover()
        with self.bridge.store.db:
            self.bridge._accept(request)
        self.assertEqual(self.bridge.store.get_task("task-1", 1)["state"], "PASS")
        self.assertEqual(self.bridge.store.db.execute("SELECT count(*) FROM inbox").fetchone()[0], 1)
        self.client.send.reset_mock()
        self.bridge.flush()
        self.client.send.assert_not_called()
        self.now += 5
        self.bridge.flush()
        self.assertEqual(self.client.send.call_args.args[2], notice["id"])
        self.assertEqual(self.client.send.call_args.args[1], notice["text"])

    def test_crash_after_hub_acceptance_reuses_notice_id(self):
        self.enqueue()
        accepted = set()
        send = self.client.send
        def crash(session, text, event_id):
            if event_id == "rejected":
                raise forbidden()
            accepted.add(event_id)  # Hub's localId deduplication
            raise RuntimeError("crash before local sent commit")
        self.client.send = Mock(side_effect=crash)
        with self.assertRaisesRegex(RuntimeError, "crash"):
            self.bridge.flush()
        notice_id = next(iter(accepted))
        self.bridge.close()
        self.bridge = Bridge(self.cfg, self.client)
        self.client.send = Mock(side_effect=send)
        self.bridge.flush()
        self.assertEqual(self.client.send.call_args_list[0].args[2], notice_id)
        self.assertEqual(self.statuses(), ["RECOVERING", "CHANNEL_RECOVERED"])

    def test_copy_failure_rolls_back_and_never_skips_original(self):
        self.enqueue()
        self.reject_original()
        self.bridge.store.db.execute("""CREATE TRIGGER deny_backup BEFORE INSERT ON delivery_holds
                                      BEGIN SELECT RAISE(ABORT,'disk full'); END""")
        with self.assertLogs("cross_zone.delivery", level="ERROR"):
            self.bridge.flush()
        self.assertEqual(self.bridge.store.db.execute("SELECT count(*) FROM delivery_holds").fetchone()[0], 0)
        self.assertEqual(self.bridge.store.db.execute("SELECT count(*) FROM delivery_notices").fetchone()[0], 0)
        self.assertEqual(self.bridge.store.db.execute("SELECT sent FROM outbox").fetchone()[0], 0)
        self.assertEqual(self.bridge.delivery.backup_retry_at["rejected"], self.now + 300)

    def test_readback_mismatch_rolls_back_archive_and_notice(self):
        self.enqueue()
        self.reject_original()
        self.bridge.store.db.execute("""CREATE TRIGGER corrupt_backup AFTER INSERT ON delivery_holds
                                      BEGIN UPDATE delivery_holds SET text='corrupt' WHERE id=new.id; END""")
        with self.assertLogs("cross_zone.delivery", level="ERROR"):
            self.bridge.flush()
        self.assertEqual(self.bridge.store.db.execute("SELECT count(*) FROM delivery_holds").fetchone()[0], 0)
        self.assertEqual(self.bridge.store.db.execute("SELECT sent FROM outbox").fetchone()[0], 0)

    def test_only_explicit_messages_post_403_is_isolated(self):
        self.enqueue()
        for error in (HapiError(403, route="auth", method="POST"),
                      HapiError(403, route="messages", method="GET"), HapiError(403),
                      HapiError(401, route="messages", method="POST"), HapiError(409), HapiError()):
            with self.subTest(error=vars(error)):
                self.client.send = Mock(side_effect=error)
                with self.assertRaises(HapiError):
                    self.bridge.flush()
                self.assertEqual(self.bridge.store.db.execute("SELECT count(*) FROM delivery_holds").fetchone()[0], 0)

    def test_normal_results_deliver_during_notification_failure_and_backoff(self):
        self.enqueue()
        send = self.client.send
        def reject_notice(session, text, event_id):
            if event_id == "rejected" or read_wire(text)["type"] == "DELIVERY_STATUS":
                raise forbidden()
            return send(session, text, event_id)
        self.client.send = Mock(side_effect=reject_notice)
        self.bridge.flush()
        self.enqueue("concurrent-result")
        self.bridge.flush()
        self.assertEqual(self.client.send.call_count, 3)  # Original, failed notice, healthy result.
        self.assertEqual(self.client.sent[0][0], "concurrent-result")
        self.assertEqual(self.bridge.store.db.execute("SELECT count(*) FROM outbox WHERE sent=0").fetchone()[0], 1)
        self.now += 1
        self.enqueue("another-result")
        self.bridge.flush()
        self.assertEqual(self.client.sent[-1][0], "another-result")

    def test_deferred_notice_does_not_block_other_tasks_notices(self):
        self.enqueue()
        send = self.client.send
        def selective(session, text, event_id):
            if event_id in {"rejected", "second"} or read_wire(text).get("failed_event_id") == "rejected":
                raise forbidden()
            return send(session, text, event_id)
        self.client.send = Mock(side_effect=selective)
        self.bridge.flush()
        self.enqueue("second")
        self.bridge.flush()
        second = [event["status"] for _, event in self.client.sent if event.get("failed_event_id") == "second"]
        self.assertEqual(second, ["RECOVERING", "CHANNEL_RECOVERED"])

    def test_backup_cooldown_does_not_hide_results_beyond_batch_limit(self):
        originals = ["bad-" + str(index) for index in range(21)]
        for identity in originals:
            self.enqueue(identity)
        self.enqueue("healthy")
        send = self.client.send
        def selective(session, text, event_id):
            if event_id.startswith("bad-"):
                raise forbidden()
            return send(session, text, event_id)
        self.client.send = Mock(side_effect=selective)
        self.bridge.store.db.execute("""CREATE TRIGGER corrupt_backup AFTER INSERT ON delivery_holds
                                      BEGIN UPDATE delivery_holds SET text='corrupt' WHERE id=new.id; END""")
        with self.assertLogs("cross_zone.delivery", level="ERROR"):
            self.bridge.flush()
            self.bridge.flush()
        self.assertTrue(any(event_id == "healthy" for event_id, _ in self.client.sent))
        self.assertEqual(len(self.bridge.delivery.backup_retry_at), 21)
        self.assertEqual(self.bridge.store.db.execute("SELECT count(*) FROM delivery_holds").fetchone()[0], 0)
        # Retry only after cooldown; a corrected backup can then isolate safely.
        self.bridge.store.db.execute("DROP TRIGGER corrupt_backup")
        self.now += 300
        self.bridge.flush()
        self.assertEqual(self.bridge.store.db.execute("SELECT count(*) FROM delivery_holds").fetchone()[0], 20)

    def test_backup_failure_does_not_stop_bridge_or_cancel_running_task(self):
        self.enqueue()
        self.reject_original()
        started, release, cancelled = threading.Event(), threading.Event(), threading.Event()
        class WaitingAgent:
            def run(_self, request, session, answer, deadline, cancel, recovery):
                started.set()
                if not release.wait(3):
                    raise RuntimeError("fixture did not release")
                if cancel.is_set():
                    cancelled.set()
                return FakeAgent().run()
        self.bridge.agent = WaitingAgent()
        with self.bridge.store.db:
            self.bridge._accept(general_task(task_id="independent"))
            self.bridge.store.db.execute("""CREATE TRIGGER corrupt_backup AFTER INSERT ON delivery_holds
                BEGIN UPDATE delivery_holds SET text='corrupt' WHERE id=new.id; END""")
        # Exercise the real run/finally/close path. Release only after recovery
        # failed and the independent job was observed still running, uncancelled.
        observations = []
        deadline = time.monotonic() + 3
        def tick(_timeout):
            self.assertTrue(started.wait(1))
            if not observations:
                observations.append(self.bridge.store.get_task("independent", 1)["state"])
                self.assertFalse(next(iter(self.bridge.active.values()))[1].is_set())
                self.assertFalse(self.bridge.stop.is_set())
                release.set()
            if self.bridge.store.get_task("independent", 1)["state"] == "PASS" or time.monotonic() > deadline:
                self.bridge.stop.set()
            time.sleep(0.01)
        try:
            with patch.object(self.bridge, "catch_up"), patch.object(self.bridge.wake, "wait", side_effect=tick), \
                    patch.object(self.bridge, "close"), self.assertLogs("cross_zone.delivery", level="ERROR"):
                self.bridge.run()
        finally:
            release.set()
        self.assertEqual(observations, ["RUNNING"])
        self.assertFalse(cancelled.is_set())
        self.assertEqual(self.bridge.store.get_task("independent", 1)["state"], "PASS")
        self.assertEqual(self.bridge.store.db.execute("SELECT sent FROM outbox WHERE id='rejected'").fetchone()[0], 0)

    def test_metadata_and_rejected_content_do_not_leak_secrets(self):
        self.enqueue(task_id=self.client.access_key, summary="password=hunter2", detail="large private log")
        self.reject_original()
        self.bridge.flush()
        exported = str(self.client.sent)
        for secret in (self.client.access_key, "hunter2", "large private log"):
            self.assertNotIn(secret, exported)

    def test_separate_session_has_no_holds_or_notifications(self):
        self.enqueue()
        self.reject_original()
        self.bridge.flush()
        with tempfile.TemporaryDirectory() as other:
            cfg = config(other)
            cfg["session_id"] = "different-session"
            bridge = Bridge(cfg, FakeClient())
            try:
                bridge.flush()
                self.assertEqual(bridge.store.db.execute("SELECT count(*) FROM delivery_holds").fetchone()[0], 0)
                self.assertFalse(bridge.client.sent)
            finally:
                bridge.close()

    def test_final_notice_failure_stays_pending_without_resending_accepted_start(self):
        self.enqueue()
        send = self.client.send
        def fail_final(session, text, event_id):
            if event_id == "rejected" or read_wire(text).get("status") == "CHANNEL_RECOVERED":
                raise forbidden()
            return send(session, text, event_id)
        self.client.send = Mock(side_effect=fail_final)
        self.bridge.flush()
        self.assertEqual(self.statuses(), ["RECOVERING"])
        pending = self.bridge.store.db.execute(
            "SELECT * FROM delivery_notices WHERE sent=0 AND superseded=0").fetchone()
        self.assertEqual(pending["phase"], "CHANNEL_RECOVERED")
        self.assertEqual(pending["next_attempt"], self.now + 5)
        self.now += 5
        self.client.send = Mock(side_effect=send)
        self.bridge.flush()
        self.assertEqual(self.client.send.call_args.args[2], pending["id"])
        self.assertEqual(self.statuses(), ["RECOVERING", "CHANNEL_RECOVERED"])

    def test_final_notice_exhaustion_reports_human_needed_and_preserves_retry_identity(self):
        self.enqueue()
        send = self.client.send
        def fail_final(session, text, event_id):
            if event_id == "rejected" or read_wire(text).get("status") == "CHANNEL_RECOVERED":
                raise forbidden()
            return send(session, text, event_id)
        self.client.send = Mock(side_effect=fail_final)
        for delay in (0, 5, 30):
            self.now += delay
            self.bridge.flush()
        db = self.bridge.store.db
        final = db.execute("SELECT * FROM delivery_notices WHERE phase='CHANNEL_RECOVERED'").fetchone()
        human = db.execute("SELECT * FROM delivery_notices WHERE phase='NEEDS_HUMAN'").fetchone()
        self.assertEqual(final["attempts"], 3)
        self.assertTrue(final["superseded"])
        self.assertEqual(human["next_attempt"], self.now + 300)
        self.bridge.close()
        self.bridge = Bridge(self.cfg, self.client)
        self.now += 300
        self.bridge.flush()  # Human-needed delivered; final still fails, now on passive backoff.
        pending = self.bridge.store.db.execute("SELECT * FROM delivery_notices WHERE id=?", (final["id"],)).fetchone()
        self.assertEqual(pending["attempts"], 4)
        self.assertFalse(pending["superseded"])
        self.assertEqual(pending["text"], final["text"])
        self.assertEqual(pending["next_attempt"], self.now + 300)
        self.client.send = Mock(side_effect=send)
        self.now += 300
        self.bridge.flush()
        self.assertEqual(self.statuses(), ["RECOVERING", "NEEDS_HUMAN", "CHANNEL_RECOVERED"])
        self.assertEqual(self.client.send.call_args.args[2], final["id"])

    def test_main_loop_executes_task_once_and_reports_403_recovery(self):
        agent = FakeAgent()
        self.bridge.agent = agent
        self.bridge.bind()
        self.client.rows = [message(general_task(), 1)]
        send = self.client.send
        def reject_result(session, text, event_id):
            if read_wire(text)["type"] == "RESULT":
                raise forbidden()
            return send(session, text, event_id)
        self.client.send = Mock(side_effect=reject_result)
        deadline = time.monotonic() + 3
        def tick(_timeout):
            if "CHANNEL_RECOVERED" in self.statuses() or time.monotonic() > deadline:
                self.bridge.stop.set()
            time.sleep(0.01)
        # run closes its Store; retain a separate final state observation.
        with patch.object(self.bridge.wake, "wait", side_effect=tick), patch.object(self.bridge, "close"):
            self.bridge.run()
        self.assertEqual(len(agent.calls), 1)
        self.assertEqual(self.bridge.store.get_task("task-1", 1)["state"], "PASS")
        self.assertEqual(self.statuses(), ["RECOVERING", "CHANNEL_RECOVERED"])


class TransportStageTests(unittest.TestCase):
    def test_real_client_retains_stage_and_delivery_mode_for_forbidden(self):
        for mode in ("steer", "queue", "auto"):
            client = HapiClient("http://localhost/", "fixture-key", delivery_mode=mode)
            client.token, client.expires = "jwt", float("inf")
            client.opener.open = Mock(side_effect=urllib.error.HTTPError("http://localhost/", 403, "denied", {}, io.BytesIO()))
            with self.assertRaises(HapiError) as raised:
                client.send("session", "result", "stable-id")
            self.assertEqual((raised.exception.route, raised.exception.method), ("messages", "POST"))
            self.assertIn(('"deliveryMode": "' + mode + '"').encode(), client.opener.open.call_args.args[0].data)

    def test_authentication_forbidden_is_not_misclassified_as_message_rejection(self):
        client = HapiClient("http://localhost/", "fixture-key")
        client.opener.open = Mock(side_effect=urllib.error.HTTPError("http://localhost/auth", 403, "denied", {}, io.BytesIO()))
        with self.assertRaises(HapiError) as raised:
            client.send("session", "result", "stable-id")
        self.assertEqual((raised.exception.route, raised.exception.method), ("auth", "POST"))
