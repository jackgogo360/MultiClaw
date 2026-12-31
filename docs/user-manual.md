# Web 控制台操作手册

本手册面向 MultiClaw Web 控制台的日常使用者与团队管理员，系统介绍从登录、对话与上下文工程、计划审核、文件与 Diff 审阅、多 Agent 协作、自动化配置到 9 栏设置中心的完整操作方法。

前置启动与服务部署请参考[入门指南](getting-started.md)与[配置参考](configuration.md)。

## 1. 界面布局与功能分区

登录进入 MultiClaw 控制台后，界面由左、中、右三部分及顶部工作区工具栏组成：

| 区域 | 主要元素 | 核心用途 |
|---|---|---|
| **左侧边栏** | 品牌栏、`+ New Chat`、会话搜索框、会话列表、底部功能入口（`Automations`、`Settings`、`Manual`）与账号退出 | 新建/切换/搜索/导出/删除会话，快速进入自动化、设置中心与内置操作手册 |
| **顶部工作区栏** | 当前会话标题、运行状态徽标（`Ready` / `Sending` / `Streaming`）、`Export .md`、`Workspace Files`、`Git Diff`、`Preview` | 查看当前运行态，导出 Markdown 对话，一键开关右侧工作区抽屉 |
| **折叠执行条** | `Tasks` 面板、`Agents & teams` 协作面板 | 监控后台长任务进度、查看 Run Trace / 检查点 Fork，创建与审阅子 Agent / Team |
| **主对话区** | 引导卡片（空会话）、消息阅读列、`Context Used` 溯源卡片、计划卡片与工具审批卡片 | 与 Agent 流式协作，审阅结构化执行计划、工具审批与召回依据 |
| **底部浮动输入区** | `@ Add Context`、`/ Commands`、已钉选上下文标签、输入框、模型与计划模式选择器、`Stop` / `Send` | 精确注入文件/文档/Skill 上下文、切换每轮模型与规划模式、发送或中止任务 |
| **右侧抽屉** | `Files`、`Git Diff`、`Preview` 三标签页 | 只读浏览工作区源码并 Pin 行切片、核对 Git Unified Diff、沙箱预览 HTML/SVG/Mermaid |

> 移动端或窄屏视图中，左侧边栏会自动收起为抽屉，点击左上角菜单按钮即可展开。

## 2. 登录认证与账号生命周期

### 邮箱验证码登录

1. 打开控制台（开发默认 <http://127.0.0.1:5173>，单端口托管默认 <http://127.0.0.1:15800>）。
2. 输入接收验证码的邮箱并点击 **Send Code**。
3. 输入收到的 6 位数字验证码（支持直接粘贴 6 位数字自动填充），点击 **Verify**。
4. 验证成功后，服务端自动签发 HttpOnly 会话 Cookie；若是首次登录，会自动创建用户与默认工作区。

> 仅在配置了真实 Brevo 或 Resend 邮件提供商且关闭 `mock=true` 时才会发送验证码；详情见[入门指南](getting-started.md#首次登录)。

### 计划删除与恢复

- 在 **Settings → Deletion** 中输入当前邮箱并点击 **Schedule deletion**，账号会进入 `pending_purge` 宽限期并立即退出常规访问。
- 在宽限期结束（`purge_after`）之前，可在登录页右下角点击 **Recover scheduled deletion**，通过邮箱验证码验证后点击 **Recover account** 恢复账号。

## 3. 对话、上下文工程与分支管理

### 空会话快速上手

新建会话后，主视图会展示 4 张快速起步卡片（**Explore Architecture**、**Plan a Multi-Step Task**、**Query Knowledge Base**、**Review Local Diff**），点击任意卡片即可自动填充对应 Prompt（选择计划卡片会自动切换为 `Plan: Always`）。

### 模型与计划模式切换

在输入区左下角可针对**当前轮次**临时覆盖：

- **Model**：选择已配置模型（未配置对应租户/平台凭据的模型会标示 `needs key`）。默认主模型与安全降级链请在 **Settings → Models** 配置。
- **Planning mode**：
  - `Plan: Auto`：由后端分类器判断复杂任务是否需要生成计划。
  - `Plan: Always`：强制先生成版本化 DAG 计划供审核。
  - `Plan: Direct`：直接进入对话与工具执行。

### `@` 上下文钉选与 `/` 模板命令

- **输入 `@` 或点击 `@ Add Context`**：从工作区文件（`@file:`）、知识库文档（`@doc:`）或已启用 Skill（`@skill:`）中选择目标钉选到本轮上下文，芯片栏会显示预估 Token 数；发送后这些引用会在助手回复上方以 **Context Used** 卡片形式保留溯源记录，点击文件引用可直接在右侧抽屉跳转到对应位置。
- **输入 `/` 或点击 `/ Commands`**：可快速选择 `/plan`（切为显式多步计划）或你在 **Settings → Instructions** 中保存的自定义 `/slash` Prompt 模板与工作区 Skill。

### 消息操作与无损分支

鼠标悬停或聚焦任意消息底部操作栏时，可执行：

- **Copy**：复制消息正文。
- **Preview Artifact**：当助手回复包含 `html`、`svg` 或 `mermaid` 代码块时，点击即可在右侧沙箱抽屉实时预览。
- **Edit**（用户消息）：修改历史提问并点击 **Save & Branch**，服务端会派生一条新会话分支并从编辑处重新生成回复，原会话保持不变。
- **Regenerate**（助手消息）：从该条回复前一条用户消息派生新分支并重新生成。
- **Branch**：从当前消息节点无损克隆一个独立分支会话继续探索。

## 4. 工作区文件、行切片与 Git Diff 审阅

点击顶部栏 **Workspace Files** 或 **Git Diff** 打开右侧工作区抽屉：

1. **Files 标签页**：
   - 只读浏览工作区目录树与文件大小，点击文件名查看带行号的源码内容。
   - **行范围钉选（Line Slice Pin）**：点击起始行号，再按住 `Shift` 点击结束行号，随后点击 **Pin Lx-Ly**（或 **Pin File**）即可把精确代码片段附带到对话输入区。
   - 受系统安全底线保护，`.git`、`.env*` 与工作区外软链接无法读取。
2. **Git Diff 标签页**：
   - 显示当前 Git 分支名与变更文件列表（支持按单文件过滤，或点击 `View` / `Pin` 快速查看与引用）。
   - 下方展示带颜色高亮的 Unified Diff（新增行绿色、删除行红色、`@@` 区块头高亮）。
3. **Preview 标签页**：
   - 在完全隔离的 `<iframe sandbox="">` 中渲染 HTML / SVG 产物，或高亮展示 Mermaid 源码文本。

## 5. Durable Plans、Tasks 与 Checkpoint Fork

### 计划生成与审核

通过 `plan:` 前缀发送消息或切换 `Plan: Always` 后，对话中会出现 **Execution plan** 卡片：

1. 查看目标（Objective）、进度条与每一步骤的描述、预期结果与 `depends_on` 依赖关系。
2. 在决策区选择：
   - **Approve**：批准当前版本并按拓扑依赖顺序开始执行（需权限审批的具体工具仍会弹出独立审批卡片）。
   - **Request revision**：在反馈输入框填写修改意见后提交，生成不可变的新版本计划（可通过右上角 `Version` 下拉框回看历史版本）。
   - **Reject**：拒绝计划并取消等待中的运行。
3. 执行完成后，可根据状态点击 **Run again**（重跑已批准计划）或 **Retry summary**（仅重试失败的最终总结）。

更多细节见 [Durable Plans 指南](durable-plans.md)。

### 后台 Tasks、Run Trace 与检查点分叉

展开聊天顶部的 **Tasks** 折叠条：

- **后台脱离与重连**：关闭或刷新浏览器不会中断正在运行的任务；重新打开会话即可在 Tasks 中选择对应 Run 继续接收实时输出、Token 用量与费用估算。
- **运行中控制**：当存在运行中任务时，可输入补充指令点击 **Add instruction**（在下一轮模型调用边界注入 `steer`），点击 **Queue follow-up** 排队后续提问，或点击 **Cancel task** 持久化取消。
- **Inspect Trace & Fork**：点击 **Inspect Trace** 查看按时间顺序聚合的检查点、工具调用、审批和审计事件；点击任意可分叉检查点旁的 **Fork from here**（或 **Fork Run**）即可从安全状态点分叉创建新 Run 重新尝试。

## 6. 子 Agent 与 Agent Team 协作

当服务端启用 `[collaboration] enabled=true` 时，可展开 **Agents & teams** 面板：

1. **创建独立子 Agent（Independent agent）**：
   - **Reader**：仅拥有工作区只读与搜索能力，适合并行代码调研。
   - **Writer**：在独立 Git worktree 中编辑和验证代码，不会直接修改主工作区。
2. **创建 2–6 人团队（Agent team）**：
   - 配置 1 名 `Leader` 与 1~5 名 `Member`（各自可设定 `Reader`/`Writer` 权限、可选模型与专属指令）。
   - 团队面板支持查看成员列表、添加带依赖关系的任务板条目、向全体或指定成员发送消息以及查看成员实时 Transcript。
3. **Diff + digest 审阅确认交付**：
   - Writer 完成修改后，点击 **Review changes**（团队整体使用 **Review team changes**）查看变更文件数与统一补丁。
   - 确认无误后勾选审阅复选框并点击 **Accept reviewed changes**，系统在校验基线 `digest` 未漂移且无重叠冲突后将补丁应用到主项目。

协作约束与上限见[子 Agent 与 Agent Team](collaboration.md)。

## 7. 自动化与通知渠道

点击左下角 **Automations** 打开自动化管理弹窗，包含三个标签页：

- **Scheduled Triggers（定时触发器）**：支持 5 字段 Cron 表达式（需指定 IANA 时区，如 `Asia/Shanghai`）或一次性时间（`One-off`）。可随时编辑、暂停/恢复、查看历史投递记录（`Deliveries`）及关联的 `run_id`。
- **Webhooks（入站 Webhook）**：创建后仅在首次创建或点击 **Rotate Secret** 时显示一次 `mcwh_` 签名密钥。外部系统调用需携带 `X-MultiClaw-Timestamp` 与 `X-MultiClaw-Signature`（HMAC-SHA256，300 秒防重放窗口）。
- **Notification Channels（出站通知渠道）**：支持 Slack、Discord、飞书（Feishu）、企业微信（WeCom）及通用签名 Webhook，可勾选订阅 `completed`、`failed`、`awaiting_user` 事件并通过 **Test** 验证连通性。

## 8. 9 栏设置中心详解

点击左下角 **Settings** 打开双栏设置中心：

| 分组 | 标签页 | 核心功能 |
|---|---|---|
| **Workspace & AI** | `Models` | 设置租户默认模型、默认计划模式与有序 `Fallback Models` 降级链 |
| **Workspace & AI** | `Instructions` | 编辑 L0 自定义系统指令（上限 4,000 字符）、增删最多 30 个 `/slash` 模板、只读查看工作区 `AGENTS.md`/`CLAUDE.md` |
| **Workspace & AI** | `Tools & MCP` | 按开关启用/禁用 MCP Server 与 Skills，查看当前沙箱后端（Seatbelt / nsjail / 容器）就绪状态 |
| **Workspace & AI** | `Memory & RAG` | 手动增改/置顶长期记忆、一键 `Distill Current Chat` 提炼记忆；创建知识集合、上传富文本（PDF/DOCX/CSV/JSON/MD 等）、增量同步工作区文件并测试 Hybrid RAG 检索与行号 Citation |
| **Governance & Keys** | `Secrets` | 录入、校验或删除加密凭据（AES-256-GCM 存储，界面仅展示脱敏值；需 5 分钟内近期认证） |
| **Governance & Keys** | `Permissions` | 配置声明式权限规则（`allow` / `ask` / `deny` + 优先级 + JSON 匹配模式如 `{"executable":"pytest"}`） |
| **Governance & Keys** | `Audit Log` | 按工具名和状态筛选工作区内的安全审批、工具执行与沙箱拦截审计日志 |
| **Usage & Account** | `Usage` | 查看当日 Token 配额进度条、总运行次数、缓存命中率（`cache_hit_rate`）、估算费用及分模型明细 |
| **Usage & Account** | `Deletion` | 发起计划注销或处理 `pending_purge` 宽限期恢复 |

## 9. 常用操作技巧与相关文档

- **快速打开内置手册**：随时点击左侧边栏底部的 **Manual** 按钮，可在弹窗内切换中/英文查看速查指南。
- **常用键盘操作**：`Enter` 发送消息、`Shift + Enter` 换行、`@` 唤起上下文菜单、`/` 唤起命令菜单、`Shift + 点击行号` 选中连续代码行范围。
- **进一步阅读**：
  - [API 概览](api.md)：查看控制台背后对应的 HTTP / SSE 接口契约。
  - [安全模型](security-model.md)：理解工具权限底线、SSRF 防护与密钥加密边界。
  - [故障排查](troubleshooting.md)：遇到邮件验证码、SSE 流中断、MCP 或沙箱错误时按症状定位。
