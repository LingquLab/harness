#!/usr/bin/env python3
"""Parse Huawei Cloud ModelArts job page text, connect to all workers, initialize hybrid workspaces, and upload files safely."""

from __future__ import annotations

import argparse
from collections.abc import Mapping
import datetime as dt
import getpass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time


SSH_URL_RE = re.compile(r"ssh://(?:(?P<user>[A-Za-z0-9._-]+)@)?(?P<host>[A-Za-z0-9.-]+)(?::(?P<port>\d+))?")
KEY_PAIR_RE = re.compile(
    r"(?:密钥对|Key\s*Pair)\s*[:：]?\s*(?:\r?\n\s*)?([A-Za-z0-9][A-Za-z0-9._-]*)",
    re.IGNORECASE,
)
WORKER_RE = re.compile(r"\b(worker-(\d+))\s*[:：]\s*((?:\d{1,3}\.){3}\d{1,3})\b")
INSTANCE_COUNT_RE = re.compile(r"(?:实例数|Instance\s*Count)\s*[:：]?\s*(?:\r?\n\s*)?(\d+)\b", re.IGNORECASE)
JOB_ID_RE = re.compile(r"(?:作业\s*ID|Job\s*ID)\s*[:：]?\s*(?:\r?\n\s*)?([0-9a-fA-F-]{8,64})", re.IGNORECASE)
WORK_DIR_RE = re.compile(r"(?:工作目录|Working\s*Directory)\s*[:：]?\s*(?:\r?\n\s*)?(/[^\s]+)", re.IGNORECASE)
SAFE_TOKEN_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
CN_TZ = dt.timezone(dt.timedelta(hours=8))
DEFAULT_EXCLUDE_DIRS = {".git", "build", "dist", "__pycache__", ".pytest_cache", ".mypy_cache"}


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


def validate_safe_token(value: str, label: str) -> str:
    cleaned = value.strip()
    if not SAFE_TOKEN_RE.fullmatch(cleaned) or ".." in cleaned:
        raise ValueError(f"Invalid {label} {value!r}; expected alphanumeric, '.', '_', or '-'")
    return cleaned


def resolve_workspace_user(explicit_user: str | None = None, env: Mapping[str, str] | None = None) -> str:
    """Resolve the operator workspace owner, preferring explicit input and Windows USERNAME."""
    environ = env if env is not None else os.environ
    for candidate in (
        explicit_user,
        environ.get("MA_WORKSPACE_USER"),
        environ.get("USERNAME"),
        environ.get("USER"),
    ):
        if candidate and candidate.strip():
            return validate_safe_token(candidate, "workspace user")
    return validate_safe_token(getpass.getuser(), "workspace user")


def format_run_dir_name(
    job_name: str,
    start_time_epoch: int | None = None,
    now_epoch: int | None = None,
) -> str:
    """Prefix MA_JOB_NAME with a UTC+8 timestamp so runs sort chronologically."""
    safe_job = validate_safe_token(job_name, "job name")
    epoch = start_time_epoch if start_time_epoch is not None else (
        now_epoch if now_epoch is not None else int(time.time())
    )
    ts = dt.datetime.fromtimestamp(int(epoch), tz=CN_TZ).strftime("%Y%m%d_%H%M%S")
    return f"{ts}_{safe_job}"


def compute_workspace_layout(
    nfs_mount: str,
    win_user: str,
    job_name: str,
    run_dir_name: str,
    worker_names: list[str],
    namespace: str = "tilexr",
) -> dict:
    """Build conflict-free shared NFS and node-local /tmp directory paths."""
    safe_ns = validate_safe_token(namespace, "namespace")
    safe_user = validate_safe_token(win_user, "workspace user")
    safe_job = validate_safe_token(job_name, "job name")
    safe_run = validate_safe_token(run_dir_name, "run directory")
    mount_root = str(PurePosixPath(nfs_mount.rstrip("/") or "/"))
    if not mount_root.startswith("/") or mount_root == "/":
        raise ValueError(f"Invalid NFS mountpoint {nfs_mount!r}")

    shared_root = f"{mount_root}/{safe_ns}"
    user_root = f"{shared_root}/workspaces/{safe_user}"
    runs_root = f"{user_root}/runs"
    run_dir = f"{runs_root}/{safe_run}"
    local_root = f"/tmp/{safe_ns}/{safe_user}/{safe_job}"

    names = [validate_safe_token(n, "worker name") for n in (worker_names or ["worker-0"])]
    worker_dirs = {
        name: {
            "root": f"{run_dir}/nodes/{name}",
            "logs": f"{run_dir}/nodes/{name}/logs",
            "results": f"{run_dir}/nodes/{name}/results",
        }
        for name in names
    }
    return {
        "nfs_mount": mount_root,
        "namespace": safe_ns,
        "workspace_user": safe_user,
        "job_name": safe_job,
        "run_dir_name": safe_run,
        "shared_root": shared_root,
        "shared_pkgs_dir": f"{shared_root}/shared/pkgs",
        "user_root": user_root,
        "repos_dir": f"{user_root}/repos",
        "installs_dir": f"{user_root}/installs",
        "runs_root": runs_root,
        "run_dir": run_dir,
        "run_latest_link": f"{runs_root}/latest",
        "run_summary_dir": f"{run_dir}/summary",
        "worker_dirs": worker_dirs,
        "local_tmp_root": local_root,
        "local_dirs": {
            "build": f"{local_root}/build",
            "pycache": f"{local_root}/pycache",
            "jit_cache": f"{local_root}/jit_cache",
            "runtime_logs": f"{local_root}/runtime_logs",
            "pkg_unpack": f"{local_root}/pkg_unpack",
        },
        "recommended_env": {
            "PYTHONPYCACHEPREFIX": f"{local_root}/pycache",
            "ASCEND_CACHE_PATH": f"{local_root}/jit_cache",
        },
    }


def find_private_key(key_name: str, search_dirs: list[Path] | None = None) -> Path | None:
    """Locate the private key matching key_name without reading its contents."""
    dirs = search_dirs if search_dirs is not None else [Path.home() / ".ssh"]
    lower_name = key_name.lower()
    exact_candidates = {lower_name, f"{lower_name}.pem", f"{lower_name}.key", f"id_rsa_{lower_name}"}

    fallback: Path | None = None
    for directory in dirs:
        if not directory.is_dir():
            continue
        for item in sorted(directory.iterdir()):
            if not item.is_file():
                continue
            lname = item.name.lower()
            if lname.endswith(".pub") or lname in {"known_hosts", "config", "authorized_keys"}:
                continue
            if lname in exact_candidates:
                return item
            if fallback is None and lower_name in lname:
                fallback = item
    return fallback


def find_openssh_tool(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for prefix in ("C:/Windows/System32/OpenSSH", "C:/Program Files/Git/usr/bin"):
        candidate = Path(prefix) / f"{name}.exe"
        if candidate.is_file():
            return str(candidate)
    return None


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
    job_id: str | None = None,
) -> str:
    """Generate the self-contained Python probe/exec script run on the entry worker."""
    worker_pairs = [(w["name"], w["ip"]) for w in workers]
    return f"""import concurrent.futures, json, os, socket, subprocess

workers = {worker_pairs!r}
selected = {selected_workers!r}
port_start, port_end, fallback_end = {port_start}, {port_end}, {fallback_end}
exec_cmd = {exec_cmd!r}
fallback_job_id = {job_id!r}

self_host_ip = os.environ.get("MA_CURRENT_HOST_IP", "")
self_ip = self_host_ip or os.environ.get("MA_CURRENT_IP", "")
ssh_conn = os.environ.get("SSH_CONNECTION", "").split()
conn_local_ip = ssh_conn[2] if len(ssh_conn) >= 4 else ""
self_port = int(ssh_conn[3]) if len(ssh_conn) >= 4 and ssh_conn[3].isdigit() else None
ma_job_name = os.environ.get("MA_JOB_NAME", "") or (f"ma-job-{{fallback_job_id}}" if fallback_job_id else "")
raw_start_time = os.environ.get("MA_JOB_START_TIME", "")
ma_job_start_time = int(raw_start_time) if raw_start_time.isdigit() else None

cfg_hosts = {{}}
cur_alias = None
if os.path.isfile("/root/.ssh/config"):
    try:
        with open("/root/.ssh/config", "r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split(None, 1)
                if len(parts) != 2:
                    continue
                k, v = parts[0].lower(), parts[1].strip()
                if k == "host":
                    cur_alias = v.split()[0]
                    cfg_hosts.setdefault(cur_alias, {{}})
                elif cur_alias and k in ("hostname", "port", "user"):
                    cfg_hosts[cur_alias][k] = v
    except OSError:
        pass

etc_hosts = []
if os.path.isfile("/etc/hosts"):
    try:
        with open("/etc/hosts", "r", encoding="utf-8", errors="replace") as f:
            etc_hosts = [
                ln.strip() for ln in f
                if ln.strip() and not ln.lstrip().startswith("#") and not ln.startswith(("127.", "::"))
            ][:32]
    except OSError:
        pass

vc_hosts = [
    h.strip()
    for h in (os.environ.get("VC_WORKER_HOSTS", "") or os.environ.get("MA_WORKER_HOSTS", "")).split(",")
    if h.strip()
]

env_worker_num = os.environ.get("VC_WORKER_NUM") or os.environ.get("MA_NUM_HOSTS") or ""
detected_count = int(env_worker_num) if env_worker_num.isdigit() else len(workers)

if not workers:
    discovered = []
    count_hint = detected_count or len(vc_hosts) or len(cfg_hosts) or 1
    for idx in range(count_hint):
        alias = f"ma-w{{idx}}"
        ip = ""
        if alias in cfg_hosts and cfg_hosts[alias].get("hostname"):
            ip = cfg_hosts[alias]["hostname"]
        elif idx < len(vc_hosts):
            try:
                ip = socket.gethostbyname(vc_hosts[idx])
            except OSError:
                ip = vc_hosts[idx]
        elif idx == 0 and (conn_local_ip or self_ip):
            ip = conn_local_ip or self_ip
        if ip:
            discovered.append((f"worker-{{idx}}", ip))
    workers = discovered

if len(workers) > detected_count:
    detected_count = len(workers)

known_ports = []
if self_port is not None:
    known_ports.append(self_port)
for info in cfg_hosts.values():
    p_str = str(info.get("port", ""))
    if p_str.isdigit() and int(p_str) not in known_ports:
        known_ports.append(int(p_str))
for dp in (2222, 22):
    if dp not in known_ports:
        known_ports.append(dp)

indexed_workers = list(enumerate(workers))
if selected:
    allow = set(selected)
    target_workers = [(idx, w) for idx, w in indexed_workers if w[0] in allow]
else:
    target_workers = indexed_workers

def banner_ok(host, port, timeout=0.22):
    sock = socket.socket()
    sock.settimeout(timeout)
    try:
        sock.connect((host, port))
        return sock.recv(16).startswith(b"SSH-")
    except OSError:
        return False
    finally:
        sock.close()

def probe_ssh_port(host, start, end):
    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as ex:
        for result in ex.map(lambda p: p if banner_ok(host, p, 0.2) else None, range(start, end + 1)):
            if result is not None:
                return result
    return None

def candidate_targets(idx, name, page_ip):
    cands = []
    def add(h):
        if h and h not in cands:
            cands.append(h)
    alias = f"ma-w{{idx}}"
    if alias in cfg_hosts and cfg_hosts[alias].get("hostname"):
        add(cfg_hosts[alias]["hostname"])
    if idx < len(vc_hosts):
        add(vc_hosts[idx])
        try:
            add(socket.gethostbyname(vc_hosts[idx]))
        except OSError:
            pass
    if ma_job_name:
        k8s_dns = f"{{ma_job_name}}-worker-{{idx}}.{{ma_job_name}}"
        try:
            add(socket.gethostbyname(k8s_dns))
        except OSError:
            pass
        add(k8s_dns)
    for hl in etc_hosts:
        pts = hl.split()
        if len(pts) >= 2 and any(name in tok or f"worker-{{idx}}" in tok for tok in pts[1:]):
            add(pts[0])
    if idx == 0 and conn_local_ip:
        add(conn_local_ip)
    add(page_ip)
    return alias if alias in cfg_hosts else None, cands

def resolve_endpoint(idx, name, page_ip):
    alias, cands = candidate_targets(idx, name, page_ip)
    if alias and cfg_hosts[alias].get("hostname") and str(cfg_hosts[alias].get("port", "")).isdigit():
        ch = cfg_hosts[alias]["hostname"]
        pt = int(cfg_hosts[alias]["port"])
        if banner_ok(ch, pt):
            return alias, ch, pt, "ssh_config"
    if page_ip == self_ip and self_port is not None and banner_ok(page_ip, self_port):
        return alias, page_ip, self_port, "SSH_CONNECTION"
    if idx == 0 and conn_local_ip and self_port is not None and banner_ok(conn_local_ip, self_port):
        return alias, conn_local_ip, self_port, "SSH_CONNECTION"
    for ch in cands:
        for pt in known_ports:
            if banner_ok(ch, pt):
                return alias, ch, pt, "direct-port"
    scan_order = [page_ip, *[c for c in cands if c != page_ip]] if page_ip else cands
    for ch in scan_order:
        pt = probe_ssh_port(ch, port_start, port_end)
        if pt is None and fallback_end > port_end:
            pt = probe_ssh_port(ch, port_end + 1, fallback_end)
        if pt is not None:
            return alias, ch, pt, "banner-probe"
    return alias, None, None, "banner-probe"

def run_on_worker(indexed_item):
    idx, (name, page_ip) = indexed_item
    alias, target, port, method = resolve_endpoint(idx, name, page_ip)
    if target is None or port is None:
        return {{
            "name": name,
            "ip": page_ip,
            "ssh_target": None,
            "ssh_port": None,
            "alias": alias,
            "discovery": method,
            "ok": False,
            "error": "sshd port not found",
        }}

    base_ssh = [
        "ssh", "-n", "-p", str(port),
        "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
        "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
        f"root@{{target}}",
    ]
    if exec_cmd is None:
        probe_cmd = (
            "echo __MA_INFO__ $(hostname) "
            "$(ip -br -4 addr | awk '/enp|eth0/{{print $3; exit}}') "
            "$(ls /dev/davinci[0-9]* 2>/dev/null | wc -l)"
        )
        proc = subprocess.run([*base_ssh, probe_cmd], capture_output=True, text=True, timeout=20)
        info_lines = [line for line in proc.stdout.splitlines() if line.startswith("__MA_INFO__ ")]
        if proc.returncode == 0 and info_lines:
            parts = info_lines[-1].split()
            hostname = parts[1] if len(parts) > 1 else ""
            mgmt_cidr = parts[2] if len(parts) > 2 else target
            npu_count = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else None
            return {{
                "name": name,
                "ip": page_ip,
                "ssh_target": target,
                "ssh_port": port,
                "alias": alias,
                "discovery": method,
                "ok": True,
                "hostname": hostname,
                "mgmt_cidr": mgmt_cidr,
                "npu_count": npu_count,
            }}
        err_tail = " | ".join(proc.stderr.strip().splitlines()[-2:])
        return {{
            "name": name,
            "ip": page_ip,
            "ssh_target": target,
            "ssh_port": port,
            "alias": alias,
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
        "ip": page_ip,
        "ssh_target": target,
        "ssh_port": port,
        "alias": alias,
        "discovery": method,
        "ok": proc.returncode == 0,
        "exit_code": proc.returncode,
        "stdout": "\\n".join(capture),
        "stderr": proc.stderr.strip()[-1000:],
    }}

with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(16, len(target_workers)))) as ex:
    results = list(ex.map(run_on_worker, target_workers))

shared_nfs = []
df_proc = subprocess.run(["df", "-Th"], capture_output=True, text=True)
for ln in df_proc.stdout.splitlines()[1:]:
    pts = ln.split()
    if len(pts) >= 7 and pts[1] in ("nfs", "nfs4"):
        mnt = pts[6]
        shared_nfs.append({{
            "mountpoint": mnt,
            "fstype": pts[1],
            "size": pts[2],
            "avail": pts[4],
            "writable": os.access(mnt, os.W_OK),
        }})

payload = {{
    "ma_job_name": ma_job_name,
    "ma_job_start_time": ma_job_start_time,
    "shared_nfs_mounts": shared_nfs,
    "worker_count": detected_count,
    "queried_count": len(results),
    "all_ok": bool(results) and all(r.get("ok") for r in results),
    "workers": results,
}}
print("__MA_JSON__" + json.dumps(payload, ensure_ascii=False))
"""


def entry_ssh_base_opts(key_file: Path, port: int) -> list[str]:
    return [
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=10",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-i", str(key_file),
        "-p", str(port),
    ]


def run_entry_python(entry: dict, key_file: Path, script: str, timeout: int, ssh_bin: str = "ssh") -> dict:
    proc = subprocess.run(
        [ssh_bin, *entry_ssh_base_opts(key_file, entry["port"]), f"{entry['user']}@{entry['host']}", "python3 -"],
        input=script,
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
    return json.loads(json_lines[-1].removeprefix("__MA_JSON__"))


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

    ssh_bin = find_openssh_tool("ssh") or "ssh"
    remote_script = build_remote_script(
        parsed["workers"],
        port_range[0],
        port_range[1],
        fallback_end,
        exec_cmd,
        selected_workers,
        job_id=parsed.get("job_id"),
    )
    started = time.monotonic()
    result = run_entry_python(entry, key_file, remote_script, timeout=timeout, ssh_bin=ssh_bin)
    result["entry"] = entry
    result["key_file"] = str(key_file)
    result["job_id"] = parsed["job_id"]
    result["elapsed_s"] = round(time.monotonic() - started, 2)
    return result


def select_writable_nfs_mount(connect_result: dict, explicit_mount: str | None = None) -> str:
    if explicit_mount:
        return explicit_mount.rstrip("/")
    for item in connect_result.get("shared_nfs_mounts") or []:
        if item.get("writable") and item.get("mountpoint"):
            return str(item["mountpoint"]).rstrip("/")
    raise RuntimeError("No writable NFS/SFS Turbo mount detected on entry worker; pass --nfs-mount explicitly.")


def init_hybrid_workspace(
    parsed: dict,
    key_file: Path,
    port_range: tuple[int, int],
    fallback_end: int,
    workspace_user: str,
    namespace: str,
    explicit_nfs_mount: str | None,
    timeout: int,
) -> dict:
    """Create conflict-free shared NFS directories (single-writer on worker-0) and node-local /tmp directories on every worker."""
    info = run_remote(parsed, key_file, port_range, fallback_end, exec_cmd=None, selected_workers=None, timeout=timeout)
    if not info.get("all_ok"):
        raise RuntimeError("Cannot initialize workspace until all workers pass SSH verification.")

    nfs_mount = select_writable_nfs_mount(info, explicit_nfs_mount)
    job_name = info.get("ma_job_name") or (f"ma-job-{parsed['job_id']}" if parsed.get("job_id") else "ma-job-unknown")
    start_epoch = info.get("ma_job_start_time")
    candidate_run_name = format_run_dir_name(job_name, start_time_epoch=start_epoch)
    worker_names = [w["name"] for w in info["workers"]]
    layout = compute_workspace_layout(
        nfs_mount=nfs_mount,
        win_user=workspace_user,
        job_name=job_name,
        run_dir_name=candidate_run_name,
        worker_names=worker_names,
        namespace=namespace,
    )

    worker_endpoints = [(w["name"], w.get("ssh_target") or w["ip"], int(w["ssh_port"])) for w in info["workers"]]
    init_script = f"""import concurrent.futures, json, os, shlex, subprocess

layout = {layout!r}
has_exact_start = {bool(start_epoch is not None)!r}
workers = {worker_endpoints!r}
job_id = {parsed.get("job_id")!r}

runs_root = layout["runs_root"]
os.makedirs(layout["shared_pkgs_dir"], exist_ok=True)
os.makedirs(layout["repos_dir"], exist_ok=True)
os.makedirs(layout["installs_dir"], exist_ok=True)
os.makedirs(runs_root, exist_ok=True)

# Reuse an existing timestamped run directory for the same job when MA_JOB_START_TIME was absent
run_dir_name = layout["run_dir_name"]
if not has_exact_start:
    suffix = "_" + layout["job_name"]
    existing = sorted(
        d for d in os.listdir(runs_root)
        if d.endswith(suffix) and os.path.isdir(os.path.join(runs_root, d))
    )
    if existing:
        run_dir_name = existing[-1]

run_dir = os.path.join(runs_root, run_dir_name)
os.makedirs(os.path.join(run_dir, "summary"), exist_ok=True)
for w_name, _, _ in workers:
    os.makedirs(os.path.join(run_dir, "nodes", w_name, "logs"), exist_ok=True)
    os.makedirs(os.path.join(run_dir, "nodes", w_name, "results"), exist_ok=True)

meta_path = os.path.join(run_dir, "job_meta.json")
tmp_meta = f"{{meta_path}}.tmp.{{os.getpid()}}"
with open(tmp_meta, "w", encoding="utf-8") as f:
    json.dump({{
        "job_id": job_id,
        "job_name": layout["job_name"],
        "workspace_user": layout["workspace_user"],
        "run_dir_name": run_dir_name,
        "workers": [{{"name": n, "ssh_target": t, "ssh_port": p}} for n, t, p in workers],
    }}, f, ensure_ascii=False, indent=2)
os.replace(tmp_meta, meta_path)

# Single-writer atomic relative symlink update on worker-0 only
latest_link = layout["run_latest_link"]
tmp_link = f"{{latest_link}}.tmp.{{os.getpid()}}"
try:
    if os.path.lexists(tmp_link):
        os.unlink(tmp_link)
    os.symlink(run_dir_name, tmp_link)
    os.replace(tmp_link, latest_link)
except OSError:
    if os.path.lexists(tmp_link):
        os.unlink(tmp_link)

local_dirs = list(layout["local_dirs"].values())
mkdir_cmd = "mkdir -p " + " ".join(shlex.quote(d) for d in local_dirs)

def init_local(item):
    w_name, target, port = item
    p = subprocess.run(
        [
            "ssh", "-n", "-p", str(port),
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
            f"root@{{target}}", mkdir_cmd,
        ],
        capture_output=True, text=True, timeout=15,
    )
    return {{"name": w_name, "ok": p.returncode == 0, "err": p.stderr.strip()[-160:]}}

with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(16, len(workers)))) as ex:
    local_init = list(ex.map(init_local, workers))

print("__MA_JSON__" + json.dumps({{
    "run_dir_name": run_dir_name,
    "run_dir": run_dir,
    "local_init": local_init,
    "all_local_ok": all(x["ok"] for x in local_init),
}}, ensure_ascii=False))
"""
    ssh_bin = find_openssh_tool("ssh") or "ssh"
    remote_res = run_entry_python(parsed["entry"], key_file, init_script, timeout=timeout, ssh_bin=ssh_bin)
    if remote_res["run_dir_name"] != layout["run_dir_name"]:
        layout = compute_workspace_layout(
            nfs_mount=nfs_mount,
            win_user=workspace_user,
            job_name=job_name,
            run_dir_name=remote_res["run_dir_name"],
            worker_names=worker_names,
            namespace=namespace,
        )
    return {
        "job_id": parsed["job_id"],
        "layout": layout,
        "local_init": remote_res["local_init"],
        "all_ok": bool(remote_res.get("all_local_ok")),
    }


def compute_sha256(file_path: Path) -> str:
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def upload_to_cluster(
    parsed: dict,
    key_file: Path,
    port_range: tuple[int, int],
    fallback_end: int,
    src_path: Path,
    dest_path: str | None,
    kind: str,
    workspace_user: str,
    namespace: str,
    explicit_nfs_mount: str | None,
    timeout: int,
) -> dict:
    """Upload a directory via tar|ssh stdin or a large file via worker-1 ProxyCommand sftp/scp with atomic rename."""
    if not src_path.exists():
        raise FileNotFoundError(f"Source path does not exist: {src_path}")

    info = run_remote(parsed, key_file, port_range, fallback_end, exec_cmd=None, selected_workers=None, timeout=min(timeout, 90))
    if not info.get("all_ok"):
        raise RuntimeError("Worker connectivity check failed before upload.")

    entry = parsed["entry"]
    ssh_bin = find_openssh_tool("ssh") or "ssh"
    scp_bin = find_openssh_tool("scp")
    sftp_bin = find_openssh_tool("sftp")

    resolved_kind = kind
    if resolved_kind == "auto":
        resolved_kind = "repo" if src_path.is_dir() else "pkg"

    if dest_path:
        remote_dest = dest_path.rstrip("/")
    else:
        nfs_mount = select_writable_nfs_mount(info, explicit_nfs_mount)
        safe_ns = validate_safe_token(namespace, "namespace")
        safe_user = validate_safe_token(workspace_user, "workspace user")
        if resolved_kind == "pkg" and src_path.is_file():
            remote_dest = f"{nfs_mount}/{safe_ns}/shared/pkgs/{src_path.name}"
        else:
            sub = "repos" if src_path.is_dir() else "files"
            remote_dest = f"{nfs_mount}/{safe_ns}/workspaces/{safe_user}/{sub}/{src_path.name}"

    started = time.monotonic()
    if src_path.is_dir():
        def tar_filter(ti: tarfile.TarInfo) -> tarfile.TarInfo | None:
            if any(part in DEFAULT_EXCLUDE_DIRS for part in Path(ti.name).parts):
                return None
            return ti

        with tempfile.TemporaryDirectory(prefix="ma-upload-") as tmpdir:
            archive = Path(tmpdir) / "bundle.tar.gz"
            with tarfile.open(archive, "w:gz") as tf:
                for child in sorted(src_path.iterdir()):
                    if child.name in DEFAULT_EXCLUDE_DIRS:
                        continue
                    tf.add(str(child), arcname=child.name, filter=tar_filter)
            archive_bytes = archive.stat().st_size
            parent_q = shlex.quote(str(PurePosixPath(remote_dest).parent))
            dest_q = shlex.quote(remote_dest)
            stage_q = shlex.quote(f"{remote_dest}.stage.{workspace_user}.{os.getpid()}")
            old_q = shlex.quote(f"{remote_dest}.old.{workspace_user}.{os.getpid()}")
            unpack_cmd = (
                f"set -e; mkdir -p {parent_q} {stage_q}; "
                f"tar -xzf - -C {stage_q}; "
                f"if [ -e {dest_q} ]; then mv {dest_q} {old_q}; fi; "
                f"mv {stage_q} {dest_q}; rm -rf {old_q}; echo __MA_UPLOAD_OK__"
            )
            with open(archive, "rb") as f_in:
                proc = subprocess.run(
                    [ssh_bin, *entry_ssh_base_opts(key_file, entry["port"]), f"{entry['user']}@{entry['host']}", unpack_cmd],
                    stdin=f_in,
                    capture_output=True,
                    timeout=timeout,
                )
            if proc.returncode != 0 or b"__MA_UPLOAD_OK__" not in proc.stdout:
                err_text = proc.stderr.decode("utf-8", errors="replace").strip()[-300:]
                raise RuntimeError(f"Directory tar|ssh upload failed (rc={proc.returncode}): {err_text}")

        # Refresh NFS directory lookup cache on peer workers
        refresh_script = (
            "import concurrent.futures, json, shlex, subprocess\n"
            f"peers = {[(w['name'], w.get('ssh_target') or w['ip'], int(w['ssh_port'])) for w in info['workers'][1:]]!r}\n"
            f"target_q = shlex.quote({remote_dest!r})\n"
            "def touch(it):\n"
            "    _, host, port = it\n"
            "    subprocess.run(['ssh','-n','-p',str(port),'-o','BatchMode=yes','-o','StrictHostKeyChecking=no','-o','UserKnownHostsFile=/dev/null',f'root@{host}',f'ls {target_q} >/dev/null 2>&1 || true'],capture_output=True,timeout=10)\n"
            "with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:\n"
            "    list(ex.map(touch, peers))\n"
            "print('__MA_JSON__' + json.dumps({'refreshed': len(peers)}))\n"
        )
        run_entry_python(entry, key_file, refresh_script, timeout=30, ssh_bin=ssh_bin)
        return {
            "ok": True,
            "mode": "tar-ssh-stdin",
            "source": str(src_path),
            "remote_dest": remote_dest,
            "archive_bytes": archive_bytes,
            "elapsed_s": round(time.monotonic() - started, 2),
        }

    # Single-file upload with SHA-256 verification and atomic rename
    local_sha = compute_sha256(src_path)
    file_size = src_path.stat().st_size
    parent_dir = str(PurePosixPath(remote_dest).parent)
    part_path = f"{remote_dest}.part.{workspace_user}.{local_sha[:12]}"

    prep_script = f"""import hashlib, json, os
dest = {remote_dest!r}
part = {part_path!r}
expected = {local_sha!r}
os.makedirs({parent_dir!r}, exist_ok=True)
already_valid = False
if os.path.isfile(dest) and os.path.getsize(dest) == {file_size}:
    h = hashlib.sha256()
    with open(dest, "rb") as f:
        for ch in iter(lambda: f.read(1048576), b""):
            h.update(ch)
    already_valid = (h.hexdigest() == expected)
part_offset = os.path.getsize(part) if os.path.isfile(part) else 0
print("__MA_JSON__" + json.dumps({{"already_valid": already_valid, "part_offset": part_offset}}))
"""
    prep = run_entry_python(entry, key_file, prep_script, timeout=60, ssh_bin=ssh_bin)
    if prep.get("already_valid"):
        return {
            "ok": True,
            "mode": "skipped-existing-sha256-match",
            "source": str(src_path),
            "remote_dest": remote_dest,
            "bytes": file_size,
            "sha256": local_sha,
            "elapsed_s": round(time.monotonic() - started, 2),
        }

    # Prefer worker-1 via ProxyCommand (-W) to bypass worker-0 non-interactive stdout banners
    jump_worker = next((w for w in info["workers"] if w["name"] != "worker-0" and w.get("ok")), None)
    transport_used = None

    if jump_worker and (sftp_bin or scp_bin):
        w_host = jump_worker.get("ssh_target") or jump_worker["ip"]
        w_port = int(jump_worker["ssh_port"])
        key_fwd = str(key_file).replace("\\", "/")
        ssh_fwd = ssh_bin.replace("\\", "/")
        proxy_cmd = (
            f"\"{ssh_fwd}\" -o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null "
            f"-i \"{key_fwd}\" -p {entry['port']} -W %h:%p {entry['user']}@{entry['host']}"
        )
        common_jump = [
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=12",
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null",
            "-i", str(key_file),
            "-o", f"ProxyCommand={proxy_cmd}",
            "-P", str(w_port),
        ]
        if sftp_bin:
            part_offset = int(prep.get("part_offset") or 0)
            sftp_verb = "reput" if 0 < part_offset < file_size else "put"
            batch_cmd = f"{sftp_verb} \"{src_path.name}\" \"{part_path}\"\n"
            sftp_proc = subprocess.run(
                [sftp_bin, "-b", "-", *common_jump, f"root@{w_host}"],
                input=batch_cmd,
                cwd=str(src_path.parent),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
            if sftp_proc.returncode == 0:
                transport_used = f"proxyjump-sftp-{sftp_verb}-via-{jump_worker['name']}"
        if transport_used is None and scp_bin:
            scp_proc = subprocess.run(
                [scp_bin, "-q", "-B", *common_jump, src_path.name, f"root@{w_host}:{part_path}"],
                cwd=str(src_path.parent),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
            if scp_proc.returncode == 0:
                transport_used = f"proxyjump-scp-via-{jump_worker['name']}"

    # Fallback for single-worker jobs or blocked TCP forwarding: resumable SSH stdin byte-offset append
    if transport_used is None:
        offset = int(prep.get("part_offset") or 0)
        if offset > file_size:
            offset = 0
        mode_flag = "ab" if offset > 0 else "wb"
        append_cmd = (
            f"python3 -c 'import sys; f=open({part_path!r}, {mode_flag!r}); "
            "buf=sys.stdin.buffer; "
            "[f.write(c) for c in iter(lambda: buf.read(1048576), b\"\")]; "
            "f.flush(); f.close(); print(\"__APPEND_OK__\")'"
        )
        with open(src_path, "rb") as f_in:
            if offset > 0:
                f_in.seek(offset)
            ap_proc = subprocess.run(
                [ssh_bin, *entry_ssh_base_opts(key_file, entry["port"]), f"{entry['user']}@{entry['host']}", append_cmd],
                stdin=f_in,
                capture_output=True,
                timeout=timeout,
            )
        if ap_proc.returncode != 0 or b"__APPEND_OK__" not in ap_proc.stdout:
            err_text = ap_proc.stderr.decode("utf-8", errors="replace").strip()[-300:]
            raise RuntimeError(f"Fallback SSH stream upload failed (rc={ap_proc.returncode}): {err_text}")
        transport_used = "ssh-stdin-resumable-stream"

    finalize_script = f"""import hashlib, json, os
part = {part_path!r}
dest = {remote_dest!r}
expected = {local_sha!r}
write_sha_sidecar = {bool(resolved_kind == "pkg")!r}
if not os.path.isfile(part):
    print("__MA_JSON__" + json.dumps({{"ok": False, "error": "part file missing"}}))
else:
    h = hashlib.sha256()
    with open(part, "rb") as f:
        for ch in iter(lambda: f.read(1048576), b""):
            h.update(ch)
    actual = h.hexdigest()
    if actual != expected:
        os.remove(part)
        print("__MA_JSON__" + json.dumps({{"ok": False, "error": f"sha256 mismatch: expected {{expected}}, got {{actual}}"}}))
    else:
        os.replace(part, dest)
        if write_sha_sidecar:
            sha_tmp = f"{{dest}}.sha256.tmp.{{os.getpid()}}"
            with open(sha_tmp, "w", encoding="utf-8") as sf:
                sf.write(f"{{expected}}  {{os.path.basename(dest)}}\\n")
            os.replace(sha_tmp, f"{{dest}}.sha256")
        print("__MA_JSON__" + json.dumps({{"ok": True, "sha256": actual}}))
"""
    fin = run_entry_python(entry, key_file, finalize_script, timeout=120, ssh_bin=ssh_bin)
    if not fin.get("ok"):
        raise RuntimeError(f"Upload verification failed: {fin.get('error')}")

    return {
        "ok": True,
        "mode": transport_used,
        "source": str(src_path),
        "remote_dest": remote_dest,
        "bytes": file_size,
        "sha256": local_sha,
        "elapsed_s": round(time.monotonic() - started, 2),
    }


def load_input_text(input_arg: str) -> str:
    if input_arg == "-":
        return sys.stdin.read()
    return Path(input_arg).read_text(encoding="utf-8-sig")


def resolve_key_file(parsed: dict, explicit_key: Path | None, extra_dirs: list[Path] | None) -> Path:
    if explicit_key is not None:
        if not explicit_key.is_file():
            raise SystemExit(f"Specified --key-file does not exist: {explicit_key}")
        return explicit_key
    if not parsed["key_pair"]:
        raise SystemExit("No key pair name found in input text; supply --key-file explicitly.")
    dirs = [Path.home() / ".ssh", *(extra_dirs or [])]
    key_file = find_private_key(parsed["key_pair"], dirs)
    if key_file is None:
        raise SystemExit(f"Private key matching {parsed['key_pair']!r} not found in {[str(d) for d in dirs]}.")
    return key_file


def print_summary(result: dict, is_exec: bool) -> None:
    print(
        f"job_id: {result.get('job_id') or '-'} | worker_count: {result['worker_count']} "
        f"| all_ok: {result['all_ok']} | elapsed_s: {result['elapsed_s']}"
    )
    print(f"entry: {result['entry']['url']} | key: {result['key_file']}")
    nfs = [m["mountpoint"] for m in (result.get("shared_nfs_mounts") or []) if m.get("writable")]
    if nfs:
        print(f"shared_nfs: {', '.join(nfs)}")
    for worker in result["workers"]:
        status = "PASS" if worker.get("ok") else "FAIL"
        port = worker.get("ssh_port")
        target = worker.get("ssh_target") or worker["ip"]
        addr = f"{target}:{port}" if port is not None else worker["ip"]
        if not is_exec:
            extra = (
                f"host={worker.get('hostname', '-')} npu={worker.get('npu_count', '-')}"
                if worker.get("ok")
                else f"err={worker.get('error', '')}"
            )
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

    def add_ssh_args(subparser: argparse.ArgumentParser, default_timeout: int = 60) -> None:
        add_common(subparser)
        subparser.add_argument("--key-file", type=Path, help="Explicit private key path (overrides auto-matching)")
        subparser.add_argument("--key-dir", type=Path, action="append", help="Additional directory to search for private keys")
        subparser.add_argument("--port-range", default="30000:30200", help="Primary sshd banner probe port range (default 30000:30200)")
        subparser.add_argument("--fallback-port-end", type=int, default=31000, help="Fallback upper port bound if primary range misses")
        subparser.add_argument("--timeout", type=int, default=default_timeout, help="Overall SSH command timeout in seconds")

    p_parse = sub.add_parser("parse", help="Parse pasted job page text without connecting")
    add_common(p_parse)

    for cmd_name, help_text in (
        ("connect", "Parse job page text, discover worker sshd endpoints, and verify SSH login on all workers"),
        ("exec", "Run an authorized command across all (or selected) workers"),
    ):
        sp = sub.add_parser(cmd_name, help=help_text)
        add_ssh_args(sp, default_timeout=60)
        sp.add_argument("--workers", help="Comma-separated worker subset, e.g. worker-0,worker-1")
        if cmd_name == "exec":
            sp.add_argument("--cmd", required=True, help="Shell command to run on target workers")

    p_init = sub.add_parser(
        "init-workspace",
        help="Initialize conflict-free shared NFS (/tilexr) and per-worker local (/tmp) directories",
    )
    add_ssh_args(p_init, default_timeout=90)
    p_init.add_argument("--user", help="Workspace owner name (defaults to client Windows USERNAME)")
    p_init.add_argument("--namespace", default="tilexr", help="Shared NFS root namespace directory (default: tilexr)")
    p_init.add_argument("--nfs-mount", help="Explicit NFS mountpoint override (auto-detected via df -Th by default)")

    p_upload = sub.add_parser(
        "upload",
        help="Upload a source directory (tar|ssh) or large package (ProxyCommand sftp/scp + sha256 atomic rename)",
    )
    add_ssh_args(p_upload, default_timeout=600)
    p_upload.add_argument("--src", type=Path, required=True, help="Local directory or file to upload")
    p_upload.add_argument("--dest", help="Explicit remote destination path (optional; defaults to hybrid workspace layout)")
    p_upload.add_argument(
        "--kind",
        choices=("auto", "repo", "pkg"),
        default="auto",
        help="Target layout tier when --dest is omitted: repo -> workspaces/<user>/repos, pkg -> shared/pkgs",
    )
    p_upload.add_argument("--user", help="Workspace owner name (defaults to client Windows USERNAME)")
    p_upload.add_argument("--namespace", default="tilexr", help="Shared NFS root namespace directory (default: tilexr)")
    p_upload.add_argument("--nfs-mount", help="Explicit NFS mountpoint override")

    args = parser.parse_args(argv)
    text = load_input_text(args.input)
    parsed = parse_job_text(text)

    if args.command == "parse":
        print(json.dumps(parsed, ensure_ascii=False, indent=2))
        return 0

    if not parsed["entry"]:
        raise SystemExit("No ssh:// entry URL found in input text.")

    key_file = resolve_key_file(parsed, args.key_file, args.key_dir)
    port_range = parse_port_range(args.port_range)

    if args.command in ("connect", "exec"):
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

    workspace_user = resolve_workspace_user(args.user)
    if args.command == "init-workspace":
        ws_res = init_hybrid_workspace(
            parsed=parsed,
            key_file=key_file,
            port_range=port_range,
            fallback_end=args.fallback_port_end,
            workspace_user=workspace_user,
            namespace=args.namespace,
            explicit_nfs_mount=args.nfs_mount,
            timeout=args.timeout,
        )
        print(json.dumps(ws_res, ensure_ascii=False, indent=2))
        return 0 if ws_res.get("all_ok") else 1

    up_res = upload_to_cluster(
        parsed=parsed,
        key_file=key_file,
        port_range=port_range,
        fallback_end=args.fallback_port_end,
        src_path=args.src,
        dest_path=args.dest,
        kind=args.kind,
        workspace_user=workspace_user,
        namespace=args.namespace,
        explicit_nfs_mount=args.nfs_mount,
        timeout=args.timeout,
    )
    print(json.dumps(up_res, ensure_ascii=False, indent=2))
    return 0 if up_res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
