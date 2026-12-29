"""Emit a validated blue instruction in a Codex command result."""
import argparse
import io
import os
import re
import stat
import sys
import tempfile
from pathlib import Path

from .protocol import (
    MARKER,
    ProtocolError,
    _sender_script,
    _split_shell_statements,
    parse,
    sender_receipt,
    wire,
)

_BASH_HEREDOC_TEMP = re.compile(r"sh-thd\.[A-Za-z0-9]+\Z")
_SENDER_INVOCATION_HINT = re.compile(r"(?:\bcross-zone-send\b|\bcross_zone\.send\b)")
DEFAULT_MAX_FILE_MODE_OUTPUT_BYTES = 9216
_STDIN_FILE_ERROR = (
    "stdin redirection from a local file (`cross-zone-send - < file`) is forbidden: "
    "the command has no request body and stdout only prints a digest receipt, so Bridge cannot see the request. "
    "Use `cross-zone-send /path/request.json` (<= 9216 B), an inline heredoc (`cross-zone-send - <<'EOF'`), "
    "or Git mode (CrossZoneScript) when working with local text files."
)
_STDIN_PIPE_ERROR = (
    "piped stdin into digest-only mode (`... | cross-zone-send -`) is forbidden: "
    "the command has no literal JSON body and stdout only prints a digest receipt, so Bridge cannot see the request. "
    "Use `... | cross-zone-send --emit -` (prints full envelope, <= 9216 B), write to a file and run "
    "`cross-zone-send /path/request.json`, use an inline heredoc (`cross-zone-send - <<'EOF'`), "
    "or use Git mode (CrossZoneScript) for payloads over 9216 bytes."
)


def _max_file_mode_output_bytes():
    raw = os.environ.get("CROSS_ZONE_SEND_MAX_BYTES")
    if raw is None or not raw.strip():
        return DEFAULT_MAX_FILE_MODE_OUTPUT_BYTES
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ProtocolError(f"CROSS_ZONE_SEND_MAX_BYTES must be a non-negative integer, got {raw!r}") from exc
    if value < 0:
        raise ProtocolError(f"CROSS_ZONE_SEND_MAX_BYTES must be a non-negative integer, got {raw!r}")
    return value


def _windows_fd_path(fd):
    import ctypes
    import msvcrt

    handle = msvcrt.get_osfhandle(fd)
    buf = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetFinalPathNameByHandleW(handle, buf, len(buf), 0)
    if length <= 0:
        return None
    path = buf.value[:length]
    if path.startswith("\\\\?\\"):
        path = path[4:]
    return Path(path)


def _is_heredoc_temp_file(fd, st):
    if os.name != "nt":
        return st.st_nlink == 0
    try:
        path = _windows_fd_path(fd)
    except (OSError, AttributeError, ValueError):
        return False
    if path is None or not _BASH_HEREDOC_TEMP.fullmatch(path.name):
        return False
    temp_dirs = set()
    for candidate in (tempfile.gettempdir(), os.environ.get("TMPDIR"), os.environ.get("TEMP"), os.environ.get("TMP")):
        if not candidate:
            continue
        try:
            temp_dirs.add(os.path.normcase(os.path.realpath(candidate)))
        except OSError:
            continue
    try:
        parent = os.path.normcase(os.path.realpath(str(path.parent)))
    except OSError:
        return False
    return parent in temp_dirs


def _stdin_is_local_file(stream):
    try:
        fd = stream.fileno()
        st = os.fstat(fd)
    except (AttributeError, io.UnsupportedOperation, OSError, ValueError):
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    return not _is_heredoc_temp_file(fd, st)


def _parent_process_argv():
    if os.name == "nt":
        return None
    try:
        raw = Path(f"/proc/{os.getppid()}/cmdline").read_bytes()
    except OSError:
        return None
    parts = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
    return parts or None


def _parent_script_forbids_digest_pipe(parent_script):
    """区分 Bash 5.1+ 短 heredoc（合法 FIFO）与管道/here-string/无引号 heredoc（必须拒绝）。"""
    statements = _split_shell_statements(parent_script)
    if not statements:
        return False
    saw_sender = False
    saw_valid_heredoc = False
    for stmt in statements:
        stages = stmt["stages"]
        if len(stages) >= 2 and _SENDER_INVOCATION_HINT.search(stages[-1]) and "--emit" not in stages[-1]:
            saw_sender = True
            return True
        if len(stages) == 1 and _SENDER_INVOCATION_HINT.search(stages[0]):
            saw_sender = True
            if stmt["heredocs"] and all(hd["quoted"] for hd in stmt["heredocs"]):
                saw_valid_heredoc = True
    return saw_sender and not saw_valid_heredoc


def _stdin_is_forbidden_pipe(stream):
    try:
        fd = stream.fileno()
        st = os.fstat(fd)
    except (AttributeError, io.UnsupportedOperation, OSError, ValueError):
        return False
    if not stat.S_ISFIFO(st.st_mode):
        return False
    if os.name == "nt":
        # Windows Git Bash heredocs use temp files (`sh-thd.*`, S_ISREG); FIFO stdin on Windows is a pipe.
        return True
    parent_argv = _parent_process_argv()
    if not parent_argv:
        return False
    parent_script = _sender_script(parent_argv)
    if not parent_script:
        return False
    return _parent_script_forbids_digest_pipe(parent_script)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--emit",
        action="store_true",
        help="Emit the full CROSS_ZONE envelope to stdout even for stdin ('-'), subject to the safe byte limit.",
    )
    parser.add_argument(
        "request",
        help=(
            "Request JSON file path, or - to read JSON from stdin "
            "(inline heredoc `<<'EOF'` prints digest receipt; piped stdin requires `--emit`)"
        ),
    )
    args = parser.parse_args()
    try:
        emit_full = args.emit or args.request != "-"
        if args.request == "-":
            if not args.emit:
                if _stdin_is_local_file(sys.stdin):
                    raise ProtocolError(_STDIN_FILE_ERROR)
                if _stdin_is_forbidden_pipe(sys.stdin):
                    raise ProtocolError(_STDIN_PIPE_ERROR)
            body = sys.stdin.read()
        else:
            body = Path(args.request).read_text(encoding="utf-8")
        event = parse(MARKER + body)
        output = wire(event) if emit_full else sender_receipt(event)
        if emit_full:
            max_bytes = _max_file_mode_output_bytes()
            actual_bytes = len(output.encode("utf-8"))
            if max_bytes > 0 and actual_bytes > max_bytes:
                mode_label = "emit-mode" if args.request == "-" else "file-mode"
                raise ProtocolError(
                    f"{mode_label} stdout envelope is {actual_bytes} bytes, exceeding the safe limit of "
                    f"{max_bytes} bytes (client tool output truncation would silently break Bridge delivery). "
                    "Use Git mode (publish-session-script + CrossZoneScript), an inline heredoc "
                    "(`cross-zone-send - <<'EOF'`), or split into smaller requests."
                )
    except (OSError, UnicodeError, ProtocolError) as exc:
        parser.exit(1, f"Invalid cross-zone request: {exc}\n")
    print(output)
