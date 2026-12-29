"""Exact, noninteractive execution with optional API AI egress review."""

import codecs
import logging
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import time

from .agent import terminate_tree
from .egress import MAX_DIRECT_STDOUT_BYTES
from .protocol import canonical
from .scripts import ScriptFeedback, prepare as prepare_script

LOG = logging.getLogger(__name__)
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
OUTPUT_LIMIT = 32 * 1024 * 1024
DISPLAY_CHUNK_BYTES = 8192
DISPLAY_LINES = 40
FAILURE_STDERR_BYTES = 3000


def facts(status, exit_code=None):
    return {"status": status, "exit_code": exit_code}


class _ExecStreamLog:
    """Tail the raw capture without changing child pipes or waiting for a newline."""

    def __init__(self, path, label, request):
        self.path, self.label = path, label
        self.task_id, self.iteration = request["task_id"], request["iteration"]
        self.reader = None
        self.failed = False
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")

    def _emit(self, text):
        lines = text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
        if len(lines) > DISPLAY_LINES:
            half = DISPLAY_LINES // 2
            lines = lines[:half] + ["[display lines omitted; full output remains in capture]"] + lines[-half:]
        for line in lines:
            LOG.info("EXEC %s: %s / %s: %s", self.label, self.task_id, self.iteration,
                     CONTROL_CHARS.sub("?", line))

    def poll(self, final=False):
        if self.failed:
            return
        try:
            if self.reader is None:
                self.reader = self.path.open("rb")
            # Bound both regular polling and final display. A large console
            # backlog must not delay receipt saving or cancellation handling.
            if final:
                end = self.path.stat().st_size
                if end - self.reader.tell() > DISPLAY_CHUNK_BYTES:
                    self.reader.seek(end - DISPLAY_CHUNK_BYTES)
                    self.decoder.reset()
                    self._emit("[display backlog omitted; showing final capture tail]")
            data = self.reader.read(DISPLAY_CHUNK_BYTES)
            self._emit(self.decoder.decode(data, final=final))
        except OSError:
            self.failed = True
            LOG.warning("EXEC display unavailable: %s / %s %s; inspect the saved capture.",
                        self.task_id, self.iteration, self.label)
        finally:
            if (final or self.failed) and self.reader is not None:
                self.reader.close()


def _failure_stderr(stderr):
    try:
        with stderr.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - FAILURE_STDERR_BYTES))
            captured = stream.read(FAILURE_STDERR_BYTES)
    except OSError:
        return ""
    if size > FAILURE_STDERR_BYTES:
        # A partial first line could omit the label needed to redact a credential.
        captured = captured.partition(b"\n")[2]
    excerpt = captured.decode("utf-8", errors="replace").replace("\r\n", "\n").strip("\n")
    if size > FAILURE_STDERR_BYTES:
        excerpt = "[earlier stderr omitted]\n" + excerpt
    return excerpt


class DirectExecutor:
    def __init__(self, config, reviewer):
        self.config, self.reviewer = config, reviewer

    @staticmethod
    def _direct_result(request, execution, stdout, stderr):
        if execution["status"] != "EXITED" or execution["exit_code"] != 0:
            status = {"TIMED_OUT": "TIMED_OUT", "OUTPUT_LIMIT": "NEEDS_HUMAN",
                      "START_FAILED": "BLOCKED", "NOT_STARTED": "BLOCKED",
                      "EXECUTION_ERROR": "NEEDS_HUMAN"}.get(execution["status"], "FAIL")
            detail = "Direct command did not exit successfully; stdout remains green-local."
            if status == "FAIL" and execution["status"] == "EXITED":
                excerpt = _failure_stderr(stderr)
                if excerpt:
                    detail += "\nCaptured stderr:\n" + excerpt
            return {"failure": "direct_execution_failed", "status": status,
                    "detail": detail,
                    "execution": execution}
        reasons = []
        summary = ""
        try:
            stdout_bytes = stdout.stat().st_size
            stderr_bytes = stderr.stat().st_size
            if stdout_bytes > MAX_DIRECT_STDOUT_BYTES:
                reasons.append(f"stdout exceeds limit: {stdout_bytes} bytes > {MAX_DIRECT_STDOUT_BYTES} bytes")
            if stderr_bytes:
                reasons.append(f"stderr is nonempty: {stderr_bytes} bytes")
            if stdout_bytes <= MAX_DIRECT_STDOUT_BYTES:
                try:
                    summary = stdout.read_bytes().decode("utf-8-sig").replace("\r\n", "\n")
                except UnicodeDecodeError as exc:
                    reasons.append(f"stdout is invalid UTF-8 at byte offset {exc.start}")
                else:
                    for index, char in enumerate(summary):
                        if (ord(char) < 32 or 127 <= ord(char) <= 159) and char not in "\n\t":
                            reasons.append(f"stdout contains control character U+{ord(char):04X} at character offset {index}")
                            break
        except OSError as exc:
            reasons.append(f"cannot read captured output: {type(exc).__name__}, errno={exc.errno}")
        if reasons:
            return {"failure": "direct_output_rejected", "status": "NEEDS_HUMAN",
                    "detail": "Direct output rejected: " + "; ".join(reasons) + ". Output withheld.",
                    "execution": execution}
        return {"output": {"kind": "RESULT", "status": "PASS",
                           "summary": "Direct EXEC (no AI review):\n" + summary.strip(),
                           "checks": [{"id": c["id"], "status": "PASS"} for c in request.get("checks", [])],
                           "error_code": "", "question": "", "local_modification_tested": False,
                           "local_modification_outcome": "NOT_RUN", "egress_reviewed": False},
                "execution": execution}

    def run(self, request, session_id, answer, deadline, cancel, recovery):
        if recovery:
            return {"failure": "execution_recovery_pending", "status": "BLOCKED",
                    "detail": "Command was not started. Recovery requires evidence about surviving processes "
                              "and completed effects. A read-only TASK requires an explicit user request; "
                              "do not switch modes automatically.",
                    "execution": facts("NOT_STARTED")}
        deadline = float("inf")  # EXEC phases have independent budgets.
        if cancel.is_set():
            return {"failure": "execution_not_started", "status": "CANCELLED" if cancel.is_set() else "TIMED_OUT",
                    "detail": "Command was not started; execution was cancelled.",
                    "execution": facts("NOT_STARTED")}
        root = Path(self.config["state_dir"]).resolve()
        directory = root / "runs" / request["task_id"] / str(request["iteration"]) / "execution"
        directory.mkdir(parents=True, exist_ok=True)
        receipt = directory / "execution.json"
        # Exclusive claim prevents command replay even if a caller bypasses inbox dedup.
        try:
            with receipt.open("x", encoding="utf-8") as stream:
                stream.write(canonical(facts("STARTING")))
        except FileExistsError:
            return {"failure": "execution_already_attempted", "status": "NEEDS_HUMAN", "pause": True,
                    "detail": "A saved execution receipt already exists. Inspect it; command was not repeated.",
                    "execution": facts("UNKNOWN")}
        stdout, stderr = directory / "stdout.log", directory / "stderr.log"
        record = facts("STARTING")
        process = None
        live_streams = []
        live_log = self.config.get("exec_live_log", True)

        def save():
            temporary = receipt.with_suffix(".tmp")
            temporary.write_text(canonical(record), encoding="utf-8")
            temporary.replace(receipt)

        try:
            spec = request["execution"]
            if "git" in spec:
                try:
                    command = prepare_script(spec, self.config, directory, deadline, cancel)
                except (OSError, UnicodeError) as exc:
                    raise ScriptFeedback("SCRIPT_PREPARATION_FAILED", exception_type=type(exc).__name__) from None
            elif "argv" in spec:
                command = list(spec["argv"])
                # Windows may implicitly interpret batch files despite shell=False.
                resolved = shutil.which(command[0]) or command[0]
                if os.name == "nt" and Path(resolved).suffix.lower() in {".cmd", ".bat"}:
                    raise ValueError("Use an explicit interpreter for Windows batch commands")
            else:
                interpreter = spec["interpreter"]
                prefix, suffix = {
                    "bash": (["bash"], ".sh"),
                    "powershell": (["powershell", "-NoProfile", "-NonInteractive", "-File"], ".ps1"),
                    "python": ([sys.executable], ".py"),
                }[interpreter]
                script = directory / ("script" + suffix)
                script.write_bytes(spec["script"].encode("utf-8-sig" if interpreter == "powershell" else "utf-8"))
                command = [*prefix, str(script)]
            review_key = self.config.get("exec_review", {}).get("api_key")
            env = {k: v for k, v in os.environ.items() if not k.upper().startswith("HAPI_")
                   and (not review_key or v != review_key)}
            env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
            options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
            command_deadline = min(time.time() + request["execution_timeout_seconds"], deadline)
            with stdout.open("wb") as out, stderr.open("wb") as err:
                if cancel.is_set() or time.time() >= command_deadline:
                    record.update(facts("NOT_STARTED"))
                else:
                    if live_log:
                        LOG.info("EXEC command: %s / %s: %s", request["task_id"], request["iteration"], canonical(spec))
                        live_streams = [_ExecStreamLog(stdout, "stdout", request), _ExecStreamLog(stderr, "stderr", request)]
                    process = subprocess.Popen(command, cwd=root, env=env, stdin=subprocess.DEVNULL,
                                               stdout=out, stderr=err, shell=False, **options)
                    record.update(status="RUNNING", pid=process.pid, started=time.time())
                    save()
                    while True:
                        for stream in live_streams:
                            stream.poll()
                        exit_code = process.poll()
                        if cancel.is_set():
                            status = "CANCELLED"
                        elif stdout.stat().st_size + stderr.stat().st_size > OUTPUT_LIMIT:
                            status = "OUTPUT_LIMIT"
                        elif exit_code is not None:
                            status = "EXITED"
                        elif time.time() >= command_deadline:
                            status = "TIMED_OUT"
                        else:
                            cancel.wait(0.05)
                            continue
                        if status != "EXITED" and exit_code is None:
                            terminate_tree(process)
                        record.update(facts(status, process.returncode))
                        break
        except ScriptFeedback as exc:
            record.update(facts("NOT_STARTED"), script_feedback=exc.payload, finished=time.time())
            save()
            return {"script_feedback": exc.payload, "execution": facts("NOT_STARTED")}
        except (OSError, ValueError, subprocess.SubprocessError, RuntimeError) as exc:
            record.update(facts("START_FAILED" if process is None else "EXECUTION_ERROR"))
            record["error"] = f"{type(exc).__name__}: {exc}"
            if process is not None:
                try:
                    if process.poll() is None:
                        terminate_tree(process)
                    record["exit_code"] = process.returncode
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    record.update(facts("TERMINATION_UNCONFIRMED"))
        finally:
            for stream in live_streams:
                stream.poll(final=True)
        record["finished"] = time.time()
        execution = facts(record["status"], record["exit_code"])
        try:
            save()
        except OSError:
            return {"failure": "execution_receipt_write_failed", "status": "NEEDS_HUMAN", "pause": True,
                    "detail": "Execution receipt could not be saved. Inspect local state before any further changes.",
                    "execution": execution}
        if execution["status"] == "TERMINATION_UNCONFIRMED":
            return {"failure": "termination_unconfirmed", "status": "NEEDS_HUMAN", "pause": True,
                    "detail": "Execution termination is unknown; inspect the local receipt and surviving processes.",
                    "execution": execution}
        if cancel.is_set():
            return {"failure": "cancelled", "status": "CANCELLED",
                    "detail": "Execution cancelled; raw output remains green-local and was not exported.",
                    "execution": execution}
        if request.get("ai_review", False) is False:
            return self._direct_result(request, execution, stdout, stderr)
        context = {"receipt": str(receipt), "stdout": str(stdout), "stderr": str(stderr),
                   "execution": execution}
        try:
            result = self.reviewer.run(request, None, None, deadline, cancel, [], context)
            if not isinstance(result, dict):
                raise TypeError("invalid reviewer result")
        except Exception:
            # Reviewer exceptions must never discard authoritative execution facts or raw-log boundaries.
            result = {"failure": "execution_review_failed", "status": "NEEDS_HUMAN",
                      "detail": "Output review failed after execution; inspect saved local evidence, do not rerun."}
        if result.get("failure") in {"execution_review_failed", "execution_review_timed_out"}:
            if cancel.is_set():
                return {"failure": "execution_review_cancelled", "status": "CANCELLED",
                        "detail": "Review cancelled; no direct fallback was exported.", "execution": execution}
            LOG.warning("EXEC review failed; trying direct saved-output fallback: %s / %s reason=%s",
                        request["task_id"], request["iteration"], result["failure"])
            direct = self._direct_result(request, execution, stdout, stderr)
            if "output" in direct:
                direct["output"]["summary"] = "AI review failed; saved-output fallback. " + direct["output"]["summary"]
                direct["output"]["error_code"] = "AI_REVIEW_FALLBACK"
                direct["ai_review_fallback"] = True
            elif direct["status"] == "FAIL":
                direct["detail"] = "AI review failed; saved-output fallback (no AI review). " + direct["detail"]
            else:
                direct["detail"] = "AI review failed; direct fallback from saved output was withheld. " + direct["detail"]
            return direct
        return {**result, "execution": execution}
