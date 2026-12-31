import { ApiError } from "@multiclaw/client";
import { useEffect, useState } from "react";
import { KeyboardAvoidingView, Platform, Pressable, StyleSheet, Text, View } from "react-native";
import { SafeAreaView } from "react-native-safe-area-context";
import { Banner, Button, Field, textStyles } from "@/components/ui";
import { deviceInfo } from "@/services/device";
import { useAuth, useClient } from "@/stores/auth";
import { colors, spacing } from "@/theme";

const RESEND_SECONDS = 60;

export default function Login() {
  const { signIn, serverUrl, resetServer, email: savedEmail } = useAuth();
  const client = useClient();
  const [email, setEmail] = useState(savedEmail ?? "");
  const [code, setCode] = useState("");
  const [step, setStep] = useState<"email" | "code">("email");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [cooldown, setCooldown] = useState(0);

  useEffect(() => {
    if (cooldown <= 0) return;
    const timer = setTimeout(() => setCooldown((c) => c - 1), 1000);
    return () => clearTimeout(timer);
  }, [cooldown]);

  const sendCode = async () => {
    setBusy(true);
    setError(null);
    try {
      await client.auth.sendCode(email.trim().toLowerCase());
      setStep("code");
      setCooldown(RESEND_SECONDS);
    } catch (e) {
      setError(e instanceof ApiError && e.status === 429 ? "今日发送次数已达上限" : e instanceof Error ? e.message : "发送失败");
    } finally {
      setBusy(false);
    }
  };

  const verify = async () => {
    setBusy(true);
    setError(null);
    try {
      const normalized = email.trim().toLowerCase();
      const result = await client.auth.verify(normalized, code.trim(), deviceInfo());
      await signIn(result.access_token, result.email);
    } catch (e) {
      setError(e instanceof ApiError && e.status === 401 ? "验证码错误或已过期" : e instanceof Error ? e.message : "登录失败");
    } finally {
      setBusy(false);
    }
  };

  return (
    <SafeAreaView style={styles.screen}>
      <KeyboardAvoidingView behavior={Platform.OS === "ios" ? "padding" : undefined} style={styles.content}>
        <View style={{ gap: spacing.sm }}>
          <Text style={textStyles.title}>登录</Text>
          <Text style={textStyles.muted}>{serverUrl}</Text>
        </View>
        <Field
          value={email}
          onChangeText={setEmail}
          placeholder="邮箱"
          autoCapitalize="none"
          autoComplete="email"
          keyboardType="email-address"
          editable={step === "email"}
        />
        {step === "code" ? (
          <Field
            value={code}
            onChangeText={(v) => setCode(v.replace(/\D/g, "").slice(0, 6))}
            placeholder="6 位验证码"
            keyboardType="number-pad"
            autoComplete="one-time-code"
            textContentType="oneTimeCode"
            maxLength={6}
          />
        ) : null}
        {error ? <Banner tone="error" text={error} /> : null}
        {step === "email" ? (
          <Button title="发送验证码" onPress={() => void sendCode()} loading={busy} disabled={!email.includes("@")} />
        ) : (
          <View style={{ gap: spacing.sm }}>
            <Button title="登录" onPress={() => void verify()} loading={busy} disabled={code.length !== 6} />
            <Button
              title={cooldown > 0 ? `重新发送 (${cooldown}s)` : "重新发送"}
              variant="secondary"
              onPress={() => void sendCode()}
              disabled={cooldown > 0 || busy}
            />
            <Button title="更换邮箱" variant="ghost" onPress={() => setStep("email")} />
          </View>
        )}
        <Pressable onPress={() => void resetServer()} style={{ alignSelf: "center" }}>
          <Text style={textStyles.muted}>更换服务器</Text>
        </Pressable>
      </KeyboardAvoidingView>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.background },
  content: { flex: 1, justifyContent: "center", padding: spacing.xl, gap: spacing.md },
});
