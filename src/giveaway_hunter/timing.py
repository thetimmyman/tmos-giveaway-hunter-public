"""Extract explicitly labelled entry dates. Never assign a default closing hour or zone."""

import calendar
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
import re
from zoneinfo import ZoneInfo

from .models import Candidate


_ZONES = {"E": "America/New_York", "C": "America/Chicago",
          "M": "America/Denver", "P": "America/Los_Angeles"}
_MONTHS = {name[:3].lower(): index for index, name in enumerate(calendar.month_name) if index}
_DATE = (r"(?:\d{4}-\d\d-\d\d|\d{1,2}/\d{1,2}/\d{4}|"
         r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|"
         r"Aug(?:ust)?|Sept?(?:ember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?"
         r"\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4})")
_CLOCK = (r"\d{1,2}(?::\d\d(?::\d\d)?)?\s*[ap]\.?m\.?\s*"
          r"(?:[ECMP][SD]?T|(?:Eastern|Central|Mountain|Pacific)\s+(?:(?:Standard|Daylight)\s+)?Time|UTC)\b")
_STAMP = re.compile(
    r"(?P<iso>\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d)?(?:Z|[+-]\d\d:\d\d))\b"
    rf"|(?P<clock>{_CLOCK})\s+(?:on\s+)?(?P<date>{_DATE})\b"
    rf"|(?P<day>{_DATE})\b(?:,?\s+(?:at\s+)?(?P<time>{_CLOCK}))?", re.I)
_END = re.compile(
    r"\b(?:ends?|deadline|closes?|end\s+date|entries\s+(?:must\s+be\s+)?received\s+by)"
    r"\s*(?:on\b|at\b|is\b|:)?\s*", re.I)
_START = re.compile(
    r"\b(?:(?:sweepstakes|contest|promotion|giveaway|entry\s+period|entries)\s+"
    r"(?:starts?|begins?|opens?)|start\s+date|^begins?)\s*(?:on\b|at\b|is\b|:)?\s*", re.I | re.M)


@dataclass(frozen=True)
class EntryDate:
    instant: datetime | None = None
    day: date | None = None

    def elapsed(self, now: datetime) -> bool:
        if self.instant is not None:
            return self.instant <= now
        # Without a clock it's only certainly over once the date has passed even at UTC−12.
        return self.day is not None and self.day < (now.astimezone(UTC) - timedelta(hours=12)).date()


def _day(text: str) -> date:
    if "-" in text:
        return date.fromisoformat(text)
    if "/" in text:
        month, day, year = map(int, text.split("/"))
        return date(year, month, day)
    month, day, year = text.split()
    return date(int(year), _MONTHS[month[:3].lower()], int(day.rstrip(",stndrhSTNDRH")))


def _local(day: date, clock: str) -> datetime | None:
    digits, half, label = re.split(r"\s*([AP])M\s*", clock.upper().replace(".", ""), maxsplit=1)
    hour, minute, second = (list(map(int, digits.split(":"))) + [0, 0])[:3]
    if not 1 <= hour <= 12:
        return None
    zone = UTC if label == "UTC" else ZoneInfo(_ZONES[label[0]])
    stamp = datetime(day.year, day.month, day.day, hour % 12 + (12 if half == "P" else 0),
                     minute, second, tzinfo=zone)
    if stamp.utcoffset() != stamp.replace(fold=1).utcoffset():
        return None  # nonexistent or repeated wall time
    if " " in label:
        label = "".join(word[0] for word in label.split())
    if len(label) == 3 and stamp.tzname() != label:
        return None  # e.g. July in a region explicitly labelled EST
    return stamp.astimezone(UTC)


def _entry_date(text: str, label: re.Pattern) -> EntryDate:
    found = set()
    for marker in label.finditer(text):
        if label is _END and re.search(
                r"\b(?:sale|offer|sale\s+period|prize\s+claim|claim|redemption|response|"
                r"notification|postmark|shipping|verification|voting|voting\s+period)\s+$",
                text[max(0, marker.start() - 40):marker.start()], re.I):
            continue
        match = _STAMP.match(text, marker.end())
        if not match:
            continue
        try:
            if match["iso"]:
                stamp = datetime.fromisoformat(match["iso"].upper())
                found.add(EntryDate(stamp.astimezone(UTC), stamp.date()))
            else:
                day = _day(match["date"] or match["day"])
                clock = match["clock"] or match["time"]
                found.add(EntryDate(_local(day, clock) if clock else None, day))
        except (ValueError, OverflowError):
            return EntryDate()
    return found.pop() if len(found) == 1 else EntryDate()


def closing_date(text: str) -> EntryDate:
    return _entry_date(text, _END)


def opening_date(text: str) -> EntryDate:
    return _entry_date(text, _START)


def next_review_at(candidate: Candidate, submitted: datetime | None) -> datetime | None:
    """Display the ledger's conservative one-attempt window, never an entry grant."""
    if submitted is None or candidate.entry_limit is None or candidate.entry_frequency == "single":
        return None
    if candidate.entry_frequency == "calendar-day":
        if not candidate.entry_timezone:
            return None
        zone = ZoneInfo(candidate.entry_timezone)
        tomorrow = submitted.astimezone(zone).date() + timedelta(days=1)
        return datetime.combine(tomorrow, time.min, zone).astimezone(UTC)
    days = 7 if candidate.entry_frequency == "weekly" else 1
    return submitted.astimezone(UTC) + timedelta(days=days)


_LIMIT = re.compile(
    r"\b(?:one(?:\s*\(1\))?|1)\s+(?:online\s+)?entry\s+per\s+(person|entrant|household)\b"
    r"([^\n.!?]{0,120})", re.I)
_PERIOD = re.compile(
    r"[,\s]*(?:(?:(?:per|each|every)\s+(?:calendar\s+)?(day|week|24[ -]hours?))"
    r"|(?:for|during|throughout)\s+the\s+(?:entire\s+)?(?:promotion|sweepstakes|entry)(?:\s+period)?)?"
    r"(?:\s*\(?((?:[ECMP]T)|(?:Eastern|Central|Mountain|Pacific)\s+Time)\)?)?\s*", re.I)


def entry_limit(text: str) -> dict:
    """Propose only unambiguous one-entry rules with an explicit scope."""
    limits = set()
    unknown = {"entry_limit": None}
    for match in _LIMIT.finditer(text):
        period = _PERIOD.fullmatch(match[2])
        if not period or len(match[2]) == 120:
            return unknown
        interval = (period[1] or "").lower()
        frequency = ("calendar-day" if interval == "day" else "weekly" if interval == "week"
                     else "rolling-24h" if interval else "single")
        zone = _ZONES[period[2][0].upper()] if period[2] and interval == "day" else None
        scope = "household" if match[1].lower() == "household" else "person"
        limits.add((frequency, scope, zone))
    if len(limits) != 1:
        return unknown
    frequency, scope, zone = limits.pop()
    return {"entry_limit": 1, "entry_frequency": frequency, "limit_scope": scope, "entry_timezone": zone}
