import type { PendingApprovalRecord, RememberScope } from "@multiclaw/client";
import { useState } from "react";
import { ScrollView, StyleSheet, Text, View } from "react-native";
import { colors, mono, spacing } from "@/theme";
import { Button, Card, textStyles } from "./ui";

const SCOPES: { scope: RememberScope; label: string }[] = [
  { scope: "once", label: "仅本次" },
  { scope: "session", label: "本会话允许" },
  { scope: "workspace", label: "本工作区允许" },
];

export function ApprovalCard({
  approval,
  highlighted = false,
  onDecide,
}: {
  approval: PendingApprovalRecord;
  highlighted?: boolean;
  onDecide: (approved: boolean, scope: RememberScope) => Promise<void>;
}) {
  const [pending, setPending] = useState<string | null>(null);
  const decide = async (key: string, approved: boolean, scope: RememberScope) => {
    setPending(key);
    try {
      await onDecide(approved, scope);
    } finally {
      setPending(null);
    }
  };
  return (
    <Card tone="accent" style={highlighted ? { borderWidth: 2 } : undefined}>
      <Text style={textStyles.label}>{highlighted ? "来自通知 · 需要审批" : "需要审批"}</Text>
      <Text style={[textStyles.body, { fontWeight: "700" }]}>{approval.tool_name}</Text>
      <ScrollView style={styles.input} nestedScrollEnabled>
        <Text selectable style={styles.inputText}>
          {JSON.stringify(approval.tool_input, null, 2)}
        </Text>
      </ScrollView>
      <View style={styles.row}>
        {SCOPES.map(({ scope, label }) => (
          <Button
            key={scope}
            title={label}
            variant={scope === "once" ? "primary" : "secondary"}
            loading={pending === scope}
            disabled={pending !== null}
            onPress={() => void decide(scope, true, scope)}
            style={styles.flex}
          />
        ))}
      </View>
      <Button title="拒绝" variant="danger" loading={pending === "deny"} disabled={pending !== null} onPress={() => void decide("deny", false, "once")} />
    </Card>
  );
}

const styles = StyleSheet.create({
  input: { maxHeight: 180, backgroundColor: colors.input, borderRadius: 8, padding: spacing.sm },
  inputText: { fontFamily: mono, color: colors.foreground, fontSize: 12 },
  row: { flexDirection: "row", flexWrap: "wrap", gap: spacing.sm },
  flex: { flexGrow: 1 },
});
