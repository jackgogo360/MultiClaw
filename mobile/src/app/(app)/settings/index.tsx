import Constants from "expo-constants";
import { Stack, router } from "expo-router";
import { useEffect, useState } from "react";
import { Alert, ScrollView, StyleSheet, Switch, Text, View } from "react-native";
import { SafeAreaView } from "react-native-safe-area-context";
import { Banner, Button, Card, Field, textStyles } from "@/components/ui";
import { authenticateWithBiometrics, isBiometricsAvailable } from "@/services/biometrics";
import { useAuth, useClient } from "@/stores/auth";
import { colors, spacing } from "@/theme";

type DeletionStep = "idle" | "code-sent" | "submitting";

export default function SettingsScreen() {
  const { serverUrl, email, biometricEnabled, setBiometricEnabled, signOut, resetServer, replaceToken } = useAuth();
  const client = useClient();
  const [busy, setBusy] = useState(false);
  const [bioAvailable, setBioAvailable] = useState(false);
  const [step, setStep] = useState<DeletionStep>("idle");
  const [code, setCode] = useState("");
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    void isBiometricsAvailable().then(setBioAvailable);
  }, []);

  const run = async (task: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await task();
    } catch (e) {
      setError(e instanceof Error ? e.message : "操作失败");
    } finally {
      setBusy(false);
    }
  };

  const toggleBiometric = async (next: boolean) => {
    setError(null);
    if (next) {
      if (!bioAvailable) {
        setError("当前设备未录入面容或指纹识别，无法开启应用锁");
        return;
      }
      const verified = await authenticateWithBiometrics("验证身份以启用应用锁");
      if (!verified) return;
    }
    await setBiometricEnabled(next);
  };

  const confirmSignOut = () =>
    Alert.alert("退出登录", "将注销本设备的登录状态。", [
      { text: "取消", style: "cancel" },
      { text: "退出", style: "destructive", onPress: () => void run(() => signOut()) },
    ]);

  const confirmResetServer = () =>
    Alert.alert("更换服务器", "将退出当前账号并重新配置服务器地址。", [
      { text: "取消", style: "cancel" },
      {
        text: "继续",
        style: "destructive",
        onPress: () =>
          void run(async () => {
            await signOut();
            await resetServer();
          }),
      },
    ]);

  const sendDeletionCode = () =>
    run(async () => {
      if (!email) throw new Error("缺少账号邮箱，请重新登录");
      await client.auth.sendCode(email);
      setStep("code-sent");
    });

  const confirmDeletion = () =>
    Alert.alert("删除账号", "账号及其全部数据将被删除，此操作不可撤销。", [
      { text: "取消", style: "cancel" },
      {
        text: "删除",
        style: "destructive",
        onPress: () =>
          void run(async () => {
            if (!email) throw new Error("缺少账号邮箱，请重新登录");
            setStep("submitting");
            try {
              // Deletion requires a recent authentication; reauth refreshes iat on the same device session.
              const token = await client.auth.reauth(email, code.trim());
              await replaceToken(token.access_token);
              await client.account.requestDeletion();
            } catch (e) {
              setStep("code-sent");
              throw e;
            }
            await signOut({ remote: false });
          }),
      },
    ]);

  return (
    <SafeAreaView style={styles.screen} edges={["bottom"]}>
      <Stack.Screen options={{ title: "设置" }} />
      <ScrollView contentContainerStyle={styles.content} keyboardShouldPersistTaps="handled">
        {error ? <Banner tone="error" text={error} onDismiss={() => setError(null)} /> : null}

        <Card>
          <Text style={textStyles.label}>账号</Text>
          <Text style={textStyles.body}>{email ?? "未知"}</Text>
          <Text style={textStyles.label}>服务器</Text>
          <Text style={textStyles.body} selectable>
            {serverUrl ?? "未配置"}
          </Text>
        </Card>

        <View style={styles.group}>
          <Button title="推送通知" variant="secondary" onPress={() => router.push("/settings/notifications")} disabled={busy} />
          <Button title="知识库管理" variant="secondary" onPress={() => router.push("/knowledge")} disabled={busy} />
        </View>

        <Card>
          <View style={styles.switchRow}>
            <View style={styles.flex}>
              <Text style={textStyles.body}>面容 / 指纹应用锁</Text>
              <Text style={textStyles.muted}>
                {bioAvailable ? "切到后台再返回时需要验证身份" : "设备未开启系统生物识别"}
              </Text>
            </View>
            <Switch
              value={biometricEnabled}
              onValueChange={(v) => void toggleBiometric(v)}
              disabled={busy || (!bioAvailable && !biometricEnabled)}
              trackColor={{ true: colors.accent }}
            />
          </View>
        </Card>

        <View style={styles.group}>
          <Button title="退出登录" variant="secondary" onPress={confirmSignOut} disabled={busy} />
          <Button title="更换服务器" variant="secondary" onPress={confirmResetServer} disabled={busy} />
        </View>

        <Card tone="danger">
          <Text style={textStyles.label}>删除账号</Text>
          <Text style={textStyles.muted}>为确认身份，需要先向账号邮箱发送验证码。</Text>
          {step === "idle" ? (
            <Button title="发送验证码" variant="danger" onPress={() => void sendDeletionCode()} loading={busy} />
          ) : (
            <>
              <Field
                value={code}
                onChangeText={setCode}
                placeholder="邮箱验证码"
                keyboardType="number-pad"
                autoComplete="one-time-code"
                textContentType="oneTimeCode"
              />
              <Button
                title="确认删除账号"
                variant="danger"
                onPress={confirmDeletion}
                disabled={!code.trim()}
                loading={busy || step === "submitting"}
              />
            </>
          )}
        </Card>

        <Text style={[textStyles.muted, styles.version]}>
          MultiClaw {Constants.expoConfig?.version ?? ""}
        </Text>
      </ScrollView>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.background },
  content: { padding: spacing.md, gap: spacing.md },
  group: { gap: spacing.sm },
  flex: { flex: 1 },
  switchRow: { flexDirection: "row", alignItems: "center", justifyContent: "space-between", gap: spacing.md },
  version: { textAlign: "center", marginTop: spacing.lg },
});
