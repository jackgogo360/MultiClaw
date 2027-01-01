"""Isolated staging snapshot of a workspace for candidate replay."""
from __future__ import annotations

import asyncio
import shutil
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

STAGING_DIR = ".evolution-workspaces"
MAX_FILES = 2000
MAX_BYTES = 50 * 1024 * 1024
_EXCLUDED_DIRS = {".git", ".multiclaw/tool-results", ".agent-workspaces", "node_modules", "__pycache__"}
_EXCLUDED_PREFIXES = (".env",)


class StagingLimitExceeded(RuntimeError):
    pass


def _excluded(rel: Path) -> bool:
    posix = rel.as_posix()
    if any(posix == d or posix.startswith(d + "/") for d in _EXCLUDED_DIRS):
        return True
    return any(part.startswith(_EXCLUDED_PREFIXES) for part in rel.parts)


def _copy_snapshot(source: Path, target: Path) -> None:
    files = total = 0
    for path in sorted(source.rglob("*")):
        rel = path.relative_to(source)
        if _excluded(rel) or path.is_symlink():
            continue
        if path.is_dir():
            (target / rel).mkdir(parents=True, exist_ok=True)
            continue
        if not path.is_file():
            continue
        files += 1
        total += path.stat().st_size
        if files > MAX_FILES or total > MAX_BYTES:
            raise StagingLimitExceeded("workspace snapshot exceeds staging limits")
        (target / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target / rel, follow_symlinks=False)


@asynccontextmanager
async def staging_snapshot(workspace_root: Path, tenant_root: Path, proposal_id: str,
                           skill_name: str, skill_content: str | None) -> AsyncIterator[Path]:
    """Copy the workspace (minus secrets/VCS/symlinks), overlay the candidate, always clean up."""
    storage = tenant_root / STAGING_DIR
    target = storage / proposal_id
    if storage.is_symlink():
        raise ValueError("invalid evolution staging containment")
    target.mkdir(parents=True, exist_ok=False)
    try:
        await asyncio.to_thread(_copy_snapshot, workspace_root, target)
        if skill_content is not None:
            skill_dir = target / ".multiclaw" / "skills" / skill_name
            skill_dir.mkdir(parents=True, exist_ok=True)
            (skill_dir / "SKILL.md").write_text(skill_content, encoding="utf-8")
        yield target
    finally:
        await asyncio.to_thread(shutil.rmtree, target, ignore_errors=True)


def cleanup_stale_staging(workspaces_base: Path, *, older_than_seconds: float = 3600.0) -> int:
    """Remove abandoned staging snapshot directories left behind after a crash."""
    if not workspaces_base.is_dir():
        return 0
    cutoff = time.time() - older_than_seconds
    removed = 0
    for storage in workspaces_base.glob(f"*/{STAGING_DIR}"):
        if storage.is_symlink() or not storage.is_dir():
            continue
        for entry in list(storage.iterdir()):
            if entry.is_symlink() or not entry.is_dir():
                continue
            try:
                if entry.stat().st_mtime < cutoff:
                    shutil.rmtree(entry, ignore_errors=True)
                    removed += 1
            except OSError:
                continue
    return removed
