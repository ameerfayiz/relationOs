"""Contact-file parsers: CSV / vCard -> import entries (Phase 4.3).

Pure text -> `[{"name": str, "contacts": [{"channel": str, "value": str}]}]`.
No DB, no network — `Engine.import_contacts` does the graph work, so the batch
ER policy lives in one place. stdlib only (invariant 8).
"""
from __future__ import annotations

import csv
import io
import quopri
import re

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
