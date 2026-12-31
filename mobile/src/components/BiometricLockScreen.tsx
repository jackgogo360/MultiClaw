import { useEffect, useState } from "react";
import { StyleSheet, Text, View } from "react-native";
import { SafeAreaView } from "react-native-safe-area-context";
import { Banner, Button, textStyles } from "@/components/ui";
import { colors, spacing } from "@/theme";

export function BiometricLockScreen({
  onUnlock,
  onSignOut,
}: {
  onUnlock: () => Promise<boolean>;
  onSignOut: () => Promise<void>;
}) {
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);

  const attempt = async () => {
    setBusy(true);
    setFailed(false);
    try {
      const ok = await onUnlock();
      if (!ok) setFailed(true);
    } finally {
      setBusy(false);
    }
  };

  useEffect(() => {
    void onUnlock();
  }, [onUnlock]);

  return (
    <SafeAreaView style={styles.screen}>
      <View style={styles.content}>
        <Text style={textStyles.title}>MultiClaw 已锁定</Text>
        <Text style={textStyles.muted}>请完成面容 ID、指纹或设备密码验证以继续。</Text>
        {failed ? <Banner tone="error" text="身份验证未通过，请重试" /> : null}
        <View style={styles.actions}>
          <Button title="解锁应用" onPress={() => void attempt()} loading={busy} />
          <Button title="退出当前账号" variant="ghost" onPress={() => void onSignOut()} disabled={busy} />
        </View>
      </View>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.background },
  content: { flex: 1, justifyContent: "center", padding: spacing.xl, gap: spacing.lg },
  actions: { gap: spacing.sm },
});
