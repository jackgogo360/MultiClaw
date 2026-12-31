from __future__ import annotations

from contextlib import asynccontextmanager
from contextvars import ContextVar
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import time

from multiclaw.security.redaction import redact_trace_attributes


class InvalidMetricLabelError(ValueError):
    pass


def _escape_prom_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


@dataclass(slots=True)
class OperationalMetrics:
    _ALLOWED_LABELS = frozenset(
        {
            "backend",
            "profile",
            "operation",
            "status",
            "error_class",
            "recovery_strategy",
        }
    )
    _FORBIDDEN_LABELS = frozenset(
        {
            "tenant_id",
            "workspace_id",
            "session_id",
            "run_id",
            "request_id",
            "email",
            "provider_name",
            "path",
        }
    )

    counters: dict[tuple[str, tuple[tuple[str, str], ...]], int] = field(default_factory=dict)
    summaries: dict[tuple[str, tuple[tuple[str, str], ...]], dict[str, float]] = field(
        default_factory=dict
    )

    def increment(self, name: str, *, labels: Mapping[str, object] | None = None, value: int = 1) -> int:
        normalized = self._normalize_labels(labels or {})
        key = (name, tuple(sorted(normalized.items())))
        self.counters[key] = self.counters.get(key, 0) + value
        return self.counters[key]

    def observe(self, name: str, value: float, *, labels: Mapping[str, object] | None = None) -> None:
        normalized = self._normalize_labels(labels or {})
        key = (name, tuple(sorted(normalized.items())))
        bucket = self.summaries.get(key)
        if bucket is None:
            self.summaries[key] = {"count": 1.0, "sum": float(value), "max": float(value)}
        else:
            bucket["count"] += 1.0
            bucket["sum"] += float(value)
            if float(value) > bucket["max"]:
                bucket["max"] = float(value)

    def _normalize_labels(self, labels: Mapping[str, object]) -> dict[str, str]:
        normalized: dict[str, str] = {}
        for key, raw_value in labels.items():
            if key in self._FORBIDDEN_LABELS or key not in self._ALLOWED_LABELS:
                raise InvalidMetricLabelError(f"invalid metric label: {key}")
            normalized[key] = str(raw_value)
        return normalized

    def clear(self) -> None:
        self.counters.clear()
        self.summaries.clear()


def render_prometheus(metrics: OperationalMetrics) -> str:
    """Render counters and duration summaries in Prometheus text exposition format."""
    lines: list[str] = []
    seen_types: set[str] = set()

    for (name, label_items), value in sorted(metrics.counters.items()):
        if name not in seen_types:
            lines.append(f"# TYPE {name} counter")
            seen_types.add(name)
        label_str = ",".join(
            f'{k}="{_escape_prom_label(v)}"' for k, v in label_items
        )
        metric_expr = f"{name}{{{label_str}}}" if label_str else name
        lines.append(f"{metric_expr} {value}")

    for (name, label_items), stats in sorted(metrics.summaries.items()):
        if name not in seen_types:
            lines.append(f"# TYPE {name} summary")
            seen_types.add(name)
        label_str = ",".join(
            f'{k}="{_escape_prom_label(v)}"' for k, v in label_items
        )
        suffix_labels = f"{{{label_str}}}" if label_str else ""
        lines.append(f"{name}_count{suffix_labels} {int(stats['count'])}")
        lines.append(f"{name}_sum{suffix_labels} {stats['sum']:g}")
        lines.append(f"{name}_max{suffix_labels} {stats['max']:g}")

    return ("\n".join(lines) + "\n") if lines else ""


@dataclass(slots=True)
class TraceEventSink:
    events: list[tuple[str, dict[str, object]]] = field(default_factory=list)
    otlp_endpoint: str = ""
    service_name: str = "multiclaw"
    exporter: Callable[[str, dict[str, object]], None] | None = None

    def record(self, name: str, attributes: Mapping[str, object]) -> None:
        sanitized = sanitize_trace_attributes(attributes)
        self.events.append((name, sanitized))
        if self.exporter is not None:
            try:
                export_attrs = dict(sanitized)
                export_attrs.setdefault("timestamp_ms", int(time.time() * 1000))
                self.exporter(name, export_attrs)
            except Exception:  # noqa: BLE001 - trace export must never fail caller operations
                pass

    def clear(self) -> None:
        self.events.clear()


_DEFAULT_METRICS = OperationalMetrics()
_DEFAULT_TRACE_SINK = TraceEventSink()
_BOUND_METRICS: ContextVar[OperationalMetrics] = ContextVar("observability_metrics", default=_DEFAULT_METRICS)
_BOUND_TRACE_SINK: ContextVar[TraceEventSink] = ContextVar("observability_trace_sink", default=_DEFAULT_TRACE_SINK)


@asynccontextmanager
async def observability_scope(
    *,
    metrics: OperationalMetrics | None = None,
    trace_sink: TraceEventSink | None = None,
):
    metric_token = _BOUND_METRICS.set(metrics or _DEFAULT_METRICS)
    trace_token = _BOUND_TRACE_SINK.set(trace_sink or _DEFAULT_TRACE_SINK)
    try:
        yield
    finally:
        _BOUND_METRICS.reset(metric_token)
        _BOUND_TRACE_SINK.reset(trace_token)


def current_metrics() -> OperationalMetrics:
    return _BOUND_METRICS.get()


def current_trace_sink() -> TraceEventSink:
    return _BOUND_TRACE_SINK.get()


def increment_metric(name: str, *, labels: Mapping[str, object] | None = None, value: int = 1) -> int:
    return current_metrics().increment(name, labels=labels, value=value)


def observe_metric(name: str, value: float, *, labels: Mapping[str, object] | None = None) -> None:
    current_metrics().observe(name, value, labels=labels)


def record_trace_event(name: str, *, attributes: Mapping[str, object]) -> None:
    current_trace_sink().record(name, attributes)


def record_plan_operation(
    operation: str,
    *,
    status: str = "succeeded",
    error_class: str = "none",
    attributes: Mapping[str, object] | None = None,
) -> None:
    """Record a Plan lifecycle operation using bounded metric dimensions.

    Plan and run identifiers are deliberately accepted only as trace
    attributes; ``OperationalMetrics`` rejects them as labels.  Callers may
    include provider/error details in ``attributes`` because the trace sink
    applies the shared redaction policy before retaining them.
    """

    increment_metric(
        "multiclaw_plan_operations_total",
        labels={
            "operation": str(operation)[:64],
            "status": str(status)[:32],
            "error_class": str(error_class)[:64],
        },
    )
    trace_attributes = dict(attributes or {})
    trace_attributes.setdefault("status", status)
    if error_class != "none":
        trace_attributes.setdefault("error_class", error_class)
    record_trace_event(f"plan_{str(operation)[:64]}", attributes=trace_attributes)


def observe_database_error(error: BaseException, *, backend: str, operation: str) -> None:
    message = str(error).lower()
    if "database is locked" in message:
        increment_metric(
            "multiclaw_sqlite_busy_total",
            labels={"backend": backend, "operation": operation, "status": "error", "error_class": "sqlite_busy"},
        )
        record_trace_event(
            "sqlite_busy",
            attributes={"backend": backend, "operation": operation, "error": str(error)},
        )
    if "lock wait timeout exceeded" in message or "lock timeout" in message:
        increment_metric(
            "multiclaw_mysql_lock_timeout_total",
            labels={"backend": backend, "operation": operation, "status": "error", "error_class": "mysql_lock_timeout"},
        )
        record_trace_event(
            "mysql_lock_timeout",
            attributes={"backend": backend, "operation": operation, "error": str(error)},
        )


def sanitize_trace_attributes(attributes: Mapping[str, object]) -> dict[str, object]:
    return redact_trace_attributes(attributes)
