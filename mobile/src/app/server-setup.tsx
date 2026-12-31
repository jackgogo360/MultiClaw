import { useState } from "react";
import { KeyboardAvoidingView, Platform, StyleSheet, Text, View } from "react-native";
import { SafeAreaView } from "react-native-safe-area-context";
import { createClient } from "@multiclaw/client";
import { Banner, Button, Field, textStyles } from "@/components/ui";
import { apiBase, defaultServerUrl, normalizeServerUrl } from "@/services/server-url";
import { useAuth } from "@/stores/auth";
import { colors, spacing } from "@/theme";

const SUPPORTED_API = "0.1.0";

export default function ServerSetup() {
  const { setServer } = useAuth();
  const [input, setInput] = useState(defaultServerUrl);
  const [error, setError] = useState<string | null>(null);
  const [checking, setChecking] = useState(false);

  const connect = async () => {
    setError(null);
    setChecking(true);
    try {
      const url = normalizeServerUrl(input);
      const info = await createClient({ baseUrl: apiBase(url) }).bootstrap();
      if (!info.auth_modes.includes("mobile_email_code")) throw new Error("该服务器未开启移动端登录");
      if (info.api_version !== SUPPORTED_API) throw new Error(`服务器 API 版本 ${info.api_version} 与本应用不兼容`);
      await setServer(url);
    } catch (e) {
      setError(e instanceof Error ? e.message : "无法连接服务器");
    } finally {
      setChecking(false);
    }
  };

  return (
    <SafeAreaView style={styles.screen}>
      <KeyboardAvoidingView behavior={Platform.OS === "ios" ? "padding" : undefined} style={styles.content}>
        <View style={{ gap: spacing.sm }}>
          <Text style={textStyles.title}>连接 MultiClaw</Text>
          <Text style={textStyles.muted}>输入你的 MultiClaw 服务器地址，例如 claw.example.com</Text>
        </View>
        <Field
          value={input}
          onChangeText={setInput}
          placeholder="https://"
          autoCapitalize="none"
          autoCorrect={false}
          keyboardType="url"
          returnKeyType="go"
          onSubmitEditing={() => void connect()}
        />
        {error ? <Banner tone="error" text={error} /> : null}
        <Button title="连接" onPress={() => void connect()} loading={checking} disabled={!input.trim()} />
      </KeyboardAvoidingView>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.background },
  content: { flex: 1, justifyContent: "center", padding: spacing.xl, gap: spacing.lg },
});
