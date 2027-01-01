import type { PushDevice, PushEvent } from "@multiclaw/client";
import { Stack } from "expo-router";
import { useCallback, useEffect, useState } from "react";
import { ScrollView, StyleSheet, Switch, Text, View } from "react-native";
import { SafeAreaView } from "react-native-safe-area-context";
import { Banner, Button, Card, textStyles } from "@/components/ui";
import { registerDeviceForPush } from "@/services/push";
import { writeItem } from "@/services/secure-storage";
import { useClient } from "@/stores/auth";
import { colors, spacing } from "@/theme";

const EVENT_OPTIONS: { key: PushEvent; title: string; subtitle: string }[] = [
  { key: "awaiting_user", title: "等待审批", subtitle: "工具执行需要你确认时提醒" },
  { key: "completed", title: "任务完成", subtitle: "后台任务正常结束时提醒" },
  { key: "failed", title: "任务失败", subtitle: "后台任务异常中断时提醒" },
  { key: "proactive_brief", title: "每日晨报", subtitle: "主动心跳每日简报生成时提醒" },
  { key: "proactive_alert", title: "主动提醒", subtitle: "待办到期或监控网页变化时提醒" },
];

export default function NotificationSettingsScreen() {
  const client = useClient();
  const [device, setDevice] = useState<PushDevice | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const fetchCurrent = useCallback(async () => {
    try {
      const current = await client.devices.current();
      setDevice(current);
      if (current) await writeItem("pushDeviceId", current.device_id);
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载通知配置失败");
    }
  }, [client]);

  useEffect(() => {
    // State updates run only after the awaited network call.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void fetchCurrent();
  }, [fetchCurrent]);

  const register = async () => {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const result = await registerDeviceForPush(client);
      if (result.status === "ok") {
        setDevice(result.device);
        setNotice("已开启本设备推送");
      } else {
        setNotice(result.reason);
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : "注册推送失败");
    } finally {
      setBusy(false);
    }
  };

  const toggleEnabled = async (enabled: boolean) => {
    if (!device) return;
    setBusy(true);
    setError(null);
    try {
      setDevice(await client.devices.update(device.device_id, { enabled }));
    } catch (e) {
      setError(e instanceof Error ? e.message : "更新失败");
    } finally {
      setBusy(false);
    }
  };

  const toggleEvent = async (event: PushEvent, checked: boolean) => {
    if (!device) return;
    const next = checked
      ? Array.from(new Set([...device.events, event]))
      : device.events.filter((item) => item !== event);
    setBusy(true);
    setError(null);
    try {
      setDevice(await client.devices.update(device.device_id, { events: next }));
    } catch (e) {
      setError(e instanceof Error ? e.message : "更新失败");
    } finally {
      setBusy(false);
    }
  };

  const unregister = async () => {
    if (!device) return;
    setBusy(true);
    setError(null);
    try {
      await client.devices.remove(device.device_id);
      await writeItem("pushDeviceId", null);
      setDevice(null);
      setNotice("已注销本设备推送");
    } catch (e) {
      setError(e instanceof Error ? e.message : "注销失败");
    } finally {
      setBusy(false);
    }
  };

  return (
    <SafeAreaView style={styles.screen} edges={["bottom"]}>
      <Stack.Screen options={{ title: "推送通知" }} />
      <ScrollView contentContainerStyle={styles.content}>
        {error ? <Banner tone="error" text={error} onDismiss={() => setError(null)} /> : null}
        {notice ? <Banner text={notice} onDismiss={() => setNotice(null)} /> : null}

        <Card>
          <Text style={textStyles.label}>推送隐私边界</Text>
          <Text style={textStyles.muted}>
            通知正文仅包含固定提示与会话/审批编号，不会携带代码、文件路径或对话内容；点击通知后在应用内安全拉取详情。
          </Text>
        </Card>

        {!device ? (
          <Card>
            <Text style={textStyles.body}>本设备尚未注册推送</Text>
            <Button title="开启推送通知" onPress={() => void register()} loading={busy} />
          </Card>
        ) : (
          <>
            <Card>
              <View style={styles.switchRow}>
                <View style={styles.flex}>
                  <Text style={textStyles.body}>接收推送</Text>
                  <Text style={textStyles.muted}>
                    {device.platform.toUpperCase()} · {device.provider}
                  </Text>
                </View>
                <Switch
                  value={device.enabled}
                  onValueChange={(v) => void toggleEnabled(v)}
                  disabled={busy}
                  trackColor={{ true: colors.accent }}
                />
              </View>
            </Card>

            <Card>
              <Text style={textStyles.label}>订阅事件</Text>
              {EVENT_OPTIONS.map((item) => (
                <View key={item.key} style={styles.switchRow}>
                  <View style={styles.flex}>
                    <Text style={textStyles.body}>{item.title}</Text>
                    <Text style={textStyles.muted}>{item.subtitle}</Text>
                  </View>
                  <Switch
                    value={device.events.includes(item.key)}
                    onValueChange={(v) => void toggleEvent(item.key, v)}
                    disabled={busy || !device.enabled}
                    trackColor={{ true: colors.accent }}
                  />
                </View>
              ))}
            </Card>

            <Button title="重新同步推送令牌" variant="secondary" onPress={() => void register()} disabled={busy} />
            <Button title="注销本设备推送" variant="danger" onPress={() => void unregister()} disabled={busy} />
          </>
        )}
      </ScrollView>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.background },
  content: { padding: spacing.md, gap: spacing.md },
  flex: { flex: 1 },
  switchRow: { flexDirection: "row", alignItems: "center", justifyContent: "space-between", gap: spacing.md },
});
