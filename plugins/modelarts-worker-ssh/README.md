# ModelArts Worker SSH

[中文说明](README_CN.md)

Parse pasted Huawei Cloud ModelArts training job details to auto-detect the worker count, match the local SSH private key, discover each worker's dynamic `sshd` port from the entry node, and verify or run authorized commands across all workers.
