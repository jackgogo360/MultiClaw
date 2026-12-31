# MultiClaw Harness-level RSI 架构与演进设计

日期：2026-12-31
状态：架构探讨与路线图草案（未实施代码变更）
基线：`origin/master`（`d7d4f1b`）
参考资料：[awesome-rsi 参考资料索引](../references/awesome-rsi/README.md) · [证据对比参考](../references/awesome-rsi/evidence-comparison.md)

---

## 1. 背景与核心决策

### 1.1 为什么在 MultiClaw 中引入 RSI

MultiClaw 当前是一个面向单机（standalone）部署的多租户 AI Agent 运行时，已具备租户隔离、持久化工作流（租约/fencing/CAS/检查点）、Durable Plan、原生沙箱（macOS Seatbelt / Linux nsjail）、MCP 集成以及 Git Worktree 隔离的 Subagent/Team 协作体系。

但目前运行时中的 **Skill（`skills/`）、记忆（`memory/`）、上下文组装（`agent/context.py`）和规划/恢复策略（`planner/policy.py`、`agent/resilience.py`）仍是静态或手工配置驱动**。系统执行大量任务后，成功路径与失败教训无法经过验证并安全地沉淀为后续任务的持久能力。

结合 `lobehub/awesome-rsi` 的分类体系，MultiClaw 不负责底层模型参数训练，最契合的路径是 **Harness-level 持久化自改进（Persistent Self-Improvement）**：在**不修改模型权重、不突破租户与安全边界**的前提下，围绕冻结的基础模型，对运行时外围的 Skill、经验记忆和 Harness 策略建立“**轨迹采集 → 诊断提案 → 隔离验证门禁 → 版本化晋升与回滚**”闭环。

### 1.2 为什么直接在当前仓库演进（而非另建 `MultiClaw-RSI` 仓库）

| 维度 | 直接在当前仓库演进（推荐） | 另建独立仓库 `MultiClaw-RSI` |
|---|---|---|
| **底座复用** | 直接复用 `TenantContext`、`TenantUnitOfWork`、`WorkflowCoordinator`、原生沙箱、Alembic 迁移与 `collaboration/` 的 Git Worktree + Digest 审阅机制 | 需跨仓库通过 API 封装或重复实现 Tool/Sandbox/Workflow 基础设施 |
| **安全一致性** | 租户隔离、审批、CSRF、Secret 脱敏与回归测试天然在同一套门禁下验证 | 容易出现两套权限与持久化模型漂移 |
| **产物交付** | 演进提案、Diff 审阅与回滚可直接接入现有 Session / Task / Collaboration 面板 | 需要额外搭建状态同步与 UI |
| **风险控制方式** | 采用与 `collaboration/` 相同的**默认关闭开关 + 独立包边界**（如 `evolution/`），外置评测集/Benchmark 脚本不进生产依赖 | 仅在未来做“Agent 自动修改 MultiClaw 自身源码的离线科研 Benchmark”时，才适合外置独立评测 Runner |

结论：**产品级 Harness RSI 能力直接在 MultiClaw 当前仓库内作为可开关模块演进**；若后续需要独立科研评测台，将 Benchmark Runner 外置以保持与被测运行时的物理隔离即可。

---

## 2. MultiClaw 现有可复用底座（RSI Substrate）

基于 `origin/master`（`d7d4f1b`），MultiClaw 已具备 `awesome-rsi` 所强调的多项安全演进前提：

1. **严格的租户与工作区作用域**
   - [tenancy/context.py](../../../src/multiclaw/tenancy/context.py) 与 [tenancy/workspace.py](../../../src/multiclaw/tenancy/workspace.py) 保证数据、文件与事件流严格收窄在 `(tenant_id, workspace_id, session_id, run_id)` 内。
   - 这直接满足 *EvoPrivacy (Learned Behavior as Ambient Authority)* 提出的“学习产物必须绑定来源授权上下文，严禁跨上下文泄露”要求。
2. **Worktree 隔离写 + Digest 审阅交付**
   - `collaboration/`（`workspaces.py` / `service.py`）已实现：Writer 在隔离 Git Worktree 中修改代码，主工作区保持不变，完成后基于不可变 Digest 审阅 Diff 再决定是否合入。
   - 这与 *OpenAmer*、*ASSAY*、*PinPatch* 所需的“隔离候选试跑 + 验证通过才落盘”机制高度同构。
3. **可恢复后台 Run 与用量/预算控制**
   - [workflow/coordinator.py](../../../src/multiclaw/workflow/coordinator.py) 与 `runtime/background.py` / `runtime/inference.py` 提供了后台异步 Run、检查点与 Token 预算控制，可用于承载异步诊断、回放校验和计算 RSI 搜索成本（Break-even）。
4. **原生沙箱与工具治理**
   - Seatbelt / nsjail 与 `governance/` 审批边界保证候选补丁试跑时的执行隔离。
5. **Skill 与上下文分层接口**
   - [skills/manager.py](../../../src/multiclaw/skills/manager.py) 提供渐进式披露（Metadata / Instructions / Resources）；[agent/context.py](../../../src/multiclaw/agent/context.py) 划分了 L0/L1/L2 上下文预算层级。

---

## 3. RSI 演进范围（Scope）与红线（Immutable TCB）

### 3.1 允许演进的三层靶面（由近到远）

1. **Tier 1 — Skill 与策略基因演进（首选切入点，风险最低）**
   - **目标**：工作区级 `.multiclaw/skills/` 及 [skills/](../../../src/multiclaw/skills) 加载的声明式 Skill / Checklist / 修复规则。
   - **作用域**：严格绑定 `(tenant_id, workspace_id)`（或明确只读共享的平台 Skill 需经管理员离线审核），禁止跨租户自动传播。
   - **机制**：从失败恢复、多轮纠偏或高成本成功轨迹中提炼增量修复补丁或新 Skill（参考 *SKILL-KD*、*PinPatch*、*OpenClaw Skill Workshop*）。
2. **Tier 2 — 经验记忆与上下文策略演进**
   - **目标**：[memory/protocol.py](../../../src/multiclaw/memory/protocol.py) 管理的持久化经验条目，以及 [agent/context.py](../../../src/multiclaw/agent/context.py) 中的 L1/L2 召回与裁剪参数。
   - **机制**：区分“原始对话历史”与“经过外部验证的经验条目”，记录来源 Run、验证证据、命中次数与后续任务成败，支持动态重排与淘汰（参考 *ACE*、*Lucky Runs or Real Lessons?*），避免盲目记忆导致的 Persistent Sycophancy 放大。
3. **Tier 3 — 规划、工具调度与协作 Harness 策略（受严格门禁保护）**
   - **目标**：[planner/policy.py](../../../src/multiclaw/planner/policy.py) 的路由提示与分类阈值、[agent/resilience.py](../../../src/multiclaw/agent/resilience.py) 的恢复启发式、`agent/compaction.py` 压缩策略、以及 `collaboration/` 的团队分工模板。
   - **机制**：在独立测试集与对照基线下进行版本化参数/Prompt/模板演进（参考 *RRSI*、*SoL-Pi*、*Agentic Harness Engineering*），且仅在人工或严格发布门禁批准后生效。

### 3.2 不可变安全底座（Immutable TCB，绝对禁止 RSI 自修改）

参照 `awesome-rsi` 的“Externally Fixed Conditions”与安全原则，以下模块与能力**严禁任何自修改循环写入或放宽**：

- **身份、租户与秘密边界**：`auth/`、`tenancy/`、`secrets/`、`deletion/`。
- **治理与沙箱实现**：`governance/`、沙箱后端配置与策略执行器。
- **账本与持久化不变量**：`storage/` 核心 Schema、Token 用量与配额限制、`workflow/` 租约与 fencing 逻辑。
- **验证器与门禁本身（Verifier / Evidence Gate）**：测试集、断言脚本、安全检查与人工审批流程必须与 Proposer 解耦，防止 Reward/Evaluator Tampering。

---

## 4. 核心工作流与流程图

RSI 循环必须遵守两条铁律：
1. **在线冻结执行，离线/异步演进**：用户请求执行时使用当前已发布、版本冻结的 Skill/Memory/Harness；诊断、提案与验证全部在后台异步 Run 中完成。
2. **Evidence Gate 门控晋升**：禁止无反馈自重写（Feedback-Free Self-Evolution）；不能仅凭模型自我评价通过，必须通过独立可验证信号与历史回归检查。

```text
+-----------------------------------------------------------------------------+
|                        [0] 不可变安全底座 (Immutable TCB)                    |
|   TenantContext(tenant, workspace) | Auth/Secrets | Sandbox | 独立验证器     |
+-----------------------------------------------------------------------------+
       |                                                               ^
       v  (1. 在受控沙箱与租户作用域内正常执行任务)                          |
+-----------------------------------------------------------------------------+
|  [1] 在线执行层 (Runtime / Planner / Agent / Collaboration)                  |
|      - 加载当前版本冻结的: Skills + Memory + Prompt/Harness 配置               |
|      - 执行任务并记录结构化 Trace: 工具退出码 / 报错 / 耗时 / Token / 人工纠偏 |
+-----------------------------------------------------------------------------+
       |
       |  (2. 触发归因: 重复失败 / 人工修正 / 高 Token 浪费 / 任务结束复盘)
       v
+-----------------------------------------------------------------------------+
|  [2] 离线/异步诊断与提案生成 (Proposer, 在独立后台 Run 中执行)                  |
|      - 读取脱敏 Trace 与历史失败库 (严禁跨租户/跨工作区读取)                     |
|      - 产出有界修改提案 (Candidate Patch):                                    |
|        * 类型 A: Skill 增改补丁 (.multiclaw/skills/...)                       |
|        * 类型 B: 经验记忆条目 / 淘汰规则 (绑定来源 TenantContext)               |
|        * 类型 C: Harness / Planner 策略参数或路由规则                          |
+-----------------------------------------------------------------------------+
       |
       |  (3. 隔离验证: 决不直接覆盖现网配置!)
       v
+-----------------------------------------------------------------------------+
|  [3] 隔离验证门禁 (Evidence Gate — 参考 ASSAY / PinPatch / Worktree)         |
|      - 在隔离 Git Worktree + Native Sandbox 中挂载 Candidate Patch           |
|      - 运行三项硬检验 (由外部固定 Verifier 执行，Proposer 无权修改测试):          |
|        1) 失败复现校验: 原先失败的 Case 是否通过？                              |
|        2) 回归测试校验: 历史已通过任务集 (Replay Set) 是否退化？                 |
|        3) 成本/安全校验: Token 是否暴涨？策略边界/脱敏校验是否通过？             |
+-----------------------------------------------------------------------------+
       |                                         |
       | 未通过 (任意一项失败/退化)                  | 全部通过 (形成不可变 Digest 快照)
       v                                         v
+-------------------------------+      +--------------------------------------+
|  [4a] 拒绝并记录负样本经验       |      |  [4b] 晋升 / 审批发布                 |
|  - 丢弃 Worktree 变更          |      |  - Skill/Memory: 写入版本化库并激活   |
|  - 写入"失败尝试记录"，防止     |      |  - 代码/Harness 改动: 经人工 Diff 审阅 |
|    Proposer 重复提同一坏主意    |      |    后合并 (带一键回滚版本号)            |
+-------------------------------+      +--------------------------------------+
                                                 |
                                                 v
                                       +--------------------------------------+
                                       |  [5] 持续留出评测 (可选 Meta-RSI 监控) |
                                       |  - 定期在独立 Held-out 任务集对比:     |
                                       |    v_new vs v_old vs 初始基线         |
                                       |  - 检测遗忘/漂移; 确认是真 Retained   |
                                       |    gain 还是只过了当前训练集           |
                                       +--------------------------------------+
```

```mermaid
flowchart TD
    TCB["[0] 不可变安全底座 (TenantContext / Sandbox / Auth / Verifier)"] --> Online
    Online["[1] 在线冻结执行 (加载固定版本 Skills / Memory / Harness)"] -->|触发条件: 失败恢复 / 人工纠偏 / 高开销| Proposer
    Proposer["[2] 异步诊断与提案生成 (后台独立 Run, 作用域脱敏 Trace)"] --> Gate
    Gate{"[3] 隔离验证门禁 Evidence Gate\nWorktree + Sandbox\n1. 失败修复 2. 回归集无退化 3. 成本与边界合规"}
    Gate -->|未通过| Reject["[4a] 拒绝并记录负样本尝试\n丢弃 Worktree"]
    Gate -->|通过 + Digest 快照| Promote["[4b] 版本化晋升 / 人工审阅发布\n支持一键回滚"]
    Promote --> Eval["[5] 留出集定期评测\n对比 v_new vs v_old vs 基线 (Retained Gain)"]
    Eval -.->|发现遗忘或漂移| Rollback["回滚版本并触发重新诊断"]
    Rollback --> Proposer
```

---

## 5. 分阶段演进路线图（与现有仓库集成）

建议在保持当前单机架构与 P0 基础能力稳步落地的前提下，按以下阶段渐进接入：

### Phase 0：基线与安全前置条件
- 对齐 `origin/master` 提供的 `collaboration/` Worktree 隔离、后台持久化 Run 与推理预算控制。
- 落实 P0 中的 `SkillSourcePolicy`（禁用隐式 home/祖先目录 Skill 扫描）与单次模型调用级用量计账，确保演进范围可隔离、演进成本可度量。

### Phase 1：Trace 与证据基底（Substrate）
- 在 `src/multiclaw/evolution/`（默认 `enabled = false`）中建立**只读观测与轨迹归档契约**：
  - 结构化记录每次 Run 的工具调用序列、失败码、用户显式修正、Token 消耗及最终外部验证状态（如测试/命令退出码）。
  - 所有 Trace 与候选产物强制携带 `(tenant_id, workspace_id)` 作用域标识。

### Phase 2：Tier 1 — 作用域 Skill 闭环演进（MVP）
- 当工作区内出现可定位的工具/流程失败并最终被修复时，异步生成候选 Skill 补丁（类似 *OpenClaw Skill Workshop* + *PinPatch*）。
- 复用隔离 Worktree + 原生沙箱执行 **Replay 验证**：原失败场景通过且现有工作区验证用例不回归，生成带 Digest 的候选记录，经用户审阅或工作区策略批准后写入 `.multiclaw/skills/`（带版本号与回滚能力）。

### Phase 3：Tier 2 — 证据门控经验记忆与上下文调优
- 扩展 `MemoryProtocol` 支持经验型条目（`evidence_run_id`、`verification_status`、`scope_key`、`utility_score`、`last_validated_at`）。
- 检索与注入 `ContextBuilder` 时优先采信经外部结果验证、同作用域的条目，对连续导致失败或过时的条目自动降权/淘汰（防止上下文膨胀与 Sycophancy）。

### Phase 4：Tier 3 — Harness 策略演进与 Held-out 评测
- 在固定 Held-out 任务集上，对照测试 `planner/policy.py` 路由规则、上下文压缩阈值与团队分工模板的候选版本，要求同时满足**质量不降、Token 账本可控、跨任务泛化**（验证 Retained gain 与 Break-even）后才晋升默认配置。
