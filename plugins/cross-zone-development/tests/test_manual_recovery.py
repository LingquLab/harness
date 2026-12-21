"""Exercise the bundled operator recovery tool against real session databases."""

import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from cross_zone.controller import Bridge
from cross_zone.hapi import HapiError
from test_bridge import FakeClient, config, general_task

SCRIPT = (Path(__file__).resolve().parents[1] / "skills" /
          "bridge-message-troubleshooting" / "scripts" / "recover_outbox.py")
spec = importlib.util.spec_from_file_location("manual_outbox_recovery", SCRIPT)
manual = importlib.util.module_from_spec(spec)
spec.loader.exec_module(manual)
SESSION = "01234567-89ab-cdef-0123-456789abcdef"
PROTECTED = ("tasks", "inbox", "meta", "delivery_holds", "delivery_notices")


class ManualRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / SESSION
        self.cfg = config(temporary.name)
        self.cfg.update(session_id=SESSION, state_dir=str(self.root))
        self.client = FakeClient()
        self.bridge = Bridge(self.cfg, self.client)
        self.addCleanup(self.bridge.close)
        self.db = self.bridge.store.db
        with self.db:
            self.bridge._accept(general_task())
            self.bridge.store.update(self.bridge.store.get_task("task-1", 1), state="PASS")
            self.db.executemany("INSERT INTO outbox(id,text,sent,created) VALUES (?,?,?,?)",
                                [("pending", "synthetic pending result", 0, 1),
                                 ("sent", "already delivered", 1, 0)])
        self.receipt = self.root / "runs" / "task-1" / "1" / "execution.json"
        self.receipt.parent.mkdir(parents=True)
        self.receipt.write_text('{"status":"EXITED","exit_code":0}', encoding="utf-8")

    def snapshot(self, tables):
        return {table: [tuple(row) for row in self.db.execute("SELECT * FROM " + table + " ORDER BY rowid")]
                for table in tables}

    def test_verified_backup_clears_only_unsent_and_preserves_automatic_recovery(self):
        # Generate real new-version hold/notice records before using the legacy path.
        self.client.send = Mock(side_effect=HapiError(403, route="messages", method="POST"))
        self.bridge.flush()
        self.assertEqual(self.db.execute("SELECT count(*) FROM delivery_holds").fetchone()[0], 2)
        protected = self.snapshot(PROTECTED)
        receipt = self.receipt.read_bytes()
        pending = [dict(row) for row in self.db.execute(
            "SELECT rowid AS original_rowid,id,text,sent,created FROM outbox WHERE sent=0 ORDER BY rowid")]
        arguments = self.root / "args.json"
        arguments.write_text(json.dumps({"session": SESSION, "recovery_id": "authorized-recovery"}), encoding="utf-8")
        completed = subprocess.run([sys.executable, str(SCRIPT), "--args-file", str(arguments)],
                                   cwd=self.root, capture_output=True, timeout=10)
        self.assertEqual(completed.returncode, 0, completed.stderr.decode(errors="replace"))
        self.assertEqual(completed.stderr, b"")
        self.assertLess(len(completed.stdout), 900)
        report = json.loads(completed.stdout)
        self.assertEqual(report["removed"], len(pending))
        self.assertTrue(report["backup_verified"])
        self.assertFalse(report["tests_started"])
        self.assertEqual(report["pending_after_transaction"], 0)
        backup = self.root / report["backup"]
        self.assertEqual(json.loads(backup.read_bytes())["rows"], pending)
        self.assertEqual(hashlib.sha256(backup.read_bytes()).hexdigest(), report["backup_sha256"])
        self.assertEqual(backup.with_suffix(".sha256").read_text().strip(), report["backup_sha256"])
        self.assertEqual(self.snapshot(PROTECTED), protected)
        self.assertEqual(self.receipt.read_bytes(), receipt)
        self.assertEqual([row["id"] for row in self.db.execute("SELECT id FROM outbox")], ["sent"])
        self.assertEqual(json.loads((self.root / "outbox-recovery" / "authorized-recovery.json").read_text()), report)

    def test_backup_sync_failure_rolls_back_without_deleting_messages(self):
        before = self.snapshot((*PROTECTED, "outbox"))
        with patch.object(manual.os, "fsync", side_effect=OSError("synthetic storage failure")):
            with self.assertRaises(OSError):
                manual.recover(self.root, "failed-backup", SESSION)
        self.assertEqual(self.snapshot((*PROTECTED, "outbox")), before)
        self.assertFalse((self.root / "outbox-recovery" / "failed-backup.json").exists())

    def test_manual_cleanup_during_send_does_not_lock_or_replay_the_batch(self):
        original_send = self.client.send
        reports = []
        def send_during_cleanup(session, text, event_id):
            if not reports:
                reports.append(manual.recover(self.root, "concurrent-cleanup", SESSION))
            return original_send(session, text, event_id)
        self.client.send = Mock(side_effect=send_during_cleanup)
        self.bridge.flush()
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["removed"], 2)
        # The first HTTP send was already in flight; the second was only queued.
        self.assertEqual(self.client.send.call_count, 1)
        self.assertFalse(self.bridge.stop.is_set())
        self.assertEqual(self.db.execute("SELECT state FROM tasks").fetchone()[0], "PASS")
        with self.db:
            self.db.execute("INSERT INTO outbox(id,text,created) VALUES (?,?,?)", ("after-cleanup", "short result", 3))
        self.bridge.flush()
        self.assertEqual(self.client.sent[-1][0], "after-cleanup")
        self.assertEqual(self.db.execute("SELECT sent FROM outbox WHERE id='after-cleanup'").fetchone()[0], 1)

    def test_wrong_session_is_rejected_without_mutation(self):
        before = self.snapshot((*PROTECTED, "outbox"))
        with self.assertRaisesRegex(AssertionError, "UNEXPECTED_SESSION_DIRECTORY"):
            manual.recover(self.root, "wrong-session", "11111111-1111-4111-8111-111111111111")
        self.assertEqual(self.snapshot((*PROTECTED, "outbox")), before)
        self.assertFalse((self.root / "outbox-recovery").exists())

    def test_completed_recovery_id_cannot_clear_new_messages_again(self):
        manual.recover(self.root, "one-shot", SESSION)
        with self.db:
            self.db.execute("INSERT INTO outbox(id,text,created) VALUES (?,?,?)", ("new", "new result", 2))
        before = self.snapshot((*PROTECTED, "outbox"))
        with self.assertRaisesRegex(AssertionError, "RECOVERY_ALREADY_RECORDED"):
            manual.recover(self.root, "one-shot", SESSION)
        self.assertEqual(self.snapshot((*PROTECTED, "outbox")), before)

    def test_unexpected_outbox_schema_is_rejected_without_mutation(self):
        self.db.execute("ALTER TABLE outbox ADD COLUMN unsupported TEXT")
        before = self.snapshot((*PROTECTED, "outbox"))
        with self.assertRaisesRegex(AssertionError, "UNEXPECTED_OUTBOX_SCHEMA"):
            manual.recover(self.root, "unknown-schema", SESSION)
        self.assertEqual(self.snapshot((*PROTECTED, "outbox")), before)

    def test_optimized_python_refuses_to_bypass_assertion_guards(self):
        arguments = self.root / "args.json"
        arguments.write_text(json.dumps({"session": SESSION, "recovery_id": "optimized"}), encoding="utf-8")
        before = self.snapshot((*PROTECTED, "outbox"))
        result = subprocess.run([sys.executable, "-O", str(SCRIPT), "--args-file", str(arguments)],
                                cwd=self.root, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout), {"recovery": "FAILED", "error_type": "RuntimeError", "tests_started": False})
        self.assertEqual(result.stderr, b"")
        self.assertEqual(self.snapshot((*PROTECTED, "outbox")), before)
        self.assertFalse((self.root / "outbox-recovery").exists())
