from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import logging
from pathlib import Path
import re
import threading
import time
import uuid

from .agent import CodeAgentCLI, agent_failure
from .egress import failure_detail, review
from .execution import DirectExecutor
from .delivery import DeliveryRecovery
from .reviewer import OpenAIReviewer
from .hapi import TRANSIENT_FAILURE_WARN_THRESHOLD, HapiError
from .protocol import ProtocolError, assistant_texts, canonical, fingerprint, format_rejection, open_event, parse, wire
from .scheduling import SessionSync
from .store import Store

LOG = logging.getLogger(__name__)
TERMINAL = {"PASS", "FAIL", "BLOCKED", "NEEDS_HUMAN", "CANCELLED", "TIMED_OUT"}


class CursorReset(RuntimeError):
    pass


class Bridge:
    def __init__(self, config, client, agent=None, reviewer=None):
        self.config, self.client = config, client
        binding = {k: config[k] for k in ("hub_url", "session_id", "workspace_dir")}
        self.store = Store(Path(config["state_dir"]) / "bridge.sqlite3", binding, legacy_target=config.get("_legacy_target"))
        self.agent = agent or CodeAgentCLI(config)
        self.direct_executor = DirectExecutor(config, reviewer if reviewer is not None else OpenAIReviewer(config))
        self.max_concurrent_tasks = config.get("max_concurrent_tasks", 4)
        self.executor = ThreadPoolExecutor(max_workers=self.max_concurrent_tasks)
        self.active = {}
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.delivery = DeliveryRecovery(self.store, client, config["session_id"], self._secrets)

    def _secrets(self):
        return (self.client.access_key, self.client.token,
                self.config.get("exec_review", {}).get("api_key"))

    def _message_page(self, **query):
        response = self.client.messages(self.config["session_id"], **query)
        page = response.get("page")
        messages = response.get("messages")
        if (not isinstance(page, dict) or "epoch" not in page
                or not isinstance(messages, list) or not all(isinstance(row, dict) for row in messages)):
            raise CursorReset("Hub returned an incompatible message page")
        return page, messages

    @staticmethod
    def _page_cursor(page, at_key, seq_key):
        if at_key not in page or seq_key not in page:
            raise CursorReset("Hub message page is missing cursor fields")
        at, seq = page[at_key], page[seq_key]
        if (at is not None and type(at) is not int) or (seq is not None and type(seq) is not int):
            raise CursorReset("Hub message page has invalid cursor fields")
        return {"at": at, "seq": seq, "epoch": page["epoch"]}

    @staticmethod
    def _has_more(page):
        if type(page.get("hasMore")) is not bool:
            raise CursorReset("Hub message page is missing a valid hasMore flag")
        return page["hasMore"]

    def _save_binding(self, cursor):
        self.store.set_meta("cursor", cursor)
        self.store.set_meta("bound_at", int(time.time() * 1000))
        self.store.set_meta("pending_tool_calls", {})

    def bind(self, *, fresh=False):
        if not fresh and self.store.get_meta("cursor") is not None:
            return
        page = self.client.messages(self.config["session_id"], limit=1)["page"]
        cursor = {"at": page["snapshotHeadAt"], "seq": page["snapshotHeadSeq"], "epoch": page["epoch"]}
        # An empty session has no valid afterSeq; latest-page bootstrap handles it.
        with self.store.db:
            self._save_binding(cursor)
        LOG.info("Bound to current message head; historical commands skipped")

    def _reopen_listener(self, *, announce):
        page, _ = self._message_page(limit=1)
        cursor = self._page_cursor(page, "snapshotHeadAt", "snapshotHeadSeq")
        with self.store.db:
            self._save_binding(cursor)
            if announce:
                event = open_event()
                self.store.db.execute("INSERT INTO outbox(id,text,created) VALUES (?,?,?)",
                                      (event["event_id"], wire(event, readable=True), time.time()))
        LOG.warning("Reopened listener at the current message head; accepted tasks and pending results retained. "
                    "Resend unacknowledged instructions that may have been skipped.")

    def prepare_open(self):
        """Start a fresh listening interaction without replaying retained work."""
        self.store.recover()
        with self.store.db:
            for task in self.store.db.execute("SELECT * FROM tasks").fetchall():
                request = json.loads(task["request"])
                self.store._drop_pending_notifications(request, kinds={"ACK", "QUESTION"})
                if task["state"] not in {"QUEUED", "WAITING_ANSWER"}:
                    continue
                continuation = task["session_id"] or task["answer"] is not None or task["questions"] > 0
                if continuation or task["state"] == "WAITING_ANSWER":
                    self.store.require_recovery(task)
                    status = "NEEDS_HUMAN"
                else:
                    status = "BLOCKED"
                self.store.terminal(task, status, "fresh_open_work_not_resumed",
                                    "Fresh OPEN waits for new instructions. Saved work was not resumed; "
                                    "establish earlier effects before requesting a new iteration.")
        self.bind(fresh=True)

    def _rebind_after_reset(self, page):
        # Use the server's new snapshot, never an old sequence in a new epoch.
        # Rebinding affects delivery position only; durable execution facts stay.
        cursor = self._page_cursor(page, "snapshotHeadAt", "snapshotHeadSeq")
        with self.store.db:
            self._save_binding(cursor)
        LOG.warning("Message history cursor reset; rebound to the current message head without replaying history. "
                    "Existing tasks, receipts, deduplication and pending results are retained. "
                    "Commands not accepted before the reset may have been skipped; resend any unacknowledged instruction.")

    def _accept(self, event):
        store = self.store
        digest = fingerprint(event)
        prior = store.db.execute("SELECT digest FROM inbox WHERE id=?", (event["event_id"],)).fetchone()
        if prior:
            if prior[0] != digest:
                LOG.warning("Conflicting event ID ignored")
            return
        store.db.execute("INSERT INTO inbox VALUES (?,?)", (event["event_id"], digest))
        task = store.get_task(event["task_id"], event["iteration"])
        if event["type"] in {"TASK", "EXEC"}:
            # The event ID may change on transport retries; task semantics may not.
            task_digest = fingerprint({k: v for k, v in event.items() if k != "event_id"})
            if task:
                if task["digest"] != task_digest:
                    store.emit(event, "REJECTED", reason="task_content_conflict")
                return
            previous = store.db.execute("SELECT * FROM tasks WHERE task_id=? ORDER BY iteration DESC LIMIT 1",
                                        (event["task_id"],)).fetchone()
            reason = None
            if previous and (previous["iteration"] >= event["iteration"] or previous["state"] not in TERMINAL):
                reason = "iteration_stale_or_previous_running"
            if reason:
                store.emit(event, "REJECTED", reason=reason)
                return
            store.db.execute("INSERT INTO tasks(task_id,iteration,request,digest,state) VALUES (?,?,?,?,?)",
                             (event["task_id"], event["iteration"], canonical(event), task_digest, "QUEUED"))
            store.emit(event, "ACK", state="QUEUED")
            LOG.info("Task queued: %s / %s", event["task_id"], event["iteration"])
            return
        if task is None or json.loads(task["request"]).get("revision") != event.get("revision"):
            store.emit(event, "REJECTED", reason="unknown_task_or_revision")
        elif event["type"] == "CANCEL":
            if task["state"] in {"QUEUED", "WAITING_ANSWER"}:
                store.terminal(task, "CANCELLED", "cancelled_before_execution")
            elif task["state"] == "RUNNING":
                store.update(task, state="CANCELLING")
        elif task["state"] != "WAITING_ANSWER" or task["question_id"] != event["question_id"]:
            store.emit(event, "REJECTED", reason="question_not_pending")
        else:
            store.update(task, state="QUEUED", answer=event["answer"], question_id=None)

    def catch_up(self):
        self.bind()
        cursor = self.store.get_meta("cursor")
        # Limit each tick so a busy session cannot starve cancellation/worker handling.
        for _ in range(20):
            query = {"limit": 100}
            if cursor["seq"] is not None:
                query.update(afterAt=cursor["at"], afterSeq=cursor["seq"], epoch=cursor["epoch"])
            page, messages = self._message_page(**query)
            if page.get("reset") or page["epoch"] != cursor["epoch"]:
                self._rebind_after_reset(page)
                return
            has_more = self._has_more(page)
            if cursor["seq"] is None and has_more:
                # Empty-at-bind sessions may produce more than a page before first poll.
                pages = [messages]
                before = page
                for _ in range(1000):
                    oldest = self._page_cursor(before, "nextBeforeAt", "nextBeforeSeq")
                    if oldest["seq"] is None:
                        raise CursorReset("Hub message page is missing a before cursor")
                    before, older = self._message_page(limit=100, beforeAt=oldest["at"], beforeSeq=oldest["seq"])
                    if before["epoch"] != cursor["epoch"]:
                        self._rebind_after_reset(before)
                        return
                    pages.append(older)
                    if not self._has_more(before):
                        break
                else:
                    raise CursorReset("Bootstrap history exceeds supported bound")
                messages = [m for p in reversed(pages) for m in p]
            if cursor["seq"] is None:
                next_cursor = self._page_cursor(page, "snapshotHeadAt", "snapshotHeadSeq")
            else:
                if page.get("direction") != "after":
                    raise CursorReset("Hub does not support the required after cursor")
                next_cursor = self._page_cursor(page, "nextAfterAt", "nextAfterSeq")
                if next_cursor["seq"] is None or (has_more and next_cursor["seq"] <= cursor["seq"]):
                    raise CursorReset("Hub pagination made no progress")
            with self.store.db:
                pending_calls = self.store.get_meta("pending_tool_calls")
                if not isinstance(pending_calls, dict):
                    pending_calls = {}
                before = dict(pending_calls)
                for message in messages:
                    for text in assistant_texts(message, pending_calls=pending_calls):
                        try:
                            event = parse(text)
                            if event:
                                self._accept(event)
                        except ProtocolError as exc:
                            rejection = format_rejection(text, exc, self.config["session_id"])
                            self.store.db.execute("INSERT OR IGNORE INTO outbox(id,text,created) VALUES (?,?,?)",
                                                  (rejection["event_id"], wire(rejection, readable=True), time.time()))
                            LOG.warning("Malformed cross-zone envelope rejected: %s", exc)
                if pending_calls != before:
                    if len(pending_calls) > 256:
                        pending_calls = dict(list(pending_calls.items())[-256:])
                    self.store.set_meta("pending_tool_calls", pending_calls)
                self.store.set_meta("cursor", next_cursor)
            if not has_more or cursor["seq"] is None:
                return
            cursor = next_cursor

    def _complete(self, task, result, recovery):
        request = json.loads(task["request"])
        execution = result.get("execution") if request["type"] == "EXEC" else None
        if result.get("pause"):
            self.store.require_recovery(task)
        detail = failure_detail(result.get("detail"), secrets=self._secrets())
        if task["state"] == "CANCELLING":
            # A concurrent successful exit does not erase a requested cancellation.
            self.store.terminal(task, "NEEDS_HUMAN" if result.get("pause") else "CANCELLED",
                                "termination_unconfirmed" if result.get("pause") else "cancelled", detail, execution)
            return
        if "script_feedback" in result:
            payload = result["script_feedback"]
            code = payload["error_code"]
            state = "PASS" if not code else "FAIL"
            if code == "SCRIPT_CANCELLED":
                state = "CANCELLED"
            elif code == "SCRIPT_TIMED_OUT":
                state = "TIMED_OUT"
            self.store.update(task, state=state)
            self.store.emit(request, "REJECTED", status=state, **payload)
            return
        if "failure" in result:
            self.store.terminal(task, result["status"], result["failure"], detail, execution)
            return
        if request["type"] != "EXEC" and time.time() >= task["deadline"]:
            self.store.terminal(task, "TIMED_OUT", "task_deadline_exceeded",
                                "Agent result arrived after the task deadline; it was not accepted. "
                                "Check completed changes before splitting remaining work.", execution)
            return
        try:
            output = result["output"]
            if request["type"] == "EXEC" and (not isinstance(output, dict) or output.get("kind") != "RESULT"):
                raise ValueError("exec_review: output reviewer must return RESULT; command will not be repeated")
            # The executor alone selects fallback mode. Keep the accepted request
            # unchanged for deduplication and validate saved output as direct EXEC.
            validation_request = request
            if request["type"] == "EXEC" and result.get("ai_review_fallback") is True:
                validation_request = {**request, "ai_review": False}
            fields = review(output, validation_request, secrets=self._secrets(), execution=execution)
            if execution:
                fields["execution"] = execution
                forced = {"TIMED_OUT": "TIMED_OUT", "CANCELLED": "CANCELLED", "OUTPUT_LIMIT": "NEEDS_HUMAN",
                          "START_FAILED": "BLOCKED", "EXECUTION_ERROR": "NEEDS_HUMAN", "NOT_STARTED": "BLOCKED"}
                if execution["status"] in forced:
                    fields["status"] = forced[execution["status"]]
                elif execution["status"] != "EXITED" or execution["exit_code"] != 0:
                    fields["status"] = "FAIL"
            if result.get("dirty") and fields["status"] == "PASS":
                raise ValueError("baseline_worktree_modified: PASS result has a modified baseline worktree")
            fields["worktree_modified"] = bool(result.get("dirty"))
            if output["kind"] == "RESULT" and result.get("recovery_checked") is True:
                checked = {(item["task_id"], item["iteration"]) for item in recovery}
                pending = self.store.get_meta("recovery_tasks") or []
                remaining = [item for item in pending if (item["task_id"], item["iteration"]) not in checked]
                self.store.set_meta("recovery_tasks", remaining)
                self.store.set_meta("recovery_required", bool(remaining))
            if output["kind"] == "QUESTION":
                sid = result.get("session_id")
                if not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", sid):
                    raise ValueError("missing_agent_session: QUESTION requires a valid CLI session ID for resuming")
                if task["questions"] >= self.config["max_questions"]:
                    raise ValueError(f"question_limit: already asked {task['questions']} questions; "
                                     f"configured limit={self.config['max_questions']}")
                question_id = "q-" + uuid.uuid4().hex
                self.store.update(task, state="WAITING_ANSWER", session_id=sid, question_id=question_id,
                                  questions=task["questions"] + 1, answer=None)
                self.store.emit(request, "QUESTION", question_id=question_id, question=fields["question"])
            else:
                self.store.update(task, state=fields["status"])
                self.store.emit(request, "RESULT", **fields)
        except (ValueError, TypeError, KeyError) as exc:
            detail = failure_detail(
                f"Result validation failed: {type(exc).__name__}: {exc}\n"
                "Inspect the saved result locally and correct the reported field or condition; "
                "do not repeat remote actions until their effects are checked.",
                secrets=self._secrets(),
            )
            LOG.error("%s", detail)
            self.store.terminal(task, "NEEDS_HUMAN", "structured_result_or_egress_review_failed", detail, execution)

    def work(self):
        # Worker threads never access the store. Collect and commit each result
        # here, retaining the recovery snapshot that worker actually inspected.
        for (task_id, iteration), (future, cancel, recovery) in list(self.active.items()):
            task = self.store.get_task(task_id, iteration)
            if task["state"] == "CANCELLING":
                cancel.set()
            if future.done():
                LOG.debug("Worker collect: %s / %s", task_id, iteration)
                try:
                    result = future.result()
                except Exception as exc:
                    result = agent_failure("agent_adapter_exception", "NEEDS_HUMAN",
                                           "Agent adapter raised an unexpected exception.", exc)
                    result["pause"] = True
                with self.store.db:
                    self._complete(task, result, recovery)
                LOG.info("Task state: %s / %s = %s", task_id, iteration,
                         self.store.get_task(task_id, iteration)["state"])
                del self.active[(task_id, iteration)]
        with self.store.db:
            for task in self.store.db.execute("SELECT * FROM tasks WHERE state IN ('WAITING_ANSWER','QUEUED') AND deadline IS NOT NULL AND deadline<=?", (time.time(),)).fetchall():
                self.store.terminal(task, "TIMED_OUT", "task_deadline_exceeded",
                                    f"Task deadline expired while state was {task['state']}; "
                                    "no new agent process was launched for this step.")
        if self.stop.is_set():
            return
        slots = self.max_concurrent_tasks - len(self.active)
        tasks = self.store.db.execute("SELECT * FROM tasks WHERE state='QUEUED' ORDER BY rowid LIMIT ?", (slots,)).fetchall()
        for task in tasks:
            request = json.loads(task["request"])
            deadline = None if request["type"] == "EXEC" else (task["deadline"] or time.time() + request["timeout_seconds"])
            with self.store.db:
                self.store.update(task, state="RUNNING", deadline=deadline)
                self.store.emit(request, "PROGRESS", state="RUNNING")
            cancel = threading.Event()
            LOG.info("Task running: %s / %s", task["task_id"], task["iteration"])
            recovery = self.store.get_meta("recovery_tasks") or []
            runner = self.direct_executor if request["type"] == "EXEC" else self.agent
            future = self.executor.submit(runner.run, request, task["session_id"], task["answer"], deadline, cancel, recovery)
            self.active[(task["task_id"], task["iteration"])] = (future, cancel, recovery)
            def completed_callback(completed, task_id=task["task_id"], iteration=task["iteration"]):
                LOG.debug("Worker finished: %s / %s; waking main loop", task_id, iteration)
                self.wake.set()
            future.add_done_callback(completed_callback)

    def flush(self):
        self.delivery.flush_notices()
        # Release the SQLite read snapshot before network I/O: a concurrent
        # operator recovery may commit changes through a separate connection.
        batch = []
        with closing(self.store.db.execute("""SELECT rowid AS original_rowid,* FROM outbox
                WHERE sent=0 AND id NOT IN (SELECT id FROM delivery_holds)
                ORDER BY rowid""")) as cursor:
            for row in cursor:
                if self.delivery.backup_retry_at.get(row["id"], 0) > time.time():
                    continue
                batch.append(row)
                if len(batch) == 20:
                    break
        for row in batch:
            # Do not start sending a queued message removed by manual cleanup.
            # Already in-flight HTTP sends cannot be recalled.
            with closing(self.store.db.execute("SELECT 1 FROM outbox WHERE id=? AND sent=0",
                                               (row["id"],))) as cursor:
                if cursor.fetchone() is None:
                    continue
            started = time.monotonic()
            LOG.debug("Outbox send begin event=%s", row["id"])
            try:
                self.client.send(self.config["session_id"], row["text"], row["id"])
            except HapiError as exc:
                if (exc.status, exc.route, exc.method) != (403, "messages", "POST"):
                    raise
                self.delivery.isolate(row)
                continue
            LOG.debug("Outbox send end event=%s elapsed_ms=%.1f", row["id"],
                      (time.monotonic() - started) * 1000)
            with self.store.db:
                self.store.db.execute("UPDATE outbox SET sent=1 WHERE id=?", (row["id"],))
        self.delivery.flush_notices()

    def run(self):
        self.store.recover()
        sync = SessionSync(self.config["poll_seconds"], self.wake)
        if self.config["sse"]:
            threading.Thread(target=self.client.listen, args=(self.config["session_id"], sync, self.stop), daemon=True).start()
        reopen_pending = announced = False
        try:
            while not self.stop.is_set():
                self.wake.clear()
                if sync.due(time.monotonic()):
                    try:
                        if not reopen_pending:
                            try:
                                self.catch_up()
                                announced = False
                            except CursorReset as exc:
                                LOG.warning("Incompatible Hub pagination; reopening listener (%s)", exc)
                                reopen_pending = True
                        if reopen_pending:
                            self._reopen_listener(announce=not announced)
                            reopen_pending = False
                            announced = True
                    except CursorReset as exc:
                        LOG.warning("Hub snapshot is incompatible; will retry reopening (%s)", exc)
                    except HapiError as exc:
                        log = (
                            LOG.debug
                            if exc.status is None
                            and exc.consecutive_failures is not None
                            and exc.consecutive_failures < TRANSIENT_FAILURE_WARN_THRESHOLD
                            else LOG.warning
                        )
                        log("Hub unavailable; retrying (%s)", exc)
                self.work()
                try:
                    self.flush()
                except HapiError as exc:
                    LOG.warning("Outbound messages retained for retry (%s)", exc)
                self.wake.wait(sync.wait_seconds(time.monotonic()))
        finally:
            self.close()

    def close(self):
        self.stop.set()
        # Signal every job before waiting for any one of them. Completion and
        # exception handling still pass through the main-thread work() path.
        for future, cancel, recovery in self.active.values():
            cancel.set()
        self.executor.shutdown(wait=True)
        if self.active:
            self.work()
        self.store.close()
