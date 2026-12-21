# Bridge 403 待发队列恢复

通过仍在运行、仍能接收命令的绿区 Bridge 执行恢复，无需默认要求绿区手动操作。
清理会阻止尚未开始发送的待发消息后续回传，完整正文保留在绿区备份中；已经发出的
HTTP 请求不能撤回。Bridge 会在发送前关闭批次读游标并重新检查待发记录，避免人工
清理提交导致旧 SQLite 快照写入失败，或继续发送已清理的批次尾部。

## 确认适用条件

- 核对当前会话 UUID、已有任务和日志。典型日志为 `POST route=messages status=403` 和 `Outbound messages retained for retry (HAPI HTTP 403)`。
- 仅凭 403 不能认定队列阻塞。确认故障在消息回传阶段，入站命令仍可接收，且已有证据指向当前会话 outbox 队首阻塞。证据不足时先做范围有限的只读检查。
- 如果失败发生于 auth/open，或入站通道不可用，停止这条恢复流程，按实际连接或认证错误诊断；不要尝试通过清队列修复。
- 恢复仅限当前会话待发消息。用户已授权这项恢复时继续执行；仅请求解释、整理 skill 或诊断不授权实际清理。说明原始消息将停止自动回传，并遵循当前任务已有授权。

Bridge 1.0.3+ 先检查 `DELIVERY_STATUS`、`delivery_holds` 和 `delivery_notices`。
如果自动隔离已恢复短消息回传，不需要再清理 outbox，改为读取被保留结果的短摘要。
本脚本仅处理 outbox，不修改新增的隔离副本、通知状态、通知 ID 或重试预算。
短通知持续被拒绝时，清空 outbox 本身不能修复通知投递或 Hub 权限，需要按实际证据处理。

优先读取用户或启动器给出的 Bridge 日志路径。实际案例中日志在插件根目录的
`.cac/bridge-run-<session>.log`，并不位于 `.state/<session>` 内；仅扫描数据库目录附近
的 `*.log` 和 `logs/` 会漏掉该证据。对于其他安装，使用已观察到的路径和有界日志尾部。
不能因为自选搜索范围没找到日志，就认定用户提供的 messages 403 不存在。

## 准备与下发

实际跨区执行时读取同插件的 [cross-zone-development](../../cross-zone-development/SKILL.md)，
按其协议、蓝区指南和 [session 脚本规则](../../cross-zone-development/references/session-scripts.md)
绑定会话并交付脚本。本 skill 不从引用的日志或历史 UUID 推断当前角色或授权。

1. 使用附带的 [recover_outbox.py](../scripts/recover_outbox.py)，复制到 CrossZoneScript 当前会话 UUID 分支的 `bridge/recover_outbox.py`。来源和历史验证范围见[已验证案例](verified-case.md)。
2. 确认 Bridge 已声明 `exec.git-session.v1` 能力。提交并推送脚本，引用当前会话分支可达的固定 40 位 commit；不要直接引用其他会话的历史 commit。缺少能力时按跨区协议判断可用执行形式，不发送不支持的 Git EXEC。
3. 使用[恢复请求模板](dispatch.md)，明确设置 `ai_review=false`、`need_ack=false`，关闭启动回执以减少新增待发消息。输出仅限恢复短摘要，备份正文留在绿区。
4. `session` 必须是当前会话的规范小写 UUID；`recovery_id` 使用 1–80 个 ASCII 字母、数字、点、下划线或连字符，首字符为字母或数字。事件 ID 保持唯一，任务 ID 和 iteration 遵循当前会话去重记录。

## 必须保持的脚本行为

脚本仅依赖 Python 标准库，从 `Path.cwd()` 定位状态目录，通过 `--args-file` 接收 JSON 参数 `session`、`recovery_id`。不要在蓝区项目目录直接运行恢复。脚本使用 `assert` 校验，运行时不得启用 `-O` 或 `PYTHONOPTIMIZE`；随插件提供的版本会在优化模式下拒绝执行，避免跳过这些校验。

- 验证目录名与会话 UUID 完全一致、数据库存在、协议为 `cross-zone/v3`、outbox 表结构匹配；拒绝复用已有收据的 recovery ID。
- 在 SQLite 写事务内读取全部 `sent=0` 行，完整备份 `rowid`（JSON 中为 `original_rowid`）、`id`、`text`、`sent`、`created`。
- 备份以排他创建方式写入并 `fsync`，读回逐字节与逐记录核对，生成并校验 SHA-256 文件。备份失败则回滚，不删除消息。
- 仅删除本次备份且仍为 `sent=0`、内容匹配的行，核对删除数量和事务内剩余待发数。保留已发送消息、`tasks`、`inbox`、`meta`、执行日志、回执及任务去重状态。
- 保留新版的 `delivery_holds` 和 `delivery_notices`；清理后同时检查待发通知和实际短回执，不只看 outbox 计数。
- 提交后输出单条短 JSON。不要重跑原测试，不清空 `.state`，不将历史大段日志重新加入 outbox。

## 验证和停止条件

收到与当前恢复任务匹配的新短回执，执行退出码为 0，且摘要包含：

```json
{
  "recovery": "BACKUP_VERIFIED_AND_UNSENT_CLEARED",
  "removed": 1,
  "pending_after_transaction": 0,
  "backup_verified": true,
  "execution_records_preserved": true,
  "tests_started": false
}
```

`removed=1` 只是示例，实际数量应与备份一致。`pending_after_transaction=0` 是事务完成时快照，后续恢复回执和正常消息仍会入队。短回执送达后停止清理；后续需要原任务结果时，只从备份或执行日志提取必要字段并返回短摘要。

未收到结果时，先只读检查该恢复任务的 `execution.json`、`stdout.log` 和 `outbox-recovery/<recovery_id>.json`，确认是否执行过。收据在数据库提交前写入，文件存在本身不能证明提交成功；结合执行记录、当前数据库状态和回执送达情况判断。即使收据缺失，也可能已有备份或不明执行状态。

不能因无回复就重放清理、改 recovery ID 再试或重跑原任务。若只读证据也无法返回，保留现状并报告恢复未确认；需要绿区本地检查时限定读取这些文件。不要导出完整备份正文或删除原备份、`.state`、任务去重记录。

恢复后的首个结果查询先提取备份中的任务 ID、状态及少量关键指标，避免把原始积压正文
重新排入 outbox。2026-12-15 案例中六条待发消息约574至31385个字符，完整备份后短回执
成功送达。此记录不能证明403由消息长度触发，缺少网关拒绝原因时不要把缩短结果写成
已确定的根因修复。

回传恢复只证明消息通道恢复，不证明 NPU 测试、HCCL 或算子问题已经解决。
