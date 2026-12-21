"""Automatic long-term memory extraction and deduplication."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from multiclaw.memory.models import MemoryEntry
from multiclaw.security.redaction import REDACTED, redact

if TYPE_CHECKING:
    from multiclaw.llm.router import ModelRouter
    from multiclaw.storage.uow import TenantUnitOfWork

_SENTENCE_SPLIT_RE = re.compile(r"(?:\r?\n|[。！？!?;；]|\.(?:\s+|$))+")
_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]")

_PREFERENCE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b(?:i|we)\s+(?:always\s+)?prefer\b"),
    re.compile(r"(?i)\balways\s+prefer\b"),
    re.compile(r"(?i)\bplease\s+(?:always|never)\b"),
    re.compile(r"(?i)\b(?:always|never)\s+(?:use|write|reply|format|respond|run|include|avoid)\b"),
    re.compile(r"(?i)\bmy\s+preference\s+is\b"),
    re.compile(r"(?i)\bremember\s+(?:that|to)\b"),
    re.compile(r"(?:偏好|默认使用|总是使用|请总是|不要使用|请不要|请记住|记住|以后都|回复用)"),
)

_FACT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b(?:our|my|the)\s+(?:project|repo|repository|app|stack|database|backend|frontend|timezone|team)\s+(?:is|uses|runs)\b"),
    re.compile(r"(?i)\b(?:we|i)\s+use\s+[A-Za-z0-9_.-]+"),
    re.compile(r"(?:我们的项目|项目使用|项目规范|我的时区|技术栈是|数据库用|部署在)"),
)


@dataclass(frozen=True, slots=True)
class DistilledMemoryCandidate:
    content: str
    memory_type: str
    confidence: float


def _normalize_for_dedupe(value: str) -> str:
    return " ".join(_TOKEN_RE.findall(value.lower()))


def _token_similarity(a: str, b: str) -> float:
    ta = set(_TOKEN_RE.findall(a.lower()))
    tb = set(_TOKEN_RE.findall(b.lower()))
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def extract_memory_candidates(
    user_text: str,
    assistant_text: str = "",
    *,
    max_candidates: int = 4,
) -> list[DistilledMemoryCandidate]:
    """Deterministically extract durable preference/fact statements from user text."""
    del assistant_text
    if not user_text or not user_text.strip():
        return []

    seen: set[str] = set()
    results: list[DistilledMemoryCandidate] = []

    for raw_part in _SENTENCE_SPLIT_RE.split(user_text):
        sentence = " ".join(raw_part.strip().split())
        if len(sentence) < 8 or len(sentence) > 360:
            continue
        safe = str(redact(sentence)).strip()
        if not safe or REDACTED in safe:
            continue

        matched_type: str | None = None
        confidence = 0.0
        if any(pattern.search(safe) for pattern in _PREFERENCE_PATTERNS):
            matched_type = "preference"
            confidence = 0.9
        elif any(pattern.search(safe) for pattern in _FACT_PATTERNS):
            matched_type = "fact"
            confidence = 0.8

        if matched_type is None:
            continue

        norm = _normalize_for_dedupe(safe)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        results.append(
            DistilledMemoryCandidate(
                content=safe,
                memory_type=matched_type,
                confidence=confidence,
            )
        )
        if len(results) >= max_candidates:
            break

    return results


async def llm_extract_memory_candidates(
    *,
    router: ModelRouter,
    model: str,
    user_text: str,
    assistant_text: str = "",
    max_candidates: int = 3,
) -> list[DistilledMemoryCandidate]:
    """Optional model-assisted extraction with deterministic heuristic fallback."""
    heuristic = extract_memory_candidates(user_text, assistant_text, max_candidates=max_candidates)
    if heuristic:
        return heuristic

    prompt = (
        "Extract up to 3 durable user preferences or project facts from the user message below. "
        "Ignore ephemeral greetings or one-off requests. Do not include secrets or credentials. "
        'Reply with JSON array only: [{"type":"preference"|"fact","content":"..."}] or [].\n\n'
        f"User: {user_text[:2000]}"
    )
    try:
        response = await router.completion(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            tools=None,
        )
        raw = str(response.content or "").strip()
        parsed = json.loads(raw)
        if not isinstance(parsed, list):
            return []
        candidates: list[DistilledMemoryCandidate] = []
        for item in parsed[:max_candidates]:
            if not isinstance(item, dict):
                continue
            content = str(redact(str(item.get("content") or "").strip())).strip()
            mem_type = str(item.get("type") or "fact").strip()
            if mem_type not in {"preference", "fact"}:
                mem_type = "fact"
            if len(content) >= 8 and len(content) <= 360 and REDACTED not in content:
                candidates.append(
                    DistilledMemoryCandidate(
                        content=content,
                        memory_type=mem_type,
                        confidence=0.85,
                    )
                )
        return candidates
    except Exception:
        return []


async def distill_and_save_memories(
    uow: TenantUnitOfWork,
    *,
    user_text: str,
    assistant_text: str = "",
    session_id: str | None = None,
    max_entries: int = 3,
    candidates: list[DistilledMemoryCandidate] | None = None,
) -> list[MemoryEntry]:
    """Extract, deduplicate against existing long-term memories, and persist."""
    extracted = (
        candidates
        if candidates is not None
        else extract_memory_candidates(
            user_text,
            assistant_text,
            max_candidates=max_entries,
        )
    )
    if not extracted:
        return []

    existing = await uow.memory.list_long_term(limit=200)
    existing_norms = {_normalize_for_dedupe(item.content) for item in existing}
    existing_contents = [item.content for item in existing]

    saved_entries: list[MemoryEntry] = []
    for candidate in extracted:
        if len(saved_entries) >= max_entries:
            break
        norm = _normalize_for_dedupe(candidate.content)
        if not norm or norm in existing_norms:
            continue
        if any(_token_similarity(candidate.content, prev) >= 0.80 for prev in existing_contents):
            continue

        entry = await uow.memory.save(
            MemoryEntry(
                content=candidate.content,
                type=candidate.memory_type,
                session_id=None,
                role="note",
                metadata={
                    "source": "auto_distill",
                    "confidence": candidate.confidence,
                    **({"session_id": session_id} if session_id else {}),
                },
            )
        )
        saved_entries.append(entry)
        existing_norms.add(norm)
        existing_contents.append(candidate.content)

    return saved_entries
