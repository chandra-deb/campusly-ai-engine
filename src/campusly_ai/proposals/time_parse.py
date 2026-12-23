"""Campus timezone natural-language date/time parsing and local display formatting.

Core stores strictly UTC timestamps (`DateTime(timezone=True)`). Organizers write relative
phrases such as "today", "tomorrow 2-5pm", "next Friday 2-5pm", or "Thursday midnight" in
the configured campus timezone (`CAMPUSLY_AI_DEFAULT_TIMEZONE`, default `Asia/Shanghai`).
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

_WEEKDAYS: dict[str, int] = {
    "monday": 0,
    "mon": 0,
    "tuesday": 1,
    "tue": 1,
    "tues": 1,
    "wednesday": 2,
    "wed": 2,
    "thursday": 3,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "friday": 4,
    "fri": 4,
    "saturday": 5,
    "sat": 5,
    "sunday": 6,
    "sun": 6,
}

_MONTHS: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_ISO_DATE_RE = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")
_ISO_T_DATETIME_RE = re.compile(
    r"(?<!\d)(?P<iso>\d{4}-\d{2}-\d{2}[Tt](?P<time>\d{2}:\d{2}"
    r"(?::\d{2}(?:\.\d{1,6})?)?)(?P<suffix>[Zz]|[+-]\d{2}:?\d{2})?)(?!\d)"
)
_ISO_SPACE_DATETIME_RE = re.compile(
    r"^\s*(\d{4}-\d{2}-\d{2})[ ](\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?)(.*?)\s*$"
)
_ISO_SPACE_TZ_DATETIME_RE = re.compile(
    r"(?<!\d)(\d{4}-\d{2}-\d{2})[ ](\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?)"
    r"([Zz]|[+-]\d{2}:?\d{2})(?!\d)"
)
_ISO_DATETIME_PREFIX_RE = re.compile(r"^\s*\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")
_DAY_MONTH_RE = re.compile(
    r"\b(\d{1,2})\s+(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    r"(?:\s+(\d{4}))?\b",
    re.IGNORECASE,
)
_MONTH_DAY_RE = re.compile(
    r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    r"\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?\b",
    re.IGNORECASE,
)
_WEEKDAY_RE = re.compile(
    r"\b(?:(this|next(?:\s+week)?)\s+)?"
    r"(monday|mon|tuesday|tues|tue|wednesday|wed|thursday|thurs|thur|thu|"
    r"friday|fri|saturday|sat|sunday|sun)\b",
    re.IGNORECASE,
)
_TIME_RANGE_RE = re.compile(
    r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*(?:-|–|—|to)\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b",
    re.IGNORECASE,
)
_SINGLE_TIME_RE = re.compile(
    r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b|\b([01]?\d|2[0-3]):([0-5]\d)\b",
    re.IGNORECASE,
)


def _is_later_time_range_suffix(time_part: str, suffix: str) -> bool:
    """Return True when `-HH:MM` is a later clock time instead of a UTC offset."""
    start_match = re.fullmatch(r"(\d{2}):(\d{2})", time_part)
    end_match = re.fullmatch(r"-(\d{2}):(\d{2})", suffix)
    if start_match is None or end_match is None:
        return False
    start_hour = int(start_match.group(1))
    start_minute = int(start_match.group(2))
    end_hour = int(end_match.group(1))
    end_minute = int(end_match.group(2))
    if not (
        0 <= start_hour <= 23
        and 0 <= start_minute <= 59
        and 0 <= end_hour <= 23
        and 0 <= end_minute <= 59
    ):
        return False
    return (end_hour, end_minute) > (start_hour, start_minute)


def _parse_iso_datetime(phrase: str, *, tz_name: str) -> datetime | None:
    """Parse an ISO-8601 datetime string into an aware UTC datetime.

    Supports both `T`- and space-separated date/time values, optional fractional seconds,
    and `Z`/numeric timezone offsets. Naive ISO datetimes are interpreted in `tz_name`.
    Negative suffixes that form a later clock time (e.g. `10:00-12:00`) are left for
    `parse_local_time_range` instead of being mistaken for negative UTC offsets.
    """
    text = phrase.strip()
    if not text:
        return None
    tz = ZoneInfo(tz_name)
    candidates: list[str] = []

    t_match = _ISO_T_DATETIME_RE.search(text)
    if t_match is not None:
        time_part = t_match.group("time")
        suffix = t_match.group("suffix") or ""
        if not _is_later_time_range_suffix(time_part, suffix):
            candidates.append(t_match.group("iso"))

    space_match = _ISO_SPACE_DATETIME_RE.fullmatch(text)
    if space_match is not None:
        date_part, time_part, raw_suffix = space_match.groups()
        suffix = raw_suffix.strip()
        if not suffix:
            candidates.append(f"{date_part} {time_part}")
        elif suffix.upper() == "Z":
            candidates.append(f"{date_part} {time_part}{suffix}")
        elif re.fullmatch(r"\+\d{2}:?\d{2}", suffix):
            candidates.append(f"{date_part} {time_part}{suffix}")
        elif re.fullmatch(r"-\d{2}:?\d{2}", suffix) and not _is_later_time_range_suffix(
            time_part, suffix
        ):
            candidates.append(f"{date_part} {time_part}{suffix}")

    for space_tz_match in _ISO_SPACE_TZ_DATETIME_RE.finditer(text):
        date_part, time_part, suffix = space_tz_match.groups()
        if _is_later_time_range_suffix(time_part, suffix):
            continue
        candidates.append(f"{date_part} {time_part}{suffix}")

    for candidate in candidates:
        normalized = candidate
        if normalized.endswith(("Z", "z")):
            normalized = normalized[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=tz)
        offset = parsed.utcoffset()
        if offset is not None and abs(offset) > timedelta(hours=14):
            continue
        return parsed.astimezone(UTC)
    return None


def local_now(now_utc: datetime, tz_name: str) -> datetime:
    """Convert a timezone-aware UTC datetime into the configured campus timezone."""
    aware = now_utc if now_utc.tzinfo is not None else now_utc.replace(tzinfo=UTC)
    return aware.astimezone(ZoneInfo(tz_name))


def local_today(now_utc: datetime, tz_name: str) -> date:
    """Return today's calendar date in the configured campus timezone."""
    return local_now(now_utc, tz_name).date()


def format_local_dt(dt_utc: datetime, tz_name: str) -> str:
    """Format a UTC timestamp concisely in campus local time (e.g., `Fri 26 Dec, 14:00`)."""
    loc = local_now(dt_utc, tz_name)
    return f"{loc.strftime('%a')} {loc.day} {loc.strftime('%b')}, {loc.strftime('%H:%M')}"


def format_local_time_hm(dt_utc: datetime, tz_name: str) -> str:
    """Format a UTC timestamp as `HH:MM` in campus local time."""
    return local_now(dt_utc, tz_name).strftime("%H:%M")


def format_local_time_context(now_utc: datetime, tz_name: str) -> str:
    """Render an unambiguous 14-day local calendar anchor for the LLM prompt."""
    loc = local_now(now_utc, tz_name)
    offset = loc.strftime("%z")
    offset_fmt = f"{offset[:3]}:{offset[3:]}" if len(offset) == 5 else offset
    today = loc.date()
    lines = [
        f"Campus timezone: {tz_name} (UTC{offset_fmt})",
        f"Current local time: {loc.strftime('%A, %Y-%m-%d %H:%M')} ({tz_name})",
        f"Current UTC time: {now_utc.astimezone(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}",
        "Upcoming local dates (always emit UTC ISO-8601 ending in 'Z' in actions):",
    ]
    for delta in range(14):
        d = today + timedelta(days=delta)
        tag = " (today)" if delta == 0 else " (tomorrow)" if delta == 1 else ""
        lines.append(f"  - {d.strftime('%A')} {d.isoformat()}{tag}")
    return "\n".join(lines)


def _to_24h(hour: int, minute: int, meridiem: str | None) -> time | None:
    if minute < 0 or minute > 59:
        return None
    if meridiem is None:
        if 0 <= hour <= 23:
            return time(hour, minute)
        return None
    mer = meridiem.lower()
    if hour < 1 or hour > 12:
        return None
    if mer == "am":
        h24 = 0 if hour == 12 else hour
    else:
        h24 = 12 if hour == 12 else hour + 12
    return time(h24, minute)


def parse_local_date(phrase: str, *, now_utc: datetime, tz_name: str) -> date | None:
    """Resolve a natural-language date phrase in `tz_name` into a local calendar `date`."""
    text = phrase.strip()
    if not text:
        return None
    today = local_today(now_utc, tz_name)
    lower = text.lower()

    iso_dt = _parse_iso_datetime(text, tz_name=tz_name)
    if iso_dt is not None:
        return local_now(iso_dt, tz_name).date()

    m_iso = _ISO_DATE_RE.search(text)
    if m_iso:
        try:
            return date.fromisoformat(m_iso.group(0))
        except ValueError:
            return None

    if "day after tomorrow" in lower:
        return today + timedelta(days=2)
    if re.search(r"\btomorrow\b", lower):
        return today + timedelta(days=1)
    if re.search(r"\btoday\b", lower) or re.search(r"\btonight\b", lower):
        return today

    m_dm = _DAY_MONTH_RE.search(text)
    if m_dm:
        day = int(m_dm.group(1))
        month = _MONTHS[m_dm.group(2).lower()]
        year = int(m_dm.group(3)) if m_dm.group(3) else today.year
        try:
            candidate = date(year, month, day)
        except ValueError:
            return None
        if not m_dm.group(3) and candidate < today - timedelta(days=1):
            try:
                candidate = date(year + 1, month, day)
            except ValueError:
                return None
        return candidate

    m_md = _MONTH_DAY_RE.search(text)
    if m_md:
        month = _MONTHS[m_md.group(1).lower()]
        day = int(m_md.group(2))
        year = int(m_md.group(3)) if m_md.group(3) else today.year
        try:
            candidate = date(year, month, day)
        except ValueError:
            return None
        if not m_md.group(3) and candidate < today - timedelta(days=1):
            try:
                candidate = date(year + 1, month, day)
            except ValueError:
                return None
        return candidate

    m_wd = _WEEKDAY_RE.search(text)
    if m_wd:
        modifier = " ".join((m_wd.group(1) or "").strip().lower().split())
        target_wd = _WEEKDAYS[m_wd.group(2).lower()]
        today_wd = today.weekday()
        days_ahead = (target_wd - today_wd) % 7
        if modifier == "next week":
            # Monday..Sunday of the next calendar week
            days_to_next_monday = 7 - today_wd
            return today + timedelta(days=days_to_next_monday + target_wd)
        if modifier == "next":
            # Strictly future upcoming occurrence of that weekday
            return today + timedelta(days=days_ahead if days_ahead > 0 else 7)
        if modifier == "this":
            return today + timedelta(days=days_ahead)
        # Bare weekday: upcoming occurrence (today if same day, else next occurrence)
        return today + timedelta(days=days_ahead)

    return None


def parse_local_time_range(
    phrase: str,
    *,
    now_utc: datetime,
    tz_name: str,
    default_date: date | None = None,
) -> tuple[date, datetime, datetime] | None:
    """Parse a local time range such as `next Friday 2-5pm` or `2:00 to 2:30pm` into UTC."""
    if _parse_iso_datetime(phrase, tz_name=tz_name) is not None:
        return None

    # Strip ISO dates first so `YYYY-MM-DD` never fools `_TIME_RANGE_RE` into matching `MM-DD`.
    # Also turn the ISO `T` date/time separator into whitespace so `14:00-17:00` still parses.
    time_text = re.sub(r"(?<=\d{4}-\d{2}-\d{2})[Tt](?=\d)", " ", phrase)
    time_text = _ISO_DATE_RE.sub(" ", time_text)
    m = _TIME_RANGE_RE.search(time_text)
    if not m:
        return None
    sh, sm_raw, s_mer, eh, em_raw, e_mer = m.groups()
    start_h = int(sh)
    start_m = int(sm_raw) if sm_raw else 0
    end_h = int(eh)
    end_m = int(em_raw) if em_raw else 0

    # Inherit meridiem cleanly for phrases like "2-5pm", "10-12pm", "11-2pm", or "2:00 to 2:30pm".
    effective_s_mer = s_mer
    if effective_s_mer is None and e_mer is not None and 1 <= start_h <= 12:
        e_mer_l = e_mer.lower()
        if e_mer_l == "pm":
            if end_h == 12 and start_h < 12:
                effective_s_mer = "am"
            elif start_h <= end_h or start_h == 12:
                effective_s_mer = "pm"
            else:
                effective_s_mer = "am"
        elif start_h <= end_h or start_h == 12:
            effective_s_mer = "am"

    t_start = _to_24h(start_h, start_m, effective_s_mer)
    t_end = _to_24h(end_h, end_m, e_mer)
    if t_start is None or t_end is None:
        return None

    target_date = (
        parse_local_date(phrase, now_utc=now_utc, tz_name=tz_name)
        or default_date
        or local_today(now_utc, tz_name)
    )
    tz = ZoneInfo(tz_name)
    start_local = datetime.combine(target_date, t_start, tzinfo=tz)
    end_local = datetime.combine(target_date, t_end, tzinfo=tz)
    if end_local <= start_local:
        return None
    return target_date, start_local.astimezone(UTC), end_local.astimezone(UTC)


def parse_local_datetime(
    phrase: str,
    *,
    now_utc: datetime,
    tz_name: str,
    default_date: date | None = None,
) -> datetime | None:
    """Parse a natural-language timestamp (e.g., `Thursday midnight`, `Friday 2:30pm`) to UTC."""
    text = phrase.strip()
    if not text:
        return None
    iso_dt = _parse_iso_datetime(text, tz_name=tz_name)
    if iso_dt is not None:
        return iso_dt
    if _ISO_DATETIME_PREFIX_RE.match(text):
        return None
    lower = text.lower()
    tz = ZoneInfo(tz_name)
    target_date = (
        parse_local_date(text, now_utc=now_utc, tz_name=tz_name)
        or default_date
        or local_today(now_utc, tz_name)
    )

    if re.search(r"\bmidnight\b", lower):
        return datetime.combine(target_date, time(23, 59, 59), tzinfo=tz).astimezone(UTC)
    if re.search(r"\bnoon\b", lower):
        return datetime.combine(target_date, time(12, 0, 0), tzinfo=tz).astimezone(UTC)

    time_text = _ISO_DATE_RE.sub(" ", text)
    m = _SINGLE_TIME_RE.search(time_text)
    if not m:
        return None
    if m.group(1) is not None:
        t = _to_24h(int(m.group(1)), int(m.group(2) or "0"), m.group(3))
    else:
        t = _to_24h(int(m.group(4)), int(m.group(5)), None)
    if t is None:
        return None
    return datetime.combine(target_date, t, tzinfo=tz).astimezone(UTC)


def resolve_local_time_phrase(
    phrase: str,
    *,
    now_utc: datetime,
    tz_name: str,
) -> dict[str, object]:
    """Tool helper returning resolved local & UTC timestamps for any natural-language phrase."""
    iso_dt = _parse_iso_datetime(phrase, tz_name=tz_name)
    if iso_dt is not None:
        return {
            "resolved_kind": "datetime",
            "timezone": tz_name,
            "date": local_now(iso_dt, tz_name).date().isoformat(),
            "datetime_utc": iso_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "local_display": format_local_dt(iso_dt, tz_name),
        }

    tz_range = parse_local_time_range(phrase, now_utc=now_utc, tz_name=tz_name)
    if tz_range is not None:
        sdate, start_utc, end_utc = tz_range
        return {
            "resolved_kind": "time_range",
            "timezone": tz_name,
            "session_date": sdate.isoformat(),
            "start_time_utc": start_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end_time_utc": end_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "local_display": (
                f"{format_local_dt(start_utc, tz_name)}–{format_local_time_hm(end_utc, tz_name)}"
            ),
        }

    dt_utc = parse_local_datetime(phrase, now_utc=now_utc, tz_name=tz_name)
    if dt_utc is not None:
        return {
            "resolved_kind": "datetime",
            "timezone": tz_name,
            "date": local_now(dt_utc, tz_name).date().isoformat(),
            "datetime_utc": dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "local_display": format_local_dt(dt_utc, tz_name),
        }

    d = parse_local_date(phrase, now_utc=now_utc, tz_name=tz_name)
    if d is not None:
        return {
            "resolved_kind": "date",
            "timezone": tz_name,
            "date": d.isoformat(),
        }

    return {
        "resolved_kind": "unresolved",
        "timezone": tz_name,
        "local_today": local_today(now_utc, tz_name).isoformat(),
    }
