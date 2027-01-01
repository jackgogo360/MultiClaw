import * as Notifications from "expo-notifications";
import { Stack, router } from "expo-router";
import { StatusBar } from "expo-status-bar";
import { useEffect, useRef } from "react";
import { ActivityIndicator, View } from "react-native";
import { SafeAreaProvider } from "react-native-safe-area-context";
import { BiometricLockScreen } from "@/components/BiometricLockScreen";
import { PrivacyConsentScreen } from "@/components/PrivacyConsentScreen";
import { extractPushRoute, registerDeviceForPush } from "@/services/push";
import { AuthProvider, useAuth } from "@/stores/auth";
import { colors } from "@/theme";

function RootNavigator() {
  const { status, client, privacyAccepted, acceptPrivacy, locked, unlock, signOut } = useAuth();
  const registeredForSessionRef = useRef<string | null>(null);
  const handledNotificationIdRef = useRef<string | null>(null);

  useEffect(() => {
    if (!privacyAccepted || status !== "signed-in" || !client) {
      registeredForSessionRef.current = null;
      return;
    }
    const key = `${client ? "1" : "0"}:${status}`;
    if (registeredForSessionRef.current === key) return;
    registeredForSessionRef.current = key;
    void registerDeviceForPush(client).catch(() => undefined);
  }, [privacyAccepted, status, client]);

  useEffect(() => {
    if (!privacyAccepted || status !== "signed-in" || locked) return;

    const navigate = (response: Notifications.NotificationResponse | null) => {
      if (!response) return;
      const id = response.notification.request.identifier;
      if (handledNotificationIdRef.current === id) return;
      const target = extractPushRoute(response.notification.request.content.data);
      if (!target) return;
      handledNotificationIdRef.current = id;
      if (target.kind === "alert") {
        router.push({
          pathname: "/alerts/[alertId]",
          params: { alertId: target.alertId },
        });
        return;
      }
      router.push({
        pathname: "/chat/[sessionId]",
        params: target.approvalId
          ? { sessionId: target.sessionId, approvalId: target.approvalId }
          : { sessionId: target.sessionId },
      });
    };

    void Notifications.getLastNotificationResponseAsync().then(navigate).catch(() => undefined);
    const sub = Notifications.addNotificationResponseReceivedListener(navigate);
    return () => sub.remove();
  }, [privacyAccepted, status, locked]);

  if (status === "loading") {
    return (
      <View style={{ flex: 1, backgroundColor: colors.background, alignItems: "center", justifyContent: "center" }}>
        <ActivityIndicator color={colors.accent} />
      </View>
    );
  }

  if (!privacyAccepted) {
    return <PrivacyConsentScreen onAccept={acceptPrivacy} />;
  }

  if (status === "signed-in" && locked) {
    return <BiometricLockScreen onUnlock={unlock} onSignOut={() => signOut()} />;
  }

  return (
    <Stack
      screenOptions={{
        headerShown: false,
        contentStyle: { backgroundColor: colors.background },
      }}
    >
      <Stack.Protected guard={status === "needs-server"}>
        <Stack.Screen name="server-setup" />
      </Stack.Protected>
      <Stack.Protected guard={status === "signed-out"}>
        <Stack.Screen name="login" />
      </Stack.Protected>
      <Stack.Protected guard={status === "signed-in"}>
        <Stack.Screen name="(app)" />
      </Stack.Protected>
    </Stack>
  );
}

export default function RootLayout() {
  return (
    <SafeAreaProvider>
      <AuthProvider>
        <StatusBar style="light" />
        <RootNavigator />
      </AuthProvider>
    </SafeAreaProvider>
  );
}
