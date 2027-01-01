# MultiClaw 隔离容器 Computer Use 与多模态视觉设计

**日期：** 2026-12-31  
**状态：** 设计稿待评审（面向阶段化实施）  
**基线：** `origin/master`（`2b324ce`）  
**关联规范：** [原生沙箱架构设计](2026-08-03-native-sandbox-backends-design.md) · [安全模型](../../security-model.md) · [可恢复任务运行时设计](2026-09-30-p0-reliable-task-runtime-design.md)

---

## 1. 背景与设计目标

当前 MultiClaw 的外部网页能力局限于 [`web_search.py`](../../../src/multiclaw/tools/web_search.py) 与 [`web_fetch.py`](../../../src/multiclaw/tools/web_fetch.py)。其中 `WebFetchInvocation._browser_fetch` 虽然集成了 Playwright，但仅用于**单次无状态抓取转 Markdown**，执行完即销毁浏览器实例，无法点击交互、填写表单、保持页面会话，也无法处理桌面应用或可视化验收。同时，[`src/multiclaw/llm/providers.py`](../../../src/multiclaw/llm/providers.py) 与 [`src/multiclaw/agent/compaction.py`](../../../src/multiclaw/agent/compaction.py) 目前仅支持纯文本与工具调用消息，尚未打通图像视觉输入链路。

本设计在严守 [`security-model.md`](../../security-model.md) 隔离底线的前提下，为 MultiClaw 补齐 **“多模态视觉输入 + 有状态沙箱浏览器 + 可选容器 Xvfb 桌面操控”** 能力。

### 核心设计决策

1. **绝不直接操控宿主机桌面**：所有浏览器与桌面 GUI 操控均运行在租户/会话级隔离沙箱内，严禁通过 `host_unsafe_dev_only` 在生产环境暴露宿主机 GUI。
2. **双形态分层架构（Browser Mode + Desktop Mode）**：
   - **Browser Mode（Phase 1，轻量必选）**：有状态 Playwright Chromium 会话（支持 DOM Accessibility Snapshot + 截图混合定位、点击、输入、滚动、下载到隔离目录），复用现有 [`NetworkPolicy`](../../../src/multiclaw/tools/network_policy.py) 与 [`AllowlistEgressProxy`](../../../src/multiclaw/governance/sandbox/proxy.py) 阻断内网 SSRF。
   - **Desktop Mode（Phase 2，容器增强）**：基于 [`ContainerSandboxBackend`](../../../src/multiclaw/governance/sandbox/container.py) 启动受限 Xvfb + 轻量窗口管理器容器（`--cap-drop=ALL`、`--security-opt=no-new-privileges:true`、`--read-only` 根文件系统、`.git` 只读、`.env*` 屏蔽），提供屏幕截图 + 鼠标键盘坐标动作（GUI Computer Use）与只读实时画面预览。
3. **图像引用外置化，不污染检查点与上下文预算**：
   - 截图统一以 SHA-256 落盘到工作区 `.multiclaw/computer-use/screenshots/<sha256>.png`。
   - 对话历史、`memory_entries` 与 `execution_checkpoints`（受 `262144` 字节上限约束）只存轻量 `image_ref` 元数据，绝不持久化 Base64 大图。
   - 仅在模型推理请求构建阶段，按滑动窗口水合最近 $K$ 张（默认 $K=3$）截图为 Provider 原生视觉块。
4. **非幂等与防注入底线**：
   - 网页交互与桌面点击天然具有外部副作用且面临页面 Prompt Injection 风险，工具统一声明为 `RecoveryStrategy.NON_IDEMPOTENT_GUARD`（崩溃恢复时绝不盲目自动重放点击或表单提交）。
   - 导航到非预设白名单域名、提交表单、上传文件、输入敏感凭据等动作默认走 `CoreToolScheduler` + `PermissionChecker` 审批。

---

## 2. 多模态视觉流水线改造（前置底座）

Computer Use 的前提是模型能“看见”当前浏览器/桌面截图，需先对模型路由与上下文压缩层做无破坏性升级：

### 2.1 `llm/providers.py` 与能力标签路由

1. 在 `multiclaw.toml` / `LLMSettings.capability_tags` 约定 `"vision"` 标签（例如 `"claude-sonnet-4-6": ["text", "function_calling", "extended_thinking", "vision"]`）。
2. 定义统一的内部多模态内容块（与现有 `content: str` 兼容）：
   - 文本消息仍保持 `str`；
   - 含图消息（`user` 或 `tool` 结果附带截图）使用内部规范块：`{"type": "image_ref", "path": ".multiclaw/computer-use/screenshots/...", "media_type": "image/png", "width": 1280, "height": 800, "sha256": "..."}`。
3. 在各 `ProviderAdapter.build_request()` 执行前通过 `hydrate_multimodal_messages()` 转换：
   - **OpenAIAdapter**：转为 `{"type": "image_url", "image_url": {"url": "data:image/png;base64,...", "detail": "high"}}`（注意：OpenAI Chat Completions 中 `role="tool"` 不直接支持图片块时，紧随 tool result 注入一条受控内部 `user` 观察帧消息 `[Computer screenshot for tool_call_id=...]`，并做好轮次对齐）。
   - **AnthropicAdapter**：原生支持在 `tool_result.content` 数组内直接嵌入 `{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "..."}}`。
   - **非视觉模型保护**：若当前会话模型未标记 `"vision"`，拒绝注册 GUI 坐标工具或在调用前给出清晰降级提示（仅暴露 Browser DOM Accessibility Tree 文本快照模式）。

### 2.2 `agent/compaction.py` 与预算计算适配

- 更新 `estimate_request_tokens()`：遇到 `image_ref` 块时按固定视觉开销估算（如每张活跃图 `1400` tokens），避免未水合前偏低或水合后因 Base64 字符串长度误报 `ContextBudgetExceeded`。
- 新增 **视觉滑动窗口裁剪**：保留最近 $K=3$ 步的活跃 `image_ref` 参与水合；更早历史步骤中的 `image_ref` 自动降级为文本占位摘要 `"[Earlier screenshot omitted: sha256=..., 1280x800]"`，确保多步 Computer Use 跑满几十轮仍不会挤爆上下文窗口。

---

## 3. 沙箱执行架构与生命周期（`src/multiclaw/computer/`）

新增独立包 `src/multiclaw/computer/`，并由 `TenantRuntime` 托管会话级执行容器/浏览器生命周期：

```text
src/multiclaw/computer/
├── __init__.py
├── models.py             # ComputerSessionSpec, ViewportSpec, ScreenshotArtifact, ActionResult
├── artifacts.py          # 截图/下载文件安全落盘（O_NOFOLLOW、路径锁定 .multiclaw/computer-use/、大小配额）
├── session_manager.py    # 绑定 (tenant_id, workspace_id, session_id) 的会话级浏览器/容器托管、TTL 自动回收
├── browser_runtime.py    # Playwright 有状态控制器（DOM 紧凑快照 + 元素标号 + 截图 + NetworkPolicy 路由守卫）
├── desktop_runtime.py    # 容器内 Xvfb + xdotool + scrot 控制客户端（通过受控容器 daemon / Unix socket 通信）
└── container_image/      # Dockerfile.computer-use（非 root 用户、Chromium、Xvfb、fluxbox、xdotool、scrot）
```

### 3.1 会话级沙箱生命周期（解决“跨步状态丢失”与“僵尸容器”）

与现有单次 `--rm` 执行 `shell` 不同，Computer Use 需要跨多轮保持标签页、滚动位置与窗口状态：

1. **作用域隔离**：每个 `ComputerSession` 绑定 `(tenant_id, workspace_id, session_id)`，同租户上限 `max_computer_sessions_per_tenant = 2`（默认复用当前会话的独占实例）。
2. **安全挂载与网络隔离**：
   - 继承 [`ContainerSandboxBackend`](../../../src/multiclaw/governance/sandbox/container.py) 加固参数：`--read-only`、`--cap-drop=ALL`、`--security-opt=no-new-privileges:true`、`--memory=1536m`、`--cpus=1.5`、`--pids-limit=128`。
   - 仅将租户工作区内隔离目录 `.multiclaw/computer-use/downloads/` 挂载为下载输出目录；`.git` 只读、`.env*` 覆盖为 `/dev/null`，不暴露宿主机 Home 或其他租户目录。
   - **网络必须走 `AllowlistEgressProxy` 或配置策略**：Browser Mode 在 Playwright 层同时绑定 `route_web_socket`（按域名白名单管控而非粗暴全禁，但继续阻止私网/回环/元数据 IP）和 `context.route`；Desktop Mode 强制容器走 `--network=none` 或仅允许通过 `AllowlistEgressProxy` 出网（禁用直连宿主机网关私网）。
3. **自动回收链**：
   - 空闲超时回收（默认 `idle_ttl_seconds = 600`）；
   - `RuntimePool.evict` / `RuntimePool.revoke(tenant_id)` / 服务关闭 `lifespan` exit / 会话删除 / `DeletionWorker` 必须同步销毁容器并清理 `.multiclaw/computer-use/` 临时态。

---

## 4. 工具体系与权限审批边界

向 [`ToolRegistry`](../../../src/multiclaw/tools/registry.py) 注册两套受特性开关控制的工具组（默认关闭，随配置逐步放开）：

### 4.1 Phase 1：有状态 Browser Use 工具（DOM 快照 + 视觉双模）

优先提供语义化定位工具（比纯坐标点击成功率更高、Token 消耗更低），同时每次状态变更后附带截图：

| 工具名 | 动作 | 只读/变更 | 审批策略（默认） |
|---|---|---|---|
| `browser_open` | 启动或复用会话浏览器并打开 URL | 变更（网络外连） | 非白名单域名 `ask`；白名单内可配置 `allow` |
| `browser_snapshot` | 获取紧凑无障碍树（带编号 `[e12]`）+ 当前视口截图 | 只读 | `allow` |
| `browser_click` | 按元素编号 `[e12]` 或 `(x, y)` 点击 | 变更 | 命中高风险按钮/非白名单域或首次外站交互 `ask` |
| `browser_type` | 向输入框键入文本（可选脱敏凭据引用） | 变更 | 若引用 Secret 占位符必须 `ask`；普通检索可按域规则记忆 |
| `browser_scroll` | 页面或容器滚动 | 变更（无外发副作用） | `allow`（受域策略约束） |
| `browser_wait` | 等待选择器/网络稳定或固定毫秒（上限 15s） | 只读 | `allow` |
| `browser_close` | 关闭并销毁当前会话浏览器实例 | 变更 | `allow` |

> **关键安全特性（凭据不进上下文）**：当需要帮用户登录网站时，支持通过 `secret_ref` 参数引用租户加密 Vault 中的网站登录凭据，在沙箱控制层注入输入框——明文密码**永不出现在模型上下文、Prompt、SSE 事件或截图中**（截图前自动遮蔽 `input[type="password"]` 区域或跳过输入回显帧）。

### 4.2 Phase 2：容器 Xvfb Desktop Computer Use 工具

当配置 `tools.computer_use.desktop_enabled = true` 且容器镜像就绪时开放：

- `computer_screenshot`（只读，`allow`）：截取当前 `1280x800` 虚拟桌面截图并返回 `image_ref`。
- `computer_action`（变更，`ask` 或会话级授权，动作包含 `left_click` / `double_click` / `right_click` / `move` / `drag` / `type` / `key` / `scroll` / `open_app`）。
- 强制节流：单次 Run 最多连续执行 `max_computer_actions_per_run = 40` 步，防止死循环空烧视觉 Token。

---

## 5. 前端与移动端实时观察及人机接管

1. **实时画面观察 API**：
   - `GET /api/computer/sessions/{session_id}/status`：返回当前沙箱模式、活跃 URL/标题、屏幕尺寸、容器状态。
   - `GET /api/computer/sessions/{session_id}/screenshot`：鉴权（Cookie+CSRF 或 Mobile Bearer）且严格校验 `TenantContext` 后返回最新 PNG 截图（禁止跨租户访问）。
   - `POST /api/computer/sessions/{session_id}/stop`：用户一键急停并销毁当前浏览器/桌面容器。
2. **SSE 事件与 UI 集成**：
   - 执行每步动作后通过精确四元组 `EventRouter` 发送 `data-computer-frame`（仅含 `artifact_path`、`url`、`action_summary`、`step_index`，无明文凭据）。
   - Web 端 [`WorkspaceArtifactDrawer`](../../../frontend/src/components/chat/WorkspaceArtifactDrawer.tsx) 新增 **Screen / Browser** 视图页签，实时展示操作画面与动作轨迹；遇到 `ApprovalToolUI` 弹窗时可直接对照当前画面决定批准或拒绝。
   - 移动端在聊天工具组与 Task 页提供缩略图预览与点击大图查看。

---

## 6. 安全红线、配置与测试门禁

### 6.1 配置模型（`src/multiclaw/config/settings.py`）

```toml
[tools.computer_use]
enabled = false
mode = "browser" # browser | desktop
backend = "container" # container | playwright_sandbox
container_image = "multiclaw-computer:latest"
viewport_width = 1280
viewport_height = 800
idle_ttl_seconds = 600
max_sessions_per_tenant = 2
max_live_screenshots_in_context = 3
max_actions_per_run = 40
allowed_domains = []
blocked_domains = ["169.254.169.254", "localhost", "*.local"]
```

### 6.2 不可妥协的测试与探测门禁

- 启动探测（`RuntimeFactory.probe_startup()`）必须独立验证 `computer_use` 镜像/Playwright 可用性与 **SSRF 私网阻断探针**（访问 `http://127.0.0.1`、`http://169.254.169.254`、禁止域必须 fail closed）；`/api/health/ready` 或独立 `/api/capabilities` 明确上报能力就绪度，未就绪时不向模型注册工具。
- 网页 Prompt Injection 防护：在 `ContextBuilder` 系统指令与工具输出包裹层显式标记 `UNTRUSTED_PAGE_CONTENT` 边界，任何网页文本不得绕过 `PermissionChecker` 提升工具权限。
