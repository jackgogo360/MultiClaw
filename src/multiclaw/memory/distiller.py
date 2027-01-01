"""Automatic long-term memory extraction, semantic consolidation, and deduplication."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal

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
    re.compile(r"(?i)\b(?:switched|switch|migrate|migrated|moved|move)\s+(?:\w+\s+){0,2}(?:from\s+\S+\s+)?to\b"),
    re.compile(r"(?:偏好|默认使用|总是使用|请总是|不要使用|请不要|请记住|记住|以后都|回复用|改用|换成|不再使用)"),
)

_COMMITMENT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bremind\s+me\s+(?:to|about|before|by|on)\b"),
    re.compile(r"(?i)\bfollow\s+up\s+(?:on|with|about)\b"),
    re.compile(r"(?i)\bcheck\s+back\s+(?:on|with|about)\b"),
    re.compile(r"(?i)\b(?:deadline|due\s+(?:date|by|on|before))\b"),
    re.compile(r"(?i)\bdon'?t\s+let\s+me\s+forget\b"),
    re.compile(r"(?:提醒我|记得跟进|帮我跟进|跟进一下|截止日期|截止前|到期前|别忘了|不要忘记|之前(?:跟进|提交|完成|处理|汇报))"),
)

_WATCH_HINT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b(?:keep\s+an\s+eye\s+on|monitor|watch\s+for|notify\s+me\s+(?:when|if)|alert\s+me\s+(?:when|if))\b"),
    re.compile(r"(?:持续关注|帮我盯着|盯住|关注.*进展|监控一下|若有更新提醒)"),
)

_RESOLUTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b(?:already\s+(?:bought|finished|completed|done|handled|resolved|canceled|cancelled)|stop\s+reminding|no\s+longer\s+need(?:\s+reminder)?|cancel\s+(?:the\s+)?reminder)\b"),
    re.compile(r"(?:已经买好|买好了|已经完成|搞定了|不用再提醒|无需再提醒|取消提醒|已经处理|不需要再关注|不用管了)"),
)

_FACT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b(?:our|my|the)\s+(?:project|repo|repository|app|stack|database|backend|frontend|timezone|team)\s+(?:is|uses|runs)\b"),
    re.compile(r"(?i)\b(?:we|i)\s+use\s+[A-Za-z0-9_.-]+"),
    re.compile(r"(?:我们的项目|项目使用|项目规范|我的时区|技术栈是|数据库用|部署在)"),
)

_TOPIC_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("database", ("database", "postgres", "postgresql", "mysql", "sqlite", "mongodb", "redis", "数据库")),
    ("backend", ("backend", "fastapi", "django", "flask", "express", "spring", "后端")),
    ("frontend", ("frontend", "react", "vue", "svelte", "nextjs", "vite", "tailwind", "前端")),
    ("test_runner", ("pytest", "unittest", "playwright", "vitest", "jest", "测试框架", "测试")),
    ("package_manager", ("uv", "poetry", "pip", "npm", "pnpm", "yarn", "bun", "包管理")),
    ("language", ("typescript", "javascript", "python", "golang", "rust", "java", "chinese", "english", "中文", "英文")),
    ("timezone", ("timezone", "utc", "pst", "est", "asia/shanghai", "america/", "时区")),
    ("reply_style", ("reply", "respond", "format", "markdown", "json", "concise", "回复", "格式")),
)

_OVERRIDE_CUES = (
    "instead of",
    "switch to",
    "switched to",
    "migrate to",
    "migrated to",
    "no longer",
    "rather than",
    "replace",
    "now use",
    "改用",
    "换成",
    "不再使用",
    "不再用",
    "改为",
)

_ISO_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_IN_DAYS_RE = re.compile(r"(?i)(?:\bin\s+(\d{1,3})\s+days?\b|(\d{1,3})\s*天后)")


def extract_due_at_ms(text: str, *, now_ms: int | None = None) -> int | None:
    """Best-effort deterministic due timestamp extraction for commitments."""
    base_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    base_dt = datetime.fromtimestamp(base_ms / 1000.0, tz=UTC)
    iso_match = _ISO_DATE_RE.search(text)
    if iso_match:
        try:
            dt = datetime.strptime(iso_match.group(1), "%Y-%m-%d").replace(hour=9, tzinfo=UTC)
            return int(dt.timestamp() * 1000)
        except ValueError:
            pass
    in_days_match = _IN_DAYS_RE.search(text)
    if in_days_match:
        raw_days = in_days_match.group(1) or in_days_match.group(2)
        if raw_days and raw_days.isdigit():
            days = max(1, min(365, int(raw_days)))
            return int((base_dt + timedelta(days=days)).timestamp() * 1000)
    lower = text.lower()
    if "tomorrow" in lower or "明天" in text:
        return int((base_dt + timedelta(days=1)).timestamp() * 1000)
    if "next week" in lower or "下周" in text:
        return int((base_dt + timedelta(days=7)).timestamp() * 1000)
    return None


@dataclass(frozen=True, slots=True)
class DistilledMemoryCandidate:
    content: str
    memory_type: str
    confidence: float
    action: Literal["add", "supersede"] = "add"
    target_id: str | None = None
    due_at_ms: int | None = None
    recurrence: str | None = None


def _normalize_for_dedupe(value: str) -> str:
    return " ".join(_TOKEN_RE.findall(value.lower()))


def _token_similarity(a: str, b: str) -> float:
    ta = set(_TOKEN_RE.findall(a.lower()))
    tb = set(_TOKEN_RE.findall(b.lower()))
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def _infer_topic_key(text: str) -> str | None:
    lower = text.lower()
    for topic, keywords in _TOPIC_KEYWORDS:
        if any(kw in lower for kw in keywords):
            return topic
    return None


def _has_override_cue(text: str) -> bool:
    lower = text.lower()
    return any(cue in lower for cue in _OVERRIDE_CUES)


def _strip_json_fences(raw: str) -> str:
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    return cleaned


def _find_conflicting_memory(
    candidate: DistilledMemoryCandidate,
    existing: list[MemoryEntry],
) -> MemoryEntry | None:
    """Locate a non-pinned active memory that the new candidate updates or contradicts."""
    if candidate.target_id:
        for item in existing:
            if item.id == candidate.target_id and item.metadata.get("pinned") is not True:
                return item

    cand_topic = _infer_topic_key(candidate.content)
    has_override = _has_override_cue(candidate.content)
    cand_neg = bool(re.search(r"(?i)\b(?:never|avoid|no longer)\b|不要|不再", candidate.content))

    best_match: MemoryEntry | None = None
    best_score = 0.0
    for prev in existing:
        if (
            prev.metadata.get("pinned") is True
            or prev.metadata.get("superseded_by")
            or prev.metadata.get("resolved") is True
        ):
            continue
        prev_topic = _infer_topic_key(prev.content)
        sim = _token_similarity(candidate.content, prev.content)
        if cand_topic and prev_topic and cand_topic == prev_topic:
            if has_override or cand_neg or sim >= 0.25:
                if sim + 0.5 > best_score:
                    best_score = sim + 0.5
                    best_match = prev
        elif has_override and sim >= 0.35:
            if sim > best_score:
                best_score = sim
                best_match = prev
    return best_match


def extract_memory_candidates(
    user_text: str,
    assistant_text: str = "",
    *,
    max_candidates: int = 4,
    now_ms: int | None = None,
) -> list[DistilledMemoryCandidate]:
    """Deterministically extract durable preferences, facts, commitments, and watch hints."""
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
        if any(pattern.search(safe) for pattern in _RESOLUTION_PATTERNS):
            continue

        matched_type: str | None = None
        confidence = 0.0
        due_at_ms: int | None = None
        if any(pattern.search(safe) for pattern in _COMMITMENT_PATTERNS):
            matched_type = "commitment"
            confidence = 0.88
            due_at_ms = extract_due_at_ms(safe, now_ms=now_ms)
        elif any(pattern.search(safe) for pattern in _WATCH_HINT_PATTERNS):
            matched_type = "watch_hint"
            confidence = 0.85
        elif any(pattern.search(safe) for pattern in _PREFERENCE_PATTERNS):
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
                action="supersede" if _has_override_cue(safe) else "add",
                due_at_ms=due_at_ms,
            )
        )
        if len(results) >= max_candidates:
            break

    return results


async def resolve_matching_memories(
    uow: TenantUnitOfWork,
    *,
    user_text: str = "",
    entry_ids: list[str] | None = None,
    existing: list[MemoryEntry] | None = None,
    now_ms: int | None = None,
) -> list[MemoryEntry]:
    """Mark matching commitment or watch_hint memories as resolved so heartbeat stops recalling them."""
    resolved_ts = int(time.time() * 1000) if now_ms is None else int(now_ms)
    memories = existing if existing is not None else await uow.memory.list_long_term(limit=200)
    updated: list[MemoryEntry] = []

    if entry_ids:
        target_set = {item for item in entry_ids if item}
        for entry in memories:
            if entry.id not in target_set:
                continue
            if entry.metadata.get("resolved") is True:
                continue
            new_meta = dict(entry.metadata)
            new_meta["resolved"] = True
            new_meta["resolved_at_ms"] = resolved_ts
            saved = await uow.memory.update_long_term(entry.id, metadata=new_meta)
            if saved is not None:
                updated.append(saved)

    cleaned_text = str(redact(user_text or "")).strip()
    if cleaned_text and any(pattern.search(cleaned_text) for pattern in _RESOLUTION_PATTERNS):
        note = cleaned_text[:160]
        for entry in memories:
            if entry.type not in {"commitment", "watch_hint"}:
                continue
            if entry.metadata.get("resolved") is True or entry.metadata.get("superseded_by"):
                continue
            if _token_similarity(cleaned_text, entry.content) >= 0.22:
                new_meta = dict(entry.metadata)
                new_meta["resolved"] = True
                new_meta["resolved_at_ms"] = resolved_ts
                new_meta["resolution_note"] = note
                saved = await uow.memory.update_long_term(entry.id, metadata=new_meta)
                if saved is not None and all(u.id != saved.id for u in updated):
                    updated.append(saved)

    return updated


async def llm_extract_memory_candidates(
    *,
    router: ModelRouter,
    model: str,
    user_text: str,
    assistant_text: str = "",
    existing_memories: list[MemoryEntry] | None = None,
    max_candidates: int = 3,
) -> list[DistilledMemoryCandidate]:
    """Model-assisted extraction and conflict consolidation with deterministic fallback."""
    heuristic = extract_memory_candidates(user_text, assistant_text, max_candidates=max_candidates)
    existing_summary = "\n".join(
        f"- id={item.id} type={item.type} pinned={bool(item.metadata.get('pinned'))}: {item.content[:200]}"
        for item in (existing_memories or [])[:25]
        if not item.metadata.get("superseded_by") and item.metadata.get("resolved") is not True
    )

    prompt = (
        "Extract up to 3 durable user preferences, project facts, follow-up commitments, or watch hints from the turn below. "
        "Ignore ephemeral greetings or one-off tasks. Never include secrets or tokens. "
        "If a new statement updates or contradicts an existing non-pinned memory, set action='supersede' "
        "and target_id to that memory's id; otherwise set action='add' and target_id=null.\n"
        'Reply with JSON array only: '
        '[{"action":"add"|"supersede","target_id":string|null,"type":"preference"|"fact"|"commitment"|"watch_hint","content":"..."}] or [].\n\n'
        + (f"Existing active memories:\n{existing_summary}\n\n" if existing_summary else "")
        + f"User: {user_text[:2000]}"
    )
    if assistant_text.strip():
        prompt += f"\nAssistant: {assistant_text[:800]}"

    try:
        response = await router.completion(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            tools=None,
        )
        raw = _strip_json_fences(str(getattr(response, "content", response) or ""))
        parsed = json.loads(raw)
        if not isinstance(parsed, list):
            return heuristic
        candidates: list[DistilledMemoryCandidate] = []
        valid_ids = {item.id for item in (existing_memories or []) if item.metadata.get("pinned") is not True}
        for item in parsed[:max_candidates]:
            if not isinstance(item, dict):
                continue
            content = str(redact(str(item.get("content") or "").strip())).strip()
            mem_type = str(item.get("type") or "fact").strip()
            if mem_type not in {"preference", "fact", "commitment", "watch_hint"}:
                mem_type = "fact"
            action_raw = str(item.get("action") or "add").strip().lower()
            action: Literal["add", "supersede"] = "supersede" if action_raw == "supersede" else "add"
            target_id_raw = item.get("target_id")
            target_id = (
                str(target_id_raw).strip()
                if isinstance(target_id_raw, str) and target_id_raw.strip() in valid_ids
                else None
            )
            if action == "supersede" and target_id is None:
                action = "add"
            due_raw = item.get("due_at_ms")
            due_at_ms = int(due_raw) if isinstance(due_raw, int) and due_raw > 0 else (
                extract_due_at_ms(content) if mem_type == "commitment" else None
            )
            recurrence_raw = item.get("recurrence")
            recurrence = str(recurrence_raw).strip()[:64] if isinstance(recurrence_raw, str) and recurrence_raw.strip() else None
            if 8 <= len(content) <= 360 and REDACTED not in content:
                candidates.append(
                    DistilledMemoryCandidate(
                        content=content,
                        memory_type=mem_type,
                        confidence=0.92,
                        action=action,
                        target_id=target_id,
                        due_at_ms=due_at_ms,
                        recurrence=recurrence,
                    )
                )
        return candidates or heuristic
    except Exception:
        return heuristic


async def distill_and_save_memories(
    uow: TenantUnitOfWork,
    *,
    user_text: str,
    assistant_text: str = "",
    session_id: str | None = None,
    max_entries: int = 3,
    candidates: list[DistilledMemoryCandidate] | None = None,
    router: ModelRouter | None = None,
    model: str | None = None,
) -> list[MemoryEntry]:
    """Extract, resolve completed reminders, consolidate conflicts, and persist."""
    existing = await uow.memory.list_long_term(limit=200)
    resolved_entries = await resolve_matching_memories(
        uow,
        user_text=user_text,
        existing=existing,
    )
    if resolved_entries:
        resolved_ids = {item.id for item in resolved_entries}
        existing = [item for item in existing if item.id not in resolved_ids]

    if candidates is not None:
        extracted = candidates
    elif router is not None and model:
        extracted = await llm_extract_memory_candidates(
            router=router,
            model=model,
            user_text=user_text,
            assistant_text=assistant_text,
            existing_memories=existing,
            max_candidates=max_entries,
        )
    else:
        extracted = extract_memory_candidates(
            user_text,
            assistant_text,
            max_candidates=max_entries,
        )

    if not extracted:
        return []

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

        conflict = _find_conflicting_memory(candidate, existing)
        topic = _infer_topic_key(candidate.content)
        new_meta: dict[str, object] = {
            "source": "llm_distill" if (router is not None and model) else "auto_distill",
            "confidence": candidate.confidence,
            "hit_count": 0,
            **({"topic": topic} if topic else {}),
            **({"session_id": session_id} if session_id else {}),
            **({"supersedes": conflict.id} if conflict is not None else {}),
        }
        if candidate.memory_type in {"commitment", "watch_hint"}:
            new_meta["resolved"] = False
            if candidate.due_at_ms is not None:
                new_meta["due_at_ms"] = candidate.due_at_ms
            if candidate.recurrence:
                new_meta["recurrence"] = candidate.recurrence

        entry = await uow.memory.save(
            MemoryEntry(
                content=candidate.content,
                type=candidate.memory_type,
                session_id=None,
                role="note",
                metadata=new_meta,
            )
        )

        if conflict is not None:
            old_meta = dict(conflict.metadata)
            old_meta["superseded_by"] = entry.id
            await uow.memory.update_long_term(conflict.id, metadata=old_meta)
            existing = [item for item in existing if item.id != conflict.id]
            existing_norms = {_normalize_for_dedupe(item.content) for item in existing}
            existing_contents = [item.content for item in existing]

        saved_entries.append(entry)
        existing.append(entry)
        existing_norms.add(norm)
        existing_contents.append(candidate.content)

    return saved_entries
