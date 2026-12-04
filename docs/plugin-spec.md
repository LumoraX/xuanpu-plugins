# 玄圃独立插件整体规范（xuanpu-plugins v1）

本文定义 `xuanpu-plugins` 仓库中所有独立插件必须遵守的**统一目录结构、参数配置契约、MCP 协议基线、安全与沙盒要求、幂等同步约定及验收门禁**。

---

## 1. 设计原则

1. **进程外彻底解耦**：每个插件都是独立的进程外服务/包，不依赖 `xuanpu` 或 `taifeng` 的任何内部模块；任何符合 MCP 规范的客户端均可直接接入。
2. **契约驱动**：
   - 运行时行为通过 **MCP（Model Context Protocol `2025-03-26`）** 暴露；
   - 用户配置界面通过随包附带的声明式 **`settings.schema.json`** 驱动，宿主无需为单个插件写特化表单代码。
3. **默认只读与无状态**：数据源类插件默认只读、无持久化状态、可水平扩展；所有写操作（如有）必须单独声明并交由宿主闸门裁决。
4. **纵深安全**：默认运行在独立沙盒（硬化 Docker 容器或宿主连接器沙盒）内，严格隔离凭据、出口 Origin 与内存上限。

---

## 2. 标准插件目录模板

每个插件位于 `plugins/<plugin-name>/`（`<plugin-name>` 须满足 `^[a-z][a-z0-9-]{0,62}$`）：

```text
plugins/<plugin-name>/
├── pyproject.toml                  # 独立依赖与脚本入口，不引用仓外私有包
├── README.md                       # 插件用途、参数表、本地运行与沙盒部署指南
├── settings.schema.json            # 声明式用户配置 Schema（JSON Schema Draft 2020-12）
├── xuanpu.connector.example.yaml   # 接入玄圃 spec.connectors 的参考片段（合规样例）
├── Dockerfile                      # 硬化独立容器沙盒镜像
├── compose.sandbox.yml             # 独立容器沙盒运行样例
├── src/<package_name>/
│   ├── __init__.py
│   ├── config.py                   # 唯一允许读环境变量的模块（from_env + 严格校验）
│   ├── errors.py                   # 结构化错误码与异常体系
│   ├── redaction.py                # 按值脱敏器
│   ├── ...                         # 核心业务/上游适配/纯计算模块
│   ├── mcp_server.py               # MCP JSON-RPC 2.0 路由与工具校验
│   ├── transports/
│   │   ├── stdio.py                # 有界分块读写的 stdio 传输
│   │   └── http.py                 # Streamable HTTP 传输（POST /mcp + GET /healthz）
│   └── cli.py                      # 统一入口（--transport stdio|http）
└── tests/                          # 单元测试 + 内置假上游端到端集成测试
```

---

## 3. 参数与设置规范（`settings.schema.json`）

为了让宿主（如玄圃插件 Settings 页面）在添加插件后自动生成配置表单并正确分流普通配置与敏感凭据，每个插件根目录**必须**提供 `settings.schema.json`。

### 3.1 顶层结构要求
- `$schema`：固定为 `"https://json-schema.org/draft/2020-12/schema"`。
- `type`：`"object"`，`additionalProperties: false`。
- `title` / `description`：描述插件设置用途。
- `required`：显式列出必填参数名。

### 3.2 字段级必填扩展属性
`properties` 中的每个字段除标准 JSON Schema 类型与范围校验（`type`、`minimum`/`maximum`、`minLength`/`maxLength`、`pattern`、`default`）外，**必须**携带以下扩展键：

| 扩展键 | 类型 | 必填 | 含义 |
| --- | --- | --- | --- |
| `x-label` | `{"zh-CN": str, "en-US": str}` | 是 | 设置页面字段显示名（中英双语） |
| `x-description` | `{"zh-CN": str, "en-US": str}` | 是 | 设置页面字段帮助说明（中英双语） |
| `x-env` | `str`（`^[A-Z][A-Z0-9_]{0,127}$`） | 是 | 注入到插件沙盒的环境变量名 |
| `x-secret` | `bool` | 是 | 是否为敏感凭据（Token、API Key、密码等） |
| `x-group` | `str`（可选，如 `"connection"` / `"sync"` / `"advanced"`） | 否 | 供宿主在设置页分组折叠展示 |
| `x-pattern-message` | `{"zh-CN": str, "en-US": str}` | 声明 `pattern` 时推荐 | 正则校验失败时展示给用户的人类可读提示（避免直接暴露正则源码） |

### 3.3 支持的字段类型、语义格式与正则规则（前后端双端强校验）

宿主渲染插件 Settings 表单与后端落盘保存时，**必须前后端一致执行**以下类型、格式、范围与正则校验：

| JSON Schema 定义 | 前端控件与输入限制 | 双端校验规则 |
| --- | --- | --- |
| `type: "integer"` | `<input type="number" step="1" inputmode="numeric">` | 严格整数（拒绝非数字字符串与小数），校验 `minimum` / `maximum` / `multipleOf` |
| `type: "number"` | `<input type="number" step="any" inputmode="decimal">` | 严格有限数值（拒绝非数字字符串、`NaN`/`Infinity`），校验 `minimum` / `maximum` |
| `type: "boolean"` | 复选框（必填）或三态下拉（选填） | 严格布尔值 |
| `type: "string"`（无 `enum`） | 文本或 `x-secret: true` 时 `type="password"` | 校验 `minLength` / `maxLength`、`format`、`pattern` |
| `type: "string"` + `enum` | `<select>` 下拉框 | 仅允许命中枚举值 |
| `type: "array"` + `items.enum` | `<select multiple>` 多选 | 仅允许数组且每项命中枚举，校验 `minItems` / `maxItems` / `uniqueItems` |
| `format: "email"` | `<input type="email">` | 严格邮箱格式（含 `@` 与合法域名，拒收普通文本与空白） |
| `format: "uri"` | `<input type="url">` | 合法 `http://` / `https://` URI，含主机名、无空白控制字符 |
| `format: "hostname"` / `"ipv4"` / `"uuid"` / `"date"` / `"date-time"` | 对应原生控件（`date` / `datetime-local` / `text`） | 按 RFC/ISO 标准格式校验 |
| `pattern` | 浏览器与前端 JS 实时校验 + 后端 Python `re` 复核 | 须为 **ECMA-262 与 Python `re` 交集的安全正则**（禁止反向引用、零宽断言及嵌套量词 ReDoS）；不匹配时优先展示 `x-pattern-message` |

### 3.4 敏感字段强制规则
凡 `x-secret: true` 的字段：
1. 必须同时声明标准 JSON Schema 属性 `"writeOnly": true`；
2. 宿主必须存入加密密钥保管库（如 `SecretVault`），UI 只允许覆盖写入、禁止回显明文；
3. 插件内部必须用 `pydantic.SecretStr` 承载，禁止出现在日志、异常消息、工具错误 `details`、`warnings` 及能力探活响应中（探活仅可返回 `<field>_configured: true|false`）。

### 3.5 配置覆盖优先级
当某个参数（如 `min_quiet_seconds`、`max_docs`）既在 `settings.schema.json` 声明，又允许在单次 MCP 工具调用中按需覆盖时，必须遵守统一三级优先级：
1. **单次工具调用显式传参**（例如手动触发「立即同步」传 `min_quiet_seconds=0`）；
2. **运行时注入设置**（`x-env` 环境变量，来自宿主插件 Settings）；
3. **Schema 声明的默认值**。

超出硬顶或类型不合法的显式入参一律返回 JSON-RPC `-32602`，禁止静默截断或回退默认值。

### 3.6 运维部署级变量（不进 `settings.schema.json`）
监听地址、端口、容器访问密钥等基础设施变量由部署编排层注入，不暴露给普通业务设置表单：
- `PLUGIN_HOST`（默认 `127.0.0.1`）
- `PLUGIN_PORT`（默认 `8765`）
- `PLUGIN_ACCESS_TOKEN`（HTTP 下游访问 Bearer 密钥；**非回环地址监听时必填，缺省须启动即 fail-fast**）
- `PLUGIN_ALLOWED_ORIGINS`（逗号分隔的允许浏览器 `Origin` 白名单，防 DNS rebinding）
- `PLUGIN_MAX_REQUEST_BYTES`（默认 `4 MiB`）

---

## 4. MCP 协议与双传输规范

### 4.1 协议版本与方法
- 支持 MCP **`2025-03-26`**（向下兼容 `2024-11-05`）。
- 必须实现：`initialize`、`notifications/initialized`、`ping`、`tools/list`、`tools/call`。
- 每个工具必须提供严格 JSON Schema `inputSchema` 与准确 `annotations`（`readOnlyHint`、`destructiveHint`、`idempotentHint`、`openWorldHint`）。
- 建议每个插件提供 `<prefix>_capabilities` 诊断探活工具：即便上游不可达或鉴权失败，也以 `isError: false` 返回 `{"connected": false, "error": {...}, "effective_settings": {...}}`，便于宿主设置页「测试连接」。

### 4.2 `tools/call` 统一响应信封
- **成功**：
  ```json
  {
    "content": [{"type": "text", "text": "<compact JSON>"}],
    "structuredContent": {},
    "isError": false
  }
  ```
- **工具级业务错误**：
  ```json
  {
    "content": [{"type": "text", "text": "<compact JSON>"}],
    "structuredContent": {
      "error": {
        "code": "ERROR_CODE",
        "message": "人类可读脱敏说明",
        "retryable": false,
        "details": {}
      }
    },
    "isError": true
  }
  ```
- **协议级参数错误**：返回标准 JSON-RPC `error`（`-32602` 参数非法、`-32600` 请求非法、`-32700` JSON 解析错误）。

### 4.3 双传输要求
- **`stdio`（`--transport stdio`）**：
  - 使用**有界分块读取**（单帧上限 4 MiB），严禁调用无界 `readline()`；超限行须进入丢弃模式直至下一个 `\n` 并返回 `-32600`，避免 OOM 与帧污染；
  - 所有脱敏日志只写 `stderr`，`stdout` 严格只输出合法 JSON-RPC 单行报文。
- **`Streamable HTTP`（`--transport http`）**：
  - `POST /mcp`、`GET /mcp`、`DELETE /mcp` 统一先经 `Origin` 白名单校验（未命中 `403`）与 `PLUGIN_ACCESS_TOKEN` 常量时间校验（`hmac.compare_digest`，失败 `401`）；
  - `POST /mcp` 须校验 `Content-Type` 为 `application/json`（否则 `415`）、`Accept` 兼容（不兼容 `406`）、`MCP-Protocol-Version` 合法（不支持 `400`），并在 `Content-Length` 与流式读体两处同时限制 `PLUGIN_MAX_REQUEST_BYTES`（超限 `413`）；通知回 `202`，请求回 `200` + `MCP-Protocol-Version` 头；
  - 纯无状态插件的 `GET /mcp` 与 `DELETE /mcp` 经鉴权后返回 `405 Method Not Allowed`（带 `Allow: POST`）；
  - `GET /healthz` 返回 `200 OK` 与最小健康 JSON（不含任何凭据或上游敏感信息）。

---

## 5. 单向幂等同步通用约定（数据源类插件）

凡提供单向同步能力的数据源插件，推荐统一遵守以下不变量：
1. **无状态与透传不变量**：同步状态（`known_hashes` / 扩展指纹 `next_fingerprints` / `pending_hashes`）由调用方持有并透传；本次未触及的条目必须在输出中原样保留，绝不静默丢弃。
2. **输出类型一致**：`next_hashes` 恒为纯 `dict[str, str]`；需要元数据哈希或长度差值时，通过独立字段 `next_fingerprints` 统一承载扩展对象。
3. **编辑冷静期（Debounce）**：针对可实时编辑的文档源，支持 `min_quiet_seconds`（默认如 `300` 秒，`0` 为立即同步）；冷静期内的变更归入 `deferred`，不推送给下游分析。
4. **错误隔离与防误删**：
   - 单条记录读取失败只进 `errors[]`，在 `next_hashes`/`next_fingerprints` 中保留旧指纹，绝不归入 `missing`；
   - 分页或上限截断时显式返回 `truncated: true`，截断情况下禁止用差集推算 `missing`；
   - 插件只报告 `missing`，不替调用方决定删除策略。
5. **输入规模有界**：对调用方传入的 `known_hashes` / `pending_hashes` 设合理上限（如各 ≤ 10,000 条）防状态放大与 OOM。

---

## 6. 安全与独立沙盒基线

1. **配置防泄密**：配置模型必须启用 `ConfigDict(extra="forbid", hide_input_in_errors=True)`；启动失败输出脱敏 JSON 至 `stderr` 并以退出码 `2` 快速失败（fail-fast）。
2. **凭据按值脱敏**：`Redactor` 覆盖所有已配置密钥（含 URL 编码形态）、忽略大小写的 `Authorization: Bearer ...` 与厂商前缀模式；作用于日志、异常、错误 `details` 与 `warnings`。
3. **严格出网控制**：
   - 上游客户端强制 `follow_redirects=False, trust_env=False`；
   - 仅向配置好的精确 Origin 注入认证头，跨源请求抛出 `CREDENTIAL_SCOPE_VIOLATION`，3xx 重定向抛出 `UPSTREAM_REDIRECT_BLOCKED`；
   - 仅回环地址默认允许 `http://`，非回环 `http://` 必须显式运维开关放行。
4. **流式体积上限与并发限流**：响应体必须流式计数截断（如单文档 20 MiB），批量拉取受 `anyio.Semaphore` 限流且可取消。
5. **硬化容器镜像（`Dockerfile` + `compose.sandbox.yml`）**：
   - 多阶段构建、最小运行镜像、非 root 用户（UID ≥ 10000）；
   - `read_only: true`、`cap_drop: ["ALL"]`、`security_opt: ["no-new-privileges:true"]`、无宿主机卷挂载、明确 `mem_limit` / `cpus` / `pids_limit`。

---

## 7. 与 `xuanpu/v1` 清单的对接约定

在 `xuanpu` 平台支持通用插件 `settings.schema.json` 自动渲染之前，各插件提供的 `xuanpu.connector.example.yaml` 必须严格遵守 `xuanpu/v1` 现行校验规则：
- `settings.schema.json` 保持为独立伴生文件，不写入 `xuanpu.yaml`（`PackageManifest` 开启 `extra="forbid"`）；
- `transport: stdio` 仅声明 `command` 与 `env`（`EnvValue.value` 必须为带引号的字符串，如 `"300"`；密钥名须小写连字符 `^[a-z][a-z0-9-]{0,62}$`）；
- `transport: remote` 仅声明 `url`（示例使用 `https://`）、`auth`（`bearer` / `header`）与合适的 `timeoutSeconds`（批量同步建议 `180`），不得写 `command` / `env`；
- 同一份样例不得出现重名连接器；只读工具全部显式声明 `effect: read`。

---

## 8. 测试与 CI 门禁要求

每个插件必须在离线环境下（无真实外部账号/外网）独立通过以下全部门禁：
1. **静态检查**：`ruff check` 与 `mypy --strict` 零报错；
2. **Schema 自检**：单测校验 `settings.schema.json` 合法且所有必填扩展字段完备；
3. **安全测试**：覆盖启动期报错不泄密、跨源/重定向拦截、非回环 `http://` 拒绝、按值脱敏、HTTP 鉴权 `401` / `Origin` `403` / 超大请求体 `413` / `stdio` 超长行防 OOM；
4. **端到端集成测试**：内置轻量假上游服务，覆盖 `stdio` 真实子进程与 `Streamable HTTP` 全链路；
5. **容器构建检查**：CI 验证 `docker build` 成功且容器以非 root 用户启动并通过 `/healthz`。
