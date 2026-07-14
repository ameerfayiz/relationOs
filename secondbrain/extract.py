"""Extraction (design doc §4).

Contract: extract(transcript, note_ts) -> Extraction (people/facts/loops/edges).

Production adapter = one constrained-JSON LLM call (on-device Gemma via
MediaPipe, or cloud behind a toggle). The MVP ships RuleExtractor: a
deterministic parser for a simple dictation grammar, so the whole pipeline
runs offline and tests are reproducible. Swap the extractor, nothing else
moves.

Dictation grammar the mock understands (one clause per ';'):
  "person: Arjun"                          -> subject of following clauses
  "alias: AJ"                              -> extra alias for subject
  "fam|wrk|hea|int|pre|evt: <text>"        -> fact for subject
  "loop: <text> [@yyyy-mm-dd[ hh:mm]]"     -> open loop
  "edge: <name> <relation> <name>"         -> relationship
A real LLM replaces this grammar with free-form speech.
"""
from __future__ import annotations

import datetime as _dt
import re
from dataclasses import dataclass, field


@dataclass
class FactOut:
    person: str
    text: str
    category: str
    event_date: str | None = None
    is_loop: bool = False
    event_time: str | None = None


@dataclass
class Extraction:
    people: list[str] = field(default_factory=list)
    aliases: dict[str, list[str]] = field(default_factory=dict)
    facts: list[FactOut] = field(default_factory=list)
    edges: list[tuple[str, str, str]] = field(default_factory=list)


_CATS = {"fam", "wrk", "hea", "int", "pre", "evt"}

# Grammar/model date token: ISO date, optionally followed by a time.
_DATE = re.compile(r"@(\d{4}-\d{2}-\d{2})(?:[ T](\d{1,2}:\d{2}))?")

_ISO_DATE = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")
# Anchor on non-digit/non-colon rather than \b: in "T16:00:00" a leading "T" is
# a word char, so \b would skip "16" and match the "00:00" seconds pair instead.
_TIME_24H = re.compile(r"(?<![\d:])(\d{1,2}):(\d{2})(?::\d{2})?(?!\d)")
_TIME_12H = re.compile(r"(?<!\d)(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?", re.I)


def normalize_event(date_raw, time_raw=None) -> tuple[str | None, str | None]:
    """Coerce extractor output to (yyyy-mm-dd | None, HH:MM | None).

    The guard at the extraction boundary: model output is untrusted, and
    `event_date` feeds a scorer that parses it strictly. Anything that is not
    a real calendar date is dropped to None rather than persisted — facts are
    append-only (invariant 1), so one bad row would poison briefings forever.
    A time embedded in the date field ("2026-07-06 16:00") is recovered, not
    discarded.
    """
    date_s = date_raw if isinstance(date_raw, str) else ""
    time_s = time_raw if isinstance(time_raw, str) else ""

    date_out = None
    m = _ISO_DATE.search(date_s)
    if m:
        y, mo, d = (int(g) for g in m.groups())
        try:                                    # reject 2026-02-31 and friends
            date_out = _dt.date(y, mo, d).isoformat()
        except ValueError:
            date_out = None

    # A time may ride along in the date field; the explicit field wins.
    time_out = _parse_time(time_s) or _parse_time(date_s[m.end():] if m else "")
    return date_out, (time_out if date_out else None)


def _parse_time(s: str) -> str | None:
    """'4pm' | '4:30 PM' | '16:00' | '16:00:00' -> 'HH:MM'. Else None."""
    if not s:
        return None
    m = _TIME_12H.search(s)
    if m:
        h, mi = int(m.group(1)), int(m.group(2) or 0)
        if not 1 <= h <= 12:
            return None
        h = h % 12 + (12 if m.group(3).lower() == "p" else 0)
    else:
        m = _TIME_24H.search(s)
        if not m:
            return None
        h, mi = int(m.group(1)), int(m.group(2))
    return f"{h:02d}:{mi:02d}" if 0 <= h <= 23 and 0 <= mi <= 59 else None


class RuleExtractor:
    def extract(self, transcript: str, note_ts: float) -> Extraction:
        out = Extraction()
        subject: str | None = None
        for clause in [c.strip() for c in transcript.split(";") if c.strip()]:
            head, _, body = clause.partition(":")
            head, body = head.strip().lower(), body.strip()
            if head == "person":
                subject = body
                if body not in out.people:
                    out.people.append(body)
            elif head == "alias" and subject:
                out.aliases.setdefault(subject, []).append(body)
            elif head == "edge":
                parts = body.split()
                if len(parts) >= 3:
                    out.edges.append((parts[0], parts[1], " ".join(parts[2:])))
            elif head == "loop" and subject:
                out.facts.append(self._fact(subject, body, "evt", is_loop=True))
            elif head in _CATS and subject:
                out.facts.append(self._fact(subject, body, head))
        return out

    @staticmethod
    def _fact(subject: str, body: str, category: str, is_loop: bool = False) -> FactOut:
        m = _DATE.search(body)
        date, time_ = normalize_event(*(m.groups() if m else (None, None)))
        return FactOut(subject, _DATE.sub("", body).strip(), category,
                       date, is_loop=is_loop, event_time=time_)
