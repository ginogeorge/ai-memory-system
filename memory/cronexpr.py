"""A small cron-expression reader: five fields, and the previous time one fired.

Supported in each field: ``*``, a number, a list (``1,15``), a range (``9-17``), a step
(``*/15`` or ``0-30/10``). Day-of-week is 0-7 (0 and 7 are Sunday). As in classic cron, when
both day-of-month and day-of-week are restricted a day matches if either one does.
Times are naive; pick one zone (UTC here) and use it everywhere.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from .errors import MemorySystemError


class CronError(MemorySystemError):
    """The expression is not a valid five-field cron expression."""


_FIELDS = (("minute", 0, 59), ("hour", 0, 23), ("day of month", 1, 31), ("month", 1, 12), ("day of week", 0, 7))
SEARCH_DAYS = 366 * 5


def _parse_field(text: str, name: str, lo: int, hi: int) -> frozenset[int]:
    values: set[int] = set()
    for part in text.split(","):
        if not part:
            raise CronError(f"empty item in the {name} field")
        rng, slash, step_text = part.partition("/")
        step = 1
        if slash:
            if not step_text.isdigit() or int(step_text) < 1:
                raise CronError(f"bad step {step_text!r} in the {name} field")
            step = int(step_text)
        if rng == "*":
            start, end = lo, hi
        elif "-" in rng:
            a, _, b = rng.partition("-")
            if not (a.isdigit() and b.isdigit()):
                raise CronError(f"bad range {rng!r} in the {name} field")
            start, end = int(a), int(b)
        elif rng.isdigit():
            start = int(rng)
            end = hi if slash else start
        else:
            raise CronError(f"cannot read {part!r} in the {name} field")
        if not (lo <= start <= hi and lo <= end <= hi) or start > end:
            raise CronError(f"{part!r} is outside {lo}-{hi} in the {name} field")
        values.update(range(start, end + 1, step))
    return frozenset(values)


@dataclass(frozen=True)
class CronExpr:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]  # 0 = Sunday
    dom_star: bool
    dow_star: bool
    text: str

    def day_matches(self, day: datetime) -> bool:
        """Does this calendar day match month, day-of-month and day-of-week?"""
        if day.month not in self.months:
            return False
        dom_ok = day.day in self.days
        dow_ok = (day.isoweekday() % 7) in self.weekdays
        if not self.dom_star and not self.dow_star:
            return dom_ok or dow_ok
        return dom_ok and dow_ok

    def matches(self, moment: datetime) -> bool:
        """Does the expression fire at this exact minute?"""
        return moment.minute in self.minutes and moment.hour in self.hours and self.day_matches(moment)


def parse(expr: str) -> CronExpr:
    """Parse a five-field expression or raise :class:`CronError`."""
    parts = expr.split()
    if len(parts) != 5:
        raise CronError(f"a cron expression has 5 fields, got {len(parts)}: {expr!r}")
    sets = [_parse_field(p, n, lo, hi) for p, (n, lo, hi) in zip(parts, _FIELDS)]
    weekdays = frozenset(d % 7 for d in sets[4])
    return CronExpr(sets[0], sets[1], sets[2], sets[3], weekdays, parts[2] == "*", parts[4] == "*", " ".join(parts))


def previous_fire(expr: str | CronExpr, now: datetime) -> datetime:
    """The latest time at or before ``now`` (to the minute) at which the expression fires."""
    cron = parse(expr) if isinstance(expr, str) else expr
    now = now.replace(second=0, microsecond=0)
    for back in range(SEARCH_DAYS):
        day = (now - timedelta(days=back)).replace(hour=0, minute=0)
        if not cron.day_matches(day):
            continue
        for hour in sorted(cron.hours, reverse=True):
            for minute in sorted(cron.minutes, reverse=True):
                moment = day.replace(hour=hour, minute=minute)
                if moment <= now:
                    return moment
    raise CronError(f"{cron.text!r} never fires in the last {SEARCH_DAYS} days")


def next_fire(expr: str | CronExpr, now: datetime) -> datetime:
    """The first time strictly after ``now`` at which the expression fires."""
    cron = parse(expr) if isinstance(expr, str) else expr
    now = now.replace(second=0, microsecond=0)
    for ahead in range(SEARCH_DAYS):
        day = (now + timedelta(days=ahead)).replace(hour=0, minute=0)
        if not cron.day_matches(day):
            continue
        for hour in sorted(cron.hours):
            for minute in sorted(cron.minutes):
                moment = day.replace(hour=hour, minute=minute)
                if moment > now:
                    return moment
    raise CronError(f"{cron.text!r} never fires in the next {SEARCH_DAYS} days")
