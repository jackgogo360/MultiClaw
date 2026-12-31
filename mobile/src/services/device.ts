import * as Device from "expo-device";
import { Platform } from "react-native";
import type { MobilePlatform } from "@multiclaw/client";

export function deviceInfo(): { name: string; platform: MobilePlatform } {
  const name = (Device.deviceName || Device.modelName || "Mobile device").slice(0, 128);
  return { name, platform: Platform.OS === "ios" ? "ios" : "android" };
}
