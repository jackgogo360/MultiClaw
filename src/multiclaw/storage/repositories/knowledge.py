from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from typing import Sequence
from uuid import uuid4

from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from multiclaw.storage.dialect import MySQLDialect, SQLiteDialect
from multiclaw.storage.schema import (
    knowledge_chunks,
    knowledge_collections,
    knowledge_documents,
)
from multiclaw.tenancy.context import TenantContext

Dialect = SQLiteDialect | MySQLDialect

_LATIN_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


def tokenize_text(value: str) -> list[str]:
    """Tokenize mixed English/code and CJK text into terms + CJK bigrams."""
    lowered = value.lower()
    tokens: list[str] = _LATIN_TOKEN_RE.findall(lowered)
    for run in _CJK_RUN_RE.findall(lowered):
        if len(run) == 1:
            tokens.append(run)
            continue
        tokens.extend(list(run))
        tokens.extend(run[idx : idx + 2] for idx in range(len(run) - 1))
    return tokens


def chunk_document_text(
    text: str,
    *,
    max_chars: int = 1200,
    overlap: int = 120,
) -> list[str]:
    """Split markdown or source text into bounded overlapping chunks."""
    normalized = text.replace("\r\n", "\n").strip()
    if not normalized:
        return []
    max_chars = max(128, max_chars)
    overlap = max(0, min(overlap, max_chars // 2))

    # Prefer section/paragraph boundaries when available.
    sections = re.split(r"\n(?=#{1,6}\s)|\n{2,}", normalized)
    chunks: list[str] = []
    current = ""

    def flush_long(segment: str) -> None:
        step = max(1, max_chars - overlap)
        start = 0
        while start < len(segment):
            piece = segment[start : start + max_chars].strip()
            if piece:
                chunks.append(piece)
            if start + max_chars >= len(segment):
                break
            start += step

    for raw_section in sections:
        section = raw_section.strip()
        if not section:
            continue
        if len(section) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            flush_long(section)
            continue
        candidate = f"{current}\n\n{section}" if current else section
        if len(candidate) <= max_chars:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = section

    if current:
        chunks.append(current)
    return chunks


def _cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a <= 0 or norm_b <= 0:
        return 0.0
    return dot / (norm_a * norm_b)


@dataclass(frozen=True, slots=True)
class KnowledgeCollectionRecord:
    collection_id: str
    tenant_id: str
    workspace_id: str
    name: str
    description: str
    source_type: str
    created_at: int
    updated_at: int


@dataclass(frozen=True, slots=True)
class KnowledgeDocumentRecord:
    document_id: str
    collection_id: str
    tenant_id: str
    workspace_id: str
    title: str
    source_path: str | None
    content_sha256: str
    chunk_count: int
    created_at: int
    updated_at: int


@dataclass(frozen=True, slots=True)
class KnowledgeChunkRecord:
    chunk_id: str
    collection_id: str
    document_id: str
    tenant_id: str
    workspace_id: str
    chunk_index: int
    content: str
    embedding: tuple[float, ...] | None = field(default=None)
    created_at: int = 0


@dataclass(frozen=True, slots=True)
class KnowledgeSearchHit:
    chunk_id: str
    collection_id: str
    collection_name: str
    document_id: str
    document_title: str
    source_path: str | None
    chunk_index: int
    content: str
    score: float
    bm25_score: float
    vector_score: float | None = None
    start_line: int | None = None
    end_line: int | None = None
    citation_label: str = ""
    rerank_score: float = 0.0


def _compute_chunk_line_spans(rows) -> dict[str, tuple[int, int]]:
    by_doc: dict[str, list[tuple[int, str, str]]] = {}
    for row in rows:
        doc_id = str(row["document_id"])
        by_doc.setdefault(doc_id, []).append(
            (int(row["chunk_index"]), str(row["chunk_id"]), str(row["content"]))
        )
    spans: dict[str, tuple[int, int]] = {}
    for doc_chunks in by_doc.values():
        doc_chunks.sort(key=lambda item: item[0])
        cursor_line = 1
        for _chunk_index, chunk_id, chunk_text in doc_chunks:
            normalized = chunk_text.replace("\r\n", "\n")
            line_count = normalized.count("\n") + 1
            start_line = cursor_line
            end_line = start_line + max(0, line_count - 1)
            spans[chunk_id] = (start_line, end_line)
            cursor_line = end_line + 1
    return spans


def _format_citation_label(
    *,
    document_title: str,
    source_path: str | None,
    chunk_index: int,
    start_line: int | None,
    end_line: int | None,
) -> str:
    anchor = source_path or document_title
    if start_line is not None and end_line is not None:
        if start_line == end_line:
            return f"{anchor}:L{start_line}"
        return f"{anchor}:L{start_line}-{end_line}"
    return f"{anchor}#chunk-{chunk_index + 1}"


@dataclass(slots=True)
class KnowledgeRepository:
    _conn: AsyncConnection
    _context: TenantContext
    _dialect: Dialect

    async def create_collection(
        self,
        *,
        name: str,
        description: str = "",
        source_type: str = "text",
    ) -> KnowledgeCollectionRecord:
        now_ms = self._dialect.db_now_ms()
        collection_id = str(uuid4())
        clean_name = name.strip()[:128]
        if not clean_name:
            raise ValueError("collection name is required")
        await self._conn.execute(
            insert(knowledge_collections).values(
                collection_id=collection_id,
                tenant_id=self._context.tenant_id,
                workspace_id=self._context.workspace_id,
                name=clean_name,
                description=description.strip()[:512],
                source_type=source_type,
                created_at=now_ms,
                updated_at=now_ms,
            )
        )
        created = await self.get_collection(collection_id)
        assert created is not None
        return created

    async def get_collection(self, collection_id: str) -> KnowledgeCollectionRecord | None:
        row = (
            await self._conn.execute(
                select(knowledge_collections).where(
                    knowledge_collections.c.tenant_id == self._context.tenant_id,
                    knowledge_collections.c.workspace_id == self._context.workspace_id,
                    knowledge_collections.c.collection_id == collection_id,
                )
            )
        ).mappings().first()
        if row is None:
            return None
        return KnowledgeCollectionRecord(
            collection_id=str(row["collection_id"]),
            tenant_id=str(row["tenant_id"]),
            workspace_id=str(row["workspace_id"]),
            name=str(row["name"]),
            description=str(row["description"]),
            source_type=str(row["source_type"]),
            created_at=int(row["created_at"]),
            updated_at=int(row["updated_at"]),
        )

    async def get_collection_by_name(self, name: str) -> KnowledgeCollectionRecord | None:
        row = (
            await self._conn.execute(
                select(knowledge_collections).where(
                    knowledge_collections.c.tenant_id == self._context.tenant_id,
                    knowledge_collections.c.workspace_id == self._context.workspace_id,
                    knowledge_collections.c.name == name.strip(),
                )
            )
        ).mappings().first()
        if row is None:
            return None
        return KnowledgeCollectionRecord(
            collection_id=str(row["collection_id"]),
            tenant_id=str(row["tenant_id"]),
            workspace_id=str(row["workspace_id"]),
            name=str(row["name"]),
            description=str(row["description"]),
            source_type=str(row["source_type"]),
            created_at=int(row["created_at"]),
            updated_at=int(row["updated_at"]),
        )

    async def list_collections(self) -> list[KnowledgeCollectionRecord]:
        rows = (
            await self._conn.execute(
                select(knowledge_collections)
                .where(
                    knowledge_collections.c.tenant_id == self._context.tenant_id,
                    knowledge_collections.c.workspace_id == self._context.workspace_id,
                )
                .order_by(knowledge_collections.c.updated_at.desc(), knowledge_collections.c.collection_id.asc())
            )
        ).mappings().all()
        return [
            KnowledgeCollectionRecord(
                collection_id=str(row["collection_id"]),
                tenant_id=str(row["tenant_id"]),
                workspace_id=str(row["workspace_id"]),
                name=str(row["name"]),
                description=str(row["description"]),
                source_type=str(row["source_type"]),
                created_at=int(row["created_at"]),
                updated_at=int(row["updated_at"]),
            )
            for row in rows
        ]

    async def delete_collection(self, collection_id: str) -> bool:
        existing = await self.get_collection(collection_id)
        if existing is None:
            return False
        await self._conn.execute(
            delete(knowledge_chunks).where(
                knowledge_chunks.c.tenant_id == self._context.tenant_id,
                knowledge_chunks.c.workspace_id == self._context.workspace_id,
                knowledge_chunks.c.collection_id == collection_id,
            )
        )
        await self._conn.execute(
            delete(knowledge_documents).where(
                knowledge_documents.c.tenant_id == self._context.tenant_id,
                knowledge_documents.c.workspace_id == self._context.workspace_id,
                knowledge_documents.c.collection_id == collection_id,
            )
        )
        result = await self._conn.execute(
            delete(knowledge_collections).where(
                knowledge_collections.c.tenant_id == self._context.tenant_id,
                knowledge_collections.c.workspace_id == self._context.workspace_id,
                knowledge_collections.c.collection_id == collection_id,
            )
        )
        return int(result.rowcount or 0) == 1

    async def delete_document(self, document_id: str) -> bool:
        existing = await self.get_document(document_id)
        if existing is None:
            return False
        await self._conn.execute(
            delete(knowledge_chunks).where(
                knowledge_chunks.c.tenant_id == self._context.tenant_id,
                knowledge_chunks.c.workspace_id == self._context.workspace_id,
                knowledge_chunks.c.document_id == document_id,
            )
        )
        result = await self._conn.execute(
            delete(knowledge_documents).where(
                knowledge_documents.c.tenant_id == self._context.tenant_id,
                knowledge_documents.c.workspace_id == self._context.workspace_id,
                knowledge_documents.c.document_id == document_id,
            )
        )
        await self._conn.execute(
            update(knowledge_collections)
            .where(
                knowledge_collections.c.tenant_id == self._context.tenant_id,
                knowledge_collections.c.workspace_id == self._context.workspace_id,
                knowledge_collections.c.collection_id == existing.collection_id,
            )
            .values(updated_at=self._dialect.db_now_ms())
        )
        return int(result.rowcount or 0) == 1

    async def list_documents(self, collection_id: str) -> list[KnowledgeDocumentRecord]:
        rows = (
            await self._conn.execute(
                select(knowledge_documents)
                .where(
                    knowledge_documents.c.tenant_id == self._context.tenant_id,
                    knowledge_documents.c.workspace_id == self._context.workspace_id,
                    knowledge_documents.c.collection_id == collection_id,
                )
                .order_by(knowledge_documents.c.updated_at.desc(), knowledge_documents.c.document_id.asc())
            )
        ).mappings().all()
        return [
            KnowledgeDocumentRecord(
                document_id=str(row["document_id"]),
                collection_id=str(row["collection_id"]),
                tenant_id=str(row["tenant_id"]),
                workspace_id=str(row["workspace_id"]),
                title=str(row["title"]),
                source_path=None if row["source_path"] is None else str(row["source_path"]),
                content_sha256=str(row["content_sha256"]),
                chunk_count=int(row["chunk_count"]),
                created_at=int(row["created_at"]),
                updated_at=int(row["updated_at"]),
            )
            for row in rows
        ]

    async def get_document(self, document_id: str) -> KnowledgeDocumentRecord | None:
        row = (
            await self._conn.execute(
                select(knowledge_documents).where(
                    knowledge_documents.c.tenant_id == self._context.tenant_id,
                    knowledge_documents.c.workspace_id == self._context.workspace_id,
                    knowledge_documents.c.document_id == document_id,
                )
            )
        ).mappings().first()
        if row is None:
            return None
        return KnowledgeDocumentRecord(
            document_id=str(row["document_id"]),
            collection_id=str(row["collection_id"]),
            tenant_id=str(row["tenant_id"]),
            workspace_id=str(row["workspace_id"]),
            title=str(row["title"]),
            source_path=None if row["source_path"] is None else str(row["source_path"]),
            content_sha256=str(row["content_sha256"]),
            chunk_count=int(row["chunk_count"]),
            created_at=int(row["created_at"]),
            updated_at=int(row["updated_at"]),
        )

    async def list_all_documents(
        self,
        *,
        query: str | None = None,
        limit: int = 100,
    ) -> list[KnowledgeDocumentRecord]:
        rows = (
            await self._conn.execute(
                select(knowledge_documents)
                .where(
                    knowledge_documents.c.tenant_id == self._context.tenant_id,
                    knowledge_documents.c.workspace_id == self._context.workspace_id,
                )
                .order_by(knowledge_documents.c.updated_at.desc(), knowledge_documents.c.document_id.asc())
                .limit(max(1, min(limit * 3 if query else limit, 300)))
            )
        ).mappings().all()
        q = (query or "").strip().lower()
        docs: list[KnowledgeDocumentRecord] = []
        for row in rows:
            title = str(row["title"])
            source_path = None if row["source_path"] is None else str(row["source_path"])
            if q and q not in title.lower() and (source_path is None or q not in source_path.lower()):
                continue
            docs.append(
                KnowledgeDocumentRecord(
                    document_id=str(row["document_id"]),
                    collection_id=str(row["collection_id"]),
                    tenant_id=str(row["tenant_id"]),
                    workspace_id=str(row["workspace_id"]),
                    title=title,
                    source_path=source_path,
                    content_sha256=str(row["content_sha256"]),
                    chunk_count=int(row["chunk_count"]),
                    created_at=int(row["created_at"]),
                    updated_at=int(row["updated_at"]),
                )
            )
            if len(docs) >= limit:
                break
        return docs

    async def list_document_chunks(
        self,
        document_id: str,
        *,
        limit: int = 200,
    ) -> list[dict[str, object]]:
        rows = (
            await self._conn.execute(
                select(
                    knowledge_chunks.c.chunk_id,
                    knowledge_chunks.c.document_id,
                    knowledge_chunks.c.collection_id,
                    knowledge_chunks.c.chunk_index,
                    knowledge_chunks.c.content,
                    knowledge_documents.c.title.label("document_title"),
                    knowledge_documents.c.source_path,
                )
                .select_from(
                    knowledge_chunks.join(
                        knowledge_documents,
                        (knowledge_documents.c.tenant_id == knowledge_chunks.c.tenant_id)
                        & (knowledge_documents.c.workspace_id == knowledge_chunks.c.workspace_id)
                        & (knowledge_documents.c.document_id == knowledge_chunks.c.document_id),
                    )
                )
                .where(
                    knowledge_chunks.c.tenant_id == self._context.tenant_id,
                    knowledge_chunks.c.workspace_id == self._context.workspace_id,
                    knowledge_chunks.c.document_id == document_id,
                )
                .order_by(knowledge_chunks.c.chunk_index.asc())
                .limit(max(1, min(limit, 500)))
            )
        ).mappings().all()
        line_spans = _compute_chunk_line_spans(rows)
        items: list[dict[str, object]] = []
        for row in rows:
            cid = str(row["chunk_id"])
            start_line, end_line = line_spans.get(cid, (1, 1))
            src = row["source_path"] or row["document_title"]
            items.append(
                {
                    "chunk_id": cid,
                    "document_id": str(row["document_id"]),
                    "collection_id": str(row["collection_id"]),
                    "document_title": str(row["document_title"]),
                    "source_path": None if row["source_path"] is None else str(row["source_path"]),
                    "chunk_index": int(row["chunk_index"]),
                    "start_line": start_line,
                    "end_line": end_line,
                    "citation_label": f"{src}#L{start_line}-L{end_line}",
                    "content": str(row["content"]),
                }
            )
        return items

    async def upsert_document(
        self,
        *,
        collection_id: str,
        title: str,
        content: str,
        source_path: str | None = None,
        chunks: Sequence[str] | None = None,
        embeddings: Sequence[Sequence[float] | None] | None = None,
    ) -> KnowledgeDocumentRecord:
        collection = await self.get_collection(collection_id)
        if collection is None:
            raise ValueError("collection not found")

        now_ms = self._dialect.db_now_ms()
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        clean_title = title.strip()[:255] or "Untitled"
        clean_path = source_path.strip()[:512] if isinstance(source_path, str) and source_path.strip() else None
        chunk_texts = list(chunks) if chunks is not None else chunk_document_text(content)

        # Match existing document in this collection by source_path (when provided) or title.
        predicate = [
            knowledge_documents.c.tenant_id == self._context.tenant_id,
            knowledge_documents.c.workspace_id == self._context.workspace_id,
            knowledge_documents.c.collection_id == collection_id,
        ]
        if clean_path is not None:
            predicate.append(knowledge_documents.c.source_path == clean_path)
        else:
            predicate.append(knowledge_documents.c.title == clean_title)
            predicate.append(knowledge_documents.c.source_path.is_(None))

        existing = (await self._conn.execute(select(knowledge_documents).where(*predicate).limit(1))).mappings().first()
        if existing is not None and str(existing["content_sha256"]) == digest:
            return KnowledgeDocumentRecord(
                document_id=str(existing["document_id"]),
                collection_id=str(existing["collection_id"]),
                tenant_id=str(existing["tenant_id"]),
                workspace_id=str(existing["workspace_id"]),
                title=str(existing["title"]),
                source_path=None if existing["source_path"] is None else str(existing["source_path"]),
                content_sha256=str(existing["content_sha256"]),
                chunk_count=int(existing["chunk_count"]),
                created_at=int(existing["created_at"]),
                updated_at=int(existing["updated_at"]),
            )

        if existing is not None:
            document_id = str(existing["document_id"])
            created_at = int(existing["created_at"])
            await self._conn.execute(
                delete(knowledge_chunks).where(
                    knowledge_chunks.c.tenant_id == self._context.tenant_id,
                    knowledge_chunks.c.workspace_id == self._context.workspace_id,
                    knowledge_chunks.c.document_id == document_id,
                )
            )
            await self._conn.execute(
                update(knowledge_documents)
                .where(
                    knowledge_documents.c.tenant_id == self._context.tenant_id,
                    knowledge_documents.c.workspace_id == self._context.workspace_id,
                    knowledge_documents.c.document_id == document_id,
                )
                .values(
                    title=clean_title,
                    source_path=clean_path,
                    content_sha256=digest,
                    chunk_count=len(chunk_texts),
                    updated_at=now_ms,
                )
            )
        else:
            document_id = str(uuid4())
            created_at = now_ms
            await self._conn.execute(
                insert(knowledge_documents).values(
                    document_id=document_id,
                    collection_id=collection_id,
                    tenant_id=self._context.tenant_id,
                    workspace_id=self._context.workspace_id,
                    title=clean_title,
                    source_path=clean_path,
                    content_sha256=digest,
                    chunk_count=len(chunk_texts),
                    created_at=now_ms,
                    updated_at=now_ms,
                )
            )

        for idx, chunk_text in enumerate(chunk_texts):
            vec = embeddings[idx] if embeddings is not None and idx < len(embeddings) else None
            await self._conn.execute(
                insert(knowledge_chunks).values(
                    chunk_id=str(uuid4()),
                    collection_id=collection_id,
                    document_id=document_id,
                    tenant_id=self._context.tenant_id,
                    workspace_id=self._context.workspace_id,
                    chunk_index=idx,
                    content=chunk_text,
                    embedding_json=json.dumps(list(vec)) if vec is not None else None,
                    embedding_dim=len(vec) if vec is not None else None,
                    created_at=now_ms,
                )
            )

        await self._conn.execute(
            update(knowledge_collections)
            .where(
                knowledge_collections.c.tenant_id == self._context.tenant_id,
                knowledge_collections.c.workspace_id == self._context.workspace_id,
                knowledge_collections.c.collection_id == collection_id,
            )
            .values(updated_at=now_ms)
        )

        saved_row = (
            await self._conn.execute(
                select(knowledge_documents).where(
                    knowledge_documents.c.tenant_id == self._context.tenant_id,
                    knowledge_documents.c.workspace_id == self._context.workspace_id,
                    knowledge_documents.c.document_id == document_id,
                )
            )
        ).mappings().first()
        assert saved_row is not None
        return KnowledgeDocumentRecord(
            document_id=str(saved_row["document_id"]),
            collection_id=str(saved_row["collection_id"]),
            tenant_id=str(saved_row["tenant_id"]),
            workspace_id=str(saved_row["workspace_id"]),
            title=str(saved_row["title"]),
            source_path=None if saved_row["source_path"] is None else str(saved_row["source_path"]),
            content_sha256=str(saved_row["content_sha256"]),
            chunk_count=int(saved_row["chunk_count"]),
            created_at=int(saved_row["created_at"]),
            updated_at=int(saved_row["updated_at"]),
        )

    async def search(
        self,
        query: str,
        *,
        top_k: int = 5,
        collection_id: str | None = None,
        query_embedding: Sequence[float] | None = None,
    ) -> list[KnowledgeSearchHit]:
        query_tokens = tokenize_text(query)
        if not query_tokens and query_embedding is None:
            return []

        stmt = (
            select(
                knowledge_chunks.c.chunk_id,
                knowledge_chunks.c.collection_id,
                knowledge_chunks.c.document_id,
                knowledge_chunks.c.chunk_index,
                knowledge_chunks.c.content,
                knowledge_chunks.c.embedding_json,
                knowledge_documents.c.title.label("document_title"),
                knowledge_documents.c.source_path,
                knowledge_collections.c.name.label("collection_name"),
            )
            .select_from(
                knowledge_chunks.join(
                    knowledge_documents,
                    (knowledge_chunks.c.tenant_id == knowledge_documents.c.tenant_id)
                    & (knowledge_chunks.c.workspace_id == knowledge_documents.c.workspace_id)
                    & (knowledge_chunks.c.collection_id == knowledge_documents.c.collection_id)
                    & (knowledge_chunks.c.document_id == knowledge_documents.c.document_id),
                ).join(
                    knowledge_collections,
                    (knowledge_documents.c.tenant_id == knowledge_collections.c.tenant_id)
                    & (knowledge_documents.c.workspace_id == knowledge_collections.c.workspace_id)
                    & (knowledge_documents.c.collection_id == knowledge_collections.c.collection_id),
                )
            )
            .where(
                knowledge_chunks.c.tenant_id == self._context.tenant_id,
                knowledge_chunks.c.workspace_id == self._context.workspace_id,
            )
        )
        if collection_id is not None:
            stmt = stmt.where(knowledge_chunks.c.collection_id == collection_id)

        rows = (await self._conn.execute(stmt)).mappings().all()
        if not rows:
            return []

        line_spans = _compute_chunk_line_spans(rows)

        # BM25 lexical scoring
        tokenized_docs: list[list[str]] = [tokenize_text(str(r["content"])) for r in rows]
        total_docs = len(tokenized_docs)
        avg_dl = sum(len(doc) for doc in tokenized_docs) / max(1, total_docs)
        df: dict[str, int] = {}
        unique_query_terms = list(dict.fromkeys(query_tokens))
        for doc_tokens in tokenized_docs:
            seen = set(doc_tokens)
            for term in unique_query_terms:
                if term in seen:
                    df[term] = df.get(term, 0) + 1

        k1 = 1.5
        b = 0.75
        bm25_scores: list[float] = []
        vector_scores: list[float | None] = []
        for idx, row in enumerate(rows):
            doc_tokens = tokenized_docs[idx]
            dl = len(doc_tokens)
            score = 0.0
            if dl > 0 and unique_query_terms:
                tf: dict[str, int] = {}
                for t in doc_tokens:
                    if t in df:
                        tf[t] = tf.get(t, 0) + 1
                for term in unique_query_terms:
                    term_freq = tf.get(term, 0)
                    if term_freq <= 0:
                        continue
                    term_df = df.get(term, 0)
                    idf = math.log(1.0 + (total_docs - term_df + 0.5) / (term_df + 0.5))
                    denom = term_freq + k1 * (1.0 - b + b * (dl / max(1.0, avg_dl)))
                    score += idf * ((term_freq * (k1 + 1.0)) / denom)
            bm25_scores.append(score)

            vec_score: float | None = None
            raw_emb = row["embedding_json"]
            if query_embedding is not None and isinstance(raw_emb, str) and raw_emb:
                try:
                    parsed = json.loads(raw_emb)
                    if isinstance(parsed, list):
                        vec_score = _cosine_similarity(query_embedding, [float(v) for v in parsed])
                except (TypeError, ValueError):
                    vec_score = None
            vector_scores.append(vec_score)

        # Rank lists for RRF fusion
        bm25_ranked = sorted(
            (i for i, s in enumerate(bm25_scores) if s > 0),
            key=lambda i: bm25_scores[i],
            reverse=True,
        )
        bm25_rank_map = {idx: rank + 1 for rank, idx in enumerate(bm25_ranked)}

        vec_ranked = sorted(
            (i for i, s in enumerate(vector_scores) if s is not None and s > 0),
            key=lambda i: float(vector_scores[i] or 0.0),
            reverse=True,
        )
        vec_rank_map = {idx: rank + 1 for rank, idx in enumerate(vec_ranked)}

        rrf_k = 60.0
        fused: list[tuple[int, float]] = []
        for idx in range(len(rows)):
            rrf_score = 0.0
            if idx in bm25_rank_map:
                rrf_score += 1.0 / (rrf_k + bm25_rank_map[idx])
            if idx in vec_rank_map:
                rrf_score += 1.0 / (rrf_k + vec_rank_map[idx])
            if rrf_score > 0:
                fused.append((idx, rrf_score))

        fused.sort(key=lambda item: (item[1], bm25_scores[item[0]]), reverse=True)
        rerank_pool = fused[: max(top_k * 3, 15)]
        max_rrf = max((item[1] for item in rerank_pool), default=1.0) or 1.0
        clean_query_lower = query.strip().lower()
        reranked: list[tuple[int, float, float]] = []
        for idx, rrf_score in rerank_pool:
            row = rows[idx]
            content_str = str(row["content"])
            content_lower = content_str.lower()
            title_lower = str(row["document_title"]).lower()
            doc_term_set = set(tokenized_docs[idx])
            coverage = (
                sum(1 for term in unique_query_terms if term in doc_term_set)
                / len(unique_query_terms)
                if unique_query_terms
                else 0.0
            )
            phrase_boost = 0.25 if (clean_query_lower and clean_query_lower in content_lower) else 0.0
            title_boost = 0.15 if (clean_query_lower and clean_query_lower in title_lower) else 0.0
            rerank_score = 0.6 * (rrf_score / max_rrf) + 0.25 * coverage + phrase_boost + title_boost
            reranked.append((idx, rrf_score, rerank_score))

        reranked.sort(
            key=lambda item: (item[2], item[1], bm25_scores[item[0]]),
            reverse=True,
        )

        hits: list[KnowledgeSearchHit] = []
        for idx, rrf_score, rerank_score in reranked[: max(1, top_k)]:
            row = rows[idx]
            chunk_id = str(row["chunk_id"])
            chunk_text = str(row["content"])
            doc_title = str(row["document_title"])
            src_path = None if row["source_path"] is None else str(row["source_path"])
            chunk_idx = int(row["chunk_index"])
            start_line, end_line = line_spans.get(chunk_id, (None, None))
            citation_label = _format_citation_label(
                document_title=doc_title,
                source_path=src_path,
                chunk_index=chunk_idx,
                start_line=start_line,
                end_line=end_line,
            )
            hits.append(
                KnowledgeSearchHit(
                    chunk_id=str(row["chunk_id"]),
                    collection_id=str(row["collection_id"]),
                    collection_name=str(row["collection_name"]),
                    document_id=str(row["document_id"]),
                    document_title=doc_title,
                    source_path=src_path,
                    chunk_index=chunk_idx,
                    content=chunk_text,
                    score=rrf_score,
                    bm25_score=bm25_scores[idx],
                    vector_score=vector_scores[idx],
                    start_line=start_line,
                    end_line=end_line,
                    citation_label=citation_label,
                    rerank_score=round(rerank_score, 4),
                )
            )
        return hits
