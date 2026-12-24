"""Time matching for the scheduler plugin (pure functions, standard library only).

A rule fires when the current minute matches its time condition:

- ``cron``: a standard 5-field expression ``minute hour day-of-month month
  day-of-week``. Supported: ``*``, ``*/n``, ``a-b``, ``a-b/n``, ``a,b,c`` and
  English names (``mon-fri``, ``jan``). Field bounds follow the usual cron
  ranges; names are case-insensitive. When both day-of-month and day-of-week
  are restricted (neither is ``*``), a minute matches if **either** does (the
  standard cron union); when only one is restricted, the other is implied.

- ``once_at``: a single moment. Accepted formats: ``YYYY-MM-DD HH:MM``,
  ``YYYY-MM-DDTHH:MM[:SS]`` (ISO 8601, with or without seconds) and
  ``YYYY-MM-DD HH:MM:SS``. A value with a trailing ``Z`` or a numeric UTC
  offset is interpreted in that offset; otherwise it is in the plugin's
  configured timezone.

Every function takes a timezone-aware ``datetime`` and works on minute
granularity: seconds are ignored.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
           "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
_WEEKDAYS = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}

# cron field name -> (smallest, largest) allowed value. The weekday field
# accepts 0-7 where both 0 and 7 mean Sunday; parse_field folds 7 into 0.
_FIELD_BOUNDS = {"minute": (0, 59), "hour": (0, 23), "day": (1, 31),
                 "month": (1, 12), "weekday": (0, 7)}


class ScheduleError(ValueError):
    """A rule's time condition is invalid. The message names the problem."""


# ---- timezones ----
#
# ``zoneinfo`` reads the operating system's tz database, which Windows does
# not ship (Python then wants the ``tzdata`` package). To stay on the standard
# library, fall back to a small table of zones that use a fixed UTC offset
# all year. Zones with daylight saving time are deliberately absent: a wrong
# clock is worse than a clear error.

_FIXED_OFFSETS = {
    "Asia/Shanghai": 8, "Asia/Chongqing": 8, "Asia/Harbin": 8, "Asia/Urumqi": 6,
    "Asia/Hong_Kong": 8, "Asia/Macau": 8, "Asia/Taipei": 8,
    "Asia/Singapore": 8, "Asia/Kuala_Lumpur": 8, "Asia/Manila": 8,
    "Asia/Tokyo": 9, "Asia/Seoul": 9, "Asia/Pyongyang": 9,
    "Asia/Bangkok": 7, "Asia/Jakarta": 7, "Asia/Ho_Chi_Minh": 7,
    "Asia/Kolkata": 5.5, "Asia/Kathmandu": 5.75, "Asia/Dhaka": 6,
    "Asia/Dubai": 4, "Asia/Tehran": 3.5,
    "Europe/Moscow": 3, "Europe/Istanbul": 3, "Europe/Minsk": 3,
    "Africa/Cairo": 2, "Africa/Lagos": 1, "Africa/Johannesburg": 2,
    "Africa/Nairobi": 3,
    "America/Phoenix": -7, "America/Regina": -6,
    "Pacific/Guam": 10, "Pacific/Pago_Pago": -11,
    "UTC": 0, "Etc/UTC": 0, "Etc/GMT": 0, "GMT": 0,
    "Etc/GMT+5": -5, "Etc/GMT-9": 9,
}


# Fixed-offset zones built so far, by name (``timezone`` itself has no key attribute).
_fixed_zones: dict[str, timezone] = {}


def _fixed_zone(name: str) -> timezone:
    if name not in _fixed_zones:
        offset = _FIXED_OFFSETS[name]
        hours = int(offset)
        minutes = int(round((offset - hours) * 60))
        _fixed_zones[name] = timezone(timedelta(hours=hours, minutes=minutes), name=name)
    return _fixed_zones[name]


def load_timezone(name: Any) -> ZoneInfo | timezone:
    """The zone for ``name``: a ZoneInfo when the host has tz data, else a
    fixed-offset zone from the fallback table. ``None`` / "" / "local" means
    the machine's local zone. Raises ScheduleError for anything unknown."""
    if name is None or (isinstance(name, str) and name.strip().lower() in ("", "local")):
        local = datetime.now().astimezone().tzinfo
        return local if local is not None else timezone.utc
    if not isinstance(name, str):
        raise ScheduleError(f"timezone must be a string, got {type(name).__name__}")
    key = name.strip()
    try:
        return ZoneInfo(key)
    except ZoneInfoNotFoundError:
        pass
    except ValueError as exc:
        raise ScheduleError(f"unknown timezone {name!r}: {exc}") from exc
    for candidate in (key, "Etc/" + key):
        if candidate in _FIXED_OFFSETS:
            return _fixed_zone(candidate)
    raise ScheduleError(
        f"unknown timezone {name!r}; use an IANA name such as Asia/Shanghai (or leave it empty for the "
        f"backend machine's local timezone)")


def timezone_name(tz: ZoneInfo | timezone) -> str:
    """A short display name for a zone."""
    key = getattr(tz, "key", None)
    if isinstance(key, str):
        return key
    for name, zone in _fixed_zones.items():
        if zone is tz:
            return name
    return str(getattr(tz, "tzname", None) or tz)


def _lookup(token: str, names: dict[str, int]) -> int | None:
    """A cron value: digits, or one of the field's names (its 3-letter form)."""
    if token.isdigit():
        return int(token)
    return names.get(token.lower()) if names else None


def _parse_atom(atom: str, field: str) -> set[int]:
    """One comma-separated piece of a cron field -> the set of values it covers."""
    low, high = _FIELD_BOUNDS[field]
    names = _MONTHS if field == "month" else _WEEKDAYS if field == "weekday" else {}
    step = 1
    if "/" in atom:
        atom, step_text = atom.split("/", 1)
        if not step_text.isdigit() or int(step_text) < 1:
            raise ScheduleError(f"cron: step in {atom!r} must be a positive integer")
        step = int(step_text)
    if atom == "*":
        start, end = low, high
    elif "-" in atom:
        a, b = atom.split("-", 1)
        start = _lookup(a, names)
        end = _lookup(b, names)
        if start is None or end is None:
            raise ScheduleError(f"cron: cannot read range {atom!r}")
        if start > end:
            raise ScheduleError(f"cron: range {atom!r} goes backwards")
    else:
        value = _lookup(atom, names)
        if value is None:
            raise ScheduleError(f"cron: cannot read value {atom!r} in the {field} field")
        start = end = value
    if start < low or end > high:
        raise ScheduleError(f"cron: {atom!r} is outside {low}-{high} for the {field} field")
    return set(range(start, end + 1, step))


def parse_field(text: str, field: str) -> set[int]:
    text = text.strip()
    if not text:
        raise ScheduleError("cron: empty field")
    values: set[int] = set()
    for atom in text.split(","):
        values |= _parse_atom(atom.strip(), field)
    if field == "weekday" and 7 in values:
        values.discard(7)
        values.add(0)
    if not values:
        raise ScheduleError(f"cron: no value in the {field} field")
    return values


class Cron:
    """A parsed 5-field cron expression; ``matches(dt)`` is minute-granular."""

    def __init__(self, expression: str) -> None:
        self.expression = " ".join(expression.split())
        parts = self.expression.split(" ")
        if len(parts) != 5:
            raise ScheduleError(
                f"cron needs 5 fields (minute hour day month weekday), got {len(parts)}: {expression!r}")
        self.minute = parse_field(parts[0], "minute")
        self.hour = parse_field(parts[1], "hour")
        self.day = parse_field(parts[2], "day")
        self.month = parse_field(parts[3], "month")
        self.weekday = parse_field(parts[4], "weekday")
        # In standard cron "*" here means "no restriction"; the day fields
        # are combined with OR when both are restricted.
        self.day_any = parts[2] == "*"
        self.weekday_any = parts[4] == "*"

    @classmethod
    def parse(cls, expression: str) -> "Cron":
        if not isinstance(expression, str) or not expression.strip():
            raise ScheduleError("cron is empty")
        return cls(expression)

    def matches(self, dt: datetime) -> bool:
        if dt.minute not in self.minute or dt.hour not in self.hour or dt.month not in self.month:
            return False
        day_ok = dt.day in self.day
        weekday_ok = ((dt.weekday() + 1) % 7) in self.weekday  # cron: 0 = Sunday
        if self.day_any and self.weekday_any:
            return True
        if self.day_any:
            return weekday_ok
        if self.weekday_any:
            return day_ok
        return day_ok or weekday_ok


_ONCE_PATTERNS = (
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%Y-%m-%dT%H:%M:%S",
)


def parse_once(value: str, tz: Any) -> datetime:
    """Parse ``once_at`` into an aware datetime in ``tz`` (or its own offset)."""
    if not isinstance(value, str) or not value.strip():
        raise ScheduleError("once_at is empty")
    text = value.strip()
    # An explicit offset ("...Z" or "...+08:00"): parse it, then convert.
    if text.endswith(("Z", "z")) or re.search(r"[+-]\d{2}:?\d{2}$", text):
        iso = text[:-1] + "+00:00" if text[-1] in "Zz" else text
        try:
            parsed = datetime.fromisoformat(iso)
        except ValueError as exc:
            raise ScheduleError(f"once_at is not a valid datetime: {value!r}") from exc
        return parsed.astimezone(tz)
    for pattern in _ONCE_PATTERNS:
        try:
            parsed = datetime.strptime(text, pattern)
        except ValueError:
            continue
        try:
            return parsed.replace(tzinfo=tz)
        except Exception as exc:  # e.g. a DST gap in a ZoneInfo zone
            raise ScheduleError(f"once_at is not a valid time in {tz}: {value!r} ({exc})") from exc
    raise ScheduleError(
        f"once_at must look like \"YYYY-MM-DD HH:MM\" or an ISO datetime, got {value!r}")


def minute_key(dt: datetime) -> str:
    """Stable identifier of the minute an aware datetime falls in (UTC)."""
    utc = dt if dt.tzinfo is None else dt.astimezone(timezone.utc)
    return utc.strftime("%Y%m%d%H%M")


def rule_key(rule: dict) -> str:
    """Identity of a rule for de-duplication: its id, else its name."""
    for field in ("id", "name"):
        value = rule.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""
