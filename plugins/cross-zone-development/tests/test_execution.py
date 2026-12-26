import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import test_bridge as fixtures
from cross_zone.controller import Bridge
from cross_zone.egress import review
from cross_zone.execution import DirectExecutor
from cross_zone.protocol import ProtocolError, parse, read_wire, wire


def exec_task(**changes):
    event = fixtures.general_task(type="EXEC", execution={"argv": [sys.executable, "-c", "print('done')"]},
                                  execution_timeout_seconds=10, ai_review=True)
    event.pop("goal")
    event.update(changes)
    return event


def compact_exec(**changes):
    event = exec_task(**changes)
    for field in ("checks", "ai_review"):
        event.pop(field, None)
    return event


class ExecutionProtocolTests(unittest.TestCase):
    def test_accepts_both_forms_and_legacy_task(self):
        for event in (exec_task(), exec_task(execution={"interpreter": "bash", "script": "printf done\\n"}),
                      fixtures.task()):
            self.assertEqual(parse(wire(event, readable=True)), event)

    def test_timeout_values_are_positive_integers_without_range_or_pair_limits(self):
        for value in (1, 15, 599, 86401):
            for event in (fixtures.general_task(timeout_seconds=value),
                          exec_task(timeout_seconds=value, execution_timeout_seconds=86401)):
                self.assertEqual(parse(wire(event)), event)
        for value in (0, -1, True, 1.5, "15"):
            for field in ("execution_timeout_seconds",):
                with self.subTest(field=field, value=value), self.assertRaises(ProtocolError):
                    parse(wire(exec_task(**{field: value})))

    def test_exec_needs_only_execution_timeout(self):
        event=exec_task()
        event.pop("timeout_seconds")
        self.assertEqual(parse(wire(event)),event)

    def test_long_scripts_survive_task_parsing(self):
        for factory in (compact_exec, exec_task):
            for script in ("x" * 13012, "# 中文\n" * 10000):
                event = factory(execution={"interpreter": "python", "script": script})
                text = wire(event, readable=True)
                with self.subTest(reviewed=factory is exec_task, characters=len(script)):
                    self.assertEqual(parse(text), event)

    def test_ai_review_is_optional_exec_only_boolean(self):
        for flag in (True, False):
            event = exec_task(ai_review=flag)
            self.assertEqual(parse(wire(event)), event)
        for flag in (None, 0, 1, "false"):
            with self.assertRaises(ProtocolError):
                parse(wire(exec_task(ai_review=flag)))
        with self.assertRaises(ProtocolError):
            parse(wire(fixtures.general_task(ai_review=False)))

    def test_need_ack_is_optional_exec_only_boolean(self):
        for factory in (compact_exec, exec_task):
            for flag in (True, False):
                event = factory(need_ack=flag)
                self.assertEqual(parse(wire(event)), event)
            for flag in (None, 0, 1, "true", [], {}):
                with self.subTest(flag=flag), self.assertRaises(ProtocolError):
                    parse(wire(factory(need_ack=flag)))
        for kind in ("TASK", "ANSWER", "CANCEL"):
            event = fixtures.general_task(need_ack=True) if kind == "TASK" else {
                "protocol": "cross-zone/v3", "type": kind, "event_id": "control",
                "task_id": "task-1", "iteration": 1, "need_ack": True}
            if kind == "ANSWER":
                event.update(question_id="q-1", answer="yes")
            with self.subTest(kind=kind), self.assertRaises(ProtocolError):
                parse(wire(event))

    def test_compact_direct_exec_with_omitted_or_false_review(self):
        for event in (compact_exec(), compact_exec() | {"ai_review": False}):
            self.assertEqual(parse(wire(event)), event)
            self.assertNotIn("goal", event)
            self.assertNotIn("checks", event)
        for changes in ({"goal": ""}, {"checks": []}, {"checks": [{"id": "bad"}]}, {"extra": True}):
            with self.subTest(changes=changes), self.assertRaises(ProtocolError):
                parse(wire(compact_exec() | changes))

    def test_exec_rejects_goal_and_reviewed_exec_requires_checks(self):
        for flag in (True, False):
            with self.subTest(ai_review=flag), self.assertRaises(ProtocolError):
                parse(wire(exec_task(ai_review=flag, goal="No longer an EXEC field")))
        event = exec_task()
        event.pop("checks")
        with self.assertRaises(ProtocolError):
            parse(wire(event))
        for fields in (("goal",), ("checks",), ("goal", "checks")):
            missing = {k: v for k, v in fixtures.task().items() if k not in fields}
            with self.subTest(task_missing=fields), self.assertRaises(ProtocolError):
                parse(wire(missing))

    def test_exec_inherits_session_target(self):
        event = exec_task()
        compact = {k: v for k, v in event.items() if k != "target"}
        self.assertEqual(parse(wire(compact, readable=True)), event)

    def test_rejects_invalid_execution(self):
        invalid = [{}, {"argv": []}, {"argv": [""]}, {"argv": ["echo", "a\0b"]},
                   {"argv": ["echo"] * 129}, {"argv": "echo done"},
                   {"interpreter": "sh", "script": "echo done"},
                   {"interpreter": "bash", "script": ""},
                   {"interpreter": "bash", "script": 42},
                   {"interpreter": "bash", "script": "a\0b"},
                   {"interpreter": "bash", "script": "echo done", "argv": ["echo"]},
                   {"argv": ["echo"], "cwd": "/tmp"}]
        for execution in invalid:
            with self.subTest(execution=str(execution)[:60]), self.assertRaises(ProtocolError):
                parse(wire(exec_task(execution=execution)))
        for changes in ({"revision": "a" * 40}, {"execution_timeout_seconds": 0},
                        {"execution_timeout_seconds": True}, {"execution_timeout_seconds": -1}):
            with self.subTest(changes=changes), self.assertRaises(ProtocolError):
                parse(wire(exec_task(**changes)))


class DirectExecutionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = fixtures.config(self.tmp.name)
        self.reviewer = fixtures.FakeAgent()
        self.runner = DirectExecutor(self.cfg, self.reviewer)

    def tearDown(self):
        self.tmp.cleanup()

    def run_command(self, event=None, cancel=None, recovery=None):
        return self.runner.run(event or exec_task(), None, None, time.time() + 90,
                               cancel or threading.Event(), recovery or [])

    def receipt(self):
        return Path(self.cfg["state_dir"]) / "runs/task-1/1/execution/execution.json"

    def test_short_direct_exec_starts_without_review_reservation(self):
        event = exec_task(ai_review=False, timeout_seconds=5, execution_timeout_seconds=10)
        result = self.runner.run(event, None, None, time.time() + 5, threading.Event(), [])
        self.assertEqual(result["execution"]["status"], "EXITED")
        self.assertEqual(result["output"]["status"], "PASS")

    def test_direct_rejection_reports_specific_conditions(self):
        directory = Path(self.tmp.name)
        out, err = directory / "out", directory / "err"
        for raw, stderr, expected in ((b"ok", b"warning", "stderr is nonempty: 7 bytes"),
                                      (b"\xff", b"", "invalid UTF-8 at byte offset 0"),
                                      (b"a\x00", b"", "U+0000 at character offset 1"),
                                      (b"x" * 65537, b"", "stdout exceeds limit:")):
            out.write_bytes(raw); err.write_bytes(stderr)
            result = self.runner._direct_result(exec_task(ai_review=False),
                                                {"status": "EXITED", "exit_code": 0}, out, err)
            self.assertIn(expected, result["detail"])
            self.assertNotIn(" or ", result["detail"])

    def test_live_output_is_visible_before_exit_and_capture_is_unchanged(self):
        # The child cannot finish until the test observes both live streams.
        script = ("import sys,time\nfrom pathlib import Path\n"
                  "b='中文进度'.encode('utf-8')\n"
                  "sys.stdout.buffer.write(b[:2]);sys.stdout.buffer.flush()\n"
                  "time.sleep(0.1)\n"
                  "sys.stdout.buffer.write(b[2:]+b'\\rnext');sys.stdout.buffer.flush()\n"
                  "sys.stderr.buffer.write('错误\\n'.encode('utf-8'));sys.stderr.buffer.flush()\n"
                  "while not Path('release-live').exists():time.sleep(0.01)\n")
        event = exec_task(ai_review=False, execution={"interpreter": "python", "script": script})
        observed, records, seen, results, errors = threading.Event(), [], set(), [], []

        class Handler(logging.Handler):
            def emit(self, record):
                text = record.getMessage()
                records.append(text)
                if text.startswith("EXEC stdout:") and "中文进度" in text:
                    seen.add("stdout")
                if text.startswith("EXEC stderr:") and "错误" in text:
                    seen.add("stderr")
                if seen == {"stdout", "stderr"}:
                    observed.set()

        def run():
            try:
                results.append(self.run_command(event))
            except BaseException as exc:
                errors.append(exc)

        logger, handler = logging.getLogger("cross_zone.execution"), Handler()
        old_level = logger.level
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        worker = threading.Thread(target=run)
        try:
            worker.start()
            self.assertTrue(observed.wait(5), "both streams must appear while command is running")
            self.assertTrue(worker.is_alive())
        finally:
            release = Path(self.cfg["state_dir"]) / "release-live"
            release.parent.mkdir(parents=True, exist_ok=True)
            release.touch()
            worker.join(5)
            logger.removeHandler(handler)
            logger.setLevel(old_level)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(any(line.startswith("EXEC command:") for line in records))
        self.assertEqual((self.receipt().parent / "stdout.log").read_bytes(), '中文进度\rnext'.encode())
        self.assertEqual((self.receipt().parent / "stderr.log").read_bytes(), '错误\n'.encode())
        self.assertEqual(results[0]["failure"], "direct_output_rejected")
        self.assertFalse(self.reviewer.calls)

    def test_output_flood_does_not_flood_display_or_truncate_capture(self):
        script = "import sys;sys.stdout.buffer.write(b'row\\n'*30000)"
        event = exec_task(execution={"interpreter": "python", "script": script})
        with self.assertLogs("cross_zone.execution", level="INFO") as captured:
            result = self.run_command(event)
        self.assertEqual(result["execution"], {"status": "EXITED", "exit_code": 0})
        self.assertEqual((self.receipt().parent / "stdout.log").read_bytes(), b'row\n'*30000)
        self.assertLess(len(captured.records), 1000)
        self.assertTrue(any("omitted" in record.getMessage() for record in captured.records))

    def test_exec_display_can_be_disabled_without_losing_capture(self):
        self.cfg["exec_live_log"] = False
        with self.assertNoLogs("cross_zone.execution", level="INFO"):
            result = self.run_command(compact_exec())
        self.assertEqual(result["output"]["status"], "PASS")
        self.assertEqual((self.receipt().parent / "stdout.log").read_text(), "done\n")

    def test_direct_python_stdout_is_utf8_under_legacy_parent_encoding(self):
        text = "检查成功，服务器可访问"
        event = exec_task(ai_review=False, execution={"interpreter": "python", "script": f"print({text!r})"})
        with patch.dict(os.environ, {"PYTHONIOENCODING": "gbk", "PYTHONUTF8": "0"}):
            result = self.run_command(event)
        self.assertIn(text, result["output"]["summary"])
        self.assertEqual((self.receipt().parent / "stdout.log").read_bytes(), (text + os.linesep).encode("utf-8"))

    def test_omitted_ai_review_skips_ai_and_uses_machine_egress(self):
        event = exec_task()
        event.pop("ai_review")
        self.assertEqual(parse(wire(event)), event)
        result = self.run_command(event)
        self.assertEqual(self.reviewer.calls, [])
        self.assertFalse(result["output"]["egress_reviewed"])
        self.assertEqual(review(result["output"], event, execution=result["execution"])["status"], "PASS")

    def test_direct_output_skips_ai_and_passes_machine_egress(self):
        event = exec_task(ai_review=False)
        result = self.run_command(event)
        self.assertEqual(self.reviewer.calls, [])
        self.assertFalse(result["output"]["egress_reviewed"])
        fields = review(result["output"], event, execution=result["execution"])
        self.assertIn("done", fields["summary"])
        self.assertEqual(fields["status"], "PASS")

    def test_direct_output_rejects_known_secrets_at_egress(self):
        event = exec_task(ai_review=False,
                          execution={"argv": [sys.executable, "-c", "print('private-value')"]})
        result = self.run_command(event)
        with self.assertRaisesRegex(ValueError, "egress_content_rejected"):
            review(result["output"], event, secrets=("private-value",), execution=result["execution"])
        self.assertEqual(self.reviewer.calls, [])

    def test_direct_output_accepts_doubled_utf8_byte_budget(self):
        self.cfg["exec_live_log"] = False
        cases = (("x" * 65536, "'x'*65536"), ("中" * 21845 + "x", "'中'*21845+'x'"))
        for index, (text, expression) in enumerate(cases):
            event = compact_exec(task_id=f"larger-direct-{index}", execution={"interpreter": "python",
                                 "script": f"import sys;sys.stdout.buffer.write(({expression}).encode('utf-8'))"})
            result = self.run_command(event)
            self.assertEqual(result["output"]["summary"].split("\n", 1)[1], text)
            exported = review(result["output"], event, execution=result["execution"])
            self.assertEqual(exported["status"], "PASS")
            self.assertEqual(read_wire(wire({"type": "RESULT", **exported}))["summary"], exported["summary"])
        event = compact_exec(task_id="over-byte-budget", execution={"interpreter": "python",
                             "script": "import sys;sys.stdout.buffer.write(('中'*21845+'xx').encode('utf-8'))"})
        self.assertEqual(self.run_command(event)["failure"], "direct_output_rejected")
        self.assertEqual(self.reviewer.calls, [])

    def test_direct_output_withholds_failures_and_unexpected_output(self):
        scripts = ["print('x'*65537)", "import sys;sys.stderr.write('private')",
                   "import sys;sys.stdout.buffer.write(bytes([255]))", "print(chr(1))", "print(chr(11))", "print(chr(127))",
                   "import sys;print('private');sys.exit(1)"]
        for index, script in enumerate(scripts):
            event = exec_task(ai_review=False, task_id='direct-' + str(index),
                              execution={"argv": [sys.executable, "-c", script]})
            result = self.run_command(event)
            self.assertIn("failure", result)
            self.assertNotIn("private", json.dumps(result))
            self.assertNotIn("output", result)
        self.assertEqual(self.reviewer.calls, [])

    def test_literal_argv_cwd_environment_and_receipt_precede_review(self):
        literal = '空 格;$(echo wrong) `echo wrong` "quoted"'
        script = "import os,sys;print(sys.argv[1]);print(os.getcwd());print('HAPI_ACCESS_KEY' in os.environ)"
        with patch.dict(os.environ, {"HAPI_ACCESS_KEY": "private-value"}):
            result = self.run_command(exec_task(execution={"argv": [sys.executable, "-c", script, literal]}))
        self.assertEqual(result["execution"], {"status": "EXITED", "exit_code": 0})
        context = self.reviewer.calls[0][6]
        lines = Path(context["stdout"]).read_text().splitlines()
        self.assertEqual(lines, [literal, str(Path(self.cfg["state_dir"]).resolve()), "False"])
        saved = json.loads(self.receipt().read_text())
        self.assertEqual(saved["status"], "EXITED")
        self.assertIsInstance(saved["pid"], int)
        self.assertNotIn("private-value", json.dumps(result))
        self.assertIsNone(self.reviewer.calls[0][1])  # Never resume/re-execute an EXEC through an AI session.

    def test_script_is_saved_unchanged_and_executed_once(self):
        script = "from pathlib import Path\np=Path('count');p.write_text('once')\nprint('done')\n"
        event = exec_task(execution={"interpreter": "python", "script": script})
        self.assertEqual(self.run_command(event)["execution"]["exit_code"], 0)
        self.assertEqual((self.receipt().parent / "script.py").read_bytes(), script.encode())
        result = self.run_command(event)
        self.assertEqual(result["failure"], "execution_already_attempted")
        self.assertTrue(result["pause"])
        self.assertEqual(len(self.reviewer.calls), 1)

    def test_bash_script(self):
        result = self.run_command(exec_task(execution={"interpreter": "bash", "script": "printf 'bash done\\n'\n"}))
        self.assertEqual(result["execution"], {"status": "EXITED", "exit_code": 0})
        self.assertEqual((self.receipt().parent / "stdout.log").read_text(), "bash done\n")

    def test_windows_powershell_command_and_utf8_script(self):
        from types import SimpleNamespace
        process = Mock(pid=12345, returncode=0)
        process.poll.return_value = 0
        with patch("cross_zone.execution.os", SimpleNamespace(name="nt", environ=os.environ)), \
                patch("cross_zone.execution.subprocess.CREATE_NEW_PROCESS_GROUP", 512, create=True), \
                patch("cross_zone.execution.subprocess.Popen", return_value=process) as launch:
            result = self.run_command(exec_task(execution={"interpreter": "powershell", "script": "Write-Output '你好'"}))
        script = self.receipt().parent / "script.ps1"
        self.assertEqual(launch.call_args.args[0], ["powershell", "-NoProfile", "-NonInteractive", "-File", str(script)])
        self.assertFalse(launch.call_args.kwargs["shell"])
        self.assertEqual(script.read_bytes(), "Write-Output '你好'".encode("utf-8-sig"))
        self.assertEqual(result["execution"]["exit_code"], 0)

    def test_windows_batch_file_requires_explicit_interpreter(self):
        from types import SimpleNamespace
        with patch("cross_zone.execution.os", SimpleNamespace(name="nt", environ=os.environ)), \
                patch("cross_zone.execution.shutil.which", return_value="launcher.CMD"), \
                patch("cross_zone.execution.subprocess.Popen") as launch:
            result = self.run_command(exec_task(execution={"argv": ["launcher", "a&b"]}))
        launch.assert_not_called()
        self.assertEqual(result["execution"]["status"], "START_FAILED")

    def test_timeout_and_output_limit_keep_facts_for_review(self):
        for iteration, code, limit, expected in ((1, "import time;print('started',flush=True);time.sleep(20)", 10000, "TIMED_OUT"),
                                                 (2, "print('x'*1000)", 64, "OUTPUT_LIMIT")):
            event = exec_task(iteration=iteration, execution={"argv": [sys.executable, "-c", code]},
                              execution_timeout_seconds=1)
            with patch("cross_zone.execution.OUTPUT_LIMIT", limit):
                result = self.run_command(event)
            self.assertEqual(result["execution"]["status"], expected)
            self.assertIsInstance(result["execution"]["exit_code"], int)
        self.assertEqual(len(self.reviewer.calls), 2)

    def test_cancel_stops_command_and_does_not_launch_reviewer(self):
        cancel = threading.Event()
        timer = threading.Timer(0.2, cancel.set)
        timer.start()
        try:
            result = self.run_command(exec_task(execution={"argv": [sys.executable, "-c", "import time;time.sleep(20)"]}), cancel)
        finally:
            timer.cancel()
            timer.join()
        self.assertEqual(result["execution"]["status"], "CANCELLED")
        self.assertEqual(result["status"], "CANCELLED")
        self.assertFalse(self.reviewer.calls)

    def test_pending_recovery_and_prelaunch_cancel_do_not_execute(self):
        result = self.run_command(recovery=[{"task_id": "old", "iteration": 1}])
        self.assertEqual(result["failure"], "execution_recovery_pending")
        self.assertFalse(self.receipt().exists())
        cancel = threading.Event()
        cancel.set()
        result = self.run_command(cancel=cancel)
        self.assertEqual(result["execution"]["status"], "NOT_STARTED")
        self.assertFalse(self.receipt().exists())

    def test_start_and_review_failures_preserve_execution_facts(self):
        result = self.run_command(exec_task(execution={"argv": ["/missing/exec-test-command"]}))
        self.assertEqual(result["execution"], {"status": "START_FAILED", "exit_code": None})
        def broken(*args):
            raise RuntimeError("sensitive raw log contents")
        self.reviewer.run = broken
        result = self.run_command(exec_task(iteration=2))
        self.assertEqual(result["execution"], {"status": "EXITED", "exit_code": 0})
        self.assertEqual(result["output"]["error_code"], "AI_REVIEW_FALLBACK")
        self.assertTrue(result["ai_review_fallback"])
        self.assertFalse(result["output"]["egress_reviewed"])
        self.assertNotIn("sensitive", json.dumps(result))

    def test_review_error_after_cancellation_does_not_fall_back(self):
        cancel = threading.Event()
        def cancelled(*args):
            cancel.set()
            raise RuntimeError("review transport failed")
        self.reviewer.run = cancelled
        result = self.run_command(cancel=cancel)
        self.assertEqual(result["status"], "CANCELLED")
        self.assertNotIn("output", result)
        self.assertEqual(result["execution"], {"status": "EXITED", "exit_code": 0})

    def test_legacy_total_expiry_does_not_limit_independent_review(self):
        expired = [False]
        real_time = time.time
        deadline = real_time() + 90
        def timeout(*args):
            expired[0] = True
            return {"failure": "execution_review_timed_out", "status": "TIMED_OUT"}
        self.reviewer.run = timeout
        with patch("cross_zone.execution.time.time", side_effect=lambda: deadline + 1 if expired[0] else real_time()):
            result = self.runner.run(exec_task(), None, None, deadline, threading.Event(), [])
        self.assertEqual(result["output"]["error_code"], "AI_REVIEW_FALLBACK")
        self.assertEqual(result["execution"], {"status": "EXITED", "exit_code": 0})

    def test_receipt_write_failure_keeps_exit_facts_and_prevents_replay(self):
        original = Path.replace
        calls = []
        def fail_final_save(path, target):
            calls.append(path)
            if len(calls) == 2:
                raise OSError("disk full")
            return original(path, target)
        with patch.object(Path, "replace", fail_final_save):
            result = self.run_command()
        self.assertEqual(result["execution"], {"status": "EXITED", "exit_code": 0})
        self.assertEqual(result["failure"], "execution_receipt_write_failed")
        self.assertTrue(result["pause"])
        self.assertFalse(self.reviewer.calls)
        self.assertEqual(self.run_command()["failure"], "execution_already_attempted")

    def test_termination_failure_marks_unknown_and_skips_review(self):
        process = Mock(pid=12345, returncode=None)
        process.poll.return_value = None
        with patch("cross_zone.execution.subprocess.Popen", return_value=process), \
                patch("cross_zone.execution.terminate_tree", side_effect=RuntimeError("termination_unconfirmed")):
            result = self.run_command(exec_task(execution_timeout_seconds=1))
        self.assertEqual(result["execution"], {"status": "TERMINATION_UNCONFIRMED", "exit_code": None})
        self.assertTrue(result["pause"])
        self.assertFalse(self.reviewer.calls)



class ExecutionBridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = fixtures.config(self.tmp.name)
        self.client = fixtures.FakeClient()
        self.reviewer = fixtures.FakeAgent()
        self.bridge = Bridge(self.cfg, self.client, reviewer=self.reviewer)
        self.bridge.bind()

    def tearDown(self):
        self.bridge.close()
        self.tmp.cleanup()

    def ingest(self, event):
        self.client.rows.append(fixtures.message(event, len(self.client.rows) + 1))
        self.bridge.catch_up()

    def finish(self):
        deadline = time.time() + 5
        while time.time() < deadline:
            self.bridge.work()
            if not self.bridge.active:
                self.bridge.flush()
                return self.client.sent[-1][1]
            time.sleep(0.01)
        self.fail("executor did not settle")

    def test_git_bash_command_completion_executes_ping_and_returns_pong_once(self):
        event = compact_exec(execution={'interpreter': 'python', 'script': "print('pong')"})
        row = fixtures.message(event, 1)
        row['content']['content']['data'] = {
            'type': 'item_completed', 'item': {
                'type': 'CommandExecution', 'status': 'completed', 'exit_code': 0,
                'command': ['C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe', '-Command',
                            "& 'C:/Program Files/Git/bin/bash.exe' -c 'cross-zone-send C:/Code/ping.json'"],
                'aggregated_output': (wire(event) + '\n').replace('\n', '\r\n')}}
        self.client.rows.append(row)
        self.bridge.catch_up()
        result = self.finish()
        self.assertEqual(result['status'], 'PASS')
        self.assertIn('pong', result['summary'])
        self.assertEqual(result['execution'], {'status': 'EXITED', 'exit_code': 0})
        duplicate = {**row, 'id': '2', 'seq': 2, 'createdAt': 2000}
        self.client.rows.append(duplicate)
        self.bridge.catch_up()
        self.bridge.work()
        self.bridge.flush()
        self.assertEqual(sum(e['type'] == 'RESULT' for _, e in self.client.sent), 1)
        self.assertEqual(self.reviewer.calls, [])

    def test_hapi_windows_command_string_executes_ping_and_returns_pong(self):
        event = compact_exec(execution={'interpreter': 'python', 'script': "print('pong')"})
        script = "& 'C:/Program Files/Git/bin/bash.exe' -c 'cross-zone-send /c/Code/ping.json'"
        command = json.dumps(r'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe') + ' -Command ' + json.dumps(script)
        row = fixtures.message(event, 1)
        row['content']['content']['data'] = {'type': 'tool-call-result', 'is_error': False,
            'output': {'type': 'exec_command_end', 'status': 'completed', 'exit_code': 0,
                       'command': command, 'stdout': (wire(event) + '\n').replace('\n', '\r\n')}}
        self.client.rows.append(row)
        self.bridge.catch_up()
        result = self.finish()
        self.assertEqual(result['status'], 'PASS')
        self.assertIn('pong', result['summary'])
        self.assertEqual(result['execution'], {'status': 'EXITED', 'exit_code': 0})
        self.assertEqual(self.reviewer.calls, [])

    def test_antigravity_tool_call_survives_across_polls_and_ignores_live_snapshots(self):
        from cross_zone.protocol import sender_receipt
        event = compact_exec(execution={'interpreter': 'python', 'script': "print('pong')"})
        script = "cross-zone-send - <<'EOF'\n" + json.dumps(event) + "\nEOF"

        # Poll 1: unfinished streaming snapshot + Antigravity tool-call start.
        live_snapshot = fixtures.message(event, 1)
        live_snapshot['content']['content']['data'] = {
            'type': 'message', 'message': 'CROSS_ZONE\n{"protocol":', 'id': 's1',
            'live': True, 'streamSnapshot': True,
        }
        tool_call = fixtures.message(event, 2)
        tool_call['content']['content']['data'] = {
            'type': 'tool-call', 'name': 'Bash', 'callId': 'agy-call-1',
            'input': {'command': script, 'cwd': '/workspace'}, 'status': 'in_progress',
        }
        self.client.rows.extend([live_snapshot, tool_call])
        self.bridge.catch_up()
        self.bridge.flush()
        self.assertEqual(self.client.sent, [])

        # Poll 2: background placeholder result must keep callId pending.
        placeholder = fixtures.message(event, 3)
        placeholder['content']['content']['data'] = {
            'type': 'tool-call-result', 'callId': 'agy-call-1', 'is_error': False,
            'output': {'stdout': 'Running in the background. The result appears when agy reports it.'},
        }
        self.client.rows.append(placeholder)
        self.bridge.catch_up()
        self.bridge.flush()
        self.assertEqual(self.client.sent, [])

        # Poll 3: real command completion result triggers execution.
        tool_result = fixtures.message(event, 4)
        tool_result['content']['content']['data'] = {
            'type': 'tool-call-result', 'callId': 'agy-call-1', 'is_error': False,
            'output': {'stdout': sender_receipt(event), 'exit_code': 0},
        }
        self.client.rows.append(tool_result)
        self.bridge.catch_up()
        result = self.finish()
        self.assertEqual(result['status'], 'PASS')
        self.assertIn('pong', result['summary'])
        self.assertEqual(result['execution'], {'status': 'EXITED', 'exit_code': 0})
        self.assertEqual(sum(e['type'] == 'REJECTED' for _, e in self.client.sent), 0)
        self.assertEqual(self.reviewer.calls, [])

    def test_claude_code_bash_tool_result_executes_ping_and_returns_pong(self):
        from cross_zone.protocol import sender_receipt
        event = compact_exec(execution={'interpreter': 'python', 'script': "print('pong')"})
        script = "cross-zone-send - <<'EOF'\n" + json.dumps(event) + "\nEOF"
        tool_use = fixtures.message(event, 1, flavor='output')
        tool_use['content']['content']['data'] = {
            'type': 'assistant', 'message': {'role': 'assistant', 'content': [
                {'type': 'text', 'text': 'Running the requested check.'},
                {'type': 'tool_use', 'id': 'toolu-cz-1', 'name': 'Bash', 'input': {'command': script}},
            ]}}
        tool_result = fixtures.message(event, 2, flavor='output')
        tool_result['content']['content']['data'] = {
            'type': 'user', 'toolUseResult': {'stdout': sender_receipt(event), 'stderr': '', 'interrupted': False},
            'message': {'role': 'user', 'content': [
                {'type': 'tool_result', 'tool_use_id': 'toolu-cz-1',
                 'content': sender_receipt(event), 'is_error': False}]}}
        self.client.rows.extend([tool_use, tool_result])
        self.bridge.catch_up()
        result = self.finish()
        self.assertEqual(result['status'], 'PASS')
        self.assertIn('pong', result['summary'])
        self.assertEqual(result['execution'], {'status': 'EXITED', 'exit_code': 0})
        self.assertEqual(sum(e['type'] == 'REJECTED' for _, e in self.client.sent), 0)
        self.assertEqual(self.reviewer.calls, [])

    def test_pi_bash_tool_result_executes_ping_and_returns_pong(self):
        from cross_zone.protocol import sender_receipt
        event = compact_exec(execution={'interpreter': 'python', 'script': "print('pong')"})
        script = "cross-zone-send - <<'EOF'\n" + json.dumps(event) + "\nEOF"
        tool_call = fixtures.message(event, 1)
        tool_call['content']['content']['data'] = {
            'type': 'tool-call', 'name': 'bash', 'callId': 'pi-call-1',
            'input': {'command': script}, 'status': 'in_progress',
        }
        tool_result = fixtures.message(event, 2)
        tool_result['content']['content']['data'] = {
            'type': 'tool-call-result', 'callId': 'pi-call-1', 'is_error': False,
            'output': sender_receipt(event),
        }
        self.client.rows.extend([tool_call, tool_result])
        self.bridge.catch_up()
        result = self.finish()
        self.assertEqual(result['status'], 'PASS')
        self.assertIn('pong', result['summary'])
        self.assertEqual(result['execution'], {'status': 'EXITED', 'exit_code': 0})
        self.assertEqual(sum(e['type'] == 'REJECTED' for _, e in self.client.sent), 0)
        self.assertEqual(self.reviewer.calls, [])

    def test_failed_direct_exec_returns_redacted_stderr_and_traceback(self):
        script = (
            "import sys\n"
            "print('green-only stdout')\n"
            "sys.stderr.write('early-only stderr ' * 200 + '\\n')\n"
            "sys.stderr.write('native stderr: test-secret-not-exported\\n')\n"
            "sys.stderr.write('password=unsafe-value\\n')\n"
            "raise AssertionError('smoke failed')\n"
        )
        self.ingest(compact_exec(execution={"interpreter": "python", "script": script}))
        result = self.finish()
        self.assertEqual(result["status"], "FAIL")
        self.assertEqual(result["execution"], {"status": "EXITED", "exit_code": 1})
        detail = result["detail"]
        for text in ("earlier stderr omitted", "native stderr: [REDACTED]", "Traceback",
                     "AssertionError: smoke failed"):
            self.assertIn(text, detail)
        for text in ("early-only stderr", "green-only stdout", "test-secret-not-exported", "unsafe-value"):
            self.assertNotIn(text, detail)
        self.assertLessEqual(len(json.dumps(detail, ensure_ascii=False).encode()), 4000)
        self.assertEqual(self.reviewer.calls, [])

    def test_exec_default_and_false_send_only_final_result_with_or_without_review(self):
        for iteration, factory in enumerate((compact_exec, exec_task,
                                             lambda **kw: compact_exec(need_ack=False, **kw)), 1):
            event = factory(iteration=iteration, event_id=f"quiet-{iteration}")
            self.client.sent.clear()
            self.ingest(event)
            self.bridge.flush()
            self.assertEqual(self.client.sent, [])
            result = self.finish()
            self.assertEqual(result["status"], "PASS")
            self.assertEqual([e["type"] for _, e in self.client.sent], ["RESULT"])
        self.assertEqual(len(self.reviewer.calls), 1)

    def test_opted_in_exec_retains_queued_ack_and_compact_progress(self):
        for iteration, factory in enumerate((compact_exec, exec_task), 1):
            event = factory(need_ack=True, iteration=iteration, event_id=f"ack-{iteration}")
            self.client.sent.clear()
            self.ingest(event)
            self.bridge.flush()
            self.assertEqual(self.client.sent[0][1], {
                "type": "ACK", "task_id": "task-1", "iteration": iteration})
            self.assertEqual(self.finish()["status"], "PASS")
            self.assertEqual([e["type"] for _, e in self.client.sent], ["ACK", "PROGRESS", "RESULT"])
            self.assertEqual(self.client.sent[1][1], {
                "type": "PROGRESS", "task_id": "task-1", "iteration": iteration})

    def test_immediate_opted_in_exec_coalesces_unsent_ack(self):
        self.ingest(compact_exec(need_ack=True))
        self.assertEqual(self.finish()["status"], "PASS")
        self.assertEqual([e["type"] for _, e in self.client.sent], ["PROGRESS", "RESULT"])

    def test_quiet_exec_queued_cancellation_and_failure_still_return_results(self):
        self.bridge.max_concurrent_tasks = 0
        self.ingest(compact_exec())
        self.bridge.work()
        self.bridge.flush()
        self.assertEqual(self.client.sent, [])
        self.assertEqual(self.bridge.store.get_task("task-1", 1)["state"], "QUEUED")
        self.ingest({"protocol": "cross-zone/v3", "type": "CANCEL", "event_id": "quiet-cancel",
                     "task_id": "task-1", "iteration": 1})
        self.bridge.flush()
        self.assertEqual([e["type"] for _, e in self.client.sent], ["RESULT"])
        self.assertEqual(self.client.sent[-1][1]["status"], "CANCELLED")
        self.bridge.max_concurrent_tasks = 1
        self.ingest(compact_exec(iteration=2, event_id="quiet-failure",
                                 execution={"interpreter": "python", "script": "raise SystemExit(7)"}))
        self.assertEqual(self.finish()["status"], "FAIL")
        self.assertEqual([e["type"] for _, e in self.client.sent], ["RESULT", "RESULT"])

    def test_quiet_exec_dedup_and_notification_flag_changes_do_not_replay(self):
        event = compact_exec()
        self.ingest(event)
        self.finish()
        receipt = Path(self.cfg["state_dir"]) / "runs/task-1/1/execution/execution.json"
        saved = receipt.read_bytes()
        self.ingest({**event, "event_id": "quiet-retry"})
        self.bridge.work()
        self.bridge.flush()
        self.assertEqual([e["type"] for _, e in self.client.sent], ["RESULT"])
        self.ingest({**event, "event_id": "changed-ack", "need_ack": True})
        self.bridge.flush()
        self.assertEqual(self.client.sent[-1][1]["reason"], "task_content_conflict")
        self.assertEqual(receipt.read_bytes(), saved)

    def test_restart_drops_only_unsent_quiet_exec_notices(self):
        self.ingest(compact_exec())
        self.finish()
        store = self.bridge.store
        result = store.db.execute("SELECT * FROM outbox WHERE sent=1").fetchone()
        self.ingest(compact_exec(task_id="opt-in", event_id="opt-in", need_ack=True))
        self.ingest(fixtures.general_task(task_id="agent-task", event_id="agent-task"))
        requests_before = [tuple(row) for row in store.db.execute("SELECT * FROM tasks")]
        with store.db:
            store.db.execute("UPDATE outbox SET sent=0 WHERE id=?", (result["id"],))
            for kind in ("ACK", "PROGRESS"):
                event = {"type": kind, "task_id": "task-1", "iteration": 1}
                if kind == "ACK":
                    event.update(protocol="cross-zone/v3", event_id="old-ack", state="QUEUED")
                store.db.execute("INSERT INTO outbox(id,text,created) VALUES (?,?,?)",
                                 ("old-" + kind.lower(), wire(event), time.time()))
        retained = {row["id"] for row in store.db.execute("SELECT id FROM outbox WHERE sent=0")}
        self.bridge.close()
        self.bridge = Bridge(self.cfg, self.client, reviewer=self.reviewer)
        self.assertEqual([tuple(row) for row in self.bridge.store.db.execute("SELECT * FROM tasks")], requests_before)
        pending = {row["id"] for row in self.bridge.store.db.execute("SELECT id FROM outbox WHERE sent=0")}
        self.assertEqual(pending, retained - {"old-ack", "old-progress"})
        self.client.sent.clear()
        self.bridge.flush()
        self.assertEqual({(e["type"], e["task_id"]) for _, e in self.client.sent},
                         {("RESULT", "task-1"), ("ACK", "opt-in"), ("ACK", "agent-task")})

    def test_compact_exec_passes_without_ai_and_keeps_output_protections(self):
        scripts = [("print('done')", "PASS"),
                   (f"print({self.client.access_key!r})", "NEEDS_HUMAN"),
                   ("print('unfinished');raise SystemExit(1)", "FAIL")]
        for iteration, (script, status) in enumerate(scripts, 1):
            event = compact_exec(iteration=iteration, event_id=f"compact-{iteration}",
                                 execution={"interpreter": "python", "script": script})
            self.ingest(event)
            result = self.finish()
            self.assertEqual(result["status"], status)
            self.assertNotIn(self.client.access_key, json.dumps(result))
            if status == "PASS":
                self.assertNotIn("checks", result)
                for key in ("error_code", "question", "local_modification_tested",
                            "local_modification_outcome", "worktree_modified"):
                    self.assertNotIn(key, result)
                self.assertIn("done", result["summary"])
            else:
                self.assertNotIn("summary", result)
        self.assertFalse(self.reviewer.calls)

    def test_omitted_ai_review_returns_direct_result_and_keeps_secret_checks(self):
        for iteration, text in enumerate(("42", self.client.access_key), 1):
            event = exec_task(iteration=iteration, event_id=f"default-{iteration}",
                              execution={"argv": [sys.executable, "-c", f"print({text!r})"]})
            event.pop("ai_review")
            self.ingest(event)
            result = self.finish()
            self.assertEqual(result["status"], "PASS" if iteration == 1 else "NEEDS_HUMAN")
            self.assertNotIn("target", result)
            self.assertNotIn("egress_reviewed", result)
            if iteration == 1:
                self.assertIn("no AI review", result["summary"])
            else:
                self.assertNotIn(text, json.dumps(result))
        self.assertEqual(self.reviewer.calls, [])

    def test_direct_results_reach_hapi_and_secrets_are_withheld(self):
        for iteration, text in enumerate(("42", self.client.access_key, "password=private"), 1):
            self.ingest(exec_task(ai_review=False, iteration=iteration, event_id=f"direct-{iteration}",
                                 execution={"argv": [sys.executable, "-c", f"print({text!r})"]}))
            result = self.finish()
            self.assertEqual(result["execution"], {"status": "EXITED", "exit_code": 0})
            self.assertEqual(result["status"], "PASS" if iteration == 1 else "NEEDS_HUMAN")
            if iteration == 1:
                self.assertIn("42", result["summary"])
            else:
                self.assertNotIn(text, json.dumps(result))
        self.assertEqual(self.reviewer.calls, [])

    def test_failed_command_cannot_become_pass_and_duplicates_do_not_replay(self):
        event = exec_task(execution={"argv": [sys.executable, "-c", "print('private raw output');raise SystemExit(7)"]})
        self.ingest(event)
        result = self.finish()
        self.assertEqual(result["status"], "FAIL")
        self.assertEqual(result["execution"], {"status": "EXITED", "exit_code": 7})
        self.assertNotIn("private raw output", json.dumps(result))
        self.ingest(dict(event, event_id="retry"))
        self.bridge.work()
        self.assertEqual(len(self.reviewer.calls), 1)

    def test_success_and_unsafe_or_question_reviews(self):
        outputs = [fixtures.output(), fixtures.output(summary="password=not-for-export"),
                   fixtures.output(kind="QUESTION", status="BLOCKED", question="Rerun?")]
        self.reviewer.outputs = [{"output": value} for value in outputs]
        for iteration in range(1, 4):
            self.ingest(exec_task(iteration=iteration, event_id=f"exec-{iteration}"))
            result = self.finish()
            self.assertEqual(result["execution"], {"status": "EXITED", "exit_code": 0})
            self.assertEqual(result["status"], "PASS" if iteration == 1 else "NEEDS_HUMAN")
            self.assertNotIn("not-for-export", json.dumps(result))
        self.ingest({"protocol": "cross-zone/v3", "type": "ANSWER", "event_id": "answer", "iteration": 3,
                     "task_id": "task-1", "question_id": "q", "answer": "yes"})
        self.bridge.flush()
        self.assertEqual(self.client.sent[-1][1]["reason"], "question_not_pending")
        self.assertEqual(len(self.reviewer.calls), 3)

    def test_timeout_overrides_ai_pass(self):
        self.ingest(exec_task(execution={"argv": [sys.executable, "-c", "import time;time.sleep(20)"]},
                              execution_timeout_seconds=1))
        result = self.finish()
        self.assertEqual(result["status"], "TIMED_OUT")
        self.assertEqual(result["execution"]["status"], "TIMED_OUT")

    def test_failed_review_keeps_exit_code(self):
        self.reviewer.outputs = [{"failure": "timed_out", "status": "TIMED_OUT", "detail": "Output review deadline."}]
        self.ingest(exec_task())
        result = self.finish()
        self.assertEqual(result["execution"], {"status": "EXITED", "exit_code": 0})
        self.assertEqual(result["status"], "TIMED_OUT")

    def test_recovery_does_not_replay_and_queued_cancel_has_no_execution(self):
        self.ingest(exec_task())
        task = self.bridge.store.get_task("task-1", 1)
        with self.bridge.store.db:
            self.bridge.store.update(task, state="RUNNING")
        self.bridge.store.recover()
        self.bridge.work()
        self.assertFalse(self.reviewer.calls)
        self.ingest(exec_task(iteration=2, event_id="next"))
        self.ingest({"protocol": "cross-zone/v3", "type": "CANCEL", "event_id": "cancel",
                     "task_id": "task-1", "iteration": 2})
        self.bridge.flush()
        self.assertEqual(self.client.sent[-1][1]["execution"]["status"], "NOT_STARTED")

    def test_execution_metadata_counts_toward_egress_budget(self):
        event = exec_task()
        low, high = 1000, 30000
        while low < high:
            midpoint = (low + high + 1) // 2
            try:
                review(fixtures.output(summary="中" * midpoint), event)
                low = midpoint
            except ValueError:
                high = midpoint - 1
        value = fixtures.output(summary="中" * low)
        review(value, event)
        with self.assertRaisesRegex(ValueError, "egress_size_limit"):
            review(value, event, execution={"status": "EXITED", "exit_code": 0})
