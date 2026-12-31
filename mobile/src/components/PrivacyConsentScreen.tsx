import { useState } from "react";
import { ScrollView, StyleSheet, Text, View } from "react-native";
import { SafeAreaView } from "react-native-safe-area-context";
import { Banner, Button, Card, textStyles } from "@/components/ui";
import { colors, spacing } from "@/theme";

export function PrivacyConsentScreen({ onAccept }: { onAccept: () => Promise<void> }) {
  const [declined, setDeclined] = useState(false);
  const [busy, setBusy] = useState(false);

  const accept = async () => {
    setBusy(true);
    try {
      await onAccept();
    } finally {
      setBusy(false);
    }
  };

  return (
    <SafeAreaView style={styles.screen}>
      <ScrollView contentContainerStyle={styles.content}>
        <Text style={textStyles.title}>用户协议与隐私政策</Text>
        <Text style={textStyles.muted}>使用 MultiClaw 前，请阅读并同意以下数据处理说明。</Text>

        <Card>
          <Text style={textStyles.label}>收集的信息与用途</Text>
          <Text style={textStyles.body}>
            1. 账号与登录信息：你输入的服务器地址、邮箱验证码登录凭据，以及设备名称与系统平台（iOS / Android），用于验证身份与管理多端登录会话。
          </Text>
          <Text style={textStyles.body}>
            2. 本地安全存储：访问令牌（Bearer Token）与应用锁偏好仅保存在系统钥匙串 / Keystore 中，不会上传第三方分析或广告平台。
          </Text>
          <Text style={textStyles.body}>
            3. 消息推送（可选）：仅在你同意本政策并开启通知权限后，才会初始化推送服务并向你连接的服务器注册推送令牌。推送内容不包含工作区路径、代码或对话原文。
          </Text>
        </Card>

        {declined ? (
          <Banner
            tone="error"
            text="未同意隐私政策前，应用不会连接服务器、采集设备信息或初始化推送服务。若需使用，请点击下方“同意并继续”。"
          />
        ) : null}

        <View style={styles.actions}>
          <Button title="同意并继续" onPress={() => void accept()} loading={busy} />
          <Button title="暂不同意" variant="secondary" onPress={() => setDeclined(true)} disabled={busy} />
        </View>
      </ScrollView>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.background },
  content: { flexGrow: 1, justifyContent: "center", padding: spacing.xl, gap: spacing.lg },
  actions: { gap: spacing.sm },
});
