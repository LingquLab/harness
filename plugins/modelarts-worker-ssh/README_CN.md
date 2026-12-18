# ModelArts Worker SSH

[English](README.md)

只需粘贴华为云 ModelArts 训练作业详情页文本，即可自动识别 worker 数量、匹配本地私钥、发现每个 worker 的 `sshd` 连接地址，并支持初始化多人零冲突的 SFS Turbo + 本地 `/tmp` 混合工作区以及可靠上传源码仓与大文件安装包。

## 安装

在 Codex 中：

```bash
codex plugin marketplace add LingquLab/harness
codex plugin add modelarts-worker-ssh@lingqulab
```

在 Claude Code 中：

```text
/plugin marketplace add LingquLab/harness
/plugin install modelarts-worker-ssh@lingqulab
/reload-plugins
```

## 功能说明

- **双网络拓扑 Worker SSH 自动发现**：从粘贴文本提取入口网关、密钥对名称与节点列表，在本地安全匹配私钥（不读取或输出私钥内容），同时兼容 **Pod 网络池**（容器 `eth0` / K8s 服务域名 + `:2222` / `/root/.ssh/config` `ma-w*` 别名）与 **HostNetwork 池**（宿主机 IP + `300xx` 并发 Banner 探测），并自动识别可写的 NFS/SFS Turbo 挂载点。
- **多人零冲突混合目录初始化（`init-workspace`）**：以 `<nfs_mount>/tilexr/` 为共享盘根目录（可通过 `--namespace` 调整），划分 `shared/pkgs/` 公共大包层与 `workspaces/<WIN_USER>/` 个人持久化层（默认取客户端 Windows `USERNAME`，无硬编码工号）；`runs/<YYYYMMDD_HHMMSS>_<MA_JOB_NAME>/` 前置东八区启动时间戳保证按时间排序，并在内部按 `nodes/worker-<idx>/` 严格分区写入，配合各节点本地 `/tmp/tilexr/<WIN_USER>/<MA_JOB_NAME>/` 存放编译 `build/`、`PYTHONPYCACHEPREFIX`、JIT 缓存与运行期高频日志，消除跨机 NFS 写冲突。
- **抗 Banner 污染自适应上传（`upload`）**：规避 `worker-0` 非交互 shell 输出 `ModelArts` 字符画导致直连 `scp`/`sftp` 报 `Received message too long` 的问题——源码目录自动走 `tar | ssh` `stdin` 流式管道并刷新对端 NFS 目录缓存；数 GB 的 CANN `.run` 等大文件自动经入口 `ProxyCommand (-W)` 跳板至 `worker-1` 执行 `sftp reput`（支持断点续传）或 `scp`（单节点作业自动回退字节偏移流式续传），统一采用 `.part` 临时文件 + SHA-256 校验 + 原子重命名落盘。

## 命令用法

```bash
# 1) 离线解析粘贴的作业详情页文本
python skills/modelarts-worker-ssh/scripts/modelarts_workers.py parse --input job_page.txt

# 2) 自动发现所有 worker 的 sshd 地址、NPU 数量与可写 NFS 共享盘
python skills/modelarts-worker-ssh/scripts/modelarts_workers.py connect --input job_page.txt

# 3) 初始化零冲突的共享盘 (/tilexr) 与各节点本地 (/tmp) 混合目录
python skills/modelarts-worker-ssh/scripts/modelarts_workers.py init-workspace --input job_page.txt --user "$USERNAME"

# 4) 上传源码目录或公共大安装包
python skills/modelarts-worker-ssh/scripts/modelarts_workers.py upload --input job_page.txt --src ./my-repo --kind repo --user "$USERNAME"
python skills/modelarts-worker-ssh/scripts/modelarts_workers.py upload --input job_page.txt --src ./Ascend-cann-toolkit.run --kind pkg --user "$USERNAME"

# 5) 在所有（或指定）worker 上并发执行授权命令
python skills/modelarts-worker-ssh/scripts/modelarts_workers.py exec --input job_page.txt --cmd "hostname && npu-smi info -l | head -n 1"
```

## 依赖与访问边界

- 依赖 Python 3.9+ 与系统 OpenSSH 客户端（`ssh`、`scp`、`sftp`），无第三方 Python 依赖，不使用 Hooks 或 MCP 服务。
- 本地仅读取输入的作业文本、在 `~/.ssh`（及显式 `--key-dir`）按文件名匹配私钥（绝不输出私钥内容），并在 `upload` 时读取指定的本地源路径。
- 远端 `connect` 仅执行只读探测；`init-workspace`、`upload` 与 `exec` 仅在显式调用时执行。

## 许可证

MIT，详见仓库 [LICENSE](../../LICENSE) 与 [THIRD_PARTY_NOTICES.md](../../THIRD_PARTY_NOTICES.md)。
