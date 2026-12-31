"""Read-only tenant workspace explorer and audit log endpoints."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select

from multiclaw.api.dependencies import tenant_context, tenant_uow
from multiclaw.security.redaction import redact
from multiclaw.storage.schema import audit_logs
from multiclaw.storage.uow import TenantUnitOfWork
from multiclaw.tenancy import TenantContext, WorkspaceResolver
from multiclaw.tools._common import PathPolicy, VCS_DIRS

router = APIRouter(prefix="/api")

_IGNORED_DIRS = VCS_DIRS | {"node_modules", ".venv", "venv", "__pycache__", "dist", "build"}
_MAX_LIST_FILES = 300
_MAX_READ_BYTES = 256 * 1024


def _resolve_workspace_root(request: Request, context: TenantContext) -> Path:
    resolver = getattr(request.app.state, "workspace_resolver", None)
    if resolver is not None:
        return resolver.resolve(context, create=False)
    runtime_factory = getattr(request.app.state, "runtime_factory", None)
    resolver = getattr(runtime_factory, "workspace_resolver", None)
    if resolver is not None:
        return resolver.resolve(context, create=False)
    base_root = getattr(request.app.state, "workspace_root", None)
    if base_root is None:
        raise HTTPException(status_code=503, detail="Workspace resolver unavailable")
    return WorkspaceResolver(Path(base_root)).resolve(context, create=False)


def _is_hidden_or_ignored(parts: tuple[str, ...]) -> bool:
    return any(part in _IGNORED_DIRS or part.startswith(".env") for part in parts)


@router.get("/workspace/files")
async def list_workspace_files(
    request: Request,
    path: str = Query(default="", max_length=512),
    max_depth: int = Query(default=3, ge=1, le=6),
    context: TenantContext = Depends(tenant_context),
):
    workspace_root = _resolve_workspace_root(request, context)
    if not workspace_root.exists():
        return {"root": "", "entries": []}

    resolved_root = workspace_root.resolve()
    policy = PathPolicy(
        workspace_root=resolved_root,
        deny_patterns=["*/.git/*", "*/.env", "*/.env.*"],
    )
    target_dir = (resolved_root / path.strip()).resolve() if path.strip() else resolved_root
    if target_dir.is_symlink() or policy.validate_read(target_dir) is not None:
        raise HTTPException(status_code=403, detail="Access to requested path is denied")
    if not target_dir.exists() or not target_dir.is_dir():
        raise HTTPException(status_code=404, detail="Directory not found")

    entries: list[dict[str, Any]] = []
    for candidate in sorted(target_dir.rglob("*")):
        if len(entries) >= _MAX_LIST_FILES:
            break
        if candidate.is_symlink():
            continue
        try:
            rel = candidate.relative_to(resolved_root)
        except ValueError:
            continue
        if len(candidate.relative_to(target_dir).parts) > max_depth:
            continue
        if _is_hidden_or_ignored(rel.parts):
            continue
        if policy.validate_read(candidate) is not None:
            continue
        is_file = candidate.is_file()
        entries.append(
            {
                "path": rel.as_posix(),
                "name": candidate.name,
                "kind": "file" if is_file else "dir",
                "size": candidate.stat().st_size if is_file else None,
            }
        )
    return {"root": path.strip(), "entries": entries}


@router.get("/workspace/file")
async def read_workspace_file(
    request: Request,
    path: str = Query(..., min_length=1, max_length=512),
    start_line: int | None = Query(default=None, ge=1, le=50_000),
    end_line: int | None = Query(default=None, ge=1, le=50_000),
    context: TenantContext = Depends(tenant_context),
):
    workspace_root = _resolve_workspace_root(request, context)
    resolved_root = workspace_root.resolve()
    policy = PathPolicy(
        workspace_root=resolved_root,
        deny_patterns=["*/.git/*", "*/.env", "*/.env.*"],
    )
    candidate = (resolved_root / path.strip()).resolve()
    try:
        rel = candidate.relative_to(resolved_root)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="Path outside workspace") from exc

    if candidate.is_symlink() or _is_hidden_or_ignored(rel.parts) or policy.validate_read(candidate) is not None:
        raise HTTPException(status_code=403, detail="Access to requested file is denied")
    if not candidate.exists() or not candidate.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    size = candidate.stat().st_size
    if size > _MAX_READ_BYTES:
        raise HTTPException(status_code=413, detail="File too large to preview")
    raw_bytes = candidate.read_bytes()
    if b"\x00" in raw_bytes:
        raise HTTPException(status_code=415, detail="Binary file preview is not supported")
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=415, detail="Non-UTF-8 file preview is not supported") from exc

    lines = text.splitlines()
    total_lines = len(lines)
    if start_line is not None or end_line is not None:
        eff_start = max(1, start_line or 1)
        eff_end = min(total_lines, end_line or total_lines)
        if eff_end < eff_start:
            sliced = ""
            eff_start = 1
            eff_end = 0
        else:
            sliced = "\n".join(lines[eff_start - 1 : eff_end])
        return {
            "path": rel.as_posix(),
            "size": size,
            "total_lines": total_lines,
            "start_line": eff_start,
            "end_line": eff_end,
            "content": str(redact(sliced)),
        }

    return {
        "path": rel.as_posix(),
        "size": size,
        "total_lines": total_lines,
        "start_line": 1 if total_lines else 0,
        "end_line": total_lines,
        "content": str(redact(text)),
    }


async def _run_git(cwd: Path, *args: str) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        "git",
        "-C",
        str(cwd),
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, _stderr = await asyncio.wait_for(proc.communicate(), timeout=5.0)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, ""
    return proc.returncode or 0, stdout.decode("utf-8", errors="replace")


def _filter_diff_hunks(raw_diff: str, resolved_root: Path, policy: PathPolicy) -> str:
    if not raw_diff.strip():
        return ""
    sections = raw_diff.split("\ndiff --git ")
    kept: list[str] = []
    for idx, part in enumerate(sections):
        section = part if idx == 0 else f"diff --git {part}"
        first_line = section.splitlines()[0] if section else ""
        # Format: diff --git a/<path> b/<path>
        rel_path = ""
        if first_line.startswith("diff --git "):
            tokens = first_line.split(" ")
            if len(tokens) >= 4:
                rel_path = tokens[-1].removeprefix("b/").strip('"')
        if rel_path:
            parts = tuple(Path(rel_path).parts)
            candidate = (resolved_root / rel_path).resolve()
            try:
                candidate.relative_to(resolved_root)
            except ValueError:
                continue
            if _is_hidden_or_ignored(parts) or policy.validate_read(candidate) is not None:
                continue
        kept.append(section)
    return "\n".join(kept).strip()


@router.get("/workspace/diff")
async def read_workspace_diff(
    request: Request,
    path: str | None = Query(default=None, max_length=512),
    context: TenantContext = Depends(tenant_context),
):
    workspace_root = _resolve_workspace_root(request, context)
    resolved_root = workspace_root.resolve()
    if not resolved_root.exists() or not (resolved_root / ".git").exists():
        return {
            "is_git_repo": False,
            "branch": None,
            "files": [],
            "diff": "",
            "truncated": False,
        }

    policy = PathPolicy(
        workspace_root=resolved_root,
        deny_patterns=["*/.git/*", "*/.env", "*/.env.*"],
    )
    target_rel: str | None = None
    if path and path.strip():
        candidate = (resolved_root / path.strip()).resolve()
        try:
            rel = candidate.relative_to(resolved_root)
        except ValueError as exc:
            raise HTTPException(status_code=403, detail="Path outside workspace") from exc
        if candidate.is_symlink() or _is_hidden_or_ignored(rel.parts) or policy.validate_read(candidate) is not None:
            raise HTTPException(status_code=403, detail="Access to requested path is denied")
        target_rel = rel.as_posix()

    rc_branch, branch_out = await _run_git(resolved_root, "rev-parse", "--abbrev-ref", "HEAD")
    branch = branch_out.strip() if rc_branch == 0 and branch_out.strip() else None

    status_args = ["status", "--porcelain=v1"]
    if target_rel:
        status_args.extend(["--", target_rel])
    rc_status, status_out = await _run_git(resolved_root, *status_args)

    changed_files: list[dict[str, Any]] = []
    if rc_status == 0:
        for raw_line in status_out.splitlines():
            if len(raw_line) < 4:
                continue
            xy = raw_line[:2]
            raw_path = raw_line[3:].strip()
            if " -> " in raw_path:
                raw_path = raw_path.split(" -> ", 1)[1].strip()
            raw_path = raw_path.strip('"')
            if not raw_path:
                continue
            rel_parts = tuple(Path(raw_path).parts)
            candidate = (resolved_root / raw_path).resolve()
            try:
                candidate.relative_to(resolved_root)
            except ValueError:
                continue
            if _is_hidden_or_ignored(rel_parts) or policy.validate_read(candidate) is not None:
                continue
            status_code = xy.strip() or "M"
            changed_files.append(
                {
                    "path": raw_path,
                    "status": status_code,
                    "staged": xy[0] not in (" ", "?"),
                }
            )

    diff_args = ["diff", "HEAD", "--no-color"]
    if target_rel:
        diff_args.extend(["--", target_rel])
    rc_diff, raw_diff = await _run_git(resolved_root, *diff_args)
    if rc_diff != 0:
        fallback_args = ["diff", "--no-color"]
        if target_rel:
            fallback_args.extend(["--", target_rel])
        _, unstaged_diff = await _run_git(resolved_root, *fallback_args)
        cached_args = ["diff", "--cached", "--no-color"]
        if target_rel:
            cached_args.extend(["--", target_rel])
        _, cached_diff = await _run_git(resolved_root, *cached_args)
        raw_diff = "\n".join(part for part in (cached_diff.strip(), unstaged_diff.strip()) if part)

    filtered_diff = _filter_diff_hunks(raw_diff, resolved_root, policy)
    safe_diff = str(redact(filtered_diff))
    truncated = False
    if len(safe_diff.encode("utf-8")) > _MAX_READ_BYTES:
        safe_diff = safe_diff[:_MAX_READ_BYTES]
        truncated = True

    return {
        "is_git_repo": True,
        "branch": branch,
        "files": changed_files[:200],
        "diff": safe_diff,
        "truncated": truncated,
    }


@router.get("/workspace/rules")
async def read_workspace_rules(
    request: Request,
    context: TenantContext = Depends(tenant_context),
):
    from multiclaw.agent.instructions import load_project_instructions

    workspace_root = _resolve_workspace_root(request, context)
    if not workspace_root.exists():
        return {"rules": []}
    rules = [
        {
            "path": path,
            "content": str(redact(content)),
            "bytes": len(content.encode("utf-8")),
        }
        for path, content in load_project_instructions(workspace_root.resolve())
    ]
    return {"rules": rules}


@router.get("/audit-logs")
async def list_audit_logs(
    session_id: str | None = Query(default=None, max_length=64),
    tool_name: str | None = Query(default=None, max_length=128),
    status: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=100, ge=1, le=200),
    context: TenantContext = Depends(tenant_context),
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    stmt = (
        select(
            audit_logs.c.audit_id,
            audit_logs.c.session_id,
            audit_logs.c.run_id,
            audit_logs.c.event_type,
            audit_logs.c.status,
            audit_logs.c.tool_name,
            audit_logs.c.detail_redacted,
            audit_logs.c.created_at,
        )
        .where(
            audit_logs.c.tenant_id == context.tenant_id,
            audit_logs.c.workspace_id == context.workspace_id,
        )
        .order_by(audit_logs.c.created_at.desc(), audit_logs.c.audit_id.desc())
        .limit(limit)
    )
    if session_id:
        stmt = stmt.where(audit_logs.c.session_id == session_id.strip())
    if tool_name:
        stmt = stmt.where(audit_logs.c.tool_name == tool_name.strip())
    if status:
        stmt = stmt.where(audit_logs.c.status == status.strip())

    rows = (await uow.conn.execute(stmt)).mappings().all()
    logs = [
        {
            "audit_id": str(row["audit_id"]),
            "session_id": row["session_id"],
            "run_id": row["run_id"],
            "event_type": str(row["event_type"]),
            "status": str(row["status"]),
            "tool_name": row["tool_name"],
            "detail": str(redact(row["detail_redacted"] or "")),
            "created_at": int(row["created_at"]),
        }
        for row in rows
    ]
    return {"audit_logs": logs}
