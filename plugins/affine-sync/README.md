# affine-sync（AFFiNE 单向幂等同步 MCP 数据源插件）

独立、无状态、只读的 MCP 数据源插件，桥接 AFFiNE 官方内置 MCP（`POST /api/workspaces/{workspace_id}/mcp`），提供：

- **动态能力探测**（`affine_capabilities`）：自动适配不同版本 AFFiNE MCP 的枚举、检索与读取工具；
- **文档发现与读取**（`affine_list_docs` / `affine_read_doc`）：输出规范化 Markdown、稳定 `content_sha256` 与 `meta_sha256`；
- **单向幂等增量同步 + 编辑冷静期防抖**（`affine_diff_sync`）：接收调用方透传的 `known_hashes` 与 `pending_hashes`，精准输出 `created / updated / unchanged / deferred / missing / errors` 及下轮状态快照 `next_hashes / next_fingerprints / next_pending`；
- **声明式设置契约**（`settings.schema.json`）：支持宿主自动渲染 `affine_base_url`、`workspace_id`、`affine_token`（敏感凭据）与 `min_quiet_seconds` 等可编辑配置。

详细规格见 [2026-12-04-affine-sync-mcp-plugin-design.md](../../docs/superpowers/specs/2026-12-04-affine-sync-mcp-plugin-design.md)。

## 快速启动

### 1. 本地 `stdio` 模式（供连接器沙盒或本机 MCP 客户端）

```bash
export AFFINE_BASE_URL="https://app.affine.pro"
export AFFINE_WORKSPACE_ID="ws_example"
export AFFINE_TOKEN="aff_mcp_v1.your-token"
export AFFINE_MIN_QUIET_SECONDS="300"

uv run affine-sync-mcp --transport stdio
```

### 2. Streamable HTTP 模式（独立容器沙盒）

```bash
export AFFINE_BASE_URL="https://app.affine.pro"
export AFFINE_WORKSPACE_ID="ws_example"
export AFFINE_TOKEN="aff_mcp_v1.your-token"
export PLUGIN_ACCESS_TOKEN="replace-with-strong-random-token"

docker compose -f compose.sandbox.yml up --build
```

## 本地测试与门禁

```bash
uv run pytest
uv run ruff check src tests
uv run mypy src tests
```
