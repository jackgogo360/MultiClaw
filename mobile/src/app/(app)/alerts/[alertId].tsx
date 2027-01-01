import type { HeartbeatAlert } from "@multiclaw/client";
import { Stack, router, useFocusEffect, useLocalSearchParams } from "expo-router";
import { useCallback, useState } from "react";
import { ActivityIndicator, ScrollView, StyleSheet, Text, View } from "react-native";
import { SafeAreaView } from "react-native-safe-area-context";
import { Banner, Button, Card, textStyles } from "@/components/ui";
import { useClient } from "@/stores/auth";
import { colors, radius, spacing } from "@/theme";

const CATEGORY_LABELS: Record<string, string> = {
  morning_brief: "每日晨报",
  watch_update: "监控变化",
  memory_reminder: "待办提醒",
  workspace_digest: "工作区摘要",
};

const STATUS_LABELS: Record<string, string> = {
  unread: "未读",
  acted: "已转入处理",
  dismissed: "已忽略",
};

export default function AlertDetailScreen() {
  const { alertId } = useLocalSearchParams<{ alertId: string }>();
  const client = useClient();
  const [alert, setAlert] = useState<HeartbeatAlert | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    if (!alertId) return;
    setLoading(true);
    try {
      const data = await client.heartbeat.getAlert(alertId);
      setAlert(data);
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载提醒失败");
    } finally {
      setLoading(false);
    }
  }, [alertId, client]);

  useFocusEffect(
    useCallback(() => {
      void load();
    }, [load]),
  );

  const handleAct = async () => {
    if (!alert) return;
    setBusy(true);
    setError(null);
    try {
      const res = await client.heartbeat.actOnAlert(alert.alert_id, { execute: true });
      setAlert(res.alert);
      router.replace({
        pathname: "/chat/[sessionId]",
        params: { sessionId: res.session_id, title: alert.title },
      });
    } catch (e) {
      setError(e instanceof Error ? e.message : "触发执行失败");
    } finally {
      setBusy(false);
    }
  };

  const handleDismiss = async (muteWatch: boolean) => {
    if (!alert) return;
    setBusy(true);
    setError(null);
    try {
      const res = await client.heartbeat.dismissAlert(alert.alert_id, { mute_watch: muteWatch });
      setAlert(res.alert);
    } catch (e) {
      setError(e instanceof Error ? e.message : "操作失败");
    } finally {
      setBusy(false);
    }
  };

  const watchId =
    alert && typeof alert.evidence?.watch_id === "string" ? alert.evidence.watch_id : null;

  return (
    <SafeAreaView style={styles.screen} edges={["bottom"]}>
      <Stack.Screen options={{ title: alert ? CATEGORY_LABELS[alert.category] ?? "主动提醒" : "主动提醒" }} />
      <ScrollView contentContainerStyle={styles.content}>
        {error ? <Banner tone="error" text={error} onDismiss={() => setError(null)} /> : null}

        {loading ? (
          <View style={styles.center}>
            <ActivityIndicator color={colors.accent} />
          </View>
        ) : !alert ? (
          <Text style={textStyles.muted}>未找到对应的主动提醒。</Text>
        ) : (
          <View style={styles.stack}>
            <Card tone={alert.status === "unread" ? "accent" : undefined}>
              <View style={styles.badges}>
                <View style={styles.badge}>
                  <Text style={styles.badgeText}>
                    {CATEGORY_LABELS[alert.category] ?? alert.category}
                  </Text>
                </View>
                <View style={styles.badge}>
                  <Text style={styles.badgeText}>
                    {STATUS_LABELS[alert.status] ?? alert.status}
                  </Text>
                </View>
              </View>
              <Text style={[textStyles.title, { fontSize: 18 }]}>{alert.title}</Text>
              <Text style={textStyles.muted}>{new Date(alert.created_at).toLocaleString()}</Text>
              <Text style={[textStyles.body, { marginTop: spacing.xs }]}>{alert.summary}</Text>
            </Card>

            {alert.suggested_prompt ? (
              <Card>
                <Text style={textStyles.label}>建议执行指令</Text>
                <Text style={textStyles.body}>{alert.suggested_prompt}</Text>
              </Card>
            ) : null}

            <View style={styles.actions}>
              <Button
                title="在会话中跟进处理"
                onPress={() => void handleAct()}
                loading={busy}
                disabled={busy}
              />
              {alert.status === "unread" ? (
                <Button
                  title="标为已完成 / 忽略"
                  variant="secondary"
                  onPress={() => void handleDismiss(false)}
                  disabled={busy}
                />
              ) : null}
              {watchId ? (
                <Button
                  title="静音该监控项并忽略"
                  variant="danger"
                  onPress={() => void handleDismiss(true)}
                  disabled={busy}
                />
              ) : null}
            </View>
          </View>
        )}
      </ScrollView>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.background },
  content: { padding: spacing.lg },
  center: { paddingVertical: spacing.xl, alignItems: "center" },
  stack: { gap: spacing.md },
  badges: { flexDirection: "row", gap: spacing.xs, flexWrap: "wrap" },
  badge: {
    borderRadius: radius.sm,
    borderWidth: 1,
    borderColor: colors.border,
    backgroundColor: colors.elevated,
    paddingHorizontal: spacing.sm,
    paddingVertical: 2,
  },
  badgeText: { color: colors.accent, fontSize: 11, fontWeight: "600" },
  actions: { gap: spacing.sm, marginTop: spacing.xs },
});
