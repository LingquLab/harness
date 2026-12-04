"""Emit a validated blue instruction in a Codex command result."""
import argparse
from pathlib import Path

from .protocol import MARKER, ProtocolError, parse, wire


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path, help="UTF-8 file containing a cross-zone request JSON object")
    args = parser.parse_args()
    try:
        event = parse(MARKER + args.request.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ProtocolError) as exc:
        parser.exit(1, f"Invalid cross-zone request: {exc}\n")
    print(wire(event))
