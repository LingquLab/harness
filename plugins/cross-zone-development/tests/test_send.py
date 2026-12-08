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
