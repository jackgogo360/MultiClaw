"""Read-only knowledge base hybrid search tool."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from multiclaw.config import Settings
from multiclaw.storage import Database
from multiclaw.storage.repositories.embeddings import compute_embeddings
from multiclaw.storage.uow import TenantUnitOfWork
from multiclaw.tenancy.context import TenantContext
from multiclaw.tools._common import _error, _success
from multiclaw.tools.base import ToolBuilder, ToolExecutionResult, ToolInvocation
from multiclaw.workflow.models import RecoveryStrategy


class KnowledgeSearchParams(BaseModel):
    query: str = Field(..., min_length=1, max_length=512)
    collection_id: str | None = Field(default=None, max_length=64)
    collection_name: str | None = Field(default=None, max_length=128)
    top_k: int = Field(default=5, ge=1, le=20)


class KnowledgeSearchInvocation(ToolInvocation[KnowledgeSearchParams]):
    def __init__(
        self,
        *,
        name: str,
        params: KnowledgeSearchParams,
        database: Database,
        context: TenantContext,
        settings: Settings | None = None,
        secret_resolver: Any | None = None,
    ) -> None:
        super().__init__(name=name, params=params)
        self.database = database
        self.context = context
        self.settings = settings
        self.secret_resolver = secret_resolver

    async def execute(self) -> ToolExecutionResult:
        resolved_collection_id = self.params.collection_id
        query_embedding: list[float] | None = None
        if self.settings is not None:
            vectors = await compute_embeddings(
                [self.params.query],
                settings=self.settings,
                secret_resolver=self.secret_resolver,
                context=self.context,
            )
            if vectors:
                query_embedding = vectors[0]

        async with TenantUnitOfWork(self.database, self.context) as uow:
            if resolved_collection_id is None and self.params.collection_name:
                collection = await uow.knowledge.get_collection_by_name(self.params.collection_name)
                if collection is None:
                    return _error(f"Knowledge collection not found: {self.params.collection_name}")
                resolved_collection_id = collection.collection_id
            hits = await uow.knowledge.search(
                self.params.query,
                top_k=self.params.top_k,
                collection_id=resolved_collection_id,
                query_embedding=query_embedding,
            )

        if not hits:
            return _success("No matching knowledge chunks found.", data={"hits": [], "citations": []})

        lines = [f"Found {len(hits)} knowledge match(es):"]
        serialized_hits: list[dict[str, Any]] = []
        citations: list[dict[str, Any]] = []
        for idx, hit in enumerate(hits, start=1):
            label = hit.citation_label or hit.source_path or hit.document_title
            lines.append(
                f"[{idx}] {label} (score={hit.score:.4f}, rerank={hit.rerank_score:.4f}):\n{hit.content}"
            )
            serialized_hits.append(
                {
                    "chunk_id": hit.chunk_id,
                    "document_id": hit.document_id,
                    "collection_id": hit.collection_id,
                    "document_title": hit.document_title,
                    "source_path": hit.source_path,
                    "chunk_index": hit.chunk_index,
                    "start_line": hit.start_line,
                    "end_line": hit.end_line,
                    "citation_label": label,
                    "score": hit.score,
                    "rerank_score": hit.rerank_score,
                    "bm25_score": hit.bm25_score,
                    "vector_score": hit.vector_score,
                    "content": hit.content,
                }
            )
            citations.append(
                {
                    "index": idx,
                    "chunk_id": hit.chunk_id,
                    "document_id": hit.document_id,
                    "document_title": hit.document_title,
                    "source_path": hit.source_path,
                    "start_line": hit.start_line,
                    "end_line": hit.end_line,
                    "citation_label": label,
                }
            )
        return _success(
            "\n\n".join(lines),
            data={"hits": serialized_hits, "citations": citations},
        )


class KnowledgeSearchToolBuilder(ToolBuilder[KnowledgeSearchParams]):
    name = "knowledge_search"
    description = (
        "Search the workspace knowledge base (uploaded documents and indexed workspace files) "
        "using hybrid BM25 + semantic search."
    )
    parameters_schema = KnowledgeSearchParams
    read_only = True
    recovery_strategy = RecoveryStrategy.READ_ONLY_REPLAY

    def __init__(
        self,
        *,
        database: Database,
        context: TenantContext,
        settings: Settings | None = None,
        secret_resolver: Any | None = None,
    ) -> None:
        self.database = database
        self.context = context
        self.settings = settings
        self.secret_resolver = secret_resolver

    def validate(self, params: dict[str, Any]) -> KnowledgeSearchParams:
        return KnowledgeSearchParams(**params)

    def build(self, params: KnowledgeSearchParams) -> ToolInvocation[KnowledgeSearchParams]:
        return KnowledgeSearchInvocation(
            name=self.name,
            params=params,
            database=self.database,
            context=self.context,
            settings=self.settings,
            secret_resolver=self.secret_resolver,
        )
