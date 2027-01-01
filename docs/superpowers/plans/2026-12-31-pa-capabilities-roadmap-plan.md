# MultiClaw PA 核心能力补齐实施计划（IM 网关 / Computer Use / 主动心跳）

**日期：** 2026-12-31  
**状态：** 实施路线图（待评审启动开发）  
**基线：** `origin/master`（`2b324ce`，当前 Alembic `head` 为 `20261231_0010`）  
**关联设计规范：**
- [双向 IM 对话网关架构设计](../specs/2026-12-31-bidirectional-im-gateway-design.md)
- [隔离容器 Computer Use 与多模态视觉设计](../specs/2026-12-31-computer-use-sandbox-design.md)
- [主动心跳巡检架构设计](../specs/2026-12-31-proactive-heartbeat-design.md)

---

## 1. 总体编排顺序与依赖关系

建议采用 **“先打通触达面（IM 网关），再叠加主动唤醒（Heartbeat），同步分步推进高安全敏感的视觉与隔离执行（Computer Use）”** 的四阶段路线，所有能力均通过独立特性开关（默认 `false`）受控上线：

```mermaid
flowchart LR
    P1["Phase 1: 双向 IM 网关 MVP<br/>(飞书长连接 + Slack Socket + 企微回调)"] --> P2["Phase 2: 主动心跳巡检<br/>(Stage1 零成本采集 + Stage2 分诊 + IM/Mobile 触达)"]
    P1 --> P3["Phase 3: 视觉输入 + 有状态 Browser Use<br/>(providers/compaction 视觉适配 + Playwright 会话)"]
    P3 --> P4["Phase 4: 容器 Xvfb Desktop Computer Use<br/>(受控桌面容器 + Web/Mobile 实时画面观察)"]
```

选择该顺序的工程理由：
1. **IM 网关先落地**，能立刻把 `BackgroundRunManager` 与 `Approval` CAS 流程接到用户每天打开的飞书/企微/Slack，而且主动心跳（Phase 2）产出的简报与建议卡片可直接复用 IM 卡片触达。
2. **Computer Use 拆成 Phase 3（视觉基础设施 + Browser Use）与 Phase 4（容器 Xvfb 桌面）**，先把 `llm/providers.py` 与 `agent/compaction.py` 的图像引用/滑动窗口打稳，再把高资源占用的 Xvfb 容器放到最后独立加固，避免阻塞前两个高 ROI 特性交付。

---

## 2. 分阶段任务拆解

### Phase 1：双向 IM 对话网关（飞书 / 企微 / Slack）

#### 1.1 存储与安全底座（Alembic `0011_im_gateway`）
- 修改 [`src/multiclaw/storage/schema.py`](../../../src/multiclaw/storage/schema.py)：新增 `im_gateways`、`im_pairing_codes`、`im_bindings`、`im_inbound_events`，全部带 `(tenant_id, workspace_id)` 外键与 UTC 毫秒时间列。
- 新增 `alembic/versions/*_im_gateway.py`（接在 `20261231_0010` 之后），同步适配 SQLite 与 MySQL 8 方言。
- 更新 [`src/multiclaw/storage/repositories/deletions.py`](../../../src/multiclaw/storage/repositories/deletions.py) 与 `tests/test_deletion_worker.py`，确保账号清除按 `im_inbound_events -> im_bindings -> im_pairing_codes -> im_gateways` 顺序清理，并在 `RuntimePool.revoke()` 中立刻停止长连接任务。

#### 1.2 核心网关与平台适配器（`src/multiclaw/im/`）
- 新增 `src/multiclaw/im/pairing.py` 与 `security.py`：实现一次性配对码（HMAC 摘要 + 5 次错误锁定 + 10 分钟 TTL）、Slack `v0` 验签、飞书事件加密解密、企微 `WXBizMsgCrypt` 加解密与签名校验。
- 新增 `src/multiclaw/im/providers/{feishu,wecom,slack}.py`：
  - 飞书：WebSocket 长连接客户端 + HTTP 回调兼容 + Card `schema 2.0` 渲染；
  - Slack：Socket Mode WSS + Events HTTP 兼容 + Block Kit 审批/Plan 卡片；
  - 企微：加密回调解析 + AccessToken 缓存 + 模板卡片/短码文本审批双模降级。
- 新增 `src/multiclaw/im/dispatcher.py` 与 `worker.py`：打通 `BackgroundRunManager`、`EventRouter` 精确四元组订阅与 1.8 秒节流编辑；处理 `/new`、`/sessions`、`/cancel`、`/status` 与运行中文本自动 `steer`。
- 集成 [`src/multiclaw/server.py`](../../../src/multiclaw/server.py)：新增 `IMGatewaySettings`（`im.enabled = false`），在 `lifespan` 启动并托管启用网关的后台任务。

#### 1.3 API 与控制台 UI
- 新增 `src/multiclaw/api/im.py`：网关 CRUD、连通性测试、生成配对码（`require_recent_auth`）、绑定查询与吊销，以及三平台公开回调路由。
- 前端 [`AutomationsPanel.tsx`](../../../frontend/src/components/automations/AutomationsPanel.tsx) 新增 **IM Gateways** 页签；文档更新 `docs/api.md`、`docs/configuration.md`、`docs/security-model.md`。

#### 1.4 Phase 1 验证门禁
- 后端单元测试：签名/加解密向量测试、防重放测试、配对码暴力破解锁定测试、跨租户卡片伪造审批拒绝测试、SQLite/MySQL 迁移与删除测试。
- 手动联调清单：飞书测试企业长连接发消息 + 触发 `shell` 审批点卡片通过；Slack Socket Mode 消息流与中断；企微回调验证与短码审批兜底。

---

### Phase 2：主动心跳巡检（Proactive Heartbeat）

#### 2.1 存储与配置（Alembic `0012_proactive_heartbeat`）
- 新增 `heartbeat_configs`、`heartbeat_watches`、`heartbeat_alerts`、`heartbeat_usage_daily` 四表及 Alembic 迁移，并接入 `DeletionRepository` 清除顺序。
- 在 [`src/multiclaw/config/settings.py`](../../../src/multiclaw/config/settings.py) 新增 `HeartbeatSettings`（默认 `enabled = false`）。
- 扩展 [`src/multiclaw/memory/distiller.py`](../../../src/multiclaw/memory/distiller.py) 支持提取带跟进/期限信号的 `commitment` 记忆，以及用户确认后的 `resolved` 状态标记。

#### 2.2 两阶段巡检与触达闭环（`src/multiclaw/heartbeat/`）
- 实现 Stage 1 零成本采集器（`memory_signals.py`、`workspace_diff.py`、`web_watch.py`），无增量直接跳过（0 Token）。
- 实现 Stage 2 轻量分诊器（`triage.py`）：强制只读、严格结构化输出、日预算与静默冷却（`dedupe_key`）、Quiet Hours 时区校验。
- 实现 `dispatcher.py` 与 `worker.py`：CAS 抢占到期配置；扩展 [`MobilePushService`](../../../src/multiclaw/mobile/push.py) 支持脱敏 `proactive_brief` / `proactive_alert`；若配置了 Phase 1 IM 网关，同步发送带“深入处理 / 已处理 / 静默”按钮的简报卡片。

#### 2.3 API、Web 与移动端界面
- 新增 `src/multiclaw/api/heartbeat.py`（配置管理、Watchlist CRUD、简报列表与状态更新、手动触发 dry-run）。
- Web 控制台与 `mobile/` 增加“主动简报与关注主题”入口及 Deep Link `multiclaw://alerts/{alert_id}`。

#### 2.4 Phase 2 验证门禁
- 测试：无变化时 0 LLM 调用断言、Quiet Hours 跳过断言、冷却窗口防重复推送断言、日预算熔断断言、`allow_platform_fallback=false` 下无 Key fail closed 断言。

---

### Phase 3：多模态视觉输入 + 有状态 Browser Use

#### 3.1 多模态视觉底座（无破坏性改造）
- 在 [`src/multiclaw/llm/providers.py`](../../../src/multiclaw/llm/providers.py) 实现 `image_ref` 水合层（OpenAI `image_url` / Anthropic `image` block），通过 `llm.capability_tags` 中的 `"vision"` 控制可见性。
- 在 [`src/multiclaw/agent/compaction.py`](../../../src/multiclaw/agent/compaction.py) 适配固定图片 Token 估算与**最近 $K=3$ 张活图滑动窗口**，防止检查点（`262144` 字节）与上下文溢出。

#### 3.2 有状态沙箱浏览器（`src/multiclaw/computer/`）
- 实现 `artifacts.py`（`O_NOFOLLOW` 安全落盘 `.multiclaw/computer-use/`）与 `session_manager.py`（会话级复用、TTL 自动销毁、`RuntimePool.revoke` 联动清理）。
- 实现 `browser_runtime.py` 与 `src/multiclaw/tools/browser.py`：`browser_open` / `snapshot` / `click` / `type` / `scroll` / `wait` / `close`，统一强制 `RecoveryStrategy.NON_IDEMPOTENT_GUARD` 与 [`NetworkPolicy`](../../../src/multiclaw/tools/network_policy.py) 私网/WebSocket 阻断；支持 `secret_ref` 凭据直注不入上下文。
- 新增 `src/multiclaw/api/computer.py` 截图/状态接口与 Web [`WorkspaceArtifactDrawer`](../../../frontend/src/components/chat/WorkspaceArtifactDrawer.tsx) **Browser** 实时观察页签。

#### 3.3 Phase 3 验证门禁
- 安全门禁：SSRF 探针（拦截 `127.0.0.1`、`169.254.169.254`、内网网段与未授权 WebSocket）、`secret_ref` 不落盘/不进 SSE 脱敏测试、崩溃恢复不重放非幂等点击测试。
- 预算与压测：连续 20 步截图操作后 `execution_checkpoints` 体积与上下文 Token 保持有界。

---

### Phase 4：容器 Xvfb Desktop Computer Use

#### 4.1 镜像与容器控制器
- 提供 `docker/computer-use/Dockerfile`（非 root 用户、Chromium、Xvfb、fluxbox、xdotool、scrot 与轻量本地 socket 控制代理）。
- 基于 [`ContainerSandboxBackend`](../../../src/multiclaw/governance/sandbox/container.py) 接入会话级长生命周期容器（`--read-only`、`--cap-drop=ALL`、`--security-opt=no-new-privileges:true`、资源配额、网络强制走 `--network=none` 或 `AllowlistEgressProxy`）。

#### 4.2 桌面动作工具与 UI 联调
- 注册 `computer_screenshot` 与 `computer_action`（严格受 `vision` 模型能力标签、`max_actions_per_run` 熔断和 `ask` 审批保护）。
- 在 Web 端与移动端补齐画面预览与“急停容器”按钮；在 `RuntimeFactory.probe_startup()` 接入镜像与隔离探测。

---

## 3. 全局持续门禁（每阶段合并前必过）

1. **数据库与迁移契约**：`uv run pytest tests/test_migrations.py tests/test_schema_contract.py tests/test_deletion_worker.py`（覆盖 SQLite 与 MySQL 8 双分支）。
2. **全量后端与前端检查**：`uv run pytest -q`、`cd frontend && npm run lint && npm run build && npm run test:e2e`。
3. **共享客户端与移动端检查**：`cd packages/multiclaw-client && npm run typecheck && npx vitest run`、`cd mobile && npm run typecheck && npm run lint`。
4. **文档一致性门禁**：更新 `docs/api.md`、`docs/configuration.md`、`docs/security-model.md` 后运行 `uv run python scripts/check_docs.py` 与 `uv run pytest tests/test_documentation.py`。
