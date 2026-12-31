"""Dependency-free 5-field cron parser and next-fire calculator."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class CronExpressionError(ValueError):
    """Raised when a cron expression or timezone is invalid."""


def _parse_field(
    expr: str,
    *,
    minimum: int,
    maximum: int,
    allow_sunday_7: bool = False,
) -> frozenset[int]:
    if not expr:
        raise CronExpressionError("empty cron field")
    values: set[int] = set()
    for part in expr.split(","):
        part = part.strip()
        if not part:
            raise CronExpressionError(f"empty item in cron field {expr!r}")
        if "/" in part:
            range_part, step_part = part.split("/", 1)
            try:
                step = int(step_part)
            except ValueError as exc:
                raise CronExpressionError(f"invalid cron step {step_part!r}") from exc
            if step <= 0:
                raise CronExpressionError(f"cron step must be positive: {step}")
        else:
            range_part = part
            step = 1

        if range_part == "*":
            start, end = minimum, maximum
        elif "-" in range_part:
            left, right = range_part.split("-", 1)
            try:
                start = int(left)
                end = int(right)
            except ValueError as exc:
                raise CronExpressionError(f"invalid cron range {range_part!r}") from exc
        else:
            try:
                val = int(range_part)
            except ValueError as exc:
                raise CronExpressionError(f"invalid cron token {range_part!r}") from exc
            start, end = val, (maximum if "/" in part else val)

        effective_max = 7 if allow_sunday_7 else maximum
        if start < minimum or end > effective_max or start > end:
            raise CronExpressionError(
                f"cron value out of range [{minimum}, {effective_max}]: {range_part!r}"
            )
        for candidate in range(start, end + 1, step):
            values.add(0 if (allow_sunday_7 and candidate == 7) else candidate)
    return frozenset(values)


@dataclass(frozen=True, slots=True)
class CronSchedule:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    day_wildcard: bool
    weekday_wildcard: bool

    @classmethod
    def parse(cls, expression: str) -> "CronSchedule":
        fields = expression.strip().split()
        if len(fields) != 5:
            raise CronExpressionError(
                "cron expression must have exactly 5 fields: minute hour day month weekday"
            )
        min_f, hour_f, day_f, month_f, wday_f = fields
        return cls(
            minutes=_parse_field(min_f, minimum=0, maximum=59),
            hours=_parse_field(hour_f, minimum=0, maximum=23),
            days=_parse_field(day_f, minimum=1, maximum=31),
            months=_parse_field(month_f, minimum=1, maximum=12),
            weekdays=_parse_field(wday_f, minimum=0, maximum=6, allow_sunday_7=True),
            day_wildcard=day_f.strip() == "*",
            weekday_wildcard=wday_f.strip() == "*",
        )

    def matches(self, dt: datetime) -> bool:
        if dt.minute not in self.minutes or dt.hour not in self.hours or dt.month not in self.months:
            return False
        # Python weekday(): Monday=0 .. Sunday=6 -> convert to cron Sunday=0 .. Saturday=6
        cron_wday = (dt.weekday() + 1) % 7
        day_match = dt.day in self.days
        wday_match = cron_wday in self.weekdays
        if not self.day_wildcard and not self.weekday_wildcard:
            return day_match or wday_match
        return day_match and wday_match


def validate_timezone(timezone_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise CronExpressionError(f"unknown timezone: {timezone_name!r}") from exc


def validate_cron_expression(expression: str, timezone_name: str = "UTC") -> None:
    CronSchedule.parse(expression)
    validate_timezone(timezone_name)


def next_cron_fire_ms(
    expression: str,
    timezone_name: str,
    *,
    after_ms: int,
) -> int:
    schedule = CronSchedule.parse(expression)
    tz = validate_timezone(timezone_name)
    base_dt = datetime.fromtimestamp(after_ms / 1000.0, tz=tz)
    candidate = base_dt.replace(second=0, microsecond=0) + timedelta(minutes=1)
    # Scan up to 366 * 24 * 60 minutes (1 leap year) to find next matching slot.
    limit = 366 * 24 * 60
    for _ in range(limit):
        if schedule.matches(candidate):
            return int(candidate.timestamp() * 1000)
        candidate += timedelta(minutes=1)
    raise CronExpressionError(f"no next fire time found within 1 year for {expression!r}")
