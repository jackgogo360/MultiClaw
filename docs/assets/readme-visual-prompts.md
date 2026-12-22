# README 视觉资产提示词

制作方式：宣传图使用内置 imagegen；架构图使用原生 SVG 绘制。用户示例仅用于视觉方向参考，未复制其内容或品牌。

## 宣传图

文件：`docs/assets/multiclaw-capabilities.png`

```text
Use case: ads-marketing / infographic-diagram.
Asset type: wide GitHub README capability poster for MultiClaw, landscape 16:9, high-resolution, readable at 900 px width.
Create an ORIGINAL polished Chinese technology infographic with near-white ice-blue background, four vivid rounded feature columns with blue/teal/orange/purple headings, isometric illustrations, precise connector arrows and a bottom technology platform. No watermarks.
Top title exactly: "MultiClaw". Subtitle exactly: "可协作 · 可记忆 · 可恢复 · 可治理的 AI Agent 运行时".
Four large feature cards across the middle:
BLUE card heading "多 Agent 与自动化"; items "独立子 Agent · 2–6 人 Team" / "Cron 定时 · HMAC Webhook" / "Slack / Discord / 飞书通知".
TEAL card heading "持久执行与知识库"; items "计划审核 · Trace 回放 & Fork" / "长期记忆自动提炼与消解" / "Hybrid RAG · 增量同步引用".
ORANGE card heading "上下文与隔离交付"; items "自定义指令 · /模板 · @引用" / "独立 worktree · Diff 审阅" / "文件预览 · 会话搜索导出".
PURPLE card heading "租户安全与治理"; items "租户隔离 · 声明式权限规则" / "Secret 加密 · 审计日志脱敏" / "原生/容器沙箱 · 域名白名单".
Bottom visual platform anchors and exact labels: "模型降级与缓存" / "工具 · Skills · MCP" / "SQLite 或 MySQL 8" / "指标监控 · E2E · Eval", connected to a central "MultiClaw 引擎" tile. Footer: "单机部署 · 开发阶段 · 部分能力需显式启用".
```

## 分层架构图

文件：`docs/assets/multiclaw-architecture.svg`

实现规格：1800 × 1260，深蓝背景、五种层级强调色、发光边框与玻璃质感节点；
左侧 `TenantContext` 作用域，右侧 `EventRouter`/SSE/渠道推送与检查点恢复/Fork 通道，
底部显式 Writer 审阅交付流程；五层同步覆盖自定义指令与 `/slash` 模板、`@` 上下文与召回溯源、
模型降级与提示词缓存、Hybrid RAG 与 SHA-256 增量同步、Cron 触发与 HMAC Webhook、
Prometheus `/metrics` 与 OTLP、声明式权限规则以及 Seatbelt/`nsjail`/容器沙箱代理。
SVG 自包含，不使用脚本、外部字体或远程资源，包含替代文本和描述。
