# AFFiNE 单向幂等同步 MCP 插件设计规格

- 日期：2026-12-04
- 仓库：`xuanpu-plugins`（独立插件集合仓，路径 `plugins/affine-sync/`）
- 状态：Draft（待审阅）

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
        ├── xuanpu.yaml                     # 玄圃连接器接入模板（stdio / remote）
        ├── Dockerfile                      # 硬化独立容器沙盒镜像
        ├── compose.sandbox.yml             # 独立沙盒部署样例
        ├── src/
        │   └── affine_sync/
        │       ├── __init__.py
        │       ├── config.py               # 配置模型、Origin 校验与环境变量加载边界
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
            ├── fake_affine_mcp.py          # 可配置上游假 AFFiNE MCP（JSON/SSE、多能力模式）
            ├── test_config_and_security.py # 配置校验、同源守卫、重定向拒绝、按值脱敏
            ├── test_idempotency.py         # 规范化、SHA-256、冷静期防抖（有/无 updated_at）
            ├── test_discovery.py           # 上游能力探测与 4 种发现模式/降级报错
            └── test_e2e_mcp.py             # 真实 stdio 子进程 + HTTP ASGI 端到端幂等测试
```

### 2.3 模块依赖约束
- `idempotency.py`、`errors.py`、`redaction.py` 为纯计算模块，严禁依赖任何网络或文件系统 IO。
- 业务模块禁止散落 `os.getenv`；仅 `config.py` 中的 `AffineSyncConfig.from_env()` 在进程启动入口统一读取环境变量并注入各组件。
- 所有模块顶部统一 `from __future__ import annotations`，通过 `mypy --strict` 与 `ruff` 检查。

---

## 3. 插件设置契约（`settings.schema.json`）

为了让宿主（如玄圃插件管理页面）在添加插件后自动渲染设置界面，并将普通配置与敏感凭据分流存储，插件根目录下随包提供标准 JSON Schema（Draft 2020-12）文件 `settings.schema.json`。

### 3.1 字段定义

| 字段名 | JSON 类型 | 校验约束 | 默认值 | `x-env` | `x-secret` / `writeOnly` | 说明 |
| --- | --- | --- | --- | --- | --- | --- |
| `affine_base_url` | `string` | 必填，`https://` 或开发 `http://`，无用户名/口令、无空白与控制字符 | — | `AFFINE_BASE_URL` | `false` | AFFiNE 实例根地址（如 `https://app.affine.pro` 或自托管域名） |
| `workspace_id` | `string` | 必填，`^[A-Za-z0-9_-]{1,128}$` | — | `AFFINE_WORKSPACE_ID` | `false` | 要同步的 AFFiNE Workspace ID |
| `affine_token` | `string` | 必填，非空（最长 4096 字符） | — | `AFFINE_TOKEN` | **`true`** | AFFiNE MCP Bearer Token（`aff_mcp_v1.*`）；宿主存进 `SecretVault`，界面只写不回显 |
| `min_quiet_seconds` | `integer` | `0 <= v <= 86400` | `300` | `AFFINE_MIN_QUIET_SECONDS` | `false` | 编辑冷静期（秒）：文档最后修改未满此时长则暂缓同步；`0` 表示立即同步 |
| `max_docs` | `integer` | `1 <= v <= 500` | `100` | `AFFINE_MAX_DOCS` | `false` | 单次 `affine_diff_sync` 最多拉取的文档数 |
| `timeout_seconds` | `integer` | `5 <= v <= 120` | `30` | `AFFINE_TIMEOUT_SECONDS` | `false` | 单次上游 MCP 请求超时（秒） |
| `concurrency` | `integer` | `1 <= v <= 16` | `4` | `AFFINE_CONCURRENCY` | `false` | 拉取文档正文的并发上限 |

### 3.2 自定义扩展属性约定（供子项目 2 玄圃宿主通用识别）
每个属性可带标准中英双语展示元数据：
- `x-label`: `{"zh-CN": "...", "en-US": "..."}`
- `x-description`: `{"zh-CN": "...", "en-US": "..."}`
- `x-env`: 映射到插件沙盒环境变量名
- `x-secret`: 布尔值；为 `true` 时同时标 `"writeOnly": true`，宿主必须走 `SecretVault` 加密保存且禁止明文回显。

### 3.3 运行时配置优先级
以 `min_quiet_seconds` 和 `max_docs` 为例，生效优先级严格为：
1. **单次 MCP 工具调用显式参数**（例如用户手动点击「立即同步」时传入 `min_quiet_seconds=0`）；
2. **插件运行时注入配置**（`AFFINE_MIN_QUIET_SECONDS` 等环境变量，即用户在插件 Settings 中修改后的值）；
3. **插件内置默认值**（`min_quiet_seconds=300`、`max_docs=100`）。

对于单次调用显式传参超过安全硬顶（如 `max_docs > 500` 或 `min_quiet_seconds < 0`）的情况，Pydantic 入参校验直接拒绝并返回 `-32602` 参数非法错误，不做静默截断。

---

## 4. MCP 协议与工具契约

### 4.1 协议与双传输规范
- **协议版本**：MCP `2025-03-26`（向下兼容 `2024-11-05` 握手协商）。
- **支持的 JSON-RPC 方法**：`initialize`、`notifications/initialized`、`ping`、`tools/list`、`tools/call`。
- **`stdio` 传输（`transports/stdio.py`）**：按行读取 UTF-8 JSON-RPC 2.0 消息，逐行写出单行 JSON 响应到 `stdout`；全部日志（已脱敏）只写 `stderr`，严禁污染 `stdout`。
- **`Streamable HTTP` 传输（`transports/http.py`）**：
  - `POST /mcp`：接受单个 JSON-RPC 请求或通知；通知返回 `202 Accepted`；请求返回 `application/json` 响应，携带 `MCP-Protocol-Version` 响应头；校验可选的本地服务端 Bearer 访问密钥（`PLUGIN_ACCESS_TOKEN`，配置后强制鉴权，未配置时仅允许监听回环地址 `127.0.0.1` 并在启动日志警告）。
  - `GET /mcp`：返回 `405 Method Not Allowed`（本插件为纯无状态请求-响应模式，不维持服务端推送长连接，符合 MCP Streamable HTTP 规范）。
  - `GET /healthz`：返回 `200 OK` 与 `{"status": "ok", "plugin": "affine-sync", "version": "..."}`（不含任何凭据或上游敏感信息）。

### 4.2 工具定义（全部只读、幂等）
所有工具均声明 MCP `annotations`: `{"readOnlyHint": true, "destructiveHint": false, "idempotentHint": true, "openWorldHint": true}`。

#### 工具 1：`affine_capabilities`
- **用途**：探测上游 AFFiNE MCP 连通性、实际暴露工具/资源集合及当前生效的非敏感插件配置。
- **入参**：无（`{}`）。
- **出参**：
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
    }
  }
  ```

#### 工具 2：`affine_list_docs`
- **用途**：发现当前 Workspace 下的可同步文档摘要清单。
- **入参**：
  - `query: string | null = null`（可选检索词）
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
- **边界规则**：若上游既无文档枚举工具/资源，调用方又未传 `query`，显式返回错误码 `UPSTREAM_LIST_UNSUPPORTED`（附建议参数），绝不返回伪造的空列表。

#### 工具 3：`affine_read_doc`
- **用途**：读取单篇 AFFiNE 文档，返回规范化 Markdown、稳定内容指纹与元数据指纹。
- **入参**：
  - `doc_id: string`（必填，`1..256` 字符，拒绝空白与控制字符）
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
  - `known_hashes: dict[str, str] = {}` — 调用方已落盘文档的 `{doc_id: content_sha256}`（亦兼容传入 `{doc_id: {content_sha256, meta_sha256?, content_length?}}` 扩展形态以便精准判断 `metadata_only` 与 `content_len_delta`）
  - `pending_hashes: dict[str, {sha256: str, first_seen_at: str}] = {}` — 上一轮处于冷静期的候选文档状态（可选）
  - `doc_ids: list[str] | null = null` — 显式指定要检查的文档集合（可选，至多 `max_docs` 个）
  - `query: string | null = null` — 通过上游搜索圈定文档范围（可选）
  - `min_quiet_seconds: int | null = null` — 覆盖插件默认冷静期（`0..86400`，`0` 表示立即同步不等待）
  - `include_content: bool = true` — 为 `false` 时做 dry-run 差异计划，不回传 `markdown` 正文
  - `max_docs: int | null = null` — 覆盖本次单批文档上限（`1..500`）
- **出参**：
  ```json
  {
    "workspace_id": "ws_xxx",
    "discovery_mode": "upstream_list",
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
    "next_pending": {
      "doc_editing": {
        "sha256": "cand...",
        "first_seen_at": "2026-12-04T07:08:30Z"
      }
    },
    "warnings": []
  }
  ```

---

## 5. 上游 AFFiNE MCP 适配与动态探测

### 5.1 上游通信协议（`upstream_mcp.py`）
- 端点：`{affine_base_url}/api/workspaces/{workspace_id}/mcp`
- 请求头：
  - `Content-Type: application/json`
  - `Accept: application/json, text/event-stream`
  - `Authorization: Bearer <affine_token>`（仅在同源校验通过时注入）
  - 握手返回 `Mcp-Session-Id` 时，在后续请求中带回；协商完成后附带 `MCP-Protocol-Version`。
- 响应解析：同时支持单个 `application/json` 响应体和 `text/event-stream` SSE 事件流（读取至与当前请求 `id` 匹配的 JSON-RPC 响应为止）。

### 5.2 动态能力探测（`discovery.py`）
因 AFFiNE 不同版本内置 MCP 暴露的工具名可能存在演进差异，插件按如下顺序探测并映射（结果按上游连接生命周期缓存，出错时主动失效重探）：

1. **枚举能力识别**：
   - 在 `tools/list` 中查找文档列举工具（按规范名优先匹配：`list_docs`、`list_documents`、`get_docs`、`workspace_list_docs`），记录其实际参数名（如 `limit`、`cursor`）。
   - 探测 `resources/list`（若服务端声明 `capabilities.resources`），识别形如 `affine://...` 或带 `docId` 元数据的文档资源。
2. **检索能力识别**：
   - 匹配 `doc_search`、`doc_keyword_search`、`keyword_search`、`search_docs`、`doc_semantic_search` 等工具名及其 `query` 参数名。
3. **读取能力识别**：
   - 匹配 `read_document`、`get_doc`、`read_doc`、`get_document` 及其 ID 参数名（如 `docId`、`doc_id`、`id`）；若上述工具缺失但 `resources/read` 可用，回退到 `resources/read`。
   - 若上游连读取能力都探测不到，显式报错 `UPSTREAM_UNSUPPORTED_CAPABILITY`。

### 5.3 `affine_diff_sync` 的发现范围决策矩阵

| 调用方入参 | 上游具备全量列表 | 实际 `discovery_mode` | 同步目标集合 | 是否计算 `missing` |
| --- | --- | --- | --- | --- |
| 给了 `doc_ids` | 任意 | `explicit_ids` | `doc_ids` 去重保序 | 仅当 `doc_id` 在 `known_hashes` 且读取明确返回 NotFound |
| 给了 `query` | 任意 | `search_query` | 上游搜索结果 ∪ `known_hashes`（上限 `max_docs`） | 仅对读取明确返回 NotFound 的已知文档 |
| 均未给 | 是（工具） | `upstream_list` | 上游列表前 `max_docs` 篇 | 全量拉完（`next_cursor is None`）时，未出现在列表中的 `known_hashes` 归入 `missing`；未拉完时仅对明确 NotFound 判定并附 warning |
| 均未给 | 是（resources） | `upstream_resources` | 同上 | 同上 |
| 均未给 | 否，且 `known_hashes` 非空 | `known_only` | `known_hashes.keys()` | 仅对读取明确返回 NotFound 的文档；并在 `warnings` 明确提示无法自动发现新文档 |
| 均未给 | 否，且 `known_hashes` 为空 | — | 报错 `UPSTREAM_LIST_UNSUPPORTED` | — |

---

## 6. 规范化、内容指纹与编辑冷静期状态机（`idempotency.py`）

### 6.1 规范化与哈希计算（纯函数）
1. **文本规范化** `normalize_markdown(raw: str) -> str`：
   - 剥离 UTF-8 BOM（`\ufeff`）；
   - 将 `\r\n` 和 `\r` 统一转为 `\n`；
   - 去除每行末尾空格与制表符（保留有意义的两个空格硬换行？不——Markdown 中行尾空白抖动是编辑器常见噪音，统一 `rstrip(" \t")` 保证跨客户端零抖动）；
   - 若非空，保证文末恰好一个 `\n`；空文本规范化为 `""`。
2. **内容指纹**：`content_sha256 = hashlib.sha256(normalized.encode("utf-8")).hexdigest()`。
3. **元数据指纹**：对 `{"title": title.strip(), "mode": mode, "tags": sorted(set(tags))}` 做 `json.dumps(..., sort_keys=True, ensure_ascii=False, separators=(",", ":"))` 后取 SHA-256。刻意排除 `fetched_at` 与易变展示字段。

### 6.2 单篇文档差异与冷静期状态机
设当前时间为 `now`（UTC，通过注入的时钟函数获取，便于单测确定性推进时间），生效冷静期 `quiet = effective_min_quiet_seconds`：

1. **情况 A：内容与元数据均未变化**（`doc_id in known_hashes` 且 `content_sha256 == old_content_sha256` 且若提供了 `old_meta_sha256` 也相等）：
   - 归入 `unchanged`；
   - `next_hashes[doc_id] = old_content_sha256`；
   - 从 `next_pending` 中清除 `doc_id`（若之前在 pending 中，说明已改回原状）。
2. **情况 B：有新内容（新建或变更）且 `quiet == 0`**：
   - 直接跳过冷静期，分别归入 `created`（不在 `known_hashes`）或 `updated`（在 `known_hashes`）；
   - 更新 `next_hashes[doc_id] = content_sha256`，从 `next_pending` 清除 `doc_id`。
3. **情况 C：有新内容且 `quiet > 0`**：
   - **路径 C1（上游提供了有效的 `updated_at`）**：
     - 计算 `elapsed = (now - updated_at).total_seconds()`（若上游时钟略快于本机导致 `elapsed < 0`，钳位到 `0`）；
     - 若 `elapsed < quiet`：归入 `deferred`，`retry_after_seconds = ceil(quiet - elapsed)`；`next_hashes` 保留旧值（新建文档不写入 `next_hashes`）；`next_pending[doc_id] = {sha256: content_sha256, first_seen_at: updated_at}`；
     - 若 `elapsed >= quiet`：冷静期已过，晋升入 `created` / `updated`，更新 `next_hashes[doc_id] = content_sha256`，清除 `next_pending[doc_id]`。
   - **路径 C2（上游未提供 `updated_at`）**：
     - 查询 `prev = pending_hashes.get(doc_id)`：
     - 若 `prev` 不存在，或 `prev.sha256 != content_sha256`（说明刚变更或仍在持续编辑）：
       - 归入 `deferred`（`reason = "settling_without_timestamp"`，`retry_after_seconds = quiet`）；
       - `next_pending[doc_id] = {sha256: content_sha256, first_seen_at: now}`；`next_hashes` 保持旧值不变；
     - 若 `prev.sha256 == content_sha256`：
       - 计算 `elapsed = (now - prev.first_seen_at).total_seconds()`；
       - 若 `elapsed < quiet`：继续留在 `deferred`（`retry_after_seconds = ceil(quiet - elapsed)`），保持 `next_pending[doc_id] = prev`；
       - 若 `elapsed >= quiet`：内容已连续稳定满冷静期，晋升入 `created` / `updated`，更新 `next_hashes[doc_id] = content_sha256`，清除 `next_pending[doc_id]`。
4. **情况 D：读取发生非 NotFound 错误**（如超时、5xx）：
   - 收入 `errors[]`；
   - `next_hashes` 与 `next_pending` 严格原样保留该 `doc_id` 的旧记录，**绝不误判为 `missing`**。
5. **情况 E：明确缺失**（NotFound，或全量列表已完整返回且不在列表中）：
   - 仅当 `doc_id in known_hashes` 时归入 `missing`；
   - 从 `next_hashes` 与 `next_pending` 移除 `doc_id`（调用方若选择保留本地副本，可自行忽略 `missing`）。

### 6.3 变更信号标注
对 `updated` 列表中的每篇文档计算：
- `change_kind`：若 `content_sha256 != old_content_sha256` 为 `"content"`；若正文哈希相同仅 `meta_sha256` 变化为 `"metadata_only"`。
- `content_len_delta`：若调用方在 `known_hashes` 扩展形态里提供了 `old_content_length`，返回 `len(normalized) - old_content_length`，否则为 `null`。

---

## 7. 安全边界与独立沙盒硬化

### 7.1 同源凭据守卫与防 SSRF
- `config.py` 解析 `AFFINE_BASE_URL` 并冻结 `expected_origin = (scheme, host.lower(), effective_port)`；拒绝带 `user:pass@`、空白、控制字符或非 `http`/`https` 的 URL。
- `upstream_mcp.py` 强制 `httpx.AsyncClient(follow_redirects=False)`；每次发请求前校验目标 URL 的 Origin 必须完全等于 `expected_origin`，否则直接抛 `CredentialScopeError` 并拒绝发出请求。
- 上游若返回 `3xx` 重定向，不自动跟随，显式报 `UPSTREAM_REDIRECT_BLOCKED`。

### 7.2 凭据按值脱敏（`redaction.py`）
- 持有 `affine_token` 的运行时统一使用 `Redactor(secrets=(token,))` 包装所有日志输出、上游异常消息与工具错误文本。
- 当 `token` 长度 >= 4 时，任意文本中的明文子串（含 URL 编码形态）一律替换为 `[REDACTED]`。

### 7.3 有界资源与取消
- 单篇文档响应上限：`MAX_DOC_BYTES = 20 * 1024 * 1024`（20 MiB），超过后截断或显式报 `DOC_TOO_LARGE`（选择显式报 `DOC_TOO_LARGE` 进 `errors[]`，避免把截断正文误算成错误哈希导致下游覆盖完整文档）。
- 并发控制：使用 `anyio.Semaphore(concurrency)` 限制并发上游读取数；所有网络请求遵守 `timeout_seconds` 且响应任务取消。

### 7.4 独立容器沙盒（`Dockerfile` + `compose.sandbox.yml`）
- 多阶段构建：基于 `python:3.12-slim`，仅安装运行依赖与本插件包，创建非特权用户 `affine`（UID 10001）。
- 运行时安全参数（`compose.sandbox.yml`）：
  - `user: "10001:10001"`
  - `read_only: true`
  - `tmpfs: ["/tmp:noexec,nosuid,size=32m"]`
  - `cap_drop: ["ALL"]`
  - `security_opt: ["no-new-privileges:true"]`
  - `mem_limit: "256m"`、`cpus: "0.5"`、`pids_limit: 64`
  - 无任何宿主机目录挂载；仅通过环境变量或 Docker secrets 注入配置。

### 7.5 玄圃连接器清单模板（`xuanpu.yaml`）
随插件附带一份符合 `xuanpu/v1` 规范的接入清单样例（展示 `transport: stdio` 连接器沙盒和 `transport: remote` 独立容器沙盒两种写法，全部工具显式声明 `effect: read`）。

---

## 8. 错误模型

所有工具级业务错误以结构化 JSON 返回（并在 MCP `tools/call` 结果中按规范设置 `isError: true`）：

| 错误码 | 触发场景 | `retryable` |
| --- | --- | --- |
| `INVALID_CONFIG` | 缺少必填配置、URL 非法、环境变量越界 | `false` |
| `UPSTREAM_AUTH_FAILED` | AFFiNE 返回 401/403（Token 无效、过期或无该 Workspace 权限） | `false` |
| `UPSTREAM_UNAVAILABLE` | 网络不可达、DNS 失败、超时、5xx | `true` |
| `UPSTREAM_REDIRECT_BLOCKED` | 上游返回 3xx 重定向（为保护凭据拒绝跟随） | `false` |
| `UPSTREAM_PROTOCOL_ERROR` | 上游返回非法 JSON-RPC / 坏 SSE 帧 | `false` |
| `UPSTREAM_LIST_UNSUPPORTED` | 上游无全量枚举能力且未提供 `doc_ids`/`query` | `false` |
| `UPSTREAM_UNSUPPORTED_CAPABILITY` | 上游连文档读取能力都不存在 | `false` |
| `DOC_NOT_FOUND` | 指定 `doc_id` 在 AFFiNE 中不存在或无权限 | `false` |
| `DOC_TOO_LARGE` | 单篇文档正文超过 20 MiB 上限 | `false` |

---

## 9. 测试与验收标准

### 9.1 假上游 AFFiNE MCP Server（`tests/fake_affine_mcp.py`）
基于 Starlette/ASGI 实现可编程的假 AFFiNE MCP 端点（可直接挂到 `httpx.ASGITransport` 零端口运行，也可按需绑定回环端口），支持切换：
- 响应格式：`application/json` vs `text/event-stream`（SSE）；
- 上游能力模式：① `list_docs + read_document`、② `resources/list + resources/read`、③ 仅 `doc_search + read_document`；
- 故障注入：401 鉴权失败、302 跨源重定向、单篇超时/500、单篇超大正文、文档内容实时修改与删除。

### 9.2 验收用例矩阵
1. **规范化与严格幂等性**：CRLF/行尾空格/BOM 变化不产生假变更；同一文档连续两次 `affine_diff_sync`，首轮进 `created`，次轮进 `unchanged` 且 `next_hashes` 完全一致。
2. **编辑冷静期防抖**：
   - 有 `updated_at`：未满 `min_quiet_seconds` 归入 `deferred`（含 `retry_after_seconds`），推进虚拟时钟满冷静期后晋升入 `updated`；
   - 无 `updated_at`：首轮进 `deferred` 并写 `next_pending`；中途内容继续变化则重置计时继续 `deferred`；连续稳定满冷静期后晋升入 `updated` 并清 `next_pending`；
   - 显式传 `min_quiet_seconds=0` 立即跳过冷静期同步。
3. **配置优先级与 Settings Schema**：
   - 校验 `settings.schema.json` 为合法 JSON Schema Draft 2020-12，包含 `affine_base_url`、`workspace_id`、`affine_token`（`x-secret: true` + `writeOnly: true`）、`min_quiet_seconds` 等字段；
   - 验证 `单次传参 > 环境变量 > 默认值` 三级覆盖；
   - 验证 `affine_capabilities` 永不回显 `affine_token`。
4. **安全与错误隔离**：
   - 跨源重定向被拦截且不携带 Token；
   - 上游异常文本中刻意包含 Token 时被完整脱敏；
   - 单篇读取 500 或超 20 MiB 时只进 `errors[]`，其余文档正常完成，且失败文档保留旧哈希不进 `missing`。
5. **双传输端到端**：
   - 真实子进程跑 `affine-sync-mcp --transport stdio` 完成 `initialize → tools/list → affine_diff_sync` 全链路；
   - ASGI 客户端对着 `POST /mcp` 与 `GET /healthz` 完成 Streamable HTTP 全链路与访问鉴权验证。
6. **门禁全绿**：`pytest`、`ruff check`、`mypy --strict` 全部通过。
