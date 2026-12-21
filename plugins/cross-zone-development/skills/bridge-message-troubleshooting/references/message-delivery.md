# 请求未接收：发送形式与入站检查

用于绿区日志停留在旧任务、新请求没有接收记录的情况。先检查实际发出的消息，
不要从蓝区“已发送”的自然语言判断投递成功，也不要先执行 outbox 清理。

## 核对实际发送内容

确认当前 OPEN 的能力、会话绑定，以及原任务的完整 JSON。`type`、`execution`、
固定 commit、entry、args 和预算必须是要执行的那个请求，不能误把后来发送的诊断称为测试已下发。
Git EXEC 应引用当前会话分支上已推送的固定 40 位 commit，不能使用移动分支头。

### 聊天协议消息

当前通道使用聊天消息时，单独发送下面这种完整消息：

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

消息从 `CROSS_ZONE` 开始，JSON 放在独立代码块里，不把整个消息包成字符串、引用或嵌套 JSON。
这种形式仅用于协议允许的聊天载体或已核对的故障重投；正常发送优先按主技能的能力规则选择命令载体。
先前某次消息可疑时，重新投递应使用该消息本来的完整内容和 ID；上例仅是新只读探针的格式示例。
需要启动确认时可设 `need_ack:true`；回传队列已阻塞的恢复任务应按403分支设为 false，避免增加待发消息。

### 命令发送通道

检查当前 OPEN 是否声明蓝区对应的能力：Codex 使用 `send.codex-command.v1`，
Antigravity 使用 `send.agy-command.v1`。按同插件的
[蓝区指南](../../cross-zone-development/references/blue-zone.md)使用 `cross-zone-send`；
Antigravity 通过 `run_command` 发送。该命令只在蓝区校验并供 Bridge 消费，不是绿区接收回执。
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

用户明确报告命令通道的消息不可见，且没有对应接收证据时，可改用上面的独立聊天协议消息
重投原请求。先说明这是更换载体的故障重投，消息从 `CROSS_ZONE` 开始，保留原正文和身份。
不要一边反复调用只返回摘要的发送器，一边宣称绿区已收到。若新请求需要修改脚本或参数，
先检查旧请求的任务状态和恢复收据，再按协议创建后续请求，避免对已有副作用重复执行。

Bridge 会对已接受的同一请求去重。原样重投有助于避免重复执行，但不会让已经完成的任务
再次执行，也不能解除旧 RESULT 的 outbox 队首阻塞。用户提供的日志若持续显示
`POST route=messages status=403`，应继续检查回传队列，而不是仅靠重发原任务恢复回传。

## 没有接收回执时

检查当前会话的 Bridge 入站日志、任务去重记录与执行收据，范围限定为原任务和时间窗口。
能执行只读 EXEC 时查询这些状态；入站已不可用时，不能依赖同一坏通道上的诊断来宣称检查已完成，
应让绿区限定读取本地 Bridge 日志及该任务回执。

- 确认未接收且解析或发送载体有问题：修正载体，保持原请求身份和内容重投一次。
- 原请求是否执行不明：先查执行记录及相关进程。用户要求原样重投时保留原 ID，让去重生效。
- 已有 ACK/PROGRESS：转查执行阶段，不再重投。
- 原执行已结束但消息未回传：检查 messages 错误和 outbox，再决定是否进入403恢复。

只有证据表明需重新连接时，按跨区协议重新 OPEN 当前会话；不要默认清状态目录或删除去重记录。
