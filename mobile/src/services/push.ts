import { ApiError, type MultiClawClient, type PushDevice, type PushEvent } from "@multiclaw/client";
import Constants from "expo-constants";
import * as Device from "expo-device";
import {
  AndroidImportance,
  getExpoPushTokenAsync,
  getPermissionsAsync,
  requestPermissionsAsync,
  setNotificationChannelAsync,
  setNotificationHandler,
} from "expo-notifications";
import { Platform } from "react-native";
import { readItem, writeItem } from "./secure-storage";

let handlerConfigured = false;

/** Configure foreground presentation lazily after privacy consent has been granted. */
export function ensureNotificationHandler(): void {
  if (handlerConfigured) return;
  handlerConfigured = true;
  setNotificationHandler({
    handleNotification: async () => ({
      shouldPlaySound: true,
      shouldSetBadge: false,
      shouldShowBanner: true,
      shouldShowList: true,
    }),
  });
}

export type PushRouteTarget =
  | { kind: "session"; sessionId: string; approvalId?: string }
  | { kind: "alert"; alertId: string };

export function extractPushRoute(data: unknown): PushRouteTarget | null {
  if (!data || typeof data !== "object") return null;
  const record = data as Record<string, unknown>;
  const alertIdRaw = typeof record.alert_id === "string" ? record.alert_id.trim() : "";
  const deepLinkRaw = typeof record.deep_link === "string" ? record.deep_link.trim() : "";
  let alertId = alertIdRaw;
  if (!alertId && deepLinkRaw.startsWith("multiclaw://alerts/")) {
    alertId = deepLinkRaw.slice("multiclaw://alerts/".length).split(/[/?#]/)[0]?.trim() ?? "";
  }
  if (alertId) {
    return { kind: "alert", alertId };
  }
  const sessionId = typeof record.session_id === "string" ? record.session_id.trim() : "";
  if (!sessionId) return null;
  const approvalId = typeof record.approval_id === "string" ? record.approval_id.trim() : "";
  return approvalId
    ? { kind: "session", sessionId, approvalId }
    : { kind: "session", sessionId };
}

function resolveEasProjectId(): string | undefined {
  const fromExtra = (Constants.expoConfig?.extra as { eas?: { projectId?: string } } | undefined)?.eas?.projectId;
  const fromEas = (Constants as unknown as { easConfig?: { projectId?: string } }).easConfig?.projectId;
  return fromExtra || fromEas || undefined;
}

export type RegisterPushResult =
  | { status: "ok"; device: PushDevice }
  | { status: "unsupported" | "denied" | "server-disabled" | "missing-project-id"; reason: string };

export async function registerDeviceForPush(
  client: MultiClawClient,
  events?: PushEvent[],
): Promise<RegisterPushResult> {
  ensureNotificationHandler();

  if (Platform.OS === "android") {
    await setNotificationChannelAsync("default", {
      name: "任务与审批通知",
      importance: AndroidImportance.HIGH,
      vibrationPattern: [0, 200, 150, 200],
      lightColor: "#d4a853",
    });
  }

  if (!Device.isDevice) {
    return { status: "unsupported", reason: "模拟器不支持接收远程推送，请在真机上测试" };
  }

  const existing = await getPermissionsAsync();
  let finalStatus = existing.status;
  if (finalStatus !== "granted") {
    const requested = await requestPermissionsAsync();
    finalStatus = requested.status;
  }
  if (finalStatus !== "granted") {
    return { status: "denied", reason: "未授予系统通知权限，请在系统设置中开启" };
  }

  const projectId = resolveEasProjectId();
  if (!projectId) {
    return { status: "missing-project-id", reason: "缺少 EAS Project ID，需通过 eas init 配置后再注册推送" };
  }

  const tokenResult = await getExpoPushTokenAsync({ projectId });
  try {
    const device = await client.devices.register(tokenResult.data, events);
    await writeItem("pushDeviceId", device.device_id);
    return { status: "ok", device };
  } catch (error) {
    if (error instanceof ApiError && error.status === 503) {
      return { status: "server-disabled", reason: "当前服务器未启用移动端推送" };
    }
    throw error;
  }
}

export async function unregisterDevicePush(client: MultiClawClient): Promise<void> {
  const deviceId = await readItem("pushDeviceId");
  await writeItem("pushDeviceId", null);
  if (!deviceId) return;
  await client.devices.remove(deviceId).catch(() => undefined);
}
