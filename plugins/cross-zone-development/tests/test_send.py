import contextlib
import io
import json
import shlex
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cross_zone.protocol import assistant_texts, parse, wire
from cross_zone.send import main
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
