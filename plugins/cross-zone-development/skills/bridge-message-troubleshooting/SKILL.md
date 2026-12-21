---
name: bridge-message-troubleshooting
description: 统一规范蓝区跨区发信避坑（首行CROSS_ZONE、本地JSON校验、发完即停不挂定时任务、严禁伪造绿区回执）并排查跨区 HAPI Bridge 请求未接收、没有启动或结果回执、协议消息发送形式错误、HTTP 302/403、outbox 回传阻塞及绿区下游跳板机超时；按发信、接收、执行、回传分段取证，确认阻塞并获得恢复授权后备份清理当前会话待发队列。不处理一般网站的 HTTP 错误。
---

# Bridge 发信规范与消息故障排查

先守住蓝区发信四条硬规则，再按“发信 → 接收 → 执行 → 下游目标机 → 回传”分段定位故障。“没有消息”不等于 403，也不能据此认定测试未执行。
本 skill 整合原 `bridge-403-recovery`、`bridge-message-troubleshooting` 与实测跨区避坑规范；403 备份恢复脚本保持不变。
实际跨区协议与角色绑定仍遵循已安装的 `cross-zone-development` skill。

## 蓝区发信四条硬规则（发前必检）

违反任一条都会导致静默丢消息、格式拒绝、错过唤醒或错误结论；详细反例与模板见[蓝区发信与联调避坑](references/blue-dispatch-pitfalls.md)：

1. **首行即 `CROSS_ZONE`，前后零说明文字**：聊天通道发送 `EXEC`/`TASK`/`CANCEL`/`ANSWER` 时，整条 assistant 消息**第 1 行必须是 `CROSS_ZONE`**，紧跟独立 ` ```json ` 代码块，前后不加任何中文说明或总结。带前置中文会被 Bridge 当成普通对话静默忽略（连 `REJECTED` 都不会回）。需要向用户说明进度时，等收到 `PROGRESS`/`ACK` 或 `RESULT` 后再在普通消息里汇报。
2. **严禁手拼 JSON，必须本地生成并校验**：含多行脚本的 EXEC 必须先在本地用 Python 构造 payload，通过 `ast.parse(script)` + `json.dumps(...)` + `json.loads(...)` 校验后再原样输出。避免在 PowerShell `python -c "..."` 里嵌套复杂引号转义；脚本内含 `\` 时一律用 raw string（`r'''...'''`），防止 Python 3.12 产生 `SyntaxWarning` 写到 stderr 导致直出模式（`ai_review=false`）拒收。
3. **发完协议消息立即结束当前 turn，严禁挂定时任务等回复**：绿区消息通过下一条用户消息注入并由系统自动唤醒。发出 `CROSS_ZONE` 后必须直接结束 turn（不再调用 `schedule`、shell `sleep` 或循环轮询）。需要“每 5s 监测空闲，空闲即跑”时，把轮询循环写在**绿区 EXEC 脚本内部**（附带上限超时），超时返回后再由蓝区发起下一轮 iteration。
4. **严禁伪造回执，且不得把 `REJECTED` 误判为“已接收”**：蓝区绝不能在回复中自行输出或复述绿区协议格式（`OPEN`、`ACK`、`PROGRESS`、`QUESTION`、`RESULT`、`REJECTED`）。只有当下一轮 `<USER_REQUEST>` 真正收到绿区发来、且 `task_id`、`iteration` 与当前会话完全匹配的 `ACK`、`PROGRESS` 或 `RESULT` 时，才可认定绿区已接收执行。**收到 `REJECTED`（含 JSON `FORMAT_ERROR`）明确表示绿区拒收且未执行**，严禁因为“绿区有回复”或“自认为 JSON 格式正常”就误以为任务已接收或正在运行。

> 长耗时任务（构建、空闲监测、多机压测）及排查投递问题时，建议显式设置 `"need_ack": true`，数秒内即可拿到 `PROGRESS`/`ACK` 确认绿区已接收（403 outbox 队列恢复任务除外，仍设 `need_ack: false`）。

## 先核对已有证据

记录当前会话 UUID、原请求的 `event_id`、`task_id`、`iteration`、固定 commit、最后一条绿区日志或事件及其时间。区分原测试请求与后来发送的诊断请求。核对是否已经输出完整协议请求，不能把“准备发送”或本地发送器退出 0 当成绿区已接收。

| 已有证据 | 优先检查 | 下一步 |
| --- | --- | --- |
| 收到 `REJECTED`（含 `FORMAT_ERROR` / 字段非法 / 冲突重复） | `error_code`、`reason`、`detail` 与原请求 JSON 字段 | **绿区已拒收且未执行**，严禁当成“已接收”；先按报错修正格式或状态后再发 |
| 蓝区刚发了协议，但前面带了中文或 JSON 未校验，绿区无任何反应 | 原消息是否首行即 `CROSS_ZONE`、JSON 合法性、当前 turn 是否已结束 | 读[请求投递排查](references/message-delivery.md)与[发信避坑](references/blue-dispatch-pitfalls.md)，修正形式后按去重规则重投 |
| 蓝区说已发送，但绿区日志只停在前一个任务 | 发送载体、协议原文、会话、Bridge 入站监听及游标 | 读[请求投递排查](references/message-delivery.md)，不要清 outbox |
| 有原任务的 ACK/PROGRESS，暂时没有 RESULT | 原任务执行回执、进程、检查点、执行和等待预算 | 只读查询同一任务或等待完成；不要重跑，不在蓝区挂定时轮询 |
| 绿区秒回 `RESULT` 但报错 `Connection timed out during banner exchange` / SSH `rc=255` | 绿区到跳板机或计算节点的网络、sshd 状态、隧道连通性 | 属于**下游跳板机/网络故障**，Bridge 本身正常；勿重连 OPEN 或清 outbox |
| 已有执行结束记录，回传日志出现 `status=403` 或 `HAPI HTTP 403` | 是否发生于 messages 回传，是否仍能接收新请求，当前会话 outbox 是否阻塞 | 条件确认后读[403 待发队列恢复](references/outbox-recovery.md) |
| auth/open 或入站连接失败 | 对应连接错误、当前会话及 Bridge 状态 | 修复连接或按协议重新 OPEN；清 outbox 不能修复入站 |
| `open` 在 `POST route=auth` 收到 HTTP 302 | 实际 `hub_url`、认证请求的 `Location` 和 Hub 网关日志 | 按[认证重定向](references/auth-redirect.md)排查，收到同一会话的 `OPEN` 后确认恢复 |
| 只有沉默，没有可读执行或投递证据 | 现有日志、回执或一条有界只读诊断 | 说明尚未定位，不推断 403、空闲等待或运行成功 |

ACK/PROGRESS 取决于原请求的 `need_ack` 和 Bridge 版本；默认不发送启动回执。
因此缺少 ACK 本身不是故障证据。读到 PROGRESS 只证明请求被接收并进入处理，不能证明 NPU 已启动或测试通过。

## 按故障所在阶段处理

- **发信形式有误或请求未接收**：先按四条硬规则和[请求投递排查](references/message-delivery.md)检查原文。已有请求状态不明时先查回执；需要重投同一个请求时，保持完整正文及 `event_id`/`task_id`/`iteration` 不变，利用去重机制。不改 ID 绕过去重，不重放已完成或仍在运行的测试（若已确认原消息因格式被完全忽略且超过总超时无任何记录，可新建带 `need_ack: true` 的幂等任务）。
- **已接收但执行未结束**：查询原任务。检查点区分等待空闲、构建、执行、清理和完成；未获原执行状态前不以恢复名义启动第二份工作。用户要求中止时，直接发首行 `CROSS_ZONE` 的 `CANCEL` 包，等收到 `status: "CANCELLED"` 后再发起新任务。
- **绿区 Bridge 正常但下游跳板机/集群异常**：依据 `RESULT` 的 `detail` 区分 SSH 断连、容器缺失、工具链链接错误或代码 CLI 变更，直接针对绿区执行脚本排障，不动 Bridge。
- **执行结束但回传阻塞**：只有确认 messages 回传 403、入站可用且当前会话 outbox 阻塞，才进入备份清理分支。诊断或修改 skill 不授权实际清队列。

## 验证后停止

请求重新投递后，收到同一 `task_id/iteration` 的真实绿区 ACK、PROGRESS 或 RESULT，才报告绿区接收已确认。
修复回传后，收到对应的新短回执才报告回传恢复；不能据此报告测试通过。
无回执时保留未知状态，继续只读取证或限定绿区本地检查范围，不连续换 ID 发送恢复操作。

向用户说明观察到的事实、采取的动作和尚未确认的部分。具体解析机制没有日志证据时，不要把一次成功重投写成已证实的唯一根因。

真实记录与证据边界见[已验证案例](references/verified-case.md)。
