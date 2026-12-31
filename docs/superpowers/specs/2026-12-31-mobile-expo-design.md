# MultiClaw 移动端（Expo / React Native）技术设计方案

**日期：** 2026-12-31  
**状态：** 设计稿待评审（面向阶段化实施）  
**目标平台：** iOS（App Store）、Android（Google Play 及国内应用市场）

---

## 1. 背景与设计原则

MultiClaw 当前由单机 `standalone` FastAPI 后端（`src/multiclaw/`）与面向桌面浏览器的 React 19 + Vite Web 工作台（`frontend/`）组成。Web 端重度绑定浏览器 DOM、HttpOnly Cookie + CSRF 双提交机制以及 `@assistant-ui/react`。

本次移动端建设的核心约束与设计原则如下：

1. **Web 端零重构保留**：`frontend/` 继续作为桌面 Web 工作台演进，不改写其页面组件与 `@assistant-ui/react` 集成，不破坏现有 `src/multiclaw/static/` 构建流水线。
2. **手机端独立原生 UI**：新建 `mobile/` Expo (React Native) 工程，针对单手触控、软键盘交互、前后台切换与系统推送设计原生界面。
3. **逻辑与契约共享，视图解耦**：将 `frontend/src/lib/api.ts` 中的无 DOM 依赖 TypeScript 类型、SSE `UIMessageChunk` 解析器及部分状态归约逻辑抽离为共享层，后端业务接口 100% 复用。
4. **安全边界不降级**：浏览器端严格的 `Origin` + `csrf_token` 校验保持不变；移动端通过独立的无 Cookie Bearer JWT 通道接入，不通过放宽 CORS 或关闭 CSRF 来迁就原生端。
5. **服务端真相原则**：延续 MultiClaw 的持久化架构——手机退后台或断网不中断服务端 Run；客户端恢复前台时始终以持久化 REST 状态 + SSE 游标（`cursor`）为准，不依赖本地内存猜测任务状态。

---

## 2. 目标与非目标

### 2.1 首期目标（MVP 到可上架版本）

1. 支持 iOS 与 Android 打包上架（`EAS Build` / 本地原生构建）。
2. 补齐服务端移动端 Bearer 鉴权链路与单设备会话管理，支持邮箱验证码登录与 5 分钟近期认证二次校验。
3. 覆盖移动端高频核心工作流：
   - 服务器地址配置（支持固定生产域名或自部署地址）与登录；
   - 会话列表、全文检索、新建、重命名、归档与分支重编；
   - 基于 `expo/fetch` 的流式对话（文本、推理折叠、上下文引用 `@` 与 `/` 模板、模型/计划模式切换）；
   - 工具审批（`tool-approval-request`）与 Durable Plan 审核（Approve / Reject / Revise）；
   - 后台 Task 运行状态查看、SSE 游标续传、`steer` 补充指令、队列排队与取消；
   - 只读工作区文件浏览、行号选区引用、Git Diff 预览与 HTML/SVG/Mermaid 沙箱预览；
   - 基础设置（模型偏好、记忆与知识库检索/文件上传、API Secrets 管理、用量统计、账号注销与恢复）。
4. 打通 APNs / FCM 远程推送，在 Run 触发 `awaiting_user`、`completed`、`failed` 时唤醒手机直达对应会话/审批页。

### 2.2 非目标（首期不做）

1. 不将现有 `frontend/` 改造成 React Native Web 或强行合并两套 UI 组件树。
2. 不在手机首期实现桌面级重型编排功能（如多 Agent 团队完整任务板批量创建、海量文件复杂三方冲突审阅器、高密度审计日志高级表格），仅保留轻量状态查看与关键审批入口。
3. 不改变 MultiClaw 单机 `standalone` 部署拓扑假设（不引入 Redis/分布式消息队列）。

---

## 3. 整体系统架构与仓库组织

### 3.1 总体架构图

```mermaid
flowchart TB
    subgraph Clients["多端客户端"]
        Web["Web 工作台 (frontend/ · React 19 + Vite)"]
        Mobile["移动端原生 App (mobile/ · Expo + RN)"]
    end

    subgraph Shared["共享纯 TypeScript 契约层 (packages/multiclaw-client/)"]
        Types["API Types & DTOs"]
        SSE["UIMessageChunk SSE Frame Parser"]
        Client["Platform-agnostic API & Stream Client"]
    end

    subgraph Backend["MultiClaw FastAPI Server (src/multiclaw/)"]
        AuthMW["AuthMiddleware (Cookie+CSRF || Bearer JWT)"]
        MobileAuth["/api/auth/mobile/* (无 Cookie 签发/刷新/登出)"]
        WebAuth["/api/auth/* (现有 Cookie + CSRF 路线)"]
        CoreAPI["/api/sessions · /chat · /plans · /runs · /approvals · /knowledge"]
        PushAPI["/api/mobile/devices/*"]
        Dispatcher["NotificationDispatcher (Channels + Mobile Push)"]
        DB[("SQLite / MySQL 8")]
    end

    Web --> Shared
    Mobile --> Shared
    Web -->|"HttpOnly Cookie + X-CSRF-Token"| AuthMW
    Web --> WebAuth
    Mobile -->|"Authorization: Bearer JWT (Keychain/Keystore)"| AuthMW
    Mobile --> MobileAuth
    AuthMW --> CoreAPI
    AuthMW --> PushAPI
    CoreAPI --> DB
    PushAPI --> DB
    CoreAPI --> Dispatcher
    Dispatcher -->|"APNs / FCM / Expo Push"| Mobile
```

### 3.2 仓库目录结构规划

在仓库根目录以轻量化 Workspace 方式组织（不侵入 Python `uv` 构建，也不破坏 `frontend/vite.config.ts`）：

```text
MultiClaw/
├── src/multiclaw/                 # Python FastAPI 后端（新增 mobile 鉴权与设备推送模块）
├── frontend/                      # 现有桌面 Web 前端（保留原样，可选渐进引用 packages/）
├── packages/
│   └── multiclaw-client/          # 纯 TypeScript 共享包（零 DOM / 零 RN 原生依赖）
│       ├── package.json
│       └── src/
│           ├── types.ts           # Session / Message / PlanView / Approval / Run / Knowledge 等类型
│           ├── sse.ts             # DataStreamEncoder 输出的 SSE 分片与 cursor 帧解析器
│           ├── plan-normalizer.ts # Plan 数据规范化逻辑（抽自 frontend/src/lib/plan-store.ts）
│           ├── client.ts          # 统一请求封装（注入 baseUrl、authProvider、fetchImpl）
│           └── index.ts
└── mobile/                        # 独立 Expo (React Native) 工程
    ├── app.config.ts              # Expo 动态配置（Bundle ID、权限声明、Deep Link Scheme、Plugins）
    ├── eas.json                   # EAS Build / Submit / Update 配置
    ├── package.json
    ├── app/                       # Expo Router 文件路由
    │   ├── _layout.tsx            # 根布局（AuthGate、SafeArea、KeyboardProvider、Push 监听）
    │   ├── server-setup.tsx       # 服务器连接引导页（自部署 URL / 默认生产域名）
    │   ├── (auth)/
    │   │   ├── login.tsx          # 邮箱验证码登录
    │   │   └── recovery.tsx       # 待删除账号恢复页
    │   └── (app)/
    │       ├── _layout.tsx        # Drawer + Stack 导航骨架
    │       ├── chat/
    │       │   └── [sessionId].tsx
    │       ├── tasks/
    │       │   └── [sessionId].tsx
    │       ├── workspace/
    │       │   └── [sessionId].tsx
    │       └── settings/
    │           ├── index.tsx
    │           ├── models.tsx
    │           ├── secrets.tsx
    │           ├── knowledge.tsx
    │           ├── notifications.tsx
    │           └── account.tsx
    └── src/
        ├── components/            # 原生 UI 组件（ChatBubble、MarkdownView、ApprovalCard、PlanCard 等）
        ├── services/              # SecureStore、expo/fetch 适配器、Push 注册、生物识别锁
        ├── stores/                # 移动端会话/设置/活跃 Run 状态管理
        └── theme/                 # 映射 frontend/src/index.css 的暗色与浅色语义 Token
```

---

## 4. 移动端（Expo）技术栈选型明细

| 领域 | 选型方案 | 选型依据与关键注意点 |
|---|---|---|
| **核心运行时** | Expo SDK（New Architecture + Hermes V1）+ React 19 | 移除旧异步 Bridge，JSI/Fabric 直接驱动原生视图，冷启动与列表滑动稳定。 |
| **路由导航** | `expo-router` + `@react-navigation/drawer` | 兼容 Deep Link（点击推送通知直达 `multiclaw://chat/{sessionId}?approvalId=...`）。 |
| **样式方案** | `nativewind` v4 + `tailwindcss` | 复刻 `frontend/src/index.css` `@theme` 色板（`#1a1a1c` 背景、`#d4a853` 强调色等）。 |
| **长列表性能** | `@shopify/flash-list` | 替代 `FlatList`，降低长对话流回收重建卡顿；流式输出仅局部更新末尾流式消息块。 |
| **软键盘控制** | `react-native-keyboard-controller` | 处理聊天输入栏贴合键盘、交互式下拉收起键盘与 iOS/Android 一致的安全区避让。 |
| **流式网络** | `expo/fetch` | 原生支持 `response.body.getReader()` 流式读取，可直接对接 `/api/chat` 的 `POST` SSE 流。 |
| **富文本与预览** | 原生 Markdown 渲染器 + `react-native-webview` | 正文、加粗、列表、代码块与 `@file`/`[1]` 引用胶囊走原生视图；HTML/SVG/Mermaid 与大段 Diff 放入受限沙箱 `WebView`。 |
| **凭据与隐私** | `expo-secure-store` + `expo-local-authentication` | Bearer Token 与设备 ID 存入 Keychain / Keystore；支持配置 Face ID / 指纹应用锁。 |
| **推送与文件** | `expo-notifications` + `expo-document-picker` + `expo-sharing` | APNs/FCM 通知点击唤醒审批；支持从手机文件管理器上传文档至知识库及导出会话 `.md`/`.json`。 |
| **构建与热更** | `Development Build` + `EAS Build / Update` | 正式工程放弃受限的 `Expo Go`，采用自定义开发包；JS 层缺陷通过差分 OTA 热更快速修复。 |

---

## 5. 后端改造与安全边界设计

### 5.1 认证与 CSRF 双模式隔离

**现有机制现状（不可破坏）：**
- `src/multiclaw/auth/middleware.py` 中的 `AuthMiddleware` 目前仅从 `request.cookies.get("token")` 读取会话 JWT；
- 所有非安全方法（`POST/PUT/PATCH/DELETE`）均强制经过 `src/multiclaw/security/csrf.py` 的 `csrf_failure_reason()`，校验 `Origin`/`Referer` 属于 `app.allowed_origins` 且 `csrf_token` Cookie 与 `X-CSRF-Token` 请求头一致。

**移动端认证改造方案：**

1. **新增独立无 Cookie 认证端点（`/api/auth/mobile/*`）**
   - `POST /api/auth/mobile/send-code`：入参 `{ email }`，复用现有每日最多 3 次限流与验证码签发逻辑（`LOGIN_CODE_PURPOSE`）。
   - `POST /api/auth/mobile/verify`：入参 `{ email, code, device_name?, platform? }`，校验 6 位验证码（最多 5 次失败锁定）后：
     - 创建/获取用户及默认工作区；
     - 创建一条 `mobile_sessions` 记录（含 `session_token_id` / `device_label` / `last_seen_at` / `revoked_at`）；
     - 签发绑定 `jti`（`mobile_session_id`）、`auth_epoch`、`aud="multiclaw-api"`、`client="mobile"`、`iat`、`exp`（TTL 沿用 `SESSION_TTL_SECONDS = 10 天`）的 HS256 JWT，并在 JSON 响应体返回：
       ```json
       {
         "token_type": "bearer",
         "access_token": "<jwt>",
         "expires_at": 1799000000,
         "user_id": "...",
         "email": "..."
       }
       ```
     - **严禁**在 `/api/auth/mobile/*` 响应中 `Set-Cookie`，且当请求携带浏览器 `Origin` 或会话 Cookie 时拒绝处理或仍走严格检查，避免浏览器跨站滥用无 CSRF 的移动端登录接口。
   - `POST /api/auth/mobile/reauth`：携带当前有效 Bearer Token + 新 6 位验证码，签发刷新 `iat` 的新 Bearer Token，用于满足 `require_recent_auth`（5 分钟门槛，如删除会话、写入/测试 Secret、申请注销账号）。
   - `POST /api/auth/mobile/logout`：仅吊销当前 Bearer JWT 对应的 `mobile_sessions` 记录（不影响用户的浏览器端或其他手机设备）；若用户需要全端踢出，仍可通过递增 `users.auth_epoch` 实现。
   - `POST /api/auth/mobile/deletion-recovery/send-code` 与 `POST /api/auth/mobile/deletion-recovery/verify`：与 `/api/account/deletion` 现有 Bearer recovery 支持打通，让移动端待删除账号也能在恢复窗口内完成恢复。

2. **`AuthMiddleware` 双轨鉴权不变量**
   - 请求进入 `AuthMiddleware.dispatch` 时按如下互斥规则处理：
     - **轨道 A（浏览器 Cookie 模式）**：只要请求携带了 `token`、`csrf_token` 或 `recovery_token` 任意 Cookie，即视为浏览器会话，**严格执行原有 `Origin` + `csrf_token` 双提交校验，绝不因附带 `Authorization` 头而跳过 CSRF**。
     - **轨道 B（原生端 Bearer 模式）**：仅当请求**不携带认证相关 Cookie**、且携带 `Authorization: Bearer <jwt>` 时，进入 Bearer 验证分支：
       1. 校验 JWT 签名（HS256）、`aud == "multiclaw-api"`、`exp`、`sub`、`email`、`auth_epoch == user.auth_epoch`、`user.status in {"active", "pending_purge"}`；
       2. 若 JWT 包含 `client == "mobile"` 及 `jti`，核查 `mobile_sessions` 中对应记录未被吊销（`revoked_at IS NULL`）；
       3. 验证通过后设置 `request.state.authenticated_user` 与 `request.state.authenticated_iat`，跳过浏览器的 `Origin`/`Referer` 与 CSRF Cookie 检查。
   - **安全审计收益**：Web 跨站请求无法绕过 Cookie 绑定触发轨道 B；原生 App 无 Cookie 注入风险，也不再需要伪造 `Origin` header。

### 5.2 移动端设备与推送通知扩展

MultiClaw 已有 `NotificationDispatcher`（`src/multiclaw/automations/channels.py`）和三类标准状态事件 `CHANNEL_EVENTS = {"completed", "failed", "awaiting_user"}`。在此基础上新增移动端设备推送能力：

1. **数据库表设计（Alembic 迁移 `0008_mobile_sessions_and_push_devices`）**
   - 遵循 `src/multiclaw/storage/schema.py` 的双库规范（SQLite & MySQL 8，`tenant_id` / `workspace_id` 复合外键隔离）：
   - `mobile_sessions`：
     - `session_id` (PK), `tenant_id`, `workspace_id`, `device_name`, `platform` (`ios` | `android`), `created_at`, `last_seen_at`, `expires_at`, `revoked_at`
   - `mobile_push_devices`：
     - `device_id` (PK), `tenant_id`, `workspace_id`, `mobile_session_id` (FK, 级联/失效联动), `platform` (`ios` | `android`), `provider` (`expo` | `apns` | `fcm`), `token_ciphertext`（复用 `SecretEnvelopeService` envelope 加密，或带密钥可用性降级策略）, `token_digest`（SHA-256 去重索引）, `subscribed_events_json`（默认 `["awaiting_user", "completed", "failed"]`）, `enabled`, `created_at`, `updated_at`

2. **设备推送管理 API**
   - `POST /api/mobile/devices/register`：幂等注册/更新设备推送 Token 与订阅事件列表。
   - `PATCH /api/mobile/devices/{device_id}`：启用/停用或调整订阅事件类型。
   - `DELETE /api/mobile/devices/{device_id}`：注销推送设备（退出登录时由客户端调用）。

3. **推送内容脱敏边界**
   - 触发 `awaiting_user` / `completed` / `failed` 时，通过异步投递器向用户已启用的 `mobile_push_devices` 发送推送。
   - **硬性脱敏原则**：推送通知正文与 `data` 负载**严禁包含工作区文件路径、工具入参详情、代码片段、Secret 或模型回复原文**，仅携带泛化文案与路由标识：
     ```json
     {
       "title": "MultiClaw 等待审批",
       "body": "有一个工具调用需要你确认",
       "data": {
         "event": "awaiting_user",
         "session_id": "...",
         "run_id": "...",
         "approval_id": "..."
       }
     }
     ```
   - 用户点击通知唤醒 App 后，再凭已加密的 HTTPS + Bearer Token 请求后端拉取完整脱敏详情。

### 5.3 服务器发现与版本协商接口

为支持自部署用户填写私有服务器地址，新增公开只读元信息接口：
- `GET /api/mobile/bootstrap`（加入 `PUBLIC_EXACT` 免登录白名单）：
  - 返回 `{ "app_name": "MultiClaw", "api_version": "0.1.0", "auth_modes": ["mobile_email_code"], "min_mobile_version": "0.1.0" }`。
  - 严禁返回任何路径、数据库状态、邮箱服务配置或密钥信息。

---

## 6. 移动端页面与交互流设计

### 6.1 信息架构与页面清单

针对手机竖屏高频操作场景，将桌面三栏布局重组为 **抽屉导航 + 主对话流 + 底部动作 Sheet**：

1. **连接与认证流**
   - **Server Setup**：首次打开默认连接预设服务端（或切换为“连接自定义 MultiClaw 服务器”）；输入 URL 后调用 `GET /api/mobile/bootstrap` 验证 HTTPS 连通性与版本兼容性。
   - **Email Login**：输入邮箱 → 发送 6 位验证码 → 验证码倒计时输入 → 成功后存入 `SecureStore` 并注册推送 Token。
2. **主对话页 (`/(app)/chat/[sessionId]`)**
   - **顶部导航栏**：左侧菜单按钮（滑出 Session 抽屉）、居中会话标题 + 模型选择胶囊（点击弹出模型与 `planning_mode` 切换 Sheet）、右侧 Task 状态角标与工作区只读入口按钮。
   - **Session 侧滑抽屉**：新建会话、关键词检索（`GET /api/sessions?q=...`）、活跃/归档会话切换、左滑归档/重命名、底部账号卡片与设置入口。
   - **消息流（`FlashList`）**：
     - 用户消息：支持长按菜单（复制、从此处分支 `branch`、编辑重发 `edit`）；
     - 助手消息：分段渲染 `reasoning`（默认折叠可展开）、Markdown 正文、代码块（带语言标签、一键复制、横向滚动）、`data-context-recall` 来源折叠条（点击 `@file` 或 `[1]` citation 直接打开代码预览页并高亮对应行号）；
     - **工具调用组**：默认紧凑折叠，点击展开入参/输出详情；
     - **内联 Approval Card**：当检测到 `tool-approval-request` 或进入会话存在 `pending-approvals` 时渲染高亮操作卡，展示 `tool_name` 与脱敏 `tool_input`，提供「仅批准本次 (`once`) / 本会话允许 (`session`) / 本工作区允许 (`workspace`) / 拒绝」操作，提交携带 CAS `version`；
     - **内联 Durable Plan Card**：渲染计划目标、步骤列表及状态图标；处于 `awaiting_approval` 时展示「批准并执行 / 拒绝 / 反馈修订」；修订时弹出多行输入框提交 `revise` 并传递 `decision_id`（幂等重试）与 `expected_version`。
   - **底部 Composer**：
     - 自动撑高多行输入 + 工具条：`@`（唤醒 Context Picker Sheet，选择工作区文件行范围 / 知识库文档 / Skill）、`/`（唤醒自定义 Prompt 模板 Sheet）、`Plan` 模式开关；
     - Run 运行中切换为组合控制态：支持发送补充指令（`POST /api/runs/{run_id}/steer`）、排队下条消息（`POST /api/sessions/{id}/queue`）或停止当前 Run（`POST /api/runs/{id}/cancel`）。
3. **辅助 Sheet 与二三级页**
   - **TaskSheet**：显示当前会话最近 Runs、Token 用量与费用估算、实时事件流追踪、Run Trace 时间线与从可分叉 Checkpoint Fork 新会话。
   - **WorkspaceSheet**：只读文件树目录、带行号源码预览（支持点选起止行一键 Pin 到输入框 `@` 引用）、Git Diff 查看（按文件折叠展示）、Artifact 预览（`WebView` 沙箱渲染 HTML/SVG/Mermaid）。
   - **Settings 页面组**：默认模型与 Fallback 路由配置、自定义系统指令与 `/` 模板管理、记忆管理与知识库检索/文件上传（`expo-document-picker`）、API Secrets 增删测（触发 5 分钟近期认证验证弹窗）、今日与分模型用量统计、安全设置（生物识别解锁、通知订阅开关、账号注销/恢复）。

---

## 7. 关键技术难点与工程对策

### 7.1 SSE 流式连接与前后台切换恢复

- **难点**：iOS 进入后台或锁屏约 5~30 秒后系统会冻结或断开活跃 HTTP 连接；Android 在省电策略下也会中断长连接。
- **对策**：
  1. `packages/multiclaw-client` 中的 SSE 解析器同时兼容 `POST /api/chat` 与 `GET /api/runs/{run_id}/events?cursor=...`，持久化记录最近已处理的 `event_id` 游标与当前 `run_id`。
  2. 监听 RN `AppState` 从 `background/inactive` 回到 `active`：
     - 立即拉取 `GET /api/sessions/{id}/runs` 与 `GET /api/sessions/{id}/pending-approvals`；
     - 若 Run 仍在执行中（`running`/`pending`），以 `cursor=<last_event_id>` 重连 `/api/runs/{id}/events` 继续追平流；
     - 若 Run 已进入 `awaiting_user` 或终态，立即拉取 `GET /api/sessions/{id}/messages` 与 `GET /api/sessions/{id}/plans` 刷新消息与审批卡，确保流输出零丢失。

### 7.2 流式 Markdown 与 `FlashList` 高频更新性能

- **难点**：模型每秒推送数十次 `text-delta`，若每次 delta 都重新解析全篇 Markdown AST 并触发整个消息列表重排，中低端安卓机必掉帧。
- **对策**：
  1. SSE 客户端对 `text-delta` / `reasoning-delta` 做 **40ms 节流批处理**，降低 React state 提交频率；
  2. 历史消息与已完成消息块使用不可变引用与 `React.memo`，仅对末尾处于 `streaming` 状态的单条消息组件做增量刷新；
  3. 对超长代码块或 HTML/SVG/Mermaid 预览，在流式阶段显示轻量纯文本预览，流结束后再切为完整高亮与交互渲染。

### 7.3 多端并发与 CAS 冲突处理

- **难点**：同一用户可能在桌面 Web 端与手机 App 同时在线，或在手机点击推送审批前已在桌面端完成批准。
- **对策**：
  - 审批决策（`/api/approvals/{id}/decision`）和 Plan 决策（`/api/plans/{id}/decision`）遇到 `409 Conflict` 或 `410 Gone` 时，客户端自动重新 `GET` 最新状态，在卡片上明确展示“该操作已在其他设备处理 / 已过期”，不盲目重放旧 `version`。

---

## 8. 应用商店合规与打包发布要求

1. **传输安全（iOS ATS & Android Network Security）**
   - 生产版本强制仅允许 `https://` 服务器连接；仅在本地调试构建（`development` profile）允许开发期连接局域网 `http://` 测试后端。
2. **Apple App Store 审核保障**
   - **测试账号流程**：提交审核时提供不受外部邮件延迟阻塞的审核专用账号及已就绪的演示模型配额，保证审核员登录后可直接对话、触发 Plan 与工具审批。
   - **账号注销要求**：Settings → Account 页直接接入现有 `POST /api/account/deletion`（并支持待清除期间的恢复提示），满足苹果“支持账户创建就必须提供 App 内删除账户入口”的强制条款。
   - **API Secret / 付费边界**：自部署工具类客户端由用户在受控工作区配置自己的模型凭据（参考现有 `SecretSettings`）；如未来面向 C 端售卖云端算力或订阅会员，iOS 端需按 Apple 3.1.1 接入 StoreKit IAP。
3. **Google Play 与国内安卓市场合规**
   - 满足 Google Play 目标 API Level 要求（当前 Expo SDK 默认对齐 Android 16 / API 36 及 16 KB memory pages 兼容）。
   - 若上架国内安卓应用商店：补齐软著与 ICP 备案，冷启动首次弹窗展示《用户协议与隐私政策》，**用户明确同意前禁止初始化推送 SDK 或采集任何设备标识**；国内无 GMS 设备后续通过推送抽象层对接厂商/第三方推送通道。

---

## 9. 分阶段实施计划与验收标准

### Phase 1：后端 Bearer 鉴权与 Mobile Auth 端点（预计 3~5 天）
- **改动范围**：`src/multiclaw/auth/models.py`、`src/multiclaw/auth/middleware.py`、`src/multiclaw/auth/router.py`、`src/multiclaw/api/account.py`、Alembic 迁移（`mobile_sessions` 表）、新增 `tests/test_mobile_auth.py`。
- **验收标准**：
  - `uv run pytest` 全量通过；
  - 专项测试覆盖：Cookie 路径仍严格校验 CSRF（带 Cookie + 伪造 Bearer 不能跳过 CSRF）；纯 Bearer 路径正常读写且可被 `auth_epoch` 或单设备 logout 吊销；`require_recent_auth` 超时准确返回 `401`；跨租户资源隔离返回 `404`。

### Phase 2：共享 TypeScript 契约层抽离（预计 2~3 天）
- **改动范围**：新建 `packages/multiclaw-client/`，抽离纯 TS 类型、`UIMessageChunk` SSE 解析器与 Plan 规范化工具，补充 Vitest 单元测试；`frontend/` 保持现有运行无退化。
- **验收标准**：
  - `packages/multiclaw-client` 单测全部通过；
  - `cd frontend && npm run lint && npm run build && npm run test:e2e` 通过。

### Phase 3：Expo `mobile/` 工程与核心原生 UI 闭环（预计 2~3 周）
- **改动范围**：新建 `mobile/` 工程，完成服务器连接、邮箱验证码登录、Session 抽屉、流式对话、Tool Approval、Durable Plan 审核、Task 监控与前台恢复、`WorkspaceSheet` 只读浏览。
- **验收标准**：
  - iOS Simulator & Android 真机/模拟器完成全流程联调；
  - 验证切后台 30 秒后回前台自动基于 `cursor` 追平 Run 输出与待审批状态。

### Phase 4：推送通知、完善设置页与上架提审（预计 1~2 周）
- **改动范围**：新增 `mobile_push_devices` 表与 `/api/mobile/devices/*` 接口；`NotificationDispatcher` 接入异步移动推送；完成 `mobile/` 的推送点击直达、知识库上传、生物识别锁、隐私合规弹窗与 EAS 生产构建。
- **验收标准**：
  - `uv run pytest`（含 SQLite/MySQL 迁移检查 `multiclaw db check`）与 `uv run python scripts/check_docs.py` 全量通过；
  - iOS TestFlight 与 Android 内部测试包正常安装、收发脱敏推送并满足双商店审核规范。

---

## 9. Phase 3 实施偏差记录

Phase 3 落地时相对上文设计做了以下收敛，后续阶段以本节为准：

| 设计项 | 实际实现 | 原因 |
|---|---|---|
| 路由目录 `mobile/app/` | `mobile/src/app/` | Expo SDK 58 模板约定，Expo Router 默认扫描 `src/app`。 |
| Drawer + Stack 导航 | 纯 Stack：会话列表为首页，进入聊天页；任务、工作区、设置为子页面 | 减少依赖与手势冲突，单手操作路径更短；抽屉可在后续版本按需加回。 |
| `nativewind` + `tailwindcss` | `StyleSheet` + `src/theme` 语义 Token | 避免额外 Babel/Metro 配置，色板仍与 `frontend/src/index.css` 对齐。 |
| `react-native-keyboard-controller` | React Native 自带 `KeyboardAvoidingView` | 先保证无原生依赖的开发构建可用，交互细节在真机联调后再评估。 |
| Markdown + WebView 预览 | 内置轻量 Markdown 渲染（标题、列表、粗体、行内代码、代码块） | HTML/SVG/Mermaid 沙箱预览推迟到后续阶段。 |
| 工作区 `workspace/[sessionId].tsx` | `workspace/index.tsx`（目录浏览 + Git 变更）与 `workspace/file.tsx`（只读文件查看） | 工作区按账号维度而非会话维度。 |
| Android 明文 HTTP | 通过 `expo-build-properties` 的 `usesCleartextTraffic` 仅在 `APP_VARIANT=development` 开启 | SDK 58 的 `android` 配置不再直接接受该字段。 |
