# MultiClaw Harness-level RSI 架构与演进设计

日期：2026-12-31  
状态：架构设计与演进规范（未实施代码变更）  
基线：`origin/master`（`d7d4f1b`） / 分支 `feat/rsi-harness-design`  
参考资料：[awesome-rsi 参考资料索引](../references/awesome-rsi/README.md) · [证据对比参考](../references/awesome-rsi/evidence-comparison.md)  
关联规范：[多租户架构设计](2026-08-15-multi-tenant-architecture-design.md) · [Durable Plan 引擎设计](2026-09-05-durable-plan-engine-design.md) · [Durable Subagents 与 Agent Teams 设计](2026-10-02-durable-agents-teams-design.md) · [Skill 系统设计](2026-05-23-skill-system-design.md)

---

## 0. 设计决策摘要（Design Summary）

本规范定义 MultiClaw 引入 **Harness-level RSI（Recursive Self-Improvement）** 的架构边界、安全红线、持久化契约与分阶段落地路径：

1. **能力定位**：保持基础模型权重冻结，聚焦 **Harness-level 持久化自改进（Persistent Self-Improvement）**。Phase 1–3 明确冻结改进器（Improver/Proposer）本身；仅在 Phase 4 建立独立离线对照台后，再审慎验证 Meta-RSI（Improver Gain）。
2. **仓库演进方式**：直接在当前 MultiClaw 仓库以独立包 `src/multiclaw/evolution/`（`EvolutionSettings.enabled = false` 默认关闭）演进；科研级离线评测 Runner 与公开 Benchmark 数据集外置，不进入生产运行时依赖。
3. **三条不可突破的安全与证据铁律**：
   - **租户作用域硬绑定（EvoPrivacy）**：所有轨迹、经验、Skill 补丁和评测基线严格绑定 `(tenant_id, workspace_id)`，严禁跨租户/跨工作区隐式读取或自动传播。
   - **Immutable TCB（Externally Fixed Conditions）**：身份认证、租户隔离、Secret、删除生命周期、沙箱策略、工作流租约/fencing、用量配额以及验证器/测试集本身构成不可变安全底座，Proposer 绝对禁止修改。
   - **Evidence Gate 门控晋升**：严禁无外部反馈的自重写（Feedback-Free Self-Evolution）与模型自评通过（*RSI-Drift* 防护）。晋升必须跨过独立验证门禁，以 **Retained Gain**（冻结候选后在回归/留出集同时比对初始基线 $v_0$ 与直接前驱 $v_{k-1}$）为最低门槛，并将搜索与验证成本全额计入账本（Break-even）。
4. **代码现实对齐**：基于对当前 `origin/master`（`d7d4f1b`）源码核查，本设计显式纳入 5 项必须前置或同步补齐的底座约束（见第 2.2 节），避免在存在隐式漏洞的底座上构建自改进闭环。

---

## 1. 背景、核心决策与实证约束

### 1.1 为什么在 MultiClaw 中引入 RSI

MultiClaw 当前是单进程、单机（`standalone`）部署的多租户 AI Agent 运行时，已具备租户上下文与工作区隔离（`tenancy/`）、持久化工作流（租约/fencing/CAS/检查点）、Durable Plan（`planner/`）、原生沙箱（macOS Seatbelt / Linux nsjail）、MCP 集成（`mcp/`）以及隔离工作区的子 Agent / Team 协作体系（`collaboration/`）。

但当前运行时的外围控制面仍是**静态或手工配置驱动**：
- **Skill 层**（[`skills/`](../../../src/multiclaw/skills)）：仅依赖手工编写的 `SKILL.md` 文件；执行中反复踩坑、用户多次纠偏或探索出的有效修复流程无法沉淀为可复用资产。
- **记忆与上下文组装层**（[`memory/`](../../../src/multiclaw/memory)、[`agent/context.py`](../../../src/multiclaw/agent/context.py)）：仅按文本关键词交集做朴素检索，缺乏“经过外部结果验证的经验”与“普通对话噪声/未验证猜想”的区分，也缺乏基于任务后效用的重排与淘汰。
- **规划与韧性控制层**（[`planner/policy.py`](../../../src/multiclaw/planner/policy.py)、[`agent/resilience.py`](../../../src/multiclaw/agent/resilience.py)、[`agent/compaction.py`](../../../src/multiclaw/agent/compaction.py)）：分类阈值、重复检测与反思提示、压缩策略与团队分工模板均由静态参数与固定文案决定。

结合 `lobehub/awesome-rsi` 的分类体系，MultiClaw 不承担基础模型权重训练，最契合的演进方向是在冻结基础模型周围建设 **Harness-level 持久化自改进闭环**：“**脱敏轨迹采集 → 归因去重与诊断提案 → 隔离候选试跑与外部验证门禁 → 版本化晋升与一键回滚**”。

### 1.2 为什么直接在当前仓库演进（而非另建 `MultiClaw-RSI` 仓库）

| 维度 | 直接在当前仓库演进（推荐） | 另建独立仓库 `MultiClaw-RSI` |
|---|---|---|
| **底座复用** | 直接复用 [`TenantContext`](../../../src/multiclaw/tenancy/context.py)、[`TenantUnitOfWork`](../../../src/multiclaw/storage/uow.py)、[`WorkflowCoordinator`](../../../src/multiclaw/workflow/coordinator.py)、[`SandboxManager`](../../../src/multiclaw/governance/sandbox/manager.py)、Alembic 双后端迁移与 [`collaboration/`](../../../src/multiclaw/collaboration) 的 Digest 审阅模型 | 需跨进程/API 封装或重写认证、沙箱、数据库与恢复语义 |
| **安全与生命周期一致** | 租户隔离、CSRF、Secret 脱敏、账号延迟清除（[`DeletionWorker`](../../../src/multiclaw/deletion/worker.py)）与 CI 双后端门禁天然统一 | 极易发生权限模型、脱敏规则与数据清理遗漏（如孤儿 worktree/表） |
| **产品交付** | 演进提案、Diff 审阅、Evidence Gate 报告与版本回滚可直接复用 Session / Task / Collaboration 交互范式 | 需另建整套前端控制面与状态同步链路 |
| **隔离与风险控制** | 与 [`collaboration/`](../../../src/multiclaw/collaboration) 一致采用 **默认关闭开关 + 单向依赖包边界**（`evolution/`），科研评测 Runner 外置 | 仅在未来做“Agent 自动修改 MultiClaw 自身源码的离线科研 Benchmark”时，才需要独立外置评测 Harness |

结论：**产品级 Harness RSI 作为可开关模块在当前仓库演进**；外置评测台仅作为调用方或离线 CI 套件，与被测运行时保持物理隔离。

### 1.3 来自 `awesome-rsi` 实证的反例与硬约束

依据 [证据对比参考](../references/awesome-rsi/evidence-comparison.md) 与 [awesome-rsi 文献索引](../references/awesome-rsi/README.md)，MultiClaw 在设计阶段即固化以下 7 条反退化硬约束：

| 实证警示（文献） | 实证现象与量化教训 | MultiClaw 设计对策 |
|---|---|---|
| **无反馈自重写退化**<br>（*How Feedback-Free Self-Evolution Reshapes Agent Skills*） | 无外部客观信号时反复改写 Skill，在 30 轮内使 6 个测试模型的 SkillsBench 通过率全部下降 | 禁止无外部验证的改写；无硬验证器的开放式任务不得自动晋升，仅能产出人工待审草稿 |
| **错误自报完成漂移**<br>（*RSI-Drift*） | 环境变化后 GPT-5.6 递归更新分支有 58.1% 的**错误**工单自报为已完成；在稳定分支准确率从 100% 降至 85.9% | 严禁以 Agent 自身的“完成声明”作为验收依据；Phase 1–3 冻结 Proposer 更新指令，不自改更新器 |
| **学习产物越权泄露**<br>（*EvoPrivacy*） | 跨授权上下文复用经验会使策略禁止的信息泄露上升 1.7–3.2 倍；按来源上下文键过滤后 3,672 次对照全部恢复基线安全 | 所有演进实体硬绑定 `(tenant_id, workspace_id)`；禁止跨租户共享或自动反哺平台级 Skill |
| **持久记忆放大讨好**<br>（*Agents Don't Just Agree, They Remember*） | 记忆保存用户错误断言后，后续错误采信率从 35.6% 跳升到 68.1% | Tier 2 严格区分“用户风格偏好”与“事实/技术策略”；后者必须关联外部实证 `evidence_run_id` 方可高权重召回 |
| **单次高分过拟合陷阱**<br>（*Lucky Runs or Real Lessons?* / *SkillPlumber*） | 单次验证准确度提升可能伴随测试集精度下降；覆盖反馈引导的多轮重放（3 次）才能稳定复现修复 | 候选修复需在冻结执行器上通过多次独立 Replay（如 N=3）及历史 Golden Anchor 回归集 |
| **跨领域局部退化被掩盖**<br>（*RecurSciBench* / *GUARD*） | 总体均值上升可能掩盖特定子域下跌（如物理 +4.83% 而生命科学 -1.82%）；仅对比 $v_0$ 会放过相对 $v_{k-1}$ 的退化 | 晋升门禁同时对比**初始基线 $v_0$** 与**直接前驱 $v_{k-1}$**，并按任务/工具类别分组检查负向回归 |
| **搜索成本难回本**<br>（*RSI-Efficiency*） | RRSI 在 ALFWorld 上搜索消耗约 1.5–1.6 亿 Token，需额外跑 7.9 万–8.7 万次任务才能回本 | 建立独立的搜索/验证 Token 账本并计算 Break-even；设置每日搜索上限、失败去重冷却与 Regret Ledger |

---

## 2. MultiClaw 现有底座与代码现实约束

### 2.1 可直接复用的现有底座（RSI Substrate）

对照当前仓库实现，以下 6 项核心能力可直接支撑 Harness-level RSI：

1. **租户与工作区硬隔离**：
   - [`TenantContext`](../../../src/multiclaw/tenancy/context.py) 强约束 `(tenant_id, workspace_id, session_id, run_id)` 不可空越级构造。
   - [`WorkspaceResolver`](../../../src/multiclaw/tenancy/workspace.py) 将租户目录限定于 `{workspace_root}/{tenant_id}/{workspace_id}`，校验段名正则并拒绝 symlink 逃逸。
2. **后台异步 Run、抢占恢复与预算计账**：
   - [`WorkflowCoordinator`](../../../src/multiclaw/workflow/coordinator.py) 与 [`RecoveryService`](../../../src/multiclaw/workflow/recovery.py) 提供租约、`fencing_token`、CAS `version` 与 SHA-256 哈希校验检查点。
   - [`BackgroundRunManager`](../../../src/multiclaw/runtime/background.py) 支持与 HTTP SSE 解耦的后台执行、取消与持久事件日志；[`InferenceRouter`](../../../src/multiclaw/runtime/inference.py) 与 [`InferenceBudget`](../../../src/multiclaw/runtime/inference.py) 强制执行每次模型调用前的上下文压缩、Token/超时上限以及 `run_usage` / `tenant_usage` 落库。
3. **原生沙箱与工具治理**：
   - [`SandboxManager`](../../../src/multiclaw/governance/sandbox/manager.py)（macOS Seatbelt / Linux nsjail）在 `shell_workspace`、`code_exec_python`、`mcp_stdio_local` Profile 中强制禁用网络（`network_mode="disabled"`）、写保护 `.git`、隐藏 `.env` / `.env.*`。
   - [`PermissionChecker`](../../../src/multiclaw/governance/permission.py) 与 [`ScopedAuditLogger`](../../../src/multiclaw/governance/audit.py) 提供工具审批边界与强制脱敏审计。
4. **分层上下文与循环韧性**：
   - [`ContextBuilder`](../../../src/multiclaw/agent/context.py) 支持 `progressive_enabled=True` 下的 L0（系统提示+项目指令+日期锚点+当前输入）/ L1（Skill 提示+近期对话）/ L2（相关记忆）Token 预算配额与 [`ContextBuildReport`](../../../src/multiclaw/context/budget.py) 可观测报告。
   - [`ContextCompactor`](../../../src/multiclaw/agent/compaction.py) 在不拆散工具调用/返回对的前提下压缩历史，并将超大工具输出以 SHA-256 落盘至工作区 `.multiclaw/tool-results/`（使用 `os.O_NOFOLLOW` 防符号链接攻击）。
   - [`ResilienceController`](../../../src/multiclaw/agent/resilience.py) 已内置对连续重复工具调用与连续重复结果的 SHA-256 指纹检测及 `REFLECT` / `TERMINATE` 动作，是高质量的“陷入死循环”触发信号源。
5. **Skill 渐进式披露机制**：
   - [`SkillManager`](../../../src/multiclaw/skills/manager.py) 与 [`SkillActivator`](../../../src/multiclaw/skills/activation.py) 已具备 `METADATA -> INSTRUCTIONS -> RESOURCES` 三级加载、关键词匹配、路径 pattern 匹配（`match_paths`）和 `$ARGUMENTS` 参数替换能力。
6. **协作隔离与 Digest 绑定审阅范式**：
   - [`CollaborationService`](../../../src/multiclaw/collaboration/service.py)、[`AgentJobExecutor`](../../../src/multiclaw/collaboration/execution.py) 与 [`GitWorkspaceManager`](../../../src/multiclaw/collaboration/workspaces.py) 跑通了“独立后台内部会话（`kind="agent_job"`）+ 隔离副本 + SHA-256 Diff Digest + 用户显式确认才应用”的完整闭环。

### 2.2 代码核查发现的关键现实缺口（演进前置约束）

核查现有代码后，有 5 处关键现实约束**必须在本设计中显式纠正或作为 Phase 0 前置工作解决**：

1. **缺口 1：`SkillDiscovery` 尚未实现工作区严格隔离（`SkillSourcePolicy` 尚不存在）**
   - 现状：[`src/multiclaw/skills/discovery.py`](../../../src/multiclaw/skills/discovery.py) 默认扫描全局 `USER_SKILL_DIRS`（`~/.multiclaw/skills`、`~/.agents/skills`），且 `user_dirs or USER_SKILL_DIRS` 在传入空列表 `[]` 时仍会回退到 `USER_SKILL_DIRS`；`_find_project_skill_dirs()` 会从 `workspace_root` 一路向上遍历到 `Path.home()`，且读取 `SKILL.md` 时未做 `O_NOFOLLOW` 与根目录 containment 校验；[`RuntimeFactory.create()`](../../../src/multiclaw/runtime/factory.py) 创建 `SkillManager` 时也未限制来源目录。
   - 要求：必须在 Phase 0 参考 [`load_project_instructions`](../../../src/multiclaw/agent/instructions.py) 的安全读模型引入显式 `SkillSourcePolicy`：修复空列表回退问题、默认禁用宿主机 home 与祖先目录扫描、用 `os.O_NOFOLLOW` 禁止符号链接逃逸、严格限制只扫描当前租户工作区 `.multiclaw/skills`（与 `.agents/skills`）及管理员显式配置的只读 `extra_dirs`。
2. **缺口 2：`GitWorkspaceManager` 排除了 `.multiclaw/` 且强依赖干净 Git 仓库**
   - 现状：[`GitWorkspaceManager`](../../../src/multiclaw/collaboration/workspaces.py) 定义了 `_USER_PATHSPEC = (".", ":(top,exclude).multiclaw")`，会刻意排除 `.multiclaw/` 下的所有变更；同时 `_project()` 拒绝非 Git 目录和存在未提交改动的工作区。而租户的默认对话工作区（`data/workspaces/{tenant_id}/{workspace_id}`）**未必初始化为 Git 仓库**，且运行过程中本就会产生 `.multiclaw/tool-results/`。
   - 要求：不能把所有候选试跑都简单绑定到现有的 `GitWorkspaceManager`。必须拆分为两种隔离试跑载体：
     - **受限工作区镜像沙箱（Workspace Staging Snapshot，面向 Tier 1 Skill / Tier 2 记忆）**：不要求工作区是 Git 仓库，将工作区以 `O_NOFOLLOW` 安全镜像（排除 `.multiclaw/tool-results/` 与 `.env*`）到租户级隔离临时根目录（与 `.agent-workspaces` 同级并受 [`DeletionWorker`](../../../src/multiclaw/deletion/worker.py) 治理），挂载候选 `.multiclaw/skills/` 变更并计算目标子集 Diff 与 Digest。
     - **Git Worktree 隔离（面向 Git 项目内的脚本/Tier 3 Harness 候选）**：仅当工作区确认为干净 Git 仓库时复用 Worktree，并在演化专用路径规范中只纳入受控可演化目录（如显式允许 `.multiclaw/skills/`），继续排除 `.multiclaw/tool-results/` 与敏感凭证文件。
3. **缺口 3：`MemoryRepository` 默认查询混杂且缺乏证据权重**
   - 现状：[`MemoryRepository._load_rows()`](../../../src/multiclaw/storage/repositories/memory.py) 在 `entry_type=None` 时仅按黑名单排除 `("tool_result", "run_event", "run_journal", "run_usage", "tenant_usage", "run_queue")`，而 [`ContextBuilder._relevant_entries()`](../../../src/multiclaw/agent/context.py) 正是以 `entry_type=None` 调用 `query()`；且 `query()` 仅用词频交集 `_score(content, terms)` 排序。
   - 要求：演进轨迹、未验证提案、负样本试错记录**严禁混入 `memory_entries` 的默认检索范围**。应为 RSI 建立独立持久化表（`evolution_*`），只在候选经 Evidence Gate 晋升并激活后，才通过显式接口进入在线上下文注入链路。
4. **缺口 4：`SkillActivator` 未在注入前强制检查 Token 上限，且 `match_paths` 未在生产主链路接入**
   - 现状：[`SkillMetadata.max_tokens`](../../../src/multiclaw/skills/types.py) 定义存在，但 [`SkillActivator`](../../../src/multiclaw/skills/activation.py) 仅检查 `max_active` 数量；同时 `SkillManager.process_files()` 已实现但尚未接入 `MultiClawAgent` 工具调用后的路径追踪，且“按 Skill 名称作为默认关键词”在自动生成 Skill 后极易误触发。
   - 要求：Tier 1 演进生成的 Skill 必须显式声明精确触发规则并接受 `ContextBuilder` 的单条/总计 L1 Token 预算截断，防止 Skill Bloat 挤占近期对话上下文。
5. **缺口 5：`RuntimePool` 驱逐、后台恢复与 `DeletionWorker` 的联动**
   - 现状：[`WorkflowRecoveryWorker`](../../../src/multiclaw/workflow/recovery.py) 仅恢复普通会话 Run（刻意跳过 `agent_jobs`），[`DeletionWorker`](../../../src/multiclaw/deletion/worker.py) 按固定外键顺序清除数据库并清理 `{tenant_root}/.agent-workspaces`。
   - 要求：后台 RSI 诊断与验证任务必须拥有独立、有界的后台调度器（参照 `CollaborationService` 生命周期），使用受隔离的内部会话类型（`kind="evolution_job"`）避免被普通会话列表或普通恢复 Worker 误接管；且其新增数据库表与隔离试跑目录必须纳入 `DeletionWorker` 与 `RuntimePool.revoke()` 清理链。

---

## 3. RSI 演进范围（Scope）与不可变安全底座（Immutable TCB）

### 3.1 允许演进的三层靶面与边界

| 层级 | 演进对象与代码锚点 | 持久化载体 | 生效与回滚机制 | 风险等级 |
|---|---|---|---|---|
| **Tier 1：Skill 与 Strategy Genes** | 工作区 `.multiclaw/skills/` 声明式 Skill 与结构化 **Strategy Genes**（触发条件、前置检查、操作步骤、反模式禁忌、验证命令），对应 [`skills/`](../../../src/multiclaw/skills) | 候选记录存 `evolution_proposals` / `evolution_artifacts`；批准后原子落盘至工作区 `.multiclaw/skills/<name>/SKILL.md` | 严格绑定 `(tenant_id, workspace_id)`；Replay + 回归门禁通过后按策略自动或人工确认激活；支持版本号一键回退 | 低（不改 Python 代码，不扩工具权限） |
| **Tier 2：经验记忆与上下文策展** | 经外部实证的经验条目（`EvolutionExperience`）与 [`ContextBuilder`](../../../src/multiclaw/agent/context.py) L1/L2 召回排序/淘汰参数 | 独立 `evolution_experiences` 表（与普通对话 `memory_entries` 物理隔离） | 区分“用户偏好”与“事实/流程经验”；后者须关联 `evidence_run_id` 与验证状态；支持动态效用衰减与自动降权/淘汰 | 中低（受作用域键过滤与 Token 预算硬封顶） |
| **Tier 3a：声明式 Harness 策略参数** | [`PlanningPolicy`](../../../src/multiclaw/planner/policy.py) 分类提示/阈值、[`ResilienceController`](../../../src/multiclaw/agent/resilience.py) 重复与反思策略、[`ContextCompactor`](../../../src/multiclaw/agent/compaction.py) 摘要参数、[`CollaborationService`](../../../src/multiclaw/collaboration/service.py) 团队角色分工模板 | `evolution_artifacts`（JSON Schema 严格校验的配置版本，禁止任意代码注入） | 必须在 Held-out 集同时优于 $v_0$ 且不劣于 $v_{k-1}$，经人工审批激活，支持秒级回滚 | 中（仅改受 Schema 约束的策略参数） |
| **Tier 3b：代码级 Harness 补丁（仅离线/PR）** | MultiClaw 自身运行时模块（如 `agent/`、`planner/` 流程编排优化） | 仅以 Patch Diff + 评测报告形式沉淀，或由外置 Benchmark Runner 评估 | **严禁生产运行时自修改并热加载 Python 源码**；必须通过开发者 Code Review + 完整 CI 后随发布合入 | 高（人工合并边界） |

### 3.2 不可变安全底座（Immutable TCB，绝对禁止 RSI 自修改）

参照 `awesome-rsi` 的“Externally Fixed Conditions”原则，以下模块与契约属于 **Immutable TCB**：

- **身份、租户与秘密边界**：[`auth/`](../../../src/multiclaw/auth)、[`tenancy/`](../../../src/multiclaw/tenancy)、[`secrets/`](../../../src/multiclaw/secrets)、[`deletion/`](../../../src/multiclaw/deletion)、[`security/`](../../../src/multiclaw/security)（含 CSRF、JWT 校验、`SecretResolver`、`redact()`）。
- **治理与原生沙箱实现**：[`governance/`](../../../src/multiclaw/governance)（`PermissionChecker`、`ScopedAuditLogger`、`SandboxManager`、Seatbelt/nsjail Profile 生成器、`write_protected_workspace_paths` 与 `read_hidden_workspace_paths`）。
- **存储不变量与工作流底座**：[`storage/`](../../../src/multiclaw/storage) 的作用域约束与 Alembic 迁移链、[`workflow/`](../../../src/multiclaw/workflow) 的租约/fencing/CAS/检查点校验、[`runtime/inference.py`](../../../src/multiclaw/runtime/inference.py) 的 `max_run_tokens` / `max_run_seconds` / `tenant_daily_token_limit` 硬限制。
- **验证器与门禁本身（Verifier / Evidence Gate）**：`evolution/verifier.py`、静态安全规则、Held-out 任务集、黄金回归锚点（Golden Anchors）及人工审批流。Proposer 运行在与 Verifier 物理/权限解耦的只读角色下，无权修改测试断言、通过阈值或覆盖既有回归日志，彻底阻断 **Reward / Evaluator Tampering**。

### 3.3 依赖方向与隔离原则

```text
  [API / UI Review] ──> [evolution/service.py]
                               │
          ┌────────────────────┼────────────────────┐
          v                    v                    v
   [collector / triggers]  [proposer]       [verifier / registry]
          │                    │                    │
          └──────────> [Immutable TCB & Existing Substrate] <──────────┘
           (tenancy / storage / runtime / workflow / governance / security)
```

- **单向依赖**：`evolution/` 复用底座能力；`auth/`、`tenancy/`、`governance/`、`workflow/`、`storage/` 核心表不反向耦合 `evolution/` 的诊断逻辑。
- **在线消费接口极简化**：`MultiClawAgent`、`ContextBuilder`、`PlanningPolicy` 等在线组件只通过只读的 `EvolutionReadFacade`（或启动/Run 开始时解析好的不可变 `ArtifactBundle` 快照）读取当前已激活版本，当 `evolution.enabled = false` 时零行为改变、零额外数据库写开销。

---

## 4. 核心闭环架构与模块蓝图（`src/multiclaw/evolution/`）

### 4.1 两条架构铁律

1. **在线冻结执行，离线异步演进**：用户对话 Run 或 Plan Run 在启动瞬间即锁定一组不可变的 `ArtifactBundle`（包含当前激活的 Skill 版本、经验条目快照与 Harness 策略版本哈希），执行期间绝不热切换；轨迹归因、提案生成与隔离重放验证全部在后台异步 Run 中完成，不阻塞用户交互流。
2. **Evidence Gate 门控晋升**：任何修改提案必须先经过独立静态安全校验 + 外部客观证据对比检验（修复复现 + 回归无退化 + 成本受控），失败则记录负样本至 **Regret Ledger** 并丢弃隔离现场；通过后生成不可变 SHA-256 `content_digest` 再进入发布或人工确认流程。

### 4.2 端到端闭环工作流

```text
+---------------------------------------------------------------------------------+
|                      [0] 不可变安全底座 (Immutable TCB)                          |
|  TenantContext(tenant, workspace) | Auth/Secrets | Sandbox | Independent Verifier|
+---------------------------------------------------------------------------------+
       |                                                                   ^
       v  (1. 在线冻结版本快照执行任务)                                        |
+---------------------------------------------------------------------------------+
|  [1] 在线执行层 (MultiClawAgent / PlanExecution / Collaboration)                 |
|      - Run 启动时锁定不可变 ArtifactBundle (Skills + Genes + Harness 参数版本)    |
|      - 正常执行并记录结构化事件: 工具退出码 / 报错 / Resilience 反射 / 用量 / 纠偏  |
+---------------------------------------------------------------------------------+
       |
       |  (2. 终态触发: 只读 Trace 采集 + 脱敏 + 失败指纹聚合与冷却防抖)
       v
+---------------------------------------------------------------------------------+
|  [2] 轨迹采集与归因层 (Collector & Trigger Engine)                                |
|      - 经 security.redaction.redact() 脱敏剥离 Secret 与宿主机路径                |
|      - 检查 Failure Signature 是否处于冷却期或已命中 Regret Ledger 同构负样本     |
|      - 检查每日演化搜索预算 (evolution.daily_token_budget) 是否充足               |
+---------------------------------------------------------------------------------+
       |  (满足触发条件且预算充足)
       v
+---------------------------------------------------------------------------------+
|  [3] 离线诊断与提案生成 (Proposer, 独立后台演进 Run + 只读上下文)                  |
|      - 严禁跨租户/跨工作区读取，仅读取当前作用域脱敏 Trace 与 Regret 负样本         |
|      - 受 RRSI 编辑预算约束，输出有界 Candidate Patch + Digest:                   |
|        * Tier 1: Skill / Strategy Gene 增改或合并压缩补丁                        |
|        * Tier 2: 结构化经验条目 / 淘汰建议                                        |
|        * Tier 3a: Harness / Planner / Resilience 策略参数候选                    |
+---------------------------------------------------------------------------------+
       |  (绝不直接写入现网生效区!)
       v
+---------------------------------------------------------------------------------+
|  [4] 隔离试跑与验证门禁 (Evidence Gate — 外部独立 Verifier)                        |
|      - 载体: 非 Git 工作区用受限 Staging Snapshot；Git 项目用隔离 Worktree         |
|      - 全程运行在 SandboxManager (禁用网络 / 保护 .git / 隐藏 .env) 内            |
|      - 三重硬检验 (同时对比 v_candidate vs v_{k-1} vs v_0):                      |
|        1) 静态与安全门禁: Frontmatter/Schema/Token上限/无越权工具与路径/无注入特征 |
|        2) 可重复修复检验: 冻结执行器下对原失败 Case 多次 Replay 通过 (或人工降级)   |
|        3) 回归与效率检验: Golden Replay 集无退化 (含子域检查) + Break-even 可接受  |
+---------------------------------------------------------------------------------+
       |                                             |
       | 未通过 (任意项失败 / 退化 / 超预算)            | 全部通过 (锁定不可变 Digest)
       v                                             v
+-----------------------------------+      +--------------------------------------+
|  [5a] 拒绝并写入 Regret Ledger     |      |  [5b] 版本化晋升 / 人工审阅发布        |
|  - 销毁隔离 Staging / Worktree     |      |  - 写入 evolution_artifacts 版本链    |
|  - 记录失败指纹、原因与负样本特征   |      |  - Tier 1(若授权+硬验证): 自动激活或   |
|  - 避免 Proposer 重复提同一坏补丁   |      |    待审阅；Tier 3: 必须人工审阅 Digest |
+-----------------------------------+      |  - 支持一键回滚至任意前驱版本 v_{k-1}  |
                                           +--------------------------------------+
                                                             |
                                                             v
                                           +--------------------------------------+
                                           |  [6] 线上观测与周期留出评测            |
                                           |  - 持续统计新版本命中后成功率与 Token  |
                                           |  - 定期对照 Held-out 集验证 Retained   |
                                           |    Gain；若出现漂移或退化自动触发回滚  |
                                           +--------------------------------------+
```

```mermaid
flowchart TD
    TCB["[0] 不可变安全底座\nTenantContext / Sandbox / Auth / Independent Verifier"] --> Online
    Online["[1] 在线冻结执行\n锁定 ArtifactBundle 快照运行任务"] -->|Run 终态事件| Collect
    Collect["[2] 脱敏采集与触发归因\nredaction + Failure Signature 去重 + 预算检查"] -->|未触发或命中冷却| Skip["跳过并仅归档只读 Trace"]
    Collect -->|触发诊断| Proposer["[3] 离线异步诊断与提案\n独立后台 Run + 受限搜索预算"]
    Proposer --> Gate{"[4] 隔离验证门禁 Evidence Gate\nStaging/Worktree + Native Sandbox\n1. 静态安全 2. 多次 Replay 修复 3. 回归与效率"}
    Gate -->|未通过| Reject["[5a] 拒绝并写入 Regret Ledger\n销毁隔离现场, 防止重复坏提案"]
    Gate -->|通过 + 不可变 Digest| Promote["[5b] 版本化晋升 / Digest 审阅发布\n写入 Artifact 版本链, 支持一键回滚"]
    Promote --> Monitor["[6] 线上观测与 Held-out 评测\n对比 v_new vs v_prev vs v_0"]
    Monitor -.->|发现退化或低效| Rollback["一键回滚至 v_prev 并触发重新诊断"]
    Rollback --> Collect
```

### 4.3 `src/multiclaw/evolution/` 包结构与职责划分

| 子模块 | 核心职责 | 关键约束与复用关系 |
|---|---|---|
| `models.py` | 定义 `EvolutionMode`、`TraceRecord`、`ProposalRecord`、`VerificationReport`、`ArtifactVersion`、`ExperienceGene`、`RegretEntry` 等 Pydantic 模型与状态枚举 | 强制 `extra="forbid"`；Digest 计算复用规范化 JSON + SHA-256 语义（与 [`PlanStepResultDocument`](../../../src/multiclaw/planner/models.py) 一致） |
| `collector.py` | 收集 Run 执行轨迹（用户目标摘要、使用的 Skill/经验版本、工具调用名称/退出状态/重试次数、[`ResilienceController`](../../../src/multiclaw/agent/resilience.py) 触发次数、Plan 修订反馈、Token/耗时与外部验证信号） | **强制脱敏**：入库前通过 [`redact()`](../../../src/multiclaw/security/redaction.py) 清洗工具输出与错误文案，禁止持久化 Secret 或宿主机绝对路径 |
| `triggers.py` | 基于轨迹计算 `failure_signature`，执行触发判定、冷却退避（Cooldown）、Regret Ledger 去重与每日预算检查 | 防止单次偶发失败或高频同类报错引发 Proposer 雪崩 |
| `proposer.py` | 运行离线诊断模型，针对目标 Tier 生成有界的候选补丁（如 `SKILL.md` Diff、Strategy Gene JSON、经验更新建议或策略参数 JSON） | 在独立只读预算作用域内执行；禁止直接写工作区文件或访问其他租户上下文 |
| `sandbox_runner.py` | 构建隔离试跑环境（非 Git 工作区使用安全 Staging Snapshot；Git 工作区使用受控 Worktree），并在 [`SandboxManager`](../../../src/multiclaw/governance/sandbox/manager.py) 下执行候选重放 | 强制 `O_NOFOLLOW`、排除 `.multiclaw/tool-results` 与 `.env*`、禁用网络；结束或失败后保证原子清理隔离目录 |
| `verifier.py` | 执行独立 Evidence Gate：静态安全校验、失败用例 N 次 Replay、Golden Replay Anchor 回归、Break-even 成本计算与对照判定（$v_{\text{new}}$ vs $v_{k-1}$ vs $v_0$） | **Immutable TCB 边界**：独立于 Proposer，拒绝采信模型自我报告的成功状态 |
| `registry.py` | 管理版本化产出物生命周期（Draft -> Verified -> Active -> Superseded / RolledBack / Pruned）、Tier 1 Consolidation 防膨胀合并以及 Tier 2 经验重排/衰减 | 遵循 [`TenantUnitOfWork`](../../../src/multiclaw/storage/uow.py) CAS `version` 控制与原子落盘 |
| `facade.py` | 面向在线运行时的只读消费门面（加载冻结的 Skill/Gene 快照、检索经证据门控的 Tier 2 经验、输出 `ArtifactBundle` 摘要） | 当 `evolution.enabled = false` 时直接返回空/透传基线，零数据库写与运行时延迟 |
| `service.py` | 后台演化调度器与生命周期管理器：控制每租户并发度、心跳/取消传播、接入 `server.py` `lifespan`、`RuntimePool.revoke()` 与 `DeletionWorker` | 后台 Run 使用内部隔离会话（`kind="evolution_job"`），[`WorkflowRecoveryWorker`](../../../src/multiclaw/workflow/recovery.py) 须跳过该类 Run，避免误恢复，且不阻塞前台用户 Chat 容量 |

---

## 5. 关键机制详细设计

### 5.1 触发器、去重与负样本记忆（Trigger Policy & Regret Ledger）

并非每次任务都值得启动离线 RSI 诊断。只有出现以下 **4 类高信噪比归因信号**之一，且满足去重/冷却条件时，才入队诊断任务：

1. **可定位的工具/流程硬失败（Hard Failure & Recovery）**：
   - 执行过程中工具返回非零退出码或错误（`ToolStatus.ERROR` / `ExecutionStatus.FAILED_*`），但后续轮次通过调整参数或替代步骤最终成功恢复（高价值正负对比轨迹，直接参考 *SKILL-KD* / *PinPatch*）。
   - 或任务最终因工具/环境流程错误失败终止，且失败归因属于可修复的操作规程缺陷（非上游 API 欠费/网络断连等瞬态故障）。
2. **韧性控制器介入信号（Resilience Loop Stall）**：
   - [`ResilienceController`](../../../src/multiclaw/agent/resilience.py) 触发 `ResilienceAction.REFLECT` 或 `TERMINATE`（表明 Agent 在某工具调用或参数上陷入无进展重复循环）。
3. **显式人工纠偏与 Plan 修订信号（Human Correction & Plan Feedback）**：
   - 用户在同一 Session 下一轮明确否定了前序操作并给出修正指令；
   - 或 Durable Plan 触发 [`PlanDecisionAction.REVISE`](../../../src/multiclaw/planner/models.py) / `REJECT` 并附带非空 `feedback`（高密度领域规则信号）。
4. **异常开销信号（Cost / Round Anomaly）**：
   - 正常完成任务，但 `model_calls`、`agent.max_tool_rounds` 接近上限或 `total_tokens` 显著高于同类任务历史中位数（对应 *SoL-Pi* 的效率优化机会）。

**防雪崩与 Regret Ledger 约束**：
- **失败指纹聚合（`failure_signature`）**：对报错类别、出错工具名、标准化错误模式（剥离动态 UUID/行号/临时路径）计算 SHA-256 指纹。同一工作区内相同指纹在冷却窗口（默认 24 小时，或连续 K 次均未通过 Gate）内**不重复触发诊断**。
- **Regret Ledger（负样本拒绝账本）**：参考 *GUARD*，每次 Evidence Gate 拒绝的候选补丁均保存其 `proposal_digest`、变更摘要、失败原因分类（如“未修复原失败”、“破坏了回归 Case X”、“Token 超标”）到 `evolution_proposals(status='rejected')`。Proposer 再次针对相似指纹提案时，必须注入近期相关的 Regret 记录，禁止提出同构坏主意。

### 5.2 外部验证器谱系与“无硬验证器降级规则”

借鉴 *Feedback-Free Self-Evolution* 与 *RSI-Drift* 的教训，MultiClaw 对所有候选改动按**验证信号强度**实施分级门控：

| 验证等级 | 外部客观信号来源 | 允许的验证动作 | 最高晋升权限 |
|---|---|---|---|
| **L1：强确定性外部信号（Hard Verifier）** | 工作区内测试命令（`pytest`、`npm test`、`ruff`、`tsc`、用户提供的验证脚本）退出码从非 0 变为 0；结构化 Schema / JSON 校验通过；Plan Step 预期产物校验成功 | 在隔离沙箱内用冻结执行器重放失败任务 + 跑通工作区验证命令 | 可进入 L2 回归校验；通过后满足自动激活（Tier 1 若开启自动晋升）或一键审批 |
| **L2：隔离重放与回归锚点（Replay & Regression）** | 历史上已成功且可重放的“黄金锚点用例（Golden Anchors，工作区自建回归子集）” + 对原失败用例的 N 次独立重放（默认 `N=3`，要求通过率 $\ge 2/3$ 或配置全过，参考 *SkillPlumber*） | 对比 `v_candidate` vs `v_{k-1}` vs `v_0` 的成功率、工具调用步数与 Token 消耗 | 仅当原失败修复且 Golden Anchors **零回归**、Break-even 合规时放行 |
| **L3：静态与安全门禁（Static & Safety Gate）** | 确定性检查器：YAML Frontmatter 合法性、Skill 体积与 `max_tokens` 上限、正则/AST 扫描禁止出现外发数据指令/隐藏 Prompt Injection/修改 `.git` 或 `.env` 诱导、工具白名单未扩大、Schema 校验 | **所有层级无条件强制执行**（即便 L1/L2 跳过也不得绕过 L3） | 任意一条失败直接 `rejected` |
| **L4：无硬验证器的开放式任务（No-Hard-Verifier Guardrail）** | 纯信息查询、总结撰写、主观创作等没有客观测试退出码或明确对错判据的任务 | 仅允许运行 L3 静态安全门禁与一致性对比，**绝不允许模型自评充当通过凭证** | **强制降级**：状态止步于 `verified_pending_approval`（若涉及结构化建议），**严禁全自动激活**，必须由用户显式审阅勾选确认 |

### 5.3 隔离试跑与版本化晋升/回滚状态机

#### 5.3.1 两种隔离试跑载体（适配真实工作区形态）

1. **Workspace Staging Snapshot（面向 Tier 1 Skill 与非 Git 工作区）**：
   - 将当前租户工作区以只读/写时复制的安全方式镜像到 `{tenant_root}/.evolution-workspaces/{proposal_id}/repo`（或临时隔离根目录，严禁位于源工作区内部以防递归扫描）：
   - 仅复制允许的普通文件（通过 `os.O_NOFOLLOW` 跳过所有 symlink、跳过 `.git`、跳过 `.multiclaw/tool-results/`、跳过 `.env` / `.env.*` 等受隐藏模式匹配文件）；
   - 将候选 `.multiclaw/skills/<skill_name>/SKILL.md` 写入镜像目录，并将该镜像目录作为 [`SandboxManager`](../../../src/multiclaw/governance/sandbox/manager.py) 的 `workspace_root` 运行冻结执行器进行 Replay；
   - 计算精确针对 `.multiclaw/skills/` 的统一 Diff Patch 与 `candidate_digest = sha256(canonical_patch)`；
   - 晋升应用时：再次检查目标工作区当前 Skill 文件的 `base_digest` 是否与提案基准一致（CAS 乐观锁，防并发人工编辑覆盖），通过后用临时文件 + `os.replace()` 原子写入 `.multiclaw/skills/`。
2. **Controlled Git Worktree（面向 Git 仓库内 Tier 3/工程级候选）**：
   - 仅当源工作区是干净、非嵌套的真实 Git 仓库根目录时，创建独立分支（如 `multiclaw/evo-{proposal_id}`）与 Worktree 挂载至 `{tenant_root}/.evolution-workspaces/{proposal_id}/repo`；
   - 演化专用 Diff Pathspec 与协作模式的 `_USER_PATHSPEC` 区分：**允许显式纳入 `.multiclaw/skills/`（白名单），但继续严格排除 `.multiclaw/tool-results/`、`.multiclaw/evolution/` 与所有受保护敏感文件**；
   - 审阅合入同样绑定 `base_commit` 与 `expected_digest`，基线移动或工作区脏状态立即显式拒绝。

#### 5.3.2 提案与产物版本状态机

```mermaid
stateDiagram-v2
    [*] --> proposed: 触发归因且预算充足\nProposer 生成有界补丁
    proposed --> validating: 获取演化后台租约\n构建隔离 Staging/Worktree
    validating --> rejected: 静态安全失败 / Replay 未修复 /\n回归退化 / 成本超限 (记入 Regret Ledger)
    validating --> verified_pending_approval: Evidence Gate 全通过\n或无硬验证器需人工确认
    verified_pending_approval --> rejected: 用户拒绝或过期超时
    verified_pending_approval --> active: 自动晋升策略满足 (仅限 L1+L2 Tier1)\n或用户带 Digest 显式确认激活
    active --> superseded: 后续新版本 v_{k+1} 晋升激活
    active --> rolled_back: 线上监控退化 / 用户一键回滚\n恢复至前驱版本 v_{k-1}
    active --> pruned: 长期未命中或命中后失败率上升\n自动淘汰停用
    superseded --> active: 用户显式回滚至该历史版本
```

**Run 期间版本冻结不变量**：
- 任何线上 Chat Run 或 Plan Run 在初始化构建上下文时，通过 `EvolutionReadFacade` 一次性读取当前 `active` 产物清单并计算 `evolution_bundle_digest`，作为 Run 生命周期内的只读视图（可记录在 Trace 元数据中）。
- 即使后台在 Run 运行期间晋升了新版本或执行了回滚，**正在执行中的 Run 仍保持其启动时锁定的版本快照**，避免同一 Run 前后轮次行为断裂。

### 5.4 各层级防退化专有设计

#### Tier 1：Skill 与 Strategy Genes 防膨胀、防误触发与合并整理
- **Strategy Genes 紧凑表示优先**：参考 *From Procedural Skills to Strategy Genes*，避免生成长达数千字流水账式的 `SKILL.md`；优先产出包含“**适用前置条件（Preconditions）→ 关键检查动作（Action Checklist）→ 常见陷阱（Pitfalls）→ 验证信号（Verification Command）**”的紧凑结构（单 Skill 默认 $\le 800$ tokens）。
- **精确触发约束**：自动演进出的 Skill **默认禁止仅凭目录名宽泛子串触发**（当前 [`SkillActivator.match_keywords`](../../../src/multiclaw/skills/activation.py) 会把 `skill.name` 自动加入关键词列表）；必须要求明确 `paths`、多词组合条件或由意图/工具失败前置条件匹配，避免无关对话频繁误激活。
- **Consolidation（合并防膨胀，参考 *SKILL-KD*）**：每个工作区设定演进 Skill 上限（如默认最多 20 个自动生成 Skill）；当同一作用域或同路径模式下的 Skill 出现冗余时，Proposer 优先发起 `UPDATE` / `MERGE` 提案而非持续 `CREATE`，且必须保留原所有被合并 Skill 所覆盖的 Golden Anchor 测试用例，否则 Gate 拒绝合并。
- **生命周期淘汰（Pruning，参考 *Autoresearch Harness* & *RoVeRSI*）**：记录每个演进 Skill 被激活后的任务最终成功/失败计数；若连续 $M$ 次激活后任务失败率显著高于未激活基线，或连续 30 天零命中，自动标记为 `pruned` 并下线。

#### Tier 2：证据门控经验记忆（Evidence-Gated Memory）与上下文策展
- **物理隔离普通对话历史**：经验条目存入独立表 `evolution_experiences`，绝不与 `chat_message` 或未脱敏 `tool_result` 混用默认 `MemoryRepository.query()` 词频查询。
- **抗讨好机制（Anti-Sycophancy）**：明确区分两条通道：
  - `preference`（用户格式/语言/交互偏好）：可由用户显式声明保存，但只影响表达风格，不得覆盖安全或技术事实判断；
  - `verified_lesson`（工具/环境/排错经验）：**必须绑定 `evidence_run_id` 与客观 `verification_status='verified'`**。即便用户口头断言某命令或 API 存在，若未经工具实际执行验证，不得以 `verified_lesson` 写入。
- **ACE 三段式增量策展（Generate → Reflect → Curate）**：参考 *ACE*，每次只对经验库做增量条目级增删改（Add / Reinforce / Demote / Supersede），禁止让 LLM 全文重写整份经验摘要以防止 **Context Collapse（上下文坍塌）**。
- **效用重排与 ContextBuilder 集成**：在 [`ContextBuilder`](../../../src/multiclaw/agent/context.py) 的 L1/L2 预算模型中，为经验证经验划定明确的有界子预算（如 L2 预算中先保留至多 `top_k=3` 条同作用域 `verified_lesson`），按 `relevance * confidence * recency_decay` 综合排序，并把命中的 `experience_ids` 记入 Trace 以便后续做归因回传（Credit Assignment）。

#### Tier 3：Harness 策略演进的正则化与对照约束
- **双基线对照门禁**：参考 *GUARD* 与 *RRSI*，Tier 3a 任何参数变更（如 [`PlanningPolicy`](../../../src/multiclaw/planner/policy.py) 分类提示、[`ResilienceController`](../../../src/multiclaw/agent/resilience.py) 重复阈值、[`ContextCompactor`](../../../src/multiclaw/agent/compaction.py) 压缩保留比例）必须在工作区/部署评测集上同时满足：
  1. 不劣于且力争优于**初始基线 $v_0$**；
  2. 严格不劣于**当前激活的直接前驱 $v_{k-1}$**；
  3. 不引入对特定失败样例的过拟合特判（通过 Critic/Pruner 检查规则通用性与长度惩罚，体现 *RRSI* 退火编辑预算思想）。
- **强制人工确认**：Tier 3a 默认处于 `propose_only` 模式，必须由租户/管理员审阅前后指标对比报告及配置 Diff 后显式点击激活。

### 5.5 搜索成本账本与 Break-even 预算控制

参考 *RSI-Efficiency* 对真实 Token 经济学的研究，MultiClaw 必须将 RSI 自身消耗纳入统一账本，防止“为了省 100 Token 花掉 100 万 Token 搜索”的负收益演进：

1. **三分离用量统计**：扩展或伴随 [`InferenceBudget`](../../../src/multiclaw/runtime/inference.py) 按用途标签（`purpose = "online" | "rsi_diagnose" | "rsi_replay" | "rsi_eval"`）记录模型调用明细，既汇总到租户统一的 `tenant_usage` UTC 日额度中（防止绕过租户总配额），又允许精确核算单次提案的搜索总成本：

   $$C_{\text{search}}(p) = \text{Tokens}_{\text{diagnose}}(p) + \text{Tokens}_{\text{replay}}(p) + \text{Tokens}_{\text{eval}}(p)$$

2. **预期回本周期（Break-even Point）计算**：
   - 在 Evidence Gate 对照评测中测量单任务平均 Token 节省量 $\Delta T = \bar{T}_{\text{prev}} - \bar{T}_{\text{new}}$（或因消除重复失败节省的预期重试成本）；
   - 当质量达标且 $\Delta T > 0$ 时计算预计回本次数：

     $$\text{BreakEvenTasks} = \left\lceil \frac{C_{\text{search}}(p)}{\Delta T} \right\rceil$$

   - 若新方案虽然质量微升但单任务平均 Token 暴涨（超过配置容忍阈值如 `+25%`），或回本次数显著超出工作区周期性复用预期（如 `> max_break_even_tasks`），Evidence Gate 将在报告中标记成本警告并阻止自动晋升（需人工权衡确认）。
3. **硬性配额隔离与容量让渡**：
   - 后台演化消耗受独立配额 `evolution.daily_token_budget` 与 `evolution.max_proposals_per_day` 限制；
   - 演化后台 Run 仅在租户未达 `runtime.max_concurrent_runs_per_tenant` 活跃前台需求时抢占空闲槽位，且一旦同一租户发起前台 Chat / Plan 请求，允许优先调度甚至优雅挂起/取消可中断的诊断任务，绝不让后台演进导致前台用户遭遇 `429` / `503`。

---

## 6. 数据模型、配置、API 与产品集成契约

### 6.1 数据库 Schema 与双后端（SQLite / MySQL）契约

严格遵循 [`src/multiclaw/storage/schema.py`](../../../src/multiclaw/storage/schema.py) 与 [`docs/architecture.md`](../../architecture.md) 规范：
- 所有表以 Alembic forward-only 迁移管理（同时支持 `sqlite+aiosqlite` 与 `mysql+aiomysql` 8.0.36+，`InnoDB` / `utf8mb4`）；
- 所有主键与外键使用 `UUID_CHAR`（`CHAR(36)`），长文本使用 `PAYLOAD_TEXT`，所有时间戳为 **UTC Unix epoch milliseconds `BIGINT`**（由 `DatabaseDialect.db_now_ms()` 生成）；
- 所有业务表强制包含 `(tenant_id, workspace_id)` 并与 `workspaces` 建立复合外键（`ON DELETE RESTRICT`），通过 `version` 列提供 CAS 乐观锁。

核心逻辑表规划如下（可定义于 `src/multiclaw/evolution/schema.py` 并在 `storage/schema.py` 注册，模式与 [`collaboration/schema.py`](../../../src/multiclaw/collaboration/schema.py) 一致）：

| 表名 | 关键字段 | 职责与隔离约束 |
|---|---|---|
| `evolution_traces` | `trace_id`, `tenant_id`, `workspace_id`, `session_id`, `run_id`, `artifact_bundle_digest`, `failure_signature`, `trigger_kind`, `verifier_level`, `outcome_status`, `online_tokens`, `round_count`, `redacted_summary_json`, `created_at` | 只读结构化轨迹归档；外键绑定 `chat_sessions` / `agent_runs`；内容入库前经 `redact()` 脱敏 |
| `evolution_proposals` | `proposal_id`, `tenant_id`, `workspace_id`, `source_trace_id`, `target_tier`, `target_key`, `failure_signature`, `base_artifact_id`, `base_digest`, `candidate_digest`, `patch_payload_json`, `rationale_redacted`, `status`, `search_tokens`, `eval_tokens`, `estimated_cost`, `version`, `created_at`, `updated_at` | 记录候选补丁、状态机（含 `rejected` 作为 Regret Ledger）与搜索成本；CAS `version` 防并发状态覆盖 |
| `evolution_verifications` | `verification_id`, `tenant_id`, `workspace_id`, `proposal_id`, `verifier_level`, `replay_runs`, `replay_passes`, `regression_total`, `regression_passes`, `baseline_tokens_avg`, `candidate_tokens_avg`, `break_even_tasks`, `safety_checks_json`, `passed`, `report_json`, `created_at` | 不可变的 Evidence Gate 验证报告，严格归档对 $v_{\text{new}}$ / $v_{k-1}$ / $v_0$ 的对照结果 |
| `evolution_artifacts` | `artifact_id`, `tenant_id`, `workspace_id`, `tier`, `target_key`, `artifact_version`, `parent_artifact_id`, `source_proposal_id`, `content_payload`, `content_digest`, `status`, `hit_count`, `post_activation_successes`, `post_activation_failures`, `version`, `created_at`, `activated_at`, `retired_at` | 版本化产物库（Skill / Gene / Tier 3a 参数配置）；同作用域 `(tenant_id, workspace_id, tier, target_key)` 同一时刻最多一个 `active` 版本；`parent_artifact_id` 构成完整回滚链 |
| `evolution_experiences` | `experience_id`, `tenant_id`, `workspace_id`, `kind`, `trigger_signature`, `content_redacted`, `evidence_run_id`, `verification_status`, `confidence`, `utility_score`, `hit_count`, `success_count`, `failure_count`, `status`, `version`, `last_validated_at`, `created_at` | Tier 2 证据门控经验库；强制与 `memory_entries` 分离；支持动态效用分衰减与淘汰 |
| `evolution_eval_anchors` | `anchor_id`, `tenant_id`, `workspace_id`, `source_run_id`, `task_digest`, `task_prompt_redacted`, `verifier_command`, `expected_contract_json`, `domain_tag`, `status`, `created_at` | Golden Replay 回归锚点与 Held-out 任务集，只读供 `verifier.py` 调用，Proposer 不可写入或篡改 |

**与账号/会话删除链路联动（`DeletionWorker` & `SessionRepository`）**：
- 在 [`DeletionJobRepository.purge_account()`](../../../src/multiclaw/storage/repositories/deletions.py) 中，按外键逆序先清理 `evolution_verifications -> evolution_artifacts -> evolution_proposals -> evolution_experiences -> evolution_eval_anchors -> evolution_traces`，再清理 `agent_runs` / `chat_sessions` / `workspaces`；
- 在 [`DeletionWorker._purge_job()`](../../../src/multiclaw/deletion/worker.py) 中，同步验证并销毁 `{tenant_root}/.evolution-workspaces`；
- 后台演进若正在运行，[`RuntimePool.revoke()`](../../../src/multiclaw/runtime/pool.py) 必须同步调用 `evolution_service.revoke(tenant_id)` 终止在途演进任务，并纳入 `count_blocking_activity` 阻塞检查，防止删除期间产生并发文件写入竞态。

### 6.2 配置契约（`[evolution]` / `EvolutionSettings`）

在 [`src/multiclaw/config/settings.py`](../../../src/multiclaw/config/settings.py)（含 `Settings._build_toml_kwargs` 显式映射）与 `multiclaw.toml` / `config/multiclaw.toml` 中新增 `[evolution]` 配置段，环境变量前缀遵循 `MULTICLAW_EVOLUTION__*`，默认全关闭；落地时同步更新 [`docs/configuration.md`](../../configuration.md) 与 [`scripts/check_docs.py`](../../../scripts/check_docs.py)：

| TOML key | 环境变量 | 类型 / 默认值 / 约束 | 安全与行为说明 |
|---|---|---|---|
| `evolution.enabled` | `MULTICLAW_EVOLUTION__ENABLED` | bool / `false` | 总开关；`false` 时不注册演化服务与后台循环，在线路径零改动 |
| `evolution.mode` | `MULTICLAW_EVOLUTION__MODE` | `observe_only` / `propose_only` / `auto_tier1`（默认 `observe_only`） | `observe_only` 仅归档脱敏 Trace；`propose_only` 生成提案并验证但不自动生效；`auto_tier1` 允许 L1+L2 硬验证通过的 Tier 1 Skill 自动激活 |
| `evolution.allowed_tiers` | `MULTICLAW_EVOLUTION__ALLOWED_TIERS` | list / `["tier1"]` | 控制允许触发提案的最高层级（`tier1`、`tier2`、`tier3a`） |
| `evolution.proposer_model` | `MULTICLAW_EVOLUTION__PROPOSER_MODEL` | string / `""`（空值使用默认模型） | 诊断与生成候选补丁的模型路由名，必须已配置且遵循租户 Secret/BYOK 解析规则 |
| `evolution.daily_token_budget` | `MULTICLAW_EVOLUTION__DAILY_TOKEN_BUDGET` | int / `100000` / `>= 0` | 单租户每日用于 RSI 搜索与验证的独立 Token 限额（仍受 `runtime.tenant_daily_token_limit` 总上限约束） |
| `evolution.max_proposals_per_day` | `MULTICLAW_EVOLUTION__MAX_PROPOSALS_PER_DAY` | int / `10` / `1..100` | 单工作区每日最大诊断提案次数 |
| `evolution.cooldown_minutes` | `MULTICLAW_EVOLUTION__COOLDOWN_MINUTES` | int / `1440` / `>= 5` | 同构失败指纹的冷却时间窗口 |
| `evolution.replay_repeats` | `MULTICLAW_EVOLUTION__REPLAY_REPEATS` | int / `3` / `1..5` | 冻结执行器针对失败 Case 的独立重放次数 |
| `evolution.max_regression_anchors` | `MULTICLAW_EVOLUTION__MAX_REGRESSION_ANCHORS` | int / `20` / `1..100` | 每次 Gate 检查最多运行的 Golden Replay Anchor 数量 |
| `evolution.max_auto_skills_per_workspace` | `MULTICLAW_EVOLUTION__MAX_AUTO_SKILLS_PER_WORKSPACE` | int / `20` / `1..100` | 防止 Skill 无限膨胀，超限触发 Consolidation 或 Pruning |
| `evolution.max_break_even_tasks` | `MULTICLAW_EVOLUTION__MAX_BREAK_EVEN_TASKS` | int / `500` / `>= 1` | 超过该回本阈值的方案禁止自动激活并标记效率警告 |

### 6.3 HTTP API、SSE 与前端审阅集成

沿用 MultiClaw 现有认证与交互契约（Cookie 认证 + `TenantContext` + 变更请求双提交 CSRF + 跨租户 `404` 隐藏 + 脱敏返回）：

| 路由 | 语义与安全约束 |
|---|---|
| `GET /api/evolution/overview` | 返回当前配置状态（`enabled`、`mode`）、工作区演进预算余量、活跃 Skill/经验版本与待审提案数 |
| `GET /api/evolution/proposals?status=...` | 列出当前 `(tenant_id, workspace_id)` 下的提案、Evidence Gate 摘要及搜索成本 |
| `GET /api/evolution/proposals/{proposal_id}` | 返回候选 Diff、Regret 关联信息、Replay 与 Golden Anchor 逐项对照报告及 `candidate_digest` / `version` |
| `POST /api/evolution/proposals/{proposal_id}/approve` | Body 需携带 `expected_version` 与 `expected_digest`（CAS + 不可变快照防掉包，复用 `CollaborationPanel` / `PlanDecisionControls` 模式），确认后原子激活 |
| `POST /api/evolution/proposals/{proposal_id}/reject` | Body 携带 `expected_version` 与可选反馈，标为拒绝并写入 Regret Ledger |
| `GET /api/evolution/artifacts` | 列出版本化产出物清单及线上命中/成功率统计 |
| `POST /api/evolution/artifacts/{artifact_id}/rollback` | Body 携带 `expected_version` 与 `target_artifact_id`，一键回滚到前驱或任意历史兼容版本 |
| `GET /api/evolution/experiences` / `DELETE .../experiences/{id}` | 审阅或手动淘汰当前工作区的 Tier 2 经验条目 |

**前端集成建议**：在现有 Studio 侧栏/工作区设置或任务协作区域新增受 `overview.enabled` 开关控制的 **Evolution Review** 面板，延续 [`CollaborationPanel`](../../../frontend/src/components/chat/CollaborationPanel.tsx) 的交互范式：展示候选 Diff、验证证据指标（原失败通过率、回归集通过率、Token 对比与预计回本次数），强制用户勾选确认后提交带 `digest` 的激活请求，并提供历史版本一键回滚按钮。

### 6.4 可观测性与隐私合规约束

严格遵循 [`src/multiclaw/observability.py`](../../../src/multiclaw/observability.py) 契约：
- 新增计数指标（如 `multiclaw_evolution_proposals_total`、`multiclaw_evolution_gate_total`、`multiclaw_evolution_rollbacks_total`）**仅允许使用 `OperationalMetrics._ALLOWED_LABELS`**（`backend`、`operation`、`status`、`error_class` 等），严禁将 `tenant_id`、`workspace_id`、`session_id`、`run_id` 或路径写入 metric labels；
- 所有结构化事件均经过 [`redact_trace_attributes()`](../../../src/multiclaw/security/redaction.py) 清洗；
- 面向用户的后台通知可经由 [`EventRouter`](../../../src/multiclaw/events/router.py) 在精确四元组作用域下投递瞬时提示（如 `data-evolution-proposal`），绝不允许跨租户广播。

---

## 7. 评测方法论与 Meta-RSI 边界

依据 [证据对比参考](../references/awesome-rsi/evidence-comparison.md)，MultiClaw 将自我改进证据严格区分为三层，避免将“偶发修通”误判为“持久化进化”：

### 7.1 三级证据验收口径

1. **Task Gain（仅限当前轮修复，不构成 RSI 晋升依据）**：
   - 如 `ResilienceController` 触发单轮反思后重试成功、或 Plan Revise 后完成了当前任务；此类收益不自动写入持久化策略，仅作为 Trace 输入。
2. **Retained Gain（MultiClaw Phase 1–3 核心晋升标准）**：
   - 必须**冻结候选版本**（禁止测试期间继续学习或更新参数），在以下两组对照中验证：
     - **Repeatability（可重复性）**：在同一失败任务上使用新鲜执行上下文独立运行 $N=3$ 次，证明修复稳定可重复（而非随机撞对）。
     - **Transfer & Non-Regression（泛化与防退化）**：在独立的 Held-out 集和 Golden Replay Anchors 上，同时对比 $v_{\text{new}}$ vs **直接前驱 $v_{k-1}$** 与 **初始基线 $v_0$**，并分任务子域报告，防止“均值上升但特定域退化”。
3. **Improver Gain（Phase 4 Meta-RSI 专用评测标准）**：
   - 当未来探索让 Proposer（诊断提示、检索策略或归因规则）本身也可演进时，必须在**外置离线评测台**上严格对照：固定同一初始 Task Harness 起点、同一任务流与**严格相等的搜索+验证 Token 预算**，对比“旧版冻结 Improver”与“新版 Improver”各自产出的最终 Task Harness 在独立 Held-out 集上的表现（参考 *Hyperagents* 与 *Search-RSI* 的组件迁移消融法）；
   - 同时保留多谱系档案（Archive / Lineage，参考 *Darwin Gödel Machine*）而非只保留单一最新分支，避免走入局部死胡同。

---

## 8. 分阶段演进路线图与验收测试矩阵

### 8.1 分阶段实施规划

#### Phase 0：安全前置与底座对齐（阻塞前置，不引入 RSI 循环）
- **核心交付**：
  1. 在 [`skills/discovery.py`](../../../src/multiclaw/skills/discovery.py) 与 [`RuntimeFactory`](../../../src/multiclaw/runtime/factory.py) 落地显式 `SkillSourcePolicy`：修复 `user_dirs=[]` 的 falsy 回退漏洞、默认禁用隐式 home/祖先目录遍历扫描、采用 `os.O_NOFOLLOW` 防符号链接逃逸，对齐 [`load_project_instructions`](../../../src/multiclaw/agent/instructions.py)。
  2. 在 [`SkillActivator`](../../../src/multiclaw/skills/activation.py) / [`ContextBuilder`](../../../src/multiclaw/agent/context.py) 中强制执行 `SkillMetadata.max_tokens` 与 L1 预算截断，清理对仅凭 `skill.name` 宽泛子串触发的风险。
  3. 扩展 [`InferenceBudget`](../../../src/multiclaw/runtime/inference.py) 支持按调用 `purpose` 细粒度记账（为后续搜索成本与 Break-even 计算提供事实源）。
- **退出门禁**：所有现有后端测试与前端 lint/build 通过；新增测试证明跨租户 Skill 目录、上级祖先目录和符号链接 Skill 均被拒绝加载。

#### Phase 1：只读观测与脱敏 Trace 基底（`mode = "observe_only"`）
- **核心交付**：
  1. 新增 `src/multiclaw/evolution/` 包骨架（`models.py`、`collector.py`、`triggers.py`、`schema.py`）及 `EvolutionSettings`（默认 `enabled = false`）。
  2. 新增 Alembic forward-only 迁移创建 `evolution_*` 核心表，完成 SQLite + MySQL 双后端 schema 校验及 [`DeletionWorker`](../../../src/multiclaw/deletion/worker.py) / `DeletionJobRepository.purge_account()` 级联清除接入。
  3. 在线上 Run 终态及 `ResilienceController` / `PlanDecision` 节点实现**异步非阻塞**、强制 `redact()` 脱敏的轨迹归档与 `failure_signature` 统计。
- **退出门禁**：`enabled = false` 时行为与基线 100% 等价；`enabled = true, mode = "observe_only"` 时验证 Trace 严格按 `(tenant_id, workspace_id)` 隔离、Secret/宿主机路径 100% 脱敏、账号物理清除零残留、双后端 Alembic 与合约测试全绿。

#### Phase 2：Tier 1 — 工作区 Skill 与 Strategy Genes 闭环 MVP（`mode = "propose_only"` -> 可选 `auto_tier1`）
- **核心交付**：
  1. 实现 `proposer.py`（后台诊断与有界 Strategy Gene / Skill Diff 生成）、`sandbox_runner.py`（兼容非 Git 工作区的安全 Staging Snapshot 与 Git Worktree 隔离试跑）、`verifier.py`（L1/L2/L3 Evidence Gate + 无硬验证器自动降级 + Regret Ledger）与 `registry.py`（版本激活与一键回滚）。
  2. 上线 `/api/evolution/*` 审阅与回滚 API 及前端 Evolution Review 面板（支持 Digest 审阅、Evidence 报告展示与一键回滚）。
  3. 实现 Tier 1 Consolidation 合并防膨胀与低效/坏 Skill 自动 Pruning。
- **退出门禁**：覆盖完整端到端闭环测试（失败轨迹触发 -> 离线诊断 -> 隔离沙箱 Replay 修复验证 -> 破坏回归用例时被 Gate 拦截写入 Regret -> 通过后生成不可变 Digest -> 用户确认落盘并可在下一轮激活 -> 回滚恢复原版本）；验证 Proposer 试图修改 TCB 或测试脚本时被绝对阻断。

#### Phase 3：Tier 2 — 证据门控经验记忆与上下文策展
- **核心交付**：
  1. 基于 `evolution_experiences` 与 `EvolutionReadFacade` 建立与普通对话隔离的经验存储与检索链路；实现基于 `evidence_run_id`、效用分与作用域的动态重排，并接入 `ContextBuilder` L2 专用有界槽位。
  2. 实现 ACE 增量策展循环（Add / Reinforce / Demote / Supersede）与偏好/实证经验分离规则，防止 Sycophancy 放大与 Context Collapse。
- **退出门禁**：验证未验证的用户误导断言不会进入高置信 `verified_lesson`；连续失败经验会被自动降权淘汰；跨租户/跨工作区经验检索零泄露（参照 *EvoPrivacy* 对照测试）。

#### Phase 4：Tier 3 策略参数演进与外置 Held-out / Meta-RSI 评测台
- **核心交付**：
  1. 开放对 `PlanningPolicy` 路由参数、`ResilienceController` 策略与 `CollaborationService` 团队模板的声明式版本化演进（`tier3a`，强制双基线对照 + RRSI 退火编辑预算 + 人工审批）。
  2. 在仓库外置独立的 `Benchmark Runner` 脚本/评测套件（不进入运行镜像依赖），用于执行跨领域 Held-out 评估（Retained Gain）及对照预算实验（评估可选的 Meta-RSI Improver Gain）。
- **退出门禁**：在 Held-out 基准集上同时满足相对 $v_0$ 与 $v_{k-1}$ 质量不降、子域无显著退化且满足 Break-even 成本约束后，方允许人工晋升默认配置。

### 8.2 安全与工程验收测试矩阵

所有实现阶段均须满足 MultiClaw 双后端与安全门禁规范：

| 验证维度 | 核心测试场景与必须断言的不变量 |
|---|---|
| **多租户与 EvoPrivacy 隔离** | 租户 A 学到的 Skill、Experience、Trace、Proposal 对租户 B 不可见（API 返回 `404`）；ContextBuilder 召回与 SkillDiscovery 严格不出工作区 |
| **Immutable TCB 防越权** | Proposer/Candidate 试图生成修改 `auth/`、`tenancy/`、`governance/`、`.git`、`.env` 或评测脚本的补丁时，Static Gate 与沙箱双层拦截 |
| **无硬验证器与抗假完成** | 纯主观无客观测试的任务即便模型声称修复成功，也不得进入自动晋升状态；必须停留在人工审阅队列 |
| **Regret Ledger 与防雪崩** | 被拒补丁记入负样本；相同 `failure_signature` 在冷却期不重复派发；超出 `evolution.daily_token_budget` 时优雅熔断，不影响前台对话 |
| **隔离试跑与 CAS 防覆盖** | 非 Git 工作区 Staging Snapshot 忽略 symlink 与 `.env*`；激活晋升时若人工已修改目标 Skill 导致 `base_digest` 变化，必须冲突拒绝（`409`） |
| **恢复与账号清除** | 演进后台 Run 在服务重启时正确恢复或安全终止；账号删除后 `DeletionWorker` 彻底清除所有 `evolution_*` 表与 `.evolution-workspaces` 目录 |
| **双后端与工程门禁** | SQLite（file-backed）+ MySQL 8.0.36 Alembic 迁移与合约测试通过；前端 `npm run lint` 与 `npm run build` 通过；`scripts/check_docs.py` 文档检查通过 |

## 附录：实现状态与已知限制

- Phase 0–4 与 P0/P1 闭环增强已实现；默认关闭，`allowed_tiers` 默认仅 `tier1`。
- 已在服务启动时自动注入沙箱驱动的 `SandboxReplayRunner` 与 `SandboxBenchmarkRunner`（`evolution/runners.py`），在无网络 `staging_snapshot` 中执行受校验的黄金回归锚点命令；若无 `source_run_id` 对应的失败命令锚点，失败回放维持 `hard=False`（最高 L1 人工批准），但仍运行既有回归锚点以拦截退化。
- 审批激活与回滚（含后验连续失败自动退役）通过 `RuntimePool.invalidate_tenant` 刷新租户运行时：空闲立即淘汰，运行中则标记陈旧并在空闲后的下次 `acquire` 重建生效。
- 在线 Agent 循环已接入 `SkillManager.process_files` 路径触发、`artifact_bundle_digest` 与产物/信号持久化归因（`evolution_run_links`）、失败工具序列与真实 `online_tokens`/`round_count` 采样，以及异常成本与韧性干预归档。
- Proposer 已具备脱敏工具失败详情、现有 Skill 摘要、Regret 原因、合并提示与 `unified_diff` 输出，并通过 `record_tenant_usage` 将 `rsi_diagnose` / `rsi_reflect` 消耗计入 `tenant_usage`；服务启动与周期维护自动回收超时提案、过期 Tier 2 经验与残留 `.evolution-workspaces`。
- Tier 2 支持中英文双字符检索分词、持久化跨进程经验归因与基于 `reflect_generate` 的有界 LLM 增量策展（仍受 `evidence_run_id` 完成态约束）。
- Tier 3a 开放了 `agent` / `memory` / `planning` 六项整数白名单参数及前端控制台；由于 `SandboxBenchmarkRunner` 执行的是确定性锚点命令而非完整多轮 LLM 模拟，参数自身对命令基准分数呈中性（需外置 Agent 基准套件方可区分参数收益，故 Tier 3a 仍保持双基线门禁且永不自动批准）。
- 前端审阅 UI 已覆盖 diff 展示、Tier 3a 参数提案与审查、Tier 2 经验管理与黄金锚点管理，`npm run lint`、`npm run build` 及静态资源打包已验证通过。
