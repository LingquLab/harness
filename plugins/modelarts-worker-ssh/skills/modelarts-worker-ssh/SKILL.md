---
name: modelarts-worker-ssh
description: Parse pasted Huawei Cloud ModelArts training job page text to auto-detect worker count, match the SSH private key, discover per-worker Pod or HostNetwork sshd endpoints, initialize multi-user conflict-free hybrid SFS Turbo and local workspaces, and transfer code or large packages across workers. Use when the user pastes ModelArts job details or asks to connect, upload files, organize shared storage, or run commands on a ModelArts job directly or through cross-zone-development.
---

# ModelArts Worker SSH

Connect to every worker of a Huawei Cloud ModelArts multi-node job from pasted job detail page text, manage conflict-free shared SFS Turbo plus node-local `/tmp` workspaces, and upload repositories or large packages without hitting entry-shell banner corruption.

## Core Workflow

1. **Parse pasted job details** with [scripts/modelarts_workers.py](scripts/modelarts_workers.py):
   - Extract `ssh://<user>@<host>:<port>` (entry gateway, routed to `worker-0`), key pair name, job ID, working directory, and `worker-<idx>: <ip>` entries.
   - Cross-check parsed worker count against `实例数`; fall back to `/root/.ssh/config` (`ma-w*`), `VC_WORKER_HOSTS`, and `VC_WORKER_NUM` / `MA_NUM_HOSTS` inside the entry node when IPs are omitted.
2. **Locate the matching private key** locally (for example `~/.ssh/<key_name>*.pem`, skipping `.pub`). Never print or export private key contents.
3. **Discover dual-topology per-worker `sshd` endpoints & shared NFS mounts**:
   - ModelArts dedicated pools run either **Pod-network `sshd`** (container `eth0` / K8s service DNS on port `2222`, often aliased as `ma-w0..N` in `/root/.ssh/config`) or **HostNetwork `sshd`** (host IP on independent `300xx` ports).
   - Resolve endpoints via `/root/.ssh/config`, `SSH_CONNECTION`, `VC_WORKER_HOSTS`, K8s DNS, `/etc/hosts`, and concurrent `30000-31000` SSH banner probing, while detecting writable `nfs`/`nfs4` mounts (`df -Th`).
4. **Verify, initialize hybrid workspaces, upload, or execute**:
   - Default `connect` probes are read-only (`hostname`, IP, `/dev/davinci*` NPU count, writable NFS mounts).
   - Run `init-workspace`, `upload`, or `exec` only for user-authorized operations.

## Hybrid Storage & Multi-Worker Zero-Conflict Rules

ModelArts debug jobs expire on a fixed timer, allow preemption, and mount `/home/ma-user/modelarts/user-job-dir` on node-local `ext4` (`LOCAL_ONLY`). Persist code, packages, and results on the auto-detected writable NFS/SFS Turbo mount (`<nfs_mount>/tilexr`, configurable via `--namespace`) while keeping high-IOPS build/cache writes on each container's local `/tmp`:

```text
<nfs_mount>/tilexr/                                           # Shared NFS root (e.g. /mnt/sfsturbo/tilexr)
├── shared/pkgs/                                              # 1. Team shared large packages (.run, base wheels + .sha256)
└── workspaces/<WIN_USER>/                                    # 2. Per-operator persistent workspace (Windows USERNAME)
    ├── repos/<repo_name>/                                    # Source tree + final copied .so / .whl artifacts (read-only at runtime)
    ├── installs/                                             # Lightweight persistent SDK/tool installs
    └── runs/
        ├── <YYYYMMDD_HHMMSS>_<MA_JOB_NAME>/                  # 3. Chronological per-job directory (UTC+8 MA_JOB_START_TIME)
        │   ├── job_meta.json                                 # Written once by worker-0 only
        │   ├── summary/                                      # Written once by worker-0 after all workers exit
        │   └── nodes/worker-<idx>/{logs,results}/            # Strict per-worker write subtree (rank-unique filenames inside)
        └── latest -> <YYYYMMDD_HHMMSS>_<MA_JOB_NAME>         # Atomic relative symlink updated by worker-0 only

/tmp/tilexr/<WIN_USER>/<MA_JOB_NAME>/                         # 4. Per-container local disk (high IOPS, no NFS lock contention)
└── {build,pycache,jit_cache,runtime_logs,pkg_unpack}/
```

Enforce four single-writer / zero-conflict invariants whenever operating across multiple workers:

- **Operator identity (`<WIN_USER>`)**: Resolve from client Windows `USERNAME` (falling back to `$USER`), never container `root`/`ma-user` and never a hardcoded employee ID. When dispatching from blue to a shared green Windows host via `cross-zone-development`, pass the blue operator's Windows `USERNAME` explicitly via `--user`.
- **Chronological, idempotent run directory**: Prefix `MA_JOB_NAME` with `MA_JOB_START_TIME` formatted in `UTC+8` (`YYYYMMDD_HHMMSS_<MA_JOB_NAME>`). If `MA_JOB_START_TIME` is absent, reuse any existing `*_<MA_JOB_NAME>` directory under `runs/` before minting a timestamp.
- **Single-writer `repos/`, zero runtime writes on NFS**: Build extensions on **`worker-0` only** using local `/tmp/.../build`. Copy final `.so` binaries into `repos/` via temp file + atomic `mv` (**never** symlink to `/tmp`, which breaks `worker-1..N`, and never overwrite a loaded `.so` in place, which triggers `SIGBUS`). Refresh peer NFS directory caches (`ls <dir> >/dev/null`) before multi-node launch, and set `PYTHONPYCACHEPREFIX=/tmp/tilexr/<WIN_USER>/<MA_JOB_NAME>/pycache` so 32+ ranks never race on NFS `__pycache__`.
- **Per-worker run subtrees & local high-frequency logs**: Each worker writes only under `runs/<run>/nodes/worker-<idx>/`. Direct high-frequency `plog`, `msprof`, and per-rank JIT caches (`ASCEND_CACHE_PATH` / kernel caches) to local `/tmp/...`, archiving selected logs to `nodes/worker-<idx>/logs/` after execution finishes.

## Adaptive File Transfer (`upload`)

ModelArts entry nodes (`worker-0`) frequently print an ASCII `ModelArts` banner in non-interactive shells, which corrupts direct `scp` and `sftp` framing (`Received message too long 543121184`). Always choose the transport by payload type:

- **Source directories / many small files (`--kind repo`)**: Stream `tar -czf -` (excluding `.git`, `build`, `dist`, `__pycache__`) over `ssh` `stdin` into a staging directory on `<nfs_mount>/tilexr/workspaces/<WIN_USER>/repos/`, atomically swap into place, and refresh peer NFS lookup caches. `stdin` streaming is immune to `worker-0` `stdout` banners and much faster than `scp -r`.
- **Large pre-compressed packages (`--kind pkg`, e.g. multi-GB CANN `.run` files)**: Do **not** re-compress with `tar -czf`. On multi-worker jobs, tunnel through the entry gateway with `ProxyCommand="ssh ... -W %h:%p"` (`direct-tcpip` skips `worker-0`'s shell banner) to **`worker-1`'s discovered `ssh_target:ssh_port`**, uploading via `sftp` (`put` / resumable `reput`) or `scp` into `<dest>.part.<user>.<sha12>`, verifying `sha256`, and atomically renaming to `<dest>` (plus `<dest>.sha256`). On single-worker jobs without `worker-1`, fall back to byte-offset resumable SSH `stdin` streaming. To install `.run` packages across workers, copy from `shared/pkgs/` to each worker's local `/tmp/.../pkg_unpack/` before running `--install`.

## Usage

```bash
# Parse pasted job text offline
python scripts/modelarts_workers.py parse --input job_page.txt

# Discover Pod/HostNetwork worker sshd endpoints, NPU counts, and writable NFS mounts
python scripts/modelarts_workers.py connect --input job_page.txt --json

# Initialize conflict-free /mnt/sfsturbo/tilexr and per-worker /tmp directories
python scripts/modelarts_workers.py init-workspace --input job_page.txt --user "$USERNAME"

# Upload a repository (tar|ssh) or a shared large package (ProxyCommand sftp/scp + sha256 atomic mv)
python scripts/modelarts_workers.py upload --input job_page.txt --src ./my-repo --kind repo --user "$USERNAME"
python scripts/modelarts_workers.py upload --input job_page.txt --src ./Ascend-cann-toolkit.run --kind pkg --user "$USERNAME"

# Run an authorized command across workers with local pycache/JIT paths
python scripts/modelarts_workers.py exec --input job_page.txt --cmd "hostname && npu-smi info -l | head -n 1"
```

## Cross-Zone Usage

When operating from a blue session with `cross-zone-development`:
- Resolve the blue operator's Windows `USERNAME` on blue and pass `--user <win_user>` to green `EXEC` calls so developers sharing a green test host stay isolated under `workspaces/<win_user>/`.
- Keep private keys inside green; return only sanitized node metadata (`name`, `ssh_target`, `ssh_port`, `hostname`, `npu_count`, `shared_nfs_mounts`) and bounded command output.
