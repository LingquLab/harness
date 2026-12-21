# 请求未接收：发送形式与入站检查

用于绿区日志停留在旧任务、新请求没有接收记录的情况。先检查实际发出的消息，
不要从蓝区“已发送”的自然语言判断投递成功，也不要先执行 outbox 清理。

## 核对实际发送内容

确认当前 OPEN 的能力、会话绑定，以及原任务的完整 JSON。`type`、`execution`、
固定 commit、entry、args 和预算必须是要执行的那个请求，不能误把后来发送的诊断称为测试已下发。
Git EXEC 应引用当前会话分支上已推送的固定 40 位 commit，不能使用移动分支头。

### 聊天协议消息

当前通道使用聊天消息时，**整条消息必须从第 1 行的 `CROSS_ZONE` 开始，前后不加任何中文或英文说明文字**，并立即结束当前 turn（不挂定时任务或继续工具调用）：

````text
CROSS_ZONE
```json
{
  "protocol": "cross-zone/v3",
  "type": "EXEC",
  "event_id": "example-readonly-event-1",
  "task_id": "example-readonly-task",
  "iteration": 1,
  "ai_review": false,
  "need_ack": true,
  "execution": {
    "interpreter": "python",
    "script": "import json; print(json.dumps({'status':'ALIVE','tests_started':False}))"
  },
  "execution_timeout_seconds": 15
}
```
````

JSON 必须先在本地通过 Python `json.dumps` / `json.loads` 校验，放在独立代码块里，不把整个消息包成字符串、引用或嵌套 JSON。
先前某次消息可疑时，重新投递应使用该消息本来的完整内容和 ID；上例仅是新只读探针的格式示例。
需要启动确认时设 `need_ack:true`；回传队列已阻塞的恢复任务应按 403 分支设为 `false`，避免增加待发消息。

### Codex 命令发送通道

仅在当前 OPEN 声明 `send.codex-command.v1` 时，按 `cross-zone-development` 的蓝区指南使用
`cross-zone-send`。该命令在蓝区校验并输出协议供 Bridge 消费，本身不是绿区接收回执。
文件形式与 stdin 形式按已声明版本选择，不仅凭本机装有命令就假设绿区支持。

如果执行工具由 JavaScript 编排，不要把完整命令结果对象再序列化为输出：

```javascript
const result = await tools.exec_command({cmd: "cross-zone-send /tmp/request.json"});
text(result.output);
```

这里把 stdout 原样传出；`text(result)` 会把协议藏进含转义换行的 JSON 字段。
还要确认该宿主暴露给 Bridge 的事件类型受支持；保留 stdout 并不能证明任意工具包装都能被识别。
支持新发送器的版本可能输出 `validated <sha256>`，这仍只表示本地校验。
同一次发送不要再把同一个请求复制到聊天里；改换载体属于显式故障重投，先核对既有记录并保持原身份和正文。

## 没有接收回执时

检查当前会话的 Bridge 入站日志、任务去重记录与执行收据，范围限定为原任务和时间窗口。
能执行只读 EXEC 时查询这些状态；入站已不可用时，不能依赖同一坏通道上的诊断来宣称检查已完成，
应让绿区限定读取本地 Bridge 日志及该任务回执。

- 收到 `REJECTED`（含 `FORMAT_ERROR`）：**明确表示绿区拒收且未执行**，严禁因“收到回复”或“觉得 JSON 正常”就误判为已接收；按 `error_code`/`reason`/`detail` 修正请求后再发。
- 确认未接收且解析或发送载体有问题（如带了前置中文、JSON 格式错误）：修正载体，保持原请求身份和内容重投一次（若确认已被完全忽略且无任何接收记录，可补 `need_ack: true` 验证入站）。
- 原请求是否执行不明：先查执行记录及相关进程。用户要求原样重投时保留原 ID，让去重生效。
- 已有 ACK/PROGRESS：转查执行阶段，不再重投。
- 原执行已结束但消息未回传：检查 messages 错误和 outbox，再决定是否进入 403 恢复。

只有证据表明需重新连接时，按跨区协议重新 OPEN 当前会话；不要默认清状态目录或删除去重记录。
