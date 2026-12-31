import Constants from "expo-constants";
import { Stack } from "expo-router";
import { useState } from "react";
import { Alert, ScrollView, StyleSheet, Text, View } from "react-native";
import { SafeAreaView } from "react-native-safe-area-context";
import { Banner, Button, Card, Field, textStyles } from "@/components/ui";
import { useAuth, useClient } from "@/stores/auth";
import { colors, spacing } from "@/theme";

type DeletionStep = "idle" | "code-sent" | "submitting";

export default function SettingsScreen() {
  const { serverUrl, email, signOut, resetServer, replaceToken } = useAuth();
  const client = useClient();
  const [busy, setBusy] = useState(false);
  const [step, setStep] = useState<DeletionStep>("idle");
  const [code, setCode] = useState("");
  const [error, setError] = useState<string | null>(null);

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
  version: { textAlign: "center", marginTop: spacing.lg },
});
