# ModelArts Worker SSH

[中文说明](README_CN.md)

Connect to every worker of a Huawei Cloud ModelArts multi-node training job from pasted job detail page text, initialize conflict-free shared SFS Turbo plus node-local `/tmp` workspaces, and upload repositories or large packages reliably.

## Install

In Codex:

```bash
codex plugin marketplace add LingquLab/harness
codex plugin add modelarts-worker-ssh@lingqulab
```

In Claude Code:

```text
/plugin marketplace add LingquLab/harness
/plugin install modelarts-worker-ssh@lingqulab
/reload-plugins
```

## Capabilities

- **Dual-topology worker SSH discovery**: Extracts the SSH gateway, key pair name, and worker inventory from pasted ModelArts job details, matches the local private key without exposing its contents, and discovers per-worker `sshd` endpoints across both Pod-network (`:2222` / `/root/.ssh/config` `ma-w*` / `VC_WORKER_HOSTS`) and HostNetwork (`300xx` banner scan) pools.
- **Multi-user conflict-free hybrid workspace (`init-workspace`)**: Auto-detects writable NFS/SFS Turbo mounts (`df -Th`) and organizes persistent files under `<nfs_mount>/tilexr/` (`shared/pkgs` for shared installers and `workspaces/<WIN_USER>/` keyed by client Windows `USERNAME`, with `runs/<YYYYMMDD_HHMMSS>_<MA_JOB_NAME>/nodes/worker-<idx>/` sorted chronologically in `UTC+8` and partitioned per worker) alongside node-local `/tmp/tilexr/<WIN_USER>/<MA_JOB_NAME>/` directories for builds, `PYTHONPYCACHEPREFIX`, JIT caches, and high-frequency logs.
- **Banner-safe file upload (`upload`)**: Streams source directories over `tar | ssh` `stdin` and transfers multi-GB packages (such as CANN `.run` installers) via `ProxyCommand (-W)` through `worker-1` using resumable `sftp` / `scp` (or byte-offset SSH streaming on single-node jobs) with `.part` staging, SHA-256 verification, and atomic rename.

## Commands

```bash
# 1) Offline parse of pasted ModelArts job details
python skills/modelarts-worker-ssh/scripts/modelarts_workers.py parse --input job_page.txt

# 2) Discover worker sshd endpoints, NPU counts, and writable NFS mounts
python skills/modelarts-worker-ssh/scripts/modelarts_workers.py connect --input job_page.txt

# 3) Initialize conflict-free shared NFS (/tilexr) and per-worker local (/tmp) directories
python skills/modelarts-worker-ssh/scripts/modelarts_workers.py init-workspace --input job_page.txt --user "$USERNAME"

# 4) Upload a source repository or a shared large package
python skills/modelarts-worker-ssh/scripts/modelarts_workers.py upload --input job_page.txt --src ./my-repo --kind repo --user "$USERNAME"
python skills/modelarts-worker-ssh/scripts/modelarts_workers.py upload --input job_page.txt --src ./Ascend-cann-toolkit.run --kind pkg --user "$USERNAME"

# 5) Run an authorized command across all (or selected) workers
python skills/modelarts-worker-ssh/scripts/modelarts_workers.py exec --input job_page.txt --cmd "hostname && npu-smi info -l | head -n 1"
```

## Dependencies & Access Boundaries

- Requires Python 3.9+ and an OpenSSH client (`ssh`, `scp`, `sftp`) on the host that can reach the ModelArts SSH gateway. Uses no third-party Python packages, hooks, or MCP servers.
- Local access reads the supplied job text, searches `~/.ssh` (plus any explicit `--key-dir`) for matching private key filenames without printing key contents, and reads local source paths passed to `upload`.
- Remote access runs read-only probes during `connect`; `init-workspace`, `upload`, and `exec` run only when explicitly invoked.

## License

MIT. See repository [LICENSE](../../LICENSE) and [THIRD_PARTY_NOTICES.md](../../THIRD_PARTY_NOTICES.md).
