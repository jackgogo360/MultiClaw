"""Domain dataclasses and constants for Proactive Heartbeat monitoring."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

HeartbeatWatchType = Literal["url", "topic"]
HeartbeatAlertCategory = Literal[
    "morning_brief",
    "watch_update",
    "memory_reminder",
    "workspace_digest",
]
HeartbeatAlertStatus = Literal["unread", "acted", "dismissed"]

HEARTBEAT_WATCH_TYPES = frozenset({"url", "topic"})
HEARTBEAT_ALERT_CATEGORIES = frozenset(
    {"morning_brief", "watch_update", "memory_reminder", "workspace_digest"}
)
HEARTBEAT_ALERT_STATUSES = frozenset({"unread", "acted", "dismissed"})


@dataclass(frozen=True, slots=True)
class HeartbeatConfigRecord:
    tenant_id: str
    workspace_id: str
    enabled: bool
    interval_minutes: int
    morning_brief_enabled: bool
    morning_brief_cron: str
    timezone: str
    quiet_hours_start: str | None
    quiet_hours_end: str | None
    max_notifications_per_day: int
    daily_token_budget: int
    next_check_at_ms: int | None
    last_checked_at_ms: int | None
    last_morning_brief_day: str | None
    last_snapshot: dict[str, Any]
    version: int
    created_at: int
    updated_at: int


@dataclass(frozen=True, slots=True)
class HeartbeatWatchRecord:
    watch_id: str
    tenant_id: str
    workspace_id: str
    name: str
    watch_type: str
    target: str
    criteria: str
    interval_minutes: int
    next_check_at_ms: int | None
    last_checked_at_ms: int | None
    last_content_hash: str | None
    last_snapshot_excerpt: str | None
    enabled: bool
    created_at: int
    updated_at: int


@dataclass(frozen=True, slots=True)
class HeartbeatAlertRecord:
    alert_id: str
    tenant_id: str
    workspace_id: str
    category: str
    dedupe_key: str
    title: str
    summary: str
    evidence: dict[str, Any]
    suggested_prompt: str
    session_id: str | None
    status: str
    created_at: int
    updated_at: int


@dataclass(frozen=True, slots=True)
class HeartbeatUsageDailyRecord:
    tenant_id: str
    workspace_id: str
    day_utc: str
    tokens_used: int
    notifications_sent: int
    updated_at: int


@dataclass(frozen=True, slots=True)
class SignalDelta:
    source: Literal["memory", "workspace", "watch"]
    category: str
    dedupe_key: str
    title: str
    summary: str
    evidence: dict[str, Any] = field(default_factory=dict)
    watch_id: str | None = None
    memory_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class TriageDecisionItem:
    category: str
    title: str
    summary: str
    suggested_prompt: str
    dedupe_key: str
    evidence: dict[str, Any] = field(default_factory=dict)
    watch_id: str | None = None
    memory_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class TriageDecision:
    should_notify: bool
    items: tuple[TriageDecisionItem, ...]
    tokens_used: int = 0
    reason: str = ""


@dataclass(frozen=True, slots=True)
class HeartbeatRunOutcome:
    status: Literal[
        "completed",
        "skipped_disabled",
        "skipped_quiet_hours",
        "skipped_budget",
        "skipped_no_credentials",
        "skipped_no_changes",
        "suppressed_by_triage",
        "suppressed_cooldown",
    ]
    deltas_count: int = 0
    morning_brief_due: bool = False
    tokens_used: int = 0
    alerts: tuple[HeartbeatAlertRecord, ...] = ()
    error_detail: str | None = None
