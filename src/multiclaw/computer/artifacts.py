from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import time
import uuid

from multiclaw.computer.models import ComputerPolicyError, SavedArtifact
from multiclaw.llm.multimodal import (
    COMPUTER_USE_REL_ROOT,
    DEFAULT_MAX_IMAGE_BYTES,
    PNG_MAGIC,
    load_workspace_image_bytes,
)

_SAFE_DOWNLOAD_RE = re.compile(r"[^A-Za-z0-9._-]+")


class ComputerArtifactStore:
    """Symlink-safe workspace-scoped storage for Computer Use screenshots and downloads."""

    def __init__(
        self,
        workspace_root: Path,
        *,
        max_artifact_bytes: int = 256 * 1024 * 1024,
        max_download_bytes: int = 32 * 1024 * 1024,
        max_screenshot_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
    ) -> None:
        if workspace_root.is_symlink():
            raise ComputerPolicyError("workspace_root cannot be a symlink")
        self.workspace_root = workspace_root.resolve()
        self.max_artifact_bytes = max(1024 * 1024, int(max_artifact_bytes))
        self.max_download_bytes = max(1024, int(max_download_bytes))
        self.max_screenshot_bytes = max(1024, int(max_screenshot_bytes))

    @property
    def root_dir(self) -> Path:
        return self.workspace_root / COMPUTER_USE_REL_ROOT

    @property
    def screenshots_dir(self) -> Path:
        return self.root_dir / "screenshots"

    @property
    def downloads_dir(self) -> Path:
        return self.root_dir / "downloads"

    def _ensure_safe_subdir(self, subdir_name: str) -> Path:
        current = self.workspace_root
        if not current.exists():
            current.mkdir(parents=True, exist_ok=True)
        for part in (*Path(COMPUTER_USE_REL_ROOT).parts, subdir_name):
            current = current / part
            if current.is_symlink():
                raise ComputerPolicyError(f"symlink rejected in artifact path: {part}")
            if current.exists() and not current.is_dir():
                raise ComputerPolicyError(f"artifact path is not a directory: {part}")
            if not current.exists():
                current.mkdir(mode=0o750, exist_ok=True)
        resolved = current.resolve()
        try:
            resolved.relative_to(self.workspace_root)
        except ValueError as exc:
            raise ComputerPolicyError("artifact directory escaped workspace_root") from exc
        return resolved

    def _total_artifact_bytes(self) -> int:
        root = self.root_dir
        if not root.exists() or root.is_symlink():
            return 0
        total = 0
        for child_dir in (self.screenshots_dir, self.downloads_dir):
            if not child_dir.exists() or child_dir.is_symlink():
                continue
            for item in child_dir.iterdir():
                if item.is_symlink() or not item.is_file():
                    continue
                total += item.stat().st_size
        return total

    def _evict_screenshots_if_needed(self, incoming_bytes: int) -> None:
        if incoming_bytes > self.max_artifact_bytes:
            raise ComputerPolicyError("artifact exceeds workspace Computer Use quota")
        used = self._total_artifact_bytes()
        if used + incoming_bytes <= self.max_artifact_bytes:
            return
        shots_dir = self.screenshots_dir
        if not shots_dir.exists() or shots_dir.is_symlink():
            return
        candidates = [
            (item.stat().st_mtime_ns, item)
            for item in shots_dir.iterdir()
            if not item.is_symlink() and item.is_file()
        ]
        candidates.sort(key=lambda pair: pair[0])
        for _, path in candidates:
            if used + incoming_bytes <= self.max_artifact_bytes:
                break
            size = path.stat().st_size
            path.unlink(missing_ok=True)
            used -= size
        if used + incoming_bytes > self.max_artifact_bytes:
            raise ComputerPolicyError("workspace Computer Use artifact quota exhausted")

    def _atomic_write_nofollow(self, target_dir: Path, filename: str, payload: bytes) -> Path:
        target = target_dir / filename
        if target.is_symlink():
            raise ComputerPolicyError("refusing to overwrite symlink artifact")
        tmp_name = f".tmp-{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}"
        tmp_path = target_dir / tmp_name
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(tmp_path, flags, 0o600)
        try:
            view = memoryview(payload)
            written = 0
            while written < len(payload):
                chunk = os.write(fd, view[written:])
                if chunk <= 0:
                    raise OSError("short write writing computer-use artifact")
                written += chunk
        except Exception:
            os.close(fd)
            tmp_path.unlink(missing_ok=True)
            raise
        os.close(fd)
        if target.is_symlink():
            tmp_path.unlink(missing_ok=True)
            raise ComputerPolicyError("symlink appeared at target path")
        os.replace(tmp_path, target)
        return target

    def save_screenshot(
        self,
        png_bytes: bytes,
        *,
        width: int,
        height: int,
    ) -> SavedArtifact:
        if not png_bytes or not png_bytes.startswith(PNG_MAGIC):
            raise ComputerPolicyError("screenshot must be valid PNG data")
        if len(png_bytes) > self.max_screenshot_bytes:
            raise ComputerPolicyError("screenshot exceeds maximum image byte limit")
        shots_dir = self._ensure_safe_subdir("screenshots")
        self._evict_screenshots_if_needed(len(png_bytes))
        sha256 = hashlib.sha256(png_bytes).hexdigest()
        filename = f"{sha256}.png"
        target = shots_dir / filename
        if not target.exists():
            self._atomic_write_nofollow(shots_dir, filename, png_bytes)
        elif target.is_symlink():
            raise ComputerPolicyError("screenshot path cannot be a symlink")
        rel_path = f"{COMPUTER_USE_REL_ROOT}/screenshots/{filename}"
        return SavedArtifact(
            rel_path=rel_path,
            media_type="image/png",
            sha256=sha256,
            width=max(1, int(width)),
            height=max(1, int(height)),
            size_bytes=len(png_bytes),
        )

    def read_screenshot(
        self,
        rel_path: str,
        *,
        expected_sha256: str | None = None,
    ) -> bytes:
        try:
            return load_workspace_image_bytes(
                self.workspace_root,
                rel_path,
                expected_sha256=expected_sha256,
                max_bytes=self.max_screenshot_bytes,
            )
        except Exception as exc:
            raise ComputerPolicyError(f"cannot read screenshot safely: {exc}") from exc

    def save_download(self, raw_filename: str, payload: bytes) -> SavedArtifact:
        if len(payload) > self.max_download_bytes:
            raise ComputerPolicyError("downloaded file exceeds max_download_bytes limit")
        downloads_dir = self._ensure_safe_subdir("downloads")
        self._evict_screenshots_if_needed(len(payload))
        base = Path(raw_filename.strip()).name if raw_filename else "download.bin"
        safe_name = _SAFE_DOWNLOAD_RE.sub("_", base).lstrip(".") or "download.bin"
        if len(safe_name) > 120:
            safe_name = safe_name[-120:]
        sha256 = hashlib.sha256(payload).hexdigest()
        stamped_name = f"{sha256[:12]}-{safe_name}"
        self._atomic_write_nofollow(downloads_dir, stamped_name, payload)
        rel_path = f"{COMPUTER_USE_REL_ROOT}/downloads/{stamped_name}"
        return SavedArtifact(
            rel_path=rel_path,
            media_type="application/octet-stream",
            sha256=sha256,
            size_bytes=len(payload),
        )


__all__ = ["ComputerArtifactStore"]
