---
name: modelarts-worker-ssh
description: Parse pasted Huawei Cloud ModelArts training job page text to auto-detect worker count, match the SSH private key, discover each worker's dynamic sshd port via the entry node, and verify or run commands across all workers. Use when the user pastes ModelArts job details (SSH URL, key pair, worker IPs) or asks to connect to all workers of a ModelArts job directly or through cross-zone-development.
---

# ModelArts Worker SSH

Connect to every worker of a Huawei Cloud ModelArts multi-node training job using only the pasted job detail page text—no manual terminal checks on individual workers are required.

## Core Workflow

1. **Parse pasted job details** with [scripts/modelarts_workers.py](scripts/modelarts_workers.py):
   - Extract `ssh://<user>@<host>:<port>` (entry gateway, usually `worker-0`), key pair name (e.g., `密钥对public_huabei3_fp8`), and all `worker-<idx>: <ip>` entries.
   - Determine the total **worker count** automatically from the parsed `worker-*` list, cross-checked against `实例数` when present. If the pasted text omits worker IPs, fall back to `VC_WORKER_NUM` / `MA_NUM_HOSTS` and `VC_WORKER_HOSTS` DNS resolution inside the entry node.
2. **Locate the matching private key** on the SSH client host (e.g., `~/.ssh/<key_name>*.pem`, excluding `.pub`). Never print or export private key contents.
3. **Discover per-worker `sshd` ports** from inside the entry node:
   - ModelArts workers listen on independent, non-contiguous `300xx` `sshd` ports and have passwordless mutual SSH preconfigured.
   - Read the entry worker's own port directly from `SSH_CONNECTION` (field 4); for all other workers, probe `SSH-` banners concurrently on `30000-30200` (falling back to `30201-31000` if needed).
4. **Verify or execute across all workers**:
   - Run read-only verification (`hostname`, management IP, `/dev/davinci*` NPU count) across every worker and report a compact table with `worker_count`, `ip:port`, `hostname`, NPU count, and status.
   - Use `--exec` only for commands authorized by the user.

## Usage

Run on the host that can reach the ModelArts SSH gateway (directly on a green Windows/Linux PC, or from blue via `cross-zone-development` EXEC):

```bash
# Parse only (offline, prints JSON with entry URL, key pair, worker_count, and workers)
python scripts/modelarts_workers.py parse --input job_page.txt

# Parse, auto-discover all worker sshd ports, and verify SSH login on every worker
python scripts/modelarts_workers.py connect --input job_page.txt --json

# Run an authorized command on all workers (or a subset via --workers worker-0,worker-1)
python scripts/modelarts_workers.py exec --input job_page.txt --cmd "hostname && npu-smi info -l | head -n 1"
```

Pass `--input -` to read pasted job page text from stdin, or override `--key-file` / `--port-range 30000:30500` when needed.

## Cross-Zone Usage

When operating from a blue session with `cross-zone-development`:
- Parse the pasted job text on blue (or pass it to the script in green via `CrossZoneScript` / inline EXEC).
- Keep private keys inside green; return only sanitized node metadata (`name`, `ip`, `ssh_port`, `hostname`, `npu_count`, `status`) and bounded command output.
- Default probes are read-only and never alter remote `sshd` configs, keys, or running jobs.
