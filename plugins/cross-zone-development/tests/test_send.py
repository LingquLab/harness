import contextlib
import io
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cross_zone.protocol import assistant_texts, parse, sender_outputs, sender_receipt, wire
from cross_zone.send import _is_heredoc_temp_file, main
from test_bridge import general_task


class CommandSendTests(unittest.TestCase):
    def test_hapi_serialized_windows_command_is_consumed(self):
        event = general_task()
        executable = r'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe'
        script = "& 'C:/Program Files/Git/bin/bash.exe' -c 'cross-zone-send /c/Code/request.json'"
        command = json.dumps(executable) + ' -Command ' + json.dumps(script)
        result = {'type': 'exec_command_end', 'status': 'completed', 'exit_code': 0,
                  'command': command, 'stdout': (wire(event) + '\n').replace('\n', '\r\n')}
        data = {'type': 'tool-call-result', 'is_error': False, 'output': result}
        row = {'content': {'role': 'agent', 'content': {'type': 'codex', 'data': data}}}
        self.assertEqual([parse(t) for t in assistant_texts(row)], [event])
        for broken in (command + '; echo extra', command + ' "extra"', command[:-1],
                       command.replace('-Command', '-File'),
                       command.replace('cross-zone-send /c/Code/request.json', 'cat /c/Code/request.json')):
            result['command'] = broken
            self.assertEqual(assistant_texts(row), [])

    def test_windows_git_bash_command_and_crlf_are_consumed(self):
        from cross_zone.protocol import sender_outputs
        event = general_task()
        stdout = (wire(event) + '\n').replace('\n', '\r\n')
        script = 'cross-zone-send C:/Code/pangu/request.json'
        wrapper = "& 'C:/Program Files/Git/bin/bash.exe' -c '" + script + "'"
        commands = [script, wrapper,
                    ['C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe', '-Command', wrapper],
                    ['C:/Program Files/Git/bin/bash.exe', '-lc', script],
                    '/bin/bash -lc "cross-zone-send /c/Code/pangu/request.json"']
        for command in commands:
            with self.subTest(command=command):
                self.assertEqual([parse(t) for t in sender_outputs(command, stdout)], [event])
        for command in [wrapper + '; echo extra', wrapper.replace('-c', '-Command'),
                        wrapper.replace('Git/bin/bash.exe', 'Other/run.exe'),
                        wrapper.replace(script, script + '; true'),
                        'cross-zone-send C:/Code/pangu/request.json; cat other',
                        'cross-zone-send C:/Code/$(whoami)/request.json']:
            with self.subTest(rejected=command):
                self.assertEqual(sender_outputs(command, stdout), [])

    def test_native_command_execution_item_matches_only_successful_main_command(self):
        event = general_task()
        item = {'type': 'CommandExecution', 'status': 'completed', 'exit_code': 0,
                'command': ['C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe', '-Command',
                            "& 'C:/Program Files/Git/bin/bash.exe' -c 'cross-zone-send C:/Code/request.json'"],
                'aggregated_output': (wire(event) + '\n').replace('\n', '\r\n')}
        data = {'type': 'item_completed', 'item': item}
        row = {'content': {'role': 'agent', 'content': {'type': 'codex', 'data': data}}}
        self.assertEqual([parse(t) for t in assistant_texts(row)], [event])
        for change in ({'exit_code': 1}, {'exit_code': False}, {'status': 'in_progress'},
                       {'type': 'ToolResult'}, {'command': ['echo', wire(event)]}):
            data['item'] = {**item, **change}
            self.assertEqual(assistant_texts(row), [])
        data['item'] = item
        for change in ({'isSidechain': True}, {'scope_role': 'child'}, {'parentToolUseId': 'child'}):
            row['content']['content']['data'] = {**data, **change}
            self.assertEqual(assistant_texts(row), [])

    def test_git_bash_stdin_receipt_and_changed_body(self):
        from cross_zone.protocol import sender_outputs, sender_receipt
        event = general_task()
        body = json.dumps(event)
        script = "cross-zone-send - <<'EOF'\n" + body + '\nEOF'
        wrapper = "& 'C:/Program Files/Git/bin/bash.exe' -lc '" + script.replace("'", "''") + "'"
        stdout = sender_receipt(event) + '\r\n'
        self.assertEqual([parse(t) for t in sender_outputs(wrapper, stdout)], [event])
        other = dict(event, event_id='changed-event')
        changed = wrapper.replace(body, json.dumps(other))
        self.assertEqual(sender_outputs(changed, stdout), [])
        self.assertEqual(sender_outputs(wrapper, sender_receipt(other) + '\n'), [])

    def test_only_standalone_successful_sender_command_is_consumed(self):
        event = general_task()
        with tempfile.TemporaryDirectory() as tmp:
            request = Path(tmp) / "request.json"
            request.write_text(json.dumps(event))
            stdout = io.StringIO()
            with patch("sys.argv", ["cross-zone-send", str(request)]), contextlib.redirect_stdout(stdout):
                main()
        result = {"type": "exec_command_end", "status": "completed", "exit_code": 0,
                  "command": '/bin/bash -lc "cross-zone-send /tmp/request.json"', "stdout": stdout.getvalue()}
        data = {"type": "tool-call-result", "is_error": False, "output": result}
        row = {"content": {"role": "agent", "content": {"type": "codex", "data": data}}}
        self.assertEqual(parse(assistant_texts(row)[0]), event)
        send = "cross-zone-send /tmp/request.json"
        script = "cat > /tmp/request.json <<'EOF'\n" + json.dumps(event, indent=2) + "\nEOF\n" + send
        for command in (script, shlex.join(["/bin/bash", "-lc", script])):
            result["command"] = command
            self.assertEqual(parse(assistant_texts(row)[0]), event)
        for command in (script + "; true", script + "\necho extra",
                        script.replace("<<'EOF'", "<<EOF"), script.replace(send, send + ".other"),
                        script.replace(json.dumps(event, indent=2), "{}"),
                        script.replace(json.dumps(event, indent=2), "EOF\necho extra")):
            result["command"] = command
            self.assertEqual(assistant_texts(row), [])
        result["command"] = send
        for change in ({"exit_code": 1}, {"command": "cat /tmp/request.json"},
                       {"command": "cross-zone-send /tmp/request.json; cat other"}):
            data["output"] = {**result, **change}
            self.assertEqual(assistant_texts(row), [])
        data.update(output=result, isSidechain=True)
        self.assertEqual(assistant_texts(row), [])

    def test_batch_and_stdin_match_every_sender_output(self):
        from cross_zone.protocol import sender_outputs
        events = [general_task(event_id=f"blue-{i}", task_id=f"task-{i}") for i in range(3)]
        writes, sends, direct, outputs = [], [], [], []
        for i, event in enumerate(events):
            body = json.dumps(event)
            with patch("sys.argv", ["cross-zone-send", "-"]), patch("sys.stdin", io.StringIO(body)):
                with contextlib.redirect_stdout(io.StringIO()) as stdout:
                    main()
            outputs.append(stdout.getvalue())
            heredoc = f"<<'EOF'\n{body}\nEOF"
            writes.append(f"cat > /tmp/request-{i}.json {heredoc}")
            sends.append(f"cross-zone-send /tmp/request-{i}.json")
            direct.append(f"cross-zone-send - {heredoc}")
        envelopes = [wire(event) + "\n" for event in events]
        for receipt in outputs:
            self.assertRegex(receipt, r"^validated [0-9a-f]{64}\n$")
        for script, records in (("\n".join(writes + sends), envelopes),
                                ("\n".join(direct), envelopes),
                                ("\n".join(direct), outputs),
                                ("\n".join([direct[0], writes[1], sends[1], direct[2]]),
                                 [outputs[0], envelopes[1], outputs[2]])):
            command = '/bin/bash -lc "' + script.replace('"', '\\"') + '"'
            stdout = "".join(records)
            self.assertEqual([parse(text) for text in sender_outputs(command, stdout)], events)
            for broken in (stdout[:-10], "".join(reversed(records)), stdout + records[0]):
                self.assertEqual(sender_outputs(command, broken), [])

    def test_stdin_local_file_redirection_is_rejected_by_cli_and_protocol(self):
        event = general_task()
        body = json.dumps(event)
        receipt = sender_receipt(event) + "\n"
        envelope = wire(event) + "\n"
        for bad_command in (
            "cross-zone-send -",
            "cross-zone-send - < /tmp/request.json",
            "cross-zone-send - < C:/Code/request.json",
            "& 'C:/Program Files/Git/bin/bash.exe' -c 'cross-zone-send - < C:/Code/request.json'",
            '/bin/bash -lc "cross-zone-send - < /tmp/request.json"',
            "cat /tmp/request.json | cross-zone-send -",
        ):
            for output in (receipt, envelope):
                with self.subTest(command=bad_command, output=output[:16]):
                    self.assertEqual(sender_outputs(bad_command, output), [])

        with tempfile.TemporaryDirectory() as tmp:
            request = Path(tmp) / "request.json"
            request.write_text(body, encoding="utf-8")
            stdout, stderr = io.StringIO(), io.StringIO()
            with request.open("r", encoding="utf-8") as handle:
                with patch("sys.argv", ["cross-zone-send", "-"]), patch("sys.stdin", handle), \
                        contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), \
                        self.assertRaises(SystemExit) as raised:
                    main()
            self.assertEqual(raised.exception.code, 1)
            self.assertEqual(stdout.getvalue(), "")
            self.assertIn("cross-zone-send - < file", stderr.getvalue())
            self.assertIn("CrossZoneScript", stderr.getvalue())

            if os.name != "nt":
                plugin_root = str(Path(__file__).resolve().parents[1])
                env = {**os.environ, "PYTHONPATH": plugin_root}
                run_cmd = f"{shlex.quote(sys.executable)} -c 'from cross_zone.send import main; main()' -"

                redirect = subprocess.run(
                    ["/bin/bash", "-c", f"{run_cmd} < {shlex.quote(str(request))}"],
                    capture_output=True, text=True, env=env, check=False,
                )
                self.assertEqual(redirect.returncode, 1)
                self.assertEqual(redirect.stdout, "")
                self.assertIn("forbidden", redirect.stderr)

                heredoc = subprocess.run(
                    ["/bin/bash", "-c", f"{run_cmd} <<'EOF'\n{body}\nEOF"],
                    capture_output=True, text=True, env=env, check=False,
                )
                self.assertEqual(heredoc.returncode, 0, heredoc.stderr)
                self.assertEqual(heredoc.stdout, receipt)

                large_event = {
                    "protocol": "cross-zone/v3",
                    "type": "EXEC",
                    "event_id": "blue-large-1",
                    "task_id": "large-heredoc",
                    "iteration": 1,
                    "execution": {"interpreter": "python", "script": "#" + ("x" * 70000) + "\nprint('ok')\n"},
                    "execution_timeout_seconds": 30,
                }
                large_body = json.dumps(large_event)
                large_heredoc = subprocess.run(
                    ["/bin/bash", "-c", f"{run_cmd} <<'EOF'\n{large_body}\nEOF"],
                    capture_output=True, text=True, env=env, check=False,
                )
                self.assertEqual(large_heredoc.returncode, 0, large_heredoc.stderr)
                self.assertEqual(large_heredoc.stdout, sender_receipt(large_event) + "\n")

    def test_windows_heredoc_temp_file_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp)
            heredoc_tmp = temp_dir / "sh-thd.xhoqaX"
            local_in_tmp = temp_dir / "request.json"
            other_dir = temp_dir / "work"
            other_dir.mkdir()
            fake_heredoc = other_dir / "sh-thd.xhoqaX"
            with patch("cross_zone.send.os.name", "nt"), \
                    patch("cross_zone.send.tempfile.gettempdir", return_value=str(temp_dir)), \
                    patch.dict("cross_zone.send.os.environ", {"TMPDIR": "", "TEMP": "", "TMP": ""}):
                with patch("cross_zone.send._windows_fd_path", return_value=heredoc_tmp):
                    self.assertTrue(_is_heredoc_temp_file(0, None))
                for rejected in (local_in_tmp, fake_heredoc, None):
                    with patch("cross_zone.send._windows_fd_path", return_value=rejected):
                        self.assertFalse(_is_heredoc_temp_file(0, None))

    def test_antigravity_paired_tool_call_and_result_are_consumed(self):
        event = general_task()
        body = json.dumps(event)
        script = f"cross-zone-send - <<'EOF'\n{body}\nEOF"
        receipt = sender_receipt(event)

        def row(data):
            return {"content": {"role": "agent", "content": {"type": "codex", "data": data}}}

        pending = {}
        call_msg = row({"type": "tool-call", "name": "Bash", "callId": "agy-1",
                        "input": {"command": script, "cwd": "/workspace"}, "status": "in_progress"})
        self.assertEqual(assistant_texts(call_msg, pending_calls=pending), [])
        self.assertEqual(pending, {"agy-1": script})

        # Background placeholder must not consume or erase the pending callId.
        placeholder = row({"type": "tool-call-result", "callId": "agy-1", "is_error": False,
                           "output": {"stdout": "Running in the background. The result appears when agy reports it."}})
        self.assertEqual(assistant_texts(placeholder, pending_calls=pending), [])
        self.assertIn("agy-1", pending)

        # Real completion from mapAgyToolResult (trimmed stdout, exit_code=0).
        result_msg = row({"type": "tool-call-result", "callId": "agy-1", "is_error": False,
                          "output": {"stdout": receipt, "exit_code": 0}})
        self.assertEqual([parse(t) for t in assistant_texts(result_msg, pending_calls=pending)], [event])
        self.assertNotIn("agy-1", pending)
        # Replaying the same result does not emit again once callId is popped.
        self.assertEqual(assistant_texts(result_msg, pending_calls=pending), [])

        # Raw unmapped run_command + framed agy output (dict and str forms).
        for idx, output in enumerate((
            {"output": f"Command exited with code 0.\n\nCommand output:\n{receipt}\n", "exit_code": 0},
            f"Command exited with code 0.\n\nCommand output:\n{receipt}\r\n",
        )):
            call_id = f"raw-{idx}"
            assistant_texts(row({"type": "tool-call", "name": "run_command", "callId": call_id,
                                 "input": {"CommandLine": script}, "status": "in_progress"}), pending_calls=pending)
            texts = assistant_texts(row({"type": "tool-call-result", "callId": call_id,
                                         "is_error": False, "output": output}), pending_calls=pending)
            self.assertEqual([parse(t) for t in texts], [event])

        # Rejected cases: failed exit, non-Bash tool, sidechain/child scope, forbidden `< file`.
        for call_data, res_data in (
            ({"type": "tool-call", "name": "Bash", "callId": "fail-1", "input": {"command": script}},
             {"type": "tool-call-result", "callId": "fail-1", "is_error": True, "output": {"stdout": receipt, "exit_code": 0}}),
            ({"type": "tool-call", "name": "Bash", "callId": "fail-2", "input": {"command": script}},
             {"type": "tool-call-result", "callId": "fail-2", "is_error": False, "output": {"stdout": receipt, "exit_code": 1}}),
            ({"type": "tool-call", "name": "Bash", "callId": "fail-3", "input": {"command": script}},
             {"type": "tool-call-result", "callId": "fail-3", "is_error": False, "output": {"stdout": receipt, "exit_code": False}}),
            ({"type": "tool-call", "name": "Bash", "callId": "fail-4", "input": {"command": script}},
             {"type": "tool-call-result", "callId": "fail-4", "is_error": False,
              "output": f"Command exited with code 1.\n\nCommand output:\n{receipt}\n"}),
            ({"type": "tool-call", "name": "Read", "callId": "fail-5", "input": {"command": script}},
             {"type": "tool-call-result", "callId": "fail-5", "is_error": False, "output": {"stdout": receipt, "exit_code": 0}}),
            ({"type": "tool-call", "name": "Bash", "callId": "fail-6", "input": {"command": script}, "isSidechain": True},
             {"type": "tool-call-result", "callId": "fail-6", "is_error": False, "output": {"stdout": receipt, "exit_code": 0}}),
            ({"type": "tool-call", "name": "Bash", "callId": "fail-7", "input": {"command": script}},
             {"type": "tool-call-result", "callId": "fail-7", "is_error": False, "scope_role": "child",
              "output": {"stdout": receipt, "exit_code": 0}}),
            ({"type": "tool-call", "name": "Bash", "callId": "fail-8", "input": {"command": "cross-zone-send - < /tmp/request.json"}},
             {"type": "tool-call-result", "callId": "fail-8", "is_error": False, "output": {"stdout": receipt, "exit_code": 0}}),
        ):
            scoped_pending = {}
            assistant_texts(row(call_data), pending_calls=scoped_pending)
            self.assertEqual(assistant_texts(row(res_data), pending_calls=scoped_pending), [])

    def test_antigravity_streaming_snapshots_are_ignored_until_settled(self):
        event = general_task()
        partial = "CROSS_ZONE\n{\"protocol\":\"cross-zone/v3\""
        settled = wire(event)
        for data in (
            {"type": "message", "message": partial, "id": "stream-1", "live": True, "streamSnapshot": True},
            {"type": "message", "message": settled, "id": "stream-1", "live": True},
            {"type": "message", "message": settled, "id": "stream-1", "streamSnapshot": True},
        ):
            row = {"content": {"role": "agent", "content": {"type": "codex", "data": data}}}
            self.assertEqual(assistant_texts(row), [])
        settled_row = {"content": {"role": "agent", "content": {
            "type": "codex", "data": {"type": "message", "message": settled, "id": "stream-1"}
        }}}
        self.assertEqual([parse(t) for t in assistant_texts(settled_row)], [event])

    def test_claude_code_bash_tool_use_and_result_are_consumed(self):
        event = general_task()
        body = json.dumps(event)
        script = f"cross-zone-send - <<'EOF'\n{body}\nEOF"
        receipt = sender_receipt(event)

        def row(data):
            return {"content": {"role": "agent", "content": {"type": "output", "data": data}}}

        def assistant(*blocks, **extra):
            return row({"type": "assistant", "message": {
                "role": "assistant", "content": list(blocks)}, **extra})

        def result(call_id, content, **extra):
            return row({"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": call_id, "content": content, **extra}]}})

        pending = {}
        call = {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": script}}
        self.assertEqual(assistant_texts(assistant({"type": "text", "text": "Running the check."}, call),
                                         pending_calls=pending), ["Running the check."])
        self.assertEqual(pending, {"toolu_1": script})

        # Claude's embedded toolUseResult stdout is preferred over combined content.
        done = row({"type": "user", "toolUseResult": {"stdout": receipt, "stderr": "", "interrupted": False},
                    "message": {"role": "user", "content": [
                        {"type": "tool_result", "tool_use_id": "toolu_1", "content": receipt, "is_error": False}]}})
        self.assertEqual([parse(t) for t in assistant_texts(done, pending_calls=pending)], [event])
        self.assertEqual(pending, {})
        self.assertEqual(assistant_texts(done, pending_calls=pending), [])

        # Text-block content arrays work without toolUseResult.
        for call_id, content in (("toolu-2", receipt), ("toolu-3", [{"type": "text", "text": receipt}])):
            assistant_texts(assistant({"type": "tool_use", "id": call_id, "name": "Bash",
                                       "input": {"command": script}}), pending_calls=pending)
            self.assertEqual([parse(t) for t in assistant_texts(result(call_id, content),
                                                                 pending_calls=pending)], [event])

        # Rejected cases: failed exit, interrupted, non-Bash tool, sidechain/child scope.
        for call_data, result_data in (
            (assistant({"type": "tool_use", "id": "fail-1", "name": "Bash", "input": {"command": script}}),
             result("fail-1", receipt, is_error=True)),
            (assistant({"type": "tool_use", "id": "fail-2", "name": "Bash", "input": {"command": script}}),
             row({"type": "user", "toolUseResult": {"stdout": receipt, "interrupted": True},
                  "message": {"role": "user", "content": [
                      {"type": "tool_result", "tool_use_id": "fail-2", "content": receipt}]}})),
            (assistant({"type": "tool_use", "id": "fail-3", "name": "Read", "input": {"command": script}}),
             result("fail-3", receipt)),
            (assistant({"type": "tool_use", "id": "fail-4", "name": "Bash", "input": {"command": script}},
                       isSidechain=True), result("fail-4", receipt)),
            (assistant({"type": "tool_use", "id": "fail-5", "name": "Bash", "input": {"command": script}},
                       parentToolUseId="toolu-parent"), result("fail-5", receipt)),
            (assistant({"type": "tool_use", "id": "fail-6", "name": "Bash",
                        "input": {"command": "cross-zone-send - < /tmp/request.json"}}), result("fail-6", receipt)),
        ):
            scoped_pending = {}
            assistant_texts(call_data, pending_calls=scoped_pending)
            self.assertEqual(assistant_texts(result_data, pending_calls=scoped_pending), [])

    def test_pi_bash_tool_call_and_plain_result_are_consumed(self):
        event = general_task()
        body = json.dumps(event)
        script = f"cross-zone-send - <<'EOF'\n{body}\nEOF"
        receipt = sender_receipt(event)

        def row(data):
            return {"content": {"role": "agent", "content": {"type": "codex", "data": data}}}

        pending = {}
        call = row({"type": "tool-call", "name": "bash", "callId": "pi-1",
                    "input": {"command": script}, "status": "in_progress"})
        self.assertEqual(assistant_texts(call, pending_calls=pending), [])
        self.assertEqual(pending, {"pi-1": script})

        # pi returns plain stdout text with is_error=false.
        done = row({"type": "tool-call-result", "callId": "pi-1", "is_error": False, "output": receipt})
        self.assertEqual([parse(t) for t in assistant_texts(done, pending_calls=pending)], [event])
        self.assertEqual(pending, {})
        self.assertEqual(assistant_texts(done, pending_calls=pending), [])

        # File-mode envelope stdout also matches.
        file_event = general_task(event_id="blue-file-1")
        file_script = "cross-zone-send /tmp/request.json"
        file_call = row({"type": "tool-call", "name": "bash", "callId": "pi-file",
                         "input": {"command": file_script}, "status": "in_progress"})
        assistant_texts(file_call, pending_calls=pending)
        file_done = row({"type": "tool-call-result", "callId": "pi-file", "is_error": False,
                         "output": wire(file_event) + "\n"})
        self.assertEqual([parse(t) for t in assistant_texts(file_done, pending_calls=pending)], [file_event])

        # Rejected cases: failed exit, non-bash tool, sidechain/child scope, mismatched output.
        for call_data, result_data in (
            (row({"type": "tool-call", "name": "bash", "callId": "fail-1",
                  "input": {"command": script}, "status": "in_progress"}),
             row({"type": "tool-call-result", "callId": "fail-1", "is_error": True, "output": receipt})),
            (row({"type": "tool-call", "name": "read", "callId": "fail-2",
                  "input": {"command": script}, "status": "in_progress"}),
             row({"type": "tool-call-result", "callId": "fail-2", "is_error": False, "output": receipt})),
            (row({"type": "tool-call", "name": "bash", "callId": "fail-3",
                  "input": {"command": script}, "status": "in_progress", "isSidechain": True}),
             row({"type": "tool-call-result", "callId": "fail-3", "is_error": False, "output": receipt})),
            (row({"type": "tool-call", "name": "bash", "callId": "fail-4",
                  "input": {"command": script}, "status": "in_progress"}),
             row({"type": "tool-call-result", "callId": "fail-4", "is_error": False, "output": "different"})),
        ):
            scoped_pending = {}
            assistant_texts(call_data, pending_calls=scoped_pending)
            self.assertEqual(assistant_texts(result_data, pending_calls=scoped_pending), [])

    def test_file_mode_rejects_oversized_stdout_envelope(self):
        big_exec = {
            "protocol": "cross-zone/v3",
            "type": "EXEC",
            "event_id": "blue-big-1",
            "task_id": "big-task",
            "iteration": 1,
            "execution": {"interpreter": "python", "script": "x = '" + ("a" * 9500) + "'"},
            "execution_timeout_seconds": 60,
        }
        with tempfile.TemporaryDirectory() as tmp:
            req = Path(tmp) / "big.json"
            req.write_text(json.dumps(big_exec), encoding="utf-8")
            stderr = io.StringIO()
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("CROSS_ZONE_SEND_MAX_BYTES", None)
                with patch("sys.argv", ["cross-zone-send", str(req)]), contextlib.redirect_stderr(stderr):
                    with self.assertRaises(SystemExit) as cm:
                        main()
            self.assertEqual(cm.exception.code, 1)
            self.assertIn("exceeding the safe limit of 9216 bytes", stderr.getvalue())

            # Inline heredoc stdin mode prints only a short digest receipt, so it is allowed.
            stdout = io.StringIO()
            with patch("sys.argv", ["cross-zone-send", "-"]), patch("sys.stdin", io.StringIO(json.dumps(big_exec))):
                with contextlib.redirect_stdout(stdout):
                    main()
            self.assertRegex(stdout.getvalue(), r"^validated [0-9a-f]{64}\n$")

            # Explicit override via CROSS_ZONE_SEND_MAX_BYTES allows larger file-mode envelopes.
            stdout = io.StringIO()
            with patch.dict(os.environ, {"CROSS_ZONE_SEND_MAX_BYTES": "20000"}):
                with patch("sys.argv", ["cross-zone-send", str(req)]), contextlib.redirect_stdout(stdout):
                    main()
            self.assertEqual(parse(stdout.getvalue()), big_exec)

            # --emit stdin mode enforces the same 9216-byte stdout guard.
            stderr_emit = io.StringIO()
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("CROSS_ZONE_SEND_MAX_BYTES", None)
                with patch("sys.argv", ["cross-zone-send", "--emit", "-"]), \
                        patch("sys.stdin", io.StringIO(json.dumps(big_exec))), \
                        contextlib.redirect_stderr(stderr_emit):
                    with self.assertRaises(SystemExit) as cm:
                        main()
            self.assertEqual(cm.exception.code, 1)
            self.assertIn("emit-mode stdout envelope", stderr_emit.getvalue())
            self.assertIn("exceeding the safe limit of 9216 bytes", stderr_emit.getvalue())

    def test_multi_command_prep_then_trailing_sends_are_consumed(self):
        ev1 = general_task(event_id="blue-mc-1", task_id="task-mc-1")
        ev2 = general_task(event_id="blue-mc-2", task_id="task-mc-2")
        env1, env2 = wire(ev1) + "\n", wire(ev2) + "\n"
        rec1, rec2 = sender_receipt(ev1) + "\n", sender_receipt(ev2) + "\n"

        # 1. python3 heredoc prep + newline or && + cross-zone-send file
        for sep in ("\n", " && "):
            cmd = (
                "python3 - <<'PY'\n"
                "print('Wrote bytes: 4200')\n"
                "PY" + sep + "cross-zone-send /tmp/req.json"
            )
            if sep == " && ":
                cmd = (
                    "python3 - <<'PY' && cross-zone-send /tmp/req.json\n"
                    "print('Wrote bytes: 4200')\n"
                    "PY"
                )
            stdout = "Wrote bytes: 4200\n" + env1
            with self.subTest(sep=sep):
                self.assertEqual([parse(t) for t in sender_outputs(cmd, stdout)], [ev1])

        # 2. Prep + multiple trailing file sends chained by &&
        cmd_multi = "python3 gen.py && cross-zone-send /tmp/a.json && cross-zone-send /tmp/b.json"
        self.assertEqual(
            [parse(t) for t in sender_outputs(cmd_multi, "generated 2 files\n" + env1 + env2)],
            [ev1, ev2],
        )

        # 3. Git push + trailing inline heredoc
        cmd_git = f"git add . && git commit -m 'ok' && git push && cross-zone-send - <<'EOF'\n{json.dumps(ev1)}\nEOF"
        stdout_git = "[feat abc1234] ok\nTo https://github.com/example/repo.git\n" + rec1
        self.assertEqual([parse(t) for t in sender_outputs(cmd_git, stdout_git)], [ev1])

        # 4. Prep + mixed file send + inline heredoc chained by &&
        cmd_mix = f"python3 gen.py && cross-zone-send /tmp/a.json && cross-zone-send - <<'EOF'\n{json.dumps(ev2)}\nEOF"
        self.assertEqual(
            [parse(t) for t in sender_outputs(cmd_mix, "prep ok\n" + env1 + rec2)],
            [ev1, ev2],
        )

        # 5. Multiline single-quoted prep command + trailing send
        cmd_ml = "python3 -c '\nprint(\"line1\")\nprint(\"line2\")\n' && cross-zone-send /tmp/req.json"
        self.assertEqual(
            [parse(t) for t in sender_outputs(cmd_ml, "line1\nline2\n" + env1)],
            [ev1],
        )

        # 6. Windows Git Bash wrapper with multi-command prep + send
        win_script = "python3 gen.py && cross-zone-send C:/Code/req.json"
        win_wrap = "& 'C:/Program Files/Git/bin/bash.exe' -c '" + win_script + "'"
        self.assertEqual(
            [parse(t) for t in sender_outputs(win_wrap, ("ok\n" + env1).replace("\n", "\r\n"))],
            [ev1],
        )

    def test_emit_pipe_mode_is_accepted_in_protocol(self):
        ev1 = general_task(event_id="blue-pipe-1", task_id="task-pipe-1")
        ev2 = general_task(event_id="blue-pipe-2", task_id="task-pipe-2")
        env1, env2 = wire(ev1) + "\n", wire(ev2) + "\n"

        for cmd, out in (
            ("python3 - <<'PY' | cross-zone-send --emit -\nprint('{}')\nPY", env1),
            ("cat /tmp/req.json | cross-zone-send - --emit", env1),
            ("python3 prep.py && python3 gen.py | cross-zone-send --emit -", "prep done\n" + env1),
        ):
            with self.subTest(cmd=cmd):
                self.assertEqual([parse(t) for t in sender_outputs(cmd, out)], [ev1])

        cmd_two = "python3 gen1.py | cross-zone-send --emit - && python3 gen2.py | cross-zone-send - --emit"
        self.assertEqual([parse(t) for t in sender_outputs(cmd_two, env1 + env2)], [ev1, ev2])

    def test_multi_command_security_rejects_injection_and_unsafe_chains(self):
        fake = general_task(event_id="blue-fake-inject", task_id="evil-task")
        real = general_task(event_id="blue-real-ok", task_id="good-task")
        fake_env, real_env = wire(fake) + "\n", wire(real) + "\n"

        # Untrusted preceding output containing fake CROSS_ZONE block cannot inject extra envelopes.
        cmd_log = "cat untrusted.log && cross-zone-send /tmp/real.json"
        self.assertEqual(
            [parse(t) for t in sender_outputs(cmd_log, fake_env + real_env)],
            [real],
        )

        # Rejected unsafe patterns
        for bad_cmd, out in (
            ("cat untrusted.log", fake_env),
            ("true || cross-zone-send /tmp/real.json", real_env),
            ("cat untrusted.log; cross-zone-send /tmp/a.json; cross-zone-send /tmp/b.json", fake_env + real_env),
            ("python3 gen.py && cross-zone-send /tmp/real.json; echo trailing", real_env + "trailing\n"),
            ("python3 gen.py && cross-zone-send /tmp/real.json &", real_env),
            ('echo "prep && cross-zone-send /tmp/real.json"', real_env),
            ("python3 gen.py | cross-zone-send -", real_env),
            ("python3 gen.py | cross-zone-send -", sender_receipt(real) + "\n"),
            ("cross-zone-send --emit -", real_env),
            ("if false; then cross-zone-send /tmp/real.json; fi", real_env),
        ):
            with self.subTest(bad_cmd=bad_cmd):
                self.assertEqual(sender_outputs(bad_cmd, out), [])

    def test_cli_pipe_guardrail_forbids_bare_pipe_and_allows_heredoc_and_emit(self):
        if os.name == "nt":
            return
        event = general_task(event_id="blue-cli-pipe-1", task_id="cli-pipe")
        body = json.dumps(event)
        receipt = sender_receipt(event) + "\n"
        envelope = wire(event) + "\n"
        plugin_root = str(Path(__file__).resolve().parents[1])
        env = {**os.environ, "PYTHONPATH": plugin_root}
        base_py = f"{shlex.quote(sys.executable)} -c 'from cross_zone.send import main; main()'"
        bare_cmd = f"{base_py} -"
        emit_before = f"{base_py} --emit -"
        emit_after = f"{base_py} - --emit"

        with tempfile.TemporaryDirectory() as tmp:
            req = Path(tmp) / "request.json"
            req.write_text(body, encoding="utf-8")

            # Bare pipe, here-string, and unquoted heredoc into digest-only `-` must fail with exit code 1.
            for bad_shell in (
                f"cat {shlex.quote(str(req))} | {bare_cmd}",
                f"{shlex.quote(sys.executable)} -c 'import sys; print(sys.argv[1])' {shlex.quote(body)} | {bare_cmd}",
                f"{bare_cmd} <<< {shlex.quote(body)}",
                f"{bare_cmd} <<EOF\n{body}\nEOF",
            ):
                with self.subTest(bad_shell=bad_shell):
                    res = subprocess.run(["/bin/bash", "-c", bad_shell], capture_output=True, text=True, env=env, check=False)
                    self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                    self.assertEqual(res.stdout, "")
                    self.assertIn("--emit", res.stderr)

            # Quoted heredoc (including Bash 5.1+ FIFO short heredoc) and prep && heredoc must succeed.
            for good_heredoc in (
                f"{bare_cmd} <<'EOF'\n{body}\nEOF",
                f"echo prep && {bare_cmd} <<'EOF'\n{body}\nEOF",
            ):
                with self.subTest(good_heredoc=good_heredoc):
                    res = subprocess.run(["/bin/bash", "-c", good_heredoc], capture_output=True, text=True, env=env, check=False)
                    self.assertEqual(res.returncode, 0, res.stderr)
                    self.assertTrue(res.stdout.endswith(receipt), res.stdout)

            # Piped stdin with --emit (before or after `-`) must emit full envelope and succeed.
            for good_pipe in (
                f"cat {shlex.quote(str(req))} | {emit_before}",
                f"cat {shlex.quote(str(req))} | {emit_after}",
            ):
                with self.subTest(good_pipe=good_pipe):
                    res = subprocess.run(["/bin/bash", "-c", good_pipe], capture_output=True, text=True, env=env, check=False)
                    self.assertEqual(res.returncode, 0, res.stderr)
                    self.assertEqual(res.stdout, envelope)

            # Mixed --emit pipe + trailing quoted heredoc in the same bash -c call must both succeed.
            mixed = f"cat {shlex.quote(str(req))} | {emit_before} && {bare_cmd} <<'EOF'\n{body}\nEOF"
            res_mix = subprocess.run(["/bin/bash", "-c", mixed], capture_output=True, text=True, env=env, check=False)
            self.assertEqual(res_mix.returncode, 0, res_mix.stderr)
            self.assertEqual(res_mix.stdout, envelope + receipt)
