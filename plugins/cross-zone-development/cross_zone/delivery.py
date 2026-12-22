"""Durable isolation of rejected messages; never replay task execution."""

import hashlib
import logging
import sqlite3
import time
import uuid

from .egress import failure_detail
from .hapi import HapiError
from .protocol import ID, PROTOCOL, REVISION, read_wire, wire

LOG = logging.getLogger(__name__)
RETRY_DELAYS = (5, 30)
PROBE_SECONDS = 300


class BackupVerificationError(ValueError):
    pass


class DeliveryRecovery:
    def __init__(self, store, client, session, secrets):
        self.store, self.client, self.session, self.secrets = store, client, session, secrets
        self.backup_retry_at = {}
        # Keep the original outbox row unsent, plus a verified archival copy.
        # Both tables are session-bound by Store and committed with FULL sync.
        store.db.executescript("""
            CREATE TABLE IF NOT EXISTS delivery_holds (
                id TEXT PRIMARY KEY, original_rowid INTEGER NOT NULL,
                text TEXT NOT NULL, sent INTEGER NOT NULL, created REAL NOT NULL,
                sha256 TEXT NOT NULL, first_failed REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS delivery_notices (
                id TEXT PRIMARY KEY, held_id TEXT NOT NULL, phase TEXT NOT NULL,
                text TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0,
                superseded INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0,
                UNIQUE(held_id, phase)
            );
        """)

    def _notice(self, held, phase):
        event_id = "green-delivery-" + uuid.uuid4().hex
        summaries = {
            "RECOVERING": "Result delivery encountered HTTP 403. The rejected message was preserved and isolated; checking short-message delivery. Do not rerun the task.",
            "CHANNEL_RECOVERED": "Automatic isolation completed; Hub accepted a short notification. Message delivery is available again. The original message remains held locally and needs a bounded evidence query; it was not redelivered. The 403 root cause is unknown. This is not a task PASS or proof blue processed the notification.",
            "NEEDS_HUMAN": "Automatic delivery recovery exhausted three attempts. Short notifications also failed; check Hub/session permissions and green Bridge logs. The original message is preserved. Delivery is unconfirmed; tasks were not rerun. This notice may arrive after connectivity returns.",
        }
        event = {"protocol": PROTOCOL, "type": "DELIVERY_STATUS", "event_id": event_id,
                 "status": phase, "reason": "messages_http_403", "failed_event_id": held["id"],
                 "first_failed_at": held["first_failed"], "original_message_pending": True,
                 "summary": summaries[phase]}
        # Copy identifiers only, never the rejected body, logs, status or errors.
        try:
            original = read_wire(held["text"])
        except ValueError:
            original = None
        if isinstance(original, dict):
            task_id = original.get("task_id")
            iteration = original.get("iteration")
            if (isinstance(task_id, str) and ID.fullmatch(task_id)
                    and failure_detail(task_id, self.secrets()) == task_id
                    and type(iteration) is int and iteration > 0):
                event.update(task_id=task_id, iteration=iteration)
            revision = original.get("revision")
            if (isinstance(revision, str) and REVISION.fullmatch(revision)
                    and failure_detail(revision, self.secrets()) == revision):
                event["revision"] = revision
        self.store.db.execute(
            "INSERT OR IGNORE INTO delivery_notices(id,held_id,phase,text) VALUES (?,?,?,?)",
            (event_id, held["id"], phase, wire(event, readable=True)))

    def isolate(self, row):
        """Copy, read back and verify before excluding a single rejected row."""
        db = self.store.db
        digest = hashlib.sha256(row["text"].encode("utf-8")).hexdigest()
        try:
            with db:
                db.execute("""INSERT INTO delivery_holds
                    (id,original_rowid,text,sent,created,sha256,first_failed) VALUES (?,?,?,?,?,?,?)""",
                           (row["id"], row["original_rowid"], row["text"], row["sent"],
                            row["created"], digest, time.time()))
                held = db.execute("SELECT * FROM delivery_holds WHERE id=?", (row["id"],)).fetchone()
                if (any(held[k] != row[k] for k in ("id", "original_rowid", "text", "sent", "created"))
                        or hashlib.sha256(held["text"].encode("utf-8")).hexdigest() != held["sha256"]):
                    raise BackupVerificationError("Delivery backup verification failed")
                self._notice(held, "RECOVERING")
        except (sqlite3.Error, BackupVerificationError) as exc:
            # The DB may not permit another write. Retain the original and use
            # a process-local cooldown instead of claiming durable isolation.
            self.backup_retry_at[row["id"]] = time.time() + PROBE_SECONDS
            LOG.error("Delivery backup failed (%s); transaction rolled back, original retained; "
                      "retry in %ss; other tasks and messages continue", type(exc).__name__, PROBE_SECONDS)
            return
        self.backup_retry_at.pop(row["id"], None)
        LOG.warning("Messages HTTP 403: rejected event isolated with verified backup; short notification pending")

    def flush_notices(self):
        """Service due notices without gating ordinary messages or other notices."""
        db = self.store.db
        # Two notices per call leave room for ordinary messages every tick.
        for _ in range(2):
            row = db.execute("""SELECT * FROM delivery_notices
                WHERE sent=0 AND superseded=0 AND next_attempt<=?
                ORDER BY rowid LIMIT 1""", (time.time(),)).fetchone()
            if row is None:
                return
            try:
                self.client.send(self.session, row["text"], row["id"])
            except HapiError:
                attempts = row["attempts"] + 1
                delay = (RETRY_DELAYS[attempts - 1]
                         if row["phase"] != "NEEDS_HUMAN" and attempts <= len(RETRY_DELAYS)
                         else PROBE_SECONDS)
                with db:
                    db.execute("UPDATE delivery_notices SET attempts=?,next_attempt=? WHERE id=?",
                               (attempts, time.time() + delay, row["id"]))
                    human = db.execute("SELECT sent FROM delivery_notices WHERE held_id=? AND phase='NEEDS_HUMAN'",
                                       (row["held_id"],)).fetchone()
                    if row["phase"] != "NEEDS_HUMAN" and attempts >= 3 and human is None:
                        db.execute("UPDATE delivery_notices SET superseded=1 WHERE id=?", (row["id"],))
                        held = db.execute("SELECT * FROM delivery_holds WHERE id=?", (row["held_id"],)).fetchone()
                        self._notice(held, "NEEDS_HUMAN")
                        # Passive probes after the finite automatic recovery budget.
                        db.execute("UPDATE delivery_notices SET next_attempt=? WHERE held_id=? AND phase='NEEDS_HUMAN'",
                                   (time.time() + PROBE_SECONDS, row["held_id"]))
                LOG.error("Delivery recovery notification not accepted; state retained locally, "
                          "attempt=%s; check Hub/session permissions if failures persist", attempts)
                continue
            with db:
                db.execute("UPDATE delivery_notices SET sent=1 WHERE id=?", (row["id"],))
                if row["phase"] in {"RECOVERING", "NEEDS_HUMAN"}:
                    held = db.execute("SELECT * FROM delivery_holds WHERE id=?", (row["held_id"],)).fetchone()
                    self._notice(held, "CHANNEL_RECOVERED")
                    if row["phase"] == "NEEDS_HUMAN":
                        # Reuse a failed final notice's ID/body/budget. It stays
                        # superseded until the human-needed notice is accepted.
                        db.execute("""UPDATE delivery_notices SET superseded=0,next_attempt=?
                            WHERE held_id=? AND phase='CHANNEL_RECOVERED' AND sent=0""",
                                   (time.time(), row["held_id"]))
            LOG.info("Delivery status accepted by Hub: %s; original message remains held", row["phase"])
