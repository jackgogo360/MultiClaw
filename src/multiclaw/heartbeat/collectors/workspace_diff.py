"""Deterministic Stage 1 collector for workspace filesystem, git, RAG, and pending run state."""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path
from typing import Any

from sqlalchemy import func, select

from multiclaw.heartbeat.models import HeartbeatConfigRecord, SignalDelta
from multiclaw.storage.schema import (
    approval_requests,
    evolution_proposals,
    knowledge_documents,
    trigger_deliveries,
)
from multiclaw.storage.uow import TenantUnitOfWork

_IGNORED_DIRS = frozenset({".git", ".venv", "venv", "node_modules", "__pycache__", ".multiclaw"})
_MAX_SCAN_FILES = 500


def _scan_workspace_tree(
    workspace_root: Path | None,
    *,
    since_ms: int,
) -> dict[str, Any]:
    if workspace_root is None or not workspace_root.exists() or not workspace_root.is_dir():
        return {"file_count": 0, "tree_hash": "", "recent_paths": [], "git_dirty_count": 0}

    resolved_root = workspace_root.resolve()
    entries: list[str] = []
    recent_paths: list[str] = []
    scanned = 0

    for current_dir, dirnames, filenames in os.walk(resolved_root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_DIRS and not d.startswith("."))
        for filename in sorted(filenames):
            if filename.startswith("."):
                continue
            full_path = Path(current_dir) / filename
            if full_path.is_symlink():
                continue
            try:
                st = full_path.lstat()
            except OSError:
                continue
            rel = full_path.relative_to(resolved_root).as_posix()
            mtime_ms = int(st.st_mtime * 1000)
            entries.append(f"{rel}:{st.st_size}:{mtime_ms}")
            if mtime_ms > since_ms and len(recent_paths) < 10:
                recent_paths.append(rel)
            scanned += 1
            if scanned >= _MAX_SCAN_FILES:
                break
        if scanned >= _MAX_SCAN_FILES:
            break

    tree_hash = hashlib.sha256("\n".join(entries).encode("utf-8")).hexdigest()[:24]
    git_dirty_count = 0
    git_dir = resolved_root / ".git"
    if git_dir.exists() and not git_dir.is_symlink():
        try:
            proc = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=resolved_root,
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            if proc.returncode == 0:
                git_dirty_count = sum(1 for line in proc.stdout.splitlines() if line.strip())
        except Exception:
            git_dirty_count = 0

    return {
        "file_count": scanned,
        "tree_hash": tree_hash,
        "recent_paths": recent_paths,
        "git_dirty_count": git_dirty_count,
    }


async def collect_workspace_diff_signals(
    uow: TenantUnitOfWork,
    config: HeartbeatConfigRecord,
    *,
    workspace_root: Path | None,
    now_ms: int,
) -> tuple[list[SignalDelta], dict[str, Any]]:
    """Compute a lightweight deterministic workspace + knowledge + pending-ops delta."""
    since_ms = config.last_checked_at_ms or 0
    fs_state = _scan_workspace_tree(workspace_root, since_ms=since_ms)

    rag_row = (
        await uow.conn.execute(
            select(
                func.count().label("cnt"),
                func.max(knowledge_documents.c.updated_at).label("max_updated"),
            ).where(
                knowledge_documents.c.tenant_id == config.tenant_id,
                knowledge_documents.c.workspace_id == config.workspace_id,
            )
        )
    ).mappings().first()
    rag_docs_count = int(rag_row["cnt"] or 0) if rag_row else 0
    rag_max_updated = int(rag_row["max_updated"] or 0) if rag_row else 0

    pending_approvals = int(
        (
            await uow.conn.scalar(
                select(func.count())
                .select_from(approval_requests)
                .where(
                    approval_requests.c.tenant_id == config.tenant_id,
                    approval_requests.c.workspace_id == config.workspace_id,
                    approval_requests.c.approval_status == "awaiting_user",
                    approval_requests.c.expires_at > now_ms,
                )
            )
        )
        or 0
    )

    fail_window_start = since_ms if since_ms > 0 else (now_ms - 86_400_000)
    failed_triggers = int(
        (
            await uow.conn.scalar(
                select(func.count())
                .select_from(trigger_deliveries)
                .where(
                    trigger_deliveries.c.tenant_id == config.tenant_id,
                    trigger_deliveries.c.workspace_id == config.workspace_id,
                    trigger_deliveries.c.status == "failed",
                    trigger_deliveries.c.created_at > fail_window_start,
                )
            )
        )
        or 0
    )

    pending_proposals = int(
        (
            await uow.conn.scalar(
                select(func.count())
                .select_from(evolution_proposals)
                .where(
                    evolution_proposals.c.tenant_id == config.tenant_id,
                    evolution_proposals.c.workspace_id == config.workspace_id,
                    evolution_proposals.c.status.in_(("proposed", "pending_review")),
                )
            )
        )
        or 0
    )

    snapshot: dict[str, Any] = {
        "file_count": fs_state["file_count"],
        "tree_hash": fs_state["tree_hash"],
        "git_dirty_count": fs_state["git_dirty_count"],
        "rag_docs_count": rag_docs_count,
        "rag_max_updated": rag_max_updated,
        "pending_approvals": pending_approvals,
        "failed_triggers": failed_triggers,
        "pending_proposals": pending_proposals,
    }

    prev = config.last_snapshot or {}
    deltas: list[SignalDelta] = []
    change_notes: list[str] = []

    if prev:
        if (
            fs_state["tree_hash"] != prev.get("tree_hash")
            or fs_state["git_dirty_count"] != prev.get("git_dirty_count")
        ):
            recent = ", ".join(fs_state["recent_paths"][:5])
            note = f"Workspace files={fs_state['file_count']}, git_dirty={fs_state['git_dirty_count']}"
            if recent:
                note += f", recently_updated=[{recent}]"
            change_notes.append(note)

        prev_rag_count = int(prev.get("rag_docs_count") or 0)
        prev_rag_updated = int(prev.get("rag_max_updated") or 0)
        if rag_docs_count > prev_rag_count or rag_max_updated > prev_rag_updated:
            added = max(0, rag_docs_count - prev_rag_count)
            change_notes.append(f"Knowledge base documents={rag_docs_count} (+{added} new/updated)")

    if pending_approvals > 0 and pending_approvals != int(prev.get("pending_approvals") or 0):
        change_notes.append(f"Pending approvals awaiting decision: {pending_approvals}")
    if failed_triggers > 0:
        change_notes.append(f"Failed scheduled/webhook trigger deliveries since last check: {failed_triggers}")
    if pending_proposals > 0 and pending_proposals != int(prev.get("pending_proposals") or 0):
        change_notes.append(f"Pending evolution proposals for review: {pending_proposals}")

    if change_notes:
        digest_src = _dump_digest_source(snapshot)
        digest = hashlib.sha256(digest_src.encode("utf-8")).hexdigest()[:16]
        deltas.append(
            SignalDelta(
                source="workspace",
                category="workspace_digest",
                dedupe_key=f"workspace:{digest}",
                title="Workspace & Operations Update",
                summary="; ".join(change_notes),
                evidence={
                    **snapshot,
                    "recent_paths": fs_state["recent_paths"],
                    "notes": change_notes,
                },
            )
        )

    return deltas, snapshot


def _dump_digest_source(snapshot: dict[str, Any]) -> str:
    return "|".join(f"{k}={snapshot.get(k)}" for k in sorted(snapshot))
