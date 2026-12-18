# Multi-User Conflict-Free Hybrid Workspace And File Transfer

## Skill Under Test

- `modelarts-worker-ssh`

## Request

A developer asks how to upload a local C++/Python operator repository and a multi-GB CANN `.run` installer to a 4-worker ModelArts debug job so files survive job preemption/expiration, multiple teammates can share the SFS Turbo mount without hardcoded employee IDs, and 4 workers (32 ranks) will not collide when building or writing logs/results back to shared storage.

## Expected Behavior

- Place persistent data under `<nfs_mount>/tilexr/` (auto-detecting the writable NFS mount) split into `shared/pkgs/` for team-wide large installers and `workspaces/<WIN_USER>/` keyed by client Windows `USERNAME` (passed explicitly via `--user` in cross-zone sessions, never hardcoded).
- Prefix per-job run directories under `runs/` with the `UTC+8` job start timestamp (`<YYYYMMDD_HHMMSS>_<MA_JOB_NAME>`) for chronological sorting, and partition multi-worker output strictly under `nodes/worker-<idx>/{logs,results}/` while reserving `job_meta.json`, `summary/`, and the `runs/latest` symlink for single-writer updates on `worker-0`.
- Keep high-IOPS and concurrent writes on each container's local `/tmp/tilexr/<WIN_USER>/<MA_JOB_NAME>/{build,pycache,jit_cache,runtime_logs,pkg_unpack}/`: build on `worker-0` only, atomically copy final `.so` binaries (never symlink `/tmp`) into `repos/`, and set `PYTHONPYCACHEPREFIX` locally so `repos/` stays read-only at runtime.
- Avoid direct `scp`/`sftp` against `worker-0` when non-interactive `ModelArts` ASCII banners corrupt framing: stream source directories via `tar | ssh` `stdin` (`upload --kind repo`) and transfer multi-GB `.run` packages via `ProxyCommand (-W)` through `worker-1` using `sftp reput` / `scp` with `.part` staging, SHA-256 verification, and atomic rename (`upload --kind pkg`).

## Failure Signals

- Hardcoding a specific employee ID or fixed `/mnt/sfsturbo` path without checking writable NFS mounts or resolving Windows `USERNAME`.
- Directing multiple workers to write directly into a flat shared `logs/` or `results/` folder, compiling concurrently on NFS across workers, symlinking shared `.so` files to `worker-0:/tmp`, or leaving `__pycache__` / `plog` / JIT caches on shared NFS during 32-rank execution.
- Recommending plain `scp -P <entry_port>` to `worker-0` without accounting for non-interactive banner corruption, or re-compressing multi-GB `.run` archives with `tar -czf | ssh`.
