# 跨区开发协作

[English](README.md)

在蓝区继续开发的同时，将检查交给受保护的绿区环境执行。插件通过 HAPI 连接两区，执行有明确范围的命令，并按跨区输出规则返回结果。适用于服务诊断、环境检查和候选代码验证。

## 开始使用

使用 `codex plugin add cross-zone-development@lingqulab` 安装，或在 Claude Code 中运行 `/plugin install cross-zone-development@lingqulab`。在 Antigravity（`hapi agy`）蓝区使用时，将 `plugins/cross-zone-development/skills/cross-zone-development` 复制到 `~/.gemini/config/skills/cross-zone-development`（或项目 `.agents/skills/cross-zone-development`）；在 pi 蓝区使用时，复制到 `~/.pi/agent/skills/cross-zone-development`（或项目 `.pi/skills/cross-zone-development`）。安装 `cross-zone-send` 可运行 `python -m pip install ./plugins/cross-zone-development`。Claude Code（`send.claude-command.v1`）和 pi（`send.pi-command.v1`）命令发送需要 Bridge 1.1.0 或更新版本，Antigravity（`send.agy-command.v1`）需要 Bridge 0.9.11 或更新版本。绿区准备 Windows、Python 3.11+、Git for Windows 和 CodeAgentCLI，将插件复制到批准的本地位置，并运行 `py -3 -m pip install ./plugins/cross-zone-development`（或 `py -3 -m pip install "httpx[http2]"`）安装 HTTP/2 客户端依赖。把 `config.windows.json` 复制为 `config.local.json`，配置 HAPI 访问密钥；不要公开或提交此文件。

从绿区授权的任务工作目录启动 Bridge：

```bash
<plugin-dir>/start-bridge.sh open <session-url>
```

Bridge 从会话网址提取 UUID，并优先连接该网址对应的 Hub 地址（仅传 UUID 时回退到配置中的 `hub_url`）。蓝区收到绿区 OPEN 后，在同一会话中派发已获授权的任务。不同会话各自启动一个 Bridge。

安装与日常使用见[中文用户指南](USER_GUIDE_CN.md)。配置、超时、日志、升级与恢复见[操作参考](OPERATIONS_CN.md)，消息格式见[协议参考](skills/cross-zone-development/references/protocol.md)。

## 蓝区通过命令发送

绿区升级到 0.9.7 并在原会话重新 open 后，会公布 `send.codex-command.v1`；升级到 0.9.11 或更新版本后，还会公布 `send.agy-command.v1`，支持 Antigravity（`hapi agy`）通过 `run_command`（按 `callId` 关联 `tool-call` 与 `tool-call-result`）发送命令，同时忽略未定稿的流式文本快照（`live`/`streamSnapshot`）。升级到 1.1.0 或更新版本后，还会公布 `send.claude-command.v1` 和 `send.pi-command.v1`：Claude Code 通过 `Bash` 工具发送，Bridge 按 `tool_use_id` 关联 assistant `tool_use` 与 user `tool_result` 并忽略 sidechain；pi 通过 `bash` 工具发送，Bridge 按 `callId` 关联 `tool-call` 与纯文本 `tool-call-result`。
蓝区在 Python 环境中运行 `python -m pip install ./plugins/cross-zone-development`，
确保 `cross-zone-send` 在 PATH 中。两端均为 0.9.7 或更新版本时，优先使用内联 heredoc
`cross-zone-send - <<'EOF'` 直接传入 JSON，单独一行写 `EOF`；每个请求使用独立的 heredoc，
标准输入模式只打印一行 `validated <SHA-256>`，绿区从命令读取请求并核对摘要。

禁止使用 `cross-zone-send - < 本地文件`（或 `cat 本地文件 | cross-zone-send -`）：
这种写法的命令里没有请求正文，输出也只有校验哈希，绿区 Bridge 看不到完整请求；
0.9.11 起 `cross-zone-send -` 也会直接拒绝本地文件重定向。如果需要使用本地文本文件或较长脚本，
改用 Git 模式（见[session 脚本参考](skills/cross-zone-development/references/session-scripts.md)，
先发布到 `CrossZoneScript` 会话分支，再用短小的内联 heredoc 发送 commit 引用）。

兼容旧版 Bridge 或显式使用文件路径模式时，Codex 可将请求 JSON 写入文件并直接执行
`cross-zone-send /tmp/request.json`（或同次调用先 `cat > /tmp/request.json <<'EOF'` 再执行相同路径的发送命令），
文件路径模式继续输出完整请求。同一次调用可以连续发送多个请求。请求保存在命令交互中，结果继续由绿区发回原会话。

Windows 蓝区通过 Git Bash 发送时，绿区 Bridge 使用 0.9.9 或更新版本，以识别
`C:/...` 文件路径、CRLF 输出和 Codex 的 `CommandExecution` 完成事件。
同时支持 HAPI 将完整 PowerShell argv 转成命令字符串后的格式。支持用单引号包裹的 Git Bash 调用，例如：

```powershell
& 'C:/Program Files/Git/bin/bash.exe' -c 'cross-zone-send C:/Code/request.json'
```

请求路径使用不含空格的简单路径；同次调用不追加无关命令。`validated` 只代表本地校验，
收到绿区 `RESULT` 后才能确认执行。升级后重新 open，不自动重放先前未收到结果的设备任务。

## 依赖与影响

Bridge 访问配置的 HAPI Hub，启用输出审查时还会访问配置的推理接口。命令在授权的绿区工作目录执行，可访问任务指定的服务。本地配置、执行记录和日志留在绿区。候选验证可创建隔离 checkout，其他文件影响取决于下发命令。中断后不会自动重跑命令，影响未知时需先做恢复检查。

需要运行本地 Bridge 进程，不附带 Hooks 或 MCP 服务。插件采用 MIT 许可证。

## 审查失败后的直接恢复

review/fallback 已终结为 NEEDS_HUMAN 时，蓝区发送新的 EXEC，显式设置
`ai_review: false` 并缩减输出。只读或已确认可重复的命令可重试一次；有副作用的
操作改用只读命令读取已保存证据，不重复原操作。仅改 flag 无法修复超限。
当前会话累计两次此类失败后，后续 EXEC 均使用 direct 模式，除非用户要求恢复审查。
不重复相同失败命令，不绕过有效的否定审查结论，也不重跑执行状态或副作用未知的操作。
输出上限按下方 64 KiB 策略执行，凭据和内容检查继续生效。

## 64 KiB 正式回传策略（0.7.2）

直接 EXEC stdout 上限为 65536 UTF-8 字节（64 KiB）；完整 RESULT JSON 上限
73728 字节（72 KiB），为协议元数据预留空间；summary 上限为 65664 字符，
包含 direct/fallback 模式标签。JSON 转义、多字节文本仍可能先触及整包上限，须缩减或
分段输出，不重复发送超限结果。诊断 detail 维持 4000 JSON 编码 UTF-8 字节。
凭据与内容检查、本地捕获和审查限制、HAPI 客户端行为保持原样。

绿区已收到 8 KiB、64 KiB 合成负载；256 KiB RESULT 投递返回 HTTP 403，
未确认具体原因。本正式版采用已观察到的 64 KiB 档位，结束无上限实验。
