"""Import-file parsers: CSV / vCard contacts, iCalendar events, WhatsApp
chat exports.

Pure text -> plain data: contacts as `[{"name": str, "contacts": [{"channel":
str, "value": str}]}]`, calendar events and chat days as dicts. No DB, no
network — the engine does the graph work (`Engine.import_contacts`,
`plan_calendar`, `plan_history`), so the ER and write policies live in one
place. stdlib only (invariant 8).
"""
from __future__ import annotations

import csv
import datetime as _dt
import io
import quopri
import re
import zoneinfo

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


def _ics_when(value: str, params: dict[str, str], tz) -> tuple[str, str | None] | None:
    """(local date, local HH:MM | None) of a DTSTART in the tenant's zone:
    all-day stays a date; `Z` is UTC; a known TZID converts; an unknown one
    (Windows names) or none is floating wall time, kept as written."""
    m = _ICS_DT.match(value.strip())
    if m is None:
        return None
    y, mo, d, hh, mi, _ss, utc = m.groups()
    try:
        day = _dt.date(int(y), int(mo), int(d))
        if hh is None or params.get("VALUE", "").upper() == "DATE":
            return day.isoformat(), None
        at = _dt.datetime.combine(day, _dt.time(int(hh), int(mi)))
    except ValueError:
        return None
    zone = None
    if utc:
        zone = _dt.timezone.utc
    elif params.get("TZID"):
        try:
            zone = zoneinfo.ZoneInfo(params["TZID"])
        except (zoneinfo.ZoneInfoNotFoundError, ValueError):
            zone = None
    if zone is not None:
        at = at.replace(tzinfo=zone).astimezone(tz)   # tz None: the server's zone
    return at.date().isoformat(), f"{at:%H:%M}"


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

    Each event: {"summary", "date", "time", "yearly", "online", "attendees":
    [{"name", "email"}]} in the tenant's clock. Kept: events with someone
    other than the calendar's owner (`X-WR-CALNAME` when it is an address —
    Google's export names the owner there) from `past_days` ago to
    `ahead_days` ahead; a yearly event whatever its year. Skipped, and
    counted: cancelled, repeating other than yearly (a weekly stand-up is not
    a hundred meetings), out of range, and nobody else in it."""
    owner = None
    events, skipped = [], {"cancelled": 0, "repeating": 0, "out of range": 0,
                           "no one else": 0}
    lo = (today - _dt.timedelta(days=past_days)).isoformat()
    hi = (today + _dt.timedelta(days=ahead_days)).isoformat()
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
                cur, depth = {"attendees": [], "online": False}, 0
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
                cur["when"] = _ics_when(value, params, tz)
            elif name == "RRULE":
                cur["rrule"] = value.upper()
            elif name == "STATUS":
                cur["status"] = value.strip().upper()
            elif name in ("ATTENDEE", "ORGANIZER"):
                who = _ics_person(value, params)
                if who:
                    cur["attendees"].append(who)
            if name in ("LOCATION", "DESCRIPTION", "URL", "X-GOOGLE-CONFERENCE") \
                    and _ONLINE.search(value):
                cur["online"] = True
    out = []
    for ev in events:
        rrule = ev.get("rrule", "")
        yearly = "FREQ=YEARLY" in rrule
        if ev.get("status") == "CANCELLED":
            skipped["cancelled"] += 1
            continue
        if rrule and not yearly:
            skipped["repeating"] += 1
            continue
        when = ev.get("when")
        if when is None or (not yearly and not lo <= when[0] <= hi):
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
        out.append({"summary": ev.get("summary", ""), "date": when[0],
                    "time": when[1], "yearly": yearly, "online": ev["online"],
                    "attendees": people})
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
