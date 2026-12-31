import * as SecureStore from "expo-secure-store";

// Keychain (iOS) / Keystore-backed storage (Android). Never use AsyncStorage for tokens.
const KEYS = {
  serverUrl: "multiclaw.serverUrl",
  token: "multiclaw.accessToken",
  email: "multiclaw.email",
  privacyAccepted: "multiclaw.privacyAccepted",
  biometricLock: "multiclaw.biometricLock",
  pushDeviceId: "multiclaw.pushDeviceId",
} as const;

export type StoredKey = keyof typeof KEYS;

export async function readItem(key: StoredKey): Promise<string | null> {
  return SecureStore.getItemAsync(KEYS[key]);
}

export async function writeItem(key: StoredKey, value: string | null): Promise<void> {
  if (value === null) await SecureStore.deleteItemAsync(KEYS[key]);
  else await SecureStore.setItemAsync(KEYS[key], value);
}
