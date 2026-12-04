"""Emit a validated blue instruction in a Codex command result."""
import argparse
import sys
from pathlib import Path

from .protocol import MARKER, ProtocolError, parse, sender_receipt, wire


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", help="Request JSON file, or - to read JSON from stdin")
    args = parser.parse_args()
    try:
        body = sys.stdin.read() if args.request == "-" else Path(args.request).read_text(encoding="utf-8")
        event = parse(MARKER + body)
        output = sender_receipt(event) if args.request == "-" else wire(event)
    except (OSError, UnicodeError, ProtocolError) as exc:
        parser.exit(1, f"Invalid cross-zone request: {exc}\n")
    print(output)
