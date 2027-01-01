"""Deterministic Stage 1 collector for NetworkPolicy-protected web URL and topic watches."""

from __future__ import annotations

import difflib
import hashlib
import inspect
import json
import re
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urljoin

import httpx

from multiclaw.heartbeat.models import HeartbeatConfigRecord, HeartbeatWatchRecord, SignalDelta
from multiclaw.security.redaction import redact
from multiclaw.storage.uow import TenantUnitOfWork
from multiclaw.tools.network_policy import NetworkPolicy, NetworkPolicyError
from multiclaw.tools.web_fetch import DEFAULT_HEADERS
from multiclaw.tools.web_search import _BingEngine, _DuckDuckGoEngine

FetchCallable = Callable[[str], str | Awaitable[str]]
SearchCallable = Callable[[str, int], list[dict[str, str]] | Awaitable[list[dict[str, str]]]]

_MAX_EXCERPT_CHARS = 4000
_MAX_HTML_BYTES = 2_000_000


def _extract_clean_text(html_or_text: str) -> str:
    raw = html_or_text[:_MAX_HTML_BYTES]
    text = raw
    if "<" in raw and ">" in raw:
        try:
            import trafilatura

            extracted = trafilatura.extract(
                raw,
                include_links=False,
                include_tables=True,
                include_comments=False,
                favor_recall=True,
            )
            if extracted:
                text = extracted
        except Exception:
            pass
        if text is raw:
            stripped = re.sub(r"<script[^>]*>.*?</script>", " ", raw, flags=re.DOTALL | re.IGNORECASE)
            stripped = re.sub(r"<style[^>]*>.*?</style>", " ", stripped, flags=re.DOTALL | re.IGNORECASE)
            stripped = re.sub(r"<[^>]+>", " ", stripped)
            text = stripped
    normalized = " ".join(text.split()).strip()
    return str(redact(normalized))[:_MAX_EXCERPT_CHARS]


async def _default_fetch_url(url: str, network_policy: NetworkPolicy) -> str:
    current = network_policy.validate_url(url)
    redirects = 0
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=False, headers=DEFAULT_HEADERS) as client:
        while True:
            resp = await client.get(current)
            if resp.status_code not in {301, 302, 303, 307, 308}:
                resp.raise_for_status()
                return resp.text[:_MAX_HTML_BYTES]
            location = resp.headers.get("Location")
            if not location:
                resp.raise_for_status()
                return resp.text[:_MAX_HTML_BYTES]
            if redirects >= 5:
                raise NetworkPolicyError("too many redirects")
            current = network_policy.validate_url(urljoin(current, location))
            redirects += 1


async def _default_search_topic(query: str, max_results: int = 5) -> list[dict[str, str]]:
    for engine in (_DuckDuckGoEngine(), _BingEngine()):
        try:
            resp = engine.search(query, max_results=max_results)
        except Exception:
            continue
        results = resp.get("results") or []
        if results:
            cleaned: list[dict[str, str]] = []
            for item in results[:max_results]:
                if not isinstance(item, dict):
                    continue
                url = str(item.get("url") or "").strip()
                if not url:
                    continue
                cleaned.append(
                    {
                        "url": url,
                        "title": str(redact(str(item.get("title") or "").strip()))[:200],
                        "snippet": str(redact(str(item.get("snippet") or "").strip()))[:300],
                    }
                )
            if cleaned:
                return cleaned
    return []


def _parse_topic_urls(excerpt: str | None) -> list[str]:
    if not excerpt:
        return []
    try:
        parsed = json.loads(excerpt)
    except ValueError:
        return []
    if isinstance(parsed, dict) and isinstance(parsed.get("urls"), list):
        return [str(u) for u in parsed["urls"] if isinstance(u, str)]
    if isinstance(parsed, list):
        return [str(u) for u in parsed if isinstance(u, str)]
    return []


def _bounded_text_diff(previous: str, current: str, *, max_chars: int = 1200) -> str:
    prev_lines = [line.strip() for line in re.split(r"(?<=[。.!?])\s+", previous) if line.strip()]
    curr_lines = [line.strip() for line in re.split(r"(?<=[。.!?])\s+", current) if line.strip()]
    diff_lines = list(
        difflib.unified_diff(
            prev_lines[:80],
            curr_lines[:80],
            fromfile="previous",
            tofile="current",
            lineterm="",
            n=1,
        )
    )
    rendered = "\n".join(diff_lines) if diff_lines else f"Previous:\n{previous[:400]}\n\nCurrent:\n{current[:400]}"
    return rendered[:max_chars]


async def collect_web_watch_signals(
    uow: TenantUnitOfWork,
    config: HeartbeatConfigRecord,
    *,
    now_ms: int,
    network_policy: NetworkPolicy | None = None,
    fetch_fn: FetchCallable | None = None,
    search_fn: SearchCallable | None = None,
    force_all: bool = False,
) -> list[SignalDelta]:
    """Check due watches deterministically; emits SignalDelta only on concrete content/result diffs."""
    del config
    policy = network_policy or NetworkPolicy(allow_private_networks=False)
    due_watches = await uow.heartbeat.list_due_watches(now_ms=now_ms, force_all=force_all)
    deltas: list[SignalDelta] = []

    for watch in due_watches:
        next_check = now_ms + max(5, watch.interval_minutes) * 60_000
        if watch.watch_type == "url":
            delta = await _process_url_watch(
                uow,
                watch,
                now_ms=now_ms,
                next_check_at_ms=next_check,
                policy=policy,
                fetch_fn=fetch_fn,
            )
        else:
            delta = await _process_topic_watch(
                uow,
                watch,
                now_ms=now_ms,
                next_check_at_ms=next_check,
                search_fn=search_fn,
            )
        if delta is not None:
            deltas.append(delta)

    return deltas


async def _process_url_watch(
    uow: TenantUnitOfWork,
    watch: HeartbeatWatchRecord,
    *,
    now_ms: int,
    next_check_at_ms: int,
    policy: NetworkPolicy,
    fetch_fn: FetchCallable | None,
) -> SignalDelta | None:
    try:
        validated_url = policy.validate_url(watch.target)
        if fetch_fn is not None:
            maybe = fetch_fn(validated_url)
            raw_text = await maybe if inspect.isawaitable(maybe) else str(maybe)
        else:
            raw_text = await _default_fetch_url(validated_url, policy)
    except NetworkPolicyError:
        await uow.heartbeat.update_watch(
            watch.watch_id,
            last_checked_at_ms=now_ms,
            next_check_at_ms=next_check_at_ms,
            update_next_check=True,
        )
        return None
    except Exception:
        await uow.heartbeat.update_watch(
            watch.watch_id,
            last_checked_at_ms=now_ms,
            next_check_at_ms=next_check_at_ms,
            update_next_check=True,
        )
        return None

    clean_excerpt = _extract_clean_text(str(raw_text or ""))
    content_hash = hashlib.sha256(clean_excerpt.encode("utf-8")).hexdigest()
    prev_hash = watch.last_content_hash
    prev_excerpt = watch.last_snapshot_excerpt or ""

    await uow.heartbeat.update_watch(
        watch.watch_id,
        last_checked_at_ms=now_ms,
        next_check_at_ms=next_check_at_ms,
        update_next_check=True,
        last_content_hash=content_hash,
        last_snapshot_excerpt=clean_excerpt,
    )

    if prev_hash is None or prev_hash == content_hash:
        return None

    diff_snippet = _bounded_text_diff(prev_excerpt, clean_excerpt)
    criteria_note = f" (Criteria: {watch.criteria})" if watch.criteria else ""
    return SignalDelta(
        source="watch",
        category="watch_update",
        dedupe_key=f"watch:{watch.watch_id}:{content_hash[:16]}",
        title=f"Watch Update: {watch.name}",
        summary=f"Watched URL changed: {watch.target}{criteria_note}",
        evidence={
            "watch_id": watch.watch_id,
            "watch_name": watch.name,
            "watch_type": "url",
            "target": watch.target,
            "criteria": watch.criteria,
            "previous_hash": prev_hash,
            "current_hash": content_hash,
            "diff_snippet": diff_snippet,
        },
        watch_id=watch.watch_id,
    )


async def _process_topic_watch(
    uow: TenantUnitOfWork,
    watch: HeartbeatWatchRecord,
    *,
    now_ms: int,
    next_check_at_ms: int,
    search_fn: SearchCallable | None,
) -> SignalDelta | None:
    try:
        if search_fn is not None:
            maybe = search_fn(watch.target, 5)
            results = await maybe if inspect.isawaitable(maybe) else list(maybe)
        else:
            results = await _default_search_topic(watch.target, max_results=5)
    except Exception:
        await uow.heartbeat.update_watch(
            watch.watch_id,
            last_checked_at_ms=now_ms,
            next_check_at_ms=next_check_at_ms,
            update_next_check=True,
        )
        return None

    normalized: list[dict[str, str]] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        normalized.append(
            {
                "url": url,
                "title": str(redact(str(item.get("title") or "").strip()))[:200],
                "snippet": str(redact(str(item.get("snippet") or "").strip()))[:300],
            }
        )
    if not normalized:
        await uow.heartbeat.update_watch(
            watch.watch_id,
            last_checked_at_ms=now_ms,
            next_check_at_ms=next_check_at_ms,
            update_next_check=True,
        )
        return None

    prev_urls = set(_parse_topic_urls(watch.last_snapshot_excerpt))
    current_urls = [item["url"] for item in normalized]
    new_items = [item for item in normalized if item["url"] not in prev_urls]

    combined_urls = list(dict.fromkeys([*current_urls, *prev_urls]))[:40]
    snapshot_payload = json.dumps({"urls": combined_urls}, ensure_ascii=False, separators=(",", ":"))
    new_hash = hashlib.sha256(
        "\n".join(sorted(item["url"] for item in normalized)).encode("utf-8")
    ).hexdigest()

    is_baseline = watch.last_content_hash is None
    await uow.heartbeat.update_watch(
        watch.watch_id,
        last_checked_at_ms=now_ms,
        next_check_at_ms=next_check_at_ms,
        update_next_check=True,
        last_content_hash=new_hash,
        last_snapshot_excerpt=snapshot_payload,
    )

    if is_baseline or not new_items:
        return None

    headlines = "; ".join(
        f"{item['title'] or item['url']} ({item['url']})" for item in new_items[:3]
    )
    criteria_note = f" (Criteria: {watch.criteria})" if watch.criteria else ""
    return SignalDelta(
        source="watch",
        category="watch_update",
        dedupe_key=f"watch:{watch.watch_id}:{new_hash[:16]}",
        title=f"Topic Update: {watch.name}",
        summary=f"New results for topic '{watch.target}'{criteria_note}: {headlines}",
        evidence={
            "watch_id": watch.watch_id,
            "watch_name": watch.name,
            "watch_type": "topic",
            "target": watch.target,
            "criteria": watch.criteria,
            "new_results": new_items[:5],
        },
        watch_id=watch.watch_id,
    )
