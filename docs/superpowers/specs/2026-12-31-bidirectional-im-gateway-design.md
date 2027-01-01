# MultiClaw 双向 IM 对话网关架构设计（飞书 / 企微 / Slack）

**日期：** 2026-12-31  
**状态：** 设计稿待评审（面向阶段化实施）  
**基线：** `origin/master`（`2b324ce`）  
**关联规范：** [多租户架构设计](2026-08-15-multi-tenant-architecture-design.md) · [Durable Plan 引擎设计](2026-09-05-durable-plan-engine-design.md) · [安全模型](../../security-model.md) · [移动端设计](2026-12-31-mobile-expo-design.md)

---

## 1. 背景与设计目标

MultiClaw 当前已在 [`src/multiclaw/automations/channels.py`](../../../src/multiclaw/automations/channels.py) 实现 `NotificationDispatcher`，支持向 `slack`、`discord`、`feishu`、`wecom`、`webhook` 发送**单向出站事件通知**，并在 [`src/multiclaw/api/automations.py`](../../../src/multiclaw/api/automations.py) 提供了系统级 HMAC 入站 Webhook。但作为个人助理（PA），用户需要直接在日常 IM 中发消息、追问、打断/补充指令以及审批高风险工具调用，而无需切换到 Web 工作台或打开独立 App。

### 核心设计决策

1. **三端接入协议差异化适配（兼顾免公网 IP 自托管）**：
   - **飞书（Feishu / Lark）**：首选 **WebSocket 长连接模式**（官方事件长连接协议），无需暴露公网 HTTPS 端口即可接收消息事件；同时保留可选 HTTP 加密回调模式以适应已有公网网关的部署。卡片按钮回调通过长连接或独立交互回调路由处理。
   - **Slack**：首选 **Socket Mode（`apps.connections.open` WSS 长连接）**接收 Events API 与 Block Kit Interactive Payloads，同样免公网 IP；保留 Events API HTTP 签名验签模式（`X-Slack-Signature` + `v0` HMAC-SHA256 + 5 分钟防重放）。
   - **企业微信（WeCom）**：企微官方自建应用不支持官方客户端发起的出站事件长连接，统一采用 **HTTP 加密回调模式**（GET URL 验证 + POST `WXBizMsgCrypt` AES-256-CBC 加解密与 `msg_signature` 校验），在部署文档中明确内网部署可通过 Cloudflare Tunnel / FRP / 反向代理暴露单一回调路径 `/api/im/wecom/callback/{gateway_id}`。
2. **严格多租户隔离与配对码绑定（Zero-Implicit-Trust）**：
   - 严禁仅凭 IM 返回的邮箱字符串、显示名或群成员身份自动映射 MultiClaw 账号。
   - 必须由已登录的 MultiClaw 用户在 Web/移动端生成一次性短时**配对码（Pairing Token）**，在 IM 私聊（或显式授权的群聊）发送 `/bind <code>` 完成绑定，将 `(gateway_id, external_chat_id, external_user_id)` 硬绑定到唯一 `(tenant_id, workspace_id)`。
3. **IM 内原生交互式审批（复用 CAS 状态机）**：
   - 当 Run 进入 `AWAITING_USER`（工具审批或 Durable Plan 审核）时，IM 网关向绑定的原会话推送结构化交互卡片（飞书 Card JSON、企微 Template Card / 文本指令兜底、Slack Block Kit）。
   - 用户点击按钮后，网关校验**操作者 `external_user_id` 必须与绑定记录及目标 `TenantContext` 一致**，随后调用与 [`approvals.py`](../../../src/multiclaw/api/approvals.py) / [`plans.py`](../../../src/multiclaw/api/plans.py) 相同的 `WorkflowCoordinator.decide_approval()` / `PlanningService` CAS 接口，杜绝重放与越权审批。
4. **复用 `BackgroundRunManager` 与既有持久化链路**：
   - IM 入站消息不单独实现一套 Agent 执行循环，而是统一封装为后台 Run 提交给 `BackgroundRunManager` 与 `MultiClawAgent`，确保断点恢复、Token 预算、审计日志、RSI 轨迹采集和 Mobile Push 语义完全一致。

---

## 2. 模块边界与目录结构

采用独立包 `src/multiclaw/im/`，通过单向依赖复用 `automations/`、`runtime/`、`workflow/`、`planner/`、`secrets/` 与 `storage/`：

```text
src/multiclaw/im/
├── __init__.py
├── models.py             # NormalizedInboundEvent, OutboundReply, CardAction, BindingState
├── pairing.py            # 一次性配对码生成/校验/锁定策略（HMAC 摘要 + 过期清理）
├── security.py           # Slack v0 验签、飞书 EncryptKey/VerificationToken、企微 WXBizMsgCrypt
├── dispatcher.py         # IM 对话编排桥接：会话路由、并发排队/steer、流式节流编辑、卡片回调
├── providers/
│   ├── base.py           # IMProviderAdapter Protocol（start/stop/send_text/update_message/send_card）
│   ├── feishu.py         # 飞书 WebSocket 长连接客户端 + OpenAPI token 缓存 + 卡片消息构造
│   ├── wecom.py          # 企微自建应用回调加解密 + access_token 缓存 + 模板卡片/文本指令兜底
│   └── slack.py          # Slack Socket Mode WSS + Web API + Block Kit 审批/Plan 卡片
└── worker.py             # 生命周期管理：随 FastAPI lifespan 托管启停各启用网关的长连接任务
```

---

## 3. 数据模型与多租户边界（`schema.py` + Alembic）

所有新增表严格遵循 `tenant_id`、`workspace_id` 复合外键约束与 `BIGINT` UTC 毫秒时间戳，并纳入 [`DeletionRepository`](../../../src/multiclaw/storage/repositories/deletions.py) 清除链。

### 3.1 `im_gateways`（租户/工作区级 IM 机器人连接配置）

每个租户可配置自己的飞书自建应用、企微自建应用或 Slack App（支持自建部署全租户 BYO Bot，避免共用单一应用产生跨租户串号风险）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `gateway_id` | `UUID_CHAR` PK | 网关唯一 ID |
| `tenant_id`, `workspace_id` | `UUID_CHAR` FK | 绑定 `workspaces(tenant_id, id)` (`RESTRICT`) |
| `platform` | `String(16)` | `CHECK IN ('feishu', 'wecom', 'slack')` |
| `transport_mode` | `String(16)` | `CHECK IN ('long_conn', 'webhook')` |
| `name` | `String(128)` | 展示名称 |
| `enabled` | `Integer` | `0/1` |
| `allow_group_mentions` | `Integer` | 是否允许已绑定用户在群聊 `@Bot` 触发（默认 `0`，仅私聊） |
| `secret_id` | `UUID_CHAR` | 关联 Secret 信封元数据 |
| `key_provider_name` .. `ciphertext` | 信封列 | 通过 `SecretEnvelopeService` 加密存储 `app_id/app_secret/bot_token/signing_secret/aes_key` 等凭证，AAD 绑定 `provider_kind='im_gateway'` |
| `credential_preview` | `String(128)` | 脱敏摘要（如 `cli_a1***` / `xoxb-***`） |
| `status` | `String(32)` | `disconnected / connecting / connected / error` |
| `last_error_code` | `String(64)` | 脱敏错误分类，绝不存明文 token 或原始响应 |
| `created_at`, `updated_at` | `BIGINT` | UTC 毫秒 |

### 3.2 `im_pairing_codes`（一次性配对码）

- 字段：`pairing_id` PK、`tenant_id`、`workspace_id`、`gateway_id` FK、`code_digest`（HMAC-SHA256 摘要，不存明文配对码）、`expires_at`（默认 10 分钟）、`attempts`（失败 5 次自动作废）、`consumed_at`、`created_at`。
- 安全性：创建配对码需要近期认证（复用 `require_recent_auth`，或 5 分钟内登录态）。

### 3.3 `im_bindings`（外部 IM 会话与 MultiClaw 租户绑定）

- 字段：`binding_id` PK、`tenant_id`、`workspace_id`、`gateway_id` FK、`platform`、`external_user_id`、`external_chat_id`、`chat_scope`（`dm` / `group`）、`active_session_id`（FK `chat_sessions`，可空或自动创建）、`status`（`active` / `revoked`）、`created_at`, `updated_at`。
- 唯一约束：`UNIQUE (gateway_id, external_chat_id, external_user_id)`；当存在有效绑定时，路由校验 `gateway.tenant_id == binding.tenant_id` 双重一致。

### 3.4 `im_inbound_events`（幂等去重与消息映射）

- 字段：`id` PK、`gateway_id` FK、`tenant_id`、`workspace_id`、`external_event_id`、`external_message_id`、`session_id`、`run_id`、`reply_message_id`（平台回执消息 ID，用于流式进度编辑更新）、`created_at`。
- 唯一约束：`UNIQUE (gateway_id, external_event_id)`，防止 IM 平台超时重试（如飞书/企微 5 秒未回包重推）导致同一条指令重复执行。

---

## 4. 双向消息流、会话路由与流式体验

```mermaid
sequenceDiagram
    participant U as 用户 (飞书/企微/Slack)
    participant P as IMProviderAdapter
    participant D as IMDispatcher
    participant BG as BackgroundRunManager
    participant WF as WorkflowCoordinator / Agent
    participant C as 交互卡片回调

    U->>P: 发送消息 / @Bot / /new / /steer
    P->>D: 校验签名或长连接鉴权 + event_id 幂等去重
    D->>D: 查 im_bindings (未绑定仅允许 /bind 配对码)
    D->>U: 快速 Ack + 发送占位消息 ("思考中…")
    D->>BG: 提交/排队/steer Run (Scoped to tenant/workspace/session)
    BG->>WF: 执行 MultiClawAgent (带心跳、权限检查、预算限制)
    loop 节流刷屏 (每 1.5s~2s 编辑占位消息，避免触发平台限流)
        WF-->>D: 订阅 EventRouter (tenant, ws, session, run)
        D->>P: update_message(reply_message_id, 进度/增量摘要)
    end
    alt 遇到 AWAITING_USER (工具审批或 Plan 审核)
        WF-->>D: approval.requested / plan.awaiting_review
        D->>P: 发送交互式审批卡片 (含 approval_id + version + nonce)
        U->>P: 点击「批准本次 / 拒绝 / 批准计划」
        P->>C: 校验回调签名 + external_user_id == binding.external_user_id
        C->>WF: CAS decide_approval / decide_plan -> 自动触发恢复 Run
    else 正常完成
        WF-->>D: done -> 最终回复更新至原消息或新发长文摘要
    end
```

### 关键交互细节

1. **防平台限流与超时**：
   - 飞书/企微 HTTP 回调要求 1–3 秒内响应 HTTP 200，因此回调处理器只做**验签 + 幂等入库 + `asyncio.create_task` 投递**，立即返回空 200，实际推理全部异步执行。
   - **流式节流编辑**：飞书 `PATCH /im/v1/messages/{message_id}`、Slack `chat.update` 均有频率限制，按 **每 1.5–2 秒或每满 300 字符**合并刷屏一次，避免 Token-by-token 调用触发 API 429。
   - 企微普通应用消息**不支持任意编辑已发消息**：采取“发一条轻量状态提示（可选）+ 完成后推送最终结果消息/分段发送”的策略；企微模板卡片在不支持回调的场景或非认证企业号下，自动降级为回复带短码指令（如 `回复 /approve <短码> 或 /reject <短码>`）。
2. **斜杠指令在 IM 内的极简映射**：
   - `/new [标题]`：为当前绑定创建新的 MultiClaw `chat_session` 并切换 `active_session_id`。
   - `/sessions`：列出最近 5 个会话及切换快捷指令/卡片。
   - `/cancel`：取消当前会话正在运行的 Run。
   - `/status`：查看当前运行步数、待审批项与模型配置。
   - 当会话已有 Run 正在执行时，用户在 IM 继续发文本默认走与 Web/Mobile 一致的 **`steer` 补充指令或排队语义**（通过 `BackgroundRunManager` 接管）。
3. **群聊隐私与最小暴露**：
   - 默认仅响应与机器人的私聊（`dm`）；若开启 `allow_group_mentions`，必须同时满足：**@了机器人 + 发送者在 `im_bindings` 中处于激活绑定状态 + 该群在允许列表中**，绝不把未绑定群友的发言直接当成租户指令执行。
   - 推送卡片与回复在发送前全部经过 `security.redaction.redact()` 脱敏，严禁泄漏系统路径、Secret 或栈跟踪。

---

## 5. 平台协议实现要点

| 平台 | 入站通道 | 验签 / 加解密 | 交互式审批卡片 | 长连接断线与单机约束 |
|---|---|---|---|---|
| **飞书** | WebSocket 长连接（主）<br>HTTP Event Callback（备） | 长连接走 AppID/AppSecret 换取 WSS Endpoint；HTTP 回调校验 `X-Lark-Signature` 与可选 `Encrypt Key` AES-256-CBC | Interactive Card (`schema 2.0`)，按钮 `value` 携带 `{kind, target_id, version, gateway_id}`；回调返回更新后的已决策卡片防止重复点击 | 后台 `asyncio.Task` 自动指数退避重连，配合 `im_inbound_events` 去重；`RuntimePool.revoke(tenant_id)` 或网关禁用时立刻取消长连接协程 |
| **Slack** | Socket Mode WSS（主）<br>Events API HTTP（备） | Socket Mode 使用 `app_level_token` (`xapp-...`) + `bot_token` (`xoxb-...`)；HTTP 校验 `X-Slack-Signature` (`v0=hmac_sha256`) 与 300s 时间窗口 | Block Kit `actions` 按钮（`Approve Once` / `Approve Session` / `Reject`）；`response_url` 或 `chat.update` 原地刷新卡片状态 | 遵循 Slack `disconnect` 控制帧主动平滑重连 |
| **企业微信** | HTTP 加密回调 | 校验 `msg_signature` (SHA1 字典序拼接 token/timestamp/nonce/encrypt) + AES-256-CBC PKCS#7 解密 XML，校验 `ReceiveId == CorpId` | 优先使用企微模板卡片交互回调；若企业权限/回调未开通，自动降级为一次性短码文本回复指令（`/ok <4位码>` / `/no <4位码>`） | AccessToken 进程内按 `gateway_id` 缓存并在过期前刷新；所有出站请求经过 `NetworkPolicy` 校验 |

---

## 6. 安全边界与配置项

### 6.1 配置模型（`src/multiclaw/config/settings.py`）

新增 `IMGatewaySettings`：
```toml
[im]
enabled = false
max_gateways_per_tenant = 5
pairing_ttl_seconds = 600
stream_edit_interval_ms = 1800
approval_card_ttl_seconds = 900
allowed_platforms = ["feishu", "wecom", "slack"]
```

### 6.2 API 路由与前端管理

- `GET /api/im/gateways`、`POST /api/im/gateways`、`PATCH /api/im/gateways/{id}`、`DELETE /api/im/gateways/{id}`、`POST /api/im/gateways/{id}/test`
- `POST /api/im/gateways/{id}/pairing-code`（需 `require_recent_auth`）
- `GET /api/im/bindings`、`DELETE /api/im/bindings/{binding_id}`（一键吊销某聊天端绑定）
- 公开回调端点（无 Cookie/CSRF，严格走平台签名 + 加密校验）：
  - `POST /api/im/feishu/callback/{gateway_id}`
  - `GET|POST /api/im/wecom/callback/{gateway_id}`
  - `POST /api/im/slack/events/{gateway_id}`、`POST /api/im/slack/interactions/{gateway_id}`
- 前端在现有 [`AutomationsPanel.tsx`](../../../frontend/src/components/automations/AutomationsPanel.tsx) 新增第 4 个页签 **IM Gateways**（配置网关凭证、查看连接状态、一键生成配对码、管理已绑定外部聊天）；移动端在 `Settings` 增加绑定列表与吊销入口。

### 6.3 账号删除与密钥安全

- `im_gateways` 凭证仅在写入时加密进 `SecretEnvelopeService`，API 永不返回明文。
- 账号撤销（`RuntimePool.revoke`）时同步停止该租户全部 IM 长连接任务；`DeletionWorker` 按外键顺序清除 `im_inbound_events -> im_bindings -> im_pairing_codes -> im_gateways`。
