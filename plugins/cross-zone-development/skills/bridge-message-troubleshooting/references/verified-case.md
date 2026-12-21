# 来源与已验证范围

## 本次会话实测案例：前置中文被忽略与下游跳板机超时（2026-12-19 ~ 2026-12-20）

- 会话：`3b3120b3-b185-4d97-a379-cc4b93fb8f84`（Bridge `0.9.1`，`exec.git-session.v1`）。
- **案例 A（前置中文导致消息被静默忽略）**：
  - 2026-12-19 19:18 蓝区发送 `ep32-build-ca5ba4f`（iteration 1，未设 `need_ack`），但在 `CROSS_ZONE` 之前附带了一段中文任务说明。
  - 等待超过 12 分钟（超出 `timeout_seconds=600`）仍未收到任何 `PROGRESS`、`REJECTED` 或 `TIMED_OUT`。
  - 19:31 蓝区改为**首行即 `CROSS_ZONE`、前后零说明文字**并设置 `"need_ack": true` 发送 `ep32-build-ca5ba4f-2`，数秒内收到绿区 `PROGRESS`，23 秒后收到 `RESULT`。后续所有构建、轮询与 `CANCEL` 消息均严格遵守首行 `CROSS_ZONE`，全部秒级响应。
- **案例 B（绿区 Bridge 在线但下游跳板机 SSH 超时）**：
  - 2026-12-20 00:25 蓝区发送只读探针 `ep32-jump-probe/1`，绿区 Bridge 在 47 秒内正常返回 `RESULT`（`status: "FAIL"`, `exit_code: 255`），`detail` 为 `Connection timed out during banner exchange / Connection to 203.0.113.10 port 22 timed out`。
  - 结论：Bridge 通信链路正常，故障位于绿区到跳板机的 SSH 网络/sshd 阶段，不应误判为 Bridge 故障或触发 outbox 清理。

## 请求重新投递后收到回执：2026-12-10

- 会话：`86d5bed9-315b-458c-a62c-ea3ca0b4ce55`。
- 原扫描任务：`pod94-shared-core-ratio108-scan/1`，事件 `blue-shared-ratio108-1dcd0cdd-1`。
- 用户提供的绿区最后日志为 `2026-12-10 00:03:24,840 INFO Task state: pod94-shared-core-mixed-canary / 1 = PASS`，并报告之后未出现新任务消息。
- 蓝区曾用前置说明加协议块发送扫描请求，后来发送了另一个只读诊断请求；工具发送输出还曾嵌套在带转义换行的 JSON 结果对象中。
  这些发送形式都未在本会话得到对应的接收确认。把工具 stdout 改为原样输出后，也未收到诊断回执。
- 用户要求显示原始扫描 EXEC 后，蓝区单独发送以 `CROSS_ZONE` 开始的完整 JSON 代码块，
  保持原 `event_id/task_id/iteration`、commit `1dcd0cdd488c92846b89aba91e883f64199157ab` 和参数不变。
  随后收到同一任务的 `PROGRESS`。

**已验证**：独立、完整的聊天协议消息重投后，原任务接收得到确认；此次没有执行 outbox 清理。

**未验证**：没有取得前几次请求的 Bridge 解析日志，不能断言前置说明、工具事件支持或 JSON 包装中的哪一项是唯一根因。
没有 403 回传证据，不能把此次故障记为 403；PROGRESS 也不能证明 108 项测试完成或通过。

可复用的处理方式是先查实际发送形式和原任务记录，再使用当前通道支持的协议形式；
故障重投保留原身份，用接收回执确认投递，避免把“本地输出成功”当成“绿区已收到”。

## 403 待发队列恢复记录

用户提供的 2026-12-07 恢复记录，原说明位于 `<project-dir>/docs/bridge-403-outbox-recovery.md`。本 skill 已包含必要方法和脚本，不依赖该项目目录存在。

## 通用脚本来源

- 仓库：`LingquLab/CrossZoneScript`，路径：`bridge/recover_outbox.py`。
- 原说明引用的[固定版本源码](https://github.com/LingquLab/CrossZoneScript/blob/d2851253bb8d689eb08304df20da7d75b36f1299/bridge/recover_outbox.py)。
- 本 skill 的 `scripts/recover_outbox.py` 从本地 `crosszone-session-ceab9981/bridge/recover_outbox.py` 原样复制；这是通用脚本，不是下面首次恢复用的专用脚本。
- 其他会话必须将脚本提交并推送到自己的 UUID 分支，再引用该分支可达的 commit 执行。

## 用户提供的真实恢复记录

- 会话：`ceab9981-e8ff-4a9d-8d06-d163717b5c6f`。
- 日期：2026-12-07。
- 恢复任务：`bridge-outbox-recovery/1`，退出码 0。
- 完整备份并清理 1 条未发送消息；清理时待发数为 0，备份校验通过。
- 短回执成功返回，随后另一条只读短摘要也成功返回。
- 被阻塞的消息：`pod-sentinel-hccl-evidence/1` 的 RESULT。
- 首次成功的专用脚本 commit：`6109d5e9abe9b28b6bfb25f64541d30b8dd74bf5`。
- 绿区备份：`outbox-recovery/queue-403-20261207-1-pending-b38fbe974fbf480aac32bd3216ceb992.json`。
- SHA-256：`37bbff6e3bc9514326072b3a677488f72c09a248be6bba385a34d84fef40a630`。
- 未启动 NPU 测试，未修改其他任务。

这次记录验证专用脚本及恢复方法。通用脚本另有本地 SQLite 回归验证，不能据此宣称已在其他绿区会话实际恢复。Sentinel 的 HCCL 问题仍需独立定位。
