import { useState } from "react";
import {
  BookOpenIcon,
  ClockIcon,
  FileCodeIcon,
  LayersIcon,
  ShieldIcon,
  SlidersIcon,
  SparklesIcon,
  TerminalIcon,
  UsersIcon,
  XIcon,
} from "@/components/ui/Icons";

type ManualLang = "zh" | "en";

const SECTIONS: {
  id: string;
  icon: typeof BookOpenIcon;
  zhTitle: string;
  enTitle: string;
  zhSummary: string;
  enSummary: string;
  zhSteps: string[];
  enSteps: string[];
}[] = [
  {
    id: "chat-context",
    icon: SparklesIcon,
    zhTitle: "1. 对话、@ 上下文与 / 指令模板",
    enTitle: "1. Chat, @ Context Pins & / Slash Commands",
    zhSummary: "精确控制每轮对话使用的模型、执行模式与注入上下文，避免长上下文噪声。",
    enSummary: "Control per-turn model overrides, planning mode, and exact context injection without prompt bloat.",
    zhSteps: [
      "在输入框底部切换模型（如 gpt-4o-mini / claude-3-5-sonnet）与计划模式（Auto / Always / Direct）。",
      "输入 @ 或点击「@ Add Context」可将工作区文件、知识库文档（@doc）或 Skill（@skill）钉选到本轮对话。",
      "输入 / 或点击「/ Commands」快速调用 /plan 或在 Settings → Instructions 中保存的 /slash 模板。",
      "点击消息下方的 Edit / Regenerate / Branch 可无损编辑重发或派生独立会话分支。",
    ],
    enSteps: [
      "Use the composer toolbar to switch models and planning mode (Auto / Always / Direct) per turn.",
      "Type @ or click \"@ Add Context\" to pin workspace files, knowledge docs (@doc), or skills (@skill).",
      "Type / or click \"/ Commands\" to insert /plan or custom prompt templates saved in Settings → Instructions.",
      "Use Copy, Edit, Regenerate, or Branch under messages to fork conversations non-destructively.",
    ],
  },
  {
    id: "workspace-drawer",
    icon: FileCodeIcon,
    zhTitle: "2. 工作区文件、行切片与 Git Diff 审阅",
    enTitle: "2. Workspace Files, Line Slices & Git Diff Drawer",
    zhSummary: "只读浏览工作区源码、选取精确代码行范围引用到对话，并实时核对本地 Git 变更。",
    enSummary: "Browse repository files read-only, pin exact line ranges into chat, and review local Git unified diffs.",
    zhSteps: [
      "点击右上角「Workspace Files」打开文件树，点击任意文件预览带行号源码。",
      "点击行号（按住 Shift 点击结束行号）选中行范围，点击「Pin Lx-Ly」即可将精确片段钉选到输入框。",
      "切换到「Git Diff」查看当前分支改动文件列表及彩色 Diff；点击「Preview」可渲染 HTML/SVG/Mermaid 代码块。",
    ],
    enSteps: [
      "Open \"Workspace Files\" in the top toolbar to browse the workspace tree and preview line-numbered source files.",
      "Click a line number (Shift+click an end line) and choose \"Pin Lx-Ly\" to attach that exact snippet to your next prompt.",
      "Switch to \"Git Diff\" to inspect modified files and unified diffs, or \"Preview\" to render HTML/SVG/Mermaid blocks.",
    ],
  },
  {
    id: "plans-tasks",
    icon: LayersIcon,
    zhTitle: "3. Durable Plans、Tasks 与 Run Trace",
    enTitle: "3. Durable Plans, Background Tasks & Run Trace",
    zhSummary: "复杂任务先生成结构化 DAG 计划审核，再后台持久化执行，支持重连、追问与检查点 Fork。",
    enSummary: "Review structured DAG plans before tool execution, reconnect to background runs, and fork from checkpoints.",
    zhSteps: [
      "以 plan: 开头发送消息或切换到 Plan: Always，系统会生成包含步骤与依赖关系的 Plan Card。",
      "审核后选择 Approve（批准执行）、Request revision（填写反馈修订新版本）或 Reject（取消）。",
      "展开顶部「Tasks」条可查看后台 Run、实时进度、Token 估算与费用；运行中支持 Add instruction（steer）或 Queue follow-up。",
      "点击「Inspect Trace」按时间轴回放检查点与工具调用，并可点击「Fork from here」从安全检查点分叉。",
    ],
    enSteps: [
      "Prefix a message with plan: or select Plan: Always to generate a versioned DAG Plan Card.",
      "Review steps and choose Approve, Request revision (with feedback), or Reject.",
      "Expand the \"Tasks\" bar to inspect background runs, live output, and cost; use Add instruction or Queue follow-up while running.",
      "Click \"Inspect Trace\" to audit checkpoints chronologically and \"Fork from here\" to branch from a safe state.",
    ],
  },
  {
    id: "collaboration",
    icon: UsersIcon,
    zhTitle: "4. 子 Agent 与 2–6 人 Agent Team 协作",
    enTitle: "4. Sub-Agents & 2–6 Member Agent Teams",
    zhSummary: "派发独立只读调研 Agent 或组建团队，Writer 改动隔离在 Git worktree 中等待人工 Diff 确认。",
    enSummary: "Dispatch isolated read-only sub-agents or 2–6 member teams with Git worktree isolation and Diff+digest gates.",
    zhSteps: [
      "展开聊天顶部「Agents & teams」面板（需后端启用 collaboration.enabled=true）。",
      "选择 Independent agent（Reader 只读或 Writer 隔离分支）或 Agent team（1 Leader + 1~5 Members）。",
      "在团队详情中可添加带依赖的任务、给成员发送消息或取消执行。",
      "Writer 完成后点击「Review changes」核对补丁，勾选确认后点击「Accept reviewed changes」合入主工作区。",
    ],
    enSteps: [
      "Expand \"Agents & teams\" above the thread (requires collaboration.enabled=true on the server).",
      "Create an Independent agent (Reader or isolated Writer) or an Agent team (Leader + 1–5 members).",
      "Assign tasks with dependencies, send direct or broadcast messages, and monitor live transcripts.",
      "When Writers finish, click \"Review changes\", inspect the unified patch, and confirm acceptance to apply changes.",
    ],
  },
  {
    id: "automations",
    icon: ClockIcon,
    zhTitle: "5. 定时触发器、Webhook 与通知渠道",
    enTitle: "5. Scheduled Triggers, Webhooks & Channels",
    zhSummary: "配置 Cron/一次性定时任务、防重放 HMAC Webhook 以及 Slack/Discord/飞书/企微运行告警。",
    enSummary: "Automate runs on cron/one-off schedules, trigger via HMAC-signed webhooks, and push alerts to team channels.",
    zhSteps: [
      "点击左下角「Automations」打开自动化弹窗。",
      "Scheduled Triggers：输入名称、5 字段 Cron 表达式（与 IANA 时区）或一次性时间及 Prompt 模板，支持暂停与投递日志排查。",
      "Webhooks：创建入站 Webhook 后仅展示一次 mcwh_ 签名密钥，调用需附带 X-MultiClaw-Timestamp 与 X-MultiClaw-Signature。",
      "Notification Channels：配置 Slack / Discord / 飞书 / 企微地址并选择订阅事件（completed / failed / awaiting_user），支持一键 Test。",
    ],
    enSteps: [
      "Open \"Automations\" from the sidebar footer.",
      "Scheduled Triggers: create 5-field cron or one-off schedules with IANA timezones, pause/resume, and inspect delivery logs.",
      "Webhooks: copy the one-time mcwh_ secret on creation/rotation and sign payloads with X-MultiClaw-Timestamp & X-MultiClaw-Signature.",
      "Notification Channels: add Slack, Discord, Feishu, WeCom, or generic webhooks and verify delivery with Test.",
    ],
  },
  {
    id: "settings-security",
    icon: ShieldIcon,
    zhTitle: "6. 设置中心、权限规则与安全底线",
    enTitle: "6. Settings Center, Permissions & Security Floors",
    zhSummary: "在 9 栏设置中心统一管理密钥、模型路由、指令、知识库、权限规则、审计日志与账号恢复。",
    enSummary: "Manage encrypted secrets, models, instructions, RAG knowledge, rules, audit logs, and account lifecycle.",
    zhSteps: [
      "Secrets：添加 LLM/工具 API Key（后端使用 AES-256-GCM 加密，界面仅保留脱敏预览），敏感操作需在 5 分钟内完成近期认证。",
      "Memory & RAG：手动添加/置顶长期记忆或一键 Distill Current Chat；创建知识集合、上传 PDF/DOCX/MD 或增量同步工作区文件并测试检索。",
      "Permissions & Audit Log：配置 allow / ask / deny 声明式规则，.git/.env* 与越界路径始终受不可绕过底线保护。",
      "Usage & Deletion：查看每日 Token 配额、Prompt Cache 命中率与估算费用；支持计划注销与宽限期内验证码恢复。",
    ],
    enSteps: [
      "Secrets: store provider keys encrypted with AES-256-GCM (never returned in plaintext); sensitive ops require recent auth.",
      "Memory & RAG: pin durable facts, distill chats, upload PDF/DOCX/MD docs or sync workspace files, and test hybrid search.",
      "Permissions & Audit Log: configure allow/ask/deny rules while core .git/.env* and path boundaries stay enforced.",
      "Usage & Deletion: track daily token quotas, cache hit rates, and costs; schedule deletion or recover within the grace window.",
    ],
  },
];

export function ManualModal({
  open,
  onClose,
}: {
  open: boolean;
  onClose: () => void;
}) {
  const [lang, setLang] = useState<ManualLang>("zh");

  if (!open) return null;

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4 backdrop-blur-sm"
      role="dialog"
      aria-label="Workspace Manual"
    >
      <div className="settings-panel max-w-4xl">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border px-6 py-4">
          <div className="flex items-center gap-3">
            <div className="flex h-9 w-9 items-center justify-center rounded-xl border border-accent/35 bg-accent/12 text-accent">
              <BookOpenIcon size={18} />
            </div>
            <div>
              <h2 className="text-base font-semibold text-foreground">
                {lang === "zh" ? "MultiClaw 控制台操作手册" : "MultiClaw Console User Manual"}
              </h2>
              <p className="text-xs text-muted-foreground">
                {lang === "zh"
                  ? "快速掌握对话、上下文工程、计划审核、协作团队与安全治理"
                  : "Quick-reference guide for chat, context pins, durable plans, teams, and governance"}
              </p>
            </div>
          </div>

          <div className="flex items-center gap-2">
            <div className="inline-flex rounded-lg border border-border bg-input p-0.5 text-xs">
              <button
                type="button"
                onClick={() => setLang("zh")}
                className={`rounded-md px-2.5 py-1 font-medium transition-colors ${
                  lang === "zh"
                    ? "bg-accent text-background"
                    : "text-muted-foreground hover:text-foreground"
                }`}
              >
                中文
              </button>
              <button
                type="button"
                onClick={() => setLang("en")}
                className={`rounded-md px-2.5 py-1 font-medium transition-colors ${
                  lang === "en"
                    ? "bg-accent text-background"
                    : "text-muted-foreground hover:text-foreground"
                }`}
              >
                EN
              </button>
            </div>
            <button
              type="button"
              onClick={onClose}
              className="inline-flex items-center gap-1 rounded-lg border border-border px-3 py-1.5 text-xs font-medium text-muted-foreground hover:border-accent hover:text-foreground"
            >
              <XIcon size={14} />
              Close
            </button>
          </div>
        </div>

        <div className="settings-panel__body flex-1 space-y-4 overflow-y-auto px-6 py-5">
          <div className="grid gap-3 sm:grid-cols-3">
            <div className="rounded-xl border border-border bg-input/70 px-3.5 py-2.5 text-xs">
              <div className="flex items-center gap-1.5 font-mono text-accent">
                <TerminalIcon size={13} />
                <span>@ / plan:</span>
              </div>
              <p className="mt-1 text-muted-foreground">
                {lang === "zh"
                  ? "输入 @ 钉选文件/文档/Skill，输入 / 调用模板，plan: 触发 DAG 计划"
                  : "Type @ to pin files/docs/skills, / for templates, plan: for DAG plans"}
              </p>
            </div>
            <div className="rounded-xl border border-border bg-input/70 px-3.5 py-2.5 text-xs">
              <div className="flex items-center gap-1.5 font-mono text-accent">
                <SlidersIcon size={13} />
                <span>Enter / Shift+Enter</span>
              </div>
              <p className="mt-1 text-muted-foreground">
                {lang === "zh"
                  ? "Enter 发送消息，Shift+Enter 换行；右上角可随时切换文件/Diff/Preview 抽屉"
                  : "Enter sends, Shift+Enter adds newline; toggle Files/Diff/Preview from top bar"}
              </p>
            </div>
            <div className="rounded-xl border border-border bg-input/70 px-3.5 py-2.5 text-xs">
              <div className="flex items-center gap-1.5 font-mono text-accent">
                <ShieldIcon size={13} />
                <span>Approval &amp; Review</span>
              </div>
              <p className="mt-1 text-muted-foreground">
                {lang === "zh"
                  ? "计划审核、工具审批与 Writer Git Diff 合入均需人工确认，安全可控"
                  : "Plan gates, tool approvals, and Writer diffs all require explicit confirmation"}
              </p>
            </div>
          </div>

          <div className="grid gap-4 md:grid-cols-2">
            {SECTIONS.map((sec) => {
              const Icon = sec.icon;
              const steps = lang === "zh" ? sec.zhSteps : sec.enSteps;
              return (
                <section key={sec.id} className="secret-entry space-y-2.5">
                  <div className="flex items-start gap-2.5">
                    <div className="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-lg border border-accent/30 bg-accent/10 text-accent">
                      <Icon size={14} />
                    </div>
                    <div>
                      <h3 className="text-sm font-semibold text-foreground">
                        {lang === "zh" ? sec.zhTitle : sec.enTitle}
                      </h3>
                      <p className="mt-0.5 text-xs text-muted-foreground">
                        {lang === "zh" ? sec.zhSummary : sec.enSummary}
                      </p>
                    </div>
                  </div>
                  <ol className="space-y-1.5 pl-4 text-xs leading-relaxed text-foreground/85 list-decimal">
                    {steps.map((step, i) => (
                      <li key={i}>{step}</li>
                    ))}
                  </ol>
                </section>
              );
            })}
          </div>
        </div>
      </div>
    </div>
  );
}
