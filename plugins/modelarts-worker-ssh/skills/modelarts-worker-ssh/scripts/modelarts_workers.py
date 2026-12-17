#!/usr/bin/env python3
"""Parse Huawei Cloud ModelArts job page text and connect to all workers over SSH."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.parse import urlparse


SSH_URL_RE = re.compile(r"ssh://(?:(?P<user>[A-Za-z0-9._-]+)@)?(?P<host>[A-Za-z0-9.-]+)(?::(?P<port>\d+))?")
KEY_PAIR_RE = re.compile(
    r"(?:密钥对|Key\s*Pair)\s*[:：]?\s*(?:\r?\n\s*)?([A-Za-z0-9][A-Za-z0-9._-]*)",
    re.IGNORECASE,
)
WORKER_RE = re.compile(r"\b(worker-(\d+))\s*[:：]\s*((?:\d{1,3}\.){3}\d{1,3})\b")
INSTANCE_COUNT_RE = re.compile(r"(?:实例数|Instance\s*Count)\s*[:：]?\s*(?:\r?\n\s*)?(\d+)\b", re.IGNORECASE)
JOB_ID_RE = re.compile(r"(?:作业\s*ID|Job\s*ID)\s*[:：]?\s*(?:\r?\n\s*)?([0-9a-fA-F-]{8,64})", re.IGNORECASE)
WORK_DIR_RE = re.compile(r"(?:工作目录|Working\s*Directory)\s*[:：]?\s*(?:\r?\n\s*)?(/[^\s]+)", re.IGNORECASE)


def parse_job_text(text: str) -> dict:
    """Extract SSH gateway, key pair, worker IPs, and worker count from pasted page text."""
    ssh_match = SSH_URL_RE.search(text)
    entry = None
    if ssh_match:
        entry = {
            "url": ssh_match.group(0),
            "user": ssh_match.group("user") or "root",
            "host": ssh_match.group("host"),
            "port": int(ssh_match.group("port") or 22),
        }

    key_match = KEY_PAIR_RE.search(text)
    key_pair = key_match.group(1) if key_match else None

    seen_workers: dict[int, tuple[str, str]] = {}
    for match in WORKER_RE.finditer(text):
        name, index_str, ip = match.group(1), match.group(2), match.group(3)
        seen_workers[int(index_str)] = (name, ip)
    workers = [{"name": name, "index": idx, "ip": ip} for idx, (name, ip) in sorted(seen_workers.items())]

    inst_match = INSTANCE_COUNT_RE.search(text)
    declared_instance_count = int(inst_match.group(1)) if inst_match else None

    job_match = JOB_ID_RE.search(text)
    job_id = job_match.group(1) if job_match else None

    wd_match = WORK_DIR_RE.search(text)
    working_dir = wd_match.group(1) if wd_match else None

    warnings: list[str] = []
    if workers and declared_instance_count is not None and len(workers) != declared_instance_count:
        warnings.append(
            f"Parsed {len(workers)} worker IPs but page declares {declared_instance_count} instances."
        )

    worker_count = len(workers) if workers else (declared_instance_count or 0)
    return {
        "job_id": job_id,
        "entry": entry,
        "key_pair": key_pair,
        "working_dir": working_dir,
        "declared_instance_count": declared_instance_count,
        "worker_count": worker_count,
        "workers": workers,
        "warnings": warnings,
    }


def find_private_key(key_name: str, search_dirs: list[Path] | None = None) -> Path | None:
    """Locate the private key matching key_name without reading its contents."""
    dirs = search_dirs if search_dirs is not None else [Path.home() / ".ssh"]
    lower_name = key_name.lower()
    exact_candidates = {lower_name, f"{lower_name}.pem", f"{lower_name}.key"}

    fallback: Path | None = None
    for directory in dirs:
        if not directory.is_dir():
            continue
        for item in sorted(directory.iterdir()):
            if not item.is_file():
                continue
            lname = item.name.lower()
            if lname.endswith(".pub"):
                continue
            if lname in exact_candidates:
                return item
            if fallback is None and lower_name in lname:
                fallback = item
    return fallback


def parse_port_range(spec: str) -> tuple[int, int]:
    parts = spec.split(":")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        raise ValueError(f"Invalid port range {spec!r}; expected START:END (e.g. 30000:30200)")
    start, end = int(parts[0]), int(parts[1])
    if not (1 <= start <= end <= 65535):
        raise ValueError(f"Port range out of bounds: {start}:{end}")
    return start, end


def build_remote_script(
    workers: list[dict],
    port_start: int,
    port_end: int,
    fallback_end: int,
    exec_cmd: str | None,
    selected_workers: list[str] | None,
) -> str:
    """Generate the self-contained Python probe/exec script run on the entry worker."""
    worker_pairs = [(w["name"], w["ip"]) for w in workers]
    return f"""import concurrent.futures, json, os, socket, subprocess

workers = {worker_pairs!r}
selected = {selected_workers!r}
port_start, port_end, fallback_end = {port_start}, {port_end}, {fallback_end}
exec_cmd = {exec_cmd!r}

self_ip = os.environ.get("MA_CURRENT_HOST_IP", "") or os.environ.get("MA_CURRENT_IP", "")
ssh_conn = os.environ.get("SSH_CONNECTION", "").split()
self_port = int(ssh_conn[3]) if len(ssh_conn) >= 4 and ssh_conn[3].isdigit() else None

if not workers:
    raw_hosts = [h.strip() for h in os.environ.get("VC_WORKER_HOSTS", "").split(",") if h.strip()]
    discovered = []
    for idx, host in enumerate(raw_hosts):
        try:
            ip = socket.gethostbyname(host)
        except OSError:
            ip = ""
        if ip:
            discovered.append((f"worker-{{idx}}", ip))
    if not discovered and self_ip:
        discovered.append(("worker-0", self_ip))
    workers = discovered

env_worker_num = os.environ.get("VC_WORKER_NUM") or os.environ.get("MA_NUM_HOSTS") or ""
detected_count = int(env_worker_num) if env_worker_num.isdigit() else len(workers)
if len(workers) > detected_count:
    detected_count = len(workers)

if selected:
    allow = set(selected)
    target_workers = [w for w in workers if w[0] in allow]
else:
    target_workers = list(workers)

def probe_ssh_port(ip, start, end):
    def check(port):
        sock = socket.socket()
        sock.settimeout(0.2)
        try:
            sock.connect((ip, port))
            if sock.recv(16).startswith(b"SSH-"):
                return port
        except OSError:
            pass
        finally:
            sock.close()
        return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as ex:
        for result in ex.map(check, range(start, end + 1)):
            if result is not None:
                return result
    return None

def run_on_worker(item):
    name, ip = item
    if ip == self_ip and self_port is not None:
        port = self_port
        method = "SSH_CONNECTION"
    else:
        port = probe_ssh_port(ip, port_start, port_end)
        if port is None and fallback_end > port_end:
            port = probe_ssh_port(ip, port_end + 1, fallback_end)
        method = "banner-probe"
    if port is None:
        return {{"name": name, "ip": ip, "ssh_port": None, "discovery": method, "ok": False, "error": "sshd port not found"}}

    base_ssh = [
        "ssh", "-n", "-p", str(port),
        "-o", "BatchMode=yes", "-o", "ConnectTimeout=6",
        "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
        f"root@{{ip}}",
    ]
    if exec_cmd is None:
        probe_cmd = (
            "echo __MA_INFO__ $(hostname) "
            "$(ip -br -4 addr | awk '/enp39s0f3/{{print $3}}') "
            "$(ls /dev/davinci[0-9]* 2>/dev/null | wc -l)"
        )
        proc = subprocess.run([*base_ssh, probe_cmd], capture_output=True, text=True, timeout=15)
        info_lines = [line for line in proc.stdout.splitlines() if line.startswith("__MA_INFO__ ")]
        if proc.returncode == 0 and info_lines:
            parts = info_lines[-1].split()
            hostname = parts[1] if len(parts) > 1 else ""
            mgmt_cidr = parts[2] if len(parts) > 2 else ip
            npu_count = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else None
            return {{
                "name": name,
                "ip": ip,
                "ssh_port": port,
                "discovery": method,
                "ok": True,
                "hostname": hostname,
                "mgmt_cidr": mgmt_cidr,
                "npu_count": npu_count,
            }}
        err_tail = " | ".join(proc.stderr.strip().splitlines()[-2:])
        return {{
            "name": name,
            "ip": ip,
            "ssh_port": port,
            "discovery": method,
            "ok": False,
            "exit_code": proc.returncode,
            "error": err_tail,
        }}

    wrapped = "echo __MA_BEGIN__; " + exec_cmd + "; rc=$?; echo __MA_END__ $rc; exit $rc"
    proc = subprocess.run([*base_ssh, wrapped], capture_output=True, text=True, timeout=120)
    lines = proc.stdout.splitlines()
    capture = []
    recording = False
    for line in lines:
        if line == "__MA_BEGIN__":
            recording = True
            capture = []
            continue
        if line.startswith("__MA_END__ "):
            recording = False
            continue
        if recording:
            capture.append(line)
    return {{
        "name": name,
        "ip": ip,
        "ssh_port": port,
        "discovery": method,
        "ok": proc.returncode == 0,
        "exit_code": proc.returncode,
        "stdout": "\\n".join(capture),
        "stderr": proc.stderr.strip()[-1000:],
    }}

with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(16, len(target_workers)))) as ex:
    results = list(ex.map(run_on_worker, target_workers))

payload = {{
    "worker_count": detected_count,
    "queried_count": len(results),
    "all_ok": bool(results) and all(r.get("ok") for r in results),
    "workers": results,
}}
print("__MA_JSON__" + json.dumps(payload, ensure_ascii=False))
"""


def run_remote(
    parsed: dict,
    key_file: Path,
    port_range: tuple[int, int],
    fallback_end: int,
    exec_cmd: str | None,
    selected_workers: list[str] | None,
    timeout: int,
) -> dict:
    entry = parsed["entry"]
    if not entry:
        raise ValueError("Missing ssh:// entry URL in job page text")

    base_opts = [
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=10",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-i", str(key_file),
        "-p", str(entry["port"]),
    ]
    remote_script = build_remote_script(
        parsed["workers"],
        port_range[0],
        port_range[1],
        fallback_end,
        exec_cmd,
        selected_workers,
    )
    started = time.monotonic()
    proc = subprocess.run(
        ["ssh", *base_opts, f"{entry['user']}@{entry['host']}", "python3 -"],
        input=remote_script,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    json_lines = [line for line in proc.stdout.splitlines() if line.startswith("__MA_JSON__")]
    if not json_lines:
        err_tail = " | ".join(proc.stderr.strip().splitlines()[-3:])
        raise RuntimeError(f"Entry SSH failed (rc={proc.returncode}): {err_tail}")
    result = json.loads(json_lines[-1].removeprefix("__MA_JSON__"))
    result["entry"] = entry
    result["key_file"] = str(key_file)
    result["job_id"] = parsed["job_id"]
    result["elapsed_s"] = round(time.monotonic() - started, 2)
    return result


def load_input_text(input_arg: str) -> str:
    if input_arg == "-":
        return sys.stdin.read()
    return Path(input_arg).read_text(encoding="utf-8-sig")


def print_summary(result: dict, is_exec: bool) -> None:
    print(f"job_id: {result.get('job_id') or '-'} | worker_count: {result['worker_count']} | all_ok: {result['all_ok']} | elapsed_s: {result['elapsed_s']}")
    print(f"entry: {result['entry']['url']} | key: {result['key_file']}")
    for worker in result["workers"]:
        status = "PASS" if worker.get("ok") else "FAIL"
        port = worker.get("ssh_port")
        addr = f"{worker['ip']}:{port}" if port is not None else worker["ip"]
        if not is_exec:
            extra = f"host={worker.get('hostname', '-')} npu={worker.get('npu_count', '-')}" if worker.get("ok") else f"err={worker.get('error', '')}"
            print(f"  {worker['name']} {addr} ({worker.get('discovery', '-')}) -> {status} | {extra}")
        else:
            print(f"=== {worker['name']} {addr} -> {status} (rc={worker.get('exit_code')}) ===")
            if worker.get("stdout"):
                print(worker["stdout"])
            if not worker.get("ok") and worker.get("stderr"):
                print("STDERR:", worker["stderr"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(subparser: argparse.ArgumentParser) -> None:
        subparser.add_argument("--input", "-i", default="-", help="Path to pasted ModelArts job page text, or - for stdin")
        subparser.add_argument("--json", action="store_true", help="Print machine-readable JSON")

    p_parse = sub.add_parser("parse", help="Parse pasted job page text without connecting")
    add_common(p_parse)

    for cmd_name, help_text in (
        ("connect", "Parse job page text, discover worker sshd ports, and verify SSH login on all workers"),
        ("exec", "Run an authorized command across all (or selected) workers"),
    ):
        sp = sub.add_parser(cmd_name, help=help_text)
        add_common(sp)
        sp.add_argument("--key-file", type=Path, help="Explicit private key path (overrides auto-matching)")
        sp.add_argument("--key-dir", type=Path, action="append", help="Additional directory to search for private keys")
        sp.add_argument("--port-range", default="30000:30200", help="Primary sshd banner probe port range (default 30000:30200)")
        sp.add_argument("--fallback-port-end", type=int, default=31000, help="Fallback upper port bound if primary range misses")
        sp.add_argument("--workers", help="Comma-separated worker subset, e.g. worker-0,worker-1")
        sp.add_argument("--timeout", type=int, default=60, help="Overall SSH command timeout in seconds")
        if cmd_name == "exec":
            sp.add_argument("--cmd", required=True, help="Shell command to run on target workers")

    args = parser.parse_args(argv)
    text = load_input_text(args.input)
    parsed = parse_job_text(text)

    if args.command == "parse":
        print(json.dumps(parsed, ensure_ascii=False, indent=2))
        return 0

    if not parsed["entry"]:
        raise SystemExit("No ssh:// entry URL found in input text.")

    key_file = args.key_file
    if key_file is None:
        if not parsed["key_pair"]:
            raise SystemExit("No key pair name found in input text; supply --key-file explicitly.")
        dirs = [Path.home() / ".ssh", *(args.key_dir or [])]
        key_file = find_private_key(parsed["key_pair"], dirs)
        if key_file is None:
            raise SystemExit(f"Private key matching {parsed['key_pair']!r} not found in {[str(d) for d in dirs]}.")
    elif not key_file.is_file():
        raise SystemExit(f"Specified --key-file does not exist: {key_file}")

    port_range = parse_port_range(args.port_range)
    selected = [w.strip() for w in args.workers.split(",") if w.strip()] if args.workers else None
    exec_cmd = args.cmd if args.command == "exec" else None

    result = run_remote(
        parsed=parsed,
        key_file=key_file,
        port_range=port_range,
        fallback_end=args.fallback_port_end,
        exec_cmd=exec_cmd,
        selected_workers=selected,
        timeout=args.timeout,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print_summary(result, is_exec=exec_cmd is not None)
    return 0 if result.get("all_ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
