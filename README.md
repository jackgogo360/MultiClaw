# MultiClaw

<img src="multiclaw.png" alt="MultiClaw 标志" width="50%" />

MultiClaw 是一个面向单机部署的多租户 AI Agent 运行时，提供工具调用、MCP、可恢复工作流、租户级 Secret 和 Web 管理界面。

> **项目状态：** 当前版本为 `0.1.0`，仍处于开发阶段，尚未正式发布。API、配置和数据模型可能在后续版本中调整，请勿把当前版本直接用于关键生产负载。

![MultiClaw 核心能力：多 Agent 与自动化、持久执行与知识库、上下文与隔离交付、租户安全与治理](docs/assets/multiclaw-capabilities.png)

## 核心能力

- **多模型路由与上下文工程**：支持请求级/会话级模型切换与 `fallback_models` 自动降级、Prompt Caching 及按模型用量/费用统计；支持工作区自定义系统指令（`custom_instructions`）、`AGENTS.md`/`CLAUDE.md` 项目规则查看、`/` Prompt 模板、`@` 精细引用（工作区文件行范围、知识库文档、Skill）与 `data-context-recall` 召回溯源。
- **长期记忆与 Hybrid RAG 知识库**：支持会话长期记忆自动提炼、冲突消解与去重；内置 PDF、DOCX、HTML、CSV/TSV、JSON、Markdown 与代码解析，支持工作区 SHA-256 增量同步/清理、单文档删除以及中英文 BM25 + 向量 RRF 混合检索与行号 Citation。
- **持久化工作流与 Durable Plans**：通过租约、fencing token、CAS 与检查点持久化工作流状态；支持版本化 DAG 计划先审核后按依赖执行、后台任务重连与补充指令、Run Trace 时间线回放及安全检查点 Fork。
- **多 Agent 协作与自动化**：可选的[独立子 Agent 与 2–6 人 Agent Team](docs/collaboration.md)支持持久化分派、任务依赖与成员消息、Git worktree 隔离写入和 Diff/digest 审阅确认交付；内置 Cron / 一次性定时触发器、HMAC-SHA256 防重放入站 Webhook，以及 Slack、Discord、飞书、企微等出站通知渠道。
- **Web 工作台与双库隔离**：提供 React 19 / assistant-ui 控制台（引导起步卡片、浮动输入区、双栏 9 栏设置中心与内置中英操作手册）、只读工作区文件浏览器与 Git Diff 视图、会话全文搜索与 Markdown/JSON 导出；通过 `tenant_id`、`workspace_id`、`session_id` 和 `run_id` 严密隔离，以同一套 SQLAlchemy / Alembic 边界支持 SQLite 与 Oracle MySQL 8。
- **租户安全与多后端沙箱**：AES-256-GCM envelope 加密租户密钥（API 永不返回明文 Secret）；支持声明式工具权限规则（`allow`/`deny`/`ask`）与不可绕过安全底线（`.git`/`.env*`/外链拦截），并支持 macOS Seatbelt、Linux `nsjail` 与 Docker/Podman 容器沙箱 + SSRF 域名白名单出站代理。
- **可观测性与回归评测**：内置 Prometheus `/metrics`、OTLP 异步导出、Playwright 前端 E2E 测试，以及覆盖 6 个套件 17 个场景的离线/在线 Agent Eval Harness。

## 支持范围

| 项目 | 当前支持范围 |
|---|---|
| Python | `>=3.12` |
| Node.js | CI 使用 Node.js 22；前端开发建议保持一致 |
| 数据库 | SQLite；Oracle MySQL 主版本 8，最低 `8.0.36`（支持 commercial 版本标识） |
| macOS 沙箱 | Seatbelt（`sandbox-exec`） |
| Linux 沙箱 | `nsjail` 或容器沙箱（Docker / Podman + 域名白名单出站代理） |
| 部署拓扑 | 单进程、单机 `standalone`；不支持多副本集群 |

## 快速开始

以下命令在仓库根目录执行，使用一个全新的显式 SQLite 文件，避免误用旧开发数据库。

### 1. 安装依赖

```bash
uv sync
cd frontend
npm ci
cd ..
```

### 2. 创建仅供当前终端使用的开发密钥

```bash
export MULTICLAW_AUTH_JWT_SIGNING_KEY="$(uv run python -c 'import secrets; print(secrets.token_urlsafe(48))')"
export MULTICLAW_SECRETS_KEYRING_B64="$(uv run python -c 'import base64,json,secrets; payload={"active_key_version":1,"keys":{"1":base64.b64encode(secrets.token_bytes(32)).decode()}}; print(base64.b64encode(json.dumps(payload).encode()).decode())')"
export MULTICLAW_EMAIL__PROVIDER=brevo
export MULTICLAW_BREVO__MOCK=true
```

这些值只存在于当前 shell。mock 邮件模式只跳过邮件发送，不会在接口或页面显示验证码，因此可以验证启动和健康状态，但不能完成交互式登录。需要登录时，请按[配置参考](docs/configuration.md#邮件提供商emailbrevoresend)配置真实 Brevo 或 Resend 提供商。

> 生产环境必须从受控环境变量或权限为 `0600` 的文件注入稳定密钥；不要在每次启动时重新生成，不要提交到 Git，也不要同时配置同一密钥的环境变量与文件来源。

### 3. 初始化 SQLite

```bash
mkdir -p data
export MULTICLAW_DATABASE__DRIVER=sqlite
export MULTICLAW_DATABASE__URL=sqlite+aiosqlite:///data/multiclaw-dev.db
uv run multiclaw db upgrade
uv run multiclaw db check
```

`db upgrade` 显式迁移到 Alembic `head`，`db check` 确认数据库 revision 与代码一致。应用启动不会自动替你迁移数据库。

### 4. 启动后端和前端

终端一：

```bash
uv run uvicorn multiclaw.server:app --host 127.0.0.1 --port 15800 --reload
```

终端二：

```bash
cd frontend
npm run dev
```

常用入口：

- Web 界面：<http://127.0.0.1:5173>
- 后端：<http://127.0.0.1:15800>
- OpenAPI UI（需先完成登录）：<http://127.0.0.1:15800/docs>
- 存活检查：<http://127.0.0.1:15800/api/health/live>
- 就绪检查：<http://127.0.0.1:15800/api/health/ready>

也可以运行 `./start.sh`，但它只是 macOS 风格的开发便利脚本：会终止占用 `15800`/`5173` 的现有进程、把两个服务绑定到 `0.0.0.0`、尝试打开浏览器并持续跟踪后端日志。它不是生产服务管理器；多人共享主机或端口上已有重要进程时不要使用。

更完整的首次启动、真实邮件配置和停止步骤见[入门指南](docs/getting-started.md)。

## 使用计划执行

仓库的 `multiclaw.toml` 设置 `planning.enabled=true`、`planning.default_mode="never"`，普通消息保持直接聊天。完成登录并配置模型凭据后，可发送带 `plan:` 前缀的请求，例如：

```text
plan: 检查项目文档，列出需要更新的内容并提出修改建议
```

前端会显示计划卡片；审核步骤后选择批准、拒绝或填写反馈请求修订。批准计划后，具体工具仍可能需要单独审批。`planning.enabled=false` 会关闭计划功能，显式计划请求将失败。模式、恢复边界和操作说明见 [Durable Plans 指南](docs/durable-plans.md)。

## 架构概览

![MultiClaw 分层架构：交互层、接口与观测、Agent 编排、工具与治理、持久化与执行](docs/assets/multiclaw-architecture.svg)

由 Web 交互到持久化与沙箱执行分为五层，租户作用域、权限底线和事件/渠道通知贯穿各层。独立成员使用自己的 Run，Writer 的 worktree 改动必须经过审阅确认后才应用到主项目；SQLite 与 MySQL 是二选一的部署后端。

<details>
<summary>查看文本版架构图</summary>

```mermaid
flowchart LR
    Browser[浏览器 / React 19 + assistant-ui] --> API[FastAPI / Auth / HMAC / Metrics]
    API --> Context[TenantContext]
    Context --> UOW[TenantUnitOfWork]
    Context --> Pool[RuntimePool · 模型降级 / 缓存]
    Context --> Triggers[Triggers / Webhooks / Channels]
    UOW --> DB[(SQLite / MySQL 8)]
    Pool --> Workflow[Workflow / Trace / Fork]
    Pool --> Knowledge[Memory & Hybrid RAG]
    Pool --> Governance[声明式权限 · Secret · 沙箱/代理]
    Pool --> Events[EventRouter / SSE]
    Workflow --> DB
    Knowledge --> DB
    Triggers --> DB
    Context --> Collaboration[CollaborationService / Team]
    Collaboration --> Members[独立成员 Run]
    Collaboration --> DB
    Members --> Isolated[Git worktree / 原生或容器沙箱]
    Isolated -->|Diff + digest 审阅确认| Project[主项目]
```

</details>

认证成功后，服务端从用户的默认工作区构造租户上下文；仓储、运行时、知识库、触发器、工作流和事件订阅都使用该上下文缩小作用域。完整的不变量、故障恢复和数据生命周期见[架构说明](docs/architecture.md)。

## 文档导航

| 主题 | 文档 |
|---|---|
| 首次启动 | [入门指南](docs/getting-started.md) |
| 控制台操作 | [Web 控制台操作手册](docs/user-manual.md) |
| 架构与模块 | [架构说明](docs/architecture.md) |
| 配置与密钥 | [配置参考](docs/configuration.md) |
| 开发流程 | [开发指南](docs/development.md) |
| 计划执行与审核 | [Durable Plans 指南](docs/durable-plans.md) |
| HTTP / SSE | [API 概览](docs/api.md) |
| 测试矩阵 | [测试指南](docs/testing.md) |
| 安全边界 | [安全模型](docs/security-model.md) |
| 部署与运维 | [部署指南](docs/deployment.md) · [多租户运维](docs/multi-tenant-operations.md) |
| 问题定位 | [故障排查](docs/troubleshooting.md) |
| 全部文档 | [文档索引](docs/README.md) |

## 验证

```bash
uv run python scripts/check_docs.py
uv run python scripts/run_evals.py --mode offline
uv run pytest -q
cd frontend
npm run lint
npm run build
npm run test:e2e
```

MySQL、原生沙箱和在线评测模式需要额外环境，具体门禁和跳过语义见[测试指南](docs/testing.md)。

## 参与贡献

提交改动前请阅读 [CONTRIBUTING.md](CONTRIBUTING.md)。它说明了分支、提交、Lore trailer、测试证据和 Pull Request 要求。

## 安全

公开问题不得包含未披露漏洞或凭据。安全报告流程见 [SECURITY.md](SECURITY.md)，实现侧信任边界见[安全模型](docs/security-model.md)。

## 许可证

本项目采用 [Apache License 2.0](LICENSE)。

## 当前限制

- 仅支持单机 `standalone`，不提供跨进程运行时协调、集群 leader election 或共享 SSE 总线。
- 每个用户当前绑定一个默认工作区，不提供工作区切换或平台超级管理员能力。
- 单个 run 内的工具执行保持串行；只读工具的并行调度属于受限选项。
- Secret 使用部署 keyring，不集成 KMS、Vault 或平台托管密钥服务。
- Linux 沙箱需要部署方提供 `nsjail` 或容器运行时（Docker / Podman）；开发不安全模式（`host_unsafe_dev_only`）不能视为生产替代方案。
