# AGENTS.md

`xuanpu-plugins` 仓库的工程协作与编写约定。新增或修改任何插件前，先阅读 [docs/plugin-spec.md](docs/plugin-spec.md)。

## 定位与红线

| # | 红线 | 说明 |
| --- | --- | --- |
| 1 | **零耦合 `xuanpu` 内部** | 插件不得 import `xuanpu` 服务端或 `taifeng` 内核代码；只通过标准 MCP 协议与声明式 `settings.schema.json` 与宿主交互 |
| 2 | **无状态优先** | 数据源与同步类插件默认无状态（由调用方透传游标与指纹），禁止在容器内私自落库，保证多实例、多主人隔离 |
| 3 | **凭据绝不泄密** | 敏感配置使用 `pydantic.SecretStr` + `ConfigDict(hide_input_in_errors=True)`；日志、异常、`details`、`warnings` 与探活响应一律按值脱敏 |
| 4 | **严格同源出网** | 外部 HTTP 客户端一律 `follow_redirects=False, trust_env=False`；发请求前核对精确 Origin，非回环地址默认禁止明文 `http://` |
| 5 | **独立沙盒硬化** | 每个插件必须同时提供硬化 `Dockerfile`（non-root、只读根文件系统、`cap_drop: ALL`）与 `stdio` 入口，资源占用必须有界 |
| 6 | **零 silent fallback** | 不得 `except: pass`、不得在解析失败时静默返回空列表（会导致下游误删）；上游能力不足必须返回明确结构化错误码 |
| 7 | **规范先行** | 新增插件须先在 `docs/superpowers/specs/YYYY-MM-DD-<plugin>-design.md` 写明规格并评审通过，再进入实现 |

## 编写要求

- **Python 版本**：Python 3.12+，所有模块顶部必须写 `from __future__ import annotations`。
- **异步与可取消**：所有网络/子进程 IO 使用 `anyio` / `asyncio` + `httpx.AsyncClient`，禁止同步阻塞 IO；批量操作必须受并发信号量约束且可取消。
- **配置边界**：业务模块禁止直接调用 `os.getenv`；环境变量只在各插件的 `config.py` 启动入口集中读取、校验后通过构造函数注入。
- **纯计算隔离**：规范化、哈希计算、差异状态机、脱敏与错误模型保持纯函数/零 IO，独立单测覆盖。
- **体量控制**：单文件不超过 800 行（警戒 500 行），单函数不超过 80 行，保持单一职责。
- **语言与注释**：文档、中文 docstring（所有 module / class / function 必填）、关键逻辑注释与 commit message 用中文；代码标识符（变量、函数、类、工具名、错误码）用英文。

## 完成定义

每个插件提交或发版前必须满足：
1. 在插件目录内全绿通过：`pytest`、`ruff check`、`mypy --strict`；
2. 校验 `settings.schema.json` 符合 JSON Schema Draft 2020-12 与 [docs/plugin-spec.md](docs/plugin-spec.md) 扩展字段要求；
3. 包含内置假上游（ASGI/mock）的端到端 `stdio` + `Streamable HTTP` 集成测试，不依赖真实外网服务即可完整跑通；
4. 若修改了工具契约或参数 Schema，同步更新 `README.md`、`xuanpu.connector.example.yaml` 与对应规格文档。
