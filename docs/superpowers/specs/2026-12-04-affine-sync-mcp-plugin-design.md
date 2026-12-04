# AFFiNE 单向幂等同步 MCP 插件设计规格

- 日期：2026-12-04
- 仓库：`xuanpu-plugins`（独立插件集合仓，路径 `plugins/affine-sync/`）
- 状态：Draft（审阅修订中）

---

## 1. 背景、定位与范围

### 1.1 目标
在独立插件集合仓 `xuanpu-plugins` 中实现第一个官方标准外部数据源插件 **`affine-sync`**：
- **彻底解耦**：完全独立于 `xuanpu` 平台内部实现（零 import `xuanpu` / `taifeng`），仅通过标准 **MCP（Model Context Protocol）** 协议对外提供服务，可被玄圃或任意 MCP 客户端、外部定时同步任务直接消费。
- **单向只读幂等数据源**：底层桥接 AFFiNE 官方内置 MCP（`POST /api/workspaces/{workspace_id}/mcp` + Bearer Token），由调用方透传同步状态（`known_hashes` + `pending_hashes`），插件无状态地完成增量发现、规范化正文、内容指纹比对与编辑冷静期防抖，输出精确的 `created / updated / unchanged / deferred / missing / errors` 差异结果。
- **双独立沙盒**：支持以 `stdio` 跑在玄圃独立连接器沙盒中，也支持以硬化 Docker 容器运行在完全独立的容器沙盒中并通过 Streamable HTTP（`POST /mcp`）对外服务。
- **声明式设置契约**：通过 `settings.schema.json` 声明包括 AFFiNE 服务地址、Workspace ID、Bearer Token（敏感凭据）、编辑冷静期 `min_quiet_seconds` 在内的全部可配置项，使宿主（如玄圃插件 Settings 页面）能零硬编码渲染设置表单并按普通/密钥分流注入。

### 1.2 非目标（本次不做）
- 不实现向 AFFiNE 的反向写回（双向同步留待后续版本单独评估闸门与冲突策略）。
- 不在插件内维护持久化数据库或本地状态文件（插件本身严格无状态，天然支持多实例、多主人隔离）。
- 不直接修改 `xuanpu` 平台服务端/前端代码（玄圃侧通用的 `settings.schema.json` 表单渲染与 `SecretVault` 注入作为紧随其后的 **子项目 2** 单独交付）。
- 不直接解析 AFFiNE 私有 SQLite/Yjs 二进制或 Edgeless 矢量图形渲染（依赖上游 AFFiNE MCP 返回的文本/Markdown 视图）。

---

## 2. 总体架构与目录结构

### 2.1 数据流与沙盒边界

```text
外部调用方（玄圃定时任务 / 管家 / 任意 MCP 客户端）
   │  MCP JSON-RPC 2.0（stdio 或 Streamable HTTP POST /mcp）
   ▼
┌────────────── 独立沙盒（硬化 Docker 容器 或 玄圃连接器沙盒）──────────────┐
│  affine-sync MCP Server（无状态、只读、单向幂等数据源）                    │
│   ├─ transports/ (stdio.py / http.py)                                   │
│   ├─ mcp_server.py (工具注册、入参校验、结构化结果与错误封装)              │
│   ├─ service.py    (受限并发拉取、调用 discovery 与 idempotency)          │
│   ├─ idempotency.py (纯函数，无 IO：规范化、SHA-256、防抖与差异状态机)     │
│   ├─ discovery.py   (动态探测上游 tools/list & resources/list)           │
│   └─ upstream_mcp.py (Streamable HTTP 客户端、同源凭据守卫、按值脱敏)      │
└──────────────────────────────────┬──────────────────────────────────────┘
                                   │ HTTPS + Authorization: Bearer aff_mcp_v1.*
                                   │ （严格同源锁定，follow_redirects=False）
                                   ▼
                     AFFiNE 官方内置 MCP 端点
              POST /api/workspaces/{workspace-id}/mcp
```

### 2.2 仓库与插件目录结构

```text
xuanpu-plugins/
├── README.md
├── .gitignore
├── .github/
│   └── workflows/
│       └── ci.yml                          # pytest + ruff + mypy --strict + Docker build
├── docs/
│   └── superpowers/
│       └── specs/
│           └── 2026-12-04-affine-sync-mcp-plugin-design.md
└── plugins/
    └── affine-sync/
        ├── pyproject.toml                  # 独立 Python 3.12 包（httpx, pydantic, starlette, uvicorn）
        ├── README.md
        ├── settings.schema.json            # 声明式设置 Schema（供宿主渲染插件 Settings）
        ├── xuanpu.connector.example.yaml   # 玄圃连接器接入片段参考模板（stdio / remote）
        ├── Dockerfile                      # 硬化独立容器沙盒镜像
        ├── compose.sandbox.yml             # 独立沙盒部署样例
        ├── src/
        │   └── affine_sync/
        │       ├── __init__.py
        │       ├── config.py               # 上游配置 + HTTP 服务端配置、Origin 校验与环境变量加载边界
        │       ├── errors.py               # 结构化错误码与异常体系
        │       ├── redaction.py            # 按值脱敏工具（抹去敏感凭据明文）
        │       ├── upstream_mcp.py         # 上游 AFFiNE MCP Streamable HTTP 客户端
        │       ├── discovery.py            # 上游工具/资源动态探测与文档发现适配
        │       ├── idempotency.py          # 纯函数：规范化、哈希、冷静期防抖、差异计算
        │       ├── service.py              # 核心无状态同步服务编排
        │       ├── mcp_server.py           # MCP JSON-RPC 2.0 工具分发器
        │       ├── cli.py                  # 启动入口（--transport stdio|http）
        │       └── transports/
        │           ├── __init__.py
        │           ├── stdio.py            # 换行分隔 JSON-RPC 2.0（stdin/stdout）
        │           └── http.py             # Streamable HTTP POST /mcp + GET /healthz
        └── tests/
            ├── fake_affine_mcp.py          # 可配置上游假 AFFiNE MCP（JSON/SSE、4 种能力模式）
            ├── test_config_and_security.py # 配置校验、同源守卫、重定向拒绝、HTTP 鉴权/Origin/按值脱敏
            ├── test_idempotency.py         # 规范化、SHA-256、冷静期防抖、扩展指纹往返、截断透传
            ├── test_discovery.py           # 上游能力探测与 5 种发现模式/降级报错
            └── test_e2e_mcp.py             # 真实 stdio 子进程 + HTTP ASGI 端到端幂等测试
```

### 2.3 模块依赖约束
- `idempotency.py`、`errors.py`、`redaction.py` 为纯计算模块，严禁依赖任何网络或文件系统 IO。
- 业务模块禁止散落 `os.getenv`；仅 `config.py` 中的 `AffineSyncConfig.from_env()` 与 `HttpServerConfig.from_env()` 在进程启动入口统一读取环境变量并注入各组件。
- 所有模块顶部统一 `from __future__ import annotations`，通过 `mypy --strict` 与 `ruff` 检查。

---

## 3. 插件设置契约（`settings.schema.json`）与服务端配置

为了让宿主（如玄圃插件管理页面）在添加插件后自动渲染设置界面，并将普通配置与敏感凭据分流存储，插件根目录下随包提供标准 JSON Schema（Draft 2020-12）文件 `settings.schema.json`。

### 3.1 用户可编辑字段（`settings.schema.json`）

| 字段名 | JSON 类型 | 校验约束 | 默认值 | `x-env` | `x-secret` / `writeOnly` | 说明 |
| --- | --- | --- | --- | --- | --- | --- |
| `affine_base_url` | `string` | 必填，`https://`（仅回环地址 `localhost`/`127.0.0.1`/`::1` 默认允许 `http://`；非回环 `http://` 需显式部署变量 `AFFINE_ALLOW_INSECURE_HTTP=true` 才放行），无用户名/口令、无 `?query` / `#fragment`、无空白与控制字符；自动剥离末尾 `/` | — | `AFFINE_BASE_URL` | `false` | AFFiNE 实例根地址（如 `https://app.affine.pro` 或自托管域名，允许干净子路径前缀） |
| `workspace_id` | `string` | 必填，`^[A-Za-z0-9_-]{1,128}$` | — | `AFFINE_WORKSPACE_ID` | `false` | 要同步的 AFFiNE Workspace ID |
| `affine_token` | `string` | 必填，`1..4096` 字符，**禁止 `\r`、`\n`、`\x00` 与其他 ASCII 控制字符**（防 HTTP 头注入） | — | `AFFINE_TOKEN` | **`true`** | AFFiNE MCP Bearer Token（`aff_mcp_v1.*`）；宿主存进 `SecretVault`，界面只写不回显 |
| `min_quiet_seconds` | `integer` | `0 <= v <= 86400` | `300` | `AFFINE_MIN_QUIET_SECONDS` | `false` | 编辑冷静期（秒）：文档最后修改未满此时长则暂缓同步；`0` 表示立即同步 |
| `max_docs` | `integer` | `1 <= v <= 500` | `100` | `AFFINE_MAX_DOCS` | `false` | 单次 `affine_diff_sync` 最多拉取的文档数 |
| `timeout_seconds` | `integer` | `5 <= v <= 120` | `30` | `AFFINE_TIMEOUT_SECONDS` | `false` | 单次上游 MCP 请求超时（秒） |
| `concurrency` | `integer` | `1 <= v <= 16` | `4` | `AFFINE_CONCURRENCY` | `false` | 拉取文档正文的并发上限 |

### 3.2 独立容器 HTTP 服务端与安全部署配置（`HttpServerConfig` 及部署开关）
由运维/容器编排注入（不暴露在用户级 `settings.schema.json` 中）：
- `AFFINE_ALLOW_INSECURE_HTTP`：布尔值，默认 `false`。为 `false` 时，非回环地址的 `http://` `AFFINE_BASE_URL` 在启动阶段立即 fail-fast（退出码 2），防止生产误配明文传输 `AFFINE_TOKEN`。
- `PLUGIN_HOST`：监听地址（仅 `--transport http`），默认 `127.0.0.1`。
- `PLUGIN_PORT`：监听端口，默认 `8765`（`1..65535`）。
- `PLUGIN_ACCESS_TOKEN`：下游客户端访问 `POST /mcp` 的 Bearer 密钥（同 `affine_token` 禁止控制字符，使用 `pydantic.SecretStr` 承载并进入 `Redactor` 按值脱敏）。**当 `PLUGIN_HOST` 为任何非回环地址（非 `127.0.0.1` / `::1` / `localhost`）且未配置 `PLUGIN_ACCESS_TOKEN` 时，CLI 启动阶段立即 fail-fast（退出码 2），拒绝以无鉴权裸奔形态启动。**
- `PLUGIN_ALLOWED_ORIGINS`：逗号分隔的允许浏览器 `Origin` 白名单（默认空：无 `Origin` 头的非浏览器客户端放行；带 `Origin` 头但不在白名单中的请求一律 `403 Forbidden`，防 DNS rebinding）。
- `PLUGIN_MAX_REQUEST_BYTES`：入站 `POST /mcp` 请求体上限，默认 `4 * 1024 * 1024`（4 MiB），超限返回 `413 Payload Too Large`。

> **配置防泄密约束**：`AffineSyncConfig` 与 `HttpServerConfig` 一律设置 `ConfigDict(extra="forbid", hide_input_in_errors=True)`，敏感字段使用 `pydantic.SecretStr`；启动校验失败时绝不在异常或 `stderr` 中输出任何原始 `input_value`。

### 3.3 自定义扩展属性约定（供子项目 2 玄圃宿主通用识别）
`settings.schema.json` 中每个属性均带标准中英双语展示元数据：
- `x-label`: `{"zh-CN": "...", "en-US": "..."}`
- `x-description`: `{"zh-CN": "...", "en-US": "..."}`
- `x-env`: 映射到插件沙盒环境变量名
- `x-secret`: 布尔值；为 `true` 时同时标 `"writeOnly": true`，宿主必须走 `SecretVault` 加密保存且禁止明文回显。

### 3.4 运行时配置优先级
以 `min_quiet_seconds` 和 `max_docs` 为例，生效优先级严格为：
1. **单次 MCP 工具调用显式参数**（例如用户手动点击「立即同步」时传入 `min_quiet_seconds=0`）；
2. **插件运行时注入配置**（`AFFINE_MIN_QUIET_SECONDS` 等环境变量，即用户在插件 Settings 中修改后的值）；
3. **插件内置默认值**（`min_quiet_seconds=300`、`max_docs=100`）。

单次调用显式传参超出安全硬顶（如 `max_docs > 500` 或 `min_quiet_seconds < 0`）或违反入参契约时，Pydantic 校验直接拒绝并返回 JSON-RPC `-32602` 参数非法错误，不做静默截断。

---

## 4. MCP 协议与工具契约

### 4.1 协议、信封与双传输规范
- **协议版本**：MCP `2025-03-26`（向下兼容 `2024-11-05` 握手协商）。
- **支持的 JSON-RPC 方法**：`initialize`、`notifications/initialized`、`ping`、`tools/list`、`tools/call`。
- **`tools/call` 统一响应信封**：
  - 成功：`{"content": [{"type": "text", "text": "<compact JSON>"}], "structuredContent": {...}, "isError": false}`
  - 工具级业务错误：`{"content": [{"type": "text", "text": "<compact JSON>"}], "structuredContent": {"error": {"code": "...", "message": "...", "retryable": false, "details": {...}}}, "isError": true}`
  - 协议级入参非法（缺必填、类型错、越界、互斥参数同传）：返回标准 JSON-RPC error `code: -32602`。
- **`stdio` 传输（`transports/stdio.py`）**：使用有界分块读取（单帧上限 4 MiB，禁止无界 `readline()` 防止无换行超长输入导致 OOM）；若单行超出 4 MiB，立刻切入丢弃模式持续跳过直至下一个 `\n`（不保留超限字节，不把残留尾段误解析为下一帧），输出 JSON-RPC `-32600` 错误。全部日志（已脱敏）只写 `stderr`，严禁污染 `stdout`。
- **`Streamable HTTP` 传输（`transports/http.py`）**：
  - 所有 `/mcp` 方法（`POST`、`GET`、`DELETE`）统一先经过 `Origin` 白名单检查（未命中返回 `403 Forbidden`）与 `PLUGIN_ACCESS_TOKEN` Bearer 常量时间校验（`hmac.compare_digest`，失败返回 `401 Unauthorized`）；
  - `POST /mcp`：
    1. 校验 `Content-Type` 媒体类型为 `application/json`（忽略 `charset=utf-8` 等参数），否则返回 `415 Unsupported Media Type`；
    2. 校验 `Accept` 头（允许包含 `application/json`、`*/*` 或省略；明显不兼容如仅 `text/html` 返回 `406 Not Acceptable`）；
    3. 若携带 `MCP-Protocol-Version` 请求头且不在支持集合（`2025-03-26`、`2024-11-05`），返回 `400 Bad Request`；
    4. 先按 `Content-Length` 预检，并在 `request.stream()` 分块读取时持续计数，任一处超过 `PLUGIN_MAX_REQUEST_BYTES` 立即返回 `413 Payload Too Large`；
    5. 解析 JSON：非法 JSON 返回 `400` + JSON-RPC `-32700`；JSON-RPC batch 数组或非对象返回 `400` + JSON-RPC `-32600`；合法通知返回 `202 Accepted`；合法请求返回 `200 OK` (`application/json`) 并携带 `MCP-Protocol-Version` 响应头。
  - `GET /mcp` 与 `DELETE /mcp`：通过 `Origin` 与 Bearer 校验后统一返回 `405 Method Not Allowed`（带 `Allow: POST`），声明纯无状态服务端不支持推送流或有状态会话销毁（兼容 `taifeng.McpHttpClient.close()` 的 `DELETE` 清理调用）。
  - `GET /healthz`：返回 `200 OK` 与 `{"status": "ok", "plugin": "affine-sync", "version": "..."}`（不含任何凭据或上游敏感信息）。

### 4.2 通用字段校验约束
- **`doc_id` 校验规则**（统一用于 `affine_read_doc`、`doc_ids`、`known_hashes` 键与 `pending_hashes` 键，以及校验上游返回的 `doc_id`）：非空字符串，`1..256` 字符，禁止空白字符与 ASCII 控制字符（`[\s\x00-\x1f\x7f]`）。
- **`known_hashes` 与 `pending_hashes` 规模与字段校验**（防 DoS / 内存放大与类型异常，违反一律返回 `-32602`）：
  - `len(known_hashes) <= 10_000`、`len(pending_hashes) <= 10_000`；
  - 所有哈希字符串（`content_sha256`、`meta_sha256`、`sha256`）须为 `1..128` 字符的非空白 ASCII 字符串；
  - 扩展指纹中的 `content_length` 若提供须为非负整数（`>= 0`）；
  - `pending_hashes[*].first_seen_at` 须为**带时区信息**的合法 ISO-8601 时间字符串（拒绝 naive 字符串以免减法抛出 `TypeError`）。
- **`source_url` 合成与校验规则**：若上游返回的 `source_url` 经解析与 `expected_origin` 精确同源且不含 `user:pass@`、空白与控制字符，则采用之；否则降级为安全编码合成地址 `f"{affine_base_url}/workspace/{quote(workspace_id, safe='')}/{quote(doc_id, safe='')}"`。

### 4.3 工具定义（全部只读、幂等）
所有工具均声明 MCP `annotations`: `{"readOnlyHint": true, "destructiveHint": false, "idempotentHint": true, "openWorldHint": true}`。

#### 工具 1：`affine_capabilities`
- **用途**：探测上游 AFFiNE MCP 连通性、实际暴露工具/资源集合及当前生效的非敏感插件配置。
- **入参**：无（`{}`）。
- **出参**：
  - 连通成功时（`isError: false`）：
    ```json
    {
      "connected": true,
      "workspace_id": "ws_xxx",
      "upstream_origin": "https://app.affine.pro",
      "upstream_protocol_version": "2025-03-26",
      "upstream_tools": ["doc_search", "read_document"],
      "upstream_has_resources": false,
      "supports_full_list": false,
      "available_discovery_modes": ["explicit_ids", "search_query", "known_only"],
      "effective_settings": {
        "min_quiet_seconds": 300,
        "max_docs": 100,
        "timeout_seconds": 30,
        "concurrency": 4,
        "token_configured": true
      },
      "error": null
    }
    ```
  - 上游不可达或鉴权失败时：仍以 `isError: false` 返回结构化诊断结果（`"connected": false`，`"error": {"code": "UPSTREAM_AUTH_FAILED" | "UPSTREAM_UNAVAILABLE" | ..., "message": "...", "retryable": ...}`，同时保留 `effective_settings`），方便设置页探活按钮一次性展示故障原因与当前配置。

#### 工具 2：`affine_list_docs`
- **用途**：发现当前 Workspace 下的可同步文档摘要清单。
- **入参**：
  - `query: string | null = null`（可选非空检索词；传入时走 `search_query` 路径）
  - `limit: int = 50`（`1..500`）
  - `cursor: string | null = null`（可选分页游标，透传给支持分页的上游）
- **出参**：
  ```json
  {
    "discovery_mode": "upstream_list",
    "items": [
      {
        "doc_id": "doc_001",
        "title": "Q4 产品规划",
        "updated_at": "2026-12-04T06:00:00Z",
        "mode": "page",
        "source_url": "https://app.affine.pro/workspace/ws_xxx/doc_001"
      }
    ],
    "next_cursor": null,
    "warnings": []
  }
  ```
- **路由与边界规则**：
  - 传入非空 `query`：直接路由到上游检索工具（`discovery_mode: "search_query"`）；若上游无检索工具，报错 `UPSTREAM_UNSUPPORTED_CAPABILITY`。
  - 未传 `query`：按 `upstream_list` → `upstream_resources` 顺序探测；若上游两者皆无，显式返回错误码 `UPSTREAM_LIST_UNSUPPORTED`（附建议参数），绝不返回伪造的空列表。

#### 工具 3：`affine_read_doc`
- **用途**：读取单篇 AFFiNE 文档，返回规范化 Markdown、稳定内容指纹与元数据指纹。
- **入参**：
  - `doc_id: string`（必填，遵守 §4.2 `doc_id` 校验规则）
- **出参**：
  ```json
  {
    "doc_id": "doc_001",
    "title": "Q4 产品规划",
    "markdown": "# Q4 产品规划\n\n...",
    "content_sha256": "e3b0c442...",
    "meta_sha256": "9f86d081...",
    "content_length": 1280,
    "mode": "page",
    "tags": ["planning"],
    "updated_at": "2026-12-04T06:00:00Z",
    "source_url": "https://app.affine.pro/workspace/ws_xxx/doc_001",
    "fetched_at": "2026-12-04T07:05:00Z"
  }
  ```

#### 工具 4：`affine_diff_sync`（核心单向幂等同步工具）
- **用途**：基于调用方透传的已知指纹与待稳定指纹，执行一次无状态、单向、带冷静期防抖的幂等增量差异比对。
- **入参**：
  - `known_hashes: dict[str, str | {content_sha256: str, meta_sha256?: str, content_length?: int}] = {}` — 调用方已落盘文档指纹（支持简写纯字符串哈希，或直接回传上一轮的 `next_fingerprints` 扩展对象以无损支持 `metadata_only` 与 `content_len_delta`）
  - `pending_hashes: dict[str, {sha256: str, meta_sha256?: str, first_seen_at: str}] = {}` — 上一轮处于冷静期的候选文档状态（可选）
  - `doc_ids: list[str] | null = null` — 显式指定要检查的文档集合（可选；长度超过 `effective_max_docs` 返回 `-32602`）
  - `query: string | null = null` — 通过上游搜索圈定文档范围（可选；**与 `doc_ids` 互斥，同时传入返回 `-32602`**）
  - `min_quiet_seconds: int | null = null` — 覆盖插件默认冷静期（`0..86400`，`0` 表示立即同步不等待）
  - `include_content: bool = true` — 为 `false` 时做 dry-run 差异计划，`created`/`updated` 每项的 `"markdown"` 字段置为 `null`
  - `max_docs: int | null = null` — 覆盖本次单批文档上限（`1..500`）
- **出参**：
  ```json
  {
    "workspace_id": "ws_xxx",
    "discovery_mode": "upstream_list",
    "truncated": false,
    "effective_min_quiet_seconds": 300,
    "synced_at": "2026-12-04T07:10:00Z",
    "created": [
      {
        "doc_id": "doc_new",
        "title": "新会议纪要",
        "content_sha256": "...",
        "meta_sha256": "...",
        "content_length": 420,
        "mode": "page",
        "tags": [],
        "updated_at": "2026-12-04T06:50:00Z",
        "source_url": "...",
        "markdown": "..."
      }
    ],
    "updated": [
      {
        "doc_id": "doc_001",
        "title": "Q4 产品规划",
        "previous_sha256": "old...",
        "content_sha256": "new...",
        "meta_sha256": "...",
        "change_kind": "content",
        "content_len_delta": 145,
        "content_length": 1425,
        "mode": "page",
        "tags": ["planning"],
        "updated_at": "2026-12-04T06:55:00Z",
        "source_url": "...",
        "markdown": "..."
      }
    ],
    "unchanged": ["doc_002"],
    "deferred": [
      {
        "doc_id": "doc_editing",
        "title": "正在写的周报",
        "reason": "quiet_window_active",
        "updated_at": "2026-12-04T07:08:30Z",
        "retry_after_seconds": 210
      }
    ],
    "missing": ["doc_deleted"],
    "errors": [
      {
        "doc_id": "doc_flaky",
        "code": "UPSTREAM_UNAVAILABLE",
        "message": "上游读取超时",
        "retryable": true
      }
    ],
    "next_hashes": {
      "doc_001": "new...",
      "doc_002": "same...",
      "doc_new": "...",
      "doc_flaky": "old_kept..."
    },
    "next_fingerprints": {
      "doc_001": {"content_sha256": "new...", "meta_sha256": "...", "content_length": 1425},
      "doc_002": {"content_sha256": "same...", "meta_sha256": "...", "content_length": 800},
      "doc_new": {"content_sha256": "...", "meta_sha256": "...", "content_length": 420},
      "doc_flaky": {"content_sha256": "old_kept...", "meta_sha256": null, "content_length": null}
    },
    "next_pending": {
      "doc_editing": {
        "sha256": "cand...",
        "meta_sha256": "...",
        "first_seen_at": "2026-12-04T07:08:30Z"
      }
    },
    "warnings": []
  }
  ```
  - **严格类型统一约定**：`next_hashes` 永远是纯 `dict[str, str]`（绝不混入对象）；`next_fingerprints` 永远是统一的 `dict[str, {content_sha256, meta_sha256, content_length}]`，调用方任选其一原样回传到下轮 `known_hashes` 均可无损工作（推荐回传 `next_fingerprints`）。

---

## 5. 上游 AFFiNE MCP 适配与动态探测

### 5.1 上游通信协议（`upstream_mcp.py`）
- 端点：`{affine_base_url}/api/workspaces/{workspace_id}/mcp`
- 客户端基线：`httpx.AsyncClient(follow_redirects=False, trust_env=False)`（显式关闭 `trust_env`，禁止静默读取宿主 `HTTP_PROXY`/`HTTPS_PROXY`/`~/.netrc`）。
- 请求头：
  - `Content-Type: application/json`
  - `Accept: application/json, text/event-stream`
  - `Authorization: Bearer <affine_token>`（仅在同源校验通过时注入）
  - 握手返回 `Mcp-Session-Id` 时，在后续请求中带回；协商完成后附带 `MCP-Protocol-Version`。
- **并发单飞初始化与会话 404 恢复（防惊群）**：
  - 客户端持有 `anyio.Lock`（`_session_lock`）与单调递增代次 `_session_generation: int`；
  - 首次惰性握手在 `_session_lock` 内执行；
  - 每次请求前快照 `gen = self._session_generation`。若携带 `Mcp-Session-Id` 时上游返回 HTTP `404`（会话已失效），进入 `_session_lock`：仅当 `self._session_generation == gen` 时清空旧会话并重新 `initialize`、递增 `_session_generation`；并发同批其他收到 404 的协程直接复用新会话重试（单次业务调用最多重试 1 次）。**绝不**将 MCP 会话 404 误判为 `DOC_NOT_FOUND`。
- **响应解析与流式大小守卫**：
  - 使用 `httpx` 流式读取响应体，累计字节数超过 `MAX_DOC_BYTES`（20 MiB）立即中止流并抛 `DocTooLargeError`（避免在内存里先完整缓冲超大报文）；
  - `application/json` 响应直接解析 JSON-RPC 2.0 报文；
  - `text/event-stream`（SSE）响应按 `data:` 事件逐条解码，忽略注释行、交错的 `notifications/*` 通知与其他 `id` 消息，直到读到与当前请求 `id` 匹配的 JSON-RPC 响应为止；若 SSE 流在匹配响应到达前 EOF 或出现非法帧，立即抛 `UPSTREAM_PROTOCOL_ERROR`。

### 5.2 动态能力探测、上游解码与错误分类（`discovery.py`）
因 AFFiNE 不同版本内置 MCP 暴露的工具名与返回格式存在演进差异，插件在探测与解码层执行严格契约（结果按上游连接生命周期缓存，出错时主动失效重探）：

1. **工具与资源探测**：
   - **枚举能力**：在 `tools/list` 中匹配文档列举工具（`list_docs`、`list_documents`、`get_docs`、`workspace_list_docs`），记录其实际参数名（如 `limit`、`cursor`）；并探测 `resources/list`（若服务端声明 `capabilities.resources`）。
   - **检索能力**：匹配 `doc_search`、`doc_keyword_search`、`keyword_search`、`search_docs`、`doc_semantic_search` 等工具名及其 `query` 参数名。
   - **读取能力**：匹配 `read_document`、`get_doc`、`read_doc`、`get_document` 及其 ID 参数名（如 `docId`、`doc_id`、`id`）；若上述工具缺失但 `resources/read` 可用，回退到 `resources/read`。若连读取能力都没有，显式报错 `UPSTREAM_UNSUPPORTED_CAPABILITY`。
2. **上游 `isError: true` 与 JSON-RPC `error` 严格分类（绝不把报错文本当成文档正文）**：
   - 若上游返回 JSON-RPC `error` 对象或 `tools/call` 结果中 `result.isError is True`，**绝不**按文档正文解析；先经 `Redactor` 脱敏，再按窄白名单分类：
     - 显式鉴权码/文案（HTTP 401/403，或 JSON-RPC 错误码/文案明确包含 `unauthorized` / `forbidden` / `invalid token` / `permission denied`）→ `UPSTREAM_AUTH_FAILED`；
     - 显式缺失码/文案（MCP 资源不存在码 `-32002`，或错误文案明确匹配 `document not found` / `doc not found` / `resource not found` 且不含鉴权/限流/超时字样）→ `DOC_NOT_FOUND`；
     - 其余一切上游报错 → 归类为 `UPSTREAM_UNAVAILABLE`（单篇读时进 `errors[]` 且保留原 `known_hashes`，绝不误删）。
3. **上游正常响应解码优先级**：
   - **`read_doc` 解码**：
     1. 优先读取 `result.structuredContent`（若为字典）；
     2. 否则从 `result.content` 提取全部 `type == "text"` 块拼接（`resources/read` 则读 `result.contents[0].text`）：若整段可解析为 JSON 对象且包含已知文档键（如 `content` / `markdown` / `body` / `text` / `title`），按 JSON 文档对象提取字段；
     3. 否则视为 Markdown/纯文本正文，若顶部含简单 YAML Frontmatter（`---` 包裹的 `title` / `updatedAt` / `tags` / `mode`）则提取元数据并保留规范化正文。
   - **`list_docs` / `doc_search` 解码**：
     1. 优先读取 `result.structuredContent`（数组或含 `docs` / `items` / `results` / `documents` 键的对象）；
     2. 否则解析 `result.content` 中的文本块为 JSON 数组/对象；若上游返回无法解析为结构化列表的自由自然语言，**显式报 `UPSTREAM_PROTOCOL_ERROR`**（绝不静默退化为空列表 `[]` 以防误触发全量 `missing`）；
     3. 每条记录均按 §4.2 校验 `doc_id` 与 `source_url`：非法 `doc_id` 丢弃并记入 `warnings`（或在严格列表场景报协议错误），跨源或非法 `source_url` 自动降级为同源合成地址。

### 5.3 `affine_diff_sync` 的 5 种发现模式决策矩阵

| 调用方入参 | 上游具备全量列表 | 实际 `discovery_mode` | 同步目标集合 | 分页截断与 `missing` 判定规则 |
| --- | --- | --- | --- | --- |
| 给了 `doc_ids` | 任意 | `explicit_ids` | `doc_ids` 去重保序 | `truncated=false`；仅对读取明确返回 `DOC_NOT_FOUND` 的已知文档计入 `missing` |
| 给了 `query` | 任意 | `search_query` | 上游搜索结果去重保序（最多 `effective_max_docs` 篇） | `truncated` 为搜索命中被上限截断；**不重读无关的 `known_hashes`**（由透传不变量原样保留在 `next_hashes`/`next_fingerprints`）；仅对目标集中明确 `DOC_NOT_FOUND` 的已知文档计入 `missing` |
| 均未给 | 是（工具） | `upstream_list` | 持续翻页直至 `next_cursor is None` 或去重后收集超 `effective_max_docs`（跨页按 `doc_id` 去重并保留较新 `updated_at`；记录 `seen_cursors` 并设 `MAX_LIST_PAGES = 50` 硬顶，**出现重复游标、空页带非空游标或超过页数上限时直接报 `UPSTREAM_PROTOCOL_ERROR`，绝不当作正常结束**） | 若 `next_cursor is not None` 或去重收集数 `> effective_max_docs`，则截断到 `effective_max_docs`、设 `truncated=true` 并附 warning；**仅当 `truncated=false` 时**将未出现在全量列表中的 `known_hashes` 计入 `missing`（同时清理孤儿 `pending_hashes`） |
| 均未给 | 是（resources） | `upstream_resources` | 同 `upstream_list`（同样执行 `seen_cursors` 环检测、`MAX_LIST_PAGES = 50` 与跨页 `doc_id` 去重） | 同 `upstream_list` |
| 均未给 | 否，且 `known_hashes` 非空 | `known_only` | `known_hashes.keys()`（超 `effective_max_docs` 时按字典序截取并置 `truncated=true` + warning） | 仅对读取明确返回 `DOC_NOT_FOUND` 的文档计入 `missing`；并在 `warnings` 明确提示上游不支持全量列举，无法自动发现新文档 |
| 均未给 | 否，且 `known_hashes` 为空 | — | 报错 `UPSTREAM_LIST_UNSUPPORTED` | — |

- 若上游任一全局请求返回 `401`/`403`（`UPSTREAM_AUTH_FAILED`），整次 `affine_diff_sync` 立即以工具错误中止，不输出部分 `missing`。

---

## 6. 规范化、内容指纹与编辑冷静期状态机（`idempotency.py`）

### 6.1 规范化、时间戳与哈希计算（纯函数）
1. **文本规范化** `normalize_markdown(raw: str) -> str`：
   - 剥离 UTF-8 BOM（`\ufeff`）；
   - 将 `\r\n` 和 `\r` 统一转为 `\n`；
   - 每行执行 `rstrip(" \t")` 消除编辑器行尾空白抖动；
   - 若非空，保证文末恰好一个 `\n`；空文本规范化为 `""`。
2. **内容指纹**：`content_sha256 = hashlib.sha256(normalized.encode("utf-8")).hexdigest()`。
3. **元数据指纹**：对 `{"title": title.strip(), "mode": mode, "tags": sorted(set(tags))}` 做 `json.dumps(..., sort_keys=True, ensure_ascii=False, separators=(",", ":"))` 后取 SHA-256。刻意排除 `fetched_at` 与易变展示字段。
4. **`updated_at` 规范化规则**：
   - 接受带时区的 ISO-8601 字符串（如 `...Z`、`...+08:00`）或正数 Unix 秒/毫秒时间戳（转为 UTC `datetime`）；
   - 缺失时区信息的 naive 时间戳或无法解析的非法字符串一律视为无效（降级为 `None` → 走路径 C2，并在 `warnings` 记录一次提示，不抛未捕获异常）；
   - 当列表元数据与 `read_doc` 同时返回有效 `updated_at` 时，取两者中较新者 `max(list_updated_at, read_updated_at)`。

### 6.2 透传不变量与单篇文档状态机
**透传不变量（Carry-Forward Invariant）**：
- `next_hashes`、`next_fingerprints`、`next_pending` 在同步开始时从调用方传入的 `known_hashes`、`pending_hashes` 深拷贝初始化；
- 本次同步**未触及**的文档（例如 `explicit_ids`、`search_query` 或 `truncated=true` 时的其余文档）在 `next_hashes`、`next_fingerprints`、`next_pending` 中**原样保留**，绝不静默丢弃。

设当前时间为 `now`（UTC，通过注入时钟函数获取），生效冷静期 `quiet = effective_min_quiet_seconds`。对每篇进入本次评估集合的文档：

1. **情况 A：内容与元数据均未变化**（`doc_id in known` 且 `content_sha256 == old.content_sha256` 且（`old.meta_sha256 is None` 或 `meta_sha256 == old.meta_sha256`））：
   - 归入 `unchanged`；
   - `next_hashes[doc_id] = content_sha256`；`next_fingerprints[doc_id] = {content_sha256, meta_sha256, content_length}`；
   - 从 `next_pending` 清除 `doc_id`。
2. **情况 B：有新内容/元数据变更且 `quiet == 0`**：
   - 跳过冷静期，归入 `created`（不在 `known`）或 `updated`（在 `known`）；
   - 更新 `next_hashes[doc_id]` 与 `next_fingerprints[doc_id]`，从 `next_pending` 清除 `doc_id`。
3. **情况 C：有新内容/元数据变更且 `quiet > 0`**：
   - 记当前候选签名 `cand = (content_sha256, meta_sha256)`，旧待稳定记录 `prev = pending_hashes.get(doc_id)`，判断候选是否与 `prev` 一致：`same_as_prev = prev is not None and prev.sha256 == content_sha256 and (prev.meta_sha256 is None or prev.meta_sha256 == meta_sha256)`。
   - **路径 C1（上游提供了有效的 `updated_at`）**：
     - 防陈旧时间戳守卫：若 `prev is not None` 且满足 `((not same_as_prev and updated_at <= prev.first_seen_at) or (same_as_prev and updated_at < prev.first_seen_at))`（即内容/元数据相对 `prev` 变化而上游时间戳未推进，或此前已退回 C2 记下了更新的 `first_seen_at` 而上游仍返回陈旧时间戳），则转入路径 C2（变化时以 `now` 重置计时，未变化时继续以 `prev.first_seen_at` 计满冷静期），避免提前释出半成品；
     - 否则计算 `elapsed = max(0.0, (now - updated_at).total_seconds())`：
       - 若 `elapsed < quiet`：归入 `deferred`（`reason = "quiet_window_active"`，`updated_at = iso(updated_at)`，`retry_after_seconds = ceil(quiet - elapsed)`）；`next_hashes` / `next_fingerprints` 保持旧值不变（新建文档不写入）；`next_pending[doc_id] = {sha256: content_sha256, meta_sha256: meta_sha256, first_seen_at: iso(updated_at)}`；
       - 若 `elapsed >= quiet`：冷静期已满，晋升入 `created` / `updated`，更新 `next_hashes[doc_id]` 与 `next_fingerprints[doc_id]`，清除 `next_pending[doc_id]`。
   - **路径 C2（上游未提供有效 `updated_at`，或触发 C1 防陈旧时间戳守卫）**：
     - 若 `not same_as_prev`（首次检测到变更或冷静期内仍在持续修改正文/元数据）：
       - 归入 `deferred`（`reason = "settling_without_timestamp"`，`updated_at = None`，`retry_after_seconds = quiet`）；
       - `next_pending[doc_id] = {sha256: content_sha256, meta_sha256: meta_sha256, first_seen_at: iso(now)}`；`next_hashes` / `next_fingerprints` 保持旧值不变；
     - 若 `same_as_prev`：
       - 计算 `elapsed = max(0.0, (now - prev.first_seen_at).total_seconds())`；
       - 若 `elapsed < quiet`：继续留在 `deferred`（`reason = "settling_without_timestamp"`，`updated_at = None`，`retry_after_seconds = ceil(quiet - elapsed)`），并写回规范化记录 `next_pending[doc_id] = {sha256: content_sha256, meta_sha256: meta_sha256, first_seen_at: iso(prev.first_seen_at)}`（自动补齐旧格式缺失的 `meta_sha256`）；
       - 若 `elapsed >= quiet`：内容与元数据已连续稳定满冷静期，晋升入 `created` / `updated`，更新 `next_hashes[doc_id]` 与 `next_fingerprints[doc_id]`，清除 `next_pending[doc_id]`。
4. **情况 D：单篇读取发生非 NotFound 错误**（如超时、5xx、`DOC_TOO_LARGE`）：
   - 收入 `errors[]`；
   - `next_hashes`、`next_fingerprints`、`next_pending` 严格保留该 `doc_id` 的旧规范化值，**绝不误判为 `missing`**。
5. **情况 E：明确缺失**（单篇读取返回 `DOC_NOT_FOUND`，或全量同步 `truncated=false` 且不在全量清单中）：
   - 若 `doc_id in known`：归入 `missing`，并从 `next_hashes`、`next_fingerprints`、`next_pending` 移除 `doc_id`；
   - 若 `doc_id` 仅在 `pending_hashes`（草稿尚未正式落盘即被删除）：**不归入 `missing`**，直接从 `next_pending` 清理掉孤儿记录。

### 6.3 变更信号标注
对 `updated` 列表中的每篇文档计算：
- `change_kind`：若 `content_sha256 != old.content_sha256` 为 `"content"`；若正文哈希相同仅 `meta_sha256` 变化为 `"metadata_only"`。
- `content_len_delta`：若 `old.content_length is not None`，返回 `len(normalized) - old.content_length`，否则为 `null`。

---

## 7. 安全边界与独立沙盒硬化

### 7.1 同源凭据守卫与防 SSRF
- `config.py` 解析 `AFFINE_BASE_URL` 并冻结 `expected_origin = (scheme, host.lower(), effective_port)`；拒绝带 `user:pass@`、`?query`、`#fragment`、空白、控制字符或非 `http`/`https` 的 URL；非回环地址使用 `http://` 时，除非显式设置 `AFFINE_ALLOW_INSECURE_HTTP=true`，否则启动 fail-fast。
- `upstream_mcp.py` 强制 `httpx.AsyncClient(follow_redirects=False, trust_env=False)`；每次发请求前校验目标 URL 的 Origin 必须完全等于 `expected_origin`，否则抛 `CredentialScopeError`（错误码 `CREDENTIAL_SCOPE_VIOLATION`）并拒绝发出请求。
- 上游若返回 `3xx` 重定向，不自动跟随，显式报 `UPSTREAM_REDIRECT_BLOCKED`。

### 7.2 凭据按值脱敏（`redaction.py`）
- 运行时统一使用 `Redactor(secrets=(affine_token, plugin_access_token))` 包装所有日志输出、上游异常消息、工具错误文本、错误 `details` 以及 `warnings`。
- 当密钥长度 >= 4 时，任意文本中的明文子串（含 URL 编码形态）、忽略大小写的 `Authorization:\s*Bearer\s+\S+` 以及纵深防御正则 `aff_mcp_v1\.\S+` 一律替换为 `[REDACTED]`。
- 启动校验阶段即便在 `AffineSyncConfig` 尚未构造完成前报错，也严格不打印任何环境变量原值（配合 `hide_input_in_errors=True` + `SecretStr` + 原始 env 预脱敏）。

### 7.3 有界资源与取消
- 单篇文档响应上限：`MAX_DOC_BYTES = 20 * 1024 * 1024`（20 MiB），在流式读取阶段实时计数，超限立即中断流并报 `DOC_TOO_LARGE` 进 `errors[]`（绝不把截断正文误算成新哈希覆盖完整文档）。
- 并发控制：使用 `anyio.Semaphore(concurrency)` 限制并发上游读取数；所有网络请求遵守 `timeout_seconds` 且响应任务取消。

### 7.4 独立容器沙盒（`Dockerfile` + `compose.sandbox.yml`）
- 多阶段构建：基于 `python:3.12-slim`，仅安装运行依赖与本插件包，创建非特权用户 `affine`（UID 10001）。
- 运行时安全参数（`compose.sandbox.yml`）：
  - `user: "10001:10001"`
  - `read_only: true`
  - `tmpfs: ["/tmp:noexec,nosuid,size=32m"]`
  - `cap_drop: ["ALL"]`
  - `security_opt: ["no-new-privileges:true"]`
  - `mem_limit: "256m"`（按默认 `concurrency=4` 与常规 Markdown 文档估算；若调高 `concurrency` 处理大量多 MiB 超大文档，运维应按比例调大 `mem_limit`）、`cpus: "0.5"`、`pids_limit: 64`
  - 无任何宿主机目录挂载；`PLUGIN_HOST=0.0.0.0` 且强制配置 `PLUGIN_ACCESS_TOKEN` 与 `AFFINE_TOKEN`。

### 7.5 玄圃连接器接入参考模板（`xuanpu.connector.example.yaml`）
按 `xuanpu/v1` 现行规范（`PackageSpec` 要求非空 `spec.skills` 且所有清单模型启用 `extra="forbid"`）：
- `settings.schema.json` 作为独立伴生文件放在插件根目录，不写入 `xuanpu.yaml`；
- 插件随包提供 `xuanpu.connector.example.yaml` 参考模板，展示如何将 `affine-sync` 接入任意玄圃业务包的 `spec.connectors` 中（严格遵守 `xuanpu/v1` 校验规则）：
  - **`transport: stdio` 模式**：只写 `command` 与 `env`（普通值 `{value: "..."}`——**注意 `EnvValue.value` 严格为字符串类型，数字默认如 `"300"` 必须加引号**；敏感密钥 `{secret: affine-token}`，密钥名小写连字符 `^[a-z][a-z0-9-]{0,62}$`），不写 `url` / `auth`；
  - **`transport: remote` 模式**（以注释块给出，避免同清单连接器重名）：只写 `url`（使用 `https://` 避免 `validate.py` 对明文 HTTP+auth 告警）、`timeoutSeconds: 180`（避免默认 30s 在百篇文档同步时提前超时）与 `auth: {type: bearer, secret: affine-sync-access-token}`，不写 `command` / `env`；
  - 连接器与 4 个白名单工具全部显式声明 `effect: read`。

---

## 8. 错误模型

### 8.1 启动阶段（Fail-Fast）
- `cli.py` 启动时校验 `AffineSyncConfig`（以及 `--transport http` 时的 `HttpServerConfig`）；配置缺失、格式非法或非回环地址缺少 `PLUGIN_ACCESS_TOKEN` 时，在 `stderr` 输出脱敏后的结构化 JSON 错误并立即以退出码 `2` 退出。
- 以库方式编程实例化配置失败时抛 `InvalidConfigError`（错误码 `INVALID_CONFIG`）。

### 8.2 工具级业务错误码（`tools/call` 中 `isError: true`，`affine_capabilities` 除外）

| 错误码 | 触发场景 | `retryable` |
| --- | --- | --- |
| `INVALID_CONFIG` | 编程调用时配置对象非法 | `false` |
| `CREDENTIAL_SCOPE_VIOLATION` | 请求目标 Origin 与 `AFFINE_BASE_URL` 不一致，拒绝发凭据 | `false` |
| `UPSTREAM_AUTH_FAILED` | AFFiNE 返回 401/403（Token 无效、过期或无该 Workspace 权限） | `false` |
| `UPSTREAM_UNAVAILABLE` | 网络不可达、DNS 失败、超时、5xx | `true` |
| `UPSTREAM_REDIRECT_BLOCKED` | 上游返回 3xx 重定向（为保护凭据拒绝跟随） | `false` |
| `UPSTREAM_PROTOCOL_ERROR` | 上游返回非法 JSON-RPC / 坏 SSE 帧 | `false` |
| `UPSTREAM_LIST_UNSUPPORTED` | 上游无全量枚举能力且未提供 `doc_ids`/`query`（且 `known_hashes` 为空） | `false` |
| `UPSTREAM_UNSUPPORTED_CAPABILITY` | 上游连文档读取能力（或所请求的搜索能力）都不存在 | `false` |
| `DOC_NOT_FOUND` | 指定 `doc_id` 在 AFFiNE 中不存在（非 MCP 会话 404，非 401/403） | `false` |
| `DOC_TOO_LARGE` | 单篇文档响应超过 20 MiB 流式上限 | `false` |

---

## 9. 测试与验收标准

### 9.1 假上游 AFFiNE MCP Server（`tests/fake_affine_mcp.py`）
基于 Starlette/ASGI 实现可编程的假 AFFiNE MCP 端点（可直接挂到 `httpx.ASGITransport` 零端口运行，也可绑定回环端口），支持切换：
- 响应格式：`application/json` vs `text/event-stream`（SSE）；
- 4 种上游能力模式：① `list_docs + read_document`（支持多页 cursor 分页）、② `resources/list + resources/read`、③ 仅 `doc_search + read_document`、④ 无读取能力（用于验 `UPSTREAM_UNSUPPORTED_CAPABILITY`）；
- 故障与会话注入：401/403 鉴权失败、过期 `Mcp-Session-Id` 返回 404 触发自动重握手、302 跨源重定向、单篇超时/500、单篇超 20 MiB 响应、文档实时修改与删除。

### 9.2 验收用例矩阵
1. **规范化、扩展指纹往返与严格幂等性**：
   - CRLF / 行尾空白 / BOM 变化不产生假变更；
   - 同一文档连续两次 `affine_diff_sync`，首轮进 `created`，次轮进 `unchanged` 且 `next_hashes` / `next_fingerprints` 完全一致；
   - 将 `next_fingerprints` 回传给下一轮 `known_hashes`，仅修改标题/标签时正确产出 `change_kind: "metadata_only"` 与 `content_len_delta: 0`，修改正文时正确计算 `content_len_delta`。
2. **编辑冷静期防抖（含所有边界）**：
   - 有 `updated_at`：未满 `min_quiet_seconds` 归入 `deferred`（`quiet_window_active`），满冷静期后晋升；若内容已变但 `updated_at` 未推进，触发防陈旧时间戳守卫退回 C2，且在后续轮次上游仍返回该陈旧时间戳时继续停留 `deferred`，直到距退回时刻满 `min_quiet_seconds` 才晋升（3 轮完整验证）；
   - 无 `updated_at`：首轮进 `deferred`（`settling_without_timestamp`）并写 `next_pending`；中途正文或元数据继续变化则重置计时；连续稳定满冷静期后晋升并清 `next_pending`；
   - 负时钟偏移（`updated_at > now` 或 `first_seen_at > now`）钳位为 0 不报错；
   - 草稿在 `pending_hashes` 中尚未落盘即被删除，全量同步时清理孤儿 `next_pending` 且不误报 `missing`；
   - 显式传 `min_quiet_seconds=0` 立即跳过冷静期同步。
3. **透传不变量、分页截断与范围查询**：
   - `explicit_ids`、`search_query`、`truncated=true` 时，未被触及的 `known_hashes` / `pending_hashes` 在输出中完整保留；
   - 多页 `upstream_list` 完整翻页收集；超过 `max_docs` 时置 `truncated=true` 且不误判其余文档为 `missing`；
   - 同时传 `doc_ids` 与 `query` 或 `len(doc_ids) > effective_max_docs` 返回 `-32602`。
4. **配置优先级与 Settings Schema**：
   - 校验 `settings.schema.json` 为合法 JSON Schema Draft 2020-12，包含 `affine_base_url`、`workspace_id`、`affine_token`（`x-secret: true` + `writeOnly: true`）、`min_quiet_seconds` 等字段；
   - 验证 `单次传参 > 环境变量 > 默认值` 三级覆盖；
   - 验证 `affine_capabilities` 永不回显 `affine_token`，且上游异常时返回 `connected: false` + 诊断错误。
5. **安全、会话恢复与错误隔离**：
   - 跨源重定向被拦截且不携带 Token；`CredentialScopeError` 映射为 `CREDENTIAL_SCOPE_VIOLATION`；非回环 `http://` 默认启动拒绝；
   - 启动 `ValidationError`（如非法 `AFFINE_TOKEN` 含换行）绝不在 `stderr` 泄露原始 Token；上游异常/`details`/`warnings` 中的凭据及 `aff_mcp_v1.*` 模式均被脱敏；
   - 上游 `isError: true` 的 NotFound / Auth / 通用错误被准确分类，绝不把报错文案当作文档正文计算哈希；非 JSON 列表文本报 `UPSTREAM_PROTOCOL_ERROR`；
   - 分页循环游标（`c1 -> c1`）与跨页重复 `doc_id` 正确处理；
   - 流式响应超 20 MiB 报 `DOC_TOO_LARGE` 进 `errors[]` 且保留旧指纹不进 `missing`；
   - 并发 4 路读取同时遭遇过期 `Mcp-Session-Id` 404 时仅触发 **1 次**单飞重握手并全部重试成功，不误判 `DOC_NOT_FOUND`；
   - `stdio` 超 4 MiB 无换行输入不 OOM 且不污染下一帧；HTTP 端点校验 `DELETE /mcp` 返回 `405`（经鉴权）、`Content-Type` 415、`Accept` 406、非法 `Origin` 403、非法 Bearer 401、超 4 MiB 请求体 413、非回环地址无 `PLUGIN_ACCESS_TOKEN` 启动 fail-fast。
6. **双传输端到端与门禁**：
   - 真实子进程跑 `affine-sync-mcp --transport stdio` 完成 `initialize → tools/list → affine_diff_sync` 全链路；
   - ASGI 客户端对着 `POST /mcp` 与 `GET /healthz` 完成 Streamable HTTP 全链路；
   - `pytest`、`ruff check`、`mypy --strict` 全部通过。
