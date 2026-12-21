# 蓝区发信与绿区联调避坑清单

总结跨区联调中最容易反复踩中的 4 类蓝区发信坑，以及绿区直出模式和跳板机编排的实测避坑项。

## 1. 蓝区发信四大高频坑

### 坑 1：先发中文说明，再在同一条消息里发 `CROSS_ZONE`
- **现象**：蓝区发完消息后石沉大海，绿区既无 `ACK`/`PROGRESS`，也无 `REJECTED`/`FORMAT_ERROR`，甚至超过 `timeout_seconds` 后仍无 `TIMED_OUT`。
- **原因**：`cross-zone/v3` 聊天通道要求命令消息以单独一行 `CROSS_ZONE` 开头；前面带自然语言说明时，Bridge 会将整条消息当成普通对话忽略。
- **硬规则**：
  - 发送 `EXEC`、`TASK`、`CANCEL`、`ANSWER` 时，**整条消息第 1 行必须是 `CROSS_ZONE`**，紧跟 ` ```json ` 代码块，**前后不写任何中文说明**。
  - 若需要向用户汇报进度，等绿区回传 `PROGRESS`/`ACK` 或 `RESULT` 后，在下一条普通回复中说明。
  - 长耗时任务或怀疑通道静默时，显式加 `"need_ack": true`，几秒内即可看到 `PROGRESS` 确认绿区已接单（403 outbox 队列恢复任务除外，必须保持 `need_ack: false`）。

### 坑 2：手拼 JSON 或转义损坏导致格式错误 / 隐性 stderr 拒收
- **现象**：Bridge 返回 `FORMAT_ERROR`，或在 Windows PowerShell 中用 `python -c "..."` 拼接内嵌引号时破坏脚本语法；或脚本本身 `exit 0` 但因 Python 3.12 `SyntaxWarning`（如未转义 `\$`）向 stderr 输出警告，被直出模式（`ai_review=false`）拒收。
- **硬规则**：
  - **禁止手拼含脚本的协议 JSON**。必须把生成逻辑写进本地临时 `.py` 文件（例如 scratch 目录），运行本地 Python 完成三步校验：
    1. `ast.parse(script)` 验证绿区 Python 语法无误；
    2. `s = json.dumps(payload, ensure_ascii=False); json.loads(s)` 验证 JSON 严格合法；
    3. 读出校验后的文件原样贴入 ` ```json ` 代码块，不手动改写转义符。
  - 绿区脚本内含反斜杠（正则、Windows 路径、Bash `\$`）一律使用 raw string（`r'''...'''` / `r"""..."""`）。
  - 协议字段严格遵守 v3 约束：禁止带 legacy `target`；`EXEC` 禁止带 `goal`；`CANCEL` 仅含 `protocol`/`type`/`event_id`/`task_id`/`iteration`（非 TASK 不带 `revision`）。

### 坑 3：在蓝区挂定时任务 / `schedule` / 循环轮询等待绿区回执
- **现象**：发出 `CROSS_ZONE` 后，蓝区调用 `schedule` 定时器、shell `sleep` 或循环检查，导致迟迟收不到绿区消息，或者在错误时机触发重复派发。
- **原因**：HAPI 跨区回执以**下一条用户消息**的形式注入会话。蓝区不结束当前 turn，Bridge 无法消费该条协议消息，系统也不会在绿区回复到达时唤醒蓝区。
- **硬规则**：
  - 发出 `CROSS_ZONE` 协议块后，**立刻结束当前 turn，不调用任何后续工具**。
  - 严禁在蓝区使用 `schedule` 或 `sleep` 轮询绿区状态。
  - 需要“每 5s 监测集群空闲，空闲即跑”时，把 5s 轮询循环放在**绿区 EXEC 脚本内部**，设置明确的最大等待时长（如 `max_wait=2700` 秒，留足任务执行余量）；超时后绿区正常 `exit 0` 返回 `POLL_TIMEOUT`，蓝区收到 `RESULT` 后再发下一个 iteration 无缝续轮询。

### 坑 4：幻觉伪造绿区回执，或把 `REJECTED`（JSON 拒绝）误判为“已接收”
- **现象**：
  - 蓝区在自己的回复文本中写出类似绿区的 `CROSS_ZONE` JSON（如 `OPEN`、`PROGRESS`、`RESULT`），随后误以为绿区已经返回并继续编造后续步骤或测试结果；
  - 或者绿区实际返回了 `type: "REJECTED"`（例如 `error_code: "FORMAT_ERROR"`、非法/重复字段、状态冲突），但蓝区只看到“绿区有回复”或主观觉得自己发出的 JSON 格式正常，就产生“绿区已收到并开始跑”的幻觉。
- **硬规则**：
  - 蓝区**绝不允许**生成、回显、模拟或示例化带真实任务 ID 的绿区协议消息。
  - **收到 `REJECTED` = 绿区未接收、未执行**（Bridge 会把拒绝写入 outbox，绝不会执行该无效请求）。必须逐字核对 `error_code`、`reason` 和 `detail`，修正 JSON 格式/字段/iteration 冲突后再重新下发。
  - 判定绿区已接收执行的**唯一依据**，是下一轮 `<USER_REQUEST>` 中真实收到的 `ACK`、`PROGRESS` 或非拒绝的 `RESULT`，且 `task_id`、`iteration` 与当前会话完全一致。

---

## 2. 绿区直出模式与跳板机编排避坑（实测）

1. **直出模式（`ai_review=false`）输出卫生**：
   - stdout 必须为合法 UTF-8、不超过 65536 字节、不含 `\r` 及除 `\n`/`\t` 外的控制字符；
   - `exit 0` 时 **stderr 必须完全为空**；统一用 `re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', s.replace('\r\n', '\n').replace('\r', '\n'))` 清洗 stdout，仅在非零退出时输出截断后的 stderr 诊断。
2. **跳板机与计算节点挂载隔离**：
   - 共享 NFS（如 `/share/...`）通常只挂载在计算节点，不挂载在跳板机。向 NFS 落盘脚本必须先经跳板机转发到计算节点（`ssh -T root@<node0> 'cat > /share/.../run.sh'`），不能在跳板机本地直接 `cat > /share/...`。
3. **多层 SSH `bash -s` 防吞 stdin**：
   - 通过 `ssh ... 'bash -s'` 向跳板机喂多行编排脚本时，脚本内部所有嵌套 `ssh` 必须加 `-n`（或 `</dev/null`），容器内执行的命令先落盘为 `.sh` 文件再并发 `docker exec`，避免子进程抢占 `bash -s` 的标准输入。
4. **区分 Bridge 故障与下游跳板机故障**：
   - 若绿区秒回 `RESULT` 且 `detail` 报 `Connection timed out during banner exchange` / `rc=255`，说明 **Bridge 通信链路完全正常**，问题出在绿区主机到跳板机的网络、隧道或目标机 `sshd`。此时只需排查跳板机连通性，切勿误判为 Bridge 断连或清理 outbox。
5. **切换目标提交前先核对工具链与宿主参数**：
   - CANN 9.2.1 交叉链接器（`aarch64-target-linux-gnu-g++`）链接 `libhccl.so` 时需显式带上 `-lhcomm -lc_sec -Wl,-rpath-link,"$lib" -Wl,--allow-shlib-undefined`。
   - 同一分支的新提交可能调整宿主 CLI 参数或计时方式（如移除旧选项、默认 ACL Event 计时 vs `msprof` 硬件计时），派发编译/压测前先在蓝区用 `git show <commit>:...` 核实真实参数与逻辑。
