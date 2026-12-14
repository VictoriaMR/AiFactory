# AiFactory — 通用多模型 CLI 推理 API 网关

轻量、整洁的本机多模型推理 API 服务：将本机支持的 AI CLI（当前内置纯净无状态 `agy` 与 `codex`）封装为统一 HTTP API，**默认同步返回处理结果**，支持传参 `sync: false` 切换异步执行并回调 ERP。

---

## 一、核心能力

1. **统一推理入口 `POST /api/v1/execute`**
   - **`sync: true`（默认）**：同步等待 CLI 推理完成并直接返回结果；
   - **`sync: false`**：立即返回 `task_id`（`status: pending`），后台 Worker 消费完成后自动签名 POST 回调 `callback_url`，并可通过 `GET /api/v1/tasks/{task_id}` 查询状态。
2. **纯净无状态 `agy` 引擎 + 多 CLI 工厂**
   - `agy -p` 固定在空沙箱 `runtime/empty_workspace/` 执行，强制附加 `--disable-slash-commands` 和会话级 `--settings`（`{"permissions":{"deny":["*"]}}`）物理禁用工具权限。
   - 继承 `app.drivers.base.BaseCliDriver` 并使用 `@register_driver("name")` 即可扩展新 CLI。
3. **文件本地化（Base64 / URL）与 7 天清理**
   - `files` 支持 Base64（与 ERP `GeminiImage` 一致）及 URL 远程下载，落盘 `runtime/files/YYYY-MM-DD/<task_id>/`，7 天自动清理。
4. **安全鉴权 & 三类日志 & 自动更新**
   - 所有业务接口采用双向 HMAC-SHA256 签名防重放校验。
   - 三类 JSONL 日志：`logs/access/` 与 `logs/process/` 保留 7 天自动清理，`logs/error/` 永久保留。
   - 支持启动握手与 30s 定时向 `erp.base_url`（`/api/AiClient/init`、`/api/AiClient/heartbeat`）上报状态、待处理任务与额度，以及基于 Git 的远程/自动更新与崩溃自动回滚（`run_supervisor.py`）。

---

## 二、2 文件极简部署与开机自更新

新机器（已装 Python 3.9+ 和 Git）**只需复制 2 个文件**到任意空目录：
1. `start.bat`（Windows）或 `start.sh`（Linux）
2. 复制 `config.example.json` 改名为 `config.json`（填入 `repo_url`、`client_id`、`secret_token`、`erp.base_url`）

直接双击 **`start.bat`**（或执行 `./start.sh`）即全自动完成：
- **首次运行**：自动 `git clone` 仓库到 `repo/` → 自动建 `.venv` 并装依赖 → 自动探测 `agy`/`codex` 同步 `config/local.json` → 启动服务；
- **每次重启开机再点 `start.bat`**：自动 `git fetch` + `reset --hard` 拉取最新代码 → 仅当 `requirements.txt` 变化时才增量装依赖 → 秒级启动服务（断网时自动降级用本地代码启动）。

---

## 三、HTTP API 一览

| 接口 | 说明 |
| :--- | :--- |
| `GET /api/v1/health` | 健康检查与并发槽位状态（免签） |
| `POST /api/v1/execute` | **统一推理接口**（`sync=true` 默认同步返回；`sync=false` 异步入队并回调 `callback_url`） |
| `GET /api/v1/tasks?status=pending,running` | 查询当前待处理/执行中异步任务列表与并发指标 |
| `GET /api/v1/tasks/{task_id}` | 查询单个异步任务状态与结果 |
| `POST /api/v1/tasks/{task_id}/cancel` | 取消异步任务 |
| `GET /api/v1/models?refresh=0` | 查询本机全部 CLI 合并模型与统一额度信息（`/api/v1/quota` 为同结构别名） |
| `GET /api/v1/config` / `POST /api/v1/config` | 查询 / 热更新配置 |
| `POST /api/v1/update` | 触发 Git 版本更新与平滑重启 |

---

## 四、双向 HMAC-SHA256 签名规范（PHP 示例）

请求头携带 `X-Client-Id`、`X-Timestamp`、`X-Nonce`、`X-Signature`，签名原文按 `\n` 拼接：
`{METHOD}\n{PATH_AND_QUERY}\n{CLIENT_ID}\n{TIMESTAMP}\n{NONCE}\n{SHA256_HEX(RAW_BODY)}`

```php
function buildAiGatewayHeaders(string $clientId, string $secretToken, string $method, string $path, string $rawBody = ''): array
{
    $timestamp = (string)time();
    $nonce = bin2hex(random_bytes(16));
    $canonical = implode("\n", [strtoupper($method), $path, $clientId, $timestamp, $nonce, hash('sha256', $rawBody)]);
    return [
        'X-Client-Id'  => $clientId,
        'X-Timestamp'  => $timestamp,
        'X-Nonce'      => $nonce,
        'X-Signature'  => hash_hmac('sha256', $canonical, $secretToken),
        'Content-Type' => 'application/json',
    ];
}
```
