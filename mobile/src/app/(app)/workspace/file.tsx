import type { WorkspaceFileContent } from "@multiclaw/client";
import * as Clipboard from "expo-clipboard";
import { Stack, useLocalSearchParams } from "expo-router";
import { useEffect, useState } from "react";
import { ActivityIndicator, Pressable, ScrollView, StyleSheet, Text, View } from "react-native";
import { SafeAreaView } from "react-native-safe-area-context";
import { Banner, textStyles } from "@/components/ui";
import { useClient } from "@/stores/auth";
import { colors, mono, spacing } from "@/theme";

export default function WorkspaceFileScreen() {
  const { path } = useLocalSearchParams<{ path: string }>();
  const client = useClient();
  const [file, setFile] = useState<WorkspaceFileContent | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    let cancelled = false;
    client.workspace
      .readFile(path)
      .then((result) => {
        if (!cancelled) setFile(result);
      })
      .catch((e: unknown) => {
        if (!cancelled) setError(e instanceof Error ? e.message : "读取失败");
      });
    return () => {
      cancelled = true;
    };
  }, [client, path]);

  const lines = file ? file.content.split("\n") : [];
  const firstLine = file?.start_line ?? 1;
  const gutterWidth = String(firstLine + lines.length).length * 8 + spacing.sm;

  const copy = async () => {
    if (!file) return;
    await Clipboard.setStringAsync(file.content);
    setCopied(true);
    setTimeout(() => setCopied(false), 1500);
  };

  return (
    <SafeAreaView style={styles.screen} edges={["bottom"]}>
      <Stack.Screen
        options={{
          title: path.split("/").pop() ?? path,
          headerRight: () =>
            file ? (
              <Pressable accessibilityRole="button" hitSlop={8} onPress={() => void copy()}>
                <Text style={styles.headerAction}>{copied ? "已复制" : "复制"}</Text>
              </Pressable>
            ) : null,
        }}
      />
      {error ? <Banner tone="error" text={error} /> : null}
      {!file && !error ? <ActivityIndicator style={styles.loading} color={colors.accent} /> : null}
      {file ? (
        <>
          <Text style={[textStyles.muted, styles.meta]} numberOfLines={1}>
            {file.path} · {file.size} B
            {file.total_lines != null && file.end_line != null && file.end_line < file.total_lines
              ? ` · 仅显示前 ${file.end_line} / ${file.total_lines} 行`
              : ""}
          </Text>
          <ScrollView style={styles.flex}>
            <ScrollView horizontal>
              <View style={styles.code}>
                <View style={{ width: gutterWidth }}>
                  {lines.map((_, index) => (
                    <Text key={index} style={[styles.codeText, styles.gutter]}>
                      {firstLine + index}
                    </Text>
                  ))}
                </View>
                <Text selectable style={styles.codeText}>
                  {file.content}
                </Text>
              </View>
            </ScrollView>
          </ScrollView>
        </>
      ) : null}
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.background },
  flex: { flex: 1 },
  loading: { marginTop: spacing.xl },
  headerAction: { color: colors.accent, fontSize: 16 },
  meta: { paddingHorizontal: spacing.md, paddingVertical: spacing.sm },
  code: { flexDirection: "row", padding: spacing.sm, gap: spacing.sm },
  codeText: { fontFamily: mono, fontSize: 12, lineHeight: 18, color: colors.foreground },
  gutter: { color: colors.muted, textAlign: "right" },
});
