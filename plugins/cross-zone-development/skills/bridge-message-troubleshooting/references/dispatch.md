# 恢复 EXEC 模板

先替换占位值。commit 必须来自当前会话 UUID 分支且已推送，不能使用历史案例 commit 代替。
按同插件的[蓝区发送指南](../../cross-zone-development/references/blue-zone.md)选择载体：
当前 OPEN 声明命令发送能力时，优先把下面 JSON 对象放入 `cross-zone-send - <<'EOF'`
内联 heredoc；不要把保存文件重定向给 stdin。同一次发送不再重复粘贴聊天消息。
以下 `CROSS_ZONE` 加 JSON 代码块仅用于协议允许的聊天载体；使用它时消息从该标记开始。

````text
CROSS_ZONE
```json
{
  "protocol": "cross-zone/v3",
  "type": "EXEC",
  "event_id": "blue-outbox-recovery-UNIQUE_ID",
  "task_id": "bridge-outbox-recovery",
  "iteration": 1,
  "execution": {
    "git": "session",
    "commit": "CURRENT_SESSION_PUSHED_40_HEX_COMMIT",
    "entry": "bridge/recover_outbox.py",
    "args": {
      "session": "CURRENT_SESSION_UUID",
      "recovery_id": "queue-403-YYYYMMDD-UNIQUE_ID"
    }
  },
  "execution_timeout_seconds": 60,
  "ai_review": false,
  "need_ack": false
}
```
````

实际 `event_id`、`task_id`、`recovery_id` 使用 ASCII 字母、数字、点、下划线或连字符。检查现有任务身份后选择 iteration；不能覆盖已有恢复任务或在状态未知时重复清理。
