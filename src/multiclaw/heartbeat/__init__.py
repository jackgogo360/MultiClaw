"""Proactive Heartbeat package: Stage 1 deterministic collectors, Stage 2 triage, and multi-surface dispatch."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from multiclaw.heartbeat.models import (
    HeartbeatAlertRecord,
    HeartbeatConfigRecord,
    HeartbeatRunOutcome,
    HeartbeatUsageDailyRecord,
    HeartbeatWatchRecord,
    SignalDelta,
    TriageDecision,
    TriageDecisionItem,
)

if TYPE_CHECKING:
    from multiclaw.heartbeat.dispatcher import ProactiveDispatcher
    from multiclaw.heartbeat.repository import HeartbeatRepository, list_due_heartbeat_configs
    from multiclaw.heartbeat.triage import (
        execute_heartbeat_cycle,
        is_within_quiet_hours,
        morning_brief_slot_info,
        validate_quiet_hours,
    )
    from multiclaw.heartbeat.worker import HeartbeatWorker

__all__ = [
    "HeartbeatAlertRecord",
    "HeartbeatConfigRecord",
    "HeartbeatRepository",
    "HeartbeatRunOutcome",
    "HeartbeatUsageDailyRecord",
    "HeartbeatWatchRecord",
    "HeartbeatWorker",
    "ProactiveDispatcher",
    "SignalDelta",
    "TriageDecision",
    "TriageDecisionItem",
    "execute_heartbeat_cycle",
    "is_within_quiet_hours",
    "list_due_heartbeat_configs",
    "morning_brief_slot_info",
    "validate_quiet_hours",
]


def __getattr__(name: str) -> Any:
    if name == "ProactiveDispatcher":
        from multiclaw.heartbeat.dispatcher import ProactiveDispatcher

        return ProactiveDispatcher
    if name in {"HeartbeatRepository", "list_due_heartbeat_configs"}:
        from multiclaw.heartbeat import repository

        return getattr(repository, name)
    if name in {
        "execute_heartbeat_cycle",
        "is_within_quiet_hours",
        "morning_brief_slot_info",
        "validate_quiet_hours",
    }:
        from multiclaw.heartbeat import triage

        return getattr(triage, name)
    if name == "HeartbeatWorker":
        from multiclaw.heartbeat.worker import HeartbeatWorker

        return HeartbeatWorker
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
