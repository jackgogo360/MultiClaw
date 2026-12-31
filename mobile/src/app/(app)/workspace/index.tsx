import type { WorkspaceDiffResponse, WorkspaceFileEntry } from "@multiclaw/client";
import { Stack, router, useLocalSearchParams } from "expo-router";
import { useCallback, useEffect, useState } from "react";
import { FlatList, Pressable, RefreshControl, ScrollView, StyleSheet, Text, View } from "react-native";
import { SafeAreaView } from "react-native-safe-area-context";
import { Banner, textStyles } from "@/components/ui";
import { useClient } from "@/stores/auth";
import { colors, mono, radius, spacing } from "@/theme";

type Tab = "files" | "diff";

function parentOf(path: string): string {
  const index = path.replace(/\/+$/, "").lastIndexOf("/");
  return index <= 0 ? "" : path.slice(0, index);
}

function formatSize(size: number | null): string {
  if (size == null) return "";
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  return `${(size / 1024 / 1024).toFixed(1)} MB`;
}

export default function WorkspaceScreen() {
  const { path: rawPath } = useLocalSearchParams<{ path?: string }>();
  const path = rawPath ?? "";
  const client = useClient();
  const [tab, setTab] = useState<Tab>("files");
  const [entries, setEntries] = useState<WorkspaceFileEntry[]>([]);
  const [diff, setDiff] = useState<WorkspaceDiffResponse | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const fetchData = useCallback(async () => {
    try {
      if (tab === "files") {
        const result = await client.workspace.listFiles(path);
        const sorted = [...result.entries].sort((a, b) =>
          a.kind === b.kind ? a.name.localeCompare(b.name) : a.kind === "dir" ? -1 : 1,
        );
        setEntries(sorted);
      } else {
        setDiff(await client.workspace.diff());
      }
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载失败");
    }
  }, [client, path, tab]);

  useEffect(() => {
    // State updates inside happen only after the awaited network request.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void fetchData();
  }, [fetchData]);

  const load = async () => {
    setRefreshing(true);
    await fetchData();
    setRefreshing(false);
  };

  const open = (entry: WorkspaceFileEntry) => {
    if (entry.kind === "dir") router.push({ pathname: "/workspace", params: { path: entry.path } });
    else router.push({ pathname: "/workspace/file", params: { path: entry.path } });
  };

  const refreshControl = (
    <RefreshControl refreshing={refreshing} onRefresh={() => void load()} tintColor={colors.accent} />
  );

  return (
    <SafeAreaView style={styles.screen} edges={["bottom"]}>
      <Stack.Screen options={{ title: path ? path.split("/").pop() : "工作区" }} />
      <View style={styles.tabs}>
        {(["files", "diff"] as const).map((key) => (
          <Pressable
            key={key}
            accessibilityRole="tab"
            accessibilityState={{ selected: tab === key }}
            onPress={() => setTab(key)}
            style={[styles.tab, tab === key && styles.tabActive]}
          >
            <Text style={[styles.tabText, tab === key && { color: colors.background }]}>
              {key === "files" ? "文件" : "变更"}
            </Text>
          </Pressable>
        ))}
      </View>
      {error ? <Banner tone="error" text={error} onDismiss={() => setError(null)} /> : undefined}
      {tab === "files" ? (
        <FlatList
          data={entries}
          keyExtractor={(item) => item.path}
          refreshControl={refreshControl}
          ListHeaderComponent={
            path ? (
              <Pressable
                style={styles.row}
                onPress={() => router.replace({ pathname: "/workspace", params: { path: parentOf(path) } })}
              >
                <Text style={styles.icon}>↩</Text>
                <Text style={textStyles.body}>..</Text>
              </Pressable>
            ) : undefined
          }
          ListEmptyComponent={!refreshing ? <Text style={[textStyles.muted, styles.empty]}>目录为空</Text> : undefined}
          renderItem={({ item }) => (
            <Pressable
              style={({ pressed }) => [styles.row, pressed && { backgroundColor: colors.elevated }]}
              onPress={() => open(item)}
            >
              <Text style={styles.icon}>{item.kind === "dir" ? "▸" : "·"}</Text>
              <Text style={[textStyles.body, styles.name]} numberOfLines={1}>
                {item.name}
              </Text>
              <Text style={textStyles.muted}>{formatSize(item.size)}</Text>
            </Pressable>
          )}
        />
      ) : (
        <ScrollView refreshControl={refreshControl} contentContainerStyle={styles.diffContainer}>
          {diff && !diff.is_git_repo ? <Text style={textStyles.muted}>工作区不是 Git 仓库</Text> : undefined}
          {diff?.is_git_repo ? (
            <>
              <Text style={textStyles.muted}>
                分支：{diff.branch ?? "(detached)"} · {diff.files.length} 个文件变更
              </Text>
              {diff.files.map((file) => (
                <Pressable
                  key={`${file.path}:${file.staged}`}
                  style={styles.diffFile}
                  onPress={() => router.push({ pathname: "/workspace/file", params: { path: file.path } })}
                >
                  <Text style={styles.diffStatus}>{file.status}</Text>
                  <Text style={[textStyles.body, styles.name]} numberOfLines={1}>
                    {file.path}
                  </Text>
                  {file.staged ? <Text style={textStyles.muted}>已暂存</Text> : undefined}
                </Pressable>
              ))}
              {diff.diff ? (
                <ScrollView horizontal style={styles.code}>
                  <Text selectable style={styles.codeText}>
                    {diff.diff.split("\n").map((line, index) => (
                      <Text
                        key={index}
                        style={
                          line.startsWith("+") && !line.startsWith("+++")
                            ? { color: colors.success }
                            : line.startsWith("-") && !line.startsWith("---")
                              ? { color: colors.danger }
                              : line.startsWith("@@")
                                ? { color: colors.accent }
                                : undefined
                        }
                      >
                        {line}
                        {"\n"}
                      </Text>
                    ))}
                  </Text>
                </ScrollView>
              ) : undefined}
              {diff.truncated ? <Text style={textStyles.muted}>差异过长，已截断</Text> : undefined}
            </>
          ) : undefined}
        </ScrollView>
      )}
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.background },
  tabs: { flexDirection: "row", gap: spacing.sm, padding: spacing.md },
  tab: {
    paddingHorizontal: spacing.lg,
    paddingVertical: spacing.xs,
    borderRadius: radius.lg,
    borderWidth: 1,
    borderColor: colors.border,
  },
  tabActive: { backgroundColor: colors.accent, borderColor: colors.accent },
  tabText: { color: colors.foreground, fontSize: 14 },
  row: {
    flexDirection: "row",
    alignItems: "center",
    gap: spacing.sm,
    paddingHorizontal: spacing.lg,
    paddingVertical: spacing.md,
    borderBottomWidth: 1,
    borderBottomColor: colors.border,
  },
  icon: { color: colors.muted, width: 16, textAlign: "center" },
  name: { flex: 1 },
  empty: { textAlign: "center", marginTop: spacing.xl },
  diffContainer: { padding: spacing.md, gap: spacing.sm },
  diffFile: { flexDirection: "row", alignItems: "center", gap: spacing.sm, paddingVertical: spacing.xs },
  diffStatus: { fontFamily: mono, color: colors.accent, width: 28 },
  code: { backgroundColor: colors.input, borderRadius: radius.md, borderWidth: 1, borderColor: colors.border },
  codeText: { fontFamily: mono, fontSize: 12, lineHeight: 18, color: colors.foreground, padding: spacing.sm },
});
