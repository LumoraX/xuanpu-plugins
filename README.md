# xuanpu-plugins（玄圃官方插件生态仓）

`xuanpu-plugins` 是独立于 `xuanpu` 平台内核的**进程外标准插件集合仓**，集中维护遵循统一规范的数据源、同步器与外部工具 MCP 插件。

每个插件都是完全独立、零耦合 `xuanpu` 内部实现的可运行包，支持在**独立硬化容器沙盒**（Streamable HTTP `POST /mcp`）或**玄圃连接器沙盒**（`stdio`）中运行，也可被任意支持 MCP（Model Context Protocol）的客户端直接消费。

## 仓库结构

```text
xuanpu-plugins/
├── README.md
├── AGENTS.md                        # 插件仓工程协作与编写规范
├── docs/
│   ├── plugin-spec.md               # 玄圃独立插件整体规范（参数、协议、安全、沙盒、验收）
│   └── superpowers/
│       └── specs/                   # 单个插件的设计规格文档
│           └── 2026-12-04-affine-sync-mcp-plugin-design.md
└── plugins/
    └── <plugin-name>/               # 每个插件独立目录、独立 pyproject.toml 与 Dockerfile
        ├── pyproject.toml
        ├── settings.schema.json     # 声明式设置契约（供宿主自动渲染 Settings 表单）
        ├── xuanpu.connector.example.yaml
        ├── Dockerfile
        ├── compose.sandbox.yml
        ├── src/
        └── tests/
```

## 插件清单

| 插件 | 目录 | 形态 | 状态 | 设计规格 |
| --- | --- | --- | --- | --- |
| `affine-sync` | `plugins/affine-sync/` | 只读单向幂等同步 MCP 数据源（桥接 AFFiNE 官方 MCP） | 可用（v0.1.0） | [AFFiNE 同步插件规格](docs/superpowers/specs/2026-12-04-affine-sync-mcp-plugin-design.md) |

## 文档导航

- **[整体插件规范](docs/plugin-spec.md)**：插件边界、目录模板、`settings.schema.json` 参数规范、MCP 双传输与信封格式、独立沙盒安全基线、幂等与错误模型、验收门禁。
- **[工程协作约定](AGENTS.md)**：代码风格、静态检查、禁止项与提交前完成定义。
