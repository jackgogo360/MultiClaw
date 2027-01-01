# MultiClaw 主动心跳巡检（Proactive Heartbeat）架构设计

**日期：** 2026-12-31  
**状态：** 设计稿待评审（面向阶段化实施）  
**基线：** `origin/master`（`2b324ce`）  
**关联规范：** [双向 IM 对话网关设计](2026-12-31-bidirectional-im-gateway-design.md) · [移动端设计](2026-12-31-mobile-expo-design.md) · [RSI 自进化设计](2026-12-31-rsi-harness-architecture-design.md)

---

## 1. 背景与设计目标

MultiClaw 当前已在 [`src/multiclaw/automations/`](../../../src/multiclaw/automations) 实现了定时任务（Cron / One-off）与入站 Webhook，在 [`src/multiclaw/memory/distiller.py`](../../../src/multiclaw/memory/distiller.py) 实现了长期记忆提炼与冲突消解，并在 [`src/multiclaw/mobile/push.py`](../../../src/multiclaw/mobile/push.py) 实现了移动端脱敏推送。然而，只要用户不主动发消息、也不手动写死 Cron Prompt，系统便完全处于静态等待状态。

业界 2026 年主流 PA（OpenClaw `Heartbeat`、OpenAI Dots `Morning Brief`、Google Gemini Tasks `Topic Monitor`、豆包「小豆」）已证明“**平时静默、有高价值变化才主动触达**”是 PA 与普通 Chatbot 的核心分水岭，同时也暴露了两个工程教训：
1. **Token 空烧**：每次巡检都拉起完整大模型对话会导致单位成本失控；
2. **噪音打扰与错误执行**：重复推送已过期偏好、或在用户离线时自动执行有副作用动作会破坏信任。

本设计在复用现有自动化调度与推送底座的基础上，构建**低成本、零打扰、安全只读的主动心跳巡检系统（`src/multiclaw/heartbeat/`）**。

---

## 2. 核心设计原则

1. **两阶段低成本漏斗（Cheap Deterministic Gate → Bounded Triage）**：
   - **Stage 1（0 Token 确定性增量采集）**：仅检查自上次巡检以来的实际变化（未过期的记忆待办/承诺、工作区/知识库文件摘要增量、用户订阅网页/搜索主题的内容哈希差异）。**若无任何变更且未到晨间简报时间窗，直接结束本轮巡检，消耗 0 Token**。
   - **Stage 2（轻量分诊与严格阈值）**：仅在 Stage 1 有实质增量时调用配置的小模型（`triage_model`）判断是否值得通知；输出结构化决策，达不到显著性阈值仍保持静默。
2. **去重冷却 + 勿扰时段（Anti-Spam）**：
   - 通过 `dedupe_key`（如主题 URL + 内容变更哈希或记忆条目 ID）与冷却窗口，防止连续几轮反复推同一条预警。
   - 支持按用户 IANA 时区配置勿扰时段（Quiet Hours）及每日最大主动触达条数上限。
3. **默认只读与“建议先审后做”**：
   - 心跳巡检 Run 本身不拥有写入文件、`shell`、发外部请求或 Computer Use 变更工具权限。
   - 若发现需要进一步处理（如“目标页面已上新，是否生成对比报告？”），只生成**主动建议卡片（`suggested_prompt`）**推给用户；用户在 Web / Mobile / 飞书 / 企微 / Slack 点击确认后，才拉起正式会话 Run。
4. **记忆一致性保护（防“已买完还天天推降价”）**：
   - 记忆召回严格过滤已被 `supersede` 或用户手动归档/标记完成的记忆条目（复用 [`distiller.py`](../../../src/multiclaw/memory/distiller.py) 的语义替换机制），并支持用户在简报卡片上一键点击“已完成 / 不再提醒”，直接写入记忆状态消解。

---

## 3. 模块结构与端到端流程

```text
src/multiclaw/heartbeat/
├── __init__.py
├── models.py             # HeartbeatConfig, WatchItem, SignalDelta, TriageDecision, ProactiveAlert
├── collectors/
│   ├── memory_signals.py # 扫描活跃/置顶记忆中的待办、时间承诺、周期性偏好
│   ├── workspace_diff.py # 扫描工作区文件变化、Git 状态（若为仓库）及知识库同步增量
│   └── web_watch.py      # 受 NetworkPolicy 保护的网页快照哈希与 WebSearch 主题增量对比
├── triage.py             # 轻量结构化 LLM 分诊 + 日预算/冷却门控 + 简报合成
├── dispatcher.py         # 多端投递：Web 收件箱 + MobilePushService (proactive_brief/alert) + IM 网关
└── worker.py             # HeartbeatWorker：周期扫表、CAS 抢占、执行与退避
```

### 3.1 执行流水线

```mermaid
flowchart TD
    Tick["HeartbeatWorker 周期扫描 (如每 60s)"] --> Due["CAS 抢占到期的租户 HeartbeatConfig"]
    Due --> Quiet{"处于 Quiet Hours 或已达日预算/推送上限?"}
    Quiet -->|是| Skip0["跳过并更新 next_check_at_ms (0 Token)"]
    Quiet -->|否| S1["Stage 1: 确定性信号采集 (Memory / Workspace / Web Watch)"]
    S1 --> HasDelta{"存在增量变化或到达 Morning Brief 时窗?"}
    HasDelta -->|否| Skip1["静默结束 (0 Token)"]
    HasDelta -->|是| S2["Stage 2: 轻量 triage_model 结构化评估"]
    S2 --> Worth{"should_notify == true 且未命中 dedupe_key 冷却?"}
    Worth -->|否| LogOnly["记录静默日志, 不打扰用户"]
    Worth -->|是| Persist["落库 proactive_alerts (关联可选关联会话)"]
    Persist --> Push["多端投递: Web + MobilePush (脱敏) + 已绑定 IM 卡片"]
```

---

## 4. 三大首版信号源设计

### 4.1 信号源一：长期记忆待办与时间承诺（Memory Commitments）

- **来源**：读取当前 `(tenant_id, workspace_id)` 的有效 `memory_entries`（排除 `superseded_by` 标记及 `resolved=true` 条目）。
- **提取规则**：支持用户在对话中自然提及的跟进线索（如“下周三前提醒我看合同”、“持续关注某项目进展”），在 `distiller.py` 中新增结构化类型 `commitment` / `watch_hint`（含可选 `due_at_ms`、`recurrence`）。
- **去噪**：用户点击推送卡片上的“已处理 / 无需再提醒”或对话中说“我已经买好了/取消了”，`distiller` 自动将该记忆置为 `resolved` 或 `superseded`，后续心跳不再召回。

### 4.2 信号源二：工作区与知识库增量（Workspace & RAG Deltas）

- **来源**：对比上次心跳记录的快照状态，检测：
  1. 工作区关键文件增删改或 Git 未提交变更摘要（不触发模型读全量代码，仅汇总文件路径与字节变化量）；
  2. Knowledge RAG 增量同步的新入库文档数；
  3. 可选状态提示：未完成的 `AWAITING_USER` 审批、近期失败的 Cron Trigger 或待审核的 `EvolutionService` 提案数量（作为简报附注，避免重复报警）。

### 4.3 信号源三：主题与网页监控（Web & Search Watchlist）

- **数据结构（`heartbeat_watches`）**：用户可在 Web/App 或对话中让助理“盯住”特定网页或主题：
  - `watch_type = 'url'`：使用 [`web_fetch.py`](../../../src/multiclaw/tools/web_fetch.py) 的 `light` / `markdown` 安全抓取（受 `NetworkPolicy` 防 SSRF 保护），规范化提取正文后计算 `content_sha256`；仅当哈希相对 `last_content_hash` 发生变化时，把前后文本 Diff 片段送入 Stage 2 分诊（过滤广告/时间戳抖动）。
  - `watch_type = 'topic'`：调用 [`web_search.py`](../../../src/multiclaw/tools/web_search.py) 检索指定关键词，与上次记录的 Top URL 集合做差集；仅当出现新发布条目时送入 Stage 2 判断相关性。
- **限额**：每租户默认最多 `max_watches_per_tenant = 10`，单条 Watch 最小轮询间隔 `min_interval_minutes = 30`（防止高频爬虫滥用）。

---

## 5. 数据模型与持久化（`schema.py` + Alembic）

新增 4 张作用域表，均带 `(tenant_id, workspace_id)` 复合外键（`RESTRICT`）并接入 `DeletionWorker` 清除顺序：

1. **`heartbeat_configs`**：`tenant_id`、`workspace_id`（PK/UQ）、`enabled`、`interval_minutes`（默认 `60`）、`morning_brief_enabled`、`morning_brief_cron`（如 `"0 8 * * *"`）、`timezone`（默认 `"UTC"`）、`quiet_hours_start`（如 `"22:00"`）、`quiet_hours_end`（如 `"08:00"`）、`max_notifications_per_day`（默认 `5`）、`daily_token_budget`（默认 `30000`）、`next_check_at_ms`、`last_checked_at_ms`、`version`（用于 CAS 抢占）。
2. **`heartbeat_watches`**：`watch_id` PK、`tenant_id`、`workspace_id`、`name`、`watch_type`（`'url' | 'topic'`）、`target`（URL 或搜索词）、`criteria`（用户关注点说明，如“仅关注降价或新品发布”）、`interval_minutes`、`next_check_at_ms`、`last_content_hash`、`last_snapshot_excerpt`、`enabled`、`created_at`、`updated_at`。
3. **`heartbeat_alerts`**：`alert_id` PK、`tenant_id`、`workspace_id`、`category`（`'morning_brief' | 'watch_update' | 'memory_reminder' | 'workspace_digest'`）、`dedupe_key`、`title`、`summary`、`evidence_json`、`suggested_prompt`、`session_id`（若由用户点击继续执行后绑定的会话）、`status`（`'unread' | 'acted' | 'dismissed'`）、`created_at`。
4. **`heartbeat_usage_daily`**：按 `(tenant_id, workspace_id, day_utc)` 记录 `tokens_used` 与 `notifications_sent`，确保每日预算与推送频控在进程重启后依然严格生效。

---

## 6. 多端触达与交互闭环

### 6.1 移动端推送（扩展 `MobilePushService`）

- 在 [`src/multiclaw/mobile/push.py`](../../../src/multiclaw/mobile/push.py) 的 `PUSH_EVENTS` 中新增 `"proactive_brief"` 与 `"proactive_alert"`。
- **坚持脱敏推送原则**：推送文案仅包含通用提示（如 `"MultiClaw 每日简报已生成"` / `"MultiClaw 发现一条关注更新"`）与不透明路由 ID（`alert_id`），点击后通过 `multiclaw://alerts/{alert_id}` 唤醒 App 拉取受鉴权详情。

### 6.2 双向 IM 网关与 Web 工作台

- **IM 网关**：若租户绑定了飞书/企微/Slack 双向网关，投递结构化通知卡片并附带三个动作按钮：
  1. `立即让助理深入处理`（以 `suggested_prompt` 创建/续接会话 Run）；
  2. `标记已处理`（更新 `heartbeat_alerts.status = 'dismissed'` 并写入记忆已解决）；
  3. `静默此类提醒`（关闭对应 Watch 或降低同类信号权重）。
- **Web 控制台**：在侧边栏顶部增加“Inbox / 主动简报”角标抽屉，可集中查看历史简报、管理 Watchlist、一键配置勿扰时段与每日预算。

---

## 7. 配置与成本保护（`src/multiclaw/config/settings.py`）

新增 `HeartbeatSettings`：
```toml
[heartbeat]
enabled = false
poll_interval_seconds = 30
triage_model = "" # 留空则回退至 llm.default_model，建议配置轻量经济模型
max_triage_tokens_per_run = 4000
default_daily_token_budget = 30000
default_cooldown_minutes = 360
max_watches_per_tenant = 10
min_watch_interval_minutes = 30
```

- 与 [`RuntimeSettings.tenant_daily_token_limit`](../../../src/multiclaw/config/settings.py#L94) 联动：若租户总日额度已耗尽或密钥缺失，心跳自动 skip 且不产生报错噪声。
- 严格遵守 [`secrets.allow_platform_fallback = false`](../../../multiclaw.toml) 边界：租户未配置可用模型密钥时 fail closed 跳过，绝不偷偷消耗平台兜底 Key。
