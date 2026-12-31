import type { RunUsage, TaskRun } from "@multiclaw/client";
import { Stack, useFocusEffect, useLocalSearchParams } from "expo-router";
import { useCallback, useState } from "react";
import { FlatList, Pressable, RefreshControl, StyleSheet, Text, View } from "react-native";
import { SafeAreaView } from "react-native-safe-area-context";
import { Banner, Button, Card, textStyles } from "@/components/ui";
import { useClient } from "@/stores/auth";
import { colors, spacing } from "@/theme";

// Mirrors multiclaw.workflow.models.RunStatus.
const ACTIVE = new Set(["pending", "running", "resuming", "awaiting_user"]);

const STATUS_LABEL: Record<string, string> = {
  pending: "排队中",
  running: "运行中",
  resuming: "恢复中",
  awaiting_user: "等待用户",
  completed: "已完成",
  failed_terminal: "失败",
  cancelled: "已取消",
  blocked_corrupt: "已阻断",
  blocked_incompatible: "版本不兼容",
};

export default function TasksScreen() {
  const { sessionId } = useLocalSearchParams<{ sessionId: string }>();
  const client = useClient();
  const [runs, setRuns] = useState<TaskRun[]>([]);
  const [usage, setUsage] = useState<Record<string, RunUsage>>({});
  const [expanded, setExpanded] = useState<string | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setRefreshing(true);
    try {
      const list = await client.runs.list(sessionId);
      setRuns([...list].sort((a, b) => b.created_at - a.created_at));
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载失败");
    } finally {
      setRefreshing(false);
    }
  }, [client, sessionId]);

  useFocusEffect(
    useCallback(() => {
      void load();
    }, [load]),
  );

  const toggle = async (run: TaskRun) => {
    if (expanded === run.run_id) {
      setExpanded(null);
      return;
    }
    setExpanded(run.run_id);
    try {
      const result = await client.runs.usage(sessionId, run.run_id);
      setUsage((u) => ({ ...u, [run.run_id]: result }));
    } catch {
      // Usage is optional detail; the run row stays usable without it.
    }
  };

  const cancel = async (run: TaskRun) => {
    try {
      await client.runs.cancel(run.run_id, sessionId);
      await load();
    } catch (e) {
      setError(e instanceof Error ? e.message : "取消失败");
    }
  };

  return (
    <SafeAreaView style={styles.screen} edges={["bottom"]}>
      <Stack.Screen options={{ title: "任务" }} />
      {error ? <Banner tone="error" text={error} onDismiss={() => setError(null)} /> : undefined}
      <FlatList
        data={runs}
        keyExtractor={(item) => item.run_id}
        contentContainerStyle={styles.list}
        refreshControl={<RefreshControl refreshing={refreshing} onRefresh={() => void load()} tintColor={colors.accent} />}
        ListEmptyComponent={!refreshing ? <Text style={[textStyles.muted, styles.empty]}>暂无任务</Text> : undefined}
        renderItem={({ item }) => {
          const active = ACTIVE.has(item.status);
          const detail = usage[item.run_id];
          return (
            <Pressable onPress={() => void toggle(item)}>
              <Card tone={active ? "accent" : undefined}>
                <View style={styles.row}>
                  <Text style={[textStyles.body, styles.status, active && { color: colors.accent }]}>
                    {STATUS_LABEL[item.status] ?? item.status}
                  </Text>
                  <Text style={textStyles.muted}>{new Date(item.created_at).toLocaleString()}</Text>
                </View>
                <Text style={textStyles.muted} numberOfLines={1}>
                  {item.run_id}
                </Text>
                {item.cancel_requested_at ? <Text style={textStyles.muted}>已请求取消</Text> : undefined}
                {expanded === item.run_id ? (
                  <View style={styles.detail}>
                    {detail ? (
                      <Text style={textStyles.muted}>
                        Tokens：输入 {detail.input_tokens ?? 0} / 输出 {detail.output_tokens ?? 0} / 合计{" "}
                        {detail.total_tokens ?? 0}
                        {detail.model_calls != null ? `，模型调用 ${detail.model_calls} 次` : ""}
                        {detail.estimated ? "（估算）" : ""}
                      </Text>
                    ) : (
                      <Text style={textStyles.muted}>加载用量…</Text>
                    )}
                    {active && !item.cancel_requested_at ? (
                      <Button title="取消任务" variant="danger" onPress={() => void cancel(item)} />
                    ) : undefined}
                  </View>
                ) : undefined}
              </Card>
            </Pressable>
          );
        }}
      />
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.background },
  list: { padding: spacing.md, gap: spacing.sm },
  row: { flexDirection: "row", justifyContent: "space-between", alignItems: "center" },
  status: { fontWeight: "600" },
  detail: { gap: spacing.sm, marginTop: spacing.sm },
  empty: { textAlign: "center", marginTop: spacing.xl },
});
