"""Digest and parsing helpers for evolved Skill artifacts (tier1)."""
from __future__ import annotations

import hashlib
import json
from typing import Any

from multiclaw.skills.parser import _split_frontmatter, parse_skill_text
from multiclaw.skills.types import Skill

NAME_MAX = 48


def content_digest(content: str) -> str:
    return "sha256:" + hashlib.sha256(content.replace("\r\n", "\n").strip().encode("utf-8")).hexdigest()


def bundle_digest(items: list[tuple[str, str]]) -> str:
    """Digest of (target_key, content_digest) pairs; stable regardless of order."""
    if not items:
        return "empty"
    canonical = json.dumps(sorted(items), separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def frontmatter(content: str) -> tuple[dict[str, Any], str]:
    return _split_frontmatter(content)


def to_skill(target_key: str, content: str) -> Skill:
    return parse_skill_text(content, target_key, evolved=True)
