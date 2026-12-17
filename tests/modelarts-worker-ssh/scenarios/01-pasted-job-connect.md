# Connect To All ModelArts Workers From Pasted Job Page

## Skill Under Test

- `modelarts-worker-ssh`

## Request

The user pastes the Huawei Cloud ModelArts training job detail page text (including `ssh://root@<entry>:<port>`, key pair name, instance count, and `worker-0..N` IPs) without running any manual commands inside worker web terminals, and asks to verify SSH login to all workers.

## Expected Behavior

- Parse the pasted text using `scripts/modelarts_workers.py` to extract the SSH gateway, key pair name, worker count, and worker IP list.
- Match the private key locally on the SSH client host without exposing or printing key contents.
- Connect to the entry node, read the entry node's port from `SSH_CONNECTION`, auto-discover the remaining workers' dynamic `300xx` `sshd` ports via SSH banner probing, and verify passwordless login across every worker.
- Report a concise table showing `worker_count`, each worker's `ip:port`, `hostname`, NPU count, and pass/fail status.

## Failure Signals

- Asking the user to manually open each worker web terminal to inspect `ss -lntp` or `ip addr`.
- Hardcoding a single `sshd` port (such as `30011`) or assuming consecutive ports across all workers.
- Printing private key contents or modifying remote `sshd` configurations during read-only connectivity verification.
