# OPEN 认证返回 HTTP 302

## 现象与原因

2026-12-12，Windows 上运行 `start-bridge.sh open` 时，Bridge 记录 `method=POST route=auth status=302`，随后以 `HAPI HTTP 302` 退出。Bridge 通过 Python `urllib` 向配置的 Hub 发送认证请求，并拒绝跟随重定向，因此当次认证和 `OPEN` 中断。

同一台 Windows 主机向 `http://sub.kurox.cn/api/auth` 发送空 JSON 得到 HTTP 400。Bridge 的实际请求带有 `accessToken`，日志只记录了 Hub 主机名和状态码。这次未取得原始 302 的 `Location` 或网关日志，返回重定向的组件和触发条件仍待确认。

## 排查和恢复

1. 在绿区启动 Bridge 的环境中核对实际配置文件的 `hub_url`，包括协议、域名、端口和路径前缀。运行 `./start-bridge.sh sessions` 使用同一套 Bridge 认证逻辑验证连接。使用自定义配置时，将同一个配置文件传给 `sessions`。
2. 若仍返回 302，按请求时间、Hub 主机和实际认证路径查询 Hub 或网关日志，确认返回 302 的组件和 `Location`。共享诊断信息时去掉认证凭据及重定向地址的查询参数。空 JSON 探测只能验证该探测请求的响应。
3. 若确认 Hub API 地址变更，将 `hub_url` 更新为核实过的正式 API 地址。若网关将 API 请求重定向到登录页，按网关日志修正 API 路由或访问策略。
4. 认证恢复后，用原会话 ID 重跑 `./start-bridge.sh open <session-id>`。收到同一会话发来的有效 `OPEN` 后确认连接恢复。

本次蓝区随后收到同一会话的 Bridge 0.9.0 `OPEN`，确认该次建连成功。期间是否调整过配置或网关策略没有记录。
