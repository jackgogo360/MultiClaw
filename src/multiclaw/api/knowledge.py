"""Authenticated endpoints for long-term memories and hybrid RAG knowledge bases."""

from __future__ import annotations

import hashlib
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel, Field

from multiclaw.api.dependencies import tenant_context, tenant_uow
from multiclaw.knowledge.parsers import DocumentParseError, parse_document_bytes
from multiclaw.memory.distiller import distill_and_save_memories
from multiclaw.memory.models import MemoryEntry
from multiclaw.storage.repositories.embeddings import compute_embeddings
from multiclaw.storage.repositories.knowledge import (
    KnowledgeCollectionRecord,
    KnowledgeDocumentRecord,
    KnowledgeSearchHit,
    chunk_document_text,
)
from multiclaw.storage.uow import TenantUnitOfWork
from multiclaw.tenancy import TenantContext, WorkspaceResolver
from multiclaw.tools._common import PathPolicy, VCS_DIRS

router = APIRouter(prefix="/api")

_RESERVED_INTERNAL_MEMORY_TYPES = frozenset(
    {"chat_message", "tool_result", "run_event", "run_journal", "run_usage", "tenant_usage", "run_queue"}
)
_DEFAULT_INDEX_GLOBS = ["*.md", "*.txt", "*.py", "*.ts", "*.tsx", "*.json", "*.toml"]
_MAX_INDEX_FILES = 100
_MAX_FILE_BYTES = 256 * 1024
_IGNORED_INDEX_DIRS = VCS_DIRS | {"node_modules", ".venv", "venv", "__pycache__", "dist", "build"}


class MemoryCreateRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=16_000)
    type: str = Field(default="fact", min_length=1, max_length=64)
    metadata: dict[str, Any] = Field(default_factory=dict)


class MemoryUpdateRequest(BaseModel):
    content: str | None = Field(default=None, min_length=1, max_length=16_000)
    type: str | None = Field(default=None, min_length=1, max_length=64)
    metadata: dict[str, Any] | None = None
    pinned: bool | None = None


class CollectionCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    description: str = Field(default="", max_length=1000)
    source_type: Literal["text", "file", "workspace"] = "text"


class DocumentUpsertRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=256)
    content: str = Field(..., min_length=1, max_length=1_000_000)
    source_path: str | None = Field(default=None, max_length=512)
    chunk_max_chars: int = Field(default=1200, ge=128, le=4000)
    chunk_overlap: int = Field(default=120, ge=0, le=1000)


class WorkspaceIndexRequest(BaseModel):
    globs: list[str] = Field(default_factory=lambda: list(_DEFAULT_INDEX_GLOBS), max_length=32)
    max_files: int = Field(default=_MAX_INDEX_FILES, ge=1, le=200)
    prune_missing: bool = False


class KnowledgeSearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=512)
    collection_id: str | None = Field(default=None, max_length=64)
    top_k: int = Field(default=5, ge=1, le=20)


def _memory_payload(entry: MemoryEntry) -> dict[str, Any]:
    return {
        "id": entry.id,
        "content": entry.content,
        "type": entry.type,
        "role": entry.role,
        "created_at": entry.created_at,
        "metadata": dict(entry.metadata),
    }


def _collection_payload(record: KnowledgeCollectionRecord) -> dict[str, Any]:
    return {
        "id": record.collection_id,
        "collection_id": record.collection_id,
        "name": record.name,
        "description": record.description,
        "source_type": record.source_type,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


def _document_payload(record: KnowledgeDocumentRecord) -> dict[str, Any]:
    return {
        "id": record.document_id,
        "document_id": record.document_id,
        "collection_id": record.collection_id,
        "title": record.title,
        "source_path": record.source_path,
        "content_hash": record.content_sha256,
        "chunk_count": record.chunk_count,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


def _hit_payload(hit: KnowledgeSearchHit) -> dict[str, Any]:
    return {
        "chunk_id": hit.chunk_id,
        "document_id": hit.document_id,
        "collection_id": hit.collection_id,
        "document_title": hit.document_title,
        "source_path": hit.source_path,
        "chunk_index": hit.chunk_index,
        "content": hit.content,
        "score": hit.score,
        "rerank_score": hit.rerank_score,
        "bm25_score": hit.bm25_score,
        "vector_score": hit.vector_score,
        "start_line": hit.start_line,
        "end_line": hit.end_line,
        "citation_label": hit.citation_label,
    }


def _resolve_workspace_root(request: Request, context: TenantContext) -> Path:
    runtime_factory = getattr(request.app.state, "runtime_factory", None)
    resolver = getattr(runtime_factory, "workspace_resolver", None)
    if resolver is not None:
        return resolver.resolve(context, create=False)
    base_root = getattr(request.app.state, "workspace_root", None)
    if base_root is None:
        raise HTTPException(status_code=503, detail="Workspace resolver unavailable")
    return WorkspaceResolver(Path(base_root)).resolve(context, create=False)


def _validate_memory_type(entry_type: str) -> str:
    cleaned = entry_type.strip()
    if not cleaned or cleaned in _RESERVED_INTERNAL_MEMORY_TYPES:
        raise HTTPException(status_code=422, detail=f"Invalid memory type: {entry_type!r}")
    return cleaned


@router.get("/memories")
async def list_memories(
    limit: int = Query(default=100, ge=1, le=500),
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    entries = await uow.memory.list_long_term(limit=limit)
    return {"memories": [_memory_payload(entry) for entry in entries]}


@router.post("/memories", status_code=201)
async def create_memory(
    body: MemoryCreateRequest,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    entry_type = _validate_memory_type(body.type)
    saved = await uow.memory.save(
        MemoryEntry(
            content=body.content.strip(),
            type=entry_type,
            session_id=None,
            role="note",
            metadata=body.metadata,
        )
    )
    return _memory_payload(saved)


@router.patch("/memories/{memory_id}")
async def update_memory(
    memory_id: str,
    body: MemoryUpdateRequest,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    entry_type = _validate_memory_type(body.type) if body.type is not None else None
    merged_metadata = body.metadata
    if body.pinned is not None:
        existing = await uow.memory.get(memory_id, None)
        if existing is None:
            raise HTTPException(status_code=404, detail="Memory not found")
        base_meta = dict(existing.metadata if merged_metadata is None else merged_metadata)
        base_meta["pinned"] = body.pinned
        merged_metadata = base_meta
    updated = await uow.memory.update_long_term(
        memory_id,
        content=None if body.content is None else body.content.strip(),
        entry_type=entry_type,
        metadata=merged_metadata,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="Memory not found")
    return _memory_payload(updated)


@router.delete("/memories/{memory_id}")
async def delete_memory(
    memory_id: str,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    deleted = await uow.memory.delete_long_term(memory_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Memory not found")
    return {"deleted": True, "id": memory_id}


class MemoryDistillRequest(BaseModel):
    session_id: str | None = Field(default=None, max_length=64)
    text: str | None = Field(default=None, max_length=32_000)
    use_llm: bool = True


async def _resolve_distill_router(
    request: Request,
    context: TenantContext,
    uow: TenantUnitOfWork,
):
    settings = getattr(request.app.state, "settings", None)
    if settings is None or not getattr(settings.memory, "llm_distill_enabled", True):
        return None, None
    override_router = getattr(request.app.state, "distill_router", None)
    prefs = await uow.preferences.get() if hasattr(uow, "preferences") else None
    model = (prefs.default_model if prefs is not None else None) or settings.llm.default_model
    if override_router is not None:
        return override_router, model
    factory = getattr(request.app.state, "runtime_factory", None)
    if factory is None or not hasattr(factory, "_build_router"):
        return None, None
    secret_entries = await uow.secrets.list_metadata()
    has_key = any(e.provider_kind == "llm" and e.secret_name == "api_key" for e in secret_entries)
    allow_platform = bool(getattr(getattr(settings, "secrets", None), "allow_platform_fallback", False))
    has_platform_key = any(
        isinstance(cfg, dict) and str(cfg.get("api_key", "")).strip()
        for cfg in (getattr(settings.llm, "providers", {}) or {}).values()
    )
    if not has_key and not (allow_platform and has_platform_key):
        return None, None
    try:
        return factory._build_router(context), model
    except Exception:
        return None, None


@router.post("/memories/distill")
async def distill_memories(
    body: MemoryDistillRequest,
    request: Request,
    context: TenantContext = Depends(tenant_context),
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    parts: list[str] = []
    if body.text and body.text.strip():
        parts.append(body.text.strip())
    if body.session_id:
        session = await uow.sessions.get(body.session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="session not found")
        messages = await uow.sessions.get_messages(body.session_id, limit=200)
        for msg in messages:
            if msg.get("role") == "user":
                text = str(msg.get("content") or "").strip()
                if text:
                    parts.append(text)
    combined = "\n".join(parts).strip()
    if not combined:
        return {"distilled": [], "count": 0}
    router_inst = None
    model_name = None
    if body.use_llm:
        router_inst, model_name = await _resolve_distill_router(request, context, uow)
    saved = await distill_and_save_memories(
        uow,
        user_text=combined,
        session_id=body.session_id,
        max_entries=5,
        router=router_inst,
        model=model_name,
    )
    return {"distilled": [_memory_payload(item) for item in saved], "count": len(saved)}


@router.get("/knowledge/collections")
async def list_collections(uow: TenantUnitOfWork = Depends(tenant_uow)):
    collections = await uow.knowledge.list_collections()
    return {"collections": [_collection_payload(item) for item in collections]}


@router.post("/knowledge/collections", status_code=201)
async def create_collection(
    body: CollectionCreateRequest,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    name = body.name.strip()
    existing = await uow.knowledge.get_collection_by_name(name)
    if existing is not None:
        raise HTTPException(status_code=409, detail="Collection name already exists")
    normalized_source = "workspace" if body.source_type == "workspace" else "text"
    created = await uow.knowledge.create_collection(
        name=name,
        description=body.description.strip(),
        source_type=normalized_source,
    )
    return _collection_payload(created)


@router.delete("/knowledge/collections/{collection_id}")
async def delete_collection(
    collection_id: str,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    deleted = await uow.knowledge.delete_collection(collection_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Collection not found")
    return {"deleted": True, "id": collection_id}


@router.get("/knowledge/collections/{collection_id}/documents")
async def list_collection_documents(
    collection_id: str,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    collection = await uow.knowledge.get_collection(collection_id)
    if collection is None:
        raise HTTPException(status_code=404, detail="Collection not found")
    docs = await uow.knowledge.list_documents(collection_id)
    return {"documents": [_document_payload(item) for item in docs]}


@router.get("/knowledge/documents")
async def list_all_knowledge_documents(
    q: str | None = Query(default=None, max_length=200),
    limit: int = Query(default=50, ge=1, le=200),
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    docs = await uow.knowledge.list_all_documents(query=q, limit=limit)
    return {"documents": [_document_payload(item) for item in docs]}


@router.get("/knowledge/documents/{document_id}/chunks")
async def list_document_chunks(
    document_id: str,
    limit: int = Query(default=200, ge=1, le=500),
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    doc = await uow.knowledge.get_document(document_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="Document not found")
    chunks = await uow.knowledge.list_document_chunks(document_id, limit=limit)
    return {"document": _document_payload(doc), "chunks": chunks}


@router.delete("/knowledge/documents/{document_id}")
async def delete_knowledge_document(
    document_id: str,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    deleted = await uow.knowledge.delete_document(document_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Document not found")
    return {"deleted": True, "id": document_id}


@router.post("/knowledge/collections/{collection_id}/documents", status_code=201)
async def upsert_collection_document(
    collection_id: str,
    body: DocumentUpsertRequest,
    request: Request,
    context: TenantContext = Depends(tenant_context),
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    collection = await uow.knowledge.get_collection(collection_id)
    if collection is None:
        raise HTTPException(status_code=404, detail="Collection not found")
    chunks = chunk_document_text(
        body.content,
        max_chars=body.chunk_max_chars,
        overlap=body.chunk_overlap,
    )
    settings = getattr(request.app.state, "settings", None)
    secret_resolver = getattr(request.app.state, "secret_resolver", None)
    embeddings = (
        await compute_embeddings(
            chunks,
            settings=settings,
            secret_resolver=secret_resolver,
            context=context,
        )
        if settings is not None and chunks
        else None
    )
    saved = await uow.knowledge.upsert_document(
        collection_id=collection_id,
        title=body.title.strip(),
        content=body.content,
        source_path=body.source_path,
        chunks=chunks,
        embeddings=embeddings,
    )
    return _document_payload(saved)


@router.post("/knowledge/collections/{collection_id}/upload", status_code=201)
async def upload_collection_document(
    collection_id: str,
    request: Request,
    file: UploadFile = File(...),
    title: str | None = Form(default=None),
    chunk_max_chars: int = Form(default=1200, ge=128, le=4000),
    chunk_overlap: int = Form(default=120, ge=0, le=1000),
    context: TenantContext = Depends(tenant_context),
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    collection = await uow.knowledge.get_collection(collection_id)
    if collection is None:
        raise HTTPException(status_code=404, detail="Collection not found")
    raw_bytes = await file.read()
    filename = file.filename or "upload.txt"
    try:
        parsed = parse_document_bytes(filename, raw_bytes, title_override=title)
    except DocumentParseError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    chunks = chunk_document_text(
        parsed.content,
        max_chars=chunk_max_chars,
        overlap=chunk_overlap,
    )
    settings = getattr(request.app.state, "settings", None)
    secret_resolver = getattr(request.app.state, "secret_resolver", None)
    embeddings = (
        await compute_embeddings(
            chunks,
            settings=settings,
            secret_resolver=secret_resolver,
            context=context,
        )
        if settings is not None and chunks
        else None
    )
    saved = await uow.knowledge.upsert_document(
        collection_id=collection_id,
        title=parsed.title,
        content=parsed.content,
        source_path=Path(filename).name,
        chunks=chunks,
        embeddings=embeddings,
    )
    return {
        **_document_payload(saved),
        "source_format": parsed.source_format,
    }


@router.post("/knowledge/collections/{collection_id}/index-workspace")
async def index_workspace_files(
    collection_id: str,
    body: WorkspaceIndexRequest,
    request: Request,
    context: TenantContext = Depends(tenant_context),
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    collection = await uow.knowledge.get_collection(collection_id)
    if collection is None:
        raise HTTPException(status_code=404, detail="Collection not found")

    workspace_root = _resolve_workspace_root(request, context)
    if not workspace_root.exists():
        return {"indexed_files": 0, "documents": []}

    policy = PathPolicy(
        workspace_root=workspace_root,
        deny_patterns=["*/.git/*", "*/.env", "*/.env.*"],
    )
    globs = [pattern.strip() for pattern in body.globs if pattern.strip()] or list(_DEFAULT_INDEX_GLOBS)
    candidates: list[tuple[Path, str]] = []
    for path in sorted(workspace_root.rglob("*")):
        if len(candidates) >= body.max_files:
            break
        if path.is_symlink() or not path.is_file():
            continue
        try:
            rel = path.relative_to(workspace_root)
        except ValueError:
            continue
        if any(part in _IGNORED_INDEX_DIRS or part.startswith(".env") for part in rel.parts):
            continue
        if policy.validate_read(path) is not None:
            continue
        rel_posix = rel.as_posix()
        if not any(fnmatch(path.name, pattern) or fnmatch(rel_posix, pattern) for pattern in globs):
            continue
        if path.stat().st_size > _MAX_FILE_BYTES:
            continue
        candidates.append((path, rel_posix))

    existing_docs = await uow.knowledge.list_documents(collection_id)
    existing_by_path = {doc.source_path: doc for doc in existing_docs if doc.source_path}
    seen_paths: set[str] = set()

    settings = getattr(request.app.state, "settings", None)
    secret_resolver = getattr(request.app.state, "secret_resolver", None)
    indexed: list[dict[str, Any]] = []
    added = 0
    updated = 0
    skipped = 0
    pruned = 0

    for path, rel_posix in candidates:
        try:
            raw_bytes = path.read_bytes()
            parsed = parse_document_bytes(path.name, raw_bytes, title_override=rel_posix)
            text = parsed.content
        except (OSError, DocumentParseError):
            continue
        if not text.strip():
            continue
        seen_paths.add(rel_posix)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        prev = existing_by_path.get(rel_posix)
        if prev is not None and prev.content_sha256 == digest:
            skipped += 1
            indexed.append(_document_payload(prev))
            continue

        chunks = chunk_document_text(text)
        embeddings = (
            await compute_embeddings(
                chunks,
                settings=settings,
                secret_resolver=secret_resolver,
                context=context,
            )
            if settings is not None and chunks
            else None
        )
        saved = await uow.knowledge.upsert_document(
            collection_id=collection_id,
            title=rel_posix,
            content=text,
            source_path=rel_posix,
            chunks=chunks,
            embeddings=embeddings,
        )
        if prev is None:
            added += 1
        else:
            updated += 1
        indexed.append(_document_payload(saved))

    if body.prune_missing:
        for src_path, prev_doc in existing_by_path.items():
            if src_path in seen_paths:
                continue
            src_name = Path(src_path).name
            if any(fnmatch(src_name, pattern) or fnmatch(src_path, pattern) for pattern in globs):
                if await uow.knowledge.delete_document(prev_doc.document_id):
                    pruned += 1

    return {
        "indexed_files": added + updated,
        "added": added,
        "updated": updated,
        "skipped": skipped,
        "pruned": pruned,
        "documents": indexed,
    }


@router.post("/knowledge/search")
async def search_knowledge(
    body: KnowledgeSearchRequest,
    request: Request,
    context: TenantContext = Depends(tenant_context),
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    settings = getattr(request.app.state, "settings", None)
    secret_resolver = getattr(request.app.state, "secret_resolver", None)
    vectors = (
        await compute_embeddings(
            [body.query],
            settings=settings,
            secret_resolver=secret_resolver,
            context=context,
        )
        if settings is not None
        else None
    )
    query_embedding = vectors[0] if vectors else None
    hits = await uow.knowledge.search(
        body.query,
        top_k=body.top_k,
        collection_id=body.collection_id,
        query_embedding=query_embedding,
    )
    serialized_hits = [_hit_payload(hit) for hit in hits]
    citations = [
        {
            "index": idx + 1,
            "chunk_id": item["chunk_id"],
            "document_id": item["document_id"],
            "document_title": item["document_title"],
            "source_path": item["source_path"],
            "start_line": item["start_line"],
            "end_line": item["end_line"],
            "citation_label": item["citation_label"],
        }
        for idx, item in enumerate(serialized_hits)
    ]
    return {"hits": serialized_hits, "citations": citations}
