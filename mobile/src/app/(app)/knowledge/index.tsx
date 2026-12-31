import type { KnowledgeCollection, KnowledgeDocument } from "@multiclaw/client";
import * as DocumentPicker from "expo-document-picker";
import { Stack } from "expo-router";
import { useCallback, useEffect, useState } from "react";
import { Alert, Pressable, RefreshControl, ScrollView, StyleSheet, Text, View } from "react-native";
import { SafeAreaView } from "react-native-safe-area-context";
import { Banner, Button, Card, Field, textStyles } from "@/components/ui";
import { useClient } from "@/stores/auth";
import { colors, radius, spacing } from "@/theme";

export default function KnowledgeScreen() {
  const client = useClient();
  const [collections, setCollections] = useState<KnowledgeCollection[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [documents, setDocuments] = useState<KnowledgeDocument[]>([]);
  const [newName, setNewName] = useState("");
  const [refreshing, setRefreshing] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const loadDocuments = useCallback(
    async (collectionId: string) => {
      const result = await client.knowledge.listDocuments(collectionId);
      setDocuments(result.documents);
    },
    [client],
  );

  const fetchCollections = useCallback(async () => {
    try {
      const result = await client.knowledge.listCollections();
      setCollections(result.collections);
      const nextId =
        selectedId && result.collections.some((c) => c.collection_id === selectedId)
          ? selectedId
          : (result.collections[0]?.collection_id ?? null);
      setSelectedId(nextId);
      if (nextId) await loadDocuments(nextId);
      else setDocuments([]);
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载知识库失败");
    }
  }, [client, selectedId, loadDocuments]);

  useEffect(() => {
    // State updates run only after awaited network calls.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void fetchCollections();
  }, [fetchCollections]);

  const refresh = async () => {
    setRefreshing(true);
    await fetchCollections();
    setRefreshing(false);
  };

  const selectCollection = async (collectionId: string) => {
    setSelectedId(collectionId);
    setError(null);
    try {
      await loadDocuments(collectionId);
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载文档失败");
    }
  };

  const createCollection = async () => {
    const name = newName.trim();
    if (!name) return;
    setError(null);
    try {
      const created = await client.knowledge.createCollection(name);
      setNewName("");
      setCollections((prev) => [...prev, created]);
      setSelectedId(created.collection_id);
      setDocuments([]);
      setNotice(`已创建集合：${created.name}`);
    } catch (e) {
      setError(e instanceof Error ? e.message : "创建集合失败");
    }
  };

  const uploadDocument = async () => {
    if (!selectedId || uploading) return;
    setError(null);
    setNotice(null);
    try {
      const picked = await DocumentPicker.getDocumentAsync({
        type: ["text/*", "application/pdf", "application/json", "*/*"],
        copyToCacheDirectory: true,
      });
      if (picked.canceled || picked.assets.length === 0) return;
      const asset = picked.assets[0];
      setUploading(true);
      const form = new FormData();
      form.append(
        "file",
        {
          uri: asset.uri,
          name: asset.name || "upload.txt",
          type: asset.mimeType || "application/octet-stream",
        } as unknown as Blob,
      );
      const doc = await client.knowledge.upload(selectedId, form);
      await loadDocuments(selectedId);
      setNotice(`已上传：${doc.title}（${doc.chunk_count} 个分段）`);
    } catch (e) {
      setError(e instanceof Error ? e.message : "上传文档失败");
    } finally {
      setUploading(false);
    }
  };

  const confirmDeleteDoc = (doc: KnowledgeDocument) =>
    Alert.alert("删除文档", `确定删除「${doc.title}」吗？`, [
      { text: "取消", style: "cancel" },
      {
        text: "删除",
        style: "destructive",
        onPress: () =>
          void (async () => {
            try {
              await client.knowledge.removeDocument(doc.document_id);
              if (selectedId) await loadDocuments(selectedId);
            } catch (e) {
              setError(e instanceof Error ? e.message : "删除失败");
            }
          })(),
      },
    ]);

  return (
    <SafeAreaView style={styles.screen} edges={["bottom"]}>
      <Stack.Screen options={{ title: "知识库" }} />
      <ScrollView
        contentContainerStyle={styles.content}
        refreshControl={<RefreshControl refreshing={refreshing} onRefresh={() => void refresh()} tintColor={colors.accent} />}
      >
        {error ? <Banner tone="error" text={error} onDismiss={() => setError(null)} /> : null}
        {notice ? <Banner text={notice} onDismiss={() => setNotice(null)} /> : null}

        <Card>
          <Text style={textStyles.label}>新建集合</Text>
          <View style={styles.createRow}>
            <Field value={newName} onChangeText={setNewName} placeholder="集合名称" style={styles.flex} />
            <Button title="创建" onPress={() => void createCollection()} disabled={!newName.trim()} />
          </View>
        </Card>

        {collections.length > 0 ? (
          <View style={styles.section}>
            <Text style={textStyles.label}>知识集合</Text>
            <ScrollView horizontal showsHorizontalScrollIndicator={false} contentContainerStyle={styles.chips}>
              {collections.map((item) => {
                const active = item.collection_id === selectedId;
                return (
                  <Pressable
                    key={item.collection_id}
                    onPress={() => void selectCollection(item.collection_id)}
                    style={[styles.chip, active && styles.chipActive]}
                  >
                    <Text style={[styles.chipText, active && { color: colors.background }]}>{item.name}</Text>
                  </Pressable>
                );
              })}
            </ScrollView>
          </View>
        ) : (
          <Text style={textStyles.muted}>暂无知识集合，先创建一个集合后再上传文档。</Text>
        )}

        {selectedId ? (
          <View style={styles.section}>
            <View style={styles.docHeader}>
              <Text style={textStyles.label}>文档列表</Text>
              <Button title="从手机上传" onPress={() => void uploadDocument()} loading={uploading} />
            </View>
            {documents.length === 0 ? (
              <Text style={textStyles.muted}>当前集合暂无文档，支持文本、Markdown、JSON、PDF 等格式。</Text>
            ) : (
              documents.map((doc) => (
                <Card key={doc.document_id}>
                  <View style={styles.docRow}>
                    <View style={styles.flex}>
                      <Text style={textStyles.body} numberOfLines={1}>
                        {doc.title}
                      </Text>
                      <Text style={textStyles.muted}>
                        {doc.chunk_count} 个分段{doc.source_path ? ` · ${doc.source_path}` : ""}
                      </Text>
                    </View>
                    <Button title="删除" variant="danger" onPress={() => confirmDeleteDoc(doc)} />
                  </View>
                </Card>
              ))
            )}
          </View>
        ) : null}
      </ScrollView>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.background },
  content: { padding: spacing.md, gap: spacing.md },
  flex: { flex: 1 },
  createRow: { flexDirection: "row", gap: spacing.sm, alignItems: "center" },
  section: { gap: spacing.sm },
  chips: { gap: spacing.sm, paddingVertical: spacing.xs },
  chip: {
    paddingHorizontal: spacing.md,
    paddingVertical: spacing.xs,
    borderRadius: radius.lg,
    borderWidth: 1,
    borderColor: colors.border,
    backgroundColor: colors.surface,
  },
  chipActive: { backgroundColor: colors.accent, borderColor: colors.accent },
  chipText: { color: colors.foreground, fontSize: 14 },
  docHeader: { flexDirection: "row", justifyContent: "space-between", alignItems: "center" },
  docRow: { flexDirection: "row", alignItems: "center", gap: spacing.sm },
});
