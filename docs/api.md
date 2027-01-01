# API 概览

本页记录 MultiClaw `0.1.0` 的公开 HTTP 路由、认证边界和流式语义。持有有效登录会话后，以运行时 `/docs` 和 `/openapi.json` 中的当前 schema 为请求/响应字段事实源；预登录阶段使用本页，这里不复制全部 Pydantic schema。

## 基础地址与版本状态

开发后端默认地址为 `http://127.0.0.1:15800`。业务路由位于 `/api`，认证 router 同时暴露两个等价入口：

- `/auth/*`：直接访问后端时可用。
- `/api/auth/*`：同一个 router 的 `/api` 别名，也是前端和 Vite proxy 使用的路径。

新前端集成应使用 `/api/auth/*` 和其他 `/api/*` 路由。当前没有独立 URL 版本前缀；项目尚未正式发布，升级前应检查 changelog 和 OpenAPI diff。

## 认证 cookie 与 CSRF

登录成功后服务设置：

- `token`：HttpOnly、SameSite=Lax、path `/` 的 HS256 JWT，会话 TTL 为 10 天。JWT 绑定 `sub`、email、audience 和 `auth_epoch`；服务端用户状态或 epoch 变化会使旧 token 失效。
- `csrf_token`：可由前端读取、SameSite=Lax、path `/`。所有 `POST`、`PUT`、`PATCH`、`DELETE` 必须把相同值放入 `X-CSRF-Token` header。

除 localhost、127.0.0.1 和 testserver 外，cookie 按请求 hostname 标为 Secure。生产必须通过 HTTPS，并把真实前端 origin 配入 `app.allowed_origins`。

所有非 GET/HEAD/OPTIONS 请求，无论是否为公开认证路由，都需要：

1. `Origin`，或能提取 origin 的 `Referer`；
2. origin 在 allowlist 中；
3. CSRF cookie 与 header 同时存在并以 constant-time 比较相等。

失败统一返回 `403 {"detail":"CSRF validation failed"}`。跨 origin credential 请求还需要浏览器携带 cookie；服务端只为 allowlist origin 返回 credential CORS headers。

## 认证：`/auth` 与 `/api/auth`

下表中的路径同时存在 `/auth/...` 和 `/api/auth/...` 形态。

| 方法与相对路径 | 认证 | 语义 |
|---|---|---|
| `GET /csrf` | 公开 | 生成 CSRF token，设置 `csrf_token` cookie，并返回相同 token |
| `POST /send-code` | 公开 + CSRF | 为标准化 email 创建 15 分钟登录验证码；每 email/用途每天最多 3 次 |
| `POST /verify` | 公开 + CSRF | 消费最新六位登录码；最多 5 次失败后锁定该码；首次成功创建用户和默认工作区并设置会话 cookie |
| `POST /deletion-recovery/send-code` | 公开 + CSRF | 仅为仍处于有效删除恢复窗口的账号发送独立用途验证码 |
| `POST /deletion-recovery/verify` | 公开 + CSRF | 消费删除恢复码，签发只绑定当前 deletion job 的短期 recovery cookie |
| `POST /logout` | 公开 + CSRF | 删除会话 cookie 并轮换 CSRF token |
| `GET /me` | 公开 | 有效会话返回 `email`/`user_id`；匿名返回空字段，不以 401 区分 |

mock 邮件模式只跳过 provider 调用，不返回验证码，因此适合启动验证、不适合交互式登录。验证码按 `login` 与 `deletion_recovery` 用途隔离，不能跨用途使用。

## 移动端认证：`/api/auth/mobile`

原生 iOS/Android 客户端使用 Bearer token，不使用 cookie，也不需要 CSRF。所有 `/api/auth/mobile/*` 端点都不会 `Set-Cookie`。

| 端点 | 说明 |
| --- | --- |
| `POST /api/auth/mobile/send-code` | 与网页相同的邮箱验证码发送与限流。 |
| `POST /api/auth/mobile/verify` | 请求 `{email, code, device_name, platform: ios\|android}`，返回 `{token_type, access_token, expires_at, user_id, email}`，并创建可单设备撤销的 `mobile_sessions` 记录（30 天）。 |
| `POST /api/auth/mobile/reauth` | 已登录设备用新验证码重新验证，返回同一设备会话的新 `iat` token，用于敏感操作的近期认证。 |
| `POST /api/auth/mobile/logout` | 仅撤销当前设备会话，其他设备不受影响。 |
| `POST /api/auth/mobile/deletion-recovery/{send-code,verify}` | 账号删除恢复；`verify` 在响应体返回 `recovery_token`。 |
| `GET /api/mobile/bootstrap` | 公开，仅返回 `app_name`、`api_version`、`auth_modes`、`min_mobile_version`。 |
| `POST /api/mobile/devices/register` | 仅限移动端 Bearer 会话；幂等注册 Expo 推送令牌与订阅事件（`awaiting_user`、`completed`、`failed`）。 |
| `GET /api/mobile/devices/current` | 读取当前设备会话绑定的推送配置（不回显推送令牌）。 |
| `PATCH /api/mobile/devices/{device_id}` | 启停推送或调整订阅事件列表（仅限设备所属用户）。 |
| `DELETE /api/mobile/devices/{device_id}` | 注销推送设备（退出登录也会自动清理）。 |

业务请求携带 `Authorization: Bearer <access_token>`。认证中间件采用双轨：只要请求带有任何认证 cookie（`token`、`csrf_token`、`recovery_token`），就走严格的 cookie + CSRF 轨道，`Authorization` 头不会绕过 CSRF；只有不带 cookie 的 Bearer 请求才走移动端轨道。移动端 token 带 `client=mobile` 与 `jti`，校验 `aud`、`exp`、`auth_epoch`、用户状态以及设备会话未被撤销，且不能作为浏览器 cookie 重放。

推送默认关闭，需服务端开启 `mobile.push_enabled = true` 并配置密钥环。推送正文固定为通用提示，负载仅携带 `event` 与不透明路由标识（`session_id`、`run_id`、`approval_id`），绝不包含模型输出、代码、路径或工具入参。

## 会话：`/api/sessions`

全部路由需要有效会话，并自动限制到登录用户的默认工作区。

| 方法与路径 | 额外要求 | 语义 |
|---|---|---|
| `GET /api/sessions?include_archived=false&q=...` | 无 | 列出当前作用域会话（支持按标题和消息内容关键词 `q` 检索）；默认不含 archived |
| `POST /api/sessions` | CSRF | 创建会话；body 可含 `title`，默认 `New Chat` |
| `PATCH /api/sessions/{session_id}` | CSRF | 重命名当前作用域会话 |
| `POST /api/sessions/{session_id}/archive` | CSRF | 归档会话 |
| `POST /api/sessions/{session_id}/restore` | CSRF | 恢复已归档会话 |
| `DELETE /api/sessions/{session_id}` | CSRF + 5 分钟内近期认证 | 删除会话及其关联数据 |
| `GET /api/sessions/{session_id}/messages?limit=50` | 无 | 读取持久化消息 |
| `GET /api/sessions/{session_id}/pending-approvals` | 无 | 读取当前会话等待中的审批；工具输入已脱敏 |
| `GET /api/sessions/{session_id}/export?format=markdown|json` | 无 | 导出当前会话内容（Markdown 或 JSON 附件） |
| `POST /api/sessions/{session_id}/branch` | CSRF | 从指定消息前缀派生新会话分支（无损重编/重新生成） |

未知或外租户 session 统一表现为 `404 session not found`。对 archived session 发起新 chat 返回 `409`。

## 聊天与 run 流：`/api/chat`

`POST /api/chat` 需要会话、CSRF，响应为 `text/event-stream`。请求可以提供：

- `message`，或 assistant-ui `messages` 中最后一条用户文本；
- `session_id`，兼容字段 `id`；两者都不提供时创建新 session。
- `model`：可选模型 ID（须在已配置模型目录中，否则返回 `422`）；省略时依次使用租户偏好 `default_model` 与部署默认模型。
- `planning_mode`：`never`、`auto` 或 `always`；省略时依次使用租户偏好 `default_planning_mode` 与部署配置。消息的 `plan:` 前缀优先强制请求计划。
- `context_refs`：可选上下文引用列表（最多 12 项，`kind` 为 `file`、`doc` 或 `skill`；`file` 支持 `start_line`/`end_line` 行号切片并强制经过工作区安全路径校验与脱敏）。

服务在返回流之前完成 session 作用域检查、用户消息持久化、runtime acquire、run lease 与初始 checkpoint 写入。并发超过租户 run 配额返回 `429`；runtime 容量或可用性不足返回 `503`，可能带 `Retry-After`。

每个成功流的控制顺序以 [`DataStreamEncoder`](../src/multiclaw/stream.py) 为准：

1. `start`。
2. transient `data-session`，包含规范化 session payload。
3. transient `data-run`，包含 `session_id` 和新 `run_id`。客户端必须以这个 run ID 关联后续审批与诊断。
4. `start-step`，随后是文本、推理或工具 chunk。

后续事件可能包括：

- `text-start` / `text-delta` / `text-end`；
- `reasoning-start` / `reasoning-delta` / `reasoning-end`；
- `data-context-recall`（包含本轮注入的 `pinned`、`memories` 与 `knowledge` 引用溯源并持久化至助手消息 `parts`）；
- `tool-input-available`、`tool-output-available`、`tool-output-error`；
- `tool-approval-request`；
- transient `data-event`，包含精确 tenant/workspace/session/run 作用域和已脱敏数据；
- `finish-step` 与 `finish`，或 `error`。

等待审批时 `finishReason` 为 `tool-calls`，run 持久化为 `AWAITING_USER`，并不等于 run 完成。正常结束使用 `stop`。客户端断开只结束订阅，任务在服务端继续；同一会话已有活动执行时直接提交返回 `409`，可使用排队接口。刷新后从会话 Tasks 面板查看任务及进度，并重新读取 pending approvals 和持久化消息。

### 后台任务与控制

| 方法与路径 | 作用 |
|---|---|
| `GET /api/sessions/{session_id}/runs` | 最近 100 个当前会话 run 的持久状态 |
| `GET /api/runs/{run_id}/events?session_id=...&cursor=0` | 读取并订阅已脱敏 SSE 日志；`id` 为会话内序号，可用 cursor 或 Last-Event-ID 续传 |
| `GET /api/runs/{run_id}/usage?session_id=...` | 累计输入/输出 Token、调用次数、估计标记、可选估计费用及配置上限 |
| `POST /api/runs/{run_id}/steer` | body 为 session_id/message；持久化补充指令，在后续模型调用边界消费 |
| `POST /api/sessions/{session_id}/queue` | body 为 message；按会话 FIFO 排队，不阻塞当前订阅 |
| `GET /api/sessions/{session_id}/queue` | 读取排队请求及执行/失败状态 |

全部接口需要当前租户认证；变更需要 CSRF，越界资源返回 404。取消仍使用 `/api/runs/{run_id}/cancel`，会停止当前活动生产者；关闭页面或停止本地读流不会取消服务端工作。审批和沙箱要求在后台保持有效。进度日志只用于交付重放，不触发模型或工具重新执行。

排队请求的状态持久化，服务进程重启后未完成队列显示 interrupted，需用户重新提交。已开始的 run 继续遵循现有检查点恢复规则；非幂等工具结果不确定时仍进入人工处理路径。Token 使用量跨恢复累计；时间上限约束每段活动执行。审批等待不保持运行生产者。

## 审批与权限规则：`/api/approvals`、`/api/permission-rules`

| 方法与路径 | 要求 | 语义 |
|---|---|---|
| `GET /api/approvals/{approval_id}` | 会话 | 在当前 tenant/workspace 内读取 approval 状态、version、expiry |
| `POST /api/approvals/{approval_id}/decision` | 会话 + CSRF | body 为 `approved`、当前 `version` 与可选 `remember_scope`（`once` / `session` / `workspace`）；以 CAS 决策并在需要时写入允许规则返回 `remembered_rule_id` |
| `POST /api/approve` | 会话 + CSRF | 兼容别名，body 还包含 `approval_id`；不进入 OpenAPI，新集成不要使用 |
| `GET /api/permission-rules` | 会话 | 列出当前工作区及可选 `session_id`/`tool_name` 的声明式 `allow` / `deny` / `ask` 权限规则 |
| `POST /api/permission-rules` | 会话 + CSRF | 创建声明式权限规则（`.git`、`.env*`、工作区边界及 shell 元字符防护不可被规则绕过） |
| `DELETE /api/permission-rules/{rule_id}` | 会话 + CSRF | 删除当前作用域内的权限规则 |

外租户/不存在的 approval 返回 `404`，已解决或 version 冲突返回 `409`，过期返回 `410`。客户端必须使用最近读取的 version，不能在冲突后盲目重试旧决策。

## Durable Plan 与 runs：`/api/plans`、`/api/runs`

所有 Plan/run 请求需要有效登录会话；tenant/workspace 身份由服务端推导，客户端只提供 `session_id`。GET 使用查询参数，POST 使用 JSON body，并携带 CSRF header。Plan 响应包含 `current_version`、`aggregate_version`、不可变 `versions`、`decisions`、`runs` 和 `latest_attempts`；run 响应包含 `status`、`initial_plan_version`、`active_plan_version`、`cancel_requested_at`、`final_summary_available` 和 `latest_attempts`，不返回原始 checkpoint。

| 方法与路径 | 作用 |
|---|---|
| `GET /api/sessions/{session_id}/plans` | 列出会话的计划及其版本、决定和运行记录 |
| `GET /api/plans/{plan_id}?session_id=...` | 读取当前作用域 Plan 及版本历史 |
| `POST /api/plans/{plan_id}/decision` | 提交 approve/reject/revise；成功响应为 SSE |
| `POST /api/plans/{plan_id}/runs` | 重新执行当前已批准版本；成功响应为 SSE |
| `GET /api/runs/{run_id}?session_id=...` | 读取当前作用域 run 与步骤尝试状态 |
| `GET /api/runs/{run_id}/trace?session_id=...` | 读取按时间排序的脱敏 run 追踪时间线（checkpoint/tool/approval/audit）及用量 |
| `POST /api/runs/{run_id}/fork` | 从 `checkpoint_id`（或最新可分叉 checkpoint）基于不可变历史分叉创建新 run（SSE 流），响应头带 `X-Forked-From-Run-Id` 与 `X-Forked-From-Checkpoint-Id` |
| `POST /api/runs/{run_id}/cancel` | 持久化取消请求；以 SSE 返回 run 状态 |
| `POST /api/runs/{run_id}/summary/retry` | 重试等待中的最终总结；成功响应为 SSE |

决策 body 包含 `session_id`、`decision_id`、`plan_version`、`expected_version` 和 `action`。`plan_version` 对应当前计划版本，`expected_version` 对应 `aggregate_version`；只有 `revise` 必须提供非空 `feedback`，其他 action 不接受反馈。重试同一决定时保留 `decision_id` 和请求内容。其他 POST 的 body 为 `{"session_id":"..."}`。

未知或跨作用域资源统一返回 `404`。版本、CAS 或重复决策冲突返回 `409`；决策冲突响应可包含 `detail.code=plan_decision_conflict` 和最新 Plan。重新运行要求当前版本已批准且没有活动 run；总结重试也需要可重试状态，否则返回 `409`。

控制流可能发送 `data-plan-decision`、`data-plan-revised`、`data-plan-step-status` 和 `data-run-status`。SSE 通知不能替代持久化状态：客户端在刷新、切换会话或处理冲突后应重新 GET。取消请求落库不代表已经结束，也不能撤回外部服务已接受的副作用。完整流程见 [Durable Plans 指南](durable-plans.md)。

## 记忆与知识库：`/api/memories`、`/api/knowledge`

全部接口需要有效登录会话；变更接口需要 CSRF。Agent 同时可通过只读工具 `knowledge_search` 检索集合内容，并在上下文 L2 自动注入匹配片段。

| 方法与路径 | 额外要求 | 语义 |
|---|---|---|
| `GET /api/memories` | 无 | 列出工作区长期记忆条目 |
| `POST /api/memories` | CSRF | 创建长期记忆条目（禁止使用内部系统类型） |
| `POST /api/memories/distill` | CSRF | 从指定会话或文本中提炼、冲突消解并去重写入长期记忆（可选模型辅助语义合并） |
| `PATCH /api/memories/{memory_id}` | CSRF | 更新长期记忆内容、类型、`pinned` 状态或 metadata |
| `DELETE /api/memories/{memory_id}` | CSRF | 删除长期记忆条目 |
| `GET /api/knowledge/collections` | 无 | 列出知识库集合 |
| `POST /api/knowledge/collections` | CSRF | 创建知识库集合 |
| `DELETE /api/knowledge/collections/{collection_id}` | CSRF | 删除集合及其文档与切片 |
| `GET /api/knowledge/collections/{collection_id}/documents` | 无 | 列出集合内已索引文档 |
| `GET /api/knowledge/documents?q=...` | 无 | 跨集合检索当前工作区已索引文档列表 |
| `GET /api/knowledge/documents/{document_id}/chunks` | 无 | 读取指定文档的切片与起止行号信息 |
| `DELETE /api/knowledge/documents/{document_id}` | CSRF | 删除单个知识库文档并级联清理其切片与向量索引 |
| `POST /api/knowledge/collections/{collection_id}/documents` | CSRF | 写入并切片文档（按内容 SHA-256 去重；若配置 embedding 则同时生成向量） |
| `POST /api/knowledge/collections/{collection_id}/upload` | CSRF | 上传并解析富文本文档（PDF、DOCX、HTML、CSV/TSV、JSON、Markdown、文本与代码） |
| `POST /api/knowledge/collections/{collection_id}/index-workspace` | CSRF | 按 glob 增量同步工作区文档与代码（SHA-256 未变更跳过，可选 `prune_missing` 清理已删除文件；返回 `added`/`updated`/`skipped`/`pruned`） |
| `POST /api/knowledge/search` | CSRF | 混合检索（中英文分词 BM25 + 余弦向量 RRF 融合 + 二阶段重排与行号引用溯源 `citations`） |

## 工作区文件浏览、Diff 与审计日志

| 方法与路径 | 额外要求 | 语义 |
|---|---|---|
| `GET /api/workspace/files` | 无 | 只读列出当前工作区文件树（强制过滤 `.git`、`.env*` 及工作区外符号链接） |
| `GET /api/workspace/file?path=...&start_line=...&end_line=...` | 无 | 只读预览工作区文本文件内容与可选行范围（限制在当前工作区内并经敏感信息脱敏；拒绝二进制文件） |
| `GET /api/workspace/diff?path=...` | 无 | 只读返回当前工作区 Git 分支、变更文件与脱敏后的 Unified Diff（强制跳过 `.git` 与 `.env*`） |
| `GET /api/workspace/rules` | 无 | 只读返回当前工作区自动加载的 `AGENTS.md` / `CLAUDE.md` 项目规则文件（经脱敏与工作区边界校验） |
| `GET /api/audit-logs?event_type=...&limit=...` | 无 | 列出当前作用域最近脱敏审计日志 |

## 协作接口

协作接口继续使用 Cookie 认证和变更请求的 CSRF 检查。

所有查询携带父 `session_id`，POST body 也包含它。错误或跨作用域 ID 返回 404，状态冲突返回 409。功能未开启时操作返回 503。

| 路由 | 行为 |
|---|---|
| `GET /api/collaboration?session_id=...` | 功能状态、会话的分派和团队 |
| `POST /api/agents` | 创建并立即返回子任务句柄 |
| `GET /api/agents/{id}` | 分派状态与结果 |
| `GET /api/agents/{id}/transcript` | 成员对话、近期进度和待审批操作 |
| `POST /api/agents/{id}/steer` · `/cancel` | 持久化补充指令或取消 |
| `GET /api/agents/{id}/changes` · `POST /api/agents/{id}/accept` | 单独任务的 diff 与 digest 绑定接受 |
| `POST /api/teams` · `GET /api/teams/{id}` | 创建团队、成员与任务板 |
| `POST /api/teams/{id}/tasks` | 创建任务、依赖与成员分派 |
| `GET` · `POST /api/teams/{id}/messages` | 用户到成员或广播消息 |
| `POST /api/teams/{id}/cancel` | 取消成员运行与待执行任务 |
| `GET /api/teams/{id}/changes` · `POST /api/teams/{id}/accept` | 完成团队的 Writer 改动整体审阅与接受 |

团队成员改动只能走整体接受；重叠文件和基线变化会被拒绝。内部 Agent 会话不用于普通聊天。生命周期见[协作指南](collaboration.md)。

## 自演化审阅：`/api/evolution`

仅在 `evolution.enabled = true` 时可用，否则返回 `503`（`overview` 返回 `enabled: false`）。所有写接口遵循 Cookie + CSRF，作用域取自 `TenantContext`，跨租户资源一律 `404`。

| 路径 | 方法 | 说明 |
|---|---|---|
| `/api/evolution/overview` | GET | 模式、待审阅数、生效产物数、活跃锚点数、当日搜索 Token 用量 |
| `/api/evolution/proposals` | GET | 提案列表，可用 `status` 过滤 |
| `/api/evolution/proposals/{id}` | GET | 提案详情，含候选内容、unified diff 与验证报告 |
| `/api/evolution/proposals/{id}/approve` | POST | 激活已验证提案并触发运行时刷新；请求体 `expected_version` + `expected_digest`，不匹配返回 `409` |
| `/api/evolution/proposals/{id}/reject` | POST | 拒绝提案并进入 Regret Ledger；请求体 `expected_version` |
| `/api/evolution/artifacts` | GET | 版本化产物列表，可用 `tier` 过滤 |
| `/api/evolution/artifacts/{id}/rollback` | POST | 回滚当前生效版本、恢复前驱并触发运行时刷新；请求体 `expected_version` |
| `/api/evolution/experiences` | GET | Tier 2 经验列表（未启用 `tier2` 时为空） |
| `/api/evolution/experiences` | POST | 添加用户偏好（仅 `preference`；`verified_lesson` 只能由有完成态证据 Run 的系统反思写入） |
| `/api/evolution/experiences/{id}/retire` | POST | 淘汰经验；请求体 `expected_version` |
| `/api/evolution/anchors` | GET | 回归评估锚点列表，可用 `status` 过滤 |
| `/api/evolution/anchors` | POST | 注册人工维护的黄金回归锚点（校验命令安全并脱敏任务摘要，支持绑定 `source_run_id`） |
| `/api/evolution/anchors/{id}/retire` | POST | 淘汰指定回归锚点 |
| `/api/evolution/params/specs` | GET | 返回 Tier 3a 白名单参数名、所属域、允许范围及当前值 |
| `/api/evolution/params/proposals` | POST | 提交 Tier 3a 参数候选（`trace_id`、`params`、`rationale`）；仅白名单整数参数且范围校验；须通过外部基准的双基线门槛才进入 `verified`，且只能人工批准 |

## Secret：`/api/secrets`

`provider` path 参数不含冒号时视为 LLM provider，例如 `openai` → kind `llm`、name `openai`；也可以使用 `{kind}:{providerName}`。

| 方法与路径 | 额外要求 | 语义 |
|---|---|---|
| `GET /api/secrets` | 无 | 返回当前租户 metadata：provider kind/name、secret name、masked value、更新时间 |
| `PUT /api/secrets/{provider}/{name}` | CSRF + 近期认证 | body `value`；服务端 envelope 加密后 upsert，仅返回 metadata |
| `DELETE /api/secrets/{provider}/{name}` | CSRF + 近期认证 | 删除当前租户 Secret |
| `POST /api/secrets/{provider}/{name}/test` | CSRF + 近期认证 | 用短生命周期明文验证凭据；只返回 `{ok:true}` |

API 从不返回 plaintext。keyring 不可用时写入/测试返回 `503`；不存在为 `404`；不支持的验证目标或无效凭据为 `422`；上游验证服务不可用为 `503`。

## 模型、偏好、能力与用量

| 方法与路径 | 额外要求 | 语义 |
|---|---|---|
| `GET /api/models` | 无 | 返回模型目录（含 `provider`、`capability_tags`、`available`、`is_default`）及当前生效默认模型 |
| `GET /api/preferences` | 无 | 返回当前租户工作区偏好（`default_model`、`default_planning_mode`、`fallback_models`、`disabled_mcp_servers`、`disabled_skills`、`custom_instructions`、`prompt_templates`） |
| `PUT /api/preferences` | CSRF | 更新上述偏好（部分提交保留未传入字段）；未知 `default_model` 或 `fallback_models` 返回 `422` |
| `GET /api/prompt-templates` · `POST /api/prompt-templates` | 会话（POST 带 CSRF） | 列出或保存工作区自定义 `/slash` Prompt 模板（按名称去重、最多 30 个、自动脱敏） |
| `DELETE /api/prompt-templates/{template_id}` | CSRF | 删除指定 Prompt 模板 |
| `GET /api/runtime/capabilities` | 无 | 返回 Skills 列表、MCP 服务器状态与启用状态，以及脱敏沙箱 readiness 摘要 |
| `GET /api/usage/summary` | 无 | 返回今日配额占用、累计 run/Token/估算费用、`cache_read_tokens`、`cache_write_tokens`、`cache_hit_rate` 及 `by_model` 分模型统计 |

## 自动化、Webhook 与通知渠道

管理接口使用会话 Cookie 认证（写请求带 CSRF）。入站触发接口 `POST /api/webhooks/{webhook_id}` 为公开端点，使用独立 HMAC-SHA256 签名与防重放校验，不依赖浏览器会话。

| 方法与路径 | 认证与校验 | 语义 |
|---|---|---|
| `GET /api/triggers` · `POST /api/triggers` | 会话（写带 CSRF） | 列出或创建定时触发器（`cron` 5 字段表达式 + IANA 时区，或 `one_off` 一次性时间戳） |
| `PATCH` · `DELETE /api/triggers/{trigger_id}` | 会话 + CSRF | 启停/修改调度参数或删除触发器 |
| `GET /api/triggers/{trigger_id}/deliveries` | 会话 | 查看触发器的幂等投递记录与关联 `run_id` |
| `GET /api/webhooks` · `POST /api/webhooks` | 会话（写带 CSRF） | 列出或创建入站 Webhook（创建响应仅一次性返回 `secret`） |
| `POST /api/webhooks/{webhook_id}/rotate-secret` | 会话 + CSRF | 轮换 Webhook HMAC 密钥，旧签名立即失效 |
| `PATCH` · `DELETE /api/webhooks/{webhook_id}` | 会话 + CSRF | 启用/停用或删除 Webhook |
| `POST /api/webhooks/{webhook_id}` | `X-MultiClaw-Timestamp` + `X-MultiClaw-Signature` HMAC-SHA256 | 公开入站触发；防 300s 重放窗口、64 KiB 负载上限、可选 `X-MultiClaw-Delivery` 幂等键，payload 经脱敏后注入模板运行 |
| `GET /api/channels` · `POST /api/channels` | 会话（写带 CSRF） | 管理 Slack / Discord / Feishu / WeCom / 通用 HMAC Webhook 通知渠道；目标 URL 经 Anti-SSRF 检查并 envelope 加密存储 |
| `POST /api/channels/{channel_id}/test` · `DELETE /api/channels/{channel_id}` | 会话 + CSRF | 发送脱敏测试通知或删除渠道 |

## 双向 IM 网关：`/api/im`

管理接口用于配置租户级飞书、企微、Slack 网关与配对绑定；平台入站 HTTP 回调端点不依赖浏览器会话，严格通过对应平台签名及加解密算法鉴权。

| 方法与路径 | 认证与校验 | 语义 |
|---|---|---|
| `GET /api/im/gateways` | 会话 | 返回 `enabled`、`allowed_platforms` 与脱敏网关列表（含连接状态与摘要，绝不返回明文凭证） |
| `POST /api/im/gateways` · `PATCH /api/im/gateways/{gateway_id}` · `DELETE /api/im/gateways/{gateway_id}` | 会话 + CSRF | 创建、更新或删除 IM 网关；写入凭据通过 `SecretEnvelopeService` 加密并托管长连接生命周期 |
| `POST /api/im/gateways/{gateway_id}/test` | 会话 + CSRF | 验证目标 IM 网关凭据连通性并返回脱敏预览 |
| `POST /api/im/gateways/{gateway_id}/pairing-code` | 会话 + CSRF + 5 分钟内近期认证 | 生成一次性 `/bind <code>` 配对码（HMAC-SHA256 摘要入库，5 次错误自动锁定） |
| `GET /api/im/bindings` · `DELETE /api/im/bindings/{binding_id}` | 会话（DELETE 带 CSRF） | 列出或一键吊销已配对的外部聊天绑定 |
| `POST /api/im/feishu/callback/{gateway_id}` | `X-Lark-Signature` + 可选 AES-256-CBC 解密与 Verification Token | 公开飞书 HTTP 回调（支持 `url_verification`、消息事件与卡片交互按钮） |
| `GET` · `POST /api/im/wecom/callback/{gateway_id}` | `WXBizMsgCrypt` (`msg_signature` SHA1 + AES-256-CBC 32 字节 PKCS#7) | 公开企微回调验证与 XML 加密事件/模板卡片回调；不支持模板卡片时自动降级为短码 `/ok` `/no` 审批 |
| `POST /api/im/slack/events/{gateway_id}` · `POST /api/im/slack/interactions/{gateway_id}` | `X-Slack-Signature` (`v0` HMAC-SHA256 + 300s 防重放) | 公开 Slack Events API 与 Block Kit 交互按钮回调 |

## 账号删除：`/api/account/deletion`

| 方法与路径 | 要求 | 语义 |
|---|---|---|
| `POST /api/account/deletion` | 会话 + CSRF + 5 分钟内近期认证 | 确认无活动 run，调度延迟删除，撤销 runtime 并清除登录 cookie |
| `GET /api/account/deletion` | deletion recovery cookie 或 Bearer token | 返回当前 job 状态与 `purge_after` |
| `POST /api/account/deletion/recover` | recovery auth + CSRF | 在窗口内恢复账号并清除 recovery/session/CSRF cookie |

存在活动 run 时请求删除返回 `409`，detail 为含 `code=ACTIVE_RUNS` 的对象。恢复窗口过期返回 `410`。recovery token 只授权当前 job 的状态与恢复路由，不是普通 API 会话。

## 健康检查与指标：`/api/health`、`/metrics`

| 方法与路径 | 认证 | 语义 |
|---|---|---|
| `GET /api/health/live` | 公开 | `200 {"status":"live"}`；仅证明进程可响应 |
| `GET /api/health/ready` | 公开 | 全部门禁通过时 `200`，否则 `503`；返回 `ready`、`status`、`checks_failed` |
| `GET /metrics` | 回环或 Bearer token | Prometheus 文本 exposition（LLM 请求/耗时/TTFT/Token 与工具耗时指标）；`observability.prometheus_enabled=false` 时禁用 |

readiness 验证数据库连接/版本、Alembic revision、schema 完整性、默认工作区关系、工作区权限和 keyring；MySQL 还检查 UTC、READ-COMMITTED、InnoDB 与字符集。负载均衡器应以 ready 为放量门禁，不能仅使用 live。

## Computer Use 观测与控制

所有 Computer Use 端点均要求已认证租户并校验当前 `session_id` 归属（跨租户返回 `404`）；写操作受同源/CSRF 防护（移动端 Bearer 鉴权兼容）：

| 方法与路径 | 说明 |
|---|---|
| `GET /api/capabilities` / `GET /api/runtime/capabilities` | 返回 skills、MCP、原生沙箱与 `computer_use` 就绪状态（含 `browser_ready`、`desktop_ready`、`ssrf_probe_ok`、`vision_models`） |
| `GET /api/computer/sessions/{session_id}/status` | 返回指定会话沙箱状态、当前 URL/标题、动作计数、`last_sha256` 与截图路径 |
| `GET /api/computer/sessions/{session_id}/screenshot` | 返回当前最新 PNG 截图（强制 `Cache-Control: no-store` 与 `X-Content-Type-Options: nosniff`） |
| `POST /api/computer/sessions/{session_id}/stop` | 急停并回收指定会话的浏览器或桌面沙箱进程/容器 |

聊天 SSE 流在界面变更后推送轻量化 `{type: "data-computer-frame", data: {...}, transient: true}` 事件（仅包含截图 URL 与元信息，不包含 base64 图像内容或明文凭据）。

## 作用域与错误形态

- 身份来自服务端验证的 cookie，不接受客户端传 tenant/workspace 作为授权依据。
- session/run/approval/Secret 查询都必须匹配当前 tenant/workspace；run 事件继续精确匹配 session/run。
- 普通 FastAPI 错误形态为 `{"detail":"message"}`。少数业务错误的 detail 是结构化对象，例如删除活动 run 冲突。
- validation error 使用 FastAPI/Pydantic `422` 列表；认证失败通常 `401`，账号 pending deletion 或 CSRF 为 `403`。
- scope 隐藏使用 `404`，不要通过错误差异推断其他租户资源。
- runtime 暂不可用为 `503 {"detail":"runtime temporarily unavailable"}` 并带 `Retry-After`。

## 主动心跳巡检：`/api/heartbeat`

管理工作区级主动巡检配置、外网监控列表与 Proactive Inbox 提醒收件箱；全部写操作要求有效认证与 CSRF，跨租户资源统一返回 `404`。

| 方法与路径 | 要求 | 语义 |
|---|---|---|
| `GET /api/heartbeat/config` · `PUT /api/heartbeat/config` | 会话（写带 CSRF） | 读取或更新心跳开关、周期、晨报 Cron、时区、静音时段、每日通知与 Token 上限 |
| `GET /api/heartbeat/watches` · `POST /api/heartbeat/watches` | 会话（写带 CSRF） | 列出或创建 URL / Topic 监控项；URL 类型校验 Anti-SSRF，且强制执行数量与最小周期配额 |
| `PATCH` · `DELETE /api/heartbeat/watches/{watch_id}` | 会话 + CSRF | 启停、调整条件或删除监控项 |
| `GET /api/heartbeat/alerts` · `GET /api/heartbeat/alerts/{alert_id}` | 会话 | 分页查看 Proactive Inbox（含每日晨报、监控变化、到期记忆提醒与未读计数） |
| `POST /api/heartbeat/alerts/{alert_id}/act` | 会话 + CSRF | 绑定/创建会话跟进处理；`execute=true` 时在后台直接运行建议指令 |
| `POST /api/heartbeat/alerts/{alert_id}/dismiss` | 会话 + CSRF | 忽略提醒并级联关闭关联承诺记忆；`mute_watch=true` 时同步停用来源监控项 |
| `POST /api/heartbeat/run` | 会话 + CSRF | 手动触发一次只读漏斗巡检（支持 `dry_run` 与 `force_check`） |

移动端 Expo 推送事件支持 `proactive_brief` 与 `proactive_alert`，载荷固定附带脱敏标题与深链 `multiclaw://alerts/{alert_id}`。

认证后，完整、可机器读取的字段定义始终以运行时 `/openapi.json` 为准；兼容别名 `/api/approve` 不会出现在 schema 中。
