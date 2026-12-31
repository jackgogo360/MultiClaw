import type { PlanDecisionBody, PlanStepStatus, PlanView } from "@multiclaw/client";
import { useState } from "react";
import { StyleSheet, Text, View } from "react-native";
import { colors, spacing } from "@/theme";
import { Button, Card, Field, textStyles } from "./ui";

const STEP_ICON: Record<PlanStepStatus, string> = {
  pending: "○",
  running: "◐",
  succeeded: "✓",
  failed_retryable: "!",
  failed_terminal: "✕",
  cancelled: "–",
};

const STATUS_LABEL: Record<PlanView["status"], string> = {
  awaiting_approval: "待审核",
  approved: "已批准",
  rejected: "已拒绝",
  archived: "已归档",
};

export function PlanCard({
  plan,
  onDecide,
}: {
  plan: PlanView | undefined;
  onDecide: (action: PlanDecisionBody["action"], feedback: string | null) => Promise<void>;
}) {
  const [feedback, setFeedback] = useState("");
  const [pending, setPending] = useState<string | null>(null);
  if (!plan) {
    return (
      <Card>
        <Text style={textStyles.muted}>正在加载计划…</Text>
      </Card>
    );
  }
  const version = plan.versions.find((v) => v.plan_version === plan.current_version) ?? plan.versions[plan.versions.length - 1];
  const decide = async (action: PlanDecisionBody["action"]) => {
    if (action === "revise" && !feedback.trim()) return;
    setPending(action);
    try {
      await onDecide(action, action === "revise" ? feedback.trim() : null);
      setFeedback("");
    } finally {
      setPending(null);
    }
  };
  return (
    <Card tone={plan.status === "awaiting_approval" ? "accent" : undefined}>
      <View style={styles.header}>
        <Text style={textStyles.label}>计划 v{plan.current_version}</Text>
        <Text style={textStyles.muted}>
          {STATUS_LABEL[plan.status]}
          {plan.run_status ? ` · ${plan.run_status}` : ""}
        </Text>
      </View>
      {version ? <Text style={[textStyles.body, { fontWeight: "600" }]}>{version.objective}</Text> : null}
      {version?.steps.map((step) => (
        <View key={step.step_id} style={styles.step}>
          <Text style={[styles.icon, step.status === "succeeded" && { color: colors.success }, step.status.startsWith("failed") && { color: colors.danger }]}>
            {STEP_ICON[step.status]}
          </Text>
          <View style={{ flex: 1 }}>
            <Text style={textStyles.body}>{step.title}</Text>
            {step.result_summary ? <Text style={textStyles.muted}>{step.result_summary}</Text> : null}
            {step.error_detail ? <Text style={[textStyles.muted, { color: colors.danger }]}>{step.error_detail}</Text> : null}
          </View>
        </View>
      ))}
      {plan.status === "awaiting_approval" ? (
        <View style={{ gap: spacing.sm }}>
          <Field value={feedback} onChangeText={setFeedback} placeholder="修订意见（可选）" multiline maxLength={8000} />
          <View style={styles.row}>
            <Button title="批准并执行" loading={pending === "approve"} disabled={pending !== null} onPress={() => void decide("approve")} style={styles.flex} />
            <Button title="修订" variant="secondary" loading={pending === "revise"} disabled={pending !== null || !feedback.trim()} onPress={() => void decide("revise")} style={styles.flex} />
          </View>
          <Button title="拒绝" variant="danger" loading={pending === "reject"} disabled={pending !== null} onPress={() => void decide("reject")} />
        </View>
      ) : null}
    </Card>
  );
}

const styles = StyleSheet.create({
  header: { flexDirection: "row", justifyContent: "space-between", alignItems: "center" },
  step: { flexDirection: "row", gap: spacing.sm, alignItems: "flex-start" },
  icon: { color: colors.muted, width: 16, fontSize: 15, lineHeight: 22 },
  row: { flexDirection: "row", gap: spacing.sm },
  flex: { flex: 1 },
});
