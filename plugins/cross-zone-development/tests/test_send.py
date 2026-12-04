import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cross_zone.protocol import assistant_text, parse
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
        self.assertEqual(parse(assistant_text(row)), event)
        for change in ({"exit_code": 1}, {"command": "cat /tmp/request.json"},
                       {"command": "cross-zone-send /tmp/request.json; cat other"}):
            data["output"] = {**result, **change}
            self.assertIsNone(assistant_text(row))
        data.update(output=result, isSidechain=True)
        self.assertIsNone(assistant_text(row))
