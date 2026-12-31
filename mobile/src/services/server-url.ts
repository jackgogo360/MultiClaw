import Constants from "expo-constants";

const allowInsecureHttp = Boolean(Constants.expoConfig?.extra?.allowInsecureHttp);

export const defaultServerUrl: string = String(Constants.expoConfig?.extra?.defaultServerUrl ?? "");

/**
 * Normalize a user-entered server origin. Production builds only accept https;
 * the development variant may use plain http for a LAN backend.
 */
export function normalizeServerUrl(input: string): string {
  let value = input.trim();
  if (!value) throw new Error("请输入服务器地址");
  if (!/^[a-z]+:\/\//i.test(value)) value = `https://${value}`;
  let url: URL;
  try {
    url = new URL(value);
  } catch {
    throw new Error("服务器地址格式不正确");
  }
  if (url.protocol !== "https:" && !(allowInsecureHttp && url.protocol === "http:")) {
    throw new Error("仅支持 https:// 服务器");
  }
  return `${url.protocol}//${url.host}`;
}

export function apiBase(serverUrl: string): string {
  return `${serverUrl}/api`;
}
