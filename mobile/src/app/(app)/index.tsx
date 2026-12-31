import type { Session } from "@multiclaw/client";
import { FlashList } from "@shopify/flash-list";
import { Stack, router, useFocusEffect } from "expo-router";
import { useCallback, useState } from "react";
import { Pressable, RefreshControl, StyleSheet, Text, View } from "react-native";
import { SafeAreaView } from "react-native-safe-area-context";
import { Banner, Field, textStyles } from "@/components/ui";
import { useClient } from "@/stores/auth";
import { colors, spacing } from "@/theme";

export default function Sessions() {
  const client = useClient();
  const [sessions, setSessions] = useState<Session[]>([]);
  const [query, setQuery] = useState("");
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setRefreshing(true);
    try {
      setSessions(await client.sessions.list());
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载失败");
    } finally {
      setRefreshing(false);
    }
  }, [client]);

  useFocusEffect(
    useCallback(() => {
      void load();
    }, [load]),
  );

  const create = async () => {
    try {
      const session = await client.sessions.create();
      router.push({ pathname: "/chat/[sessionId]", params: { sessionId: session.id } });
    } catch (e) {
      setError(e instanceof Error ? e.message : "创建失败");
    }
  };

  const q = query.trim().toLowerCase();
  const visible = q ? sessions.filter((s) => s.title.toLowerCase().includes(q)) : sessions;

  return (
    <SafeAreaView style={styles.screen} edges={["bottom"]}>
      <Stack.Screen
        options={{
          headerLeft: () => (
            <Pressable accessibilityRole="button" onPress={() => router.push("/settings")} hitSlop={8}>
              <Text style={styles.headerAction}>设置</Text>
            </Pressable>
          ),
          headerRight: () => (
            <Pressable accessibilityRole="button" onPress={() => void create()} hitSlop={8}>
              <Text style={styles.headerAction}>新建</Text>
            </Pressable>
          ),
        }}
      />
      <View style={{ padding: spacing.md }}>
        <Field value={query} onChangeText={setQuery} placeholder="搜索会话" autoCapitalize="none" />
      </View>
      {error ? <Banner tone="error" text={error} onDismiss={() => setError(null)} /> : null}
      <FlashList
        data={visible}
        keyExtractor={(item) => item.id}
        refreshControl={<RefreshControl refreshing={refreshing} onRefresh={() => void load()} tintColor={colors.accent} />}
        ListEmptyComponent={!refreshing ? <Text style={[textStyles.muted, styles.empty]}>还没有会话，点右上角新建</Text> : null}
        renderItem={({ item }) => (
          <Pressable
            style={({ pressed }) => [styles.row, pressed && { backgroundColor: colors.elevated }]}
            onPress={() => router.push({ pathname: "/chat/[sessionId]", params: { sessionId: item.id, title: item.title } })}
          >
            <Text style={textStyles.body} numberOfLines={1}>
              {item.title || "未命名会话"}
            </Text>
            <Text style={textStyles.muted}>{new Date(item.updated_at).toLocaleString()}</Text>
          </Pressable>
        )}
      />
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.background },
  headerAction: { color: colors.accent, fontSize: 16 },
  row: { paddingHorizontal: spacing.lg, paddingVertical: spacing.md, borderBottomWidth: 1, borderBottomColor: colors.border, gap: 2 },
  empty: { textAlign: "center", marginTop: spacing.xl },
});
