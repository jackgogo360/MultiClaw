import { Stack } from "expo-router";
import { colors } from "@/theme";

export default function AppLayout() {
  return (
    <Stack
      screenOptions={{
        headerStyle: { backgroundColor: colors.surface },
        headerTintColor: colors.foreground,
        headerTitleStyle: { color: colors.foreground },
        contentStyle: { backgroundColor: colors.background },
      }}
    >
      <Stack.Screen name="index" options={{ title: "会话" }} />
      <Stack.Screen name="chat/[sessionId]" options={{ title: "" }} />
      <Stack.Screen name="tasks/[sessionId]" options={{ title: "任务", presentation: "modal" }} />
      <Stack.Screen name="workspace/index" options={{ title: "工作区", presentation: "modal" }} />
      <Stack.Screen name="workspace/file" options={{ title: "文件" }} />
      <Stack.Screen name="knowledge/index" options={{ title: "知识库" }} />
      <Stack.Screen name="settings/index" options={{ title: "设置" }} />
      <Stack.Screen name="settings/notifications" options={{ title: "推送通知" }} />
      <Stack.Screen name="alerts/index" options={{ title: "主动收件箱" }} />
      <Stack.Screen name="alerts/[alertId]" options={{ title: "主动提醒" }} />
    </Stack>
  );
}
