"""Dates and times as people say them: saying them, and recognizing them in what was said."""

from __future__ import annotations

import re
from datetime import datetime, timedelta

HOURS = ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve")
MINUTES = {"fifteen": 15, "thirty": 30, "forty five": 45, "forty-five": 45}
AFTER = r"(?=\s*(?:o'?clock|[ap]\.?\s?m\b|in the (?:morning|afternoon)))"
CLOCK = re.compile(r"\b(\d{1,2}):(\d{2})\b")
HOUR_ONLY = re.compile(rf"(?<![:\d])(\d{{1,2}}){AFTER}")
BARE = re.compile(rf"\b(?:at|or|and) (?:(\d{{1,2}})(?![:\d])|({'|'.join(HOURS)})\b(?!\s+(?:{'|'.join(MINUTES)})))")  # "at 9", "9 or 10"
DOCTOR = re.compile(r"\b(?:dr\.?|doctor) (\w+)")
IN_WORDS = re.compile(rf"\b({'|'.join(HOURS)})(?:\s+({'|'.join(MINUTES)})\b|{AFTER})")


def spoken_time(at: datetime) -> str:
    """'Thursday, January 14 at 10:00 AM', the way it should be said."""
    return f"{at:%A, %B} {at.day} at {at.hour % 12 or 12}:{at:%M %p}"


def times_in(text: str) -> set[tuple[int, int]]:
    """Clock times mentioned, as (hour on a 12-hour clock, minute)."""
    low = text.lower().replace("\u2019", "'")
    found = {(int(h) % 12, int(m)) for h, m in CLOCK.findall(low)}
    found |= {(int(h) % 12, 0) for h in HOUR_ONLY.findall(low)}
    if re.search(r"\bnoon\b", low):
        found.add((0, 0))
    found |= {((int(digits) if digits else HOURS.index(word) + 1) % 12, 0) for digits, word in BARE.findall(low)}
    return found | {((HOURS.index(h) + 1) % 12, MINUTES.get(m, 0)) for h, m in IN_WORDS.findall(low)}


def was_read_out(text: str, at: datetime, *, now: datetime, others: tuple[datetime, ...] = (), doctors: tuple[str, ...] = ()) -> bool:
    """True if the text says this day and time, no other time, and doesn't name some other doctor.

    `others` are times that may be mentioned as well, such as the old time of an
    appointment being moved. Offering two times is not reading one back.
    """
    low = text.lower()
    day = (f"{at:%A}".lower() in low or re.search(rf"\b{at:%B} {at.day}(?!\d)", low, re.I)
           or ("tomorrow" in low and at.date() == now.date() + timedelta(days=1)) or ("today" in low and at.date() == now.date()))
    clock, allowed = (at.hour % 12, at.minute), {(o.hour % 12, o.minute) for o in (at, *others)}
    said, named = times_in(low), set(DOCTOR.findall(low))
    known = {word for name in doctors for word in name.lower().split()}
    return bool(day) and clock in said and said <= allowed and named <= known
