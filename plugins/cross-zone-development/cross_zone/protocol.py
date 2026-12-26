"""Strict transport envelopes; assistant prose is never a shell command."""

import hashlib
import json
import re
import shlex
import uuid

from . import __version__
from .scripts import CAPABILITIES, validate as validate_script

PROTOCOL = "cross-zone/v3"
MARKER = "CROSS_ZONE\n"
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}\Z")
REVISION = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")


SEND_PATH = r"(?:[A-Za-z]:/)?[A-Za-z0-9_./-]+"
SEND_COMMAND = re.compile(rf"cross-zone-send {SEND_PATH}")
HEREDOC_REQUEST = re.compile(
    rf"(?:cat[ \t]+>[ \t]*(?P<path>{SEND_PATH})|cross-zone-send -)[ \t]+<<(?P<quote>['\"])(?P<tag>[A-Za-z_][A-Za-z0-9_]*)(?P=quote)"
)
GIT_BASH_CALL = re.compile(
    r"&[ \t]+'(?P<exe>[^'\r\n]+/Git/(?:bin|usr/bin)/bash\.exe)'[ \t]+"
    r"(?P<option>-c|-lc)[ \t]+'(?P<script>(?:[^']|'')*)'", re.IGNORECASE
)
AGY_COMMAND_OUTPUT = re.compile(
    r"\ACommand exited with code (?P<code>-?\d+)\.\s*\n\s*Command output:\n?(?P<stdout>.*)\Z",
    re.DOTALL,
)


def _sender_script(command):
    """只展开单层已知 shell 包装，命令体仍交给严格发送语法验证。"""
    if isinstance(command, list):
        if len(command) != 3 or not all(isinstance(x, str) for x in command):
            return None
        executable, option, script = command
        name = executable.replace('\\', '/').rsplit('/', 1)[-1].lower()
        if name in ('powershell.exe', 'pwsh.exe') and option.lower() == '-command':
            match = GIT_BASH_CALL.fullmatch(script)
            return match['script'].replace("''", "'") if match else None
        if name in ('bash', 'sh', 'bash.exe') and option in ('-c', '-lc'):
            return script
        return None
    if not isinstance(command, str):
        return None
    if command.startswith('"'):
        # HAPI 将 Windows argv 的两个字符串参数分别做 JSON 转义后拼成命令。
        decoder = json.JSONDecoder()
        try:
            executable, end = decoder.raw_decode(command)
            option, separator, body = command[end:].lstrip().partition(' ')
            if not separator or option not in ('-Command', '-command', '-c', '-lc'):
                return None
            body = body.lstrip()
            script, end = decoder.raw_decode(body)
            if body[end:].strip():
                return None
        except ValueError:
            return None
        return _sender_script([executable, option, script])
    match = GIT_BASH_CALL.fullmatch(command)
    if match:
        return match['script'].replace("''", "'")
    if command.startswith(('/bin/bash ', '/bin/sh ')):
        try:
            return _sender_script(shlex.split(command))
        except ValueError:
            return None
    return command


def sender_receipt(event):
    return "validated " + fingerprint(event)


def sender_outputs(command, stdout):
    if not isinstance(stdout, str):
        return []
    command = _sender_script(command)
    if command is None:
        return []
    # Windows Git Bash 的 stdout 和 heredoc 均可能携带 CRLF。
    command = command.replace('\r\n', '\n').removesuffix('\n')
    stdout = stdout.replace('\r\n', '\n')
    if SEND_COMMAND.fullmatch(command) and command != "cross-zone-send -":
        return [stdout] if stdout.startswith(MARKER) else []

    emitted = iter(stdout.removesuffix("\n").split("\n"))
    pending = {}
    expected = []
    lines = iter(command.removesuffix("\n").split("\n"))
    for line in lines:
        header = HEREDOC_REQUEST.fullmatch(line)
        if header:
            body = []
            for line in lines:
                if line == header["tag"]:
                    break
                body.append(line)
            else:
                return []
            try:
                event = json.loads("\n".join(body), object_pairs_hook=_unique_object)
                if not isinstance(event, dict):
                    return []
                output = wire(event)
            except (ValueError, RecursionError):
                return []
            path = header["path"]
            if path is not None:
                if path in pending:
                    return []
                pending[path] = output
                continue
            first = next(emitted, None)
            try:
                receipt = sender_receipt(event)
            except UnicodeError:
                return []
            if first == receipt:
                expected.append(output)
                continue
        else:
            path = line.removeprefix("cross-zone-send ")
            if path == line or path not in pending:
                return []
            output = pending.pop(path)
            first = next(emitted, None)

        # File inputs and legacy stdin senders emit the complete envelope.
        if first != MARKER.rstrip() or next(emitted, None) != output[len(MARKER):]:
            return []
        expected.append(output)

    if pending or next(emitted, None) is not None:
        return []
    return expected


class ProtocolError(ValueError):
    pass


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def fingerprint(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _record_tool_call(data, pending_calls):
    if not isinstance(pending_calls, dict) or data.get("status") == "failed":
        return
    call_id = data.get("callId")
    name = data.get("name")
    tool_input = data.get("input")
    if not isinstance(call_id, str) or not call_id or not isinstance(tool_input, dict):
        return
    if name in ("Bash", "bash"):
        command = tool_input.get("command")
    elif name == "run_command":
        command = tool_input.get("CommandLine") if "CommandLine" in tool_input else tool_input.get("command")
    else:
        return
    if isinstance(command, str) and command:
        pending_calls[call_id] = command


def _record_claude_tool_use(block, pending_calls):
    if not isinstance(pending_calls, dict):
        return
    call_id = block.get("id")
    name = block.get("name")
    tool_input = block.get("input")
    if name not in ("Bash", "bash") or not isinstance(call_id, str) or not call_id:
        return
    if not isinstance(tool_input, dict):
        return
    command = tool_input.get("command")
    if isinstance(command, str) and command:
        pending_calls[call_id] = command


def _tool_result_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [block["text"] for block in content
                 if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)]
        return "\n".join(parts)
    return None


def _claude_tool_result_outputs(data, pending_calls):
    if not isinstance(pending_calls, dict):
        return []
    body = data.get("message")
    if not isinstance(body, dict):
        return []
    blocks = body.get("content")
    if not isinstance(blocks, list):
        return []
    embedded = data.get("toolUseResult")
    outputs = []
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") != "tool_result":
            continue
        call_id = block.get("tool_use_id")
        if not isinstance(call_id, str) or call_id not in pending_calls:
            continue
        is_error = block.get("is_error")
        if is_error is True:
            pending_calls.pop(call_id, None)
            continue
        if is_error not in (None, False):
            continue
        if isinstance(embedded, dict) and embedded.get("interrupted") is True:
            pending_calls.pop(call_id, None)
            continue
        stdout = None
        if isinstance(embedded, dict) and isinstance(embedded.get("stdout"), str):
            stdout = embedded["stdout"]
        else:
            stdout = _tool_result_text(block.get("content"))
        if stdout is None:
            continue
        command = pending_calls[call_id]
        found = sender_outputs(command, stdout)
        pending_calls.pop(call_id, None)
        outputs.extend(found)
    return outputs


def _paired_tool_result_outputs(data, pending_calls):
    if not isinstance(pending_calls, dict):
        return []
    call_id = data.get("callId")
    if not isinstance(call_id, str) or call_id not in pending_calls:
        return []
    if data.get("is_error") is True:
        pending_calls.pop(call_id, None)
        return []
    if data.get("is_error") is not False:
        return []
    command = pending_calls[call_id]
    result = data.get("output")
    stdout = None
    terminal = False
    if isinstance(result, dict) and isinstance(result.get("stdout"), str) and "type" not in result:
        if "exit_code" in result:
            if type(result["exit_code"]) is not int or result["exit_code"] != 0:
                pending_calls.pop(call_id, None)
                return []
            terminal = True
        stdout = result["stdout"]
    else:
        raw_text = None
        if isinstance(result, str):
            raw_text = result
        elif isinstance(result, dict) and isinstance(result.get("output"), str) and "type" not in result:
            if "exit_code" in result and (type(result["exit_code"]) is not int or result["exit_code"] != 0):
                pending_calls.pop(call_id, None)
                return []
            raw_text = result["output"]
        if isinstance(raw_text, str):
            match = AGY_COMMAND_OUTPUT.fullmatch(raw_text.replace("\r\n", "\n"))
            if match:
                if int(match["code"]) != 0:
                    pending_calls.pop(call_id, None)
                    return []
                stdout = match["stdout"].rstrip("\r\n")
                terminal = True
            else:
                # pi 的 bash 工具直接返回命令 stdout 文本，is_error 已在上面校验。
                stdout = raw_text
                terminal = True
    if stdout is None:
        return []
    outputs = sender_outputs(command, stdout)
    if outputs or terminal:
        pending_calls.pop(call_id, None)
    return outputs


def assistant_texts(message, pending_calls=None):
    """Match HAPI's Codex/Antigravity/Claude/pi envelopes, excluding tools and sidechains."""
    envelope = message.get("content")
    if not isinstance(envelope, dict) or envelope.get("role") != "agent":
        return []
    content = envelope.get("content")
    if not isinstance(content, dict):
        return []
    data = content.get("data")
    if not isinstance(data, dict):
        return []
    if any(data.get(k) for k in ("isSidechain", "parentToolUseId", "parent_tool_use_id")):
        return []
    if data.get("scope_role") not in (None, "main", "root", "parent"):
        return []
    scope = data.get("scope")
    if isinstance(scope, dict) and scope.get("role") not in (None, "main", "root", "parent"):
        return []
    if content.get("type") == "codex" and data.get("type") == "tool-call":
        _record_tool_call(data, pending_calls)
        return []
    if content.get("type") == "codex" and data.get("type") == "tool-call-result":
        result = data.get("output")
        if (isinstance(result, dict) and data.get("is_error") is False
                and result.get("type") == "exec_command_end" and result.get("status") == "completed"
                and type(result.get("exit_code")) is int and result.get("exit_code") == 0):
            return sender_outputs(result.get("command"), result.get("stdout"))
        return _paired_tool_result_outputs(data, pending_calls)
    if content.get('type') == 'codex' and data.get('type') == 'item_completed':
        item = data.get('item')
        if (not isinstance(item, dict) or item.get('type') != 'CommandExecution'
                or item.get('status') != 'completed' or type(item.get('exit_code')) is not int
                or item['exit_code'] != 0):
            return []
        return sender_outputs(item.get('command'), item.get('aggregated_output'))
    if content.get("type") == "codex" and data.get("type") == "message":
        if data.get("live") is True or data.get("streamSnapshot") is True:
            return []
        return [data["message"]] if isinstance(data.get("message"), str) else []
    if content.get("type") == "output" and data.get("type") == "assistant":
        body = data.get("message", {})
        if not isinstance(body, dict):
            return []
        blocks = body.get("content")
        if isinstance(blocks, str):
            return [blocks]
        if isinstance(blocks, list):
            texts = []
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and isinstance(block.get("text"), str):
                    texts.append(block["text"])
                elif block.get("type") == "tool_use":
                    _record_claude_tool_use(block, pending_calls)
            return ["\n".join(texts)] if texts else []
    if content.get("type") == "output" and data.get("type") == "user":
        if data.get("isMeta") is True or data.get("isCompactSummary") is True:
            return []
        return _claude_tool_result_outputs(data, pending_calls)
    return []


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolError("duplicate_json_key")
        result[key] = value
    return result


def read_wire(text):
    if not text or not text.startswith((MARKER, "```json\n")):
        return None
    body = text.removeprefix(MARKER).strip()
    if body.startswith("```json\n") and body.endswith("\n```"):
        body = body[len("```json\n"):-len("\n```")]
    try:
        return json.loads(body, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError) as exc:
        raise ProtocolError("invalid_json") from exc


def format_rejection(text, error, session=""):
    """Return a stable, sanitized rejection even when request IDs cannot be read."""
    reason = str(error)
    details = {
        "invalid_json": "Envelope body must be valid JSON with unique object keys.",
        "invalid_fields": "Required fields are missing or unsupported fields are present for this message type.",
        "invalid_timeout": "timeout_seconds must be a positive integer.",
        "invalid_execution_timeout": "execution_timeout_seconds must be a positive integer.",
        "invalid_connection": "Connection controls require only protocol, type and a valid event_id.",
        "invalid_protocol": "protocol must be cross-zone/v3 in a JSON object.",
        "invalid_direction": "This message type is not accepted in this direction.",
    }
    response = {"protocol": PROTOCOL, "type": "REJECTED",
                "event_id": "green-format-" + hashlib.sha256((session + "\0" + text).encode()).hexdigest()[:40],
                "error_code": "FORMAT_ERROR", "reason": reason,
                "detail": details.get(reason, "Invalid envelope: " + reason.replace("_", " ") + ".")}
    try:
        request = read_wire(text)
    except ProtocolError:
        request = None
    if isinstance(request, dict):
        for field, target in (("event_id", "request_event_id"), ("task_id", "task_id")):
            value = request.get(field)
            if isinstance(value, str) and ID.fullmatch(value):
                response[target] = value
        if type(request.get("iteration")) is int and request["iteration"] > 0:
            response["iteration"] = request["iteration"]
    return response


def parse(text):
    if not text or not text.startswith(MARKER):
        return None
    event = read_wire(text)
    if not isinstance(event, dict) or event.get("protocol") != PROTOCOL:
        raise ProtocolError("invalid_protocol")
    base = {"protocol", "type", "event_id", "task_id", "iteration"}
    kind = event.get("type")
    if not isinstance(kind, str):
        raise ProtocolError("invalid_type")
    if kind == "OPEN":
        # Green-originated request; blue must not inject it. Green uses open_event().
        raise ProtocolError("invalid_direction")
    extra = {
        "TASK": {"goal", "checks", "timeout_seconds"},
        "EXEC": {"execution", "execution_timeout_seconds"},
        "ANSWER": {"question_id", "answer"},
        "CANCEL": set(),
    }.get(kind)
    fields = set(event)
    optional_revision = {"revision"} if "revision" in fields else set()
    if kind == "EXEC":
        extra |= fields & {"timeout_seconds"}  # Legacy field is accepted but ignored.
        if "need_ack" in fields:
            extra |= {"need_ack"}
            if type(event["need_ack"]) is not bool:
                raise ProtocolError("invalid_need_ack")
        if "ai_review" in fields:
            extra = extra | {"ai_review"}
            if type(event["ai_review"]) is not bool:
                raise ProtocolError("invalid_ai_review")
        # EXEC never carries goal. Only reviewed execution needs check prose;
        # keep supplied direct check IDs for result binding and deduplication.
        if event.get("ai_review", False):
            extra |= {"checks"}
        else:
            extra |= fields & {"checks"}
    if extra is None or fields != base | extra | optional_revision:
        raise ProtocolError("invalid_fields")
    for field in ("event_id", "task_id"):
        if not isinstance(event[field], str) or not ID.fullmatch(event[field]):
            raise ProtocolError("invalid_id")
    if type(event["iteration"]) is not int or not 1 <= event["iteration"] <= 10000:
        raise ProtocolError("invalid_iteration")
    if "revision" in event and (not isinstance(event["revision"], str) or not REVISION.fullmatch(event["revision"])):
        raise ProtocolError("invalid_revision")
    if kind == "EXEC" and "revision" in event:
        raise ProtocolError("exec_revision_not_supported")
    if kind in {"TASK", "EXEC"}:
        if "goal" in event and (not isinstance(event["goal"], str) or not 1 <= len(event["goal"]) <= 6000):
            raise ProtocolError("invalid_goal")
        checks = event.get("checks", [])
        if not isinstance(checks, list) or ("checks" in event and not 1 <= len(checks) <= 20):
            raise ProtocolError("invalid_checks")
        names = set()
        for check in checks:
            if not isinstance(check, dict) or set(check) != {"id", "action", "expected"}:
                raise ProtocolError("invalid_check")
            if not isinstance(check["id"], str) or not ID.fullmatch(check["id"]) or check["id"] in names:
                raise ProtocolError("invalid_check_id")
            names.add(check["id"])
            if any(not isinstance(check[k], str) or not 1 <= len(check[k]) <= 2000 for k in ("action", "expected")):
                raise ProtocolError("invalid_check_text")
        if kind == "TASK" and (type(event["timeout_seconds"]) is not int or event["timeout_seconds"] <= 0):
            raise ProtocolError("invalid_timeout")
        if kind == "EXEC":
            duration = event["execution_timeout_seconds"]
            if type(duration) is not int or duration <= 0:
                raise ProtocolError("invalid_execution_timeout")
            execution = event["execution"]
            if not isinstance(execution, dict):
                raise ProtocolError("invalid_execution")
            if set(execution) == {"argv"}:
                argv = execution["argv"]
                if (not isinstance(argv, list) or not 1 <= len(argv) <= 128
                        or any(not isinstance(arg, str) or len(arg) > 4000 or "\0" in arg for arg in argv)
                        or not argv[0]):
                    raise ProtocolError("invalid_execution_argv")
            elif set(execution) == {"interpreter", "script"}:
                if execution["interpreter"] not in ("bash", "powershell", "python"):
                    raise ProtocolError("invalid_execution_interpreter")
                script = execution["script"]
                if not isinstance(script, str) or not script or "\0" in script:
                    raise ProtocolError("invalid_execution_script")
            else:
                try:
                    validate_script(execution)
                except ValueError as exc:
                    raise ProtocolError(str(exc)) from None
    elif kind == "ANSWER":
        if not isinstance(event["question_id"], str) or not ID.fullmatch(event["question_id"]):
            raise ProtocolError("invalid_question_id")
        if not isinstance(event["answer"], str) or not 1 <= len(event["answer"]) <= 6000:
            raise ProtocolError("invalid_answer")
    return event


def wire(event, *, readable=False):
    if readable and event.get("type") == "RESULT":
        event = dict(event)
        defaults = {"checks": [], "error_code": "", "question": "", "detail": "",
                    "local_modification_tested": False, "local_modification_outcome": "NOT_RUN",
                    "worktree_modified": False}
        for key, default in defaults.items():
            if event.get(key) == default:
                del event[key]
        if isinstance(event.get("execution"), dict):
            event["execution"] = {k: v for k, v in event["execution"].items() if v is not None}
        return "```json\n" + canonical(event) + "\n```"
    if readable:
        body = json.dumps(event, ensure_ascii=False, sort_keys=True, indent=2)
        prefix = MARKER if event["type"] in {"TASK", "EXEC", "ANSWER", "CANCEL"} else ""
        return prefix + "```json\n" + body + "\n```"
    return MARKER + canonical(event)


def open_event():
    """Announce readiness in the HAPI conversation selected by the operator."""
    return {"protocol": PROTOCOL, "type": "OPEN", "event_id": "green-open-" + uuid.uuid4().hex,
            "capabilities": [*CAPABILITIES, "send.codex-command.v1", "send.agy-command.v1",
                             "send.claude-command.v1", "send.pi-command.v1"], "version": __version__}
