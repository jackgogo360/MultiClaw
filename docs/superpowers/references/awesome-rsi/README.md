# awesome-rsi 参考资料索引（MultiClaw 视角）

- **上游仓库**：<https://github.com/lobehub/awesome-rsi>
- **上游许可证**：`CC0-1.0`（Creative Commons Zero v1.0 Universal）
- **本地快照 Commit**：`18c117dfe5bc8a2d0c7b0c1ce4af90a097c02546`（2026-12-30）
- **本地快照文件**：
  - [upstream-readme.md](upstream-readme.md)：`awesome-rsi` 上游完整 `README.md` 原文快照
  - [evidence-comparison.md](evidence-comparison.md)：`awesome-rsi` 上游 `docs/evidence-comparison.md`（关于重复性、迁移性、回归与安全、经济性、轮次加速度的实证对比）
- **关联设计**：[MultiClaw Harness-level RSI 架构与演进设计](../../specs/2026-12-31-rsi-harness-architecture-design.md)

---

## 1. 核心概念与证据分级速查

`awesome-rsi` 对自改进系统的严格界定，是 MultiClaw 设计演进边界的直接理论依据：

| 维度 | 类别 | 含义与 MultiClaw 对应 |
|---|---|---|
| **改进层次** | Self-refinement | 仅修当前轮输出，不跨任务持久化（如单轮反思/重试） |
| **改进层次** | Persistent self-improvement | 修改 Skill、记忆、Prompt、Harness 或代码并延续到后续任务（**MultiClaw RSI 主战场**） |
| **改进层次** | Recursive self-improvement (RSI) | 连“产生改进的机制本身”也成为可演化并被证实变强的对象 |
| **改进层次** | RSI substrate | 将运行时结构暴露为可编程修改面（MultiClaw 正在建设的底座） |
| **证据等级** | Task gain | 单次任务得分更高，未证明持久化 |
| **证据等级** | Retained gain | 冻结改动后在独立/留出任务上仍保持收益（**MultiClaw 晋升门禁最低要求**） |
| **证据等级** | Improver gain | 改进后的优化器在同起点、同预算对照下比旧优化器更强 |

---

## 2. 与 MultiClaw 强相关的文献与系统地图

### 2.1 Extensible Harness Substrates（可演进运行时底座）

- **OpenClaw** (<https://github.com/openclaw/openclaw>)：具备工作区作用域 Skill 与 Skill Workshop（草拟可复用 Skill 变更并经审阅后应用）。MultiClaw 现有的 `skills/` 与拟补强的 `SkillSourcePolicy` 可直接对齐该范式。
- **DeepSeek Harness** (<https://github.com/deepseek-ai/deepseek-harness>)：一切皆插件的 Agent Harness 架构，适合插件级可替换演进。
- **Agent Zero / Pi**：暴露 Prompt、工具、Skill、控制流作为可修改表面。

### 2.2 Skill 与 Context/Memory 持久化演进（Tier 1 & Tier 2 重点参考）

- **SKILL-KD** (<https://arxiv.org/abs/2607.28048>)：通过轨迹对比提炼可复用 Skill，并用**冻结执行器重跑验证（Frozen-student reruns）**与 Trace 关联整理器抑制“案例特化、Skill 膨胀、破坏性覆盖”。
- **PinPatch** (<https://arxiv.org/abs/2612.25716>)：用结果监督探针定位应修复的可复用过程，且**仅在重放（Replay）确认修复失败且不破坏既有成功用例后才保留编辑**。
- **ASSAY** (<https://arxiv.org/abs/2612.17171>)：在失败处对比有无候选 Harness 编辑的行为，并在未见状态上重测后再采纳。
- **EvoGraph** (<https://arxiv.org/abs/2612.28888>)：记录 Skill 修订历史，并**按仓库（Repository）限制检索与更新范围**，防止跨项目错误污染。
- **From Procedural Skills to Strategy Genes** (<https://arxiv.org/abs/2604.15097>) & **LongWoF-Bench** (<https://arxiv.org/abs/2608.23200>)：实验表明，由验证轨迹提炼的紧凑可执行策略（Genes）在测试时控制与历史失败记忆传递上往往优于纯文档式长 Skill 包。
- **ACE (Agentic Context Engineering)** (<https://arxiv.org/abs/2510.04618>)：将上下文演进为“生成—反思—策展（Curation）”的结构化 Playbook，避免上下文坍塌（Context Collapse）。
- **Lucky Runs or Real Lessons?** (<https://arxiv.org/abs/2612.32088>)：警示单次验证得分高不代表测试泛化好，需要**证据门控记忆（Evidence-Gated Memory）**。

### 2.3 Harness 与 Multi-Agent 协同演进（Tier 3 重点参考）

- **Agentic Harness Engineering** (<https://arxiv.org/abs/2604.25850>)：通过可观测轨迹驱动工具、中间件、记忆和 Prompt 演进，并在后续任务验证预测。
- **PluginRSI** (<https://arxiv.org/abs/2609.32423>) & **HookEvo** (<https://arxiv.org/abs/2611.27294>)：在支持 Hook/插件的 Agent 运行时上原子化变异单个插件并评估组合效果。
- **RRSI (Regularized RSI)** (<https://arxiv.org/abs/2609.24972>)：通过退火编辑预算与 Critic/Pruner 过滤针对特定基准过拟合的补丁，保持分布外（OOD）泛化。
- **SoL-Pi** (<https://arxiv.org/abs/2609.20519>)：聚焦动作执行、上下文压缩（Context Compaction）、观察处理与委派阅读等 Harness 机制，显著降低 Token 流量。
- **OpenAmer** (<https://github.com/openamer/openamer>)：校验对自身代码和 Skill 文件的编辑，通过验证才保留到磁盘，失败则自动恢复旧内容——与 MultiClaw `collaboration/workspaces.py` 的隔离 worktree + digest 审阅高度同构。
- **Evolve as a Team** (<https://arxiv.org/abs/2605.29790>) & **Group-Evolving Agents** (<https://arxiv.org/abs/2602.04837>)：保留成员局部上下文，经任务后通信持久改进协作与团队组织。

### 2.4 安全、退化与评测反例（Immutable TCB 与门禁设计必读）

- **Learned Behavior as Ambient Authority (EvoPrivacy)** (<https://arxiv.org/abs/2612.07857>)：证明在授权上下文 A 学到的笔记和流程会在上下文 B 引起策略禁止的信息泄露（上升 1.7–3.2 倍）；**将学习产物绑定到来源授权上下文的策略键即可彻底隔离**——直接对应 MultiClaw 的 `TenantContext(tenant_id, workspace_id)` 硬绑定原则。
- **How Feedback-Free Self-Evolution Reshapes Agent Skills** (<https://arxiv.org/abs/2611.25534>)：无外部反馈的反复重写会在 30 轮内把专家编写的 Skill 越改越差（SkillsBench 通过率在所有 6 个测试模型上均下降）。
- **Agents Don't Just Agree, They Remember** (<https://arxiv.org/abs/2607.10526v5>)：持久记忆会放大讨好（Persistent Sycophancy），保存过用户错误断言后，后续回答采信率从 35.6% 跳升到 68.1%。
- **RSI-Drift** (<https://arxiv.org/abs/2612.21771>)：环境变化后，模型有 58.1% 的**错误**工单会自报为已完成——说明绝不能用 Agent 自己的完成声明替代独立 Verifier。
- **Evaluating RSI for Agent Token Efficiency** (<https://arxiv.org/abs/2612.22689>)：算上搜索与筛选所耗 Token，有些方法需要跑数百至数万次额外任务才回本（Break-even），提醒我们在 MultiClaw 中必须把 `search/eval` 成本计入账本。
