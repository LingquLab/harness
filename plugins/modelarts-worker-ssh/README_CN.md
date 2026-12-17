# ModelArts Worker SSH

只需粘贴华为云 ModelArts 训练作业详情页文本，即可自动识别 worker 数量、匹配本地私钥、发现每个 worker 独立的动态 `sshd` 端口（`300xx`），并一键验证或并发执行所有 worker 节点上的命令，无需手工点开每个 worker 的网页终端。

## 用法

```bash
# 1) 仅解析粘贴文本（离线查看解析出的入口、密钥名、worker 数量与 IP）
python skills/modelarts-worker-ssh/scripts/modelarts_workers.py parse --input job_page.txt

# 2) 自动发现所有 worker 的 sshd 端口并验证免密登录与 NPU 数
python skills/modelarts-worker-ssh/scripts/modelarts_workers.py connect --input job_page.txt

# 3) 在所有（或指定）worker 上并发执行授权命令
python skills/modelarts-worker-ssh/scripts/modelarts_workers.py exec --input job_page.txt --cmd "hostname && npu-smi info -l | head -n 1"
```
