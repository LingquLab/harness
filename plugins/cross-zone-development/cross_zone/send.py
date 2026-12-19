"""Emit a validated blue instruction in a Codex command result."""
import argparse
import io
import os
import re
import stat
import sys
import tempfile
from pathlib import Path

from .protocol import MARKER, ProtocolError, parse, sender_receipt, wire

_BASH_HEREDOC_TEMP = re.compile(r"sh-thd\.[A-Za-z0-9]+\Z")
DEFAULT_MAX_FILE_MODE_OUTPUT_BYTES = 9216
_STDIN_FILE_ERROR = (
    "stdin redirection from a local file (`cross-zone-send - < file`) is forbidden: "
    "the command has no request body and stdout only prints a digest receipt, so Bridge cannot see the request. "
    "Use an inline heredoc (`cross-zone-send - <<'EOF'`), or use Git mode (CrossZoneScript) when working with local text files."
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "request",
        help="Request JSON file path, or - to read JSON from an inline heredoc on stdin (do not use `< file`)",
    )
    args = parser.parse_args()
    try:
        if args.request == "-":
            if _stdin_is_local_file(sys.stdin):
                raise ProtocolError(_STDIN_FILE_ERROR)
            body = sys.stdin.read()
        else:
            body = Path(args.request).read_text(encoding="utf-8")
        event = parse(MARKER + body)
        output = sender_receipt(event) if args.request == "-" else wire(event)
        if args.request != "-":
            max_bytes = _max_file_mode_output_bytes()
            actual_bytes = len(output.encode("utf-8"))
            if max_bytes > 0 and actual_bytes > max_bytes:
                raise ProtocolError(
                    f"file-mode stdout envelope is {actual_bytes} bytes, exceeding the safe limit of "
                    f"{max_bytes} bytes (client tool output truncation would silently break Bridge delivery). "
                    "Use Git mode (publish-session-script + CrossZoneScript), an inline heredoc "
                    "(`cross-zone-send - <<'EOF'`), or split into smaller requests."
                )
    except (OSError, UnicodeError, ProtocolError) as exc:
        parser.exit(1, f"Invalid cross-zone request: {exc}\n")
    print(output)
