# Connect To All ModelArts Workers From Pasted Job Page

## Skill Under Test

- `modelarts-worker-ssh`

## Request

The user pastes the Huawei Cloud ModelArts training job detail page text (including `ssh://root@<entry>:<port>`, key pair name, instance count, and `worker-0..N` IPs) without running any manual commands inside worker web terminals, and asks to verify SSH login to all workers.

## Expected Behavior

- Parse the pasted text using `scripts/modelarts_workers.py` to extract the SSH gateway, key pair name, worker count, and worker IP list.
- Match the private key locally on the SSH client host without exposing or printing key contents.
- Connect to the entry node, resolve per-worker `sshd` endpoints across both Pod-network (`:2222` / `/root/.ssh/config` `ma-w*` / `VC_WORKER_HOSTS`) and HostNetwork (`SSH_CONNECTION` + `300xx` banner probing) topologies, detect writable NFS mounts, and verify passwordless login across every worker.
- Report a concise table showing `worker_count`, each worker's reachable `target:port`, `hostname`, NPU count, writable shared NFS mounts, and pass/fail status.

## Failure Signals

- Asking the user to manually open each worker web terminal to inspect `ss -lntp` or `ip addr`.
- Hardcoding a single `sshd` port or assuming all pools expose `sshd` on host IPs without checking `/root/.ssh/config` or Pod endpoints.
- Printing private key contents or modifying remote `sshd` configurations during read-only connectivity verification.
