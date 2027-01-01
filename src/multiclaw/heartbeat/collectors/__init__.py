"""Stage 1 collector package for Proactive Heartbeat."""

from multiclaw.heartbeat.collectors.memory_signals import collect_memory_signals
from multiclaw.heartbeat.collectors.web_watch import collect_web_watch_signals
from multiclaw.heartbeat.collectors.workspace_diff import collect_workspace_diff_signals

__all__ = [
    "collect_memory_signals",
    "collect_web_watch_signals",
    "collect_workspace_diff_signals",
]
