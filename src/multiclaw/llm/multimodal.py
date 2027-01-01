from __future__ import annotations

import base64
from copy import deepcopy
import hashlib
import os
from pathlib import Path
from typing import Any, Literal

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
COMPUTER_USE_REL_ROOT = ".multiclaw/computer-use"
DEFAULT_MAX_IMAGE_BYTES = 5 * 1024 * 1024
DEFAULT_VISION_TOKENS_PER_IMAGE = 1400


def is_image_ref_block(block: Any) -> bool:
    return (
        isinstance(block, dict)
        and block.get("type") == "image_ref"
        and isinstance(block.get("path"), str)
    )


def format_omitted_image_text(
    block: dict[str, Any],
    *,
    reason: str = "Earlier screenshot omitted",
) -> str:
    sha = str(block.get("sha256") or "")[:12] or "unknown"
    width = block.get("width")
    height = block.get("height")
    dims = f"{width}x{height}" if width and height else "unknown"
    return f"[{reason}: sha256={sha}, {dims}]"


def _strip_all_image_refs(
    messages: list[dict[str, Any]],
    *,
    reason: str,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for msg in messages:
        copied = dict(msg)
        content = msg.get("content")
        if isinstance(content, list):
            new_blocks: list[dict[str, Any]] = []
            for block in content:
                if is_image_ref_block(block):
                    new_blocks.append(
                        {"type": "text", "text": format_omitted_image_text(block, reason=reason)}
                    )
                else:
                    new_blocks.append(deepcopy(block) if isinstance(block, dict) else block)
            if all(isinstance(b, dict) and b.get("type") == "text" for b in new_blocks):
                copied["content"] = "\n".join(str(b.get("text", "")) for b in new_blocks if b.get("text"))
            else:
                copied["content"] = new_blocks
        result.append(copied)
    return result


def prune_image_refs(
    messages: list[dict[str, Any]],
    *,
    max_live_images: int = 3,
    vision_enabled: bool = True,
) -> list[dict[str, Any]]:
    """Keep only the newest ``max_live_images`` ``image_ref`` blocks in messages.

    Older ``image_ref`` blocks (or all of them when ``vision_enabled=False``) are
    replaced with compact text placeholders so context size and vision token cost
    remain bounded across long Computer Use runs.
    """
    if not vision_enabled or max_live_images <= 0:
        reason = (
            "Screenshot omitted (model lacks vision capability)"
            if not vision_enabled
            else "Screenshot omitted"
        )
        return _strip_all_image_refs(messages, reason=reason)

    positions: list[tuple[int, int]] = []
    for msg_idx, msg in enumerate(messages):
        content = msg.get("content")
        if isinstance(content, list):
            for block_idx, block in enumerate(content):
                if is_image_ref_block(block):
                    positions.append((msg_idx, block_idx))

    if len(positions) <= max_live_images:
        return [deepcopy(msg) for msg in messages]

    keep = set(positions[-max_live_images:])
    pruned: list[dict[str, Any]] = []
    for msg_idx, msg in enumerate(messages):
        copied = deepcopy(msg)
        content = copied.get("content")
        if isinstance(content, list):
            updated: list[Any] = []
            for block_idx, block in enumerate(content):
                if is_image_ref_block(block) and (msg_idx, block_idx) not in keep:
                    updated.append(
                        {"type": "text", "text": format_omitted_image_text(block)}
                    )
                else:
                    updated.append(block)
            copied["content"] = updated
        pruned.append(copied)
    return pruned


def count_live_images(messages: list[dict[str, Any]]) -> int:
    count = 0
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                block_type = block.get("type")
                if block_type in {"image_ref", "image", "image_url"}:
                    count += 1
                elif block_type == "tool_result" and isinstance(block.get("content"), list):
                    for nested in block["content"]:
                        if isinstance(nested, dict) and nested.get("type") in {
                            "image_ref",
                            "image",
                            "image_url",
                        }:
                            count += 1
    return count


def scrub_image_payloads_for_token_estimate(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return a copy with image payloads replaced by tiny markers for text token estimation."""
    scrubbed: list[dict[str, Any]] = []
    for msg in messages:
        copied = dict(msg)
        content = msg.get("content")
        if isinstance(content, list):
            new_blocks: list[Any] = []
            for block in content:
                if not isinstance(block, dict):
                    new_blocks.append(block)
                    continue
                btype = block.get("type")
                if btype in {"image_ref", "image", "image_url"}:
                    new_blocks.append({"type": btype})
                elif btype == "tool_result" and isinstance(block.get("content"), list):
                    nested_copy = dict(block)
                    nested_copy["content"] = [
                        {"type": nb.get("type")}
                        if isinstance(nb, dict) and nb.get("type") in {"image_ref", "image", "image_url"}
                        else nb
                        for nb in block["content"]
                    ]
                    new_blocks.append(nested_copy)
                else:
                    new_blocks.append(block)
            copied["content"] = new_blocks
        scrubbed.append(copied)
    return scrubbed


def _validate_rel_screenshot_path(rel_path: str) -> Path:
    raw = rel_path.strip().replace("\\", "/")
    if not raw or raw.startswith("/") or "\x00" in raw:
        raise ValueError("image_ref path must be a clean workspace-relative path")
    candidate = Path(raw)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError("image_ref path traversal is not allowed")
    allowed_prefix = Path(COMPUTER_USE_REL_ROOT).parts
    if len(candidate.parts) <= len(allowed_prefix) or candidate.parts[: len(allowed_prefix)] != allowed_prefix:
        raise ValueError("image_ref path must reside within .multiclaw/computer-use/")
    if candidate.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
        raise ValueError("image_ref must reference an allowed image extension")
    return candidate


def load_workspace_image_bytes(
    workspace_root: Path,
    rel_path: str,
    *,
    expected_sha256: str | None = None,
    max_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
) -> bytes:
    """Safely load screenshot bytes strictly under ``<workspace_root>/.multiclaw/computer-use/`` without following symlinks."""
    rel = _validate_rel_screenshot_path(rel_path)
    root_resolved = workspace_root.resolve()
    allowed_root = root_resolved / COMPUTER_USE_REL_ROOT
    current = root_resolved
    if workspace_root.is_symlink():
        raise ValueError("workspace root symlink is not allowed")
    for part in rel.parts[:-1]:
        current = current / part
        if not current.exists():
            raise FileNotFoundError(f"missing screenshot directory: {current}")
        if current.is_symlink():
            raise ValueError(f"symlink forbidden in screenshot path: {part}")
        if not current.is_dir():
            raise ValueError(f"invalid screenshot directory component: {part}")
    target = current / rel.parts[-1]
    resolved_target = target.resolve()
    try:
        resolved_target.relative_to(allowed_root.resolve())
    except ValueError as exc:
        raise ValueError("image_ref resolved outside .multiclaw/computer-use/") from exc

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        raise ValueError(f"failed to open screenshot safely: {exc}") from exc
    try:
        stat_result = os.fstat(fd)
        if stat_result.st_size <= 0 or stat_result.st_size > max_bytes:
            raise ValueError(f"screenshot byte size out of bounds: {stat_result.st_size}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError("screenshot exceeded maximum read bytes")
            chunks.append(chunk)
        data = b"".join(chunks)
    finally:
        os.close(fd)

    if rel.suffix.lower() == ".png" and not data.startswith(PNG_MAGIC):
        raise ValueError("screenshot is not a valid PNG image")
    if expected_sha256:
        digest = hashlib.sha256(data).hexdigest()
        if digest != expected_sha256:
            raise ValueError("screenshot sha256 digest mismatch")
    return data


def _hydrate_image_block(
    block: dict[str, Any],
    *,
    provider: Literal["openai", "anthropic"],
    workspace_root: Path | None,
) -> tuple[dict[str, Any] | None, str]:
    """Return ``(provider_image_block, fallback_text)`` for one ``image_ref`` block."""
    if workspace_root is None:
        return None, format_omitted_image_text(block, reason="Screenshot omitted (no workspace root)")
    rel_path = str(block.get("path", ""))
    media_type = str(block.get("media_type") or "image/png")
    expected_sha = str(block.get("sha256") or "").strip() or None
    try:
        raw = load_workspace_image_bytes(
            workspace_root,
            rel_path,
            expected_sha256=expected_sha,
        )
    except Exception:
        return None, format_omitted_image_text(block, reason="Screenshot unavailable")

    b64 = base64.b64encode(raw).decode("ascii")
    if provider == "anthropic":
        return (
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": media_type,
                    "data": b64,
                },
            },
            "",
        )
    return (
        {
            "type": "image_url",
            "image_url": {
                "url": f"data:{media_type};base64,{b64}",
                "detail": "high",
            },
        },
        "",
    )


def hydrate_multimodal_messages(
    messages: list[dict[str, Any]],
    *,
    provider: Literal["openai", "anthropic"],
    workspace_root: Path | None = None,
    max_live_images: int = 3,
    vision_enabled: bool = True,
) -> list[dict[str, Any]]:
    """Hydrate canonical ``image_ref`` blocks into provider-native payload blocks.

    - Applies the sliding window (``max_live_images``) first so base64 bytes are
      never encoded for pruned frames.
    - For Anthropic, ``image_ref`` blocks inside tool or user messages become
      native ``{"type": "image", "source": {"type": "base64", ...}}`` blocks.
    - For OpenAI, ``role == "tool"`` messages keep pure text and attached images
      are flushed as a synthetic ``role == "user"`` observation message immediately
      after each contiguous batch of tool messages (preserving OpenAI's rule that
      all ``tool_call_id`` messages precede any subsequent user message).
    """
    pruned = prune_image_refs(
        messages,
        max_live_images=max_live_images,
        vision_enabled=vision_enabled,
    )
    if provider == "anthropic":
        hydrated: list[dict[str, Any]] = []
        for msg in pruned:
            content = msg.get("content")
            if not isinstance(content, list):
                hydrated.append(msg)
                continue
            new_blocks: list[dict[str, Any]] = []
            for block in content:
                if is_image_ref_block(block):
                    img_block, fallback_text = _hydrate_image_block(
                        block,
                        provider="anthropic",
                        workspace_root=workspace_root,
                    )
                    if img_block is not None:
                        new_blocks.append(img_block)
                    elif fallback_text:
                        new_blocks.append({"type": "text", "text": fallback_text})
                elif isinstance(block, dict):
                    new_blocks.append(block)
                else:
                    new_blocks.append({"type": "text", "text": str(block)})
            copied = dict(msg)
            copied["content"] = new_blocks
            hydrated.append(copied)
        return hydrated

    # OpenAI hydration
    hydrated_openai: list[dict[str, Any]] = []
    pending_tool_images: list[dict[str, Any]] = []

    def _flush_pending_tool_images() -> None:
        if not pending_tool_images:
            return
        hydrated_openai.append(
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "[Computer Use Observation: latest visual state from preceding tool call(s)]",
                    },
                    *pending_tool_images,
                ],
            }
        )
        pending_tool_images.clear()

    for msg in pruned:
        role = msg.get("role")
        if role != "tool":
            _flush_pending_tool_images()
        content = msg.get("content")
        if not isinstance(content, list):
            hydrated_openai.append(msg)
            continue

        if role == "tool":
            text_parts: list[str] = []
            attached_count = 0
            for block in content:
                if is_image_ref_block(block):
                    img_block, fallback_text = _hydrate_image_block(
                        block,
                        provider="openai",
                        workspace_root=workspace_root,
                    )
                    if img_block is not None:
                        pending_tool_images.append(img_block)
                        attached_count += 1
                    elif fallback_text:
                        text_parts.append(fallback_text)
                elif isinstance(block, dict) and block.get("type") == "text":
                    if block.get("text"):
                        text_parts.append(str(block["text"]))
                else:
                    text_parts.append(str(block))
            if attached_count > 0:
                text_parts.append(
                    f"[{attached_count} screenshot(s) attached in the immediately following observation message.]"
                )
            copied = dict(msg)
            copied["content"] = "\n".join(text_parts)
            hydrated_openai.append(copied)
            continue

        user_blocks: list[dict[str, Any]] = []
        for block in content:
            if is_image_ref_block(block):
                img_block, fallback_text = _hydrate_image_block(
                    block,
                    provider="openai",
                    workspace_root=workspace_root,
                )
                if img_block is not None:
                    user_blocks.append(img_block)
                elif fallback_text:
                    user_blocks.append({"type": "text", "text": fallback_text})
            elif isinstance(block, dict):
                user_blocks.append(block)
            else:
                user_blocks.append({"type": "text", "text": str(block)})
        copied = dict(msg)
        copied["content"] = user_blocks
        hydrated_openai.append(copied)

    _flush_pending_tool_images()
    return hydrated_openai


from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class VisionRequestContext:
    workspace_root: Path | None = None
    max_live_images: int = 3
    vision_enabled: bool = True


_VISION_CTX: ContextVar[VisionRequestContext] = ContextVar(
    "multiclaw_vision_ctx",
    default=VisionRequestContext(),
)


def current_vision_context() -> VisionRequestContext:
    return _VISION_CTX.get()


@contextmanager
def vision_request_context(
    *,
    workspace_root: Path | None = None,
    max_live_images: int = 3,
    vision_enabled: bool = True,
):
    token = _VISION_CTX.set(
        VisionRequestContext(
            workspace_root=workspace_root,
            max_live_images=max_live_images,
            vision_enabled=vision_enabled,
        )
    )
    try:
        yield
    finally:
        _VISION_CTX.reset(token)


__all__ = [
    "COMPUTER_USE_REL_ROOT",
    "DEFAULT_MAX_IMAGE_BYTES",
    "DEFAULT_VISION_TOKENS_PER_IMAGE",
    "VisionRequestContext",
    "count_live_images",
    "current_vision_context",
    "format_omitted_image_text",
    "hydrate_multimodal_messages",
    "is_image_ref_block",
    "load_workspace_image_bytes",
    "prune_image_refs",
    "scrub_image_payloads_for_token_estimate",
    "vision_request_context",
]
