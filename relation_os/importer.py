"""Contact-file parsers: CSV / vCard -> import entries (Phase 4.3).

Pure text -> `[{"name": str, "contacts": [{"channel": str, "value": str}]}]`.
No DB, no network — `Engine.import_contacts` does the graph work, so the batch
ER policy lives in one place. stdlib only (invariant 8).
"""
from __future__ import annotations

import csv
import io
import re

# Header aliases seen in Google/Apple/Outlook contact exports.
_NAME_KEYS = ("name", "full name", "fullname", "display name", "fn",
              "first name", "given name")
_LAST_KEYS = ("last name", "family name", "surname")
_CHANNEL_KEYS = {
    "email": "email", "e-mail": "email", "email address": "email",
    "primary email": "email", "email 1 - value": "email",
    "phone": "phone", "telephone": "phone", "tel": "phone", "mobile": "phone",
    "phone number": "phone", "mobile phone": "phone", "phone 1 - value": "phone",
    "handle": "handle", "username": "handle", "twitter": "handle",
}


def _clean(s: str | None) -> str:
    return (s or "").strip()


def parse_csv(text: str) -> list[dict]:
    """CSV with a header row. Recognizes common name/email/phone column spellings;
    unknown columns are ignored rather than guessed at."""
    rows = list(csv.DictReader(io.StringIO(text)))
    out = []
    for row in rows:
        low = {(_clean(k).lower()): _clean(v) for k, v in row.items() if k}
        name = next((low[k] for k in _NAME_KEYS if low.get(k)), "")
        last = next((low[k] for k in _LAST_KEYS if low.get(k)), "")
        if name and last and last.lower() not in name.lower():
            name = f"{name} {last}"
        if not name:
            continue
        contacts = []
        for key, value in low.items():
            channel = _CHANNEL_KEYS.get(key)
            if channel and value:
                contacts.append({"channel": channel, "value": value})
        out.append({"name": name, "contacts": contacts})
    return out


_VCARD_LINE = re.compile(r"^(?P<prop>[A-Za-z\-\.]+)(?P<params>;[^:]*)?:(?P<value>.*)$")


def parse_vcard(text: str) -> list[dict]:
    """vCard 2.1/3.0/4.0. Uses FN when present, else assembles N; TEL -> phone,
    EMAIL -> email. Property parameters (TYPE=..., encoding) are ignored."""
    out: list[dict] = []
    cur: dict | None = None
    for raw in text.splitlines():
        line = raw.strip()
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
        value = _clean(m.group("value"))
        if not value:
            continue
        if prop == "FN":
            cur["name"] = value
        elif prop == "N":                 # Family;Given;... -> "Given Family"
            parts = [p.strip() for p in value.split(";")]
            family, given = (parts + ["", ""])[:2]
            cur["n"] = " ".join(p for p in (given, family) if p)
        elif prop == "TEL":
            cur["contacts"].append({"channel": "phone", "value": value})
        elif prop == "EMAIL":
            cur["contacts"].append({"channel": "email", "value": value})
    return out


def parse(text: str, filename: str = "") -> list[dict]:
    """Pick a parser by extension, falling back to content sniffing."""
    low = filename.lower()
    if low.endswith(".vcf") or low.endswith(".vcard"):
        return parse_vcard(text)
    if low.endswith(".csv"):
        return parse_csv(text)
    if "BEGIN:VCARD" in text.upper():
        return parse_vcard(text)
    return parse_csv(text)
