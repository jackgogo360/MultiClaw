import type { ExpoConfig } from "expo/config";

// Production builds only allow https servers; the development profile may
// talk to a LAN http backend (see eas.json APP_VARIANT).
const isDev = process.env.APP_VARIANT === "development";

const config: ExpoConfig = {
  name: isDev ? "MultiClaw Dev" : "MultiClaw",
  slug: "multiclaw",
  version: "0.1.0",
  orientation: "portrait",
  icon: "./assets/icon.png",
  scheme: "multiclaw",
  userInterfaceStyle: "dark",
  ios: {
    bundleIdentifier: isDev ? "com.multiclaw.app.dev" : "com.multiclaw.app",
    supportsTablet: false,
    infoPlist: {
      ITSAppUsesNonExemptEncryption: false,
      NSFaceIDUsageDescription: "允许 MultiClaw 使用面容 ID 解锁应用并保护本地会话",
      ...(isDev ? { NSAppTransportSecurity: { NSAllowsLocalNetworking: true } } : {}),
    },
  },
  android: {
    package: isDev ? "com.multiclaw.app.dev" : "com.multiclaw.app",
    adaptiveIcon: {
      backgroundColor: "#1a1a1c",
      foregroundImage: "./assets/android-icon-foreground.png",
      backgroundImage: "./assets/android-icon-background.png",
      monochromeImage: "./assets/android-icon-monochrome.png",
    },
    predictiveBackGestureEnabled: false,
  },
  web: { favicon: "./assets/favicon.png" },
  plugins: [
    "expo-router",
    "expo-secure-store",
    ["expo-notifications", { color: "#d4a853" }],
    ["expo-local-authentication", { faceIDPermission: "允许 MultiClaw 使用面容 ID 解锁应用并保护本地会话" }],
    "expo-document-picker",
    ["expo-build-properties", { android: { usesCleartextTraffic: isDev } }],
  ],
  experiments: { typedRoutes: true },
  extra: {
    allowInsecureHttp: isDev,
    defaultServerUrl: process.env.EXPO_PUBLIC_DEFAULT_SERVER_URL ?? "",
  },
};

export default config;
