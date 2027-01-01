import type { HeartbeatAlert } from "@multiclaw/client";
import { FlashList } from "@shopify/flash-list";
import { router, useFocusEffect } from "expo-router";
import { useCallback, useState } from "react";
import { Pressable, RefreshControl, StyleSheet, Text, View } from "react-native";
import { SafeAreaView } from "react-native-safe-area-context";
import { Banner, textStyles } from "@/components/ui";
import { useClient } from "@/stores/auth";
import { colors, radius, spacing } from "@/theme";

const CATEGORY_LABELS: Record<string, string> = {
  morning_brief: "每日晨报",
  watch_update: "监控变化",
  memory_reminder: "待办提醒",
  workspace_digest: "工作区摘要",
};

export default function AlertsInboxScreen() {
  const client = useClient();
  const [alerts, setAlerts] = useState<HeartbeatAlert[]>([]);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setRefreshing(true);
    try {
      const res = await client.heartbeat.listAlerts(undefined, 50);
      setAlerts(res.alerts);
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载收件箱失败");
    } finally {
      setRefreshing(false);
    }
  }, [client]);

  useFocusEffect(
    useCallback(() => {
      void load();
    }, [load]),
  );

  return (
    <SafeAreaView style={styles.screen} edges={["bottom"]}>
      {error ? <Banner tone="error" text={error} onDismiss={() => setError(null)} /> : null}
      <FlashList
        data={alerts}
        keyExtractor={(item) => item.alert_id}
        refreshControl={
          <RefreshControl refreshing={refreshing} onRefresh={() => void load()} tintColor={colors.accent} />
        }
        ListEmptyComponent={
          !refreshing ? <Text style={[textStyles.muted, styles.empty]}>暂无主动晨报或提醒。</Text> : null
        }
        renderItem={({ item }) => (
          <Pressable
            style={({ pressed }) => [styles.row, pressed && { backgroundColor: colors.elevated }]}
            onPress={() =>
              router.push({ pathname: "/alerts/[alertId]", params: { alertId: item.alert_id } })
            }
          >
            <View style={styles.rowHeader}>
              <Text style={styles.category}>{CATEGORY_LABELS[item.category] ?? item.category}</Text>
              <Text style={[styles.status, item.status === "unread" && { color: colors.accent }]}>
                {item.status === "unread" ? "未读" : item.status === "acted" ? "已处理" : "已忽略"}
              </Text>
            </View>
            <Text style={textStyles.body} numberOfLines={1}>
              {item.title}
            </Text>
            <Text style={textStyles.muted} numberOfLines={2}>
              {item.summary}
            </Text>
          </Pressable>
        )}
      />
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.background },
  row: {
    paddingHorizontal: spacing.lg,
    paddingVertical: spacing.md,
    borderBottomWidth: 1,
    borderBottomColor: colors.border,
    gap: 4,
  },
  rowHeader: {
    flexDirection: "row",
    alignItems: "center",
    justifyContent: "space-between",
  },
  category: {
    color: colors.accent,
    fontSize: 11,
    fontWeight: "600",
    backgroundColor: colors.elevated,
    paddingHorizontal: spacing.sm,
    paddingVertical: 2,
    borderRadius: radius.sm,
  },
  status: { color: colors.muted, fontSize: 11 },
  empty: { textAlign: "center", marginTop: spacing.xl },
});
