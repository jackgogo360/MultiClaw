import type { ReactNode } from "react";
import { ActivityIndicator, Pressable, StyleSheet, Text, TextInput, View, type TextInputProps, type ViewStyle } from "react-native";
import { colors, radius, spacing } from "@/theme";

type Variant = "primary" | "secondary" | "danger" | "ghost";

export function Button({
  title,
  onPress,
  variant = "primary",
  disabled,
  loading,
  style,
}: {
  title: string;
  onPress: () => void;
  variant?: Variant;
  disabled?: boolean;
  loading?: boolean;
  style?: ViewStyle;
}) {
  const inactive = disabled || loading;
  return (
    <Pressable
      accessibilityRole="button"
      accessibilityState={{ disabled: inactive }}
      onPress={onPress}
      disabled={inactive}
      style={({ pressed }) => [styles.button, buttonVariants[variant], (pressed || inactive) && { opacity: 0.6 }, style]}
    >
      {loading ? (
        <ActivityIndicator color={variant === "primary" ? colors.background : colors.foreground} />
      ) : (
        <Text style={[styles.buttonText, variant === "primary" && { color: colors.background }]}>{title}</Text>
      )}
    </Pressable>
  );
}

export function Field(props: TextInputProps) {
  return <TextInput placeholderTextColor={colors.muted} {...props} style={[styles.input, props.style]} />;
}

export function Card({ children, tone, style }: { children: ReactNode; tone?: "accent" | "danger"; style?: ViewStyle }) {
  return (
    <View
      style={[
        styles.card,
        tone === "accent" && { borderColor: colors.accent },
        tone === "danger" && { borderColor: colors.danger },
        style,
      ]}
    >
      {children}
    </View>
  );
}

export function Banner({ text, tone = "info", onDismiss }: { text: string; tone?: "info" | "error"; onDismiss?: () => void }) {
  return (
    <Pressable onPress={onDismiss} style={[styles.banner, tone === "error" && { borderColor: colors.danger }]}>
      <Text style={[styles.bannerText, tone === "error" && { color: colors.danger }]}>{text}</Text>
    </Pressable>
  );
}

export const textStyles = StyleSheet.create({
  title: { color: colors.foreground, fontSize: 22, fontWeight: "700" },
  body: { color: colors.foreground, fontSize: 15, lineHeight: 22 },
  muted: { color: colors.muted, fontSize: 13 },
  label: { color: colors.muted, fontSize: 12, fontWeight: "600", textTransform: "uppercase" },
});

const buttonVariants = StyleSheet.create({
  primary: { backgroundColor: colors.accent },
  secondary: { backgroundColor: colors.elevated, borderColor: colors.border, borderWidth: 1 },
  danger: { backgroundColor: colors.elevated, borderColor: colors.danger, borderWidth: 1 },
  ghost: { backgroundColor: "transparent" },
});

const styles = StyleSheet.create({
  button: {
    minHeight: 44,
    paddingHorizontal: spacing.lg,
    borderRadius: radius.md,
    alignItems: "center",
    justifyContent: "center",
  },
  buttonText: { color: colors.foreground, fontSize: 15, fontWeight: "600" },
  input: {
    minHeight: 44,
    borderRadius: radius.md,
    borderWidth: 1,
    borderColor: colors.border,
    backgroundColor: colors.input,
    color: colors.foreground,
    paddingHorizontal: spacing.md,
    fontSize: 16,
  },
  card: {
    borderRadius: radius.lg,
    borderWidth: 1,
    borderColor: colors.border,
    backgroundColor: colors.surface,
    padding: spacing.md,
    gap: spacing.sm,
  },
  banner: {
    marginHorizontal: spacing.md,
    marginVertical: spacing.xs,
    padding: spacing.sm,
    borderRadius: radius.md,
    borderWidth: 1,
    borderColor: colors.border,
    backgroundColor: colors.elevated,
  },
  bannerText: { color: colors.foreground, fontSize: 13 },
});
