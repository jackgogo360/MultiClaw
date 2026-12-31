"""Evolution value objects and the deterministic failure signature."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

from multiclaw.security.redaction import redact

MAX_SUMMARY_BYTES = 8192

_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_PATH_RE = re.compile(r"(?:[A-Za-z]:)?(?:[\\/][^\s\\/:,;\"']+){2,}")
_NUMBER_RE = re.compile(r"\d+")
_SPACE_RE = re.compile(r"\s+")


def normalize_error(text: str) -> str:
    """Strip volatile tokens (ids, paths, numbers) so equivalent failures collide."""
    text = _UUID_RE.sub("<id>", text)
    text = _PATH_RE.sub("<path>", text)
    text = _NUMBER_RE.sub("<n>", text)
    return _SPACE_RE.sub(" ", text).strip().lower()[:200]


def failure_signature(*, outcome_status: str, tool_name: str = "", error_class: str = "",
                      message: str = "") -> str:
    """Stable SHA-256 signature of a failure shape; contains no raw content."""
    parts = [outcome_status, tool_name, error_class, normalize_error(message)]
    digest = hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def sanitize_summary(summary: dict[str, Any]) -> str:
    """Redact then bound a trace summary; the result is safe to persist."""
    text = json.dumps(redact(summary), ensure_ascii=False, sort_keys=True, default=str)
    if len(text.encode("utf-8")) > MAX_SUMMARY_BYTES:
        text = json.dumps({"truncated": True, "preview": text[:2000]}, ensure_ascii=False)
    return text


@dataclass(frozen=True)
class TraceRecord:
    trace_id: str
    run_id: str
    failure_signature: str
    trigger_kind: str
    outcome_status: str
    proposal_eligible: bool
    summary: dict[str, Any] = field(default_factory=dict)
