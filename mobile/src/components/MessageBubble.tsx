import type { PlanDecisionBody, PlanReference, PlanView, UiMessage, UiPart } from "@multiclaw/client";
import { memo, useState } from "react";
import { Pressable, StyleSheet, Text, View } from "react-native";
import { colors, mono, radius, spacing } from "@/theme";
import { MarkdownView } from "./MarkdownView";
import { PlanCard } from "./PlanCard";
import { textStyles } from "./ui";

type ToolPart = Extract<UiPart, { kind: "tool" }>;

function Collapsible({ title, children, tone }: { title: string; children: React.ReactNode; tone?: "danger" }) {
  const [open, setOpen] = useState(false);
  return (
    <View style={styles.collapsible}>
      <Pressable accessibilityRole="button" onPress={() => setOpen((v) => !v)}>
        <Text style={[textStyles.muted, tone === "danger" && { color: colors.danger }]}>
          {open ? "▾" : "▸"} {title}
        </Text>
      </Pressable>
      {open ? children : null}
    </View>
  );
}

const TOOL_STATE: Record<ToolPart["state"], string> = {
  input: "运行中",
  approval: "等待审批",
  output: "完成",
  error: "失败",
};

function ToolView({ part }: { part: ToolPart }) {
  const detail = part.state === "error" ? part.errorText : part.state === "output" ? JSON.stringify(part.output, null, 2) : null;
  return (
    <Collapsible title={`${part.toolName} · ${TOOL_STATE[part.state]}`} tone={part.state === "error" ? "danger" : undefined}>
      <Text selectable style={styles.mono}>
        {JSON.stringify(part.input, null, 2)}
      </Text>
      {detail ? (
        <Text selectable style={styles.mono} numberOfLines={40}>
          {detail}
        </Text>
      ) : null}
    </Collapsible>
  );
}

export const MessageBubble = memo(function MessageBubble({
  message,
  plans,
  onPlanDecision,
}: {
  message: UiMessage;
  plans: Record<string, PlanView>;
  onPlanDecision: (plan: PlanView, reference: PlanReference, action: PlanDecisionBody["action"], feedback: string | null) => Promise<void>;
}) {
  if (message.role === "user") {
    const text = message.parts.map((p) => (p.kind === "text" ? p.text : "")).join("");
    return (
      <View style={[styles.bubble, styles.user]}>
        <Text selectable style={textStyles.body}>
          {text}
        </Text>
      </View>
    );
  }
  const empty = message.parts.length === 0;
  return (
    <View style={[styles.bubble, styles.assistant]}>
      {message.parts.map((part, index) => {
        switch (part.kind) {
          case "text":
            return <MarkdownView key={index} text={part.text} />;
          case "reasoning":
            return (
              <Collapsible key={index} title="思考过程">
                <Text style={textStyles.muted}>{part.text}</Text>
              </Collapsible>
            );
          case "tool":
            return <ToolView key={part.toolCallId} part={part} />;
          case "plan": {
            const plan = plans[part.reference.plan_id];
            return (
              <PlanCard
                key={part.reference.plan_id}
                plan={plan}
                onDecide={(action, feedback) => (plan ? onPlanDecision(plan, part.reference, action, feedback) : Promise.resolve())}
              />
            );
          }
        }
      })}
      {empty && message.status === "streaming" ? <Text style={textStyles.muted}>正在思考…</Text> : null}
      {message.errorText ? <Text style={[textStyles.muted, { color: colors.danger }]}>{message.errorText}</Text> : null}
    </View>
  );
});

const styles = StyleSheet.create({
  bubble: { marginHorizontal: spacing.md, marginVertical: spacing.xs, gap: spacing.sm },
  user: {
    alignSelf: "flex-end",
    maxWidth: "85%",
    backgroundColor: colors.elevated,
    borderRadius: radius.lg,
    paddingHorizontal: spacing.md,
    paddingVertical: spacing.sm,
  },
  assistant: { alignSelf: "stretch" },
  collapsible: { borderLeftWidth: 2, borderLeftColor: colors.border, paddingLeft: spacing.sm, gap: spacing.xs },
  mono: { fontFamily: mono, color: colors.muted, fontSize: 12 },
});
