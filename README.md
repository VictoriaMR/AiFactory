# AiFactory — 本机通用多模型推理网关服务

基于本机运行的多模型 AI CLI 推理网关（当前已内置纯净无状态 `agy` 引擎，可扩展接入任意 AI CLI），支持与外网 ERP（如 `D:\www\erp`）通过 **双方案（HTTP 主动拉取 / WebSocket 长连接）** 对接，并保留本机 HTTP 接口自由调用。

---

## 一、核心特性

1. **双方案 ERP 对接（通过 `erp.mode` 一键切换，均无需内网穿透）**
   - **方案 1：`http_pull`（本机主动拉取）**
     - 30s 定时发送带签名的 HTTP 心跳（上报版本、负载、在跑任务 ID、可用模型、剩余额度），响应体可顺带下发配置、控制指令与版本更新。
     - 自适应拉取任务（仅在 `free_slots > 0` 时拉取，空闲自动退避至 `pull_max_interval_seconds`）。
     - 执行完成后通过带签名的 HTTP POST 回调 `callback_url`（失败持久化到 SQLite 自动指数退避重试）。
   - **方案 2：`websocket`（出站长连接分发、心跳与回调）**
     - 本机携带 HMAC 签名头主动连接 ERP WebSocket 网关，支持断线指数退避重连 + 底层 ping/pong 保活。
     - 30s 定时发送 `heartbeat` 帧；毫秒级接收 `task_dispatch`、`config_push`、`update_cmd`、`query_status`、`query_quota`、`query_task`、`cancel_task`、`replay_callback`。
     - 任务完成后优先通过 WS 回传 `task_result` 并等待 `result_ack`；WS 离线时自动降级走 HTTP 回调重试兜底。
   - **纯本机模式：`local_only`**（不连接 ERP，仅提供本地 HTTP 推理网关）。

2. **纯净无状态 `agy` 推理引擎**
   - 每次调用均在独立空沙箱 `runtime/empty_workspace/` 中执行 `agy -p`。
   - 强制附加 `--disable-slash-commands` 与会话级 `--settings runtime/agy_stateless_settings.json`（`{"permissions":{"deny":["*"]}}`），物理屏蔽所有本地工具权限。
   - 原生支持 `--model`、`--effort`、`--json-schema`、`--output-format json`、`--print-timeout`，以及 `agy models` / `agy usage` 缓存解析。

3. **可扩展多模型 CLI 工厂**
   - 继承 `app.drivers.base.BaseCliDriver` 并使用 `@register_driver("your_cli")` 注册即可接入新 CLI（如 `claude`、`codex`、`gemini`、`ollama`）。

4. **三类日志 + 文件本地化 + 7 天自动清理**
   - `logs/access/access.log`：接收请求日志（按天轮转，7 天自动清理）
   - `logs/process/process.log`：任务处理、耗时、结果摘要、心跳日志（按天轮转，7 天自动清理）
   - `logs/error/error.log`：错误与异常堆栈（按大小轮转，永久保留）
   - `runtime/files/YYYY-MM-DD/<task_id>/`：任务附件本地化下载目录（7 天自动清理）

5. **版本自动更新与崩溃自动回滚**
   - 默认支持 `git` 策略（`git fetch` + `git reset --hard` + 语法预检 + `requirements.txt` 变更自动 `pip install`），同时保留 `zip` 策略。
   - 配合 `run_supervisor.py`（退出码 `42` 平滑重启 + 15 秒健康检查 + 启动失败自动回滚）。

---

## 二、快速启动

1. 复制本机配置模板：
   ```powershell
   Copy-Item config\local.example.json config\local.json
   ```
   按需编辑 `config/local.json`（设置 `client_id`、`secret_token`、`erp.mode`、`erp.base_url` 或 `erp.ws_url`）。

2. 启动守护服务：
   ```powershell
   .\start.bat
   ```

---

## 三、双向 HMAC-SHA256 鉴权规范（PHP ERP 示例）

所有业务 HTTP 请求与 WebSocket 握手均携带 4 个请求头：
- `X-Client-Id`：客户端 ID
- `X-Timestamp`：Unix 秒级时间戳（默认 300s 防重放窗口）
- `X-Nonce`：随机字符串（防重放）
- `X-Signature`：`HMAC-SHA256(secret_token, canonical_string)` 的小写十六进制字符串

签名原文格式（`\n` 拼接）：
```text
{METHOD}
{PATH_AND_QUERY}
{CLIENT_ID}
{TIMESTAMP}
{NONCE}
{SHA256_HEX(RAW_BODY)}
```

PHP 8.5 签名示例（供 `D:\www\erp` 对接）：
```php
function buildAiGatewayHeaders(string $clientId, string $secretToken, string $method, string $path, string $rawBody = ''): array
{
    $timestamp = (string)time();
    $nonce = bin2hex(random_bytes(16));
    $bodyHash = hash('sha256', $rawBody);
    $canonical = implode("\n", [strtoupper($method), $path, $clientId, $timestamp, $nonce, $bodyHash]);
    $signature = hash_hmac('sha256', $canonical, $secretToken);
    return [
        'X-Client-Id'  => $clientId,
        'X-Timestamp'  => $timestamp,
        'X-Nonce'      => $nonce,
        'X-Signature'  => $signature,
        'Content-Type' => 'application/json',
    ];
}
```

---

## 四、本机 HTTP 接口一览

| 接口 | 说明 |
| :--- | :--- |
| `GET /api/v1/health` | 健康检查、任务槽位与 ERP 传输通道状态（免签） |
| `POST /api/v1/tasks` | 提交异步推理任务（支持 `callback_url`） |
| `POST /api/v1/infer` | 同步推理接口（方便本机直接调用） |
| `GET /api/v1/tasks/{task_id}` | 查询任务状态与结果 |
| `POST /api/v1/tasks/{task_id}/cancel` | 取消排队中或运行中的任务 |
| `GET /api/v1/models?refresh=0` | 查询各 CLI 可用模型列表 |
| `GET /api/v1/quota?refresh=0` | 查询各 CLI 模型剩余额度 |
| `GET /api/v1/config` / `POST /api/v1/config` | 查询 / 热更新本机配置（修改 `erp.mode` 自动热切换传输通道） |
| `POST /api/v1/update` | 触发版本比对与自动更新 |
