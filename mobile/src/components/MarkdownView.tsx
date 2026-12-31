import * as Clipboard from "expo-clipboard";
import { memo, type ReactNode } from "react";
import { Pressable, ScrollView, StyleSheet, Text, View } from "react-native";
import { colors, mono, radius, spacing } from "@/theme";

type Block =
  | { kind: "code"; lang: string; text: string }
  | { kind: "heading"; level: number; text: string }
  | { kind: "list"; ordered: boolean; items: string[] }
  | { kind: "paragraph"; text: string };

/** Small block-level Markdown parser tuned for chat replies (code fences, headings, lists, paragraphs). */
export function parseBlocks(source: string): Block[] {
  const lines = source.replace(/\r\n/g, "\n").split("\n");
  const blocks: Block[] = [];
  let paragraph: string[] = [];
  const flush = () => {
    if (paragraph.length) blocks.push({ kind: "paragraph", text: paragraph.join("\n") });
    paragraph = [];
  };
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const fence = line.match(/^\s*```(\S*)/);
    if (fence) {
      flush();
      const code: string[] = [];
      i++;
      while (i < lines.length && !/^\s*```/.test(lines[i])) code.push(lines[i++]);
      blocks.push({ kind: "code", lang: fence[1], text: code.join("\n") });
      continue;
    }
    const heading = line.match(/^(#{1,6})\s+(.*)$/);
    if (heading) {
      flush();
      blocks.push({ kind: "heading", level: heading[1].length, text: heading[2] });
      continue;
    }
    const item = line.match(/^\s*([-*+]|\d+[.)])\s+(.*)$/);
    if (item) {
      flush();
      const ordered = /\d/.test(item[1]);
      const last = blocks[blocks.length - 1];
      if (last?.kind === "list" && last.ordered === ordered) last.items.push(item[2]);
      else blocks.push({ kind: "list", ordered, items: [item[2]] });
      continue;
    }
    if (!line.trim()) {
      flush();
      continue;
    }
    paragraph.push(line);
  }
  flush();
  return blocks;
}

function renderInline(text: string): ReactNode[] {
  const nodes: ReactNode[] = [];
  const pattern = /(`[^`]+`|\*\*[^*]+\*\*)/g;
  let last = 0;
  let match: RegExpExecArray | null;
  let key = 0;
  while ((match = pattern.exec(text))) {
    if (match.index > last) nodes.push(text.slice(last, match.index));
    const token = match[0];
    if (token.startsWith("`")) {
      nodes.push(
        <Text key={key++} style={styles.inlineCode}>
          {token.slice(1, -1)}
        </Text>,
      );
    } else {
      nodes.push(
        <Text key={key++} style={styles.bold}>
          {token.slice(2, -2)}
        </Text>,
      );
    }
    last = match.index + token.length;
  }
  if (last < text.length) nodes.push(text.slice(last));
  return nodes;
}

function CodeBlock({ lang, text }: { lang: string; text: string }) {
  return (
    <View style={styles.code}>
      <View style={styles.codeHeader}>
        <Text style={styles.codeLang}>{lang || "code"}</Text>
        <Pressable accessibilityRole="button" onPress={() => void Clipboard.setStringAsync(text)} hitSlop={8}>
          <Text style={styles.codeLang}>复制</Text>
        </Pressable>
      </View>
      <ScrollView horizontal showsHorizontalScrollIndicator={false}>
        <Text selectable style={styles.codeText}>
          {text}
        </Text>
      </ScrollView>
    </View>
  );
}

export const MarkdownView = memo(function MarkdownView({ text }: { text: string }) {
  return (
    <View style={{ gap: spacing.sm }}>
      {parseBlocks(text).map((block, index) => {
        switch (block.kind) {
          case "code":
            return <CodeBlock key={index} lang={block.lang} text={block.text} />;
          case "heading":
            return (
              <Text key={index} style={[styles.text, styles.heading, { fontSize: Math.max(15, 22 - block.level * 2) }]}>
                {renderInline(block.text)}
              </Text>
            );
          case "list":
            return (
              <View key={index} style={{ gap: 2 }}>
                {block.items.map((item, i) => (
                  <Text key={i} style={styles.text}>
                    {block.ordered ? `${i + 1}. ` : "• "}
                    {renderInline(item)}
                  </Text>
                ))}
              </View>
            );
          default:
            return (
              <Text key={index} selectable style={styles.text}>
                {renderInline(block.text)}
              </Text>
            );
        }
      })}
    </View>
  );
});

const styles = StyleSheet.create({
  text: { color: colors.foreground, fontSize: 15, lineHeight: 22 },
  heading: { fontWeight: "700" },
  bold: { fontWeight: "700" },
  inlineCode: { fontFamily: mono, backgroundColor: colors.elevated, color: colors.accent, fontSize: 13 },
  code: { borderRadius: radius.md, backgroundColor: colors.input, borderWidth: 1, borderColor: colors.border },
  codeHeader: {
    flexDirection: "row",
    justifyContent: "space-between",
    paddingHorizontal: spacing.sm,
    paddingVertical: spacing.xs,
    borderBottomWidth: 1,
    borderBottomColor: colors.border,
  },
  codeLang: { color: colors.muted, fontSize: 12 },
  codeText: { fontFamily: mono, color: colors.foreground, fontSize: 13, lineHeight: 19, padding: spacing.sm },
});
