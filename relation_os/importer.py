"""Import-file parsers: CSV / vCard contacts, iCalendar events, WhatsApp
chat exports.

Pure text -> plain data: contacts as `[{"name": str, "contacts": [{"channel":
str, "value": str}]}]`, calendar events and chat days as dicts. No DB, no
network — the engine does the graph work (`Engine.import_contacts`,
`plan_calendar`, `plan_history`), so the ER and write policies live in one
place. stdlib only (invariant 8).
"""
from __future__ import annotations

import calendar
import csv
import datetime as _dt
import io
import quopri
import re
import zoneinfo
from dataclasses import dataclass

# Header aliases seen in Google/Apple/Outlook contact exports.
_NAME_KEYS = ("name", "full name", "fullname", "display name", "fn",
              "first name", "given name")
_LAST_KEYS = ("last name", "family name", "surname")


def _clean(s: str | None) -> str:
    return (s or "").strip()


def _strip_bom(text: str) -> str:
    """Excel's "CSV UTF-8" (and some vCard exporters) prefix a byte-order mark.
    Left in, it glues itself to the first header ("\ufeffName"), no column is
    recognized, and the whole file imports as nothing."""
    return text.lstrip("\ufeff")


_HEADER_WORD = re.compile(r"[a-z]+")
# Words that mark a column ABOUT a value, not the value itself: Google's
# "Phone 1 - Label", Outlook's "E-mail Display Name".
_META_WORDS = {"type", "label", "display", "name", "kind"}
# channel -> the header words that name it ("e-mail" reads as e + mail).
_CHANNEL_WORDS = (
    ("email", {"email", "mail"}),
    ("phone", {"phone", "mobile", "tel", "telephone", "cell"}),
    ("handle", {"handle", "username", "twitter"}),
)


def _channel_of(header: str) -> str | None:
    """Column header -> contact channel, by WORD, not by exact spelling.

    Every exporter spells these differently (Google "E-mail 1 - Value" /
    "Phone 2 - Value", Outlook "E-mail Address" / "Business Phone" / "Home
    Phone"); an exact-spelling list misses the next one. Words, so Google's
    "Phonetic First Name" is not a phone column."""
    words = set(_HEADER_WORD.findall(header.lower()))
    if words & _META_WORDS:
        return None
    return next((ch for ch, names in _CHANNEL_WORDS if words & names), None)


def _values(cell: str) -> list[str]:
    """Google packs several values into one cell: "a ::: b"."""
    return [v.strip() for v in cell.split(":::") if v.strip()]


def parse_csv(text: str) -> list[dict]:
    """CSV with a header row. Recognizes common name/email/phone column spellings;
    unknown columns are ignored rather than guessed at."""
    reader = csv.DictReader(io.StringIO(_strip_bom(text)))
    # Which column is which channel is a property of the FILE: decided once
    # from the header row, not re-derived for every cell of every row.
    channels = {k: ch for k in (reader.fieldnames or []) if k
                for ch in [_channel_of(_clean(k))] if ch}
    out = []
    for row in reader:
        low = {(_clean(k).lower()): _clean(v) for k, v in row.items()
               if k and isinstance(v, str)}
        name = next((low[k] for k in _NAME_KEYS if low.get(k)), "")
        last = next((low[k] for k in _LAST_KEYS if low.get(k)), "")
        if name and last and last.lower() not in name.lower():
            name = f"{name} {last}"
        if not name:
            continue
        contacts = [{"channel": ch, "value": v} for col, ch in channels.items()
                    if isinstance(row.get(col), str) for v in _values(row[col])]
        out.append({"name": name, "contacts": contacts})
    return out


_VCARD_LINE = re.compile(r"^(?P<prop>[A-Za-z\-\.]+)(?P<params>;[^:]*)?:(?P<value>.*)$")


_QP = re.compile(r"QUOTED-PRINTABLE", re.I)
_CHARSET = re.compile(r"CHARSET=([\w\-]+)", re.I)


def _is_qp(line: str) -> bool:
    return bool(_QP.search(line.partition(":")[0]))


def _logical_lines(text: str) -> list[str]:
    """Undo line folding. RFC 2425/6350: a physical line starting with a space
    or tab continues the previous one (minus that one character). vCard 2.1
    quoted-printable instead ends a line with '=' (a soft break) and need not
    indent the continuation — Android does both for long non-Latin names."""
    out: list[str] = []
    for raw in text.splitlines():
        if out and _is_qp(out[-1]) and out[-1].endswith("="):
            out[-1] = out[-1][:-1] + raw.strip()
        elif out and raw[:1] in (" ", "\t"):
            out[-1] += raw[1:]
        else:
            out.append(raw)
    return out


def _decode_qp(value: str, params: str) -> str:
    m = _CHARSET.search(params)
    charset = m.group(1) if m else "utf-8"
    raw = quopri.decodestring(value.encode("utf-8"))
    try:
        return raw.decode(charset, errors="replace")
    except LookupError:                       # an exporter's made-up charset
        return raw.decode("utf-8", errors="replace")


def _split_escaped(value: str, sep: str) -> list[str]:
    """Split on `sep` not preceded by a backslash (vCard 3.0 escaping)."""
    parts, cur, i = [], [], 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            cur.append(value[i:i + 2])
            i += 2
            continue
        if ch == sep:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
        i += 1
    parts.append("".join(cur))
    return parts


_ESCAPES = {"n": " ", "N": " ", ",": ",", ";": ";", "\\": "\\"}


def _unescape(value: str) -> str:
    return re.sub(r"\\(.)", lambda m: _ESCAPES.get(m.group(1), m.group(1)),
                  value).strip()


def parse_vcard(text: str) -> list[dict]:
    """vCard 2.1/3.0/4.0. Uses FN when present, else assembles N; TEL -> phone,
    EMAIL -> email. Folded lines are unfolded, QUOTED-PRINTABLE values decoded
    (in their CHARSET) and 3.0 backslash escapes removed; other property
    parameters (TYPE=...) are ignored."""
    out: list[dict] = []
    cur: dict | None = None
    for logical in _logical_lines(_strip_bom(text)):
        line = logical.strip()
        if not line:
            continue
        if line.upper().startswith("BEGIN:VCARD"):
            cur = {"name": "", "n": "", "contacts": []}
            continue
        if line.upper().startswith("END:VCARD"):
            if cur is not None:
                name = cur["name"] or cur["n"]
                if name:
                    out.append({"name": name, "contacts": cur["contacts"]})
            cur = None
            continue
        if cur is None:
            continue
        m = _VCARD_LINE.match(line)
        if not m:
            continue
        prop = m.group("prop").upper().split(".")[-1]      # strip A.TEL groupings
        params = m.group("params") or ""
        value = m.group("value")
        if _QP.search(params):
            value = _decode_qp(value, params)
        if not _clean(value):
            continue
        if prop == "FN":
            cur["name"] = _unescape(value)
        elif prop == "N":                 # Family;Given;... -> "Given Family"
            parts = [_unescape(p) for p in _split_escaped(value, ";")]
            family, given = (parts + ["", ""])[:2]
            cur["n"] = " ".join(p for p in (given, family) if p)
        elif prop == "TEL":
            cur["contacts"].append({"channel": "phone", "value": _unescape(value)})
        elif prop == "EMAIL":
            cur["contacts"].append({"channel": "email", "value": _unescape(value)})
    return out


def parse(text: str, filename: str = "") -> list[dict]:
    """Pick a parser by extension, falling back to content sniffing."""
    text = _strip_bom(text)
    low = filename.lower()
    if low.endswith(".vcf") or low.endswith(".vcard"):
        return parse_vcard(text)
    if low.endswith(".csv"):
        return parse_csv(text)
    if "BEGIN:VCARD" in text.upper():
        return parse_vcard(text)
    return parse_csv(text)


# ---- iCalendar (.ics) ------------------------------------------------------
# Events become dated `evt` facts about the people in them (Engine.
# plan_calendar); attendees become contact entries, so an email resolves like
# any imported contact. Times are converted HERE to the tenant's clock — the
# graph stores local wall time (invariant 17), never a UTC string a reader
# would have to convert.

_ONLINE = re.compile(r"zoom\.us|meet\.google\.com|teams\.microsoft\.com|"
                     r"webex\.com|whereby\.com", re.I)
_ICS_DT = re.compile(r"^(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2})(\d{2})?(Z)?)?$")


def _split_outside_quotes(text: str, sep: str, limit: int = -1) -> list[str]:
    out, cur, quoted = [], [], False
    for ch in text:
        if ch == '"':
            quoted = not quoted
        if ch == sep and not quoted and limit != 0:
            out.append("".join(cur))
            cur, limit = [], limit - 1
            continue
        cur.append(ch)
    out.append("".join(cur))
    return out


def _ics_property(line: str) -> tuple[str, dict[str, str], str] | None:
    """`NAME;P=V;Q="a:b":value` -> (NAME, {P: V, Q: a:b}, value). A colon
    inside a quoted parameter (CN="Rao: Arjun") is not the separator."""
    parts = _split_outside_quotes(line, ":", 1)
    if len(parts) != 2:
        return None
    head, value = parts
    name, *params = _split_outside_quotes(head, ";")
    pairs = (p.split("=", 1) for p in params if "=" in p)
    return (name.strip().upper(),
            {k.strip().upper(): v.strip().strip('"') for k, v in pairs}, value)


def _ics_moment(value: str, params: dict[str, str]
                ) -> _dt.date | _dt.datetime | None:
    """A DTSTART-shaped value in the event's OWN clock: all-day is a date;
    `Z` is UTC; a known TZID that zone; an unknown one (Windows names) or none
    a floating wall time."""
    m = _ICS_DT.match(value.strip())
    if m is None:
        return None
    y, mo, d, hh, mi, _ss, utc = m.groups()
    try:
        day = _dt.date(int(y), int(mo), int(d))
        if hh is None or params.get("VALUE", "").upper() == "DATE":
            return day
        zone = None
        if utc:
            zone = _dt.timezone.utc
        elif params.get("TZID"):
            try:
                zone = zoneinfo.ZoneInfo(params["TZID"])
            except (zoneinfo.ZoneInfoNotFoundError, ValueError):
                zone = None
        return _dt.datetime.combine(day, _dt.time(int(hh), int(mi)), zone)
    except ValueError:
        return None


def _day_of(moment: _dt.date | _dt.datetime) -> _dt.date:
    return moment.date() if isinstance(moment, _dt.datetime) else moment


def _own_day(moment: _dt.date | _dt.datetime,
             start: _dt.date | _dt.datetime) -> _dt.date:
    """The day a moment names on `start`'s own calendar: an EXDATE or an UNTIL
    is often written in UTC, where an evening meeting is already tomorrow."""
    if (isinstance(moment, _dt.datetime) and isinstance(start, _dt.datetime)
            and moment.tzinfo and start.tzinfo):
        moment = moment.astimezone(start.tzinfo)
    return _day_of(moment)


def _in_clock(day: _dt.date, start: _dt.date | _dt.datetime, tz
              ) -> tuple[_dt.date, str | None]:
    """The occurrence of `start` on `day` (the event's own calendar) as (date,
    HH:MM | None) in the tenant's clock; each occurrence converts by itself, so
    a clock change between two of them moves the right one."""
    if not isinstance(start, _dt.datetime):
        return day, None
    at = start.replace(year=day.year, month=day.month, day=day.day)
    if at.tzinfo is not None:
        at = at.astimezone(tz)                    # tz None: the server's zone
    return at.date(), f"{at:%H:%M}"


# ---- repeating events (RRULE) ----
_RRULE_PARTS = {"FREQ", "INTERVAL", "COUNT", "UNTIL", "BYDAY", "BYMONTHDAY",
                "BYMONTH", "BYSETPOS", "WKST"}
_ICS_DAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}
_BYDAY = re.compile(r"([+-]?\d{1,2})?(MO|TU|WE|TH|FR|SA|SU)")
# Periods one rule is walked over: a daily event for half a century. A rule
# that asks for more is not read — a file is input, not a program to run.
_RRULE_PERIODS = 20_000


@dataclass(frozen=True)
class _Rule:
    """An RRULE (RFC 5545), as far as calendars people keep write them."""
    freq: str
    interval: int = 1
    count: int | None = None
    until: _dt.date | None = None
    byday: tuple[tuple[int, int], ...] = ()        # (nth or 0, weekday)
    bymonthday: tuple[int, ...] = ()
    bymonth: tuple[int, ...] = ()
    bysetpos: tuple[int, ...] = ()
    wkst: int = 0

    @classmethod
    def parse(cls, value: str, start: _dt.date | _dt.datetime) -> "_Rule | None":
        """None for a rule this does not read (by the hour, by week number)."""
        try:
            parts = {k.strip(): v.strip() for k, v in (
                p.split("=", 1) for p in value.upper().split(";") if p.strip())}
            days = [_BYDAY.fullmatch(d) for d in parts.get("BYDAY", "").split(",") if d]
            if (parts.keys() - _RRULE_PARTS or None in days or parts["FREQ"]
                    not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY")):
                return None
            ints = lambda key: tuple(int(x) for x in parts.get(key, "").split(",") if x)  # noqa: E731
            until = _ics_moment(parts["UNTIL"], {}) if "UNTIL" in parts else None
            if "UNTIL" in parts and until is None:
                return None
            rule = cls(parts["FREQ"], int(parts.get("INTERVAL", 1)),
                       int(parts["COUNT"]) if "COUNT" in parts else None,
                       until and _own_day(until, start),
                       tuple((int(m[1] or 0), _ICS_DAYS[m[2]]) for m in days),
                       ints("BYMONTHDAY"), ints("BYMONTH"), ints("BYSETPOS"),
                       _ICS_DAYS[parts.get("WKST", "MO")])
            return rule if rule.interval > 0 else None
        except (KeyError, ValueError):
            return None

    def _period(self, start: _dt.date, n: int) -> list[_dt.date]:
        """The days of the n-th period the rule looks at, before any BY…"""
        step = n * self.interval
        if self.freq == "DAILY":
            return [start + _dt.timedelta(days=step)]
        if self.freq == "WEEKLY":
            first = start - _dt.timedelta(days=(start.weekday() - self.wkst) % 7)
            return [first + _dt.timedelta(days=7 * step + i) for i in range(7)]
        if self.freq == "MONTHLY":
            months = [divmod(start.year * 12 + start.month - 1 + step, 12)]
        else:
            months = [(start.year + step, m - 1) for m in sorted(set(
                self.bymonth or (range(1, 13) if self.byday or self.bymonthday
                                 else (start.month,))))]
        return [_dt.date(y, m + 1, d) for y, m in months
                for d in range(1, calendar.monthrange(y, m + 1)[1] + 1)]

    def _picked(self, start: _dt.date, days: list[_dt.date]) -> list[_dt.date]:
        """Of one period's days, those the rule means; what it leaves unsaid
        is the start's own (weekday, day of the month)."""
        span = days if self.freq == "YEARLY" and not self.bymonth else None
        if self.bymonth:
            days = [d for d in days if d.month in self.bymonth]
        if self.bymonthday:
            days = [d for d in days if d.day in self.bymonthday or
                    d.day - calendar.monthrange(d.year, d.month)[1] - 1
                    in self.bymonthday]
        if self.byday:
            days = [d for d in days if any(
                wd == d.weekday() and (not nth or self._is_nth(d, nth, span))
                for nth, wd in self.byday)]
        elif self.freq == "WEEKLY":
            days = [d for d in days if d.weekday() == start.weekday()]
        elif self.freq in ("MONTHLY", "YEARLY") and not self.bymonthday:
            days = [d for d in days if d.day == start.day]
        if self.bysetpos:
            days = [days[p - 1 if p > 0 else p] for p in self.bysetpos
                    if p and abs(p) <= len(days)]
        return sorted(set(days))

    @staticmethod
    def _is_nth(day: _dt.date, nth: int, span: list[_dt.date] | None) -> bool:
        """`2TU`, `-1FR`: counted in the month, or in the whole year's days."""
        if span is None:
            last = calendar.monthrange(day.year, day.month)[1]
            before, after = day.day - 1, last - day.day
        else:
            before, after = (day - span[0]).days, (span[-1] - day).days
        return (before // 7 + 1 == nth) if nth > 0 else (after // 7 + 1 == -nth)

    def days(self, start: _dt.date, lo: _dt.date, hi: _dt.date) -> list[_dt.date] | None:
        """Every occurrence in [lo, hi] on the event's own calendar; None when
        finding them means walking more than _RRULE_PERIODS periods."""
        out, seen, n = [], 0, 0
        if self.count is None and lo > start:   # nothing to count: start near lo
            size = {"DAILY": 1, "WEEKLY": 7, "MONTHLY": 31, "YEARLY": 366}[self.freq]
            n = max(0, (lo - start).days // (size * self.interval) - 1)
        for n in range(n, n + _RRULE_PERIODS):
            try:
                days = self._period(start, n)
            except (OverflowError, ValueError):     # past the calendar's end
                return out
            if days[0] > hi:
                return out
            for d in self._picked(start, days):
                if d < start:
                    continue
                seen += 1
                if (self.count is not None and seen > self.count
                        or self.until is not None and d > self.until):
                    return out
                if lo <= d <= hi:
                    out.append(d)
        return None

    def series(self, start: _dt.date) -> list[tuple[str, _dt.date]] | None:
        """The rule in the graph's own words — (extract.RECURRENCES, first
        occurrence) per weekday it names — or None when it says something they
        do not: an end, every third week, the second Tuesday."""
        if (self.count is not None or self.until is not None or self.bysetpos
                or any(nth for nth, _ in self.byday)):
            return None
        week = {wd for _, wd in self.byday}
        rule = None
        if self.freq in ("DAILY", "WEEKLY") and self.bymonth + self.bymonthday == ():
            if self.interval == 1 and (week == {0, 1, 2, 3, 4}):
                rule = "weekdays"
            elif self.interval == 1 and (len(week) == 7 or
                                         self.freq == "DAILY" and not week):
                rule = "daily"
            elif self.freq == "WEEKLY":
                rule = {1: "weekly", 2: "fortnightly"}.get(self.interval)
        elif self.interval == 1 and not week \
                and self.bymonthday in ((), (start.day,)):
            if self.freq == "YEARLY" and (self.bymonth == (start.month,) or
                                          not self.bymonth + self.bymonthday):
                rule = "yearly"
            elif self.freq == "MONTHLY" and not self.bymonth and start.day <= 28:
                rule = "monthly"        # a calendar skips the 31st, we clamp it
        if rule is None:
            return None
        first = self.days(start, start, start + _dt.timedelta(days=400)) or [start]
        if rule in ("weekly", "fortnightly"):
            return [(rule, next(d for d in first if d.weekday() == wd))
                    for wd in sorted(week or {start.weekday()})]
        return [(rule, first[0])]


def _ics_person(value: str, params: dict[str, str]) -> dict | None:
    if params.get("PARTSTAT", "").upper() == "DECLINED" or \
            params.get("CUTYPE", "INDIVIDUAL").upper() not in ("INDIVIDUAL", ""):
        return None                       # did not come / a room, not a person
    email = value.strip()
    email = email[7:] if email.lower().startswith("mailto:") else ""
    name = _unescape(params.get("CN", "")) or email
    return {"name": name, "email": email.lower()} if name else None


def ics_events(text: str, tz, today: _dt.date, past_days: int,
               ahead_days: int) -> dict:
    """An iCalendar export -> {"events": [...], "skipped": {why: n}}.

    Each event: {"summary", "date", "time", "recurrence", "off", "online",
    "attendees": [{"name", "email"}]} in the tenant's clock. Kept: events with
    someone other than the calendar's owner (`X-WR-CALNAME` when it is an
    address — Google's export names the owner there) from `past_days` ago to
    `ahead_days` ahead. One that repeats for good is ONE event per rule the
    graph knows (`_Rule.series`: a Tuesday-and-Thursday meeting is two weekly
    ones), `off` = its coming days that were cancelled or moved; any other
    repeating one is its own coming occurrences — never the past ones: nobody
    is there every week for a year. Skipped, and counted: cancelled, a
    repeat that cannot be read, out of range (or over), nobody else in it."""
    owner = None
    events, skipped = [], {"cancelled": 0, "repeating": 0, "out of range": 0,
                           "no one else": 0}
    cur, depth = None, 0
    for line in _logical_lines(_strip_bom(text)):
        prop = _ics_property(line)
        if prop is None:
            continue
        name, params, value = prop
        if name == "X-WR-CALNAME" and "@" in value:
            owner = value.strip().lower()
        elif name == "BEGIN":
            if value.strip().upper() == "VEVENT":
                cur, depth = {"attendees": [], "online": False, "off": set()}, 0
            elif cur is not None:
                depth += 1                # a VALARM inside the event
        elif name == "END" and cur is not None:
            if depth:
                depth -= 1
            elif value.strip().upper() == "VEVENT":
                events.append(cur)
                cur = None
        elif cur is not None and not depth:
            if name == "SUMMARY":
                cur["summary"] = _unescape(value)
            elif name == "DTSTART":
                cur["start"] = _ics_moment(value, params)
            elif name == "RRULE":
                cur["rrule"] = value
            elif name == "UID":
                cur["uid"] = value.strip()
            elif name == "EXDATE":
                cur["off"] |= {m for m in (
                    _ics_moment(v, params) for v in value.split(",")) if m}
            elif name == "RECURRENCE-ID":
                cur["instead_of"] = _ics_moment(value, params)
            elif name == "STATUS":
                cur["status"] = value.strip().upper()
            elif name in ("ATTENDEE", "ORGANIZER"):
                who = _ics_person(value, params)
                if who:
                    cur["attendees"].append(who)
            if name in ("LOCATION", "DESCRIPTION", "URL", "X-GOOGLE-CONFERENCE") \
                    and _ONLINE.search(value):
                cur["online"] = True
    # One occurrence changed on its own is a second event of the same UID: the
    # series is off that day (a cancelled one is nothing more than that).
    changed: dict[str, set[_dt.date | _dt.datetime]] = {}
    for ev in events:
        if ev.get("uid") and ev.get("instead_of"):
            changed.setdefault(ev["uid"], set()).add(ev["instead_of"])
    lo, hi = (today - _dt.timedelta(days=past_days),
              today + _dt.timedelta(days=ahead_days))
    out = []
    for ev in events:
        if ev.get("status") == "CANCELLED":
            skipped["cancelled"] += 1
            continue
        start = ev.get("start")
        if start is None:
            skipped["out of range"] += 1
            continue
        seen, people = set(), []
        for a in ev["attendees"]:
            key = a["email"] or a["name"].casefold()
            if a["email"] and a["email"] == owner or key in seen:
                continue
            seen.add(key)
            people.append(a)
        if not people:
            skipped["no one else"] += 1
            continue
        whens = [(_day_of(start), None, [])]
        if ev.get("rrule"):
            rule = _Rule.parse(ev["rrule"], start)
            off = {_own_day(m, start) for m in
                   ev["off"] | changed.get(ev.get("uid"), set())}
            coming = rule and rule.days(_day_of(start), today, hi)
            if coming is None:
                skipped["repeating"] += 1
                continue
            series = rule.series(_day_of(start))
            if series and _in_clock(_day_of(start), start, tz)[0] != _day_of(start) \
                    and series[0][0] in ("weekdays", "monthly"):
                series = None            # another day here: Mon–Fri is Tue–Sat
            whens = ([(d, None, []) for d in coming if d not in off]
                     if series is None else
                     [(first, said, sorted(d for d in off if today <= d <= hi))
                      for said, first in series])
        kept = []
        for day, said, off_days in whens:
            date, time_ = _in_clock(day, start, tz)
            if said and isinstance(start, _dt.datetime):
                # an old series keeps the hour it has NOW, whatever the clocks
                # were set to when it began
                time_ = _in_clock(max(day, today), start, tz)[1]
            if said or lo <= date <= hi:
                kept.append({
                    "summary": ev.get("summary", ""), "date": date.isoformat(),
                    "time": time_, "recurrence": said,
                    "off": [_in_clock(d, start, tz)[0].isoformat() for d in off_days],
                    "online": ev["online"], "attendees": people})
        if not kept:
            skipped["out of range"] += 1
        out += kept
    return {"events": out, "skipped": skipped}


def attendee_entries(events: list[dict]) -> list[dict]:
    """The distinct attendees of `events` as contact-import entries (one per
    email, else per name), so they resolve the way any imported contact
    does — an email is a hard identifier."""
    entries: dict[str, dict] = {}
    for ev in events:
        for a in ev["attendees"]:
            key = a["email"] or " ".join(a["name"].split())
            if key not in entries:
                entries[key] = {"name": a["name"], "email": a["email"],
                                "contacts": ([{"channel": "email",
                                               "value": a["email"]}]
                                             if a["email"] else [])}
    return list(entries.values())


# ---- WhatsApp chat export (.txt) --------------------------------------------
# Only the DAYS a conversation happened are read — never what was said: the
# text never leaves this function. Android: "15/04/2026, 21:15 - Meera: hi";
# iOS: "[15/04/2026, 21:15:03] Meera: hi"; US locales put the month first and
# add AM/PM (often after a narrow no-break space).

_WA_LINE = re.compile(
    r"^[\u200e\u200f]?\[?(?P<a>\d{1,2})[./-](?P<b>\d{1,2})[./-](?P<y>\d{2,4}),?\s+"
    r"\d{1,2}[:.]\d{2}(?:[:.]\d{2})?(?:\s*[AaPp]\.?\s?[Mm]\.?)?\]?\s*[-–]?\s*"
    r"(?P<who>[^:\n]{1,80}?):\s")
_WA_FILE = re.compile(
    r"whats\s?app[\s_-]*chat\s*(?:with|mit|con|avec|met|com|-)\s*(?P<who>.+?)"
    r"(?:\.(?:txt|zip))?$", re.I)


def whatsapp_partner(filename: str) -> str | None:
    """Who an export is with, from the name WhatsApp gives the file
    ("WhatsApp Chat with Meera.txt")."""
    m = _WA_FILE.search((filename or "").strip())
    return " ".join(m.group("who").split()) if m else None


def whatsapp_days(text: str, partner: str | None) -> dict:
    """A one-to-one WhatsApp export -> {"partner", "days": [ISO dates]}.

    ValueError — never a guess — when the export is not one: no message
    lines; a group chat (more than two people wrote); no way to tell who the
    other person is; or dates that read either day-first or month-first (a
    wrong date in an append-only graph is permanent)."""
    rows, senders = [], set()
    for line in _strip_bom(text).splitlines():
        m = _WA_LINE.match(line)
        if m is None:
            continue
        who = " ".join(m.group("who").lstrip("~\u202f ").split())
        senders.add(who)
        rows.append((int(m.group("a")), int(m.group("b")), int(m.group("y"))))
    if not rows:
        raise ValueError("that isn't a WhatsApp chat export (no messages found)")
    if partner is None:
        raise ValueError("I can't tell who this chat is with — export it from "
                         "the chat (WhatsApp names the file after them)")
    if len(senders - {partner}) > 1:
        raise ValueError("that's a group chat — only one-to-one chats are imported")
    if any(a > 12 for a, _, _ in rows):
        dayfirst = True
    elif any(b > 12 for _, b, _ in rows):
        dayfirst = False
    elif all(a == b for a, b, _ in rows):
        dayfirst = True                       # the same either way
    else:
        raise ValueError("I can't tell the day from the month in this export's "
                         "dates — send a longer stretch of the chat")
    days = set()
    for a, b, y in rows:
        d, mo = (a, b) if dayfirst else (b, a)
        try:
            days.add(_dt.date(y + 2000 if y < 100 else y, mo, d).isoformat())
        except ValueError:
            continue
    return {"partner": partner, "days": sorted(days)}
