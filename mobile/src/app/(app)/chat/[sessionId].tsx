import type { UiMessage } from "@multiclaw/client";
import { FlashList, type FlashListRef } from "@shopify/flash-list";
import { Stack, router, useLocalSearchParams } from "expo-router";
import { useCallback, useRef, useState } from "react";
import {
  ActivityIndicator,
  KeyboardAvoidingView,
  Platform,
  Pressable,
  ScrollView,
  StyleSheet,
  Text,
  View,
  type NativeScrollEvent,
  type NativeSyntheticEvent,
} from "react-native";
import { SafeAreaView } from "react-native-safe-area-context";
import { ApprovalCard } from "@/components/ApprovalCard";
import { MessageBubble } from "@/components/MessageBubble";
import { Banner, Button, Field, textStyles } from "@/components/ui";
import { useChatSession } from "@/hooks/useChatSession";
import { colors, spacing } from "@/theme";

export default function ChatScreen() {
  const { sessionId, title, approvalId } = useLocalSearchParams<{
    sessionId: string;
    title?: string;
    approvalId?: string;
  }>();
  const chat = useChatSession(sessionId);
  const [draft, setDraft] = useState("");
  const [sending, setSending] = useState(false);
  const listRef = useRef<FlashListRef<UiMessage>>(null);
  const atBottomRef = useRef(true);

  const busy = chat.streaming || chat.runId !== null;
  const targetApprovalFound = approvalId ? chat.approvals.some((a) => a.approval_id === approvalId) : true;
  const orderedApprovals = approvalId
    ? [...chat.approvals].sort((a, b) => (a.approval_id === approvalId ? -1 : b.approval_id === approvalId ? 1 : 0))
    : chat.approvals;

  const onScroll = useCallback((event: NativeSyntheticEvent<NativeScrollEvent>) => {
    const { contentOffset, contentSize, layoutMeasurement } = event.nativeEvent;
    atBottomRef.current = contentSize.height - contentOffset.y - layoutMeasurement.height < 80;
  }, []);

  const submit = async () => {
    const text = draft.trim();
    if (!text || sending) return;
    setSending(true);
    setDraft("");
    atBottomRef.current = true;
    try {
      // While a run is active, extra input is delivered as a steering instruction.
      if (busy && chat.runId) await chat.steer(text);
      else await chat.send(text);
    } finally {
      setSending(false);
    }
  };

  return (
    <SafeAreaView style={styles.screen} edges={["bottom"]}>
      <Stack.Screen
        options={{
          title: title || "会话",
          headerRight: () => (
            <View style={styles.headerActions}>
              <Pressable
                accessibilityRole="button"
                hitSlop={8}
                onPress={() => router.push({ pathname: "/tasks/[sessionId]", params: { sessionId } })}
              >
                <Text style={styles.headerAction}>任务</Text>
              </Pressable>
              <Pressable accessibilityRole="button" hitSlop={8} onPress={() => router.push("/workspace")}>
                <Text style={styles.headerAction}>工作区</Text>
              </Pressable>
            </View>
          ),
        }}
      />
      <KeyboardAvoidingView
        style={styles.flex}
        behavior={Platform.OS === "ios" ? "padding" : undefined}
        keyboardVerticalOffset={Platform.OS === "ios" ? 100 : 0}
      >
        {chat.error ? <Banner tone="error" text={chat.error} onDismiss={chat.clearNotice} /> : null}
        {chat.notice ? <Banner text={chat.notice} onDismiss={chat.clearNotice} /> : null}
        {!chat.loading && approvalId && !targetApprovalFound ? (
          <Banner text="该审批请求已被处理或已失效" />
        ) : null}
        {chat.loading ? (
          <View style={styles.center}>
            <ActivityIndicator color={colors.accent} />
          </View>
        ) : (
          <FlashList
            ref={listRef}
            data={chat.messages}
            keyExtractor={(item) => item.id}
            onScroll={onScroll}
            scrollEventThrottle={64}
            keyboardDismissMode="interactive"
            contentContainerStyle={styles.listContent}
            onContentSizeChange={() => {
              if (atBottomRef.current) listRef.current?.scrollToEnd({ animated: false });
            }}
            ListEmptyComponent={<Text style={[textStyles.muted, styles.empty]}>发送一条消息开始对话</Text>}
            renderItem={({ item }) => (
              <MessageBubble message={item} plans={chat.plans} onPlanDecision={chat.decidePlan} />
            )}
          />
        )}
        {orderedApprovals.length > 0 ? (
          <ScrollView style={styles.approvals} contentContainerStyle={styles.approvalsContent}>
            {orderedApprovals.map((approval) => (
              <ApprovalCard
                key={approval.approval_id}
                approval={approval}
                highlighted={approval.approval_id === approvalId}
                onDecide={(approved, scope) => chat.decideApproval(approval, approved, scope)}
              />
            ))}
          </ScrollView>
        ) : null}
        <View style={styles.composer}>
          {busy ? (
            <View style={styles.statusRow}>
              <ActivityIndicator size="small" color={colors.accent} />
              <Text style={[textStyles.muted, styles.flex]}>运行中，输入内容将作为补充指令</Text>
              <Button title="停止" variant="danger" onPress={() => void chat.cancel()} style={styles.stop} />
            </View>
          ) : null}
          <View style={styles.inputRow}>
            <Field
              value={draft}
              onChangeText={setDraft}
              placeholder={busy ? "补充指令…" : "输入消息…"}
              multiline
              style={styles.input}
            />
            <Button
              title={busy ? "补充" : "发送"}
              onPress={() => void submit()}
              disabled={!draft.trim() || (busy && !chat.runId)}
              loading={sending}
              style={styles.send}
            />
          </View>
        </View>
      </KeyboardAvoidingView>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.background },
  flex: { flex: 1 },
  center: { flex: 1, alignItems: "center", justifyContent: "center" },
  headerActions: { flexDirection: "row", gap: spacing.lg },
  headerAction: { color: colors.accent, fontSize: 16 },
  listContent: { paddingVertical: spacing.sm },
  empty: { textAlign: "center", marginTop: spacing.xl },
  approvals: { maxHeight: 320, borderTopWidth: 1, borderTopColor: colors.border },
  approvalsContent: { padding: spacing.sm, gap: spacing.sm },
  composer: {
    borderTopWidth: 1,
    borderTopColor: colors.border,
    padding: spacing.sm,
    gap: spacing.sm,
    backgroundColor: colors.surface,
  },
  statusRow: { flexDirection: "row", alignItems: "center", gap: spacing.sm },
  stop: { paddingVertical: spacing.xs, minHeight: 32 },
  inputRow: { flexDirection: "row", alignItems: "flex-end", gap: spacing.sm },
  input: { flex: 1, maxHeight: 140 },
  send: { minWidth: 64 },
});
